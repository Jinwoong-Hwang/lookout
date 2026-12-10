"""Manually started PR diagnosis and recoverable, manually confirmed posting."""
import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from . import config, db, engines, ghclient, guidelines, health, profiles, review_store, settings

CFG = config.CFG
PROMPT_PATH = "guidelines/30-stages/diagnostic.md"
AUTO_HEADER = "🤖 Lookout 자동 진단"
COMMENT_MAX_LINES = 20
COMMENT_MAX_CHARS = 3000
LIMIT_PREFIX = "커밋·리뷰 기록만 본 진단입니다"
SAFETY_FOOTER = (
    "에이전트에게 맡길 때: 각 항목의 원 지적과 종료 조건을 기준으로 삼고, "
    "위에 없는 파일·정책은 바꾸지 않으며, 결정 필요 항목과 push·PR 본문·답글 게시는 작성자 확인 뒤에 진행합니다."
)
_CAUSES = ("A", "B", "C", "D", "E")
VERDICTS = frozenset(("regression_confirmed", "partial_regression", "scope_late_discovery",
                      "insufficient_evidence", "low_risk"))
_PRIVATE_KEY_START = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_SECRET = re.compile(rf"AKIA[0-9A-Z]{{16}}|gh[pousr]_[A-Za-z0-9]{{20,}}|"
                     rf"github_pat_[A-Za-z0-9_]{{20,}}|{_PRIVATE_KEY_START}")
_PRIVATE_KEY_BLOCK = re.compile(rf"{_PRIVATE_KEY_START}[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_FENCES = re.compile(r"`{3,}|~{3,}")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(
    r"(?:(?:https?|ftp|file|javascript|data):[^\s<>)\]]+"
    r"|(?<![\w/])(?:www\.[A-Za-z0-9.-]+|//[A-Za-z0-9.-]+\.[A-Za-z]{2,})[^\s<>)\]]*)",
    re.I,
)
_INVISIBLE = re.compile(
    r"[\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e007f]"
)
_MENTION = re.compile(r"(?<![\w`/])@[A-Za-z0-9][A-Za-z0-9-]*(?![\w/-])")
_RESERVED = re.compile(r"hermes:|lookout:fb|lookout:relax|\[fb:|<!--|-->", re.I)
_SHA = re.compile(r"[0-9a-f]{40}", re.I)
# An independently invoked start may observe the committed reservation before Popen returns.
_STARTUP_GRACE_SECONDS = 15
_INPUT_COMMIT_EDGE = 10
_RECONCILE_WAIT_SECONDS = 30


def _error(code, status=409, **fields):
    return {"ok": False, "error": code, "http_status": status, **fields}


def _get(c, diag_id):
    return c.execute("SELECT * FROM pr_diagnostics WHERE id=?", (diag_id,)).fetchone()


def _card(c, card_id):
    return c.execute("SELECT * FROM cards WHERE id=? AND kind NOT IN ('root','issue')",
                     (card_id,)).fetchone()


_PHASE_META = {
    "starting": ("진단 프로세스 시작 중", 8),
    "collecting": ("PR 커밋·리뷰 타임라인 수집 중", 22),
    "analyzing": ("원인·회귀 체인 분석 중", 35),
    "validating": ("진단 결과 검증 중", 90),
    "saving": ("결과 저장 중", 96),
}


def _set_progress(c, diag_id, token, phase):
    label, base = _PHASE_META.get(phase, ("진단 진행 중", 15))
    payload = json.dumps({"phase": phase, "label": label, "base_pct": base, "phase_started_at": db.now()},
                         ensure_ascii=False)
    c.execute("""UPDATE pr_diagnostics SET result_json=?, updated_at=?
                 WHERE id=? AND run_token=? AND status='running'""",
              (payload, db.now(), diag_id, token))


def _compute_progress(row):
    if not row or row["status"] != "running":
        return None
    now = db.now()
    created = float(row["created_at"] or now)
    elapsed = max(0, int(now - created))
    phase, label, base_pct, phase_ts = "starting", _PHASE_META["starting"][0], _PHASE_META["starting"][1], created
    try:
        meta = json.loads(row["result_json"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if isinstance(meta, dict) and meta.get("phase") in _PHASE_META:
        phase = meta["phase"]
        label, base_pct = _PHASE_META[phase]
        phase_ts = float(meta.get("phase_started_at") or created)
    phase_elapsed = max(0.0, now - phase_ts)
    if phase == "starting":
        pct = min(18, base_pct + int(phase_elapsed * 1.2))
    elif phase == "collecting":
        pct = min(32, base_pct + int(phase_elapsed * 0.8))
    elif phase == "analyzing":
        import math
        pct = min(88, base_pct + int(53 * (1.0 - math.exp(-phase_elapsed / 65.0))))
    else:
        pct = base_pct
    return {"phase": phase, "label": label, "pct": int(pct), "elapsed_sec": elapsed}


_VISIBLE_SQL = "NOT (status='failed' AND error='cancelled')"


def _is_cancelled(row):
    return bool(row) and row["status"] == "failed" and row["error"] == "cancelled"


def lookup(c, *, diag_id=None, card_id=None):
    if diag_id is not None:
        row = _get(c, diag_id)
        if row is None:
            return _error("diagnostic_not_found", 404)
        repo, pr = row["repo"], row["pr_number"]
        if _is_cancelled(row):
            row = c.execute(f"""SELECT * FROM pr_diagnostics WHERE repo=? AND pr_number=? AND {_VISIBLE_SQL}
                               ORDER BY id DESC LIMIT 1""", (repo, pr)).fetchone()
    else:
        card = _card(c, card_id)
        if card is None:
            return _error("card_not_found", 404)
        repo, pr = card["repo"], card["pr_number"]
        row = c.execute(f"""SELECT * FROM pr_diagnostics WHERE repo=? AND pr_number=? AND {_VISIBLE_SQL}
                           ORDER BY id DESC LIMIT 1""", (repo, pr)).fetchone()
    ordered = [dict(item) for item in c.execute(f"""
        SELECT id, status, verdict, head_sha FROM pr_diagnostics
        WHERE repo=? AND pr_number=? AND {_VISIBLE_SQL} ORDER BY id ASC
        """, (repo, pr))]
    seq_by_id = {}
    for seq, entry in enumerate(ordered, 1):
        entry["seq"] = seq
        seq_by_id[entry["id"]] = seq
    history = list(reversed(ordered))
    fields = ("id", "card_id", "repo", "pr_number", "head_sha", "status", "engine", "model",
              "effort", "input_sha256", "verdict", "report_md", "comment_draft",
              "posted_head_sha", "confirmed_remote_head", "posted_comment_url", "error",
              "created_at", "updated_at")
    item = {key: row[key] for key in fields} if row else None
    if item is not None:
        item["seq"] = seq_by_id.get(row["id"])
        item["progress"] = _compute_progress(row)
    return {"ok": True, "diagnostic": item, "history": history}


def _alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _fail(c, diag_id, token, error):
    return c.execute("""UPDATE pr_diagnostics SET status='failed', error=?, updated_at=?
                        WHERE id=? AND run_token IS ? AND status='running'""",
                     (error, db.now(), diag_id, token)).rowcount


def _stop_process(pid, diag_id):
    if not pid:
        return
    try:
        # Check ownership before signalling a PID that the OS could have reused.
        if os.getpgid(pid) != pid:
            return
        command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True, timeout=2).stdout
        if re.search(rf"(?:^|\s)-m src\.diagnostic --id {diag_id}(?:\s|$)", command):
            os.killpg(pid, signal.SIGTERM)
    except (OSError, subprocess.TimeoutExpired):
        pass


def recover_orphans(c):
    now = db.now()
    count = 0
    for row in c.execute("""SELECT id, runner_pid, run_token, lease_until, updated_at
                            FROM pr_diagnostics WHERE status='running'""").fetchall():
        pid = row["runner_pid"]
        expired = row["lease_until"] is None or row["lease_until"] <= now
        launching = pid is None and row["run_token"] and now - row["updated_at"] < _STARTUP_GRACE_SECONDS
        if not expired and (launching or _alive(pid)):
            continue
        # Do not reclaim a worker that registered its PID since the SELECT.
        claimed = c.execute("""UPDATE pr_diagnostics SET status='failed', error='orphaned', updated_at=?
                              WHERE id=? AND run_token IS ? AND status='running' AND runner_pid IS ?
                                AND lease_until IS ?""",
                            (now, row["id"], row["run_token"], pid, row["lease_until"])).rowcount
        if claimed and expired:
            _stop_process(pid, row["id"])
        count += claimed
    return count


def _eligible(card):
    return card is not None and card["status"] in health.BOARD_STATUSES and bool(card["head_sha"])


def start_diagnostic(c, card_id: int, *, engine: str = "", use_advanced: bool = True) -> dict:
    card = _card(c, card_id)
    if not _eligible(card):
        return _error("card_not_eligible", 404)
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    if engine and engine not in engines.ENGINES:
        return _error("invalid_engine", 400)
    try:
        remote = ghclient.pr_view(repo, pr, timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return _error("remote_unavailable")
    if remote.get("state") != "OPEN" or remote.get("headRefOid") != head:
        return _error("card_not_current", cur_head=remote.get("headRefOid") or "")
    eng = engine or card["engine"] or CFG.get("default_engine", "claude")
    if eng not in engines.ENGINES:
        eng = "claude"
    try:
        spec = engines.resolve_auto_slot(c, eng, role="audit", use_advanced=use_advanced)
        # Explicit selection must never use a configured fallback or guess model availability.
        model = engines.effective_model(eng, spec.get("model") or "")
        if eng == "agy":
            model = engines.enforce_agy_model(model)
        if eng == "claude" and model not in engines.CLAUDE_MODELS:
            return _error("model_unavailable")
        spec = {**spec, "model": model, "require_verified_model": True}
        spec.pop("fallback", None)
        run = guidelines.resolve_slot_model(spec, explicit_engine=eng,
                                             repo_policy=profiles.policy_from_card(card))["resolved"]
        model = engines.effective_model(eng, run.get("model") or "")
        if not model:
            return _error("model_unavailable")
        effort = engines.effective_effort(eng, model, run.get("effort") or "")
    except (guidelines.ModelUnavailableError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return _error("model_unavailable")
    recover_orphans(c)
    risks = health.evaluate_card_risks(c, card, health.get(c, repo, pr))["risks"]
    token = uuid.uuid4().hex
    try:
        with db.immediate_tx(c):
            latest = _card(c, card_id)
            if not _eligible(latest) or (latest["repo"], latest["pr_number"], latest["head_sha"]) != (repo, pr, head):
                return _error("card_not_current")
            if c.execute("""SELECT 1 FROM pr_diagnostics WHERE repo=? AND pr_number=?
                        AND status IN ('running','posting')""", (repo, pr)).fetchone():
                return _error("diagnostic_active")
            running = c.execute("SELECT COUNT(*) FROM pr_diagnostics WHERE status='running'").fetchone()[0]
            if running >= settings.effective(c, "max_concurrent_diagnostics"):
                return _error("diagnostic_limit")
            now = db.now()
            diag_id = c.execute("""
                INSERT INTO pr_diagnostics(card_id, repo, pr_number, head_sha, status, engine,
                                           model, effort, run_token, lease_until, trigger_risks_json,
                                           created_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
                """, (card_id, repo, pr, head, eng, model, effort, token,
                      now + CFG["diagnostic_lease_seconds"], json.dumps(risks), now, now)).lastrowid
    except sqlite3.IntegrityError:
        return _error("diagnostic_active")
    try:
        child = subprocess.Popen([sys.executable, "-m", "src.diagnostic", "--id", str(diag_id)],
                                 cwd=config.HERMES_HOME, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
    except OSError:
        _fail(c, diag_id, token, "launch_failed")
        return _error("launch_failed", 500, id=diag_id)
    saved = c.execute("""UPDATE pr_diagnostics SET runner_pid=? WHERE id=? AND run_token=?
                         AND status='running' AND (runner_pid IS NULL OR runner_pid=?)""",
                      (child.pid, diag_id, token, child.pid)).rowcount
    state = _get(c, diag_id)["status"]
    if not saved and state == "failed":
        _stop_process(child.pid, diag_id)
    return {"ok": True, "id": diag_id, "status": state}


def cancel_diagnostic(c, diag_id: int):
    with db.immediate_tx(c):
        row = _get(c, diag_id)
        if row is None:
            return _error("diagnostic_not_found", 404)
        if not _fail(c, diag_id, row["run_token"], "cancelled"):
            return _error("diagnostic_not_running")
    _stop_process(row["runner_pid"], diag_id)
    return {"ok": True, "id": diag_id, "status": "failed", "error": "cancelled"}


def _redact(text, limit):
    # Redact the full token or PEM block before clipping untrusted excerpts.
    raw = str(text or "")
    raw = _SECRET.sub("[redacted]", _PRIVATE_KEY_BLOCK.sub("[redacted]", raw))
    return raw[:limit]


def _commit_stat(repo, commit, deadline):
    sha = commit.get("sha") or ""
    if not _SHA.fullmatch(sha):
        raise ValueError("invalid source commit")
    source = json.loads(ghclient._run(["api", f"repos/{repo}/commits/{sha}"],
                                     timeout=health._timeout(deadline, 15)).stdout)
    if source.get("sha") != sha:
        raise ValueError("commit stat SHA mismatch")
    metadata = commit.get("commit") or {}
    return {"sha": sha, "date": (metadata.get("committer") or {}).get("date"),
            "subject": _redact((metadata.get("message") or "").split("\n", 1)[0], 320),
            "stats": {k: (source.get("stats") or {}).get(k) for k in ("additions", "deletions", "total")},
            "files": [_redact(f.get("filename"), 400) for f in (source.get("files") or [])[:30]]}


def _collect_input(c, row):
    repo, pr, head = row["repo"], row["pr_number"], row["head_sha"]
    deadline = time.monotonic() + min(120, max(0, row["lease_until"] - db.now()))
    info, commits, entries = health._activity(repo, pr, deadline)
    if info.get("state") != "open" or (info.get("head") or {}).get("sha") != head:
        raise ValueError("head changed before analysis")
    sampled = health._commit_sampled(info, commits, head)
    chosen = commits[:_INPUT_COMMIT_EDGE] + commits[max(_INPUT_COMMIT_EDGE, len(commits) - _INPUT_COMMIT_EDGE):]
    excerpts = [_commit_stat(repo, commit, deadline) for commit in chosen]
    observed = ghclient.pr_view(repo, pr, timeout=health._timeout(deadline, 15))
    if observed.get("state") != "OPEN" or observed.get("headRefOid") != head:
        raise ValueError("head changed during analysis input collection")
    files = [f["path"] for f in observed.get("files") or [] if f.get("path")]
    activity = sorted(health._timeline(info, entries), key=lambda r: (r[3], r[0], str(r[1]["id"])))
    authors, reviews = [], []
    actors = {}
    for source, item, actor, date, author in activity:
        body = _redact(item.get("body"), 650).strip()
        if not body and source != "review":
            continue
        uid, login = health._identity(actor)
        lookout = ghclient.FP_MARKER in (item.get("body") or "")
        name = ("lookout" if lookout else
                "author" if author else
                actors.setdefault(uid or login, f"reviewer-{len(actors) + 1}"))
        message = {"id": f"{source}:{item['id']}", "actor": name, "date": date, "body": body}
        (authors if author and not lookout else reviews).append(message)

    findings = c.execute("""SELECT file, status, comment_id, fp FROM findings
                           WHERE repo=? AND pr_number=? ORDER BY id DESC""", (repo, pr)).fetchall()
    posted, excluded = [], {key: 0 for key in ("exists", "DRYRUN", "SILENT", "other")}
    issue_posts = {str(item["id"]): item for item in entries.get("issue", []) if item.get("id")}
    posted_total = 0
    for f in findings:
        comment_id = f["comment_id"]
        if db.is_my_post(comment_id):
            posted_total += 1
            if len(posted) < 30:
                # The current finding body may have been rewritten after the actual posting.
                ident = re.search(r"#issuecomment-(\d+)$", str(comment_id))
                original = issue_posts.get(ident[1], {}) if ident else {}
                original_body = original.get("body") or ""
                original_summary = ""
                if (f"{ghclient.FP_MARKER}{f['fp']} -->" in original_body
                        and not ghclient.is_diagnostic_comment(original_body)):
                    original_summary = _redact(ghclient.compact_findings("Lookout", original_body), 700)
                posted.append({"id": _redact(f["fp"], 400), "file": _redact(f["file"], 400),
                               "status": f["status"], "comment_id": _redact(comment_id, 320),
                               "public_summary": original_summary})
        else:
            excluded[comment_id if comment_id in excluded else "other"] += 1

    signals = health.get(c, repo, pr)
    merge_base = None
    if signals and signals["head_sha"] == head:
        merge_base = health._object(signals["metrics_json"]).get("merge_base")
    snapshot = {"repo": repo, "pr_number": pr, "head_sha": head, "diagnostic_id": row["id"],
                "card_id": row["card_id"], "captured_at": db.now(), "merge_base": merge_base,
                "base_sha": (info.get("base") or {}).get("sha"),
                "engine": row["engine"], "model": row["model"], "effort": row["effort"],
                "changed_files": [_redact(path, 400) for path in files[:300]],
                "sampled": sampled, "commits_collected": len(commits),
                "commit_window_end_sha": commits[-1].get("sha") if commits else None,
                "commits_total": info.get("commits"), "commits_omitted": max(0, (info.get("commits") or len(commits)) - len(excerpts)),
                "commits": excerpts, "pr_author_context": _redact(info.get("body"), 3000),
                "author_replies": authors[-12:], "author_replies_omitted": max(len(authors) - 12, 0),
                "review_activity": reviews[-30:], "review_activity_omitted": max(len(reviews) - 30, 0),
                "posted_findings": posted, "posted_findings_omitted": posted_total - len(posted),
                "changed_files_omitted": max(len(files) - 300, 0), "non_public_findings": excluded}
    logins = {actor.get("login") for _, _, actor, _, _ in activity if actor.get("login")}
    return snapshot, set(files), logins


def _no_names(text, logins):
    for login in sorted(logins, key=len, reverse=True):
        text = re.sub(r"(?<![\w@/-])(?<!\w\.)" + re.escape(login) + r"(?![\w@/-]|\.\w)",
                      "리뷰 참여자", text, flags=re.I)
    return text


def _snapshot_limit_line(snapshot):
    if not isinstance(snapshot, dict) or not any(
        key in snapshot for key in ("commits_total", "commits_omitted", "review_activity", "author_replies")
    ):
        return ""
    c_shown = len(snapshot.get("commits") or ())
    c_total = snapshot.get("commits_total")
    if not isinstance(c_total, int) or c_total < c_shown:
        c_total = c_shown + int(snapshot.get("commits_omitted") or 0)
    r_shown = len(snapshot.get("review_activity") or ())
    r_total = r_shown + int(snapshot.get("review_activity_omitted") or 0)
    a_shown = len(snapshot.get("author_replies") or ())
    a_total = a_shown + int(snapshot.get("author_replies_omitted") or 0)
    return (f"{LIMIT_PREFIX}(코드 diff 미확인 · 커밋 {c_shown}/{c_total} · "
            f"리뷰 활동 {r_shown}/{r_total} · 작성자 답글 {a_shown}/{a_total}). "
            "아래는 수정 지시가 아니라 확인할 가설입니다.")


def _unescape_all(text):
    for _ in range(4):
        nxt = html.unescape(text)
        if nxt == text:
            break
        text = nxt
    return text


def _strip_fixed_lines(body, *, strip_limit=False, strip_safety=False):
    lines = body.splitlines()
    changed = True
    while changed and lines:
        changed = False
        head_s = lines[0].strip()
        if (not head_s
                or head_s == AUTO_HEADER
                or head_s.startswith(f"{AUTO_HEADER} · 분석 기준 ")
                or (strip_limit and head_s.startswith(LIMIT_PREFIX))):
            lines.pop(0)
            changed = True
    if strip_safety:
        lines = [line for line in lines if not line.strip().startswith("에이전트에게 맡길 때:")]
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _comment_text(text, *, cap=False, logins=(), head="", limit_line="", include_safety=False):
    if not isinstance(text, str):
        raise ValueError("invalid comment")
    body = _INVISIBLE.sub("", _unescape_all(text)).strip()
    if not body or _SECRET.search(body):
        raise ValueError("empty or secret-bearing comment")
    body = _FENCES.sub("", body)
    body = _RESERVED.sub(lambda match: match[0].replace(":", "：").replace("<", "‹").replace(">", "›"),
                         body)
    body = body.replace("<", "&lt;")
    body = _MD_LINK.sub(r"\1", body)
    body = _URL.sub("[링크 제거]", body)
    body = _no_names(_MENTION.sub(lambda match: match[0][1:], body), logins)
    body = _strip_fixed_lines(body, strip_limit=bool(limit_line), strip_safety=include_safety)
    if not body.strip():
        raise ValueError("empty comment")
    header = f"{AUTO_HEADER} · 분석 기준 `{head[:10]}`" if head else AUTO_HEADER
    prefix_lines = [header]
    if limit_line:
        prefix_lines.append(limit_line)
    suffix_lines = ["", SAFETY_FOOTER] if include_safety else []
    if cap:
        max_body_lines = max(1, COMMENT_MAX_LINES - len(prefix_lines) - len(suffix_lines))
        mid_lines = body.splitlines()[:max_body_lines]
        while mid_lines and not mid_lines[-1].strip():
            mid_lines.pop()
        prefix = "\n".join(prefix_lines) + "\n"
        suffix = ("\n" + "\n".join(suffix_lines)) if suffix_lines else ""
        budget = max(0, COMMENT_MAX_CHARS - len(prefix) - len(suffix))
        mid = "\n".join(mid_lines)[:budget].rstrip()
        if not mid:
            raise ValueError("empty comment")
        return (prefix + mid + suffix)[:COMMENT_MAX_CHARS].rstrip()
    full_lines = prefix_lines + body.splitlines() + suffix_lines
    full = "\n".join(full_lines)
    if len(full) > COMMENT_MAX_CHARS or len(full_lines) > COMMENT_MAX_LINES:
        raise ValueError("comment too long")
    return full


def _snapshot_evidence_ids(snapshot):
    if not isinstance(snapshot, dict):
        return set()
    ids = set()
    for key in ("review_activity", "author_replies", "posted_findings"):
        for item in snapshot.get(key) or ():
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                ids.add(item["id"])
    return ids


def _validate_result(result, files, shas, logins=(), head="", snapshot=None):
    if (not isinstance(result, dict) or not isinstance(result.get("verdict"), str)
            or result["verdict"] not in VERDICTS):
        raise ValueError("invalid diagnostic verdict")
    counts = result.get("counts")
    if not isinstance(counts, dict) or any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError("invalid diagnostic counts")
    if _SECRET.search(_unescape_all(json.dumps(result, ensure_ascii=False))):
        raise ValueError("secret in diagnostic result")
    report = result.get("report_md")
    if not isinstance(report, str) or not report.strip():
        raise ValueError("missing diagnostic report")
    known_evidence = _snapshot_evidence_ids(snapshot)
    filtered = {"verdict": result["verdict"]}
    excluded = 0
    for key in ("hotspots", "chains"):
        items = result.get(key)
        if not isinstance(items, list):
            raise ValueError(f"invalid {key}")
        valid = []
        for item in items:
            if not isinstance(item, dict):
                excluded += 1
                continue
            if key == "hotspots":
                file = item.get("file")
                ok = isinstance(file, str) and file in files
            else:
                cause = item.get("cause")
                commits = item.get("commits")
                ev_ids = item.get("evidence_ids")
                commits_ok = isinstance(commits, list) and all(isinstance(sha, str) and sha in shas for sha in commits)
                cause_ok = cause in _CAUSES
                if cause == "A" and not commits:
                    commits_ok = False
                ev_ok = True
                if ev_ids is not None:
                    ev_ok = isinstance(ev_ids, list) and all(isinstance(eid, str) for eid in ev_ids)
                    if ev_ok and known_evidence:
                        ev_ok = all(eid in known_evidence for eid in ev_ids)
                ok = commits_ok and cause_ok and ev_ok
            if ok:
                valid.append(item)
            else:
                excluded += 1
        filtered[key] = valid
    filtered["counts"] = {k: sum(1 for item in filtered["chains"] if item.get("cause") == k) for k in _CAUSES}
    note = f"\n\n검증 제외 · 입력의 경로 또는 커밋을 확인할 수 없는 항목 {excluded}개" if excluded else ""
    clean_report = _FENCES.sub("", _INVISIBLE.sub("", _unescape_all(report))).replace("<", "&lt;").strip()
    filtered["report_md"] = clean_report[:20000 - len(note)] + note
    filtered["comment_draft"] = _comment_text(
        result.get("comment_draft"),
        cap=True,
        logins=logins,
        head=head,
        limit_line=_snapshot_limit_line(snapshot),
        include_safety=True,
    )
    return filtered


def _run_reserved_job(row, input_text):
    remaining = int(row["lease_until"] - db.now())
    runner_timeout = getattr(engines._runner(row["engine"]), "RUN_TIMEOUT", remaining)
    if remaining <= 0:
        raise ValueError("diagnostic lease expired")
    with tempfile.TemporaryDirectory(prefix="lookout-diag-") as scratch:
        Path(scratch, "input.json").write_text(input_text, encoding="utf-8")
        guidance = Path(config.path(PROMPT_PATH)).read_text(encoding="utf-8")
        return engines.run_json(guidance + "\n\nEvidence snapshot (JSON)\n" + input_text,
                                engine=row["engine"], model=row["model"], effort=row["effort"],
                                cwd=scratch, add_dir=scratch, timeout=min(remaining, runner_timeout), input_only=True)


def run_diagnostic_job(diag_id: int):
    with db.connect() as c:
        row = _get(c, diag_id)
        if row is None or row["status"] != "running":
            return
        token = row["run_token"]
        pid = os.getpid()
        if not c.execute("""UPDATE pr_diagnostics SET runner_pid=? WHERE id=? AND run_token=?
                            AND (runner_pid IS NULL OR runner_pid=?) AND status='running'
                            AND lease_until>?""", (pid, diag_id, token, pid, db.now())).rowcount:
            return
        error = "input_failed"
        try:
            _set_progress(c, diag_id, token, "collecting")
            snapshot, files, logins = _collect_input(c, row)
            input_text = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            error = "analysis_failed"
            _set_progress(c, diag_id, token, "analyzing")
            result = _run_reserved_job(row, input_text)
            error = "invalid_result"
            _set_progress(c, diag_id, token, "validating")
            validated = _validate_result(
                result, files, {item["sha"] for item in snapshot["commits"]}, logins,
                head=row["head_sha"], snapshot=snapshot,
            )
            error = "artifact_write_failed"
            _set_progress(c, diag_id, token, "saving")
            _save_result(c, row, input_text, validated)
        except Exception:
            # Runner exceptions may contain input or raw model output.
            _fail(c, diag_id, token, error)


def _save_result(c, row, input_text, result):
    parent = Path(review_store.pr_dir(row["repo"], row["pr_number"]), "diagnostics")
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / f"diag-{row['id']}"
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=parent) as stage:
        for name, content in (("input.json", input_text), ("report.md", result["report_md"]),
                              ("comment-draft.md", result["comment_draft"])):
            review_store._atomic_write_text(str(Path(stage, name)), content)
        with db.immediate_tx(c):
            now = db.now()
            updated = c.execute("""
                UPDATE pr_diagnostics SET status='ready', input_sha256=?, verdict=?, report_md=?,
                       comment_draft=?, result_json=?, updated_at=?
                WHERE id=? AND status='running' AND run_token=? AND lease_until>?
                """, (_sha256(input_text), result["verdict"], result["report_md"], result["comment_draft"],
                      json.dumps({k: v for k, v in result.items() if k not in ("report_md", "comment_draft")},
                                 ensure_ascii=False),
                      now, row["id"], row["run_token"], now)).rowcount
            if updated:
                os.rename(stage, dest)
            elif row["lease_until"] <= now:
                _fail(c, row["id"], row["run_token"], "orphaned")


def _sha256(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _marker(row, nonce):
    return f'{ghclient.DIAGNOSTIC_MARKER_PREFIX}id={row["id"]} nonce={nonce} head={row["head_sha"][:10]} -->'


def _comment_url(row, url, comment_id=None):
    if url:
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.netloc == "github.com"
                and parsed.path.casefold() == f'/{row["repo"]}/pull/{row["pr_number"]}'.casefold()
                and re.fullmatch(r"issuecomment-\d+", parsed.fragment) and not parsed.query):
            return url
    if str(comment_id or "").isdigit():
        return f'https://github.com/{row["repo"]}/pull/{row["pr_number"]}#issuecomment-{comment_id}'
    return ""


def _set_post_result(c, row, status, *, prior="posting", error=None, head=None, url=None):
    return c.execute("""
        UPDATE pr_diagnostics SET status=?, error=?, posted_head_sha=?, posted_comment_url=?, updated_at=?
        WHERE id=? AND status=? AND post_nonce=?
        """, (status, error, head, url, db.now(), row["id"], prior, row["post_nonce"])).rowcount


def _post_lock(diag_id):
    # A process exit releases flock, so reconcile can repair orphaned posting rows while
    # never treating a still-running send as a confirmed absence.
    path = Path(config.path("logs/diagnostic-post"), f"{diag_id}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def post_diagnostic(c, diag_id: int, comment_body: str, *, confirmed_remote_head: str = "",
                    force_publish_dryrun: bool = False) -> dict:
    row = _get(c, diag_id)
    if row is None:
        return _error("diagnostic_not_found", 404)
    try:
        body = _comment_text(comment_body, head=row["head_sha"])
    except ValueError:
        return _error("invalid_comment_body", 400)
    lock = _post_lock(diag_id)
    if lock is None:
        return _error("diagnostic_post_busy")
    with lock:
        return _post_locked(c, diag_id, body, confirmed_remote_head, force_publish_dryrun)


def _post_locked(c, diag_id, body, confirmed_remote_head, force_publish_dryrun):
    try:
        with db.immediate_tx(c):
            row = _get(c, diag_id)
            if row is None:
                return _error("diagnostic_not_found", 404)
            if row["status"] != "ready":
                return _error("diagnostic_not_ready", status_now=row["status"])
            nonce = uuid.uuid4().hex[:16]
            final_body = f"{body}\n{_marker(row, nonce)}"
            c.execute("""UPDATE pr_diagnostics SET status='posting', post_nonce=?, posted_body_sha256=?,
                         confirmed_remote_head=NULL, error=NULL, updated_at=? WHERE id=? AND status='ready'""",
                      (nonce, _sha256(final_body), db.now(), diag_id))
    except sqlite3.IntegrityError:
        return _error("diagnostic_active")
    row = _get(c, diag_id)

    def hold(reason, **fields):
        _set_post_result(c, row, "ready", error=reason)
        return _error(reason, **fields)

    try:
        remote = ghclient.pr_view(row["repo"], row["pr_number"], timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return hold("remote_unavailable")
    cur_head = remote.get("headRefOid")
    if remote.get("state") != "OPEN" or remote.get("isDraft"):
        return hold("pr_not_publishable")
    if not cur_head:
        return hold("remote_unavailable")
    if cur_head != row["head_sha"] and confirmed_remote_head != cur_head:
        return hold("stale_head", cur_head=cur_head)
    card = _card(c, row["card_id"])
    if card is None or (card["repo"], card["pr_number"]) != (row["repo"], row["pr_number"]):
        return hold("card_not_found")
    policies = (profiles.policy_from_card(card), profiles.policy_for_repo(row["repo"]))
    modes = {policy.get("comment_policy") for policy in policies}
    if "silent" in modes:
        return hold("silent")
    if settings.is_post_paused(c):
        return hold("post_paused")
    if (CFG["dry_run_comments"] or "dry_run" in modes) and not force_publish_dryrun:
        return hold("dry_run_active")
    try:
        login = ghclient.my_login(timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return hold("identity_unavailable")
    if not login:
        return hold("identity_unavailable")
    summary = health._object(row["result_json"])
    summary["posting_login"] = login
    c.execute("""UPDATE pr_diagnostics SET confirmed_remote_head=?, result_json=?
                 WHERE id=? AND status='posting' AND post_nonce=?""",
              (cur_head, json.dumps(summary, ensure_ascii=False), diag_id, nonce))
    try:
        posted = ghclient.pr_comment(row["repo"], row["pr_number"], final_body, timeout=30)
        url = _comment_url(row, posted)
        if not url:
            raise ValueError("unconfirmed post URL")
    except Exception:
        _set_post_result(c, row, "post_unknown", error="post_unknown")
        return _error("post_unknown")
    _set_post_result(c, row, "posted", head=cur_head, url=url)
    return {"ok": True, "id": diag_id, "status": "posted", "posted_comment_url": url}


def reconcile_diagnostic(c, diag_id: int) -> dict:
    if _get(c, diag_id) is None:
        return _error("diagnostic_not_found", 404)
    lock = _post_lock(diag_id)
    if lock is None:
        return _error("diagnostic_post_busy")
    with lock:
        row = _get(c, diag_id)
        if row is None:
            return _error("diagnostic_not_found", 404)
        prior = row["status"]
        if prior not in ("posting", "post_unknown") or not row["post_nonce"]:
            return _error("diagnostic_not_reconcilable", status_now=prior)
        try:
            login = ghclient.my_login(timeout=15)
            expected_login = health._object(row["result_json"]).get("posting_login")
            if not login or (expected_login and login.casefold() != expected_login.casefold()):
                return _error("identity_unavailable")
            lookup_started_at = db.now()
            comments = ghclient.list_review_comments_strict(row["repo"], row["pr_number"], timeout=15)
        except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
            return _error("reconcile_unavailable")
        expected = _marker(row, row["post_nonce"])
        for comment in comments:
            body = (comment.get("body") or "").strip()
            if not body or body.splitlines()[-1].strip() != expected:
                continue
            author = comment.get("login") or ""
            if not author:
                return _error("identity_unavailable")
            if ghclient.is_diagnostic_comment(body, author, login):
                url = _comment_url(row, comment.get("html_url"), comment.get("id"))
                _set_post_result(c, row, "posted", prior=prior, head=row["confirmed_remote_head"], url=url)
                return {"ok": True, "id": diag_id, "status": "posted", "posted_comment_url": url}
        if prior == "post_unknown" and lookup_started_at - row["updated_at"] < _RECONCILE_WAIT_SECONDS:
            return _error("reconcile_wait", status_now=prior)
        _set_post_result(c, row, "ready", prior=prior)
        return {"ok": True, "id": diag_id, "status": "ready"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", type=int, required=True)
    run_diagnostic_job(parser.parse_args().id)
