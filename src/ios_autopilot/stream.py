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
import socket
import struct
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

_ORIG_SIM_SCREENSHOT = sim_screenshot
_CONTENT_LENGTH_RE = re.compile(rb"(?i)content-length\s*:\s*(\d+)")
_BACKOFF_SCHEDULE = (0.2, 0.5, 1.0, 2.0)
_MAX_RAW_FRAME_BYTES = 32 * 1024 * 1024

_AXE_STREAM_VIDEO_CAP_LOCK = threading.Lock()
_AXE_STREAM_VIDEO_CAP_CACHE: dict[str, bool] = {}


def _safe_udid(udid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")


def _safe_session(session: str | None) -> str:
    raw = (session or "").strip()
    if not raw:
        return ""
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)


def _probe_jpeg_size(jpeg_bytes: bytes) -> tuple[int, int]:
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            return img.size
    except Exception:
        return (0, 0)


def _axe_supports_stream_video(axe_bin: str | None) -> bool:
    """Probe and cache (keyed by `axe_bin` path) whether `axe` supports `stream-video`."""
    if not axe_bin:
        return False
    key = str(axe_bin)
    with _AXE_STREAM_VIDEO_CAP_LOCK:
        cached = _AXE_STREAM_VIDEO_CAP_CACHE.get(key)
    if cached is not None:
        return cached

    supported = False
    try:
        proc = subprocess.run(
            [key, "--help"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        supported = proc.returncode == 0 and "stream-video" in out
    except Exception:
        supported = False

    with _AXE_STREAM_VIDEO_CAP_LOCK:
        _AXE_STREAM_VIDEO_CAP_CACHE[key] = supported
    return supported


def _read_exact(stream: Any, size: int) -> bytes | None:
    """Read exactly `size` bytes from a binary readable stream, returning None on EOF."""
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def parse_raw_length_prefixed_stream(stream: Any) -> Iterator[bytes]:
    """Yield JPEG payloads framed by a 4-byte big-endian uint32 length prefix (`axe stream-video --format raw`)."""
    while True:
        hdr = _read_exact(stream, 4)
        if hdr is None:
            break
        (frame_len,) = struct.unpack(">I", hdr)
        if frame_len <= 0 or frame_len > _MAX_RAW_FRAME_BYTES:
            break
        payload = _read_exact(stream, frame_len)
        if payload is None:
            break
        yield payload


def _downsample_jpeg_bytes(
    image_bytes: bytes,
    max_size: int,
    quality: int = 70,
) -> tuple[bytes, int, int]:
    """Ensure decoded image width <= `max_size` using Pillow JPEG `draft()` + `BILINEAR` resize.

    Returns `(jpeg_bytes, width, height)`. Keeps ring-buffer memory well under 1 MB.
    """
    with Image.open(io.BytesIO(image_bytes)) as img:
        orig_w, orig_h = img.size
        is_jpeg = (img.format or "").upper() == "JPEG"
        if max_size > 0 and orig_w > max_size:
            if is_jpeg:
                try:
                    img.draft("RGB", (max_size, max_size * 4))
                except Exception:
                    pass
            rgb = img.convert("RGB")
            cur_w, cur_h = rgb.size
            if cur_w > max_size:
                ratio = max_size / float(cur_w)
                rgb = rgb.resize(
                    (max_size, max(1, int(round(cur_h * ratio)))),
                    Image.Resampling.BILINEAR,
                )
            w, h = rgb.size
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            return buf.getvalue(), w, h

        if is_jpeg:
            return image_bytes, orig_w, orig_h

        rgb = img.convert("RGB")
        w, h = rgb.size
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), w, h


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
        self._stream_alive: bool = False
        self.last_io_monotonic: float = 0.0
        self._ring: collections.OrderedDict[str, FrameData] = collections.OrderedDict()
        self._sinks_lock = threading.Lock()
        self._sinks: dict[int, _TeeSinkRunner] = {}

    @property
    def seq(self) -> int:
        with self._cond:
            return self._seq

    @property
    def stream_alive(self) -> bool:
        with self._cond:
            return self._stream_alive

    def set_alive(self, alive: bool) -> None:
        with self._cond:
            self._stream_alive = bool(alive)
            if self._stream_alive:
                self.last_io_monotonic = time.monotonic()
            self._cond.notify_all()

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
            self.last_io_monotonic = now_mono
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

    def get_latest(self, max_age_ms: float | None = 1500.0) -> FrameData | None:
        with self._cond:
            frame = self._latest
            if frame is None:
                return None
            if max_age_ms is not None and max_age_ms > 0.0:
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
        wda_url: str | None = None,
    ) -> None:
        self.device = device
        self.mjpeg_url = mjpeg_url or (get_wda_mjpeg_url(device.udid) if device.kind == "physical" else None)
        self.wda_url = wda_url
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
        self._active_proc: subprocess.Popen[bytes] | None = None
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
        self.slot.set_alive(False)
        with self._conn_lock:
            conn = self._active_conn
            self._active_conn = None
            proc = self._active_proc
            self._active_proc = None
        if conn is not None:
            try:
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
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
            "stream_alive": self.slot.stream_alive,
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

    def _resolve_wda_base_url_and_session(self) -> tuple[str, str | None]:
        cached_url: str | None = None
        cached_sid: str | None = None
        try:
            from .backends import base as backends_base

            with backends_base._CACHE_LOCK:
                for (udid, _pref, _url), be in backends_base._BACKEND_CACHE.items():
                    if udid == self.device.udid and getattr(be, "name", "") == "wda":
                        cached_url = getattr(be, "base_url", None) or cached_url
                        cached_sid = getattr(be, "_session_id", None) or cached_sid
                        break
        except Exception:
            pass

        env_url = os.environ.get("IAP_WDA_URL", "").strip()
        if self.wda_url:
            return self.wda_url.rstrip("/"), cached_sid
        if env_url:
            return env_url.rstrip("/"), cached_sid
        if cached_url:
            return str(cached_url).rstrip("/"), cached_sid
        try:
            from .wda_manager import _load_state

            state = _load_state(self.device.udid)
            port = state.get("port")
            if port:
                return f"http://127.0.0.1:{int(port)}", cached_sid
        except Exception:
            pass
        return "http://127.0.0.1:8100", cached_sid

    def _configure_wda_mjpeg_settings(self) -> bool:
        """Best-effort WDA Appium settings tuning before opening physical MJPEG stream."""
        base_url, sid = self._resolve_wda_base_url_and_session()
        parsed = urllib.parse.urlparse(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 8100)

        settings_payload = {
            "settings": {
                "mjpegScalingFactor": 50,
                "mjpegServerScreenshotQuality": 60,
                "mjpegServerFramerate": min(self.fps, 15),
                "mjpegFixOrientation": True,
            }
        }
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(host, port, timeout=1.5)
            if not sid:
                conn.request("GET", "/status", headers={"Accept": "application/json"})
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                if resp.status == 200 and raw.strip():
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        sid = data.get("sessionId") or (data.get("value") or {}).get("sessionId")
            if not sid:
                body = json.dumps({"capabilities": {}}).encode("utf-8")
                conn.request(
                    "POST",
                    "/session",
                    body=body,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                if resp.status < 400 and raw.strip():
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        sid = data.get("sessionId") or (data.get("value") or {}).get("sessionId")
            if not sid:
                return False

            body = json.dumps(settings_payload).encode("utf-8")
            conn.request(
                "POST",
                f"/session/{sid}/appium/settings",
                body=body,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            return resp.status < 400
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _iter_http_chunks(self, resp: http.client.HTTPResponse) -> Iterator[bytes]:
        read_fn = getattr(resp, "read1", None) or resp.read
        while not self._stop_event.is_set():
            try:
                chunk = read_fn(16384)
            except (TimeoutError, socket.timeout):
                continue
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
                self._configure_wda_mjpeg_settings()
                if self._stop_event.is_set():
                    break
                conn = http.client.HTTPConnection(host, port, timeout=5.0)
                with self._conn_lock:
                    self._active_conn = conn
                conn.request("GET", path)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise RuntimeError(f"MJPEG server returned HTTP {resp.status}")

                sock = getattr(conn, "sock", None)
                if sock is not None:
                    try:
                        sock.settimeout(1.0)
                    except OSError:
                        pass

                self.slot.set_alive(True)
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
                self.slot.set_alive(False)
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

    def _run_axe_stream_video(self, axe_bin: str) -> None:
        stream_fps = min(max(1, self.fps), 10)
        cmd = [
            axe_bin,
            "stream-video",
            "--udid",
            self.device.udid,
            "--fps",
            str(stream_fps),
            "--format",
            "raw",
            "--quality",
            "70",
        ]
        env = os.environ.copy()
        env["AXE_NO_TESTMANAGERD_RESTART"] = "1"
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            with self._conn_lock:
                self._active_proc = proc
            if proc.stdout is None:
                return
            self.mode = "axe_stream_video"
            for raw_jpeg in parse_raw_length_prefixed_stream(proc.stdout):
                if self._stop_event.is_set():
                    break
                try:
                    out_jpeg, w, h = _downsample_jpeg_bytes(raw_jpeg, self.max_size, quality=70)
                except Exception as exc:
                    self._last_error = str(exc)
                    continue
                self.slot.set_alive(True)
                self.slot.put(out_jpeg, width=w, height=h, screen_size=self.screen_size)
                self._frames_received += 1
                self._last_error = None
        except Exception as exc:
            if not self._stop_event.is_set():
                self._last_error = str(exc)
        finally:
            self.slot.set_alive(False)
            with self._conn_lock:
                if self._active_proc is proc:
                    self._active_proc = None
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

    def _run_legacy_sim_screenshot_loop(self) -> None:
        interval = 1.0 / float(min(max(1, self.fps), 15))
        with tempfile.NamedTemporaryFile(prefix="iap-sim-stream-", suffix=".png", delete=False) as tf:
            tmp_png = tf.name
        try:
            while not self._stop_event.is_set():
                t0 = time.perf_counter()
                try:
                    sim_screenshot(self.device.udid, tmp_png)
                    raw_bytes = Path(tmp_png).read_bytes()
                    out_jpeg, w, h = _downsample_jpeg_bytes(raw_bytes, self.max_size, quality=70)
                    self.slot.set_alive(True)
                    self.slot.put(out_jpeg, width=w, height=h, screen_size=self.screen_size)
                    self._frames_received += 1
                    self._last_error = None
                except Exception as exc:
                    self.slot.set_alive(False)
                    self._last_error = str(exc)
                elapsed = time.perf_counter() - t0
                sleep_for = max(0.02, interval - elapsed)
                self._stop_event.wait(sleep_for)
        finally:
            self.slot.set_alive(False)
            try:
                os.unlink(tmp_png)
            except OSError:
                pass

    def _run_simulator_loop(self) -> None:
        # Preserve backwards compatibility when legacy tests monkeypatch `stream.sim_screenshot`
        if sim_screenshot is not _ORIG_SIM_SCREENSHOT:
            self._run_legacy_sim_screenshot_loop()
            return

        try:
            axe_bin = find_executable("axe")
            if axe_bin and _axe_supports_stream_video(axe_bin) and not self._stop_event.is_set():
                self._run_axe_stream_video(axe_bin)
                if self._stop_event.is_set():
                    return

            # Fallback: `xcrun simctl io <udid> screenshot --type=jpeg -` directly from stdout pipe (zero disk writes)
            self.mode = "simulator_poll"
            xcrun = find_executable("xcrun") or "xcrun"
            interval = 1.0 / float(min(max(1, self.fps), 15))
            while not self._stop_event.is_set():
                t0 = time.perf_counter()
                try:
                    proc = subprocess.run(
                        [xcrun, "simctl", "io", self.device.udid, "screenshot", "--type=jpeg", "-"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=5.0,
                        check=False,
                    )
                    if proc.returncode != 0 or not proc.stdout:
                        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                        raise RuntimeError(err or f"simctl screenshot exited with code {proc.returncode}")
                    out_jpeg, w, h = _downsample_jpeg_bytes(proc.stdout, self.max_size, quality=70)
                    self.slot.set_alive(True)
                    self.slot.put(out_jpeg, width=w, height=h, screen_size=self.screen_size)
                    self._frames_received += 1
                    self._last_error = None
                except Exception as exc:
                    self.slot.set_alive(False)
                    if not self._stop_event.is_set():
                        self._last_error = str(exc)
                elapsed = time.perf_counter() - t0
                sleep_for = max(0.02, interval - elapsed)
                self._stop_event.wait(sleep_for)
        finally:
            self.slot.set_alive(False)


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
        wda_url: str | None = None,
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
                wda_url=wda_url,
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


def _record_state_path(udid: str, session: str = "") -> Path:
    sess = _safe_session(session)
    if sess:
        return _records_dir() / f"{_safe_udid(udid)}--{sess}.json"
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
        annotate: bool = False,
        session: str = "",
        screen_size: tuple[int, int] | None = None,
    ) -> None:
        self.udid = udid
        self.session = _safe_session(session)
        self.slot = slot
        self.out_path = os.path.abspath(out_path)
        self.proc = proc
        self.fps = fps
        self.max_size = max_size
        self.analyze = analyze
        self.annotate = bool(annotate)
        self.screen_size = screen_size
        self.started_mono = time.monotonic()
        self.started_at = time.time()
        self.frames_written: int = 0
        self.written_frames: list[tuple[int, str, float]] = []
        self.action_events: list[dict[str, Any]] = []
        self.analyzer = TemporalAnalyzer() if analyze else None
        self._closed = False
        self._last_seq: int = -1
        self._write_lock = threading.Lock()
        self._analyze_elapsed_ms: float = 0.0
        self._last_analysis: dict[str, Any] | None = None

    def record_action_event(self, event: dict[str, Any]) -> None:
        """Append an action event with timestamp and active frame_id for offline video annotation."""
        if not isinstance(event, dict):
            return
        entry = dict(event)
        entry.setdefault("timestamp", time.time())
        entry.setdefault("monotonic", time.monotonic())
        with self._write_lock:
            if not entry.get("frame_id"):
                latest = self.slot.get_latest(max_age_ms=None)
                if latest is not None:
                    entry["frame_id"] = latest.frame_id
                    if self.screen_size is None and latest.screen_size is not None:
                        self.screen_size = latest.screen_size
            self.action_events.append(entry)

    def take_annotation_payload(self) -> dict[str, Any]:
        """Take a self-contained annotation payload snapshot for offline rendering outside `exec_lock`."""
        with self._write_lock:
            payload: dict[str, Any] = {
                "udid": self.udid,
                "session": self.session,
                "path": self.out_path,
                "fps": self.fps,
                "max_size": self.max_size,
                "annotate": self.annotate,
                "started_at": self.started_at,
                "started_mono": self.started_mono,
                "screen_size": list(self.screen_size) if self.screen_size else None,
                "frames_written": self.frames_written,
                "written_frames": list(self.written_frames),
                "action_events": list(self.action_events),
                "analysis": dict(self._last_analysis) if isinstance(self._last_analysis, dict) else None,
            }
            self.written_frames.clear()
            self.action_events.clear()
            return payload

    def on_frame(self, frame: FrameData) -> None:
        with self._write_lock:
            if self._closed:
                return
            if frame.seq <= self._last_seq:
                return
            self._last_seq = frame.seq
            if self.screen_size is None and frame.screen_size is not None:
                self.screen_size = frame.screen_size
            if self.proc.stdin is not None and self.proc.poll() is None:
                try:
                    mp4_frame_idx = self.frames_written
                    self.proc.stdin.write(frame.jpeg_bytes)
                    self.proc.stdin.flush()
                    self.frames_written += 1
                    self.written_frames.append((mp4_frame_idx, frame.frame_id, frame._monotonic))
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
            "annotate": self.annotate,
        }
        if self.session:
            res["session"] = self.session
        want_analyze = self.analyze if analyze_override is None else bool(analyze_override)
        if want_analyze:
            if self.analyzer is not None:
                analysis = self.analyzer.summary(analyze_elapsed_ms=self._analyze_elapsed_ms)
                res["analysis"] = analysis
                self._last_analysis = dict(analysis)
            elif size_bytes > 0:
                try:
                    analysis = analyze_video_file(self.out_path)
                    res["analysis"] = analysis
                    self._last_analysis = dict(analysis)
                except Exception as exc:
                    res["analysis_error"] = str(exc)
        return res


class _SessionKeyedDict(dict[tuple[str, str], _TeeRecordingSession]):
    """Dict keyed by `(udid, session)` that also accepts legacy `str` `udid` lookups as `(udid, "")`."""

    @staticmethod
    def _norm_key(key: tuple[str, str] | str) -> tuple[str, str]:
        if isinstance(key, tuple) and len(key) == 2:
            return (str(key[0]), _safe_session(key[1]))
        return (str(key), "")

    def __getitem__(self, key: tuple[str, str] | str) -> _TeeRecordingSession:
        return super().__getitem__(self._norm_key(key))

    def __setitem__(self, key: tuple[str, str] | str, value: _TeeRecordingSession) -> None:
        super().__setitem__(self._norm_key(key), value)

    def __delitem__(self, key: tuple[str, str] | str) -> None:
        super().__delitem__(self._norm_key(key))

    def __contains__(self, key: object) -> bool:
        if isinstance(key, (str, tuple)):
            try:
                return super().__contains__(self._norm_key(key))  # type: ignore[arg-type]
            except Exception:
                return False
        return False

    def get(self, key: tuple[str, str] | str, default: Any = None) -> Any:
        return super().get(self._norm_key(key), default)

    def pop(self, key: tuple[str, str] | str, *args: Any) -> Any:
        return super().pop(self._norm_key(key), *args)


class RecordManager:
    """Manages stream_tee (in-daemon) and fallback (mjpeg_direct / simctl) screen recordings."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tee_sessions: _SessionKeyedDict = _SessionKeyedDict()
        self._last_analysis: dict[tuple[str, str], dict[str, Any]] = {}

    def _state_path_for(self, udid: str, session: str = "") -> Path:
        norm_sess = _safe_session(session)
        if not norm_sess:
            return _record_state_path(udid)
        try:
            return _record_state_path(udid, session=norm_sess)
        except TypeError:
            return _record_state_path(udid)

    def _load_fallback_state(self, udid: str, session: str = "") -> dict[str, Any] | None:
        path = self._state_path_for(udid, session=session)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _save_fallback_state(self, udid: str, data: dict[str, Any], session: str = "") -> None:
        norm_sess = _safe_session(session)
        payload = {**data, "session": norm_sess} if norm_sess else dict(data)
        self._state_path_for(udid, session=norm_sess).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _store_last_analysis(
        self,
        udid: str,
        analysis: dict[str, Any],
        *,
        path: str | None = None,
        session: str = "",
    ) -> dict[str, Any]:
        norm_sess = _safe_session(session)
        entry: dict[str, Any] = {
            **dict(analysis),
            "udid": udid,
            "session": norm_sess,
            "path": path,
            "stopped_at": time.time(),
        }
        with self._lock:
            self._last_analysis[(udid, norm_sess)] = entry
        return entry

    def get_last_analysis(self, udid: str, session: str = "") -> dict[str, Any] | None:
        """Return the most recent temporal analysis recorded for `(udid, session)`."""
        key = (udid, _safe_session(session))
        with self._lock:
            entry = self._last_analysis.get(key)
            return dict(entry) if entry is not None else None

    def analyze_recording(
        self,
        video_path: str,
        *,
        udid: str = "",
        session: str = "",
        fps_hint: float | None = None,
        sample_fps: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Run `analyze_video_file()` and cache the result in `last_analysis` when `udid` is provided."""
        eff_fps_hint = fps_hint if fps_hint is not None else sample_fps
        analysis = analyze_video_file(video_path, fps_hint=eff_fps_hint, **kwargs)
        if udid:
            self._store_last_analysis(
                udid,
                analysis,
                path=os.path.abspath(video_path),
                session=session,
            )
        return analysis

    def record_action_event(self, udid: str, event: dict[str, Any], *, session: str = "") -> bool:
        """Record an action event onto an active `stream_tee` recording session."""
        norm_sess = _safe_session(session)
        with self._lock:
            tee = self._tee_sessions.get((udid, norm_sess))
            if tee is None and norm_sess:
                tee = self._tee_sessions.get((udid, ""))
        if tee is None:
            return False
        tee.record_action_event(event)
        return True

    def start_recording(
        self,
        device: DeviceInfo,
        out_path: str | None = None,
        *,
        max_size: int = 540,
        fps: int = 20,
        analyze: bool = True,
        annotate: bool = False,
        mjpeg_url: str | None = None,
        session: str = "",
    ) -> dict[str, Any]:
        norm_sess = _safe_session(session)
        key = (device.udid, norm_sess)
        dest = os.path.abspath(out_path or _default_record_path(device.udid))
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        eff_max_size = max(64, int(max_size))
        eff_fps = max(1, int(fps))
        eff_annotate = bool(annotate)

        with self._lock:
            if key in self._tee_sessions:
                raise RuntimeError(f"Recording already active for device '{device.udid}' (mode=stream_tee).")
            existing_fb = self._load_fallback_state(device.udid, session=norm_sess)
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
                rec_session = _TeeRecordingSession(
                    device.udid,
                    slot,
                    dest,
                    proc,
                    fps=eff_fps,
                    max_size=eff_max_size,
                    analyze=analyze,
                    annotate=eff_annotate,
                    session=norm_sess,
                )
                # Seed latest frame BEFORE attaching sink so frame N is strictly written before frame N+1
                latest = slot.get_latest(max_age_ms=None if slot.stream_alive else 1500.0)
                if latest is not None:
                    rec_session.on_frame(latest)
                slot.attach_sink(rec_session.on_frame, maxsize=2)
                self._tee_sessions[key] = rec_session
                res: dict[str, Any] = {
                    "ok": True,
                    "udid": device.udid,
                    "mode": "stream_tee",
                    "path": dest,
                    "fps": eff_fps,
                    "max_size": eff_max_size,
                    "analyze": analyze,
                    "annotate": eff_annotate,
                    "pid": proc.pid,
                }
                if norm_sess:
                    res["session"] = norm_sess
                return res

            # Mode 2: Fallback when daemon stream is not active (or ffmpeg unavailable on Simulator)
            log_suffix = f"-{norm_sess}" if norm_sess else ""
            log_path = _records_dir() / f"{_safe_udid(device.udid)}{log_suffix}-record.log"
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
                "annotate": eff_annotate,
                "fps": eff_fps,
                "max_size": eff_max_size,
                "log_path": str(log_path),
            }
            self._save_fallback_state(device.udid, state, session=norm_sess)
            res = {
                "ok": True,
                "udid": device.udid,
                "mode": mode,
                "path": dest,
                "fps": eff_fps,
                "max_size": eff_max_size,
                "analyze": analyze,
                "annotate": eff_annotate,
                "pid": proc.pid,
            }
            if norm_sess:
                res["session"] = norm_sess
            return res

    def stop_recording_with_payload(
        self,
        udid: str,
        analyze: bool | None = None,
        *,
        session: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Stop recording and return `(result_dict, annotation_payload_or_None)` for offline annotation."""
        norm_sess = _safe_session(session)
        key = (udid, norm_sess)
        with self._lock:
            tee = self._tee_sessions.pop(key, None)
        if tee is not None:
            res = tee.stop(analyze_override=analyze)
            if isinstance(res.get("analysis"), dict):
                self._store_last_analysis(udid, res["analysis"], path=res.get("path"), session=norm_sess)
            ann_payload = tee.take_annotation_payload() if tee.annotate else None
            return res, ann_payload

        state = self._load_fallback_state(udid, session=norm_sess)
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
            self._state_path_for(udid, session=norm_sess).unlink(missing_ok=True)
        except OSError:
            pass

        path = str(state.get("path") or "")
        started_at = float(state.get("started_at") or time.time())
        duration_ms = round(max(0.0, (time.time() - started_at) * 1000.0), 1)
        size_bytes = os.path.getsize(path) if path and os.path.exists(path) else 0
        res = {
            "ok": True,
            "udid": udid,
            "path": path,
            "bytes": size_bytes,
            "duration_ms": duration_ms,
            "mode": state.get("mode", "fallback"),
        }
        if norm_sess:
            res["session"] = norm_sess
        want_analyze = bool(state.get("analyze", True)) if analyze is None else bool(analyze)
        if want_analyze and path and size_bytes > 0:
            try:
                analysis = analyze_video_file(path)
                res["analysis"] = analysis
                self._store_last_analysis(udid, analysis, path=path, session=norm_sess)
            except Exception as exc:
                res["analysis_error"] = str(exc)
        return res, None

    def stop_recording(
        self,
        udid: str,
        analyze: bool | None = None,
        *,
        session: str = "",
    ) -> dict[str, Any]:
        res, _ann_payload = self.stop_recording_with_payload(udid, analyze=analyze, session=session)
        return res

    def status(self, udid: str | None = None, *, session: str = "") -> dict[str, Any]:
        norm_sess = _safe_session(session)
        with self._lock:
            tee_copy = dict(self._tee_sessions)

        if udid is not None:
            tee = tee_copy.get((udid, norm_sess))
            if tee is not None:
                st: dict[str, Any] = {
                    "ok": True,
                    "udid": udid,
                    "recording": True,
                    "mode": "stream_tee",
                    "path": tee.out_path,
                    "frames_written": tee.frames_written,
                    "duration_ms": round((time.monotonic() - tee.started_mono) * 1000.0, 1),
                    "pid": tee.proc.pid,
                    "annotate": tee.annotate,
                    "action_events": len(tee.action_events),
                }
                if norm_sess:
                    st["session"] = norm_sess
                return st
            fb = self._load_fallback_state(udid, session=norm_sess)
            if fb is not None:
                alive = _pid_alive(fb.get("pid"))
                st = {
                    "ok": True,
                    "udid": udid,
                    "recording": alive,
                    "mode": fb.get("mode"),
                    "path": fb.get("path"),
                    "pid": fb.get("pid"),
                    "duration_ms": round(max(0.0, (time.time() - float(fb.get("started_at") or time.time())) * 1000.0), 1),
                }
                if norm_sess:
                    st["session"] = norm_sess
                return st
            res: dict[str, Any] = {"ok": True, "udid": udid, "recording": False}
            if norm_sess:
                res["session"] = norm_sess
            return res

        all_recs: dict[str, Any] = {}
        for (u, s), tee in tee_copy.items():
            rec_key = f"{u}:{s}" if s else u
            entry: dict[str, Any] = {
                "recording": True,
                "mode": "stream_tee",
                "path": tee.out_path,
                "frames_written": tee.frames_written,
                "duration_ms": round((time.monotonic() - tee.started_mono) * 1000.0, 1),
                "pid": tee.proc.pid,
                "annotate": tee.annotate,
                "action_events": len(tee.action_events),
            }
            if s:
                entry["session"] = s
            all_recs[rec_key] = entry
        rec_dir = _records_dir()
        for f in rec_dir.glob("*.json"):
            try:
                fb = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            u = fb.get("udid")
            s = _safe_session(fb.get("session"))
            rec_key = f"{u}:{s}" if s else u
            if not u or rec_key in all_recs:
                continue
            if _pid_alive(fb.get("pid")):
                entry = {
                    "recording": True,
                    "mode": fb.get("mode"),
                    "path": fb.get("path"),
                    "pid": fb.get("pid"),
                }
                if s:
                    entry["session"] = s
                all_recs[rec_key] = entry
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
