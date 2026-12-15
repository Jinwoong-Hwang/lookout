"""prapprover (ADR-005, human-gated).

An approve card is created BLOCKED. It does nothing until the operator unblocks
it (`hermes unblock <id>`), which flips it to 'approving'. Even then, approval
only fires after re-resolving head + checks. Approval is NEVER automatic.
"""
from contextlib import contextmanager
import fcntl
import json
import os
import re
import threading

from . import commenter, db, ghclient, keys, notify, profiles, router, settings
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


def _mark_deferred_row(c, f, comment_id: str) -> bool:
    """F4 + R3-3: Preserve any existing real published comment URL AND mid-POST operator decisions
    via pre-POST snapshot CAS (card_id, status, comment_id, updated_at)."""
    orig_cid = f["comment_id"] or ""
    ts = db.now()
    if db.is_my_post(orig_cid):
        cur = c.execute(
            "UPDATE findings SET status='posted', updated_at=? "
            "WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=? AND updated_at=?",
            (ts, f["id"], f["card_id"], f["status"], orig_cid, f["updated_at"]),
        )
    else:
        cur = c.execute(
            "UPDATE findings SET status='posted', comment_id=?, updated_at=? "
            "WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=? AND updated_at=?",
            (comment_id, ts, f["id"], f["card_id"], f["status"], orig_cid, f["updated_at"]),
        )
    return cur.rowcount == 1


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
    effective_dry_run = bool(CFG["dry_run_comments"]) or settings.is_post_paused(c) or comment_policy == "dry_run"
    targets = commenter._resolve_mention_targets(repo, pr, meta, fetch=not silent)
    body = commenter.render_hybrid_bundle(
        targets, deferred_nb, repo=repo, head_sha=head, meta=meta,
        mention=True, force=False, lgtm_ready=True,
        large_pr_notice=deferred_large_notice,
    )
    fps = [f["fp"] for f in deferred_nb]
    if silent:
        skipped = [f["fp"] for f in deferred_nb if not _mark_deferred_row(c, f, "SILENT")]
        if skipped:
            db.log_event(c, "deferred_row_changed_during_send", card["key"],
                         {"reason": reason, "fps": skipped, "comment_id": "SILENT"})
        db.log_event(c, "deferred_flushed_silent", card["key"], {"reason": reason, "fps": fps})
    elif effective_dry_run:
        skipped = [f["fp"] for f in deferred_nb if not _mark_deferred_row(c, f, "DRYRUN")]
        if skipped:
            db.log_event(c, "deferred_row_changed_during_send", card["key"],
                         {"reason": reason, "fps": skipped, "comment_id": "DRYRUN"})
        db.log_event(c, "deferred_flushed_dryrun", card["key"], {"reason": reason, "fps": fps})
    else:
        out = ghclient.pr_comment(repo, pr, body)
        skipped = [f["fp"] for f in deferred_nb if not _mark_deferred_row(c, f, out or "posted")]
        if skipped:
            db.log_event(c, "deferred_row_changed_during_send", card["key"],
                         {"reason": reason, "fps": skipped, "url": out})
        db.log_event(c, "deferred_flushed_comment", card["key"], {"reason": reason, "fps": fps, "url": out})


# hybrid 승인 미리보기의 보류 heading("🤖 {head} " 뒤). 이 heading 인 본문은 절대 승인으로 전송하지 않는다.
HOLD_HEADING_TAIL = "기준 승인 보류 — 잔여 차단 조건 해소 전에는 승인이 전송되지 않습니다"

# 운영자가 남(exists)의 차단 지적을 로컬에서 수용·해제했을 때 decision_evidence 에 남기는 값.
# 'operator override'(내 의견 철회)·작성자 결정과 구분해 이력·승인 본문에 다르게 표기한다(S1).
LOCAL_ACCEPT_EVIDENCE = "operator local accept (foreign)"

# 운영자가 비차단·참고(non_blocking/nit) 지적을 대시보드에서 삭제(제외)했을 때 decision_evidence 에 남기는 값.
NON_BLOCKING_DELETE_EVIDENCE = "operator removed non-blocking"

BLOCKER_LABELS = db.BLOCKER_LABELS


def _payload_of(card) -> dict:
    try:
        meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
    except (TypeError, ValueError):
        meta = {}
    return meta if isinstance(meta, dict) else {}


_GATE_SOURCE_STATUSES = ("archived", "done", "lgtm", "commented")


def _review_completed(c, review) -> bool:
    row = c.execute(
        "SELECT 1 FROM review_attempts WHERE attempt_id=? AND status='completed' LIMIT 1",
        (review["key"],),
    ).fetchone()
    return row is not None


def gate_source_review(c, gate):
    """approve 게이트의 근거 review 카드(M4 · Astra F8).

    - 명시 연결(payload review_card_id): 같은 repo/PR/head 의 review 이고, review_attempt_id 가
      있으면 그 카드 key 와 일치해야 한다. 하나라도 어긋나면 None(모호).
    - 구 게이트(연결 없음): 게이트보다 먼저 생긴(id < gate.id) 같은 repo/PR/head review 중 완료
      attempt 가 있는 것이 정확히 하나일 때만 그 카드. 게이트 뒤에 생긴 후발 재시도·중단 시도는
      근거가 아니다. 0개·여러 개면 None.
    - 재활성화된 구 게이트(Astra r2 M1): 같은 ID 가 `approve_gate_reactivated` 로 다시 열렸으면 위 규칙은
      첫 개방의 근거(옛 review)를 고른다. 이때는 직전 개방 이벤트와 마지막 개방 이벤트 사이에 시작된
      완료 review 가 정확히 하나일 때만 그 카드, 아니면 None.
    None 은 0건이 아니라 '확인 불가' — 호출자는 경고를 미확인으로 표시하고 실제 승인을 보류한다.
    """
    if gate is None:
        return None
    if gate["kind"] == "review":
        return gate
    meta = _payload_of(gate)
    rid = meta.get("review_card_id")
    if rid is not None:
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            return None
        row = c.execute(
            "SELECT * FROM cards WHERE id=? AND kind='review' AND repo=? AND pr_number=?",
            (rid, gate["repo"], gate["pr_number"]),
        ).fetchone()
        if row is None or (row["head_sha"] or "") != (gate["head_sha"] or ""):
            return None
        att = meta.get("review_attempt_id")
        if att and att != row["key"]:
            return None
        return row
    opens = c.execute(
        "SELECT type, ts FROM events WHERE key=? AND type IN ('approve_gate_created','approve_gate_reactivated') "
        "ORDER BY id DESC LIMIT 2",
        (gate["key"],),
    ).fetchall()
    if opens and opens[0]["type"] == "approve_gate_reactivated":
        if len(opens) < 2:
            return None  # 직전 개방 시점을 모르면 마지막 개방의 근거를 특정할 수 없다
        rows = c.execute(
            """SELECT cards.* FROM cards JOIN review_attempts a ON a.attempt_id = cards.key
                 WHERE cards.kind='review' AND cards.repo=? AND cards.pr_number=? AND cards.head_sha=?
                   AND cards.status IN ('archived','done','lgtm','commented') AND a.status='completed'
                   AND a.created_at > ? AND a.created_at <= ?""",
            (gate["repo"], gate["pr_number"], gate["head_sha"], float(opens[1]["ts"]), float(opens[0]["ts"])),
        ).fetchall()
        return rows[0] if len(rows) == 1 else None
    rows = c.execute(
        """SELECT * FROM cards WHERE kind='review' AND repo=? AND pr_number=? AND head_sha=?
             AND id < ? AND status IN ('archived','done','lgtm','commented') ORDER BY id DESC""",
        (gate["repo"], gate["pr_number"], gate["head_sha"], gate["id"]),
    ).fetchall()
    done = [r for r in rows if _review_completed(c, r)]
    return done[0] if len(done) == 1 else None


def gate_dryrun_findings_count(c, gate) -> int | None:
    """게이트 근거 review 에 속한 미게시 DRYRUN 지적 수. 근거를 해석할 수 없으면 None(미확인)."""
    src = gate_source_review(c, gate)
    if src is None:
        return None
    return db.dryrun_findings_for_card(c, src["id"])


def current_blockers(c, card) -> list[str]:
    """approve 게이트·review 카드의 현재 canonical LGTM 차단 사유(M3).

    게이트는 같은 head 의 근거 review 문맥(payload: partial_review·sync 등)으로 계산한다. hybrid
    게이트의 근거를 해석할 수 없으면 'gate_source_unknown' 을 더해 승인을 막는다(F8).
    """
    if card["kind"] != "approve":
        return db.lgtm_blockers(c, card)
    src = gate_source_review(c, card)
    if src is not None:
        return db.lgtm_blockers(c, src)
    blockers = db.lgtm_blockers(c, card)
    if profiles.pipeline_of(card) == "hybrid":
        blockers = blockers + ["gate_source_unknown"]
    return blockers


def _revive_review_for_blockers(c, review, head: str, ts: float) -> bool:
    """차단이 재발한 head 의 review 카드를 해제 가능한 commented 로 돌린다.

    archived(게이트가 보관한 원 카드)·lgtm 일 때만 CAS 로 바꾸고, 같은 PR 에 더 새 review
    시도가 있으면 되살리지 않는다(다른 작업자가 진행·완료한 카드를 덮지 않음).
    """
    if review is None or (review["head_sha"] or "") != (head or ""):
        return False
    newer = c.execute(
        """SELECT 1 FROM cards WHERE kind='review' AND repo=? AND pr_number=? AND id>?
             AND status NOT IN ('archived','failed') LIMIT 1""",
        (review["repo"], review["pr_number"], review["id"]),
    ).fetchone()
    if newer:
        return False
    cur = c.execute(
        "UPDATE cards SET status='commented', updated_at=? WHERE id=? AND status IN ('archived','lgtm')",
        (ts, review["id"]),
    )
    return cur.rowcount == 1


def _hold_for_blockers(c, gate, review, blockers: list[str], event: str,
                       outcome: dict | None = None) -> list[str]:
    """blocker 재발: 승인·이월 flush 0회. 낡은 게이트를 닫고 review 를 commented 로 되돌린다.

    Astra F1: 호출자가 본 blocker 는 트랜잭션 밖 관측이다. 쓰기 트랜잭션 안에서 게이트 상태·근거
    review·blocker 를 다시 읽어, 그 사이 차단이 해소됐으면 아무것도 바꾸지 않는다(빈 리스트 반환 —
    게이트·lgtm review 는 다음 fast loop 가 그대로 이어 처리). 그래야 'commented·게이트 archived·
    blocker 없음' 으로 멈추는 상태가 생기지 않는다.

    'gate_source_unknown'(근거 모호) 만 남은 게이트는 review 를 되살릴 대상이 없으므로 archive 하지
    않고 approve_blocked 로 되돌려 운영자 재 리뷰를 기다린다.
    반환: 트랜잭션 안에서 다시 계산한 blocker(비어 있으면 보류하지 않음). outcome dict 를 주면
    실제 결과(review_restored: 근거 review 를 commented 로 되돌렸는가, gate_closed)를 채운다.
    """
    ts = db.now()
    with db.immediate_tx(c):
        gate_now = c.execute("SELECT * FROM cards WHERE id=?", (gate["id"],)).fetchone() if gate is not None else None
        if gate is not None and (gate_now is None or gate_now["status"] not in ("approve_blocked", "approving")):
            gate_now = None
        if review is not None:
            review = c.execute("SELECT * FROM cards WHERE id=?", (review["id"],)).fetchone()
        elif gate_now is not None:
            review = gate_source_review(c, gate_now)
        if review is not None:
            fresh = db.lgtm_blockers(c, review)
        elif gate_now is not None:
            fresh = current_blockers(c, gate_now)
        else:
            fresh = []
        if not fresh:
            db.log_event(c, event + "_cleared", (gate or review)["key"] if (gate or review) is not None else None,
                         {"observed": blockers})
            return []
        closed = False
        revived = False
        source_unknown = fresh == ["gate_source_unknown"] or (review is None and "gate_source_unknown" in fresh)
        if gate_now is not None:
            if source_unknown:
                cur = c.execute(
                    "UPDATE cards SET status='approve_blocked', blocked=1, updated_at=? WHERE id=? "
                    "AND status IN ('approve_blocked','approving')",
                    (ts, gate_now["id"]),
                )
            else:
                cur = c.execute(
                    "UPDATE cards SET status='archived', blocked=1, updated_at=? WHERE id=? "
                    "AND status IN ('approve_blocked','approving')",
                    (ts, gate_now["id"]),
                )
                closed = cur.rowcount == 1
        if not source_unknown:
            head = (gate_now["head_sha"] if gate_now is not None else (review["head_sha"] if review is not None else "")) or ""
            revived = _revive_review_for_blockers(c, review, head, ts)
        src_card = gate_now if gate_now is not None else (gate if gate is not None else review)
        db.log_event(c, event, src_card["key"] if src_card is not None else None, {
            "blockers": fresh, "observed": blockers, "gate_closed": closed,
            "review_card_id": review["id"] if review is not None else None,
            "review_revived": revived,
            "foreign_blocking": db.open_foreign_blocking_findings_count(
                c, src_card["repo"], src_card["pr_number"]) if src_card is not None else 0,
        })
    if outcome is not None:
        outcome["review_restored"] = bool(revived)
        outcome["gate_closed"] = bool(closed)
    src = review if review is not None else gate
    if src is not None and profiles.pipeline_of(src) == "hybrid":
        try:
            from . import review_store
            review_store.project_state_md(c, src["repo"], src["pr_number"])
        except Exception:  # noqa: BLE001 - projection is best-effort
            pass
    return fresh


def hold_unblock_if_blocked(c, gate, event: str = "operator_unblock_refused") -> dict:
    """운영자 unblock(CLI·대시보드 공통, Astra N2) 직전의 known blocker 확인.

    hybrid 게이트에 차단이 남아 있으면 전송 직전 재검사(F1)와 같은 hold(게이트 archive + review
    commented 복귀, 근거 모호면 approve_blocked 유지)를 즉시 수행하고 그 사유를 돌려준다.
    반환 {"blockers": [...], "review_restored": bool}. blockers 가 비면 unblock 을 진행해도 된다(차단
    없음, 또는 트랜잭션 안에서 이미 해소됨). review_restored=False 이면 리뷰 카드로 돌아가지 않았다 —
    근거 불명으로 게이트가 approve_blocked 에 머물며 재 리뷰가 필요하다(Astra r2 Nit 1).
    """
    out = {"blockers": [], "review_restored": False}
    if gate is None or gate["kind"] != "approve" or profiles.pipeline_of(gate) != "hybrid":
        return out
    blockers = current_blockers(c, gate)
    if not blockers:
        return out
    outcome: dict = {}
    out["blockers"] = _hold_for_blockers(c, gate, gate_source_review(c, gate), blockers, event, outcome=outcome)
    out["review_restored"] = bool(outcome.get("review_restored"))
    return out


def hold_notice(review_restored: bool) -> str:
    """unblock 거부 안내의 꼬리 — 실제 상태와 맞춘다(Astra r2 Nit 1)."""
    if review_restored:
        return "해제 화면은 리뷰 카드로 돌아갔습니다"
    return "승인 근거 리뷰를 확인할 수 없어 게이트는 승인 대기(보류)에 머뭅니다 — 재 리뷰가 필요합니다"


def blocker_labels(blockers: list[str], foreign_count: int = 0) -> str:
    out = []
    for b in blockers:
        if b == "foreign_blocking_open" and foreign_count:
            out.append(f"미해결 타 리뷰어 차단 {foreign_count}건")
        else:
            out.append(BLOCKER_LABELS.get(b, b))
    return ", ".join(out)


def _build_hybrid_approve_body(c, card) -> str:
    """0-LLM fact-based structured LGTM / LGTM with comments approval body (preserves 🤖 prefix)."""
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
    decided_rows = c.execute(
        """SELECT decision_evidence FROM findings
           WHERE repo=? AND pr_number=? AND status IN ('deferred', 'dismissed')
             AND COALESCE(blocking_level, 'blocking') IN ('', 'blocking')""",
        (repo, pr),
    ).fetchall()
    # S1 + M11: 작성자 결정 수용 · 운영자 철회(내 의견) · 타 리뷰어 차단 로컬 해제 · 완화 요청 수용을 구분해 적는다.
    operator_withdrawn = sum(1 for r in decided_rows if (r["decision_evidence"] or "").strip() == "operator override")
    local_accepted = sum(1 for r in decided_rows if (r["decision_evidence"] or "").strip() == LOCAL_ACCEPT_EVIDENCE)
    relax_accepted = sum(
        1 for r in decided_rows
        if (r["decision_evidence"] or "").strip().startswith(("relax_request:", "self_relax:"))
    )
    decided_blocking = len(decided_rows) - operator_withdrawn - local_accepted - relax_accepted
    foreign_open = db.open_foreign_blocking_findings_count(c, repo, pr)
    blockers = current_blockers(c, card)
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
    # M3: 잔여 차단이 있으면 이 본문은 전송되지 않는다 — 미리보기에서 LGTM·"신규 차단 결함 없음"을
    # 단독으로 보여 주지 않고 보류 사유를 먼저 적는다.
    held = bool(blockers) or foreign_open > 0
    if held:
        heading = f"🤖 {head} {HOLD_HEADING_TAIL}"
    else:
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
    if operator_withdrawn:
        confirm_bits.append(f"운영자 철회 {operator_withdrawn}건")
    if relax_accepted:
        confirm_bits.append(f"완화 요청 수용 {relax_accepted}건")
    if local_accepted:
        confirm_bits.append(f"타 리뷰어 차단 로컬 해제(수용) {local_accepted}건")
    if deferred_nb:
        confirm_bits.append(f"참고용 비차단 {len(deferred_nb)}건 아래 기재")
    if non_blocking_cur:
        confirm_bits.append(f"참고용 비차단 {non_blocking_cur}건은 리뷰 댓글에 남김")
    suffix = f" ({', '.join(confirm_bits)})" if confirm_bits else ""
    if held:
        reasons = []
        if foreign_open:
            reasons.append(f"미해결 타 리뷰어 차단 {foreign_open}건")
        reasons += [BLOCKER_LABELS.get(b, b) for b in blockers if b != "foreign_blocking_open"]
        confirm_line = f"- 승인 보류: {', '.join(reasons)}{suffix}."
    else:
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
    relax_skipped = int(st.get("relax_converge_skipped_count") or 0)
    if st.get("relax_mode") == "converge_only" and relax_skipped > 0:
        unverified_bits.append(f"완화(수렴 모드)로 신규 탐색 생략 파일 {relax_skipped}개")
    unverified_line = f"- 미검증: {', '.join(unverified_bits)}."

    lines = [heading, "", review_line, confirm_line, unverified_line]
    relax_line = _active_relax_approve_line(c, repo, pr, st, active_dismiss_count=relax_accepted)
    if relax_line:
        lines.append(relax_line)
    if deferred_large_notice or deferred_nb:
        lines.append("")
    if deferred_large_notice:
        if deferred_nb:
            # Option B: 비차단 지적과 함께 승인할 때는 상단 미검증 줄에 제외 파일 수가 이미 표시되므로
            # 상세 <details> 목록은 생략하고 숨김 마커만 유지한다.
            if commenter.LARGE_PR_NOTICE_MARKER in deferred_large_notice:
                lines.append(commenter.LARGE_PR_NOTICE_MARKER)
        else:
            clean_notice = deferred_large_notice.replace(commenter.LARGE_PR_NOTICE_MARKER, "").strip()
            clean_notice = clean_notice.lstrip("> ").strip()
            lines.append(f"- **[비차단] PR 규모 안내**: {clean_notice}\n{commenter.LARGE_PR_NOTICE_MARKER}")
    for f in deferred_nb:
        lines.append(commenter._hybrid_non_blocking_item(f, repo, head))
    op_note = sanitize_approve_note(meta.get("operator_approve_note") or "")
    if op_note:
        lines += ["", op_note]
    sig_meta = meta
    sig_card = card
    if not (sig_meta.get("hybrid_reviewer_models") or sig_meta.get("verify_model")):
        try:
            src_rev = gate_source_review(c, card)
            if src_rev is not None:
                sig_card = src_rev
                src_m = json.loads(src_rev["payload"] or "{}") if src_rev["payload"] else {}
                if isinstance(src_m, dict):
                    sig_meta = src_m
        except Exception:  # noqa: BLE001 - tolerate minimal test schemas
            pass
    sig_line = commenter.format_model_signature_line(sig_meta, sig_card)
    if sig_line:
        lines += ["", sig_line]
    return "\n".join(lines)


_AT_MENTION_RE = re.compile(r"(?<![\w`])@([A-Za-z0-9](?:[A-Za-z0-9_-]{0,38}))")
MAX_APPROVE_NOTE_CHARS = 1200


def sanitize_approve_note(raw: str | None) -> str:
    """Clean an optional operator verification perspective note for the LGTM approval body.

    - Neutralizes `@login` mentions into backticked `login` so foreign reviewers are never pinged.
    - Redacts secrets via `comment_digest.redact_secrets` and caps length to MAX_APPROVE_NOTE_CHARS.
    """
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = _AT_MENTION_RE.sub(r"`\1`", text)
    try:
        from . import comment_digest
        text = comment_digest.redact_secrets(text, limit=MAX_APPROVE_NOTE_CHARS)
    except Exception:  # noqa: BLE001 - fail-closed: never emit unredacted note if secret redaction fails
        return ""
    return text.strip()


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


def _active_relax_approve_line(c, repo: str, pr: int, st: dict, *, active_dismiss_count: int | None = None) -> str:
    """M11: Render `- 완화 적용:` only for currently active relaxations (excluding reopened findings)."""
    if active_dismiss_count is None:
        rows = c.execute(
            """SELECT decision_evidence FROM findings
               WHERE repo=? AND pr_number=? AND status='dismissed'
                 AND COALESCE(blocking_level, 'blocking') IN ('', 'blocking')""",
            (repo, pr),
        ).fetchall()
        active_dismiss_count = sum(
            1 for r in rows
            if (r["decision_evidence"] or "").strip().startswith(("relax_request:", "self_relax:"))
        )
    active_mode = st.get("relax_mode") or ""
    if active_dismiss_count <= 0 and active_mode not in ("converge_only", "paused"):
        return ""
    bits = []
    if active_dismiss_count > 0:
        bits.append(f"의견 철회 {active_dismiss_count}건")
    if active_mode == "converge_only":
        bits.append("수렴 모드(신규 탐색 중단)")
    elif active_mode == "paused":
        bits.append("PR 자동 리뷰 일시 중단")
    ref_row = c.execute(
        """SELECT source_comment_url, request_id, decision_mode FROM pr_relax_requests
           WHERE repo=? AND pr_number=? AND status='accepted'
           ORDER BY id DESC LIMIT 1""",
        (repo, pr),
    ).fetchone()
    ref_txt = ""
    if ref_row:
        url = (ref_row["source_comment_url"] or "").strip()
        ref_txt = f"({url})" if url else f"({ref_row['request_id']})"
    mode_lbl = "자기 완화" if (ref_row and ref_row["decision_mode"] == "self") else "완화 요청"
    return f"- 완화 적용: {mode_lbl}{ref_txt}에 따라 {', '.join(bits)} 적용 후 승인."


def preview_approve_body(c, card) -> str:
    """Return the exact approval comment body that will be posted when approved (0-LLM)."""
    policy = profiles.policy_from_card(card)
    if profiles.pipeline_of(card, policy) == "hybrid":
        return _build_hybrid_approve_body(c, card)
    base = "🤖 LGTM — Lookout 자동 리뷰 통과 후 검수자 승인."
    st = db.get_pr_review_state(c, card["repo"], card["pr_number"]) or {}
    rline = _active_relax_approve_line(c, card["repo"], card["pr_number"], st)
    parts = [base]
    if rline:
        parts.append(rline)
    try:
        raw_meta = json.loads(card["payload"]) if card["payload"] else {}
    except (ValueError, TypeError):
        raw_meta = {}
    op_note = sanitize_approve_note((raw_meta or {}).get("operator_approve_note") if isinstance(raw_meta, dict) else "")
    if op_note:
        parts.append("\n" + op_note)
    return "\n".join(parts)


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
    if profiles.pipeline_of(review_card, policy) == "hybrid":
        # M3: lgtm 에 도달한 뒤에도 게이트를 열기 직전 canonical 차단을 다시 계산한다.
        fresh_review = c.execute("SELECT * FROM cards WHERE id=?", (review_card["id"],)).fetchone()
        blockers = db.lgtm_blockers(c, fresh_review)
        if blockers:
            open_gate = db.get_card(c, keys.approve_key(repo, pr, head))
            _hold_for_blockers(c, open_gate, fresh_review, blockers, "approve_gate_blocked_recheck")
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
    # M4: 게이트가 어느 review 시도의 판정으로 열렸는지 연결한다(DRYRUN 경고·재검사 문맥).
    if isinstance(meta, dict) or meta is None:
        meta = dict(meta or {})
        meta["review_card_id"] = int(review_card["id"])
        meta["review_attempt_id"] = review_card["key"]
        repo_cp = profiles.policy_for_repo(repo).get("comment_policy", "global")
        is_manual_rereview_dryrun = (
            meta.get("source") == "manual-rereview"
            and policy.get("comment_policy") == "dry_run"
            and repo_cp not in ("dry_run", "silent")
            and not CFG.get("dry_run_comments")
            and not settings.is_post_paused(c)
        )
        if profiles.pipeline_of(review_card, policy) == "hybrid" and is_manual_rereview_dryrun:
            # 수동 재리뷰(manual-rereview)가 리뷰 댓글 초안 확인용으로 건 dry_run 때문에
            # 미게시 DRYRUN 상태로 남은 비차단/nit 지적은 승인 게이트의 통합 `LGTM with comments` 본문으로 이월한다.
            # 전역 dry_run_comments·레포 dry_run/silent·post_pause 가 켜진 경우는 기존 H1 계약을 유지한다.
            dry_nb = c.execute(
                """SELECT id FROM findings
                   WHERE card_id=? AND status IN ('posted', 'confirmed', 'unresolved')
                     AND comment_id='DRYRUN'
                     AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
                   ORDER BY id""",
                (review_card["id"],),
            ).fetchall()
            if dry_nb:
                promoted_ids = [int(r["id"]) for r in dry_nb]
                ts_prom = db.now()
                with db.immediate_tx(c):
                    ph = ",".join("?" for _ in promoted_ids)
                    c.execute(
                        f"""UPDATE findings SET status='confirmed', comment_id=NULL, updated_at=?
                            WHERE id IN ({ph}) AND status IN ('posted', 'confirmed', 'unresolved')
                              AND comment_id='DRYRUN'""",
                        (ts_prom, *promoted_ids),
                    )
                existing_def = [int(x) for x in (meta.get("deferred_finding_ids") or []) if str(x).isdigit()]
                meta["deferred_finding_ids"] = sorted(set(existing_def) | set(promoted_ids))
            if isinstance(meta.get("review_policy"), dict):
                meta["review_policy"] = {**meta["review_policy"], "comment_policy": repo_cp}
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

    if info.get("isDraft"):
        # Astra F1: draft 로 돌아간 PR 에는 승인을 보내지 않는다. 게이트는 approve_blocked 로 되돌려
        # ready 전환 뒤 운영자가 다시 승인하게 한다(자동 승인 0회).
        db.gate(c, card, "approve_blocked", blocked=1, event="approve_refused_draft", detail={"head": head})
        return

    is_hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    if is_hybrid:
        # M3: 원격 조회(my_approved) 전에 이미 아는 차단은 바로 거른다.
        blockers = current_blockers(c, card)
        if blockers:
            _hold_for_blockers(c, card, gate_source_review(c, card), blockers, "approve_blocked_recheck")
            return

    # 내가 이미 approve 한 경우에만 skip. (남이 승인했어도 내 명의로는 approve)
    already_mine = ghclient.my_approved(repo, pr, head)

    # Astra F1: 원격 조회를 모두 마친 뒤, 전송·flush 판단과 승인 본문을 **같은 최신 DB 스냅샷**에서
    # 결정한다(짧은 BEGIN IMMEDIATE — 네트워크 호출 없음). 첫 검사와 my_approved 사이에 생긴 차단이
    # '승인 보류' 본문을 단 실제 승인으로 나가는 일을 막는다.
    held_blockers: list[str] = []
    with db.immediate_tx(c):
        card_now = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
        if not card_now or card_now["status"] != "approving" or card_now["head_sha"] != head:
            return
        if is_hybrid:
            held_blockers = current_blockers(c, card_now)
        if not held_blockers:
            card_meta = json.loads(card_now["payload"]) if card_now["payload"] else {}
            card_meta = card_meta if isinstance(card_meta, dict) else {}
            deferred_nb = _deferred_non_blocking_findings(c, repo, pr, head, card_meta) if is_hybrid else []
            deferred_large_notice = (card_meta.get("deferred_large_notice") or "").strip() if is_hybrid else ""
            body = "" if already_mine else preview_approve_body(c, card_now)
            if is_hybrid and body.startswith(f"🤖 {head} {HOLD_HEADING_TAIL}"):
                held_blockers = ["approve_body_held"]
    if held_blockers:
        _hold_for_blockers(c, card_now, gate_source_review(c, card_now), held_blockers, "approve_blocked_recheck")
        return
    card = card_now

    if already_mine:
        if card_meta.get("review_comment_receipt"):
            db.merge_payload(c, card["id"], {"approved_after_comment": True})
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

    if settings.is_post_paused(c):
        db.set_status(c, card["id"], "approve_blocked", blocked=1)
        db.log_event(c, "approve_held_post_paused", card["key"])
        return

    if CFG["dry_run_approve"]:
        skipped = [f["fp"] for f in deferred_nb if not _mark_deferred_row(c, f, "DRYRUN")]
        if skipped:
            db.log_event(c, "deferred_row_changed_during_send", card["key"],
                         {"reason": "approve_dryrun", "fps": skipped, "comment_id": "DRYRUN"})
        db.log_event(c, "approve_dryrun", card["key"], {"would_approve": True, "body": body})
    else:
        # Astra r2 M2: 승인을 검토한 SHA 에 서버 측으로 묶는다(REST reviews · commit_id).
        resp = ghclient.pr_approve(repo, pr, body, commit_id=head)
        approved_commit = ""
        approved_review_id = None
        approved_review_url = ""
        try:
            parsed = json.loads(resp) if isinstance(resp, str) and resp.strip().startswith("{") else {}
            if isinstance(parsed, dict):
                approved_commit = parsed.get("commit_id") or ""
                approved_review_id = parsed.get("id")
                approved_review_url = parsed.get("html_url") or ""
        except ValueError:
            pass
        skipped = [f["fp"] for f in deferred_nb if not _mark_deferred_row(c, f, "APPROVED")]
        if skipped:
            db.log_event(c, "deferred_row_changed_during_send", card["key"], {
                "reason": "approve_done", "fps": skipped, "comment_id": "APPROVED",
                "review_id": approved_review_id, "review_url": approved_review_url,
            })
        if card_meta.get("review_comment_receipt"):
            db.merge_payload(c, card["id"], {"approved_after_comment": True})
        db.log_event(c, "approve_done", card["key"], {
            "body": body, "commit_id": head, "approved_commit_id": approved_commit,
            "review_id": approved_review_id, "review_url": approved_review_url,
        })
    _attach_merge_status(c, card["id"], info)
    db.set_status(c, card["id"], "done")
    _archive_older_done_cards(c, repo, pr, card["id"])
