"""Hot-reloaded runtime settings stored in SQLite `meta` (`cfg_override:<key>`).

Never mutates `config.CFG`. Call sites read through this module so changes saved
from the dashboard take effect immediately across dashboard and tick processes
without restarting any process.
"""
import json

from . import config, db

META_PREFIX = "cfg_override:"

# key -> (kind, bounds_or_choices)
SCHEMA = {
    "ui_post_pause": ("bool", None),
    "notify_enabled": ("bool", None),
}


def default_value(key: str):
    if key == "ui_post_pause":
        return False
    if key == "notify_enabled":
        return bool(config.CFG.get("notify_enabled", True))
    raise KeyError(key)


def validate_value(key: str, value):
    if key not in SCHEMA:
        raise ValueError(f"unknown setting: {key}")
    kind, _spec = SCHEMA[key]
    if kind == "bool":
        if type(value) is not bool:
            raise ValueError(f"{key} must be bool")
        return value
    raise ValueError(f"unsupported schema kind: {kind}")


def _read_raw_override(c, key: str):
    raw = db.get_meta(c, META_PREFIX + key)
    if raw is None:
        return None
    try:
        val = json.loads(raw)
        return validate_value(key, val)
    except (ValueError, TypeError):
        return None


def effective(c, key: str):
    """Return effective value: valid DB override if present, else config default."""
    if key not in SCHEMA:
        raise KeyError(key)
    ov = _read_raw_override(c, key)
    return default_value(key) if ov is None else ov


def is_post_paused(c) -> bool:
    """True when operator activated emergency post pause via UI."""
    return bool(effective(c, "ui_post_pause"))


def apply_updates(c, updates: dict) -> dict:
    """Validate and atomically persist setting overrides in SQLite meta."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("updates must be a non-empty object")
    clean = {k: validate_value(k, v) for k, v in updates.items()}
    for k, v in clean.items():
        if v == default_value(k):
            c.execute("DELETE FROM meta WHERE k=?", (META_PREFIX + k,))
        else:
            db.set_meta(c, META_PREFIX + k, json.dumps(v, ensure_ascii=False))
    return snapshot(c)


def reset(c, keys=None) -> dict:
    """Clear overrides for specified keys (or all schema keys)."""
    targets = list(SCHEMA) if keys is None else list(keys)
    for k in targets:
        if k not in SCHEMA:
            raise ValueError(f"unknown setting: {k}")
    for k in targets:
        c.execute("DELETE FROM meta WHERE k=?", (META_PREFIX + k,))
    return snapshot(c)


def snapshot(c) -> dict:
    """Return effective values, defaults, and override flags for API consumers."""
    eff = {}
    defaults = {}
    overridden = {}
    for k in SCHEMA:
        d = default_value(k)
        ov = _read_raw_override(c, k)
        defaults[k] = d
        eff[k] = d if ov is None else ov
        overridden[k] = ov is not None
    return {
        "effective": eff,
        "defaults": defaults,
        "overridden": overridden,
    }
