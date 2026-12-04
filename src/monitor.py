"""follow-up monitor: track PR lifecycle and supersede stale review cards.

Head-change re-review is primarily driven by webhooks/poller (which create a new
review card for the new head). Monitor is the deterministic fallback + cleanup:
closed/merged PRs are archived, stale commented cards are superseded.
"""
import json

from . import db, feedback, ghclient, router, worktree


def _supersede_running_attempt(c, card_key: str):
    c.execute(
        "UPDATE review_attempts SET status='superseded', updated_at=?"
        " WHERE attempt_id=? AND status='running'",
        (db.now(), card_key),
    )


def _kill_if_active_llm(card):
    if card["status"] in ("reviewing", "verifying") and card["head_sha"]:
        worktree.kill_review_process(card["repo"], card["pr_number"], head_sha=card["head_sha"])


def process_root(c, card, info=None):
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        # PR 머지/닫힘 → 그 PR의 모든 카드 archive (done 포함 — 머지됐으니 목록서 제거)
        rows = c.execute(
            "SELECT id, key, kind, status, head_sha FROM cards"
            " WHERE repo=? AND pr_number=? AND status != 'archived'",
            (card["repo"], card["pr_number"]),
        ).fetchall()
        for r in rows:
            db.set_status(c, r["id"], "archived")
            if r["kind"] == "review" and r["status"] in ("reviewing", "verifying"):
                _supersede_running_attempt(c, r["key"])
                if r["head_sha"]:
                    worktree.kill_review_process(card["repo"], card["pr_number"], head_sha=r["head_sha"])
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
    """Archive in-flight review cards that belong to an older PR head,
    terminate the obsolete head's LLM process, and immediately create the new-head card."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        db.set_status(c, card["id"], "archived")
        _supersede_running_attempt(c, card["key"])
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state"), "status": card["status"]})
        _kill_if_active_llm(card)
        return
    if info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        _supersede_running_attempt(c, card["key"])
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state"), "status": card["status"]})
        _kill_if_active_llm(card)
        if not info.get("isDraft"):
            try:
                router.ensure_pr_cards(c, card["repo"], card["pr_number"], source="monitor-superseded")
            except Exception as exc:  # noqa: BLE001 - best-effort replacement card
                db.log_event(c, "monitor_superseded_refresh_error", card["key"],
                             {"error": str(exc)[:200]})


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


def process_done(c, card, info=None):
    """Sync merge readiness for open merge-waiting (`done`) cards and archive closed/superseded ones."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "done_pr_closed_archived", card["key"],
                     {"state": info.get("state"), "head": card["head_sha"]})
        return
    cur_head = info.get("headRefOid") or ""
    if cur_head and card["head_sha"] and cur_head != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "done_superseded", card["key"],
                     {"old": card["head_sha"], "new": cur_head})
        return
    ms = ghclient.merge_status_from_pr_info(info)
    if ms:
        row = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
        try:
            cur = json.loads(row["payload"]) if row and row["payload"] else {}
            if not isinstance(cur, dict):
                cur = {}
        except ValueError:
            cur = {}
        cur["merge_status"] = ms
        # Preserve cards.updated_at (represents approval/done time) while refreshing live merge status
        c.execute("UPDATE cards SET payload=? WHERE id=?",
                  (json.dumps(cur, ensure_ascii=False), card["id"]))
