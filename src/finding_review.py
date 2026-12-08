"""On-demand, read-only AI verification worker for a single open blocking finding (foreign or own).

Evaluates whether a blocking finding actually warrants blocking PR merge by cross-checking:
- Code/diff defect existence (`defect_status`: confirmed | refuted | unverified)
- PR scope membership (`in_pr_scope`: in_scope | out_of_scope | unclear)
- Original reviewer comment & author replies in the PR thread
- Clear blocking rationale (`blocking_verdict`: keep_blocking | downgrade_non_blocking | false_positive | needs_check)

Strictly READ-ONLY: zero GitHub writes, zero mutations to `findings`, `cards`, or `pr_review_state`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from . import (
    comment_digest,
    commenter,
    config,
    db,
    engines,
    ghclient,
    prdiff,
    relax,
    relax_review,
)

PROMPT_TEMPLATE_PATH = Path(config.HERMES_HOME) / "guidelines" / "30-stages" / "finding-review.md"

LEASE_SECONDS = relax_review.LEASE_SECONDS
MAX_CONCURRENT_FINDING_REVIEWS = 2
MAX_DIFF_CHARS = relax_review.MAX_DIFF_CHARS
MAX_AUTHOR_REPLIES = 5
MAX_REPLY_EXCERPT = 1200
MAX_ORIGIN_EXCERPT = 1800

VALID_BLOCKING_VERDICTS = frozenset({
    "keep_blocking",
    "downgrade_non_blocking",
    "false_positive",
    "needs_check",
})
BLOCKING_VERDICT_LABELS = {
    "keep_blocking": "차단 유지 필요",
    "downgrade_non_blocking": "비차단·해제 권장",
    "false_positive": "오탐·해제 권장",
    "needs_check": "추가 확인 필요",
}
VALID_SCOPES = frozenset({"in_scope", "out_of_scope", "unclear"})
SCOPE_LABELS = {
    "in_scope": "PR 범위 내",
    "out_of_scope": "PR 범위 밖",
    "unclear": "범위 미확정",
}
_OPEN_FINDING_STATUSES = frozenset({
    "posted", "confirmed", "unresolved", "dismiss_pending", "defer_pending",
})
_SAFE_ERROR_CODES = frozenset({
    "invalid_result",
    "secret_detected",
    "pr_not_open",
    "head_changed",
    "lease_expired",
    "finding_not_found",
    "timeout",
    "engine_failed",
    "review_failed",
})
_WORKER_CMD_RE = re.compile(r"(?:^|\s)(?:-m\s+src\.finding_review|src/finding_review\.py)(?:\s|$)")

_PHASE_META = {
    "starting": ("차단 항목 재검토 시작 중", 12),
    "collecting": ("대상 지적·diff·스레드 수집 중", 32),
    "analyzing": ("차단 필요성·PR 범위·근거 대조 중", 55),
    "validating": ("검토 결과 검증 중", 90),
}

_ENSURE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS pr_finding_reviews (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  finding_id    INTEGER NOT NULL,
  repo          TEXT NOT NULL,
  pr_number     INTEGER NOT NULL,
  head_sha      TEXT NOT NULL,
  status        TEXT NOT NULL,
  engine        TEXT NOT NULL DEFAULT '',
  model         TEXT,
  effort        TEXT,
  runner_pid    INTEGER,
  run_token     TEXT,
  lease_until   REAL,
  progress_json TEXT,
  verdict       TEXT,
  result_json   TEXT,
  error         TEXT,
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_finding_review_fid ON pr_finding_reviews(finding_id, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_finding_review_active ON pr_finding_reviews(finding_id)
  WHERE status = 'running';
"""


def _ensure_table(c) -> None:
    c.executescript(_ENSURE_TABLE_SQL)


def _error(code: str, status: int = 409, **fields) -> dict:
    return {"ok": False, "error": code, "http_status": status, **fields}


def _get(c, review_id: int):
    return c.execute("SELECT * FROM pr_finding_reviews WHERE id=?", (int(review_id),)).fetchone()


def _latest_for_finding(c, finding_id: int):
    return c.execute(
        """SELECT * FROM pr_finding_reviews
           WHERE finding_id=? AND NOT (status='failed' AND error='cancelled')
           ORDER BY id DESC LIMIT 1""",
        (int(finding_id),),
    ).fetchone()


def _pid_is_finding_review_worker(pid: int | None, review_id: int | None = None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        r = subprocess.run(
            ["ps", "-ww", "-p", str(int(pid)), "-o", "command="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if r.returncode != 0:
            return False
        cmd = (r.stdout or "").strip()
        if not cmd or not _WORKER_CMD_RE.search(cmd):
            return False
        if review_id is not None and not re.search(rf"--id(?:=|\s+){int(review_id)}(?:\s|$)", cmd):
            return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _stop_process(pid: int | None, review_id: int | None = None) -> None:
    if not pid or pid <= 0:
        return
    try:
        if os.getpgid(int(pid)) != int(pid):
            return
    except OSError:
        return
    if not _pid_is_finding_review_worker(pid, review_id):
        return
    try:
        os.killpg(int(pid), signal.SIGTERM)
    except OSError:
        pass


def _fail(c, review_id: int, run_token: str, reason: str) -> bool:
    safe_reason = (
        reason
        if reason in _SAFE_ERROR_CODES or reason in ("cancelled", "orphaned", "launch_failed")
        else "review_failed"
    )
    return c.execute(
        """UPDATE pr_finding_reviews
           SET status='failed', error=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running'""",
        (safe_reason, db.now(), int(review_id), run_token),
    ).rowcount == 1


def _set_phase(c, review_id: int, run_token: str, phase: str) -> bool:
    label, base_pct = _PHASE_META.get(phase, ("검토 진행 중", 40))
    now = db.now()
    prog = json.dumps(
        {"phase": phase, "label": label, "base_pct": base_pct, "phase_started_at": now},
        ensure_ascii=False,
    )
    return c.execute(
        """UPDATE pr_finding_reviews SET progress_json=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running' AND lease_until>?""",
        (prog, now, int(review_id), run_token, now),
    ).rowcount == 1


def recover_orphans(c) -> int:
    """Mark expired or dead-PID running finding review rows as failed(orphaned)."""
    _ensure_table(c)
    now = db.now()
    rows = c.execute(
        "SELECT id, run_token, runner_pid, lease_until, created_at FROM pr_finding_reviews WHERE status='running'"
    ).fetchall()
    recovered = 0
    for r in rows:
        expired = r["lease_until"] is not None and float(r["lease_until"]) <= now
        dead_pid = bool(r["runner_pid"]) and not _pid_is_finding_review_worker(r["runner_pid"], r["id"])
        never_started = (not r["runner_pid"]) and (now - float(r["created_at"] or 0)) > 15
        if expired or dead_pid or never_started:
            if _fail(c, r["id"], r["run_token"] or "", "orphaned"):
                _stop_process(r["runner_pid"], r["id"])
                recovered += 1
    return recovered


def _compute_progress(row) -> dict | None:
    if not row or row["status"] != "running":
        return None
    now = db.now()
    elapsed = max(0, int(now - float(row["created_at"] or now)))
    meta = {}
    if row["progress_json"]:
        try:
            meta = json.loads(row["progress_json"]) or {}
        except ValueError:
            meta = {}
    phase = meta.get("phase") or "starting"
    label = meta.get("label") or _PHASE_META.get(phase, ("검토 진행 중", 35))[0]
    base_pct = int(meta.get("base_pct") or _PHASE_META.get(phase, ("", 35))[1])
    phase_elapsed = max(0.0, now - float(meta.get("phase_started_at") or row["created_at"] or now))
    pct = min(94, base_pct + int(min(1.0, phase_elapsed / 45.0) * 18))
    return {"phase": phase, "label": label, "pct": pct, "elapsed_sec": elapsed}


def serialize_review(row, *, current_head: str = "") -> dict | None:
    if row is None:
        return None
    parsed = None
    if row["result_json"]:
        try:
            parsed = json.loads(row["result_json"])
        except ValueError:
            parsed = None
    stale = False
    stale_reason = ""
    if row["status"] == "ready" and current_head and row["head_sha"] and row["head_sha"] != current_head:
        stale = True
        stale_reason = "head_changed"
    raw_err = row["error"] or ""
    safe_err = (
        raw_err
        if raw_err in _SAFE_ERROR_CODES or raw_err in ("cancelled", "orphaned", "launch_failed")
        else ("review_failed" if raw_err else "")
    )
    verdict = row["verdict"] or (parsed.get("blocking_verdict") if isinstance(parsed, dict) else "") or ""
    defect_st = (parsed.get("defect_status") if isinstance(parsed, dict) else "") or ""
    in_scope = (parsed.get("in_pr_scope") if isinstance(parsed, dict) else "") or ""
    return {
        "id": int(row["id"]),
        "finding_id": int(row["finding_id"]),
        "repo": row["repo"],
        "pr_number": int(row["pr_number"]),
        "head_sha": row["head_sha"],
        "status": row["status"],
        "engine": row["engine"] or "",
        "model": row["model"] or "",
        "effort": row["effort"] or "",
        "verdict": verdict,
        "verdict_label": BLOCKING_VERDICT_LABELS.get(verdict, ""),
        "defect_status": defect_st,
        "defect_status_label": relax_review.DEFECT_STATUS_LABELS.get(defect_st, ""),
        "in_pr_scope": in_scope,
        "in_pr_scope_label": SCOPE_LABELS.get(in_scope, ""),
        "result": parsed,
        "stale": stale,
        "stale_reason": stale_reason,
        "progress": _compute_progress(row),
        "error": safe_err,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def latest_reviews_by_finding_ids(
    c,
    finding_ids: list[int],
    *,
    current_head: str = "",
) -> dict[int, dict]:
    _ensure_table(c)
    if not finding_ids:
        return {}
    out: dict[int, dict] = {}
    for fid in finding_ids:
        row = _latest_for_finding(c, int(fid))
        if row is not None:
            out[int(fid)] = serialize_review(row, current_head=current_head)
    return out


def _is_blocking(finding) -> bool:
    bl = finding["blocking_level"] if "blocking_level" in finding.keys() else None
    return str(bl or "").strip() in ("", "blocking")


def start_finding_review(c, *, finding_id: int, engine: str = "") -> dict:
    """Start an on-demand read-only AI review for a single open blocking finding."""
    _ensure_table(c)
    finding = c.execute("SELECT * FROM findings WHERE id=?", (int(finding_id),)).fetchone()
    if finding is None:
        return _error("finding_not_found", 404)
    if finding["status"] not in _OPEN_FINDING_STATUSES:
        return _error("finding_not_open", 409)
    if not _is_blocking(finding):
        return _error("finding_not_blocking", 409)
    if engine and engine not in engines.ENGINES:
        return _error("invalid_engine", 400)

    repo, pr = finding["repo"], int(finding["pr_number"])
    card = c.execute(
        "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' AND status != 'archived' ORDER BY id DESC LIMIT 1",
        (repo, pr),
    ).fetchone()
    if card is None:
        card = c.execute(
            "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
            (repo, pr),
        ).fetchone()
    try:
        remote = ghclient.pr_view(repo, pr, timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return _error("remote_unavailable", 503)
    if not isinstance(remote, dict) or remote.get("state") != "OPEN":
        return _error("pr_not_open", 409)
    head = str(remote.get("headRefOid") or "")
    if not relax_review._SHA_RE.fullmatch(head):
        return _error("head_unavailable", 409)

    resolved = relax_review._resolve_engine_slot(c, card, repo, engine)
    if not resolved:
        return _error("model_unavailable", 409)
    eng, model, effort = resolved

    recover_orphans(c)
    token = uuid.uuid4().hex
    try:
        with db.immediate_tx(c):
            fresh = c.execute("SELECT status, blocking_level FROM findings WHERE id=?", (int(finding_id),)).fetchone()
            if not fresh or fresh["status"] not in _OPEN_FINDING_STATUSES:
                return _error("finding_not_open", 409)
            if not _is_blocking(fresh):
                return _error("finding_not_blocking", 409)
            if c.execute(
                "SELECT 1 FROM pr_finding_reviews WHERE finding_id=? AND status='running'",
                (int(finding_id),),
            ).fetchone():
                return _error("review_active", 409)
            running = int(c.execute(
                "SELECT COUNT(*) n FROM pr_finding_reviews WHERE status='running'"
            ).fetchone()["n"])
            if running >= MAX_CONCURRENT_FINDING_REVIEWS:
                return _error("review_limit", 409)
            now = db.now()
            init_prog = json.dumps(
                {
                    "phase": "starting",
                    "label": _PHASE_META["starting"][0],
                    "base_pct": _PHASE_META["starting"][1],
                    "phase_started_at": now,
                },
                ensure_ascii=False,
            )
            review_id = int(c.execute(
                """INSERT INTO pr_finding_reviews(
                     finding_id, repo, pr_number, head_sha, status, engine, model, effort,
                     run_token, lease_until, progress_json, created_at, updated_at
                   ) VALUES(?,?,?,?, 'running', ?,?,?,?,?,?,?,?)""",
                (int(finding_id), repo, pr, head, eng, model, effort, token, now + LEASE_SECONDS, init_prog, now, now),
            ).lastrowid)
    except sqlite3.IntegrityError:
        return _error("review_active", 409)

    cmd = [sys.executable, "-m", "src.finding_review", "--id", str(review_id)]
    try:
        child = subprocess.Popen(
            cmd,
            cwd=config.HERMES_HOME,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        _fail(c, review_id, token, "launch_failed")
        return _error("launch_failed", 500, id=review_id)

    saved = c.execute(
        """UPDATE pr_finding_reviews SET runner_pid=?
           WHERE id=? AND run_token=? AND status='running' AND (runner_pid IS NULL OR runner_pid=?)""",
        (child.pid, review_id, token, child.pid),
    ).rowcount
    state = _get(c, review_id)["status"]
    if not saved and state == "failed":
        _stop_process(child.pid, review_id)
    return {"ok": True, "review": serialize_review(_get(c, review_id), current_head=head)}


def cancel_finding_review(c, *, review_id: int) -> dict:
    _ensure_table(c)
    with db.immediate_tx(c):
        row = _get(c, review_id)
        if not row:
            return _error("review_not_found", 404)
        if row["status"] != "running":
            return _error("review_not_running", 409)
        _fail(c, review_id, row["run_token"] or "", "cancelled")
        pid = row["runner_pid"]
    _stop_process(pid, review_id)
    return {"ok": True, "review": serialize_review(_get(c, review_id))}


def collect_finding_context(c, finding, head_sha: str) -> dict:
    """Strictly read-only, head-pinned context collection for a single blocking finding."""
    repo, pr = finding["repo"], int(finding["pr_number"])
    observed = ghclient.pr_view(repo, pr, timeout=15)
    if not isinstance(observed, dict) or observed.get("state") != "OPEN":
        raise ValueError("pr_not_open")
    if observed.get("headRefOid") != head_sha:
        raise ValueError("head_changed")

    base_sha = str(observed.get("baseRefOid") or "")
    if not relax_review._SHA_RE.fullmatch(base_sha):
        try:
            r_pr = ghclient._run(["api", f"repos/{repo}/pulls/{pr}"], check=False, timeout=15)
            if r_pr.returncode == 0:
                pr_rest = json.loads(r_pr.stdout or "{}")
                if (pr_rest.get("head") or {}).get("sha") not in ("", head_sha):
                    raise ValueError("head_changed")
                base_sha = str((pr_rest.get("base") or {}).get("sha") or "")
        except ValueError:
            raise
        except (ghclient.GhError, OSError, subprocess.TimeoutExpired):
            base_sha = ""

    pr_author_raw = observed.get("author")
    pr_author = (
        str(pr_author_raw.get("login") or "") if isinstance(pr_author_raw, dict) else str(pr_author_raw or "")
    ).strip()

    changed_files = [
        str(f["path"])
        for f in (observed.get("files") or [])
        if isinstance(f, dict) and f.get("path")
    ]
    detail = relax_review._extract_finding_detail(finding["body"])

    # Scoped files: finding's own file + up to 2 other changed files explicitly mentioned in finding detail
    scoped_files_set: set[str] = set()
    if finding["file"]:
        scoped_files_set.add(relax._normalize_path(finding["file"]))
    detail_lower = json.dumps(detail, ensure_ascii=False).casefold()
    extra_mentioned = 0
    for path in changed_files:
        norm = relax._normalize_path(path)
        if norm in scoped_files_set:
            continue
        bn = os.path.basename(path).casefold()
        if path.casefold() in detail_lower or (len(bn) >= 6 and bn in detail_lower):
            scoped_files_set.add(norm)
            extra_mentioned += 1
            if extra_mentioned >= 2:
                break

    raw_diff, diff_source = relax_review._fetch_readonly_diff(repo, pr, base_sha, head_sha)
    diff_by_file = {
        relax._normalize_path(p): chunk
        for p, chunk, _add, _del in prdiff.split_by_file(raw_diff)
        if p
    }
    selected_paths = [p for p in changed_files if relax._normalize_path(p) in scoped_files_set]
    diff_slices: list[dict] = []
    remaining_budget = MAX_DIFF_CHARS
    for p in selected_paths:
        hunk = diff_by_file.get(relax._normalize_path(p))
        if not hunk or remaining_budget <= 200:
            continue
        clipped = hunk[:remaining_budget]
        diff_slices.append({"file": p, "diff": clipped, "truncated": len(hunk) > len(clipped)})
        remaining_budget -= len(clipped)

    # Fetch PR comments to locate original foreign reviewer comment + PR author replies
    origin_comment = None
    author_replies: list[dict] = []
    try:
        my_login = ghclient.my_login() or ""
    except Exception:  # noqa: BLE001
        my_login = ""
    try:
        all_cms = ghclient.list_review_comments(repo, pr) or []
    except Exception:  # noqa: BLE001
        all_cms = []

    matched_com, _own = commenter._find_marker_owner_comment(finding["fp"], all_cms, my_login)
    origin_ts = ""
    if matched_com is not None:
        origin_ts = str(matched_com.get("created_at") or "")
        origin_comment = {
            "author": str(matched_com.get("login") or ""),
            "created_at": origin_ts,
            "body": str(matched_com.get("body") or "")[:MAX_ORIGIN_EXCERPT],
        }

    if pr_author:
        pr_author_cf = pr_author.casefold()
        target_bn = os.path.basename(finding["file"] or "").casefold()
        rule_slug = (finding["fp"] or "").rsplit(":", 1)[-1].casefold()
        scored_replies: list[tuple[int, str, dict]] = []
        for cm in all_cms:
            if not isinstance(cm, dict):
                continue
            login = str(cm.get("login") or cm.get("user") or "").strip()
            if login.casefold() != pr_author_cf:
                continue
            body = str(cm.get("body") or "").strip()
            if not body:
                continue
            ts = str(cm.get("created_at") or "")
            body_cf = body.casefold()
            score = 0
            if origin_ts and ts and ts >= origin_ts:
                score += 2
            if target_bn and len(target_bn) >= 5 and target_bn in body_cf:
                score += 3
            if rule_slug and len(rule_slug) >= 5 and rule_slug in body_cf:
                score += 4
            scored_replies.append((score, ts, {"author": login, "created_at": ts, "body": body[:MAX_REPLY_EXCERPT]}))
        scored_replies.sort(key=lambda x: (x[0], x[1]), reverse=True)
        author_replies = [item for _sc, _ts, item in scored_replies[:MAX_AUTHOR_REPLIES]]

    # Re-verify head did not move during collection
    observed2 = ghclient.pr_view(repo, pr, timeout=15)
    if not isinstance(observed2, dict) or observed2.get("state") != "OPEN":
        raise ValueError("pr_not_open")
    if observed2.get("headRefOid") != head_sha:
        raise ValueError("head_changed")

    ctx = {
        "repo": repo,
        "pr_number": pr,
        "pr_title": str(observed.get("title") or "")[:300],
        "pr_body": str(observed.get("body") or "")[:2000],
        "pr_author": pr_author,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "diff_source": diff_source,
        "changed_files": changed_files,
        "finding": {
            "id": int(finding["id"]),
            "fp": finding["fp"],
            "file": finding["file"] or "",
            "line": finding["line"] or "",
            "severity": finding["severity"] or "",
            "confidence": finding["confidence"] or "",
            "blocking_level": finding["blocking_level"] or "blocking",
            "status": finding["status"] or "",
            "is_foreign": (finding["comment_id"] or "") == "exists",
            "title": finding["title"] or "",
            "detail": detail,
        },
        "origin_comment": origin_comment,
        "author_replies": author_replies,
        "scoped_files": [d["file"] for d in diff_slices],
        "diff_slices": diff_slices,
    }
    return relax_review._redact_deep(ctx)


def _build_prompt(ctx: dict) -> str:
    tpl = PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    safe_ctx = relax_review._redact_deep(ctx)
    raw_json = json.dumps(safe_ctx, ensure_ascii=False, indent=2)
    safe_json = raw_json.replace("<", "\\u003c").replace(">", "\\u003e")
    return tpl.replace("__FINDING_CONTEXT_JSON__", safe_json, 1)


def validate_finding_review_result(raw_llm: dict, ctx: dict) -> dict:
    """Strictly validate LLM output, rebind to provided diff slices, and gate release verdicts on evidence."""
    if not isinstance(raw_llm, dict):
        raise ValueError("invalid_result")
    if comment_digest.has_secret(json.dumps(raw_llm, ensure_ascii=False)):
        raise ValueError("secret_detected")

    verdict = str(raw_llm.get("blocking_verdict") or "").strip().casefold()
    if verdict not in VALID_BLOCKING_VERDICTS:
        verdict = "needs_check"

    defect_status = str(raw_llm.get("defect_status") or "").strip().casefold()
    if defect_status not in relax_review.VALID_DEFECT_STATUSES:
        if verdict == "false_positive":
            defect_status = "refuted"
        elif verdict == "keep_blocking":
            defect_status = "confirmed"
        else:
            defect_status = "unverified"

    in_scope = str(raw_llm.get("in_pr_scope") or "").strip().casefold()
    if in_scope not in VALID_SCOPES:
        in_scope = "unclear"

    summary = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("summary") or "")), 160
    )
    if not summary:
        summary = "차단 항목과 PR diff·스레드를 대조했습니다. 세부 항목을 확인하세요."

    rationale = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("blocking_rationale") or "")), 240
    )
    decision_question = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("decision_question") or "")), 180
    )
    verification_method = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("verification_method") or "")), 180
    )

    checks_out: list[dict] = []
    for item in (raw_llm.get("checks") or [])[:6]:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "unverified").strip().casefold()
        if st not in relax_review.VALID_CHECK_STATUSES:
            st = "unverified"
        claim = comment_digest._sanitize_output_text(
            relax_review._strip_relax_tokens(str(item.get("claim") or "")), 130
        )
        ev = comment_digest._sanitize_output_text(
            relax_review._strip_relax_tokens(str(item.get("evidence") or "")), 220
        )
        if claim or ev:
            checks_out.append({"claim": claim or "검증 항목", "status": st, "evidence": ev})

    risks_out: list[str] = []
    for rk in (raw_llm.get("residual_risks") or [])[:3]:
        s = comment_digest._sanitize_output_text(relax_review._strip_relax_tokens(str(rk or "")), 160)
        if s:
            risks_out.append(s)

    provided_slice_files = [
        d["file"] for d in (ctx.get("diff_slices") or []) if isinstance(d, dict) and d.get("file")
    ]
    provided_set = set(provided_slice_files)
    scoped_files: list[str] = []
    for p in (raw_llm.get("scoped_files") or []):
        if isinstance(p, str) and p in provided_set and p not in scoped_files:
            scoped_files.append(p)
    if not scoped_files:
        scoped_files = provided_slice_files[:8]

    # Evidence-gated downgrade: never recommend release without concrete checks or diff/thread basis
    evidence_downgraded = False
    if verdict in ("downgrade_non_blocking", "false_positive") and not checks_out:
        verdict = "needs_check"
        evidence_downgraded = True
        if not decision_question:
            decision_question = "제공된 diff와 스레드만으로 차단 해제 근거가 충분한지 직접 확인이 필요합니다."

    return {
        "blocking_verdict": verdict,
        "verdict_label": BLOCKING_VERDICT_LABELS[verdict],
        "defect_status": defect_status,
        "defect_status_label": relax_review.DEFECT_STATUS_LABELS[defect_status],
        "in_pr_scope": in_scope,
        "in_pr_scope_label": SCOPE_LABELS[in_scope],
        "evidence_downgraded": evidence_downgraded,
        "summary": summary,
        "blocking_rationale": rationale,
        "decision_question": decision_question if verdict == "needs_check" else "",
        "verification_method": verification_method if verdict == "needs_check" else "",
        "checks": checks_out,
        "residual_risks": risks_out,
        "scoped_files": scoped_files[:8],
        "diff_source": ctx.get("diff_source") or "diff_unavailable",
        "head_sha": ctx.get("head_sha") or "",
        "base_sha": ctx.get("base_sha") or "",
        "is_foreign": bool((ctx.get("finding") or {}).get("is_foreign")),
        "has_origin_comment": bool(ctx.get("origin_comment")),
        "author_reply_count": len(ctx.get("author_replies") or []),
    }


def _classify_error(exc: Exception) -> str:
    msg = str(exc or "").strip()
    if msg in _SAFE_ERROR_CODES:
        return msg
    return relax_review._classify_error(exc)


def run_finding_review_job(review_id: int) -> None:
    """Background subprocess entry point: strict ownership CAS, read-only context, isolated LLM."""
    with db.connect() as c:
        _ensure_table(c)
        row = _get(c, review_id)
        if not row or row["status"] != "running":
            return
        token = row["run_token"] or ""
        now = db.now()
        claimed = c.execute(
            """UPDATE pr_finding_reviews SET runner_pid=?, updated_at=?
               WHERE id=? AND run_token=? AND status='running'
                 AND (runner_pid IS NULL OR runner_pid=?) AND lease_until>?""",
            (os.getpid(), now, int(review_id), token, os.getpid(), now),
        ).rowcount
        if claimed != 1:
            return
        finding = c.execute("SELECT * FROM findings WHERE id=?", (int(row["finding_id"]),)).fetchone()
        if not finding:
            _fail(c, review_id, token, "finding_not_found")
            return
        head = row["head_sha"] or ""
        eng, model, effort = row["engine"] or "", row["model"] or "", row["effort"] or ""
        lease_until = float(row["lease_until"] or (now + LEASE_SECONDS))

    try:
        with db.connect() as c:
            if not _set_phase(c, review_id, token, "collecting"):
                return
            ctx = collect_finding_context(c, finding, head)

        with db.connect() as c:
            if not _set_phase(c, review_id, token, "analyzing"):
                return

        remaining_raw = int(lease_until - db.now()) - 15
        if remaining_raw <= 10:
            with db.connect() as c:
                _fail(c, review_id, token, "lease_expired")
            return
        remaining = min(240, remaining_raw)

        prompt = _build_prompt(ctx)
        with tempfile.TemporaryDirectory(prefix="lookout-finding-review-") as tmpdir:
            raw_llm = engines.run_json(
                prompt,
                engine=eng,
                model=model,
                effort=effort,
                cwd=tmpdir,
                add_dir=tmpdir,
                timeout=remaining,
                input_only=True,
            )

        with db.connect() as c:
            if not _set_phase(c, review_id, token, "validating"):
                return
        validated = validate_finding_review_result(raw_llm, ctx)

        with db.connect() as c:
            with db.immediate_tx(c):
                now_save = db.now()
                c.execute(
                    """UPDATE pr_finding_reviews
                       SET status='ready', verdict=?, result_json=?, error=NULL, updated_at=?
                       WHERE id=? AND run_token=? AND status='running' AND lease_until>?""",
                    (
                        validated["blocking_verdict"],
                        json.dumps(validated, ensure_ascii=False),
                        now_save,
                        int(review_id),
                        token,
                        now_save,
                    ),
                )
    except Exception as exc:  # noqa: BLE001
        err_code = _classify_error(exc)
        with db.connect() as c:
            _fail(c, review_id, token, err_code)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lookout on-demand blocking finding reviewer")
    ap.add_argument("--id", type=int, required=True)
    args = ap.parse_args(argv)
    run_finding_review_job(args.id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
