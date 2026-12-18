# Freefall Windows Companion UI

<p align="center">
  <img src="../../../assets/freefall-windows-companion.png" alt="Freefall Windows Companion UI: floating Listening pill with voice-reactive rings and live transcript alongside the click-through desktop target overlay." width="560">
</p>

A voice-first, Skydive-style floating companion pill for Windows (`companion.py`), plus a Windows shortcut prompt fix in `src/freefall/brain/prompt.py`.

## Added Features

- **Skydive-style animated companion UI (`companion.py`):**
  - Transparent, draggable, always-on-top dark capsule pill and coral teardrop icon with animated states (`Idle`, voice-reactive `Listening` rings, `Thinking` shimmer, `Working`, `Paused`, `Error` shake, and `Done` checkmark).
  - Excluded from screen capture (`WDA_EXCLUDEFROMCAPTURE`) so Freefall never sees its own UI in screenshots.
  - Click-through desktop target overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`) that displays a ring and teardrop badge at screen coordinates (`mouse_move`, `scroll`).
- **Real-time streaming STT & neural VAD:**
  - Streams `32 ms` audio chunks over a pre-connected `gemini-4-live` WebSocket while you speak (showing live partial transcripts in the pill), with automatic fallback to REST `gemini-3.5-flash-lite` or optional offline `whisper:small`.
  - Uses `silero_vad.onnx` (`onnxruntime` CPU inference) to separate human speech from room noise/fans and detect end-of-speech in `0.48 s`.
- **Permanent Always-On mode, wake words & global hotkeys:**
  - **Wake words (`wake_listener.ps1`):** Compiled C# `System.Speech` listener (with a `DictationGrammar` absorber) running locally with zero API calls — say **`"Freefall"`** to start Always-On mode across commands, and **`"Freefall stop"`** to stop immediately.
  - **Global hotkeys (`RegisterHotKey`):** **`Ctrl + Shift + Space`** toggles Always-On mode on/off; **`Ctrl + Shift + X`** (alongside **`Esc` twice**) stops immediately.
- **Warm in-process Brain runner (`WarmBrainRunner`):**
  - Runs `Capturer`, `Brain`, `Executor`, `UserInputMonitor`, and pooled `httpx.AsyncClient` connections on a persistent `asyncio` loop, avoiding per-command subprocess startup and TLS handshakes.
  - Reads `GEMINI_API_KEY` from the Windows User Registry (`HKCU\Environment`) if launched from a shell without it.
- **Right-click context menu:**
  - Toggle `Live` vs. `Dry-run`, `No prompts` (`--no-confirm`), wake word on/off, offline `whisper:small` STT, and select any Windows `MME` / `WASAPI` input microphone.
- **Windows shortcut prompt fix (`src/freefall/brain/prompt.py`):**
  - Updated `_WINDOWS_SHORTCUTS` to explicitly use `press` (`press win`, `press ctrl+l`, `press ctrl+t`, `press alt+tab`, `press ctrl+o`, `press ctrl+s`, `press ctrl+c`, `press ctrl+v`) so models emit valid command lines instead of bare key names.

## Usage

From the repo root after installing Python extras (`pip install -e ".[voice,local-stt]"`):

```powershell
.\.venv\Scripts\pythonw.exe clients\windows\companion\companion.py
```

Or double-click `launch.cmd`.
