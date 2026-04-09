# Autotune Helper

Desktop helper that launches the bundled Chromium browser, watches the current YouTube video, detects musical key for videos shorter than 10 minutes, and caches the result in SQLite.

## Run

```powershell
python .\app.py
```

## What It Does

- Opens the bundled browser from `vendor/chrome-win/chrome.exe`
- Tracks the active YouTube watch page from that browser instance
- Reads cached key results from `data/key_cache.db`
- Downloads audio temporarily for uncached videos shorter than 10 minutes
- Detects the key and stores it in SQLite
- Deletes the temporary audio file after detection

Chromium uses a local profile under `runtime/chromium-profile`.
