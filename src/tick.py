"""Serialized maintenance tick (ADR-004).

A single process-level flock guards the whole tick so concurrent runs never
race on the SQLite DB. Drains webhook inbox, runs the poller fallback on its
interval, then advances every Kanban lane one step. Approve cards that are still
blocked are intentionally skipped.

Run: python -m src.tick
"""
import fcntl
import glob
import json
import logging
import os
import sys
import threading
import time
import traceback
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor

from . import (approver, commenter, config, db, engines, feedback, ghclient, guideline_store, guidelines,
               handler, model_catalog, monitor, notify, poller, reviewer, router, verifier, worktree)
try:
    from . import health
except ImportError:
    health = None

CFG = config.CFG
LOG = logging.getLogger(__name__)
LOCK_PATH = config.path("logs/tick.lock")
FAST_LOCK_PATH = config.path("logs/fast.lock")
_FAST_THREAD_LOCK = threading.Lock()


def _acquire_lock(path: str = None, *, blocking: bool = False):
    target = path or LOCK_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd = open(target, "w")
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, flags)
    except BlockingIOError:
        fd.close()
        return None
    return fd


def _src_mtime_snapshot() -> float:
    """Highest mtime of src/*.py so long-running slow workers stop picking new cards after code edits."""
    src_dir = os.path.dirname(os.path.abspath(__file__))
    mtimes = []
    for p in glob.glob(os.path.join(src_dir, "*.py")):
        try:
            mtimes.append(os.path.getmtime(p))
        except OSError:
            pass
    return max(mtimes) if mtimes else 0.0


def poll_interval_minutes(c=None) -> int:
    """Authoritative PR poller interval (1..30 min): DB setting overrides config default."""
    default_min = int(CFG.get("poller_interval_minutes", 5) or 5)
    raw = None
    if c is not None:
        raw = db.get_meta(c, "poller_interval_minutes")
    else:
        with db.connect() as conn:
            raw = db.get_meta(conn, "poller_interval_minutes")
    try:
        val = int(raw) if raw is not None else default_min
    except (TypeError, ValueError):
        val = default_min
    return max(1, min(30, val))


def _maybe_poll():
    with db.connect() as c:
        interval = poll_interval_minutes(c) * 60
        last = float(db.get_meta(c, "last_poll", "0"))
    if time.time() - last < interval:
        return
    with db.connect() as c:
        db.set_meta(c, "poll_started_at", str(time.time()))
    try:
        with db.connect() as c:
            poller.poll(c)
            poller.poll_issues(c)
            try:
                feedback.sync_open_feedback(c, limit=10)
            except Exception:  # noqa: BLE001 - best-effort live feedback sync
                pass
            db.set_meta(c, "last_poll", str(time.time()))
    finally:
        with db.connect() as c:
            db.set_meta(c, "poll_started_at", "0")


MAX_CONCURRENT = max(1, int(CFG.get("max_concurrent_reviews", 3)))
SLOT_POLL_INTERVAL = 2.0  # 빈 워커 슬롯이 있을 때 새 intake/verifying 카드를 수거하는 최대 대기 시간(초)
RETRYABLE_STAGES = {"reviewer", "verifier", "commenter", "approver", "create_gate"}
LLM_QUOTA_STAGES = {"reviewer", "verifier"}
TERMINAL_STATUSES = {"done", "archived", "failed"}


MAX_STAGE_RETRIES = 3  # 같은 카드가 이만큼 연속 실패하면 포기(무한 재시도 방지)
QUOTA_NOTIFY_INTERVAL = 900  # 엔진별 쿼터 알림 최소 간격(초) — 카드마다 울리지 않게
RETRY_COOLDOWN = 180   # 실패 직후 재시도 금지 구간(초). 없으면 같은 tick 안에서
                       # 3연속 fail-fast로 재시도 예산이 20초 만에 소진된다.


def _last_error_line(limit: int = 300) -> str:
    """직전 예외의 마지막 줄(진짜 사유)만. failed 카드에 표시할 용도."""
    return traceback.format_exc().strip().splitlines()[-1][:limit]


def _cooling(c, card) -> bool:
    """직전 실패가 RETRY_COOLDOWN 이내면 이번 웨이브는 건너뛴다.
    단 사람이 직접 누른 시작/재시도는 즉시 돈다(쿨다운 무시)."""
    row = c.execute(
        "SELECT MAX(CASE WHEN type='stage_error' THEN ts END) e,"
        "       MAX(CASE WHEN type IN ('operator_retry','operator_start') THEN ts END) r"
        " FROM events WHERE key=?", (card["key"],)
    ).fetchone()
    if not row or not row["e"]:
        return False
    if row["r"] and row["r"] > row["e"]:
        return False
    return row["e"] > db.now() - RETRY_COOLDOWN


def _quota_notify_due(c, engine: str) -> bool:
    """엔진당 QUOTA_NOTIFY_INTERVAL에 한 번만 알린다(카드 5장이면 5번 울리지 않게)."""
    k = f"quota_notified:{engine}"
    if db.now() - float(db.get_meta(c, k, "0") or 0) < QUOTA_NOTIFY_INTERVAL:
        return False
    db.set_meta(c, k, str(db.now()))
    return True


def _clear_pinned_auto_slots(c, card_id: int):
    """N4: clear pinned auto slots when returning a card to triage due to quota/model unavailability."""
    import json
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card_id,)).fetchone()
    if not row or not row["payload"]:
        return
    try:
        meta = json.loads(row["payload"])
    except ValueError:
        return
    if isinstance(meta, dict) and "pinned_auto_slots" in meta:
        meta.pop("pinned_auto_slots", None)
        c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                  (json.dumps(meta, ensure_ascii=False), db.now(), card_id))


def _requeue_quota(c, card, label, msg, engine_override: str | None = None):
    """엔진 토큰/쿼터 소진 — 실패가 아니라 '지금은 못 돎'. 재시도 예산을 태우지 않고
    대기목록(triage)으로 되돌리고 사람에게 알리며, 해당 엔진을 임시 쿨다운해 다른 엔진으로 우회한다."""
    engine = engine_override or card["engine"] or "claude"
    hint = engines.quota_retry_hint(msg)
    engines.mark_engine_cooldown(c, engine, msg)
    _clear_pinned_auto_slots(c, card["id"])
    if not db.set_status_if_active(c, card["id"], "triage"):
        return
    db.log_event(c, "review_quota_paused", card["key"],
                 {"stage": label, "engine": engine, "retry_at": hint, "error": msg[:300]})
    if _quota_notify_due(c, engine):
        notify.send(
            f"Lookout — {engine} 토큰 소진",
            f'{card["repo"]}#{card["pr_number"]} 리뷰를 대기목록으로 되돌렸습니다.'
            + (f" {hint} 이후 재시도하세요." if hint else " 쿼터 회복 후 재시도하세요."),
            subtitle="리뷰 중단 · 카드는 Triage 에 있음",
            group=f"lookout-quota-{engine}",
        )


def _process_one(fn, card, label, kwargs=None):
    try:
        with db.connect() as c:
            fn(c, card, **(kwargs or {}))
    except Exception as exc:  # noqa: BLE001
        with db.connect() as c:
            if label in RETRYABLE_STAGES and isinstance(exc, guidelines.ModelUnavailableError):
                _clear_pinned_auto_slots(c, card["id"])
                if db.set_status_if_active(c, card["id"], "triage"):
                    db.log_event(c, "review_model_unavailable", card["key"],
                                 {"stage": label, "engine": exc.engine, "model": exc.model,
                                  "effort": exc.effort, "reason": exc.reason})
                return
            slot_eng = (
                exc.engine
                if isinstance(exc, (handler.SlotExecutionError, engines.StageEngineError))
                else None
            )
            is_gh_err = (
                isinstance(exc, ghclient.GhError)
                or isinstance(getattr(exc, "__cause__", None), ghclient.GhError)
            )
            is_quota = (
                label in LLM_QUOTA_STAGES
                and not is_gh_err
                and (
                    (isinstance(exc, handler.SlotExecutionError) and exc.is_quota)
                    or (
                        not isinstance(exc, handler.SlotExecutionError)
                        and engines.is_engine_quota_exception(exc)
                    )
                )
            )
            # 쿼터 소진은 결함이 아니므로 stage_error로 세지 않는다 — 세면 3번 만에
            # 카드가 failed로 죽고, 쿼터가 풀려도 아무도 다시 돌리지 않는다.
            if is_quota:
                _requeue_quota(c, card, label, str(exc), engine_override=slot_eng)
                return
            if label in RETRYABLE_STAGES:
                current = c.execute("SELECT id, key, status, blocked FROM cards WHERE id=?", (card["id"],)).fetchone()
                if current and current["status"] == "archived":
                    c.execute(
                        "UPDATE review_attempts SET status='superseded', updated_at=?"
                        " WHERE attempt_id=? AND status='running'",
                        (db.now(), card["key"]),
                    )
                    db.log_event(c, "review_cancelled_stale", card["key"],
                                 {"stage": label, "error": _last_error_line()})
                    return
            db.log_event(c, "stage_error", card["key"],
                         {"stage": label, "trace": traceback.format_exc()[-800:]})
            if label in RETRYABLE_STAGES:
                if current and current["status"] not in TERMINAL_STATUSES:
                    fails = c.execute(
                        "SELECT COUNT(*) n FROM events WHERE key=? AND type='stage_error'"
                        " AND json_extract(detail,'$.stage')=? AND ts > ?",
                        (card["key"], label, db.now() - 1800),
                    ).fetchone()["n"]
                    # L3: CAS transition via db.gate so concurrent async approve ('done') is never overwritten
                    if fails >= MAX_STAGE_RETRIES:
                        if db.gate(c, current, "failed"):
                            db.log_event(c, "review_gave_up", card["key"],
                                         {"stage": label, "fails": fails,
                                          "error": _last_error_line()})
                    else:
                        db.gate(c, current, card["status"], blocked=card["blocked"])


def _stage(statuses, fn, label, kind=None):
    """Process cards in `statuses` concurrently (cap MAX_CONCURRENT), each in its
    own transaction; errors isolated. Same-repo git is serialized in worktree.py.

    kind는 필수에 가깝다 — cards_in은 status만 보므로, 넘기지 않으면 같은 상태 이름을
    쓰는 다른 kind의 카드가 이 스테이지로 들어온다."""
    with db.connect() as c:
        cards = db.cards_in(c, statuses, kind)
        if label in RETRYABLE_STAGES:  # 실패 직후 같은 tick에서 재시도하지 않게
            cards = [x for x in cards if not _cooling(c, x)]
    if not cards:
        return
    if MAX_CONCURRENT <= 1 or len(cards) == 1:
        for card in cards:
            _process_one(fn, card, label)
        return
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as ex:
        list(ex.map(lambda card: _process_one(fn, card, label), cards))


def _drain(statuses, fn, label, max_waves=30, kind=None):
    """Keep processing `statuses` until empty — so cards that arrive mid-tick
    (e.g. clicked while a review runs) get picked up by the same tick, instead of
    waiting for the next one. Up to MAX_CONCURRENT at a time per wave."""
    for _ in range(max_waves):
        with db.connect() as c:
            has = bool(db.cards_in(c, statuses, kind))
        if not has:
            return
        _stage(statuses, fn, label, kind)


def _monitor_state_stage(states, statuses, fn, label, kind):
    with db.connect() as c:
        cards = db.cards_in(c, statuses, kind=kind)
    if not cards:
        return

    def process(card):
        # Missing batch entries deliberately pass info=None so monitor.process_*
        # uses its authoritative per-PR gh pr view fallback.
        info = states.get((card["repo"], card["pr_number"]))
        _process_one(fn, card, label, {"info": info})

    if MAX_CONCURRENT <= 1 or len(cards) == 1:
        for card in cards:
            process(card)
        return
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as ex:
        list(ex.map(process, cards))


def _monitor_github_state():
    """Resolve every monitored card's PR state in bounded GraphQL batches."""
    stages = [
        (["monitoring"], monitor.process_root, "monitor_root", "root"),
        (["reviewing", "verifying", "commenting"], monitor.process_active_stale,
         "monitor_active_stale", "review"),
        (["commented"], monitor.process_commented, "monitor_commented", "review"),
        (["triage", "failed"], monitor.process_triage, "monitor_triage", "review"),
        (["approve_blocked"], monitor.process_approve_stale,
         "monitor_approve_stale", "approve"),
        (["done"], monitor.process_done, "monitor_done", None),
    ]
    candidates = []
    with db.connect() as c:
        for statuses, _fn, _label, kind in stages:
            candidates.extend(db.cards_in(c, statuses, kind=kind))
    if not candidates:
        return
    try:
        states = ghclient.pr_states([(card["repo"], card["pr_number"])
                                     for card in candidates])
    except Exception:  # noqa: BLE001
        # Keep the batch failure visible in daemon logs, then fall back per card.
        # Per-card failures are recorded below with a key and traceback by
        # _process_one instead of accumulating invisible key=NULL DB rows.
        LOG.exception("GitHub state batch failed; falling back to per-PR reads")
        states = {}
    for statuses, fn, label, kind in stages:
        _monitor_state_stage(states, statuses, fn, label, kind)


def _wave(statuses, fn, label, kind=None):
    """리뷰/검증을 한 번에 MAX_CONCURRENT개씩만 처리(드레인 X) — 사이사이
    다운스트림(게이트/댓글)을 끼워넣어 lgtm이 긴 드레인에 막히지 않게."""
    with db.connect() as c:
        cards = [x for x in db.cards_in(c, statuses, kind) if not _cooling(c, x)][:MAX_CONCURRENT]
    if not cards:
        return 0
    if len(cards) == 1:
        _process_one(fn, cards[0], label)
    else:
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as ex:
            list(ex.map(lambda card: _process_one(fn, card, label), cards))
    return len(cards)


def _fast_stages():
    """빠른(LLM 없는) 단계 — 댓글 게시 → 게이트 생성 → 승인 순으로 한 번에 흘려보냄.
    hybrid LGTM with comments 는 commenter가 commenting → lgtm 으로 전이하므로
    commenter 다음에 create_gate 를 실행해야 카드가 lgtm 레인에 1웨이브 멈추지 않는다."""
    _stage(["commenting"], commenter.process, "commenter", kind="review")
    _stage(["lgtm"], approver.create_gate, "create_gate", kind="review")
    _stage(["approving"], approver.process_gate, "approver", kind="approve")


def _recover_orphan_reviewing():
    """tick은 flock 직렬화이므로 시작 시점의 reviewing 카드는 비정상 종료 고아로 보고 intake 복구."""
    with db.connect() as c:
        orphans = db.cards_in(c, ["reviewing"], kind="review")
        for card in orphans:
            db.set_status(c, card["id"], "intake")
            db.log_event(c, "orphan_reviewing_recovered", card["key"], {"card_id": card["id"]})


def run_fast_stages_locked(*, blocking: bool = True) -> bool:
    """Run non-LLM fast transitions (`commenting -> lgtm -> approve_blocked`, `approving -> done`)
    serialized exclusively under `fast.lock` so concurrent workers/dashboard never double-comment."""
    if not _FAST_THREAD_LOCK.acquire(blocking=blocking):
        return False
    try:
        lock = _acquire_lock(FAST_LOCK_PATH, blocking=blocking)
        if lock is None:
            return False
        try:
            _fast_stages()
            return True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
    finally:
        _FAST_THREAD_LOCK.release()


def run_fast_once(*, include_poll: bool = True, include_monitor: bool = True,
                  include_health: bool = True, blocking: bool = False) -> bool:
    """Fast Loop (0 LLM calls, ~1-3s) guarded by `fast.lock`, completely independent of slow review `tick.lock`."""
    if not _FAST_THREAD_LOCK.acquire(blocking=blocking):
        return False
    try:
        lock = _acquire_lock(FAST_LOCK_PATH, blocking=blocking)
        if lock is None:
            return False
        try:
            db.init()
            with db.connect() as c:
                router.drain(c)
            if include_poll:
                _maybe_poll()
            if include_monitor:
                _monitor_github_state()
            _fast_stages()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
    finally:
        _FAST_THREAD_LOCK.release()

    # 설계 v2 M8: 추정 완화 요청 추론은 fast.lock 밖에서 별도 프로세스로만 띄운다(이 루프 LLM 0회).
    try:
        from . import relax_infer
    except ImportError:
        relax_infer = None
    if relax_infer is not None:
        try:
            with db.connect() as c:
                relax_infer.dispatch_queued(c)
        except Exception:
            LOG.exception("relax_infer dispatch failed")

    if include_health and health is not None:
        try:
            health.refresh_dirty_batch()
        except Exception:
            LOG.exception("PR health refresh failed")
    return True


def _drive_review_card(card_id: int):
    """Drive a single review card through LLM stages (`intake -> reviewing -> verifying`),
    then immediately trigger `run_fast_stages_locked()` (`commenter -> create_gate`) under `fast.lock`.
    Single-writer ownership of `commenter`/`create_gate` under `fast.lock` eliminates double-comment races
    while keeping card completion unblocked by other slow PRs."""
    llm_steps = {
        "intake": (reviewer.process, "reviewer"),
        "verifying": (verifier.process, "verifier"),
    }
    for _ in range(len(llm_steps) + 1):
        with db.connect() as c:
            card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            if not card or card["kind"] != "review":
                return
            st = card["status"]
            if st in ("commenting", "lgtm"):
                break
            if st not in llm_steps or _cooling(c, card):
                return
        fn, label = llm_steps[st]
        _process_one(fn, card, label)
        with db.connect() as c:
            after = c.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()
        if not after or after["status"] == st:
            return
    with db.connect() as c:
        final = c.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()
    if final and final["status"] in ("commenting", "lgtm"):
        run_fast_stages_locked(blocking=True)


def _run_review_pipeline(max_jobs: int = 120, *, stop_on_code_change: bool = False):
    """Dynamic card-centric worker pool (Slow Loop): up to MAX_CONCURRENT review cards progress
    independently; as soon as any card finishes, the next ready card starts immediately."""
    prio = {"verifying": 0, "intake": 1}
    start_mtime = _src_mtime_snapshot() if stop_on_code_change else 0.0
    in_flight: dict = {}
    submitted = 0
    code_changed = False
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as ex:
        while submitted < max_jobs:
            if stop_on_code_change and not code_changed and _src_mtime_snapshot() > start_mtime:
                code_changed = True
                LOG.info("[tick] source code updated; draining in-flight cards before exiting")
            active_ids = set(in_flight.values())
            free_slots = MAX_CONCURRENT - len(in_flight)
            if free_slots > 0 and not code_changed:
                with db.connect() as c:
                    candidates = [
                        x for x in db.cards_in(c, ["intake", "verifying"], kind="review")
                        if x["id"] not in active_ids and not _cooling(c, x)
                    ]
                candidates.sort(key=lambda x: (prio.get(x["status"], 9), x["id"]))
                for card in candidates[:free_slots]:
                    fut = ex.submit(_drive_review_card, card["id"])
                    in_flight[fut] = card["id"]
                    submitted += 1
            if not in_flight:
                break
            wait_timeout = (
                SLOT_POLL_INTERVAL
                if (len(in_flight) < MAX_CONCURRENT and not code_changed)
                else None
            )
            done, _ = concurrent.futures.wait(
                in_flight.keys(), timeout=wait_timeout,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                in_flight.pop(fut, None)
                try:
                    fut.result()
                except Exception:  # noqa: BLE001 - _process_one handles errors
                    pass


def run_slow_once(*, stop_on_code_change: bool = False):
    """Slow Loop (LLM review/verify) guarded by `tick.lock`."""
    db.init()
    _recover_orphan_reviewing()
    _run_review_pipeline(stop_on_code_change=stop_on_code_change)
    run_fast_stages_locked(blocking=True)


def run_once():
    """Full single-process tick (Fast + Slow) — preserves compatibility for tests and CLI."""
    db.init()
    _recover_orphan_reviewing()
    run_fast_once(include_poll=True, include_monitor=True, blocking=True)
    _run_review_pipeline()
    run_fast_stages_locked(blocking=True)


def gc():
    """Periodic workspace cleanup (worktree prune) — 가벼움, gc_interval마다."""
    worktree.gc_worktrees()


def deep_gc():
    """무거운 일일 청소 — run_once 종료 후(진행 중 리뷰 없음)에만 호출.
    ① 캐시 repo object store gc(누적 PR-fetch 객체 회수) ② 오래된 archived 카드/이벤트 purge."""
    worktree.gc_repos()
    with db.connect() as c:
        stats = db.purge_old(c, days=CFG.get("purge_days", 14))
    print(f"[tick] deep_gc: repos gc'd, db purged {stats}")


def is_slow_busy() -> bool:
    """Non-blocking probe: True if a Slow Loop review worker currently holds `tick.lock`."""
    lock = _acquire_lock(LOCK_PATH, blocking=False)
    if lock is None:
        return True
    try:
        return False
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def has_pending_slow_work() -> bool:
    """True if at least one non-cooling `intake` or `verifying` review card is waiting."""
    with db.connect() as c:
        cards = db.cards_in(c, ["intake", "verifying"], kind="review")
        return any(not _cooling(c, x) for x in cards)


def _log_startup_warnings():
    warnings = {}
    catalog_warning = model_catalog.catalog_warning()
    if catalog_warning:
        warnings["catalog_warning"] = (model_catalog.catalog_source(), catalog_warning)
    guideline_status = guideline_store.guidelines_status()
    if guideline_status["guidelines_warning"]:
        warnings["guidelines_warning"] = (guideline_status["guidelines_source"], guideline_status["guidelines_warning"])
    if not warnings:
        return
    db.init()
    with db.connect() as c, db.immediate_tx(c):
        for event_type, (source, warning) in warnings.items():
            last = c.execute(
                "SELECT detail FROM events WHERE key='' AND type=? ORDER BY id DESC LIMIT 1",
                (event_type,),
            ).fetchone()
            try:
                previous = json.loads(last["detail"]) if last and last["detail"] else None
            except ValueError:
                previous = None
            if isinstance(previous, dict) and (previous.get("source"), previous.get("warning")) == (source, warning):
                continue
            db.log_event(c, event_type, "", {"source": source, "warning": warning})


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    fast_stages_only = "--fast-stages" in args
    fast_only = "--fast" in args
    slow_only = "--slow" in args

    _log_startup_warnings()

    if fast_stages_only:
        db.init()
        run_fast_stages_locked(blocking=True)
        return

    # 1) Fast Loop ALWAYS runs under independent `fast.lock` (even if slow reviews hold `tick.lock`).
    if not slow_only:
        ran_fast = run_fast_once(include_poll=True, include_monitor=True, blocking=False)
        if fast_only:
            if not ran_fast:
                print("[tick] fast sync already running; exiting")
            return

    # 2) Slow Loop (LLM reviews) guarded by `tick.lock`.
    lock = _acquire_lock(LOCK_PATH, blocking=False)
    if lock is None:
        print("[tick] review worker busy; fast sync done")
        return
    try:
        run_slow_once(stop_on_code_change=True)
        # opportunistic GC on its own interval
        with db.connect() as c:
            last_gc = float(db.get_meta(c, "last_gc", "0"))
        if time.time() - last_gc > CFG["gc_interval_minutes"] * 60:
            gc()
            with db.connect() as c:
                db.set_meta(c, "last_gc", str(time.time()))
        # 무거운 청소는 하루 1회 (run_slow_once가 끝나 진행 중 리뷰가 없는 시점)
        with db.connect() as c:
            last_deep = float(db.get_meta(c, "last_deep_gc", "0"))
        if time.time() - last_deep > 24 * 3600:
            deep_gc()
            with db.connect() as c:
                db.set_meta(c, "last_deep_gc", str(time.time()))
        with db.connect() as c:
            last_feedback = float(db.get_meta(c, "last_feedback_weekly", "0"))
        if time.time() - last_feedback > feedback.WEEKLY_INTERVAL_SECONDS:
            with db.connect() as c:
                n = feedback.weekly_open(c)
                db.set_meta(c, "last_feedback_weekly", str(time.time()))
            print(f"[tick] feedback_weekly: {n} snapshots")
        print("[tick] done")
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


if __name__ == "__main__":
    main()
