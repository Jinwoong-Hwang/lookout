"""prcommenter: 검증된 finding들을 PR당 1개 묶음 댓글로 게시.

Ethan 봇 스타일 — 이모지/severity 데코 없이, 시니어 동료의 대화체 평문으로
번호 매긴 지적을 묶어서 한 댓글에. finding별 마커를 댓글 안에 심어 멱등성/closure
추적은 유지. dry_run_comments면 렌더+기록만(미게시).
"""
import json

from . import db, feedback, ghclient, monitor, profiles, reviewer
from .config import CFG

BOT_PREFIX = "🤖 "
FEEDBACK_SENTINEL = "리뷰가 도움이 되었나요?"


def _feedback_footer(subject: str) -> str:
    reasons = "오탐 / 맥락 부족 / 영향 과장 / 중복 / 톤" if subject == "코드" else "사실 오류 / 맥락 부족 / 불명확 / 중복 / 톤"
    return "\n".join([
        "---",
        f"이 {subject} 리뷰가 도움이 되었나요? 이 댓글에 👍 / 👎 반응을 남겨주세요.",
        f"도움이 안 됐다면 가능할 때 짧게 이유를 남겨주세요: {reasons}",
    ])


def _review_subject(policy: dict) -> str:
    return "문서" if policy.get("profile_type") == "doc" else "코드"


def _feedback_subject(policy: dict, posted_bodies) -> str:
    if any(FEEDBACK_SENTINEL in b for b in posted_bodies):
        return ""
    return _review_subject(policy)


def _marker(fp: str) -> str:
    return f"<!-- hermes:fp={fp} -->"


def _exclude_self(logins: list[str], self_login: str = "") -> list[str]:
    me = (self_login or "").strip().lstrip("@").lower()
    if not me:
        return logins
    return [login for login in logins if login.lower() != me]


def _resolve_mention_targets(repo: str, pr: int, meta: dict, *, fetch: bool) -> list[str]:
    """PR assignee가 지정돼 있으면 작성자 대신 assignee를 멘션한다.

    게시 직전 최신 PR assignees를 우선 확인하고, 조회 실패 시 저장된 assignees로 폴백한다.
    봇 계정(my_login) 자신이 assignee에 들어 있으면 셀프 멘션을 막기 위해 제외하고,
    남는 담당자가 없으면 원작성자(author)로 폴백한다.
    """
    author = meta.get("author", "")
    assignees = ghclient.normalize_logins(meta.get("assignees"))
    me = ""
    if fetch:
        me = ghclient.my_login()
        try:
            info = ghclient.pr_view(repo, pr)
        except ghclient.GhError:
            info = None
        if isinstance(info, dict):
            assignees = ghclient.pr_assignees(info)
            author = (info.get("author") or {}).get("login") or author
    targets = _exclude_self(assignees, me)
    if targets:
        return targets
    return _exclude_self(ghclient.normalize_logins(author), me)


def _intro(target, n: int, mention: bool, custom: str = "", subject: str = "코드") -> str:
    mentions = ghclient.normalize_logins(target) if mention else []
    who = (" ".join(f"@{login}" for login in mentions) + " ") if mentions else ""
    custom = (custom or "").strip()
    if custom:  # LLM이 PR마다 쓴 인트로 사용
        return who + custom
    # fallback (LLM 인트로 없을 때)
    if n == 1:
        return f"{who}{subject} 확인하다가 아래 한 가지는 머지 전에 한 번 더 보면 좋을 것 같아 코멘트 남깁니다."
    return f"{who}{subject} 확인하다가 아래 {n}가지는 머지 전에 한 번 더 보완하면 좋아 보여 코멘트 남깁니다."


def _lang(path: str) -> str:
    p = (path or "").lower()
    if p.endswith((".ts", ".tsx")):
        return "ts"
    if p.endswith((".js", ".jsx")):
        return "js"
    if p.endswith((".yml", ".yaml")):
        return "yaml"
    if p.endswith(".py"):
        return "python"
    if p.endswith(".json"):
        return "json"
    return ""


def _block(idx: int, f, numbered: bool) -> str:
    detail = json.loads(f["body"]) if f["body"] else {}
    loc = f"`{f['file']}`" + (f":{f['line']}" if f["line"] else "")
    title = (f["title"] or "").strip()
    parts = []
    if title:  # 제목 있을 때만 — 빈 제목으로 '****' 깨지는 것 방지
        parts += [(f"{idx}. " if numbered else "") + f"**{title}**", ""]
    elif numbered:
        parts += [f"**{idx}.**", ""]
    parts += ["**문제**", (detail.get("problem", "") or "").strip()]
    ev = (detail.get("evidence") or "").strip()
    if ev:
        # 위치를 코드블록 바로 위 캡션으로 붙여 코드와 연결
        parts += ["", loc, f"```{_lang(f['file'])}", ev, "```"]
    else:
        parts += ["", loc]
    fix = (detail.get("fix") or "").strip()
    if fix:
        parts += ["", "**제안**", fix]
    impact = (detail.get("impact") or "").strip()
    if impact:
        parts += ["", "**영향**", impact]
    decision = (detail.get("required_decision") or "").strip()
    if decision:
        parts += ["", "**결정 필요**", decision]
    parts += ["", _marker(f["fp"])]
    return "\n".join(parts)


def render_bundle(target, findings, mention: bool = True, intro: str = "",
                  subject: str = "코드", feedback_subject: str = "") -> str:
    numbered = len(findings) > 1  # 단일이면 번호 생략 (인트로가 이미 '한 가지')
    blocks = [BOT_PREFIX + _intro(target, len(findings), mention, intro, subject), ""]
    for i, f in enumerate(findings, 1):
        blocks.append(_block(i, f, numbered))
        blocks.append("")
    if feedback_subject:
        blocks.append(_feedback_footer(feedback_subject))
    return "\n".join(blocks).rstrip()


def process(c, card):
    repo, pr = card["repo"], card["pr_number"]
    if not monitor.guard_current_head(c, card, "comment_stale_skipped", "comment-stale"):
        return
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    intro = meta.get("intro", "")
    force = bool(meta.get("force_post"))  # 미해결 리마인드 — 기존 댓글 있어도 다시 게시
    # A PR author can reply after review/verify but before this irreversible post.
    # Re-check only findings that have already been posted and can therefore have
    # a linked reply.
    reviewer.refresh_author_decisions(c, card)
    # 예전엔 보류가 하나라도 있으면 묶음 전체를 잡았다. 그러면 작성자 답변을
    # 기다리는 지적 하나가 무관한 신규 지적까지 묶어 세운다 — #10066 재현에서
    # prod 회귀와 신규 결함이 매 패스 그렇게 묶여 못 나갔다. 과잉 재제기를 고쳤더니
    # 이번엔 진짜 지적이 안 나가는 상태가 됐다. 보류는 그 지적만 빼고 나머지는 낸다.
    held = db.pending_decision_findings(c, repo, pr)
    if held:
        db.log_event(c, "comment_held_author_decision", card["key"],
                     {"held": [f["fp"] for f in held]})

    postable = db.postable_findings_for_card(c, card["id"])
    comment_policy = policy.get("comment_policy", "global")
    effective_dry_run = bool(CFG["dry_run_comments"]) or comment_policy == "dry_run"
    silent = comment_policy == "silent"

    posted_bodies = []
    already = False
    if not silent:
        existing = ghclient.list_review_comments(repo, pr)
        posted_bodies = [com["body"] for com in existing if com.get("body")]
        already = any("hermes:fp" in b for b in posted_bodies)

    # force면 마커 중복 무시하고 전부 게시, 아니면 아직 안 올라간 것만.
    #
    # 다만 **남이 올려 우리가 받아만 둔 지적**(comment_id='exists')은 force 여도
    # 제외한다. 리마인드는 "내가 올린 지적이 아직 안 고쳐졌다" 고 다시 말하는
    # 장치인데, 남의 지적까지 태우면 내 이름으로 그 사람 지적을 전문 재게시하게
    # 된다. 같은 PR 에 인스턴스가 여러 대 붙어 있어서(#10066 은 4대) 양쪽이 서로의
    # 지적을 번갈아 재촉하는 모양이 된다.
    #
    # 이 조합은 2회차 리뷰에서만 나타난다 — 1회차엔 남의 지적을 그 자리에서
    # exists 로 받고 끝나지만(force=false), 그다음 리뷰에서 closure 가 그걸
    # unresolved 로 판정하면 force 가 켜지고 마커 검사를 통째로 건너뛴다.
    #
    # force 가 마커 검사를 건너뛰어도 되는 건 **내가 전에 올린** 지적뿐이다. 이번
    # 리뷰에서 처음 나온 지적(comment_id 없음)은 force 여도 마커를 본다 — 남이 이미
    # 올린 것이면 받아만 둔다. 안 그러면 리마인드 묶음에 실려 남의 지적이 "지난
    # 리뷰의 아래 지적" 이라는 문구와 함께 내 이름으로 나간다(#10066: breadceo 가
    # 2분 전에 올린 지적을 그대로 재게시했다).
    fresh = []
    for f in postable:
        reminding = force and f["comment_id"] not in (None, "", "exists")
        if not reminding and any(
                feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            db.set_finding_status(c, f["id"], "posted", comment_id="exists")
        else:
            fresh.append(f)

    if not fresh:
        # 조용히 끝내면 "댓글 없이 댓글완료"로 남아 원인을 못 찾는다.
        db.set_status(c, card["id"], "commented")
        db.log_event(c, "comment_nothing_to_post", card["key"],
                     {"force": force, "postable": len(postable),
                      "held_author_decision": len(held),
                      "card_findings": len(db.findings_for_card(c, card["id"]))})
        return

    if force:  # 1회성 플래그 — 게시할 게 확정된 뒤에만 소진
        meta.pop("force_post", None)
        c.execute("UPDATE cards SET payload=? WHERE id=?",
                  (json.dumps(meta, ensure_ascii=False), card["id"]))

    # "지난 리뷰의 아래 지적…" 은 묶음 전부가 내가 전에 올린 것일 때만 참이다.
    # 처음 올리는 지적이 섞이면 기본 인트로로 낸다.
    if force and any(f["comment_id"] in (None, "", "exists") for f in fresh):
        intro = ""
    subject = _review_subject(policy)
    mention = force or not already
    targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent)
    body = render_bundle(targets, fresh, mention=mention, intro=intro,
                         subject=subject,
                         feedback_subject=_feedback_subject(policy, posted_bodies))
    fps = [f["fp"] for f in fresh]
    # Verification can take minutes; close the head-change window once more right
    # before this irreversible post.
    if not monitor.guard_current_head(c, card, "comment_stale_skipped", "comment-stale"):
        return
    if silent:
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id="SILENT")
        db.log_event(c, "comment_silent", card["key"], {"fps": fps, "body": body})
    elif effective_dry_run:
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id="DRYRUN")
        db.log_event(c, "comment_dryrun", card["key"], {"fps": fps, "body": body})
    else:
        out = ghclient.pr_comment(repo, pr, body)
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id=out or "posted")
        db.log_event(c, "comment_posted", card["key"], {"fps": fps, "url": out})

    db.set_status(c, card["id"], "commented")


def publish_dryrun(c, card) -> bool:
    """Operator override: publish a previously rendered dry-run bundle."""
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    intro = meta.get("intro", "")
    dry = c.execute(
        "SELECT * FROM findings WHERE card_id=? AND comment_id='DRYRUN' ORDER BY id",
        (card["id"],),
    ).fetchall()
    if not dry:
        return False

    existing = ghclient.list_review_comments(repo, pr)
    posted_bodies = [com["body"] for com in existing if com.get("body")]
    already = any("hermes:fp" in b for b in posted_bodies)
    fresh = []
    for f in dry:
        if any(feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            db.set_finding_status(c, f["id"], "posted", comment_id="exists")
        else:
            fresh.append(f)
    if not fresh:
        db.set_status(c, card["id"], "commented")
        return True

    subject = _review_subject(policy)
    mention = not already
    targets = _resolve_mention_targets(repo, pr, meta, fetch=mention)
    body = render_bundle(targets, fresh, mention=mention, intro=intro,
                         subject=subject,
                         feedback_subject=_feedback_subject(policy, posted_bodies))
    if not monitor.guard_current_head(c, card, "comment_stale_skipped", "comment-stale"):
        return False
    out = ghclient.pr_comment(repo, pr, body)
    for f in fresh:
        db.set_finding_status(c, f["id"], "posted", comment_id=out or "posted")
    db.log_event(c, "comment_dryrun_published", card["key"],
                 {"fps": [f["fp"] for f in fresh], "url": out, "body": body})
    db.set_status(c, card["id"], "commented")
    return True
