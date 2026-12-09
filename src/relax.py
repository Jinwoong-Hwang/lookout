"""Public GitHub comment-based review relax request/response protocol (v2, Phase 1 MVP).

Design contract:
- Only PR issue comments (`issues/{pr}/comments`) are accepted (never review bodies or hidden HTML comments).
- Sender identity is verified via immutable GitHub `user.id` (PR author or assignee), rejecting bots and non-author `my_login` (`T19`). PR author == `my_login` is allowed on their own PR.
- Local decisions are atomic (`immediate_tx`) and decoupled from GitHub reply publishing (`dry_run`/`silent`/`ui_post_pause`).
- Permanent PR relax history is derived from `pr_relax_requests`; active PR mode (`converge_only`/`paused`) lives on `pr_review_state`.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import subprocess
from typing import Any

from . import approver, comment_digest, commenter, config, db, ghclient, keys, notify, prdiff, profiles, review_store, settings, worktree

CFG = config.CFG

PROTOCOL_VERSION = "1"
VALID_SCOPES = frozenset({"finding", "pr"})
VALID_ACTIONS_BY_SCOPE = {
    "finding": frozenset({"dismiss"}),
    "pr": frozenset({"converge_only", "pause_pr"}),
}
VALID_REASONS = frozenset({
    "oscillation",
    "out_of_scope_base",
    "unverified_assumption",
    "duplicate_answered",
    "nit_over_blocking",
})
REASON_LABELS = {
    "oscillation": "수정 후 회귀·진동",
    "out_of_scope_base": "기존 동작·PR 범위 밖",
    "unverified_assumption": "미검증 런타임 추정",
    "duplicate_answered": "기답변 지적 재제기",
    "nit_over_blocking": "사소·과잉 차단",
}
ACTION_LABELS = {
    "dismiss": "의견 철회",
    "converge_only": "수렴 모드(신규 탐색 중단)",
    "pause_pr": "PR 자동 리뷰 일시 중단",
    "defer": "추후 반영",
    "none": "유지(거절)",
}
VALID_FINDING_STATUSES = frozenset({
    "posted", "confirmed", "unresolved", "dismiss_pending", "defer_pending",
})
MAX_PENDING_PER_PR = 5
NOTIFY_COOLDOWN_SEC = 600
PERIODIC_SCAN_SEC = 1200
MIN_EVIDENCE_CHARS = 15

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_PATH_OR_RULE_RE = re.compile(r"^[A-Za-z0-9._/-]{1,240}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,40}$")
_HEAD_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_KV_RE = re.compile(r"^([a-z_]+)=([^\s]+)$")
_MENTION_RE = re.compile(r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_BOILERPLATE_RE = re.compile(
    r"(?:🤝|\*\*리뷰 완화 요청\*\*|리뷰 완화 요청|- \*\*근거\*\*:?|- \*\*요청\*\*:?|\*\*근거\*\*:?|\*\*요청\*\*:?|<근거 작성>)",
    re.U,
)


class FindingDecisionStale(Exception):
    """Raised inside an immediate_tx when card/finding CAS checks fail."""


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _normalize_path(path: str) -> str:
    p = (path or "").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def _valid_safe_path(value: str) -> bool:
    if not value or not _PATH_OR_RULE_RE.fullmatch(value):
        return False
    if value.startswith("/") or ".." in value.split("/"):
        return False
    return True


def _strip_boilerplate_header_lines(text: str) -> str:
    """Drop empty shell header lines like `🤝 **리뷰 완화 요청** @user ·` left after token removal."""
    lines = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if "🤝" in s or "리뷰 완화 요청" in s:
            rem = _MENTION_RE.sub("", s)
            rem = re.sub(r"(?:🤝|\*\*리뷰 완화 요청\*\*|리뷰 완화 요청)", "", rem)
            rem = re.sub(r"[`*_·•\-:|\[\]()]+", "", rem)
            if not rem.strip():
                continue
        lines.append(s)
    return "\n".join(lines).strip()


def _extract_evidence_text(cleaned_body: str, token_span: tuple[int, int]) -> tuple[str, str]:
    """Return (display_evidence, substantive_text_for_length_check)."""
    start, end = token_span
    without_token = (cleaned_body[:start] + " " + cleaned_body[end:]).strip()
    # Clean inline backticks left directly around removed token
    without_token = re.sub(r"`\s*`", "", without_token).strip()
    display = _strip_boilerplate_header_lines(without_token)[:1200]
    substantive = _MENTION_RE.sub("", without_token)
    substantive = _BOILERPLATE_RE.sub("", substantive)
    substantive = re.sub(r"[`*_·•\-:|\[\]()]+", " ", substantive)
    substantive = re.sub(r"\s+", "", substantive)
    return display, substantive


def parse_relax_token(body: str) -> dict | None:
    """Parse a single `[lookout:relax ...]` token from a comment body (M3).

    Returns:
      - None if the comment is not a relax request (or not v=1, or is bot/diagnostic/reply)
      - dict with `valid: True/False`, parsed fields, `invalid_reason`, `evidence_text`
    """
    raw = body or ""
    if not raw.strip():
        return None
    if ghclient.is_bot_body(raw) or ghclient.is_diagnostic_comment(raw) or ghclient.is_relax_reply_comment(raw):
        return None
    cleaned = ghclient.strip_ignored_markdown(raw)
    matches = list(ghclient.RELAX_TOKEN_RE.finditer(cleaned))
    if not matches:
        return None
    if len(matches) > 1:
        return {
            "valid": False,
            "invalid_reason": "invalid_multi",
            "fields": {},
            "evidence_text": "",
        }
    match = matches[0]
    parts = match.group(1).strip().split()
    fields: dict[str, str] = {}
    for part in parts:
        km = _KV_RE.fullmatch(part)
        if not km:
            return {
                "valid": False,
                "invalid_reason": "invalid_syntax",
                "fields": fields,
                "evidence_text": "",
            }
        k, v = km.group(1), km.group(2)
        if k in fields:
            return {
                "valid": False,
                "invalid_reason": "invalid_duplicate_key",
                "fields": fields,
                "evidence_text": "",
            }
        fields[k] = v

    if fields.get("v") != PROTOCOL_VERSION:
        # M3: ignore tokens whose protocol version is not v=1
        return None

    scope = fields.get("scope", "")
    action = fields.get("action", "")
    reason = fields.get("reason", "")
    to = fields.get("to", "")
    target_file = _normalize_path(fields.get("file", ""))
    rule = fields.get("rule", "")
    custom_id = fields.get("id", "")
    head = fields.get("head", "")

    display_ev, substantive_ev = _extract_evidence_text(cleaned, match.span())

    def _invalid(why: str) -> dict:
        return {
            "valid": False,
            "invalid_reason": why,
            "fields": fields,
            "scope": scope or "pr",
            "action": action or "converge_only",
            "reason": reason or "oscillation",
            "to": to,
            "file": target_file,
            "rule": rule,
            "custom_id": custom_id,
            "head": head,
            "evidence_text": display_ev,
        }

    if scope not in VALID_SCOPES:
        return _invalid("invalid_scope")
    if action not in VALID_ACTIONS_BY_SCOPE[scope]:
        return _invalid("invalid_action")
    if reason not in VALID_REASONS:
        return _invalid("invalid_reason")
    if to != "*" and not _LOGIN_RE.fullmatch(to):
        return _invalid("invalid_target")
    if scope == "finding" and to == "*":
        return _invalid("invalid_target_wildcard")
    if custom_id and not _ID_RE.fullmatch(custom_id):
        return _invalid("invalid_id")
    if head and not _HEAD_RE.fullmatch(head):
        return _invalid("invalid_head")
    if scope == "finding":
        if not rule or not _valid_safe_path(rule):
            return _invalid("invalid_rule")
        if target_file and not _valid_safe_path(target_file):
            return _invalid("invalid_file")
    elif target_file or rule:
        # pr scope should not carry malformed file/rule
        if target_file and not _valid_safe_path(target_file):
            return _invalid("invalid_file")
        if rule and not _valid_safe_path(rule):
            return _invalid("invalid_rule")

    if len(substantive_ev) < MIN_EVIDENCE_CHARS:
        return _invalid("invalid_no_evidence")

    return {
        "valid": True,
        "invalid_reason": "",
        "fields": fields,
        "scope": scope,
        "action": action,
        "reason": reason,
        "to": to,
        "file": target_file,
        "rule": rule,
        "custom_id": custom_id,
        "head": head,
        "evidence_text": display_ev,
    }


def _resolve_sender_role(
    comment: dict,
    *,
    pr_author_id: str,
    pr_author_login: str,
    pr_assignees: list[dict],
    my_login: str,
) -> tuple[str, str, str]:
    """Authenticate comment sender against PR author/assignees using immutable user_id (M1/M2).

    Returns (role, user_id, user_login) where role is:
      - 'author' | 'assignee' when authorized (PR author == my_login is allowed for self-PR re-review testing)
      - 'self_rejected' when sender == my_login on someone else's PR (even if assignee — T19/M1)
      - '' when unauthorized (3rd party or Bot — ignored without DB row, T1)
    """
    user_type = str(comment.get("user_type") or "").strip()
    if user_type.casefold() == "bot":
        return "", "", ""
    login = str(comment.get("user") or comment.get("login") or "").strip()
    uid = str(comment.get("user_id") or "").strip()

    is_pr_author = False
    if uid and pr_author_id:
        is_pr_author = uid == str(pr_author_id)
    elif login and pr_author_login and login.casefold() == pr_author_login.casefold():
        is_pr_author = True
    if is_pr_author:
        return "author", uid, login

    if my_login and login and login.casefold() == my_login.casefold():
        return "self_rejected", uid, login

    for item in pr_assignees or []:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "").strip()
        alogin = str(item.get("login") or "").strip()
        if uid and aid:
            if uid == aid:
                return "assignee", uid, login
        elif login and alogin and login.casefold() == alogin.casefold():
            return "assignee", uid, login
    return "", uid, login


def parse_relax_comments(
    comments: list[dict],
    *,
    pr_author_id: str = "",
    pr_author_login: str = "",
    pr_assignees: list[dict] | None = None,
    my_login: str = "",
) -> list[dict]:
    """Filter and parse PR issue comments into authenticated relax candidates (M1/M2/M3).

    Unauthorized (3rd-party/bot), non-author `self_rejected`, and other-reviewer (`to != my_login`) comments are excluded.
    """
    out: list[dict] = []
    assignees = list(pr_assignees or [])
    for cm in comments or []:
        if not isinstance(cm, dict):
            continue
        body = str(cm.get("body") or "")
        parsed = parse_relax_token(body)
        if parsed is None:
            continue
        role, uid, login = _resolve_sender_role(
            cm,
            pr_author_id=str(pr_author_id or ""),
            pr_author_login=str(pr_author_login or ""),
            pr_assignees=assignees,
            my_login=str(my_login or ""),
        )
        if role not in ("author", "assignee"):
            continue
        to = parsed.get("to") or ""
        if my_login and to and to != "*" and to.casefold() != my_login.casefold():
            continue
        cid = str(cm.get("id") or "").strip()
        if not cid:
            continue
        out.append({
            "source_comment_id": cid,
            "source_comment_url": str(cm.get("html_url") or ""),
            "body_sha256": _sha256(body),
            "comment_updated_at": str(cm.get("updated_at") or cm.get("created_at") or ""),
            "requester_id": uid,
            "requester_login": login,
            "requester_role": role,
            "assignees_snapshot": assignees,
            **parsed,
        })
    return out


def _finding_rule(fp: str) -> str:
    return (fp or "").rsplit(":", 1)[-1]


def _match_finding(c, repo: str, pr: int, *, rule: str, target_file: str = "") -> tuple[int | None, str]:
    """Match an open finding owned by this reviewer (M4, T20)."""
    rows = c.execute(
        """SELECT id, fp, file, status, comment_id FROM findings
           WHERE repo=? AND pr_number=?
             AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
             AND COALESCE(comment_id, '') != 'exists'
           ORDER BY id DESC""",
        (repo, pr),
    ).fetchall()
    norm_file = _normalize_path(target_file)
    matched = []
    for r in rows:
        if _finding_rule(r["fp"]) != rule:
            continue
        if norm_file and _normalize_path(r["file"] or "") != norm_file:
            continue
        matched.append(r)
    if len(matched) == 1:
        return int(matched[0]["id"]), "matched"
    if len(matched) > 1:
        return None, "ambiguous_target"
    return None, "unmatched_target"


def _can_notify_pr(c, repo: str, pr: int) -> bool:
    """Enforce per-PR notification cooldown (M14)."""
    key = f"relax:{repo}#{pr}"
    row = c.execute(
        "SELECT ts FROM events WHERE key=? AND type='relax_notified' ORDER BY ts DESC LIMIT 1",
        (key,),
    ).fetchone()
    if row and (db.now() - float(row["ts"])) < NOTIFY_COOLDOWN_SEC:
        return False
    return True


def _ensure_pr_state_row(c, repo: str, pr: int):
    ts = db.now()
    c.execute(
        """INSERT INTO pr_review_state(repo, pr_number, updated_at)
           VALUES(?, ?, ?)
           ON CONFLICT(repo, pr_number) DO NOTHING""",
        (repo, pr, ts),
    )


def sync_pr_relax_requests(
    c,
    repo: str,
    pr: int,
    *,
    pr_info: dict | None = None,
    author_identity: dict | None = None,
    comments: list[dict] | None = None,
    my_login: str | None = None,
    notify_enabled: bool = True,
) -> dict:
    """Idempotently ingest, update, supersede, or withdraw PR relax requests from GitHub issue comments."""
    scan_started_at = db.now()  # F06: 이 스캔의 관측 시작 — 늦게 도착한 옛 목록이 새 소스를 지우지 않게 한다
    if my_login is None:
        try:
            my_login = ghclient.my_login() or ""
        except Exception:  # noqa: BLE001
            my_login = ""
    # SF-1: fail-closed when reviewer identity cannot be resolved (never bypass self/target checks)
    if not str(my_login).strip():
        return {
            "ok": False,
            "reason": "identity_unavailable",
            "created_ids": [],
            "superseded_ids": [],
            "withdrawn_ids": [],
            "post_edited_ids": [],
        }
    if author_identity is None:
        author_obj = pr_info.get("author") if isinstance(pr_info, dict) else None
        if (
            isinstance(author_obj, dict)
            and author_obj.get("id")
            and isinstance(pr_info, dict)
            and "assignees" in pr_info
        ):
            raw_assignees = pr_info.get("assignees") or []
            assignees = []
            for a in raw_assignees:
                if isinstance(a, dict) and a.get("login"):
                    assignees.append({"login": a["login"], "id": str(a.get("id") or "")})
                elif isinstance(a, str) and a:
                    assignees.append({"login": a, "id": ""})
            author_identity = {
                "login": author_obj.get("login") or "",
                "id": str(author_obj.get("id") or ""),
                "assignees": assignees,
            }
        else:
            author_identity = ghclient.pr_author_identity(repo, pr)
    if comments is None:
        comments = ghclient.issue_comments(repo, pr)

    pr_author_id = str(author_identity.get("id") or "")
    pr_author_login = str(author_identity.get("login") or "")
    pr_assignees = list(author_identity.get("assignees") or [])
    assignees_json = json.dumps(pr_assignees, ensure_ascii=False)

    candidates = parse_relax_comments(
        comments,
        pr_author_id=pr_author_id,
        pr_author_login=pr_author_login,
        pr_assignees=pr_assignees,
        my_login=my_login,
    )
    # Record explicit self-rejected events for observability (M1/T19)
    for cm in comments or []:
        if not isinstance(cm, dict):
            continue
        if parse_relax_token(str(cm.get("body") or "")) is None:
            continue
        role, _uid, login = _resolve_sender_role(
            cm,
            pr_author_id=pr_author_id,
            pr_author_login=pr_author_login,
            pr_assignees=pr_assignees,
            my_login=my_login,
        )
        if role == "self_rejected":
            db.log_event(c, "relax_self_rejected", f"relax:{repo}#{pr}", {
                "comment_id": str(cm.get("id") or ""), "login": login,
            })

    active_cand_cids = {cand["source_comment_id"] for cand in candidates}
    ts = db.now()
    created_ids: list[int] = []
    superseded_ids: list[int] = []
    withdrawn_ids: list[int] = []
    post_edited_ids: list[int] = []

    transferred_ids: list[int] = []
    with db.immediate_tx(c):
        # 0. F12: 추정 소스였던 원문이 토큰 요청으로 바뀌면 소유권 이전과 추정 자식 철회를 상한 계산 전에 정산한다.
        from . import relax_infer
        body_by_cid = {str(cm.get("id") or ""): str(cm.get("body") or "")
                       for cm in comments or [] if isinstance(cm, dict)}
        for cand in candidates:
            transferred_ids += relax_infer.transfer_to_token(
                c, repo, pr, cand["source_comment_id"], body_by_cid.get(str(cand["source_comment_id"]), ""))
        # 1. Pre-decision deletion, token removal, retargeting, or lost authorization -> withdrawn (M13/SF-3/T24)
        pend_rows = c.execute(
            """SELECT id, source_comment_id FROM pr_relax_requests
               WHERE repo=? AND pr_number=? AND status='pending_manual' AND requester_role != 'self'
                 AND COALESCE(origin, 'token') = 'token'""",
            (repo, pr),
        ).fetchall()
        for prow in pend_rows:
            if prow["source_comment_id"] not in active_cand_cids:
                c.execute(
                    "UPDATE pr_relax_requests SET status='withdrawn', updated_at=? WHERE id=? AND status='pending_manual'",
                    (ts, prow["id"]),
                )
                withdrawn_ids.append(int(prow["id"]))

        # 2. Upsert/supersede candidates
        for cand in candidates:
            cid = cand["source_comment_id"]
            latest = c.execute(
                """SELECT * FROM pr_relax_requests
                   WHERE repo=? AND pr_number=? AND source_comment_id=?
                   ORDER BY revision DESC LIMIT 1""",
                (repo, pr, cid),
            ).fetchone()

            if latest is not None:
                if latest["body_sha256"] == cand["body_sha256"]:
                    continue
                if latest["status"] in ("accepted", "declined"):
                    # M13 + N-5: post-decision edit logs audit flag and advances stored sha so subsequent syncs stay quiet
                    c.execute(
                        """UPDATE pr_relax_requests
                           SET edited_after_decision=1, body_sha256=?, comment_updated_at=?, updated_at=?
                           WHERE id=?""",
                        (cand["body_sha256"], cand["comment_updated_at"], ts, latest["id"]),
                    )
                    post_edited_ids.append(int(latest["id"]))
                    continue
                # Pre-decision edit (pending_manual / invalid / withdrawn) -> supersede & insert rev+1
                c.execute(
                    "UPDATE pr_relax_requests SET status='superseded', updated_at=? WHERE id=?",
                    (ts, latest["id"]),
                )
                superseded_ids.append(int(latest["id"]))
                revision = int(latest["revision"]) + 1
                attempt_no = int(latest["attempt_no"])
            else:
                revision = 1
                attempt_no = None

            custom_id = cand.get("custom_id") or ""
            req_id_str = custom_id or f"c{cid}"
            valid = bool(cand.get("valid"))
            invalid_reason = cand.get("invalid_reason") or ""

            # T27: duplicate custom id across distinct comments in the same PR
            if valid and custom_id:
                dup = c.execute(
                    """SELECT id FROM pr_relax_requests
                       WHERE repo=? AND pr_number=? AND request_id=? AND source_comment_id != ?
                         AND status NOT IN ('superseded', 'observed_other')
                       LIMIT 1""",
                    (repo, pr, custom_id, cid),
                ).fetchone()
                if dup is not None:
                    valid = False
                    invalid_reason = "invalid_duplicate_id"

            # M14: per-PR pending cap
            if valid:
                pending_n = c.execute(
                    "SELECT COUNT(*) n FROM pr_relax_requests WHERE repo=? AND pr_number=? AND status='pending_manual'",
                    (repo, pr),
                ).fetchone()["n"]
                if int(pending_n) >= MAX_PENDING_PER_PR:
                    valid = False
                    invalid_reason = "invalid_rate"

            scope = cand.get("scope") or "pr"
            target_file = cand.get("file") or ""
            rule = cand.get("rule") or ""
            finding_id = None
            target_status = None
            if valid and scope == "finding":
                finding_id, target_status = _match_finding(c, repo, pr, rule=rule, target_file=target_file)

            if attempt_no is None:
                prior_cnt = c.execute(
                    """SELECT COUNT(DISTINCT source_comment_id) n FROM pr_relax_requests
                       WHERE repo=? AND pr_number=? AND scope=?
                         AND COALESCE(target_file,'')=? AND COALESCE(rule,'')=?
                         AND status NOT IN ('invalid', 'superseded', 'observed_other')
                         AND source_comment_id != ?""",
                    (repo, pr, scope, target_file, rule, cid),
                ).fetchone()["n"]
                attempt_no = int(prior_cnt) + 1

            status = "pending_manual" if valid else "invalid"
            cur = c.execute(
                """INSERT INTO pr_relax_requests(
                     repo, pr_number, request_id, source_comment_id, revision,
                     source_comment_url, body_sha256, comment_updated_at,
                     requester_id, requester_login, requester_role, assignees_snapshot,
                     target_login, scope, requested_action, target_file, rule,
                     finding_id, target_status, reason_code, evidence_text,
                     request_head_sha, attempt_no, status, invalid_reason,
                     reply_status, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    repo, pr, req_id_str, cid, revision,
                    cand.get("source_comment_url") or "",
                    cand["body_sha256"],
                    cand.get("comment_updated_at") or "",
                    cand.get("requester_id") or "",
                    cand.get("requester_login") or "",
                    cand.get("requester_role") or "author",
                    assignees_json,
                    my_login or (cand.get("to") or "*"),
                    scope,
                    cand.get("action") or "converge_only",
                    target_file or None,
                    rule or None,
                    finding_id,
                    target_status,
                    cand.get("reason") or "oscillation",
                    cand.get("evidence_text") or "",
                    cand.get("head") or None,
                    attempt_no,
                    status,
                    invalid_reason or None,
                    "none",
                    ts, ts,
                ),
            )
            if status == "pending_manual":
                created_ids.append(int(cur.lastrowid))

        _ensure_pr_state_row(c, repo, pr)
        c.execute(
            "UPDATE pr_review_state SET relax_last_scan_at=?, updated_at=? WHERE repo=? AND pr_number=?",
            (ts, ts, repo, pr),
        )

    # 설계 v2 1a: 같은 issue 댓글 목록으로 멘션·링크 기반 추정 소스를 기록·예약만 한다(LLM 0회).
    inferred_res: dict[str, Any] = {}
    try:
        from . import relax_infer
        inferred_res = relax_infer.observe_issue_comments(
            c, repo, pr, comments=comments, author_identity=author_identity,
            my_login=my_login, fetch_complete=True, scan_started_at=scan_started_at,
        )
        if withdrawn_ids:
            relax_infer.promote_queued(c, repo, pr)
        if transferred_ids:
            relax_infer.settle_sources_for_requests(c, transferred_ids)
    except Exception as exc:  # noqa: BLE001 - inference bookkeeping must never break token sync
        db.log_event(c, "relax_infer_observe_error", f"relax:{repo}#{pr}", {"error": str(exc)[:200]})

    if created_ids and notify_enabled and _can_notify_pr(c, repo, pr):
        db.log_event(c, "relax_notified", f"relax:{repo}#{pr}", {"created_ids": created_ids})
        try:
            port = int(CFG.get("dashboard_port", 8788))
            notify.send(
                "Lookout · 완화 요청 도착",
                f"{repo} #{pr}에 완화 요청 {len(created_ids)}건이 도착했습니다.",
                subtitle="대시보드에서 근거를 확인하고 수락/거절하세요",
                group=f"lookout-relax-{repo}-{pr}",
                open_url=f"http://127.0.0.1:{port}",
            )
        except Exception:  # noqa: BLE001
            pass

    return {
        "ok": True,
        "created_ids": created_ids,
        "superseded_ids": superseded_ids,
        "withdrawn_ids": withdrawn_ids,
        "post_edited_ids": post_edited_ids,
        "inferred_queued_ids": list(inferred_res.get("queued_ids") or []),
    }


def _comment_cursor_from_info(info: dict | None) -> tuple[int | None, str, str]:
    """Extract (totalCount, last_databaseId, last_updatedAt) from GraphQL `pr_states` info."""
    if not isinstance(info, dict):
        return None, "", ""
    cm = info.get("comments")
    if not isinstance(cm, dict):
        return None, "", ""
    total = cm.get("totalCount")
    total_int = int(total) if isinstance(total, int) else None
    nodes = cm.get("nodes") if isinstance(cm.get("nodes"), list) else []
    last_id, last_upd = "", ""
    if nodes and isinstance(nodes[-1], dict):
        if nodes[-1].get("databaseId") is not None:
            last_id = str(nodes[-1]["databaseId"])
        last_upd = str(nodes[-1].get("updatedAt") or "")
    return total_int, last_id, last_upd


def maybe_sync_from_root(c, repo: str, pr: int, info: dict | None) -> bool:
    """M12: Lightweight detection hook called from `monitor.process_root`.

    Triggers `sync_pr_relax_requests` ONLY when:
      1. GraphQL comment cursor (`totalCount`, last `databaseId`, last `updatedAt`) changed, OR
      2. Periodic fallback (every 20m) for PRs with open blocking findings or pending relax requests.
    """
    st = db.get_pr_review_state(c, repo, pr) or {}
    total, last_id, last_upd = _comment_cursor_from_info(info)
    prev_total = st.get("relax_last_comment_total")
    prev_id = str(st.get("relax_last_comment_id") or "")
    prev_upd = str(st.get("relax_last_comment_updated_at") or "")
    last_scan = float(st.get("relax_last_scan_at") or 0.0)

    cursor_changed = (
        total is not None and (
            prev_total is None
            or int(prev_total) != total
            or (last_id and last_id != prev_id)
            or (last_upd and last_upd != prev_upd)
        )
    )
    need_periodic = False
    if not cursor_changed and (db.now() - last_scan) >= PERIODIC_SCAN_SEC:
        has_open_blk = db.open_blocking_findings_count(c, repo, pr) > 0
        # 설계 v2 M1: 비차단만 열린 PR 도 보완 스캔한다(멘션·링크 답글은 커서 밖 편집으로 올 수 있다).
        has_open_mine = c.execute(
            f"""SELECT 1 FROM findings WHERE repo=? AND pr_number=?
                AND status IN ('posted','confirmed','unresolved') AND {db.MY_POST_SQL} LIMIT 1""",
            (repo, pr),
        ).fetchone() is not None
        has_open_blk = has_open_blk or has_open_mine
        has_pending = int(c.execute(
            "SELECT COUNT(*) n FROM pr_relax_requests WHERE repo=? AND pr_number=? AND status='pending_manual'",
            (repo, pr),
        ).fetchone()["n"]) > 0
        need_periodic = has_open_blk or has_pending

    if not cursor_changed and not need_periodic:
        return False

    # Do not scan when totalCount is explicitly 0 and no pending requests exist to withdraw
    if total == 0:
        has_pending = int(c.execute(
            "SELECT COUNT(*) n FROM pr_relax_requests WHERE repo=? AND pr_number=? AND status='pending_manual'",
            (repo, pr),
        ).fetchone()["n"]) > 0
        if not has_pending:
            _ensure_pr_state_row(c, repo, pr)
            c.execute(
                """UPDATE pr_review_state
                   SET relax_last_comment_total=?, relax_last_comment_id=?,
                       relax_last_comment_updated_at=?, relax_last_scan_at=?, updated_at=?
                   WHERE repo=? AND pr_number=?""",
                (0, "", "", db.now(), db.now(), repo, pr),
            )
            return False

    try:
        res = sync_pr_relax_requests(c, repo, pr, pr_info=info)
        if isinstance(res, dict) and res.get("ok") is False:
            return False
    except Exception as exc:  # noqa: BLE001 - best-effort root monitor hook
        db.log_event(c, "relax_sync_error", f"relax:{repo}#{pr}", {"error": str(exc)[:200]})
        return False

    if total is not None:
        _ensure_pr_state_row(c, repo, pr)
        c.execute(
            """UPDATE pr_review_state
               SET relax_last_comment_total=?, relax_last_comment_id=?,
                   relax_last_comment_updated_at=?, updated_at=?
               WHERE repo=? AND pr_number=?""",
            (total, last_id, last_upd, db.now(), repo, pr),
        )
    return True


_ACTIVE_OR_NEWER_REVIEW = ("intake", "triage", "reviewing", "verifying", "commenting", "commented", "lgtm")


def resolve_commented_card(c, repo: str, pr: int, card_id: int | None = None):
    """Find the active `commented` review card for (repo, pr) unless a newer attempt exists (M10/N-1/T21)."""
    if card_id is not None:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    else:
        card = c.execute(
            """SELECT * FROM cards
               WHERE repo=? AND pr_number=? AND kind='review' AND status != 'archived'
               ORDER BY id DESC LIMIT 1""",
            (repo, pr),
        ).fetchone()
    if not card or card["kind"] != "review" or card["repo"] != repo or int(card["pr_number"]) != int(pr):
        return None, "card_not_found"
    if card["status"] != "commented":
        return None, "card_not_commented"
    newer = c.execute(
        f"""SELECT 1 FROM cards
            WHERE repo=? AND pr_number=? AND kind='review'
              AND id > ? AND status IN ({','.join('?' * len(_ACTIVE_OR_NEWER_REVIEW))}) LIMIT 1""",
        (repo, pr, card["id"], *_ACTIVE_OR_NEWER_REVIEW),
    ).fetchone()
    if newer:
        return None, "newer_attempt"
    return card, ""


def apply_finding_decision_in_tx(
    c,
    *,
    finding,
    card,
    action: str,
    evidence_label: str = "",
    decision_kind: str = "",
    decision_comment_id: str = "",
    follow_up_text: str = "",
    fallback_file_hash: str | None = None,
    enforce_board_membership: bool = True,
    transition: bool = True,
    terminal_card_ok: bool = False,
) -> dict:
    """M10: Atomic finding decision + blocker recompute + commented->terminal CAS inside an active `immediate_tx`.

    Shared by `dashboard.do_finding_action_detail`, `relax.apply_manual_decision` and `relax_infer.decide`.
    `transition=False` defers the terminal CAS so a batch can perform it once (설계 v2 M7);
    `terminal_card_ok=True` lets a same-head `lgtm`/`approve_blocked` card record non-blocking sibling decisions.
    """
    repo, pr = finding["repo"], int(finding["pr_number"])
    finding_id = int(finding["id"])
    cur_card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    if terminal_card_ok:
        if not cur_card or cur_card["status"] != card["status"] or cur_card["head_sha"] != card["head_sha"]:
            raise FindingDecisionStale("card_changed")
    else:
        if not cur_card or cur_card["status"] != "commented" or cur_card["head_sha"] != card["head_sha"]:
            raise FindingDecisionStale("card_changed")
        cur_card2, why2 = resolve_commented_card(c, repo, pr, cur_card["id"])
        if cur_card2 is None:
            raise FindingDecisionStale(why2)
    if enforce_board_membership and int(finding["card_id"]) != int(cur_card["id"]):
        shown = {int(r["id"]) for r in db.open_foreign_blocking_findings(c, repo, pr)}
        shown |= {int(r["id"]) for r in db.pending_blocking_decision_findings(c, repo, pr)}
        if profiles.policy_from_card(cur_card).get("profile_type") == "doc":
            shown |= {int(r["id"]) for r in db.open_my_blocking_findings(c, repo, pr)}
            shown |= {int(r["id"]) for r in db.pending_decision_findings(c, repo, pr)}
        if finding_id not in shown:
            raise FindingDecisionStale("not_on_board")

    observed_status = finding["status"]
    observed_cid = finding["comment_id"] or ""
    observed_updated = finding["updated_at"]
    foreign = observed_cid == "exists"
    accepted = (
        "deferred"
        if (action == "accept_author_decision" and observed_status == "defer_pending")
        or action in ("operator_defer", "relax_defer")
        else "dismissed"
    )
    ts = db.now()
    if action in ("operator_dismiss", "relax_dismiss", "operator_defer", "relax_defer"):
        dec_file_hash = None
        att_row = c.execute(
            "SELECT file_diff_hashes FROM review_attempts WHERE attempt_id=?",
            (cur_card["key"],),
        ).fetchone()
        if att_row and att_row["file_diff_hashes"]:
            try:
                dec_file_hash = json.loads(att_row["file_diff_hashes"]).get(finding["file"])
            except ValueError:
                dec_file_hash = None
        if not dec_file_hash:
            pr_st = db.get_pr_review_state(c, repo, pr) or {}
            dec_file_hash = (pr_st.get("last_file_diff_hashes") or {}).get(finding["file"]) or fallback_file_hash
        if evidence_label:
            evidence = evidence_label
        else:
            evidence = approver.LOCAL_ACCEPT_EVIDENCE if foreign else "operator override"
        dk = decision_kind or (
            "deferred" if action in ("operator_defer", "relax_defer")
            else ("relax" if action == "relax_dismiss" else "")
        )
        fu_val = (follow_up_text or None) if action in ("operator_defer", "relax_defer") else None
        upd = c.execute(
            """UPDATE findings SET status=?,decision_head=?,decision_comment_id=?,
                 decision_evidence=?,decision_follow_up=?,
                 decision_file_hash=COALESCE(?, decision_file_hash),
                 decision_kind=COALESCE(NULLIF(?, ''), decision_kind),
                 updated_at=? WHERE id=? AND status=?
                 AND COALESCE(comment_id,'')=? AND updated_at=?""",
            (
                accepted, cur_card["head_sha"], decision_comment_id,
                evidence, fu_val, dec_file_hash, dk, ts,
                finding_id, observed_status, observed_cid, observed_updated,
            ),
        )
    else:
        upd = c.execute(
            "UPDATE findings SET status=?, updated_at=? WHERE id=? AND status=? "
            "AND COALESCE(comment_id,'')=? AND updated_at=?",
            (accepted, ts, finding_id, observed_status, observed_cid, observed_updated),
        )
    if upd.rowcount != 1:
        raise FindingDecisionStale("finding_changed")

    db.log_event(c, "operator_author_decision", cur_card["key"], {
        "finding_id": finding_id,
        "status": accepted,
        "comment_id": decision_comment_id or finding["decision_comment_id"],
        "manual_override": action == "operator_dismiss",
        "relax_dismiss": action in ("relax_dismiss", "relax_defer"),
        "foreign_local_accept": bool(foreign and action == "operator_dismiss"),
        "source_card_id": finding["card_id"],
    })
    if terminal_card_ok or not transition:
        return {
            "transitioned": False,
            "remaining_blockers": [] if terminal_card_ok else list(db.lgtm_blockers(c, cur_card)),
            "card_id": int(cur_card["id"]),
            "head_sha": cur_card["head_sha"] or "",
        }
    return finalize_card_transition_in_tx(
        c, cur_card, via="relax" if action in ("relax_dismiss", "relax_defer") else "operator",
        finding_id=finding_id,
    )


def finalize_card_transition_in_tx(c, card, *, via: str = "operator", finding_id: int | None = None) -> dict:
    """Recompute canonical blockers once and perform the single `commented -> terminal` CAS (M10/설계 v2 M7)."""
    cur_card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    repo, pr = cur_card["repo"], int(cur_card["pr_number"])
    ts = db.now()
    cur_pol = profiles.policy_from_card(cur_card)
    is_doc_card = (
        profiles.pipeline_of(cur_card, cur_pol) != "hybrid"
        and cur_pol.get("profile_type") == "doc"
    )
    remaining_blockers = list(db.lgtm_blockers(c, cur_card))
    if is_doc_card and db.pending_decision_findings(c, repo, pr):
        if "pending_author_decision" not in remaining_blockers:
            remaining_blockers.append("pending_author_decision")
    kick = False
    if not remaining_blockers:
        terminal = cur_pol["no_finding_terminal"]
        cas = c.execute(
            "UPDATE cards SET status=?, updated_at=? WHERE id=? AND status='commented'",
            (terminal, ts, cur_card["id"]),
        )
        kick = cas.rowcount == 1
        if kick:
            db.log_event(c, "operator_decision_lgtm", cur_card["key"], {
                "finding_id": finding_id, "terminal": terminal,
                "via": via,
            })
    return {
        "transitioned": kick,
        "remaining_blockers": remaining_blockers,
        "card_id": int(cur_card["id"]),
        "head_sha": cur_card["head_sha"] or "",
    }


def _relax_post_marker(nonce: str) -> str:
    return f"<!-- hermes:relax-post={nonce} -->"


def _build_reply_body(
    req: dict,
    *,
    status: str,
    mode: str,
    applied_action: str,
    note: str,
    head_sha: str,
    nonce: str,
) -> str:
    if status == "accepted":
        title = "💬 **리뷰 의견 반영**"
    else:
        title = "💬 **리뷰 의견 회신**"
    ref = req["request_id"] or f"c{req['source_comment_id']}"
    token_parts = [
        f"v={PROTOCOL_VERSION}",
        f"ref={ref}",
        f"status={status}",
        f"mode={mode}",
        f"applied={applied_action or 'none'}",
    ]
    if req.get("rule"):
        token_parts.append(f"rule={req['rule']}")
    if head_sha:
        token_parts.append(f"head={head_sha[:10]}")
    mention = f" ← `@{req['requester_login']}`" if req.get("requester_login") and mode != "self" else ""
    reply_action_labels = {
        "dismiss": "지적 철회",
        "defer": "후속 과제로 이관",
        "converge_only": "기존 지적 중심 확인으로 전환",
        "pause_pr": "자동 리뷰 일시 중지",
    }
    action_ko = reply_action_labels.get(
        applied_action or "none",
        ACTION_LABELS.get(applied_action or "none", applied_action or "none"),
    )
    detail = (note or "").strip()
    if status == "accepted":
        summary = f"{action_ko}" + (f" — {detail}" if detail else "")
    else:
        summary = f"기존 지적 유지 — {detail}"
    lines = [
        f"{title}{mention} · `[lookout:relax-reply {' '.join(token_parts)}]`",
        f"- **결과**: {summary}",
        _relax_post_marker(nonce),
    ]
    return "\n".join(lines)


def _comment_url(repo: str, pr: int, raw: str | None, cid=None) -> str:
    text = (raw or "").strip()
    if text.startswith("https://github.com/"):
        return text
    if cid is not None and str(cid).isdigit():
        return f"https://github.com/{repo}/pull/{pr}#issuecomment-{cid}"
    return ""


def _effective_comment_modes(c, repo: str, pr: int) -> set[str]:
    modes = {profiles.policy_for_repo(repo).get("comment_policy", "global")}
    card = c.execute(
        """SELECT * FROM cards
           WHERE repo=? AND pr_number=? AND kind IN ('review', 'approve') AND status != 'archived'
           ORDER BY id DESC LIMIT 1""",
        (repo, pr),
    ).fetchone()
    if card is None:
        card = c.execute(
            "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
            (repo, pr),
        ).fetchone()
    if card is not None:
        try:
            meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        except ValueError:
            meta = {}
        card_mode = profiles.policy_from_card(card).get("comment_policy", "global")
        src = meta.get("source") if isinstance(meta, dict) else ""
        is_rereview_dryrun = (
            card_mode == "dry_run"
            and (
                src == "manual-rereview"
                or (
                    src == "review-stopped"
                    and (
                        ":rereview:" in str(card["key"] or "")
                        or bool(isinstance(meta, dict) and meta.get("rereview_source_card_id"))
                        or card["status"] == "archived"
                    )
                )
            )
        )
        # 수동 재리뷰(manual-rereview) 및 취소·아카이브된 재리뷰 파생 카드(review-stopped)가
        # 리뷰 코멘트 초안 확인용으로 건 dry_run 은 완화 응답 댓글 자동 게시까지 막지 않는다
        # (silent·레포/전역 dry_run·일반 카드의 dry_run 은 그대로 유지).
        if not is_rereview_dryrun:
            modes.add(card_mode)
    return modes


def publish_relax_reply(c, req_id: int, *, force_publish_dryrun: bool = False) -> dict:
    """Publish or hold a saved relax reply comment (Q4, T10, T28, T29).

    Policy boundaries:
      - `silent` ALWAYS blocks (even if force_publish_dryrun=True).
      - `ui_post_pause` ALWAYS blocks (even if force_publish_dryrun=True — M5/Q4/T29).
      - `dry_run_comments` / `comment_policy='dry_run'` holds as `dryrun` draft unless `force_publish_dryrun=True`.
    """
    row = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (int(req_id),)).fetchone()
    if not row:
        return {"ok": False, "reason": "not_found"}
    if row["status"] not in ("accepted", "declined"):
        return {"ok": False, "reason": "not_decided"}
    if row["reply_status"] == "posted":
        return {"ok": True, "reply_status": "posted", "reply_comment_url": row["reply_comment_url"] or ""}
    if row["reply_status"] == "posting":
        return {"ok": False, "reason": "already_posting"}
    # SF-5: post_unknown MUST go through reconcile_relax_reply before any retry to prevent duplicate posts
    if row["reply_status"] == "post_unknown":
        return {"ok": False, "reason": "post_unknown_reconcile_required", "reply_status": "post_unknown"}
    body = (row["reply_body"] or "").strip()
    if not body:
        return {"ok": False, "reason": "empty_reply"}

    repo, pr = row["repo"], int(row["pr_number"])
    modes = _effective_comment_modes(c, repo, pr)
    ts = db.now()
    if "silent" in modes:
        c.execute(
            "UPDATE pr_relax_requests SET reply_status='silent_skipped', updated_at=? WHERE id=? AND reply_status IN ('none', 'dryrun')",
            (ts, row["id"]),
        )
        return {"ok": False, "reason": "silent", "reply_status": "silent_skipped"}

    # M5/Q4/T29: emergency post pause strictly blocks even forced dryrun publish
    if settings.is_post_paused(c):
        c.execute(
            "UPDATE pr_relax_requests SET reply_status='dryrun', updated_at=? WHERE id=? AND reply_status IN ('none', 'dryrun')",
            (ts, row["id"]),
        )
        return {"ok": False, "reason": "post_paused", "reply_status": "dryrun"}

    is_dry = bool(CFG.get("dry_run_comments")) or ("dry_run" in modes)
    if is_dry and not force_publish_dryrun:
        c.execute(
            "UPDATE pr_relax_requests SET reply_status='dryrun', updated_at=? WHERE id=? AND reply_status IN ('none', 'dryrun')",
            (ts, row["id"]),
        )
        return {"ok": False, "reason": "dry_run_active", "reply_status": "dryrun"}

    with db.immediate_tx(c):
        cas = c.execute(
            """UPDATE pr_relax_requests SET reply_status='posting', updated_at=?
               WHERE id=? AND reply_status IN ('none', 'dryrun')""",
            (ts, row["id"]),
        )
        if cas.rowcount != 1:
            return {"ok": False, "reason": "reply_state_changed"}

    try:
        posted = ghclient.pr_comment(repo, pr, body, timeout=30)
        url = _comment_url(repo, pr, posted)
        if not url:
            raise ValueError("unconfirmed reply comment URL")
    except Exception as exc:  # noqa: BLE001
        c.execute(
            "UPDATE pr_relax_requests SET reply_status='post_unknown', updated_at=? WHERE id=?",
            (db.now(), row["id"]),
        )
        db.log_event(c, "relax_reply_post_unknown", f"relax:{repo}#{pr}", {
            "req_id": int(row["id"]), "error": str(exc)[:200],
        })
        return {"ok": False, "reason": "post_unknown", "reply_status": "post_unknown"}

    c.execute(
        "UPDATE pr_relax_requests SET reply_status='posted', reply_comment_url=?, updated_at=? WHERE id=?",
        (url, db.now(), row["id"]),
    )
    db.log_event(c, "relax_reply_posted", f"relax:{repo}#{pr}", {
        "req_id": int(row["id"]), "url": url,
    })
    return {"ok": True, "reply_status": "posted", "reply_comment_url": url}


def reconcile_relax_reply(c, req_id: int) -> dict:
    """Reconcile a `post_unknown`/`posting` reply using exact trailing nonce line + `my_login` (Q4)."""
    row = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (int(req_id),)).fetchone()
    if not row:
        return {"ok": False, "reason": "not_found"}
    if row["reply_status"] not in ("posting", "post_unknown") or not row["reply_nonce"]:
        return {"ok": False, "reason": "not_reconcilable", "reply_status": row["reply_status"]}
    repo, pr = row["repo"], int(row["pr_number"])
    try:
        login = ghclient.my_login(timeout=15) or ""
        comments = ghclient.list_review_comments_strict(repo, pr, timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return {"ok": False, "reason": "reconcile_unavailable"}
    if not login:
        return {"ok": False, "reason": "identity_unavailable"}
    expected = _relax_post_marker(row["reply_nonce"])
    for cm in comments:
        body = (cm.get("body") or "").strip()
        if not body or body.splitlines()[-1].strip() != expected:
            continue
        author = str(cm.get("login") or "")
        if not author or author.casefold() != login.casefold():
            continue
        url = _comment_url(repo, pr, cm.get("html_url"), cm.get("id"))
        c.execute(
            "UPDATE pr_relax_requests SET reply_status='posted', reply_comment_url=?, updated_at=? WHERE id=?",
            (url or "posted", db.now(), row["id"]),
        )
        return {"ok": True, "reply_status": "posted", "reply_comment_url": url}
    c.execute(
        "UPDATE pr_relax_requests SET reply_status='dryrun', updated_at=? WHERE id=?",
        (db.now(), row["id"]),
    )
    return {"ok": True, "reply_status": "dryrun", "reconciled": False}


def _fallback_pr_file_hashes(c, card) -> dict[str, str]:
    """MF-1 fallback: compute per-file diff hashes outside immediate_tx for pre-upgrade legacy/doc PRs."""
    if card is None:
        return {}
    try:
        raw = prdiff.fetch(c, card)
        return prdiff.file_diff_hashes(raw or "")
    except Exception:  # noqa: BLE001
        return {}


def _kill_active_pr_reviews(c, repo: str, pr: int):
    """SF-4: Safely halt active review cards without racing dying workers or leaving orphan findings."""
    rows = c.execute(
        """SELECT * FROM cards
           WHERE repo=? AND pr_number=? AND kind='review'
             AND status IN ('intake', 'reviewing', 'verifying', 'commenting')""",
        (repo, pr),
    ).fetchall()
    ts = db.now()
    for r in rows:
        cur = c.execute("SELECT * FROM cards WHERE id=?", (r["id"],)).fetchone()
        if not cur or cur["status"] in ("archived", "done", "triage"):
            continue
        if cur["status"] == "intake":
            cas = c.execute(
                "UPDATE cards SET status='triage', updated_at=? WHERE id=? AND status='intake'",
                (ts, cur["id"]),
            )
            if cas.rowcount == 1:
                db.log_event(c, "review_paused_by_relax", cur["key"], {"prev_status": "intake"})
                continue
            cur = c.execute("SELECT * FROM cards WHERE id=?", (r["id"],)).fetchone()
            if not cur or cur["status"] not in ("reviewing", "verifying", "commenting"):
                continue
        # Active reviewing/verifying/commenting: close out via canonical ownership cleanup (archives card so
        # dying worker cannot overwrite it), kill LLM process, and replace with a clean triage card.
        pr_info_stub = {"state": "OPEN", "headRefOid": cur["head_sha"] or ""}
        closed = commenter.close_out_review_card(c, cur, pr_info_stub, decision="paused_by_relax")
        if not closed:
            db.log_event(c, "relax_pause_close_out_skipped", cur["key"], {"prev_status": cur["status"]})
            continue
        if cur["head_sha"]:
            try:
                worktree.kill_review_process(repo, pr, head_sha=cur["head_sha"])
            except Exception:  # noqa: BLE001
                pass
        try:
            payload_obj = json.loads(cur["payload"] or "{}") if cur["payload"] else {}
            if not isinstance(payload_obj, dict):
                payload_obj = {}
        except ValueError:
            payload_obj = {}
        payload_obj["source"] = "relax-pause"
        new_key = keys.rereview_key(repo, pr, cur["head_sha"] or "", int(cur["id"]))
        new_id = db.upsert_card(
            c, new_key, "review", repo, pr, status="triage",
            head_sha=cur["head_sha"], base_sha=cur["base_sha"], payload=payload_obj,
        )
        if cur["engine"]:
            db.set_engine(c, new_id, cur["engine"])
        db.log_event(c, "review_paused_by_relax", new_key, {
            "prev_card_id": int(cur["id"]), "prev_status": cur["status"],
        })


def apply_manual_decision(
    c,
    req_id: int,
    *,
    decision: str,
    applied_action: str | None = None,
    finding_id: int | None = None,
    note: str = "",
    auto_publish: bool = True,
    follow_up_ref: str = "",
    follow_up_due: str = "",
) -> dict:
    """Apply an operator's manual accept/decline decision on a pending relax request (M10/M14/Q4).

    `decision`: `'accept'` | `'decline'`
    For `'decline'`, `note` must be non-empty (M14 public reason requirement).
    Inferred rows (설계 v2) accept only their registered target/action; finding-scope rows go through
    `relax_infer.decide` (defer, CAS, bundled reply).
    """
    if decision not in ("accept", "decline"):
        return {"ok": False, "reason": "bad_decision"}
    row = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (int(req_id),)).fetchone()
    if not row:
        return {"ok": False, "reason": "not_found"}
    if row["status"] != "pending_manual":
        return {"ok": False, "reason": "not_pending", "status": row["status"]}
    inferred = (row["origin"] or "token") == "inferred"
    if inferred:
        from . import relax_infer
        if finding_id is not None and row["finding_id"] is not None and int(finding_id) != int(row["finding_id"]):
            return {"ok": False, "reason": "finding_mismatch"}
        if decision == "accept" and applied_action not in (None, "", row["requested_action"]):
            return {"ok": False, "reason": "action_mismatch"}
        if row["scope"] == "finding":
            res = relax_infer.decide(c, [{
                "request_id": int(row["id"]), "decision": decision, "applied_action": applied_action,
                "note": note, "follow_up_ref": follow_up_ref, "follow_up_due": follow_up_due,
            }], auto_publish=auto_publish)
            if not res.get("ok"):
                return res
            r0 = res["results"][0]
            return {
                "ok": True, "id": int(row["id"]), "status": r0["status"], "applied_action": r0["applied_action"],
                "transitioned": bool(res.get("transitioned")),
                "remaining_blockers": list(res.get("remaining_blockers") or []),
                "reply_status": res.get("reply_status") or "", "reply_comment_url": res.get("reply_comment_url") or "",
                "pending_siblings": res.get("pending_siblings"),
            }
        if decision == "accept":
            src = c.execute(
                "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
                (row["repo"], row["pr_number"], row["origin_kind"], row["origin_comment_id"]),
            ).fetchone()
            if (not src or src["status"] != "active" or int(src["revision"]) != int(row["source_revision"] or 0)
                    or (src["body_sha256"] or "") != (row["body_sha256"] or "")):
                return {"ok": False, "reason": "source_changed", "stale": True}
            # F05: 원문 댓글 생존·본문 해시·불변 작성자 ID·현재 권한·head 를 원격에서 다시 확인한다.
            try:
                ver = relax_infer.verify_remote_source(src)
            except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
                return {"ok": False, "reason": "pr_view_failed"}
            if not ver["ok"]:
                if ver["reason"] == "pr_not_open":
                    return {"ok": False, "reason": "pr_not_open"}
                if ver["reason"] in ("comment_deleted", "comment_changed"):
                    return {"ok": False, "reason": "source_changed", "stale": True, "detail": ver["reason"]}
                if ver["reason"] in relax_infer.RECHECK_REASONS:
                    return {"ok": False, "reason": ver["reason"]}
                return {"ok": False, "reason": "requester_unauthorized", "detail": ver["reason"]}
            # M02: PR 모드도 finding 과 같은 정책 — draft 이면 적용하지 않는다.
            if ver["info"].get("isDraft"):
                return {"ok": False, "reason": "pr_not_open"}
            # M03: 요청 행이 기록한 수신 계정이 현재 로그인과 같아야 한다.
            if relax_infer._norm_login(row["target_login"]) != relax_infer._norm_login(ver["my_login"]):
                return {"ok": False, "reason": "recipient_changed"}
            if (row["request_head_sha"] or "") != ver["head"]:
                return {"ok": False, "reason": "stale_head", "stale_head": True}

    clean_note = (note or "").strip()
    if decision == "decline" and not clean_note:
        return {"ok": False, "reason": "decline_reason_required"}

    repo, pr = row["repo"], int(row["pr_number"])
    eff_action = applied_action or row["requested_action"]
    if decision == "decline":
        eff_action = "none"
    elif eff_action not in ("dismiss", "converge_only", "pause_pr"):
        return {"ok": False, "reason": "bad_action"}

    # Resolve target finding & remote PR state OUTSIDE immediate_tx (M10)
    target_finding = None
    target_card = None
    latest_card = None
    head_sha = ""
    fallback_hashes: dict[str, str] = {}
    if decision == "accept" and eff_action == "dismiss":
        eff_fid = finding_id if finding_id is not None else row["finding_id"]
        if eff_fid is None:
            return {"ok": False, "reason": "finding_required"}
        target_finding = c.execute("SELECT * FROM findings WHERE id=?", (int(eff_fid),)).fetchone()
        if (
            not target_finding
            or target_finding["repo"] != repo
            or int(target_finding["pr_number"]) != pr
            or target_finding["status"] not in VALID_FINDING_STATUSES
            or (target_finding["comment_id"] or "") == "exists"
        ):
            return {"ok": False, "reason": "finding_state"}
        # M4: Verify selected finding actually belongs to this relax request's rule/file candidate set
        if row["scope"] == "finding":
            req_rule = (row["rule"] or "").strip()
            req_file = _normalize_path(row["target_file"] or "")
            if req_rule and _finding_rule(target_finding["fp"] or "") != req_rule:
                return {"ok": False, "reason": "finding_mismatch"}
            if req_file and _normalize_path(target_finding["file"] or "") != req_file:
                return {"ok": False, "reason": "finding_mismatch"}
        target_card, why = resolve_commented_card(c, repo, pr)
        if target_card is None:
            return {"ok": False, "reason": why}
        try:
            info = ghclient.pr_view(repo, pr)
        except ghclient.GhError:
            return {"ok": False, "reason": "pr_view_failed"}
        if not isinstance(info, dict) or info.get("state") != "OPEN" or info.get("isDraft"):
            return {"ok": False, "reason": "pr_not_open"}
        if info.get("headRefOid") != target_card["head_sha"]:
            return {"ok": False, "reason": "head_moved", "stale_head": True}
        head_sha = target_card["head_sha"] or ""
        pr_st_pre = db.get_pr_review_state(c, repo, pr) or {}
        if not (pr_st_pre.get("last_file_diff_hashes") or {}).get(target_finding["file"]):
            fallback_hashes = _fallback_pr_file_hashes(c, target_card)
    else:
        latest_card = c.execute(
            "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
            (repo, pr),
        ).fetchone()
        head_sha = (latest_card["head_sha"] if latest_card else "") or (row["request_head_sha"] or "")
        if inferred and decision == "accept":
            # M02: 원격에서 검증한 요청 head 와 적용할 최신 리뷰 카드의 head 가 같아야 한다.
            if latest_card is None or (latest_card["head_sha"] or "") != (row["request_head_sha"] or ""):
                return {"ok": False, "reason": "head_moved", "stale_head": True}
            head_sha = row["request_head_sha"] or ""
        if decision == "accept" and eff_action == "converge_only":
            pr_st_pre = db.get_pr_review_state(c, repo, pr) or {}
            if not (pr_st_pre.get("reviewed_file_hashes") or pr_st_pre.get("last_file_diff_hashes")):
                fallback_hashes = _fallback_pr_file_hashes(c, latest_card)

    nonce = secrets.token_hex(8)
    new_status = "accepted" if decision == "accept" else "declined"
    reply_body = _build_reply_body(
        dict(row),
        status=new_status,
        mode="manual",
        applied_action=eff_action,
        note=clean_note,
        head_sha=head_sha,
        nonce=nonce,
    )

    transitioned = False
    remaining_blockers: list[str] = []
    ts = db.now()
    try:
        with db.immediate_tx(c):
            cas = c.execute(
                """UPDATE pr_relax_requests
                   SET status=?, decision_mode='manual', applied_action=?,
                       finding_id=COALESCE(?, finding_id),
                       decision_reason=?, reply_body=?, reply_nonce=?,
                       reply_status='none', updated_at=?
                   WHERE id=? AND status='pending_manual'""",
                (
                    new_status, eff_action,
                    (int(target_finding["id"]) if target_finding is not None else None),
                    clean_note, reply_body, nonce, ts, row["id"],
                ),
            )
            if cas.rowcount != 1:
                raise FindingDecisionStale("request_already_decided")
            if inferred and decision == "accept":
                # F05: 쓰기 트랜잭션 안에서 소스 revision·해시를 다시 대조한다(수락 중 편집·삭제 경합).
                src_now = c.execute(
                    "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
                    (row["repo"], row["pr_number"], row["origin_kind"], row["origin_comment_id"]),
                ).fetchone()
                if (not src_now or src_now["status"] != "active"
                        or int(src_now["revision"]) != int(row["source_revision"] or 0)
                        or (src_now["body_sha256"] or "") != (row["body_sha256"] or "")):
                    raise FindingDecisionStale("source_changed")
                if row["scope"] == "pr":
                    # M02: 트랜잭션 안에서 적용할 카드·head 를 다시 대조한다.
                    card_now = c.execute(
                        "SELECT id, head_sha FROM cards WHERE repo=? AND pr_number=? AND kind='review' "
                        "ORDER BY id DESC LIMIT 1",
                        (repo, pr),
                    ).fetchone()
                    if (card_now is None or latest_card is None or int(card_now["id"]) != int(latest_card["id"])
                            or (card_now["head_sha"] or "") != head_sha):
                        raise FindingDecisionStale("card_changed")

            if decision == "accept":
                if eff_action == "dismiss":
                    ev_label = f"relax_request:{row['source_comment_url'] or row['request_id']}"
                    fres = apply_finding_decision_in_tx(
                        c,
                        finding=target_finding,
                        card=target_card,
                        action="relax_dismiss",
                        evidence_label=ev_label,
                        decision_kind="relax",
                        decision_comment_id=str(row["source_comment_id"]),
                        fallback_file_hash=fallback_hashes.get(target_finding["file"]),
                        enforce_board_membership=False,
                    )
                    transitioned = bool(fres["transitioned"])
                    remaining_blockers = list(fres["remaining_blockers"])
                elif eff_action == "converge_only":
                    _ensure_pr_state_row(c, repo, pr)
                    pr_st = db.get_pr_review_state(c, repo, pr) or {}
                    snap = pr_st.get("reviewed_file_hashes") or pr_st.get("last_file_diff_hashes") or fallback_hashes or {}
                    c.execute(
                        """UPDATE pr_review_state
                           SET relax_mode='converge_only', relax_mode_head=?,
                               relax_mode_request_id=?, relax_converge_files=?,
                               relax_converge_escaped_head=NULL, relax_converge_skipped_count=0,
                               updated_at=?
                           WHERE repo=? AND pr_number=?""",
                        (head_sha, int(row["id"]), json.dumps(snap, sort_keys=True, ensure_ascii=False), ts, repo, pr),
                    )
                elif eff_action == "pause_pr":
                    _ensure_pr_state_row(c, repo, pr)
                    c.execute(
                        """UPDATE pr_review_state
                           SET relax_mode='paused', relax_mode_head=?,
                               relax_mode_request_id=?, updated_at=?
                           WHERE repo=? AND pr_number=?""",
                        (head_sha, int(row["id"]), ts, repo, pr),
                    )
            db.log_event(c, f"relax_{new_status}", f"relax:{repo}#{pr}", {
                "req_id": int(row["id"]),
                "applied_action": eff_action,
                "finding_id": int(target_finding["id"]) if target_finding is not None else None,
                "mode": "manual",
            })
    except FindingDecisionStale as stale:
        return {"ok": False, "reason": str(stale)}

    if decision == "accept" and eff_action == "pause_pr":
        _kill_active_pr_reviews(c, repo, pr)

    try:
        from . import relax_infer
        relax_infer.promote_queued(c, repo, pr)
    except Exception as exc:  # noqa: BLE001 - promotion is best-effort bookkeeping
        db.log_event(c, "relax_infer_promote_error", f"relax:{repo}#{pr}", {"error": str(exc)[:200]})

    if decision == "accept" and eff_action == "dismiss" and target_card is not None:
        try:
            meta = json.loads(target_card["payload"] or "{}") if target_card["payload"] else {}
        except ValueError:
            meta = {}
        if isinstance(meta, dict) and meta.get("review_pipeline") == "hybrid":
            review_store.project_state_md(c, repo, pr)

    reply_res: dict[str, Any] = {"ok": False, "reply_status": "dryrun"}
    if inferred:
        # S3: 추정 요청은 원문 댓글당 1회 묶음 회신으로만 게시한다.
        from . import relax_infer
        c.execute("UPDATE pr_relax_requests SET reply_status='bundled', updated_at=? WHERE id=?", (db.now(), row["id"]))
        src_row = c.execute(
            "SELECT id FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
            (repo, pr, row["origin_kind"], row["origin_comment_id"]),
        ).fetchone()
        if src_row is not None:
            reply_res = relax_infer.maybe_publish_source_reply(c, int(src_row["id"]), auto_publish=auto_publish)
    elif auto_publish:
        reply_res = publish_relax_reply(c, int(row["id"]), force_publish_dryrun=False)
    else:
        c.execute("UPDATE pr_relax_requests SET reply_status='dryrun', updated_at=? WHERE id=?", (db.now(), row["id"]))

    return {
        "ok": True,
        "id": int(row["id"]),
        "status": new_status,
        "applied_action": eff_action,
        "transitioned": transitioned,
        "remaining_blockers": remaining_blockers,
        "reply_status": reply_res.get("reply_status") or "dryrun",
        "reply_comment_url": reply_res.get("reply_comment_url") or "",
        "pending_siblings": reply_res.get("pending_siblings"),
    }


def apply_self_relax(
    c,
    card_id: int,
    *,
    action: str,
    note: str = "",
    auto_publish: bool = True,
) -> dict:
    """M1: Reviewer's own Self-Relax action from the Diagnostic modal (local decision + public notice)."""
    if action not in ("converge_only", "pause_pr"):
        return {"ok": False, "reason": "bad_action"}
    card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    if not card:
        return {"ok": False, "reason": "card_not_found"}
    repo, pr = card["repo"], int(card["pr_number"])
    head_sha = card["head_sha"] or ""
    try:
        login = ghclient.my_login() or "reviewer"
    except Exception:  # noqa: BLE001
        login = "reviewer"
    ts = db.now()
    src_cid = f"self:{int(ts * 1000)}"
    req_id_str = f"self-{secrets.token_hex(4)}"
    nonce = secrets.token_hex(8)
    clean_note = (note or "").strip() or "리뷰 흐름 진단 결과에 따라 리뷰어가 직접 완화를 적용했습니다."
    req_dict = {
        "request_id": req_id_str,
        "source_comment_id": src_cid,
        "requester_login": login,
        "rule": "",
    }
    reply_body = _build_reply_body(
        req_dict,
        status="accepted",
        mode="self",
        applied_action=action,
        note=clean_note,
        head_sha=head_sha,
        nonce=nonce,
    )
    fallback_hashes: dict[str, str] = {}
    if action == "converge_only":
        pr_st_pre = db.get_pr_review_state(c, repo, pr) or {}
        if not (pr_st_pre.get("reviewed_file_hashes") or pr_st_pre.get("last_file_diff_hashes")):
            fallback_hashes = _fallback_pr_file_hashes(c, card)
    with db.immediate_tx(c):
        cur = c.execute(
            """INSERT INTO pr_relax_requests(
                 repo, pr_number, request_id, source_comment_id, revision,
                 source_comment_url, body_sha256, comment_updated_at,
                 requester_id, requester_login, requester_role, assignees_snapshot,
                 target_login, scope, requested_action, reason_code, evidence_text,
                 request_head_sha, attempt_no, status, decision_mode, applied_action,
                 decision_reason, reply_body, reply_status, reply_nonce, created_at, updated_at
               ) VALUES(?,?,?,?,1,'','',?,'',?,'self','[]',?,'pr',?,'oscillation',?,?,1,'accepted','self',?,?,?,'none',?,?,?)""",
            (
                repo, pr, req_id_str, src_cid, "", login, login,
                action, clean_note, head_sha, action, clean_note, reply_body, nonce, ts, ts,
            ),
        )
        new_id = int(cur.lastrowid)
        _ensure_pr_state_row(c, repo, pr)
        if action == "converge_only":
            pr_st = db.get_pr_review_state(c, repo, pr) or {}
            snap = pr_st.get("reviewed_file_hashes") or pr_st.get("last_file_diff_hashes") or fallback_hashes or {}
            c.execute(
                """UPDATE pr_review_state
                   SET relax_mode='converge_only', relax_mode_head=?,
                       relax_mode_request_id=?, relax_converge_files=?,
                       relax_converge_escaped_head=NULL, relax_converge_skipped_count=0,
                       updated_at=?
                   WHERE repo=? AND pr_number=?""",
                (head_sha, new_id, json.dumps(snap, sort_keys=True, ensure_ascii=False), ts, repo, pr),
            )
        else:
            c.execute(
                """UPDATE pr_review_state
                   SET relax_mode='paused', relax_mode_head=?,
                       relax_mode_request_id=?, updated_at=?
                   WHERE repo=? AND pr_number=?""",
                (head_sha, new_id, ts, repo, pr),
            )
        db.log_event(c, "relax_self_applied", f"relax:{repo}#{pr}", {
            "req_id": new_id, "action": action, "head": head_sha,
        })

    if action == "pause_pr":
        _kill_active_pr_reviews(c, repo, pr)

    reply_res = (
        publish_relax_reply(c, new_id, force_publish_dryrun=False)
        if auto_publish else {"reply_status": "dryrun", "reply_comment_url": ""}
    )
    return {
        "ok": True,
        "id": new_id,
        "applied_action": action,
        "reply_status": reply_res.get("reply_status") or "dryrun",
        "reply_comment_url": reply_res.get("reply_comment_url") or "",
    }


def clear_relax_mode(c, repo: str, pr: int, *, resume_triage: bool = False) -> dict:
    """Clear active `converge_only`/`paused` mode while preserving permanent `pr_relax_requests` history."""
    ts = db.now()
    promoted_card_id = None
    with db.immediate_tx(c):
        _ensure_pr_state_row(c, repo, pr)
        c.execute(
            """UPDATE pr_review_state
               SET relax_mode=NULL, relax_mode_head=NULL, relax_mode_request_id=NULL,
                   relax_converge_files=NULL, relax_converge_escaped_head=NULL,
                   relax_converge_skipped_count=0, updated_at=?
               WHERE repo=? AND pr_number=?""",
            (ts, repo, pr),
        )
        if resume_triage:
            row = c.execute(
                """SELECT id, key FROM cards
                   WHERE repo=? AND pr_number=? AND kind='review' AND status='triage'
                   ORDER BY id DESC LIMIT 1""",
                (repo, pr),
            ).fetchone()
            if row:
                c.execute("UPDATE cards SET status='intake', updated_at=? WHERE id=? AND status='triage'", (ts, row["id"]))
                promoted_card_id = int(row["id"])
                db.log_event(c, "relax_mode_resumed_triage", row["key"], {"card_id": promoted_card_id})
        db.log_event(c, "relax_mode_cleared", f"relax:{repo}#{pr}", {"resume_triage": resume_triage})
    return {"ok": True, "promoted_card_id": promoted_card_id}


def build_author_request_template(
    c,
    card,
    *,
    scope: str = "pr",
    action: str = "converge_only",
    finding: dict | None = None,
    diag_url: str = "",
    my_login: str = "",
) -> str:
    """M1/Q1: Generate a clean copy-pasteable public request template for the PR author.

    Never emits `<!-- hermes:fp=... -->` markers or hidden HTML comments.
    """
    if not my_login:
        try:
            my_login = ghclient.my_login() or "reviewer"
        except Exception:  # noqa: BLE001
            my_login = "reviewer"
    head = (card["head_sha"] or "")[:10]
    req_id = f"rlx-{secrets.token_hex(4)}"
    parts = [
        f"v={PROTOCOL_VERSION}",
        f"id={req_id}",
        f"to={my_login}",
        f"scope={scope}",
        f"action={action}",
    ]
    if scope == "finding" and finding:
        f_file = _normalize_path(str(finding.get("file") or ""))
        f_rule = _finding_rule(str(finding.get("fp") or ""))
        if f_file:
            parts.append(f"file={f_file}")
        if f_rule:
            parts.append(f"rule={f_rule}")
    parts.append("reason=oscillation")
    if head:
        parts.append(f"head={head}")
    ev_hint = f"리뷰 흐름 진단({diag_url}) 기준 회귀/반복 지적 완화 요청" if diag_url else "<근거 작성>"
    return (
        f"🤝 **리뷰 완화 요청** `@{my_login}` · `[lookout:relax {' '.join(parts)}]`\n"
        f"- **근거**: {ev_hint}"
    )


def list_pr_relax_requests(c, repo: str, pr: int) -> list[dict]:
    rows = c.execute(
        """SELECT * FROM pr_relax_requests
           WHERE repo=? AND pr_number=? AND status NOT IN ('superseded', 'observed_other')
           ORDER BY id DESC""",
        (repo, pr),
    ).fetchall()
    out = []
    now_ts = db.now()
    for r in rows:
        d = dict(r)
        d["age_seconds"] = max(0, int(now_ts - float(d["created_at"])))
        d["evidence_text"] = _strip_boilerplate_header_lines(d.get("evidence_text") or "")[:1200]
        d["reason_label"] = REASON_LABELS.get(d["reason_code"], d["reason_code"])
        d["action_label"] = ACTION_LABELS.get(d["requested_action"], d["requested_action"])
        d["applied_label"] = ACTION_LABELS.get(d["applied_action"] or "none", d["applied_action"] or "none")
        d["origin"] = d.get("origin") or "token"
        if d["origin"] == "inferred":
            # N2: confidence 는 결함 신뢰도가 아니라 '요청 의도 분류' 값이다.
            d["intent_label"] = ACTION_LABELS.get(d["requested_action"], d["requested_action"])
            d["quote"] = (d.get("quote") or "")[:1200]
            src = c.execute(
                "SELECT id, revision, status FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
                (repo, pr, d.get("origin_kind") or "issue", d.get("origin_comment_id") or ""),
            ).fetchone()
            d["source_id"] = int(src["id"]) if src else None
            d["source_stale"] = bool(
                src is None or src["status"] != "active" or int(src["revision"]) != int(d.get("source_revision") or 0)
            )
            if d.get("finding_id"):
                fr = c.execute("SELECT title, file, line, blocking_level FROM findings WHERE id=?",
                               (d["finding_id"],)).fetchone()
                if fr:
                    d["finding_title"] = fr["title"] or ""
                    d["finding_line"] = fr["line"] or ""
                    d["finding_blocking_level"] = fr["blocking_level"] or "blocking"
        if d["scope"] == "finding" and d["target_status"] == "ambiguous_target" and d["status"] == "pending_manual":
            cand_rows = c.execute(
                """SELECT id, fp, file, line, title, status FROM findings
                   WHERE repo=? AND pr_number=?
                     AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
                     AND COALESCE(comment_id, '') != 'exists'
                   ORDER BY id DESC""",
                (repo, pr),
            ).fetchall()
            d["candidate_findings"] = [
                {"id": int(cr["id"]), "file": cr["file"] or "", "line": cr["line"] or "", "title": cr["title"] or ""}
                for cr in cand_rows
                if _finding_rule(cr["fp"]) == (d["rule"] or "")
            ]
        else:
            d["candidate_findings"] = []
        out.append(d)
    return out


def pr_relax_summary(c, repo: str, pr: int) -> dict:
    """Derive permanent chip + active mode + pending/unpublished counts for a PR (Q5/M11/M14)."""
    st = db.get_pr_review_state(c, repo, pr) or {}
    rows = c.execute(
        """SELECT r.id, r.status, r.scope, r.decision_mode, r.applied_action, r.finding_id, r.reply_status,
                  r.source_comment_url, r.request_id, r.created_at, r.edited_after_decision,
                  COALESCE(NULLIF(f.blocking_level, ''), 'blocking') AS finding_blocking_level
           FROM pr_relax_requests r
           LEFT JOIN findings f ON f.id = r.finding_id
           WHERE r.repo=? AND r.pr_number=? AND r.status != 'superseded'
           ORDER BY r.id DESC""",
        (repo, pr),
    ).fetchall()
    now_ts = db.now()

    def _is_non_blocking_req(row) -> bool:
        return row["scope"] == "finding" and (row["finding_blocking_level"] or "blocking") != "blocking"

    pending_rows = [r for r in rows if r["status"] == "pending_manual" and not _is_non_blocking_req(r)]
    accepted_rows = [r for r in rows if r["status"] == "accepted"]
    unpublished_rows = [
        r for r in rows
        if r["status"] in ("accepted", "declined") and r["reply_status"] in ("dryrun", "post_unknown")
    ]
    src_unpublished = int(c.execute(
        """SELECT COUNT(*) n FROM relax_sources WHERE repo=? AND pr_number=?
             AND reply_status IN ('dryrun','post_unknown')""",
        (repo, pr),
    ).fetchone()["n"])
    needs_class = int(c.execute(
        """SELECT COUNT(*) n FROM pr_relax_requests r
             LEFT JOIN findings f ON f.id = r.finding_id
             WHERE r.repo=? AND r.pr_number=? AND r.origin='inferred'
               AND r.status IN ('needs_classification','low_confidence')
               AND (r.scope != 'finding' OR COALESCE(NULLIF(f.blocking_level, ''), 'blocking') = 'blocking')""",
        (repo, pr),
    ).fetchone()["n"]) + int(c.execute(
        "SELECT COUNT(*) n FROM relax_sources WHERE repo=? AND pr_number=? AND infer_reason='contract_invalid'",
        (repo, pr),
    ).fetchone()["n"])
    manual_only = sum(1 for r in accepted_rows if (r["decision_mode"] or "manual") == "manual")
    self_accept = sum(1 for r in accepted_rows if r["decision_mode"] == "self")
    manual_accept = manual_only + self_accept
    auto_accept = sum(1 for r in accepted_rows if r["decision_mode"] == "auto")
    oldest_pending_sec = (
        max(0, int(now_ts - min(float(r["created_at"]) for r in pending_rows)))
        if pending_rows else 0
    )
    # Count findings that were reopened after relax (M9)
    reopened_after_relax = 0
    f_rows = c.execute(
        """SELECT body FROM findings
           WHERE repo=? AND pr_number=?
             AND status IN ('pending_verify', 'confirmed', 'posted', 'unresolved')""",
        (repo, pr),
    ).fetchall()
    for fr in f_rows:
        if db._has_reopened_after_relax(fr["body"]):
            reopened_after_relax += 1

    # Active relaxations for approval body (M11: exclude findings later reopened)
    active_dismiss_count = 0
    for r in accepted_rows:
        if r["applied_action"] == "dismiss" and r["finding_id"] is not None:
            fr = c.execute("SELECT status FROM findings WHERE id=?", (r["finding_id"],)).fetchone()
            if fr and fr["status"] == "dismissed":
                active_dismiss_count += 1

    chip_mode = ""
    if manual_accept and auto_accept:
        chip_mode = "mixed"
    elif auto_accept:
        chip_mode = "auto"
    elif self_accept and not manual_only:
        chip_mode = "self"
    elif manual_accept:
        chip_mode = "manual"

    return {
        "pending_count": len(pending_rows),
        "oldest_pending_sec": oldest_pending_sec,
        "manual_accept_count": manual_accept,
        "auto_accept_count": auto_accept,
        "total_accept_count": manual_accept + auto_accept,
        "active_dismiss_count": active_dismiss_count,
        "chip_mode": chip_mode,
        "unpublished_reply_count": len(unpublished_rows) + src_unpublished,
        "inferred_review_count": needs_class,
        "mode": st.get("relax_mode") or "",
        "mode_head": st.get("relax_mode_head") or "",
        "converge_escaped_head": st.get("relax_converge_escaped_head") or "",
        "converge_skipped_count": int(st.get("relax_converge_skipped_count") or 0),
        "reopened_after_relax_count": reopened_after_relax,
        "last_request_url": (accepted_rows[0]["source_comment_url"] or "") if accepted_rows else "",
        "roundtrip_count": int(st.get("roundtrip_count") or 0),
    }


def bulk_pr_relax_summaries(c, pr_keys: set[tuple[str, int]]) -> dict[tuple[str, int], dict]:
    return {pk: pr_relax_summary(c, pk[0], pk[1]) for pk in pr_keys}


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1: Per-Finding 4-Disposition Workflow
#   Separates `defect_status` (confirmed / refuted / unverified) from
#   merge-blocking `disposition` (keep_blocking / accept_defer / request_evidence / dismiss_false_positive).
#   NEVER reuses Lookout's dismissed-family `proof_requested` kind for `request_evidence`.
# ─────────────────────────────────────────────────────────────────────────────
VALID_DISPOSITIONS = frozenset({
    "keep_blocking",
    "request_evidence",
    "downgrade_non_blocking",
    "out_of_scope",
    "accept_defer",
    "dismiss_false_positive",
})
DISPOSITION_LABELS = {
    "keep_blocking": "차단 유지",
    "request_evidence": "추가 확인 요청",
    "downgrade_non_blocking": "비차단 전환",
    "out_of_scope": "PR 범위 벗어남",
    "accept_defer": "추후 반영 수락",
    "dismiss_false_positive": "오탐으로 닫기",
}
VALID_DEFECT_STATUSES = frozenset({"confirmed", "refuted", "unverified"})
DEFECT_STATUS_LABELS = {
    "confirmed": "결함 존재",
    "refuted": "문제 없음 확인",
    "unverified": "미확인",
}


def _serialize_disposition(row) -> dict:
    d = dict(row)
    d["id"] = int(d["id"])
    d["finding_id"] = int(d["finding_id"])
    d["pr_number"] = int(d["pr_number"])
    d["same_person_judgment"] = bool(d.get("same_person_judgment"))
    d["hard_floor_flag"] = bool(d.get("hard_floor_flag"))
    d["comment_url"] = str(d.get("comment_url") or "")
    d["disposition_label"] = DISPOSITION_LABELS.get(d.get("disposition") or "", d.get("disposition") or "")
    d["defect_status_label"] = DEFECT_STATUS_LABELS.get(d.get("defect_status") or "", d.get("defect_status") or "")
    return d


def latest_dispositions_by_finding_ids(c, finding_ids: list[int]) -> dict[int, dict]:
    """Return {finding_id: latest serialized disposition} for the given finding IDs."""
    ids = [int(x) for x in finding_ids if x is not None]
    if not ids:
        return {}
    out: dict[int, dict] = {}
    placeholders = ",".join("?" * len(ids))
    rows = c.execute(
        f"""SELECT * FROM pr_finding_dispositions
            WHERE finding_id IN ({placeholders})
            ORDER BY id DESC""",
        ids,
    ).fetchall()
    for r in rows:
        fid = int(r["finding_id"])
        if fid not in out:
            out[fid] = _serialize_disposition(r)
    # Backfill comment_url from events for legacy rows created before `comment_url` column existed
    missing = [d for d in out.values() if not d.get("comment_url")]
    if missing:
        event_keys = sorted({f"relax:{d['repo']}#{d['pr_number']}" for d in missing})
        by_disp_id = {d["id"]: d for d in missing}
        try:
            k_ph = ",".join("?" * len(event_keys))
            ev_rows = c.execute(
                f"""SELECT detail FROM events
                    WHERE type='finding_disposition_comment_posted' AND key IN ({k_ph})
                    ORDER BY id DESC""",
                event_keys,
            ).fetchall()
            for er in ev_rows:
                try:
                    det = json.loads(er["detail"] or "{}")
                except ValueError:
                    continue
                if not isinstance(det, dict):
                    continue
                did = det.get("disposition_id")
                url = str(det.get("comment_url") or "").strip()
                if did is not None and url:
                    target = by_disp_id.get(int(did))
                    if target is not None and not target["comment_url"]:
                        target["comment_url"] = url
        except sqlite3.OperationalError:
            pass
    return out


def validate_accept_defer(reason: str, follow_up_ref: str = "", follow_up_due: str = "") -> str:
    """`accept_defer` 공통 검증 — 사유가 있으면 허용하며 후속 참조·기한은 선택 사항이다. 오류 코드 또는 빈 문자열."""
    if not str(reason or "").strip():
        return "reason_required"
    return ""


def insert_finding_disposition_in_tx(
    c,
    *,
    finding_id: int,
    repo: str,
    pr: int,
    head_sha: str,
    disposition: str,
    defect_status: str,
    reason: str = "",
    follow_up_ref: str = "",
    follow_up_due: str = "",
    decision_question: str = "",
    verification_method: str = "",
    reopen_condition: str = "",
    decided_by: str = "",
    same_person: bool = False,
    hard_floor_flag: bool = False,
    ts: float | None = None,
) -> int:
    """Single INSERT path for `pr_finding_dispositions` (call inside an active transaction)."""
    ts = db.now() if ts is None else ts
    return int(c.execute(
        """INSERT INTO pr_finding_dispositions(
             finding_id, repo, pr_number, head_sha, disposition, defect_status,
             reason, follow_up_ref, follow_up_due, decision_question,
             verification_method, reopen_condition, decided_by_login,
             same_person_judgment, hard_floor_flag, created_at, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            int(finding_id), repo, int(pr), head_sha or "", disposition, defect_status,
            reason, follow_up_ref, follow_up_due, decision_question,
            verification_method, reopen_condition, decided_by,
            1 if same_person else 0, 1 if hard_floor_flag else 0,
            ts, ts,
        ),
    ).lastrowid)


def _build_disposition_comment_body(
    *,
    finding: Any,
    disposition: str,
    defect_status: str,
    reason: str,
    follow_up_ref: str,
    follow_up_due: str,
    decision_question: str,
    verification_method: str,
    author_login: str,
    head_sha: str,
    review_row: Any = None,
    nonce: str,
) -> tuple[str, bool]:
    """Build a polite Korean GitHub PR comment for a recorded finding disposition.

    Returns `(body, review_summary_included)`. Ends with `<!-- hermes:relax-post=... -->`
    so Lookout's own relax/closure scanners recognize it as a reviewer reply.
    """
    head_short = (head_sha or "")[:10]
    mention = f"@{author_login} " if author_login else ""
    head_bit = f"`{head_short}` 기준 " if head_short else ""
    lines = [f"🤖 {mention}{head_bit}리뷰 검토 결과 안내입니다.", ""]

    title = str(finding["title"] or "").strip() if finding is not None else ""
    fpath = str(finding["file"] or "").strip() if finding is not None else ""
    fline = str(finding["line"] or "").strip() if finding is not None else ""
    loc = f" (`{fpath}{':' + fline if fline else ''}`)" if fpath else ""
    if title or loc:
        lines.append(f"- **대상 항목**: {title or '(제목 없음)'}{loc}")
    disp_lbl = DISPOSITION_LABELS.get(disposition, disposition)
    def_lbl = DEFECT_STATUS_LABELS.get(defect_status, defect_status)
    lines.append(f"- **결정**: **{disp_lbl}** ({def_lbl})")
    if reason:
        lines.append(f"- **사유**: {reason}")
    if disposition == "accept_defer" and (follow_up_ref or follow_up_due):
        due_txt = f" (기한: {follow_up_due})" if follow_up_due else ""
        ref_txt = follow_up_ref or "미지정"
        lines.append(f"- **추후 반영**: {ref_txt}{due_txt}")
    if disposition == "request_evidence" and decision_question:
        lines.append(f"- **확인 요청 질문**: {decision_question}")
    if verification_method:
        lines.append(f"- **확인 방법**: {verification_method}")

    review_included = False
    if review_row is not None and review_row["result_json"]:
        try:
            res = json.loads(review_row["result_json"])
        except ValueError:
            res = None
        if isinstance(res, dict):
            repro_lbl = str(res.get("repro_status_label") or "").strip()
            rv_head = str(review_row["head_sha"] or "")
            stale_note = (
                f" · 이전 커밋 `{rv_head[:10]}` 기준"
                if rv_head and head_sha and rv_head != head_sha
                else ""
            )
            hdr_extra = f" ({repro_lbl}{stale_note})" if repro_lbl else (f" ({stale_note.lstrip(' ·')})" if stale_note else "")
            q_lines = [f"> **작성자 맥락 · 코드 흐름 검증 요약**{hdr_extra}"]
            if res.get("summary"):
                q_lines.append(f"> - **결론**: {str(res['summary']).strip()}")
            if res.get("author_context_analysis"):
                q_lines.append(f"> - **동작 원인 분석**: {str(res['author_context_analysis']).strip()}")
            if res.get("blocking_rationale"):
                q_lines.append(f"> - **판단 사유**: {str(res['blocking_rationale']).strip()}")
            eng = str(review_row["engine"] or "").strip()
            mod = str(review_row["model"] or "").strip()
            eff = str(review_row["effort"] or "").strip()
            model_str = f"{eng}/{mod}" if (eng and mod) else (mod or eng)
            if eff and model_str:
                model_str = f"{model_str} ({eff})"
            if model_str:
                q_lines.append(f"> <sub>검증 모델: {model_str} · 정적 코드 흐름 기준</sub>")
            if len(q_lines) > 1:
                lines.append("")
                lines.extend(q_lines)
                review_included = True

    lines.append("")
    lines.append(_relax_post_marker(nonce))
    return "\n".join(lines), review_included


def record_finding_disposition(
    c,
    *,
    finding_id: int,
    disposition: str,
    defect_status: str = "unverified",
    reason: str = "",
    follow_up_ref: str = "",
    follow_up_due: str = "",
    decision_question: str = "",
    verification_method: str = "",
    reopen_condition: str = "",
    hard_floor_flag: bool = False,
    my_login: str | None = None,
    post_comment: bool = False,
    include_review_summary: bool = False,
    force_publish_dryrun: bool = False,
) -> dict:
    """Record an explicit 4-disposition judgment on a single open finding.

    - `keep_blocking` & `request_evidence`: keep the finding OPEN/BLOCKING (0 unblock, 0 GitHub writes).
    - `accept_defer`: requires follow-up issue/link + due date + reason; marks finding `deferred` (NOT resolved).
    - `dismiss_false_positive`: requires refutation reason; marks finding `dismissed` (`disputed_guard`).
    """
    disp = str(disposition or "").strip().casefold()
    if disp not in VALID_DISPOSITIONS:
        return {"ok": False, "error": "invalid_disposition"}
    dst = str(defect_status or "unverified").strip().casefold()
    if dst not in VALID_DEFECT_STATUSES:
        return {"ok": False, "error": "invalid_defect_status"}

    user_reason = str(reason or "").strip()[:500]
    fu_ref = str(follow_up_ref or "").strip()[:240]
    fu_due = str(follow_up_due or "").strip()[:80]
    dec_q = str(decision_question or "").strip()[:240]
    ver_m = str(verification_method or "").strip()[:240]
    reopen_s = str(reopen_condition or "").strip()[:240]

    review_row = None
    review_fallback_reason = ""
    if include_review_summary:
        try:
            review_row = c.execute(
                """SELECT * FROM pr_finding_reviews
                   WHERE finding_id=? AND status='ready'
                   ORDER BY id DESC LIMIT 1""",
                (int(finding_id),),
            ).fetchone()
        except sqlite3.OperationalError:
            review_row = None
        if review_row is not None and review_row["result_json"]:
            try:
                rv_parsed = json.loads(review_row["result_json"])
            except ValueError:
                rv_parsed = None
            if isinstance(rv_parsed, dict):
                review_fallback_reason = str(
                    rv_parsed.get("summary")
                    or rv_parsed.get("blocking_rationale")
                    or rv_parsed.get("author_context_analysis")
                    or ""
                ).strip()[:500]
    reason_s = user_reason or review_fallback_reason

    if disp == "accept_defer":
        err = validate_accept_defer(reason_s, fu_ref, fu_due)
        if err:
            return {"ok": False, "error": err}
    elif disp == "request_evidence":
        if not dec_q:
            return {"ok": False, "error": "decision_question_required"}
    elif disp in ("keep_blocking", "dismiss_false_positive", "downgrade_non_blocking", "out_of_scope"):
        if not reason_s:
            return {"ok": False, "error": "reason_required"}

    f = c.execute("SELECT * FROM findings WHERE id=?", (int(finding_id),)).fetchone()
    if not f:
        return {"ok": False, "error": "finding_not_found"}
    if f["status"] not in VALID_FINDING_STATUSES:
        return {"ok": False, "error": "finding_not_open"}

    repo, pr = f["repo"], int(f["pr_number"])
    card = c.execute(
        "SELECT * FROM cards WHERE id=?", (int(f["card_id"]),)
    ).fetchone()
    if card is None:
        card = c.execute(
            "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
            (repo, pr),
        ).fetchone()
    card_author = ""
    head_sha = ""
    if card is not None:
        head_sha = card["head_sha"] or ""
        try:
            card_meta = json.loads(card["payload"] or "{}") if "payload" in card.keys() else {}
            if isinstance(card_meta, str):
                card_meta = json.loads(card_meta)
            card_author = str((card_meta or {}).get("author") or "")
        except ValueError:
            card_author = ""

    if my_login is None:
        try:
            my_login = ghclient.my_login() or ""
        except Exception:  # noqa: BLE001
            my_login = ""
    decided_by = str(my_login or "").strip()
    same_person = bool(decided_by and card_author and decided_by.casefold() == card_author.casefold())

    unblocks = disp in ("accept_defer", "dismiss_false_positive", "downgrade_non_blocking", "out_of_scope")
    target_card = None
    if unblocks:
        target_card, why = resolve_commented_card(c, repo, pr)
        if target_card is None:
            return {"ok": False, "error": why or "card_not_commented"}
        head_sha = target_card["head_sha"] or head_sha
        try:
            remote = ghclient.pr_view(repo, pr, timeout=15)
        except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
            return {"ok": False, "error": "remote_unavailable"}
        if not isinstance(remote, dict) or remote.get("state") != "OPEN":
            return {"ok": False, "error": "pr_not_open"}
        if target_card["head_sha"] and remote.get("headRefOid") and remote.get("headRefOid") != target_card["head_sha"]:
            return {"ok": False, "error": "head_changed"}

    ts = db.now()
    transitioned = False
    remaining_blockers: list[str] = []
    try:
        with db.immediate_tx(c):
            fresh_f = c.execute("SELECT * FROM findings WHERE id=?", (int(finding_id),)).fetchone()
            if not fresh_f or fresh_f["status"] not in VALID_FINDING_STATUSES:
                return {"ok": False, "error": "finding_changed"}
            if unblocks and target_card is not None:
                if disp == "downgrade_non_blocking":
                    cur_card = c.execute("SELECT * FROM cards WHERE id=?", (target_card["id"],)).fetchone()
                    if not cur_card or cur_card["status"] != "commented" or cur_card["head_sha"] != target_card["head_sha"]:
                        raise FindingDecisionStale("card_changed")
                    cur_card2, why2 = resolve_commented_card(c, repo, pr, cur_card["id"])
                    if cur_card2 is None:
                        raise FindingDecisionStale(why2)
                    try:
                        f_det = json.loads(fresh_f["body"]) if fresh_f["body"] else {}
                    except ValueError:
                        f_det = {}
                    if not isinstance(f_det, dict):
                        f_det = {}
                    if not f_det.get("demoted_from"):
                        f_det["demoted_from"] = "blocking"
                    f_det["demote_category"] = "operator_downgrade"
                    f_det["demote_reason"] = reason_s[:240]
                    next_status = "posted" if fresh_f["status"] in ("dismiss_pending", "defer_pending") else fresh_f["status"]
                    upd = c.execute(
                        """UPDATE findings
                           SET blocking_level='non_blocking', status=?, body=?, updated_at=?
                           WHERE id=? AND status=? AND COALESCE(comment_id,'')=? AND updated_at=?""",
                        (
                            next_status,
                            json.dumps(f_det, ensure_ascii=False),
                            ts,
                            int(finding_id),
                            fresh_f["status"],
                            fresh_f["comment_id"] or "",
                            fresh_f["updated_at"],
                        ),
                    )
                    if upd.rowcount != 1:
                        raise FindingDecisionStale("finding_changed")
                    db.log_event(c, "operator_author_decision", cur_card["key"], {
                        "finding_id": int(finding_id),
                        "status": "downgraded_non_blocking",
                        "source_card_id": fresh_f["card_id"],
                    })
                    res = finalize_card_transition_in_tx(
                        c, cur_card, via="operator", finding_id=int(finding_id),
                    )
                elif disp == "accept_defer":
                    fu_txt = (
                        f"{fu_ref} (기한: {fu_due})"
                        if (fu_ref and fu_due)
                        else (fu_ref or (f"기한: {fu_due}" if fu_due else ""))
                    )
                    res = apply_finding_decision_in_tx(
                        c,
                        finding=fresh_f,
                        card=target_card,
                        action="operator_defer",
                        evidence_label=f"추후 반영 수락: {reason_s}",
                        decision_kind="deferred",
                        follow_up_text=fu_txt,
                        enforce_board_membership=False,
                    )
                elif disp == "out_of_scope":
                    res = apply_finding_decision_in_tx(
                        c,
                        finding=fresh_f,
                        card=target_card,
                        action="operator_dismiss",
                        evidence_label=f"PR 범위 벗어남: {reason_s}",
                        decision_kind="accepted_exception",
                        enforce_board_membership=False,
                    )
                else:
                    res = apply_finding_decision_in_tx(
                        c,
                        finding=fresh_f,
                        card=target_card,
                        action="operator_dismiss",
                        evidence_label=f"오탐으로 닫기: {reason_s}",
                        decision_kind="disputed_guard",
                        enforce_board_membership=False,
                    )
                transitioned = bool(res.get("transitioned"))
                remaining_blockers = list(res.get("remaining_blockers") or [])
                head_sha = res.get("head_sha") or head_sha

            disp_id = insert_finding_disposition_in_tx(
                c, finding_id=int(finding_id), repo=repo, pr=pr, head_sha=head_sha, disposition=disp,
                defect_status=dst, reason=reason_s, follow_up_ref=fu_ref, follow_up_due=fu_due,
                decision_question=dec_q, verification_method=ver_m, reopen_condition=reopen_s,
                decided_by=decided_by, same_person=same_person, hard_floor_flag=hard_floor_flag, ts=ts,
            )
            db.log_event(c, "finding_disposition_recorded", f"relax:{repo}#{pr}", {
                "disposition_id": disp_id,
                "finding_id": int(finding_id),
                "disposition": disp,
                "defect_status": dst,
                "same_person_judgment": same_person,
                "hard_floor_flag": bool(hard_floor_flag),
                "unblocked": unblocks,
            })
    except FindingDecisionStale as exc:
        return {"ok": False, "error": str(exc) or "finding_changed"}

    comment_posted = False
    comment_url = ""
    comment_error = ""
    review_summary_included = False
    if post_comment:
        if settings.is_post_paused(c):
            comment_error = "post_paused"
        elif bool(CFG.get("dry_run_comments")) and not force_publish_dryrun:
            comment_error = "dry_run_active"
        else:
            nonce = secrets.token_hex(8)
            body, review_summary_included = _build_disposition_comment_body(
                finding=f,
                disposition=disp,
                defect_status=dst,
                reason=user_reason if review_row is not None else reason_s,
                follow_up_ref=fu_ref,
                follow_up_due=fu_due,
                decision_question=dec_q,
                verification_method=ver_m,
                author_login=card_author,
                head_sha=head_sha,
                review_row=review_row,
                nonce=nonce,
            )
            if comment_digest.has_secret(body):
                comment_error = "secret_detected"
                review_summary_included = False
            else:
                try:
                    posted = ghclient.pr_comment(repo, pr, body, timeout=30)
                    comment_url = _comment_url(repo, pr, posted)
                    if not comment_url:
                        raise ValueError("unconfirmed_comment_url")
                    comment_posted = True
                    try:
                        c.execute(
                            "UPDATE pr_finding_dispositions SET comment_url=?, updated_at=? WHERE id=?",
                            (comment_url, db.now(), disp_id),
                        )
                    except sqlite3.OperationalError:
                        pass
                    db.log_event(c, "finding_disposition_comment_posted", f"relax:{repo}#{pr}", {
                        "disposition_id": disp_id,
                        "finding_id": int(finding_id),
                        "comment_url": comment_url,
                        "review_summary_included": review_summary_included,
                    })
                except Exception as exc:  # noqa: BLE001
                    comment_error = "post_failed"
                    db.log_event(c, "finding_disposition_comment_failed", f"relax:{repo}#{pr}", {
                        "disposition_id": disp_id,
                        "finding_id": int(finding_id),
                        "error": str(exc)[:200],
                    })

    return {
        "ok": True,
        "disposition_id": disp_id,
        "finding_id": int(finding_id),
        "disposition": disp,
        "disposition_label": DISPOSITION_LABELS[disp],
        "defect_status": dst,
        "defect_status_label": DEFECT_STATUS_LABELS[dst],
        "same_person_judgment": same_person,
        "hard_floor_flag": bool(hard_floor_flag),
        "transitioned": transitioned,
        "remaining_blockers": remaining_blockers,
        "comment_posted": comment_posted,
        "comment_url": comment_url,
        "comment_error": comment_error,
        "review_summary_included": review_summary_included,
    }


FOREIGN_COMMENT_MODES = frozenset({
    "release_non_blocking",
    "release_needs_check",
    "release_override",
    "hold_question",
})
_FOREIGN_DOWNGRADE_REASONS = {
    "no_checks": "검증 체크가 없어 확인 필요로 조정됨",
    "unverified_evidence": "미확인 근거가 남아 확인 필요로 조정됨",
    "all_code_citations_invalid": "제출된 코드 출처가 현재 HEAD에서 검증되지 않아 확인 필요로 조정됨",
    "no_verified_code_citation": "서버 검증된 실제 코드 출처가 없어 확인 필요로 조정됨",
}
_FOREIGN_VERDICT_LABELS = {
    "needs_check": "추가 확인 필요",
    "keep_blocking": "차단 유지 권장",
    "downgrade_non_blocking": "비차단·해제 권장",
    "false_positive": "오탐·해제 권장",
}


def _foreign_release_marker(fp: str) -> str:
    tok = commenter._foreign_fp_token(fp)
    return f"<!-- hermes:foreign-release={tok} -->" if tok else ""


def _foreign_question_marker(fp: str) -> str:
    tok = commenter._foreign_fp_token(fp)
    return f"<!-- hermes:foreign-question={tok} -->" if tok else ""


def resolve_foreign_comment_mode(
    requested_mode: str = "auto",
    review_res: dict | None = None,
) -> str:
    """Resolve the comment tone/mode for a foreign blocker share comment.

    - Explicit valid modes (`release_non_blocking`, `release_needs_check`,
      `release_override`, `hold_question`) are respected as requested.
    - `auto` derives the mode from `review_res.blocking_verdict` so a `needs_check`
      or `keep_blocking` review is never mislabeled as a non-blocking opinion.
    """
    req = str(requested_mode or "auto").strip().lower()
    if req in FOREIGN_COMMENT_MODES:
        return req
    bv = str((review_res or {}).get("blocking_verdict") or "").strip().lower()
    if bv == "needs_check":
        return "release_needs_check"
    if bv == "keep_blocking":
        return "release_override"
    return "release_non_blocking"


def _parse_review_result_json(review_row: Any) -> dict | None:
    if review_row is None or not review_row["result_json"]:
        return None
    try:
        parsed = json.loads(review_row["result_json"])
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def build_foreign_release_comment_body(
    *,
    finding: Any,
    reason: str,
    author_login: str,
    head_sha: str,
    review_row: Any = None,
    nonce: str,
    comment_mode: str = "auto",
    decision_question: str = "",
    verification_method: str = "",
) -> tuple[str, bool]:
    """Build a polite Korean GitHub PR comment for a foreign blocker share/question.

    Supports verdict-aligned modes:
    - `release_non_blocking`: releases only our approval hold as a non-blocking opinion.
    - `release_needs_check`: releases our duplicate approval hold while deferring judgment
      (explicitly marked as needs-check / uncertain — never mislabeled as non-blocking).
    - `release_override`: releases our approval hold with explicit operator rationale even
      though automated re-review recommended keeping the block.
    - `hold_question`: keeps our approval hold and shares the verification question/method.

    Never `@mentions` the original reviewer (uses backticks) and explicitly defers final
    resolution to the original reviewer. Ends with `<!-- hermes:foreign-release=... -->`
    (or `<!-- hermes:foreign-question=... -->`) and `<!-- hermes:relax-post=... -->` so
    Lookout's own parsers ignore it.
    """
    head_short = (head_sha or "")[:10]
    author_clean = str(author_login or "").strip().lstrip("@")
    mention = f"@{author_clean} " if author_clean else ""
    head_bit = f"`{head_short}` 기준 " if head_short else ""

    try:
        detail = json.loads(finding["body"]) if (finding is not None and finding["body"]) else {}
    except (ValueError, TypeError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {}

    foreign_rev = str(detail.get("foreign_reviewer") or "").strip().lstrip("@").replace("`", "")
    foreign_url_raw = str(detail.get("foreign_comment_url") or "").strip()
    foreign_url = foreign_url_raw if re.match(r"^https://github\.com/\S+$", foreign_url_raw) else ""
    rev_ref = f"`{foreign_rev}` 의 " if foreign_rev else "타 리뷰어의 "
    link_ref = f"[지적]({foreign_url})" if foreign_url else "지적"

    res = _parse_review_result_json(review_row)
    mode = resolve_foreign_comment_mode(comment_mode, res)

    if mode == "hold_question":
        lead = (
            f"🤖 {mention}{head_bit}앞서 참조했던 {rev_ref}{link_ref}에 대해 코드 흐름을 재검토했으나, "
            "현재 제공된 코드 맥락만으로 차단 여부를 단정하기 어려워 "
            "**추가 확인을 요청합니다(판단 유보 · 제 쪽 승인 보류 유지)**."
        )
        note_line = (
            "- **참고**: 원 지적의 최종 수정·해소 판단은 원 리뷰어를 따르며, "
            "추가 확인 전까지 제 쪽 승인 보류를 유지합니다."
        )
    elif mode == "release_needs_check":
        lead = (
            f"🤖 {mention}{head_bit}앞서 참조했던 {rev_ref}{link_ref}에 대해 코드 흐름을 재검토했으나, "
            "현재 제공된 코드 맥락만으로 차단 여부를 단정하기 어려워 **추가 확인이 필요합니다(판단 유보)**. "
            "최종 확인·해소는 원 리뷰어 판단에 위임하고 **제 쪽 중복 승인 보류만 해제**합니다."
        )
        note_line = (
            "- **참고**: 판단을 단정하지 않고 위임하는 공유이며, "
            "원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다."
        )
    elif mode == "release_override":
        lead = (
            f"🤖 {mention}{head_bit}앞서 참조했던 {rev_ref}{link_ref}에 대해 자동 코드 흐름 재검토에서는 "
            "**차단 유지** 의견이 제시되었으나, 운영자 검토 결과 아래 사유로 **제 쪽 승인 보류만 해제**합니다."
        )
        note_line = "- **참고**: 원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다."
    else:
        lead = (
            f"🤖 {mention}{head_bit}앞서 참조했던 {rev_ref}{link_ref}에 대해 코드 흐름을 재검토한 결과, "
            "제 기준에서는 머지 차단 사유까지는 아니라고 판단해 **제 쪽 승인 보류를 해제(비차단 의견)** 합니다."
        )
        note_line = "- **참고**: 원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다."

    lines = [lead, ""]

    title = str(finding["title"] or "").strip() if finding is not None else ""
    fpath = str(finding["file"] or "").strip() if finding is not None else ""
    fline = str(finding["line"] or "").strip() if finding is not None else ""
    loc = f" (`{fpath}{':' + fline if fline else ''}`)" if fpath else ""
    if title or loc:
        lines.append(f"- **대상 항목**: {title or '(제목 없음)'}{loc}")

    q_clean = str(decision_question or "").strip()
    ver_clean = str(verification_method or "").strip()
    if mode in ("hold_question", "release_needs_check"):
        if not q_clean and res is not None:
            q_clean = str(res.get("decision_question") or "").strip()
        if not ver_clean and res is not None:
            ver_clean = str(res.get("verification_method") or "").strip()
        if q_clean:
            lines.append(f"- **추가 확인 질문**: {q_clean}")
        if ver_clean:
            lines.append(f"- **확인 방법**: {ver_clean}")

    reason_clean = str(reason or "").strip()
    if reason_clean:
        reason_lbl = "추가 메모" if mode in ("hold_question", "release_needs_check") else "판단 근거"
        lines.append(f"- **{reason_lbl}**: {reason_clean}")
    lines.append(note_line)

    review_included = False
    if res is not None:
        bv = str(res.get("blocking_verdict") or "").strip().lower()
        bv_lbl = _FOREIGN_VERDICT_LABELS.get(bv, "")
        repro_lbl = str(res.get("repro_status_label") or "").strip()
        rv_head = str(review_row["head_sha"] or "") if review_row is not None else ""
        stale_note = (
            f"이전 커밋 `{rv_head[:10]}` 기준"
            if rv_head and head_sha and rv_head != head_sha
            else ""
        )
        hdr_parts: list[str] = []
        if bv_lbl and (mode in ("hold_question", "release_needs_check", "release_override") or bv in ("needs_check", "keep_blocking")):
            hdr_parts.append(bv_lbl)
        if res.get("evidence_downgraded"):
            hdr_parts.append("자동 확인 전환")
        if repro_lbl:
            hdr_parts.append(repro_lbl)
        if stale_note:
            hdr_parts.append(stale_note)
        hdr_extra = f" ({' · '.join(hdr_parts)})" if hdr_parts else ""

        q_lines = [f"> **코드 흐름 재검토 요약**{hdr_extra}"]
        if res.get("evidence_downgraded"):
            dg_key = str(res.get("evidence_downgrade_reason") or "").strip()
            dg_txt = _FOREIGN_DOWNGRADE_REASONS.get(dg_key) or "근거 부족으로 확인 필요로 조정됨"
            q_lines.append(
                f"> - **판정 주의 (자동 확인 전환)**: {dg_txt} — "
                "서버가 자동으로 '추가 확인 필요'로 조정했습니다(아래 요약 원문은 조정 전 초안일 수 있음)."
            )
        if res.get("summary"):
            q_lines.append(f"> - **결론**: {str(res['summary']).strip()}")
        if res.get("author_context_analysis"):
            q_lines.append(f"> - **동작 원인 분석**: {str(res['author_context_analysis']).strip()}")
        if res.get("blocking_rationale"):
            q_lines.append(f"> - **판단 사유**: {str(res['blocking_rationale']).strip()}")
        if mode not in ("hold_question", "release_needs_check"):
            rv_q = str(res.get("decision_question") or "").strip()
            rv_v = str(res.get("verification_method") or "").strip()
            if rv_q:
                q_lines.append(f"> - **추가 확인 질문**: {rv_q}")
            if rv_v:
                q_lines.append(f"> - **확인 방법**: {rv_v}")
        eng = str(review_row["engine"] or "").strip() if review_row is not None else ""
        mod = str(review_row["model"] or "").strip() if review_row is not None else ""
        eff = str(review_row["effort"] or "").strip() if review_row is not None else ""
        model_str = f"{eng}/{mod}" if (eng and mod) else (mod or eng)
        if eff and model_str:
            model_str = f"{model_str} ({eff})"
        if model_str:
            q_lines.append(f"> <sub>검증 모델: {model_str} · 정적 코드 흐름 기준</sub>")
        if len(q_lines) > 1:
            lines.append("")
            lines.extend(q_lines)
            review_included = True

    lines.append("")
    fp_val = str(finding["fp"] or "") if finding is not None else ""
    fp_marker = _foreign_question_marker(fp_val) if mode == "hold_question" else _foreign_release_marker(fp_val)
    if fp_marker:
        lines.append(fp_marker)
    lines.append(_relax_post_marker(nonce))
    return "\n".join(lines), review_included


def post_foreign_release_comment(
    c,
    *,
    finding: Any,
    card: Any,
    reason: str = "",
    include_review_summary: bool = False,
    force_publish_dryrun: bool = False,
    comment_mode: str = "auto",
    decision_question: str = "",
    verification_method: str = "",
) -> dict:
    """Publish a PR comment sharing our stance & code re-review evidence for a foreign blocker.

    - For release modes (`release_non_blocking`, `release_needs_check`, `release_override`),
      must be called AFTER the local dismiss transaction has committed (no DB lock during network I/O).
      Idempotency is tracked via `findings.decision_comment_id`.
    - For `hold_question`, keeps our local approval hold untouched and tracks same-commit idempotency
      via `findings.body` JSON (`foreign_question_comment_url` / `foreign_question_head_sha`) so a
      later hold-release share comment can still be posted independently.

    Enforces `ui_post_pause`, `dry_run_comments`, secret redaction, and duplicate-post idempotency.
    """
    fid = int(finding["id"])
    repo = str(finding["repo"] or "")
    pr = int(finding["pr_number"])
    head_sha = str((card["head_sha"] if card is not None else "") or finding["head_sha"] or "")

    try:
        card_meta = json.loads(card["payload"] or "{}") if (card is not None and card["payload"]) else {}
        if isinstance(card_meta, str):
            card_meta = json.loads(card_meta)
    except ValueError:
        card_meta = {}
    author_login = str((card_meta or {}).get("author") or "")

    req_mode = str(comment_mode or "auto").strip().lower()
    is_hold_question = req_mode == "hold_question"

    # Idempotency check
    cur_f = c.execute("SELECT decision_comment_id, body FROM findings WHERE id=?", (fid,)).fetchone()
    if is_hold_question:
        try:
            cur_detail = json.loads(cur_f["body"]) if (cur_f and cur_f["body"]) else {}
        except (ValueError, TypeError):
            cur_detail = {}
        if not isinstance(cur_detail, dict):
            cur_detail = {}
        existing_q_url = str(cur_detail.get("foreign_question_comment_url") or "").strip()
        existing_q_head = str(cur_detail.get("foreign_question_head_sha") or "").strip()
        if re.match(r"^https://github\.com/\S+$", existing_q_url) and existing_q_head == head_sha:
            return {
                "comment_posted": False,
                "comment_url": existing_q_url,
                "comment_error": "already_posted",
                "comment_mode": "hold_question",
                "review_summary_included": False,
            }
    else:
        existing_url = str((cur_f["decision_comment_id"] if cur_f else "") or "").strip()
        if re.match(r"^https://github\.com/\S+$", existing_url):
            return {
                "comment_posted": False,
                "comment_url": existing_url,
                "comment_error": "already_posted",
                "comment_mode": req_mode if req_mode in FOREIGN_COMMENT_MODES else "auto",
                "review_summary_included": False,
            }

    user_reason = str(reason or "").strip()[:500]
    user_q = str(decision_question or "").strip()[:500]
    user_ver = str(verification_method or "").strip()[:500]
    review_row = None
    rv_parsed: dict | None = None
    review_fallback_reason = ""
    if include_review_summary:
        try:
            review_row = c.execute(
                """SELECT * FROM pr_finding_reviews
                   WHERE finding_id=? AND status='ready'
                   ORDER BY id DESC LIMIT 1""",
                (fid,),
            ).fetchone()
        except sqlite3.OperationalError:
            review_row = None
        rv_parsed = _parse_review_result_json(review_row)
        if rv_parsed is not None:
            review_fallback_reason = str(
                rv_parsed.get("summary")
                or rv_parsed.get("blocking_rationale")
                or rv_parsed.get("author_context_analysis")
                or rv_parsed.get("decision_question")
                or ""
            ).strip()[:500]

    resolved_mode = resolve_foreign_comment_mode(req_mode, rv_parsed)
    effective_q = user_q or (str(rv_parsed.get("decision_question") or "").strip()[:500] if rv_parsed else "")
    effective_ver = user_ver or (str(rv_parsed.get("verification_method") or "").strip()[:500] if rv_parsed else "")

    if resolved_mode == "release_override" and not user_reason:
        return {
            "comment_posted": False,
            "comment_url": "",
            "comment_error": "reason_required",
            "comment_mode": resolved_mode,
            "review_summary_included": False,
        }
    if resolved_mode in ("hold_question", "release_needs_check"):
        if not (effective_q or user_reason or review_row is not None):
            return {
                "comment_posted": False,
                "comment_url": "",
                "comment_error": "reason_required",
                "comment_mode": resolved_mode,
                "review_summary_included": False,
            }
    else:
        effective_reason = user_reason or review_fallback_reason
        if not effective_reason and review_row is None:
            return {
                "comment_posted": False,
                "comment_url": "",
                "comment_error": "reason_required",
                "comment_mode": resolved_mode,
                "review_summary_included": False,
            }

    if settings.is_post_paused(c):
        return {
            "comment_posted": False,
            "comment_url": "",
            "comment_error": "post_paused",
            "comment_mode": resolved_mode,
            "review_summary_included": False,
        }
    if bool(CFG.get("dry_run_comments")) and not force_publish_dryrun:
        return {
            "comment_posted": False,
            "comment_url": "",
            "comment_error": "dry_run_active",
            "comment_mode": resolved_mode,
            "review_summary_included": False,
        }

    nonce = secrets.token_hex(8)
    body_reason = user_reason
    if not body_reason and review_row is None and resolved_mode == "release_non_blocking":
        body_reason = review_fallback_reason
    body, review_included = build_foreign_release_comment_body(
        finding=finding,
        reason=body_reason,
        author_login=author_login,
        head_sha=head_sha,
        review_row=review_row,
        nonce=nonce,
        comment_mode=resolved_mode,
        decision_question=effective_q if resolved_mode in ("hold_question", "release_needs_check") else "",
        verification_method=effective_ver if resolved_mode in ("hold_question", "release_needs_check") else "",
    )
    if comment_digest.has_secret(body):
        return {
            "comment_posted": False,
            "comment_url": "",
            "comment_error": "secret_detected",
            "comment_mode": resolved_mode,
            "review_summary_included": False,
        }

    ev_ok = "foreign_question_comment_posted" if resolved_mode == "hold_question" else "foreign_release_comment_posted"
    ev_fail = "foreign_question_comment_failed" if resolved_mode == "hold_question" else "foreign_release_comment_failed"
    try:
        posted = ghclient.pr_comment(repo, pr, body, timeout=30)
        comment_url = _comment_url(repo, pr, posted)
        if not comment_url:
            raise ValueError("unconfirmed_comment_url")
        if resolved_mode == "hold_question":
            latest = c.execute("SELECT body FROM findings WHERE id=?", (fid,)).fetchone()
            try:
                latest_detail = json.loads(latest["body"]) if (latest and latest["body"]) else {}
            except (ValueError, TypeError):
                latest_detail = {}
            if not isinstance(latest_detail, dict):
                latest_detail = {}
            latest_detail["foreign_question_comment_url"] = comment_url
            latest_detail["foreign_question_head_sha"] = head_sha
            c.execute(
                "UPDATE findings SET body=?, updated_at=? WHERE id=?",
                (json.dumps(latest_detail, ensure_ascii=False), db.now(), fid),
            )
        else:
            c.execute(
                "UPDATE findings SET decision_comment_id=?, updated_at=? WHERE id=?",
                (comment_url, db.now(), fid),
            )
        db.log_event(c, ev_ok, f"relax:{repo}#{pr}", {
            "finding_id": fid,
            "comment_url": comment_url,
            "comment_mode": resolved_mode,
            "head_sha": head_sha,
            "review_summary_included": review_included,
        })
        return {
            "comment_posted": True,
            "comment_url": comment_url,
            "comment_error": "",
            "comment_mode": resolved_mode,
            "review_summary_included": review_included,
        }
    except Exception as exc:  # noqa: BLE001
        db.log_event(c, ev_fail, f"relax:{repo}#{pr}", {
            "finding_id": fid,
            "comment_mode": resolved_mode,
            "error": str(exc)[:200],
        })
        return {
            "comment_posted": False,
            "comment_url": "",
            "comment_error": "post_failed",
            "comment_mode": resolved_mode,
            "review_summary_included": False,
        }
