"""DeepDive theme palettes, multi-vendor model catalog, and global hotkey parser.

Pure Python module (zero GUI imports) so themes, vendor mappings, and Win32
hotkey parsing are 100% unit-testable on any platform. Never stores secrets.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ThemeSpec:
    id: str
    name_zh: str
    accent: str
    accent_light: str
    accent_dark: str
    glow_listening: tuple[str, ...]
    glow_working: tuple[str, ...]


THEMES: dict[str, ThemeSpec] = {
    "coral": ThemeSpec(
        id="coral",
        name_zh="深海珊瑚",
        accent="#FF7246",
        accent_light="#FF9C73",
        accent_dark="#E34A1C",
        glow_listening=("#FF6442", "#F49463", "#4F8EF7", "#E66A4E", "#6CA0FF"),
        glow_working=("#FF7246", "#6C56F2", "#3A7CF2", "#F26444", "#5B95FA"),
    ),
    "ocean": ThemeSpec(
        id="ocean",
        name_zh="极光蓝",
        accent="#4F8EF7",
        accent_light="#82B4FF",
        accent_dark="#2563EB",
        glow_listening=("#4F8EF7", "#22D3EE", "#6366F1", "#38BDF8", "#818CF8"),
        glow_working=("#3B82F6", "#06B6D4", "#6366F1", "#2563EB", "#38BDF8"),
    ),
    "nebula": ThemeSpec(
        id="nebula",
        name_zh="星云紫",
        accent="#A855F7",
        accent_light="#C084FC",
        accent_dark="#7E22CE",
        glow_listening=("#A855F7", "#EC4899", "#6366F1", "#C084FC", "#818CF8"),
        glow_working=("#9333EA", "#6366F1", "#EC4899", "#A855F7", "#4F46E5"),
    ),
    "emerald": ThemeSpec(
        id="emerald",
        name_zh="翡翠绿",
        accent="#38C98B",
        accent_light="#6EE7B7",
        accent_dark="#059669",
        glow_listening=("#38C98B", "#22D3EE", "#10B981", "#34D399", "#3B82F6"),
        glow_working=("#10B981", "#06B6D4", "#38C98B", "#0EA5E9", "#34D399"),
    ),
    "amber": ThemeSpec(
        id="amber",
        name_zh="琥珀金",
        accent="#F59E0B",
        accent_light="#FCD34D",
        accent_dark="#D97706",
        glow_listening=("#F59E0B", "#FB923C", "#FBBF24", "#FF7246", "#F59E0B"),
        glow_working=("#F59E0B", "#F97316", "#EAB308", "#FB7185", "#FBBF24"),
    ),
    "cyan": ThemeSpec(
        id="cyan",
        name_zh="赛博青",
        accent="#22D3EE",
        accent_light="#67E8F9",
        accent_dark="#0891B2",
        glow_listening=("#22D3EE", "#38BDF8", "#34D399", "#06B6D4", "#60A5FA"),
        glow_working=("#06B6D4", "#3B82F6", "#10B981", "#22D3EE", "#6366F1"),
    ),
    "rose": ThemeSpec(
        id="rose",
        name_zh="樱花粉",
        accent="#F472B6",
        accent_light="#F9A8D4",
        accent_dark="#DB2777",
        glow_listening=("#F472B6", "#FB7185", "#C084FC", "#EC4899", "#F472B6"),
        glow_working=("#EC4899", "#A855F7", "#FB7185", "#F472B6", "#8B5CF6"),
    ),
}

THEME_ORDER: tuple[str, ...] = ("coral", "ocean", "nebula", "emerald", "amber", "cyan", "rose")


def get_theme(theme_id: str | None) -> ThemeSpec:
    return THEMES.get((theme_id or "coral").strip().lower(), THEMES["coral"])


@dataclass(frozen=True)
class VendorSpec:
    id: str
    label: str
    default_base_url: str
    api_key_env: str | None  # None when local / keyless
    base_url_env: str
    models: tuple[str, ...]
    needs_key: bool = True


VENDORS: dict[str, VendorSpec] = {
    "deepseek": VendorSpec(
        id="deepseek",
        label="DeepSeek（深度求索）",
        default_base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        base_url_env="FREEFALL_DEEPSEEK_BASE_URL",
        models=(
            "deepseek:deepseek-flash",
            "deepseek:deepseek-v4-pro",
            "deepseek-thinking:deepseek-flash",
        ),
    ),
    "openai": VendorSpec(
        id="openai",
        label="OpenAI",
        default_base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        base_url_env="FREEFALL_OPENAI_BASE_URL",
        models=(
            "openai:gpt-5.4-mini",
            "openai:gpt-4o-mini",
            "openai:gpt-4o",
        ),
    ),
    "anthropic": VendorSpec(
        id="anthropic",
        label="Anthropic (Claude)",
        default_base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
        base_url_env="FREEFALL_ANTHROPIC_BASE_URL",
        models=(
            "anthropic:claude-haiku-4-5",
            "anthropic:claude-sonnet-4-5",
        ),
    ),
    "gemini": VendorSpec(
        id="gemini",
        label="Google Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key_env="GEMINI_API_KEY",
        base_url_env="FREEFALL_GEMINI_BASE_URL",
        models=(
            "gemini:gemini-3.1-flash-lite",
            "gemini:gemini-2.5-flash",
        ),
    ),
    "openrouter": VendorSpec(
        id="openrouter",
        label="OpenRouter（聚合平台）",
        default_base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        base_url_env="FREEFALL_OPENROUTER_BASE_URL",
        models=(
            "openrouter:google/gemini-3.1-flash-lite",
            "openrouter:anthropic/claude-haiku-4.5",
            "openrouter:openai/gpt-4o-mini",
        ),
    ),
    "ollama": VendorSpec(
        id="ollama",
        label="Ollama（本地模型 · 免费无 Key）",
        default_base_url="http://localhost:11434/v1",
        api_key_env=None,
        base_url_env="FREEFALL_OLLAMA_BASE_URL",
        models=(
            "ollama:qwen2.5vl:7b",
            "ollama:llava",
        ),
        needs_key=False,
    ),
    "openai-compatible": VendorSpec(
        id="openai-compatible",
        label="自定义 OpenAI 兼容接口",
        default_base_url="http://localhost:8000/v1",
        api_key_env="OPENAI_COMPATIBLE_API_KEY",
        base_url_env="FREEFALL_OPENAI_COMPATIBLE_BASE_URL",
        models=(
            "openai-compatible:default",
        ),
        needs_key=False,
    ),
}

VENDOR_ORDER: tuple[str, ...] = (
    "deepseek",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "ollama",
    "openai-compatible",
)


def get_vendor(vendor_id: str | None) -> VendorSpec:
    return VENDORS.get((vendor_id or "deepseek").strip().lower(), VENDORS["deepseek"])


def vendor_for_provider_spec(provider_spec: str) -> str:
    prefix = (provider_spec or "").split(":", 1)[0].strip().lower()
    if prefix in ("deepseek", "deepseek-thinking"):
        return "deepseek"
    if prefix in VENDORS:
        return prefix
    return "deepseek"


# ------------------------------------------------------- Win32 Hotkey Parser
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

HOTKEY_PRESETS: tuple[str, ...] = (
    "Ctrl+Shift+Space",
    "Alt+Space",
    "Ctrl+Alt+Space",
    "Ctrl+Shift+V",
    "Alt+V",
    "F8",
    "F9",
    "F10",
)

_MOD_MAP: dict[str, int] = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "alt": MOD_ALT,
    "option": MOD_ALT,
    "win": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

_VK_MAP: dict[str, int] = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "`": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "\\": 0xDC,
}
for _i in range(1, 13):
    _VK_MAP[f"f{_i}"] = 0x6F + _i
for _c in "abcdefghijklmnopqrstuvwxyz":
    _VK_MAP[_c] = ord(_c.upper())
for _c in "0123456789":
    _VK_MAP[_c] = ord(_c)


def parse_hotkey(combo: str) -> tuple[int, int, str] | None:
    """Parse a human hotkey string (e.g. 'Ctrl+Shift+Space', 'Alt+V', 'F9') into `(mods, vk, canonical)`."""
    raw = (combo or "").strip()
    if not raw:
        return None
    parts = [p.strip().lower() for p in raw.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    mod_names: list[str] = []
    vk: int | None = None
    key_name = ""
    for part in parts:
        if part in _MOD_MAP:
            bit = _MOD_MAP[part]
            if not (mods & bit):
                mods |= bit
                mod_names.append({MOD_CONTROL: "Ctrl", MOD_SHIFT: "Shift", MOD_ALT: "Alt", MOD_WIN: "Win"}[bit])
        elif part in _VK_MAP and vk is None:
            vk = _VK_MAP[part]
            key_name = part.upper() if len(part) == 1 or part.startswith("f") else part.capitalize()
        else:
            return None
    if vk is None:
        return None
    # Require a modifier unless it's a function key F1..F12
    if mods == 0 and not (0x70 <= vk <= 0x7B):
        return None
    canonical = "+".join(mod_names + [key_name])
    return mods | MOD_NOREPEAT, vk, canonical


# --------------------------------------------------- Speed / Accuracy Profiles
@dataclass(frozen=True)
class SpeedProfile:
    id: str
    label_zh: str
    max_edge: int
    jpeg_quality: int
    perception: str
    som_overlay: bool
    short_think: bool
    max_turns: int
    aggressive_skip_image: bool = False
    force_thinking: bool = False


SPEED_PROFILES: dict[str, SpeedProfile] = {
    "turbo": SpeedProfile(
        id="turbo",
        label_zh="经典极速（原版超快 · 960px + 积极跳图 + 零思考）",
        max_edge=960,
        jpeg_quality=65,
        perception="hybrid",
        som_overlay=False,
        short_think=False,
        max_turns=8,
        aggressive_skip_image=True,
        force_thinking=False,
    ),
    "fast": SpeedProfile(
        id="fast",
        label_zh="极速带图（960px · 浏览器带图 · 零思考）",
        max_edge=960,
        jpeg_quality=68,
        perception="hybrid",
        som_overlay=False,
        short_think=False,
        max_turns=10,
        aggressive_skip_image=False,
        force_thinking=False,
    ),
    "balanced": SpeedProfile(
        id="balanced",
        label_zh="均衡精准（1280px + #N标注框 + 短思考）",
        max_edge=1280,
        jpeg_quality=76,
        perception="hybrid",
        som_overlay=True,
        short_think=True,
        max_turns=12,
        aggressive_skip_image=False,
        force_thinking=False,
    ),
    "deep": SpeedProfile(
        id="deep",
        label_zh="深度思考（1440px + 始终看图 + 深度思考）",
        max_edge=1440,
        jpeg_quality=82,
        perception="vision",
        som_overlay=True,
        short_think=True,
        max_turns=18,
        aggressive_skip_image=False,
        force_thinking=True,
    ),
}

SPEED_PROFILE_ORDER: tuple[str, ...] = ("turbo", "fast", "balanced", "deep")


def get_speed_profile(profile_id: str | None) -> SpeedProfile:
    key = (profile_id or "balanced").strip().lower()
    return SPEED_PROFILES.get(key, SPEED_PROFILES["balanced"])
