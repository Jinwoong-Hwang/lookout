"""follow-up monitor: track PR lifecycle and supersede stale review cards.

Head-change re-review is primarily driven by webhooks/poller (which create a new
review card for the new head). Monitor is the deterministic fallback + cleanup:
closed/merged PRs are archived, stale commented cards are superseded.
"""
from . import db, feedback, ghclient, router


def guard_current_head(c, card, event_type: str, source: str) -> bool:
    """Stop a downstream mutation when the reviewed head is no longer current.

    Monitor's periodic supersession (process_active_stale) only runs each tick,
    so a review that passed minutes ago can still reach an irreversible step
    (e.g. posting a comment) after the author force-pushed. Re-check the head
    synchronously right before that step: if it moved — or the PR closed —
    archive this stale card and re-queue a fresh review for the current head.
    """
    info = ghclient.pr_view(card["repo"], card["pr_number"])
    current = info.get("state") == "OPEN" and info.get("headRefOid") == card["head_sha"]
    if current:
        return True
    db.set_status(c, card["id"], "archived")
    db.log_event(c, event_type, card["key"],
                 {"old": card["head_sha"], "new": info.get("headRefOid"),
                  "state": info.get("state")})
    if info.get("state") == "OPEN":
        router.ensure_pr_cards(c, card["repo"], card["pr_number"], source=source)
    return False


def process_root(c, card, info=None):
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        # PR 머지/닫힘 → 그 PR의 모든 카드 archive (done 포함 — 머지됐으니 목록서 제거)
        rows = c.execute(
            "SELECT id FROM cards WHERE repo=? AND pr_number=? AND status != 'archived'",
            (card["repo"], card["pr_number"]),
        ).fetchall()
        for r in rows:
            db.set_status(c, r["id"], "archived")
        db.log_event(c, "pr_closed_archived", card["key"], {"state": info.get("state")})
        return
    # keep root head fresh
    db.upsert_card(c, card["key"], "root", card["repo"], card["pr_number"],
                   status="monitoring", head_sha=info["headRefOid"])


def process_commented(c, card, info=None):
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state")})
        return
    if info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid")})


def process_active_stale(c, card, info=None):
    """Archive in-flight review cards that belong to an older PR head."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state"), "status": card["status"]})
        return
    if info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state"), "status": card["status"]})


def process_approve_stale(c, card, info=None):
    """승인대기(approve_blocked) 카드가 옛 head면 정리 — 그 사이 새 head로 재리뷰
    중인 카드가 따로 있으므로 유령 게이트를 archive. (현재 head 게이트는 그대로 둠)"""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN" or info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "approve_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state")})


def process_triage(c, card, info=None):
    """Drop a waiting (un-started) card if its head is no longer current."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN" or info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "triage_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid")})
