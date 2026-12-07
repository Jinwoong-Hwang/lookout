"""Live review/verify progress tracking & empirical-Bayes ETA estimation.

Tracks observable sub-stages in `cards.payload["progress"]` and records actual
per-stage/slot durations in `events(type='stage_timing')` so progress bars and
ETAs self-calibrate to the local machine, engines, models, and PR sizes without
requiring any DB schema migration.
"""
from __future__ import annotations

import json
import math
import statistics
import time

from . import db

# Parametric cold-start priors calibrated against live Lookout measurements:
# (base_seconds, seconds_per_10k_prompt_chars, min_seconds, max_seconds)
_SLOT_PRIORS: dict[str, tuple[float, float, float, float]] = {
    "agy": (95.0, 18.0, 40.0, 480.0),
    "codex": (140.0, 32.0, 50.0, 660.0),
    "claude": (180.0, 42.0, 60.0, 780.0),
}
_DEFAULT_SLOT_PRIOR = (150.0, 30.0, 50.0, 660.0)

_VERIFY_PRIORS: dict[str, float] = {
    "agy": 26.0,
    "codex": 38.0,
    "claude": 42.0,
}
_DEFAULT_VERIFY_PRIOR = 38.0

_STAGE_PRIORS: dict[str, float] = {
    "prep": 12.0,
    "lens": 20.0,
    "closure_per_item": 32.0,
    "merge_multi": 24.0,
    "merge_single": 4.0,
}

_TIER_FALLBACK_TOTAL: dict[str, float] = {
    "light": 55.0,
    "standard": 90.0,
    "deep_single": 220.0,
    "multi_agent": 420.0,
    "large": 420.0,
    "large_security": 450.0,
}

_PHASE_LABELS: dict[str, str] = {
    "prep": "준비 · diff 및 이력 수집",
    "lens": "리뷰 렌즈 생성",
    "closure": "기존 지적 재판정",
    "slots": "AI 코드 분석",
    "merge": "결과 병합 · 종합",
    "verify": "지적 사실 검증",
}


def _model_speed_factor(model: str) -> float:
    m = (model or "").lower()
    if any(k in m for k in ("haiku", "flash", "mini", "lite")):
        return 0.65
    if any(k in m for k in ("sonnet", "medium")):
        return 0.85
    return 1.0


def size_bucket(prompt_chars: int) -> str:
    n = max(0, int(prompt_chars or 0))
    if n < 25_000:
        return "sm"
    if n < 80_000:
        return "md"
    return "lg"


def _trimmed_median(values: list[float]) -> float:
    vals = sorted(v for v in values if v > 0)
    if not vals:
        return 0.0
    if len(vals) >= 5:
        trim = max(1, len(vals) // 10)
        vals = vals[trim:-trim] or vals
    return float(statistics.median(vals))


def _smooth_ratio(elapsed: float, expected: float) -> float:
    """Map elapsed/expected -> [0.0, 0.98) smoothly without ever reaching 1.0 before completion.

    Linear up to 0.85 of expected time, then asymptotically approaches 0.98 on overrun.
    """
    if expected <= 0:
        return 0.5
    r = max(0.0, elapsed / expected)
    if r <= 0.85:
        return r
    return 0.85 + 0.13 * (1.0 - math.exp(-(r - 0.85) * 1.4))


def estimate_slot_prior(engine: str, model: str = "", prompt_chars: int = 0) -> float:
    base, per10k, lo, hi = _SLOT_PRIORS.get((engine or "").lower(), _DEFAULT_SLOT_PRIOR)
    factor = _model_speed_factor(model)
    raw = (base + per10k * (max(0, int(prompt_chars or 0)) / 10_000.0)) * factor
    return max(lo, min(hi, raw))


def estimate_verify_prior(engine: str, model: str = "") -> float:
    base = _VERIFY_PRIORS.get((engine or "").lower(), _DEFAULT_VERIFY_PRIOR)
    return max(12.0, base * _model_speed_factor(model))


def record_stage_timing(
    c,
    card_key: str,
    stage: str,
    elapsed_sec: float,
    *,
    engine: str = "",
    model: str = "",
    tier: str = "",
    prompt_chars: int = 0,
    slot: str = "",
    items: int = 1,
):
    """Persist an empirical stage duration sample in `events(type='stage_timing')`."""
    sec = round(max(0.1, float(elapsed_sec)), 2)
    if sec > 3600:
        return
    db.log_event(c, "stage_timing", card_key, {
        "stage": stage,
        "engine": (engine or "").lower(),
        "model": model or "",
        "tier": tier or "",
        "prompt_chars": int(prompt_chars or 0),
        "size_bucket": size_bucket(prompt_chars),
        "slot": slot or "",
        "items": max(1, int(items or 1)),
        "elapsed_sec": sec,
    })


def update_card_progress(c, card_id: int, patch: dict, *, replace: bool = False):
    """Merge (or replace) `payload['progress']` on a card cleanly."""
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card_id,)).fetchone()
    if not row:
        return
    try:
        meta = json.loads(row["payload"] or "{}") if row["payload"] else {}
        if not isinstance(meta, dict):
            meta = {}
    except ValueError:
        meta = {}
    if replace or not isinstance(meta.get("progress"), dict):
        prog = dict(patch)
    else:
        prog = dict(meta["progress"])
        for k, v in patch.items():
            if k == "slots" and isinstance(v, dict) and isinstance(prog.get("slots"), dict):
                merged_slots = dict(prog["slots"])
                for sk, sv in v.items():
                    if isinstance(sv, dict) and isinstance(merged_slots.get(sk), dict):
                        merged_slots[sk] = {**merged_slots[sk], **sv}
                    else:
                        merged_slots[sk] = sv
                prog["slots"] = merged_slots
            else:
                prog[k] = v
    meta["progress"] = prog
    c.execute(
        "UPDATE cards SET payload=?, updated_at=? WHERE id=?",
        (json.dumps(meta, ensure_ascii=False), db.now(), card_id),
    )


def update_slot_progress_threadsafe(card_id: int, card_key: str, slot: str, slot_patch: dict, *, timing: dict | None = None):
    """Update a single slot's progress from a worker thread using its own short SQLite connection."""
    with db.connect() as sc:
        update_card_progress(sc, card_id, {"slots": {slot: slot_patch}})
        if timing:
            record_stage_timing(
                sc, card_key, "review_slot", timing["elapsed_sec"],
                engine=timing.get("engine", ""),
                model=timing.get("model", ""),
                tier=timing.get("tier", ""),
                prompt_chars=timing.get("prompt_chars", 0),
                slot=slot,
            )


def load_timing_stats(c) -> dict:
    """Load recent stage timing samples for empirical-Bayes ETA calibration.

    Bootstraps `verify` samples from historical `finding_verified` intervals when
    few explicit `stage_timing` rows exist yet.
    """
    stats: dict[str, dict] = {
        "slot_exact": {},     # (engine, model, size_bucket) -> [sec]
        "slot_eng_sz": {},    # (engine, size_bucket) -> [sec]
        "slot_eng": {},       # engine -> [sec]
        "verify_exact": {},   # (engine, model) -> [sec]
        "verify_eng": {},     # engine -> [sec]
        "verify_all": [],     # [sec]
        "stage": {},          # stage -> [sec]
        "tier": {},           # tier -> [sec]
    }
    rows = c.execute(
        "SELECT detail FROM events WHERE type='stage_timing' ORDER BY id DESC LIMIT 300"
    ).fetchall()
    for r in rows:
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        stage = d.get("stage") or ""
        sec = float(d.get("elapsed_sec") or 0)
        if not stage or sec <= 0 or sec > 3600:
            continue
        eng = (d.get("engine") or "").lower()
        mod = d.get("model") or ""
        sb = d.get("size_bucket") or size_bucket(d.get("prompt_chars") or 0)
        tier = d.get("tier") or ""
        if stage == "review_slot":
            if eng and mod:
                stats["slot_exact"].setdefault((eng, mod, sb), []).append(sec)
            if eng:
                stats["slot_eng_sz"].setdefault((eng, sb), []).append(sec)
                stats["slot_eng"].setdefault(eng, []).append(sec)
        elif stage == "verify":
            if eng and mod:
                stats["verify_exact"].setdefault((eng, mod), []).append(sec)
            if eng:
                stats["verify_eng"].setdefault(eng, []).append(sec)
            stats["verify_all"].append(sec)
        elif stage == "review_total" and tier:
            stats["tier"].setdefault(tier, []).append(sec)
        else:
            items = max(1, int(d.get("items") or 1))
            stats["stage"].setdefault(stage, []).append(sec / items)

    # Bootstrap verify prior from historical `finding_verified` intervals if needed
    if len(stats["verify_all"]) < 5:
        v_rows = c.execute(
            "SELECT key, ts, type FROM events"
            " WHERE type IN ('hybrid_review_findings', 'finding_verified')"
            " ORDER BY id DESC LIMIT 200"
        ).fetchall()
        by_key: dict[str, list[tuple[str, float]]] = {}
        for r in reversed(v_rows):
            by_key.setdefault(r["key"], []).append((r["type"], float(r["ts"])))
        for evs in by_key.values():
            prev_ts = None
            for tp, ts in evs:
                if tp == "hybrid_review_findings":
                    prev_ts = ts
                elif tp == "finding_verified" and prev_ts is not None:
                    dt = ts - prev_ts
                    if 2.0 <= dt <= 400.0:
                        stats["verify_all"].append(dt)
                    prev_ts = ts
    return stats


def _calibrate_slot(stats: dict, engine: str, model: str, prompt_chars: int) -> tuple[float, int]:
    """Empirical-Bayes blend of parametric prior and trimmed historical median."""
    prior = estimate_slot_prior(engine, model, prompt_chars)
    eng = (engine or "").lower()
    sb = size_bucket(prompt_chars)
    samples = (
        stats.get("slot_exact", {}).get((eng, model, sb))
        or stats.get("slot_eng_sz", {}).get((eng, sb))
        or stats.get("slot_eng", {}).get(eng)
        or []
    )
    n = len(samples)
    if n == 0:
        return prior, 0
    med = _trimmed_median(samples)
    w = n / (n + 3.0)
    return (1.0 - w) * prior + w * med, n


def _calibrate_verify(stats: dict, engine: str, model: str, live_durs: list[float]) -> tuple[float, int]:
    prior = estimate_verify_prior(engine, model)
    eng = (engine or "").lower()
    hist = (
        stats.get("verify_exact", {}).get((eng, model))
        or stats.get("verify_eng", {}).get(eng)
        or stats.get("verify_all")
        or []
    )
    n_hist = len(hist)
    if n_hist > 0:
        w_h = n_hist / (n_hist + 3.0)
        base = (1.0 - w_h) * prior + w_h * _trimmed_median(hist)
    else:
        base = prior
    clean_live = [float(x) for x in (live_durs or []) if 1.0 <= float(x) <= 600.0]
    k = len(clean_live)
    if k > 0:
        w_l = k / (k + 2.0)
        return (1.0 - w_l) * base + w_l * _trimmed_median(clean_live), n_hist + k
    return base, n_hist


def _calibrate_stage(stats: dict, stage: str, default_sec: float) -> float:
    samples = stats.get("stage", {}).get(stage) or []
    if not samples:
        return default_sec
    n = len(samples)
    w = n / (n + 3.0)
    return (1.0 - w) * default_sec + w * _trimmed_median(samples)


def compute_card_progress(c, card, meta: dict, stats: dict, *, now_ts: float | None = None) -> dict | None:
    """Compute live progress snapshot for `reviewing` and `verifying` cards only."""
    st = card["status"]
    if st not in ("reviewing", "verifying"):
        return None
    now = float(time.time() if now_ts is None else now_ts)
    prog = meta.get("progress") if isinstance(meta.get("progress"), dict) else {}
    same_stage = prog.get("stage") == st

    if st == "verifying":
        # Reconcile real DB finding counts so even cards started before instrumentation work accurately
        counts = c.execute(
            "SELECT status, COUNT(*) n FROM findings WHERE card_id=?"
            " AND status IN ('pending_verify', 'confirmed', 'rejected')"
            " GROUP BY status",
            (card["id"],),
        ).fetchall()
        cnt_map = {r["status"]: int(r["n"]) for r in counts}
        pending_n = cnt_map.get("pending_verify", 0)
        done_db = cnt_map.get("confirmed", 0) + cnt_map.get("rejected", 0)
        total = max(int(prog.get("total") or 0) if same_stage else 0, pending_n + done_db)
        done = max(int(prog.get("done") or 0) if same_stage else 0, done_db)
        if total <= 0:
            total = max(1, done)
        done = min(done, total)

        started_at = float(prog.get("started_at") or card["updated_at"] or now) if same_stage else float(card["updated_at"] or now)
        item_started_at = float(prog.get("item_started_at") or started_at) if same_stage else started_at
        live_durs = list(prog.get("item_durs") or []) if same_stage else []
        vm = meta.get("verify_model") if isinstance(meta.get("verify_model"), dict) else {}
        v_eng = (prog.get("engine") or vm.get("engine") or card["engine"] or "") if same_stage else (vm.get("engine") or card["engine"] or "")
        v_mod = (prog.get("model") or vm.get("model") or card["model"] or "") if same_stage else (vm.get("model") or card["model"] or "")
        v_eff = (prog.get("effort") or vm.get("effort") or (card["effort"] if "effort" in card.keys() else "") or "") if same_stage else (vm.get("effort") or (card["effort"] if "effort" in card.keys() else "") or "")

        per_item, sample_n = _calibrate_verify(stats, v_eng, v_mod, live_durs)
        elapsed_total = max(0.0, now - started_at)
        item_elapsed = max(0.0, now - item_started_at)

        if done >= total:
            pct = 95
            est_remaining = 0.0
            est_total = max(elapsed_total, per_item * total)
            overrun = False
        else:
            item_frac = _smooth_ratio(item_elapsed, per_item)
            pct = min(95, max(2, int(round(((done + item_frac) / total) * 100.0))))
            rem_cur = max(0.0, per_item - item_elapsed)
            rem_rest = max(0, total - done - 1) * per_item
            est_remaining = rem_cur + rem_rest
            est_total = elapsed_total + est_remaining
            overrun = (item_elapsed > per_item * 1.15) and (done >= total - 1)

        basis = (
            f"현재 카드 실측 {len(live_durs)}건 + 과거 보정"
            if live_durs
            else (f"과거 검증 실측 보정 (표본 {sample_n}건)" if sample_n > 0 else "엔진별 기본 추정")
        )
        cur_file = (prog.get("current_file") or "") if same_stage else ""
        phase_label = f"지적 사실 검증 ({done}/{total}건 완료)"
        return {
            "stage": "verifying",
            "phase": "verify",
            "phase_label": phase_label,
            "current_file": cur_file,
            "pct": pct,
            "elapsed_sec": int(round(elapsed_total)),
            "est_total_sec": int(round(est_total)),
            "est_remaining_sec": int(round(est_remaining)),
            "overrun": bool(overrun),
            "done": done,
            "total": total,
            "engine": v_eng,
            "model": v_mod,
            "effort": v_eff,
            "basis": basis,
            "slots": [],
            "server_ts": now,
        }

    # st == "reviewing"
    started_at = float(prog.get("started_at") or card["updated_at"] or now) if same_stage else float(card["updated_at"] or now)
    phase = (prog.get("phase") or "prep") if same_stage else "slots"
    phase_started_at = float(prog.get("phase_started_at") or started_at) if same_stage else started_at
    elapsed_total = max(0.0, now - started_at)
    phase_elapsed = max(0.0, now - phase_started_at)

    tier = (prog.get("tier") or meta.get("hybrid_tier") or (meta.get("auto_preview") or {}).get("tier") or "")
    has_closure = bool(prog.get("has_closure")) if same_stage else False
    closure_items = max(0, int(prog.get("closure_items") or 0)) if same_stage else 0
    slots_map = prog.get("slots") if (same_stage and isinstance(prog.get("slots"), dict)) else {}

    prep_est = _calibrate_stage(stats, "prep", _STAGE_PRIORS["prep"])
    lens_est = _calibrate_stage(stats, "lens", _STAGE_PRIORS["lens"])
    closure_est = (
        min(180.0, closure_items * _calibrate_stage(stats, "closure", _STAGE_PRIORS["closure_per_item"]))
        if has_closure and closure_items > 0
        else 0.0
    )
    merge_est = (
        _calibrate_stage(stats, "merge", _STAGE_PRIORS["merge_multi"])
        if len(slots_map) >= 2
        else _STAGE_PRIORS["merge_single"]
    )

    slot_views = []
    slot_samples_total = 0
    done_slots = 0
    total_slots = len(slots_map)
    max_slot_rem = 0.0
    max_slot_est = 0.0
    slot_frac_sum = 0.0
    any_slot_overrun = False

    if slots_map:
        for sname, sinfo in slots_map.items():
            if not isinstance(sinfo, dict):
                continue
            s_eng = sinfo.get("engine") or ""
            s_mod = sinfo.get("model") or ""
            s_chars = int(sinfo.get("prompt_chars") or 0)
            s_st = sinfo.get("status") or "pending"
            s_est, s_n = _calibrate_slot(stats, s_eng, s_mod, s_chars)
            slot_samples_total += s_n
            max_slot_est = max(max_slot_est, s_est)
            if s_st == "done":
                done_slots += 1
                s_el = float(sinfo.get("elapsed_sec") or 0.0)
                slot_frac_sum += 1.0
                s_rem = 0.0
            elif s_st == "running":
                s_t0 = float(sinfo.get("started_at") or phase_started_at)
                s_el = max(0.0, now - s_t0)
                slot_frac_sum += _smooth_ratio(s_el, s_est)
                s_rem = max(0.0, s_est - s_el)
                if s_el > s_est * 1.1:
                    any_slot_overrun = True
            else:
                s_el = 0.0
                s_rem = s_est
            max_slot_rem = max(max_slot_rem, s_rem)
            slot_views.append({
                "slot": sname,
                "engine": s_eng,
                "model": s_mod,
                "status": s_st,
                "elapsed_sec": int(round(s_el)),
                "est_sec": int(round(s_est)),
            })
    else:
        # Legacy / pre-instrumentation in-flight card fallback
        tier_samples = stats.get("tier", {}).get(tier) or []
        base_tot = _TIER_FALLBACK_TOTAL.get(tier, 240.0)
        if tier_samples:
            w = len(tier_samples) / (len(tier_samples) + 3.0)
            max_slot_est = (1.0 - w) * base_tot + w * _trimmed_median(tier_samples)
            slot_samples_total = len(tier_samples)
        else:
            max_slot_est = base_tot
        max_slot_rem = max(0.0, max_slot_est - elapsed_total)
        any_slot_overrun = elapsed_total > max_slot_est * 1.1

    slot_start_pct = 26.0 if has_closure else 16.0
    slot_end_pct = 88.0

    if phase == "prep":
        pct = int(round(2.0 + 7.0 * _smooth_ratio(phase_elapsed, prep_est)))
        est_remaining = max(0.0, prep_est - phase_elapsed) + lens_est + closure_est + max_slot_est + merge_est
        overrun = False
    elif phase == "lens":
        pct = int(round(9.0 + 7.0 * _smooth_ratio(phase_elapsed, lens_est)))
        est_remaining = max(0.0, lens_est - phase_elapsed) + closure_est + max_slot_est + merge_est
        overrun = False
    elif phase == "closure":
        pct = int(round(16.0 + 10.0 * _smooth_ratio(phase_elapsed, max(15.0, closure_est))))
        est_remaining = max(0.0, closure_est - phase_elapsed) + max_slot_est + merge_est
        overrun = False
    elif phase == "merge":
        pct = int(round(88.0 + 7.0 * _smooth_ratio(phase_elapsed, merge_est)))
        est_remaining = max(0.0, merge_est - phase_elapsed)
        overrun = phase_elapsed > merge_est * 1.5
    else:  # "slots"
        if total_slots > 0:
            avg_frac = slot_frac_sum / total_slots
            pct = int(round(slot_start_pct + (slot_end_pct - slot_start_pct) * avg_frac))
            est_remaining = max_slot_rem + merge_est
            overrun = any_slot_overrun and max_slot_rem <= 0.0
        else:
            pct = int(round(5.0 + 87.0 * _smooth_ratio(elapsed_total, max_slot_est)))
            est_remaining = max_slot_rem
            overrun = any_slot_overrun

    pct = min(95, max(2, pct))
    est_total = elapsed_total + est_remaining

    phase_label = _PHASE_LABELS.get(phase, "리뷰 진행 중")
    if phase == "slots" and total_slots > 1:
        phase_label = f"병렬 AI 리뷰 ({done_slots}/{total_slots} 완료)"
    elif phase == "slots" and total_slots == 1:
        phase_label = "AI 코드 분석 중"
    elif phase == "closure" and closure_items > 0:
        phase_label = f"기존 지적 재판정 ({closure_items}건)"

    if slot_samples_total > 0:
        basis = f"엔진·diff 크기 + 실측 보정 (표본 {slot_samples_total}건)"
    elif slots_map:
        basis = "엔진·모델·diff 크기 파라미터 추정"
    else:
        basis = "티어 기준 추정"

    return {
        "stage": "reviewing",
        "phase": phase,
        "phase_label": phase_label,
        "pct": pct,
        "elapsed_sec": int(round(elapsed_total)),
        "est_total_sec": int(round(est_total)),
        "est_remaining_sec": int(round(est_remaining)),
        "overrun": bool(overrun),
        "done": done_slots,
        "total": total_slots,
        "tier": tier,
        "basis": basis,
        "slots": slot_views,
        "server_ts": now,
    }


def _fmt_korean_dur(sec: float) -> str:
    s = max(10, int(round(sec)))
    if s < 60:
        return f"약 ~{s}초"
    m, r = divmod(s, 60)
    if m >= 5 or r < 15:
        return f"약 ~{m}분"
    if r >= 45:
        return f"약 ~{m + 1}분"
    return f"약 ~{m}분 30초"


def estimate_triage_duration(
    stats: dict,
    tier: str,
    *,
    models: list[str] | None = None,
    changed_lines: int = 0,
    is_followup: bool = False,
    open_blocking: int = 0,
) -> dict:
    """0-LLM empirical-Bayes duration forecast shown inside the triage briefing modal."""
    t = (tier or "standard").strip()
    if t == "sync":
        return {"est_sec": 0, "label": "즉시 (사람 확인)", "basis": "Sync/릴리즈 0-LLM 정책"}

    tier_samples = (stats.get("tier") or {}).get(t) or []
    tier_prior = _TIER_FALLBACK_TOTAL.get(t, 180.0)

    # Estimate slot runtime from predicted models when available
    est_chars = min(140_000, max(12_000, int(changed_lines or 0) * 65))
    slot_ests: list[float] = []
    slot_n = 0
    for m in (models or []):
        ml = (m or "").lower()
        eng = "claude" if ("claude" in ml or "opus" in ml or "sonnet" in ml or "haiku" in ml) else (
            "codex" if ("gpt" in ml or "codex" in ml or "o3" in ml or "o4" in ml) else (
                "agy" if ("gemini" in ml or "agy" in ml) else ""
            )
        )
        if eng:
            se, sn = _calibrate_slot(stats, eng, m.split(" (")[0].strip(), est_chars)
            slot_ests.append(se)
            slot_n += sn

    if slot_ests:
        prep = _STAGE_PRIORS["prep"]
        lens = 0.0 if is_followup else _STAGE_PRIORS["lens"]
        closure = min(180.0, open_blocking * _STAGE_PRIORS["closure_per_item"]) if is_followup else 0.0
        merge = _STAGE_PRIORS["merge_multi"] if len(slot_ests) > 1 else _STAGE_PRIORS["merge_single"]
        verify_est = _calibrate_verify(stats, "", "", [])[0] * (1.5 if t in ("large", "large_security", "multi_agent") else 1.0)
        slot_based = prep + lens + closure + max(slot_ests) + merge + verify_est
    else:
        slot_based = tier_prior

    if tier_samples:
        med = _trimmed_median(tier_samples)
        w = len(tier_samples) / (len(tier_samples) + 3.0)
        est = (1.0 - w) * slot_based + w * med
        basis = f"티어 실측 {len(tier_samples)}건 보정"
    elif slot_n > 0:
        est = slot_based
        basis = f"엔진 실측 {slot_n}건 보정"
    else:
        est = slot_based
        basis = "티어·규모 파라미터 추정"

    est = max(25.0, min(1200.0, est))
    return {
        "est_sec": int(round(est)),
        "label": _fmt_korean_dur(est),
        "basis": basis,
    }
