"""Zero-build dashboard UI asset assembler & appearance settings schema."""
import os
import time

UI_DIR = os.path.dirname(os.path.abspath(__file__))

CSS_FILES = (
    "tokens.css",
    "themes.css",
    "base.css",
    "legacy-dev.css",
    "shell.css",
    "appearance.css",
)

JS_FILES = (
    "dev-app.js",
    "appearance.js",
)

UI_SETTINGS_KEY = "ui_settings"

VALID_MODES = ("auto", "light", "dark")
VALID_DARK_THEMES = (
    "graphite",
    "midnight",
    "nord",
    "tokyo-night",
    "catppuccin-mocha",
)
VALID_LIGHT_THEMES = (
    "porcelain",
    "warm-paper",
    "daylight",
    "sky-mist",
    "catppuccin-latte",
)
VALID_ACCENTS = (
    "theme",
    "teal",
    "indigo",
    "blue",
    "emerald",
    "amber",
    "rose",
    "coral",
)
VALID_DENSITIES = ("compact", "comfortable", "spacious")
VALID_FONTS = ("pretendard", "system", "mono")
VALID_FONT_SIZES = ("sm", "md", "lg")

UI_SETTINGS_DEFAULTS = {
    "mode": "auto",
    "dark_theme": "graphite",
    "light_theme": "porcelain",
    "accent": "theme",
    "density": "comfortable",
    "font": "pretendard",
    "font_size": "md",
    "sidebar_collapsed": False,
    "updated_at": 0,
}


def normalize_ui_settings(raw, base=None, *, stamp=False) -> dict:
    """Validate and merge appearance settings against strict allowlists."""
    out = dict(UI_SETTINGS_DEFAULTS)
    if isinstance(base, dict):
        for k in UI_SETTINGS_DEFAULTS:
            if k in base:
                out[k] = base[k]
    src = raw if isinstance(raw, dict) else {}

    def pick(key, allowed):
        val = src.get(key)
        if isinstance(val, str) and val in allowed:
            out[key] = val
        elif out[key] not in allowed:
            out[key] = UI_SETTINGS_DEFAULTS[key]

    pick("mode", VALID_MODES)
    pick("dark_theme", VALID_DARK_THEMES)
    pick("light_theme", VALID_LIGHT_THEMES)
    pick("accent", VALID_ACCENTS)
    pick("density", VALID_DENSITIES)
    pick("font", VALID_FONTS)
    pick("font_size", VALID_FONT_SIZES)

    if "sidebar_collapsed" in src and isinstance(src["sidebar_collapsed"], bool):
        out["sidebar_collapsed"] = src["sidebar_collapsed"]
    else:
        out["sidebar_collapsed"] = bool(out["sidebar_collapsed"])

    if stamp:
        ts = src.get("updated_at")
        if isinstance(ts, (int, float)) and ts > 0:
            out["updated_at"] = int(ts)
        else:
            out["updated_at"] = int(time.time() * 1000)
    else:
        ts = src.get("updated_at", out.get("updated_at", 0))
        out["updated_at"] = int(ts) if isinstance(ts, (int, float)) and ts > 0 else 0

    return out


def _read(name: str) -> str:
    with open(os.path.join(UI_DIR, name), encoding="utf-8") as f:
        return f.read()


def build_html() -> str:
    """Assemble modular CSS/JS/HTML assets into a single zero-build document."""
    tpl = _read("template.html")
    css = "\n".join(_read(name) for name in CSS_FILES)
    js = "\n".join(_read(name) for name in JS_FILES)
    return tpl.replace("/*__CSS__*/", css).replace("/*__JS__*/", js)
