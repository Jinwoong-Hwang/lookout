"""Hot-reloaded runtime settings stored in SQLite `meta` (`cfg_override:<key>`).

Never mutates `config.CFG`. Call sites read through this module so changes saved
from the dashboard take effect immediately across dashboard, tick, and diagnostic
subprocesses without restarting any process.
"""
import json

from . import config, db

META_PREFIX = "cfg_override:"
VALID_DIAG_ENGINES = ("", "claude", "codex", "agy")

RISK_MIN_KEYS = (
    "min_review_turns",
    "min_commits",
    "min_distinct_reviewers",
    "min_file_churn",
    "min_churn_turns",
    "min_large_files",
)

# key -> (kind, bounds_or_choices)
SCHEMA = {
    "ui_post_pause": ("bool", None),
    "max_concurrent_diagnostics": ("int", (1, 3)),
    "max_concurrent_digests": ("int", (1, 5)),
    "max_concurrent_relax_infer": ("int", (1, 3)),
    "notify_enabled": ("bool", None),
    "diagnostic_default_engine": ("enum", VALID_DIAG_ENGINES),
    "diagnostic_use_advanced_default": ("bool", None),
    "min_review_turns": ("int", (1, 50)),
    "min_commits": ("int", (1, 200)),
    "min_distinct_reviewers": ("int", (1, 20)),
    "min_file_churn": ("int", (1, 50)),
    "min_churn_turns": ("int", (1, 50)),
    "min_large_files": ("int", (1, 500)),
    "stale_pr_days": ("int", (1, 180)),
    "dormant_pr_days": ("int", (7, 365)),
    "hold_auto_review_stale_conflict": ("bool", None),
}


def default_value(key: str):
    if key == "ui_post_pause":
        return False
    if key == "max_concurrent_diagnostics":
        try:
            v = int(config.CFG.get("max_concurrent_diagnostics", 3))
        except (TypeError, ValueError):
            v = 3
        return max(1, min(3, v))
    if key == "max_concurrent_digests":
        try:
            v = int(config.CFG.get("max_concurrent_digests", 3))
        except (TypeError, ValueError):
            v = 3
        return max(1, min(5, v))
    if key == "max_concurrent_relax_infer":
        try:
            v = int(config.CFG.get("max_concurrent_relax_infer", 1))
        except (TypeError, ValueError):
            v = 1
        return max(1, min(3, v))
    if key == "notify_enabled":
        return bool(config.CFG.get("notify_enabled", True))
    if key == "diagnostic_default_engine":
        v = str(config.CFG.get("diagnostic_default_engine") or "")
        return v if v in VALID_DIAG_ENGINES else ""
    if key == "diagnostic_use_advanced_default":
        return bool(config.CFG.get("diagnostic_use_advanced_default", True))
    if key == "stale_pr_days":
        try:
            v = int(config.CFG.get("stale_pr_days", 14))
        except (TypeError, ValueError):
            v = 14
        return max(1, min(180, v))
    if key == "dormant_pr_days":
        try:
            v = int(config.CFG.get("dormant_pr_days", 30))
        except (TypeError, ValueError):
            v = 30
        return max(7, min(365, v))
    if key == "hold_auto_review_stale_conflict":
        return bool(config.CFG.get("hold_auto_review_stale_conflict", False))
    if key in RISK_MIN_KEYS:
        base = config.CFG.get("risk_filter_thresholds") or config.RISK_FILTER_DEFAULTS
        fallback = config.RISK_FILTER_DEFAULTS[key]
        try:
            return int(base.get(key, fallback))
        except (TypeError, ValueError):
            return int(fallback)
    raise KeyError(key)


def validate_value(key: str, value):
    if key not in SCHEMA:
        raise ValueError(f"unknown setting: {key}")
    kind, spec = SCHEMA[key]
    if kind == "bool":
        if type(value) is not bool:
            raise ValueError(f"{key} must be bool")
        return value
    if kind == "int":
        if type(value) is bool or not isinstance(value, int):
            raise ValueError(f"{key} must be int")
        lo, hi = spec
        if not (lo <= value <= hi):
            raise ValueError(f"{key} out of range [{lo}, {hi}]")
        return value
    if kind == "enum":
        if not isinstance(value, str) or value not in spec:
            raise ValueError(f"{key} must be one of {spec}")
        return value
    raise ValueError(f"unsupported schema kind: {kind}")


def _read_raw_override(c, key: str):
    raw = db.get_meta(c, META_PREFIX + key)
    if raw is None:
        return False, None
    try:
        parsed = json.loads(raw)
        return True, validate_value(key, parsed)
    except (ValueError, TypeError):
        # Fail-safe for emergency posting pause: corrupted override keeps posting paused.
        if key == "ui_post_pause":
            return True, True
        return False, None


def effective(c, key: str):
    if key not in SCHEMA:
        raise KeyError(key)
    if c is not None:
        try:
            has_ov, val = _read_raw_override(c, key)
            if has_ov:
                return val
        except Exception:  # noqa: BLE001
            if key == "ui_post_pause":
                return True
    return default_value(key)


def is_post_paused(c=None) -> bool:
    """One-way emergency posting pause (fail-safe: DB/value errors default to paused)."""
    if c is not None:
        return bool(effective(c, "ui_post_pause"))
    try:
        with db.connect() as conn:
            return bool(effective(conn, "ui_post_pause"))
    except Exception:  # noqa: BLE001
        return True


def effective_notify_enabled(c=None) -> bool:
    if c is not None:
        return bool(effective(c, "notify_enabled"))
    try:
        with db.connect() as conn:
            return bool(effective(conn, "notify_enabled"))
    except Exception:  # noqa: BLE001
        return bool(default_value("notify_enabled"))


def risk_thresholds(c=None) -> dict:
    base = dict(config.CFG.get("risk_filter_thresholds") or config.RISK_FILTER_DEFAULTS)
    if c is None:
        return base
    for key in RISK_MIN_KEYS:
        base[key] = effective(c, key)
    return base


def dry_run_status(c) -> dict:
    """Read-only effective dry-run visibility (global config + per-repo exceptions + pause)."""
    g_comments = bool(config.CFG.get("dry_run_comments", True))
    g_approve = bool(config.CFG.get("dry_run_approve", True))
    paused = bool(effective(c, "ui_post_pause"))
    repo_exceptions = []
    for repo, raw in sorted((config.CFG.get("repo_profiles") or {}).items()):
        if not isinstance(raw, dict):
            continue
        ptype = raw.get("profile_type") or raw.get("type") or "code"
        cpol = raw.get("comment_policy")
        if cpol is None:
            cpol = "dry_run" if ptype == "doc" else "global"
        appr = raw.get("approval_allowed")
        if appr is None:
            appr = ptype != "doc"
        repo_exceptions.append({
            "repo": repo,
            "profile_type": ptype,
            "comment_policy": cpol,
            "approval_allowed": bool(appr),
            "effective_dry_run_comments": bool(g_comments or paused or cpol == "dry_run"),
        })
    return {
        "global_dry_run_comments": g_comments,
        "global_dry_run_approve": g_approve,
        "ui_post_pause": paused,
        "effective_dry_run_comments": bool(g_comments or paused),
        "effective_dry_run_approve": bool(g_approve or paused),
        "repo_exceptions": repo_exceptions,
    }


def snapshot_overrides(c) -> tuple[dict, dict, dict]:
    """Return (values, defaults, sources) for all hot-reloaded settings."""
    values, defaults, sources = {}, {}, {}
    for key in SCHEMA:
        defaults[key] = default_value(key)
        has_ov, val = _read_raw_override(c, key)
        if has_ov:
            values[key] = val
            sources[key] = "override"
        else:
            values[key] = defaults[key]
            sources[key] = "config"
    return values, defaults, sources


def apply_updates(c, updates: dict, reset_keys=()) -> tuple[dict, dict]:
    """Validate and apply partial overrides + resets. Returns (before, after)."""
    validated = {}
    for key, value in (updates or {}).items():
        if key not in SCHEMA:
            raise ValueError(f"unknown setting: {key}")
        if value is None:
            validated[key] = None
        else:
            validated[key] = validate_value(key, value)
    for key in (reset_keys or ()):
        if key not in SCHEMA:
            raise ValueError(f"unknown reset setting: {key}")
        validated[key] = None
    before_vals, _, _ = snapshot_overrides(c)
    before = {k: before_vals[k] for k in validated}
    for key, value in validated.items():
        meta_key = META_PREFIX + key
        if value is None or value == default_value(key):
            c.execute("DELETE FROM meta WHERE k=?", (meta_key,))
        else:
            db.set_meta(c, meta_key, json.dumps(value, ensure_ascii=False))
    after_vals, _, _ = snapshot_overrides(c)
    after = {k: after_vals[k] for k in validated}
    return before, after
