"""Feedback snapshots for review comments.

This intentionally avoids real-time scoring. It captures low-friction GitHub
signals at PR close and periodic open-PR sampling so humans can inspect prompt
quality later.
"""
import json
import re
import time

from . import db, ghclient, profiles

BOT_MARKER = "hermes:fp="
FEEDBACK_SENTINEL = "리뷰가 도움이 되었나요?"
FEEDBACK_SCHEMA_PREFIX = "<!-- hermes:feedback-schema "
WEEKLY_INTERVAL_SECONDS = 7 * 86400
OPEN_SAMPLE_MIN_AGE_SECONDS = 72 * 3600

AGENT_FEEDBACK_PROMPT = """## Lookout 리뷰 피드백 규칙 (옵트인)
PR 리뷰 댓글에 `<!-- hermes:feedback-schema reviewer="<reviewer>" ... -->` 마커가 있고, 내가 수정·반박 답글을 작성할 때 아래 기준을 따른다.

- 지적 중 **실제 버그·장애를 잡은 효과적인 지적(`effective`)**이거나, **오탐·과도한 차단(`excessive`)**에 분명히 해당하는 항목만 골라 답글 맨 아래에 숨김 주석을 1줄씩 추가한다.
- 평범하거나 중립적인 지적에는 남기지 않는다.
- `<reviewer>`는 해당 댓글의 `feedback-schema`에 적힌 리뷰어 계정, `<rule>`은 각 지적 아래 `<!-- hermes:fp=...:<rule> -->`의 끝 규칙명을 그대로 사용한다.
- 형식 (GitHub UI 비노출):
  `<!-- lookout:fb reviewer="<reviewer>" rule="<rule>" verdict="effective|excessive" reason="한 줄 사유" -->`"""

_FB_COMMENT_RE = re.compile(r"<!--\s*lookout:fb\b(.*?)-->", re.IGNORECASE | re.DOTALL)
_FB_ATTR_RE = re.compile(r'([a-zA-Z_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\']+))')
_FB_TEXT_RE = re.compile(
    r"\[fb:([^\]]+)\]\s*([a-zA-Z_-]+)(?:\s*(?:—|--|-|:)\s*(.+))?",
    re.IGNORECASE,
)
_EFFECTIVE_VERDICTS = frozenset({"effective", "helpful", "valid", "good"})
_EXCESSIVE_VERDICTS = frozenset({
    "excessive", "false_positive", "false-positive", "overstated",
    "context_missing", "noise", "disagree", "wrong",
})


def normalize_verdict(raw: str) -> str:
    v = (raw or "").strip().lower()
    if v in _EFFECTIVE_VERDICTS:
        return "effective"
    if v in _EXCESSIVE_VERDICTS:
        return "excessive"
    return ""


def parse_structured_feedback(
    body: str,
    *,
    my_login: str = "",
    my_rules: set[str] | None = None,
    reply_url: str = "",
    created_at: str = "",
) -> list[dict]:
    """Parse hidden `<!-- lookout:fb ... -->` (primary) and `[fb:<rule>] ...` (fallback) tags.

    Multi-reviewer safe: if `reviewer` is specified, only matches when it equals `my_login`;
    if omitted, matches only when `rule` belongs to `my_rules` (when provided).
    """
    text = body or ""
    if not text:
        return []
    me = (my_login or "").strip().lower()
    found: list[dict] = []

    def _accept(reviewer: str, rule: str, verdict: str, reason: str):
        v = normalize_verdict(verdict)
        r = (rule or "").strip()
        if not v or not r:
            return
        rev = (reviewer or "").strip()
        if rev and me and rev.lower() != me:
            return
        if not rev and my_rules is not None and r not in my_rules:
            return
        found.append({
            "reviewer": rev or my_login,
            "rule": r[:120],
            "verdict": v,
            "reason": " ".join((reason or "").split())[:240],
            "url": reply_url or "",
            "created_at": created_at or "",
        })

    for m in _FB_COMMENT_RE.finditer(text):
        attrs: dict[str, str] = {}
        for am in _FB_ATTR_RE.finditer(m.group(1)):
            k = am.group(1).lower()
            val = am.group(2) if am.group(2) is not None else (
                am.group(3) if am.group(3) is not None else (am.group(4) or "")
            )
            attrs[k] = val
        _accept(
            attrs.get("reviewer", ""),
            attrs.get("rule") or attrs.get("fp", "").rpartition(":")[2] or attrs.get("fp", ""),
            attrs.get("verdict", ""),
            attrs.get("reason", ""),
        )

    for line in text.splitlines():
        if "lookout:fb" in line.lower():
            continue
        tm = _FB_TEXT_RE.search(line)
        if tm:
            _accept("", tm.group(1), tm.group(2), tm.group(3) or "")

    return found


def _dedupe_agent_feedback(items: list[dict]) -> list[dict]:
    by_key: dict[tuple[str, str], dict] = {}
    for it in items:
        key = (it.get("rule") or "", it.get("verdict") or "")
        if not key[0] or not key[1]:
            continue
        prev = by_key.get(key)
        if prev is None or (it.get("reason") and not prev.get("reason")) or (it.get("created_at", "") >= prev.get("created_at", "")):
            by_key[key] = it
    return list(by_key.values())


def _rule_from_fp(fp: str) -> str:
    return fp.rpartition(":")[2] if ":" in (fp or "") else (fp or "")


def _payload(card) -> dict:
    try:
        data = json.loads(card["payload"]) if card["payload"] else {}
        return json.loads(data) if isinstance(data, str) else data
    except json.JSONDecodeError:
        return {}


def marker_pattern(fp: str) -> "re.Pattern":
    """마커를 파일+rule 로 매칭한다. 그 사이의 줄 번호는 있어도 없어도 된다.

    지문에서 줄 번호를 뺀 뒤(2165567) 이미 게시된 댓글에는 옛 `file:line:rule`
    마커가 남는다. 전체 지문으로 비교하면 마이그레이션된 finding 의 기존 댓글이
    전부 '내 것 아님' 으로 보여 피드백 수집과 중복 검사가 끊긴다(셀프 2회차).

    그렇다고 rule 만 보면 반대로 과하다 — 지문은 file+rule 로 서로 다른 지적을
    가르는데, 파일을 빼면 다른 파일의 같은 rule 이 '이미 게시됨' 으로 눌린다
    (셀프 3회차). 그래서 파일은 지키고 줄 번호만 흘린다.
    """
    body, _, rule = fp.rpartition(":")
    file = body.rsplit(":", 1)[-1] if ":" in body.partition("#")[2] else body
    return re.compile(
        rf":{re.escape(file)}(?::[^:]*)?:{re.escape(rule)} -->")


def marker_matches(fp: str, body: str) -> bool:
    return marker_pattern(fp).search(body or "") is not None


def _marker(fp: str) -> str:
    return f"<!-- hermes:fp={fp} -->"


def _is_bot_review_comment(comment: dict, bot_login: str = "") -> bool:
    if bot_login and comment.get("user") != bot_login:
        return False
    body = comment.get("body") or ""
    return (not ghclient.is_diagnostic_comment(body, comment.get("user") or "", bot_login)
            and (BOT_MARKER in body or FEEDBACK_SENTINEL in body or FEEDBACK_SCHEMA_PREFIX in body))


def _reaction_counts(repo: str, comment: dict) -> dict:
    return ghclient.comment_reactions(repo, str(comment.get("id") or ""))


def _author_replies(comments: list[dict], idx: int, authors, bot_login: str = "") -> list[dict]:
    allowed = {login.lower() for login in ghclient.normalize_logins(authors)}
    if not allowed:
        return []
    replies = []
    for c in comments[idx + 1:]:
        if ghclient.is_diagnostic_comment(c.get("body"), c.get("user") or "", bot_login):
            continue
        if _is_bot_review_comment(c, bot_login):
            break
        if (c.get("user") or "").strip().lower() not in allowed:
            continue
        body = (c.get("body") or "").strip()
        if not body:
            continue
        replies.append({
            "id": str(c.get("id") or ""),
            "url": c.get("html_url") or "",
            "created_at": c.get("created_at") or "",
            "body": body[:2000],
        })
    return replies


def _profile_type(card) -> str:
    return profiles.policy_from_card(card).get("profile_type", "code")


def _outcome(c, card, pr_info: dict | None) -> dict:
    clo = db.closure_counts(c, card["repo"], card["pr_number"])
    current_head = (pr_info or {}).get("headRefOid")
    return {
        "state": (pr_info or {}).get("state", ""),
        "current_head": current_head or "",
        "head_changed": bool(current_head and current_head != card["head_sha"]),
        "card_status": card["status"],
        "resolved": int(clo.get("resolved", 0)),
        "unresolved": int(clo.get("unresolved", 0)),
    }


def _signal_fingerprint(reactions: dict, replies: list[dict], agent_fb: list[dict]) -> str:
    fb_sig = sorted((x.get("rule", ""), x.get("verdict", ""), x.get("reason", "")) for x in (agent_fb or []))
    return json.dumps({
        "u": int((reactions or {}).get("+1") or 0),
        "d": int((reactions or {}).get("-1") or 0),
        "c": int((reactions or {}).get("confused") or 0),
        "r": len(replies or []),
        "f": fb_sig,
    }, sort_keys=True, ensure_ascii=False)


def _upsert_snapshot(c, card, snapshot_type: str, comment: dict,
                     replies: list[dict], pr_info: dict | None,
                     *, agent_feedback: list[dict] | None = None,
                     skip_reaction_fetch: bool = False):
    cid = str(comment.get("id") or "")
    clean_fb = _dedupe_agent_feedback(agent_feedback or [])
    outcome = _outcome(c, card, pr_info)
    if clean_fb:
        outcome["agent_feedback"] = clean_fb
        outcome["effective_count"] = sum(1 for x in clean_fb if x["verdict"] == "effective")
        outcome["excessive_count"] = sum(1 for x in clean_fb if x["verdict"] == "excessive")

    # Preserve operator acknowledgement unless new feedback signal arrived
    prev = c.execute(
        """SELECT id, snapshot_type, reactions, author_replies, outcome
           FROM review_feedback_snapshots
           WHERE card_id=? AND comment_id=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (card["id"], cid),
    ).fetchone()
    prev_out, prev_rx, prev_rep = {}, {}, []
    if prev:
        try:
            prev_out = json.loads(prev["outcome"] or "{}")
            prev_rx = json.loads(prev["reactions"] or "{}")
            prev_rep = json.loads(prev["author_replies"] or "[]")
        except ValueError:
            prev_out, prev_rx, prev_rep = {}, {}, []
    if skip_reaction_fetch:
        reactions = prev_rx if prev_rx else {"+1": 0, "-1": 0, "confused": 0, "total_count": 0}
    else:
        reactions = _reaction_counts(card["repo"], comment)
    new_sig = _signal_fingerprint(reactions, replies, clean_fb)
    if prev:
        prev_fb = prev_out.get("agent_feedback") or []
        if not clean_fb and prev_fb:
            # Never drop previously parsed structured feedback when a reaction-only refresh runs
            clean_fb = _dedupe_agent_feedback(prev_fb)
            outcome["agent_feedback"] = clean_fb
            outcome["effective_count"] = sum(1 for x in clean_fb if x["verdict"] == "effective")
            outcome["excessive_count"] = sum(1 for x in clean_fb if x["verdict"] == "excessive")
            new_sig = _signal_fingerprint(reactions, replies, clean_fb)
        prev_sig = _signal_fingerprint(prev_rx, prev_rep, prev_fb)
        if prev_out.get("acknowledged") and prev_sig == new_sig:
            outcome["acknowledged"] = True
            if prev_out.get("ack_at"):
                outcome["ack_at"] = prev_out["ack_at"]
        # Upgrade live -> pr_closed without leaving duplicate rows for the same (card_id, comment_id)
        if snapshot_type == "pr_closed" and prev["snapshot_type"] == "live":
            c.execute(
                "DELETE FROM review_feedback_snapshots WHERE card_id=? AND comment_id=? AND snapshot_type='live'",
                (card["id"], cid),
            )

    c.execute(
        """INSERT INTO review_feedback_snapshots(
             card_id, repo, pr_number, head_sha, profile_type, snapshot_type,
             comment_id, comment_url, reactions, author_replies, outcome,
             created_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(card_id, snapshot_type, comment_id) DO UPDATE SET
             comment_url=excluded.comment_url,
             reactions=excluded.reactions,
             author_replies=excluded.author_replies,
             outcome=excluded.outcome,
             created_at=excluded.created_at""",
        (
            card["id"], card["repo"], card["pr_number"], card["head_sha"],
            _profile_type(card), snapshot_type, cid,
            comment.get("html_url") or "",
            json.dumps(reactions, ensure_ascii=False),
            json.dumps(replies, ensure_ascii=False),
            json.dumps(outcome, ensure_ascii=False),
            db.now(),
        ),
    )
    return {
        "comment_id": cid,
        "comment_url": comment.get("html_url") or "",
        "reactions": reactions,
        "reply_count": len(replies),
        "agent_feedback_count": len(clean_fb),
        "outcome": outcome,
    }


def _collect_structured_from_comments(
    comments: list[dict],
    start_idx: int,
    responders: list[str],
    bot_login: str,
    my_rules: set[str],
    *,
    extra_replies: list[dict] | None = None,
    bot_created_at: str = "",
) -> list[dict]:
    """Scan all author replies (issue comments + optional inline/review replies) across rounds."""
    allowed = {login.lower() for login in ghclient.normalize_logins(responders)}
    items: list[dict] = []
    for c in comments[start_idx + 1:]:
        if ghclient.is_diagnostic_comment(c.get("body"), c.get("user") or "", bot_login):
            continue
        if _is_bot_review_comment(c, bot_login):
            continue
        user = (c.get("user") or "").strip().lower()
        if allowed and user not in allowed:
            continue
        items.extend(parse_structured_feedback(
            c.get("body") or "",
            my_login=bot_login,
            my_rules=my_rules,
            reply_url=c.get("html_url") or "",
            created_at=c.get("created_at") or "",
        ))
    for r in (extra_replies or []):
        if ghclient.is_diagnostic_comment(r.get("body"), r.get("author") or "", bot_login):
            continue
        if bot_created_at and r.get("created_at") and r["created_at"] < bot_created_at:
            continue
        items.extend(parse_structured_feedback(
            r.get("body") or "",
            my_login=bot_login,
            my_rules=my_rules,
            reply_url=r.get("url") or r.get("html_url") or "",
            created_at=r.get("created_at") or "",
        ))
    return _dedupe_agent_feedback(items)


def snapshot_card(c, card, snapshot_type: str = "manual",
                  pr_info: dict | None = None, comments: list[dict] | None = None,
                  extra_replies: list[dict] | None = None) -> list[dict]:
    """Capture feedback for bot comments that contain this card's findings."""
    findings = db.findings_for_card(c, card["id"])
    markers = [f["fp"] for f in findings if f["fp"]]
    if not markers:
        return []
    my_rules = {_rule_from_fp(fp) for fp in markers if _rule_from_fp(fp)}
    if comments is None:
        comments = ghclient.issue_comments(card["repo"], card["pr_number"])
    if pr_info is None:
        try:
            pr_info = ghclient.pr_view(card["repo"], card["pr_number"])
        except ghclient.GhError:
            pr_info = {}
    payload = _payload(card)
    author = (payload.get("author") or ((pr_info.get("author") or {}).get("login")) or "")
    assignees = (
        ghclient.pr_assignees(pr_info)
        if isinstance(pr_info, dict) and "assignees" in pr_info
        else ghclient.normalize_logins(payload.get("assignees"))
    )
    responders = ghclient.normalize_logins([author, *assignees])
    bot_login = ghclient.my_login()
    if not bot_login:
        raise ghclient.GhError("cannot resolve gh authenticated user for feedback snapshot")

    snapshots = []
    for idx, comment in enumerate(comments):
        if not _is_bot_review_comment(comment, bot_login):
            continue
        body = comment.get("body") or ""
        if not any(marker_matches(fp, body) for fp in markers):
            continue
        replies = _author_replies(comments, idx, responders, bot_login)
        agent_fb = _collect_structured_from_comments(
            comments, idx, responders, bot_login, my_rules,
            extra_replies=extra_replies,
            bot_created_at=comment.get("created_at") or "",
        )
        snapshots.append(_upsert_snapshot(
            c, card, snapshot_type, comment, replies, pr_info,
            agent_feedback=agent_fb,
        ))
    if snapshots:
        db.log_event(c, "feedback_snapshot", card["key"],
                     {"type": snapshot_type, "count": len(snapshots)})
    return snapshots


def ingest_from_replies(c, repo: str, pr: int, author_replies: list[dict], *, pr_info: dict | None = None) -> int:
    """Checkpoint A (0 extra API calls): parse structured `<!-- lookout:fb ... -->` tags from
    already-fetched `author_replies` during follow-up review and upsert a live snapshot immediately."""
    if not author_replies:
        return 0
    try:
        bot_login = ghclient.my_login() or ""
    except Exception:  # noqa: BLE001
        bot_login = ""
    posted_rows = c.execute(
        """SELECT DISTINCT f.card_id, f.fp, f.comment_id
           FROM findings f
           JOIN cards card ON card.id = f.card_id
           WHERE f.repo=? AND f.pr_number=?
             AND f.comment_id IS NOT NULL
             AND f.comment_id NOT IN ('', 'DRYRUN', 'SILENT', 'exists', 'SUPERSEDED')""",
        (repo, pr),
    ).fetchall()
    if not posted_rows:
        return 0
    my_rules = {_rule_from_fp(r["fp"]) for r in posted_rows if _rule_from_fp(r["fp"])}
    parsed: list[dict] = []
    for rep in author_replies:
        parsed.extend(parse_structured_feedback(
            rep.get("body") or "",
            my_login=bot_login,
            my_rules=my_rules,
            reply_url=rep.get("url") or rep.get("html_url") or "",
            created_at=rep.get("created_at") or "",
        ))
    parsed = _dedupe_agent_feedback(parsed)
    if not parsed:
        return 0

    # Attach to the most recent posted review card of this PR
    target_card_id = max(int(r["card_id"]) for r in posted_rows)
    card = c.execute("SELECT * FROM cards WHERE id=?", (target_card_id,)).fetchone()
    if not card:
        return 0
    comment_ref = next((r["comment_id"] for r in posted_rows if int(r["card_id"]) == target_card_id), "")
    # Extract numeric comment ID if stored as full GitHub URL (...#issuecomment-12345)
    m_cid = re.search(r"issuecomment-(\d+)", str(comment_ref))
    cid = m_cid.group(1) if m_cid else str(comment_ref)
    comment_url = str(comment_ref) if str(comment_ref).startswith("http") else ""
    reply_summaries = [
        {"id": str(r.get("id") or ""), "url": r.get("url") or "", "created_at": r.get("created_at") or "", "body": (r.get("body") or "")[:2000]}
        for r in author_replies if r.get("source") != "body"
    ]
    _upsert_snapshot(
        c, card, "live",
        {"id": cid, "html_url": comment_url},
        reply_summaries,
        pr_info or {"state": "OPEN"},
        agent_feedback=parsed,
        skip_reaction_fetch=True,
    )
    db.log_event(c, "feedback_ingested_live", card["key"], {"count": len(parsed)})
    return len(parsed)


def sync_open_feedback(c, limit: int = 10) -> int:
    """Checkpoint B: refresh feedback for open PRs that have posted Lookout review comments."""
    rows = c.execute(
        """SELECT card.* FROM cards card
           WHERE card.kind='review'
             AND card.status IN ('commented', 'done', 'lgtm', 'approve_blocked')
             AND EXISTS (
               SELECT 1 FROM findings f
               WHERE f.card_id=card.id
                 AND f.comment_id IS NOT NULL
                 AND f.comment_id NOT IN ('', 'DRYRUN', 'SILENT', 'exists', 'SUPERSEDED')
             )
           ORDER BY card.updated_at DESC
           LIMIT ?""",
        (int(limit),),
    ).fetchall()
    total = 0
    seen_prs: set[tuple[str, int]] = set()
    for card in rows:
        key_pr = (card["repo"], card["pr_number"])
        if key_pr in seen_prs:
            continue
        seen_prs.add(key_pr)
        try:
            comments = ghclient.issue_comments(card["repo"], card["pr_number"])
            payload = _payload(card)
            extra = []
            try:
                author_id = ghclient.pr_author_identity(card["repo"], card["pr_number"])
                extra = ghclient.collect_author_replies(card["repo"], card["pr_number"], author_id)
            except ghclient.GhError:
                extra = []
            snaps = snapshot_card(
                c, card, "live",
                pr_info={"state": "OPEN", "headRefOid": card["head_sha"],
                         "author": {"login": payload.get("author") or ""}},
                comments=comments,
                extra_replies=extra,
            )
            total += len(snaps)
        except ghclient.GhError:
            continue
    return total


def snapshot_pr(c, repo: str, pr: int, snapshot_type: str = "pr_closed",
                pr_info: dict | None = None) -> int:
    comments = ghclient.issue_comments(repo, pr)
    if not comments:
        return 0
    cards = c.execute(
        "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review'",
        (repo, pr),
    ).fetchall()
    total = 0
    for card in cards:
        total += len(snapshot_card(c, card, snapshot_type, pr_info=pr_info, comments=comments))
    return total


def weekly_open(c, limit: int = 30) -> int:
    cutoff = db.now() - OPEN_SAMPLE_MIN_AGE_SECONDS
    weekly_type = f"weekly_open:{time.strftime('%G-W%V')}"
    last_weekly_cutoff = db.now() - WEEKLY_INTERVAL_SECONDS
    rows = c.execute(
        """SELECT * FROM cards card
           WHERE kind='review'
             AND status IN ('commented','done','lgtm','approve_blocked')
             AND updated_at < ?
             AND EXISTS (
               SELECT 1 FROM findings f
               WHERE f.card_id=card.id
                 AND f.comment_id NOT IN ('DRYRUN','SILENT','exists')
                 AND f.comment_id IS NOT NULL
             )
             AND NOT EXISTS (
               SELECT 1 FROM review_feedback_snapshots s
               WHERE s.card_id=card.id
                 AND s.snapshot_type LIKE 'weekly_open:%'
                 AND s.created_at > ?
             )
           ORDER BY updated_at ASC
           LIMIT ?""",
        (cutoff, last_weekly_cutoff, int(limit)),
    ).fetchall()
    total = 0
    for card in rows:
        try:
            info = ghclient.pr_view(card["repo"], card["pr_number"])
        except ghclient.GhError as e:
            db.log_event(c, "feedback_weekly_error", card["key"], {"error": str(e)})
            continue
        if info.get("state") != "OPEN":
            continue
        try:
            total += len(snapshot_card(c, card, weekly_type, pr_info=info))
        except ghclient.GhError as e:
            db.log_event(c, "feedback_weekly_error", card["key"], {"error": str(e)})
            continue
    if total:
        db.log_event(c, "feedback_weekly", detail={"snapshots": total})
    return total


def latest_for_card(c, card_id: int) -> dict:
    rows = c.execute(
        """SELECT * FROM review_feedback_snapshots
           WHERE card_id=?
           ORDER BY created_at DESC, id DESC""",
        (card_id,),
    ).fetchall()
    if not rows:
        return {}
    up = down = confused = replies = 0
    last = rows[0]
    seen = set()
    for r in rows:
        if r["comment_id"] in seen:
            continue
        seen.add(r["comment_id"])
        reactions = json.loads(r["reactions"]) if r["reactions"] else {}
        author_replies = json.loads(r["author_replies"]) if r["author_replies"] else []
        up += int(reactions.get("+1") or 0)
        down += int(reactions.get("-1") or 0)
        confused += int(reactions.get("confused") or 0)
        replies += len(author_replies)
    return {
        "snapshot_type": last["snapshot_type"],
        "up": up,
        "down": down,
        "confused": confused,
        "replies": replies,
        "needs_inspection": bool(down or confused or replies),
    }


def classify_reply_reason(body: str) -> str:
    """Tiny helper for future reports; keep matching transparent."""
    text = (body or "").lower()
    patterns = [
        ("false-positive", r"오탐|틀림|사실 오류|wrong|false"),
        ("low-context", r"맥락 부족|context"),
        ("unclear", r"불명확|unclear"),
        ("duplicate", r"중복|duplicate"),
        ("tone", r"말투|톤|tone"),
        ("overstated", r"영향 과장|과장"),
    ]
    for name, pat in patterns:
        if re.search(pat, text):
            return name
    return "other"
