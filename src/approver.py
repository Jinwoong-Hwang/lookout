"""prapprover (ADR-005, human-gated).

An approve card is created BLOCKED. It does nothing until the operator unblocks
it (`hermes unblock <id>`), which flips it to 'approving'. Even then, approval
only fires after re-resolving head + checks. Approval is NEVER automatic.
"""
from contextlib import contextmanager
import fcntl
import json
import os
import threading

from . import commenter, db, ghclient, keys, notify, profiles, router
from .config import CFG, path as cfg_path

_APPROVE_THREAD_LOCK = threading.Lock()


@contextmanager
def _approve_lock():
    """Serialize process_gate across dashboard async unblock and tick without blocking on tick.lock."""
    db_path = CFG.get("db_path") or ""
    if not db_path or db_path == ":memory:":
        with _APPROVE_THREAD_LOCK:
            yield
        return
    lock_path = cfg_path(os.path.join(os.path.dirname(db_path), "approve.lock"))
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with _APPROVE_THREAD_LOCK:
        fd = open(lock_path, "w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                fd.close()


def _deferred_non_blocking_findings(c, repo: str, pr: int, head: str, meta: dict | None = None) -> list:
    """Non-blocking/nit findings deferred from commenter into the unified Approve review (M3).

    Prefers explicit `meta['deferred_finding_ids']` (handles findings reattached across heads),
    falling back to `(repo, pr, head)` only for legacy/test cards without that field.
    """
    if isinstance(meta, dict) and "deferred_finding_ids" in meta:
        ids = [int(x) for x in (meta.get("deferred_finding_ids") or []) if str(x).isdigit()]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return c.execute(
            f"""SELECT * FROM findings
                WHERE id IN ({placeholders}) AND status='confirmed'
                  AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
                ORDER BY id""",
            tuple(ids),
        ).fetchall()
    return c.execute(
        """SELECT * FROM findings
           WHERE repo=? AND pr_number=? AND head_sha=? AND status='confirmed'
             AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
           ORDER BY id""",
        (repo, pr, head),
    ).fetchall()


def _flush_deferred_as_comment(c, card, policy: dict, deferred_nb: list, reason: str,
                               deferred_large_notice: str = ""):
    """M1: when an Approve review is skipped (e.g. already approved externally on GitHub),
    flush deferred non-blocking findings / large-PR notice as a normal PR comment so feedback is not lost."""
    if not deferred_nb and not deferred_large_notice:
        return
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"] or ""
    meta = json.loads(card["payload"]) if card["payload"] else {}
    comment_policy = policy.get("comment_policy", "global")
    silent = comment_policy == "silent"
    # N5: align with commenter.py dry-run precedence
    effective_dry_run = bool(CFG["dry_run_comments"]) or comment_policy == "dry_run"
    targets = commenter._resolve_mention_targets(repo, pr, meta, fetch=not silent)
    body = commenter.render_hybrid_bundle(
        targets, deferred_nb, repo=repo, head_sha=head, meta=meta,
        mention=True, force=False, lgtm_ready=True,
        large_pr_notice=deferred_large_notice,
    )
    fps = [f["fp"] for f in deferred_nb]
    if silent:
        for f in deferred_nb:
            db.set_finding_status(c, f["id"], "posted", comment_id="SILENT")
        db.log_event(c, "deferred_flushed_silent", card["key"], {"reason": reason, "fps": fps})
    elif effective_dry_run:
        for f in deferred_nb:
            db.set_finding_status(c, f["id"], "posted", comment_id="DRYRUN")
        db.log_event(c, "deferred_flushed_dryrun", card["key"], {"reason": reason, "fps": fps})
    else:
        out = ghclient.pr_comment(repo, pr, body)
        for f in deferred_nb:
            db.set_finding_status(c, f["id"], "posted", comment_id=out or "posted")
        db.log_event(c, "deferred_flushed_comment", card["key"], {"reason": reason, "fps": fps, "url": out})


def _build_hybrid_approve_body(c, card) -> str:
    """0-LLM fact-based pio-aligned LGTM / LGTM with comments approval body (preserves 🤖 prefix)."""
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"] or ""
    try:
        meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        if not isinstance(meta, dict):
            meta = {}
    except ValueError:
        meta = {}

    st = db.get_pr_review_state(c, repo, pr) or {}
    att = c.execute(
        """SELECT file_diff_hashes, included_file_hashes
           FROM review_attempts
           WHERE repo=? AND pr_number=? AND head_sha=? AND status='completed'
           ORDER BY seq DESC LIMIT 1""",
        (repo, pr, head),
    ).fetchone()
    try:
        cur_hashes = json.loads(att["file_diff_hashes"] or "{}") if att and att["file_diff_hashes"] else {}
    except ValueError:
        cur_hashes = {}
    reviewed_hashes = st.get("reviewed_file_hashes") or {}
    waived_hashes = st.get("waived_file_hashes") or {}

    reviewed_cur = [p for p, h in cur_hashes.items() if reviewed_hashes.get(p) == h]
    waived_cur = [p for p, h in cur_hashes.items() if waived_hashes.get(p) == h and reviewed_hashes.get(p) != h]

    resolved_blocking = c.execute(
        """SELECT COUNT(*) n FROM findings
           WHERE repo=? AND pr_number=? AND status='resolved'
             AND COALESCE(blocking_level, 'blocking') IN ('', 'blocking')""",
        (repo, pr),
    ).fetchone()["n"]
    decided_blocking = c.execute(
        """SELECT COUNT(*) n FROM findings
           WHERE repo=? AND pr_number=? AND status IN ('deferred', 'dismissed')
             AND COALESCE(blocking_level, 'blocking') IN ('', 'blocking')""",
        (repo, pr),
    ).fetchone()["n"]
    deferred_nb = _deferred_non_blocking_findings(c, repo, pr, head, meta)
    deferred_large_notice = (meta.get("deferred_large_notice") or "").strip()
    non_blocking_cur = c.execute(
        """SELECT COUNT(*) n FROM findings
           WHERE repo=? AND pr_number=? AND head_sha=? AND status='posted'
             AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
             AND COALESCE(comment_id, '') NOT IN ('', 'DRYRUN', 'SILENT', 'exists')""",
        (repo, pr, head),
    ).fetchone()["n"]

    has_comments = (len(deferred_nb) + non_blocking_cur) > 0 or bool(deferred_large_notice)
    heading = f"🤖 {head} 기준 LGTM with comments" if has_comments else f"🤖 {head} 기준 LGTM"

    # Line 1: - 검토:
    if cur_hashes:
        def _is_test_or_doc(path: str) -> bool:
            pl = path.lower()
            return ("__tests__" in pl or ".test." in pl or ".spec." in pl
                    or pl.endswith((".md", ".mdx", ".txt")))
        raw_src = reviewed_cur or list(cur_hashes.keys())
        sample_src = sorted(raw_src, key=lambda p: (1 if _is_test_or_doc(p) else 0, p))
        sample_names = [f"`{os.path.basename(p)}`" for p in sample_src[:3]]
        extra = len(sample_src) - len(sample_names)
        sample_str = ", ".join(sample_names) + (f" 외 {extra}개" if extra > 0 else "")
        waive_str = f" · 면제 {len(waived_cur)}개" if waived_cur else ""
        review_line = f"- 검토: 변경 파일 {len(reviewed_cur)}/{len(cur_hashes)}개 ({sample_str}){waive_str}."
    else:
        review_line = f"- 검토: PR head `{head[:10]}` 기준 정적 확인."

    # Line 2: - 정적 확인:
    confirm_bits = []
    if resolved_blocking:
        confirm_bits.append(f"기존 차단 지적 {resolved_blocking}건 해소")
    if decided_blocking:
        confirm_bits.append(f"작성자 결정 {decided_blocking}건 수용")
    if deferred_nb:
        confirm_bits.append(f"참고용 비차단 {len(deferred_nb)}건 아래 기재")
    if non_blocking_cur:
        confirm_bits.append(f"참고용 비차단 {non_blocking_cur}건은 리뷰 댓글에 남김")
    suffix = f" ({', '.join(confirm_bits)})" if confirm_bits else ""
    confirm_line = f"- 정적 확인: 신규 차단 결함 없음{suffix}."

    # Line 3: - 미검증:
    unverified_bits = ["테스트 실행 및 실기기·실서버 런타임 동작"]
    omitted_code = [p for p in (meta.get("omitted_code_files") or []) if p]
    omitted_td = len(meta.get("omitted_test_doc_files") or [])
    if omitted_code:
        om_names = [f"`{os.path.basename(p)}`" for p in omitted_code[:3]]
        om_extra = len(omitted_code) - len(om_names)
        om_str = ", ".join(om_names) + (f" 외 {om_extra}개" if om_extra > 0 else "")
        unverified_bits.append(f"diff 예산으로 미검토된 프로덕션 파일 {len(omitted_code)}개({om_str})")
    if waived_cur:
        unverified_bits.append(f"면제된 미검토 파일 {len(waived_cur)}개")
    if omitted_td:
        unverified_bits.append(f"diff 예산으로 생략된 테스트·문서 {omitted_td}개")
    if meta.get("sync_human_check"):
        unverified_bits.append("sync PR 병합 영향(검수자 확인으로 해제)")
    if meta.get("slot_reduced"):
        unverified_bits.append("단일 등록 에이전트로 2-슬롯 교차 검토 축소")
    unverified_line = f"- 미검증: {', '.join(unverified_bits)}."

    lines = [heading, "", review_line, confirm_line, unverified_line]
    if deferred_large_notice or deferred_nb:
        lines.append("")
    if deferred_large_notice:
        clean_notice = deferred_large_notice.replace(commenter.LARGE_PR_NOTICE_MARKER, "").strip()
        clean_notice = clean_notice.lstrip("> ").strip()
        lines.append(f"- **[비차단] PR 규모 안내**: {clean_notice}\n{commenter.LARGE_PR_NOTICE_MARKER}")
    for f in deferred_nb:
        lines.append(commenter._hybrid_non_blocking_item(f, repo, head))
    return "\n".join(lines)


def _archive_older_done_cards(c, repo: str, pr: int, keep_card_id: int):
    """Ensure only the latest done card per PR remains in the merge-waiting lane."""
    rows = c.execute(
        "SELECT id, key, head_sha FROM cards WHERE repo=? AND pr_number=? AND status='done' AND id != ?",
        (repo, pr, keep_card_id),
    ).fetchall()
    for r in rows:
        db.set_status(c, r["id"], "archived")
        db.log_event(c, "done_superseded", r["key"], {"replaced_by": keep_card_id})


def _attach_merge_status(c, card_id: int, info: dict | None):
    ms = ghclient.merge_status_from_pr_info(info)
    if ms:
        db.merge_payload(c, card_id, {"merge_status": ms})


def preview_approve_body(c, card) -> str:
    """Return the exact approval comment body that will be posted when approved (0-LLM)."""
    policy = profiles.policy_from_card(card)
    if profiles.pipeline_of(card, policy) == "hybrid":
        return _build_hybrid_approve_body(c, card)
    return "🤖 LGTM — Lookout 자동 리뷰 통과 후 검수자 승인."


def create_gate(c, review_card):
    """Create the blocked approve card after an LGTM review, archive the review card.
    머지/닫힘 또는 stale head면 게이트를 만들지 않고 그냥 archive."""
    current = c.execute("SELECT status FROM cards WHERE id=?", (review_card["id"],)).fetchone()
    if not current or current["status"] != "lgtm":
        return
    repo, pr, head = review_card["repo"], review_card["pr_number"], review_card["head_sha"]
    policy = profiles.policy_from_card(review_card)
    if not policy.get("approval_allowed"):
        db.set_status(c, review_card["id"], "done")
        db.log_event(c, "approve_gate_skipped_policy", review_card["key"],
                     {"profile_type": policy.get("profile_type"), "mode": policy.get("mode")})
        return
    info = ghclient.pr_view(repo, pr)
    if info.get("state") != "OPEN" or info.get("headRefOid") != head:
        db.set_status(c, review_card["id"], "archived")
        db.log_event(c, "lgtm_no_gate", review_card["key"],
                     {"state": info.get("state"), "stale": info.get("headRefOid") != head})
        return
    # 본인 PR은 self-approve 불가 → 게이트 없이 'done'(완료·머지대기)으로. 머지되면
    # monitor/poller가 archive. (이전엔 archived로 바로 사라졌음)
    if (info.get("author") or {}).get("login") == ghclient.my_login():
        _attach_merge_status(c, review_card["id"], info)
        db.set_status(c, review_card["id"], "done")
        _archive_older_done_cards(c, repo, pr, review_card["id"])
        db.log_event(c, "lgtm_own_pr", review_card["key"], {"note": "본인 PR — 리뷰 통과, 머지 대기"})
        return
    # payload comes off the DB row as a JSON string; parse so upsert re-encodes once
    meta = json.loads(review_card["payload"]) if review_card["payload"] else None
    akey = keys.approve_key(repo, pr, head)
    gate = db.get_card(c, akey)
    opened = False
    if gate is None:
        db.upsert_card(c, akey, "approve", repo, pr, status="approve_blocked",
                       head_sha=head, blocked=1, payload=meta)
        db.log_event(c, "approve_gate_created", akey, {"head": head})
        opened = True
    elif gate["status"] == "archived":
        c.execute("UPDATE cards SET payload=? WHERE id=?",
                  (json.dumps(meta, ensure_ascii=False), gate["id"]))
        db.set_status(c, gate["id"], "approve_blocked", blocked=1)
        db.log_event(c, "approve_gate_reactivated", akey, {"head": head})
        opened = True
    db.set_status(c, review_card["id"], "archived")
    if opened:
        _notify_gate(repo, pr, meta)


def _notify_gate(repo, pr, meta):
    """승인 대기로 들어오면 macOS 알림 — 사람이 눌러야 승인이 나가는 유일한 단계라서.
    같은 PR 은 group 이 같아 새 head 의 알림이 옛 알림을 대체한다. 누르면 대시보드가 열린다.
    notify.send 는 예외를 삼키므로 알림 실패가 게이트 생성을 되돌리지 않는다."""
    meta = meta if isinstance(meta, dict) else {}
    title = str(meta.get("title") or "").strip()
    author = str(meta.get("author") or "").strip()
    port = int(CFG.get("dashboard_port", 8788))
    notify.send(
        "Lookout — 승인 대기",
        f"{repo}#{pr} {title}".strip()[:200],
        subtitle=(f"{author} · " if author else "") + "LGTM — 대시보드에서 승인",
        group=f"lookout-approve-{repo}#{pr}",
        open_url=f"http://127.0.0.1:{port}/",
    )


def _checks_ok(info) -> bool:
    rollup = info.get("statusCheckRollup") or []
    if not rollup:
        return False
    ok = {"SUCCESS", "SKIPPED", "NEUTRAL"}
    for ch in rollup:
        status = (ch.get("status") or "").upper()
        conclusion = (ch.get("conclusion") or "").upper()
        state = (ch.get("state") or "").upper()
        if status and status != "COMPLETED":
            return False
        if conclusion:
            if conclusion not in ok:
                return False
            continue
        if state and state not in ok:
            return False
        if not state and not conclusion:
            return False
    return True


def process_gate(c, card):
    """Only runs once operator unblocked the card (status='approving')."""
    with _approve_lock():
        _process_gate_locked(c, card)


def _process_gate_locked(c, card):
    current = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
    if not current or current["status"] != "approving":
        return
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    policy = profiles.policy_from_card(card)
    if not policy.get("approval_allowed"):
        db.set_status(c, card["id"], "done")
        db.log_event(c, "approve_skipped_policy", card["key"],
                     {"profile_type": policy.get("profile_type"), "mode": policy.get("mode")})
        return
    info = ghclient.pr_view(repo, pr)

    # ADR-007: stale head -> supersede instead of repeat-unblock
    if info.get("state") != "OPEN" or info["headRefOid"] != head:
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "approve_superseded", card["key"],
                     {"old": head, "new": info.get("headRefOid"), "state": info.get("state")})
        if info.get("state") == "OPEN":
            router.ensure_pr_cards(c, repo, pr, source="approve-superseded")
        return

    is_hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    import json as _json
    card_meta = _json.loads(card["payload"]) if card["payload"] else {}
    deferred_nb = _deferred_non_blocking_findings(c, repo, pr, head, card_meta) if is_hybrid else []
    deferred_large_notice = (card_meta.get("deferred_large_notice") or "").strip() if is_hybrid else ""

    # 내가 이미 approve 한 경우에만 skip. (남이 승인했어도 내 명의로는 approve)
    if ghclient.my_approved(repo, pr, head):
        if deferred_nb or deferred_large_notice:
            _flush_deferred_as_comment(
                c, card, policy, deferred_nb, reason="approve_already_by_me",
                deferred_large_notice=deferred_large_notice,
            )
        _attach_merge_status(c, card["id"], info)
        db.set_status(c, card["id"], "done")
        _archive_older_done_cards(c, repo, pr, card["id"])
        db.log_event(c, "approve_already_by_me", card["key"], {"head": head})
        return

    # CI 체크 실패는 머지의 문제이지 '승인'을 막을 이유는 아님 — 사람이 이미 unblock으로
    # 결정했으므로 경고만 남기고 진행 (체크 게이트는 정보성).
    if not _checks_ok(info):
        db.log_event(c, "approve_checks_failing_proceed", card["key"],
                     {"note": "CI 실패하지만 사람이 승인 결정 → 진행"})

    body = preview_approve_body(c, card)
    if CFG["dry_run_approve"]:
        for f in deferred_nb:
            db.set_finding_status(c, f["id"], "posted", comment_id="DRYRUN")
        db.log_event(c, "approve_dryrun", card["key"], {"would_approve": True, "body": body})
    else:
        ghclient.pr_approve(repo, pr, body)
        for f in deferred_nb:
            db.set_finding_status(c, f["id"], "posted", comment_id="APPROVED")
        db.log_event(c, "approve_done", card["key"], {"body": body})
    _attach_merge_status(c, card["id"], info)
    db.set_status(c, card["id"], "done")
    _archive_older_done_cards(c, repo, pr, card["id"])
