# Autotune Helper

Desktop helper that launches the bundled Chromium browser, watches the current YouTube video, detects musical key for videos shorter than 10 minutes, and caches the result in SQLite.

The GUI runs on Windows. Key detection is handled by a native Windows backend executable so the UI does not depend on WSL.
Reaper integration is file-based: the Python app writes bridge requests under `runtime/reaper_bridge`, and a ReaScript running inside Reaper reads those requests and updates Auto-Tune Pro.

## Run

```powershell
python .\app.py
```

## Dependencies

Install Windows-side dependencies:

```powershell
pip install -r .\requirements.txt
```

Preferred native detector path:

```text
vendor/essentia/essentia_detector.exe
```

If that EXE exists, the app uses it automatically for key detection. The contract is:

```text
essentia_detector.exe <audio_path>
```

The detector must print a JSON object to `stdout` with:

```json
{"key":"C","scale":"major","strength":0.91}
```

## Build Native Detector

Install backend build tooling:

```powershell
winget install -e --id Python.Python.3.11
winget install -e --id MSYS2.MSYS2
```

Install the MSYS2 packages used by Essentia and the native wrapper:

```powershell
C:\msys64\usr\bin\pacman.exe -S --noconfirm ^
  mingw-w64-x86_64-gcc ^
  mingw-w64-x86_64-python ^
  mingw-w64-x86_64-pkgconf ^
  mingw-w64-x86_64-fftw ^
  mingw-w64-x86_64-ffmpeg ^
  mingw-w64-x86_64-libsamplerate ^
  mingw-w64-x86_64-taglib ^
  mingw-w64-x86_64-libyaml ^
  mingw-w64-x86_64-eigen3
```

Clone Essentia source into `build/essentia-src`, then build the detector EXE with:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_essentia_backend.ps1
```

That script:

- Rebuilds the Essentia static library from `build/essentia-src`
- Compiles [essentia_detector.cpp](/d:/Autotune/native/essentia_detector.cpp) into `vendor/essentia/essentia_detector.exe`
- Copies the full MinGW DLL dependency closure into `vendor/essentia`

## What It Does

- Opens the bundled browser from `vendor/chrome-win/chrome.exe`
- Tracks the active YouTube watch page from that browser instance
- Reads cached key results from `data/key_cache.db`
- Downloads audio temporarily for uncached videos shorter than 10 minutes
- Runs key detection through `vendor/essentia/essentia_detector.exe`
- Stores the detected key in SQLite
- Sends detected keys to a Reaper bridge and updates the running Auto-Tune Pro instance when needed
- Deletes the temporary audio file after detection

Chromium uses a local profile under `runtime/chromium-profile`.

## Reaper Bridge

Run this ReaScript inside Reaper and leave it running:

```text
scripts/reaper_autotune_bridge.lua
```

Current bridge behavior:

- Watches `runtime/reaper_bridge/request.json`
- Finds `Auto-Tune Pro` on the selected track first, then falls back to all tracks
- Reads the current `Key` and `Modern Scale` parameters from the live plugin instance
- Only writes parameters when the live values differ from the detected key
- Writes the latest bridge response to `runtime/reaper_bridge/response.json` and `runtime/reaper_bridge/state.json`

Current assumptions:

- The plugin is `VST3: Auto-Tune Pro (Antares)`
- `Key` is driven by the `Key` parameter
- Scale sync uses `Modern Scale`
- Supported scales for automatic writes are `chromatic`, `major`, and `minor`

If Auto-Tune in your session uses a different scale enum ordering, adjust the mapping in [reaper_autotune_bridge.lua](/d:/Autotune/scripts/reaper_autotune_bridge.lua).
