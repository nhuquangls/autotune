from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import tkinter as tk
import yt_dlp

from reaper_bridge import read_last_state, sync_target_key


if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    PROJECT_ROOT = Path(__file__).resolve().parent
CHROMIUM_EXE = PROJECT_ROOT / "vendor" / "chrome-win" / "chrome.exe"
ESSENTIA_NATIVE_EXE = PROJECT_ROOT / "vendor" / "essentia" / "essentia_detector.exe"
CHROMIUM_PROFILE_DIR = PROJECT_ROOT / "runtime" / "chromium-profile"
DATA_DIR = PROJECT_ROOT / "data"
TEMP_DIR = PROJECT_ROOT / "runtime" / "audio-cache"
DB_PATH = DATA_DIR / "key_cache.db"

DEFAULT_URL = "https://www.youtube.com/"
KEY_PLACEHOLDER = "###"
MAX_DURATION_SECONDS = 600
POLL_INTERVAL_MS = 2000
BRIDGE_DISCOVERY_SECONDS = 4.0


@dataclass(slots=True)
class CachedKey:
    video_id: str
    title: str
    song_signature: str
    key_name: str
    scale_name: str
    confidence: float
    source: str
    updated_at: str


@dataclass(slots=True)
class VideoTab:
    video_id: str
    title: str
    url: str


@dataclass(slots=True)
class KeyState:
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


def build_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def hide_console_window() -> None:
    if sys.platform != "win32":
        return
    try:
        console_window = ctypes.windll.kernel32.GetConsoleWindow()
        if console_window:
            ctypes.windll.user32.ShowWindow(console_window, 0)
    except Exception:
        pass


def is_recent_bridge_timestamp(updated_at: datetime | None) -> bool:
    if updated_at is None:
        return False
    return (datetime.now(timezone.utc) - updated_at).total_seconds() <= BRIDGE_DISCOVERY_SECONDS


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


def normalize_song_signature(title: str) -> str:
    cleaned = title.replace("–", "-").replace("—", "-")
    primary = cleaned.split("|", 1)[0].split("-", 1)[0].strip().lower()
    ascii_text = unicodedata.normalize("NFKD", primary).encode("ascii", "ignore").decode("ascii")
    ascii_text = " ".join(ascii_text.split())
    return ascii_text


def ensure_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)


def init_db() -> None:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS song_keys (
                video_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                key_name TEXT NOT NULL,
                scale_name TEXT NOT NULL,
                confidence REAL NOT NULL,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(song_keys)").fetchall()
        }
        if "song_signature" not in columns:
            conn.execute("ALTER TABLE song_keys ADD COLUMN song_signature TEXT")
        existing_rows = conn.execute(
            "SELECT video_id, title, song_signature FROM song_keys"
        ).fetchall()
        for video_id, title, song_signature in existing_rows:
            normalized_signature = normalize_song_signature(title)
            if song_signature != normalized_signature:
                conn.execute(
                    """
                    UPDATE song_keys
                    SET song_signature = ?
                    WHERE video_id = ?
                    """,
                    (normalized_signature, video_id),
                )


def get_cached_key(video_id: str) -> CachedKey | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT video_id, title, COALESCE(song_signature, lower(title)), key_name, scale_name, confidence, source, updated_at
            FROM song_keys
            WHERE video_id = ?
            """,
            (video_id,),
        ).fetchone()

    if row is None:
        return None

    return CachedKey(*row)


def get_cached_key_by_signature(song_signature: str) -> CachedKey | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT
                video_id,
                title,
                COALESCE(song_signature, lower(title)) AS signature,
                key_name,
                scale_name,
                confidence,
                source,
                updated_at
            FROM song_keys
            WHERE COALESCE(song_signature, lower(title)) = ?
            ORDER BY confidence DESC, updated_at DESC
            LIMIT 1
            """,
            (song_signature,),
        ).fetchone()

    if row is None:
        return None

    return CachedKey(*row)


def save_cached_key(
    video_id: str,
    title: str,
    key_name: str,
    scale_name: str,
    confidence: float,
    source: str = "detected",
) -> None:
    song_signature = normalize_song_signature(title)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO song_keys (
                video_id, title, song_signature, key_name, scale_name, confidence, source, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                title = excluded.title,
                song_signature = excluded.song_signature,
                key_name = excluded.key_name,
                scale_name = excluded.scale_name,
                confidence = excluded.confidence,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (
                video_id,
                title,
                song_signature,
                key_name,
                scale_name,
                confidence,
                source,
                utc_now_iso(),
            ),
        )


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return int(sock.getsockname()[1])


def launch_chromium(
    url: str = DEFAULT_URL,
    remote_debugging_port: int | None = None,
) -> subprocess.Popen[str]:
    if not CHROMIUM_EXE.exists():
        raise FileNotFoundError(f"Chromium was not found at: {CHROMIUM_EXE}")

    CHROMIUM_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    remote_port = remote_debugging_port or find_free_port()

    command = [
        str(CHROMIUM_EXE),
        f"--user-data-dir={CHROMIUM_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        f"--remote-debugging-port={remote_port}",
        url,
    ]
    return subprocess.Popen(command)


def get_browser_tabs(remote_debugging_port: int) -> list[dict]:
    remote_debugging_url = f"http://127.0.0.1:{remote_debugging_port}/json"
    with urlopen(remote_debugging_url, timeout=1.5) as response:
        payload = json.load(response)

    return [tab for tab in payload if tab.get("type") == "page"]


def extract_video_id(url: str) -> str | None:
    parsed = urlparse(url)
    host = parsed.netloc.lower()

    if "youtu.be" in host:
        path = parsed.path.strip("/")
        return path or None

    if "youtube.com" in host:
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        if parsed.path.startswith("/shorts/"):
            return parsed.path.split("/shorts/", 1)[1].split("/", 1)[0]
        if parsed.path.startswith("/live/"):
            return parsed.path.split("/live/", 1)[1].split("/", 1)[0]

    return None


def get_current_video_tab(remote_debugging_port: int) -> VideoTab | None:
    tabs = get_browser_tabs(remote_debugging_port)
    youtube_tabs = []

    for tab in tabs:
        url = tab.get("url", "")
        video_id = extract_video_id(url)
        if video_id:
            youtube_tabs.append(
                VideoTab(
                    video_id=video_id,
                    title=tab.get("title", "").strip() or "Untitled YouTube video",
                    url=build_watch_url(video_id),
                )
            )

    if youtube_tabs:
        return youtube_tabs[0]
    return None


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "unknown"

    total_seconds = int(seconds)
    minutes, remaining_seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{remaining_seconds:02d}"
    return f"{minutes}:{remaining_seconds:02d}"


def format_elapsed(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    return f"{seconds:.1f}s"


def fetch_video_metadata(video_url: str) -> dict:
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(video_url, download=False)
    return info


def download_audio_for_detection(video_url: str, video_id: str) -> Path:
    ensure_storage()
    for stale_file in TEMP_DIR.glob(f"{video_id}.*"):
        stale_file.unlink(missing_ok=True)

    output_template = str(TEMP_DIR / f"{video_id}.%(ext)s")
    options = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio[ext=m4a]/bestaudio[acodec*=mp4a]/bestaudio/best",
        "outtmpl": output_template,
        "noplaylist": True,
        "noprogress": True,
        "overwrites": True,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([video_url])

    downloaded_candidates = [
        path
        for path in TEMP_DIR.glob(f"{video_id}.*")
        if path.is_file()
    ]
    if not downloaded_candidates:
        raise FileNotFoundError(f"No downloaded audio file was found for {video_id}.")

    source_audio = max(downloaded_candidates, key=lambda path: path.stat().st_mtime)
    return source_audio


def parse_key_detection_payload(raw_output: str, source_label: str) -> tuple[str, str, float]:
    try:
        payload = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{source_label} returned invalid JSON: {raw_output.strip()}"
        ) from exc

    key_name = str(payload["key"])
    scale_name = str(payload["scale"]).lower()
    confidence = float(payload["strength"])
    return key_name, scale_name, max(0.0, min(1.0, confidence))


def detect_key_with_native_exe(audio_path: Path) -> tuple[str, str, float]:
    if not ESSENTIA_NATIVE_EXE.exists():
        raise FileNotFoundError(
            f"Native Essentia detector was not found at {ESSENTIA_NATIVE_EXE}."
        )

    try:
        completed = subprocess.run(
            [str(ESSENTIA_NATIVE_EXE), str(audio_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Native Essentia detector could not be started: {ESSENTIA_NATIVE_EXE}"
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        stdout = (exc.stdout or "").strip()
        details = stderr or stdout or f"native detector exited with code {exc.returncode}."
        raise RuntimeError(f"Essentia native detection failed: {details}") from exc

    return parse_key_detection_payload(completed.stdout, "Essentia native detector")


def get_detection_backend_label() -> str:
    if ESSENTIA_NATIVE_EXE.exists():
        return "native detector"
    return "missing detector"


def detect_key_from_audio(audio_path: Path) -> tuple[str, str, float]:
    if ESSENTIA_NATIVE_EXE.exists():
        return detect_key_with_native_exe(audio_path)
    raise FileNotFoundError(
        "No native Windows detector was found. "
        f"Expected {ESSENTIA_NATIVE_EXE}."
    )


class AutotuneApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Autotune Helper")
        self.geometry("760x300")
        self.minsize(720, 280)
        self.resizable(True, True)
        self.attributes("-topmost", True)

        init_db()

        self.url_var = tk.StringVar(value=DEFAULT_URL)
        self.browser_state_var = tk.StringVar(value="Closed")
        self.bridge_state_var = tk.StringVar(value="Offline")
        self.video_title_var = tk.StringVar(value="No YouTube video")
        self.key_var = tk.StringVar(value=KEY_PLACEHOLDER)
        self.applied_key_var = tk.StringVar(value=KEY_PLACEHOLDER)
        self.progress_var = tk.StringVar(value="Idle")
        self.status_var = tk.StringVar(value="Open the browser to start tracking the current YouTube tab.")

        self.browser_process: subprocess.Popen[str] | None = None
        self.remote_debugging_port: int | None = None
        self.current_video_id: str | None = None
        self.current_applied_key: KeyState | None = None
        self.processing_video_id: str | None = None
        self.processing_lock = threading.Lock()
        self.progress_lock = threading.Lock()
        self.progress_video_id: str | None = None
        self.progress_started_at: float | None = None
        self.progress_stage: str = "idle"
        self.progress_stage_started_at: float | None = None
        self.progress_metadata_seconds: float | None = None
        self.progress_download_seconds: float | None = None
        self.progress_detect_seconds: float | None = None
        self.reaper_sync_serial = 0
        self.bridge_seen_online = False
        self.bridge_last_state: str = "offline"

        self._build_ui()
        self._schedule_status_refresh()

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        wrapper = tk.Frame(self, padx=14, pady=14)
        wrapper.grid(row=0, column=0, sticky="nsew")
        wrapper.columnconfigure(0, weight=1)
        wrapper.rowconfigure(2, weight=1)

        top_row = tk.Frame(wrapper)
        top_row.grid(row=0, column=0, sticky="ew")
        top_row.columnconfigure(0, weight=1)

        url_entry = tk.Entry(top_row, textvariable=self.url_var, font=("Segoe UI", 10))
        url_entry.grid(row=0, column=0, sticky="ew")

        controls = tk.Frame(top_row)
        controls.grid(row=0, column=1, sticky="e", padx=(10, 0))

        launch_button = tk.Button(
            controls,
            text="Open Browser",
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=6,
            command=self._on_launch_clicked,
        )
        launch_button.pack(side="left")

        refresh_button = tk.Button(
            controls,
            text="Refresh",
            font=("Segoe UI", 10),
            padx=10,
            pady=6,
            command=self._refresh_browser_details,
        )
        refresh_button.pack(side="left", padx=(10, 0))

        summary_frame = tk.Frame(wrapper, bd=1, relief="solid", padx=10, pady=8)
        summary_frame.grid(row=1, column=0, sticky="ew", pady=(10, 10))
        for column_index in range(4):
            summary_frame.columnconfigure(column_index, weight=1 if column_index in {1, 3} else 0)

        self._build_info_cell(summary_frame, 0, 0, "Browser", self.browser_state_var, wraplength=140)
        self._build_info_cell(summary_frame, 0, 2, "Bridge", self.bridge_state_var, wraplength=260)
        self._build_info_cell(summary_frame, 1, 0, "Detected", self.key_var, wraplength=140)
        self._build_info_cell(summary_frame, 1, 2, "Applied", self.applied_key_var, wraplength=260)

        details_frame = tk.Frame(wrapper, bd=1, relief="solid", padx=10, pady=8)
        details_frame.grid(row=2, column=0, sticky="nsew")
        details_frame.columnconfigure(1, weight=1)

        self._build_info_row(details_frame, 0, "Video", self.video_title_var, wraplength=620)
        self._build_info_row(details_frame, 1, "Progress", self.progress_var, wraplength=620)

        status = tk.Label(
            wrapper,
            textvariable=self.status_var,
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
            wraplength=700,
        )
        status.grid(row=3, column=0, sticky="ew", pady=(10, 0))

    def _build_info_row(
        self,
        parent: tk.Widget,
        row_index: int,
        label: str,
        variable: tk.StringVar,
        wraplength: int = 560,
    ) -> None:
        label_widget = tk.Label(
            parent,
            text=f"{label}:",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        label_widget.grid(row=row_index, column=0, sticky="nw", padx=(0, 14), pady=4)

        value_widget = tk.Label(
            parent,
            textvariable=variable,
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
            wraplength=wraplength,
        )
        value_widget.grid(row=row_index, column=1, sticky="ew", pady=4)

    def _build_info_cell(
        self,
        parent: tk.Widget,
        row_index: int,
        column_index: int,
        label: str,
        variable: tk.StringVar,
        *,
        wraplength: int,
    ) -> None:
        label_widget = tk.Label(
            parent,
            text=f"{label}:",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        label_widget.grid(row=row_index, column=column_index, sticky="w", padx=(0, 8), pady=3)

        value_widget = tk.Label(
            parent,
            textvariable=variable,
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
            wraplength=wraplength,
        )
        value_widget.grid(row=row_index, column=column_index + 1, sticky="ew", pady=3)

    def _on_launch_clicked(self) -> None:
        url = self.url_var.get().strip() or DEFAULT_URL
        try:
            self.remote_debugging_port = find_free_port()
            self.browser_state_var.set("Launching")
            self.video_title_var.set("Waiting for browser metadata...")
            self.key_var.set(KEY_PLACEHOLDER)
            self.browser_process = launch_chromium(
                url,
                remote_debugging_port=self.remote_debugging_port,
            )
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"Launch failed: {exc}")
            messagebox.showerror("Failed to open browser", str(exc))
            return

        self.status_var.set("Browser opened. Waiting for a YouTube video tab.")
        self._refresh_browser_details()

    def _schedule_status_refresh(self) -> None:
        self._refresh_browser_details()
        self._refresh_progress_display()
        self._refresh_bridge_status()
        self.after(POLL_INTERVAL_MS, self._schedule_status_refresh)

    def _refresh_bridge_status(self) -> None:
        state = read_last_state()
        if state is not None and state.bridge_running and is_recent_bridge_timestamp(state.updated_at):
            self.bridge_seen_online = True
            self.bridge_last_state = "online"
            details = ["Online"]
            if state.track_name:
                details.append(state.track_name)
            if state.fx_name:
                details.append(state.fx_name.replace("VST3: ", ""))
            self.bridge_state_var.set(" | ".join(details))
            return

        if self.bridge_seen_online:
            self.bridge_last_state = "offline"
        self.bridge_state_var.set("Offline")

    def _refresh_browser_details(self) -> None:
        browser_open = self._is_browser_open()
        self.browser_state_var.set("Connected" if browser_open else "Closed")

        if not browser_open:
            self.current_video_id = None
            self.video_title_var.set("No YouTube video")
            self.key_var.set(KEY_PLACEHOLDER)
            self.progress_var.set("Idle")
            self.applied_key_var.set(
                self.current_applied_key.label if self.current_applied_key else KEY_PLACEHOLDER
            )
            self.status_var.set("Open the browser to start tracking the current YouTube tab.")
            return

        try:
            current_video = get_current_video_tab(self._require_debug_port())
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            self.video_title_var.set("Waiting for browser metadata...")
            self.key_var.set(KEY_PLACEHOLDER)
            self.progress_var.set("Waiting for browser metadata...")
            self.status_var.set(f"Browser is open but metadata is not ready yet: {exc}")
            return

        if current_video is None:
            self.current_video_id = None
            self.video_title_var.set("No YouTube video")
            self.key_var.set(KEY_PLACEHOLDER)
            self.progress_var.set("Idle")
            self.status_var.set("Browser is open. Open a YouTube watch page to detect key.")
            return

        self.video_title_var.set(current_video.title)

        if current_video.video_id == self.current_video_id:
            return

        self.current_video_id = current_video.video_id
        self.key_var.set(KEY_PLACEHOLDER)
        self.progress_var.set("Checking cache...")
        cached = get_cached_key(current_video.video_id)
        if cached is not None:
            target_key = KeyState(cached.key_name, cached.scale_name)
            self.key_var.set(target_key.label)
            self.progress_var.set("Loaded from video cache")
            self._apply_target_key_if_changed(
                target_key=target_key,
                source=f"cache for this video (confidence {cached.confidence:.2f})",
            )
            return

        signature_cache = get_cached_key_by_signature(
            normalize_song_signature(current_video.title)
        )
        if signature_cache is not None:
            target_key = KeyState(signature_cache.key_name, signature_cache.scale_name)
            self.key_var.set(target_key.label)
            self.progress_var.set("Loaded from song-level cache")
            self._apply_target_key_if_changed(
                target_key=target_key,
                source=f"song-level cache matched by title signature (confidence {signature_cache.confidence:.2f})",
            )
            return

        self.status_var.set("Video changed. Checking duration and preparing key detection...")
        self._start_detection_if_needed(current_video)

    def _start_detection_if_needed(self, video: VideoTab) -> None:
        with self.processing_lock:
            if self.processing_video_id == video.video_id:
                return
            self.processing_video_id = video.video_id

        worker = threading.Thread(
            target=self._detect_and_cache_video_key,
            args=(video,),
            daemon=True,
        )
        worker.start()

    def _detect_and_cache_video_key(self, video: VideoTab) -> None:
        audio_path: Path | None = None
        detection_started_at = time.perf_counter()
        self._start_progress(video.video_id, detection_started_at)
        try:
            self._advance_progress(video.video_id, "metadata")
            self._set_status_async("Reading video metadata...")
            metadata = fetch_video_metadata(video.url)
            metadata_finished_at = time.perf_counter()
            self._mark_stage_complete(
                video.video_id,
                "metadata",
                metadata_finished_at - detection_started_at,
            )
            duration = metadata.get("duration")
            if duration is None:
                self._set_status_async("This video has no duration metadata, so key detection was skipped.")
                self._finish_progress(video.video_id, "Skipped: no duration metadata")
                return

            if int(duration) > MAX_DURATION_SECONDS:
                self._set_status_async(
                    f"Skipped detection because video length is {format_duration(duration)} and the limit is 10:00."
                )
                self._finish_progress(video.video_id, "Skipped: video exceeds 10:00 limit")
                return

            download_started_at = time.perf_counter()
            self._advance_progress(video.video_id, "download")
            self._set_status_async(
                f"Video length {format_duration(duration)}. Downloading audio for key detection..."
            )
            audio_path = download_audio_for_detection(video.url, video.video_id)
            download_finished_at = time.perf_counter()
            self._mark_stage_complete(
                video.video_id,
                "download",
                download_finished_at - download_started_at,
            )
            self._advance_progress(video.video_id, "detect")
            self._set_status_async(
                f"Audio downloaded. Detecting key with {get_detection_backend_label()}..."
            )
            key_name, scale_name, confidence = detect_key_from_audio(audio_path)
            detect_finished_at = time.perf_counter()
            self._mark_stage_complete(
                video.video_id,
                "detect",
                detect_finished_at - download_finished_at,
            )
            total_seconds = detect_finished_at - detection_started_at
            save_cached_key(
                video_id=video.video_id,
                title=video.title,
                key_name=key_name,
                scale_name=scale_name,
                confidence=confidence,
            )
            self._finish_progress(
                video.video_id,
                f"Done in {format_elapsed(total_seconds)}",
            )
            self.after(
                0,
                lambda: self._apply_detected_key_to_ui(
                    video.video_id,
                    key_name,
                    scale_name,
                    confidence,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            self._finish_progress(video.video_id, f"Failed: {exc}")
            self._set_status_async(f"Key detection failed: {exc}")
        finally:
            if audio_path is not None and audio_path.exists():
                audio_path.unlink(missing_ok=True)

            with self.processing_lock:
                if self.processing_video_id == video.video_id:
                    self.processing_video_id = None

    def _apply_detected_key_to_ui(
        self,
        video_id: str,
        key_name: str,
        scale_name: str,
        confidence: float,
    ) -> None:
        if self.current_video_id != video_id:
            return

        target_key = KeyState(key_name, scale_name)
        self.key_var.set(target_key.label)
        self._apply_target_key_if_changed(
            target_key=target_key,
            source=f"detection result cached in SQLite (confidence {confidence:.2f})",
        )

    def _set_status_async(self, text: str) -> None:
        self.after(0, lambda: self.status_var.set(text))

    def _start_progress(self, video_id: str, started_at: float) -> None:
        with self.progress_lock:
            self.progress_video_id = video_id
            self.progress_started_at = started_at
            self.progress_stage = "queued"
            self.progress_stage_started_at = started_at
            self.progress_metadata_seconds = None
            self.progress_download_seconds = None
            self.progress_detect_seconds = None

    def _advance_progress(self, video_id: str, stage: str) -> None:
        with self.progress_lock:
            if self.progress_video_id != video_id:
                return
            self.progress_stage = stage
            self.progress_stage_started_at = time.perf_counter()

    def _mark_stage_complete(self, video_id: str, stage: str, elapsed_seconds: float) -> None:
        with self.progress_lock:
            if self.progress_video_id != video_id:
                return
            if stage == "metadata":
                self.progress_metadata_seconds = elapsed_seconds
            elif stage == "download":
                self.progress_download_seconds = elapsed_seconds
            elif stage == "detect":
                self.progress_detect_seconds = elapsed_seconds

    def _finish_progress(self, video_id: str, final_state: str) -> None:
        with self.progress_lock:
            if self.progress_video_id != video_id:
                return
            self.progress_stage = final_state
            self.progress_stage_started_at = None

    def _refresh_progress_display(self) -> None:
        with self.progress_lock:
            stage = self.progress_stage
            started_at = self.progress_started_at
            stage_started_at = self.progress_stage_started_at
            metadata_seconds = self.progress_metadata_seconds
            download_seconds = self.progress_download_seconds
            detect_seconds = self.progress_detect_seconds

        if started_at is None:
            return

        total_elapsed = time.perf_counter() - started_at
        parts = [
            f"Stage: {stage}",
            f"metadata {format_elapsed(metadata_seconds)}",
            f"download {format_elapsed(download_seconds)}",
            f"detect {format_elapsed(detect_seconds)}",
        ]
        if stage_started_at is not None and stage in {"queued", "metadata", "download", "detect"}:
            parts.append(f"current {format_elapsed(time.perf_counter() - stage_started_at)}")
            parts.append(f"total {format_elapsed(total_elapsed)}")
        elif (
            metadata_seconds is not None
            and download_seconds is not None
            and detect_seconds is not None
        ):
            parts.append(
                f"total {format_elapsed(metadata_seconds + download_seconds + detect_seconds)}"
            )

        self.progress_var.set(" | ".join(parts))

    def _apply_target_key_if_changed(self, target_key: KeyState, source: str) -> None:
        if self.current_applied_key == target_key:
            self.applied_key_var.set(target_key.label)
            self.status_var.set(
                f"Target key matches current applied key, so no change was needed from {source}."
            )
            return

        self.reaper_sync_serial += 1
        sync_serial = self.reaper_sync_serial
        self.applied_key_var.set("Syncing with Reaper...")
        self.status_var.set(
            f"Detected {target_key.label} from {source}. Syncing Auto-Tune in Reaper..."
        )
        worker = threading.Thread(
            target=self._sync_key_to_reaper,
            args=(sync_serial, target_key, source),
            daemon=True,
        )
        worker.start()

    def _sync_key_to_reaper(self, sync_serial: int, target_key: KeyState, source: str) -> None:
        result = sync_target_key(
            target_key.key_name,
            target_key.scale_name,
            source=source,
        )
        self.after(
            0,
            lambda: self._apply_reaper_sync_result(sync_serial, target_key, source, result),
        )

    def _apply_reaper_sync_result(self, sync_serial: int, target_key: KeyState, source: str, result) -> None:
        if sync_serial != self.reaper_sync_serial:
            return

        if result.status != "offline":
            self.bridge_seen_online = True
            self.bridge_last_state = "online"
        else:
            self.bridge_last_state = "offline"
        self._refresh_bridge_status()

        live_key = None
        if result.current_key is not None:
            live_key = KeyState(result.current_key.key_name, result.current_key.scale_name)
            self.current_applied_key = live_key
            self.applied_key_var.set(live_key.label)
            if live_key == target_key:
                self.key_var.set(live_key.label)
        elif self.current_applied_key is not None:
            self.applied_key_var.set(self.current_applied_key.label)
        else:
            self.applied_key_var.set(KEY_PLACEHOLDER)

        if result.status == "applied" and live_key is not None:
            self.status_var.set(
                f"Applied {live_key.label} to Auto-Tune in Reaper from {source}."
            )
            return

        if result.status == "unchanged" and live_key is not None:
            self.status_var.set(
                f"Auto-Tune in Reaper was already set to {live_key.label}; no change needed from {source}."
            )
            return

        details = result.message
        if live_key is not None and live_key != target_key:
            details = f"{details} Reaper currently reports {live_key.label}."
        self.status_var.set(f"Reaper sync did not complete for {target_key.label}: {details}")

    def _is_browser_open(self) -> bool:
        if self.browser_process is not None and self.browser_process.poll() is not None:
            return False

        if self.remote_debugging_port is None:
            return False

        try:
            return bool(get_browser_tabs(self.remote_debugging_port))
        except (URLError, TimeoutError, OSError, json.JSONDecodeError):
            return False

    def _require_debug_port(self) -> int:
        if self.remote_debugging_port is None:
            raise RuntimeError("Chromium has not been launched yet.")
        return self.remote_debugging_port


if __name__ == "__main__":
    try:
        hide_console_window()
        app = AutotuneApp()
        app.mainloop()
    except KeyboardInterrupt:
        sys.exit(0)
