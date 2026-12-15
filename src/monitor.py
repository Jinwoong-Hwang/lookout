"""follow-up monitor: track PR lifecycle and supersede stale review cards.

Head-change re-review is primarily driven by webhooks/poller (which create a new
review card for the new head). Monitor is the deterministic fallback + cleanup:
closed/merged PRs are archived, stale commented cards are superseded.
"""
import json

from . import approver, commenter, db, feedback, ghclient, health, profiles, relax, router, worktree


def _sync_card_live_meta(c, card, info: dict | None):
    """Persist normalized `merge_status` and `pr_activity` into card payload without bumping `cards.updated_at`."""
    ms = ghclient.merge_status_from_pr_info(info)
    act = ghclient.pr_activity_from_pr_info(info)
    if not ms and not act:
        return
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
    try:
        cur = json.loads(row["payload"]) if row and row["payload"] else {}
        if not isinstance(cur, dict):
            cur = {}
    except ValueError:
        cur = {}
    changed = False
    if ms:
        prev_ms = cur.get("merge_status") if isinstance(cur.get("merge_status"), dict) else {}
        if {k: v for k, v in prev_ms.items() if k != "synced_at"} != {k: v for k, v in ms.items() if k != "synced_at"} or "merge_status" not in cur:
            changed = True
        cur["merge_status"] = ms
    if act:
        prev_act = cur.get("pr_activity") if isinstance(cur.get("pr_activity"), dict) else {}
        if {k: v for k, v in prev_act.items() if k != "synced_at"} != {k: v for k, v in act.items() if k != "synced_at"} or "pr_activity" not in cur:
            changed = True
        cur["pr_activity"] = act
    if changed or (ms and card["status"] == "done"):
        c.execute("UPDATE cards SET payload=? WHERE id=?",
                  (json.dumps(cur, ensure_ascii=False), card["id"]))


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
            "SELECT * FROM cards WHERE repo=? AND pr_number=? AND status != 'archived'",
            (card["repo"], card["pr_number"]),
        ).fetchall()
        for r in rows:
            if r["kind"] == "review" and r["status"] in ("reviewing", "verifying"):
                _supersede_running_attempt(c, r["key"])
                if r["head_sha"]:
                    worktree.kill_review_process(card["repo"], card["pr_number"], head_sha=r["head_sha"])
            # Astra F3: 진행 중·게시 직전 review 카드는 게시 전 정리와 같은 소유권별 정리로 닫는다
            # (running attempt·고아 confirmed/NULL 후보 0, replacement 0). 이미 처리된 카드는 CAS 로 멱등.
            if r["kind"] == "review" and r["status"] in ("intake", "reviewing", "verifying", "commenting"):
                if commenter.close_out_review_card(c, r, info):
                    continue
                if c.execute("SELECT status FROM cards WHERE id=?", (r["id"],)).fetchone()["status"] == "archived":
                    continue
            db.set_status(c, r["id"], "archived")
        db.log_event(c, "pr_closed_archived", card["key"], {"state": info.get("state")})
        return
    # keep root head fresh
    db.upsert_card(c, card["key"], "root", card["repo"], card["pr_number"],
                   status="monitoring", head_sha=info["headRefOid"])
    # M12: detect relax protocol issue comments from root monitor cursor
    relax.maybe_sync_from_root(c, card["repo"], card["pr_number"], info)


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
    else:
        health.observe_scalar_state(c, card["repo"], card["pr_number"], info)
        health.observe_live_pr_meta(c, card["repo"], card["pr_number"], card["head_sha"] or "", info)


def process_active_stale(c, card, info=None):
    """Archive in-flight review cards that belong to an older PR head,
    terminate the obsolete head's LLM process, and immediately create the new-head card."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        feedback.snapshot_pr(c, card["repo"], card["pr_number"], "pr_closed", pr_info=info)
        if card["status"] in ("reviewing", "verifying"):
            _supersede_running_attempt(c, card["key"])
        # Astra F3: 종료 PR 은 소유권별 정리(미게시 후보 superseded·내 리마인드 unresolved·running attempt 마감).
        if not commenter.close_out_review_card(c, card, info):
            db.set_status(c, card["id"], "archived")
            _supersede_running_attempt(c, card["key"])
        db.log_event(c, "review_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state"), "status": card["status"]})
        _kill_if_active_llm(card)
        return
    if (info.get("isDraft") and info["headRefOid"] == card["head_sha"]
            and card["status"] == "commenting" and profiles.pipeline_of(card) == "hybrid"):
        # Astra r2 M3: 같은 head 의 draft 관측을 payload 에 남긴다 — 직후 commenter 의 PR 조회가
        # 실패해도(fail-open) 이 관측으로 게시를 보류한다. 해제는 commenter 의 성공한 OPEN·non-draft 관측뿐.
        meta = json.loads(card["payload"]) if card["payload"] else {}
        if not (isinstance(meta, dict) and meta.get("draft_hold")):
            db.merge_payload(c, card["id"], {"draft_hold": card["head_sha"] or ""})
            db.log_event(c, "monitor_draft_observed", card["key"], {"head": card["head_sha"]})
        return
    if info["headRefOid"] != card["head_sha"]:
        if card["status"] == "commenting" and profiles.pipeline_of(card) == "hybrid":
            # M5: hybrid 게시 직전 카드는 commenter 가 같은 fast loop 에서 head 이동을 판정한다
            # (무관 변경 증명 시 옛 SHA 기준 차단 게시 예외, 그 밖엔 소유권별 정리 + supersede).
            # Astra F2: 본 head 를 payload 에 남겨, commenter 의 PR 조회가 실패해도 이 관측을 잊지 않게 한다.
            # legacy 는 게시 직전 가드가 없으므로 아래 기존 archive + replacement 를 그대로 탄다.
            db.merge_payload(c, card["id"], {"monitor_observed_head": info.get("headRefOid") or ""})
            db.log_event(c, "monitor_commenting_delegated", card["key"],
                         {"old": card["head_sha"], "new": info.get("headRefOid")})
            return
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
    """승인대기(approve_blocked·review_posting) 카드가 옛 head면 정리 — 그 사이 새 head로 재리뷰
    중인 카드가 따로 있으므로 유령 게이트를 archive. (현재 head 게이트는 그대로 둠)"""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN" or info["headRefOid"] != card["head_sha"]:
        if card["status"] == "review_posting":
            with approver._approve_lock():
                cur = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
                if not cur or cur["status"] != "review_posting":
                    return
                db.set_status(c, card["id"], "archived")
                db.log_event(c, "approve_superseded", card["key"],
                             {"old": card["head_sha"], "new": info.get("headRefOid"),
                              "state": info.get("state")})
            return
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "approve_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid"),
                      "state": info.get("state")})
    else:
        health.observe_scalar_state(c, card["repo"], card["pr_number"], info)
        health.observe_live_pr_meta(c, card["repo"], card["pr_number"], card["head_sha"] or "", info)


def process_triage(c, card, info=None):
    """Drop a waiting (un-started) card if its head is no longer current; otherwise sync live conflict/age metadata."""
    info = info or ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN" or info["headRefOid"] != card["head_sha"]:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "triage_superseded", card["key"],
                     {"old": card["head_sha"], "new": info.get("headRefOid")})
    else:
        _sync_card_live_meta(c, card, info)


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
    _sync_card_live_meta(c, card, info)
