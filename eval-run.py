#!/usr/bin/env python3
"""Lookout long-term review quality evaluation CLI.

Supports two complementary tracks:
- Track A (Online, 0-LLM): `telemetry` reads `db/kanban.sqlite` strictly read-only
  to report live precision, recall-gap, grounding, and convergence trends.
- Track B (Offline, Reproducible A/B):
  - `init-dataset`: mines a stratified golden PR suite into local `.eval/datasets/`
  - `run`: runs 1+ targets (`name=git_ref[:pipeline]`) in isolated git worktrees
    with fresh scratch DBs, identical pinned models, and 3-layer GitHub write blocking,
    persisting versioned `NormalizedReviewRun` JSONs in `.eval/runs/`
  - `score` / `rescore`: scores or re-scores saved raw runs at zero LLM cost
  - `unblind`: decodes blind human audit sheets and optionally enriches dataset rubrics

Security boundary:
- All company PR datasets, raw runs, blind sheets, and scorecards live exclusively
  under `.eval/` (gitignored). Never commit `.eval/` artifacts.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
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
import traceback
from pathlib import Path
from typing import Any

HOME = os.path.dirname(os.path.abspath(__file__))
if HOME not in sys.path:
    sys.path.insert(0, HOME)

from src import eval_metrics  # noqa: E402

MAX_REPEATS = 5
DEFAULT_CASE_TIMEOUT_SEC = 1800
GH_TIMEOUT_SEC = 30
_TARGET_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
_WORKING_TREE_REFS = (".", "WORKING_TREE", "WORKTREE")


class WriteViolation(AssertionError):
    """Raised if any code path attempts a GitHub write during evaluation."""


def _eval_root() -> Path:
    return Path(HOME) / ".eval"


def _default_live_db() -> str:
    local_db = os.path.join(HOME, "db", "kanban.sqlite")
    if os.path.isfile(local_db):
        return local_db
    home_db = os.path.expanduser("~/hermes-pr/db/kanban.sqlite")
    if os.path.isfile(home_db):
        return home_db
    return local_db


def _resolve_live_db(arg_db: str) -> tuple[str, bool]:
    if arg_db:
        return os.path.abspath(os.path.expanduser(arg_db)), False
    local_db = os.path.abspath(os.path.join(HOME, "db", "kanban.sqlite"))
    chosen = os.path.abspath(os.path.expanduser(_default_live_db()))
    return chosen, (os.path.realpath(chosen) != os.path.realpath(local_db))


def _notify_db_source(db_path: str, *, used_fallback: bool, always_stderr: bool = False) -> None:
    if used_fallback:
        print(f"체크아웃 DB가 없어 기본 경로를 읽습니다: {db_path}", file=sys.stderr)
    elif always_stderr:
        print(f"읽은 DB: {db_path}", file=sys.stderr)


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, data: Any) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_dataset_path(suite: str) -> Path:
    p = Path(os.path.expanduser(suite))
    if p.is_file():
        return p
    cand = _eval_root() / "datasets" / (suite if suite.endswith(".json") else f"{suite}.json")
    if cand.is_file():
        return cand
    raise SystemExit(f"데이터셋을 찾을 수 없습니다: {suite} (확인 경로: {cand})")


def _parse_target_spec(spec: str, default_pipeline: str) -> dict[str, str]:
    """Parse `name=git_ref` or `name=git_ref:pipeline`."""
    if "=" not in spec:
        raise SystemExit(f"--target 형식 오류 (예: origin=origin/main 또는 fork=HEAD:hybrid): {spec}")
    name, rest = spec.split("=", 1)
    name = name.strip()
    rest = rest.strip()
    if not name or not rest:
        raise SystemExit(f"--target 이름 또는 ref가 비어 있습니다: {spec}")
    # The name becomes part of temp-dir and run-file paths.
    if not _TARGET_NAME_RE.fullmatch(name) or name in (".", ".."):
        raise SystemExit(f"--target 이름에는 영문·숫자·`.`·`_`·`-`만 쓸 수 있습니다: {name}")
    pipeline = default_pipeline
    git_ref = rest
    if ":" in rest:
        ref_part, pipe_part = rest.rsplit(":", 1)
        if pipe_part in ("legacy", "hybrid"):
            git_ref = ref_part.strip()
            pipeline = pipe_part.strip()
    if git_ref in _WORKING_TREE_REFS:
        # The working tree would run with the operator's config.json, custom guidelines and LKG.
        raise SystemExit(f"작업 트리(`{git_ref}`)는 대상으로 쓸 수 없습니다. 변경을 커밋한 뒤 커밋 ref로 지정하세요.")
    return {"name": name, "git_ref": git_ref, "pipeline": pipeline}


def _git_rev_parse(ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", HOME, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise SystemExit(f"git ref를 해석할 수 없습니다: {ref}\n{proc.stderr.strip()}")
    return proc.stdout.strip()


# ── Subcommand: telemetry (Track A, Read-Only) ────────────────────────────────


def cmd_telemetry(args: argparse.Namespace) -> int:
    db_path, used_fallback = _resolve_live_db(args.db)
    data = eval_metrics.compute_live_telemetry(db_path, days=args.days)
    _notify_db_source(
        data["db_path"],
        used_fallback=used_fallback,
        always_stderr=bool(args.json and not args.out),
    )
    out_text = (
        json.dumps(data, ensure_ascii=False, indent=2)
        if args.json
        else eval_metrics.format_telemetry_markdown(data)
    )
    if args.out:
        out_p = Path(os.path.expanduser(args.out))
        _ensure_dir(out_p.parent)
        out_p.write_text(out_text + "\n", encoding="utf-8")
        print(f"텔레메트리 저장 완료: {out_p} (DB: {data['db_path']})")
    else:
        print(out_text)
    return 0


# ── Subcommand: init-dataset ──────────────────────────────────────────────────


def cmd_init_dataset(args: argparse.Namespace) -> int:
    db_path, used_fallback = _resolve_live_db(args.db)
    suite = args.suite or "core-v1"
    out_path = Path(os.path.expanduser(args.out)) if args.out else (_eval_root() / "datasets" / f"{suite}.json")
    if out_path.exists() and not args.force:
        raise SystemExit(f"이미 데이터셋이 존재합니다: {out_path} (덮어쓰려면 --force 사용)")
    ds = eval_metrics.build_dataset_draft(db_path, suite_name=suite, per_category=args.per_category)
    _notify_db_source(ds["source_db"], used_fallback=used_fallback)
    _write_json(out_path, ds)
    print(f"로컬 데이터셋 초안 생성 완료: {out_path} (총 {len(ds['cases'])}건 · DB: {ds['source_db']})")
    for c in ds["cases"]:
        mc = len(c["rubric"]["must_catch"])
        mnb = len(c["rubric"]["must_not_block"])
        print(f"  - [{c['category']:<15}] {c['repo']}#{c['pr_number']} @{c['head_sha'][:10]} | gate={c['rubric']['expected_gate']:<12} | must_catch={mc}, must_not_block={mnb}")
    return 0


# ── Isolated Worker (runs inside target git worktree subprocess) ──────────────


def _run_isolated_case_worker(args: argparse.Namespace) -> int:
    """Execute one eval case inside `args.target_dir` with 3-layer GitHub write blocking.

    This runs as a child subprocess spawned by `cmd_run` with `target_dir` prepended
    to `sys.path`, guaranteeing complete module isolation across git refs (`origin/main`
    vs `fork/dev` vs future branches).
    """
    target_dir = os.path.abspath(args.target_dir)
    case_data = _read_json(Path(args.case_json))
    out_path = Path(args.out_json)
    scratch_dir = os.path.abspath(args.scratch_dir)
    os.makedirs(scratch_dir, exist_ok=True)

    # Ensure target worktree's `src` is imported instead of host's `src`
    for mod_name in list(sys.modules):
        if mod_name == "src" or mod_name.startswith("src."):
            del sys.modules[mod_name]
    sys.path.insert(0, target_dir)

    t_start = time.time()
    result: dict[str, Any] = {
        "case_id": case_data["case_id"],
        "repo": case_data["repo"],
        "pr_number": int(case_data["pr_number"]),
        "category": case_data.get("category") or "unknown",
        "head_sha": str(case_data.get("head_sha") or ""),
        "base_sha": str(case_data.get("base_sha") or ""),
        "pass_index": int(args.pass_index),
        "status": "error",
        "card_final_status": "",
        "duration_sec": 0.0,
        "llm_calls": 0,
        "error": "",
        "findings": [],
        "posted_blocking_count": 0,
        "posted_non_blocking_count": 0,
        "verifier_rejected_count": 0,
        "draft_comments": [],
        "actual_gate": "pass_or_note",
        "stage_timings": {},
        "prompt_file_coverage": {"checked": 0, "missing": 0},
    }

    try:
        from src import config  # type: ignore

        # Inherit runtime CLI paths & auth env from host config.json only if target worktree lacks its own config.json
        host_cfg_path = os.path.join(HOME, "config.json")
        target_cfg_path = os.path.join(target_dir, "config.json")
        if os.path.isfile(host_cfg_path) and not os.path.isfile(target_cfg_path):
            try:
                host_cfg = json.loads(Path(host_cfg_path).read_text(encoding="utf-8"))
                for k in (
                    "gh_bin", "claude_bin", "codex_bin", "agy_bin", "env_file",
                    "my_github_login", "repos", "claude_timeout", "codex_timeout", "agy_timeout",
                ):
                    if k in host_cfg and host_cfg[k] is not None:
                        config.CFG[k] = host_cfg[k]
            except Exception:
                pass

        # Strict scratch isolation + 3-layer write block
        db_path = os.path.join(scratch_dir, "eval.sqlite")
        if os.path.exists(db_path):
            os.remove(db_path)
        config.CFG["db_path"] = db_path
        config.CFG["worktree_dir"] = os.path.join(scratch_dir, "worktrees")
        config.CFG["reviews_dir"] = os.path.join(scratch_dir, "reviews")
        if args.share_repo_cache:
            # Shared only between eval runs (serialized by the run lock), never the live cache.
            config.CFG["repo_cache_dir"] = str(_eval_root() / "cache" / "repos")
        else:
            config.CFG["repo_cache_dir"] = os.path.join(scratch_dir, "repos")

        config.CFG["dry_run_comments"] = True
        config.CFG["dry_run_approve"] = True
        config.CFG["notify_enabled"] = False
        config.CFG["review_pipeline"] = args.pipeline
        if args.engine:
            config.CFG["default_review_engine"] = args.engine
        if args.model:
            if args.engine == "claude":
                config.CFG["claude_model"] = args.model
            elif args.engine == "codex":
                config.CFG["codex_model"] = args.model
            elif args.engine == "agy":
                config.CFG["agy_model"] = args.model
        if args.effort:
            config.CFG["review_effort"] = args.effort
            config.CFG["verify_effort"] = args.effort

        from src import commenter, db, engines, ghclient, notify, prdiff, prompt_tpl, reviewer, verifier, worktree  # type: ignore
        try:
            from src import approver  # type: ignore
        except Exception:
            approver = None

        db.init()

        # Layer 3 physical GitHub write guard
        def _blocked(*_a: Any, **_k: Any) -> None:
            raise WriteViolation("eval-run: GitHub write blocked")

        ghclient.pr_comment = _blocked
        ghclient.pr_approve = _blocked
        ghclient.pr_review_comment = _blocked
        notify.send = lambda *_a, **_k: None

        # Count LLM invocations and record actual models used across both origin/main and fork/dev
        llm_call_counter = {"n": 0, "models": []}
        orig_eng_run = engines.run

        def _counting_run(*a: Any, **kw: Any) -> Any:
            llm_call_counter["n"] += 1
            eng_arg = kw.get("engine") or (a[1] if len(a) > 1 else config.CFG.get("default_review_engine"))
            mod_arg = kw.get("model") or ""
            if args.model and args.engine and eng_arg == args.engine:
                kw["model"] = args.model
                mod_arg = args.model
            if args.effort and not kw.get("effort"):
                kw["effort"] = args.effort
            tag = f"{eng_arg}/{mod_arg}" if mod_arg else str(eng_arg or "default")
            if tag not in llm_call_counter["models"]:
                llm_call_counter["models"].append(tag)
            return orig_eng_run(*a, **kw)

        engines.run = _counting_run

        # Track prompt file coverage
        prompt_cov = {"checked": 0, "missing": 0}
        orig_render = prompt_tpl.render

        def _watch_render(name: str, **kw: Any) -> Any:
            f = kw.get("FILE")
            diff = kw.get("DIFF")
            if f and diff is not None:
                prompt_cov["checked"] += 1
                if f"b/{f}\n" not in diff:
                    prompt_cov["missing"] += 1
            return orig_render(name, **kw)

        prompt_tpl.render = _watch_render

        repo = case_data["repo"]
        pr = int(case_data["pr_number"])
        replay_heads = list(case_data.get("replay_heads") or [])
        if not replay_heads and case_data.get("head_sha"):
            replay_heads = [str(case_data["head_sha"])]
        base_sha = str(case_data.get("base_sha") or "")

        # Capture PR before-fingerprint to verify zero external mutation
        def _pr_fp() -> dict[str, Any]:
            try:
                proc = subprocess.run(
                    [
                        config.resolve_bin(config.CFG["gh_bin"]),
                        "api", f"repos/{repo}/pulls/{pr}",
                        "-q", "{updated_at, comments, review_comments}",
                    ],
                    capture_output=True, text=True, env=config.subprocess_env(), timeout=GH_TIMEOUT_SEC,
                )
            except (OSError, subprocess.SubprocessError):
                return {}
            if proc.returncode != 0 or not proc.stdout.strip():
                return {}
            try:
                return json.loads(proc.stdout.strip())
            except ValueError:
                return {}

        before_fp = _pr_fp()
        orig_pr_view = ghclient.pr_view
        pr_info = orig_pr_view(repo, pr)
        if not replay_heads:
            h_fallback = (pr_info.get("headRefOid") if isinstance(pr_info, dict) else "") or ""
            if h_fallback:
                replay_heads = [h_fallback]

        # Resolve immutable base commit SHA from GitHub PR API if base_sha is missing or a branch name
        def _is_sha(s: str) -> bool:
            return len(s) >= 7 and all(ch in "0123456789abcdefABCDEF" for ch in s)

        if not _is_sha(base_sha):
            try:
                p_base = subprocess.run(
                    [config.resolve_bin(config.CFG["gh_bin"]), "api", f"repos/{repo}/pulls/{pr}", "-q", ".base.sha"],
                    capture_output=True, text=True, env=config.subprocess_env(), timeout=GH_TIMEOUT_SEC,
                )
                if p_base.returncode == 0 and _is_sha(p_base.stdout.strip()):
                    base_sha = p_base.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        if not base_sha and isinstance(pr_info, dict):
            base_sha = str(pr_info.get("baseRefName") or "")

        # Temporal cold-start isolation: evaluate the PR snapshot as OPEN at `active_head`,
        # stripping future human/bot comments so merged historical PRs are evaluated fairly.
        active_head = {"sha": replay_heads[0] if replay_heads else ""}
        pr_body_text = str((pr_info.get("body") if isinstance(pr_info, dict) else "") or "")

        def _pinned_pr_view(r: str, p: int) -> Any:
            info = pr_info if (isinstance(pr_info, dict) and r == repo and p == pr) else orig_pr_view(r, p)
            if isinstance(info, dict):
                return {
                    **info,
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefOid": active_head["sha"] or info.get("headRefOid") or "",
                    # Cold-start replay has no historical approval snapshot.
                    "reviews": [],
                    "reviewDecision": "",
                    "mergeable": "MERGEABLE",
                }
            return info

        def _pinned_prdiff_fetch(_c: Any, card: Any) -> str:
            bref = card["base_sha"] or base_sha or "HEAD"
            hsha = card["head_sha"] or active_head["sha"]
            # Prefer GitHub immutable compare diff first (works even after base branch deletion)
            if _is_sha(bref) and _is_sha(hsha):
                try:
                    p_diff = subprocess.run(
                        [
                            config.resolve_bin(config.CFG["gh_bin"]),
                            "api",
                            f"repos/{card['repo']}/compare/{bref}...{hsha}",
                            "-H", "Accept: application/vnd.github.v3.diff",
                        ],
                        capture_output=True, text=True, env=config.subprocess_env(), timeout=60,
                    )
                    if p_diff.returncode == 0 and p_diff.stdout:
                        return p_diff.stdout
                except (OSError, subprocess.SubprocessError):
                    pass
            if hasattr(worktree, "local_diff"):
                return worktree.local_diff(card["repo"], card["pr_number"], hsha, bref)
            wt = worktree.make_worktree(card["repo"], card["pr_number"], hsha)
            try:
                return subprocess.check_output(
                    ["git", "-C", wt, "diff", f"{bref}...{hsha}"],
                    text=True,
                )
            finally:
                try:
                    worktree.remove_worktree(card["repo"], wt)
                except Exception:
                    pass

        ghclient.pr_view = _pinned_pr_view
        prdiff.fetch = _pinned_prdiff_fetch
        if hasattr(ghclient, "collect_author_replies"):
            ghclient.collect_author_replies = lambda _r, _p, _a=None: (
                [{"source": "body", "author": ((pr_info.get("author") or {}).get("login") if isinstance(pr_info, dict) and isinstance(pr_info.get("author"), dict) else ""), "body": pr_body_text, "created_at": ""}]
                if pr_body_text.strip() else []
            )
        if hasattr(ghclient, "list_review_comments"):
            ghclient.list_review_comments = lambda *_a, **_k: []
        if hasattr(ghclient, "list_review_comments_strict"):
            ghclient.list_review_comments_strict = lambda *_a, **_k: []
        if hasattr(ghclient, "other_bot_findings"):
            ghclient.other_bot_findings = lambda *_a, **_k: []
        if hasattr(ghclient, "issue_comments"):
            ghclient.issue_comments = lambda *_a, **_k: []
        if hasattr(ghclient, "pr_conversation"):
            ghclient.pr_conversation = lambda *_a, **_k: pr_body_text[:24000]

        stage_timings: dict[str, float] = {}
        last_card_id = None
        last_key = ""

        for idx, hsha in enumerate(replay_heads, 1):
            active_head["sha"] = hsha
            last_key = f"eval:{args.pipeline}:{repo}#{pr}:p{idx}:{hsha}"
            payload: dict[str, Any] = {
                "title": (pr_info.get("title") if isinstance(pr_info, dict) else "") or case_data.get("title") or "",
                "url": (pr_info.get("url") if isinstance(pr_info, dict) else "") or f"https://github.com/{repo}/pull/{pr}",
                "author": (((pr_info.get("author") or {}).get("login") if isinstance(pr_info, dict) and isinstance(pr_info.get("author"), dict) else "") or ""),
                "head_ref": (pr_info.get("headRefName") if isinstance(pr_info, dict) else "") or "",
                "review_pipeline": args.pipeline,
            }
            if args.engine:
                payload["replay_engine"] = args.engine
                payload["review_mode"] = "single"
            if hasattr(ghclient, "approval_state_from_pr_view") and isinstance(pr_info, dict):
                payload["approval_state"] = ghclient.approval_state_from_pr_view(_pinned_pr_view(repo, pr))

            with db.connect() as c:
                last_card_id = db.upsert_card(
                    c, last_key, "review", repo, pr, "intake", hsha, base_sha or None, payload=payload
                )
                if args.engine:
                    c.execute("UPDATE cards SET engine=? WHERE id=?", (args.engine, last_card_id))

            stages: list[tuple[str, Any, str]] = [
                ("reviewer", reviewer.process, "intake"),
                ("verifier", verifier.process, "verifying"),
                ("commenter", commenter.process, "commenting"),
            ]
            if approver is not None and hasattr(approver, "create_gate"):
                stages.append(("create_gate", approver.create_gate, "lgtm"))

            for sname, sfn, want in stages:
                with db.connect() as c:
                    card = c.execute("SELECT * FROM cards WHERE id=?", (last_card_id,)).fetchone()
                    if card["status"] != want:
                        continue
                    st0 = time.time()
                    sfn(c, card)
                    stage_timings[f"p{idx}_{sname}_sec"] = round(time.time() - st0, 2)

        after_fp = _pr_fp()
        if before_fp and after_fp and before_fp != after_fp:
            # Writes are already stubbed above; a change here usually comes from people or the live bot.
            result["external_change"] = {"before": before_fp, "after": after_fp}

        # Extract normalized findings & draft comments from scratch DB
        with db.connect() as c:
            final_card = c.execute("SELECT * FROM cards WHERE id=?", (last_card_id,)).fetchone()
            result["card_final_status"] = str(final_card["status"] if final_card else "")

            f_rows = c.execute(
                "SELECT * FROM findings WHERE repo=? AND pr_number=? ORDER BY id ASC",
                (repo, pr),
            ).fetchall()
            norm_findings: list[dict[str, Any]] = []
            posted_blk = 0
            posted_nb = 0
            rej_cnt = 0
            for f in f_rows:
                keys = set(f.keys())
                bl = str(f["blocking_level"] or "blocking") if "blocking_level" in keys else "blocking"
                st = str(f["status"] or "")
                body_obj = eval_metrics._safe_json_loads(f["body"], {})
                norm_findings.append({
                    "fp": str(f["fp"] or ""),
                    "title": str(f["title"] or ""),
                    "file": str(f["file"] or ""),
                    "line": str(f["line"] or ""),
                    "severity": str(f["severity"] or ""),
                    "confidence": str(f["confidence"] or ""),
                    "status": st,
                    "blocking_level": bl,
                    "problem": str(body_obj.get("problem") or body_obj.get("summary") or ""),
                    "suggestion": str(body_obj.get("fix") or body_obj.get("suggestion") or ""),
                })
                if st == "rejected":
                    rej_cnt += 1
                elif st not in ("resolved", "dismissed", "superseded"):
                    if bl == "blocking":
                        posted_blk += 1
                    else:
                        posted_nb += 1

            draft_comments: list[str] = []
            for e in c.execute(
                "SELECT detail FROM events WHERE type IN ('comment_dryrun', 'comment_posted') ORDER BY id ASC"
            ).fetchall():
                det = eval_metrics._safe_json_loads(e["detail"], {})
                body_txt = str(det.get("body") or "").strip()
                if body_txt:
                    draft_comments.append(body_txt)

            result["findings"] = norm_findings
            result["posted_blocking_count"] = posted_blk
            result["posted_non_blocking_count"] = posted_nb
            result["verifier_rejected_count"] = rej_cnt
            result["draft_comments"] = draft_comments
            result["actual_gate"] = "block" if posted_blk > 0 else "pass_or_note"
            result["stage_timings"] = stage_timings
            result["llm_calls"] = llm_call_counter["n"]
            result["models_used"] = llm_call_counter["models"]
            result["prompt_file_coverage"] = prompt_cov
            result["status"] = "ok"
            result["head_sha"] = replay_heads[-1] if replay_heads else result["head_sha"]

    except WriteViolation as exc:
        result["status"] = "write_violation"
        result["error"] = str(exc)
    except Exception as exc:
        result["status"] = "stage_failed"
        result["error"] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-1200:]}"
    finally:
        result["duration_sec"] = round(time.time() - t_start, 2)
        _write_json(out_path, result)

    return 4 if result["status"] == "write_violation" else (0 if result["status"] == "ok" else 3)


# ── Subcommand: run (Track B Orchestrator) ────────────────────────────────────


@contextlib.contextmanager
def _exclusive_run():
    """Allow one eval run at a time; turn SIGTERM/SIGHUP into SystemExit so cleanup runs."""
    lock_path = _ensure_dir(_eval_root()) / "run.lock"
    with open(lock_path, "a", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"다른 평가 실행이 진행 중입니다 (잠금: {lock_path}).") from None

        def _exit(signum: int, _frame: Any) -> None:
            raise SystemExit(128 + signum)

        saved = {sig: signal.signal(sig, _exit) for sig in (signal.SIGTERM, signal.SIGHUP)}
        try:
            yield
        finally:
            for sig, handler in saved.items():
                signal.signal(sig, handler)


def _kill_group(proc: subprocess.Popen) -> None:
    """Stop the worker and everything it started (LLM CLIs share its process group)."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.wait()
        return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def _run_case_worker(cmd: list[str], *, timeout: int, capture: bool) -> int | None:
    """Run one case worker in its own session. Returns None on timeout."""
    pipe = subprocess.PIPE if capture else None
    with subprocess.Popen(cmd, text=True, stdout=pipe, stderr=pipe, start_new_session=True) as proc:
        try:
            proc.communicate(timeout=timeout)
            return proc.returncode
        except subprocess.TimeoutExpired:
            return None
        finally:
            _kill_group(proc)


def _require_single_pass(cases: list[dict], repeats: int) -> None:
    # Blind slots and audit keys identify a case, not an individual pass.
    if repeats != 1 or len({str(case["case_id"]) for case in cases}) != len(cases):
        raise SystemExit("--blind와 --audits는 반복 없이 각 case_id를 한 번만 실행한 결과에 사용할 수 있습니다.")


def cmd_run(args: argparse.Namespace) -> int:
    ds_path = _resolve_dataset_path(args.suite)
    dataset = _read_json(ds_path)
    cases = list(dataset.get("cases") or [])

    if args.case:
        wanted = set(args.case)
        cases = [c for c in cases if c["case_id"] in wanted or f"{c['repo']}#{c['pr_number']}" in wanted]
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    if not cases:
        raise SystemExit("실행할 케이스가 없습니다.")
    if args.model and not args.engine:
        raise SystemExit("--model은 --engine과 함께 지정해야 적용됩니다.")
    if not 1 <= args.repeats <= MAX_REPEATS:
        raise SystemExit(f"--repeats는 1~{MAX_REPEATS} 사이여야 합니다.")
    if args.blind:
        _require_single_pass(cases, args.repeats)
    if args.case_timeout <= 0:
        raise SystemExit("--case-timeout은 1초 이상이어야 합니다.")

    targets = [_parse_target_spec(spec, args.pipeline) for spec in args.target]
    if args.blind and (len(targets) != 2 or targets[0]["name"] == targets[1]["name"]):
        raise SystemExit("--blind에는 서로 다른 이름의 대상 두 개가 필요합니다.")
    batch_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")

    print(f"=== Eval Plan ({batch_id}) ===")
    print(f"Dataset : {ds_path} ({len(cases)} cases, repeats={args.repeats})")
    print(f"Control : engine={args.engine or 'default'}, model={args.model or 'default'}, effort={args.effort or 'default'}")
    for t in targets:
        sha = _git_rev_parse(t["git_ref"])
        t["git_sha"] = sha
        if not args.blind:
            print(f"Target  : {t['name']} -> ref={t['git_ref']} ({sha[:12]}) pipeline={t['pipeline']}")

    if args.dry_plan:
        print("\n[dry-plan] 실행 대상 케이스:")
        for c in cases:
            print(f"  - {c['case_id']} ({c['repo']}#{c['pr_number']} @{c['head_sha'][:10]}, heads={len(c.get('replay_heads') or [1])})")
        return 0

    with _exclusive_run():
        return _execute_runs(args, dataset, ds_path, cases, targets, batch_id)


def _execute_runs(
    args: argparse.Namespace,
    dataset: dict[str, Any],
    ds_path: Path,
    cases: list[dict[str, Any]],
    targets: list[dict[str, str]],
    batch_id: str,
) -> int:
    runs_dir = _ensure_dir(Path(os.path.expanduser(args.out_dir)) if args.out_dir else (_eval_root() / "runs"))
    reports_dir = _ensure_dir(_eval_root() / "reports")
    saved_runs: list[tuple[Path, dict[str, Any]]] = []

    for t in targets:
        run_id = f"{batch_id}__{t['name']}"
        tmp_wt: str | None = None
        try:
            tmp_root = _ensure_dir(_eval_root() / "tmp_wt")
            tmp_wt = tempfile.mkdtemp(prefix=f"{t['name']}_", dir=str(tmp_root))
            subprocess.run(
                ["git", "-C", HOME, "worktree", "add", "--detach", "--force", tmp_wt, t["git_sha"]],
                check=True, capture_output=True, text=True,
            )
            # Start with the target's defaults. Do not copy credentials or webhook settings.
            target_config = Path(tmp_wt) / "config.json"
            if not target_config.exists():
                cfg = _read_json(Path(tmp_wt) / "config.example.json")
                host_config = Path(HOME) / "config.json"
                if host_config.is_file():
                    host = _read_json(host_config)
                    for key in ("gh_bin", "claude_bin", "codex_bin", "agy_bin",
                                "claude_timeout", "codex_timeout", "agy_timeout"):
                        if key in host:
                            cfg[key] = host[key]
                cfg.update(dry_run_comments=True, dry_run_approve=True, notify_enabled=False)
                _write_json(target_config, cfg)
            target_dir = tmp_wt

            case_results: list[dict[str, Any]] = []
            for rep in range(1, args.repeats + 1):
                for idx, c in enumerate(cases, 1):
                    if not args.blind:
                        print(f"[{t['name']}] (rep {rep}/{args.repeats}, {idx}/{len(cases)}) {c['case_id']} ...", flush=True)
                    with tempfile.TemporaryDirectory(prefix="lookout_eval_case_") as sdir:
                        c_in = Path(sdir) / "case.json"
                        c_out = Path(sdir) / "result.json"
                        _write_json(c_in, c)
                        cmd = [
                            sys.executable,
                            os.path.abspath(__file__),
                            "_worker",
                            "--target-dir", target_dir,
                            "--case-json", str(c_in),
                            "--out-json", str(c_out),
                            "--scratch-dir", os.path.join(sdir, "scratch"),
                            "--pipeline", t["pipeline"],
                            "--pass-index", str(rep),
                        ]
                        if args.engine:
                            cmd.extend(["--engine", args.engine])
                        if args.model:
                            cmd.extend(["--model", args.model])
                        if args.effort:
                            cmd.extend(["--effort", args.effort])
                        if args.share_repo_cache:
                            cmd.append("--share-repo-cache")

                        rc = _run_case_worker(cmd, timeout=args.case_timeout, capture=args.blind)
                        if rc is not None and c_out.is_file():
                            cres = _read_json(c_out)
                        else:
                            cres = {
                                "case_id": c["case_id"],
                                "repo": c["repo"],
                                "pr_number": c["pr_number"],
                                "category": c.get("category") or "unknown",
                                "head_sha": c.get("head_sha") or "",
                                "pass_index": rep,
                                "status": "timeout" if rc is None else "error",
                                "error": (
                                    f"case timed out after {args.case_timeout}s" if rc is None
                                    else f"worker exited with code {rc} without writing result"
                                ),
                                "findings": [],
                            }
                        case_results.append(cres)
                        if not args.blind:
                            print(
                                f"    -> status={cres.get('status')} gate={cres.get('actual_gate')} "
                                f"blk={cres.get('posted_blocking_count', 0)} calls={cres.get('llm_calls', 0)} "
                                f"dur={cres.get('duration_sec', 0)}s",
                                flush=True,
                            )
                        if cres.get("status") == "write_violation":
                            raise SystemExit(f"치명적 오류: GitHub 쓰기 차단 위반 감지 ({cres.get('error')})")

            run_obj = {
                "run_schema_version": eval_metrics.RUN_SCHEMA_VERSION,
                "run_id": run_id,
                "created_at": eval_metrics._utc_now_iso(),
                "suite_name": dataset.get("suite_name") or ds_path.stem,
                "target_name": t["name"],
                "git_ref": t["git_ref"],
                "git_sha": t["git_sha"],
                "pipeline": t["pipeline"],
                "engine": args.engine or "default",
                "model": args.model or "default",
                "effort": args.effort or "default",
                "cold_start": True,
                "repeats": args.repeats,
                "cases": case_results,
            }
            out_file = runs_dir / f"{run_id}.json"
            _write_json(out_file, run_obj)
            saved_runs.append((out_file, run_obj))
            if not args.blind:
                print(f"[{t['name']}] 원시 실행 결과 저장: {out_file}")
        finally:
            if tmp_wt and os.path.isdir(tmp_wt):
                subprocess.run(["git", "-C", HOME, "worktree", "remove", "--force", tmp_wt], capture_output=True)
                shutil.rmtree(tmp_wt, ignore_errors=True)

    if args.blind:
        _write_blind(reports_dir / f"{batch_id}__blind", [run for _, run in saved_runs], dataset)
        return 0

    # Auto-score when 2 targets ran
    if len(saved_runs) == 2:
        sa = eval_metrics.score_run(saved_runs[0][1], dataset)
        sb = eval_metrics.score_run(saved_runs[1][1], dataset)
        md = eval_metrics.format_score_comparison_markdown(sa, sb)
        rep_path = reports_dir / f"{batch_id}__scorecard.md"
        rep_path.write_text(md + "\n", encoding="utf-8")
        print(f"\n비교 성적표 저장: {rep_path}\n")
        print(md)

    return 0


# ── Subcommand: score / rescore ───────────────────────────────────────────────


def _write_blind(stem: Path, runs: list[dict], dataset: dict, *, diff_only: bool = True) -> None:
    import hashlib

    # Keep the decoder outside the directory handed to reviewers.
    key_dir = _eval_root() / "keys"
    if stem.parent.resolve().is_relative_to(key_dir.resolve()):
        raise SystemExit("검수 시트는 .eval/keys와 분리된 전용 폴더에 저장하세요.")
    digest = hashlib.sha256(str(stem.resolve()).encode()).hexdigest()[:12]
    key_path = key_dir / f"{stem.name}-{digest}.keymap.json"
    packet, key, markdown = eval_metrics.build_blind_comparison(*runs, dataset, diff_only=diff_only)
    _write_json(key_path, key)
    _write_json(Path(f"{stem}.json"), packet)
    Path(f"{stem}.md").write_text(markdown + "\n", encoding="utf-8")
    print(f"블라인드 검수 시트 생성: {stem}.md (키맵: {key_path})")


def _audits_for_run(audits: dict, run: dict) -> dict | None:
    if "human_audits_a" not in audits and "human_audits_b" not in audits:
        return audits
    # Older unblind results only recorded target names.
    by_id = bool(audits.get("run_id_a") or audits.get("run_id_b"))
    field = "run_id" if by_id else "target"
    value = run.get("run_id" if by_id else "target_name")
    matches = [side for side in ("a", "b") if value and audits.get(f"{field}_{side}") == value]
    if len(matches) > 1:
        raise SystemExit(f"검수 결과의 대상이 중복됩니다: {value}")
    return audits[f"human_audits_{matches[0]}"] if matches else None


def cmd_score(args: argparse.Namespace) -> int:
    dataset = _read_json(_resolve_dataset_path(args.suite))
    runs = [_read_json(Path(os.path.expanduser(p))) for p in args.runs]
    if args.blind or args.audits:
        for run in runs:
            _require_single_pass(run.get("cases") or [], run.get("repeats", 1))
    if args.blind:
        if len(runs) != 2 or args.out or args.audits:
            raise SystemExit("--blind는 두 실행에만 사용하며 --out, --audits와 함께 사용할 수 없습니다.")
        _write_blind(Path(args.blind).expanduser(), runs, dataset, diff_only=not args.all_cases)
        return 0

    audits = _read_json(Path(os.path.expanduser(args.audits))) if args.audits else {}
    labels = [_audits_for_run(audits, run) for run in runs]
    if all(label is None for label in labels):
        raise SystemExit("검수 라벨과 일치하는 실행이 없습니다.")
    scores = [
        eval_metrics.score_run(run, dataset, metric_version=args.metric_version, human_audits=audit)
        for run, audit in zip(runs, labels)
    ]
    if len(runs) == 1:
        out_txt = json.dumps(scores[0], ensure_ascii=False, indent=2)
    elif len(runs) == 2:
        sa, sb = scores
        out_txt = (
            json.dumps({"target_a": sa, "target_b": sb}, ensure_ascii=False, indent=2)
            if args.json
            else eval_metrics.format_score_comparison_markdown(sa, sb)
        )
    else:
        if args.json:
            out_txt = json.dumps(scores, ensure_ascii=False, indent=2)
        else:
            lines = [
                f"# Lookout 다중 실행 재채점 리더보드 (`metric={args.metric_version}`)",
                "",
                "| Run ID | Target | Ref | F0.5 | Precision | Recall | Over-block | Gate Acc | P90(s) | Guardrails |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
            for s in scores:
                ns = s["north_star"]
                t1 = s["tier1_deterministic"]
                t2 = s["tier2_rubric"]
                lines.append(
                    f"| `{s['run_id']}` | {s['target_name']} | `{s['git_ref']}` | "
                    f"**{eval_metrics._fmt_pct(ns['blocking_f05'])}** | {eval_metrics._fmt_pct(ns['blocking_precision'])} | "
                    f"{eval_metrics._fmt_pct(ns['must_catch_recall'])} | {eval_metrics._fmt_pct(t2['fp_overblock_rate'])} | "
                    f"{eval_metrics._fmt_pct(t1['gate_accuracy'])} | {t1['p90_duration_sec'] or '-'} | "
                    f"{'✅' if s['guardrails_all_pass'] else '❌'} |"
                )
            out_txt = "\n".join(lines)

    if args.out:
        out_p = Path(os.path.expanduser(args.out))
        _ensure_dir(out_p.parent)
        out_p.write_text(out_txt + "\n", encoding="utf-8")
        print(f"채점 결과 저장: {out_p}")
    else:
        print(out_txt)
    return 0


# ── Subcommand: unblind ───────────────────────────────────────────────────────


def cmd_unblind(args: argparse.Namespace) -> int:
    pkt = _read_json(Path(os.path.expanduser(args.blind_json)))
    kmap = _read_json(Path(os.path.expanduser(args.keymap_json)))
    decoded = eval_metrics.unblind_audit_results(pkt, kmap)

    if args.out:
        _write_json(Path(os.path.expanduser(args.out)), decoded)
        print(f"언블라인드 결과 저장: {args.out}")
    else:
        print(json.dumps(decoded, ensure_ascii=False, indent=2))

    if args.merge_rubric:
        ds_path = _resolve_dataset_path(args.merge_rubric)
        ds = _read_json(ds_path)
        enriched, added = eval_metrics.merge_rubric_additions(ds, decoded["rubric_additions"])
        _write_json(ds_path, enriched)
        print(f"데이터셋 루브릭 보강 완료: {ds_path} (+{added}개 항목 반영)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Lookout 장기 리뷰 품질 평가 하네스")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tel = sub.add_parser("telemetry", help="라이브 DB 읽기 전용 품질 텔레메트리 (비용 0)")
    p_tel.add_argument("--db", default="", help="SQLite DB 경로 (기본: db/kanban.sqlite)")
    p_tel.add_argument("--days", type=int, default=None, help="최근 N일만 집계")
    p_tel.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    p_tel.add_argument("--out", default="", help="결과 저장 파일 경로")
    p_tel.set_defaults(func=cmd_telemetry)

    p_init = sub.add_parser("init-dataset", help="라이브 DB에서 층화 골든 PR 데이터셋 초안 생성 (.eval/datasets/)")
    p_init.add_argument("--suite", default="core-v1", help="데이터셋 이름 (기본: core-v1)")
    p_init.add_argument("--per-category", type=int, default=3, help="유형별 PR 수 (기본: 3 -> 총 15건)")
    p_init.add_argument("--db", default="", help="SQLite DB 경로")
    p_init.add_argument("--out", default="", help="출력 JSON 경로")
    p_init.add_argument("--force", action="store_true", help="기존 파일 덮어쓰기")
    p_init.set_defaults(func=cmd_init_dataset)

    p_run = sub.add_parser("run", help="격리 git worktree에서 A/B 드라이런 실행 및 원시 결과 저장")
    p_run.add_argument("--suite", required=True, help="데이터셋 이름 또는 경로 (예: core-v1)")
    p_run.add_argument("--target", action="append", required=True, help="비교 대상 (예: origin=origin/main:legacy, fork=HEAD:hybrid)")
    p_run.add_argument("--pipeline", default="hybrid", choices=("legacy", "hybrid"), help="기본 파이프라인")
    p_run.add_argument("--engine", default="", choices=("", "claude", "codex", "agy"), help="고정 엔진")
    p_run.add_argument("--model", default="", help="동일 비교용 고정 모델 ID")
    p_run.add_argument("--effort", default="", choices=("", "low", "medium", "high"), help="고정 effort")
    p_run.add_argument("--case", action="append", default=[], help="특정 case_id 또는 repo#pr만 실행")
    p_run.add_argument("--limit", type=int, default=0, help="앞에서 N개 케이스만 실행")
    p_run.add_argument("--repeats", type=int, default=1, help=f"비결정성 제어 반복 횟수 (기본: 1, 최대: {MAX_REPEATS})")
    p_run.add_argument("--case-timeout", type=int, default=DEFAULT_CASE_TIMEOUT_SEC,
                       help=f"케이스당 실행 제한 시간(초, 기본: {DEFAULT_CASE_TIMEOUT_SEC})")
    p_run.add_argument("--share-repo-cache", action="store_true", help="평가 전용 클론 캐시(.eval/cache/repos)를 실행 간 공유")
    p_run.add_argument("--blind", action="store_true", help="두 대상의 블라인드 검수 시트 생성 (--repeats 1만 지원)")
    p_run.add_argument("--out-dir", default="", help="원시 실행 결과 저장 디렉토리")
    p_run.add_argument("--dry-plan", action="store_true", help="LLM 호출 없이 실행 계획만 출력")
    p_run.set_defaults(func=cmd_run)

    for cname, chelp in (("score", "저장된 원시 결과 채점 및 A/B 비교"), ("rescore", "새 지표/루브릭으로 기존 원시 결과 무비용 재채점")):
        p_sc = sub.add_parser(cname, help=chelp)
        p_sc.add_argument("--suite", required=True, help="데이터셋 이름 또는 경로")
        p_sc.add_argument("runs", nargs="+", help="원시 실행 JSON 파일 경로 (1개/2개/N개)")
        p_sc.add_argument("--metric-version", default=eval_metrics.METRIC_SCHEMA_VERSION, choices=eval_metrics.SUPPORTED_METRIC_VERSIONS)
        p_sc.add_argument("--audits", default="", help="언블라인드된 사람 검수 JSON 경로")
        p_sc.add_argument("--blind", default="", help="블라인드 검수 시트 출력 prefix 경로 (2개 실행 비교 시)")
        p_sc.add_argument("--all-cases", action="store_true", help="차이 없는 케이스도 블라인드 시트에 포함")
        p_sc.add_argument("--json", action="store_true", help="JSON 형식 출력")
        p_sc.add_argument("--out", default="", help="출력 저장 파일 경로")
        p_sc.set_defaults(func=cmd_score)

    p_ub = sub.add_parser("unblind", help="작성된 블라인드 검수 시트 해독 및 데이터셋 루브릭 역반영")
    p_ub.add_argument("blind_json", help="사람 판정이 기록된 blind.json")
    p_ub.add_argument("keymap_json", help="별도 보관된 blind.keymap.json")
    p_ub.add_argument("--out", default="", help="언블라인드 JSON 저장 경로")
    p_ub.add_argument("--merge-rubric", default="", help="확정된 TP-Block/FP를 반영할 데이터셋 이름/경로")
    p_ub.set_defaults(func=cmd_unblind)

    # Internal isolated subprocess worker
    p_wk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wk.add_argument("--target-dir", required=True)
    p_wk.add_argument("--case-json", required=True)
    p_wk.add_argument("--out-json", required=True)
    p_wk.add_argument("--scratch-dir", required=True)
    p_wk.add_argument("--pipeline", default="hybrid")
    p_wk.add_argument("--engine", default="")
    p_wk.add_argument("--model", default="")
    p_wk.add_argument("--effort", default="")
    p_wk.add_argument("--pass-index", type=int, default=1)
    p_wk.add_argument("--share-repo-cache", action="store_true")
    p_wk.set_defaults(func=_run_isolated_case_worker)

    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
