"""Explicit dashboard review decisions. A COMMENT never enters the approval queue."""
import hashlib
import json
import uuid

from . import approver, db, ghclient, profiles, settings
from .config import CFG

STALE = "리뷰 상태나 본문이 변경되었습니다. 카드를 다시 열어 확인해 주세요."
UNKNOWN = "코멘트 전송 결과를 확인하지 못했습니다. 게시 결과 확인으로 GitHub 기록을 조회하세요."


def _error(reason):
    return {"ok": False, "reason": reason}


def _read(c, card_id):
    return c.execute("SELECT * FROM cards WHERE id=? AND kind='approve'", (card_id,)).fetchone()


def _meta(card):
    return json.loads(card["payload"] or "{}")


def _paused(c, policy):
    return (settings.is_post_paused(c) or CFG["dry_run_comments"]
            or policy.get("comment_policy", "global") in ("silent", "dry_run"))


def preview(c, card):
    """Bind the user's decision to the exact gate, head and generated evidence."""
    meta = _meta(card)
    receipt = meta.get("review_comment_receipt")
    after = bool(receipt and not meta.get("approved_after_comment"))
    if card["status"] != "approve_blocked" and not (card["status"] == "done" and after):
        return None
    policy = profiles.policy_from_card(card)
    clean_card = dict(card, payload=json.dumps({**meta, "operator_approve_note": ""}))
    approve = approver.preview_approve_body(c, clean_card)
    _, newline, rest = approve.partition("\n")
    comment = "" if after else "검토한 범위에서 차단할 문제는 발견하지 못했습니다." + newline + rest
    frozen = [card["id"], card["status"], card["head_sha"], meta.get("review_card_id"),
              meta.get("deferred_finding_ids"), comment, approve, after, CFG["dry_run_approve"]]
    return {
        "revision": hashlib.sha256(json.dumps(frozen).encode()).hexdigest(),
        "comment": comment, "approve": approve, "after_comment": after,
        "comment_disabled": _paused(c, policy),
        "approval_dry_run": bool(CFG["dry_run_approve"]),
        "can_approve": bool(policy.get("approval_allowed") and not settings.is_post_paused(c)
                            and not (after and CFG["dry_run_approve"])),
    }


def _complete(c, card, pending, review):
    if (not isinstance(review, dict) or review.get("state") != "COMMENTED"
            or review.get("commit_id") != card["head_sha"] or not review.get("id")
            or pending["marker"] not in (review.get("body") or "")):
        return _error(UNKNOWN)
    url = review.get("html_url") or ""
    with db.immediate_tx(c):
        fresh = _read(c, card["id"])
        if (not fresh or fresh["status"] != "review_posting"
                or (_meta(fresh).get("pending_review_comment") or {}).get("marker") != pending["marker"]):
            return _error(STALE)
        for finding in pending["findings"]:
            if not approver._mark_deferred_row(c, finding, url or "posted"):
                db.log_event(c, "deferred_row_changed_during_send", card["key"], {"id": finding["id"]})
        receipt = {"id": review["id"], "url": url, "body": pending["body"], "ts": db.now(),
                   "already_approved": pending["already_approved"]}
        db.merge_payload(c, card["id"], {"review_comment_receipt": receipt, "pending_review_comment": None,
                                         "operator_approve_note": "", "deferred_large_notice": "",
                                         "approved_after_comment": False})
        db.gate(c, fresh, "done", blocked=0, event="review_comment_done",
                detail={"head": card["head_sha"], "review_id": review["id"], "url": url})
        approver._archive_older_done_cards(c, card["repo"], card["pr_number"], card["id"])
    return {"ok": True, "mode": "comment", "url": url}


def _recover(c, card, reset):
    pending = _meta(card).get("pending_review_comment")
    if card["status"] != "review_posting" or not pending:
        return _error(STALE)
    review = ghclient.find_review_comment(card["repo"], card["pr_number"], card["head_sha"], pending["marker"])
    if review:
        return _complete(c, card, pending, review)
    if not reset:
        return {"ok": False, "not_found": True, "reason": "GitHub에서 이 코멘트를 아직 찾지 못했습니다."}
    with db.immediate_tx(c):
        if not db.gate(c, card, "approve_blocked", blocked=1, event="review_comment_reset"):
            return _error(STALE)
        db.merge_payload(c, card["id"], {"pending_review_comment": None})
    return {"ok": True, "mode": "reset"}


def submit(c, card_id, data):
    action = data.get("action")
    if action not in ("review_comment", "review_approve", "review_check", "review_reset"):
        return _error(STALE)
    with approver._approve_lock():
        card = _read(c, card_id)
        if not card or not card["head_sha"] or data.get("head_sha") != card["head_sha"]:
            return _error(STALE)
        if action in ("review_check", "review_reset"):
            return _recover(c, card, action == "review_reset")
        raw_note = data.get("note") or ""
        if not isinstance(raw_note, str) or len(raw_note) > approver.MAX_APPROVE_NOTE_CHARS:
            return _error("추가 문구는 1,200자까지 입력할 수 있습니다.")
        note = approver.sanitize_approve_note(raw_note)
        if action == "review_comment":
            if card["status"] != "approve_blocked" or raw_note:
                return _error(STALE)
            if _paused(c, profiles.policy_from_card(card)):
                return _error("코멘트 게시가 비활성화되어 있습니다.")
            repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
            prior = ghclient.my_approved(repo, pr, head)
            info = ghclient.pr_view(repo, pr, timeout=15)
            if info.get("state") != "OPEN" or info.get("headRefOid") != head or info.get("isDraft"):
                return _error("PR이 닫혔거나 초안 또는 다른 커밋으로 바뀌었습니다.")
        with db.immediate_tx(c):
            fresh = _read(c, card_id)
            if not fresh or fresh["status"] != card["status"] or fresh["head_sha"] != card["head_sha"]:
                return _error(STALE)
            policy = profiles.policy_from_card(fresh)
            if not policy.get("approval_allowed") or settings.is_post_paused(c):
                return _error("저장소 정책 또는 게시 일시 정지 상태를 확인하세요.")
            blockers = approver.current_blockers(c, fresh)
            if blockers or db.open_foreign_blocking_findings_count(c, fresh["repo"], fresh["pr_number"]):
                return _error("미해결 차단 사유가 있어 게시할 수 없습니다. 리뷰 상세를 확인하세요.")
            view = preview(c, fresh)
            if not view or data.get("revision") != view["revision"]:
                return _error(STALE)
            if action == "review_approve":
                if data.get("confirm_approval") is not True or not view["can_approve"]:
                    return _error("GitHub 승인 의사를 확인하세요.")
                if not db.gate(c, fresh, "approving", blocked=0, event="operator_unblock"):
                    return _error(STALE)
                db.merge_payload(c, card_id, {"operator_approve_note": note})
                return {"ok": True, "mode": "approve"}
            if view["after_comment"] or view["comment_disabled"]:
                return _error(STALE)
            findings = approver._deferred_non_blocking_findings(c, repo, pr, head, _meta(fresh)) \
                if profiles.pipeline_of(fresh) == "hybrid" else []
            pending = {"marker": f"<!-- lookout:review-comment:{uuid.uuid4().hex} -->",
                       "body": view["comment"], "already_approved": prior,
                       "findings": [{k: row[k] for k in ("id", "card_id", "status", "comment_id", "updated_at")}
                                    for row in findings]}
            if not db.gate(c, fresh, "review_posting", blocked=1, event="review_comment_started"):
                return _error(STALE)
            db.merge_payload(c, card_id, {"pending_review_comment": pending})
        # No database transaction spans the POST. A crash leaves a recoverable, non-approvable card.
        try:
            review = ghclient.pr_review_comment(repo, pr, pending["body"] + "\n\n" + pending["marker"], head)
        except Exception:
            return _error(UNKNOWN)
        return _complete(c, card, pending, review)
