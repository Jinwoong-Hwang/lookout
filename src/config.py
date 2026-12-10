"""Config + path helpers. Single source of truth for runtime settings."""
import json
import os
import shutil

# extra dirs to search when launchd's limited PATH misses a user-installed CLI.
# ~/.superset/bin wrappers are intentionally excluded: headless runners invoking
# mise shims while ~/.superset/bin is on PATH can recurse infinitely (fork EAGAIN).
_BIN_DIRS = [
    os.path.expanduser("~/.local/bin"),
    os.path.expanduser("~/.local/share/mise/shims"),
    "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
]


def _is_superset_bin_dir(path_entry: str) -> bool:
    p = os.path.normpath(os.path.expanduser(path_entry or ""))
    base = os.path.basename(p)
    parent = os.path.basename(os.path.dirname(p))
    return base == "bin" and (parent == ".superset" or parent.startswith(".superset-"))


def _user_path_without_superset(raw_path: str) -> str:
    """Keep user PATH order intact while stripping Superset wrapper dirs (L5)."""
    seen = set()
    out = []
    for d in [x for x in (raw_path or "").split(":") if x]:
        if _is_superset_bin_dir(d):
            continue
        norm = os.path.normpath(d)
        if norm in seen:
            continue
        seen.add(norm)
        out.append(d)
    return ":".join(out)


def _clean_path(raw_path: str) -> str:
    """Prepend _BIN_DIRS, strip Superset TUI wrapper dirs, and deduplicate preserving order."""
    seen = set()
    out = []
    for d in list(_BIN_DIRS) + [x for x in (raw_path or "").split(":") if x]:
        if _is_superset_bin_dir(d):
            continue
        norm = os.path.normpath(d)
        if norm in seen:
            continue
        seen.add(norm)
        out.append(d)
    return ":".join(out)


def _load_env_file(path: str) -> dict:
    """Load simple KEY=VALUE lines from a private env file.

    This intentionally supports only plain shell-style assignments. It does not
    execute shell code, expand variables, or parse export commands.
    """
    out = {}
    if not path:
        return out
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'\"")
            if key:
                out[key] = value
    return out


def subprocess_env() -> dict:
    """Env for CLI subprocesses with PATH augmented to include user bin dirs.

    Needed because launchd strips PATH, and wrappers like the Superset `claude`
    shim resolve the real binary off PATH — without ~/.local/bin they fail rc=127.
    """
    env = dict(os.environ)
    env.update(_load_env_file(CFG.get("env_file", "~/.config/lookout/env")))
    env["PATH"] = _clean_path(env.get("PATH", ""))
    # `gh` accepts either variable; mirror one to the other so launchd/Codex can
    # use a single private token file without relying on macOS keychain state.
    if env.get("GH_TOKEN") and not env.get("GITHUB_TOKEN"):
        env["GITHUB_TOKEN"] = env["GH_TOKEN"]
    if env.get("GITHUB_TOKEN") and not env.get("GH_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    # 워크트리 체크아웃에 mise.toml(예: ceo-client, single-page)이 있으면 mise가
    # untrusted라며 codex/claude 실행을 막음(rc=1). 우리 작업 트리는 신뢰 처리.
    trusted = HERMES_HOME
    existing = env.get("MISE_TRUSTED_CONFIG_PATHS")
    env["MISE_TRUSTED_CONFIG_PATHS"] = (trusted + ":" + existing) if existing else trusted
    return env


def diagnostic_subprocess_env(engine: str) -> dict:
    """Provide login/runtime settings and only the selected provider's credentials."""
    common = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM", "LANG",
              "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
              "SSL_CERT_FILE", "SSL_CERT_DIR", "__CF_USER_TEXT_ENCODING"}
    provider = {
        "claude": {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"},
        "codex": {"OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"},
    }
    allowed = common | provider[engine]
    return {k: v for k, v in subprocess_env().items() if k in allowed or k.startswith(("LC_", "MISE_", "XDG_"))}


def resolve_bin(name: str) -> str:
    """Absolute path to a CLI, robust to launchd's stripped PATH.

    Honors an absolute override in config; else PATH; else known user bin dirs.
    Falls back to the bare name so errors stay readable.
    """
    if os.path.isabs(name):
        return name
    # L5: preserve user PATH priority (stripping Superset wrappers), fall back to _BIN_DIRS
    user_p = _user_path_without_superset(os.environ.get("PATH", ""))
    if user_p:
        found = shutil.which(name, path=user_p)
        if found:
            return found
    for d in _BIN_DIRS:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return name

HERMES_HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(HERMES_HOME, "config.json")


def _strip_comments(obj):
    if isinstance(obj, dict):
        return {k: _strip_comments(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_strip_comments(v) for v in obj]
    return obj


RISK_FILTER_DEFAULTS = {
    "min_review_turns": 5,
    "min_commits": 15,
    "min_distinct_reviewers": 3,
    "min_file_churn": 4,
    "min_churn_turns": 3,
    "min_large_files": 25,
    "health_refresh_ttl_seconds": 21600,
    "health_batch_per_tick": 3,
    "health_batch_budget_seconds": 20,
    "health_review_bot_allowlist": [
        "copilot-pull-request-reviewer",
        "coderabbitai",
        "aws-security-agent"
    ]
}


_LOADED_STAT: tuple[int, int] | None = None


def _config_stat() -> tuple[int, int] | None:
    try:
        st = os.stat(CONFIG_PATH)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def load():
    global _LOADED_STAT
    _LOADED_STAT = _config_stat()
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = _strip_comments(json.load(f))
    cfg["risk_filter_thresholds"] = {**RISK_FILTER_DEFAULTS, **cfg.get("risk_filter_thresholds", {})}
    cfg.setdefault("max_concurrent_diagnostics", 3)
    cfg.setdefault("diagnostic_lease_seconds", 2100)
    cfg.setdefault("max_concurrent_digests", 3)
    cfg.setdefault("comment_digest_lease_seconds", 900)
    cfg.setdefault("max_concurrent_relax_infer", 1)
    cfg.setdefault("relax_infer_lease_seconds", 600)
    cfg.setdefault("stale_pr_days", 14)
    cfg.setdefault("dormant_pr_days", 30)
    cfg.setdefault("hold_auto_review_stale_conflict", False)
    cfg.setdefault("partial_review_blocks_lgtm", True)
    cfg.setdefault("allow_verifier_demote", False)
    return cfg


def reload_if_changed() -> bool:
    """Reload config.json into CFG in-place when the file changes on disk.

    Long-running processes (e.g. dashboard's fast-sync loop) call this so live
    edits to dry_run_comments / dry_run_approve / allowlist take effect without
    restarting, while preserving in-memory test monkeypatches when config.json
    is untouched on disk.
    """
    global _LOADED_STAT
    cur_stat = _config_stat()
    if cur_stat is None or (_LOADED_STAT is not None and cur_stat == _LOADED_STAT):
        return False
    try:
        new_cfg = load()
    except (OSError, ValueError):
        return False
    CFG.clear()
    CFG.update(new_cfg)
    _LOADED_STAT = cur_stat
    return True


def path(rel: str) -> str:
    """Resolve a path relative to HERMES_HOME (absolute paths pass through)."""
    if os.path.isabs(rel):
        return rel
    return os.path.join(HERMES_HOME, rel)


CFG = load()
