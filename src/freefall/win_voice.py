"""Real-time Windows voice streaming, low-latency STT, instant CN/EN fast-path, and SAPI TTS.

- MicRecorder: 16 kHz mono PCM via sounddevice with live RMS meter, real-time
  partial audio snapshots (so STT runs *while* the user is still speaking), and
  tight micro-pause end-of-speech trigger (0.42s instead of 1.45s).
- LocalWhisperEngine: local-first cached faster-whisper with tuned low-latency
  flags (`vad_filter=False`, `without_timestamps=True`, `beam_size=1`,
  `condition_on_previous_text=False`) and automatic `hf-mirror.com` fallback.
- match_instant_voice_command / execute_instant_voice_command: zero-latency
  local execution for unambiguous short CN/EN desktop commands ("打开计算器",
  "向下滚", "刷新", "关闭标签页", ...) — no LLM round-trip needed.
- WindowsSpeaker: non-blocking native SAPI5 speech synthesis (pywin32).
"""
from __future__ import annotations

import io
import math
import os
import queue
import re
import struct
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from typing import Callable

import httpx

SAMPLE_RATE = 16000
CHANNELS = 1
CHINESE_HINT = "以下是简体中文或英文的Windows电脑操作语音指令，例如打开计算器、打开记事本、打开浏览器、搜索、点击、发送。"
LOCAL_WHISPER_CANDIDATES = ("small", "base", "tiny")


def pcm_to_wav(pcm: bytes, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def pcm_rms_level(pcm: bytes) -> float:
    """Return normalized microphone volume in [0.0, 1.0] for waveform/glow UI."""
    n = len(pcm) // 2
    if n <= 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    mean_sq = sum(s * s for s in samples) / n
    rms = math.sqrt(mean_sq) / 32768.0
    return max(0.0, min(1.0, (rms * 7.5) ** 0.72))


# ------------------------------------------- Zero-Latency CN/EN Instant Actions
@dataclass(frozen=True)
class InstantVoiceAction:
    kind: str  # "open" | "hotkey" | "scroll"
    target: str  # app/folder name, key combo like "control+r", or "up"/"down"
    label: str  # human-friendly description for capsule/timeline


_STRIP_PREFIX = re.compile(r"^(?:请|帮我|麻烦|给我|现在|立刻|马上|快点|嘿|喂|please\s+|hey\s+freefall[\s,]+)+", re.I)
_STRIP_SUFFIX = re.compile(r"(?:吧|啊|呀|哦|呢|一下|一会儿|好了|谢谢|thanks|please)+$", re.I)
_TASK_CONNECTORS = re.compile(
    r"(?:然后|并且|再去|再|并|输入|搜索|查找|查一下|搜一下|写|发给|发送|点击|点一下|登录|下载|买|删|and|then|search|type|click)",
    re.I,
)

_INSTANT_OPEN_MAP: dict[str, tuple[str, str]] = {
    "计算器": ("Calculator", "打开计算器"),
    "calculator": ("Calculator", "打开计算器"),
    "记事本": ("Notepad", "打开记事本"),
    "notepad": ("Notepad", "打开记事本"),
    "浏览器": ("Edge", "打开浏览器"),
    "edge": ("Edge", "打开 Edge 浏览器"),
    "谷歌浏览器": ("Chrome", "打开 Chrome 浏览器"),
    "chrome": ("Chrome", "打开 Chrome 浏览器"),
    "下载": ("Downloads", "打开下载文件夹"),
    "下载文件夹": ("Downloads", "打开下载文件夹"),
    "downloads": ("Downloads", "打开下载文件夹"),
    "桌面": ("Desktop", "打开桌面文件夹"),
    "文档": ("Documents", "打开文档文件夹"),
    "设置": ("Settings", "打开系统设置"),
    "系统设置": ("Settings", "打开系统设置"),
    "settings": ("Settings", "打开系统设置"),
    "资源管理器": ("Explorer", "打开文件资源管理器"),
    "文件管理器": ("Explorer", "打开文件资源管理器"),
    "画图": ("Paint", "打开画图"),
    "任务管理器": ("Task Manager", "打开任务管理器"),
    "截图工具": ("Snipping Tool", "打开截图工具"),
    "终端": ("Windows Terminal", "打开终端"),
}

_INSTANT_HOTKEYS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^(?:刷新|刷新页面|重新加载|refresh|reload)$", re.I), "control+r", "刷新当前页面 (Ctrl+R)"),
    (re.compile(r"^(?:新建标签页?|开个?新标签|new\s+tab)$", re.I), "control+t", "新建标签页 (Ctrl+T)"),
    (re.compile(r"^(?:关闭标签页?|关掉标签页?|close\s+tab)$", re.I), "control+w", "关闭当前标签页 (Ctrl+W)"),
    (re.compile(r"^(?:下一个?标签页?|切换标签页?|next\s+tab)$", re.I), "control+tab", "切换到下一个标签页"),
    (re.compile(r"^(?:上一个?标签页?|previous\s+tab|prev\s+tab)$", re.I), "control+shift+tab", "切换到上一个标签页"),
    (re.compile(r"^(?:返回|后退|上一页|go\s+back|back)$", re.I), "option+left", "返回上一页 (Alt+Left)"),
    (re.compile(r"^(?:前进|下一页|forward)$", re.I), "option+right", "前进下一页 (Alt+Right)"),
    (re.compile(r"^(?:放大|放大一点|zoom\s+in)$", re.I), "control+=", "放大视图 (Ctrl+=)"),
    (re.compile(r"^(?:缩小|缩小一点|zoom\s+out)$", re.I), "control+-", "缩小视图 (Ctrl+-)"),
    (re.compile(r"^(?:复制|copy)$", re.I), "control+c", "复制 (Ctrl+C)"),
    (re.compile(r"^(?:粘贴|paste)$", re.I), "control+v", "粘贴 (Ctrl+V)"),
    (re.compile(r"^(?:撤销|撤回|undo)$", re.I), "control+z", "撤销 (Ctrl+Z)"),
    (re.compile(r"^(?:切换窗口|切换应用|switch\s+app)$", re.I), "option+tab", "切换窗口 (Alt+Tab)"),
    (re.compile(r"^(?:最小化全部|显示桌面|回到桌面|show\s+desktop)$", re.I), "cmd+d", "显示桌面 (Win+D)"),
]

_SCROLL_DOWN_RE = re.compile(r"^(?:向?下滚(?:动)?|往下翻|下翻|滚下去|scroll\s+down)$", re.I)
_SCROLL_UP_RE = re.compile(r"^(?:向?上滚(?:动)?|往上翻|上翻|滚上去|scroll\s+up)$", re.I)
_OPEN_RE = re.compile(r"^(?:打开|启动|开启|open)\s*(?:一个|一下|个|the|my)?\s*(.+)$", re.I)

_STOP_VOICE_RE = re.compile(
    r"^(?:"
    r"(?:停止|关闭|关掉|结束|退出|取消)(?:语音|语音转录|语音识别|转录|识别|监听|聆听|听写|录音|麦克风|收音)"
    r"|关麦|闭麦|别听了|不用听了|不要听了|停止收音"
    r"|stop\s+(?:listening|voice|recording|transcription|transcribing|mic|microphone)"
    r"|turn\s+off\s+(?:voice|mic|microphone)|mute\s+(?:mic|microphone)"
    r")$",
    re.I,
)
_STOP_TASK_RE = re.compile(
    r"^(?:"
    r"(?:停止|取消|终止|打断|中断)(?:任务|执行|操作|当前任务|运行)"
    r"|停一下|别动了|先停一下|先停下"
    r"|stop\s+(?:task|running|action|execution)|cancel\s+(?:task|action)"
    r")$",
    re.I,
)
_STOP_BARE_RE = re.compile(r"^(?:停止|停下|停|结束|stop|quit\s+listening)$", re.I)


def match_voice_stop_command(text: str) -> str | None:
    """Classify an explicit voice stop phrase.

    Returns:
    - "stop_voice": explicitly stop continuous voice transcription / close mic.
    - "stop_task": abort the currently executing task while keeping mic open.
    - "stop_ambiguous": bare "停止"/"停"/"stop" (UI stops active task if busy,
      or stops voice session when idle).
    - None: ordinary user command.
    """
    clean = text.strip().strip("。，,.!?！？；;“”\"'")
    if not clean or len(clean) > 32:
        return None
    clean = _STRIP_PREFIX.sub("", clean).strip()
    clean = re.sub(r"(?:吧|啊|呀|哦|呢|好了|谢谢|thanks|please)+$", "", clean, flags=re.I).strip().strip("。，,.!?！？")
    if not clean:
        return None
    if _STOP_VOICE_RE.match(clean):
        return "stop_voice"
    if _STOP_TASK_RE.match(clean):
        return "stop_task"
    if _STOP_BARE_RE.match(clean):
        return "stop_ambiguous"
    return None


def match_instant_voice_command(text: str) -> InstantVoiceAction | None:
    """Match unambiguous single-step CN/EN voice commands for zero-latency execution.

    Returns None for any multi-step or complex prompt so it routes to DeepSeek.
    """
    clean = text.strip().strip("。，,.!?！？；;“”\"'")
    if not clean or len(clean) > 28:
        return None
    clean = _STRIP_PREFIX.sub("", clean).strip()
    clean = _STRIP_SUFFIX.sub("", clean).strip().strip("。，,.!?！？")
    if not clean:
        return None

    # Any multi-step connector ("打开浏览器并搜索...") must go to DeepSeek!
    if _TASK_CONNECTORS.search(clean):
        return None

    if _SCROLL_DOWN_RE.match(clean):
        return InstantVoiceAction("scroll", "down", "向下滚动页面")
    if _SCROLL_UP_RE.match(clean):
        return InstantVoiceAction("scroll", "up", "向上滚动页面")

    for pat, combo, label in _INSTANT_HOTKEYS:
        if pat.match(clean):
            return InstantVoiceAction("hotkey", combo, label)

    if m := _OPEN_RE.match(clean):
        name = m.group(1).strip().strip("。，,.!?！？")
        key = name.lower()
        if key in _INSTANT_OPEN_MAP:
            target, label = _INSTANT_OPEN_MAP[key]
            return InstantVoiceAction("open", target, label)
    return None


def execute_instant_voice_command(action: InstantVoiceAction, *, dry_run: bool = False) -> str:
    """Execute a matched instant command directly on Windows (no LLM round-trip)."""
    if dry_run:
        return f"[演练] 命中极速指令：{action.label}（{action.kind}:{action.target}）"

    from .act.events import HeldState, plan_events
    from .act.windows import WindowsBackend
    from .commands import parse_line

    backend = WindowsBackend()
    if action.kind == "open":
        backend.open_target(action.target)
        return action.label
    if action.kind == "hotkey":
        cmd = parse_line(f"press {action.target}")
        if cmd is None:
            raise ValueError(f"invalid hotkey {action.target!r}")
        for ev in plan_events(cmd, None, HeldState()):
            backend.post(ev)
        return action.label
    if action.kind == "scroll":
        from .capture.displays_win import cursor_position
        from .act.events import OSEvent

        cx, cy = cursor_position()
        dy = -4 if action.target == "down" else 4
        backend.post(OSEvent("scroll", x=cx, y=cy, dx=0, dy=dy))
        return action.label
    raise ValueError(f"unknown instant action kind {action.kind!r}")


# --------------------------------------------------------- Streaming Recorder
class MicRecorder:
    """Low-latency microphone recorder supporting continuous always-on listening.

    In `continuous=True` mode, the microphone stays open indefinitely (including
    while commands execute) until `stop()` or `cancel()` is explicitly called.
    Natural pauses emit each utterance via `on_utterance` without closing the stream.
    """

    def __init__(
        self,
        *,
        on_level: Callable[[float], None] | None = None,
        on_partial_pcm: Callable[[bytes], None] | None = None,
        on_auto_stop: Callable[[bytes], None] | None = None,
        on_utterance: Callable[[bytes], None] | None = None,
        auto_stop_silence_s: float = 0.95,
        partial_interval_s: float = 0.55,
        speech_threshold: float = 0.08,
        max_seconds: float = 25.0,
    ) -> None:
        self.on_level = on_level
        self.on_partial_pcm = on_partial_pcm
        self.on_auto_stop = on_auto_stop
        self.on_utterance = on_utterance
        self.auto_stop_silence_s = auto_stop_silence_s
        self.partial_interval_s = partial_interval_s
        self.speech_threshold = speech_threshold
        self.max_seconds = max_seconds

        self._stream = None
        self._chunks: list[bytes] = []
        self._preroll: deque[bytes] = deque(maxlen=6)  # ~240ms lead-in so first syllable isn't clipped
        self._lock = threading.Lock()
        self._running = False
        self._continuous = False
        self._started_at = 0.0
        self._utterance_started_at = 0.0
        self._heard_speech = False
        self._speech_bytes = 0
        self._last_voice_at = 0.0
        self._last_partial_at = 0.0
        self._auto_triggered = False

    @property
    def is_recording(self) -> bool:
        return self._running

    @property
    def is_continuous(self) -> bool:
        return self._running and self._continuous

    def _process_chunk(self, raw: bytes, now: float, *, auto_stop: bool, continuous: bool) -> tuple[float, bytes | None, bytes | None, bytes | None]:
        """Process one audio frame. Pure/testable state machine.

        Returns `(level, partial_pcm, utterance_pcm, auto_stop_pcm)`.
        """
        level = pcm_rms_level(raw)
        partial_pcm: bytes | None = None
        utterance_pcm: bytes | None = None
        auto_stop_pcm: bytes | None = None

        with self._lock:
            if not self._running:
                return level, None, None, None

            if continuous:
                if level >= self.speech_threshold:
                    if not self._heard_speech:
                        self._heard_speech = True
                        self._utterance_started_at = now
                        self._chunks = list(self._preroll)
                        self._preroll.clear()
                    self._chunks.append(raw)
                    self._speech_bytes += len(raw)
                    self._last_voice_at = now
                elif self._heard_speech:
                    self._chunks.append(raw)
                else:
                    self._preroll.append(raw)

                enough_speech = self._heard_speech and self._speech_bytes >= int(SAMPLE_RATE * 2 * 0.22)
                silent_for = now - self._last_voice_at
                utt_elapsed = (now - self._utterance_started_at) if self._heard_speech else 0.0

                if enough_speech and (silent_for >= self.auto_stop_silence_s or utt_elapsed >= self.max_seconds):
                    utterance_pcm = b"".join(self._chunks)
                    # Reset utterance buffer ONLY — stream stays open and keeps listening!
                    self._chunks = []
                    self._preroll.clear()
                    self._heard_speech = False
                    self._speech_bytes = 0
                    self._utterance_started_at = 0.0
                    self._last_partial_at = now
                elif (
                    self._heard_speech
                    and not enough_speech
                    and silent_for >= 0.7
                ):
                    # Drop brief non-speech clicks/bumps and keep listening cleanly.
                    self._chunks = []
                    self._heard_speech = False
                    self._speech_bytes = 0
                    self._utterance_started_at = 0.0
                elif (
                    enough_speech
                    and self.on_partial_pcm is not None
                    and (now - self._last_partial_at) >= self.partial_interval_s
                ):
                    self._last_partial_at = now
                    partial_pcm = b"".join(self._chunks)
                return level, partial_pcm, utterance_pcm, None

            # Legacy one-shot mode (continuous=False)
            self._chunks.append(raw)
            if level >= self.speech_threshold:
                self._heard_speech = True
                self._speech_bytes += len(raw)
                self._last_voice_at = now

            elapsed = now - self._started_at
            silent_for = now - self._last_voice_at
            enough_speech = self._heard_speech and self._speech_bytes >= int(SAMPLE_RATE * 2 * 0.16)

            if auto_stop and not self._auto_triggered and (
                elapsed >= self.max_seconds
                or (enough_speech and silent_for >= self.auto_stop_silence_s)
            ):
                self._auto_triggered = True
                self._running = False
                auto_stop_pcm = b"".join(self._chunks)
            elif (
                enough_speech
                and self.on_partial_pcm is not None
                and (now - self._last_partial_at) >= self.partial_interval_s
            ):
                self._last_partial_at = now
                partial_pcm = b"".join(self._chunks)

        return level, partial_pcm, utterance_pcm, auto_stop_pcm

    def start(self, *, auto_stop: bool = False, continuous: bool = True) -> None:
        import sounddevice as sd

        with self._lock:
            if self._running:
                return
            self._chunks = []
            self._preroll.clear()
            self._running = True
            self._continuous = bool(continuous)
            self._started_at = time.monotonic()
            self._utterance_started_at = 0.0
            self._heard_speech = False
            self._speech_bytes = 0
            self._last_voice_at = self._started_at
            self._last_partial_at = self._started_at
            self._auto_triggered = False

        def callback(indata, frames, time_info, status):  # noqa: ARG001
            if not self._running:
                return
            raw = bytes(indata)
            now = time.monotonic()
            level, partial_pcm, utterance_pcm, trigger_pcm = self._process_chunk(
                raw, now, auto_stop=auto_stop, continuous=continuous
            )

            if self.on_level is not None:
                try:
                    self.on_level(level)
                except Exception:
                    pass

            if partial_pcm is not None and self.on_partial_pcm is not None:
                try:
                    self.on_partial_pcm(partial_pcm)
                except Exception:
                    pass

            if utterance_pcm is not None:
                target_cb = self.on_utterance or self.on_auto_stop
                if target_cb is not None:
                    threading.Thread(target=target_cb, args=(utterance_pcm,), daemon=True).start()

            if trigger_pcm is not None and self.on_auto_stop is not None:
                threading.Thread(target=self._finish_auto, args=(trigger_pcm,), daemon=True).start()

        self._stream = sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=int(SAMPLE_RATE * 0.04),
            callback=callback,
        )
        self._stream.start()

    def _finish_auto(self, pcm: bytes) -> None:
        self._close_stream()
        if self.on_level is not None:
            try:
                self.on_level(0.0)
            except Exception:
                pass
        if self.on_auto_stop is not None:
            self.on_auto_stop(pcm)

    def _close_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def stop(self) -> bytes:
        """Stop recording manually and return captured 16-bit mono PCM."""
        with self._lock:
            self._running = False
            pcm = b"".join(self._chunks)
            self._chunks = []
        self._close_stream()
        if self.on_level is not None:
            try:
                self.on_level(0.0)
            except Exception:
                pass
        return pcm

    def cancel(self) -> None:
        with self._lock:
            self._running = False
            self._chunks = []
        self._close_stream()
        if self.on_level is not None:
            try:
                self.on_level(0.0)
            except Exception:
                pass


def find_cached_whisper_model(preferred: str = "base") -> str | None:
    """Return the first locally complete faster-whisper model size, preferring `preferred`."""
    try:
        from faster_whisper import download_model
    except Exception:
        return None
    order = [preferred] + [sz for sz in LOCAL_WHISPER_CANDIDATES if sz != preferred]
    for size in order:
        if not size:
            continue
        try:
            download_model(size, local_files_only=True)
            return size
        except Exception:
            continue
    return None


class LocalWhisperEngine:
    """Low-latency local faster-whisper engine (local-first, hf-mirror fallback, RAM-cached)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._model = None
        self._loaded_size: str | None = None

    def _cpu_threads(self) -> int:
        cores = os.cpu_count() or 8
        return max(4, min(12, cores // 2 if cores >= 16 else cores))

    def _load(self, model_size: str, on_status: Callable[[str], None] | None = None):
        from faster_whisper import WhisperModel

        with self._lock:
            if self._model is not None and self._loaded_size == model_size:
                return self._model

            threads = self._cpu_threads()
            try:
                if on_status:
                    on_status(f"正在从本地缓存加载语音模型 ({model_size})…")
                self._model = WhisperModel(
                    model_size, device="cpu", compute_type="int8", cpu_threads=threads, local_files_only=True
                )
                self._loaded_size = model_size
                return self._model
            except Exception:
                pass

            cached = find_cached_whisper_model(model_size)
            if cached:
                if on_status:
                    on_status(f"自动使用本机已缓存的语音模型 ({cached})…")
                self._model = WhisperModel(
                    cached, device="cpu", compute_type="int8", cpu_threads=threads, local_files_only=True
                )
                self._loaded_size = cached
                return self._model

            if not os.environ.get("HF_ENDPOINT"):
                os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
            if on_status:
                on_status(f"正在下载轻量语音模型 ({model_size})，随时可点停止取消…")
            self._model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=threads)
            self._loaded_size = model_size
            return self._model

    def prewarm_cached(self, preferred: str = "base") -> str | None:
        cached = find_cached_whisper_model(preferred)
        if not cached:
            return None
        self._load(cached)
        return cached

    def transcribe(
        self,
        pcm: bytes,
        *,
        model_size: str = "base",
        language: str = "auto",
        on_status: Callable[[str], None] | None = None,
    ) -> str:
        if len(pcm) < SAMPLE_RATE * 2 * 0.16:
            return ""
        import numpy as np

        model = self._load(model_size, on_status=on_status)

        if on_status:
            on_status("正在极速转写…")
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        lang = None if not language or language == "auto" else language
        with self._infer_lock:
            segments, _info = model.transcribe(
                audio,
                language=lang,
                beam_size=1,
                best_of=1,
                temperature=0.0,
                vad_filter=False,
                without_timestamps=True,
                condition_on_previous_text=False,
                initial_prompt=CHINESE_HINT if lang in (None, "zh") else None,
            )
            return "".join(seg.text for seg in segments).strip()


_LOCAL_WHISPER = LocalWhisperEngine()


def prewarm_local_whisper(preferred: str = "base") -> str | None:
    """Pre-load a locally cached Whisper model into RAM without network access."""
    return _LOCAL_WHISPER.prewarm_cached(preferred)


def transcribe_remote(
    pcm: bytes,
    *,
    base_url: str,
    api_key: str,
    model: str,
    language: str = "auto",
) -> str:
    """Call an OpenAI-compatible /audio/transcriptions endpoint."""
    url = base_url.strip().rstrip("/")
    if not url:
        raise RuntimeError("请填写远程 STT Base URL")
    endpoint = url if url.endswith("/audio/transcriptions") else f"{url}/audio/transcriptions"
    headers = {"authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
    data: dict[str, str] = {"model": model.strip() or "whisper-large-v3-turbo", "response_format": "json"}
    if language and language != "auto":
        data["language"] = language
    resp = httpx.post(
        endpoint,
        headers=headers,
        data=data,
        files={"file": ("voice.wav", pcm_to_wav(pcm), "audio/wav")},
        timeout=30.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"STT HTTP {resp.status_code}: {resp.text[:180]}")
    return str(resp.json().get("text") or "").strip()


def transcribe_audio(
    pcm: bytes,
    *,
    engine: str = "local-whisper",
    whisper_size: str = "base",
    language: str = "auto",
    remote_url: str = "",
    remote_key: str = "",
    remote_model: str = "whisper-large-v3-turbo",
    on_status: Callable[[str], None] | None = None,
) -> str:
    """Dispatch voice PCM to the configured STT backend."""
    if len(pcm) < SAMPLE_RATE * 2 * 0.16:
        return ""
    if engine == "remote-stt":
        if on_status:
            on_status("正在云端极速转写…")
        return transcribe_remote(
            pcm,
            base_url=remote_url,
            api_key=remote_key,
            model=remote_model,
            language=language,
        )
    return _LOCAL_WHISPER.transcribe(
        pcm,
        model_size=whisper_size or "base",
        language=language,
        on_status=on_status,
    )


class WindowsSpeaker:
    """Lightweight non-blocking TTS using Windows native SAPI5 (pywin32)."""

    def __init__(self) -> None:
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._voice = None
        self._started = False
        self._lock = threading.Lock()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            threading.Thread(target=self._worker, name="freefall-tts", daemon=True).start()

    def _worker(self) -> None:
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            voice.Rate = 1
            self._voice = voice
        except Exception:
            return
        while True:
            text = self._queue.get()
            if text is None:
                break
            try:
                voice.Speak(text, 3)
            except Exception:
                pass

    def speak(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        self._ensure_started()
        self._queue.put(clean)

    def stop(self) -> None:
        if self._voice is not None:
            try:
                self._voice.Speak("", 3)
            except Exception:
                pass
