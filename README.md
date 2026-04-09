# Autotune Helper

Desktop helper that launches the bundled Chromium browser, watches the current YouTube video, detects musical key for videos shorter than 10 minutes, and caches the result in SQLite.

The GUI runs on Windows. Key detection prefers a native Windows backend and falls back to `essentia` inside WSL if no native backend is present.

## Run

```powershell
python .\app.py
```

## Dependencies

Install Windows-side dependencies:

```powershell
pip install -r .\requirements.txt
```

Optional native detector path:

```text
vendor/essentia/essentia_detector.exe
```

If that EXE exists, the app uses it automatically for key detection.

There is also a supported native fallback path using the official prebuilt Essentia extractor:

```text
vendor/essentia-prebuilt/streaming_extractor_music.exe
```

Install the WSL-side detector dependency in your default distro:

```powershell
wsl.exe -e sh -lc "python3 -m venv /mnt/c/Users/Quang/Desktop/Autotune/.wsl-venv && /mnt/c/Users/Quang/Desktop/Autotune/.wsl-venv/bin/python -m pip install -r /mnt/c/Users/Quang/Desktop/Autotune/requirements-wsl.txt"
```

## What It Does

- Opens the bundled browser from `vendor/chrome-win/chrome.exe`
- Tracks the active YouTube watch page from that browser instance
- Reads cached key results from `data/key_cache.db`
- Downloads audio temporarily for uncached videos shorter than 10 minutes
- Runs key detection through `vendor/essentia/essentia_detector.exe` when available
- Otherwise uses `vendor/essentia-prebuilt/streaming_extractor_music.exe` when available
- Falls back to `essentia` inside WSL when the native detector is not present
- Stores the detected key in SQLite
- Deletes the temporary audio file after detection

Chromium uses a local profile under `runtime/chromium-profile`.
