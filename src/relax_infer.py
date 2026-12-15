"""Inferred relax requests from natural-language author replies (design v2, stage 1a).

Scope (1a): PR issue comments only. A comment becomes a source when the PR author/assignee
(authenticated by `relax._resolve_sender_role`) writes either
  ① an exact `@<my_login>` mention, or
  ② a link to one of *my* Lookout review comments on the same repo/PR.
Inline review-thread replies (③) are stage 1b and are not handled here.

Pipeline:
  poll / manual sync (inside fast.lock)  ->  `observe_issue_comments` records a source revision and
  marks it `queued` (0 LLM calls)  ->  `dispatch_queued` (outside fast.lock) resolves the deterministic
  targets, consumes the stage SWRR once and spawns `python -m src.relax_infer --id N` under a lease
  ->  the worker calls a light model once (input_only), validates the versioned JSON contract and
  reconciles inferred child rows in `pr_relax_requests` (origin='inferred') in one transaction.

Never auto-accepts anything: every actionable row is `pending_manual` (or `queued` over the cap) and
needs an operator decision. Token requests (`[lookout:relax ...]`) keep their own path unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import (comment_digest, config, db, engines, ghclient, guidelines, notify, profiles, relax,
               review_store, settings)

CFG = config.CFG
PROMPT_PATH = "guidelines/30-stages/relax-infer.md"
CONTRACT_VERSION = "1"
SOURCE_KIND_ISSUE = "issue"
CONF_THRESHOLD = 0.6
MAX_SEGMENT_CHARS = 1500
MAX_INPUT_CHARS = 8000
MAX_REFS = 20
MAX_QUOTE_CHARS = 600
MAX_META_FIELD = 200
MAX_PAYLOAD_CHARS = 12000
RUN_SEPARATOR = " ⋯ "
NO_ENGINE_BACKOFF_SEC = 600
PRECALL_RETRY_SEC = 60
_STARTUP_GRACE_SECONDS = 20
REPLY_LEASE_SEC = 120

FINDING_INTENTS = frozenset({"dismiss", "defer", "fixed", "question", "none"})
PR_INTENTS = frozenset({"converge_only", "pause_pr", "none"})
ACTIONABLE_FINDING_INTENTS = frozenset({"dismiss", "defer"})
ACTIONABLE_PR_INTENTS = frozenset({"converge_only", "pause_pr"})
INTENT_LABELS = {
    "dismiss": "의견 철회 요청",
    "defer": "후속 이관 요청",
    "fixed": "수정 완료 보고",
    "question": "질문",
    "none": "요청 아님",
    "converge_only": "수렴 모드 요청",
    "pause_pr": "PR 자동 리뷰 일시 중단 요청",
}
# 원격 재확인 실패 중 그대로 운영자에게 돌려주는 사유(M02·M03)
RECHECK_REASONS = ("recipient_changed", "identity_unavailable", "head_unavailable")
# 상태가 결정 전인 자식 행(집합 차이 반영 대상)
UNDECIDED = ("pending_manual", "queued", "low_confidence", "needs_classification")
DECIDED = ("accepted", "declined")
# 열린 내 게시 지적만 대상 — foreign(exists)·미게시(DRYRUN/SILENT)·결정/결정대기 제외 (M2)
ELIGIBLE_FINDING_STATUSES = ("posted", "confirmed", "unresolved")
SECTION_LABELS = {"blocking": "차단", "non_blocking": "비차단", "nit": "nit"}

_LINK_RE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)#issuecomment-(\d+)(?![0-9])",
    re.I,
)
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_`/.\-@])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?![A-Za-z0-9_/\-])")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_FP_MARKER_RE = re.compile(r"<!-- hermes:fp=(.+?) -->")
_LIST_ITEM_RE = re.compile(r"^\s{0,6}(?:\d{1,3}[.)]|[-*+])\s+")
_SET_EXPR_RE = re.compile(
    r"(?<![가-힣A-Za-z])(비차단|권장\s*보완|차단|필수\s*결정|nit)(?:\s*항목)?\s*(\d{1,3})\s*(?:건|개)",
    re.I,
)
_SECTION_NO_RE = re.compile(
    r"(?<![가-힣A-Za-z])(비차단|권장\s*보완|차단|필수\s*결정|nit)\s*(?:#|no\.?\s*)?(\d{1,3})(?!\s*(?:건|개|회|\d))",
    re.I,
)
_BARE_NO_RE = re.compile(r"(?<![0-9A-Za-z#])(\d{1,3})\s*번(?!째)")
_LEAD_LIST_NO_RE = re.compile(r"^\s{0,6}(\d{1,3})[.)]\s+")
_SECTION_PREFIX_RE = re.compile(r"^\s{0,6}(?:[-*+]\s*)?(비차단|권장\s*보완|차단|필수\s*결정|nit)\b", re.I)
_FOREIGN_COMMENT_REF_RE = re.compile(
    r"https://github\.com/[^\s)]+#issuecomment-(\d+)\)*\s*(?:의\s*)?"
    r"(?:(?:비차단|권장\s*보완|차단|필수\s*결정|nit)\s*)?(?:\d{1,3}\s*번)?",
    re.I,
)
_BACKTICK_RULE_SLUG_RE = re.compile(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+){2,})`")
_SENT_END_RE = re.compile(r"(?<!\d)[.!?。！？]+(?=\s|$)|\n")
_PR_REQUEST_RE = re.compile(
    r"(수렴\s*모드|converge[_\s-]*only|리뷰\s*(?:를\s*)?(?:일시\s*)?(?:중단|정지|멈)|자동\s*리뷰\s*(?:를\s*)?(?:중단|정지|멈|끄)|pause[_\s-]*pr)",
    re.I,
)
_RELAX_REPLY_SIGNAL_RE = re.compile(
    r"(범위\s*밖|후속\s*(?:티켓|이슈|과제|작업|처리|pr)|별도\s*(?:후속|티켓|이슈|pr)|추후\s*(?:반영|처리|개선)|"
    r"기존\s*동작|base\s*기존|수용(?:해|하|합)|철회|이관|진행하겠습니다|판단\s*보류|보류하|지적\s*감사|오탐|예외\s*승인|"
    r"out[\s_-]*of[\s_-]*scope|follow[\s_-]*up|base_unexpanded|\bdefer\b|\bdismiss\b)",
    re.I,
)
_FOLLOW_UP_REF_RE = re.compile(r"(https?://\S+|[A-Z][A-Z0-9_]*-\d+|#\d+)")
_HDR_NUM_RE = re.compile(r"^(\d{1,3})\. \*\*(\[[^\]\n]+\])?")
_HDR_BOLDNUM_RE = re.compile(r"^\*\*(\d{1,3})\.(?: (\[[^\]\n]+\]))?")
_HDR_BULLET_RE = re.compile(r"^- \*\*(\[[^\]\n]+\])")
_HDR_PLAIN_RE = re.compile(r"^\*\*(\[[^\]\n]+\])")
_DOC_ROW_RE = re.compile(r"(?m)^\| (\d{1,3}) \| (\S+) ([^|]+?) \|")
_DOC_SUMMARY_RE = re.compile(r"<summary>(\d{1,3})\. ")


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _norm_login(login: str | None) -> str:
    return str(login or "").strip().casefold()


def _norm_quote(text: str | None) -> str:
    """F04: 원문 그대로의 연속 범위 비교 — 공백 접기만 허용한다(백틱·별표·대소문자를 지우지 않는다)."""
    s = str(text or "").replace("\\u003c", "<").replace("\\u003e", ">")
    return re.sub(r"\s+", " ", s).strip()


def _iso_to_ts(value: str | None) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def child_key(kind: str, comment_id: str, finding_id: int | None) -> str:
    """M4: stable synthetic child key — keeps the legacy UNIQUE(repo, pr, source_comment_id, revision) per child."""
    tail = f"#f{int(finding_id)}" if finding_id is not None else "#pr"
    return f"inf:{kind}:{comment_id}{tail}"


def decision_ref(kind: str, comment_id: str, revision: int) -> str:
    """M6: `decision_comment_id` = "<kind>:<id>@r<revision>"."""
    return f"{kind}:{comment_id}@r{int(revision)}"


# ─────────────────────────────────────────────────────────────────────────────
# Posted index (M2)
# ─────────────────────────────────────────────────────────────────────────────

def _label_section(label: str | None) -> str | None:
    lab = str(label or "").strip().strip("[]").strip()
    if not lab or lab == "차단":
        return "blocking"
    if lab.startswith("비차단"):
        return "non_blocking"
    if lab.casefold() == "nit":
        return "nit"
    return None


def _item_header(seg: str) -> tuple[str, int | None, str | None] | None:
    """First item header line in a marker segment: (kind, number, label)."""
    for line in seg.splitlines():
        for kind, rx in (("num", _HDR_NUM_RE), ("boldnum", _HDR_BOLDNUM_RE),
                         ("bullet", _HDR_BULLET_RE), ("plain", _HDR_PLAIN_RE)):
            m = rx.match(line)
            if not m:
                continue
            if kind in ("num", "boldnum"):
                return kind, int(m.group(1)), m.group(2)
            return kind, None, m.group(1)
    return None


def parse_index_from_body(body: str) -> tuple[str, list[dict]]:
    """F02: 배포 전 게시물 번호표 복원 — 렌더러(legacy/hybrid/doc)와 실제 표시 번호를 본문에서 그대로 읽는다.

    식별할 수 없으면 ("", []) — 호출자는 번호표 없이 보류한다(추측하지 않는다).
    """
    text = body or ""
    markers = list(_FP_MARKER_RE.finditer(text))
    if not markers:
        return "", []
    segs: list[str] = []
    prev = 0
    for m in markers:
        segs.append(text[prev:m.start()])
        prev = m.end()
    fps = [m.group(1) for m in markers]
    if "| # | 구분 |" in text and "<details" in text:
        grades = {int(m.group(1)): m.group(3).strip() for m in _DOC_ROW_RE.finditer(text)}
        entries = []
        for i, (seg, fp) in enumerate(zip(segs, fps), 1):
            nums = _DOC_SUMMARY_RE.findall(seg)
            if not nums or int(nums[-1]) != i or i not in grades:
                return "", []
            sec = "blocking" if "필수 결정" in grades[i] else "non_blocking"
            entries.append({"section": sec, "display_no": i, "fp": fp})
        return "parsed:doc", entries
    items = []
    for seg in segs:
        hdr = _item_header(seg)
        if hdr is None:
            return "", []
        kind, num, label = hdr
        sec = _label_section(label)
        if sec is None:
            return "", []
        items.append((kind, num, sec))
    entries = []
    if any(k == "bullet" for k, _, _ in items):
        numbered = [x for x in items if x[0] == "num"]
        if any(x[0] in ("boldnum", "plain") for x in items):
            return "", []
        if numbered:
            if any(x[2] != "blocking" for x in numbered) or [x[1] for x in numbered] != list(range(1, len(numbered) + 1)):
                return "", []
            if any(x[0] == "bullet" and x[2] == "blocking" for x in items):
                return "", []
        elif sum(1 for x in items if x[2] == "blocking") > 1:
            return "", []
        counters: dict[str, int] = {}
        seen_bullet = False
        for (kind, num, sec), fp in zip(items, fps):
            if kind == "num":
                if seen_bullet:
                    return "", []
                entries.append({"section": "blocking", "display_no": num, "fp": fp})
                continue
            seen_bullet = True
            counters[sec] = counters.get(sec, 0) + 1
            entries.append({"section": sec, "display_no": counters[sec], "fp": fp})
        return "parsed:hybrid", entries
    if len(items) == 1 and items[0][0] in ("plain", "num", "boldnum"):
        num = items[0][1] or 1
        if num != 1:
            return "", []
        return "parsed:legacy", [{"section": items[0][2], "display_no": 1, "fp": fps[0]}]
    if any(x[0] == "plain" for x in items) or [x[1] for x in items] != list(range(1, len(items) + 1)):
        return "", []
    return "parsed:legacy", [{"section": sec, "display_no": num, "fp": fp} for (_k, num, sec), fp in zip(items, fps)]


def _ensure_index_for_my_post(c, repo: str, pr: int, cm: dict) -> None:
    cid = str(cm.get("id") or "")
    if not cid or db.posted_index_for_comment(c, repo, pr, cid):
        return
    renderer, entries = parse_index_from_body(str(cm.get("body") or ""))
    if not entries:
        return
    url = str(cm.get("html_url") or "") or f"https://github.com/{repo}/pull/{pr}#issuecomment-{cid}"
    db.record_posted_index(c, repo, pr, url, entries, renderer=renderer, posted=True, comment_id=cid)


# ─────────────────────────────────────────────────────────────────────────────
# Trigger detection (M1, S4)
# ─────────────────────────────────────────────────────────────────────────────

def _hidden_mask(body: str) -> list[bool]:
    """F04: 작성자에게 보이지 않는 위치 — HTML 주석(닫힘/열림), 보이지 않는 문자, 펜스·들여쓰기 코드, 인용, 링크 정의.

    `ghclient.strip_ignored_markdown` 과 같은 규칙을 원문 위치를 보존한 채 적용한다.
    """
    text = body or ""
    n = len(text)
    hidden = [False] * n
    i = 0
    while True:
        j = text.find("<!--", i)
        if j < 0:
            break
        k = text.find("-->", j + 4)
        end = n if k < 0 else k + 3
        for p in range(j, end):
            hidden[p] = True
        if k < 0:
            break
        i = end
    for m in ghclient._RELAX_INVISIBLE_RE.finditer(text):
        for p in range(m.start(), m.end()):
            hidden[p] = True
    pos = 0
    fence_char, fence_len = "", 0
    for line in text.splitlines(keepends=True):
        start = pos
        pos += len(line)
        content_end = start + len(line.rstrip("\r\n"))
        vis = "".join(text[p] for p in range(start, content_end) if not hidden[p])
        hide_line = False
        if fence_char:
            m_close = re.match(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$", vis)
            if m_close and m_close.group(1)[0] == fence_char and len(m_close.group(1)) >= fence_len:
                fence_char, fence_len = "", 0
            hide_line = True
        else:
            m_open = re.match(r"^[ ]{0,3}(`{3,}|~{3,})", vis)
            if m_open:
                fence_char, fence_len = m_open.group(1)[0], len(m_open.group(1))
                hide_line = True
            elif (vis.startswith("    ") or vis.startswith("\t") or re.match(r"^[ ]{0,3}>", vis)
                  or ghclient._LINK_REF_DEF_RE.match(vis)):
                hide_line = True
        if hide_line:
            for p in range(start, content_end):
                hidden[p] = True
    return hidden


def _masked(body: str, hidden: list[bool] | None = None) -> str:
    text = body or ""
    hidden = hidden if hidden is not None else _hidden_mask(text)
    return "".join(" " if (hidden[i] and ch != "\n") else ch for i, ch in enumerate(text))


def visible_text(body: str) -> str:
    """Author-visible prose with original offsets preserved (hidden spans → spaces). Used by triggers,
    attribution and PR-request detection alike (F04)."""
    return _masked(body or "")


def _runs(body: str, hidden: list[bool], start: int, end: int) -> list[tuple[int, int]]:
    """Maximal visible runs inside [start, end), trimmed of surrounding whitespace."""
    out: list[tuple[int, int]] = []
    p = start
    while p < end:
        while p < end and hidden[p]:
            p += 1
        q = p
        while q < end and not hidden[q]:
            q += 1
        a, b = p, q
        while a < b and body[a].isspace():
            a += 1
        while b > a and body[b - 1].isspace():
            b -= 1
        if b > a:
            out.append((a, b))
        p = q
    return out


def _has_relax_reply_signal(body: str) -> bool:
    """Detect natural-language relax/defer/rebuttal intent signals in visible author text."""
    vis = visible_text(body)
    plain = _INLINE_CODE_RE.sub(" ", vis)
    return bool(_RELAX_REPLY_SIGNAL_RE.search(plain) or _PR_REQUEST_RE.search(plain))


def _has_only_foreign_rule_slugs(c, repo: str, pr: int, body: str) -> bool:
    """True when visible author text cites backticked rule slug(s) and none match my posted findings."""
    slugs = {
        m.group(1).casefold()
        for m in _BACKTICK_RULE_SLUG_RE.finditer(visible_text(body))
        if len(m.group(1)) >= 18
    }
    if not slugs:
        return False
    rows = c.execute(
        "SELECT fp, comment_id FROM findings WHERE repo=? AND pr_number=?",
        (repo, pr),
    ).fetchall()
    my_rules = {
        str(r["fp"]).rsplit(":", 1)[-1].casefold()
        for r in rows
        if db.is_my_post(r["comment_id"])
    }
    return bool(slugs) and slugs.isdisjoint(my_rules)


def detect_triggers(
    body: str,
    *,
    repo: str,
    pr: int,
    my_login: str,
    my_post_ids: set[str],
    other_post_ids: set[str],
    ignored_logins: set[str],
) -> dict:
    """Return trigger evidence for ① mention and ② link to my Lookout post on this exact repo/PR.

    S01: 수신자는 작성 권한과 따로 본다 — 작성자 자신 외의 다른 로그인(담당자·PR 작성자 포함)을 함께
    부르면 누구에게 한 요청인지 불명확하므로 보류한다.
    """
    vis = visible_text(body)
    mention_text = _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), vis)
    mentions = {_norm_login(m) for m in _MENTION_RE.findall(mention_text)}
    me = _norm_login(my_login)
    my_mention = me in mentions
    other_mentions = sorted(m for m in mentions if m != me and m not in ignored_logins)
    my_links: list[str] = []
    other_links: list[str] = []
    for m in _LINK_RE.finditer(vis):
        if m.group(1).casefold() != repo.casefold() or int(m.group(2)) != int(pr):
            continue
        cid = m.group(3)
        if cid in my_post_ids:
            if cid not in my_links:
                my_links.append(cid)
        elif cid in other_post_ids and cid not in other_links:
            other_links.append(cid)
    mine = my_mention or bool(my_links)
    others = bool(other_mentions or other_links)
    if mine and others:
        status, reason = "held", "recipient_conflict"
    elif mine:
        status, reason = "active", ""
    else:
        status, reason = "no_trigger", ("other_recipient" if others else "")
    kind = "+".join(k for k, on in (("mention", my_mention), ("link", bool(my_links))) if on)
    return {
        "status": status,
        "reason": reason,
        "kind": kind,
        "my_mention": my_mention,
        "my_links": my_links,
        "other_mentions": other_mentions,
        "other_links": other_links,
    }


def _since_ts(c) -> float | None:
    return _iso_to_ts(db.get_meta(c, db.RELAX_INFER_SINCE))


def _source(c, src_id: int):
    return c.execute("SELECT * FROM relax_sources WHERE id=?", (int(src_id),)).fetchone()


def observe_issue_comments(
    c,
    repo: str,
    pr: int,
    *,
    comments: list[dict],
    author_identity: dict,
    my_login: str,
    fetch_complete: bool = True,
    manual: bool = False,
    scan_started_at: float | None = None,
) -> dict:
    """M1/M8/S4: record source revisions and claim-reserve (`queued`) only — 0 LLM calls, safe inside fast.lock.

    F06: 저장된 원격 수정 시각보다 오래된 관측은 버리고, 삭제 판정은 이 스캔이 시작되기 전에 기록된 소스에만
    적용한다(늦게 도착한 옛 목록이 새 소스를 지우지 않는다). 기존 소스 본문이 배제 대상으로 바뀌면 revision 과
    결정 전 자식 철회를 함께 기록한다.
    """
    out = {"queued_ids": [], "changed_ids": [], "deleted_ids": [], "settle_ids": []}
    me = _norm_login(my_login)
    if not me:
        return out
    if scan_started_at is None:
        scan_started_at = db.now()
    pr_author_id = str(author_identity.get("id") or "")
    pr_author_login = str(author_identity.get("login") or "")
    pr_assignees = list(author_identity.get("assignees") or [])
    self_pr = _norm_login(pr_author_login) == me
    since = None if manual else _since_ts(c)

    my_post_ids: set[str] = set()
    other_post_ids: set[str] = set()
    earliest_my_post_ts: float | None = None
    latest_my_post_ts: float | None = None
    for cm in comments or []:
        if not isinstance(cm, dict):
            continue
        body = str(cm.get("body") or "")
        if not ghclient.is_bot_body(body):
            continue
        cid = str(cm.get("id") or "")
        login = _norm_login(cm.get("user") or cm.get("login"))
        if login == me and str(cm.get("user_type") or "").casefold() != "bot":
            my_post_ids.add(cid)
            _ensure_index_for_my_post(c, repo, pr, cm)
            cts = _iso_to_ts(cm.get("created_at"))
            if cts is not None:
                if earliest_my_post_ts is None or cts < earliest_my_post_ts:
                    earliest_my_post_ts = cts
                if latest_my_post_ts is None or cts > latest_my_post_ts:
                    latest_my_post_ts = cts
        elif cid:
            other_post_ids.add(cid)

    seen: set[str] = set()
    ts = db.now()
    for cm in comments or []:
        if not isinstance(cm, dict):
            continue
        cid = str(cm.get("id") or "").strip()
        if not cid:
            continue
        seen.add(cid)
        body = str(cm.get("body") or "")
        existing = c.execute(
            "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
            (repo, pr, SOURCE_KIND_ISSUE, cid),
        ).fetchone()
        obs_ts = _iso_to_ts(cm.get("updated_at") or cm.get("created_at"))
        if existing is not None:
            prev_ts = _iso_to_ts(existing["remote_updated_at"])
            if obs_ts is not None and prev_ts is not None and obs_ts < prev_ts:
                continue  # F06: 이미 더 새 편집을 기록했다 — 늦게 도착한 옛 관측은 버린다
            if existing["status"] == "ignored":
                continue
        role, uid, login = relax._resolve_sender_role(
            cm, pr_author_id=pr_author_id, pr_author_login=pr_author_login,
            pr_assignees=pr_assignees, my_login=my_login,
        )
        if role not in ("author", "assignee"):
            if existing is not None and existing["status"] == "active":
                _set_source_status(c, existing, "unauthorized", "sender_not_author", body=body, comment=cm)
                out["changed_ids"].append(int(existing["id"]))
                out["settle_ids"].append(int(existing["id"]))
            continue
        if (ghclient.is_bot_body(body) or ghclient.is_relax_reply_comment(body)
                or ghclient.is_diagnostic_comment(body, login, my_login)):
            if existing is not None and (existing["status"] != "excluded"
                                         or existing["body_sha256"] != _sha256(body)):
                _set_source_status(c, existing, "excluded", "excluded_body", body=body, comment=cm)
                out["changed_ids"].append(int(existing["id"]))
                out["settle_ids"].append(int(existing["id"]))
            continue
        # F12: 활성 토큰 판정은 토큰 파서와 같은 가시 본문(인용·코드·HTML 주석 제외)을 쓴다.
        token_owned = ghclient.is_relax_request_comment(body)
        trig = detect_triggers(
            body, repo=repo, pr=pr, my_login=my_login, my_post_ids=my_post_ids,
            other_post_ids=other_post_ids, ignored_logins={_norm_login(login)},
        )
        created_ts = _iso_to_ts(cm.get("created_at"))
        if (not token_owned and trig["status"] == "no_trigger"
                and not trig["other_mentions"] and not trig["other_links"]):
            after_latest_my_post = bool(my_post_ids) and (
                latest_my_post_ts is None or created_ts is None or created_ts >= latest_my_post_ts
            )
            if after_latest_my_post:
                if _has_only_foreign_rule_slugs(c, repo, pr, body):
                    if existing is not None and existing["status"] == "active":
                        trig = {**trig, "status": "excluded", "reason": "foreign_rule_target"}
                elif manual:
                    trig = {**trig, "status": "active", "reason": "", "kind": "manual_reply", "unmentioned": True}
                elif _has_relax_reply_signal(body):
                    trig = {**trig, "status": "active", "reason": "", "kind": "reply_signal", "unmentioned": True}
            elif existing is not None and existing["status"] == "active":
                trig = {**trig, "status": "stale_round", "reason": "before_latest_review"}
        if existing is None and trig["status"] == "no_trigger" and not token_owned:
            continue
        trig["to"] = my_login
        status, reason = trig["status"], trig["reason"]
        if token_owned:
            status, reason = "token_owned", "active_token"
        elif self_pr:
            status, reason = "unauthorized", "self_pr"
        elif (
            latest_my_post_ts is not None
            and created_ts is not None
            and created_ts < latest_my_post_ts
            and (status == "held" or (status == "active" and not trig.get("my_links")))
        ):
            status, reason = "stale_round", "before_latest_review"
        body_sha = _sha256(body)
        latest_ts = max(x for x in (created_ts, obs_ts, 0.0) if x is not None)
        auto_ok = since is None or latest_ts >= since or bool(existing is not None and existing["manual"])
        if status == "active" and not auto_ok and not manual:
            status, reason = "before_cutoff", "before_deploy_cutoff"
        if existing is not None and existing["body_sha256"] == body_sha and existing["status"] == status:
            if manual and status == "active" and existing["infer_state"] not in ("queued", "running"):
                if not trig.get("my_links"):
                    ch = _latest_children(c, existing)
                    if ch and all(r["status"] in DECIDED for r in ch.values()):
                        continue
                _queue(c, existing["id"], int(existing["revision"]), manual=True)
                out["queued_ids"].append(int(existing["id"]))
            continue
        fields = {
            "comment_url": str(cm.get("html_url") or ""),
            "body": body,
            "body_sha256": body_sha,
            "author_id": uid,
            "author_login": login,
            "author_type": str(cm.get("user_type") or ""),
            "author_role": role,
            "remote_created_at": str(cm.get("created_at") or ""),
            "remote_updated_at": str(cm.get("updated_at") or cm.get("created_at") or ""),
            "fetch_complete": 1 if fetch_complete else 0,
            "trigger_kind": trig["kind"],
            "trigger_json": json.dumps(trig, ensure_ascii=False),
            "status": status,
            "status_reason": reason or None,
        }
        if existing is None:
            cur = c.execute(
                f"""INSERT INTO relax_sources(repo, pr_number, source_kind, comment_id, revision,
                      {', '.join(fields)}, infer_state, manual, created_at, updated_at)
                    VALUES(?,?,?,?,1,{','.join('?' * len(fields))},'none',?,?,?)""",
                (repo, pr, SOURCE_KIND_ISSUE, cid, *fields.values(), 1 if manual else 0, ts, ts),
            )
            src_id = int(cur.lastrowid)
            revision = 1
        else:
            src_id = int(existing["id"])
            revision = int(existing["revision"]) + (1 if existing["body_sha256"] != body_sha else 0)
            sets = ", ".join(f"{k}=?" for k in fields)
            c.execute(
                f"UPDATE relax_sources SET {sets}, revision=?, updated_at=? WHERE id=?",
                (*fields.values(), revision, ts, src_id),
            )
        out["changed_ids"].append(src_id)
        if status == "active":
            _queue(c, src_id, revision, manual=manual)
            out["queued_ids"].append(src_id)
        else:
            # 완전 관측된 새 revision 에 트리거·권한이 없으면 결정 전 자식만 철회(결정 행은 감사 표시).
            with db.immediate_tx(c):
                row = _source(c, src_id)
                c.execute(
                    "UPDATE relax_sources SET infer_state=CASE WHEN infer_state='running' THEN infer_state ELSE 'none' END,"
                    " infer_reason=? WHERE id=?",
                    (status, src_id),
                )
                recon = _reconcile_children(c, row, [], head_sha="")
                if ((status == "stale_round" or (status == "excluded" and reason == "foreign_rule_target"))
                        and recon["withdrawn"]):
                    inv_reason = "before_latest_review" if status == "stale_round" else "foreign_rule_target"
                    c.execute(
                        f"UPDATE pr_relax_requests SET invalid_reason=?"
                        f" WHERE id IN ({','.join('?' * len(recon['withdrawn']))})",
                        (inv_reason, *recon["withdrawn"]),
                    )
            out["settle_ids"].append(src_id)

    if fetch_complete:
        rows = c.execute(
            """SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND status != 'deleted'
                 AND created_at < ?""",
            (repo, pr, SOURCE_KIND_ISSUE, float(scan_started_at)),
        ).fetchall()
        for row in rows:
            if row["comment_id"] in seen:
                continue
            with db.immediate_tx(c):
                c.execute(
                    """UPDATE relax_sources SET status='deleted', status_reason='comment_deleted',
                         infer_state=CASE WHEN infer_state='running' THEN infer_state ELSE 'none' END,
                         updated_at=? WHERE id=?""",
                    (db.now(), row["id"]),
                )
                cur_src = _source(c, row["id"])
                _reconcile_children(c, cur_src, [], head_sha="", deleted=True)
                # S04: 원문이 사라졌으면 묶음 회신을 게시하지 않는다 — 생략 사유를 명시한다.
                # M12: 이미 준비(ready)·보류(dryrun)된 미전송 회신도 같은 TX 에서 종결한다(전송 시작분은 결과 확인 경로).
                if cur_src["reply_status"] in ("ready", "dryrun") or (cur_src["reply_status"] == "none" and any(
                        r["status"] in DECIDED for r in _latest_children(c, cur_src).values())):
                    c.execute(
                        """UPDATE relax_sources SET reply_status='skipped', reply_reason='source_deleted', updated_at=?
                           WHERE id=? AND reply_status IN ('none','ready','dryrun')""",
                        (db.now(), row["id"]),
                    )
            out["deleted_ids"].append(int(row["id"]))
    if out["changed_ids"] or out["deleted_ids"]:
        promote_queued(c, repo, pr)
    for sid in out["settle_ids"]:
        settle_source_reply(c, sid)
    return out


def _set_source_status(c, row, status: str, reason: str, *, body: str, comment: dict) -> None:
    with db.immediate_tx(c):
        body_sha = _sha256(body)
        revision = int(row["revision"]) + (1 if row["body_sha256"] != body_sha else 0)
        c.execute(
            """UPDATE relax_sources SET status=?, status_reason=?, body=?, body_sha256=?, revision=?,
                 remote_updated_at=COALESCE(NULLIF(?, ''), remote_updated_at),
                 infer_state=CASE WHEN infer_state='running' THEN infer_state ELSE 'none' END, updated_at=?
               WHERE id=?""",
            (status, reason, body, body_sha, revision,
             str(comment.get("updated_at") or comment.get("created_at") or ""), db.now(), row["id"]),
        )
        _reconcile_children(c, _source(c, row["id"]), [], head_sha="")


def transfer_to_token(c, repo: str, pr: int, comment_id: str, body: str) -> list[int]:
    """F12: 같은 원문이 유효 토큰 요청으로 바뀌면 소유권을 토큰으로 넘기고 결정 전 추정 자식을 철회한다.

    토큰 동기화 트랜잭션 안에서 상한 계산 *전에* 호출한다(철회된 추정 행이 토큰 상한을 차지하지 않는다)."""
    src = c.execute(
        "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
        (repo, pr, SOURCE_KIND_ISSUE, str(comment_id)),
    ).fetchone()
    if src is None:
        return []
    body_sha = _sha256(body)
    if src["status"] == "token_owned" and src["body_sha256"] == body_sha:
        return []
    revision = int(src["revision"]) + (1 if src["body_sha256"] != body_sha else 0)
    c.execute(
        """UPDATE relax_sources SET status='token_owned', status_reason='active_token', body=?, body_sha256=?,
             revision=?, infer_state=CASE WHEN infer_state='running' THEN infer_state ELSE 'none' END,
             infer_reason='token_owned', updated_at=? WHERE id=?""",
        (body, body_sha, revision, db.now(), src["id"]),
    )
    res = _reconcile_children(c, _source(c, src["id"]), [], head_sha="")
    ids = res["withdrawn"]
    if ids:
        c.execute(
            f"UPDATE pr_relax_requests SET invalid_reason='token_owned' WHERE id IN ({','.join('?' * len(ids))})",
            tuple(ids),
        )
    return ids


def _queue(c, src_id: int, revision: int, *, manual: bool) -> None:
    """Reserve a revision. A running claim keeps its lease — `_finish_owned` re-queues the newer revision (F07)."""
    c.execute(
        """UPDATE relax_sources SET infer_state='queued', infer_reason=NULL, manual=MAX(manual, ?), not_before=NULL,
             llm_started_at=NULL, error=NULL, updated_at=?
           WHERE id=? AND revision=? AND status='active' AND infer_state != 'running'""",
        (1 if manual else 0, db.now(), int(src_id), int(revision)),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Deterministic target resolution (M2) & sentence ranges (M3)
# ─────────────────────────────────────────────────────────────────────────────

def _eligible_finding(c, repo: str, pr: int, fp: str):
    row = c.execute("SELECT * FROM findings WHERE repo=? AND pr_number=? AND fp=?", (repo, pr, fp)).fetchone()
    if row is None:
        return None, "missing"
    if row["status"] not in ELIGIBLE_FINDING_STATUSES:
        return None, f"status:{row['status']}"
    if not db.is_my_post(row["comment_id"]):
        cid = str(row["comment_id"] or "")
        return None, ("foreign" if cid == "exists" else "unposted")
    return row, ""


def _sentence_bounds(masked: str, start: int, end: int) -> list[tuple[int, int]]:
    """M01: 문단을 문장 단위 범위로 나눈다(목록 번호 `3.` 같은 숫자 뒤 마침표는 경계가 아니다)."""
    out: list[tuple[int, int]] = []
    a = start
    for m in _SENT_END_RE.finditer(masked, start, end):
        out.append((a, m.end()))
        a = m.end()
    out.append((a, end))
    trimmed = []
    for x, y in out:
        while x < y and masked[x].isspace():
            x += 1
        while y > x and masked[y - 1].isspace():
            y -= 1
        if x < y:
            trimmed.append((x, y))
    return trimmed


def _segments(body: str, *, split_ids: frozenset[str] | set[str] = frozenset()) -> list[dict]:
    """Split the author's visible prose into list-item / paragraph segments (F04: one visible model).

    Each segment keeps exact original offsets and its visible runs; hidden spans (HTML comments, code,
    quotes) are never part of a run, so a quote can't cross them.
    M01: `split_ids` 의 문단(1차 분할 id)은 문장 단위로 다시 나눈다 — 한 문단에서 명시 대상이 바뀌는 경우.
    """
    text = body or ""
    hidden = _hidden_mask(text)
    masked = _masked(text, hidden)
    segs: list[dict] = []
    pos = 0
    cur: dict | None = None
    for line in masked.splitlines(keepends=True):
        start = pos
        pos += len(line)
        raw = line.rstrip("\r\n")
        if not raw.strip():
            cur = None
            continue
        lead = len(raw) - len(raw.lstrip())
        if cur is None or _LIST_ITEM_RE.match(raw):
            cur = {"start": start + lead, "end": start + len(raw.rstrip())}
            segs.append(cur)
        else:
            cur["end"] = start + len(raw.rstrip())
    pieces: list[dict] = []
    for i, s in enumerate(segs, 1):
        para = f"S{i}"
        if para in split_ids:
            for a, b in _sentence_bounds(masked, s["start"], s["end"]):
                pieces.append({"start": a, "end": b, "para": para, "split": True})
        else:
            pieces.append({"start": s["start"], "end": s["end"], "para": para, "split": False})
    for i, s in enumerate(pieces, 1):
        s["id"] = f"S{i}"
        s["text"] = masked[s["start"]:s["end"]]
        s["runs"] = [text[a:b] for a, b in _runs(text, hidden, s["start"], s["end"])]
    return [s for s in pieces if s["runs"]]


def _section_of(word: str) -> str:
    w = re.sub(r"\s+", "", word or "").casefold()
    if w in ("비차단", "권장보완"):
        return "non_blocking"
    if w == "nit":
        return "nit"
    return "blocking"


def _attribute(segments: list[dict], index: list[dict], renderer: str) -> dict:
    """F01: segment → index ords. 명시적인 섹션 번호는 섹션까지 일치해야 하고(doc 전역 번호 포함), 집합 표현은
    섹션 개수와 정확히 같을 때만 펼친다. 해석할 수 없는 번호·집합이 있는 문장은 `bad` 로 보류한다.

    M01: `groups` 는 문단 안의 명시 대상 묶음 수(개별 대상 + 집합 표현) — 2 이상이면 호출자가 문장 단위로 다시
    나눈다. 나눈 문장에 대상이 없으면 같은 문단의 앞 문장 대상을 잇고, 한 문장이 개별 대상 둘 이상을 부르면
    `shared`(귀속 겹침)로 표시해 그 문장만으로는 한 대상의 요청을 확정하지 않는다."""
    global_numbering = not renderer.endswith("hybrid")
    section_counts: dict[str, int] = {}
    for e in index:
        section_counts[e["section"]] = section_counts.get(e["section"], 0) + 1
    single_section = len(section_counts) == 1
    indexed_post_ids = {str(e.get("post_comment_id") or "") for e in index if e.get("post_comment_id")}
    seg_refs: dict[str, set[int]] = {}
    set_refs: dict[str, set[int]] = {}
    bad: set[str] = set()
    groups: dict[str, int] = {}
    shared: set[str] = set()
    prev: tuple[str, set[int]] = ("", set())

    def _blank(s: str, m) -> str:
        return s[:m.start()] + " " * (m.end() - m.start()) + s[m.end():]

    for seg in segments:
        plain = re.sub(r"[*`\[\]_]", " ", seg["text"])
        refs: set[int] = set()
        sets: set[int] = set()
        n_sets = 0
        consumed = plain
        for m in list(_SET_EXPR_RE.finditer(plain)):
            sec, n = _section_of(m.group(1)), int(m.group(2))
            if section_counts.get(sec) == n:
                sets |= {i for i, e in enumerate(index) if e["section"] == sec}
                n_sets += 1
            else:
                bad.add(seg["id"])
            consumed = _blank(consumed, m)
        if indexed_post_ids:
            for m in list(_FOREIGN_COMMENT_REF_RE.finditer(consumed)):
                if m.group(1) not in indexed_post_ids:
                    consumed = _blank(consumed, m)
        for m in list(_SECTION_NO_RE.finditer(consumed)):
            sec, n = _section_of(m.group(1)), int(m.group(2))
            hits = {i for i, e in enumerate(index) if e["display_no"] == n and e["section"] == sec}
            if hits:
                refs |= hits
            else:
                bad.add(seg["id"])
            consumed = _blank(consumed, m)
        for m in _BARE_NO_RE.finditer(consumed):
            n = int(m.group(1))
            hits = {i for i, e in enumerate(index)
                    if e["display_no"] == n and (global_numbering or single_section or e["section"] == "blocking")}
            if len(hits) == 1:
                refs |= hits
            else:
                bad.add(seg["id"])
        low = seg["text"].casefold()
        for i, e in enumerate(index):
            rule = str(e["fp"]).rsplit(":", 1)[-1].casefold()
            if len(rule) >= 6 and rule in low:
                refs.add(i)
        if not refs and not sets and seg["id"] not in bad:
            m_lead = _LEAD_LIST_NO_RE.match(consumed)
            if m_lead:
                n = int(m_lead.group(1))
                hits = {i for i, e in enumerate(index)
                        if e["display_no"] == n and (global_numbering or single_section or e["section"] == "blocking")}
                if len(hits) == 1:
                    refs |= hits
            else:
                m_sec = _SECTION_PREFIX_RE.match(consumed)
                if m_sec:
                    sec = _section_of(m_sec.group(1))
                    cands = [i for i, e in enumerate(index) if e["section"] == sec]
                    colon = seg["text"].find(":")
                    topic = seg["text"][:colon] if 0 < colon <= 80 else seg["text"]
                    code_tokens = [
                        tok for tok in (m.group(0).strip("`").strip().casefold()
                                        for m in _INLINE_CODE_RE.finditer(topic))
                        if len(tok) >= 4
                    ]
                    if code_tokens:
                        token_hits = {
                            i for i in cands
                            if any(
                                tok in f"{index[i].get('title') or ''} {index[i].get('fp') or ''} "
                                       f"{index[i].get('file') or ''}".casefold()
                                for tok in code_tokens
                            )
                        }
                        if len(token_hits) == 1:
                            refs |= token_hits
                    elif len(cands) == 1:
                        refs.add(cands[0])
        sid = seg["id"]
        groups[seg.get("para") or sid] = groups.get(seg.get("para") or sid, 0) + len(refs) + n_sets
        if seg.get("split") and sid not in bad and not refs and not sets and prev[0] == seg.get("para"):
            refs = set(prev[1])  # 같은 문단의 앞 문장 대상을 잇는다(이유·부연 문장)
        if len(refs) >= 2:
            shared.add(sid)
        seg_refs[sid] = set() if sid in bad else (refs | sets)
        set_refs[sid] = set() if sid in bad else sets
        prev = (seg.get("para") or "", refs if sid not in bad else set())
    return {"seg_refs": seg_refs, "set_refs": set_refs, "bad": bad, "groups": groups, "shared": shared}


def _pr_request_segments(segments: list[dict]) -> list[str]:
    """F03: PR 전체 요청 문장 — 인라인 코드 속 용어 인용은 요청이 아니다."""
    out = []
    for s in segments:
        prose = _INLINE_CODE_RE.sub(" ", " ".join(s["runs"]))
        if _PR_REQUEST_RE.search(prose):
            out.append(s["id"])
    return out


def _fallback_open_findings(c, repo: str, pr: int) -> list[dict]:
    """Return open findings posted by me for hierarchical fallback when deterministic attribution fails.

    Prefers all open `blocking` findings; if none exist, falls back to open `non_blocking` findings
    from the most recent posted review comment.
    """
    rows = c.execute(
        f"""SELECT id, fp, file, line, title, blocking_level, comment_id, updated_at
            FROM findings
            WHERE repo=? AND pr_number=? AND status IN ({','.join('?' * len(ELIGIBLE_FINDING_STATUSES))})
            ORDER BY id ASC""",
        (repo, pr, *ELIGIBLE_FINDING_STATUSES),
    ).fetchall()
    eligible = [r for r in rows if db.is_my_post(r["comment_id"])]
    if not eligible:
        return []
    blocking = [r for r in eligible if (r["blocking_level"] or "blocking") == "blocking"]
    if blocking:
        chosen = blocking
    else:
        non_blocking = [r for r in eligible if (r["blocking_level"] or "") != "blocking"]
        latest_cid = max((str(r["comment_id"] or "") for r in non_blocking), default="")
        same_post = [r for r in non_blocking if str(r["comment_id"] or "") == latest_cid] if latest_cid else non_blocking
        chosen = same_post or non_blocking
    out = []
    for idx, r in enumerate(chosen, 1):
        sec = r["blocking_level"] or "blocking"
        out.append({
            "finding_id": int(r["id"]),
            "fp": r["fp"],
            "section": sec if sec in SECTION_LABELS else "blocking",
            "display_no": idx,
            "post_comment_id": str(r["comment_id"] or ""),
            "title": r["title"] or "",
            "file": r["file"] or "",
            "line": r["line"] or "",
            "rule": str(r["fp"]).rsplit(":", 1)[-1],
            "finding_updated_at": r["updated_at"],
        })
    return out


def _apply_fallback_refs(c, ctx: dict, src, unattributed: list[str]) -> bool:
    """Populate `ctx['refs']` from open blocking findings when deterministic targeting held."""
    fb = _fallback_open_findings(c, ctx["repo"], ctx["pr"])
    if not fb:
        return False
    ctx["hold"] = ""
    ctx["finding_hold"] = ""
    for item in fb[:MAX_REFS]:
        ctx["refs"].append({
            "ref": "",
            "finding_id": item["finding_id"],
            "fp": item["fp"],
            "section": item["section"],
            "display_no": item["display_no"],
            "post_comment_id": item["post_comment_id"],
            "title": item["title"],
            "file": item["file"],
            "line": item["line"],
            "rule": item["rule"],
            "span_ids": list(unattributed),
            "set_span_ids": list(unattributed),
            "finding_updated_at": item["finding_updated_at"],
        })
    for item in fb[MAX_REFS:]:
        ctx["excluded"].append({
            "fp": item["fp"], "section": item["section"], "display_no": item["display_no"],
            "why": "ref_limit", "finding_id": item["finding_id"],
        })
    for n, r in enumerate(ctx["refs"], 1):
        r["ref"] = f"F{n}"
    return True


def resolve_context(c, src) -> dict:
    """M2/M3: link → posted index → fp → DB finding, plus per-ref author sentence ranges.

    F03: PR 전체 요청 문장은 finding 식별과 독립적으로 귀속한다 — finding 대상이 보류돼도 수신자가 확인된
    답글의 명시적 PR 요청은 `PR` ref 하나로 분류할 수 있다.
    """
    repo, pr = src["repo"], int(src["pr_number"])
    try:
        trig = json.loads(src["trigger_json"] or "{}")
    except ValueError:
        trig = {}
    body = src["body"] or ""
    ctx: dict[str, Any] = {
        "source_id": int(src["id"]), "repo": repo, "pr": pr, "kind": src["source_kind"],
        "comment_id": src["comment_id"], "revision": int(src["revision"]),
        "body_sha256": src["body_sha256"], "refs": [], "excluded": [], "pr_ref": False,
        "segments": [], "hold": "", "finding_hold": "", "renderer": "", "bad_segments": [],
    }
    index: list[dict] = []
    renderer = ""
    hold = ""
    post_ids = list(trig.get("my_links") or [])
    if post_ids:
        by_fp: dict[str, dict] = {}
        slot_owner: dict[tuple[str, int], str] = {}
        for pid in post_ids:
            rows = db.posted_index_for_comment(c, repo, pr, pid)
            for r in rows:
                r_renderer = str(r.get("renderer") or "")
                if renderer and r_renderer and r_renderer.endswith("hybrid") != renderer.endswith("hybrid"):
                    hold = "renderer_conflict"
                renderer = renderer or r_renderer
                key = (r["section"], int(r["display_no"]))
                if key in slot_owner and slot_owner[key] != r["fp"]:
                    hold = "number_conflict"
                slot_owner.setdefault(key, r["fp"])
                if r["fp"] not in by_fp:
                    by_fp[r["fp"]] = {"section": r["section"], "display_no": int(r["display_no"]),
                                      "fp": r["fp"], "post_comment_id": pid}
        index = list(by_fp.values())
        if not index:
            hold = hold or "no_posted_index"
    elif trig.get("my_mention"):
        rows = c.execute(
            "SELECT * FROM pr_posted_index WHERE repo=? AND pr_number=? AND posted=1 ORDER BY id",
            (repo, pr),
        ).fetchall()
        posts: dict[str, list[dict]] = {}
        for r in rows:
            posts.setdefault(r["post_key"], []).append(dict(r))
        open_posts = {
            k: v for k, v in posts.items()
            if any(_eligible_finding(c, repo, pr, e["fp"])[0] is not None for e in v)
        }
        if len(open_posts) != 1:
            hold = "mention_without_unique_post"
        else:
            entries = next(iter(open_posts.values()))
            renderer = str(entries[0].get("renderer") or "")
            low = visible_text(body).casefold()
            picked = []
            for e in entries:
                rule = str(e["fp"]).rsplit(":", 1)[-1]
                if len(rule) >= 6 and rule.casefold() in low:
                    picked.append(e)
            if not picked:
                f_rows = []
                for e in entries:
                    f, _why = _eligible_finding(c, repo, pr, e["fp"])
                    if f is not None and f["file"] and f["file"].casefold() in low:
                        f_rows.append(e)
                if len(f_rows) == 1:
                    picked = f_rows
            if not picked:
                hold = "mention_without_unique_target"
            index = [{"section": e["section"], "display_no": int(e["display_no"]), "fp": e["fp"],
                      "post_comment_id": e.get("comment_id") or ""} for e in picked]
    ctx["renderer"] = renderer
    if index and not hold:
        f_meta = {
            r["fp"]: (r["title"] or "", r["file"] or "")
            for r in c.execute("SELECT fp, title, file FROM findings WHERE repo=? AND pr_number=?", (repo, pr)).fetchall()
        }
        for e in index:
            title_v, file_v = f_meta.get(e["fp"], ("", ""))
            e.setdefault("title", title_v)
            e.setdefault("file", file_v)
    segments = _segments(body)
    attr = _attribute(segments, index if not hold else [], renderer or "hybrid")
    split_ids = {para for para, n in attr["groups"].items() if n >= 2}
    if split_ids:
        # M01: 한 문단에서 명시 대상이 바뀌면 문장 단위로 범위를 나눠 다시 귀속한다.
        segments = _segments(body, split_ids=split_ids)
        attr = _attribute(segments, index if not hold else [], renderer or "hybrid")
    ctx["segments"] = segments
    ctx["shared_span_ids"] = sorted(attr["shared"], key=lambda x: int(x[1:]))
    bad = attr["bad"]
    ctx["bad_segments"] = sorted(bad, key=lambda x: int(x[1:]))
    pr_ids = [sid for sid in _pr_request_segments(segments) if sid not in bad]
    ctx["pr_ref"] = bool(pr_ids)
    if pr_ids:
        ctx["pr_span_ids"] = pr_ids
    seg_refs, set_refs = attr["seg_refs"], attr["set_refs"]
    attributed_any = set().union(*seg_refs.values()) if seg_refs else set()
    # 대상을 특정하지 못한 문장은 대상이 하나뿐일 때만 그 대상의 범위로 쓴다(F01).
    unattributed = [s["id"] for s in segments
                    if not seg_refs.get(s["id"]) and s["id"] not in bad and s["id"] not in pr_ids]
    if bool(trig.get("unmentioned")) and _has_only_foreign_rule_slugs(c, repo, pr, body):
        ctx["finding_hold"] = "foreign_rule_target"
        if not ctx["pr_ref"]:
            ctx["hold"] = "foreign_rule_target"
        return ctx
    need_fallback = (
        hold in ("mention_without_unique_post", "mention_without_unique_target")
        or (bool(trig.get("unmentioned")) and not index)
    )
    if (need_fallback and unattributed
            and (bool(trig.get("unmentioned")) or bool(src["manual"]) or _has_relax_reply_signal(body))):
        if _apply_fallback_refs(c, ctx, src, unattributed):
            return ctx
    if hold:
        ctx["finding_hold"] = hold
        if not ctx["pr_ref"]:
            ctx["hold"] = hold
        return ctx
    for i, e in enumerate(index):
        f, why = _eligible_finding(c, repo, pr, e["fp"])
        if f is None:
            fid = c.execute("SELECT id FROM findings WHERE repo=? AND pr_number=? AND fp=?",
                            (repo, pr, e["fp"])).fetchone()
            ctx["excluded"].append({"fp": e["fp"], "section": e["section"], "display_no": e["display_no"],
                                    "why": why, "finding_id": int(fid["id"]) if fid else None})
            continue
        if i in attributed_any:
            span_ids = [s["id"] for s in segments if i in seg_refs.get(s["id"], set())]
        elif len(index) == 1:
            span_ids = list(unattributed)
        else:
            span_ids = []
        if not span_ids:
            ctx["excluded"].append({"fp": e["fp"], "section": e["section"], "display_no": e["display_no"],
                                    "why": "no_span", "finding_id": int(f["id"])})
            continue
        set_ids = [s["id"] for s in segments if i in set_refs.get(s["id"], set())]
        ctx["refs"].append({
            "ref": "", "finding_id": int(f["id"]), "fp": e["fp"], "section": e["section"],
            "display_no": int(e["display_no"]), "post_comment_id": e.get("post_comment_id") or "",
            "title": f["title"] or "", "file": f["file"] or "", "line": f["line"] or "",
            "rule": str(e["fp"]).rsplit(":", 1)[-1], "span_ids": span_ids, "set_span_ids": set_ids,
            "finding_updated_at": f["updated_at"],
        })
    for r in ctx["refs"][MAX_REFS:]:
        ctx["excluded"].append({"fp": r["fp"], "section": r["section"], "display_no": r["display_no"],
                                "why": "ref_limit", "finding_id": r["finding_id"]})
    ctx["refs"] = ctx["refs"][:MAX_REFS]
    for n, r in enumerate(ctx["refs"], 1):
        r["ref"] = f"F{n}"
    return ctx


# ─────────────────────────────────────────────────────────────────────────────
# Prompt & output contract (M3)
# ─────────────────────────────────────────────────────────────────────────────

def _prompt_template_text() -> str:
    return (Path(config.HERMES_HOME) / PROMPT_PATH).read_text(encoding="utf-8")


def _safe_field(text: Any, limit: int) -> str:
    """S02: 메타데이터도 본문과 같은 정책(비밀 제거 · 보이지 않는 문자 제거 · 길이 제한)으로 보낸다."""
    s = comment_digest.redact_secrets(str(text or ""))
    s = ghclient._RELAX_INVISIBLE_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()[:limit]


def _delivered_segments(ctx: dict) -> dict[str, list[str]]:
    """Redacted, clipped visible runs actually shown to the model (untrusted data)."""
    used: list[str] = []
    for r in ctx["refs"]:
        for sid in r["span_ids"]:
            if sid not in used:
                used.append(sid)
    for sid in ctx.get("pr_span_ids") or []:
        if sid not in used:
            used.append(sid)
    by_id = {s["id"]: s for s in ctx["segments"]}
    out: dict[str, list[str]] = {}
    budget = MAX_INPUT_CHARS
    for sid in sorted(used, key=lambda x: int(x[1:])):
        seg_budget = MAX_SEGMENT_CHARS
        runs: list[str] = []
        for run in by_id[sid]["runs"]:
            if budget <= 0 or seg_budget <= 0:
                break
            txt = comment_digest.redact_secrets(run)[:min(seg_budget, budget)]
            seg_budget -= len(txt)
            budget -= len(txt)
            runs.append(txt)
        if runs:
            out[sid] = runs
    return out


def _payload(ctx: dict, delivered: dict[str, list[str]]) -> dict:
    return {
        "contract_version": CONTRACT_VERSION,
        "allowed_refs": [
            {
                "ref": r["ref"],
                "section": SECTION_LABELS.get(r["section"], r["section"]),
                "display_no": r["display_no"],
                "rule": _safe_field(r["rule"], MAX_META_FIELD),
                "file": _safe_field(r["file"], MAX_META_FIELD),
                "title": comment_digest._sanitize_output_text(r["title"], MAX_META_FIELD),
                "sentence_ids": [sid for sid in r["span_ids"] if sid in delivered],
                "set_sentence_ids": [sid for sid in r["set_span_ids"] if sid in delivered],
            }
            for r in ctx["refs"]
        ],
        "pr_ref_allowed": bool(ctx["pr_ref"]),
        "pr_sentence_ids": [sid for sid in (ctx.get("pr_span_ids") or []) if sid in delivered],
        "finding_intents": sorted(FINDING_INTENTS),
        "pr_intents": sorted(PR_INTENTS),
        "reason_codes": sorted(relax.VALID_REASONS),
        "author_sentences": [{"id": sid, "text": RUN_SEPARATOR.join(runs)} for sid, runs in delivered.items()],
    }


def build_prompt(ctx: dict) -> str:
    """S02: 메타데이터를 포함한 전체 전달 예산(MAX_PAYLOAD_CHARS) 안에 들도록 뒤쪽 ref 부터 제외한다."""
    while True:
        delivered = _delivered_segments(ctx)
        payload = _payload(ctx, delivered)
        safe = json.dumps(payload, ensure_ascii=False, indent=2).replace("<", "\\u003c").replace(">", "\\u003e")
        if len(safe) <= MAX_PAYLOAD_CHARS or not ctx["refs"]:
            break
        r = ctx["refs"].pop()
        ctx["excluded"].append({"fp": r["fp"], "section": r["section"], "display_no": r["display_no"],
                                "why": "input_budget", "finding_id": r["finding_id"]})
    ctx["delivered"] = delivered
    return _prompt_template_text().replace("__RELAX_INFER_INPUT_JSON__", safe)


def _quote_located(quote: str, span_ids: list[str], ctx: dict) -> bool:
    """F04: 인용은 한 가시 구간(run) 안의 정확히 같은 연속 범위여야 하고, 모델에 전달된(잘린·마스킹된) 그 구간에도
    같은 위치로 있어야 한다. 가려진 구간·코드·HTML 주석·잘림 경계를 넘으면 False."""
    q = _norm_quote(quote)
    if len(q) < 4:
        return False
    by_id = {s["id"]: s for s in ctx["segments"]}
    delivered = ctx.get("delivered") or {}
    for sid in span_ids:
        seg = by_id.get(sid)
        shown = delivered.get(sid) or []
        if not seg:
            continue
        for k, run in enumerate(seg["runs"]):
            if k >= len(shown):
                break
            orig_n, shown_n = _norm_quote(run), _norm_quote(shown[k])
            pos_o, pos_s = orig_n.find(q), shown_n.find(q)
            if pos_o >= 0 and pos_o == pos_s:
                return True
    return False


def validate_output(raw: Any, ctx: dict) -> dict:
    """M3: strict server-side contract check. Returns {'per_ref': {ref: result}, 'source_flags': [...]}.

    S02: 모든 intent 에 같은 형식 계약(reason_code·confidence·quote)을 먼저 검사하고, 그다음에 비실행 여부를 정한다.
    """
    per_ref: dict[str, dict] = {}
    flags: list[str] = []
    refs = {r["ref"]: r for r in ctx["refs"]}
    allowed = set(refs) | ({"PR"} if ctx.get("pr_ref") else set())
    if not isinstance(raw, dict) or str(raw.get("contract_version") or "") != CONTRACT_VERSION \
            or not isinstance(raw.get("results"), list):
        return {"per_ref": {}, "source_flags": ["contract_invalid"]}
    by_id = {s["id"]: s for s in ctx["segments"]}
    seen: dict[str, int] = {}
    items: list[dict] = []
    for item in raw["results"]:
        if not isinstance(item, dict):
            flags.append("bad_item")
            continue
        ref = str(item.get("ref") or "")
        if ref not in allowed:
            flags.append("unknown_ref")
            continue
        seen[ref] = seen.get(ref, 0) + 1
        items.append(item)
    for item in items:
        ref = str(item.get("ref"))
        is_pr = ref == "PR"
        res: dict[str, Any] = {"ref": ref, "state": "", "error": "", "intent": "", "reason_code": None,
                               "quote": "", "confidence": None}
        if not is_pr:
            res["finding_id"] = refs[ref]["finding_id"]
        if seen[ref] > 1:
            res.update(state="needs_classification", error="duplicate_ref")
            per_ref[ref] = res
            continue
        intent = str(item.get("intent") or "")
        res["intent"] = intent
        if intent not in (PR_INTENTS if is_pr else FINDING_INTENTS):
            res.update(state="needs_classification", error="bad_intent")
            per_ref[ref] = res
            continue
        actionable = intent in (ACTIONABLE_PR_INTENTS if is_pr else ACTIONABLE_FINDING_INTENTS)
        reason = item.get("reason_code")
        if reason is not None and (not isinstance(reason, str) or reason not in relax.VALID_REASONS
                                   or intent not in ACTIONABLE_FINDING_INTENTS):
            res.update(state="needs_classification", error="bad_reason_code")
            per_ref[ref] = res
            continue
        res["reason_code"] = reason
        conf = item.get("confidence")
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(float(conf)) \
                or not (0.0 <= float(conf) <= 1.0):
            res.update(state="needs_classification", error="bad_confidence")
            per_ref[ref] = res
            continue
        res["confidence"] = float(conf)
        quote = item.get("quote")
        if not isinstance(quote, str) or len(quote) > MAX_QUOTE_CHARS:
            res.update(state="needs_classification", error="bad_quote")
            per_ref[ref] = res
            continue
        if not quote.strip():
            # M07: 근거 원문 없는 판정(불확실한 none 포함)은 분류 확인으로 보낸다 — 기존 요청을 철회하지 않는다.
            res.update(state="needs_classification", error="no_evidence")
            per_ref[ref] = res
            continue
        res["quote"] = quote.strip()
        span_ids = (ctx.get("pr_span_ids") or []) if is_pr else refs[ref]["span_ids"]
        shared = set() if is_pr else set(ctx.get("shared_span_ids") or [])
        if not _quote_located(res["quote"], [sid for sid in span_ids if sid not in shared], ctx):
            # M01: 여러 대상을 함께 부른 문장만으로는 한 대상의 요청을 확정하지 않는다(귀속 겹침 → 보류).
            located = bool(shared) and _quote_located(res["quote"], span_ids, ctx)
            res.update(state="needs_classification", error="ambiguous_target" if located else "quote_out_of_span")
            per_ref[ref] = res
            continue
        if not actionable:
            # 질문·수정 완료 보고·요청 아님 — 요청 행을 만들지 않는다(0행).
            res["state"] = "no_request"
            per_ref[ref] = res
            continue
        res["state"] = "ok"
        per_ref[ref] = res
    # Quote reuse across refs is only allowed for a set expression that covers exactly those refs.
    groups: dict[str, list[str]] = {}
    for ref, res in per_ref.items():
        if res["state"] == "ok":
            groups.setdefault(_norm_quote(res["quote"]), []).append(ref)
    for qn, members in groups.items():
        if len(members) < 2:
            continue
        ok = False
        if "PR" not in members:
            common = None
            for ref in members:
                sids = set(refs[ref]["set_span_ids"])
                common = sids if common is None else (common & sids)
            ok = bool(common) and _quote_located(qn, sorted(common), ctx)
        if not ok:
            for ref in members:
                per_ref[ref].update(state="needs_classification", error="quote_reuse")
    for ref, res in per_ref.items():
        if res["state"] == "ok" and res["confidence"] < CONF_THRESHOLD:
            res["state"] = "low_confidence"
    return {"per_ref": per_ref, "source_flags": sorted(set(flags))}


# ─────────────────────────────────────────────────────────────────────────────
# Child reconciliation (M4/M5)
# ─────────────────────────────────────────────────────────────────────────────

def _pending_count(c, repo: str, pr: int) -> int:
    return int(c.execute(
        "SELECT COUNT(*) n FROM pr_relax_requests WHERE repo=? AND pr_number=? AND status='pending_manual'",
        (repo, pr),
    ).fetchone()["n"])


def _latest_children(c, src) -> dict[str, Any]:
    rows = c.execute(
        """SELECT * FROM pr_relax_requests
           WHERE repo=? AND pr_number=? AND origin='inferred' AND origin_kind=? AND origin_comment_id=?
           ORDER BY revision DESC, id DESC""",
        (src["repo"], src["pr_number"], src["source_kind"], src["comment_id"]),
    ).fetchall()
    out: dict[str, Any] = {}
    for r in rows:
        out.setdefault(r["source_comment_id"], r)
    return out


def desired_children(ctx: dict, validated: dict) -> list[dict]:
    out: list[dict] = []
    refs = {r["ref"]: r for r in ctx["refs"]}
    for ref, res in validated.get("per_ref", {}).items():
        state = res.get("state")
        if state in ("no_request", ""):
            continue
        is_pr = ref == "PR"
        r = None if is_pr else refs.get(ref)
        status_class = {"ok": "pending", "low_confidence": "low_confidence",
                        "needs_classification": "needs_classification"}[state]
        intent = res.get("intent") or ""
        if status_class == "pending":
            action = intent
        else:
            ok_set = ACTIONABLE_PR_INTENTS if is_pr else ACTIONABLE_FINDING_INTENTS
            action = intent if intent in ok_set else "none"
        out.append({
            "key": child_key(ctx["kind"], ctx["comment_id"], None if is_pr else r["finding_id"]),
            "scope": "pr" if is_pr else "finding",
            "finding_id": None if is_pr else r["finding_id"],
            "finding_version": None if is_pr else r.get("finding_updated_at"),
            "file": "" if is_pr else r["file"],
            "rule": "" if is_pr else r["rule"],
            "ref": ref,
            "requested_action": action,
            "reason_code": res.get("reason_code") or "",
            "quote": res.get("quote") or "",
            "confidence": res.get("confidence"),
            "status_class": status_class,
            "invalid_reason": res.get("error") or None,
        })
    return out


def determinable_keys(ctx: dict, validated: dict, existing: dict | None = None) -> set[str]:
    """F09: 집합 차이를 적용해도 되는 자식 키 — 유효하게 분류한 ref(요청/비요청)와, 새 본문에서 결정론적으로
    대상이 사라진 finding(문장 없음·대상 종료)만. 출력 누락·계약 위반·예산 제외 ref 는 기존 행을 건드리지 않는다.

    M06: `existing`(기존 자식) 중 새 본문의 명시 대상 목록(refs·excluded)에 아예 없는 finding 은 대상이 교체된
    것이므로 확정 가능하다. 대상 식별이 보류된 경우(finding_hold)는 교체로 보지 않는다."""
    keys: set[str] = set()
    refs = {r["ref"]: r for r in ctx["refs"]}
    for ref, res in validated.get("per_ref", {}).items():
        if res.get("state") not in ("ok", "low_confidence", "no_request"):
            continue
        fid = None if ref == "PR" else refs[ref]["finding_id"]
        keys.add(child_key(ctx["kind"], ctx["comment_id"], fid))
    for ex in ctx.get("excluded") or []:
        if ex.get("why") in ("no_span",) or str(ex.get("why") or "").startswith("status:") \
                or ex.get("why") in ("missing", "foreign", "unposted"):
            if ex.get("finding_id") is not None:
                keys.add(child_key(ctx["kind"], ctx["comment_id"], ex["finding_id"]))
    if not ctx.get("pr_ref"):
        keys.add(child_key(ctx["kind"], ctx["comment_id"], None))
    if existing and not ctx.get("finding_hold") and not ctx.get("hold"):
        targeted = {int(r["finding_id"]) for r in ctx["refs"]}
        targeted |= {int(ex["finding_id"]) for ex in ctx.get("excluded") or [] if ex.get("finding_id") is not None}
        for key, row in existing.items():
            if row["finding_id"] is not None and int(row["finding_id"]) not in targeted:
                keys.add(key)
    return keys


def _same_content(row, d: dict) -> bool:
    cls_of = {"pending_manual": "pending", "queued": "pending"}
    row_cls = cls_of.get(row["status"], row["status"])
    return (
        row_cls == d["status_class"]
        and (row["requested_action"] or "") == d["requested_action"]
        and (row["reason_code"] or "") == (d["reason_code"] or "")
        and (row["quote"] or "") == d["quote"]
        and (row["confidence"] if row["confidence"] is not None else -1.0)
        == (d["confidence"] if d["confidence"] is not None else -1.0)
    )


def _reconcile_children(c, src, desired: list[dict], *, head_sha: str, deleted: bool = False,
                        determinable: set[str] | None = None) -> dict:
    """M4: one-transaction set difference (call inside an active immediate_tx).

    `determinable=None` 은 결정론 경로(트리거 소멸·권한 상실·삭제)로 모든 결정 전 자식에 차이를 적용한다.
    분류 결과 경로에서는 확정 가능한 키에만 적용한다(F09).
    """
    repo, pr = src["repo"], int(src["pr_number"])
    ts = db.now()
    existing = _latest_children(c, src)
    want = {d["key"]: d for d in desired}
    res = {"created": [], "withdrawn": [], "superseded": [], "kept": [], "edited_after_decision": []}
    for key, row in existing.items():
        st = row["status"]
        if st in DECIDED:
            if deleted or int(row["source_revision"] or 0) < int(src["revision"]):
                if not row["edited_after_decision"]:
                    c.execute("UPDATE pr_relax_requests SET edited_after_decision=1, updated_at=? WHERE id=?",
                              (ts, row["id"]))
                    res["edited_after_decision"].append(int(row["id"]))
            want.pop(key, None)  # 결정 보존 — 같은 답글로 다시 요청하지 않는다(새 독립 답변에서만 재요청)
            continue
        if st in UNDECIDED:
            d = want.get(key)
            if d is None:
                if determinable is not None and key not in determinable:
                    continue  # 확정할 수 없는 ref — 기존 행 보존(소스 revision 불일치로 수락은 막힌다)
                c.execute(
                    "UPDATE pr_relax_requests SET status='withdrawn', invalid_reason=?, updated_at=? WHERE id=?",
                    ("comment_deleted" if deleted else "source_revised", ts, row["id"]),
                )
                res["withdrawn"].append(int(row["id"]))
                continue
            if d["status_class"] == "needs_classification" and key not in (determinable or set()):
                want.pop(key)  # 계약 위반으로 기존 판단을 덮지 않는다(F09)
                continue
            if _same_content(row, d):
                c.execute(
                    """UPDATE pr_relax_requests SET source_revision=?, body_sha256=?, request_head_sha=?,
                         finding_version=?, comment_updated_at=?, updated_at=? WHERE id=?""",
                    (int(src["revision"]), src["body_sha256"], head_sha or row["request_head_sha"],
                     d.get("finding_version"), src["remote_updated_at"] or "", ts, row["id"]),
                )
                res["kept"].append(int(row["id"]))
                want.pop(key)
                continue
            c.execute("UPDATE pr_relax_requests SET status='superseded', updated_at=? WHERE id=?", (ts, row["id"]))
            res["superseded"].append(int(row["id"]))
            d["_revision"] = int(row["revision"]) + 1
            d["_attempt"] = int(row["attempt_no"])
            continue
        # withdrawn/superseded/invalid: 다시 나타나면 다음 revision 으로
        if key in want:
            want[key]["_revision"] = int(row["revision"]) + 1
            want[key]["_attempt"] = int(row["attempt_no"])
    if deleted:
        return res
    for d in desired:
        if d["key"] not in want:
            continue
        attempt = d.get("_attempt")
        if attempt is None:
            if d["scope"] == "pr":
                cnt = c.execute(
                    """SELECT COUNT(DISTINCT origin_comment_id) n FROM pr_relax_requests
                       WHERE repo=? AND pr_number=? AND origin='inferred' AND origin_kind=? AND scope='pr'
                         AND origin_comment_id != ?""",
                    (repo, pr, src["source_kind"], src["comment_id"]),
                ).fetchone()["n"]
            else:
                cnt = c.execute(
                    """SELECT COUNT(DISTINCT origin_comment_id) n FROM pr_relax_requests
                       WHERE repo=? AND pr_number=? AND origin='inferred' AND origin_kind=? AND finding_id=?
                         AND origin_comment_id != ?""",
                    (repo, pr, src["source_kind"], d["finding_id"], src["comment_id"]),
                ).fetchone()["n"]
            attempt = int(cnt) + 1
        if d["status_class"] == "pending":
            status = "pending_manual" if _pending_count(c, repo, pr) < relax.MAX_PENDING_PER_PR else "queued"
        else:
            status = d["status_class"]
        cur = c.execute(
            """INSERT INTO pr_relax_requests(
                 repo, pr_number, request_id, source_comment_id, revision,
                 source_comment_url, body_sha256, comment_updated_at,
                 requester_id, requester_login, requester_role, assignees_snapshot,
                 target_login, scope, requested_action, target_file, rule,
                 finding_id, target_status, reason_code, evidence_text,
                 request_head_sha, attempt_no, status, invalid_reason,
                 reply_status, created_at, updated_at,
                 origin, origin_comment_id, origin_kind, quote, confidence, source_revision, finding_version
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                repo, pr,
                f"inf:{src['comment_id']}:" + (f"f{d['finding_id']}" if d["finding_id"] is not None else "pr"),
                d["key"], int(d.get("_revision") or 1),
                src["comment_url"] or "", src["body_sha256"], src["remote_updated_at"] or "",
                src["author_id"] or "", src["author_login"] or "", src["author_role"] or "author", "[]",
                _target_login(src), d["scope"], d["requested_action"],
                d["file"] or None, d["rule"] or None,
                d["finding_id"], "matched", d["reason_code"] or "", d["quote"] or "",
                head_sha or None, int(attempt), status, d.get("invalid_reason"),
                "none", ts, ts,
                "inferred", src["comment_id"], src["source_kind"], d["quote"] or "",
                d["confidence"], int(src["revision"]), d.get("finding_version"),
            ),
        )
        res["created"].append(int(cur.lastrowid))
    return res


def _target_login(src) -> str:
    try:
        trig = json.loads(src["trigger_json"] or "{}")
    except (TypeError, ValueError):
        trig = {}
    return str((trig or {}).get("to") or "") or "*"


def promote_queued(c, repo: str, pr: int) -> list[int]:
    """M5: promote capped `queued` inferred rows into free pending slots — 0 LLM calls."""
    promoted: list[int] = []
    closed: list[int] = []
    with db.immediate_tx(c):
        free = relax.MAX_PENDING_PER_PR - _pending_count(c, repo, pr)
        rows = c.execute(
            """SELECT * FROM pr_relax_requests WHERE repo=? AND pr_number=? AND origin='inferred'
                 AND status='queued' ORDER BY id""",
            (repo, pr),
        ).fetchall()
        ts = db.now()
        for r in rows:
            if r["scope"] == "finding":
                f = c.execute("SELECT status, comment_id FROM findings WHERE id=?", (r["finding_id"],)).fetchone()
                if not f or f["status"] not in ELIGIBLE_FINDING_STATUSES or not db.is_my_post(f["comment_id"]):
                    c.execute(
                        "UPDATE pr_relax_requests SET status='withdrawn', invalid_reason='target_closed', updated_at=? WHERE id=?",
                        (ts, r["id"]),
                    )
                    closed.append(int(r["id"]))
                    continue
            if free <= 0:
                continue
            cas = c.execute(
                "UPDATE pr_relax_requests SET status='pending_manual', updated_at=? WHERE id=? AND status='queued'",
                (ts, r["id"]),
            )
            if cas.rowcount == 1:
                promoted.append(int(r["id"]))
                free -= 1
    if closed:
        settle_sources_for_requests(c, closed)
    return promoted


def promote_low_confidence(c, request_id: int) -> dict:
    """Explicitly promote a single `low_confidence` inferred request to `pending_manual` for operator review."""
    with db.immediate_tx(c):
        row = c.execute(
            "SELECT * FROM pr_relax_requests WHERE id=? AND origin='inferred'",
            (int(request_id),),
        ).fetchone()
        if row is None:
            return {"ok": False, "reason": "not_found"}
        if row["status"] != "low_confidence":
            return {"ok": False, "reason": "not_low_confidence", "status": row["status"]}
        ts = db.now()
        if row["scope"] == "finding":
            f = c.execute("SELECT status, comment_id FROM findings WHERE id=?", (row["finding_id"],)).fetchone()
            if not f or f["status"] not in ELIGIBLE_FINDING_STATUSES or not db.is_my_post(f["comment_id"]):
                c.execute(
                    "UPDATE pr_relax_requests SET status='withdrawn', invalid_reason='target_closed', updated_at=? WHERE id=?",
                    (ts, row["id"]),
                )
                return {"ok": False, "reason": "target_closed"}
        if _pending_count(c, row["repo"], int(row["pr_number"])) >= relax.MAX_PENDING_PER_PR:
            return {"ok": False, "reason": "pending_cap_reached"}
        cas = c.execute(
            "UPDATE pr_relax_requests SET status='pending_manual', updated_at=? WHERE id=? AND status='low_confidence'",
            (ts, row["id"]),
        )
        if cas.rowcount != 1:
            return {"ok": False, "reason": "state_changed"}
    return {"ok": True, "request_id": int(request_id), "status": "pending_manual"}


def ignore_source(c, source_id: int) -> dict:
    """Locally ignore an author reply source and withdraw its undecided inferred requests (0 GitHub comments)."""
    with db.immediate_tx(c):
        row = _source(c, int(source_id))
        if row is None:
            return {"ok": False, "reason": "not_found"}
        if row["status"] == "ignored":
            return {"ok": True, "source_id": int(source_id), "status": "ignored", "withdrawn": []}
        if row["infer_state"] == "running":
            _stop_process(row["runner_pid"], int(source_id))
        ts = db.now()
        c.execute(
            """UPDATE relax_sources
               SET status='ignored', status_reason='operator_ignored',
                   infer_state='none', infer_reason='operator_ignored',
                   run_token=NULL, lease_until=NULL, runner_pid=NULL, updated_at=?
               WHERE id=?""",
            (ts, int(source_id)),
        )
        recon = _reconcile_children(c, _source(c, int(source_id)), [], head_sha="")
        ids = recon["withdrawn"]
        if ids:
            c.execute(
                f"UPDATE pr_relax_requests SET invalid_reason='operator_ignored'"
                f" WHERE id IN ({','.join('?' * len(ids))})",
                tuple(ids),
            )
    promote_queued(c, row["repo"], int(row["pr_number"]))
    settle_source_reply(c, int(source_id))
    return {"ok": True, "source_id": int(source_id), "status": "ignored", "withdrawn": ids}


def restore_source(c, source_id: int, *, spawn: bool = True) -> dict:
    """Restore a locally ignored author reply source and re-queue it for interpretation."""
    with db.immediate_tx(c):
        row = _source(c, int(source_id))
        if row is None:
            return {"ok": False, "reason": "not_found"}
        if row["status"] != "ignored":
            return {"ok": False, "reason": "not_ignored", "status": row["status"]}
        ts = db.now()
        cas = c.execute(
            """UPDATE relax_sources
               SET status='active', status_reason=NULL,
                   infer_state='queued', infer_reason=NULL,
                   manual=1, not_before=NULL, llm_started_at=NULL, error=NULL, updated_at=?
               WHERE id=? AND status='ignored'""",
            (ts, int(source_id)),
        )
        if cas.rowcount != 1:
            return {"ok": False, "reason": "state_changed"}
    started = dispatch_queued(c, spawn=spawn)
    return {"ok": True, "source_id": int(source_id), "status": "active", "started": int(source_id) in started}


def _notify_source_once(c, src) -> None:
    """M5: one notification per original comment (edits don't re-notify)."""
    if src["notified_revision"] is not None:
        return
    has_pending = c.execute(
        """SELECT 1 FROM pr_relax_requests WHERE origin='inferred' AND origin_kind=? AND origin_comment_id=?
             AND repo=? AND pr_number=? AND status IN ('pending_manual','queued') LIMIT 1""",
        (src["source_kind"], src["comment_id"], src["repo"], src["pr_number"]),
    ).fetchone()
    if not has_pending:
        return
    cas = c.execute(
        "UPDATE relax_sources SET notified_revision=? WHERE id=? AND notified_revision IS NULL",
        (int(src["revision"]), src["id"]),
    )
    if cas.rowcount != 1:
        return
    try:
        port = int(CFG.get("dashboard_port", 8788))
        notify.send(
            "Lookout · 추정 완화 요청",
            f"{src['repo']} #{src['pr_number']} 작성자 답글에서 완화 요청을 추정했습니다.",
            subtitle="대시보드에서 원문 인용과 요청 의도 분류를 확인하고 수락/거절하세요",
            group=f"lookout-relax-{src['repo']}-{src['pr_number']}",
            open_url=f"http://127.0.0.1:{port}",
        )
    except Exception:  # noqa: BLE001
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Dispatch & worker (M8)
# ─────────────────────────────────────────────────────────────────────────────

def _pid_is_worker(pid: int | None, src_id: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        proc = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="],
                              capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(re.search(rf"-m\s+src\.relax_infer\s+--id\s+{int(src_id)}(?:\s|$)", proc.stdout or ""))


def _stop_process(pid: int | None, src_id: int) -> None:
    if not _pid_is_worker(pid, src_id):
        return
    try:
        os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def _owned_current(row, token: str) -> bool:
    """F07/F08: this claim still owns the lease and the source is still the revision it claimed."""
    return bool(
        row is not None and row["infer_state"] == "running" and (row["run_token"] or "") == (token or "")
        and row["status"] == "active" and row["run_revision"] is not None
        and int(row["revision"]) == int(row["run_revision"])
        and (row["body_sha256"] or "") == (row["run_body_sha256"] or "")
    )


def _finish_owned(c, src_id: int, token: str | None, state: str, reason: str, *, result: dict | None = None,
                  error: str = "", not_before: float | None = None) -> bool:
    """F07: finish only the revision this claim owns. A newer active revision observed meanwhile goes back to
    `queued` (it was never called); a source that stopped being active goes to `none`."""
    ts = db.now()
    requeue = "status='active' AND run_revision IS NOT NULL AND revision != run_revision"
    cur = c.execute(
        f"""UPDATE relax_sources SET
              infer_state = CASE WHEN {requeue} THEN 'queued' WHEN status != 'active' THEN 'none' ELSE ? END,
              infer_reason = CASE WHEN {requeue} THEN 'new_revision' ELSE ? END,
              infer_revision = COALESCE(run_revision, revision),
              result_json = COALESCE(?, result_json),
              error = ?,
              not_before = CASE WHEN {requeue} THEN NULL ELSE ? END,
              llm_started_at = CASE WHEN {requeue} OR ?='queued' THEN NULL ELSE llm_started_at END,
              run_token = NULL, lease_until = NULL, runner_pid = NULL, updated_at = ?
            WHERE id=? AND run_token IS ? AND infer_state='running'""",
        (state, reason or None, json.dumps(result, ensure_ascii=False) if result is not None else None,
         (error or "")[:300] or None, not_before, state, ts, int(src_id), token),
    )
    return cur.rowcount == 1


def recover_orphans(c) -> int:
    """Dead or lease-expired workers: pre-call → re-queue; after the LLM call started → `unknown` (no auto re-issue).
    A newer revision recorded during the dead run is re-queued (it was never called)."""
    now = db.now()
    n = 0
    for row in c.execute("SELECT * FROM relax_sources WHERE infer_state='running'").fetchall():
        expired = row["lease_until"] is not None and float(row["lease_until"]) < now
        pid = row["runner_pid"]
        age = now - float(row["updated_at"] or now)
        dead = (pid is not None and not _pid_is_worker(pid, row["id"])) or (pid is None and age > _STARTUP_GRACE_SECONDS)
        if not (expired or dead):
            continue
        _stop_process(pid, row["id"])
        if row["llm_started_at"]:
            ok = _finish_owned(c, row["id"], row["run_token"], "unknown", "worker_lost_after_call")
        else:
            ok = _finish_owned(c, row["id"], row["run_token"], "queued", "worker_lost_before_call",
                               not_before=now + PRECALL_RETRY_SEC)
        n += 1 if ok else 0
    return n


def _resolve_engine(c, repo: str) -> tuple[str, str, str] | None:
    """Stage SWRR is consumed exactly once here (dispatch time), `relax_infer` routes as light."""
    repo_policy = profiles.policy_for_repo(repo)
    avail = engines.availability()
    slot = engines.auto_stage_slot(
        c, "relax_infer", repo_policy=repo_policy, availability_fn=lambda: avail, model_axis="light",
    )
    candidates = []
    if slot:
        candidates.append(slot)
    else:
        eng = engines.default_engine(c)
        if eng in engines.ENGINES and avail.get(eng, {}).get("ready"):
            spec = engines.resolve_auto_slot(c, eng, model_axis="light")
            if spec:
                candidates.append({"slot": "relax_infer", **spec})
    for spec in candidates:
        eng = spec["engine"]
        model = engines.effective_model(eng, spec.get("model") or "")
        slot_cfg = {**spec, "engine": eng, "model": model, "effort": str(spec.get("effort") or ""),
                    "require_verified_model": True}
        slot_cfg.pop("fallback", None)
        try:
            res = guidelines.resolve_slot_model(slot_cfg, explicit_engine=eng, repo_policy=repo_policy,
                                                availability_fn=lambda: avail)
            eff = res["resolved"]
            return str(eff["engine"]), str(eff.get("model") or ""), str(eff.get("effort") or "")
        except (guidelines.ModelUnavailableError, guidelines.GuidelineError, OSError, ValueError, KeyError,
                subprocess.TimeoutExpired):
            continue
    return None


def _running_count(c) -> int:
    return int(c.execute("SELECT COUNT(*) n FROM relax_sources WHERE infer_state='running'").fetchone()["n"])


def dispatch_queued(c, *, spawn: bool = True, publish_replies: bool = True) -> list[int]:
    """Claim `queued` sources atomically and spawn workers, honoring `max_concurrent_relax_infer` across processes."""
    recover_orphans(c)
    started: list[int] = []
    now = db.now()
    rows = c.execute(
        """SELECT * FROM relax_sources WHERE infer_state='queued' AND status='active'
             AND (not_before IS NULL OR not_before <= ?)
           ORDER BY COALESCE(remote_created_at, '') DESC, id DESC""",
        (now,),
    ).fetchall()
    for row in rows:
        if _running_count(c) >= settings.effective(c, "max_concurrent_relax_infer"):
            break
        ctx = resolve_context(c, row)
        if ctx["hold"] or (not ctx["refs"] and not ctx["pr_ref"]):
            # 결정론 단계에서 끝난다 — 엔진·SWRR·LLM 0회. 대상이 없어진 결정 전 자식은 정리한다.
            reason = ctx["hold"] or "no_eligible_targets"
            with db.immediate_tx(c):
                cur = c.execute(
                    """UPDATE relax_sources SET infer_state='done', infer_reason=?, infer_revision=revision,
                         result_json=?, updated_at=? WHERE id=? AND infer_state='queued' AND status='active'
                         AND revision=?""",
                    (reason, json.dumps({"hold": ctx["hold"], "excluded": ctx["excluded"]}, ensure_ascii=False),
                     db.now(), row["id"], row["revision"]),
                )
                if cur.rowcount == 1 and not ctx["hold"]:
                    _reconcile_children(c, _source(c, row["id"]), [], head_sha="")
            settle_source_reply(c, int(row["id"]))
            continue
        token = uuid.uuid4().hex
        lease = float(CFG.get("relax_infer_lease_seconds", 600))
        with db.immediate_tx(c):
            if _running_count(c) >= settings.effective(c, "max_concurrent_relax_infer"):
                break
            cas = c.execute(
                """UPDATE relax_sources SET infer_state='running', run_token=?, run_revision=revision,
                     run_body_sha256=body_sha256, run_head_sha=NULL, lease_until=?, runner_pid=NULL,
                     llm_started_at=NULL, attempts=attempts+1, updated_at=?
                   WHERE id=? AND infer_state='queued' AND status='active' AND revision=?""",
                (token, db.now() + lease, db.now(), row["id"], row["revision"]),
            )
            if cas.rowcount != 1:
                continue
        resolved = _resolve_engine(c, row["repo"])
        if not resolved:
            _finish_owned(c, row["id"], token, "queued", "no_engine", not_before=db.now() + NO_ENGINE_BACKOFF_SEC)
            continue
        eng, model, effort = resolved
        c.execute("UPDATE relax_sources SET engine=?, model=?, effort=? WHERE id=? AND run_token=?",
                  (eng, model, effort, row["id"], token))
        if not spawn:
            started.append(int(row["id"]))
            continue
        # F08: 엔진 준비가 길어지는 사이 회수·재claim 됐으면 이 dispatcher 는 spawn 하지 않는다.
        own = c.execute(
            "SELECT 1 FROM relax_sources WHERE id=? AND run_token=? AND infer_state='running'",
            (row["id"], token),
        ).fetchone()
        if own is None:
            continue
        try:
            child = subprocess.Popen(
                [sys.executable, "-m", "src.relax_infer", "--id", str(row["id"]),
                 "--token", token, "--revision", str(int(row["revision"]))],
                cwd=config.HERMES_HOME, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            _finish_owned(c, row["id"], token, "queued", "launch_failed", not_before=db.now() + PRECALL_RETRY_SEC)
            continue
        c.execute(
            "UPDATE relax_sources SET runner_pid=? WHERE id=? AND run_token=? AND infer_state='running' AND runner_pid IS NULL",
            (child.pid, row["id"], token),
        )
        started.append(int(row["id"]))
    if publish_replies:
        flush_ready_replies(c)
    return started


def verify_remote_source(src) -> dict:
    """F05: 저장·수락 직전 원격 상태 재확인 — PR OPEN, 원문 댓글 생존·본문 해시 일치, 불변 작성자 ID, 현재 권한.

    M02: head 가 비어 있으면 확인 불가로 실패한다. M03: 현재 로그인을 확인하지 못하거나 소스의 수신 계정과
    다르면 실패한다 — 다른 계정으로 바뀐 뒤 옛 수신 요청을 적용하지 않는다(요청 행 수신 계정은 호출자가 대조).
    gh 실패는 예외로 올린다(호출자가 호출 전/후 의미에 맞게 처리)."""
    repo, pr = src["repo"], int(src["pr_number"])
    info = ghclient.pr_view(repo, pr, timeout=20)
    if not isinstance(info, dict) or info.get("state") != "OPEN":
        return {"ok": False, "reason": "pr_not_open"}
    if not str(info.get("headRefOid") or ""):
        return {"ok": False, "reason": "head_unavailable"}
    my_login = ghclient.my_login() or ""
    if not _norm_login(my_login):
        return {"ok": False, "reason": "identity_unavailable"}
    if _norm_login(_target_login(src)) != _norm_login(my_login):
        return {"ok": False, "reason": "recipient_changed"}
    cm = ghclient.issue_comment(repo, src["comment_id"], timeout=20)
    if not isinstance(cm, dict):
        return {"ok": False, "reason": "comment_deleted"}
    if _sha256(str(cm.get("body") or "")) != (src["body_sha256"] or ""):
        return {"ok": False, "reason": "comment_changed"}
    uid = str(cm.get("user_id") or "")
    if (src["author_id"] or "") and uid != str(src["author_id"]):
        return {"ok": False, "reason": "author_changed"}
    ident = ghclient.pr_author_identity(repo, pr)
    if _norm_login(ident.get("login")) == _norm_login(my_login):
        return {"ok": False, "reason": "self_pr"}
    role, _uid, _login = relax._resolve_sender_role(
        cm, pr_author_id=str(ident.get("id") or ""), pr_author_login=str(ident.get("login") or ""),
        pr_assignees=list(ident.get("assignees") or []), my_login=my_login,
    )
    if role not in ("author", "assignee"):
        return {"ok": False, "reason": "unauthorized"}
    return {"ok": True, "reason": "", "head": str(info.get("headRefOid") or ""), "info": info, "my_login": my_login}


def run_infer_job(src_id: int, *, token: str | None = None, revision: int | None = None, run_json=None) -> dict:
    """Worker body (`python -m src.relax_infer --id N --token T --revision R`). At most one LLM call per claim."""
    run_json = run_json or engines.run_json
    with db.connect() as c:
        row = _source(c, src_id)
        if not row or row["infer_state"] != "running":
            return {"ok": False, "reason": "not_running", "calls": 0}
        if token is not None and (row["run_token"] or "") != token:
            return {"ok": False, "reason": "lost_claim", "calls": 0}
        if revision is not None and int(row["run_revision"] or 0) != int(revision):
            return {"ok": False, "reason": "lost_claim", "calls": 0}
        token = row["run_token"] or ""
        c.execute("UPDATE relax_sources SET runner_pid=? WHERE id=? AND run_token=? AND infer_state='running'",
                  (os.getpid(), src_id, token))
        if not _owned_current(row, token):
            # F07: 편집·삭제·권한 변화가 호출 전에 관측됐다 — 호출하지 않고 새 revision 은 재예약한다.
            _finish_owned(c, src_id, token, "done", "stale_before_call")
            return {"ok": False, "reason": "stale_before_call", "calls": 0}
        try:
            info = ghclient.pr_view(row["repo"], int(row["pr_number"]), timeout=20)
        except Exception as exc:  # noqa: BLE001 - before the call: re-queue
            _finish_owned(c, src_id, token, "queued", "remote_unavailable_before_call",
                          error=str(exc)[:200], not_before=db.now() + PRECALL_RETRY_SEC)
            return {"ok": False, "reason": "remote_unavailable_before_call", "calls": 0}
        if not isinstance(info, dict) or info.get("state") != "OPEN":
            _finish_owned(c, src_id, token, "done", "pr_not_open")
            return {"ok": False, "reason": "pr_not_open", "calls": 0}
        run_head = str(info.get("headRefOid") or "")
        if not run_head:
            # M02: 호출 전에 비어 있지 않은 head 를 고정한다 — 확인할 수 없으면 호출하지 않고 재예약.
            _finish_owned(c, src_id, token, "queued", "head_unavailable_before_call",
                          not_before=db.now() + PRECALL_RETRY_SEC)
            return {"ok": False, "reason": "head_unavailable_before_call", "calls": 0}
        c.execute("UPDATE relax_sources SET run_head_sha=? WHERE id=? AND run_token=?", (run_head, src_id, token))
        ctx = resolve_context(c, row)
        if ctx["hold"] or (not ctx["refs"] and not ctx["pr_ref"]):
            with db.immediate_tx(c):
                cur = _source(c, src_id)
                current = _owned_current(cur, token)
                done = _finish_owned(c, src_id, token, "done", ctx["hold"] or "no_eligible_targets",
                                     result={"hold": ctx["hold"], "excluded": ctx["excluded"]})
                if done and current and not ctx["hold"]:
                    _reconcile_children(c, _source(c, src_id), [], head_sha="")
            settle_source_reply(c, src_id)
            return {"ok": True, "calls": 0}
        scratch_dir = None
        try:
            scratch_dir = tempfile.TemporaryDirectory(prefix="lookout-relax-infer-")
            prompt = build_prompt(ctx)
        except OSError as exc:
            # F08: 로컬 준비 실패는 호출 전 실패 → 재예약
            if scratch_dir is not None:
                scratch_dir.cleanup()
            _finish_owned(c, src_id, token, "queued", "prompt_unavailable", error=str(exc)[:200],
                          not_before=db.now() + PRECALL_RETRY_SEC)
            return {"ok": False, "reason": "prompt_unavailable", "calls": 0}
        try:
            # F08: 호출 시작은 일회성 CAS — 같은 claim 의 두 워커 중 한 쪽만 모델에 닿는다.
            started = c.execute(
                """UPDATE relax_sources SET llm_started_at=?, updated_at=?
                   WHERE id=? AND run_token=? AND infer_state='running' AND llm_started_at IS NULL
                     AND status='active' AND revision=run_revision AND body_sha256=run_body_sha256""",
                (db.now(), db.now(), src_id, token),
            )
            if started.rowcount != 1:
                return {"ok": False, "reason": "lost_claim", "calls": 0}
            lease_left = float(row["lease_until"] or (db.now() + 600)) - db.now()
            try:
                raw = run_json(
                    prompt, engine=row["engine"] or "claude", model=row["model"] or "",
                    effort=row["effort"] or "", cwd=scratch_dir.name, add_dir=scratch_dir.name,
                    timeout=int(max(30, min(240, lease_left - 30))), input_only=True,
                )
            except Exception as exc:  # noqa: BLE001 - after the call started: never auto re-issue
                if engines.is_quota_error(str(exc)):
                    engines.mark_engine_cooldown(c, row["engine"] or "claude", str(exc))
                _finish_owned(c, src_id, token, "failed", "llm_error",
                              error=comment_digest.redact_secrets(str(exc), 280))
                return {"ok": False, "reason": "llm_error", "calls": 1}
        finally:
            scratch_dir.cleanup()
        validated = validate_output(raw, ctx)
        return save_inference(c, row, token, ctx, validated, run_head=run_head) | {"calls": 1}


def save_inference(c, row, token: str, ctx: dict, validated: dict, *, run_head: str = "") -> dict:
    """Re-verify the comment/permission/head remotely and the source/finding versions locally right before writing;
    never write stale results (F05), never let an invalid output withdraw earlier requests (F09)."""
    src_id = int(row["id"])
    try:
        ver = verify_remote_source(row)
    except Exception as exc:  # noqa: BLE001
        _finish_owned(c, src_id, token, "failed", "remote_unavailable_at_save", error=str(exc)[:200])
        return {"ok": False, "reason": "remote_unavailable_at_save"}
    if not ver["ok"]:
        _finish_owned(c, src_id, token, "done", f"{ver['reason']}_at_save")
        return {"ok": False, "reason": f"{ver['reason']}_at_save"}
    head = ver["head"]
    if not run_head or head != run_head:
        _finish_owned(c, src_id, token, "done", "head_moved_during_call")
        return {"ok": False, "reason": "head_moved_during_call"}
    flags = list(validated.get("source_flags") or [])
    summary = {
        "contract_version": CONTRACT_VERSION,
        "refs": [{k: r[k] for k in ("ref", "finding_id", "section", "display_no", "rule")} for r in ctx["refs"]],
        "pr_ref": bool(ctx["pr_ref"]),
        "excluded": ctx["excluded"],
        "per_ref": validated.get("per_ref", {}),
        "source_flags": flags,
        "head": head,
    }
    with db.immediate_tx(c):
        cur = _source(c, src_id)
        if not _owned_current(cur, token):
            _finish_owned(c, src_id, token, "done", "stale_source")
            return {"ok": False, "reason": "stale_source"}
        if "contract_invalid" in flags:
            # F09: 실패한 분류는 기존 요청을 건드리지 않는다(새 revision 과 어긋나 수락은 막힌다).
            _finish_owned(c, src_id, token, "done", "contract_invalid", result=summary)
            return {"ok": True, "reason": "contract_invalid", "reconciled": {}}
        keys = determinable_keys(ctx, validated, existing=_latest_children(c, cur))
        for r in ctx["refs"]:
            f = c.execute("SELECT updated_at FROM findings WHERE id=?", (r["finding_id"],)).fetchone()
            if f is None or f["updated_at"] != r.get("finding_updated_at"):
                keys.discard(child_key(ctx["kind"], ctx["comment_id"], r["finding_id"]))
        desired = []
        for d in desired_children(ctx, validated):
            if d["scope"] == "finding":
                f = c.execute("SELECT status, comment_id, updated_at FROM findings WHERE id=?",
                              (d["finding_id"],)).fetchone()
                if not f or f["status"] not in ELIGIBLE_FINDING_STATUSES or not db.is_my_post(f["comment_id"]):
                    continue  # closure 가 먼저 결정했다 — 같은 근거의 늦은 추론은 등록하지 않는다(M6)
                if f["updated_at"] != d["finding_version"]:
                    continue  # F05: 분류 중 finding 이 바뀌었다 — 옛 문맥의 결과는 저장하지 않는다
            desired.append(d)
        recon = _reconcile_children(c, cur, desired, head_sha=head, determinable=keys)
        reason = "ok" if desired else "no_request"
        _finish_owned(c, src_id, token, "done", reason, result=summary)
    promote_queued(c, row["repo"], int(row["pr_number"]))
    _notify_source_once(c, _source(c, src_id))
    settle_source_reply(c, src_id)
    return {"ok": True, "reconciled": recon, "reason": reason}


# ─────────────────────────────────────────────────────────────────────────────
# closure single-owner rule (M6)
# ─────────────────────────────────────────────────────────────────────────────

def closure_blocked_by_inferred(c, finding_id: int, reply_id: str) -> bool:
    """True when the same reply already produced an inferred request for this finding (pending or declined)."""
    kind, _, cid = str(reply_id or "").partition(":")
    cid = cid.split("@", 1)[0]
    if not kind or not cid:
        return False
    return c.execute(
        """SELECT 1 FROM pr_relax_requests WHERE finding_id=? AND origin='inferred'
             AND origin_kind=? AND origin_comment_id=? AND status IN ('pending_manual','queued','declined') LIMIT 1""",
        (int(finding_id), kind, cid),
    ).fetchone() is not None


def has_pending_inferred(c, finding_id: int) -> bool:
    return c.execute(
        """SELECT 1 FROM pr_relax_requests WHERE finding_id=? AND origin='inferred'
             AND status IN ('pending_manual','queued') LIMIT 1""",
        (int(finding_id),),
    ).fetchone() is not None


def supersede_pending_for_finding(c, finding_id: int, reason: str, *, except_id: int | None = None) -> list[int]:
    """Supersede undecided inferred rows of a finding. Callers settle the affected sources' bundled reply after
    their transaction (`settle_sources_for_requests`, S04)."""
    rows = c.execute(
        """SELECT id FROM pr_relax_requests WHERE finding_id=? AND origin='inferred'
             AND status IN ('pending_manual','queued','low_confidence','needs_classification') AND id != ?""",
        (int(finding_id), int(except_id or 0)),
    ).fetchall()
    ids = [int(r["id"]) for r in rows]
    if ids:
        c.execute(
            f"""UPDATE pr_relax_requests SET status='superseded', invalid_reason=?, updated_at=?
                WHERE id IN ({','.join('?' * len(ids))})""",
            (reason, db.now(), *ids),
        )
    return ids


def settle_sources_for_requests(c, request_ids: list[int]) -> list[dict]:
    """S04: 마지막 형제가 닫힌 원문마다 묶음 회신을 정산한다(게시 준비 `ready` — 게시는 dispatch 단계)."""
    if not request_ids:
        return []
    rows = c.execute(
        f"""SELECT DISTINCT repo, pr_number, origin_kind, origin_comment_id FROM pr_relax_requests
            WHERE id IN ({','.join('?' * len(request_ids))}) AND origin='inferred'""",
        tuple(int(x) for x in request_ids),
    ).fetchall()
    out = []
    for r in rows:
        src = c.execute(
            "SELECT id FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
            (r["repo"], r["pr_number"], r["origin_kind"], r["origin_comment_id"]),
        ).fetchone()
        if src is not None:
            out.append(settle_source_reply(c, int(src["id"])))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Operator decisions: per-row / per-source batch, defer (M7, S1)
# ─────────────────────────────────────────────────────────────────────────────

def _extract_follow_up(text: str) -> str:
    m = _FOLLOW_UP_REF_RE.search(text or "")
    return m.group(1) if m else ""


def _terminal_same_head_card(c, repo: str, pr: int, head: str):
    """F14: 허용 조합만 — (a) 최신 리뷰 카드가 같은 head 의 `lgtm`, 또는 (b) 최신 approve 카드가 같은 head 의
    `approve_blocked` 이고 최신 리뷰 카드도 같은 head. 보관·완료 카드나 더 새 시도가 있으면 None."""
    if not head:
        return None
    review = c.execute(
        "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
        (repo, pr),
    ).fetchone()
    if review is None or (review["head_sha"] or "") != head:
        return None
    if review["status"] == "lgtm":
        return review
    approve = c.execute(
        "SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='approve' ORDER BY id DESC LIMIT 1",
        (repo, pr),
    ).fetchone()
    if approve is not None and (approve["head_sha"] or "") == head and approve["status"] == "approve_blocked":
        return approve
    return None


def decide(
    c,
    decisions: list[dict],
    *,
    source_id: int | None = None,
    auto_publish: bool = True,
) -> dict:
    """Apply operator decisions on inferred finding-scope rows in ONE transaction (M7 batch, S1, M6 CAS).

    Each decision: {request_id, decision: accept|decline, applied_action?, note?, follow_up_ref?, follow_up_due?}
    """
    if not decisions:
        return {"ok": False, "reason": "no_decisions"}
    rows = []
    for d in decisions:
        try:
            rid = int(d.get("request_id") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "bad_request_id"}
        r = c.execute("SELECT * FROM pr_relax_requests WHERE id=?", (rid,)).fetchone()
        if not r:
            return {"ok": False, "reason": "not_found", "id": rid}
        if (r["origin"] or "token") != "inferred" or r["scope"] != "finding":
            return {"ok": False, "reason": "not_inferred_finding", "id": rid}
        if r["status"] != "pending_manual":
            return {"ok": False, "reason": "not_pending", "id": rid, "status": r["status"]}
        dec = str(d.get("decision") or "")
        if dec not in ("accept", "decline"):
            return {"ok": False, "reason": "bad_decision", "id": rid}
        applied = d.get("applied_action")
        if dec == "accept" and applied not in (None, "", r["requested_action"]):
            return {"ok": False, "reason": "action_mismatch", "id": rid}
        if dec == "decline" and not str(d.get("note") or "").strip():
            return {"ok": False, "reason": "decline_reason_required", "id": rid}
        rows.append((r, d))
    repo, pr = rows[0][0]["repo"], int(rows[0][0]["pr_number"])
    if any(r["repo"] != repo or int(r["pr_number"]) != pr for r, _ in rows):
        return {"ok": False, "reason": "mixed_pr"}
    origins = {(r["origin_kind"], r["origin_comment_id"]) for r, _ in rows}
    if source_id is not None:
        src = _source(c, source_id)
        if not src or {(src["source_kind"], src["comment_id"])} != origins:
            return {"ok": False, "reason": "source_mismatch"}
    if len({int(r["id"]) for r, _ in rows}) != len(rows):
        return {"ok": False, "reason": "duplicate_request"}

    def _src_of(r):
        return c.execute(
            "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
            (repo, pr, r["origin_kind"], r["origin_comment_id"]),
        ).fetchone()

    def _src_current(src, r) -> bool:
        return bool(src and src["status"] == "active" and int(src["revision"]) == int(r["source_revision"] or 0)
                    and (src["body_sha256"] or "") == (r["body_sha256"] or ""))

    def _finding_current(f, r) -> bool:
        return bool(f and f["repo"] == repo and int(f["pr_number"]) == pr
                    and f["status"] in ELIGIBLE_FINDING_STATUSES and db.is_my_post(f["comment_id"])
                    and (r["finding_version"] is None or f["updated_at"] == r["finding_version"]))

    accepts = [(r, d) for r, d in rows if d["decision"] == "accept"]
    plan: list[dict] = []
    card = None
    terminal_mode = False
    remote_head = ""
    fallback_hashes: dict[str, str] = {}
    if accepts:
        # S1/F05: source revision·hash / remote comment·author·permission / head re-checked before writing.
        srcs: dict[tuple, Any] = {}
        for r, _d in accepts:
            src = _src_of(r)
            if not _src_current(src, r):
                return {"ok": False, "reason": "source_changed", "id": int(r["id"]), "stale": True}
            srcs[(r["origin_kind"], r["origin_comment_id"])] = src
        info: dict = {}
        for src in srcs.values():
            try:
                ver = verify_remote_source(src)
            except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
                return {"ok": False, "reason": "pr_view_failed"}
            if not ver["ok"]:
                why = ver["reason"]
                if why == "pr_not_open":
                    return {"ok": False, "reason": "pr_not_open"}
                if why in ("comment_deleted", "comment_changed"):
                    return {"ok": False, "reason": "source_changed", "stale": True, "detail": why}
                if why in RECHECK_REASONS:
                    return {"ok": False, "reason": why}
                return {"ok": False, "reason": "requester_unauthorized", "detail": why}
            info = ver["info"]
            for r, _d in accepts:
                # M03: 요청 행이 기록한 수신 계정도 현재 로그인과 같아야 한다.
                if (r["origin_kind"], r["origin_comment_id"]) == (src["source_kind"], src["comment_id"]) \
                        and _norm_login(r["target_login"]) != _norm_login(ver["my_login"]):
                    return {"ok": False, "reason": "recipient_changed", "id": int(r["id"])}
        if info.get("isDraft"):
            return {"ok": False, "reason": "pr_not_open"}
        remote_head = str(info.get("headRefOid") or "")
        for r, _d in accepts:
            if (r["request_head_sha"] or "") != remote_head:
                return {"ok": False, "reason": "stale_head", "stale_head": True, "id": int(r["id"])}
        card, why = relax.resolve_commented_card(c, repo, pr)
        if card is not None and card["head_sha"] != remote_head:
            return {"ok": False, "reason": "head_moved", "stale_head": True}
        for r, d in accepts:
            f = c.execute("SELECT * FROM findings WHERE id=?", (int(r["finding_id"]),)).fetchone()
            if not _finding_current(f, r):
                return {"ok": False, "reason": "finding_state", "id": int(r["id"]), "stale": True}
            item = {"row": r, "d": d, "finding": f}
            if r["requested_action"] == "defer":
                note = str(d.get("note") or "").strip()[:500]
                fu_ref = str(d.get("follow_up_ref") or "").strip()[:240] or _extract_follow_up(r["quote"] or "")
                if not fu_ref and note:
                    fu_ref = f"운영자 메모: {note[:200]}"
                fu_due = str(d.get("follow_up_due") or "").strip()[:80]
                reason_s = note or relax.REASON_LABELS.get(r["reason_code"] or "", "") or "후속 이관 요청 수락"
                err = relax.validate_accept_defer(reason_s, fu_ref, fu_due)
                if err:
                    return {"ok": False, "reason": err, "id": int(r["id"])}
                item.update(fu_ref=fu_ref, fu_due=fu_due, reason=reason_s)
            plan.append(item)
        if card is None:
            if any(commenter_blocking(p["finding"]) for p in plan):
                return {"ok": False, "reason": why or "card_not_commented"}
            card = _terminal_same_head_card(c, repo, pr, remote_head)
            if card is None:
                return {"ok": False, "reason": why or "card_not_commented"}
            terminal_mode = True
        pr_st = db.get_pr_review_state(c, repo, pr) or {}
        if any(not (pr_st.get("last_file_diff_hashes") or {}).get(p["finding"]["file"]) for p in plan):
            fallback_hashes = relax._fallback_pr_file_hashes(c, card)

    ts = db.now()
    results: list[dict] = []
    transitioned = False
    remaining: list[str] = []
    superseded: list[int] = []
    try:
        with db.immediate_tx(c):
            # F05/F14: 쓰기 트랜잭션 안에서 소스 revision·해시, finding 버전, 카드(최신 시도·head)를 한 번에 대조한다.
            for p in plan:
                r = p["row"]
                if not _src_current(_src_of(r), r):
                    raise relax.FindingDecisionStale("source_changed")
                fresh = c.execute("SELECT * FROM findings WHERE id=?", (int(r["finding_id"]),)).fetchone()
                if not _finding_current(fresh, r):
                    raise relax.FindingDecisionStale("finding_changed")
                p["finding"] = fresh
            if plan:
                if terminal_mode:
                    again = _terminal_same_head_card(c, repo, pr, remote_head)
                else:
                    again, _w = relax.resolve_commented_card(c, repo, pr)
                if again is None or int(again["id"]) != int(card["id"]) or (again["head_sha"] or "") != remote_head:
                    raise relax.FindingDecisionStale("card_changed")
                card = again
            for r, d in rows:
                if d["decision"] != "decline":
                    continue
                note = str(d.get("note") or "").strip()
                cas = c.execute(
                    """UPDATE pr_relax_requests SET status='declined', decision_mode='manual', applied_action='none',
                         decision_reason=?, reply_status='bundled', updated_at=? WHERE id=? AND status='pending_manual'""",
                    (note, ts, r["id"]),
                )
                if cas.rowcount != 1:
                    raise relax.FindingDecisionStale("request_already_decided")
                results.append({"id": int(r["id"]), "status": "declined", "applied_action": "none"})
                db.log_event(c, "relax_declined", f"relax:{repo}#{pr}", {
                    "req_id": int(r["id"]), "origin": "inferred", "mode": "manual"})
            for p in plan:
                r, d, f = p["row"], p["d"], p["finding"]
                action = r["requested_action"]
                cas = c.execute(
                    """UPDATE pr_relax_requests SET status='accepted', decision_mode='manual', applied_action=?,
                         decision_reason=?, reply_status='bundled', updated_at=? WHERE id=? AND status='pending_manual'""",
                    (action, str(d.get("note") or "").strip(), ts, r["id"]),
                )
                if cas.rowcount != 1:
                    raise relax.FindingDecisionStale("request_already_decided")
                ref = decision_ref(r["origin_kind"], r["origin_comment_id"], int(r["source_revision"] or 1))
                ev_url = r["source_comment_url"] or ref
                if action == "defer":
                    fu_ref_v, fu_due_v = p["fu_ref"], p["fu_due"]
                    fu_txt = (
                        f"{fu_ref_v} (기한: {fu_due_v})"
                        if (fu_ref_v and fu_due_v)
                        else (fu_ref_v or (f"기한: {fu_due_v}" if fu_due_v else ""))
                    )
                    fres = relax.apply_finding_decision_in_tx(
                        c, finding=f, card=card, action="relax_defer",
                        evidence_label=f"relax_request:inferred:{ev_url} · 후속 이관: {p['reason']}",
                        decision_kind="deferred", decision_comment_id=ref,
                        follow_up_text=fu_txt,
                        fallback_file_hash=fallback_hashes.get(f["file"]),
                        enforce_board_membership=False, transition=False, terminal_card_ok=terminal_mode,
                    )
                    relax.insert_finding_disposition_in_tx(
                        c, finding_id=int(f["id"]), repo=repo, pr=pr, head_sha=card["head_sha"] or "",
                        disposition="accept_defer", defect_status="unverified", reason=p["reason"],
                        follow_up_ref=p["fu_ref"], follow_up_due=p["fu_due"],
                        decided_by=ghclient._MY_LOGIN or "", ts=ts,
                    )
                else:
                    fres = relax.apply_finding_decision_in_tx(
                        c, finding=f, card=card, action="relax_dismiss",
                        evidence_label=f"relax_request:inferred:{ev_url}",
                        decision_kind="relax", decision_comment_id=ref,
                        fallback_file_hash=fallback_hashes.get(f["file"]),
                        enforce_board_membership=False, transition=False, terminal_card_ok=terminal_mode,
                    )
                remaining = list(fres.get("remaining_blockers") or [])
                superseded += supersede_pending_for_finding(c, int(f["id"]), "finding_decided", except_id=int(r["id"]))
                results.append({"id": int(r["id"]), "status": "accepted", "applied_action": action})
                db.log_event(c, "relax_accepted", f"relax:{repo}#{pr}", {
                    "req_id": int(r["id"]), "origin": "inferred", "applied_action": action,
                    "finding_id": int(f["id"]), "mode": "manual"})
            if plan and not terminal_mode:
                fin = relax.finalize_card_transition_in_tx(c, card, via="relax")
                transitioned = bool(fin["transitioned"])
                remaining = list(fin["remaining_blockers"])
            elif plan and terminal_mode:
                remaining = list(db.lgtm_blockers(c, card)) if card["kind"] == "review" else remaining
    except relax.FindingDecisionStale as stale:
        return {"ok": False, "reason": str(stale), "stale": True}

    if plan and card is not None:
        try:
            meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        except ValueError:
            meta = {}
        if isinstance(meta, dict) and meta.get("review_pipeline") == "hybrid":
            review_store.project_state_md(c, repo, pr)
    promote_queued(c, repo, pr)
    reply = {"reply_status": "pending_siblings"}
    for kind, cid in origins:
        src = c.execute(
            "SELECT id FROM relax_sources WHERE repo=? AND pr_number=? AND source_kind=? AND comment_id=?",
            (repo, pr, kind, cid),
        ).fetchone()
        if src is not None:
            reply = maybe_publish_source_reply(c, int(src["id"]), auto_publish=auto_publish)
    own_ids = {int(r["id"]) for r, _ in rows}
    settle_sources_for_requests(c, [x for x in superseded if x not in own_ids])
    return {
        "ok": True,
        "results": results,
        "transitioned": transitioned,
        "remaining_blockers": remaining,
        "reply_status": reply.get("reply_status") or "",
        "reply_comment_url": reply.get("reply_comment_url") or "",
        "pending_siblings": reply.get("pending_siblings") or {"total": 0, "pending": 0, "queued": 0,
                                                              "finding": 0, "pr": 0},
    }


def commenter_blocking(finding) -> bool:
    bl = finding["blocking_level"] if "blocking_level" in finding.keys() else None
    return str(bl or "").strip() in ("", "blocking")


# ─────────────────────────────────────────────────────────────────────────────
# Bundled reply per original comment (S3)
# ─────────────────────────────────────────────────────────────────────────────

def _safe_note(text: str, limit: int = 160) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = s.replace("[lookout:", "[lookout：").replace("@", "@​").replace("<!--", "&lt;!--")
    return s[:limit]


def _build_source_reply(src, decided: list, nonce: str, head: str) -> str:
    ref = decision_ref(src["source_kind"], src["comment_id"], int(src["revision"]))
    lines = [
        f"💬 **리뷰 의견 반영** ← `@{src['author_login']}` · "
        f"`[lookout:relax-reply v={relax.PROTOCOL_VERSION} ref={ref} status=bundled mode=manual"
        + (f" head={head[:10]}" if head else "") + "]`",
    ]
    for r in decided:
        if r["status"] == "accepted":
            what = {"dismiss": "지적 철회", "defer": "후속 과제로 이관",
                    "converge_only": "기존 지적 중심 확인으로 전환", "pause_pr": "자동 리뷰 일시 중지"}.get(
                r["applied_action"] or "", r["applied_action"] or "의견 반영")
        else:
            what = "기존 지적 유지"
        target = f"`{r['rule']}`" if r["rule"] else "PR 전체"
        note = _safe_note(r["decision_reason"] or "")
        lines.append(f"- {target}: {what}" + (f" — {note}" if note else ""))
    lines.append(relax._relax_post_marker(nonce))
    return "\n".join(lines)


def maybe_publish_source_reply(c, src_id: int, *, auto_publish: bool = True, defer: bool = False) -> dict:
    """Build one bundled reply once no sibling is pending/queued; publish honoring dry-run/silent/pause.

    `defer=True` only prepares it (`ready`) — used by paths that must not write to GitHub themselves (observe inside
    fast.lock, closure, worker save). `flush_ready_replies` publishes `ready` rows from the dispatch step."""
    src = _source(c, src_id)
    if not src:
        return {"ok": False, "reply_status": "none"}
    if src["reply_status"] not in ("none",):
        return {"ok": True, "reply_status": src["reply_status"], "reply_comment_url": src["reply_comment_url"] or ""}
    latest = _latest_children(c, src)
    if any(r["status"] in ("pending_manual", "queued") for r in latest.values()):
        return {"ok": True, "reply_status": "pending_siblings", "pending_siblings": pending_siblings(c, src)}
    decided = sorted((r for r in latest.values() if r["status"] in DECIDED), key=lambda r: int(r["id"]))
    if not decided:
        return {"ok": True, "reply_status": "none"}
    nonce = secrets.token_hex(8)
    body = _build_source_reply(src, decided, nonce, decided[-1]["request_head_sha"] or "")
    cas = c.execute(
        """UPDATE relax_sources SET reply_status='ready', reply_body=?, reply_nonce=?, reply_request_ids=?, updated_at=?
           WHERE id=? AND reply_status='none'""",
        (body, nonce, json.dumps([int(r["id"]) for r in decided]), db.now(), src_id),
    )
    if cas.rowcount != 1:
        return {"ok": False, "reply_status": "reply_state_changed"}
    if defer:
        return {"ok": True, "reply_status": "ready"}
    if not auto_publish:
        c.execute("UPDATE relax_sources SET reply_status='dryrun' WHERE id=?", (src_id,))
        return {"ok": True, "reply_status": "dryrun"}
    return publish_source_reply(c, src_id)


def pending_siblings(c, src) -> dict:
    """S06: 묶음 회신을 막고 있는 같은 원문의 남은 형제 — pending + queued 합계와 scope·상태별 수."""
    rows = [r for r in _latest_children(c, src).values() if r["status"] in ("pending_manual", "queued")]
    return {
        "total": len(rows),
        "pending": sum(1 for r in rows if r["status"] == "pending_manual"),
        "queued": sum(1 for r in rows if r["status"] == "queued"),
        "finding": sum(1 for r in rows if r["scope"] == "finding"),
        "pr": sum(1 for r in rows if r["scope"] == "pr"),
    }


def settle_source_reply(c, src_id: int) -> dict:
    return maybe_publish_source_reply(c, src_id, defer=True)


def flush_ready_replies(c) -> list[dict]:
    """Publish bundled replies prepared by non-interactive paths (outside fast.lock)."""
    out = []
    for r in c.execute("SELECT id FROM relax_sources WHERE reply_status='ready' ORDER BY id").fetchall():
        out.append(publish_source_reply(c, int(r["id"])))
    return out


def _skip_deleted_source_reply(c, src_id: int) -> dict:
    """M12: 원문이 삭제된 소스의 미전송 회신은 게시하지 않고 생략으로 종결한다."""
    c.execute(
        """UPDATE relax_sources SET reply_status='skipped', reply_reason='source_deleted', updated_at=?
           WHERE id=? AND status='deleted' AND reply_status IN ('ready','dryrun')""",
        (db.now(), int(src_id)),
    )
    return {"ok": False, "reason": "source_deleted", "reply_status": "skipped"}


def publish_source_reply(c, src_id: int, *, force_publish_dryrun: bool = False) -> dict:
    """F15: 게시 시도마다 소유자·lease 를 두고, 게시 결과는 그 소유자일 때만 CAS 로 기록한다."""
    src = _source(c, src_id)
    if not src:
        return {"ok": False, "reason": "not_found"}
    if src["reply_status"] == "posted":
        return {"ok": True, "reply_status": "posted", "reply_comment_url": src["reply_comment_url"] or ""}
    if src["reply_status"] == "posting":
        return {"ok": False, "reason": "posting_in_flight", "reply_status": "posting"}
    if src["reply_status"] == "post_unknown":
        return {"ok": False, "reason": "post_unknown_reconcile_required", "reply_status": "post_unknown"}
    if src["reply_status"] not in ("ready", "dryrun") or not (src["reply_body"] or "").strip():
        return {"ok": False, "reason": "not_ready", "reply_status": src["reply_status"]}
    if src["status"] == "deleted":
        return _skip_deleted_source_reply(c, src_id)
    repo, pr = src["repo"], int(src["pr_number"])
    modes = relax._effective_comment_modes(c, repo, pr)
    ts = db.now()
    if "silent" in modes:
        c.execute("UPDATE relax_sources SET reply_status='silent_skipped', updated_at=? WHERE id=?", (ts, src_id))
        return {"ok": False, "reason": "silent", "reply_status": "silent_skipped"}
    if settings.is_post_paused(c):
        c.execute("UPDATE relax_sources SET reply_status='dryrun', updated_at=? WHERE id=?", (ts, src_id))
        return {"ok": False, "reason": "post_paused", "reply_status": "dryrun"}
    if (bool(CFG.get("dry_run_comments")) or "dry_run" in modes) and not force_publish_dryrun:
        c.execute("UPDATE relax_sources SET reply_status='dryrun', updated_at=? WHERE id=?", (ts, src_id))
        return {"ok": False, "reason": "dry_run_active", "reply_status": "dryrun"}
    owner = uuid.uuid4().hex
    with db.immediate_tx(c):
        # M12: 게시권은 원문이 삭제되지 않은 게시 가능 상태에서만 얻는다.
        cas = c.execute(
            """UPDATE relax_sources SET reply_status='posting', reply_owner=?, reply_lease_until=?, updated_at=?
               WHERE id=? AND reply_status IN ('ready','dryrun') AND status != 'deleted'""",
            (owner, ts + REPLY_LEASE_SEC, ts, src_id),
        )
        if cas.rowcount != 1:
            cur = _source(c, src_id)
            if cur is not None and cur["status"] == "deleted":
                return _skip_deleted_source_reply(c, src_id)
            return {"ok": False, "reason": "reply_state_changed"}
    try:
        posted = ghclient.pr_comment(repo, pr, src["reply_body"], timeout=30)
        url = relax._comment_url(repo, pr, posted)
        if not url:
            raise ValueError("unconfirmed reply comment URL")
    except Exception as exc:  # noqa: BLE001
        c.execute(
            """UPDATE relax_sources SET reply_status='post_unknown', reply_lease_until=NULL, updated_at=?
               WHERE id=? AND reply_status='posting' AND reply_owner=?""",
            (db.now(), src_id, owner),
        )
        db.log_event(c, "relax_reply_post_unknown", f"relax:{repo}#{pr}", {"source_id": src_id, "error": str(exc)[:200]})
        return {"ok": False, "reason": "post_unknown", "reply_status": "post_unknown"}
    c.execute(
        """UPDATE relax_sources SET reply_status='posted', reply_comment_url=?, reply_lease_until=NULL, updated_at=?
           WHERE id=? AND reply_owner=? AND reply_status IN ('posting','post_unknown')""",
        (url, db.now(), src_id, owner),
    )
    db.log_event(c, "relax_reply_posted", f"relax:{repo}#{pr}", {"source_id": src_id, "url": url})
    return {"ok": True, "reply_status": "posted", "reply_comment_url": url}


def reconcile_source_reply(c, src_id: int) -> dict:
    """F15: 유효한 lease 의 전송 중 시도는 미발견만으로 재시도 상태로 돌리지 않는다. 만료·불명 시도만 nonce 로 대조."""
    src = _source(c, src_id)
    if not src:
        return {"ok": False, "reason": "not_found"}
    if src["reply_status"] not in ("posting", "post_unknown") or not src["reply_nonce"]:
        return {"ok": False, "reason": "not_reconcilable", "reply_status": src["reply_status"]}
    if src["reply_status"] == "posting" and src["reply_lease_until"] is not None \
            and float(src["reply_lease_until"]) > db.now():
        return {"ok": False, "reason": "posting_in_flight", "reply_status": "posting"}
    repo, pr = src["repo"], int(src["pr_number"])
    try:
        login = ghclient.my_login(timeout=15) or ""
        comments = ghclient.list_review_comments_strict(repo, pr, timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return {"ok": False, "reason": "reconcile_unavailable"}
    if not login:
        return {"ok": False, "reason": "identity_unavailable"}
    expected = relax._relax_post_marker(src["reply_nonce"])
    for cm in comments:
        body = (cm.get("body") or "").strip()
        if not body or body.splitlines()[-1].strip() != expected:
            continue
        if _norm_login(cm.get("login")) != _norm_login(login):
            continue
        url = relax._comment_url(repo, pr, cm.get("html_url"), cm.get("id"))
        cas = c.execute(
            """UPDATE relax_sources SET reply_status='posted', reply_comment_url=?, reply_lease_until=NULL, updated_at=?
               WHERE id=? AND reply_status=? AND reply_owner IS ?""",
            (url or "posted", db.now(), src_id, src["reply_status"], src["reply_owner"]),
        )
        if cas.rowcount != 1:
            return {"ok": False, "reason": "reply_state_changed"}
        return {"ok": True, "reply_status": "posted", "reply_comment_url": url}
    cas = c.execute(
        """UPDATE relax_sources SET reply_status='dryrun', reply_owner=NULL, reply_lease_until=NULL, updated_at=?
           WHERE id=? AND reply_status=? AND reply_owner IS ?""",
        (db.now(), src_id, src["reply_status"], src["reply_owner"]),
    )
    if cas.rowcount != 1:
        return {"ok": False, "reason": "reply_state_changed"}
    return {"ok": True, "reply_status": "dryrun", "reconciled": False}


# ─────────────────────────────────────────────────────────────────────────────
# Manual re-interpretation & dashboard views
# ─────────────────────────────────────────────────────────────────────────────

def reinterpret_pr(c, repo: str, pr: int, *, spawn: bool = True) -> dict:
    """`🔍 답글 다시 해석`: ignore the deploy cutoff, re-observe all issue comments and queue triggered ones."""
    try:
        my_login = ghclient.my_login() or ""
    except Exception:  # noqa: BLE001
        my_login = ""
    if not my_login:
        return {"ok": False, "reason": "identity_unavailable"}
    scan_started = db.now()
    try:
        identity = ghclient.pr_author_identity(repo, pr)
        comments = ghclient.issue_comments(repo, pr)
    except ghclient.GhError as exc:
        return {"ok": False, "reason": "remote_unavailable", "error": str(exc)[:200]}
    res = observe_issue_comments(c, repo, pr, comments=comments, author_identity=identity,
                                 my_login=my_login, fetch_complete=True, manual=True,
                                 scan_started_at=scan_started)
    started = dispatch_queued(c, spawn=spawn)
    return {"ok": True, "queued_ids": res["queued_ids"], "started_ids": started}


def list_sources(c, repo: str, pr: int) -> list[dict]:
    rows = c.execute(
        "SELECT * FROM relax_sources WHERE repo=? AND pr_number=? ORDER BY id DESC",
        (repo, pr),
    ).fetchall()
    out = []
    for r in rows:
        d = {k: r[k] for k in ("id", "source_kind", "comment_id", "comment_url", "revision", "author_login",
                               "author_role", "trigger_kind", "status", "status_reason", "infer_state",
                               "infer_reason", "infer_revision", "manual", "engine", "model", "effort",
                               "reply_status", "reply_body", "reply_comment_url", "reply_reason", "remote_created_at")}
        d["needs_classification"] = (r["infer_reason"] == "contract_invalid")
        vis = re.sub(r"\s+", " ", visible_text(r["body"] or "")).strip() or re.sub(r"\s+", " ", r["body"] or "").strip()
        d["body_preview"] = (vis[:219] + "…") if len(vis) > 220 else vis
        d["body_full"] = (r["body"] or "").strip()[:1500]
        res_summary = None
        if r["result_json"]:
            try:
                parsed = json.loads(r["result_json"])
                if isinstance(parsed, dict) and isinstance(parsed.get("per_ref"), dict):
                    res_summary = [
                        {
                            "ref": k,
                            "intent": v.get("intent") or "",
                            "state": v.get("state") or "",
                            "finding_id": v.get("finding_id"),
                            "quote": str(v.get("quote") or "").strip()[:240],
                        }
                        for k, v in parsed["per_ref"].items()
                        if isinstance(v, dict)
                    ]
            except ValueError:
                res_summary = None
        d["result_summary"] = res_summary
        children = _latest_children(c, r)
        d["pending_ids"] = sorted(int(x["id"]) for x in children.values() if x["status"] == "pending_manual")
        d["child_count"] = len(children)
        out.append(d)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", type=int, required=True)
    parser.add_argument("--token", default=None)
    parser.add_argument("--revision", type=int, default=None)
    ns = parser.parse_args(argv)
    run_infer_job(ns.id, token=ns.token, revision=ns.revision)
    with db.connect() as c:
        dispatch_queued(c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
