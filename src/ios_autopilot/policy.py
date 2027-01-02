"""Immutable host-side safety policy for `iap daemon` (v0.8-P2 / R4-4).

Pure Python stdlib only — zero third-party dependencies so it can be imported
safely from any context (daemon, actions, CLI, or tests) with near-zero cost.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

POLICY_ENV_KEYS = frozenset({"IAP_ALLOW_APPS", "IAP_READONLY_APPS", "IAP_BLOCK_LABELS"})

_PASSIVE_READ_ACTIONS = frozenset(
    {
        "tree",
        "observe",
        "snap",
        "screenshot",
        "scroll",
        "swipe",
        "back",
        "home",
        "wait",
        "verify",
        "state",
        "status",
    }
)

_READONLY_BLOCKED_ACTIONS = frozenset(
    {
        "scroll_click",
        "scroll-click",
        "bridge_route",
        "bridge-route",
        "bridge_reset",
        "bridge-reset",
    }
)

_READONLY_SUBMIT_KEYS = frozenset(
    {
        "enter",
        "return",
        "40",
        "hid_40",
        "kp_enter",
        "numpad_enter",
        "88",
        "submit",
        "\n",
        "\r",
    }
)

_READONLY_ALLOWED_KEYS = frozenset(
    {
        "escape",
        "esc",
        "home",
        "tab",
        "backspace",
        "delete_backward",
        "back",
        "41",
        "42",
        "43",
    }
)

_SEARCH_ROLES = frozenset(
    {
        "searchfield",
        "xcuielementtypesearchfield",
        "search",
        "searchbar",
    }
)

_NON_SEARCH_INPUT_ROLES = frozenset(
    {
        "textfield",
        "xcuielementtypetextfield",
        "securetextfield",
        "xcuielementtypesecuretextfield",
        "textview",
        "xcuielementtypetextview",
        "textarea",
    }
)

_MUTATING_CONTROL_ROLES = frozenset(
    {
        "switch",
        "xcuielementtypeswitch",
        "toggle",
        "xcuielementtypetoggle",
        "checkbox",
        "xcuielementtypecheckbox",
        "slider",
        "xcuielementtypeslider",
        "stepper",
        "xcuielementtypestepper",
        "picker",
        "xcuielementtypepicker",
        "pickerwheel",
        "xcuielementtypepickerwheel",
        "datepicker",
        "xcuielementtypedatepicker",
    }
)

_CJK_WRITE_VERBS = (
    "支付",
    "付款",
    "提交",
    "删除",
    "确认",
    "发送",
    "购买",
    "下单",
    "发布",
    "转账",
    "结算",
    "注销",
    "清空",
    "卸载",
)

_ASCII_WRITE_VERBS = (
    "submit",
    "pay",
    "payment",
    "delete",
    "confirm",
    "send",
    "buy",
    "order",
    "purchase",
    "checkout",
    "remove",
    "erase",
    "publish",
    "transfer",
    "uninstall",
)

_ASCII_WRITE_VERB_PATTERNS = tuple(
    (verb, re.compile(rf"(?<![a-z0-9]){re.escape(verb)}(?![a-z0-9])", re.IGNORECASE))
    for verb in _ASCII_WRITE_VERBS
)


def is_policy_env_key(key: str) -> bool:
    """Return True if `key` is a daemon-host policy env var that clients must never override."""
    return bool(key) and (key.startswith("IAP_POLICY") or key in POLICY_ENV_KEYS)


def _normalize_sorted_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items: list[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        raise ValueError(
            f"Policy list field must be a list/tuple/set or comma-separated string, got {type(raw).__name__}."
        )
    deduped = {str(item).strip() for item in items if item is not None and str(item).strip()}
    return tuple(sorted(deduped))


def _parse_bool(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off", ""):
            return False
    return default


def _compute_policy_hash(
    *,
    allow_apps: tuple[str, ...],
    readonly_apps: tuple[str, ...],
    block_labels: tuple[str, ...],
    allow_search_input: bool,
) -> str:
    canonical = json.dumps(
        {
            "allow_apps": list(allow_apps),
            "readonly_apps": list(readonly_apps),
            "block_labels": list(block_labels),
            "allow_search_input": bool(allow_search_input),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _bundle_matches(bundle_id: str | None, patterns: tuple[str, ...]) -> bool:
    if not bundle_id or not patterns:
        return False
    bid = str(bundle_id).strip().lower()
    if not bid:
        return False
    for raw_pat in patterns:
        pat = raw_pat.strip().lower()
        if not pat:
            continue
        if "*" in pat or "?" in pat or "[" in pat:
            if fnmatch.fnmatchcase(bid, pat):
                return True
        elif pat.endswith("."):
            if bid.startswith(pat):
                return True
        else:
            if bid == pat:
                return True
    return False


def _match_write_verb(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = str(text).strip()
    if not cleaned:
        return None
    for verb in _CJK_WRITE_VERBS:
        if verb in cleaned:
            return verb
    for verb, pat in _ASCII_WRITE_VERB_PATTERNS:
        if pat.search(cleaned):
            return verb
    return None


def _looks_like_search(target_role: str | None, target_text: str | None) -> bool:
    role_low = (target_role or "").strip().lower()
    if role_low in _SEARCH_ROLES or "search" in role_low:
        return True
    text_low = (target_text or "").strip().lower()
    return ("search" in text_low) or ("搜索" in text_low)


def _extract_rect(element: Any) -> tuple[float, float, float, float] | None:
    if isinstance(element, Mapping):
        bounds = element.get("bounds")
        if bounds is None:
            bounds = element.get("frame") or element.get("rect")
    else:
        bounds = getattr(element, "bounds", None)
        if bounds is None:
            bounds = getattr(element, "frame", None) or getattr(element, "rect", None)

    if bounds is None:
        return None

    try:
        if isinstance(bounds, Mapping):
            if all(k in bounds for k in ("x", "y", "width", "height")):
                x1 = float(bounds["x"])
                y1 = float(bounds["y"])
                w = float(bounds["width"])
                h = float(bounds["height"])
                if w <= 0 or h <= 0:
                    return None
                return (x1, y1, x1 + w, y1 + h)
            if all(k in bounds for k in ("left", "top", "right", "bottom")):
                x1 = float(bounds["left"])
                y1 = float(bounds["top"])
                x2 = float(bounds["right"])
                y2 = float(bounds["bottom"])
                if x2 <= x1 or y2 <= y1:
                    return None
                return (x1, y1, x2, y2)
            return None

        if all(hasattr(bounds, attr) for attr in ("x", "y", "width", "height")):
            x1 = float(bounds.x)
            y1 = float(bounds.y)
            w = float(bounds.width)
            h = float(bounds.height)
            if w <= 0 or h <= 0:
                return None
            return (x1, y1, x1 + w, y1 + h)

        if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            x1 = float(bounds[0])
            y1 = float(bounds[1])
            x2 = float(bounds[2])
            y2 = float(bounds[3])
            if x2 <= x1 or y2 <= y1:
                return None
            return (x1, y1, x2, y2)
    except (TypeError, ValueError):
        return None

    return None


def extract_element_texts(
    element: Any,
    ancestor_labels: Iterable[str | None] | None = None,
) -> list[str]:
    """Collect non-empty label/identifier/value/ancestor texts from a UI element or dict."""
    raw_texts: list[str | None] = []
    if isinstance(element, Mapping):
        for key in ("label", "identifier", "value", "title", "name", "text"):
            val = element.get(key)
            if val is not None:
                raw_texts.append(str(val))
        anc = element.get("ancestor_labels")
        if isinstance(anc, (list, tuple)):
            raw_texts.extend(str(a) for a in anc if a is not None)
    else:
        for attr in ("label", "identifier", "value", "title", "name", "text"):
            val = getattr(element, attr, None)
            if val is not None:
                raw_texts.append(str(val))
        anc = getattr(element, "ancestor_labels", None)
        if isinstance(anc, (list, tuple)):
            raw_texts.extend(str(a) for a in anc if a is not None)

    if ancestor_labels is not None:
        for item in ancestor_labels:
            if item is not None:
                raw_texts.append(str(item))

    out: list[str] = []
    seen: set[str] = set()
    for t in raw_texts:
        if t is None:
            continue
        cleaned = t.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def find_covering_elements(
    elements: Iterable[Any],
    pt_x: int,
    pt_y: int,
) -> list[Any]:
    """Return all elements whose bounding box covers `(pt_x, pt_y)`, smallest area first."""
    hits: list[tuple[float, int, Any]] = []
    for idx, el in enumerate(elements):
        rect = _extract_rect(el)
        if rect is None:
            continue
        x1, y1, x2, y2 = rect
        if x1 <= pt_x <= x2 and y1 <= pt_y <= y2:
            area = (x2 - x1) * (y2 - y1)
            hits.append((area, idx, el))
    hits.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in hits]


@dataclass(frozen=True)
class DaemonPolicy:
    """Frozen, immutable safety policy evaluated inside `iap daemon`."""

    allow_apps: tuple[str, ...] = ()
    readonly_apps: tuple[str, ...] = ()
    block_labels: tuple[str, ...] = ()
    allow_search_input: bool = True
    source_path: str | None = None
    policy_hash: str = ""

    def __post_init__(self) -> None:
        if not self.policy_hash:
            digest = _compute_policy_hash(
                allow_apps=self.allow_apps,
                readonly_apps=self.readonly_apps,
                block_labels=self.block_labels,
                allow_search_input=self.allow_search_input,
            )
            object.__setattr__(self, "policy_hash", digest)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        source_path: str | None = None,
    ) -> DaemonPolicy:
        return policy_from_dict(data, source_path=source_path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_apps": list(self.allow_apps),
            "readonly_apps": list(self.readonly_apps),
            "block_labels": list(self.block_labels),
            "allow_search_input": bool(self.allow_search_input),
            "source_path": self.source_path,
            "policy_hash": self.policy_hash,
        }

    def check_app(
        self,
        bundle_id: str | None,
        *,
        action: str = "action",
    ) -> dict[str, Any] | None:
        """Check whether `bundle_id` is allowed by `allow_apps`. Returns None if allowed."""
        if not self.allow_apps:
            return None
        if _bundle_matches(bundle_id, self.allow_apps):
            return None
        return {
            "ok": False,
            "blocked": True,
            "error_code": "blocked_by_app_policy",
            "error": (
                f"Action '{action}' blocked: app '{bundle_id or '<unknown>'}' "
                "is not in allow_apps policy."
            ),
            "policy_hash": self.policy_hash,
            "action": action,
            "bundle_id": bundle_id,
            "allow_apps": list(self.allow_apps),
        }

    def check_readonly(
        self,
        bundle_id: str | None,
        *,
        action: str,
        target_role: str | None = None,
        target_text: str | None = None,
        key: str | None = None,
        enter: bool = False,
    ) -> dict[str, Any] | None:
        """Evaluate readonly_apps restrictions for `bundle_id`. Returns None if allowed."""
        if not self.readonly_apps or not _bundle_matches(bundle_id, self.readonly_apps):
            return None

        act = (action or "").strip().lower()

        def _block(reason: str) -> dict[str, Any]:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "blocked_by_app_policy",
                "error": reason,
                "policy_hash": self.policy_hash,
                "action": action,
                "bundle_id": bundle_id,
                "readonly_apps": list(self.readonly_apps),
            }

        if act in _PASSIVE_READ_ACTIONS:
            return None

        if act in _READONLY_BLOCKED_ACTIONS:
            return _block(f"Action '{action}' is blocked in readonly app '{bundle_id}'.")

        if act == "type":
            if enter:
                return _block(
                    f"Action 'type' with enter=True is blocked in readonly app '{bundle_id}'."
                )
            if not self.allow_search_input:
                return _block(
                    f"Text input is blocked in readonly app '{bundle_id}' (allow_search_input=False)."
                )
            return None

        if act == "key":
            norm_key = str(key).strip().lower() if key is not None else ""
            if norm_key in _READONLY_SUBMIT_KEYS:
                return _block(
                    f"Submit key '{key}' is blocked in readonly app '{bundle_id}'."
                )
            if norm_key in _READONLY_ALLOWED_KEYS:
                return None
            return None

        if act in ("click", "tap", "double_tap", "long_press"):
            matched_verb = _match_write_verb(target_text)
            if matched_verb is not None:
                return _block(
                    f"Click targeting write action '{matched_verb}' ('{target_text}') "
                    f"is blocked in readonly app '{bundle_id}'."
                )

            role_low = (target_role or "").strip().lower()
            is_search = _looks_like_search(target_role, target_text)

            if role_low in _SEARCH_ROLES:
                if not self.allow_search_input:
                    return _block(
                        f"Clicking search field is blocked in readonly app '{bundle_id}' "
                        "(allow_search_input=False)."
                    )
                return None

            if role_low in _NON_SEARCH_INPUT_ROLES:
                if is_search and self.allow_search_input:
                    return None
                return _block(
                    f"Clicking non-search input ({target_role}) is blocked in readonly app '{bundle_id}'."
                )

            if role_low in _MUTATING_CONTROL_ROLES:
                return _block(
                    f"Clicking state-mutating control ({target_role}) is blocked in readonly app '{bundle_id}'."
                )

            return None

        return None

    def check_labels(
        self,
        texts: Iterable[str | None],
        *,
        target_desc: str = "",
    ) -> dict[str, Any] | None:
        """Case-insensitive substring check against `block_labels`. Returns None if allowed."""
        if not self.block_labels:
            return None
        for raw in texts:
            if raw is None:
                continue
            text_str = str(raw).strip()
            if not text_str:
                continue
            text_low = text_str.lower()
            for rule in self.block_labels:
                if not rule:
                    continue
                if rule.lower() in text_low:
                    suffix = f" ({target_desc})" if target_desc else ""
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "blocked_by_label_policy",
                        "error": f"Blocked by label policy rule '{rule}' on '{text_str}'{suffix}.",
                        "matched_rule": rule,
                        "matched_text": text_str,
                        "policy_hash": self.policy_hash,
                    }
        return None

    @staticmethod
    def find_covering_elements(
        elements: Iterable[Any],
        pt_x: int,
        pt_y: int,
    ) -> list[Any]:
        """Return all elements whose bounds cover `(pt_x, pt_y)`, smallest area first."""
        return find_covering_elements(elements, pt_x, pt_y)

    def check_xy_against_elements(
        self,
        pt_x: int,
        pt_y: int,
        elements: Iterable[Any],
    ) -> dict[str, Any] | None:
        """Inspect all elements covering `(pt_x, pt_y)` against `block_labels`."""
        if not self.block_labels:
            return None
        covering = find_covering_elements(elements, pt_x, pt_y)
        if not covering:
            return None
        collected: list[str] = []
        for el in covering:
            collected.extend(extract_element_texts(el))
        blocked = self.check_labels(collected, target_desc=f"xy=({pt_x},{pt_y})")
        if blocked is not None:
            blocked["xy"] = [pt_x, pt_y]
        return blocked


def policy_from_dict(
    data: Mapping[str, Any],
    source_path: str | None = None,
) -> DaemonPolicy:
    """Build a normalized, immutable `DaemonPolicy` from a mapping."""
    if not isinstance(data, Mapping):
        raise ValueError(f"Policy data must be a JSON object/mapping, got {type(data).__name__}.")

    allow_apps = _normalize_sorted_tuple(data.get("allow_apps"))
    readonly_apps = _normalize_sorted_tuple(data.get("readonly_apps"))
    block_labels = _normalize_sorted_tuple(data.get("block_labels"))
    allow_search_input = _parse_bool(data.get("allow_search_input"), default=True)
    digest = _compute_policy_hash(
        allow_apps=allow_apps,
        readonly_apps=readonly_apps,
        block_labels=block_labels,
        allow_search_input=allow_search_input,
    )
    return DaemonPolicy(
        allow_apps=allow_apps,
        readonly_apps=readonly_apps,
        block_labels=block_labels,
        allow_search_input=allow_search_input,
        source_path=source_path,
        policy_hash=digest,
    )


def load_policy(path: str) -> DaemonPolicy:
    """Load an immutable `DaemonPolicy` from a JSON file path."""
    if not path or not str(path).strip():
        raise ValueError("Policy path must be a non-empty file path.")
    resolved = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"Policy file not found: {resolved}")
    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in policy file '{resolved}': {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Policy file '{resolved}' must contain a JSON object.")
    return policy_from_dict(data, source_path=resolved)


_POLICY_LOCK = threading.Lock()
_ACTIVE_POLICY: DaemonPolicy | None = None


def get_active_policy() -> DaemonPolicy | None:
    """Return the process-level immutable `DaemonPolicy`, or None if disabled (O(1))."""
    return _ACTIVE_POLICY


def set_active_policy(policy: DaemonPolicy | None) -> None:
    """Freeze the process-level `DaemonPolicy` (set only at daemon startup)."""
    if policy is not None and not isinstance(policy, DaemonPolicy):
        raise TypeError(f"Expected DaemonPolicy or None, got {type(policy).__name__}")
    global _ACTIVE_POLICY
    with _POLICY_LOCK:
        _ACTIVE_POLICY = policy
