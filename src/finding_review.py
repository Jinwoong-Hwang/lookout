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
import hashlib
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
    code_citations,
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
MAX_REFERENCED_COMMITS = 2
MAX_REFERENCED_COMMIT_CHARS = 4500
MAX_REFERENCED_TOTAL_CHARS = 8000
_CITED_SHA_RE = re.compile(r"(?<![0-9a-fA-F#])([0-9a-f]{7,40})(?![0-9a-fA-F])")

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
VALID_REPRO_STATUSES = frozenset({"not_reproducible", "edge_only", "reproducible", "unclear"})
REPRO_STATUS_LABELS = {
    "not_reproducible": "코드 흐름상 재현 불가",
    "edge_only": "기본 흐름 정상·예외만 성립",
    "reproducible": "코드 흐름상 재현됨",
    "unclear": "흐름 단정 불가",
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
    "starting": ("작성자 맥락·코드 흐름 검증 시작 중", 12),
    "collecting": ("작성자 답변·지적·관련 diff 수집 중", 32),
    "analyzing": ("작성자 맥락 기준 동작 원인·코드 흐름 재현 검증 중", 55),
    "validating": ("검증 근거·결론 정리 중", 90),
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
    repro_st = (parsed.get("repro_in_code_flow") if isinstance(parsed, dict) else "") or ""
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
        "repro_in_code_flow": repro_st,
        "repro_status_label": REPRO_STATUS_LABELS.get(repro_st, ""),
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


def start_finding_review(c, *, finding_id: int, engine: str = "", force: bool = False) -> dict:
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
                    "force": bool(force),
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
    if force:
        cmd.append("--force")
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


def _extract_cited_commits(texts: list[str], *, exclude_shas: set[str] | None = None) -> list[str]:
    """Extract up to MAX_REFERENCED_COMMITS distinct git commit SHAs cited in author replies."""
    excl = {str(s or "").strip().casefold() for s in (exclude_shas or set()) if len(str(s or "").strip()) >= 7}
    found: list[str] = []
    for txt in texts:
        if not txt:
            continue
        for m in _CITED_SHA_RE.finditer(str(txt)):
            cand = m.group(1)
            if not (any(ch.isdigit() for ch in cand) and any("a" <= ch <= "f" for ch in cand)):
                continue
            if any(ex.startswith(cand) or cand.startswith(ex) for ex in excl):
                continue
            replaced = False
            duplicate = False
            for idx, existing in enumerate(found):
                if existing.startswith(cand):
                    duplicate = True
                    break
                if cand.startswith(existing):
                    found[idx] = cand
                    replaced = True
                    break
            if duplicate or replaced:
                continue
            found.append(cand)
            if len(found) >= MAX_REFERENCED_COMMITS:
                return found
    return found


def _scoped_file_stems(scoped_files: set[str]) -> set[str]:
    stems: set[str] = set()
    for p in scoped_files:
        bn = os.path.basename(p or "").casefold()
        if not bn:
            continue
        stem = bn.split(".", 1)[0]
        if len(stem) >= 6:
            stems.add(stem)
    return stems


def _fetch_readonly_commit_context(
    repo: str,
    sha: str,
    scoped_files: set[str],
    *,
    max_chars: int = MAX_REFERENCED_COMMIT_CHARS,
) -> dict | None:
    """Strictly read-only GitHub API lookup of an author-cited commit (e.g., on a stacked PR)."""
    if not repo or not sha or max_chars <= 200:
        return None
    try:
        res = ghclient._run(["api", f"repos/{repo}/commits/{sha}"], check=False, timeout=12)
        if res.returncode != 0 or not (res.stdout or "").strip():
            return None
        data = json.loads(res.stdout)
    except Exception:  # noqa: BLE001 - fail-safe read-only enrichment
        return None
    if not isinstance(data, dict) or not data.get("sha"):
        return None

    full_sha = str(data.get("sha") or sha).strip()
    commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    author_obj = data.get("author") if isinstance(data.get("author"), dict) else {}
    c_author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
    raw_files = [f for f in (data.get("files") or []) if isinstance(f, dict) and f.get("filename")]

    stems = _scoped_file_stems(scoped_files)

    def _file_priority(item: dict) -> tuple[int, str]:
        fn = str(item.get("filename") or "")
        norm = relax._normalize_path(fn)
        if norm in scoped_files:
            return (0, fn)
        bn_cf = os.path.basename(fn).casefold()
        if any(st in bn_cf for st in stems):
            return (1, fn)
        return (2, fn)

    ranked = sorted(raw_files, key=_file_priority)
    has_scoped_hit = any(_file_priority(item)[0] <= 1 for item in ranked)
    budget = max_chars
    patches: list[dict] = []
    for item in ranked:
        prio = _file_priority(item)[0]
        if prio == 2 and has_scoped_hit and budget < 800:
            continue
        raw_patch = str(item.get("patch") or "")
        if not raw_patch or budget <= 150:
            continue
        cap = min(budget, 1200) if prio == 2 else budget
        clipped = raw_patch[:cap]
        patches.append({
            "file": str(item.get("filename") or ""),
            "status": str(item.get("status") or ""),
            "additions": int(item.get("additions") or 0),
            "deletions": int(item.get("deletions") or 0),
            "patch": clipped,
            "truncated": len(raw_patch) > len(clipped),
        })
        budget -= len(clipped)

    return {
        "sha": full_sha[:12],
        "requested_ref": sha,
        "author": str(author_obj.get("login") or c_author.get("name") or "").strip(),
        "date": str(c_author.get("date") or "").strip(),
        "message": str(commit_obj.get("message") or "").strip()[:300],
        "changed_files": [str(f.get("filename") or "") for f in ranked[:15]],
        "total_files": len(raw_files),
        "file_patches": patches,
    }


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
    fkeys = set(finding.keys()) if hasattr(finding, "keys") else set()
    decision_kind = str(finding["decision_kind"] or "").strip() if "decision_kind" in fkeys else ""
    decision_evidence = str(finding["decision_evidence"] or "").strip() if "decision_evidence" in fkeys else ""
    decision_follow_up = str(finding["decision_follow_up"] or "").strip() if "decision_follow_up" in fkeys else ""

    # Load linked relax_sources replies & latest disposition for this finding (fail-safe)
    linked_source_replies: list[dict] = []
    latest_disp: dict | None = None
    try:
        src_rows = c.execute(
            """SELECT author_login, remote_created_at, body, result_json
               FROM relax_sources
               WHERE repo=? AND pr_number=? AND status='active' AND result_json IS NOT NULL
               ORDER BY id DESC LIMIT 20""",
            (repo, pr),
        ).fetchall()
        fid_int = int(finding["id"])
        for sr in src_rows:
            try:
                rj = json.loads(sr["result_json"] or "{}")
            except ValueError:
                continue
            per_ref = rj.get("per_ref") if isinstance(rj, dict) else None
            if not isinstance(per_ref, dict):
                continue
            if any(isinstance(v, dict) and v.get("finding_id") == fid_int for v in per_ref.values()):
                sbody = str(sr["body"] or "").strip()
                if sbody:
                    linked_source_replies.append({
                        "author": str(sr["author_login"] or "").strip(),
                        "created_at": str(sr["remote_created_at"] or "").strip(),
                        "body": sbody,
                    })
    except sqlite3.OperationalError:
        linked_source_replies = []
    try:
        drow = c.execute(
            """SELECT disposition, defect_status, reason, decision_question,
                      verification_method, follow_up_ref, follow_up_due
               FROM pr_finding_dispositions
               WHERE finding_id=? ORDER BY id DESC LIMIT 1""",
            (int(finding["id"]),),
        ).fetchone()
        if drow is not None:
            latest_disp = {
                "disposition": str(drow["disposition"] or ""),
                "defect_status": str(drow["defect_status"] or ""),
                "reason": str(drow["reason"] or "")[:400],
                "decision_question": str(drow["decision_question"] or "")[:240],
                "verification_method": str(drow["verification_method"] or "")[:240],
                "follow_up_ref": str(drow["follow_up_ref"] or "")[:200],
                "follow_up_due": str(drow["follow_up_due"] or "")[:80],
            }
    except sqlite3.OperationalError:
        latest_disp = None

    # Scoped files: finding's own file + up to 3 other changed files mentioned in finding detail or author replies
    scoped_files_set: set[str] = set()
    if finding["file"]:
        scoped_files_set.add(relax._normalize_path(finding["file"]))
    mention_parts = [json.dumps(detail, ensure_ascii=False), decision_evidence, decision_follow_up]
    mention_parts.extend(sr["body"] for sr in linked_source_replies)
    mention_haystack = "\n".join(mention_parts).casefold()
    extra_mentioned = 0
    for path in changed_files:
        norm = relax._normalize_path(path)
        if norm in scoped_files_set:
            continue
        bn = os.path.basename(path).casefold()
        if path.casefold() in mention_haystack or (len(bn) >= 6 and bn in mention_haystack):
            scoped_files_set.add(norm)
            extra_mentioned += 1
            if extra_mentioned >= 3:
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
        raw_cms = ghclient.issue_comments(repo, pr) or []
    except Exception:  # noqa: BLE001
        try:
            raw_cms = ghclient.list_review_comments(repo, pr) or []
        except Exception:  # noqa: BLE001
            raw_cms = []
    all_cms: list[dict] = []
    for cm in raw_cms:
        if not isinstance(cm, dict):
            continue
        login = str(cm.get("login") or cm.get("user") or "").strip()
        all_cms.append({**cm, "login": login})

    matched_com, _own = commenter._find_marker_owner_comment(finding["fp"], all_cms, my_login)
    origin_ts = ""
    if matched_com is not None:
        origin_ts = str(matched_com.get("created_at") or "")
        origin_comment = {
            "author": str(matched_com.get("login") or ""),
            "created_at": origin_ts,
            "body": str(matched_com.get("body") or "")[:MAX_ORIGIN_EXCERPT],
        }

    m_cid = re.search(r"issuecomment-(\d+)", str(finding["comment_id"] or ""))
    origin_cid_token = f"issuecomment-{m_cid.group(1)}" if m_cid else ""
    my_mention_token = f"@{my_login.strip().casefold()}" if my_login and my_login.strip() else ""

    if pr_author or decision_evidence or linked_source_replies:
        pr_author_cf = (pr_author or "").casefold()
        target_bn = os.path.basename(finding["file"] or "").casefold()
        rule_slug = (finding["fp"] or "").rsplit(":", 1)[-1].casefold()
        scored_replies: list[tuple[int, str, int, dict]] = []
        seen_bodies: set[str] = set()
        seq_counter = 0

        def _consider_author_reply(login: str, body: str, ts: str, *, base_score: int = 0) -> None:
            nonlocal seq_counter
            b = body.strip()
            if not b or b in seen_bodies:
                return
            seen_bodies.add(b)
            seq_counter += 1
            b_cf = b.casefold()
            score = base_score
            if origin_ts and ts and ts >= origin_ts:
                score += 2
            if my_mention_token and my_mention_token in b_cf:
                score += 3
            if origin_cid_token and origin_cid_token in b_cf:
                score += 4
            if target_bn and len(target_bn) >= 5 and target_bn in b_cf:
                score += 3
            if rule_slug and len(rule_slug) >= 5 and rule_slug in b_cf:
                score += 4
            scored_replies.append((score, ts, seq_counter, {"author": login or "author", "created_at": ts, "body": b[:MAX_REPLY_EXCERPT]}))

        for sr in linked_source_replies:
            _consider_author_reply(sr["author"] or pr_author, sr["body"], sr["created_at"], base_score=12)
        if decision_evidence:
            _consider_author_reply(pr_author, decision_evidence, "", base_score=10)
        if pr_author_cf:
            for rv in (observed.get("reviews") or []):
                if not isinstance(rv, dict):
                    continue
                r_auth = rv.get("author")
                r_login = (
                    str(r_auth.get("login") or "") if isinstance(r_auth, dict) else str(r_auth or "")
                ).strip()
                if r_login.casefold() != pr_author_cf:
                    continue
                _consider_author_reply(r_login, str(rv.get("body") or ""), str(rv.get("submittedAt") or ""), base_score=1)
            for cm in all_cms:
                login = str(cm.get("login") or "").strip()
                if login.casefold() != pr_author_cf:
                    continue
                _consider_author_reply(login, str(cm.get("body") or ""), str(cm.get("created_at") or ""))
        scored_replies.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        author_replies = [item for _sc, _ts, _seq, item in scored_replies[:MAX_AUTHOR_REPLIES]]

    # Strictly read-only lookup of author-cited commits (e.g., fix committed in a stacked child PR)
    referenced_commits: list[dict] = []
    cited_texts = [str(r.get("body") or "") for r in author_replies]
    if decision_evidence:
        cited_texts.append(decision_evidence)
    if decision_follow_up:
        cited_texts.append(decision_follow_up)
    cited_shas = _extract_cited_commits(cited_texts, exclude_shas={head_sha, base_sha})
    ref_budget = MAX_REFERENCED_TOTAL_CHARS
    for c_sha in cited_shas:
        if ref_budget <= 300:
            break
        rc = _fetch_readonly_commit_context(
            repo,
            c_sha,
            scoped_files_set,
            max_chars=min(MAX_REFERENCED_COMMIT_CHARS, ref_budget),
        )
        if rc is not None:
            referenced_commits.append(rc)
            used = sum(len(str(fp.get("patch") or "")) for fp in rc.get("file_patches") or [])
            ref_budget -= max(300, used)

    # Re-verify head did not move during collection
    observed2 = ghclient.pr_view(repo, pr, timeout=15)
    if not isinstance(observed2, dict) or observed2.get("state") != "OPEN":
        raise ValueError("pr_not_open")
    if observed2.get("headRefOid") != head_sha:
        raise ValueError("head_changed")

    finding_ctx = {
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
    }
    if decision_evidence or decision_follow_up:
        finding_ctx["author_decision_reply"] = {
            "kind": decision_kind,
            "body": decision_evidence[:MAX_REPLY_EXCERPT],
            "follow_up": decision_follow_up[:400],
        }
    if latest_disp:
        finding_ctx["latest_disposition"] = latest_disp

    # Read-only offline full source files at head_sha (including untouched lines & referenced hooks/configs)
    primary_file_paths: list[str] = []
    if finding["file"]:
        primary_file_paths.append(str(finding["file"]))
    for sp in selected_paths:
        if sp not in primary_file_paths:
            primary_file_paths.append(sp)
    file_mention_texts = [
        json.dumps(detail, ensure_ascii=False),
        str((origin_comment or {}).get("body") or ""),
        decision_evidence,
        decision_follow_up,
        *(str(r.get("body") or "") for r in author_replies),
    ]
    fctx = code_citations.load_repo_files(
        repo,
        head_sha,
        primary_paths=primary_file_paths,
        mention_texts=file_mention_texts,
        changed_files=changed_files,
        redact_fn=comment_digest.redact_secrets,
    )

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
        "finding": finding_ctx,
        "origin_comment": origin_comment,
        "author_replies": author_replies,
        "referenced_commits": referenced_commits,
        "scoped_files": [d["file"] for d in diff_slices],
        "diff_slices": diff_slices,
        "source_file_paths": fctx["loaded_paths"],
        "missing_source_paths": fctx["missing_paths"],
        "source_files_sha": fctx["sha16"],
        "source_files_text": fctx["formatted_text"],
    }
    redacted_ctx = relax_review._redact_deep(ctx)
    # Keep raw server line arrays outside prompt JSON for literal server-side citation extraction
    redacted_ctx["_lines_by_path"] = fctx["lines_by_path"]
    return redacted_ctx


def compute_input_sha256(ctx: dict, *, engine: str, model: str, effort: str) -> str:
    """Deterministic cache key for identical finding review inputs (0 schema migration)."""
    try:
        prompt_sha = hashlib.sha256(PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8").encode("utf-8")).hexdigest()[:16]
    except OSError:
        prompt_sha = "v2"
    diff_sig = hashlib.sha256(
        json.dumps(ctx.get("diff_slices") or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    replies_sig = hashlib.sha256(
        json.dumps(ctx.get("author_replies") or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    origin_sig = hashlib.sha256(
        json.dumps(ctx.get("origin_comment") or {}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    f_obj = ctx.get("finding") or {}
    key_obj = {
        "schema": "finding_review_v2",
        "prompt_sha": prompt_sha,
        "engine": engine,
        "model": model,
        "effort": effort,
        "head_sha": str(ctx.get("head_sha") or ""),
        "base_sha": str(ctx.get("base_sha") or ""),
        "finding_id": f_obj.get("id"),
        "finding_fp": str(f_obj.get("fp") or ""),
        "finding_status": str(f_obj.get("status") or ""),
        "finding_title": str(f_obj.get("title") or ""),
        "decision_reply": f_obj.get("author_decision_reply") or {},
        "diff_sig": diff_sig,
        "source_files_sha": str(ctx.get("source_files_sha") or "none"),
        "origin_sig": origin_sig,
        "replies_sig": replies_sig,
        "ref_commits": [str(rc.get("sha") or "") for rc in (ctx.get("referenced_commits") or []) if isinstance(rc, dict)],
    }
    return hashlib.sha256(json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _build_prompt(ctx: dict) -> str:
    tpl = PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    prompt_ctx = {k: v for k, v in ctx.items() if not str(k).startswith("_")}
    safe_ctx = relax_review._redact_deep(prompt_ctx)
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

    repro_st = str(raw_llm.get("repro_in_code_flow") or "").strip().casefold()
    if repro_st not in VALID_REPRO_STATUSES:
        if verdict == "false_positive":
            repro_st = "not_reproducible"
        elif verdict == "downgrade_non_blocking":
            repro_st = "edge_only"
        elif verdict == "keep_blocking":
            repro_st = "reproducible"
        else:
            repro_st = "unclear"

    summary = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("summary") or "")), 160
    )
    if not summary:
        summary = "작성자 맥락과 PR diff·코드 흐름을 대조했습니다. 세부 항목을 확인하세요."

    author_context_analysis = comment_digest._sanitize_output_text(
        relax_review._strip_relax_tokens(str(raw_llm.get("author_context_analysis") or "")), 240
    )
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
    source_file_paths = [
        str(p) for p in (ctx.get("source_file_paths") or []) if isinstance(p, str) and p
    ]
    missing_source_paths = [
        str(p) for p in (ctx.get("missing_source_paths") or []) if isinstance(p, str) and p
    ]
    provided_set = set(provided_slice_files) | set(source_file_paths)
    scoped_files: list[str] = []
    for p in (raw_llm.get("scoped_files") or []):
        if isinstance(p, str) and p in provided_set and p not in scoped_files:
            scoped_files.append(p)
    if not scoped_files:
        scoped_files = provided_slice_files[:8]

    # Server-verified code citations (literal lines extracted from head_sha, never LLM prose)
    raw_cites = raw_llm.get("code_citations")
    has_raw_cites = isinstance(raw_cites, list) and len(raw_cites) > 0
    lines_by_path = ctx.get("_lines_by_path") if isinstance(ctx.get("_lines_by_path"), dict) else {}
    verified_cites, rejected_cites = code_citations.verify_code_citations(
        raw_cites,
        repo=str(ctx.get("repo") or ""),
        head_sha=str(ctx.get("head_sha") or ""),
        lines_by_path=lines_by_path,
        allow_mirror_lookup=bool(source_file_paths),
        redact_fn=comment_digest.redact_secrets,
        sanitize_fn=comment_digest._sanitize_output_text,
    )
    unverified_check_n = sum(1 for ch in checks_out if ch.get("status") == "unverified")
    provenance = code_citations.summarize_provenance(
        verified_cites,
        unverified_checks=unverified_check_n,
        has_comment_sources=bool(ctx.get("origin_comment") or ctx.get("author_replies")),
    )

    # Evidence-gated downgrade: prevent coin-flipping on unverified checks or missing/invalid code citations
    evidence_downgraded = False
    downgrade_reason = ""
    decisive_verdicts = ("keep_blocking", "downgrade_non_blocking", "false_positive")
    if verdict in ("downgrade_non_blocking", "false_positive") and not checks_out:
        verdict = "needs_check"
        evidence_downgraded = True
        downgrade_reason = "no_checks"
    elif verdict in decisive_verdicts and (defect_status == "unverified" or unverified_check_n > 0):
        verdict = "needs_check"
        evidence_downgraded = True
        downgrade_reason = "unverified_evidence"
    elif verdict in decisive_verdicts and has_raw_cites and not verified_cites:
        verdict = "needs_check"
        evidence_downgraded = True
        downgrade_reason = "all_code_citations_invalid"
    elif verdict in decisive_verdicts and source_file_paths and not verified_cites:
        verdict = "needs_check"
        evidence_downgraded = True
        downgrade_reason = "no_verified_code_citation"

    if evidence_downgraded:
        if repro_st == "not_reproducible" or downgrade_reason == "unverified_evidence":
            repro_st = "unclear"
        if not decision_question:
            reason_q = {
                "no_checks": "제공된 diff와 스레드만으로 동작 원인과 재현 여부를 단정할 수 없어 직접 확인이 필요합니다.",
                "unverified_evidence": "미확인(unverified) 상태의 핵심 코드·근거가 남아 있어 차단/비차단을 자동 단정하지 않았습니다. 해당 파일을 직접 확인하세요.",
                "all_code_citations_invalid": "제출된 코드 출처(파일·행 번호)가 현재 HEAD에서 검증되지 않아 직접 확인이 필요합니다.",
                "no_verified_code_citation": "서버에서 검증된 실제 코드 출처(파일·행)가 없어 차단/비차단을 자동 단정하지 않았습니다.",
            }
            decision_question = reason_q.get(downgrade_reason, reason_q["no_checks"])

    return {
        "blocking_verdict": verdict,
        "verdict_label": BLOCKING_VERDICT_LABELS[verdict],
        "repro_in_code_flow": repro_st,
        "repro_status_label": REPRO_STATUS_LABELS[repro_st],
        "defect_status": defect_status,
        "defect_status_label": relax_review.DEFECT_STATUS_LABELS[defect_status],
        "in_pr_scope": in_scope,
        "in_pr_scope_label": SCOPE_LABELS[in_scope],
        "evidence_downgraded": evidence_downgraded,
        "evidence_downgrade_reason": downgrade_reason,
        "provenance": provenance,
        "code_citations": verified_cites,
        "rejected_citation_count": int(rejected_cites),
        "source_file_paths": source_file_paths[:10],
        "missing_source_paths": missing_source_paths[:10],
        "summary": summary,
        "author_context_analysis": author_context_analysis,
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
        "referenced_commit_count": len(ctx.get("referenced_commits") or []),
        "referenced_commit_shas": [
            str(rc.get("sha") or "")[:10]
            for rc in (ctx.get("referenced_commits") or [])
            if isinstance(rc, dict) and rc.get("sha")
        ],
    }


def _classify_error(exc: Exception) -> str:
    msg = str(exc or "").strip()
    if msg in _SAFE_ERROR_CODES:
        return msg
    return relax_review._classify_error(exc)


def _find_cached_review(c, finding_id: int, head_sha: str, input_sha: str, exclude_id: int) -> tuple[int, dict] | None:
    """Zero-schema-change cache hit lookup against recent ready reviews for the exact same input_sha256."""
    rows = c.execute(
        """SELECT id, result_json FROM pr_finding_reviews
           WHERE finding_id=? AND head_sha=? AND status='ready' AND result_json IS NOT NULL AND id != ?
           ORDER BY id DESC LIMIT 10""",
        (int(finding_id), head_sha, int(exclude_id)),
    ).fetchall()
    for r in rows:
        try:
            obj = json.loads(r["result_json"] or "{}")
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("input_sha256") == input_sha:
            return int(r["id"]), obj
    return None


def run_finding_review_job(review_id: int, *, force: bool = False) -> None:
    """Background subprocess entry point: strict ownership CAS, read-only context, isolated LLM."""
    with db.connect() as c:
        _ensure_table(c)
        row = _get(c, review_id)
        if not row or row["status"] != "running":
            return
        token = row["run_token"] or ""
        if not force:
            try:
                pmeta = json.loads(row["progress_json"] or "{}")
            except (TypeError, ValueError):
                pmeta = {}
            if isinstance(pmeta, dict) and pmeta.get("force"):
                force = True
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
            input_sha = compute_input_sha256(ctx, engine=eng, model=model, effort=effort)
            if not force:
                hit = _find_cached_review(c, int(finding["id"]), head, input_sha, review_id)
                if hit is not None:
                    orig_id, orig_res = hit
                    reused = {**orig_res, "input_sha256": input_sha, "reused_from_id": orig_id}
                    with db.immediate_tx(c):
                        now_save = db.now()
                        c.execute(
                            """UPDATE pr_finding_reviews
                               SET status='ready', verdict=?, result_json=?, error=NULL, updated_at=?
                               WHERE id=? AND run_token=? AND status='running' AND lease_until>?""",
                            (
                                str(reused.get("blocking_verdict") or "needs_check"),
                                json.dumps(reused, ensure_ascii=False),
                                now_save,
                                int(review_id),
                                token,
                                now_save,
                            ),
                        )
                    return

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
        validated["input_sha256"] = input_sha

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
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    run_finding_review_job(args.id, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
