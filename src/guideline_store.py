"""Resolve and validate the builtin and local override guideline layers."""
from __future__ import annotations

import copy
import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config, guidelines, review_store
from .guidelines import GuidelineError

LOG = logging.getLogger(__name__)
MAX_OVERRIDE_BYTES = 128 * 1024
OVERRIDE_POLICY = "policy.override.json"
_OVERRIDE_KEYS = frozenset({
    "budgets", "large_pr", "signal_gate", "exclude_globs", "coverage_exempt_globs",
    "types", "domain_priority", "comment_intros", "risk_signals",
})
_LAYER_DIRS = frozenset({"00-core", "10-domains", "20-engines", "30-stages"})
_OVERRIDE_STAGES = frozenset({"verify.md", "closure.md", "handler-merge.md", "review-lens.md"})
_TYPE_ID = re.compile(r"[a-z][a-z0-9_]{1,40}")
_TYPE_LISTS = frozenset({"path_globs", "title_prefix", "added_line_regex"})
_REVIEW_TOKENS = frozenset({
    "REPO", "PR", "TITLE", "AUTHOR", "HEAD", "DIFF", "FILES", "PRIOR_FINDINGS", "AUTHOR_NOTES",
    "MAX_FINDINGS", "MAX_NON_BLOCKING_FINDINGS", "MAX_NIT_FINDINGS", "OPEN_BLOCKING", "FOCUS_POINTS", "INCREMENTAL_FILES",
})


def _issue(issues, file, field, message, severity="error"):
    issues.append({"severity": severity, "file": file, "field": field, "message": message})


def _allowed_path(rel: str) -> bool:
    if rel == OVERRIDE_POLICY:
        return True
    parts = rel.split("/")
    if len(parts) != 2:
        return False
    folder, name = parts
    if not name.endswith(".md") or name == ".md" or "\\" in name or any(ord(c) < 32 for c in name):
        return False
    return folder in _LAYER_DIRS and (folder != "30-stages" or name in _OVERRIDE_STAGES)


def _inside(root: Path, path: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))


def _safe_path(root: Path, rel: str) -> Path:
    path = root / rel
    # Override symlinks are rejected even when they target another local file, so
    # an allowed stage cannot alias a file outside the override allowlist.
    if (
        root.is_symlink() or path.is_symlink() or Path(os.path.realpath(root.parent)) != root.parent
        or (path.parent != root and path.parent.is_symlink())
        or (path != root and not _inside(root, path.parent)) or not _inside(root, path)
    ):
        raise GuidelineError(f"path escapes the layer or uses a symlink: {rel!r}")
    return path


def _inventory(root: Path, *, override=False):
    """Inventory names and stat identity without reading file contents."""
    entries, issues = {}, []

    def visit(directory: Path):
        for path in sorted(directory.iterdir()):
            rel = path.relative_to(root).as_posix()
            try:
                _safe_path(root, rel)
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    if path.parent == root and rel in _LAYER_DIRS:
                        visit(path)
                    elif override:
                        _issue(issues, rel, "path", "directory is outside the override allowlist")
                    continue
                if override and not _allowed_path(rel):
                    _issue(issues, rel, "path", "file is outside the override allowlist")
                elif override or rel == "policy.json" or rel.endswith(".md"):
                    if not stat.S_ISREG(info.st_mode):
                        raise GuidelineError("guideline must be a regular file")
                    if override and info.st_size > MAX_OVERRIDE_BYTES:
                        raise GuidelineError("override exceeds 128 KiB")
                    entries[rel] = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            except (GuidelineError, OSError) as exc:
                _issue(issues, rel, "path", str(exc))

    try:
        _safe_path(root, ".")
        visit(root)
    except FileNotFoundError:
        if not override:
            _issue(issues, ".", "path", "builtin guideline directory is missing")
    except (GuidelineError, OSError) as exc:
        _issue(issues, ".", "path", str(exc))
    return entries, issues


def _read_files(root, entries, issues, *, override=False):
    files = {}
    for rel in entries:
        try:
            path = _safe_path(root, rel)
            with path.open("rb") as stream:
                raw = stream.read(MAX_OVERRIDE_BYTES + 1) if override else stream.read()
            if override and len(raw) > MAX_OVERRIDE_BYTES:
                raise GuidelineError("override exceeds 128 KiB")
            files[rel] = raw.decode("utf-8")
        except (GuidelineError, OSError, UnicodeError) as exc:
            _issue(issues, rel, "content", str(exc))
    return files


def _read_json(text):
    return json.loads(text, object_pairs_hook=guidelines._reject_duplicate_keys)


def _string_list(items):
    return isinstance(items, list) and all(isinstance(item, str) and item for item in items)


def _patch_list(current, patch, field, issues, *, additions_only=False):
    if _string_list(patch):
        return list(dict.fromkeys([*current, *patch])) if additions_only else patch
    keys = {"add"} if additions_only else {"add", "remove"}
    if not isinstance(patch, dict) or patch.keys() - keys or not all(map(_string_list, patch.values())):
        rule = "an additions-only list or {add: [...]}" if additions_only else "a list or {add: [...], remove: [...]}"
        _issue(issues, OVERRIDE_POLICY, field, f"must be {rule}")
        return current
    removed = set(patch.get("remove", []))
    return list(dict.fromkeys(item for item in [*current, *patch.get("add", [])] if item not in removed))


def _patch_types(policy, updates, issues):
    if not isinstance(updates, dict):
        _issue(issues, OVERRIDE_POLICY, "types", "must be an object keyed by type id")
        return
    for ident, patch in updates.items():
        label = f"types.{ident}"
        old = policy["types"].get(ident)
        if old is None and not _TYPE_ID.fullmatch(ident):
            _issue(issues, OVERRIDE_POLICY, label, "new type id must match ^[a-z][a-z0-9_]{1,40}$")
            continue
        if not isinstance(patch, dict):
            _issue(issues, OVERRIDE_POLICY, label, "must be an object")
            continue
        domain = old if old is not None else {
            "guideline": f"10-domains/{ident}.md", "path_globs": [], "title_prefix": [], "added_line_regex": [],
        }
        for key, value in patch.items():
            if key in _TYPE_LISTS:
                domain[key] = _patch_list(domain[key], value, f"{label}.{key}", issues)
            elif key == "guideline":
                if isinstance(value, str) and value.startswith("10-domains/") and _allowed_path(value):
                    domain[key] = value
                else:
                    _issue(issues, OVERRIDE_POLICY, f"{label}.{key}", "must refer to 10-domains/*.md")
            elif key in ("enabled", "trigger_summary"):
                domain[key] = value
            else:
                _issue(issues, OVERRIDE_POLICY, f"{label}.{key}", "unsupported type field")
        policy["types"][ident] = domain


def _patch_risks(policy, updates, issues):
    if not isinstance(updates, dict):
        _issue(issues, OVERRIDE_POLICY, "risk_signals", "must be an additions-only object keyed by signal id")
        return
    by_id = {signal["id"]: signal for signal in policy["risk_signals"]}
    for ident, patch in updates.items():
        label = f"risk_signals.{ident}"
        if not ident.strip() or not isinstance(patch, dict) or patch.keys() - {"path_globs", "added_line_regex"}:
            _issue(issues, OVERRIDE_POLICY, label, "must specify path_globs or added_line_regex additions")
            continue
        signal = by_id.get(ident)
        if signal is None:
            signal = {"id": ident, "path_globs": [], "added_line_regex": []}
            policy["risk_signals"].append(signal)
        for key, value in patch.items():
            signal[key] = _patch_list(signal[key], value, f"{label}.{key}", issues, additions_only=True)


def _effective_policy(builtin, override_text, issues):
    policy = copy.deepcopy(builtin)
    if override_text is None:
        return policy
    try:
        patch = _read_json(override_text)
        if not isinstance(patch, dict):
            raise GuidelineError("override policy must be a JSON object")
    except (ValueError, RecursionError) as exc:
        _issue(issues, OVERRIDE_POLICY, "", str(exc))
        return policy

    for key, value in patch.items():
        if key not in _OVERRIDE_KEYS:
            _issue(issues, OVERRIDE_POLICY, key, "policy key cannot be overridden")
        elif key in ("exclude_globs", "coverage_exempt_globs"):
            policy[key] = _patch_list(policy.get(key, []), value, key, issues)
        elif key == "types":
            _patch_types(policy, value, issues)
        elif key == "risk_signals":
            _patch_risks(policy, value, issues)
        elif key == "domain_priority":
            if _string_list(value):
                policy[key] = value
            else:
                _issue(issues, OVERRIDE_POLICY, key, "must be a list of type ids")
        elif not isinstance(value, dict):
            _issue(issues, OVERRIDE_POLICY, key, "must be an object")
        elif key == "signal_gate":
            base_sg = policy.get("signal_gate")
            if not isinstance(base_sg, dict):
                policy["signal_gate"] = copy.deepcopy(guidelines.DEFAULT_SIGNAL_GATE)
            for field, field_value in value.items():
                if field in guidelines._SIGNAL_GATE_FIELDS:
                    policy["signal_gate"][field] = field_value
                else:
                    _issue(issues, OVERRIDE_POLICY, f"{key}.{field}", "unknown policy field")
        else:
            allowed = guidelines._POLICY_LIMITS.get(key, policy[key])
            for field, field_value in value.items():
                if field in allowed:
                    policy[key][field] = field_value
                else:
                    _issue(issues, OVERRIDE_POLICY, f"{key}.{field}", "unknown policy field")

    priority = policy["domain_priority"]
    priority.extend(sorted(policy["types"].keys() - builtin["types"].keys() - set(priority)))
    return policy


def _validate_layer(policy, files, issues, override_files=()):
    policy_issues = []
    guidelines._validate_policy(policy, files, issues=policy_issues)
    if OVERRIDE_POLICY in override_files:
        for issue in policy_issues:
            issue["file"] = OVERRIDE_POLICY
    issues.extend(policy_issues)

    if not isinstance(policy, dict):
        return
    stage_paths = policy.get("stage_guidelines")
    stages = policy.get("stages")
    if not isinstance(stage_paths, dict) or not isinstance(stages, dict):
        return
    for stage in guidelines.STAGE_TOKENS:
        rel = stage_paths.get(stage)
        if not isinstance(rel, str) or rel not in files:
            if stage == "review_lens" and ("review_lens" in stages or rel is not None):
                _issue(issues, str(rel or "30-stages/review-lens.md"), "path", "missing guideline file")
            continue
        for error in guidelines._stage_token_errors(stage, files[rel]):
            _issue(issues, rel, "tokens", error)

    for rel in override_files:
        if rel.startswith("00-core/") and rel in files:
            allowed = _REVIEW_TOKENS if rel == stage_paths.get("converge_output_schema") else (
                _REVIEW_TOKENS - {"OPEN_BLOCKING"}
            )
            unknown = sorted(set(guidelines._PLACEHOLDER_RE.findall(files[rel])) - allowed)
            if unknown:
                _issue(issues, rel, "tokens", f"unsupported review token(s): {unknown}")
    if not any(item["severity"] == "error" for item in issues):
        used = set(guidelines.referenced_files(policy))
        for rel in override_files:
            if rel != OVERRIDE_POLICY and rel not in used:
                _issue(issues, rel, "path", "file is not referenced by the effective policy", severity="warning")


class _Policy(dict):
    """An ordinary policy mapping carrying the files captured with that policy."""

    def __init__(self, policy, files, *, source="builtin", warning=None, override_files=()):
        super().__init__(policy)
        self.guideline_files = files
        self.guidelines_source = source
        self.guidelines_warning = warning
        self.override_files = tuple(sorted(override_files))


def snapshot_payload(policy: dict) -> dict:
    files = getattr(policy, "guideline_files", None)
    if files is None:
        root = Path(guidelines.default_guidelines_dir())
        files = {
            rel: Path(guidelines._resolve_safe_file(str(root), rel)).read_bytes().decode("utf-8")
            for rel in guidelines.referenced_files(policy)
        }
    return {
        "guidelines_hash": guidelines.guidelines_hash(_Policy(policy, files)),
        "policy": dict(policy),
        "files": files,
    }


def policy_from_snapshot(data: dict, expected_hash: str) -> dict:
    policy, files = data["policy"], data["files"]
    if not isinstance(policy, dict) or not isinstance(files, dict) or not all(
        _allowed_path(rel) and rel != OVERRIDE_POLICY and isinstance(body, str) for rel, body in files.items()
    ):
        raise GuidelineError("invalid guideline snapshot")
    captured = _Policy(policy, files, source="snapshot")
    if not expected_hash or data["guidelines_hash"] != expected_hash or guidelines.guidelines_hash(captured) != expected_hash:
        raise GuidelineError("guideline snapshot hash mismatch")
    guidelines._validate_policy(captured, files)
    return captured


@functools.lru_cache(maxsize=32)
def _git_isolation_warning(home: Path, custom_dir: Path, git: str) -> str | None:
    if not custom_dir.is_relative_to(home):
        return None

    def run(*args):
        return subprocess.run([git, "-C", str(home), *args], capture_output=True, text=True, timeout=5)

    try:
        if run("rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
            if not any((parent / ".git").exists() for parent in (home, *home.parents)):
                return None
            raise GuidelineError("Git worktree could not be verified")
        rel = custom_dir.relative_to(home).as_posix()
        if rel != "." and run("check-ignore", "-q", "--", rel + "/").returncode == 0:
            return None
        return f"Git must ignore {rel}/ before loading guideline overrides."
    except (GuidelineError, OSError, subprocess.SubprocessError) as exc:
        if not any((parent / ".git").exists() for parent in (home, *home.parents)):
            return None
        return f"Cannot verify Git isolation for guideline overrides: {exc}"


class GuidelineStore:
    def __init__(self, builtin_dir, override_dir=None, *, lkg_path=None, isolation_warning=None):
        builtin = Path(builtin_dir)
        self.builtin_dir = Path(os.path.realpath(builtin.parent)) / builtin.name
        override = Path(override_dir) if override_dir is not None else None
        self.override_dir = Path(os.path.realpath(override.parent)) / override.name if override is not None else None
        self.lkg_path = Path(lkg_path) if lkg_path is not None else None
        self._isolation_warning = isolation_warning
        self._lock = threading.RLock()
        self._cache = None

    @contextmanager
    def _write_lock(self):
        if self.lkg_path is not None:
            lock_path = self._lkg_path().with_suffix(".lock")
        else:
            lock_path = self.override_dir.parent / ".guidelines.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _lkg_path(self):
        path = self.lkg_path
        state = path.parent.parent
        if state.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not _inside(state, path):
            raise GuidelineError("unsafe guideline LKG path")
        return path

    def _read_lkg(self, builtin_hash):
        try:
            saved = _read_json(self._lkg_path().read_text(encoding="utf-8"))
            if saved["builtin_hash"] == builtin_hash:
                return policy_from_snapshot(saved, saved["guidelines_hash"])
        except (OSError, TypeError, KeyError, ValueError, RecursionError):
            pass
        return None

    def _update_lkg(self, builtin_stamp, override_stamp, builtin_hash, policy):
        if self.lkg_path is None or (policy is None and not self.lkg_path.exists()):
            return
        with self._write_lock():
            path = self._lkg_path()
            current, problems = _inventory(self.override_dir, override=True)
            if policy is None:
                if not current and not problems:
                    path.unlink(missing_ok=True)
            elif not problems and current == override_stamp and _inventory(self.builtin_dir)[0] == builtin_stamp:
                payload = {"builtin_hash": builtin_hash, **snapshot_payload(policy)}
                try:
                    if _read_json(path.read_text(encoding="utf-8")) == payload:
                        return
                except (OSError, ValueError, RecursionError):
                    pass
                review_store._atomic_write_json(str(path), payload)

    def _resolve(self):
        with self._lock:
            builtin_inventory, builtin_issues = _inventory(self.builtin_dir)
            override_inventory, issues = {}, []
            if self._isolation_warning:
                _issue(issues, ".", "git", self._isolation_warning)
            elif self.override_dir is not None:
                override_inventory, issues = _inventory(self.override_dir, override=True)

            # Include LKG identity, so a valid write by a different process can
            # become the fallback even while the current override stays broken.
            lkg_stamp = None
            if self.lkg_path is not None:
                try:
                    info = self.lkg_path.lstat()
                    lkg_stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    lkg_stamp = (type(exc), exc.errno)
            key = (builtin_inventory, override_inventory, list(issues), lkg_stamp)
            if not builtin_issues and self._cache is not None and key == self._cache[0]:
                return self._cache[1:]

            builtin_files = _read_files(self.builtin_dir, builtin_inventory, builtin_issues)
            builtin_hash = hashlib.sha256(json.dumps(
                builtin_files, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            try:
                builtin = _read_json(builtin_files.pop("policy.json"))
            except (KeyError, ValueError, RecursionError) as exc:
                _issue(builtin_issues, "policy.json", "", f"cannot read builtin policy: {exc}")
            if not builtin_issues:
                _validate_layer(builtin, builtin_files, builtin_issues)
            if builtin_issues:
                return None, builtin_issues

            builtin_referenced = {rel: builtin_files[rel] for rel in guidelines.referenced_files(builtin)}
            effective = _Policy(builtin, builtin_referenced)
            custom = _read_files(self.override_dir, override_inventory, issues, override=True)
            if custom:
                merged = _effective_policy(builtin, custom.get(OVERRIDE_POLICY), issues)
                files = {**builtin_files, **{rel: body for rel, body in custom.items() if rel != OVERRIDE_POLICY}}
                _validate_layer(merged, files, issues, custom)
                if not any(issue["severity"] == "error" for issue in issues):
                    selected = set(guidelines.referenced_files(merged)) | (custom.keys() - {OVERRIDE_POLICY})
                    effective = _Policy(
                        merged, {rel: files[rel] for rel in selected},
                        source="override" if OVERRIDE_POLICY in custom or builtin_files.keys() & custom.keys() else "custom",
                        override_files=custom,
                    )

            if any(issue["severity"] == "error" for issue in issues):
                # A failed Git boundary check must not load earlier override data.
                saved = self._read_lkg(builtin_hash) if self.lkg_path and not self._isolation_warning else None
                if saved is not None:
                    effective = saved
                    effective.guidelines_source = "lkg"
                    effective.override_files = tuple(sorted(
                        {rel for rel, body in saved.guideline_files.items() if builtin_files.get(rel) != body}
                        | ({OVERRIDE_POLICY} if saved != builtin else set())
                    ))
                else:
                    effective.guidelines_source = "builtin_fallback"
                first = next(item for item in issues if item["severity"] == "error")
                effective.guidelines_warning = (
                    f"{first['file']}: {first['message']} Using {effective.guidelines_source}."
                )
                LOG.warning("%s", effective.guidelines_warning)
            elif self.override_dir is not None:
                try:
                    self._update_lkg(builtin_inventory, override_inventory, builtin_hash, effective if custom else None)
                except (OSError, GuidelineError) as exc:
                    effective.guidelines_warning = f"Cannot update guideline LKG: {exc}"
                    _issue(issues, ".", "lkg", effective.guidelines_warning, severity="warning")
                    LOG.warning("%s", effective.guidelines_warning)
                    self._cache = None
                    return effective, issues

            self._cache = (key, effective, issues)
            return effective, issues

    def validate(self) -> list[dict]:
        """Return diagnostics for the current layers, even when runtime uses a fallback."""
        return copy.deepcopy(self._resolve()[1])

    def load_policy(self) -> dict:
        policy, issues = self._resolve()
        if policy is None:
            first = issues[0]
            raise GuidelineError(f"{first['file']}: {first['field']}: {first['message']}")
        return copy.deepcopy(policy)

    def read(self, rel: str) -> str:
        policy = self.load_policy()
        if rel not in policy.guideline_files:
            raise GuidelineError(f"missing guideline file: {rel!r}")
        return policy.guideline_files[rel]

    def source(self, rel: str) -> str | None:
        policy = self.load_policy()
        if rel in policy.override_files:
            return "override" if rel == OVERRIDE_POLICY or (self.builtin_dir / rel).is_file() else "custom"
        if rel in policy.guideline_files:
            return "builtin"
        return None

    def write_file(self, rel: str, content: str) -> None:
        if self.override_dir is None or self._isolation_warning:
            raise GuidelineError(self._isolation_warning or "no guideline override directory configured")
        if not isinstance(rel, str) or not _allowed_path(rel):
            raise GuidelineError(f"file is outside the override allowlist: {rel!r}")
        if len(content.encode("utf-8")) > MAX_OVERRIDE_BYTES:
            raise GuidelineError("override exceeds 128 KiB")
        with self._lock, self._write_lock():
            path = _safe_path(self.override_dir, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            _safe_path(self.override_dir, rel)
            review_store._atomic_write_text(str(path), content)
            self._cache = None

    def delete_file(self, rel: str) -> bool:
        """Remove a single override/custom file under custom/guidelines/ (restoring builtin)."""
        if self.override_dir is None or self._isolation_warning:
            raise GuidelineError(self._isolation_warning or "no guideline override directory configured")
        if not isinstance(rel, str) or not _allowed_path(rel):
            raise GuidelineError(f"file is outside the override allowlist: {rel!r}")
        with self._lock, self._write_lock():
            path = _safe_path(self.override_dir, rel)
            if not path.exists() and not path.is_symlink():
                return False
            path.unlink()
            parent = path.parent
            root_real = Path(os.path.realpath(self.override_dir))
            while parent != self.override_dir and Path(os.path.realpath(parent)) != root_real:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            self._cache = None
            if self.lkg_path is not None:
                current, problems = _inventory(self.override_dir, override=True)
                if not current and not problems:
                    self._lkg_path().unlink(missing_ok=True)
            return True

    def list_files(self) -> list[dict]:
        """Return sorted inventory of all visible builtin/override/custom guideline files."""
        policy = self.load_policy()
        rels = set(policy.guideline_files)
        if self.override_dir is not None and not self._isolation_warning:
            inv, _ = _inventory(self.override_dir, override=True)
            rels.update(inv)
        rels.add(OVERRIDE_POLICY)
        out = []
        for rel in sorted(rels):
            if not _allowed_path(rel):
                continue
            if rel == OVERRIDE_POLICY:
                exists_ov = bool(
                    self.override_dir is not None
                    and not self._isolation_warning
                    and (self.override_dir / OVERRIDE_POLICY).is_file()
                )
                src = "override" if exists_ov else "builtin"
            else:
                src = self.source(rel) or "builtin"
            out.append({"path": rel, "source": src})
        return out


def init_custom_dir(custom_dir: Path | str | None = None) -> dict:
    """Create HERMES_HOME/custom/guidelines/ structure without overwriting existing user files."""
    home = Path(os.path.realpath(config.HERMES_HOME))
    if custom_dir is None:
        custom_setting = config.CFG.get("custom_dir") or "custom"
        if not isinstance(custom_setting, str) or "\x00" in custom_setting:
            raise GuidelineError("custom_dir must be a valid path string.")
        root = Path(os.path.realpath(config.path(custom_setting)))
    else:
        root = Path(os.path.realpath(os.path.expanduser(str(custom_dir))))
    warning = _git_isolation_warning(home, root, config.resolve_bin("git"))
    if warning:
        raise GuidelineError(warning)
    gdir = root / "guidelines"
    created: list[str] = []
    for sub in ("", "00-core", "10-domains", "20-engines", "30-stages"):
        target = gdir / sub if sub else gdir
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created.append(str(target))
    ov_path = gdir / OVERRIDE_POLICY
    if not ov_path.exists():
        review_store._atomic_write_text(str(ov_path), "{}\n")
        created.append(str(ov_path))
    return {"custom_dir": str(root), "guidelines_dir": str(gdir), "created": created}


@functools.lru_cache(maxsize=1)
def _default_store(home, custom_dir, builtin_dir, git):
    warning = (_git_isolation_warning(home, custom_dir, git) if custom_dir is not None
               else "custom_dir must be a valid path string.")
    return GuidelineStore(
        builtin_dir, custom_dir / "guidelines" if custom_dir is not None else None,
        lkg_path=home / ".lookout-state" / "lkg" / "guidelines.lkg.json",
        isolation_warning=warning,
    )


def default_store() -> GuidelineStore:
    home = Path(os.path.realpath(config.HERMES_HOME))
    custom_setting = config.CFG.get("custom_dir") or "custom"
    custom_dir = (Path(os.path.realpath(config.path(custom_setting)))
                  if isinstance(custom_setting, str) and "\x00" not in custom_setting else None)
    return _default_store(home, custom_dir, guidelines.default_guidelines_dir(), config.resolve_bin("git"))


def validate() -> list[dict]:
    return default_store().validate()


def guidelines_source() -> str:
    return guidelines_status()["guidelines_source"]


def guidelines_warning() -> str | None:
    return guidelines_status()["guidelines_warning"]


def guidelines_status() -> dict:
    policy, issues = default_store()._resolve()
    if policy is None:
        first = issues[0]
        return {
            "guidelines_source": "unavailable",
            "guidelines_warning": f"{first['file']}: {first['field']}: {first['message']}",
        }
    return {
        "guidelines_source": policy.guidelines_source,
        "guidelines_warning": policy.guidelines_warning,
    }
