"""prverifier: independently re-check each pending finding (adversarial verify).

Only verifier-confirmed findings advance to commenting.
"""
import concurrent.futures
import functools
import json
import re
import threading
import time

from . import (config, db, doc_planner, engines, feedback, ghclient, guidelines, handler, ledger, prdiff, profiles,
               progress, prompt_tpl, review_store, worktree)

# finding 하나만 재검증하므로 리뷰보다 적은 예산으로 충분
VERIFY_DIFF_CHARS = 40000
VERIFY_TARGET_DIFF_CHARS = 12000
DEFAULT_VERIFY_CONCURRENCY = 3


def _verify_concurrency(total: int) -> int:
    try:
        cfg_val = int(config.CFG.get("verify_concurrency") or DEFAULT_VERIFY_CONCURRENCY)
    except (TypeError, ValueError):
        cfg_val = DEFAULT_VERIFY_CONCURRENCY
    return min(max(1, total), max(1, cfg_val))


def _finding_level(f) -> str:
    return ((f["blocking_level"] if "blocking_level" in f.keys() else None) or "blocking")

_PUBLIC_DEMOTE_REASONS = {
    "platform_runtime_assumption": "플랫폼이나 실행 환경에 따라 달라지는 동작입니다.",
    "base_unexpanded": "기존 동작이며 이번 변경으로 영향이 확대된 근거가 없습니다.",
    "debug_or_test_only_caller": "디버그 또는 테스트 경로에서만 호출됩니다.",
    "documented_intended_tradeoff": "문서에 명시된 설계상 선택입니다.",
}
VALID_DEMOTE_CATEGORIES = frozenset(_PUBLIC_DEMOTE_REASONS)
VALID_HARM_CLASSES = frozenset({
    "security_privacy",
    "data_loss_or_duplicate",
    "unrecoverable_state",
    "functional",
    "ux",
    "perf",
})
HIGH_HARM_CLASSES = frozenset({
    "security_privacy",
    "data_loss_or_duplicate",
    "unrecoverable_state",
})
SIGNAL_GATE_DEMOTE_CATEGORY = "low_practical_impact"
SIGNAL_GATE_DEMOTE_REASON = "실무 실익 기준 경계선 참고로 전환"
_SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_FILE_LINE_RE = re.compile(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9_]+:\d+")


def _parse_signal_score(verdict: dict) -> int | None:
    """Extract a valid 0..100 integer signal_score (bools and out-of-range values fail closed as None)."""
    raw = verdict.get("signal_score") if isinstance(verdict, dict) else None
    if type(raw) is int and 0 <= raw <= 100:
        return raw
    return None


_RARE_EDGE = "rare_recoverable_edge"
_RARE_FIELDS = {
    "occurrence_likelihood": "rare",
    "impact_level": "limited",
    "recoverability": "easy",
    "exploitability": "ruled_out",
}


def _verified_rare_edge(verdict: dict) -> bool:
    """Require affirmative evidence for each dimension, including lack of practical abuse."""
    evidence = verdict.get("assessment_evidence")
    return (
        verdict.get("confirmed") is True
        and verdict.get("demote_to") == "non_blocking"
        and verdict.get("demote_category") == _RARE_EDGE
        and verdict.get("boundary_violation") is False
        and verdict.get("core_path_failure") is False
        and verdict.get("unverified_assumptions") == []
        and isinstance(verdict.get("demote_reason"), str) and bool(verdict["demote_reason"].strip())
        and isinstance(verdict.get("demote_evidence"), str)
        and bool(_FILE_LINE_RE.search(verdict["demote_evidence"]))
        and isinstance(evidence, dict)
        and all(verdict.get(k) == v and isinstance(evidence.get(k), str) and evidence[k].strip()
                for k, v in _RARE_FIELDS.items())
    )


def _evaluate_signal_gate(
    verdict: dict,
    *,
    cur_bl: str,
    sg_cfg: dict | None,
    allow_demote: bool | None = None,
) -> tuple[str, int | None, str]:
    """Evaluate verifier signal_score gate for a confirmed finding.

    Returns (action, score, rule) where action is one of:
      - 'noop': keep current status/blocking_level (disabled, missing/invalid score fail-closed,
                >= blocking_min, or non_blocking with score >= reject_below)
      - 'veto': protect finding from demotion/rejection (HIGH_HARM_CLASSES, allow_verifier_demote=False,
                missing/unknown harm_class, or invalid rare_recoverable_edge)
      - 'reject': score < reject_below for a valid non-HIGH_HARM_CLASSES finding
      - 'demote': reject_below <= score < blocking_min for blocking finding when allow_verifier_demote=True
    Never upgrades non_blocking to blocking.
    """
    score = _parse_signal_score(verdict)
    if not isinstance(sg_cfg, dict) or not sg_cfg.get("enabled"):
        return "noop", score, ""
    if score is None:
        return "noop", None, "signal_gate_missing_or_invalid_score"
    harm = str(verdict.get("harm_class") or "").strip().lower()
    reject_below = int(sg_cfg.get("reject_below", 70))
    blocking_min = int(sg_cfg.get("blocking_min", 85))
    demote_allowed = (
        bool(config.CFG.get("allow_verifier_demote", False))
        if allow_demote is None
        else bool(allow_demote)
    )
    if verdict.get("demote_category") == _RARE_EDGE and harm != "security_privacy":
        return "veto", score, "signal_gate_invalid_rare_edge"
    if harm in HIGH_HARM_CLASSES:
        if (harm == "security_privacy" and cur_bl == "blocking"
                and reject_below <= score < blocking_min and _verified_rare_edge(verdict)):
            if not demote_allowed:
                return "veto", score, "signal_gate_veto_demote_disabled"
            return "demote", score, "signal_gate_rare_recoverable_edge"
        if (cur_bl == "blocking" and score < blocking_min) or score < reject_below:
            return "veto", score, "signal_gate_veto_high_harm"
        return "noop", score, ""
    # Fail closed when harm_class is missing/unknown so unlabelled security/data-loss
    # findings are never silently rejected or demoted.
    if harm not in VALID_HARM_CLASSES:
        if score < reject_below or (cur_bl == "blocking" and score < blocking_min):
            return "veto", score, "signal_gate_missing_harm_class"
        return "noop", score, "signal_gate_missing_harm_class"
    if score < reject_below:
        return "reject", score, "signal_gate_rejected_low_signal"
    if cur_bl == "blocking" and score < blocking_min:
        if not demote_allowed:
            return "veto", score, "signal_gate_veto_demote_disabled"
        return "demote", score, "signal_gate_demoted_low_impact"
    return "noop", score, ""


def _has_existing_thread(f) -> bool:
    cid = str(f["comment_id"] or "").strip() if "comment_id" in f.keys() else ""
    return cid == "exists" or db.is_my_post(cid)


def _enforce_post_verify_non_blocking_cap(c, card, gpolicy: dict | None, *, candidates=None) -> list[str]:
    """Apply the publication budget to fresh candidates after duplicate detection.

    Keeps already-posted threads untouched and retains the highest-value confirmed
    non_blocking rows (harm protection -> severity -> signal_score -> id); surplus unposted rows are marked
    rejected with suppressed_reason='post_verify_non_blocking_cap' (rendered in ledger as
    budget-capped rather than false positive).
    """
    budgets = (gpolicy.get("budgets") if isinstance(gpolicy, dict) else None) or {}
    cap = budgets.get("max_non_blocking_findings")
    if type(cap) is not int or cap < 0:
        return []
    confirmed = candidates if candidates is not None else db.findings_for_card(c, card["id"], status="confirmed")
    nb_rows = [
        f for f in confirmed
        if f["status"] == "confirmed" and _finding_level(f) == "non_blocking"
        and not _has_existing_thread(f)
    ]
    if len(nb_rows) <= cap:
        return []

    parsed: list[tuple[tuple[int, int, int, int], object, dict]] = []
    for f in nb_rows:
        try:
            det = json.loads(f["body"]) if f["body"] else {}
        except ValueError:
            det = {}
        if not isinstance(det, dict):
            det = {}
        sev = str(f["severity"] or "medium").strip().lower()
        sev_r = _SEV_RANK.get(sev, 2)
        sc = det.get("signal_score")
        sc_val = sc if (type(sc) is int and 0 <= sc <= 100) else 75
        harm = str(det.get("harm_class") or "").strip().lower()
        # Preserve the gate's safety ordering within the configured publication budget.
        protection = 2
        if harm in HIGH_HARM_CLASSES:
            protection = 0
        elif harm not in VALID_HARM_CLASSES and det.get("demoted_from") == "blocking":
            protection = 1
        parsed.append(((protection, sev_r, -sc_val, int(f["id"])), f, det))
    parsed.sort(key=lambda item: item[0])

    kept_fps = [item[1]["fp"] for item in parsed[:cap]]
    dropped_fps: list[str] = []
    for _key, f, det in parsed[cap:]:
        det = dict(det)
        det["suppressed_reason"] = "post_verify_non_blocking_cap"
        changed = c.execute(
            "UPDATE findings SET status='rejected', body=?, updated_at=? WHERE id=? AND card_id=? "
            "AND status='confirmed' AND comment_id IS ? AND updated_at=?",
            (json.dumps(det, ensure_ascii=False), db.now(), f["id"], card["id"], f["comment_id"], f["updated_at"]),
        )
        dropped_fps.append(f["fp"])
        if not changed.rowcount:
            continue
        db.log_event(c, "finding_cap_suppressed", card["key"], {
            "fp": f["fp"],
            "cap": cap,
            "kept_fps": kept_fps,
            "signal_score": det.get("signal_score"),
            "reason": "post_verify_non_blocking_cap",
        })
    return dropped_fps


def _evaluate_r6b_demote_veto(verdict: dict, *, allow_demote: bool | None = None) -> tuple[bool, str]:
    """Return (vetoed, veto_rule). Vetoing a demotion keeps `blocking` (never upgrades).

    By default (`allow_verifier_demote=False`), the verifier LLM cannot solo-demote a
    confirmed blocking finding to non-blocking — it may only confirm or reject false positives.
    When `allow_verifier_demote=True` (opt-in), require closed-enum `demote_category`,
    closed-enum `harm_class`, `file:line` in `demote_evidence`, and veto all HIGH_HARM_CLASSES.
    """
    enabled = bool(config.CFG.get("allow_verifier_demote", False)) if allow_demote is None else bool(allow_demote)
    if not enabled:
        return True, "R6b_veto_demote_disabled"
    cat = str(verdict.get("demote_category") or "").strip().lower()
    harm = str(verdict.get("harm_class") or "").strip().lower()
    ev = str(verdict.get("demote_evidence") or "").strip()
    if cat not in VALID_DEMOTE_CATEGORIES:
        return True, "R6b_veto_unstructured_category"
    if harm not in VALID_HARM_CLASSES:
        return True, "R6b_veto_unstructured_harm"
    if not _FILE_LINE_RE.search(ev):
        return True, "R6b_veto_missing_evidence_loc"
    if harm in HIGH_HARM_CLASSES:
        if cat == "platform_runtime_assumption":
            return True, "R6b_veto_high_harm_runtime"
        return True, "R6b_veto_high_harm"
    return False, ""


def _finish_legacy_card(c, card, policy: dict, meta: dict, audit_invalid) -> None:
    """F9: verifier 재개(pending=0)와 정상 종료가 동일한 전이 규칙을 사용한다.

    마지막 finding을 confirmed로 저장한 직후 프로세스가 중단되어도 미게시 confirmed 행을 먼저
    확인해 commenting으로 넘긴다.
    """
    repo, pr = card["repo"], card["pr_number"]
    is_doc = policy.get("profile_type") == "doc"
    confirmed = db.findings_for_card(c, card["id"], status="confirmed")
    if confirmed:
        db.set_status_if_active(c, card["id"], "commenting")
        return
    decision_pending = db.pending_decision_findings(c, repo, pr)
    if is_doc and (meta.get("doc_reminder_plan") or meta.get("doc_reminder")):
        terminal = "commenting"
    elif is_doc:
        has_open_doc = bool(
            audit_invalid or decision_pending
            or db.open_my_blocking_count(c, repo, pr)
            or db.open_foreign_blocking_findings_count(c, repo, pr)
        )
        terminal = "commented" if has_open_doc else policy["no_confirmed_terminal"]
    elif audit_invalid or decision_pending or db.open_findings_count(c, repo, pr):
        # 신규 지적이 전부 기각돼도, 재판정을 건너뛴 기존 지적이 남아 있으면
        # LGTM 이 아니다 — reviewer 쪽만 막아 두고 이 경로를 비워 뒀다(셀프 3회차)
        terminal = "commented"
    else:
        terminal = policy["no_confirmed_terminal"]
    db.set_status_if_active(c, card["id"], terminal)


def _apply_verify_result(
    c, card, item: dict, verdict: dict, item_elapsed: float,
    *, hybrid: bool, done_count: int, total: int, item_durs: list[float],
    gpolicy: dict | None = None, has_remote_thread=None,
) -> None:
    """Persist one verifier verdict atomically on the main thread (SQLite-safe)."""
    f = item["finding"]
    detail = item["detail"]
    item_engine = item["engine"]
    item_opts = item["opts"]
    status = "confirmed" if verdict.get("confirmed") else "rejected"
    cur_bl = item["blocking_level"]
    final_bl = f["blocking_level"] if "blocking_level" in f.keys() else None
    demoted = False
    veto_rule = ""
    r6b_veto_logged = ""
    sig_score = _parse_signal_score(verdict) if hybrid else None
    sg_action = ""
    sg_rule = ""
    pending_events: list[tuple[str, dict]] = []
    updated_detail = dict(detail) if hybrid else detail

    if hybrid:
        harm_cls = str(verdict.get("harm_class") or "").strip().lower()
        if sig_score is not None:
            updated_detail["signal_score"] = sig_score
        if harm_cls in VALID_HARM_CLASSES:
            updated_detail["harm_class"] = harm_cls
        if status == "confirmed":
            sg_cfg = guidelines.signal_gate_config(gpolicy)
            posted = _has_existing_thread(f)
            sg_action, _, sg_rule = _evaluate_signal_gate(verdict, cur_bl=cur_bl, sg_cfg=sg_cfg)
            if sg_action in ("reject", "demote"):
                # First encounter: commenter has not yet restored the URL or recorded 'exists'.
                if not posted and has_remote_thread is not None:
                    posted = has_remote_thread(f["fp"], detail)
                if posted:
                    sg_action, sg_rule = "veto", "signal_gate_veto_posted"
            if sg_action == "reject":
                status = "rejected"
                updated_detail["rejected_reason"] = sg_rule
                pending_events.append(("finding_signal_gate_rejected", {
                    "fp": f["fp"],
                    "signal_score": sig_score,
                    "harm_class": harm_cls,
                    "blocking_level": cur_bl,
                    "rule": sg_rule,
                }))
            else:
                if verdict.get("drop_regression_risk") is True:
                    updated_detail["regression_risk"] = ""
                refuted_callers = handler.normalize_refuted_callers(verdict.get("refuted_callers"))
                if refuted_callers:
                    updated_detail["refuted_callers"] = refuted_callers
                if sg_action == "veto":
                    veto_rule = sg_rule
                    pending_events.append(("finding_signal_gate_vetoed", {
                        "fp": f["fp"],
                        "signal_score": sig_score,
                        "harm_class": harm_cls,
                        "blocking_level": cur_bl,
                        "veto_rule": sg_rule,
                    }))
                if (
                    not posted
                    and cur_bl == "blocking"
                    and str(verdict.get("demote_to") or "").strip().lower() == "non_blocking"
                ):
                    vetoed, r6b_veto_rule = _evaluate_r6b_demote_veto(verdict)
                    demote_cat = str(verdict.get("demote_category") or "").strip().lower()
                    demote_ev = str(verdict.get("demote_evidence") or "").strip()
                    demote_rsn = str(verdict.get("demote_reason") or verdict.get("reason") or "").strip()
                    if vetoed:
                        r6b_veto_logged = r6b_veto_rule
                        # Nit 1: avoid contradictory vetoed->demoted audit pair when signal_gate takes over
                        if sg_action != "demote":
                            veto_rule = veto_rule or r6b_veto_rule
                            pending_events.append(("finding_verifier_demote_vetoed", {
                                "fp": f["fp"], "veto_rule": r6b_veto_rule,
                                "demote_category": demote_cat, "harm_class": harm_cls,
                                "demote_evidence": demote_ev, "demote_reason": demote_rsn,
                            }))
                    else:
                        # S-3: persist demote provenance in finding body so commenter can display it
                        updated_detail["blocking_level"] = "non_blocking"
                        updated_detail["demoted_from"] = "blocking"
                        updated_detail["demote_category"] = demote_cat
                        # Only publish the validated location and category explanation.
                        # The original free text stays in the private verification event.
                        updated_detail["demote_evidence"] = _FILE_LINE_RE.search(demote_ev).group()
                        updated_detail["demote_reason"] = _PUBLIC_DEMOTE_REASONS[demote_cat]
                        final_bl = "non_blocking"
                        demoted = True
                        pending_events.append(("finding_verifier_demoted", {
                            "fp": f["fp"], "from": "blocking", "to": "non_blocking",
                            "rule": "R6b_verifier_demoted",
                            "demote_category": demote_cat, "harm_class": harm_cls,
                            "demote_evidence": demote_ev, "demote_reason": demote_rsn,
                        }))
                if not demoted and sg_action == "demote" and cur_bl == "blocking":
                    # M1: store fixed Korean demote_reason for GitHub comments so verifier score text never leaks
                    raw_reason = str(verdict.get("reason") or "").strip()
                    updated_detail["blocking_level"] = "non_blocking"
                    updated_detail["demoted_from"] = "blocking"
                    rare = sg_rule == "signal_gate_rare_recoverable_edge"
                    updated_detail["demote_category"] = _RARE_EDGE if rare else SIGNAL_GATE_DEMOTE_CATEGORY
                    updated_detail["demote_reason"] = (
                        "발생 조건이 드물고 영향이 제한적이며 쉽게 복구할 수 있습니다."
                        if rare else SIGNAL_GATE_DEMOTE_REASON
                    )
                    if raw_reason:
                        updated_detail["verify_reason"] = raw_reason
                    final_bl = "non_blocking"
                    demoted = True
                    pending_events.append(("finding_verifier_demoted", {
                        "fp": f["fp"], "from": "blocking", "to": "non_blocking",
                        "rule": sg_rule,
                        "demote_category": updated_detail["demote_category"],
                        "assessment_evidence": verdict.get("assessment_evidence") if rare else None,
                        "harm_class": harm_cls,
                        "signal_score": sig_score,
                        "demote_reason": updated_detail["demote_reason"],
                        "verify_reason": raw_reason,
                    }))

    # S5: commit final status, blocking_level, and body atomically in a single UPDATE
    if hybrid and (demoted or updated_detail != detail):
        c.execute(
            "UPDATE findings SET status=?, blocking_level=?, body=?, updated_at=? WHERE id=?",
            (status, final_bl, json.dumps(updated_detail, ensure_ascii=False), db.now(), f["id"]),
        )
    else:
        db.set_finding_status(c, f["id"], status)

    for ev_type, ev_detail in pending_events:
        db.log_event(c, ev_type, card["key"], ev_detail)
    db.log_event(c, "finding_verified", card["key"],
                 {"fp": f["fp"], "confirmed": status == "confirmed",
                  "raw_confirmed": verdict.get("confirmed"),
                  "signal_score": sig_score,
                  "signal_gate_action": sg_action,
                  "demoted": demoted, "veto_rule": veto_rule,
                  "r6b_veto_rule": r6b_veto_logged if demoted else "",
                  "reason": verdict.get("reason")})
    item_durs.append(round(item_elapsed, 2))
    progress.record_stage_timing(
        c, card["key"], "verify", item_elapsed,
        engine=item_engine, model=(item_opts or {}).get("model") or "",
    )
    progress.update_card_progress(c, card["id"], {
        "done": done_count, "total": total,
        "item_started_at": time.time(), "item_durs": item_durs[-20:],
    })


def process(c, card):
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    audit_invalid = meta.get("pathway_audit_invalid")
    pending = db.findings_for_card(c, card["id"], status="pending_verify")
    if not pending:
        if hybrid:
            # M1 & S12: always hand off to commenter so _hybrid_terminal runs
            # complete_attempt, manifest finalization, posting of confirmed rows, and lgtm_blockers.
            db.set_status_if_active(c, card["id"], "commenting")
            return
        _finish_legacy_card(c, card, policy, meta, audit_invalid)
        return

    raw_diff = prdiff.fetch(c, card)
    is_doc = policy.get("profile_type") == "doc"
    try:
        author = ghclient.pr_author_identity(repo, pr)
        replies = ghclient.collect_author_replies(repo, pr, author)
    except ghclient.GhError:
        replies = []
    # M4 + F9: 최초 verify 시점의 보수적 회신 지문만 기록(부분 재시도 시 기존 지문을 덮어쓰지 않음).
    if "verify_replies_digest" not in meta:
        db.merge_payload(c, card["id"], {"verify_replies_digest": ghclient.replies_digest(replies)})
    prior_findings, author_notes = ledger.build(c, repo, pr, replies)
    conversation = ghclient.pr_conversation(repo, pr) if is_doc else ""
    blocking_spec = None
    non_blocking_spec = None
    if hybrid:
        shared_manifest = prdiff.file_manifest(raw_diff)
        renamed = prdiff.rename_sources(raw_diff)
        # fetch may have just persisted the merge base on this card.
        current = db.get_card(c, card["key"]) or card
        meta = json.loads(current["payload"] or "{}")
        merge_base = prdiff.merge_base_for_head(meta, head, current["base_sha"] or "HEAD")
        gpolicy = review_store.attempt_guidelines(c, card) or guidelines.load_policy()
        # blocking은 advanced(high), non_blocking/nit은 표준(base) 모델로 분리해 검증한다
        has_blocking = any(_finding_level(f) == "blocking" for f in pending)
        has_non_blocking = any(_finding_level(f) != "blocking" for f in pending)
        single_eng, single_opts = engines.single_engine_spec(c, card)
        if single_eng:
            # 단일 엔진 고정: 사용자가 고른 모델 1개(기본 또는 고급)로 검증한다
            v_cfg = {
                "slot": "verify",
                "engine": single_eng,
                "model": (single_opts or {}).get("model") or "",
                "effort": (single_opts or {}).get("effort") or "",
                "require_verified_model": bool((single_opts or {}).get("require_verified_model")),
            }
            res_v = guidelines.resolve_slot_model(
                v_cfg, explicit_engine=single_eng, repo_policy=policy,
            )
            engine = res_v["resolved"]["engine"]
            opts = engines.runner_opts(engine, res_v["resolved"]["model"], res_v["resolved"]["effort"])
            blocking_spec = non_blocking_spec = (engine, opts)
        elif engines.is_auto_pool_configured(c) or (card["engine"] or "") == engines.AUTO_ENGINE:
            try:
                v_meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
            except ValueError:
                v_meta = {}
            rev_engs = set(v_meta.get("hybrid_reviewer_engines") or []) if isinstance(v_meta, dict) else set()
            card_tier = str((v_meta.get("hybrid_tier") if isinstance(v_meta, dict) else "") or meta.get("hybrid_tier") or "")
            if has_blocking:
                auto_b = engines.auto_stage_slot(
                    c, "verify", prefer_exclude=rev_engs, commit_state=True, repo_policy=policy,
                    has_blocking=True, model_axis=("base" if card_tier == "light" else ""), policy=gpolicy,
                )
                if not auto_b:
                    raise guidelines.ModelUnavailableError(
                        "no registered and ready engine available for verify stage",
                        engine="auto", model="", effort="", reason="no_registered_ready_engine",
                    )
                res_b = guidelines.resolve_slot_model(
                    auto_b, explicit_engine=auto_b["engine"], repo_policy=policy,
                )
                b_eng = res_b["resolved"]["engine"]
                b_opts = engines.runner_opts(b_eng, res_b["resolved"]["model"], res_b["resolved"]["effort"])
                blocking_spec = (b_eng, b_opts)
            if has_non_blocking:
                try:
                    auto_nb = engines.auto_stage_slot(
                        c, "verify", prefer_exclude=rev_engs, commit_state=(not has_blocking),
                        repo_policy=policy, has_blocking=False, model_axis="base", policy=gpolicy,
                    )
                    if not auto_nb:
                        raise guidelines.ModelUnavailableError(
                            "no registered and ready engine available for verify stage",
                            engine="auto", model="", effort="", reason="no_registered_ready_engine",
                        )
                    res_nb = guidelines.resolve_slot_model(
                        auto_nb, explicit_engine=auto_nb["engine"], repo_policy=policy,
                    )
                    nb_eng = res_nb["resolved"]["engine"]
                    nb_opts = engines.runner_opts(nb_eng, res_nb["resolved"]["model"], res_nb["resolved"]["effort"])
                    non_blocking_spec = (nb_eng, nb_opts)
                except guidelines.ModelUnavailableError:
                    if blocking_spec is not None:
                        non_blocking_spec = blocking_spec
                    else:
                        raise
            engine, opts = blocking_spec if has_blocking else non_blocking_spec
        else:
            res_v = guidelines.resolve_slot_model(gpolicy["stages"]["verify"], repo_policy=policy)
            engine = res_v["resolved"]["engine"]
            opts = engines.runner_opts(engine, res_v["resolved"]["model"], res_v["resolved"]["effort"])
            blocking_spec = non_blocking_spec = (engine, opts)
    else:
        engine = card["engine"] or "claude"
        if engine == engines.AUTO_ENGINE:
            # 보조 단계라 단계 SWRR 을 쓴다 — 1차 리뷰 카운터를 소비하지 않는다
            real_eng = engines.pick_auto_engine(
                c, commit_state=True, repo_policy=policy, state_key=db.AUTO_STAGE_RR_STATE,
            )
            if not real_eng:
                raise guidelines.ModelUnavailableError(
                    "no registered and ready engine available for legacy verify",
                    engine="auto", model="", effort="", reason="no_registered_ready_engine",
                )
            db.set_engine(c, card["id"], real_eng)
            card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
            engine = real_eng
            opts = engines.stamp(c, card)
        else:
            opts = engines.run_opts(c, card)  # 리뷰를 시작할 때 찍힌 모델 · effort
        blocking_spec = non_blocking_spec = (engine, opts)
    meta["verify_model"] = {
        "engine": engine,
        "model": (opts or {}).get("model") or "",
        "effort": (opts or {}).get("effort") or "",
    }
    if non_blocking_spec and blocking_spec and non_blocking_spec != blocking_spec:
        nb_eng, nb_opts = non_blocking_spec
        meta["verify_non_blocking_model"] = {
            "engine": nb_eng,
            "model": (nb_opts or {}).get("model") or "",
            "effort": (nb_opts or {}).get("effort") or "",
        }
    else:
        meta.pop("verify_non_blocking_model", None)
    c.execute(
        "UPDATE cards SET payload=?, updated_at=? WHERE id=?",
        (json.dumps(meta, ensure_ascii=False), db.now(), card["id"]),
    )
    wt = None
    t_ver_start = time.time()
    item_durs: list[float] = []
    progress.update_card_progress(c, card["id"], {
        "stage": "verifying", "phase": "verify",
        "started_at": t_ver_start, "item_started_at": t_ver_start,
        "done": 0, "total": len(pending),
        "engine": engine, "model": (opts or {}).get("model") or "",
        "effort": (opts or {}).get("effort") or "",
        "item_durs": [],
    }, replace=True)
    try:
        if hybrid:
            wt_engine = "agy" if (
                engine == "agy"
                or (blocking_spec and blocking_spec[0] == "agy")
                or (non_blocking_spec and non_blocking_spec[0] == "agy")
            ) else engine
            wt = worktree.make_worktree(repo, pr, head, wt_engine, attempt_id=card["key"], slot="verify")
        else:
            wt = worktree.make_worktree(repo, pr, head, engine)

        # blocking 항목을 먼저 배치하고, 모든 프롬프트·모델 스펙을 메인 스레드에서 사전 준비한다
        ordered_pending = (
            [f for f in pending if _finding_level(f) == "blocking"]
            + [f for f in pending if _finding_level(f) != "blocking"]
        ) if hybrid else list(pending)
        work_items: list[dict] = []
        for f in ordered_pending:
            detail = json.loads(f["body"]) if f["body"] else {}
            cur_bl = _finding_level(f)
            if hybrid:
                target_file = f["file"] or ""
                old_path = renamed.get(target_file, "")
                local_target = (worktree.local_file_diff(repo, merge_base, head, target_file,
                                                       context_lines=8, old_path=old_path)
                                if merge_base and target_file and old_path is not None else None)
                diff, truncated = prdiff.pack_target_file(
                    raw_diff, target_file, budget=VERIFY_TARGET_DIFF_CHARS, local_target_diff=local_target)
                if truncated:
                    db.log_event(c, "diff_truncated", card["key"],
                                 {"fp": f["fp"], "file": target_file, "budget": VERIFY_TARGET_DIFF_CHARS})
                v_prompt = guidelines.assemble_verify_prompt(
                    gpolicy,
                    tokens={
                        "REPO": repo, "PR": pr, "HEAD": head,
                        "PR_TITLE": str(meta.get("title") or "").strip() or "(제목 없음)",
                        "MERGE_BASE": merge_base or "(미확인)",
                        "FILE": f["file"] or "", "LINE": f["line"] or "",
                        "BLOCKING_LEVEL": cur_bl,
                        "EVIDENCE_LEVEL": detail.get("evidence_level") or "(미기재)",
                        "UNVERIFIED_ASSUMPTIONS": json.dumps(
                            detail.get("unverified_assumptions") or [], ensure_ascii=False
                        ),
                        "EXIT_CRITERIA": detail.get("exit_criteria") or "(미기재)",
                        "REGRESSION_RISK": handler._normalize_regression_risk(detail.get("regression_risk")) or "(없음)",
                        "TITLE": f["title"] or "",
                        "PROBLEM": detail.get("problem", ""),
                        "FIX": detail.get("fix", ""),
                        "DIFF": diff,
                        "FILES": shared_manifest,
                        "PRIOR_FINDINGS": prior_findings,
                        "AUTHOR_NOTES": author_notes,
                    },
                )
                prompt = v_prompt["prompt"]
                item_engine, item_opts = (
                    (blocking_spec or (engine, opts))
                    if cur_bl == "blocking"
                    else (non_blocking_spec or (engine, opts))
                )
            else:
                # Keep legacy's preferred file (and doc related files) even when exceeding the full-diff budget.
                prefer_files = [f["file"]]
                if policy.get("profile_type") == "doc" and isinstance(detail.get("related"), list):
                    for ritem in detail.get("related")[:2]:
                        if isinstance(ritem, dict) and ritem.get("file"):
                            prefer_files.append(str(ritem["file"]))
                diff, manifest, omitted = prdiff.pack(
                    raw_diff, VERIFY_DIFF_CHARS, prefer=prefer_files)
                if omitted:
                    db.log_event(c, "diff_truncated", card["key"],
                                 {"fp": f["fp"], "omitted_files": omitted,
                                  "total_chars": len(raw_diff), "budget": VERIFY_DIFF_CHARS})
                doc_ctx = (
                    doc_planner.build_verify_context(
                        wt, meta.get("doc_review_plan") if isinstance(meta, dict) else None,
                        f["file"], detail.get("related"),
                    )
                    if policy.get("profile_type") == "doc" else ""
                )
                prompt = prompt_tpl.render(
                    profiles.prompt_name(policy, "verify"), REPO=repo, PR=pr, HEAD=head,
                    FILE=f["file"], LINE=f["line"], TITLE=f["title"],
                    PROBLEM=detail.get("problem", ""), FIX=detail.get("fix", ""),
                    DIFF=diff, FILES=manifest, CONVERSATION=conversation,
                    PRIOR_FINDINGS=prior_findings, AUTHOR_NOTES=author_notes,
                    CATEGORY=detail.get("category", ""),
                    EVIDENCE=detail.get("evidence", ""),
                    IMPACT=detail.get("impact", ""),
                    REQUIRED_DECISION=detail.get("required_decision", ""),
                    DOC_CONTEXT=doc_ctx,
                )
                item_engine, item_opts = engine, opts
            work_items.append({
                "finding": f, "detail": detail, "blocking_level": cur_bl,
                "prompt": prompt, "engine": item_engine, "opts": item_opts,
            })

        # Both verifier paths apply results on the main thread. Fetch at most once per pass.
        @functools.cache
        def remote_marker_bodies():
            # Let lookup errors reach the stage retry before persisting a rejection or demotion.
            if policy.get("comment_policy") == "silent":
                return []
            return [
                com["body"] for com in ghclient.list_review_comments_strict(repo, pr)
                if com.get("body") and not ghclient.is_diagnostic_comment(com["body"])
                and not ghclient.is_relax_comment(com["body"])
            ]

        def has_remote_thread(fp, detail):
            # Match commenter's F10 rule: ignore old markers on a reopened finding.
            if head and detail.get("reopened_from_resolved") == head:
                return False
            return any(feedback.marker_matches(fp, body) for body in remote_marker_bodies())

        max_workers = _verify_concurrency(len(work_items)) if hybrid else 1
        if not hybrid or max_workers <= 1:
            for idx, item in enumerate(work_items):
                t_item = time.time()
                progress.update_card_progress(c, card["id"], {
                    "done": idx, "total": len(work_items),
                    "item_started_at": t_item, "current_file": item["finding"]["file"] or "",
                })
                if hybrid:
                    try:
                        with engines.llm_call_slot():
                            verdict = engines.run_json(
                                item["prompt"], engine=item["engine"], cwd=wt, add_dir=wt, **item["opts"],
                            )
                        if not isinstance(verdict, dict) or not isinstance(verdict.get("confirmed"), bool):
                            raise ValueError(f"verifier returned non-boolean confirmed for {item['finding']['fp']}: {verdict!r}")
                    except engines.StageEngineError:
                        raise
                    except Exception as exc:
                        raise engines.StageEngineError(
                            f"verify ({item['engine']}) failed: {exc}",
                            engine=item["engine"],
                            stage="verify",
                            cause=exc,
                        ) from exc
                else:
                    try:
                        verdict = engines.run_json(
                            item["prompt"], engine=item["engine"], cwd=wt, add_dir=wt, **item["opts"],
                        )
                    except Exception:  # noqa: BLE001 - engine failure -> treat as unverified
                        verdict = {"confirmed": False, "reason": "verify failed"}
                _apply_verify_result(
                    c, card, item, verdict, max(0.1, time.time() - t_item),
                    hybrid=hybrid, done_count=idx + 1, total=len(work_items), item_durs=item_durs,
                    gpolicy=gpolicy if hybrid else None, has_remote_thread=has_remote_thread,
                )
        else:
            cancel_ev = threading.Event()

            def _run_one(item: dict):
                if cancel_ev.is_set():
                    return ("cancelled", None, 0.0)
                try:
                    with engines.llm_call_slot():
                        if cancel_ev.is_set():
                            return ("cancelled", None, 0.0)
                        t0 = time.time()
                        verdict = engines.run_json(
                            item["prompt"], engine=item["engine"], cwd=wt, add_dir=wt, **item["opts"],
                        )
                    if not isinstance(verdict, dict) or not isinstance(verdict.get("confirmed"), bool):
                        raise ValueError(f"verifier returned non-boolean confirmed for {item['finding']['fp']}: {verdict!r}")
                    return ("ok", verdict, max(0.1, time.time() - t0))
                except engines.StageEngineError:
                    raise
                except Exception as exc:
                    raise engines.StageEngineError(
                        f"verify ({item['engine']}) failed: {exc}",
                        engine=item["engine"],
                        stage="verify",
                        cause=exc,
                    ) from exc

            done_count = 0
            first_error = None
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                fut_map = {pool.submit(_run_one, item): item for item in work_items}
                for fut in concurrent.futures.as_completed(fut_map):
                    item = fut_map[fut]
                    if fut.cancelled():
                        continue
                    try:
                        state, verdict, elapsed = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        cancel_ev.set()
                        for other in fut_map:
                            if other is not fut:
                                other.cancel()
                        if first_error is None:
                            first_error = exc
                        continue
                    if state != "ok":
                        continue
                    done_count += 1
                    _apply_verify_result(
                        c, card, item, verdict, elapsed,
                        hybrid=True, done_count=done_count, total=len(work_items), item_durs=item_durs,
                        gpolicy=gpolicy, has_remote_thread=has_remote_thread,
                    )
            if first_error is not None:
                raise first_error
    finally:
        if wt:
            worktree.remove_worktree(repo, wt)

    if hybrid:
        # M1: hybrid verifier never decides terminal directly; commenter._hybrid_terminal
        # owns complete_attempt, manifest finalization, large_pr_notice, and lgtm_blockers.
        db.set_status_if_active(c, card["id"], "commenting")
        return
    _finish_legacy_card(c, card, policy, meta, audit_invalid)
