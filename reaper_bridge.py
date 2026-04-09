from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    PROJECT_ROOT = Path(__file__).resolve().parent
BRIDGE_DIR = PROJECT_ROOT / "runtime" / "reaper_bridge"
REQUEST_PATH = BRIDGE_DIR / "request.json"
RESPONSE_PATH = BRIDGE_DIR / "response.json"
STATE_PATH = BRIDGE_DIR / "state.json"


@dataclass(slots=True)
class BridgeKeyState:
    key_name: str
    scale_name: str
    display_key_name: str | None = None
    display_scale_name: str | None = None

    def __post_init__(self) -> None:
        self.key_name = canonicalize_key_name(self.key_name)
        self.scale_name = canonicalize_scale_name(self.scale_name)
        if self.display_key_name is None:
            self.display_key_name = format_key_name_for_display(self.key_name, self.scale_name)
        if self.display_scale_name is None:
            self.display_scale_name = format_scale_name_for_display(self.scale_name)

    @property
    def label(self) -> str:
        return f"{self.display_key_name} {self.display_scale_name}"


@dataclass(slots=True)
class BridgeResult:
    request_id: str
    status: str
    message: str
    current_key: BridgeKeyState | None
    previous_key: BridgeKeyState | None
    bridge_running: bool
    changed: bool
    track_name: str | None
    fx_name: str | None
    updated_at: datetime | None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def canonicalize_key_name(key_name: str) -> str:
    cleaned = key_name.strip().upper().replace(" ", "")
    aliases = {
        "DB": "C#",
        "EB": "D#",
        "FB": "E",
        "E#": "F",
        "GB": "F#",
        "AB": "G#",
        "BB": "A#",
        "CB": "B",
        "B#": "C",
    }
    return aliases.get(cleaned, cleaned)


def canonicalize_scale_name(scale_name: str) -> str:
    cleaned = " ".join(scale_name.strip().lower().split())
    aliases = {
        "maj": "major",
        "min": "minor",
    }
    normalized = aliases.get(cleaned, cleaned)
    return normalized.capitalize()


def format_key_name_for_display(key_name: str, scale_name: str) -> str:
    canonical = canonicalize_key_name(key_name)
    scale = canonicalize_scale_name(scale_name)
    major_display_names = {
        "C#": "Db",
        "D#": "Eb",
        "G#": "Ab",
        "A#": "Bb",
    }
    minor_display_names = {
        "D#": "Eb",
        "A#": "Bb",
    }
    if scale == "Major":
        return major_display_names.get(canonical, canonical)
    if scale == "Minor":
        return minor_display_names.get(canonical, canonical)
    return canonical


def format_scale_name_for_display(scale_name: str) -> str:
    return canonicalize_scale_name(scale_name)


def ensure_bridge_dir() -> None:
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)


def _read_json_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    for _ in range(3):
        try:
            raw_text = path.read_text(encoding="utf-8").strip()
        except OSError:
            time.sleep(0.05)
            continue
        if not raw_text:
            time.sleep(0.05)
            continue
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError:
            time.sleep(0.05)
            continue
    return None


def _build_key_state(payload: dict, key_field: str, scale_field: str) -> BridgeKeyState | None:
    key_name = payload.get(key_field)
    scale_name = payload.get(scale_field)
    if not key_name or not scale_name:
        return None
    display_key_name = payload.get(f"{key_field}_display")
    display_scale_name = payload.get(f"{scale_field}_display")
    return BridgeKeyState(
        str(key_name),
        str(scale_name),
        str(display_key_name) if display_key_name else None,
        str(display_scale_name) if display_scale_name else None,
    )


def _parse_result(payload: dict) -> BridgeResult:
    updated_at = _parse_iso_datetime(payload.get("updated_at"))
    return BridgeResult(
        request_id=str(payload.get("request_id", "")),
        status=str(payload.get("status", "error")),
        message=str(payload.get("message", "No bridge response.")),
        current_key=_build_key_state(payload, "current_key", "current_scale"),
        previous_key=_build_key_state(payload, "previous_key", "previous_scale"),
        bridge_running=bool(payload.get("bridge_running", False)),
        changed=bool(payload.get("changed", False)),
        track_name=str(payload["track_name"]) if payload.get("track_name") else None,
        fx_name=str(payload["fx_name"]) if payload.get("fx_name") else None,
        updated_at=updated_at,
    )


def read_last_state() -> BridgeResult | None:
    payload = _read_json_file(STATE_PATH)
    if payload is None:
        return None
    return _parse_result(payload)


def sync_target_key(
    key_name: str,
    scale_name: str,
    *,
    source: str,
    timeout_seconds: float = 2.0,
    poll_interval_seconds: float = 0.1,
) -> BridgeResult:
    ensure_bridge_dir()
    request_id = f"{time.time_ns()}"
    request_payload = {
        "request_id": request_id,
        "target_key": key_name,
        "target_scale": scale_name,
        "source": source,
        "created_at": utc_now_iso(),
    }
    REQUEST_PATH.write_text(
        json.dumps(request_payload, ensure_ascii=True, separators=(",", ":")),
        encoding="utf-8",
    )

    deadline = time.perf_counter() + timeout_seconds
    while time.perf_counter() < deadline:
        payload = _read_json_file(RESPONSE_PATH)
        if payload is not None and str(payload.get("request_id")) == request_id:
            return _parse_result(payload)
        time.sleep(poll_interval_seconds)

    state = read_last_state()
    if state is not None and state.bridge_running:
        return BridgeResult(
            request_id=request_id,
            status="timeout",
            message="Reaper bridge is running, but it did not answer this request in time.",
            current_key=state.current_key,
            previous_key=state.previous_key,
            bridge_running=True,
            changed=False,
            track_name=state.track_name,
            fx_name=state.fx_name,
            updated_at=state.updated_at,
        )

    return BridgeResult(
        request_id=request_id,
        status="offline",
        message="No Reaper bridge response. Start the bundled ReaScript inside Reaper.",
        current_key=None,
        previous_key=None,
        bridge_running=False,
        changed=False,
        track_name=None,
        fx_name=None,
        updated_at=state.updated_at if state is not None else None,
    )
