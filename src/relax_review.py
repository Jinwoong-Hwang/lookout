"""On-demand, read-only AI verification worker for a single PR relax request.

Design boundaries (hardened per GPT-6.2-Astra M1-M6 & S1-S4):
- Strictly READ-ONLY: zero GitHub writes, zero card/event/git-cache mutations (`M1`),
  zero mutation of `pr_relax_requests`, `findings`, `cards`, or `pr_review_state`.
- Fixed SHA & request revision (`M2`): binds review to exact `(head_sha, base_sha, request_revision)`
  and marks results stale whenever PR head or request revision advances.
- Strict target matching & evidence rebinding (`M3`): mirrors `relax._match_finding`, never
  substitutes unrelated PR files, restricts output `scoped_files` to actual provided diff slices,
  and forbids `accept` when evidence/checks are empty.
- Complete redaction & safe error codes (`M5`): redacts all input strings before prompt assembly
  and stores only closed error codes (never raw LLM output or stderr).
- Repo policy enforcement even without review card (`M6`): falls back to `profiles.policy_for_repo(repo)`.
- Worker ownership CAS, lease checks, and session-leader stop (`S4`).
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

from . import comment_digest, config, db, engines, ghclient, guidelines, prdiff, profiles, relax

CFG = config.CFG
PROMPT_TEMPLATE_PATH = Path(config.HERMES_HOME) / "guidelines" / "30-stages" / "relax-review.md"

LEASE_SECONDS = 600
MAX_CONCURRENT_RELAX_REVIEWS = 2
MAX_DIFF_CHARS = 24000
MAX_REF_COMMENTS = 3
MAX_COMMENT_EXCERPT = 1800

VALID_VERDICTS = frozenset({"accept", "decline", "needs_check"})
VERDICT_LABELS = {
    "accept": "수락 추천",
    "decline": "거절 추천",
    "needs_check": "추가 확인 필요",
}
VALID_DISPOSITIONS = frozenset({
    "keep_blocking",
    "accept_defer",
    "request_evidence",
    "dismiss_false_positive",
})
DISPOSITION_LABELS = {
    "keep_blocking": "차단 유지",
    "accept_defer": "추후 반영 수락",
    "request_evidence": "추가 확인 요청",
    "dismiss_false_positive": "오탐으로 닫기",
}
VALID_DEFECT_STATUSES = frozenset({"confirmed", "refuted", "unverified"})
DEFECT_STATUS_LABELS = {
    "confirmed": "결함 존재",
    "refuted": "문제 없음 확인",
    "unverified": "미확인",
}
_DISPOSITION_TO_VERDICT = {
    "accept_defer": "accept",
    "dismiss_false_positive": "accept",
    "keep_blocking": "decline",
    "request_evidence": "needs_check",
}
_VERDICT_TO_DISPOSITION = {
    "accept": "dismiss_false_positive",
    "decline": "keep_blocking",
    "needs_check": "request_evidence",
}
VALID_CHECK_STATUSES = frozenset({"supported", "partial", "refuted", "unverified"})
_SAFE_ERROR_CODES = frozenset({
    "invalid_result",
    "secret_detected",
    "pr_not_open",
    "head_changed",
    "lease_expired",
    "request_not_found",
    "timeout",
    "engine_failed",
    "review_failed",
})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_WORKER_CMD_RE = re.compile(r"(?:^|\s)(?:-m\s+src\.relax_review|src/relax_review\.py)(?:\s|$)")

_PHASE_META = {
    "starting": ("완화 요청 검토 시작 중", 12),
    "collecting": ("대상 지적·관련 diff 수집 중", 32),
    "analyzing": ("작성자 근거·코드 대조 검토 중", 55),
    "validating": ("검토 결과 검증 중", 90),
}


def _error(code: str, status: int = 409, **fields) -> dict:
    return {"ok": False, "error": code, "http_status": status, **fields}


def _get(c, review_id: int):
    return c.execute("SELECT * FROM pr_relax_reviews WHERE id=?", (int(review_id),)).fetchone()


def _latest_for_request(c, request_id: int):
    return c.execute(
        """SELECT * FROM pr_relax_reviews
           WHERE request_id=? AND NOT (status='failed' AND error='cancelled')
           ORDER BY id DESC LIMIT 1""",
        (int(request_id),),
    ).fetchone()


def _pid_is_relax_review_worker(pid: int | None, review_id: int | None = None) -> bool:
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


def _stop_process(pid: int | None, review_id: int | None = None):
    """S4: Verify session-leader PGID ownership + exact command before signaling."""
    if not pid or pid <= 0:
        return
    try:
        if os.getpgid(int(pid)) != int(pid):
            return
    except OSError:
        return
    if not _pid_is_relax_review_worker(pid, review_id):
        return
    try:
        os.killpg(int(pid), signal.SIGTERM)
    except OSError:
        pass


def _fail(c, review_id: int, run_token: str, reason: str) -> bool:
    safe_reason = reason if reason in _SAFE_ERROR_CODES or reason in ("cancelled", "orphaned", "launch_failed") else "review_failed"
    return c.execute(
        """UPDATE pr_relax_reviews
           SET status='failed', error=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running'""",
        (safe_reason, db.now(), int(review_id), run_token),
    ).rowcount == 1


def _set_phase(c, review_id: int, run_token: str, phase: str) -> bool:
    label, base_pct = _PHASE_META.get(phase, ("검토 진행 중", 40))
    now = db.now()
    prog = json.dumps({"phase": phase, "label": label, "base_pct": base_pct, "phase_started_at": now}, ensure_ascii=False)
    return c.execute(
        """UPDATE pr_relax_reviews SET progress_json=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running' AND lease_until>?""",
        (prog, now, int(review_id), run_token, now),
    ).rowcount == 1


def recover_orphans(c) -> int:
    """Mark expired or dead-PID running relax review rows as failed(orphaned)."""
    now = db.now()
    rows = c.execute(
        "SELECT id, run_token, runner_pid, lease_until, created_at FROM pr_relax_reviews WHERE status='running'"
    ).fetchall()
    recovered = 0
    for r in rows:
        expired = r["lease_until"] is not None and float(r["lease_until"]) <= now
        dead_pid = bool(r["runner_pid"]) and not _pid_is_relax_review_worker(r["runner_pid"], r["id"])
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


def serialize_review(row, *, current_head: str = "", current_revision: int | None = None) -> dict | None:
    if row is None:
        return None
    parsed = None
    if row["result_json"]:
        try:
            obj = json.loads(row["result_json"])
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None
    # M2: Flag stale when PR head moved, head is unverified, or request revision changed/missing
    stale_head = bool(not current_head or not row["head_sha"] or row["head_sha"] != current_head)
    stored_rev = parsed.get("request_revision") if isinstance(parsed, dict) else None
    stale_rev = bool(
        current_revision is not None
        and (stored_rev is None or int(stored_rev) != int(current_revision))
    )
    stale = (row["status"] == "ready") and (stale_head or stale_rev)
    stale_reason = (
        ("head_unverified" if not current_head else "head_changed")
        if stale_head else ("request_revised" if stale_rev else "")
    )
    raw_err = row["error"] or ""
    safe_err = raw_err if (not raw_err or raw_err in _SAFE_ERROR_CODES or raw_err in ("cancelled", "orphaned", "launch_failed")) else "review_failed"
    disp = (parsed.get("disposition") if isinstance(parsed, dict) else "") or _VERDICT_TO_DISPOSITION.get(row["verdict"] or "", "")
    if disp not in VALID_DISPOSITIONS:
        disp = ""
    defect_st = (parsed.get("defect_status") if isinstance(parsed, dict) else "") or ""
    if defect_st not in VALID_DEFECT_STATUSES:
        defect_st = ""
    return {
        "id": int(row["id"]),
        "request_id": int(row["request_id"]),
        "repo": row["repo"],
        "pr_number": int(row["pr_number"]),
        "head_sha": row["head_sha"] or "",
        "status": row["status"],
        "engine": row["engine"] or "",
        "model": row["model"] or "",
        "effort": row["effort"] or "",
        "verdict": row["verdict"] or "",
        "verdict_label": VERDICT_LABELS.get(row["verdict"] or "", ""),
        "disposition": disp,
        "disposition_label": DISPOSITION_LABELS.get(disp, ""),
        "defect_status": defect_st,
        "defect_status_label": DEFECT_STATUS_LABELS.get(defect_st, ""),
        "result": parsed,
        "stale": stale,
        "stale_reason": stale_reason,
        "progress": _compute_progress(row),
        "error": safe_err,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def latest_reviews_by_request_ids(
    c,
    request_ids: list[int],
    *,
    current_head: str = "",
    revisions_by_id: dict[int, int] | None = None,
) -> dict[int, dict]:
    if not request_ids:
        return {}
    out: dict[int, dict] = {}
    rev_map = revisions_by_id or {}
    for rid in request_ids:
        row = _latest_for_request(c, int(rid))
        if row is not None:
            out[int(rid)] = serialize_review(
                row,
                current_head=current_head,
                current_revision=rev_map.get(int(rid)),
            )
    return out


def _resolve_engine_slot(c, card, repo: str, requested_engine: str = "") -> tuple[str, str, str] | None:
    """M6: Resolve verified engine/model/effort honoring repo_policy even when no review card exists."""
    avail = engines.availability()
    repo_policy = profiles.policy_from_card(card) if card is not None else profiles.policy_for_repo(repo)
    if not isinstance(repo_policy, dict):
        return None
    reg = list(engines.registered_engines(c))
    if requested_engine:
        if requested_engine not in engines.ENGINES or not avail.get(requested_engine, {}).get("ready"):
            return None
        candidates = [requested_engine]
    else:
        default_eng = engines.default_engine(c)
        ordered = []
        if default_eng in engines.ENGINES and avail.get(default_eng, {}).get("ready"):
            ordered.append(default_eng)
        for eng in reg:
            if eng not in ordered and eng in engines.ENGINES and avail.get(eng, {}).get("ready"):
                ordered.append(eng)
        candidates = ordered

    for eng in candidates:
        spec = engines.resolve_auto_slot(c, eng, model_axis="deep")
        if not spec:
            continue
        model = engines.effective_model(eng, spec.get("model") or "")
        if eng == "agy":
            model = engines.enforce_agy_model(model)
        effort = str(spec.get("effort") or "")
        slot_cfg = {**spec, "engine": eng, "model": model, "effort": effort, "require_verified_model": True}
        slot_cfg.pop("fallback", None)
        try:
            res = guidelines.resolve_slot_model(
                slot_cfg,
                explicit_engine=eng,
                repo_policy=repo_policy,
                availability_fn=lambda: avail,
            )
            eff = res["resolved"]
            return str(eff["engine"]), str(eff.get("model") or ""), str(eff.get("effort") or "")
        except (guidelines.ModelUnavailableError, guidelines.GuidelineError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            continue
    return None


def start_relax_review(c, *, request_id: int, engine: str = "") -> dict:
    """Start an on-demand read-only AI review for a single pending relax request."""
    req = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (int(request_id),)).fetchone()
    if req is None:
        return _error("request_not_found", 404)
    if req["status"] != "pending_manual":
        return _error("request_not_pending", 409)
    if engine and engine not in engines.ENGINES:
        return _error("invalid_engine", 400)

    repo, pr = req["repo"], int(req["pr_number"])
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
    if not _SHA_RE.fullmatch(head):
        return _error("head_unavailable", 409)

    resolved = _resolve_engine_slot(c, card, repo, engine)
    if not resolved:
        return _error("model_unavailable", 409)
    eng, model, effort = resolved

    recover_orphans(c)
    token = uuid.uuid4().hex
    try:
        with db.immediate_tx(c):
            latest_req = c.execute("SELECT status FROM pr_relax_requests WHERE id=?", (int(request_id),)).fetchone()
            if not latest_req or latest_req["status"] != "pending_manual":
                return _error("request_not_pending", 409)
            if c.execute(
                "SELECT 1 FROM pr_relax_reviews WHERE request_id=? AND status='running'",
                (int(request_id),),
            ).fetchone():
                return _error("review_active", 409)
            running = int(c.execute(
                "SELECT COUNT(*) n FROM pr_relax_reviews WHERE status='running'"
            ).fetchone()["n"])
            if running >= MAX_CONCURRENT_RELAX_REVIEWS:
                return _error("review_limit", 409)
            now = db.now()
            init_prog = json.dumps(
                {"phase": "starting", "label": _PHASE_META["starting"][0],
                 "base_pct": _PHASE_META["starting"][1], "phase_started_at": now},
                ensure_ascii=False,
            )
            review_id = int(c.execute(
                """INSERT INTO pr_relax_reviews(
                     request_id, repo, pr_number, head_sha, status, engine, model, effort,
                     run_token, lease_until, progress_json, created_at, updated_at
                   ) VALUES(?,?,?,?, 'running', ?,?,?,?,?,?,?,?)""",
                (int(request_id), repo, pr, head, eng, model, effort, token, now + LEASE_SECONDS, init_prog, now, now),
            ).lastrowid)
    except sqlite3.IntegrityError:
        return _error("review_active", 409)

    cmd = [sys.executable, "-m", "src.relax_review", "--id", str(review_id)]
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
        """UPDATE pr_relax_reviews SET runner_pid=?
           WHERE id=? AND run_token=? AND status='running' AND (runner_pid IS NULL OR runner_pid=?)""",
        (child.pid, review_id, token, child.pid),
    ).rowcount
    state = _get(c, review_id)["status"]
    if not saved and state == "failed":
        _stop_process(child.pid, review_id)
    return {"ok": True, "id": review_id, "status": state}


def cancel_relax_review(c, review_id: int) -> dict:
    with db.immediate_tx(c):
        row = _get(c, review_id)
        if row is None:
            return _error("review_not_found", 404)
        if not _fail(c, review_id, row["run_token"] or "", "cancelled"):
            return _error("review_not_running", 409)
    _stop_process(row["runner_pid"], review_id)
    return {"ok": True, "id": int(review_id), "status": "failed", "error": "cancelled"}


def _redact_deep(obj: Any) -> Any:
    """M5: Recursively redact secrets from every string inside the LLM input payload."""
    if isinstance(obj, str):
        return comment_digest.redact_secrets(obj)
    if isinstance(obj, list):
        return [_redact_deep(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _redact_deep(v) for k, v in obj.items()}
    return obj


def _extract_finding_detail(raw_body: str | None) -> str:
    """S1: Extract real hybrid & legacy finding body fields."""
    if not raw_body:
        return ""
    try:
        obj = json.loads(raw_body)
        if isinstance(obj, dict):
            parts = []
            for k in (
                "problem", "evidence", "exit_criteria", "evidence_level", "unverified_assumptions",
                "fix", "regression_risk", "summary", "impact", "suggestion",
                "done_criteria", "reason",
            ):
                v = obj.get(k)
                if isinstance(v, list):
                    v_str = "; ".join(str(x) for x in v if x)
                else:
                    v_str = str(v or "").strip()
                if v_str:
                    parts.append(f"{k}: {v_str}")
            return "\n".join(parts)
    except ValueError:
        pass
    return str(raw_body or "")


def _select_scoped_findings(c, req) -> tuple[list[dict], str]:
    """M3: Match findings strictly using the same ownership/rule/file rules as `relax._match_finding`."""
    repo, pr = req["repo"], int(req["pr_number"])
    rows = []
    match_status = "pr_scope"
    inferred = "origin" in req.keys() and (req["origin"] or "token") == "inferred"
    if req["scope"] == "finding" and inferred:
        # S1: 추정 행은 서버가 확정한 finding 하나와 해당 인용만으로 지적 재검토한다.
        fixed = c.execute(
            "SELECT * FROM findings WHERE id=? AND repo=? AND pr_number=?",
            (req["finding_id"], repo, pr),
        ).fetchone() if req["finding_id"] is not None else None
        rows = [fixed] if fixed is not None else []
        match_status = "matched" if rows else "unmatched_target"
    elif req["scope"] == "finding":
        req_rule = (req["rule"] or "").strip()
        req_file = relax._normalize_path(req["target_file"] or "")
        all_mine = c.execute(
            """SELECT * FROM findings
               WHERE repo=? AND pr_number=?
                 AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
                 AND COALESCE(comment_id, '') != 'exists'
               ORDER BY id DESC""",
            (repo, pr),
        ).fetchall()
        matched = []
        for r in all_mine:
            if req_rule and relax._finding_rule(r["fp"]) != req_rule:
                continue
            if req_file and relax._normalize_path(r["file"] or "") != req_file:
                continue
            matched.append(r)
        if len(matched) == 1:
            match_status = "matched"
            rows = matched
        elif len(matched) > 1:
            match_status = "ambiguous_target"
            rows = matched[:6]
        else:
            match_status = "unmatched_target"
            rows = []
    else:
        rows = list(c.execute(
            """SELECT * FROM findings
               WHERE repo=? AND pr_number=?
                 AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
                 AND COALESCE(comment_id, '') != 'exists'
               ORDER BY id DESC LIMIT 12""",
            (repo, pr),
        ).fetchall())

    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "file": comment_digest.redact_secrets(r["file"] or ""),
            "line": comment_digest.redact_secrets(str(r["line"] or ""), 40),
            "rule": comment_digest.redact_secrets(relax._finding_rule(r["fp"] or ""), 120),
            "title": comment_digest.redact_secrets(r["title"] or "", 200),
            "status": r["status"] or "",
            "blocking_level": r["blocking_level"] or "blocking",
            "detail": comment_digest.redact_secrets(_extract_finding_detail(r["body"]), 900),
        })
    return out, match_status


def _fetch_readonly_diff(repo: str, pr: int, base_sha: str, head_sha: str) -> tuple[str, str]:
    """M1/M2/R2-F1: Strictly read-only fixed-SHA remote compare diff (zero DB/card/git-cache mutations).

    Returns (diff_text, source_label).
    """
    if _SHA_RE.fullmatch(base_sha or "") and _SHA_RE.fullmatch(head_sha or ""):
        try:
            r = ghclient._run(
                ["api", "-H", "Accept: application/vnd.github.v3.diff", f"repos/{repo}/compare/{base_sha}...{head_sha}"],
                check=False,
                timeout=20,
            )
            if r.returncode == 0 and r.stdout:
                return r.stdout, "github_compare_ro"
        except (ghclient.GhError, OSError, subprocess.TimeoutExpired):
            pass
    return "", "diff_unavailable"


def _extract_explicit_comment_citations(text: str, repo: str, pr: int) -> list[str]:
    """S2/R2: Accept ONLY canonical same-PR `#issuecomment-<id>` URLs or standalone `#issuecomment-<id>` anchors."""
    pat = re.compile(
        rf"(?:https://github\.com/{re.escape(repo)}/pull/{int(pr)}|(?<![A-Za-z0-9_./:-]))#issuecomment-(\d{{5,14}})\b",
        re.I,
    )
    out: list[str] = []
    for m in pat.finditer(text or ""):
        cid = m.group(1)
        if cid not in out:
            out.append(cid)
        if len(out) >= MAX_REF_COMMENTS:
            break
    return out


def collect_scoped_context(c, req, head_sha: str) -> dict:
    """M1/M2/M3/S1/S2: Strictly read-only, head-pinned scoped context collection."""
    repo, pr = req["repo"], int(req["pr_number"])
    observed = ghclient.pr_view(repo, pr, timeout=15)
    if not isinstance(observed, dict) or observed.get("state") != "OPEN":
        raise ValueError("pr_not_open")
    if observed.get("headRefOid") != head_sha:
        raise ValueError("head_changed")

    # Fetch exact base commit SHA via read-only REST pulls/{pr} (so diff is pinned to base_sha...head_sha)
    base_sha = str(observed.get("baseRefOid") or "")
    if not _SHA_RE.fullmatch(base_sha):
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

    changed_files = [
        str(f["path"])
        for f in (observed.get("files") or [])
        if isinstance(f, dict) and f.get("path")
    ]
    scoped_findings, target_match_status = _select_scoped_findings(c, req)
    evidence_clean = relax._strip_boilerplate_header_lines(req["evidence_text"] or "")[:1200]
    # S06: 추정 행은 고정 finding 과 그 인용으로만 재검토한다 — 인용 속 파일 언급·댓글 참조로 범위를 넓히지 않는다.
    inferred = "origin" in req.keys() and (req["origin"] or "token") == "inferred"

    # Determine scoped files strictly from target_file + matched findings + explicit file mentions in evidence
    scoped_files_set: set[str] = set()
    if req["target_file"]:
        scoped_files_set.add(relax._normalize_path(req["target_file"]))
    for f in scoped_findings:
        if f["file"]:
            scoped_files_set.add(relax._normalize_path(f["file"]))
    ev_lower = evidence_clean.casefold()
    for path in ([] if inferred else changed_files):
        bn = os.path.basename(path).casefold()
        if path.casefold() in ev_lower or (len(bn) >= 5 and bn in ev_lower):
            scoped_files_set.add(path)

    raw_diff, diff_source = _fetch_readonly_diff(repo, pr, base_sha, head_sha)
    # S1: Use canonical prdiff.split_by_file to preserve spaces & renames
    diff_by_file = {
        relax._normalize_path(p): chunk
        for p, chunk, _add, _del in prdiff.split_by_file(raw_diff)
        if p
    }
    # M3: Never substitute unrelated PR files when scoped_files_set is empty!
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

    # S2: Fetch ONLY explicitly cited same-PR issue comments (#issuecomment-<id> or canonical URL)
    own_ids = {str(req["source_comment_id"])}
    if inferred:
        own_ids.add(str(req["origin_comment_id"] or ""))
    cited_ids = [] if inferred else [
        cid for cid in _extract_explicit_comment_citations(evidence_clean, repo, pr)
        if cid not in own_ids
    ]
    referenced_comments: list[dict] = []
    ref_status = "none"
    if cited_ids:
        try:
            all_cms = ghclient.issue_comments(repo, pr) or []
            by_id = {str(cm.get("id") or ""): cm for cm in all_cms if isinstance(cm, dict)}
            for cid in cited_ids:
                cm = by_id.get(cid)
                if cm:
                    referenced_comments.append({
                        "comment_id": cid,
                        "author": str(cm.get("user") or cm.get("login") or ""),
                        "body": str(cm.get("body") or "")[:MAX_COMMENT_EXCERPT],
                    })
            ref_status = "ok" if len(referenced_comments) == len(cited_ids) else "partial_missing"
        except Exception:  # noqa: BLE001
            ref_status = "unavailable"

    # Re-verify head did not move during collection (M2)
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
        "head_sha": head_sha,
        "base_sha": base_sha,
        "diff_source": diff_source,
        "target_match_status": target_match_status,
        "changed_files": changed_files,
        "request": {
            "id": int(req["id"]),
            "revision": int(req["revision"] or 1),
            "scope": req["scope"],
            "requested_action": req["requested_action"],
            "reason_code": req["reason_code"],
            "target_file": req["target_file"] or "",
            "rule": req["rule"] or "",
            "request_head_sha": req["request_head_sha"] or "",
            "evidence_text": evidence_clean,
        },
        "scoped_findings": scoped_findings,
        "scoped_files": [d["file"] for d in diff_slices],
        "diff_slices": diff_slices,
        "referenced_comments": referenced_comments,
        "referenced_comments_status": ref_status,
    }
    return _redact_deep(ctx)


def _build_prompt(ctx: dict) -> str:
    tpl = PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    safe_ctx = _redact_deep(ctx)
    raw_json = json.dumps(safe_ctx, ensure_ascii=False, indent=2)
    safe_json = raw_json.replace("<", "\\u003c").replace(">", "\\u003e")
    return tpl.replace("__RELAX_CONTEXT_JSON__", safe_json, 1)


def _strip_relax_tokens(text: str) -> str:
    return re.sub(r"\[lookout:relax[^\]]*\]", "", text or "", flags=re.I)


def validate_review_result(raw_llm: dict, ctx: dict) -> dict:
    """M3/M5: Strictly validate LLM output, rebind to provided diff slices, forbid empty-evidence accept."""
    if not isinstance(raw_llm, dict):
        raise ValueError("invalid_result")
    if comment_digest.has_secret(json.dumps(raw_llm, ensure_ascii=False)):
        raise ValueError("secret_detected")

    raw_disp = str(raw_llm.get("disposition") or "").strip().casefold()
    raw_verdict = str(raw_llm.get("verdict") or "").strip().casefold()
    if raw_disp in VALID_DISPOSITIONS:
        disposition = raw_disp
        verdict = _DISPOSITION_TO_VERDICT[disposition]
    else:
        verdict = raw_verdict if raw_verdict in VALID_VERDICTS else "needs_check"
        disposition = _VERDICT_TO_DISPOSITION[verdict]

    defect_status = str(raw_llm.get("defect_status") or "").strip().casefold()
    if defect_status not in VALID_DEFECT_STATUSES:
        if disposition == "dismiss_false_positive":
            defect_status = "refuted"
        elif disposition in ("keep_blocking", "accept_defer"):
            defect_status = "confirmed"
        else:
            defect_status = "unverified"

    decision_question = comment_digest._sanitize_output_text(
        _strip_relax_tokens(str(raw_llm.get("decision_question") or "")), 180
    )
    verification_method = comment_digest._sanitize_output_text(
        _strip_relax_tokens(str(raw_llm.get("verification_method") or "")), 180
    )

    summary = comment_digest._sanitize_output_text(_strip_relax_tokens(str(raw_llm.get("summary") or "")), 160)
    if not summary:
        summary = "작성자 근거와 관련 diff를 대조했습니다. 세부 항목을 확인하세요."

    checks_out: list[dict] = []
    for item in (raw_llm.get("checks") or [])[:6]:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "unverified").strip().casefold()
        if st not in VALID_CHECK_STATUSES:
            st = "unverified"
        claim = comment_digest._sanitize_output_text(_strip_relax_tokens(str(item.get("claim") or "")), 120)
        ev = comment_digest._sanitize_output_text(_strip_relax_tokens(str(item.get("evidence") or "")), 220)
        if claim or ev:
            checks_out.append({"claim": claim or "주장 확인", "status": st, "evidence": ev})

    risks_out: list[str] = []
    for rk in (raw_llm.get("residual_risks") or [])[:4]:
        s = comment_digest._sanitize_output_text(_strip_relax_tokens(str(rk or "")), 160)
        if s:
            risks_out.append(s)

    suggested_note = comment_digest._sanitize_output_text(
        _strip_relax_tokens(str(raw_llm.get("suggested_note") or "")), 220
    )

    # M3: Output scoped_files MUST be a subset of files whose actual diff slice was provided
    provided_slice_files = [d["file"] for d in (ctx.get("diff_slices") or []) if isinstance(d, dict) and d.get("file")]
    provided_set = set(provided_slice_files)
    scoped_files: list[str] = []
    for p in (raw_llm.get("scoped_files") or []):
        ps = str(p or "").strip()
        if ps and ps in provided_set and ps not in scoped_files:
            scoped_files.append(ps)
    if not scoped_files and provided_slice_files:
        scoped_files = provided_slice_files[:8]

    # M3/R2: Never allow `accept` recommendation when diff, non-empty evidence, or target match is missing/ambiguous
    evidence_downgraded = False
    has_supported_check = any(
        ch["status"] in ("supported", "partial") and bool(ch["evidence"].strip())
        for ch in checks_out
    )
    if verdict == "accept" and (
        not provided_slice_files
        or not checks_out
        or not has_supported_check
        or ctx.get("target_match_status") in ("unmatched_target", "ambiguous_target")
    ):
        disposition = "request_evidence"
        verdict = "needs_check"
        defect_status = "unverified"
        evidence_downgraded = True
        suggested_note = ""
        if not decision_question:
            decision_question = "실제 변경 diff 또는 검증 근거로 해당 지적이 해소·비해당임을 확인할 수 있나요?"
        if "실제 관련 diff 또는 확인된 검증 근거가 부족해 수락 추천을 보류했습니다." not in risks_out:
            risks_out.insert(0, "실제 관련 diff 또는 확인된 검증 근거가 부족해 수락 추천을 보류했습니다.")

    if disposition == "request_evidence" and not decision_question:
        decision_question = "판정을 바꿀 핵심 확인 질문(재현 결과·테스트·호출 경로)을 작성자에게 확인해 주세요."

    req_meta = ctx.get("request") or {}
    return {
        "verdict": verdict,
        "verdict_label": VERDICT_LABELS[verdict],
        "disposition": disposition,
        "disposition_label": DISPOSITION_LABELS[disposition],
        "defect_status": defect_status,
        "defect_status_label": DEFECT_STATUS_LABELS[defect_status],
        "decision_question": decision_question,
        "verification_method": verification_method,
        "evidence_downgraded": evidence_downgraded,
        "summary": summary,
        "checks": checks_out,
        "residual_risks": risks_out[:4],
        "suggested_note": suggested_note,
        "scoped_files": scoped_files[:8],
        "scoped_finding_count": len(ctx.get("scoped_findings") or []),
        "diff_source": ctx.get("diff_source") or "diff_unavailable",
        "target_match_status": ctx.get("target_match_status") or "",
        "head_sha": ctx.get("head_sha") or "",
        "base_sha": ctx.get("base_sha") or "",
        "request_revision": int(req_meta.get("revision") or 1),
    }


def _classify_error(exc: Exception) -> str:
    msg = str(exc or "").strip()
    if msg in _SAFE_ERROR_CODES:
        return msg
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(exc, engines.EngineError):
        return "engine_failed"
    if "secret_detected" in msg:
        return "secret_detected"
    if "invalid_result" in msg or isinstance(exc, json.JSONDecodeError):
        return "invalid_result"
    return "review_failed"


def run_relax_review_job(review_id: int) -> None:
    """Background subprocess entry point: strict ownership CAS, read-only context, isolated LLM."""
    with db.connect() as c:
        row = _get(c, review_id)
        if not row or row["status"] != "running":
            return
        token = row["run_token"] or ""
        now = db.now()
        # S4: Claim worker ownership strictly (reject duplicate worker or expired lease)
        claimed = c.execute(
            """UPDATE pr_relax_reviews SET runner_pid=?, updated_at=?
               WHERE id=? AND run_token=? AND status='running'
                 AND (runner_pid IS NULL OR runner_pid=?) AND lease_until>?""",
            (os.getpid(), now, int(review_id), token, os.getpid(), now),
        ).rowcount
        if claimed != 1:
            return
        req = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (int(row["request_id"]),)).fetchone()
        if not req:
            _fail(c, review_id, token, "request_not_found")
            return
        head = row["head_sha"] or ""
        eng, model, effort = row["engine"] or "", row["model"] or "", row["effort"] or ""
        lease_until = float(row["lease_until"] or (now + LEASE_SECONDS))

    try:
        with db.connect() as c:
            if not _set_phase(c, review_id, token, "collecting"):
                return
            ctx = collect_scoped_context(c, req, head)

        with db.connect() as c:
            if not _set_phase(c, review_id, token, "analyzing"):
                return

        # S4: Refuse to launch LLM if lease is already nearly expired
        remaining_raw = int(lease_until - db.now()) - 15
        if remaining_raw <= 10:
            with db.connect() as c:
                _fail(c, review_id, token, "lease_expired")
            return
        remaining = min(240, remaining_raw)

        prompt = _build_prompt(ctx)
        with tempfile.TemporaryDirectory(prefix="lookout-relax-review-") as tmpdir:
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
        validated = validate_review_result(raw_llm, ctx)

        with db.connect() as c:
            with db.immediate_tx(c):
                now_save = db.now()
                c.execute(
                    """UPDATE pr_relax_reviews
                       SET status='ready', verdict=?, result_json=?, error=NULL, updated_at=?
                       WHERE id=? AND run_token=? AND status='running' AND lease_until>?""",
                    (
                        validated["verdict"],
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
    ap = argparse.ArgumentParser(description="Lookout on-demand relax request reviewer")
    ap.add_argument("--id", type=int, required=True)
    args = ap.parse_args(argv)
    run_relax_review_job(args.id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
