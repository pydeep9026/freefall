# Freefall — Windows Voice Companion UI

<p align="center">
  <img src="assets/freefall-windows-companion.png" alt="Freefall Windows Companion UI: floating Listening pill with voice-reactive rings and live transcript alongside the click-through desktop target overlay." width="560">
</p>

A voice-first, Skydive-style floating companion pill for Windows in [clients/windows/companion/](clients/windows/companion/README.md), paired with a Windows shortcut prompt fix in [src/freefall/brain/prompt.py](src/freefall/brain/prompt.py).

## Features

- **Skydive-style floating pill & states:** Draggable, always-on-top dark capsule pill and coral teardrop icon (`Idle`, voice-reactive `Listening` rings, `Thinking` shimmer, `Working`, `Paused`, `Error` shake, and `Done` checkmark), hidden from screen capture (`WDA_EXCLUDEFROMCAPTURE`).
- **Click-through desktop overlay:** Shows a translucent ring and teardrop badge at screen coordinates (`mouse_move` / `scroll`) while letting mouse input pass through (`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`).
- **Real-time streaming speech-to-text:** Streams `32 ms` audio chunks over a pre-connected `gemini-4-live` WebSocket while you talk (with REST `gemini-3.5-flash-lite` fallback or optional offline `whisper:small`).
- **Neural Silero VAD:** Uses `silero_vad.onnx` via `onnxruntime` to ignore room noise/fans and finalize utterances after `0.48 s` of quiet.
- **Permanent Always-On mode & wake words:** Say `"Freefall"` or press `Ctrl+Shift+Space` to keep Freefall listening across commands back-to-back; say `"Freefall stop"`, press `Ctrl+Shift+Space` again, press `Ctrl+Shift+X`, click `■`, or press `Esc` twice to stop.
- **Warm in-process Brain runner:** Keeps the `asyncio` loop, pooled `httpx` connections, capture backend, and `UserInputMonitor` warm in-process to avoid per-command subprocess startup latency.
- **Right-click quick settings:** Switch between `Live` and `Dry-run`, toggle `--no-confirm` (`No prompts`), toggle wake words or offline STT, and pick your Windows `MME` / `WASAPI` microphone.
- **Windows shortcut prompt fix (`src/freefall/brain/prompt.py`):** Updated `_WINDOWS_SHORTCUTS` so models emit valid `press ctrl+l`, `press ctrl+t`, `press alt+tab`, `press ctrl+o`, `press ctrl+s`, `press ctrl+c`, `press ctrl+v`, and `press win` commands rather than bare key combos.

## Usage

From the repository root after installing Python extras (`pip install -e ".[voice,local-stt]"`):

```powershell
.\.venv\Scripts\pythonw.exe clients\windows\companion\companion.py
# or double-click clients\windows\companion\launch.cmd
```
