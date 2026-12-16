"""Persistent in-process task runner for the Windows Freefall UI.

Eliminates per-task Python subprocess cold start, keeps the httpx TLS/HTTP
connection pool and cached Windows UIA worker warm across tasks, and runs
capture only while a task is active (0% idle CPU).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .act.backend import make_input_backend
from .act.executor import Executor
from .act.interrupt import UserInputMonitor
from .brain import Brain, BrainConfig, timing_table
from .capture.backends import make_backend
from .capture.capturer import Capturer
from .capture.displays import cursor_position, pick_display
from .capture.gate import ChangeGate
from .capture.ring import FrameRing
from .clock import SessionClock
from .config import Config, load_config, split_spec
from .decide import get_decider
from .providers import _http, get_provider
from .safety import KillSwitch, SafetyGate
from .tasks import TaskStore
from .telemetry import Telemetry
from .win_overlay import OverlayClient
from .win_theme import get_speed_profile, get_vendor, vendor_for_provider_spec
from .win_uia import WindowsPerception


def _key_vendor(spec: str) -> str | None:
    vendor, rest = split_spec(spec)
    if vendor in {"local", "heuristic", "none", "fake", "ollama", "lmstudio", "vllm", "openai-compatible", "chatgpt", "codex"}:
        return None
    if vendor == "structured":
        return _key_vendor(rest)
    return {
        "openai-decisions": "openai",
        "decisions": "openai",
        "claude": "anthropic",
        "google": "gemini",
        "deepseek-thinking": "deepseek",
    }.get(vendor, vendor)


class PersistentWinRunner:
    """Runs Freefall tasks in-process on one persistent asyncio loop thread."""

    def __init__(self, *, overlay_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, name="freefall-win-runner", daemon=True)
        self._loop_thread.start()

        self._lock = threading.Lock()
        self._active_future: asyncio.Future | None = None
        self._killswitch: KillSwitch | None = None
        self._confirm_event: threading.Event | None = None
        self._confirm_answer: bool = False

        # Warm reusable Windows components (created lazily on first run).
        self._perception: WindowsPerception | None = None
        self._capture_backend = None
        self._overlay_client = OverlayClient(local_handler=overlay_handler, auto_spawn=overlay_handler is None)
        self._closed = False

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._active_future is not None and not self._active_future.done()

    def _ensure_warm(self) -> None:
        if self._perception is None:
            self._perception = WindowsPerception()
        if self._capture_backend is None:
            self._capture_backend = make_backend("mss")

    def prewarm(self) -> None:
        """Warm up UIA COM worker and capture backend in the background."""
        if self._closed:
            return
        self._loop.call_soon_threadsafe(self._ensure_warm)

    def resolve_confirm(self, allow: bool) -> None:
        """Called from the Qt UI thread once the user answers a confirmation dialog."""
        with self._lock:
            self._confirm_answer = bool(allow)
            ev = self._confirm_event
        if ev is not None:
            ev.set()

    def stop(self) -> None:
        """Immediately abort the running task and release any held OS input."""
        with self._lock:
            ks = self._killswitch
            fut = self._active_future
            ev = self._confirm_event
            self._confirm_answer = False
        if ks is not None:
            ks.trigger("user stopped")
        if ev is not None:
            ev.set()
        if fut is not None and not fut.done():
            self._loop.call_soon_threadsafe(fut.cancel)

    def start_task(
        self,
        task: str,
        settings: dict[str, Any],
        *,
        on_line: Callable[[str], None],
        on_confirm: Callable[[str], None],
        on_done: Callable[[int], None],
    ) -> bool:
        if self._closed or self.is_running:
            return False
        fut = asyncio.run_coroutine_threadsafe(
            self._execute_task(task, dict(settings), on_line=on_line, on_confirm=on_confirm, on_done=on_done),
            self._loop,
        )
        with self._lock:
            self._active_future = fut
        return True

    def _apply_env(self, settings: dict[str, Any]) -> None:
        provider = str(settings.get("provider") or "deepseek:deepseek-flash").strip()
        vendor_id = str(settings.get("vendor") or vendor_for_provider_spec(provider)).strip().lower()
        vendor = get_vendor(vendor_id)
        api_key = str(settings.get("api_key") or "").strip()
        base_url = str(settings.get("base_url") or "").strip().rstrip("/")

        # Backwards-compatible DeepSeek keys
        ds_key = str(settings.get("deepseek_api_key") or "").strip()
        ds_url = str(settings.get("deepseek_base_url") or "").strip().rstrip("/")
        if vendor_id == "deepseek":
            api_key = api_key or ds_key
            base_url = base_url or ds_url

        if vendor.api_key_env and api_key:
            os.environ[vendor.api_key_env] = api_key
        if base_url:
            os.environ[vendor.base_url_env] = base_url
        if ds_key:
            os.environ["DEEPSEEK_API_KEY"] = ds_key
        if ds_url:
            os.environ["FREEFALL_DEEPSEEK_BASE_URL"] = ds_url

    async def _execute_task(
        self,
        task: str,
        settings: dict[str, Any],
        *,
        on_line: Callable[[str], None],
        on_confirm: Callable[[str], None],
        on_done: Callable[[int], None],
    ) -> None:
        rc = 1
        clock = SessionClock()

        def emit(msg: str) -> None:
            on_line(f"[{clock.now():7.3f}] {msg}\n")

        def emit_raw(msg: str) -> None:
            on_line(msg + "\n")

        capturer: Capturer | None = None
        monitor: UserInputMonitor | None = None
        executor: Executor | None = None
        tele: Telemetry | None = None
        tasks_store: TaskStore | None = None

        try:
            self._apply_env(settings)
            self._ensure_warm()

            profile = get_speed_profile(str(settings.get("speed_profile") or "balanced"))
            provider_spec = str(settings.get("provider") or "deepseek:deepseek-flash").strip()
            if profile.force_thinking and provider_spec.startswith("deepseek:"):
                provider_spec = "deepseek-thinking:" + provider_spec.split(":", 1)[1]
            elif (not profile.force_thinking) and profile.id in ("turbo", "fast") and provider_spec.startswith("deepseek-thinking:"):
                # Turbo / Fast profiles explicitly disable hidden chain-of-thought (saves 8-15s/turn!)
                provider_spec = "deepseek:" + provider_spec.split(":", 1)[1]
            decider_spec = str(settings.get("decider") or "local").strip()
            try:
                max_turns = max(1, min(30, int(settings.get("max_turns") or profile.max_turns)))
            except (TypeError, ValueError):
                max_turns = profile.max_turns
            try:
                max_edge = max(640, min(1920, int(settings.get("max_edge") or profile.max_edge)))
            except (TypeError, ValueError):
                max_edge = profile.max_edge
            perception_mode = str(settings.get("perception") or profile.perception).strip().lower()
            if perception_mode not in ("hybrid", "uia", "vision"):
                perception_mode = profile.perception
            som_overlay = bool(settings.get("som_overlay", profile.som_overlay))
            short_think = bool(settings.get("short_think", profile.short_think))
            aggressive_skip = bool(settings.get("aggressive_skip_image", profile.aggressive_skip_image))
            jpeg_quality = int(settings.get("jpeg_quality") or profile.jpeg_quality)
            live = (not bool(settings.get("debug_dry_run", False))) and str(settings.get("mode") or "live") == "live"
            no_confirm = bool(settings.get("no_confirm", False))

            overrides: dict[str, Any] = {
                "provider": provider_spec,
                "decider": decider_spec,
                "max_turns": max_turns,
                "max_edge": max_edge,
                "fps": 6.0,
                "jpeg_quality": jpeg_quality,
                "app_response_timeout_s": 0.85,
            }
            if settings.get("runs_dir"):
                overrides["runs_dir"] = str(settings["runs_dir"])
            if settings.get("data_dir"):
                overrides["data_dir"] = str(settings["data_dir"])
            cfg: Config = load_config(None, overrides)

            tele = Telemetry(cfg.runs_dir, clock)
            emit(
                f"freefall {__version__} | mode={'LIVE' if live else 'dry-run'} | "
                f"perception={perception_mode} ({cfg.max_edge}px) | session {tele.session_id}"
            )

            provider = get_provider(cfg.provider, cfg)
            kv = _key_vendor(decider_spec)
            if kv is not None and cfg.api_key(kv) is None:
                emit(f"decider {decider_spec}: key missing, using offline 'local' decider")
                decider_spec = "local"
            decider = get_decider(decider_spec, cfg)
            emit(f"provider={provider.name} decider={getattr(decider, 'name', decider_spec)}")
            tele.event(
                "session",
                version=__version__,
                live=live,
                provider=provider.name,
                decider=decider_spec,
                perception=perception_mode,
                runner="persistent",
                config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}},
            )

            display = pick_display(cfg.display)
            ring = FrameRing(cfg.ring_size)
            capturer = Capturer(
                self._capture_backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
            )
            # Grab one frame synchronously (~35ms) before starting the loop so Turn 1 has zero wait.
            capturer.capture_once()
            capturer.start()

            killswitch = KillSwitch()
            with self._lock:
                self._killswitch = killswitch

            exec_backend = make_input_backend(live)
            if hasattr(exec_backend, "_overlay_client"):
                exec_backend._overlay_client = self._overlay_client
            if hasattr(exec_backend, "_preferred_target_hwnd"):
                try:
                    exec_backend._preferred_target_hwnd = int(settings.get("target_hwnd") or 0)
                except (TypeError, ValueError):
                    exec_backend._preferred_target_hwnd = 0
            executor = Executor(exec_backend, clock, killswitch, live=live)

            def ui_confirm(cmd, reason: str) -> bool:
                ev = threading.Event()
                with self._lock:
                    self._confirm_event = ev
                    self._confirm_answer = False
                on_confirm(f"{cmd.raw}\n({reason})")
                ev.wait()
                with self._lock:
                    self._confirm_event = None
                    return self._confirm_answer

            gate = SafetyGate(
                decider,
                threshold=cfg.risk_threshold,
                timeout_s=cfg.risk_timeout_s,
                mode=cfg.risk_check,
                confirm=ui_confirm,
                live=live,
                confirmations=cfg.confirmations and not no_confirm,
            )
            tasks_store = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)

            def _overlay_summary() -> list[str]:
                lines: list[str] = []
                boxes = self._overlay_client.list_summary_lines()
                if boxes:
                    lines.append("Active screen textboxes: " + "; ".join(boxes))
                doodles = self._overlay_client.list_doodle_summary_lines()
                if doodles:
                    lines.append("Active screen doodles: " + "; ".join(doodles[-12:]))
                return lines

            brain = Brain(
                provider=provider,
                decider=decider,
                ring=ring,
                executor=executor,
                gate=gate,
                clock=clock,
                telemetry=tele,
                tasks=tasks_store,
                killswitch=killswitch,
                printer=emit,
                cursor=cursor_position,
                ax_chain=None,
                win_perception=self._perception,
                kick_capture=capturer.kick,
                frontmost_fn=self._perception.frontmost_name if self._perception is not None else None,
                overlay_summary_fn=_overlay_summary,
                config=BrainConfig(
                    max_turns=cfg.max_turns,
                    max_seconds=cfg.max_seconds,
                    max_tokens=cfg.max_tokens,
                    frames_per_turn=cfg.frames_per_turn,
                    app_response_timeout_s=cfg.app_response_timeout_s,
                    coordinate_space=cfg.coordinate_space,
                    dry_run=not live,
                    show_events=True,
                    perception=perception_mode,
                    startup_mouse_grace_s=0.45 if live else 0.0,
                    allow_instant=True,
                    som_overlay=som_overlay,
                    som_jpeg_quality=jpeg_quality,
                    short_think=short_think,
                    aggressive_skip_image=aggressive_skip,
                ),
            )

            loop = asyncio.get_running_loop()

            def _on_killswitch() -> None:
                emit("KILL SWITCH: Esc x2, stopping")
                self.stop()

            monitor = UserInputMonitor(
                killswitch,
                on_user_input=(lambda kind: loop.call_soon_threadsafe(brain.interrupt, f"user {kind}")) if live else None,
                on_kill=lambda: loop.call_soon_threadsafe(_on_killswitch),
            ).start()
            brain.user_idle = monitor.idle_for
            if monitor.error and live:
                emit(f"refusing --live without the input monitor: {monitor.error}")
                rc = 2
                return

            emit(f"task: {task}")
            result = await brain.run(task)

            if result.status == "unverified":
                emit(
                    f"result: unverified after {result.turns} turn(s), {result.commands} command(s); "
                    f"model claimed: {result.summary}"
                )
                if result.error:
                    emit(f"  why: {result.error}")
            else:
                emit(
                    f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
                    + (f": {result.summary}" if result.summary else "")
                    + (f" [{result.error}]" if result.error else "")
                )
            if result.timings:
                emit_raw("\n" + timing_table(result.timings))
            cs = capturer.stats
            emit_raw(
                f"capture: {cs['grabs']} grabs, {cs['kept']} kept, "
                f"last grab {cs['grab_ms']} ms, encode {cs['encode_ms']} ms | log: {tele.path}"
            )
            ok = {"done", "asked", "max_turns"} | ({"unverified"} if not live else set())
            rc = 0 if result.status in ok else 1
        except asyncio.CancelledError:
            emit("result: stopped: cancelled by user")
            rc = 1
        except Exception as exc:
            emit(f"result: error [{type(exc).__name__}: {exc}]")
            rc = 1
        finally:
            if executor is not None:
                try:
                    executor.release_all()
                except Exception:
                    pass
            if capturer is not None:
                # Stop only the background thread; keep MSSBackend warm for next run.
                capturer._stop.set()
                capturer._wake.set()
                if capturer._thread:
                    capturer._thread.join(timeout=1.5)
                    capturer._thread = None
            if monitor is not None:
                try:
                    monitor.stop()
                except Exception:
                    pass
            if tele is not None:
                try:
                    tele.close()
                except Exception:
                    pass
            if tasks_store is not None:
                try:
                    tasks_store.close()
                except Exception:
                    pass
            with self._lock:
                self._killswitch = None
                self._active_future = None
                self._confirm_event = None
            on_done(rc)

    def close(self) -> None:
        self._closed = True
        self.stop()

        async def _shutdown() -> None:
            try:
                await _http.aclose_all()
            except Exception:
                pass
            if self._perception is not None:
                try:
                    self._perception.close()
                except Exception:
                    pass
                self._perception = None
            if self._capture_backend is not None:
                closer = getattr(self._capture_backend, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
                self._capture_backend = None

        try:
            asyncio.run_coroutine_threadsafe(_shutdown(), self._loop).result(timeout=1.5)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
