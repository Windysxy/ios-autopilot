"""Background low-overhead MJPEG stream, latest-frame memory slot, and tee recorder."""

from __future__ import annotations

import collections
import http.client
import io
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from .device import find_executable, sim_screenshot
from .models import DeviceInfo
from .visual_ops import TemporalAnalyzer, analyze_video_file, frame_fingerprint
from .wda_manager import get_wda_mjpeg_url

_CONTENT_LENGTH_RE = re.compile(rb"(?i)content-length\s*:\s*(\d+)")
_BACKOFF_SCHEDULE = (0.2, 0.5, 1.0, 2.0)


def _safe_udid(udid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")


def _probe_jpeg_size(jpeg_bytes: bytes) -> tuple[int, int]:
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            return img.size
    except Exception:
        return (0, 0)


@dataclass
class FrameData:
    """Single captured JPEG frame stored in a FrameSlot."""

    frame_id: str
    seq: int
    timestamp: float
    jpeg_bytes: bytes
    width: int
    height: int
    screen_size: tuple[int, int] | None = None
    fingerprint_48: bytes | None = None
    _monotonic: float = field(default_factory=time.monotonic, repr=False, compare=False)

    def to_image(self) -> Image.Image:
        with Image.open(io.BytesIO(self.jpeg_bytes)) as img:
            return img.convert("RGB")

    def get_fingerprint_48(self) -> bytes:
        if self.fingerprint_48 is None:
            with Image.open(io.BytesIO(self.jpeg_bytes)) as img:
                self.fingerprint_48 = frame_fingerprint(img)
        return self.fingerprint_48


class _TeeSinkRunner:
    """Bounded drop-oldest queue + worker thread so slow sinks never stall the stream reader."""

    def __init__(self, callback: Callable[[FrameData], Any], maxsize: int = 2) -> None:
        self.callback = callback
        self.queue: queue.Queue[FrameData | None] = queue.Queue(maxsize=max(1, maxsize))
        self._stop = threading.Event()
        self.dropped: int = 0
        self.delivered: int = 0
        self._thread = threading.Thread(target=self._run, name="iap-tee-sink", daemon=True)
        self._thread.start()

    def push(self, frame: FrameData) -> None:
        if self._stop.is_set():
            return
        try:
            self.queue.put_nowait(frame)
            return
        except queue.Full:
            pass
        # Drop oldest frame so reader never blocks and sink gets freshest frame
        try:
            self.queue.get_nowait()
            self.dropped += 1
        except queue.Empty:
            pass
        try:
            self.queue.put_nowait(frame)
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self.callback(item)
                self.delivered += 1
            except Exception:
                pass

    def close(self, timeout: float = 2.0) -> None:
        self._stop.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)


class FrameSlot:
    """Thread-safe latest-frame memory slot with a bounded 16-entry `frame_id` ring cache and tee sinks."""

    def __init__(self, udid: str = "default", ring_size: int = 16) -> None:
        self.udid = udid
        self._ring_size = max(1, int(ring_size))
        self._id_prefix = re.sub(r"[^A-Za-z0-9]", "", udid or "dev")[:8] or "dev"
        self._cond = threading.Condition(threading.Lock())
        self._latest: FrameData | None = None
        self._seq: int = 0
        self._ring: collections.OrderedDict[str, FrameData] = collections.OrderedDict()
        self._sinks_lock = threading.Lock()
        self._sinks: dict[int, _TeeSinkRunner] = {}

    @property
    def seq(self) -> int:
        with self._cond:
            return self._seq

    def put(
        self,
        jpeg_bytes: bytes,
        width: int = 0,
        height: int = 0,
        screen_size: tuple[int, int] | None = None,
        fingerprint_48: bytes | None = None,
    ) -> FrameData:
        if width <= 0 or height <= 0:
            width, height = _probe_jpeg_size(jpeg_bytes)

        now_wall = time.time()
        now_mono = time.monotonic()

        with self._cond:
            self._seq += 1
            seq = self._seq
            frame_id = f"f_{self._id_prefix}_{seq}_{int(now_wall * 1000) & 0xFFFF:04x}"
            frame = FrameData(
                frame_id=frame_id,
                seq=seq,
                timestamp=now_wall,
                jpeg_bytes=jpeg_bytes,
                width=width,
                height=height,
                screen_size=screen_size,
                fingerprint_48=fingerprint_48,
                _monotonic=now_mono,
            )
            self._latest = frame
            self._ring[frame_id] = frame
            while len(self._ring) > self._ring_size:
                self._ring.popitem(last=False)
            self._cond.notify_all()

        with self._sinks_lock:
            runners = list(self._sinks.values())
        for runner in runners:
            runner.push(frame)

        return frame

    def get_latest(self, max_age_ms: float = 1500.0) -> FrameData | None:
        with self._cond:
            frame = self._latest
            if frame is None:
                return None
            if max_age_ms > 0.0:
                age_ms = (time.monotonic() - frame._monotonic) * 1000.0
                if age_ms > max_age_ms:
                    return None
            return frame

    def wait_next(self, after_seq: int, timeout_s: float) -> FrameData | None:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while True:
                if self._latest is not None and self._latest.seq > after_seq:
                    return self._latest
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return None
                self._cond.wait(timeout=remaining)

    def get_by_id(self, frame_id: str) -> FrameData | None:
        with self._cond:
            return self._ring.get(frame_id)

    def attach_sink(self, callback: Callable[[FrameData], Any], maxsize: int = 2) -> None:
        key = id(callback)
        with self._sinks_lock:
            if key in self._sinks:
                return
            self._sinks[key] = _TeeSinkRunner(callback, maxsize=maxsize)

    def detach_sink(self, callback: Callable[[FrameData], Any]) -> None:
        key = id(callback)
        with self._sinks_lock:
            runner = self._sinks.pop(key, None)
        if runner is not None:
            runner.close()

    def close_sinks(self) -> None:
        with self._sinks_lock:
            runners = list(self._sinks.values())
            self._sinks.clear()
        for runner in runners:
            runner.close()


def parse_mjpeg_stream(byte_iter: Iterable[bytes]) -> Iterator[bytes]:
    """Extract complete JPEG frames from a multipart or raw MJPEG byte stream.

    Supports both `Content-Length` multipart framing (immune to embedded EXIF SOI/EOI markers)
    and raw `\xff\xd8 ... \xff\xd9` boundary scanning.
    """
    buf = bytearray()
    max_buf = 16 * 1024 * 1024

    for chunk in byte_iter:
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_buf:
            last_soi = buf.rfind(b"\xff\xd8")
            if last_soi > 0:
                del buf[:last_soi]
            else:
                del buf[:-4096]

        while True:
            # Strip leading CRLF/LF bytes left after a previous multipart payload
            while buf and buf[0] in (13, 10):
                del buf[:1]
            if not buf:
                break

            # 1. Multipart header with explicit Content-Length
            hdr_end = buf.find(b"\r\n\r\n")
            if hdr_end != -1 and hdr_end < 2048 and not buf.startswith(b"\xff\xd8"):
                header_block = bytes(buf[:hdr_end])
                cl_match = _CONTENT_LENGTH_RE.search(header_block)
                if cl_match is not None:
                    content_len = int(cl_match.group(1))
                    body_start = hdr_end + 4
                    if len(buf) < body_start + content_len:
                        break
                    payload = bytes(buf[body_start : body_start + content_len])
                    del buf[: body_start + content_len]
                    if payload.startswith(b"\xff\xd8"):
                        yield payload
                    else:
                        soi_in = payload.find(b"\xff\xd8")
                        if soi_in != -1:
                            yield payload[soi_in:]
                    continue

            # 2. Fallback: raw JPEG SOI (\xff\xd8) .. EOI (\xff\xd9) framing
            soi = buf.find(b"\xff\xd8")
            if soi == -1:
                # Preserve trailing bytes in case a Content-Length header is split across chunks
                if len(buf) > 4096:
                    del buf[:-2048]
                break

            if soi > 0:
                # If a partial Content-Length header precedes SOI, let step 1 handle once complete;
                # otherwise SOI is already past any headers, so discard leading boundary/header noise.
                del buf[:soi]

            eoi = buf.find(b"\xff\xd9", 2)
            if eoi == -1:
                break

            frame = bytes(buf[: eoi + 2])
            del buf[: eoi + 2]
            yield frame


class IOSStreamWorker:
    """Single background stream reader thread per UDID (WDA MJPEG or Simulator fallback)."""

    def __init__(
        self,
        device: DeviceInfo,
        *,
        mjpeg_url: str | None = None,
        max_size: int = 540,
        fps: int = 15,
        screen_size: tuple[int, int] | None = None,
    ) -> None:
        self.device = device
        self.mjpeg_url = mjpeg_url or (get_wda_mjpeg_url(device.udid) if device.kind == "physical" else None)
        self.max_size = max(64, int(max_size))
        self.fps = max(1, int(fps))
        self.screen_size = screen_size
        self.mode = "mjpeg" if self.mjpeg_url else "simulator_poll"
        self.slot = FrameSlot(udid=device.udid)

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at: float | None = None
        self._frames_received: int = 0
        self._reconnects: int = 0
        self._last_error: str | None = None
        self._active_conn: http.client.HTTPConnection | None = None
        self._conn_lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._started_at = time.monotonic()
        target = self._run_mjpeg_loop if self.mode == "mjpeg" else self._run_simulator_loop
        self._thread = threading.Thread(
            target=target,
            name=f"iap-stream-{_safe_udid(self.device.udid)[:12]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._conn_lock:
            conn = self._active_conn
            self._active_conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
        self.slot.close_sinks()

    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set())

    def stats(self) -> dict[str, Any]:
        latest = self.slot.get_latest(max_age_ms=0.0)
        age_ms = round((time.monotonic() - latest._monotonic) * 1000.0, 1) if latest else None
        uptime = round(time.monotonic() - self._started_at, 1) if self._started_at else 0.0
        return {
            "udid": self.device.udid,
            "mode": self.mode,
            "running": self.is_running(),
            "mjpeg_url": self.mjpeg_url,
            "max_size": self.max_size,
            "fps": self.fps,
            "frames_received": self._frames_received,
            "latest_seq": latest.seq if latest else 0,
            "latest_frame_id": latest.frame_id if latest else None,
            "latest_age_ms": age_ms,
            "reconnects": self._reconnects,
            "uptime_sec": uptime,
            "last_error": self._last_error,
        }

    def _iter_http_chunks(self, resp: http.client.HTTPResponse) -> Iterator[bytes]:
        read_fn = getattr(resp, "read1", None) or resp.read
        while not self._stop_event.is_set():
            chunk = read_fn(16384)
            if not chunk:
                break
            yield chunk

    def _run_mjpeg_loop(self) -> None:
        assert self.mjpeg_url is not None
        parsed = urllib.parse.urlparse(self.mjpeg_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 9100)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        backoff_idx = 0
        while not self._stop_event.is_set():
            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection(host, port, timeout=5.0)
                with self._conn_lock:
                    self._active_conn = conn
                conn.request("GET", path)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise RuntimeError(f"MJPEG server returned HTTP {resp.status}")

                backoff_idx = 0
                self._last_error = None
                for jpeg_bytes in parse_mjpeg_stream(self._iter_http_chunks(resp)):
                    if self._stop_event.is_set():
                        break
                    self.slot.put(jpeg_bytes, screen_size=self.screen_size)
                    self._frames_received += 1
                    backoff_idx = 0
                    self._last_error = None
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._last_error = str(exc)
            finally:
                with self._conn_lock:
                    if self._active_conn is conn:
                        self._active_conn = None
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

            if self._stop_event.is_set():
                break
            self._reconnects += 1
            delay = _BACKOFF_SCHEDULE[min(backoff_idx, len(_BACKOFF_SCHEDULE) - 1)]
            backoff_idx = min(backoff_idx + 1, len(_BACKOFF_SCHEDULE) - 1)
            self._stop_event.wait(delay)

    def _run_simulator_loop(self) -> None:
        interval = 1.0 / float(min(max(1, self.fps), 15))
        with tempfile.NamedTemporaryFile(prefix="iap-sim-stream-", suffix=".png", delete=False) as tf:
            tmp_png = tf.name
        try:
            while not self._stop_event.is_set():
                t0 = time.perf_counter()
                try:
                    sim_screenshot(self.device.udid, tmp_png)
                    with Image.open(tmp_png) as img:
                        rgb = img.convert("RGB")
                        orig_w, orig_h = rgb.size
                        if self.max_size > 0 and orig_w > self.max_size:
                            ratio = self.max_size / float(orig_w)
                            rgb = rgb.resize(
                                (self.max_size, max(1, int(round(orig_h * ratio)))),
                                Image.Resampling.BILINEAR,
                            )
                        w, h = rgb.size
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=70)
                        jpeg_bytes = buf.getvalue()
                    self.slot.put(jpeg_bytes, width=w, height=h, screen_size=self.screen_size)
                    self._frames_received += 1
                    self._last_error = None
                except Exception as exc:
                    self._last_error = str(exc)
                elapsed = time.perf_counter() - t0
                sleep_for = max(0.02, interval - elapsed)
                self._stop_event.wait(sleep_for)
        finally:
            try:
                os.unlink(tmp_png)
            except OSError:
                pass


class StreamManager:
    """Process-wide registry of background `IOSStreamWorker` instances (one per UDID)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[str, IOSStreamWorker] = {}

    def start_stream(
        self,
        device: DeviceInfo,
        mjpeg_url: str | None = None,
        max_size: int = 540,
        fps: int = 15,
        screen_size: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._workers.get(device.udid)
            if existing is not None and existing.is_running():
                st = existing.stats()
                st["ok"] = True
                st["already_running"] = True
                return st
            if existing is not None:
                existing.stop()
            worker = IOSStreamWorker(
                device,
                mjpeg_url=mjpeg_url,
                max_size=max_size,
                fps=fps,
                screen_size=screen_size,
            )
            worker.start()
            self._workers[device.udid] = worker
            st = worker.stats()
            st["ok"] = True
            st["already_running"] = False
            return st

    def stop_stream(self, udid: str) -> dict[str, Any]:
        with self._lock:
            worker = self._workers.pop(udid, None)
        if worker is None:
            return {"ok": True, "udid": udid, "stopped": False}
        worker.stop()
        return {"ok": True, "udid": udid, "stopped": True, "frames_received": worker._frames_received}

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            try:
                worker.stop()
            except Exception:
                pass

    def status(self, udid: str | None = None) -> dict[str, Any]:
        with self._lock:
            if udid is not None:
                worker = self._workers.get(udid)
                if worker is None:
                    return {"ok": True, "udid": udid, "running": False}
                st = worker.stats()
                st["ok"] = True
                return st
            return {u: w.stats() for u, w in self._workers.items()}

    def get_slot(self, udid: str) -> FrameSlot | None:
        with self._lock:
            worker = self._workers.get(udid)
            if worker is not None and worker.is_running():
                return worker.slot
            return None

    def get_frame_by_id(self, frame_id: str) -> FrameData | None:
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            frame = worker.slot.get_by_id(frame_id)
            if frame is not None:
                return frame
        return None


_STREAM_MANAGER = StreamManager()


def get_stream_manager() -> StreamManager:
    return _STREAM_MANAGER


# ---------------------------------------------------------------------------
# RecordManager: stream_tee (live TemporalAnalyzer) & fallback (mjpeg_direct / simctl)
# ---------------------------------------------------------------------------


def _records_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "ios-autopilot-records"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _record_state_path(udid: str) -> Path:
    return _records_dir() / f"{_safe_udid(udid)}.json"


def _default_record_path(udid: str) -> str:
    ts = int(time.time() * 1000)
    return str(_records_dir() / f"iap-rec-{_safe_udid(udid)[:12]}-{ts}.mp4")


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_detached_pid(pid: int, timeout: float = 8.0) -> None:
    """Send SIGINT so ffmpeg/simctl finalizes MP4 moov atom cleanly, then escalate if needed."""
    if not _pid_alive(pid):
        return
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except Exception:
            try:
                os.kill(pid, sig)
            except Exception:
                return
        if sig == signal.SIGKILL:
            break
        wait_sec = timeout if sig == signal.SIGINT else 2.0
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.05)


class RecordError(RuntimeError):
    """Structured recording error carrying an optional machine-readable `code`."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _downscale_even_vf(max_size: int) -> str:
    """Downscale-only filter preserving aspect ratio and guaranteeing even dimensions for yuv420p/libx264."""
    return (
        f"scale='min(iw,{max_size})':'min(ih,{max_size})':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


class _TeeRecordingSession:
    """In-memory active stream_tee recording session piping MJPEG frames to ffmpeg + live TemporalAnalyzer."""

    def __init__(
        self,
        udid: str,
        slot: FrameSlot,
        out_path: str,
        proc: subprocess.Popen[bytes],
        *,
        fps: int,
        max_size: int,
        analyze: bool,
    ) -> None:
        self.udid = udid
        self.slot = slot
        self.out_path = os.path.abspath(out_path)
        self.proc = proc
        self.fps = fps
        self.max_size = max_size
        self.analyze = analyze
        self.started_mono = time.monotonic()
        self.started_at = time.time()
        self.frames_written: int = 0
        self.analyzer = TemporalAnalyzer() if analyze else None
        self._closed = False
        self._last_seq: int = -1
        self._write_lock = threading.Lock()
        self._analyze_elapsed_ms: float = 0.0

    def on_frame(self, frame: FrameData) -> None:
        with self._write_lock:
            if self._closed:
                return
            if frame.seq <= self._last_seq:
                return
            self._last_seq = frame.seq
            if self.proc.stdin is not None and self.proc.poll() is None:
                try:
                    self.proc.stdin.write(frame.jpeg_bytes)
                    self.proc.stdin.flush()
                    self.frames_written += 1
                except (BrokenPipeError, OSError):
                    pass
            if self.analyzer is not None:
                t0 = time.perf_counter()
                ts_ms = (time.monotonic() - self.started_mono) * 1000.0
                fp = frame.get_fingerprint_48()
                self.analyzer.add_frame(fp, ts_ms=ts_ms)
                self._analyze_elapsed_ms += (time.perf_counter() - t0) * 1000.0

    def stop(self, analyze_override: bool | None = None) -> dict[str, Any]:
        self.slot.detach_sink(self.on_frame)
        with self._write_lock:
            self._closed = True
            if self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass

        try:
            self.proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            try:
                self.proc.send_signal(signal.SIGINT)
                self.proc.wait(timeout=3.0)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
                except Exception:
                    pass
        if self.proc.stderr is not None:
            try:
                self.proc.stderr.close()
            except OSError:
                pass

        duration_ms = round((time.monotonic() - self.started_mono) * 1000.0, 1)
        size_bytes = os.path.getsize(self.out_path) if os.path.exists(self.out_path) else 0
        res: dict[str, Any] = {
            "ok": True,
            "udid": self.udid,
            "path": self.out_path,
            "bytes": size_bytes,
            "duration_ms": duration_ms,
            "mode": "stream_tee",
            "frames_written": self.frames_written,
        }
        want_analyze = self.analyze if analyze_override is None else bool(analyze_override)
        if want_analyze:
            if self.analyzer is not None:
                res["analysis"] = self.analyzer.summary(analyze_elapsed_ms=self._analyze_elapsed_ms)
            elif size_bytes > 0:
                try:
                    res["analysis"] = analyze_video_file(self.out_path)
                except Exception as exc:
                    res["analysis_error"] = str(exc)
        return res


class RecordManager:
    """Manages stream_tee (in-daemon) and fallback (mjpeg_direct / simctl) screen recordings."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tee_sessions: dict[str, _TeeRecordingSession] = {}

    def _load_fallback_state(self, udid: str) -> dict[str, Any] | None:
        path = _record_state_path(udid)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _save_fallback_state(self, udid: str, data: dict[str, Any]) -> None:
        _record_state_path(udid).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_recording(
        self,
        device: DeviceInfo,
        out_path: str | None = None,
        *,
        max_size: int = 540,
        fps: int = 20,
        analyze: bool = True,
        mjpeg_url: str | None = None,
    ) -> dict[str, Any]:
        dest = os.path.abspath(out_path or _default_record_path(device.udid))
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        eff_max_size = max(64, int(max_size))
        eff_fps = max(1, int(fps))

        with self._lock:
            if device.udid in self._tee_sessions:
                raise RuntimeError(f"Recording already active for device '{device.udid}' (mode=stream_tee).")
            existing_fb = self._load_fallback_state(device.udid)
            if existing_fb and _pid_alive(existing_fb.get("pid")):
                raise RuntimeError(
                    f"Recording already active for device '{device.udid}' (mode={existing_fb.get('mode')}, pid={existing_fb.get('pid')})."
                )

            # Mode 1: Active daemon stream + ffmpeg -> zero-overhead tee + live TemporalAnalyzer
            # (If ffmpeg is absent on Simulator, cleanly fall through to Mode 2 `simctl io recordVideo`.)
            slot = get_stream_manager().get_slot(device.udid)
            ffmpeg = find_executable("ffmpeg")
            if slot is not None and ffmpeg:
                cmd = [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-r",
                    str(eff_fps),
                    "-i",
                    "pipe:0",
                    "-vf",
                    _downscale_even_vf(eff_max_size),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    dest,
                ]
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                session = _TeeRecordingSession(
                    device.udid,
                    slot,
                    dest,
                    proc,
                    fps=eff_fps,
                    max_size=eff_max_size,
                    analyze=analyze,
                )
                # Seed latest frame BEFORE attaching sink so frame N is strictly written before frame N+1
                latest = slot.get_latest(max_age_ms=1500.0)
                if latest is not None:
                    session.on_frame(latest)
                slot.attach_sink(session.on_frame, maxsize=2)
                self._tee_sessions[device.udid] = session
                return {
                    "ok": True,
                    "udid": device.udid,
                    "mode": "stream_tee",
                    "path": dest,
                    "fps": eff_fps,
                    "max_size": eff_max_size,
                    "analyze": analyze,
                    "pid": proc.pid,
                }

            # Mode 2: Fallback when daemon stream is not active (or ffmpeg unavailable on Simulator)
            log_path = _records_dir() / f"{_safe_udid(device.udid)}-record.log"
            if device.kind == "physical":
                if not ffmpeg:
                    raise RuntimeError(
                        "`ffmpeg` is required for physical device recording (`mjpeg_direct`). "
                        "Install with `brew install ffmpeg`."
                    )
                eff_url = mjpeg_url or get_wda_mjpeg_url(device.udid)
                cmd = [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "mjpeg",
                    "-i",
                    eff_url,
                    "-vf",
                    _downscale_even_vf(eff_max_size),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    dest,
                ]
                mode = "mjpeg_direct"
            else:
                xcrun = find_executable("xcrun") or "xcrun"
                cmd = [xcrun, "simctl", "io", device.udid, "recordVideo", "--codec=h264", "--force", dest]
                mode = "simctl"

            with open(log_path, "wb") as log_f:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                )

            state = {
                "udid": device.udid,
                "mode": mode,
                "path": dest,
                "pid": proc.pid,
                "started_at": time.time(),
                "analyze": analyze,
                "fps": eff_fps,
                "max_size": eff_max_size,
                "log_path": str(log_path),
            }
            self._save_fallback_state(device.udid, state)
            return {
                "ok": True,
                "udid": device.udid,
                "mode": mode,
                "path": dest,
                "fps": eff_fps,
                "max_size": eff_max_size,
                "analyze": analyze,
                "pid": proc.pid,
            }

    def stop_recording(self, udid: str, analyze: bool | None = None) -> dict[str, Any]:
        with self._lock:
            tee = self._tee_sessions.pop(udid, None)
        if tee is not None:
            return tee.stop(analyze_override=analyze)

        state = self._load_fallback_state(udid)
        if state is None:
            raise RuntimeError(f"No active recording found for device '{udid}'.")

        if state.get("mode") == "stream_tee":
            # Never signal/kill a daemon-owned stream_tee PID from an external `--no-daemon` process!
            raise RecordError(
                f"Active 'stream_tee' recording for '{udid}' is owned by `iap daemon`. "
                "Stop it without `--no-daemon` (so the daemon finalizes the tee cleanly) or run `iap daemon stop`.",
                code="daemon_owned_recording",
            )

        pid = state.get("pid")
        if pid:
            _stop_detached_pid(int(pid))
        try:
            _record_state_path(udid).unlink(missing_ok=True)
        except OSError:
            pass

        path = str(state.get("path") or "")
        started_at = float(state.get("started_at") or time.time())
        duration_ms = round(max(0.0, (time.time() - started_at) * 1000.0), 1)
        size_bytes = os.path.getsize(path) if path and os.path.exists(path) else 0
        res: dict[str, Any] = {
            "ok": True,
            "udid": udid,
            "path": path,
            "bytes": size_bytes,
            "duration_ms": duration_ms,
            "mode": state.get("mode", "fallback"),
        }
        want_analyze = bool(state.get("analyze", True)) if analyze is None else bool(analyze)
        if want_analyze and path and size_bytes > 0:
            try:
                res["analysis"] = analyze_video_file(path)
            except Exception as exc:
                res["analysis_error"] = str(exc)
        return res

    def status(self, udid: str | None = None) -> dict[str, Any]:
        with self._lock:
            tee_copy = dict(self._tee_sessions)

        if udid is not None:
            tee = tee_copy.get(udid)
            if tee is not None:
                return {
                    "ok": True,
                    "udid": udid,
                    "recording": True,
                    "mode": "stream_tee",
                    "path": tee.out_path,
                    "frames_written": tee.frames_written,
                    "duration_ms": round((time.monotonic() - tee.started_mono) * 1000.0, 1),
                    "pid": tee.proc.pid,
                }
            st = self._load_fallback_state(udid)
            if st is not None:
                alive = _pid_alive(st.get("pid"))
                return {
                    "ok": True,
                    "udid": udid,
                    "recording": alive,
                    "mode": st.get("mode"),
                    "path": st.get("path"),
                    "pid": st.get("pid"),
                    "duration_ms": round(max(0.0, (time.time() - float(st.get("started_at") or time.time())) * 1000.0), 1),
                }
            return {"ok": True, "udid": udid, "recording": False}

        all_recs: dict[str, Any] = {}
        for u, tee in tee_copy.items():
            all_recs[u] = {
                "recording": True,
                "mode": "stream_tee",
                "path": tee.out_path,
                "frames_written": tee.frames_written,
                "duration_ms": round((time.monotonic() - tee.started_mono) * 1000.0, 1),
                "pid": tee.proc.pid,
            }
        rec_dir = _records_dir()
        for f in rec_dir.glob("*.json"):
            try:
                st = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            u = st.get("udid")
            if not u or u in all_recs:
                continue
            if _pid_alive(st.get("pid")):
                all_recs[u] = {
                    "recording": True,
                    "mode": st.get("mode"),
                    "path": st.get("path"),
                    "pid": st.get("pid"),
                }
        return all_recs

    def stop_all(self) -> None:
        with self._lock:
            sessions = list(self._tee_sessions.values())
            self._tee_sessions.clear()
        for sess in sessions:
            try:
                sess.stop(analyze_override=False)
            except Exception:
                pass


_RECORD_MANAGER = RecordManager()


def get_record_manager() -> RecordManager:
    return _RECORD_MANAGER
