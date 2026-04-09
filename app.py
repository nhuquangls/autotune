from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import tkinter as tk
import yt_dlp


PROJECT_ROOT = Path(__file__).resolve().parent
CHROMIUM_EXE = PROJECT_ROOT / "vendor" / "chrome-win" / "chrome.exe"
ESSENTIA_NATIVE_EXE = PROJECT_ROOT / "vendor" / "essentia" / "essentia_detector.exe"
ESSENTIA_PREBUILT_EXTRACTOR_EXE = PROJECT_ROOT / "vendor" / "essentia-prebuilt" / "streaming_extractor_music.exe"
CHROMIUM_PROFILE_DIR = PROJECT_ROOT / "runtime" / "chromium-profile"
DATA_DIR = PROJECT_ROOT / "data"
TEMP_DIR = PROJECT_ROOT / "runtime" / "audio-cache"
DB_PATH = DATA_DIR / "key_cache.db"

DEFAULT_URL = "https://www.youtube.com/"
KEY_PLACEHOLDER = "###"
MAX_DURATION_SECONDS = 600
POLL_INTERVAL_MS = 2000
ESSENTIA_HELPER_SCRIPT = PROJECT_ROOT / "essentia_key_detect.py"
ESSENTIA_SAMPLE_RATE = 22050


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

    @property
    def label(self) -> str:
        return f"{self.key_name} {self.scale_name}"


def build_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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


def convert_windows_path_to_wsl(path: Path) -> str:
    completed = subprocess.run(
        ["wsl.exe", "-e", "wslpath", "-a", str(path.resolve())],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def get_wsl_python_command() -> list[str]:
    return [f"{convert_windows_path_to_wsl(PROJECT_ROOT)}/.wsl-venv/bin/python"]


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


def detect_key_with_prebuilt_extractor(audio_path: Path) -> tuple[str, str, float]:
    if not ESSENTIA_PREBUILT_EXTRACTOR_EXE.exists():
        raise FileNotFoundError(
            f"Prebuilt Essentia extractor was not found at {ESSENTIA_PREBUILT_EXTRACTOR_EXE}."
        )

    output_path = audio_path.with_suffix(f"{audio_path.suffix}.extractor.json")
    output_path.unlink(missing_ok=True)

    try:
        completed = subprocess.run(
            [str(ESSENTIA_PREBUILT_EXTRACTOR_EXE), str(audio_path), str(output_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Prebuilt Essentia extractor could not be started: {ESSENTIA_PREBUILT_EXTRACTOR_EXE}"
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        stdout = (exc.stdout or "").strip()
        details = stderr or stdout or f"prebuilt extractor exited with code {exc.returncode}."
        raise RuntimeError(f"Essentia prebuilt extraction failed: {details}") from exc

    try:
        payload = json.loads(output_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Prebuilt extractor completed but did not create {output_path.name}."
        ) from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Prebuilt extractor output file contained invalid JSON: {output_path}"
        ) from exc
    finally:
        output_path.unlink(missing_ok=True)

    tonal = payload.get("tonal", {})
    try:
        key_name = str(tonal["key_key"])
        scale_name = str(tonal["key_scale"]).lower()
        confidence = float(tonal["key_strength"])
    except (KeyError, TypeError, ValueError) as exc:
        details = (completed.stderr or "").strip() or (completed.stdout or "").strip()
        raise RuntimeError(
            f"Prebuilt extractor did not return tonal key fields. {details}".strip()
        ) from exc

    return key_name, scale_name, max(0.0, min(1.0, confidence))


def detect_key_with_wsl(audio_path: Path) -> tuple[str, str, float]:
    if not ESSENTIA_HELPER_SCRIPT.exists():
        raise FileNotFoundError(
            f"Essentia helper script was not found at {ESSENTIA_HELPER_SCRIPT}."
        )

    helper_path = convert_windows_path_to_wsl(ESSENTIA_HELPER_SCRIPT)
    audio_wsl_path = convert_windows_path_to_wsl(audio_path)
    environment = os.environ.copy()
    environment.setdefault("PYTHONUNBUFFERED", "1")

    try:
        completed = subprocess.run(
            [
                "wsl.exe",
                "-e",
                *get_wsl_python_command(),
                helper_path,
                audio_wsl_path,
                str(ESSENTIA_SAMPLE_RATE),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("WSL was not found on this machine.") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        stdout = (exc.stdout or "").strip()
        details = stderr or stdout or f"WSL exited with code {exc.returncode}."
        raise RuntimeError(f"Essentia detection in WSL failed: {details}") from exc

    return parse_key_detection_payload(completed.stdout, "Essentia WSL helper")


def get_detection_backend_label() -> str:
    if ESSENTIA_NATIVE_EXE.exists():
        return "native detector"
    if ESSENTIA_PREBUILT_EXTRACTOR_EXE.exists():
        return "prebuilt extractor"
    return "WSL detector"


def detect_key_from_audio(audio_path: Path) -> tuple[str, str, float]:
    if ESSENTIA_NATIVE_EXE.exists():
        return detect_key_with_native_exe(audio_path)
    if ESSENTIA_PREBUILT_EXTRACTOR_EXE.exists():
        return detect_key_with_prebuilt_extractor(audio_path)
    return detect_key_with_wsl(audio_path)


class AutotuneApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Autotune Helper")
        self.geometry("760x360")
        self.minsize(760, 360)
        self.resizable(True, True)

        init_db()

        self.url_var = tk.StringVar(value=DEFAULT_URL)
        self.browser_state_var = tk.StringVar(value="Closed")
        self.video_title_var = tk.StringVar(value="No YouTube video")
        self.key_var = tk.StringVar(value=KEY_PLACEHOLDER)
        self.applied_key_var = tk.StringVar(value=KEY_PLACEHOLDER)
        self.progress_var = tk.StringVar(value="Idle")
        self.status_var = tk.StringVar(value="Open Chromium to start tracking the current YouTube tab.")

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

        self._build_ui()
        self._schedule_status_refresh()

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        wrapper = tk.Frame(self, padx=24, pady=24)
        wrapper.grid(row=0, column=0, sticky="nsew")
        wrapper.columnconfigure(1, weight=1)

        header = tk.Label(wrapper, text="Autotune Helper", font=("Segoe UI", 13, "bold"))
        header.grid(row=0, column=0, columnspan=2, sticky="w")

        url_label = tk.Label(wrapper, text="Start URL", font=("Segoe UI", 10, "bold"))
        url_label.grid(row=1, column=0, sticky="w", pady=(14, 6))

        url_entry = tk.Entry(wrapper, textvariable=self.url_var, font=("Segoe UI", 10))
        url_entry.grid(row=2, column=0, columnspan=2, sticky="ew")

        controls = tk.Frame(wrapper)
        controls.grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 18))

        launch_button = tk.Button(
            controls,
            text="Open Chromium",
            font=("Segoe UI", 10, "bold"),
            padx=16,
            pady=8,
            command=self._on_launch_clicked,
        )
        launch_button.pack(side="left")

        refresh_button = tk.Button(
            controls,
            text="Refresh",
            font=("Segoe UI", 10),
            padx=12,
            pady=8,
            command=self._refresh_browser_details,
        )
        refresh_button.pack(side="left", padx=(10, 0))

        info_frame = tk.Frame(wrapper)
        info_frame.grid(row=4, column=0, columnspan=2, sticky="nsew")
        info_frame.columnconfigure(1, weight=1)

        self._build_info_row(info_frame, 0, "Browser", self.browser_state_var)
        self._build_info_row(info_frame, 1, "Video title", self.video_title_var)
        self._build_info_row(info_frame, 2, "Detected key", self.key_var)
        self._build_info_row(info_frame, 3, "Applied key", self.applied_key_var)
        self._build_info_row(info_frame, 4, "Progress", self.progress_var)

        status = tk.Label(
            wrapper,
            textvariable=self.status_var,
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
            wraplength=680,
        )
        status.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(16, 0))

    def _build_info_row(
        self,
        parent: tk.Widget,
        row_index: int,
        label: str,
        variable: tk.StringVar,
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
            wraplength=560,
        )
        value_widget.grid(row=row_index, column=1, sticky="ew", pady=4)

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
            messagebox.showerror("Failed to open Chromium", str(exc))
            return

        self.status_var.set("Chromium opened. Waiting for a YouTube video tab.")
        self._refresh_browser_details()

    def _schedule_status_refresh(self) -> None:
        self._refresh_browser_details()
        self._refresh_progress_display()
        self.after(POLL_INTERVAL_MS, self._schedule_status_refresh)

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
            self.status_var.set("Open Chromium to start tracking the current YouTube tab.")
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
            self.status_var.set("Chromium is open. Open a YouTube watch page to detect key.")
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

        self.current_applied_key = target_key
        self.applied_key_var.set(target_key.label)
        self.status_var.set(
            f"Applied new key {target_key.label} from {source}."
        )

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
        app = AutotuneApp()
        app.mainloop()
    except KeyboardInterrupt:
        sys.exit(0)
