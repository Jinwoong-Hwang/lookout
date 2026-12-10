"""0-LLM guideline preview, ReDoS smoke check, and isolated sandbox dry-run / A-B test manager.

Import-safe: importing this module performs zero side effects (no CFG mutation,
no ghclient monkeypatching, no DB/network I/O). All sandbox pipeline execution
runs in a dedicated `python3 -m src.guideline_test_worker` subprocess with
`LOOKOUT_SANDBOX=1`.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import config, guideline_store, handler, review_store
from .guidelines import GuidelineError

SANDBOX_ENV = "LOOKOUT_SANDBOX"
PREVIEW_SUBPROCESS_TIMEOUT = 5.0
GH_FETCH_TIMEOUT = 15.0
DEFAULT_LEASE_SECONDS = 2100
MAX_CONCURRENT_GUIDELINE_TESTS = 1
NON_DETERMINISM_NOTE = (
    "1회 LLM 비교는 비결정성 잡음이 포함되므로 참고용입니다. "
    "0-LLM 분류·관점·프롬프트 차이를 1차 지표로 확인하세요."
)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_ADVERSARIAL_CORPUS = (
    "a" * 32 + "!",
    "/" * 32 + "x",
    " " * 32 + "z",
    "0" * 32 + "a",
    "ab" * 20 + "!",
)


def sandbox_root() -> Path:
    return Path(os.path.realpath(config.path(".replay"))) / "sandbox"


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise ValueError(f"invalid sandbox run_id: {run_id!r}")
    return run_id


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    review_store._atomic_write_json(str(path), data)


def copy_live_db(dest: Path | str) -> str:
    """Copy the live SQLite DB once via sqlite3.backup into `dest`."""
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    live = os.path.expanduser("~/hermes-pr/db/kanban.sqlite")
    if not os.path.isfile(live):
        live = config.path(config.CFG.get("db_path") or "db/kanban.sqlite")
    if dest_path.exists():
        dest_path.unlink()
    if not os.path.isfile(live):
        return "(fresh)"
    src_conn = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(dest_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        src_conn.close()
        dst_conn.close()
    return live


@contextlib.contextmanager
def acquire_local_repo_lock(local_repo: str):
    """Serialize concurrent `--local-repo` runs that register/prune `.git/worktrees`."""
    repo_real = os.path.realpath(os.path.expanduser(local_repo))
    digest = hashlib.sha256(repo_real.encode("utf-8")).hexdigest()[:16]
    lock_dir = sandbox_root() / ".repo-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{digest}.lock"
    with os.fdopen(os.open(str(lock_path), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _copy_override_tree(src_dir: Path | None, dst_dir: Path) -> None:
    """Copy allowed regular files from `src_dir` into `dst_dir`, ignoring symlinks."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src_dir is None or not src_dir.is_dir():
        return
    src_real = Path(os.path.realpath(src_dir))
    for root, dirs, files in os.walk(src_real):
        # Never traverse symlinked directories
        dirs[:] = [d for d in sorted(dirs) if not (Path(root) / d).is_symlink()]
        for fname in sorted(files):
            fpath = Path(root) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(src_real).as_posix()
            if not guideline_store._allowed_path(rel):
                continue
            raw = fpath.read_bytes()
            if len(raw) > guideline_store.MAX_OVERRIDE_BYTES:
                continue
            out = guideline_store._safe_path(dst_dir, rel)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(raw)


def _apply_draft_files(dst_dir: Path, draft_files: dict[str, str] | None) -> None:
    """Validate and overlay unsaved draft files onto a scratch override dir."""
    if not draft_files:
        return
    if not isinstance(draft_files, dict):
        raise GuidelineError("draft_files must be an object mapping relative path to content")
    dst_real = Path(os.path.realpath(dst_dir))
    dst_real.mkdir(parents=True, exist_ok=True)
    for rel, content in draft_files.items():
        if not isinstance(rel, str) or not guideline_store._allowed_path(rel):
            raise GuidelineError(f"draft file is outside the override allowlist: {rel!r}")
        if content is None:
            target = guideline_store._safe_path(dst_real, rel)
            target.unlink(missing_ok=True)
            continue
        if not isinstance(content, str):
            raise GuidelineError(f"draft file content must be a string: {rel!r}")
        if len(content.encode("utf-8")) > guideline_store.MAX_OVERRIDE_BYTES:
            raise GuidelineError(f"draft file exceeds 128 KiB: {rel!r}")
        target = guideline_store._safe_path(dst_real, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        guideline_store._safe_path(dst_real, rel)
        target.write_text(content, encoding="utf-8")


def collect_policy_regexes(policy: dict) -> list[dict]:
    """Collect all regex patterns from a merged policy with source metadata."""
    out: list[dict] = []
    sync_pat = policy.get("sync_patterns") or {}
    for key in ("branch_regex", "title_regex"):
        for idx, pat in enumerate(sync_pat.get(key) or []):
            if isinstance(pat, str):
                out.append({"field": f"sync_patterns.{key}[{idx}]", "pattern": pat})
    for tname, tcfg in (policy.get("types") or {}).items():
        if not isinstance(tcfg, dict):
            continue
        for idx, pat in enumerate(tcfg.get("added_line_regex") or []):
            if isinstance(pat, str):
                out.append({"field": f"types.{tname}.added_line_regex[{idx}]", "pattern": pat})
    for idx, sig in enumerate(policy.get("risk_signals") or []):
        if not isinstance(sig, dict):
            continue
        sid = sig.get("id") or str(idx)
        for ridx, pat in enumerate(sig.get("added_line_regex") or []):
            if isinstance(pat, str):
                out.append({"field": f"risk_signals.{sid}.added_line_regex[{ridx}]", "pattern": pat})
    return out


def run_regex_smoke_in_subprocess(
    patterns: list[str] | list[dict],
    *,
    timeout: float = PREVIEW_SUBPROCESS_TIMEOUT,
) -> list[dict]:
    """Run regex patterns against an adversarial corpus in a time-bounded subprocess."""
    items: list[dict] = []
    for idx, item in enumerate(patterns or []):
        if isinstance(item, str):
            items.append({"field": f"regex[{idx}]", "pattern": item})
        elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
            items.append({"field": str(item.get("field") or f"regex[{idx}]"), "pattern": item["pattern"]})
    if not items:
        return []
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "src.guideline_test_worker", "--mode", "regex-smoke"],
            input=json.dumps({"patterns": items}, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=Path(__file__).resolve().parents[1],
            env=env,
        )
    except subprocess.TimeoutExpired:
        return [{
            "severity": "error",
            "file": guideline_store.OVERRIDE_POLICY,
            "field": "regex",
            "message": f"regex smoke check timed out after {timeout:.1f}s (possible ReDoS)",
        }]
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
        return [{
            "severity": "error",
            "file": guideline_store.OVERRIDE_POLICY,
            "field": "regex",
            "message": f"regex smoke worker failed: {msg}",
        }]
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return [{
            "severity": "error",
            "file": guideline_store.OVERRIDE_POLICY,
            "field": "regex",
            "message": f"invalid regex smoke output: {exc}",
        }]
    return list(data.get("issues") or [])


def _fetch_pr_for_preview(
    repo: str,
    pr_number: int,
    *,
    card_id: int | None = None,
    timeout: float = GH_FETCH_TIMEOUT,
) -> dict:
    """Fetch PR metadata & diff in the parent process (network-bounded, outside 5s CPU worker)."""
    from . import db

    title = ""
    author = "unknown"
    base_ref = "main"
    head_ref = ""
    head_sha = ""
    if card_id is not None:
        with db.connect() as c:
            card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
            if not card:
                raise ValueError(f"card #{card_id} not found")
            repo = card["repo"]
            pr_number = int(card["pr_number"])
            head_sha = card["head_sha"] or ""
            base_ref = card["base_sha"] or base_ref
            try:
                payload = json.loads(card["payload"] or "{}")
            except ValueError:
                payload = {}
            if isinstance(payload, dict):
                title = str(payload.get("title") or "")
                author = str(payload.get("author") or author)
                head_ref = str(payload.get("head_ref") or "")
    if not repo or not pr_number:
        raise ValueError("repo and pr_number (or card_id) are required when diff_text is not provided")

    gh_bin = config.resolve_bin(config.CFG.get("gh_bin") or "gh")
    env = config.subprocess_env()
    view_proc = subprocess.run(
        [
            gh_bin, "pr", "view", str(pr_number), "--repo", repo,
            "--json", "title,author,baseRefName,headRefName,headRefOid",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if view_proc.returncode == 0 and view_proc.stdout.strip():
        info = json.loads(view_proc.stdout)
        title = str(info.get("title") or title)
        auth_obj = info.get("author")
        if isinstance(auth_obj, dict) and auth_obj.get("login"):
            author = str(auth_obj["login"])
        base_ref = str(info.get("baseRefName") or base_ref)
        head_ref = str(info.get("headRefName") or head_ref)
        head_sha = str(info.get("headRefOid") or head_sha)

    diff_proc = subprocess.run(
        [gh_bin, "pr", "diff", str(pr_number), "--repo", repo],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if diff_proc.returncode != 0:
        err = (diff_proc.stderr or diff_proc.stdout or "").strip()[:300]
        raise RuntimeError(f"gh pr diff failed for {repo}#{pr_number}: {err}")
    return {
        "repo": repo,
        "pr_number": int(pr_number),
        "title": title or f"{repo}#{pr_number}",
        "author": author,
        "base_ref": base_ref,
        "head_ref": head_ref or f"pr-{pr_number}",
        "head_sha": head_sha or "0" * 40,
        "diff_text": diff_proc.stdout or "",
    }


def _snapshot_runtime_for_preview(*, offline: bool = False) -> dict:
    """Capture read-only engine/settings snapshot in parent so 5s CPU worker stays fast & DB-free."""
    from . import db, engines

    if offline:
        avail = {e: {"installed": True, "logged_in": True, "ready": True} for e in engines.ENGINES}
        codex_list = [{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high", "xhigh"]}]
        agy_list = list(engines.AGY_FALLBACK_MODELS)
    else:
        avail = engines.availability()
        codex_list = engines.codex_models()
        agy_list = engines.agy_models()

    review_defaults = None
    auto_pool = None
    db_file = config.path(config.CFG.get("db_path") or "db/kanban.sqlite")
    if os.path.isfile(db_file):
        try:
            with db.connect() as c:
                review_defaults = engines.review_defaults(c)
                auto_pool = engines.auto_pool(c)
        except Exception:  # noqa: BLE001
            pass

    return {
        "availability": avail,
        "codex_models": codex_list,
        "agy_models": agy_list,
        "review_defaults": review_defaults,
        "auto_pool": auto_pool,
    }


def preview_review_plan(
    *,
    repo: str = "preview/repo",
    pr_number: int = 1,
    card_id: int | None = None,
    title: str = "",
    diff_text: str | None = None,
    base_ref: str = "main",
    head_ref: str = "preview",
    head_sha: str = "",
    author: str = "preview-author",
    override_dir: str | None = None,
    draft_files: dict[str, str] | None = None,
    engine: str | None = None,
    no_custom: bool = False,
    offline: bool = False,
    timeout: float = PREVIEW_SUBPROCESS_TIMEOUT,
) -> dict:
    """Run a 0-LLM deterministic preview inside a 5s CPU-bounded subprocess."""
    if diff_text is None:
        fetched = _fetch_pr_for_preview(repo, pr_number, card_id=card_id)
        repo = fetched["repo"]
        pr_number = fetched["pr_number"]
        title = title or fetched["title"]
        author = fetched["author"]
        base_ref = fetched["base_ref"]
        head_ref = fetched["head_ref"]
        head_sha = head_sha or fetched["head_sha"]
        diff_text = fetched["diff_text"]
    else:
        title = title or f"{repo}#{pr_number}"
        head_sha = head_sha or ("a" * 40)

    tmp_root = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-preview-")))
    try:
        cand_override: str | None = None
        if not no_custom or draft_files:
            ov_dst = tmp_root / "override"
            if not no_custom:
                if override_dir is not None:
                    src_ov = Path(os.path.realpath(os.path.expanduser(override_dir)))
                else:
                    store = guideline_store.default_store()
                    src_ov = store.override_dir if not store._isolation_warning else None
                _copy_override_tree(src_ov, ov_dst)
            _apply_draft_files(ov_dst, draft_files)
            cand_override = str(ov_dst)

        runtime_snap = _snapshot_runtime_for_preview(offline=offline or (diff_text is not None and card_id is None))
        spec = {
            "builtin_dir": os.path.realpath(guideline_store.default_store().builtin_dir),
            "override_dir": cand_override,
            "repo": repo,
            "pr_number": int(pr_number),
            "title": title,
            "author": author,
            "base_ref": base_ref,
            "head_ref": head_ref,
            "head_sha": head_sha,
            "diff_text": diff_text,
            "engine": engine,
            "runtime": runtime_snap,
        }
        spec_path = tmp_root / "spec.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "src.guideline_test_worker", "--mode", "preview", "--spec", str(spec_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=Path(__file__).resolve().parents[1],
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "timed_out": True,
                "validation": [{
                    "severity": "error",
                    "file": guideline_store.OVERRIDE_POLICY,
                    "field": "regex",
                    "message": f"preview timed out after {timeout:.1f}s (possible ReDoS)",
                }],
            }
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:500]
            return {
                "ok": False,
                "error": f"preview worker failed: {err}",
                "validation": [{
                    "severity": "error",
                    "file": guideline_store.OVERRIDE_POLICY,
                    "field": "preview",
                    "message": err,
                }],
            }
        return json.loads(proc.stdout)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _norm_level(finding: dict) -> str:
    lvl = str(finding.get("blocking_level") or "").strip().lower()
    if lvl in ("blocking", "non_blocking", "nit"):
        return lvl
    sev = str(finding.get("severity") or "").strip().lower()
    return "blocking" if sev in ("critical", "high", "blocking") else ("nit" if sev == "nit" else "non_blocking")


def compare_findings(a_findings: list[dict], b_findings: list[dict]) -> dict:
    """Compare findings between arm A (builtin) and arm B (candidate) using span overlap & rule."""
    a_list = list(a_findings or [])
    b_list = list(b_findings or [])
    matched_b: set[int] = set()
    unchanged: list[dict] = []
    level_changed: list[dict] = []
    removed: list[dict] = []

    for a in a_list:
        a_file = str(a.get("file") or "")
        a_span = handler._parse_line_span(a.get("line"))
        a_rule = handler._stable_rule(a)
        best_idx = None
        best_score = -1
        for idx, b in enumerate(b_list):
            if idx in matched_b:
                continue
            if str(b.get("file") or "") != a_file:
                continue
            b_span = handler._parse_line_span(b.get("line"))
            b_rule = handler._stable_rule(b)
            same_rule = bool(a_rule and a_rule == b_rule)
            overlap = handler._spans_overlap(a_span, b_span, margin=5)
            if not same_rule and not overlap:
                continue
            score = (2 if same_rule else 0) + (1 if overlap else 0)
            if score > best_score:
                best_score = score
                best_idx = idx
        if best_idx is None:
            removed.append(a)
        else:
            matched_b.add(best_idx)
            b = b_list[best_idx]
            la, lb = _norm_level(a), _norm_level(b)
            if la != lb:
                level_changed.append({"before": a, "after": b, "from_level": la, "to_level": lb})
            else:
                unchanged.append({"before": a, "after": b, "level": lb})

    added = [b for idx, b in enumerate(b_list) if idx not in matched_b]
    return {
        "added": added,
        "removed": removed,
        "level_changed": level_changed,
        "unchanged": unchanged,
        "summary": {
            "a_total": len(a_list),
            "b_total": len(b_list),
            "added": len(added),
            "removed": len(removed),
            "level_changed": len(level_changed),
            "unchanged": len(unchanged),
        },
    }


def estimate_sandbox_cost(
    repo: str,
    pr_number: int,
    *,
    compare: bool = False,
    auto_mode: bool = False,
    local_repo: str = "",
) -> dict:
    """Return upfront estimate of LLM calls, clone status, and non-determinism note."""
    arms = 2 if compare else 1
    min_calls = arms
    max_calls = arms * (5 if auto_mode else 3)
    needs_clone = False
    if not local_repo:
        slug = (repo or "").replace("/", "__")
        scratch_repo = sandbox_root() / "shared_repos" / slug
        needs_clone = not (scratch_repo / ".git").is_dir()
    return {
        "repo": repo,
        "pr_number": int(pr_number),
        "arms": arms,
        "estimated_llm_calls": {"min": min_calls, "max": max_calls},
        "needs_clone": needs_clone,
        "mode": "auto" if auto_mode else "single",
        "non_determinism_note": NON_DETERMINISM_NOTE,
    }


def _active_lock_path() -> Path:
    return sandbox_root() / ".active.lock"


def _active_meta_path() -> Path:
    return sandbox_root() / ".active.json"


def _state_path(run_id: str) -> Path:
    return sandbox_root() / _validate_run_id(run_id) / "state.json"


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_json_safe(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _reconcile_active_lock() -> dict | None:
    """Inspect `.active.json` and recover stale/dead runs. Returns active meta if still live."""
    meta = _read_json_safe(_active_meta_path())
    if not meta:
        return None
    run_id = meta.get("run_id") or ""
    pid = meta.get("pid")
    lease_until = float(meta.get("lease_until") or 0)
    now = time.time()
    alive = _pid_alive(pid) if isinstance(pid, int) else False
    if alive and now < lease_until:
        return meta
    # Stale or dead worker: mark state failed if not already terminal
    if run_id and _RUN_ID_RE.match(str(run_id)):
        sp = _state_path(str(run_id))
        st = _read_json_safe(sp)
        if st and st.get("status") not in ("done", "failed", "cancelled"):
            st["status"] = "failed"
            st["error"] = "stale_worker_recovered"
            st["finished_at"] = now
            _atomic_write_json(sp, st)
    _active_meta_path().unlink(missing_ok=True)
    return None


def start_sandbox_test(
    repo: str,
    pr_number: int,
    *,
    compare: bool = False,
    override_dir: str | None = None,
    draft_files: dict[str, str] | None = None,
    no_custom: bool = False,
    engine: str | None = None,
    model_axis: str = "base",
    auto_mode: bool = False,
    local_repo: str = "",
    base_ref: str = "",
    head_sha: str = "",
    title: str = "",
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict:
    """Spawn an isolated `guideline_test_worker` subprocess for dry-run or A/B comparison."""
    from . import engines as engines_mod

    if model_axis not in ("base", "deep", "advanced"):
        raise ValueError(f"invalid model_axis for sandbox single mode: {model_axis!r}")
    chosen_engine = (engine or "").strip()
    if chosen_engine and chosen_engine not in engines_mod.ENGINES:
        raise ValueError(f"unsupported engine: {chosen_engine!r}")
    if not auto_mode and not chosen_engine:
        chosen_engine = config.CFG.get("default_review_engine") or "codex"
        if chosen_engine not in engines_mod.ENGINES:
            chosen_engine = "codex"

    root = sandbox_root()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = _active_lock_path()
    with os.fdopen(os.open(str(lock_path), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "a") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            active = _reconcile_active_lock()
            if active is not None:
                return {
                    "ok": False,
                    "error": "busy",
                    "message": f"another guideline sandbox test is already running ({active.get('run_id')})",
                    "active_run_id": active.get("run_id"),
                }

            run_id = f"sbx-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            run_dir = root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)

            base_db = run_dir / "base.sqlite"
            db_source = copy_live_db(base_db)

            cand_override: str | None = None
            if not no_custom or draft_files:
                ov_dst = run_dir / "candidate_guidelines"
                if not no_custom:
                    if override_dir is not None:
                        src_ov = Path(os.path.realpath(os.path.expanduser(override_dir)))
                    else:
                        store = guideline_store.default_store()
                        src_ov = store.override_dir if not store._isolation_warning else None
                    _copy_override_tree(src_ov, ov_dst)
                _apply_draft_files(ov_dst, draft_files)
                cand_override = str(ov_dst)

            estimate = estimate_sandbox_cost(
                repo, pr_number, compare=compare, auto_mode=auto_mode, local_repo=local_repo,
            )
            now = time.time()
            lease_until = now + max(60, int(lease_seconds))
            spec = {
                "run_id": run_id,
                "run_dir": str(run_dir),
                "shared_repos_dir": str(root / "shared_repos"),
                "base_db": str(base_db),
                "db_source": db_source,
                "builtin_dir": os.path.realpath(guideline_store.default_store().builtin_dir),
                "candidate_override_dir": cand_override,
                "repo": repo,
                "pr_number": int(pr_number),
                "compare": bool(compare),
                "no_custom": bool(no_custom),
                "auto_mode": bool(auto_mode),
                "engine": chosen_engine,
                "model_axis": model_axis,
                "local_repo": os.path.realpath(os.path.expanduser(local_repo)) if local_repo else "",
                "base_ref": base_ref,
                "head_sha": head_sha,
                "title": title,
                "lease_until": lease_until,
                "estimate": estimate,
            }
            spec_path = run_dir / "spec.json"
            _atomic_write_json(spec_path, spec)

            state = {
                "run_id": run_id,
                "repo": repo,
                "pr_number": int(pr_number),
                "compare": bool(compare),
                "mode": "auto" if auto_mode else "single",
                "engine": chosen_engine,
                "model_axis": model_axis,
                "status": "queued",
                "phase": "starting",
                "started_at": now,
                "updated_at": now,
                "lease_until": lease_until,
                "pid": None,
                "pgid": None,
                "estimate": estimate,
                "non_determinism_note": NON_DETERMINISM_NOTE,
            }
            sp = run_dir / "state.json"
            _atomic_write_json(sp, state)

            log_path = run_dir / "worker.log"
            env = {**os.environ, SANDBOX_ENV: "1", "PYTHONUNBUFFERED": "1"}
            with open(log_path, "wb") as log_fh:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "src.guideline_test_worker", "--mode", "sandbox", "--spec", str(spec_path)],
                    cwd=Path(__file__).resolve().parents[1],
                    env=env,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = proc.pid
            state["status"] = "running"
            state["pid"] = proc.pid
            state["pgid"] = pgid
            state["updated_at"] = time.time()
            _atomic_write_json(sp, state)
            _atomic_write_json(
                _active_meta_path(),
                {"run_id": run_id, "pid": proc.pid, "pgid": pgid, "lease_until": lease_until},
            )
            return {
                "ok": True,
                "run_id": run_id,
                "status": "running",
                "pid": proc.pid,
                "pgid": pgid,
                "state_path": str(sp),
                "estimate": estimate,
            }
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def read_sandbox_status(run_id: str) -> dict | None:
    """Read `state.json` for `run_id`, marking dead non-terminal workers as failed."""
    sp = _state_path(run_id)
    st = _read_json_safe(sp)
    if st is None:
        return None
    if st.get("status") in ("queued", "running"):
        pid = st.get("pid")
        if isinstance(pid, int) and not _pid_alive(pid):
            st["status"] = "failed"
            st["error"] = st.get("error") or "worker_exited_unexpectedly"
            st["finished_at"] = time.time()
            _atomic_write_json(sp, st)
            active = _read_json_safe(_active_meta_path())
            if active and active.get("run_id") == run_id:
                _active_meta_path().unlink(missing_ok=True)
    return st


def list_sandbox_runs(limit: int = 20) -> list[dict]:
    """List recent sandbox test runs newest-first."""
    root = sandbox_root()
    if not root.is_dir():
        return []
    runs: list[dict] = []
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        st = _read_json_safe(child / "state.json")
        if st:
            runs.append(st)
    runs.sort(key=lambda item: float(item.get("started_at") or 0), reverse=True)
    return runs[: max(1, int(limit))]


def cancel_sandbox_test(run_id: str) -> dict:
    """Terminate the sandbox worker process group and mark `state.json` cancelled."""
    sp = _state_path(run_id)
    st = _read_json_safe(sp)
    if st is None:
        return {"ok": False, "error": "not_found", "run_id": run_id}
    if st.get("status") in ("done", "failed", "cancelled"):
        return {"ok": True, "run_id": run_id, "status": st["status"], "already_terminal": True}

    pgid = st.get("pgid") or st.get("pid")
    if isinstance(pgid, int) and pgid > 0:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
        deadline = time.time() + 1.5
        while time.time() < deadline and _pid_alive(int(st.get("pid") or pgid)):
            time.sleep(0.05)
        if _pid_alive(int(st.get("pid") or pgid)):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    st["status"] = "cancelled"
    st["phase"] = "cancelled"
    st["finished_at"] = time.time()
    st["updated_at"] = st["finished_at"]
    _atomic_write_json(sp, st)
    active = _read_json_safe(_active_meta_path())
    if active and active.get("run_id") == run_id:
        _active_meta_path().unlink(missing_ok=True)
    return {"ok": True, "run_id": run_id, "status": "cancelled"}


def wait_sandbox_test(run_id: str, *, poll_interval: float = 0.25) -> dict:
    """Poll `read_sandbox_status` until terminal; forwards SIGINT to cancel worker pgid."""
    prev_handler = None
    installed = False

    def _on_sigint(_signum, _frame):
        cancel_sandbox_test(run_id)
        raise KeyboardInterrupt

    try:
        prev_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _on_sigint)
        installed = True
    except ValueError:
        # Not in main thread
        pass

    try:
        while True:
            st = read_sandbox_status(run_id)
            if st is None:
                return {"run_id": run_id, "status": "failed", "error": "state_missing"}
            if st.get("status") in ("done", "failed", "cancelled"):
                return st
            time.sleep(poll_interval)
    finally:
        if installed and prev_handler is not None:
            signal.signal(signal.SIGINT, prev_handler)
