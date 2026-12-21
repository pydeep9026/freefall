"""Freefall / Skydive-style Voice-First Floating Companion for Windows.

Features:
- Real-time streaming STT via Gemini Live WebSocket (gemini-4-live): audio
  streams as you speak so transcripts arrive ~200-500 ms after you pause,
  with automatic fallback to REST gemini-3.5-flash-lite.
- Neural Silero VAD (silero_vad.onnx): ignores room noise/fans/hum and
  detects end-of-speech in 0.48 s.
- Warm in-process Freefall runner (gemini:gemini-3.5-flash-lite @ max_edge=960)
  with pooled HTTP/WebSocket connections and zero subprocess startup delay.
- Permanent Always-On mode:
    * Say "Freefall" or press Ctrl+Shift+Space to turn ON permanently.
    * Say "Freefall stop" or press Ctrl+Shift+Space / Ctrl+Shift+X / Esc x2 to stop.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.wintypes
import io
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import wave
from pathlib import Path

import numpy as np
import onnxruntime as ort
import sounddevice as sd

FREEFALL_DIR = Path(__file__).resolve().parents[3]
WAKE_SCRIPT = Path(__file__).resolve().with_name("wake_listener.ps1")
SILERO_PATH = Path.home() / ".freefall" / "models" / "silero-vad" / "silero_vad.onnx"
SRC_DIR = FREEFALL_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from freefall.act.backend import make_input_backend  # noqa: E402
from freefall.act.executor import Executor  # noqa: E402
from freefall.act.focus import make_front_app  # noqa: E402
from freefall.act.interrupt import UserInputMonitor  # noqa: E402
from freefall.audio.sources import resample  # noqa: E402
from freefall.brain import Brain, BrainConfig  # noqa: E402
from freefall.capture.backends import make_backend  # noqa: E402
from freefall.capture.capturer import Capturer  # noqa: E402
from freefall.capture.displays import cursor_position, pick_display  # noqa: E402
from freefall.capture.gate import ChangeGate  # noqa: E402
from freefall.capture.ring import FrameRing  # noqa: E402
from freefall.clock import SessionClock  # noqa: E402
from freefall.config import load_config  # noqa: E402
from freefall.decide import get_decider  # noqa: E402
from freefall.draw import ALL_DRAW_VERBS  # noqa: E402
from freefall.providers import get_provider  # noqa: E402
from freefall.providers._http import aclose_all, client as http_client  # noqa: E402
from freefall.providers.gemini_live import GeminiLiveSession, LiveSessionConfig  # noqa: E402
from freefall.safety import KillSwitch, SafetyGate  # noqa: E402
from freefall.safety.gate import describe_command  # noqa: E402
from freefall.tasks import TaskStore  # noqa: E402
from freefall.telemetry import Telemetry  # noqa: E402

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
VK_X = 0x58

MOUSE_MOVE_RE = re.compile(r"mouse_move\(([-0-9.]+),([-0-9.]+)\)")
SCROLL_RE = re.compile(r"scroll\(([-0-9.]+),([-0-9.]+)")
SAY_RE = re.compile(r'^\[\s*[0-9.]+\]\s+say:\s+"(.*)"\s*$')
TURN_RE = re.compile(r"^\[\s*[0-9.]+\]\s+turn\s+\d+:")
CMD_RE = re.compile(r"^\[\s*[0-9.]+\]\s+cmd\s+\S+\s+(.+)$")
POST_RE = re.compile(r"^\[\s*[0-9.]+\]\s+(would post|posted):\s+(.+)$")
RESULT_RE = re.compile(r"^\[\s*[0-9.]+\]\s+result:\s+(.+)$")


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def exclude_from_capture(widget: tk.Misc) -> None:
    try:
        widget.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def make_click_through(widget: tk.Misc) -> None:
    try:
        widget.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        )
    except Exception:
        pass


_APP_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("google chrome", "chrome"), ("chrome.exe", "google chrome")),
    (("microsoft edge", "edge"), ("msedge.exe", "microsoft edge")),
    (("firefox",), ("firefox.exe", "firefox")),
    (("anti-gravity", "anti gravity", "antigravity"), ("antigravity.exe", "antigravity")),
    (("spotify",), ("spotify.exe", "spotify")),
    (("task manager", "taskmanager"), ("taskmgr.exe", "task manager")),
    (("file explorer", "explorer"), ("explorer.exe", "file explorer")),
    (("visual studio code", "vs code", "vscode"), ("code.exe", "visual studio code")),
    (("windows terminal", "terminal", "powershell"), ("windowsterminal.exe", "powershell.exe", "cmd.exe")),
    (("notepad",), ("notepad.exe", "notepad")),
    (("settings",), ("systemsettings.exe", "settings")),
    (("discord",), ("discord.exe", "discord")),
    (("slack",), ("slack.exe", "slack")),
    (("microsoft teams", "teams"), ("ms-teams.exe", "teams.exe")),
    (("whatsapp",), ("whatsapp.exe", "whatsapp")),
)

_SKIP_PROCS = frozenset(
    {
        "textinputhost.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
        "startmenuexperiencehost.exe",
        "lockapp.exe",
    }
)


def _list_open_windows() -> list[tuple[int, str, str]]:
    """Return [(hwnd, proc_name, title)] in Z-order for visible top-level user windows."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.user32 and ctypes.windll.kernel32
    try:
        dwmapi = ctypes.windll.dwmapi
    except Exception:
        dwmapi = None
    self_pid = os.getpid()
    windows: list[tuple[int, str, str]] = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def _cb(hwnd: int, _lp: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, 4):  # GW_OWNER
            return True
        ex_style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        if ex_style & 0x00000080:  # WS_EX_TOOLWINDOW
            return True
        if dwmapi is not None and not user32.IsIconic(hwnd):
            cloaked = ctypes.c_int(0)
            if dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0:
                if cloaked.value != 0:
                    return True
        tlen = user32.GetWindowTextLengthW(hwnd)
        if tlen <= 0:
            return True
        tbuf = ctypes.create_unicode_buffer(tlen + 1)
        user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
        title = tbuf.value.strip()
        if not title:
            return True
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == self_pid:
            return True
        proc_name = ""
        hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if hproc:
            try:
                pbuf = ctypes.create_unicode_buffer(512)
                psz = ctypes.wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psz)):
                    proc_name = pbuf.value.rsplit("\\", 1)[-1]
            finally:
                kernel32.CloseHandle(hproc)
        if proc_name.lower() in _SKIP_PROCS:
            return True
        windows.append((int(hwnd), proc_name, title))
        return True

    user32.EnumWindows(_cb, 0)
    return windows


def _match_existing_window(
    task_text: str, windows: list[tuple[int, str, str]]
) -> tuple[int, str, str] | None:
    lower = task_text.lower()
    if re.search(r"\b(new\s+(?:\w+\s+){0,2}(?:tab|window)|incognito|private)\b", lower):
        return None
    if not re.search(r"\b(open|switch(?:\s+to)?|go\s+to|focus|show|bring\s+up|launch)\b", lower):
        return None

    # 1. Alias match (e.g. Chrome, Anti-Gravity, Spotify, Task Manager)
    for keywords, targets in _APP_ALIASES:
        if any(re.search(rf"\b{re.escape(k)}\b", lower) for k in keywords):
            matches = [
                w
                for w in windows
                if w[1].lower() in targets or any(t in w[2].lower() for t in targets if not t.endswith(".exe"))
            ]
            if matches:
                # Prefer a window whose title mentions another target word (e.g. "youtube"), else avoid "New Tab"
                non_new_tab = [w for w in matches if not w[2].lower().startswith("new tab")]
                pool = non_new_tab or matches
                for w in pool:
                    words = [t for t in re.findall(r"[a-z0-9]{4,}", lower) if t not in {"open", "chrome", "edge", "window", "with", "into", "from"}]
                    if any(wd in w[2].lower() for wd in words):
                        return w
                return pool[0]

    # 2. Direct process-stem or title match (e.g. "open youtube", "open steam", "open vlc")
    stop = {"open", "switch", "focus", "show", "bring", "launch", "please", "could", "would", "existing", "window", "already", "with"}
    tokens = [t for t in re.findall(r"[a-z0-9]{4,}", lower) if t not in stop]
    for tok in tokens:
        for w in windows:
            stem = w[1].lower().removesuffix(".exe")
            if tok == stem or (len(tok) >= 4 and tok in w[2].lower()):
                return w

    # 3. Web destination asked without naming the browser -> focus existing browser if running
    if re.search(r"\b(youtube|netflix|gmail|github|chatgpt|reddit|google|amazon)\b|\.(?:com|org|io|net|ai)\b", lower):
        for w in windows:
            if w[1].lower() in ("chrome.exe", "msedge.exe", "firefox.exe"):
                if not w[2].lower().startswith("new tab"):
                    return w
        for w in windows:
            if w[1].lower() in ("chrome.exe", "msedge.exe", "firefox.exe"):
                return w
    return None


def _focus_hwnd(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def list_input_devices() -> list[tuple[int, str]]:
    try:
        hostapis = sd.query_hostapis()
        devs = sd.query_devices()
    except Exception:
        return []
    out: list[tuple[int, str]] = []
    for idx, d in enumerate(devs):
        if int(d.get("max_input_channels", 0)) <= 0:
            continue
        api_name = ""
        try:
            api_name = str(hostapis[int(d["hostapi"])]["name"])
        except Exception:
            pass
        if api_name and api_name not in ("MME", "Windows WASAPI"):
            continue
        name = str(d.get("name", f"Device {idx}")).replace("\r", " ").replace("\n", " ").strip()
        short_api = "WASAPI" if "WASAPI" in api_name else api_name
        out.append((idx, f"{name} ({short_api})"))
    return out


def clean_command_transcript(text: str) -> str:
    text = text.strip().strip('"').strip("'")
    if not text or text.upper() == "EMPTY" or re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", text):
        return ""
    if re.fullmatch(r"(?:hey\s+)?(?:free\s*fall\s+)?stop(?:\s+free\s*fall)?[.!]?", text, re.I):
        return "freefall stop"
    text = re.sub(r"^(?:hey\s+)?free\s*fall[,.:;!\s]+", "", text, flags=re.I).strip()
    return text


class SileroSpeechDetector:
    """Streaming Silero VAD v5 detector (32 ms frames @ 16 kHz)."""

    def __init__(self, model_path: Path = SILERO_PATH) -> None:
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.sr = np.array(16000, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.ctx = np.zeros((1, 64), dtype=np.float32)
        self.buf = np.empty(0, dtype=np.float32)

    def feed_pcm16(self, pcm16: bytes, rate: int) -> float:
        if rate != 16000:
            pcm16 = resample(pcm16, rate, 16000)
        samples = np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        if not len(samples):
            return 0.0
        self.buf = np.concatenate([self.buf, samples])
        max_p = 0.0
        while len(self.buf) >= 512:
            chunk = self.buf[:512][None, :]
            self.buf = self.buf[512:]
            inp = np.concatenate([self.ctx, chunk], axis=1)
            out, self.state = self.sess.run(None, {"input": inp, "state": self.state, "sr": self.sr})
            self.ctx = chunk[:, -64:]
            p = float(out[0, 0])
            if p > max_p:
                max_p = p
        return max_p


def draw_rounded_pill(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    fill: str,
    outline: str = "",
    width: int = 1,
) -> list[int]:
    r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
    d = 2 * r
    ids = [
        canvas.create_oval(x1, y1, x1 + d, y1 + d, fill=fill, outline=""),
        canvas.create_oval(x2 - d, y1, x2, y1 + d, fill=fill, outline=""),
        canvas.create_oval(x1, y2 - d, x1 + d, y2, fill=fill, outline=""),
        canvas.create_oval(x2 - d, y2 - d, x2, y2, fill=fill, outline=""),
        canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline=""),
        canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline=""),
    ]
    if outline:
        ids.extend([
            canvas.create_arc(x1, y1, x1 + d, y1 + d, start=90, extent=90, style=tk.ARC, outline=outline, width=width),
            canvas.create_arc(x2 - d, y1, x2, y1 + d, start=0, extent=90, style=tk.ARC, outline=outline, width=width),
            canvas.create_arc(x2 - d, y2 - d, x2, y2, start=270, extent=90, style=tk.ARC, outline=outline, width=width),
            canvas.create_arc(x1, y2 - d, x1 + d, y2, start=180, extent=90, style=tk.ARC, outline=outline, width=width),
            canvas.create_line(x1 + r, y1, x2 - r, y1, fill=outline, width=width),
            canvas.create_line(x1 + r, y2, x2 - r, y2, fill=outline, width=width),
            canvas.create_line(x1, y1 + r, x1, y2 - r, fill=outline, width=width),
            canvas.create_line(x2, y1 + r, x2, y2 - r, fill=outline, width=width),
        ])
    return ids


def draw_teardrop(
    canvas: tk.Canvas,
    cx: float,
    cy: float,
    size: float,
    fill: str,
    outline: str = "#ffffff",
    highlight: str = "#f6a68d",
) -> None:
    s = size
    pts = [
        cx - 0.92 * s, cy - 0.92 * s,
        cx - 0.10 * s, cy - 0.85 * s,
        cx + 0.65 * s, cy - 0.45 * s,
        cx + 0.92 * s, cy + 0.18 * s,
        cx + 0.62 * s, cy + 0.78 * s,
        cx - 0.05 * s, cy + 0.92 * s,
        cx - 0.68 * s, cy + 0.58 * s,
        cx - 0.88 * s, cy - 0.12 * s,
    ]
    canvas.create_polygon(pts, smooth=True, splinesteps=24, fill=fill, outline=outline, width=2)
    if highlight:
        hpts = [
            cx - 0.46 * s, cy - 0.46 * s,
            cx - 0.05 * s, cy - 0.46 * s,
            cx + 0.30 * s, cy - 0.18 * s,
            cx + 0.25 * s, cy + 0.18 * s,
            cx - 0.18 * s, cy + 0.25 * s,
            cx - 0.44 * s, cy - 0.08 * s,
        ]
        canvas.create_polygon(hpts, smooth=True, splinesteps=16, fill=highlight, outline="")


class WarmBrainRunner:
    """Runs live WebSocket STT + Freefall Brain on one persistent asyncio loop."""

    def __init__(self, events: queue.Queue[tuple[str, object]]) -> None:
        if not os.environ.get("GEMINI_API_KEY"):
            try:
                import winreg

                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                    val, _ = winreg.QueryValueEx(k, "GEMINI_API_KEY")
                    if isinstance(val, str) and val:
                        os.environ["GEMINI_API_KEY"] = val
            except OSError:
                pass
        self.events = events
        self.cfg = load_config()
        self.display = pick_display(self.cfg.display)
        self.backend = make_backend("auto", self.cfg.exclude_bundle_ids)
        self.provider = get_provider(self.cfg.provider, self.cfg)
        self.decider = get_decider("local", self.cfg)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._active_killswitch: KillSwitch | None = None
        self._confirm_future: asyncio.Future[bool] | None = None

        # Streaming STT WebSocket session state (owned by asyncio loop)
        self._stt_session: GeminiLiveSession | None = None
        self._stt_recv_task: asyncio.Task[None] | None = None
        self._stt_parts: list[str] = []
        self._stt_got_text = asyncio.Event() if False else None
        self._stt_last_delta_at = 0.0
        self._stt_connecting = False

        self._thread = threading.Thread(target=self._loop_main, daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def _loop_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def ignore_win_reset(lp, ctx):
            exc = ctx.get("exception")
            if isinstance(exc, ConnectionResetError):
                return
            lp.default_exception_handler(ctx)

        loop.set_exception_handler(ignore_win_reset)
        self._stt_got_text = asyncio.Event()
        self._loop = loop
        self._ready.set()
        loop.run_forever()
        loop.run_until_complete(self._close_live_stt())
        loop.run_until_complete(aclose_all())
        loop.close()

    # ------------------------------------------------- streaming STT over WebSocket
    def begin_live_stt(self) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._open_live_stt(), self._loop)

    def stream_audio_chunk(self, pcm16: bytes, rate: int) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._send_live_audio(pcm16, rate), self._loop)

    def cancel_live_stt(self) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._close_live_stt(), self._loop)

    def submit_voice(self, pcm16: bytes, rate: int, live: bool, no_confirm: bool, offline_stt: bool) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(
            self._handle_voice(pcm16, rate, live, no_confirm, offline_stt),
            self._loop,
        )

    async def _open_live_stt(self) -> None:
        key = self.cfg.api_key("gemini")
        if not key or self._stt_connecting:
            return
        await self._close_live_stt()
        self._stt_connecting = True
        self._stt_parts = []
        self._stt_last_delta_at = 0.0
        if self._stt_got_text is not None:
            self._stt_got_text.clear()
        try:
            def on_in(txt: str) -> None:
                self._stt_parts.append(txt)
                self._stt_last_delta_at = time.monotonic()
                if self._stt_got_text is not None:
                    self._stt_got_text.set()
                cur = clean_command_transcript("".join(self._stt_parts))
                if cur:
                    self.events.put(("partial_tx", cur))

            sess = GeminiLiveSession(
                model="gemini-4-live",
                api_key=key,
                base_url=self.cfg.base_url("gemini"),
                config=LiveSessionConfig(
                    input_audio_transcription=True,
                    silence_duration_ms=200,
                    thinking_level="minimal",
                ),
                system_instruction="Only listen to transcribe user audio. Reply with one dot.",
                on_input_transcription=on_in,
            )
            await sess.connect()
            self._stt_session = sess
            self._stt_recv_task = asyncio.create_task(self._drain_stt(sess))
        except Exception:
            self._stt_session = None
        finally:
            self._stt_connecting = False

    async def _drain_stt(self, sess: GeminiLiveSession) -> None:
        try:
            async for _ in sess.receive_turn():
                pass
        except Exception:
            pass

    async def _send_live_audio(self, pcm16: bytes, rate: int) -> None:
        sess = self._stt_session
        if sess is None:
            return
        if rate != 16000:
            pcm16 = resample(pcm16, rate, 16000)
        try:
            await sess.send_audio(pcm16, sample_rate=16000)
        except Exception:
            pass

    async def _close_live_stt(self) -> None:
        t = self._stt_recv_task
        self._stt_recv_task = None
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except BaseException:
                pass
        sess = self._stt_session
        self._stt_session = None
        if sess is not None:
            try:
                await sess.close()
            except Exception:
                pass

    async def _finish_live_stt(self) -> str:
        sess = self._stt_session
        if sess is None:
            return ""
        try:
            # Small trailing silence helps server VAD finalize last phoneme cleanly
            await sess.send_audio(b"\x00" * 6400, sample_rate=16000)
            await sess.send_audio_end()
            if self._stt_got_text is not None and not self._stt_parts:
                try:
                    await asyncio.wait_for(self._stt_got_text.wait(), timeout=1.6)
                except asyncio.TimeoutError:
                    pass
            # Wait briefly for any trailing transcription delta (quiet for 180 ms)
            deadline = time.monotonic() + 0.9
            while time.monotonic() < deadline:
                if self._stt_parts and (time.monotonic() - self._stt_last_delta_at) >= 0.18:
                    break
                await asyncio.sleep(0.05)
            return clean_command_transcript("".join(self._stt_parts))
        except Exception:
            return ""
        finally:
            await self._close_live_stt()

    async def _transcribe_gemini_pooled(self, pcm16: bytes, rate: int, api_key: str) -> str:
        if rate != 16000:
            pcm16 = resample(pcm16, rate, 16000)
            rate = 16000
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm16)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        base_url = self.cfg.base_url("gemini")
        c = http_client(base_url)
        resp = await c.post(
            f"{base_url}/models/gemini-3.5-flash-lite:generateContent",
            headers={"x-goog-api-key": api_key, "content-type": "application/json"},
            json={
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"inline_data": {"mime_type": "audio/wav", "data": b64}},
                            {
                                "text": (
                                    "Transcribe ONLY the clearly spoken human command in this audio. "
                                    "Return only the spoken command with no quotes or timestamps. "
                                    "If there is only silence, static, or background noise, reply: EMPTY"
                                )
                            },
                        ],
                    }
                ],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": 96,
                    "thinkingConfig": {"thinkingLevel": "minimal"},
                },
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        parts = [
            p.get("text", "")
            for cand in resp.json().get("candidates", [])
            for p in cand.get("content", {}).get("parts", [])
            if p.get("text") and not p.get("thought")
        ]
        return clean_command_transcript("".join(parts))

    async def _handle_voice(self, pcm16: bytes, rate: int, live: bool, no_confirm: bool, offline_stt: bool) -> None:
        t0 = time.perf_counter()
        text = ""
        try:
            key = self.cfg.api_key("gemini")
            if offline_stt or not key:
                await self._close_live_stt()
                from freefall.audio.local_speech import _run

                text = clean_command_transcript(await asyncio.to_thread(_run, "whisper:small", pcm16, rate, ""))
            else:
                text = await self._finish_live_stt()
                if not text:
                    text = await self._transcribe_gemini_pooled(pcm16, rate, key)
        except Exception as exc:
            self.events.put(("stt_err", str(exc)))
            return

        stt_ms = int((time.perf_counter() - t0) * 1000)
        if not text:
            self.events.put(("stt_empty", None))
            return
        if re.fullmatch(r"(?:free\s*fall\s+)?stop(?:\s+free\s*fall)?", text, re.I):
            self.events.put(("wake_stop", None))
            return

        self.events.put(("task_start", (text, stt_ms)))
        await self._run_task(text, live, no_confirm)

    def stop_active(self) -> None:
        if self._active_killswitch is not None:
            self._active_killswitch.trigger("stopped by user")
        if self._loop and self._confirm_future and not self._confirm_future.done():
            self._loop.call_soon_threadsafe(self._confirm_future.set_result, False)

    def resolve_confirm(self, allow: bool) -> None:
        if self._loop and self._confirm_future and not self._confirm_future.done():
            self._loop.call_soon_threadsafe(self._confirm_future.set_result, allow)

    def shutdown(self) -> None:
        self.stop_active()
        self.cancel_live_stt()
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

    async def _run_task(self, task_text: str, live: bool, no_confirm: bool) -> None:
        os.chdir(FREEFALL_DIR)
        clock = SessionClock()
        tele = Telemetry(self.cfg.runs_dir, clock)
        tasks = TaskStore(Path(self.cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
        killswitch = KillSwitch()
        self._active_killswitch = killswitch

        def out(msg: str) -> None:
            self.events.put(("line", f"[{clock.now():7.3f}] {msg}"))

        exec_backend = make_input_backend(live)
        executor = Executor(exec_backend, clock, killswitch, live=live)
        orig_execute = executor.execute
        say_texts: list[str] = []
        saw_answer = False

        def _exec_with_draw(cmd, frame=None):
            nonlocal saw_answer
            res = orig_execute(cmd, frame)
            if cmd.verb == "say" and cmd.args.get("text"):
                say_texts.append(str(cmd.args["text"]).strip())
            if cmd.verb in ALL_DRAW_VERBS:
                if cmd.verb in ("answer", "el_answer"):
                    saw_answer = True
                fw = int(frame.width) if frame is not None else 0
                fh = int(frame.height) if frame is not None else 0
                self.events.put(("draw_cmd", (cmd.verb, dict(cmd.args), fw, fh)))
            return res

        executor.execute = _exec_with_draw  # type: ignore[method-assign]
        loop = asyncio.get_running_loop()

        def capture_lost() -> None:
            killswitch.trigger("screen capture failed")
            loop.call_soon_threadsafe(executor.release_all)

        open_windows = _list_open_windows()
        matched_win = _match_existing_window(task_text, open_windows)
        focused_existing: tuple[int, str, str] | None = None
        if live and matched_win is not None:
            _focus_hwnd(matched_win[0])
            await asyncio.sleep(0.15)
            focused_existing = matched_win
            out(f"focused existing window: {matched_win[1]} ({matched_win[2][:50]})")

        ring = FrameRing(self.cfg.ring_size)
        capturer = Capturer(
            self.backend,
            self.display,
            clock,
            ring,
            fps=self.cfg.fps,
            max_edge=self.cfg.max_edge,
            jpeg_quality=self.cfg.jpeg_quality,
            gate=ChangeGate(self.cfg.change_threshold, self.cfg.heartbeat_s),
            on_capture_lost=capture_lost,
        )
        capturer.start()

        async def ui_confirm(cmd, verdict) -> bool:
            fut: asyncio.Future[bool] = loop.create_future()
            self._confirm_future = fut
            prompt = f"{describe_command(cmd)} ({verdict.reason})"
            self.events.put(("confirm", prompt))
            try:
                return await asyncio.wait_for(fut, timeout=45.0)
            except asyncio.TimeoutError:
                return False
            finally:
                self._confirm_future = None

        gate = SafetyGate(
            self.decider,
            threshold=self.cfg.risk_threshold,
            timeout_s=self.cfg.risk_timeout_s,
            mode=self.cfg.risk_check,
            confirm=ui_confirm,
            live=live,
            confirmations=self.cfg.confirmations and not no_confirm,
            fast_path=self.cfg.risk_fast_path,
        )

        def _make_brain(prov) -> Brain:
            b = Brain(
                provider=prov,
                decider=self.decider,
                ring=ring,
                executor=executor,
                gate=gate,
                clock=clock,
                telemetry=tele,
                tasks=tasks,
                killswitch=killswitch,
                printer=out,
                cursor=cursor_position,
                ax_chain=None,
                front_app=make_front_app() if live else None,
                config=BrainConfig(
                    max_turns=self.cfg.turns_for("drive" if live else "dry-run"),
                    max_seconds=self.cfg.max_seconds,
                    max_tokens=self.cfg.max_tokens,
                    frames_per_turn=self.cfg.frames_per_turn,
                    app_response_timeout_s=self.cfg.app_response_timeout_s,
                    coordinate_space=self.cfg.coordinate_space,
                    language=self.cfg.stt_language,
                    dry_run=not live,
                    show_events=True,
                ),
            )
            return b

        brain = _make_brain(self.provider)
        executor.user_event_count = lambda: brain.takeovers

        def on_user_input(kind, keycode=None, at=None) -> None:
            loop.call_soon_threadsafe(brain.interrupt, f"user {kind}", keycode, time.monotonic() if at is None else at)

        monitor = UserInputMonitor(
            killswitch,
            on_user_input=on_user_input if live else None,
            on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
        ).start()
        brain.user_idle = monitor.idle_for

        code = 1
        try:
            if live and monitor.error:
                out(f"warning: {monitor.error}")
            request = tasks.add(task_text, activate=True)
            brain.note_task_id = request.id
            run_prompt = task_text
            lower_task = task_text.lower()
            extra_hints: list[str] = []
            draw_intent = any(
                w in lower_task
                for w in ("draw", "sketch", "doodle", "annotate", "highlight", "circle", "arrow")
            )
            explicit_app = any(
                app in lower_task
                for app in ("paint", "mspaint", "photoshop", "figma", "gimp", "krita", "canva", "excalidraw", "whiteboard")
            )
            if draw_intent and not explicit_app:
                extra_hints.append(
                    "[Overlay drawing instructions: Draw directly on the screen overlay using your "
                    "draw commands (stroke, pen, circle, ellipse, line, arrow, box, clear) "
                    "with normalized 0-1000 coordinates. Prefer smooth strokes, circles, ellipses, "
                    "and lines without text labels when sketching pictures or shapes. "
                    "Do NOT ask to open Paint or a drawing app. Compose the full drawing cleanly and finish with `done`.]"
                )
            answer_intent = bool(
                re.search(
                    r"\b(how\s+(?:much|many|long|old|far|fast)|what(?:'s|\s+is|\s+are)?|which|who|where|when|why|"
                    r"check|tell\s+me|find\s+out|count|measure|read|usage|using|status|ram|memory|cpu|disk|"
                    r"battery|temp|temperature|price|weather|time|percent)\b",
                    lower_task,
                )
                or "?" in task_text
            )
            if answer_intent and not (draw_intent and not explicit_app):
                extra_hints.append(
                    "[Overlay answer instructions: Perform any steps needed to get the requested information on screen "
                    "(opening or switching apps if needed), read the exact values from the screenshot, and display the "
                    'full answer clearly on screen using `answer "<clear answer with exact values>"` '
                    'followed by `done "<same concise answer>"`.]'
                )
            if not re.search(r"\b(new\s+(?:\w+\s+){0,2}(?:tab|window)|incognito|private)\b", lower_task):
                if focused_existing is not None:
                    extra_hints.append(
                        f'[Existing window rule: "{focused_existing[2][:60]}" ({focused_existing[1]}) is ALREADY open '
                        "and was just brought to the front. NEVER use `press win` or launch another copy/window of it. "
                        'If opening this app was the whole task, reply `done "Focused existing window."` right away. '
                        "If opening a website or page inside a browser, check the visible tabs at the top first and click "
                        "an existing matching tab instead of opening a new tab (`ctrl+t`).]"
                    )
                elif open_windows and re.search(
                    r"\b(open|switch|go\s+to|focus|show|launch|youtube|netflix|gmail|github|chatgpt|chrome|spotify|antigravity)\b",
                    lower_task,
                ):
                    win_list = ", ".join(f"{w[1]}: {w[2][:32]}" for w in open_windows[:8])
                    extra_hints.append(
                        f"[Existing window & tab rule: Open windows right now: {win_list}. "
                        "If the requested app is already open or visible on the taskbar, click/switch to its existing window "
                        "instead of using `press win` to launch a duplicate instance. Inside a browser, check the visible tab bar "
                        "first and click an existing matching tab instead of pressing `ctrl+t`.]"
                    )
            if extra_hints:
                run_prompt = task_text + "\n\n" + "\n".join(extra_hints)
            result = await brain.run(run_prompt)
            if result.status == "error" and any(
                k in (result.error or "") for k in ("UNAVAILABLE", "high demand", "overloaded", "503")
            ):
                fallback_spec = (
                    "gemini:gemini-3.1-flash-lite"
                    if "3.1-flash-lite" not in getattr(self.provider, "name", "")
                    else self.cfg.provider
                )
                out(f"retrying with {fallback_spec} after transient provider error...")
                await asyncio.sleep(0.4)
                brain = _make_brain(get_provider(fallback_spec, self.cfg))
                brain.user_idle = monitor.idle_for
                brain.note_task_id = request.id
                executor.user_event_count = lambda: brain.takeovers
                result = await brain.run(run_prompt)
            tasks.done(request.id)
            out(f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s): {result.summary}")
            self.events.put(
                (
                    "task_result",
                    (
                        result.status,
                        result.summary or "",
                        answer_intent,
                        saw_answer,
                        say_texts[-1] if say_texts else "",
                    ),
                )
            )
            ok = {"done", "asked", "max_turns"} | ({"unverified"} if not live else set())
            code = 0 if result.status in ok else 1
        except Exception as exc:
            out(f"error: {exc}")
            code = 1
        finally:
            self._active_killswitch = None
            executor.release_all()
            capturer.stop()
            monitor.stop()
            tele.close()
            tasks.close()
        self.events.put(("exit", str(code)))


class TargetOverlay:
    """Click-through flying companion + ring showing where Freefall acts on desktop."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.bg_key = "#010101"
        self.win.configure(bg=self.bg_key)
        self.win.attributes("-transparentcolor", self.bg_key)
        self.win.geometry("240x130+0+0")
        self.canvas = tk.Canvas(self.win, width=240, height=130, bg=self.bg_key, highlightthickness=0)
        self.canvas.pack()
        make_click_through(self.win)
        exclude_from_capture(self.win)
        self.win.withdraw()
        self._hide_after: str | None = None

    def show_at(self, x: float, y: float, label: str, live: bool) -> None:
        cx, cy = int(round(x)), int(round(y))
        w, h = 240, 130
        rx, ry = 54, 46
        left = max(0, cx - rx)
        top = max(0, cy - ry)
        self.win.geometry(f"{w}x{h}+{left}+{top}")
        self.canvas.delete("all")

        ring_color = "#ea6944" if live else "#38bdf8"
        self.canvas.create_oval(rx - 22, ry - 22, rx + 22, ry + 22, outline=ring_color, width=3)
        self.canvas.create_oval(rx - 12, ry - 12, rx + 12, ry + 12, outline="#f5a085", width=1)
        draw_teardrop(self.canvas, rx + 24, ry - 16, 12, fill="#ea6944", highlight="#f6a68d")

        tag = label[:28]
        draw_rounded_pill(self.canvas, rx - 30, ry + 28, rx + 175, ry + 54, 12, fill="#181a20", outline="#2e323d")
        self.canvas.create_text(rx + 72, ry + 41, text=tag, fill="#f8fafc", font=("Segoe UI", 9, "bold"))

        self.win.deiconify()
        self.win.lift()
        if self._hide_after is not None:
            self.root.after_cancel(self._hide_after)
        self._hide_after = self.root.after(1800, self.win.withdraw)


class ScreenDrawOverlay:
    """Full-screen click-through, capture-excluded overlay for Freefall draw commands."""

    _COLOR_MAP: dict[str, str] = {
        "red": "#ef4444",
        "orange": "#f97316",
        "coral": "#ea6944",
        "amber": "#f59e0b",
        "yellow": "#eab308",
        "green": "#22c55e",
        "teal": "#14b8a6",
        "cyan": "#06b6d4",
        "blue": "#3b82f6",
        "indigo": "#6366f1",
        "purple": "#a855f7",
        "magenta": "#ec4899",
        "pink": "#f472b6",
        "white": "#f8fafc",
        "gray": "#94a3b8",
        "grey": "#94a3b8",
        "black": "#0f172a",
    }

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.bg_key = "#010101"
        self.win.configure(bg=self.bg_key)
        self.win.attributes("-transparentcolor", self.bg_key)
        self.sw = max(1, self.root.winfo_screenwidth())
        self.sh = max(1, self.root.winfo_screenheight())
        self.win.geometry(f"{self.sw}x{self.sh}+0+0")
        self.canvas = tk.Canvas(
            self.win,
            width=self.sw,
            height=self.sh,
            bg=self.bg_key,
            highlightthickness=0,
        )
        self.canvas.pack()
        make_click_through(self.win)
        exclude_from_capture(self.win)
        self.win.withdraw()
        self._records: list[dict[str, Any]] = []
        self._ephemeral_after: str | None = None

    def _sync_screen_size(self) -> tuple[int, int]:
        sw = max(1, self.root.winfo_screenwidth())
        sh = max(1, self.root.winfo_screenheight())
        if sw != self.sw or sh != self.sh:
            self.sw, self.sh = sw, sh
            self.win.geometry(f"{sw}x{sh}+0+0")
            self.canvas.configure(width=sw, height=sh)
        return sw, sh

    @classmethod
    def _resolve_color(cls, raw: object, default: str = "#ea6944") -> str:
        if not raw:
            return default
        s = str(raw).strip().lower()
        if s in cls._COLOR_MAP:
            return cls._COLOR_MAP[s]
        if s.startswith("#"):
            hx = s[:7] if len(s) >= 7 else s
            if hx == "#010101":
                return "#0f172a"
            if len(hx) in (4, 7):
                return hx
        return default

    def _cancel_timer(self) -> None:
        if self._ephemeral_after is not None:
            try:
                self.root.after_cancel(self._ephemeral_after)
            except Exception:
                pass
            self._ephemeral_after = None

    def clear(self) -> None:
        self._cancel_timer()
        self._records.clear()
        self.canvas.delete("all")
        self.win.withdraw()

    def _clear_ephemeral(self) -> None:
        self._ephemeral_after = None
        kept: list[dict[str, Any]] = []
        for rec in self._records:
            if rec["keep"]:
                kept.append(rec)
            else:
                for item_id in rec["items"]:
                    self.canvas.delete(item_id)
        self._records = kept
        if not self._records:
            self.win.withdraw()

    def _delete_record(self, rec: dict[str, Any]) -> None:
        for item_id in rec["items"]:
            self.canvas.delete(item_id)

    def _delete_by_id(self, obj_id: str) -> None:
        remaining: list[dict[str, Any]] = []
        for rec in self._records:
            if rec["id"] == obj_id:
                self._delete_record(rec)
            else:
                remaining.append(rec)
        self._records = remaining
        if not self._records:
            self._cancel_timer()
            self.win.withdraw()

    def _erase_box(self, x1: float, y1: float, x2: float, y2: float) -> None:
        remaining: list[dict[str, Any]] = []
        for rec in self._records:
            rx1, ry1, rx2, ry2 = rec["bbox"]
            overlaps = not (rx2 < x1 or rx1 > x2 or ry2 < y1 or ry1 > y2)
            if overlaps:
                self._delete_record(rec)
            else:
                remaining.append(rec)
        self._records = remaining
        if not self._records:
            self._cancel_timer()
            self.win.withdraw()

    def _draw_pill_label(
        self,
        x: float,
        y: float,
        text: str,
        border_color: str,
        *,
        sw: int,
        sh: int,
        anchor_mode: str = "nw",
        font_size: int = 10,
        max_w: int = 380,
    ) -> tuple[list[int], tuple[float, float, float, float]]:
        anchor_tk = {"center": tk.CENTER, "n": tk.N}.get(anchor_mode, tk.NW)
        tid = self.canvas.create_text(
            int(round(x)),
            int(round(y)),
            text=text,
            fill="#f8fafc",
            font=("Segoe UI", font_size, "bold"),
            width=max_w,
            anchor=anchor_tk,
        )
        bx1, by1, bx2, by2 = self.canvas.bbox(tid) or (x, y, x + 60, y + 20)
        pad_x, pad_y = 10, 5
        px1 = max(4.0, bx1 - pad_x)
        py1 = max(4.0, by1 - pad_y)
        px2 = min(float(sw - 4), bx2 + pad_x)
        py2 = min(float(sh - 4), by2 + pad_y)
        dx = px1 - (bx1 - pad_x)
        dy = py1 - (by1 - pad_y)
        if dx or dy:
            self.canvas.move(tid, dx, dy)
            bx1, by1, bx2, by2 = self.canvas.bbox(tid) or (px1, py1, px2, py2)
            px1, py1, px2, py2 = bx1 - pad_x, by1 - pad_y, bx2 + pad_x, by2 + pad_y
        bg_items_before = set(self.canvas.find_all())
        draw_rounded_pill(
            self.canvas,
            px1,
            py1,
            px2,
            py2,
            10,
            fill="#181a20",
            outline=border_color,
        )
        pill_ids = [i for i in self.canvas.find_all() if i not in bg_items_before]
        self.canvas.tag_raise(tid)
        return [*pill_ids, tid], (px1, py1, px2, py2)

    def handle_command(self, verb: str, args: dict[str, Any], frame_w: int, frame_h: int) -> None:
        if verb == "clear":
            self.clear()
            return

        sw, sh = self._sync_screen_size()
        sx = (sw / frame_w) if frame_w > 0 else (sw / 1000.0)
        sy = (sh / frame_h) if frame_h > 0 else (sh / 1000.0)
        sr = min(sx, sy)

        if verb == "erase":
            if "id" in args:
                self._delete_by_id(str(args["id"]))
            elif all(k in args for k in ("x", "y", "w", "h")):
                ex1 = float(args["x"]) * sx
                ey1 = float(args["y"]) * sy
                ex2 = ex1 + float(args["w"]) * sx
                ey2 = ey1 + float(args["h"]) * sy
                self._erase_box(ex1, ey1, ex2, ey2)
            return

        obj_id = str(args["id"]) if args.get("id") is not None else ("answer_card" if verb == "answer" else None)
        if obj_id:
            self._delete_by_id(obj_id)

        keep = bool(args.get("keep", False))
        color = self._resolve_color(args.get("color"), "#ea6944")
        width_raw = args.get("width")
        line_w = max(2, int(round(float(width_raw) * max(1.0, sr * 0.65)))) if width_raw is not None else 4
        items: list[int] = []
        bboxes: list[tuple[float, float, float, float]] = []

        def _add_label(lx: float, ly: float, text: str) -> None:
            l_items, l_box = self._draw_pill_label(lx, max(6.0, ly), text, color, sw=sw, sh=sh, font_size=9)
            items.extend(l_items)
            bboxes.append(l_box)

        if verb in ("box", "highlight", "ellipse"):
            x1 = float(args.get("x", 0)) * sx
            y1 = float(args.get("y", 0)) * sy
            x2 = x1 + max(4.0, float(args.get("w", 20)) * sx)
            y2 = y1 + max(4.0, float(args.get("h", 20)) * sy)
            if verb == "ellipse":
                items.append(self.canvas.create_oval(x1, y1, x2, y2, outline=color, width=line_w))
            elif verb == "highlight":
                items.append(
                    self.canvas.create_rectangle(
                        x1, y1, x2, y2, outline=color, width=max(3, line_w), fill=color, stipple="gray25"
                    )
                )
            else:
                items.append(self.canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=line_w))
            bboxes.append((x1, y1, x2, y2))
            if args.get("label"):
                _add_label(x1, y1 - 28, str(args["label"]))

        elif verb == "circle":
            cx = float(args.get("x", 0)) * sx
            cy = float(args.get("y", 0)) * sy
            rr = max(3.0, float(args.get("r", 12)) * sr)
            items.append(self.canvas.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline=color, width=line_w))
            bboxes.append((cx - rr, cy - rr, cx + rr, cy + rr))
            if args.get("label"):
                _add_label(max(6.0, cx - rr), cy - rr - 28, str(args["label"]))

        elif verb in ("line", "arrow"):
            px1 = float(args.get("x1", 0)) * sx
            py1 = float(args.get("y1", 0)) * sy
            px2 = float(args.get("x2", 0)) * sx
            py2 = float(args.get("y2", 0)) * sy
            kw: dict[str, Any] = {
                "fill": color,
                "width": max(3, line_w) if verb == "arrow" else line_w,
                "capstyle": tk.ROUND,
                "joinstyle": tk.ROUND,
            }
            if verb == "arrow":
                kw["arrow"] = tk.LAST
                kw["arrowshape"] = (14, 18, 6)
            items.append(self.canvas.create_line(px1, py1, px2, py2, **kw))
            bboxes.append((min(px1, px2), min(py1, py2), max(px1, px2), max(py1, py2)))
            if args.get("label"):
                _add_label((px1 + px2) / 2.0, min(py1, py2) - 28, str(args["label"]))

        elif verb == "stroke":
            raw_pts = args.get("pts") or []
            flat: list[float] = []
            xs: list[float] = []
            ys: list[float] = []
            for pt in raw_pts:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    px, py = float(pt[0]) * sx, float(pt[1]) * sy
                    flat.extend((px, py))
                    xs.append(px)
                    ys.append(py)
            if len(flat) >= 4:
                items.append(
                    self.canvas.create_line(
                        *flat,
                        fill=color,
                        width=line_w,
                        smooth=len(xs) >= 3,
                        capstyle=tk.ROUND,
                        joinstyle=tk.ROUND,
                    )
                )
                bboxes.append((min(xs), min(ys), max(xs), max(ys)))
                if args.get("label"):
                    _add_label(xs[0], min(ys) - 28, str(args["label"]))

        elif verb in ("pen", "marker"):
            cur_x = float(args.get("x", 0))
            cur_y = float(args.get("y", 0))
            pts: list[tuple[float, float]] = [(cur_x * sx, cur_y * sy)]
            for step in args.get("moves") or []:
                if isinstance(step, (list, tuple)) and len(step) >= 2:
                    cur_x += float(step[0])
                    cur_y += float(step[1])
                    pts.append((cur_x * sx, cur_y * sy))
            if len(pts) >= 2:
                flat = [coord for p in pts for coord in p]
                stroke_w = max(7, line_w) if (verb == "marker" and width_raw is None) else line_w
                items.append(
                    self.canvas.create_line(
                        *flat,
                        fill=color,
                        width=stroke_w,
                        smooth=len(pts) >= 3,
                        capstyle=tk.ROUND,
                        joinstyle=tk.ROUND,
                    )
                )
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                bboxes.append((min(xs), min(ys), max(xs), max(ys)))
                if args.get("label"):
                    _add_label(xs[0], min(ys) - 28, str(args["label"]))

        elif verb == "step":
            cx = float(args.get("x", 0)) * sx
            cy = float(args.get("y", 0)) * sy
            n = str(args.get("n", 1))
            r = 14.0
            items.append(self.canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=color, outline="#f8fafc", width=2))
            items.append(self.canvas.create_text(cx, cy, text=n, fill="#ffffff", font=("Segoe UI", 10, "bold")))
            bboxes.append((cx - r, cy - r, cx + r, cy + r))
            if args.get("label"):
                _add_label(cx + r + 8, cy - 12, str(args["label"]))

        elif verb in ("label", "text", "card"):
            px = float(args.get("x", 40)) * sx
            py = float(args.get("y", 40)) * sy
            txt = str(args.get("text", "")).strip()
            if txt:
                p_items, p_box = self._draw_pill_label(
                    px,
                    py,
                    txt,
                    color,
                    sw=sw,
                    sh=sh,
                    font_size=10 if verb != "card" else 11,
                    max_w=420 if verb == "card" else 340,
                )
                items.extend(p_items)
                bboxes.append(p_box)

        elif verb == "answer":
            txt = str(args.get("text", "")).strip()
            if txt:
                has_xy = "x" in args and "y" in args
                ax = float(args["x"]) * sx if has_xy else sw / 2.0
                ay = float(args["y"]) * sy if has_xy else 168.0
                p_items, p_box = self._draw_pill_label(
                    ax,
                    ay,
                    txt,
                    color,
                    sw=sw,
                    sh=sh,
                    anchor_mode="nw" if has_xy else "n",
                    font_size=11,
                    max_w=540,
                )
                items.extend(p_items)
                bboxes.append(p_box)

        if not items:
            return

        x1 = min(b[0] for b in bboxes) - line_w
        y1 = min(b[1] for b in bboxes) - line_w
        x2 = max(b[2] for b in bboxes) + line_w
        y2 = max(b[3] for b in bboxes) + line_w
        self._records.append({"id": obj_id, "keep": keep, "items": items, "bbox": (x1, y1, x2, y2)})

        self.win.deiconify()
        self.win.lift()
        if not keep:
            self._cancel_timer()
            fade_ms = 25000 if verb == "answer" else 15000
            self._ephemeral_after = self.root.after(fade_ms, self._clear_ephemeral)


class SkydiveCompanion:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Freefall")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.bg_key = "#010101"
        self.root.configure(bg=self.bg_key)
        self.root.attributes("-transparentcolor", self.bg_key)

        self.W, self.H = 300, 146
        sw = self.root.winfo_screenwidth()
        self.root.geometry(f"{self.W}x{self.H}+{(sw - self.W) // 2}+10")

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H, bg=self.bg_key, highlightthickness=0)
        self.canvas.pack()

        exclude_from_capture(self.root)
        self.overlay = TargetOverlay(self.root)
        self.draw_overlay = ScreenDrawOverlay(self.root)
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.runner = WarmBrainRunner(self.events)
        self.vad = SileroSpeechDetector() if SILERO_PATH.is_file() else None
        self.wake_proc: subprocess.Popen[str] | None = None

        self.live_var = tk.BooleanVar(value=True)
        self.no_confirm_var = tk.BooleanVar(value=True)
        self.wake_enabled_var = tk.BooleanVar(value=True)
        self.offline_stt_var = tk.BooleanVar(value=False)

        self.mic_devices = list_input_devices()
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
        self.mic_map = {lbl: idx for idx, lbl in self.mic_devices}
        default_lbl = next((lbl for idx, lbl in self.mic_devices if idx == default_in), None)
        if default_lbl is None and self.mic_devices:
            default_lbl = self.mic_devices[0][1]
        self.mic_var = tk.StringVar(value=default_lbl or "")

        self.always_on = False
        self.task_active = False
        self.state = "idle"
        self.status_text = 'Say "Freefall"'
        self.sub_text = "Ctrl+Shift+Space: Start/Stop Â· Freefall / Freefall stop"
        self.last_cmd_label = "action"
        self._anim_phase = 0.0
        self._shake_ticks = 0
        self._drag_offset = (0, 0)
        self._dragged = False
        self._hotkey_labels = ("Ctrl+Shift+Space", "Ctrl+Shift+X")

        self.recording = False
        self._rec_stream: sd.RawInputStream | None = None
        self._rec_chunks: list[bytes] = []
        self._rec_rate = 16000
        self._rec_level = 0.0
        self._speech_streak = 0
        self._heard_speech = False
        self._speech_start_idx = 0
        self._quiet_since: float | None = None
        self._streamed_preroll = False
        self._confirm_win: tk.Toplevel | None = None

        self._bind_canvas_events()
        self._build_context_menu()
        self._start_hotkey_thread()
        self._start_wake_listener()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._render()
        self.root.after(40, self._tick)

    def _bind_canvas_events(self) -> None:
        self.canvas.bind("<Button-1>", self._on_left_down)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_left_up)
        self.canvas.bind("<Button-3>", self._show_menu)

    def _build_context_menu(self) -> None:
        self.menu = tk.Menu(self.root, tearoff=0, bg="#181a20", fg="#f8fafc", activebackground="#ea6944")
        self.menu.add_checkbutton(label="Live mode (controls desktop)", variable=self.live_var)
        self.menu.add_checkbutton(label="No prompts (--no-confirm)", variable=self.no_confirm_var)
        self.menu.add_checkbutton(
            label='Wake word ("Freefall" / "Freefall stop")',
            variable=self.wake_enabled_var,
            command=self._sync_wake_listener,
        )
        self.menu.add_checkbutton(label="Offline Whisper STT (slower)", variable=self.offline_stt_var)
        if self.mic_devices:
            mic_menu = tk.Menu(self.menu, tearoff=0, bg="#181a20", fg="#f8fafc", activebackground="#ea6944")
            for _, lbl in self.mic_devices:
                mic_menu.add_radiobutton(label=lbl, variable=self.mic_var, value=lbl)
            self.menu.add_cascade(label="Microphone", menu=mic_menu)
        self.menu.add_separator()
        self.menu.add_command(label="Clear screen drawings", command=lambda: self.draw_overlay.clear())
        self.menu.add_command(label="Toggle Always-On: Ctrl+Shift+Space", state=tk.DISABLED)
        self.menu.add_command(label="Stop immediately: Ctrl+Shift+X / Esc x2", state=tk.DISABLED)
        self.menu.add_separator()
        self.menu.add_command(label="Quit Freefall", command=self.on_close)

    def _show_menu(self, event: tk.Event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _on_left_down(self, event: tk.Event) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())
        self._dragged = False

    def _on_drag(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_offset[0]
        ny = event.y_root - self._drag_offset[1]
        if abs(nx - self.root.winfo_x()) > 3 or abs(ny - self.root.winfo_y()) > 3:
            self._dragged = True
        self.root.geometry(f"+{nx}+{ny}")

    def _on_left_up(self, event: tk.Event) -> None:
        if self._dragged:
            return
        if 198 <= event.x <= 242 and 70 <= event.y <= 108:
            if self.always_on or self.task_active or self.recording:
                self.stop_all()
                return
        self.toggle_always_on()

    def _start_hotkey_thread(self) -> None:
        def run() -> None:
            user32 = ctypes.windll.user32
            ok_talk = bool(user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_SPACE))
            if not ok_talk:
                ok_talk = bool(user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE))
                if ok_talk:
                    self._hotkey_labels = ("Ctrl+Alt+Space", self._hotkey_labels[1])
            ok_stop = bool(user32.RegisterHotKey(None, 2, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_X))
            if not ok_stop:
                ok_stop = bool(user32.RegisterHotKey(None, 2, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_X))
                if ok_stop:
                    self._hotkey_labels = (self._hotkey_labels[0], "Ctrl+Alt+X")
            msg = ctypes.wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1:
                        self.events.put(("hotkey_talk", None))
                    elif msg.wParam == 2:
                        self.events.put(("hotkey_stop", None))
            user32.UnregisterHotKey(None, 1)
            user32.UnregisterHotKey(None, 2)

        threading.Thread(target=run, daemon=True).start()

    def _start_wake_listener(self) -> None:
        if not self.wake_enabled_var.get() or self.wake_proc is not None or not WAKE_SCRIPT.is_file():
            return
        try:
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            self.wake_proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(WAKE_SCRIPT)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                startupinfo=startup,
            )
            threading.Thread(target=self._wake_reader, args=(self.wake_proc,), daemon=True).start()
        except Exception:
            self.wake_proc = None

    def _wake_reader(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if s.startswith("WAKE"):
                self.events.put(("wake_word", None))
            elif s.startswith("STOP"):
                self.events.put(("wake_stop", None))
        self.events.put(("wake_exit", None))

    def _stop_wake_listener(self) -> None:
        p = self.wake_proc
        self.wake_proc = None
        if p is not None and p.poll() is None:
            try:
                if p.stdin:
                    p.stdin.write("quit\n")
                    p.stdin.flush()
            except Exception:
                pass
            try:
                p.terminate()
            except Exception:
                pass

    def _sync_wake_listener(self) -> None:
        if self.wake_enabled_var.get():
            self._start_wake_listener()
            if self.state == "idle":
                self._set_state("idle", 'Say "Freefall"', f"{self._hotkey_labels[0]}: Start/Stop")
        else:
            self._stop_wake_listener()
            if self.state == "idle":
                self._set_state("idle", "Ready", f"{self._hotkey_labels[0]}: Start/Stop")

    def toggle_always_on(self) -> None:
        if self.always_on or self.recording or self.task_active:
            self.stop_all()
            return
        self.always_on = True
        self._start_mic_recording()

    def start_always_on(self) -> None:
        if self.always_on:
            return
        self.always_on = True
        if not self.recording and not self.task_active:
            self._start_mic_recording()

    def _start_mic_recording(self) -> None:
        dev_idx = self.mic_map.get(self.mic_var.get())
        try:
            rate = 16000
            try:
                sd.check_input_settings(device=dev_idx, samplerate=16000, channels=1, dtype="int16")
            except Exception:
                info = sd.query_devices(dev_idx, "input") if dev_idx is not None else sd.query_devices(kind="input")
                rate = int(round(float(info.get("default_samplerate", 16000))))

            if self.vad is not None:
                self.vad.reset()
            self._rec_chunks = []
            self._rec_rate = rate
            self._rec_level = 0.0
            self._speech_streak = 0
            self._heard_speech = False
            self._speech_start_idx = 0
            self._quiet_since = None
            self._streamed_preroll = False

            if not self.offline_stt_var.get():
                self.runner.begin_live_stt()

            def cb(indata, frames, t, status):
                b = bytes(indata)
                self._rec_chunks.append(b)
                if self.vad is not None:
                    prob = self.vad.feed_pcm16(b, rate)
                    self._rec_level = prob
                    is_speech = prob >= 0.48
                    is_quiet = prob < 0.28
                else:
                    self._rec_level = 0.0
                    is_speech = True
                    is_quiet = False

                if is_speech:
                    self._speech_streak += 1
                    if not self._heard_speech and self._speech_streak >= 2:
                        self._heard_speech = True
                        self._speech_start_idx = max(0, len(self._rec_chunks) - 12)
                        if not self._streamed_preroll and not self.offline_stt_var.get():
                            self._streamed_preroll = True
                            self.runner.stream_audio_chunk(b"".join(self._rec_chunks[self._speech_start_idx :]), rate)
                    elif self._heard_speech and not self.offline_stt_var.get():
                        self.runner.stream_audio_chunk(b, rate)
                    if self._heard_speech:
                        self._quiet_since = None
                else:
                    self._speech_streak = 0
                    if not self._heard_speech:
                        if len(self._rec_chunks) > 28:
                            self._rec_chunks = self._rec_chunks[-14:]
                    else:
                        if not self.offline_stt_var.get():
                            self.runner.stream_audio_chunk(b, rate)
                        if is_quiet and self._quiet_since is None:
                            self._quiet_since = time.monotonic()

            block = 512 if rate == 16000 else max(256, rate // 20)
            self._rec_stream = sd.RawInputStream(
                device=dev_idx,
                samplerate=rate,
                channels=1,
                dtype="int16",
                blocksize=block,
                callback=cb,
            )
            self._rec_stream.start()
        except Exception as exc:
            self.always_on = False
            self.runner.cancel_live_stt()
            self._trigger_error("Mic error", str(exc))
            return

        self.recording = True
        self._set_state("listening", "Listening", 'Always On Â· Say "Freefall stop" to stop')

    def _finish_mic_recording(self, send: bool) -> None:
        if not self.recording:
            return
        self.recording = False
        if self._rec_stream is not None:
            try:
                self._rec_stream.stop()
                self._rec_stream.close()
            except Exception:
                pass
            self._rec_stream = None

        chunks = self._rec_chunks[self._speech_start_idx :] if self._heard_speech else self._rec_chunks
        pcm = b"".join(chunks)
        rate = self._rec_rate
        self._rec_chunks = []

        if not send:
            self.runner.cancel_live_stt()
            return
        if len(pcm) < rate * 2 // 4:
            self.runner.cancel_live_stt()
            if self.always_on:
                self._start_mic_recording()
            return

        self.task_active = True
        self._set_state("transcribing", "Thinking", "Finishing transcript...")
        self.runner.submit_voice(
            pcm,
            rate,
            live=self.live_var.get(),
            no_confirm=self.no_confirm_var.get(),
            offline_stt=self.offline_stt_var.get(),
        )

    def stop_all(self) -> None:
        self.always_on = False
        self.task_active = False
        if self.recording:
            self._finish_mic_recording(send=False)
        else:
            self.runner.cancel_live_stt()
        self.runner.stop_active()
        self._close_confirm()
        self._set_state("idle", 'Say "Freefall"', f"{self._hotkey_labels[0]}: Start/Stop Â· Stopped")

    def _show_confirm(self, prompt: str) -> None:
        self._close_confirm()
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#2e323d")
        exclude_from_capture(win)
        card = tk.Frame(win, bg="#181a20", padx=12, pady=8)
        card.pack(padx=1, pady=1)
        tk.Label(
            card, text=prompt, fg="#fef3c7", bg="#181a20", wraplength=280, justify=tk.LEFT, font=("Segoe UI", 8, "bold")
        ).pack(pady=(0, 6))
        row = tk.Frame(card, bg="#181a20")
        row.pack()
        tk.Button(
            row, text="Allow", command=lambda: self._answer_confirm(True), bg="#16a34a", fg="#fff", relief=tk.FLAT, padx=12
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            row, text="Deny", command=lambda: self._answer_confirm(False), bg="#dc2626", fg="#fff", relief=tk.FLAT, padx=12
        ).pack(side=tk.LEFT, padx=4)
        win.update_idletasks()
        px = self.root.winfo_x() + (self.W - win.winfo_reqwidth()) // 2
        py = self.root.winfo_y() + self.H + 4
        win.geometry(f"+{max(8, px)}+{py}")
        self._confirm_win = win

    def _close_confirm(self) -> None:
        if self._confirm_win is not None:
            try:
                self._confirm_win.destroy()
            except Exception:
                pass
            self._confirm_win = None

    def _answer_confirm(self, allow: bool) -> None:
        self._close_confirm()
        self.runner.resolve_confirm(allow)
        self._set_state("working", "Working", "")

    def _set_state(self, state: str, label: str, sub: str = "") -> None:
        self.state = state
        self.status_text = label
        if sub is not None:
            self.sub_text = sub

    def _trigger_error(self, short: str, sub: str) -> None:
        self._shake_ticks = 10
        self._set_state("error", short[:22], sub[:52])
        self.root.after(2400, self._return_idle_if_unchanged, "error")

    def _return_idle_if_unchanged(self, expected: str) -> None:
        if self.state == expected and not self.recording and not self.task_active and not self.always_on:
            wake_hint = 'Say "Freefall"' if self.wake_enabled_var.get() else "Ready"
            self._set_state("idle", wake_hint, f"{self._hotkey_labels[0]}: Start/Stop")

    def _handle_line(self, line: str) -> None:
        if TURN_RE.match(line):
            self._set_state("thinking", "Thinking", self.sub_text)
        elif m := CMD_RE.match(line):
            self.last_cmd_label = m.group(1).strip()
            self._set_state("working", "Working", self.last_cmd_label[:46])
        elif m := POST_RE.match(line):
            evs = m.group(2)
            live = self.live_var.get()
            if mm := MOUSE_MOVE_RE.search(evs):
                self.overlay.show_at(float(mm.group(1)), float(mm.group(2)), self.last_cmd_label, live)
            elif sm := SCROLL_RE.search(evs):
                self.overlay.show_at(float(sm.group(1)), float(sm.group(2)), self.last_cmd_label, live)
        elif m := SAY_RE.match(line):
            say_msg = m.group(1).strip()
            self.sub_text = say_msg[:54]
            if say_msg:
                self.draw_overlay.handle_command("answer", {"id": "answer_card", "text": say_msg}, 0, 0)
        elif m := RESULT_RE.match(line):
            raw_res = m.group(1).strip()
            summary_part = raw_res.split(": ", 1)[-1].strip() if ": " in raw_res else raw_res
            self.sub_text = summary_part[:54]
        elif "KILL SWITCH: Esc x2" in line:
            self.always_on = False
        elif "interrupted: waiting for the user" in line:
            self._set_state("paused", "Paused", "Waiting for mouse idle...")

    def _render(self) -> None:
        c = self.canvas
        c.delete("all")
        cx = self.W // 2
        cy = 44

        dx = 0
        if self._shake_ticks > 0:
            dx = int(round(6 * math.sin(self._shake_ticks * 1.9)))
            self._shake_ticks -= 1

        if self.state == "listening":
            lvl = self._rec_level
            r1 = 23 + int(lvl * 15 + (2 if self._heard_speech else 0))
            r2 = 33 + int(lvl * 22 + (3 if self._heard_speech else 0))
            c.create_oval(cx + dx - r2, cy - r2, cx + dx + r2, cy + r2, outline="#5b281c", width=3)
            c.create_oval(cx + dx - r1, cy - r1, cx + dx + r1, cy + r1, outline="#a3452c", width=3)

        fill = "#ea6944"
        hi = "#f6a68d"
        if self.state == "paused":
            fill, hi = "#f59e0b", "#fcd34d"
        elif self.state == "error":
            fill, hi = "#e11d48", "#fb7185"
        elif self.state in ("thinking", "transcribing"):
            pulse = 0.5 + 0.5 * math.sin(self._anim_phase * 2.5)
            hi = "#ffffff" if pulse > 0.65 else "#f6a68d"

        draw_teardrop(c, cx + dx, cy, 17, fill=fill, outline="#ffffff", highlight=hi)

        if self.state == "paused":
            c.create_rectangle(cx + dx - 5, cy - 5, cx + dx - 2, cy + 5, fill="#ffffff", outline="")
            c.create_rectangle(cx + dx + 2, cy - 5, cx + dx + 5, cy + 5, fill="#ffffff", outline="")
        elif self.state == "error":
            c.create_text(cx + dx, cy, text="!", fill="#ffffff", font=("Segoe UI", 12, "bold"))
        elif self.state == "done":
            c.create_text(cx + dx, cy + 1, text="âœ“", fill="#ffffff", font=("Segoe UI", 12, "bold"))

        px1, py1, px2, py2 = 64, 72, 236, 108
        draw_rounded_pill(c, px1, py1, px2, py2, 18, fill="#181a20", outline="#2e323d", width=1)

        dot_colors = {
            "idle": "#ea6944",
            "listening": "#ea6944",
            "transcribing": "#a78bfa",
            "thinking": "#ea6944",
            "working": "#ea6944",
            "paused": "#f59e0b",
            "error": "#f43f5e",
            "done": "#22c55e",
        }
        dc = dot_colors.get(self.state, "#ea6944")
        c.create_oval(px1 + 13, py1 + 14, px1 + 21, py1 + 22, fill=dc, outline="")
        c.create_text(
            px1 + 30,
            (py1 + py2) // 2,
            text=self.status_text[:15],
            anchor="w",
            fill="#f8fafc",
            font=("Segoe UI", 10, "bold"),
        )

        bx, by = px2 - 19, (py1 + py2) // 2
        active = self.always_on or self.task_active or self.recording
        c.create_oval(bx - 11, by - 11, bx + 11, by + 11, fill="#e2e8f0" if active else "#2a2e39", outline="")
        if active:
            c.create_rectangle(bx - 4, by - 4, bx + 4, by + 4, fill="#181a20", outline="")
        else:
            c.create_oval(bx - 4, by - 4, bx + 4, by + 4, fill="#ea6944", outline="")

        if self.sub_text:
            draw_rounded_pill(c, 22, 114, 278, 138, 12, fill="#111318", outline="#262934", width=1)
            c.create_text(cx, 126, text=self.sub_text[:46], fill="#94a3b8", font=("Segoe UI", 8))

    def _tick(self) -> None:
        self._anim_phase += 0.16

        # Silero neural speech end: 0.48s of non-speech after hearing speech
        if self.recording and self._heard_speech:
            if self._quiet_since is not None and (time.monotonic() - self._quiet_since) >= 0.48:
                self._finish_mic_recording(send=True)
            elif len(self._rec_chunks) > 400:
                self._finish_mic_recording(send=True)

        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "hotkey_talk":
                    self.toggle_always_on()
                elif kind == "hotkey_stop":
                    self.stop_all()
                elif kind == "wake_word":
                    self.start_always_on()
                elif kind == "wake_stop":
                    self.stop_all()
                elif kind == "wake_exit":
                    self.wake_proc = None
                elif kind == "partial_tx":
                    if self.recording:
                        self.sub_text = f'"{str(payload)[:42]}"'
                elif kind == "stt_empty":
                    self.task_active = False
                    if self.always_on:
                        self._start_mic_recording()
                    else:
                        self._trigger_error("No speech", "Try speaking closer to the mic")
                elif kind == "stt_err":
                    self.task_active = False
                    if self.always_on:
                        self._start_mic_recording()
                    else:
                        self._trigger_error("Speech error", str(payload))
                elif kind == "task_start":
                    text, stt_ms = payload  # type: ignore[misc]
                    self.draw_overlay.handle_command("erase", {"id": "answer_card"}, 0, 0)
                    self._set_state("thinking", "Thinking", f'"{str(text)[:36]}" ({stt_ms} ms)')
                elif kind == "task_result":
                    status, summary, is_question, saw_answer, last_say = payload  # type: ignore[misc]
                    clean_summary = str(summary or "").strip()
                    if clean_summary:
                        self.sub_text = clean_summary[:54]
                    if not saw_answer:
                        card_text = str(last_say or "").strip() or (
                            clean_summary if (is_question and clean_summary and status == "done") else ""
                        )
                        if card_text:
                            self.draw_overlay.handle_command("answer", {"id": "answer_card", "text": card_text}, 0, 0)
                elif kind == "line":
                    self._handle_line(str(payload))
                elif kind == "draw_cmd":
                    verb, args, fw, fh = payload  # type: ignore[misc]
                    self.draw_overlay.handle_command(str(verb), dict(args), int(fw), int(fh))
                elif kind == "confirm":
                    self._set_state("paused", "Confirm?", "Allow or Deny")
                    self._show_confirm(str(payload))
                elif kind == "exit":
                    code = str(payload)
                    self.task_active = False
                    self._close_confirm()
                    if self.always_on:
                        self._set_state(
                            "done" if code == "0" else "listening",
                            "Done" if code == "0" else "Listening",
                            self.sub_text,
                        )
                        self.root.after(450, self._resume_always_on)
                    elif code == "0":
                        self._set_state("done", "Done", self.sub_text)
                        self.root.after(2400, self._return_idle_if_unchanged, "done")
                    else:
                        self._trigger_error(f"Ended ({code})", self.sub_text or "Stopped")
        except queue.Empty:
            pass

        self._render()
        self.root.after(40, self._tick)

    def _resume_always_on(self) -> None:
        if self.always_on and not self.recording and not self.task_active:
            self._start_mic_recording()

    def on_close(self) -> None:
        self._stop_wake_listener()
        self.always_on = False
        if self.recording:
            self._finish_mic_recording(send=False)
        self.runner.shutdown()
        self.root.destroy()


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    SkydiveCompanion(root)
    root.mainloop()


if __name__ == "__main__":
    main()
