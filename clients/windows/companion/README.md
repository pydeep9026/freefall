# Freefall Windows Companion UI

A voice-first floating Skydive-style companion pill for Windows.

## Features
- Floating coral teardrop + dark capsule pill (`companion.py`), excluded from screen capture (`WDA_EXCLUDEFROMCAPTURE`).
- Real-time streaming speech-to-text over `gemini-4-live` WebSocket (with REST fallback and optional offline `whisper:small`).
- Neural Silero VAD (`silero_vad.onnx`) to ignore room noise and detect end-of-speech quickly.
- Always-On voice mode:
  - **Start:** Say `"Freefall"` (via `wake_listener.ps1` / Windows `System.Speech`) or press **`Ctrl + Shift + Space`**.
  - **Stop:** Say `"Freefall stop"`, press **`Ctrl + Shift + Space`** again, press **`Ctrl + Shift + X`**, click **`■`**, or press **`Esc` twice**.
- Click-through desktop target ring showing where Freefall moves, clicks, or scrolls.

## Usage
From the repo root after installing Python extras (`pip install -e ".[voice,local-stt]"`):

```powershell
.\.venv\Scripts\pythonw.exe clients\windows\companion\companion.py
```

Or double-click `launch.cmd`.
