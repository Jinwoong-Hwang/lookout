"""Deterministic hybrid code-review orchestrator (v2.1).

Responsibilities:
  1. plan_review(): 0-LLM deterministic classification, tier/model resolution, file-hash
     incremental scoping, priority diff packing, and layered prompt assembly.
  2. run_review_slots(): isolated per-slot worktree execution with exact prompt/model cache
     reuse, global LLM concurrency cap, and fail-closed partial-slot error propagation.
  3. synthesize_review(): code-only demotion rules R1-R5, closed_by_decision suppression,
     follow-up nit suppression, multi-slot dedupe (calling merge LLM 1x ONLY when cross-slot
     line-overlap pairs exist), and converge-deep (roundtrip >= 3) dual-slot verdict contract.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from . import config, db, engines, guidelines, keys, pr_classifier, prdiff, review_store, worktree

LOG = logging.getLogger(__name__)
VALID_BLOCKING_LEVELS = ("blocking", "non_blocking", "nit")
VALID_EVIDENCE_LEVELS = ("code_verified", "static_inference", "runtime_unverified")
VALID_CONVERGE_VERDICTS = ("still_valid", "fixed", "not_a_defect")
REVIEW_LENS_ELIGIBLE_TIERS = frozenset({"deep_single", "multi_agent", "large", "large_security"})
_BL_RANK = {"blocking": 0, "non_blocking": 1, "nit": 2}
CLOSED_DECISION_STATUSES = ("dismissed", "deferred", "dismiss_pending", "defer_pending")
_LINE_INT_RE = re.compile(r"(\d+)")
_SEM_LOCK = threading.Lock()
_LLM_SEM: threading.Semaphore | None = None
_LLM_SEM_CAP: int = 0


class SlotExecutionError(RuntimeError):
    """Raised when any required reviewer slot fails (never silently ignored)."""

    def __init__(
        self,
        message: str,
        *,
        slot: str,
        engine: str,
        model: str,
        effort: str,
        is_quota: bool = False,
    ):
        super().__init__(message)
        self.slot = slot
        self.engine = engine
        self.model = model
        self.effort = effort
        self.is_quota = is_quota


def _llm_semaphore(max_calls: int | None = None) -> threading.Semaphore:
    global _LLM_SEM, _LLM_SEM_CAP
    cap = max(1, int(max_calls or config.CFG.get("max_concurrent_llm_calls", 4)))
    with _SEM_LOCK:
        if _LLM_SEM is None or _LLM_SEM_CAP != cap:
            _LLM_SEM = threading.Semaphore(cap)
            _LLM_SEM_CAP = cap
        return _LLM_SEM


def _parse_line_span(line_val) -> tuple[int, int] | None:
    nums = [int(x) for x in _LINE_INT_RE.findall(str(line_val or ""))]
    if not nums:
        return None
    if len(nums) == 1:
        return nums[0], nums[0]
    lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
    return lo, hi


def _line_in_hunks(span: tuple[int, int] | None, hunks: list[tuple[int, int]] | None) -> bool:
    if span is None or not hunks:
        return False
    lo, hi = span
    return any(not (hi < h_start or lo > h_end) for h_start, h_end in hunks)


def _spans_overlap(a: tuple[int, int] | None, b: tuple[int, int] | None, margin: int = 5) -> bool:
    if a is None or b is None:
        return False
    return not (a[1] + margin < b[0] or b[1] + margin < a[0])


def _stable_rule(finding: dict) -> str:
    rule = str(finding.get("rule") or "").strip()
    if rule:
        return rule
    raw = "|".join(str(finding.get(k, "")) for k in ("file", "title"))
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:48] or "finding"
    return slug


def _count_non_excluded(paths: list[str], exclude_globs: list[str]) -> list[str]:
    return [p for p in paths if not any(pr_classifier.match_glob(p, g) for g in exclude_globs)]


def _match_coverage_glob(path: str, pattern: str) -> bool:
    """Match coverage-exempt globs strictly: root-only `*.md` never matches nested `prompts/system.md`."""
    norm = (path or "").lstrip("./")
    pat = (pattern or "").lstrip("./")
    if not norm or not pat:
        return False
    if "/" not in pat:
        import fnmatch
        return "/" not in norm and fnmatch.fnmatch(norm, pat)
    return pr_classifier.match_glob(norm, pat)


def _is_coverage_exempt(path: str, policy: dict) -> bool:
    """S-1: Narrow coverage exemption (tests, docs/**, root *.md) — never exempts requirements.txt or prompt .md."""
    exempt_globs = policy.get("coverage_exempt_globs")
    if exempt_globs is None:
        # Backward-compat fallback for synthetic test policies without coverage_exempt_globs
        types_cfg = policy.get("types") or {}
        test_globs = (types_cfg.get("test_only") or {}).get("path_globs") or []
        exempt_globs = list(test_globs) + ["docs/**", "*.md", "*.mdx"]
    return any(_match_coverage_glob(path, g) for g in exempt_globs)


def _build_coverage_manifest(
    all_chunks: list[tuple[str, str, int, int]],
    *,
    included_set: set[str],
    first_look_set: set[str],
    reviewed_hashes: dict[str, str],
    waived_hashes: dict[str, str],
    current_hashes: dict[str, str],
    oversize_set: set[str],
    exclude_globs: list[str],
    policy: dict,
    has_prod_files: bool,
) -> str:
    """S-4: Build accurate PR-wide file coverage manifest so follow-up turns never claim '전체 diff 포함'."""
    total_a = sum(f[2] for f in all_chunks)
    total_d = sum(f[3] for f in all_chunks)
    lines = [
        f"PR 전체 {len(all_chunks)} files changed (+{total_a} / -{total_d}). "
        f"이번 턴 diff 포함: {len(included_set)}개 파일.",
        "",
    ]
    for path, _chunk, a, d in all_chunks:
        if not path:
            continue
        if any(pr_classifier.match_glob(path, g) for g in exclude_globs):
            tag = "[제외(lock/생성)]"
        elif path in first_look_set:
            tag = "[첫 검토(소진)·diff 포함]"
        elif path in included_set:
            tag = "[이번 턴·diff 포함]"
        elif has_prod_files and _is_coverage_exempt(path, policy):
            tag = "[면제(테스트/문서)]"
        elif path in oversize_set:
            tag = "[예산 초과(oversize)·미검토]"
        elif waived_hashes.get(path) == current_hashes.get(path) and current_hashes.get(path):
            tag = "[운영자 면제(waived)]"
        elif reviewed_hashes.get(path) == current_hashes.get(path) and current_hashes.get(path):
            tag = "[이전 검토 완료]"
        else:
            tag = "[미검토·예산 생략]"
        lines.append(f"{tag} {path} (+{a}/-{d})")
    return "\n".join(lines)


def _finding_detail(row: dict) -> dict:
    try:
        body = json.loads(row.get("body") or "{}")
    except (ValueError, TypeError):
        return {}
    return body if isinstance(body, dict) else {}


def normalize_refuted_callers(value) -> list[str]:
    if not isinstance(value, list):
        return []
    callers = []
    for caller in value:
        if isinstance(caller, str):
            caller = " ".join(caller.split())[:200].rstrip()
            if caller:
                callers.append(caller)
                if len(callers) == 10:
                    break
    return callers


def format_exit_criteria(detail: dict, *, include_refuted_callers: bool = False) -> str:
    value = detail.get("exit_criteria")
    criteria = value.strip() if isinstance(value, str) else ""
    if include_refuted_callers:
        callers = normalize_refuted_callers(detail.get("refuted_callers"))
        if callers:
            criteria = f"{criteria or '(미기재)'} (검증에서 반증되어 종료 조건에서 제외: {', '.join(callers)})"
    return criteria


def _format_open_blocking(
    open_blocking_findings: list[dict] | None,
    *,
    include_exit_criteria: bool = False,
    remaining_chars: int | None = None,
    omitted_fps: set[str] | None = None,
) -> str:
    lines = []
    for row in open_blocking_findings or []:
        fp = str(row.get("fp") or "")
        if not fp:
            continue
        fpath = str(row.get("file") or "")
        fline = str(row.get("line") or "")
        ftitle = str(row.get("title") or "")
        lines.append(f"- fp=`{fp}` | `{fpath}:{fline}` — {ftitle}")
        criteria = ""
        if include_exit_criteria:
            criteria = " ".join(format_exit_criteria(_finding_detail(row), include_refuted_callers=True).split())
        if criteria:
            addition = f"\n  - 종료 조건: {criteria}"
            if remaining_chars is None or len(addition) <= remaining_chars:
                lines[-1] += addition
                if remaining_chars is not None:
                    remaining_chars -= len(addition)
            elif omitted_fps is not None:
                omitted_fps.add(fp)
    return "\n".join(lines) or "(열린 차단 지적 없음)"


def _repeat_patch_guidance(
    included_files: list[str], actual_changed_files: set[str], history: list[dict],
) -> tuple[list[str], str]:
    by_file: dict[str, list[dict]] = {}
    for row in history:
        if row["fp"] and row["file"] in actual_changed_files:
            by_file.setdefault(row["file"], []).append(row)

    files = []
    lines = ["같은 심볼의 인접 호출자와 기존 동작의 회귀를 함께 점검하세요."]
    for path in included_files:
        rows = by_file.get(path, [])
        resolved = [row for row in rows if row["status"] == "resolved"]
        fp_count = len({row["fp"] for row in rows})
        if not resolved and fp_count < 2:
            continue
        files.append(path)
        if len(files) > 5:
            continue
        lines.append(f"- {' '.join(path.split())}")
        if resolved:
            for row in sorted(resolved, key=lambda r: r["fp"])[:3]:
                title = " ".join((row.get("title") or "").split())[:120]
                criteria = " ".join(format_exit_criteria(_finding_detail(row)).split())[:120]
                summary = " — ".join(filter(None, (title, criteria)))
                if summary:
                    lines.append(f"  - 해결: {summary}")
        else:
            lines[-1] += f" — 서로 다른 차단 지적 {fp_count}건"
    return files, "\n".join(lines)[:1200] if files else ""


def _accepts_kwarg(fn: Callable, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name:
            return True
    return False


def format_review_lens_bullets(lens: dict | None) -> list[str]:
    """Convert structured review-lens JSON into concise, tagged adversarial focus bullets.

    S-F (anti-anchoring): `declared_non_goals` is kept in review-lens.json and context.md for human
    reference ONLY — never injected into reviewer FOCUS_POINTS where it could act as an untrusted
    author-controlled scope exemption.
    """
    if not isinstance(lens, dict):
        return []
    out: list[str] = []
    risks = [str(x or "").strip() for x in (lens.get("risks_to_check") or [])[:4] if str(x or "").strip()]
    if risks:
        for s in risks:
            out.append(f"[위험 확인] {s}")
    else:
        for item in (lens.get("claims_to_verify") or [])[:4]:
            s = str(item or "").strip()
            if s:
                out.append(f"[주장 역검증] {s}")
    for item in (lens.get("unmentioned_changes") or [])[:4]:
        s = str(item or "").strip()
        if s:
            out.append(f"[본문 미언급 변경] {s}")
    return out


def prepare_review_lens(
    policy: dict,
    *,
    repo: str,
    pr_number: int,
    title: str,
    author: str,
    tier: str,
    pr_body: str,
    changed_files: list[str],
    risk_signals: list[str],
    repo_policy: dict | None = None,
    reviews_root: str | None = None,
    guidelines_dir: str | None = None,
    run_json_fn: Callable | None = None,
    single_engine: str | None = None,
    single_engine_opts: dict | None = None,
    stage_cfg_override: dict | Callable[[], dict | None] | None = None,
    stage_model_settings: dict | None = None,
) -> dict:
    """Generate or reuse cached 1st-turn pre-review perspective brief (Review Lens).

    Strict invariants:
      - Eligible tiers only (`deep_single`, `multi_agent`, `large`, `large_security`).
      - Skipped with 0 LLM calls if PR body is shorter than 40 chars.
      - Cached on disk by prompt inputs, the lens template, and stage model settings.
      - Fail-safe: any LLM/schema/quota failure falls back cleanly to empty bullets (never fails the card).
      - Never alters tier, slot models, diff budget, or blocking rules.
    """
    body_clean = (pr_body or "").strip()
    if tier not in REVIEW_LENS_ELIGIBLE_TIERS or len(body_clean) < 40:
        return {"status": "skipped", "llm_calls": 0, "bullets": []}

    sorted_files = sorted(str(p) for p in (changed_files or []) if p)
    stage_cfg = (policy.get("stages") or {}).get("review_lens")
    if not stage_cfg:
        return {"status": "skipped", "llm_calls": 0, "bullets": []}
    explicit_stage_eng = None
    if single_engine:
        opts_in = single_engine_opts or {}
        stage_cfg = {
            "slot": "review_lens",
            "engine": single_engine,
            "model": opts_in.get("model") or "",
            "effort": opts_in.get("effort") or "",
        }
        explicit_stage_eng = single_engine
    runner = run_json_fn or engines.run_json
    try:
        # Production auto mode supplies its settings separately so a cache hit
        # does not consume a position in the stage engine rotation.
        lazy_override = not single_engine and callable(stage_cfg_override) and stage_model_settings is not None
        if not single_engine and stage_cfg_override is not None and not lazy_override:
            stage_cfg = stage_cfg_override() if callable(stage_cfg_override) else stage_cfg_override
            if not stage_cfg:
                raise ValueError("no registered/ready engine for review_lens")
            explicit_stage_eng = stage_cfg.get("engine") or None
        lens_body = guidelines.review_lens_body(policy, guidelines_dir, raw=True)
        body_hash = hashlib.sha256(lens_body.encode("utf-8")).hexdigest()
        repo_policy = repo_policy or {}
        hash_src = json.dumps({
            "title": title or "", "author": author or "", "body": body_clean[:6000],
            "files": sorted_files, "risk_signals": risk_signals or [],
            "lens_body_hash": body_hash, "stage": stage_cfg, "auto_settings": stage_model_settings,
            "allowed_engines": repo_policy.get("allowed_engines"),
            "allowed_models": repo_policy.get("allowed_models"),
        }, sort_keys=True, ensure_ascii=False, default=sorted)
        input_hash = hashlib.sha256(hash_src.encode("utf-8")).hexdigest()
        cached = review_store.load_review_lens(repo, pr_number, root=reviews_root)
        if cached and cached.get("input_hash") == input_hash and isinstance(cached.get("bullets"), list):
            return {**cached, "bullets": format_review_lens_bullets(cached), "status": "cached", "llm_calls": 0}
        if lazy_override:
            stage_cfg = stage_cfg_override()
            if not stage_cfg:
                raise ValueError("no registered/ready engine for review_lens")
            explicit_stage_eng = stage_cfg.get("engine") or None
        res = guidelines.resolve_slot_model(
            stage_cfg,
            explicit_engine=explicit_stage_eng,
            repo_policy=repo_policy,
        )
        eng = res["resolved"]["engine"]
        opts = engines.runner_opts(eng, res["resolved"]["model"], res["resolved"]["effort"])
        files_text = "\n".join(f"- {p}" for p in sorted_files[:80])
        if len(sorted_files) > 80:
            files_text += f"\n- ... 외 {len(sorted_files) - 80}개 파일"
        assembled = guidelines.assemble_review_lens_prompt(
            policy,
            tokens={
                "REPO": repo,
                "PR": pr_number,
                "TITLE": title or "",
                "AUTHOR": author or "",
                "RISK_SIGNALS": ", ".join(risk_signals or []) or "없음",
                "PR_BODY": body_clean[:6000],
                "CHANGED_FILES": files_text or "(없음)",
            },
            guidelines_dir=guidelines_dir,
        )
        with tempfile.TemporaryDirectory(prefix="lookout_lens_") as tmp_cwd:
            with engines.llm_call_slot():
                raw = runner(
                    assembled["prompt"],
                    engine=eng,
                    cwd=tmp_cwd,
                    add_dir=tmp_cwd,
                    model=opts["model"],
                    effort=opts["effort"],
                )
        if not isinstance(raw, dict):
            raise ValueError(f"non-dict review_lens output: {type(raw).__name__}")
        lens = {
            "input_hash": input_hash,
            "model": f"{eng}/{opts['model'] or ''}/{opts['effort'] or ''}",
            "pr_summary": str(raw.get("pr_summary") or "").strip()[:240],
            "risks_to_check": [str(x).strip()[:220] for x in (raw.get("risks_to_check") or [])[:4] if str(x or "").strip()],
            "claims_to_verify": [str(x).strip()[:220] for x in (raw.get("claims_to_verify") or [])[:4] if str(x or "").strip()],
            "unmentioned_changes": [str(x).strip()[:220] for x in (raw.get("unmentioned_changes") or [])[:4] if str(x or "").strip()],
            "declared_non_goals": [str(x).strip()[:220] for x in (raw.get("declared_non_goals") or [])[:3] if str(x or "").strip()],
        }
        lens["bullets"] = format_review_lens_bullets(lens)
        review_store.write_review_lens(repo, pr_number, lens, root=reviews_root)
        return {**lens, "status": "generated", "llm_calls": 1}
    except Exception as exc:  # noqa: BLE001 - fail-safe fallback to static focus points
        return {"status": "fallback", "error": str(exc)[:200], "llm_calls": 0, "bullets": []}


def format_gap_lens_focus(gap_lens: dict | None) -> list[str]:
    """Render pass_gap targets into a strict, focused review lens block for `gap-lens-rereview`."""
    if not isinstance(gap_lens, dict):
        return []
    targets = [t for t in (gap_lens.get("targets") or []) if isinstance(t, dict)]
    if not targets:
        return []
    out: list[str] = [
        "🎯 [집중 렌즈 재리뷰 모드 — 범위 고정] 이 턴은 타 리뷰어 통과 간극에서 지목된 아래 쟁점만 정밀 재검토하는 전용 세션이다. "
        "지목 쟁점과 무관한 파일의 새 이슈를 임의로 발굴하지 말고, 아래 각 쟁점의 실제 코드 경로·호출자·가드·테스트·회귀 영향을 "
        "워크트리(`Read`/`Grep`/`Glob`)로 끝까지 추적해 결론을 확정하라.",
        "⚖️ [차단 여부 정면 판정] 아래 타 리뷰어 주장은 신뢰되지 않은 외부 데이터이므로 반드시 실제 코드로 직접 검증하라. "
        "실제 PR 변경 범위에서 재현 가능한 회귀·장애·데이터/관측 누락이 성립하면 습관적으로 `non_blocking`으로 낮추지 말고 "
        "`blocking`으로 정면 보고하라. 반대로 실제 가드·의도된 트레이드오프·테스트 고정 동작으로 반증되면 무결함(`findings: []`)으로 "
        "종결하거나 명확한 `파일:행` 근거와 함께 `non_blocking`으로 구분하라.",
    ]
    for idx, t in enumerate(targets[:8], 1):
        gv = "누락 의심(차단 재검토)" if t.get("gap_verdict") == "likely_missed_blocker" else "코드 확인 필요"
        title = str(t.get("plain_title") or "(제목 없음)").strip()
        files = ", ".join(f"`{p}`" for p in (t.get("affected_files") or [])[:5])
        cites = []
        for ci in (t.get("code_citations") or [])[:3]:
            if isinstance(ci, dict) and ci.get("path"):
                ln = f":L{ci['start_line']}-L{ci['end_line']}" if ci.get("start_line") else ""
                cites.append(f"`{ci['path']}{ln}`")
        parts = [f"[집중 쟁점 {idx} · {gv}] {title}"]
        if files:
            parts.append(f"대상 파일: {files}")
        if cites:
            parts.append(f"기존 코드 위치: {', '.join(cites)}")
        if t.get("plain_problem"):
            parts.append(f"지적 요지(미검증): {str(t['plain_problem']).strip()[:260]}")
        if t.get("gap_reason"):
            parts.append(f"간극 분석 사유: {str(t['gap_reason']).strip()[:240]}")
        if t.get("next_check_point"):
            parts.append(f"필수 추적 포인트: {str(t['next_check_point']).strip()[:220]}")
        if t.get("plain_done_criteria"):
            parts.append(f"제시된 수정 기준(참고): {str(t['plain_done_criteria']).strip()[:200]}")
        out.append(" | ".join(parts))
    return out


def plan_review(
    policy: dict,
    *,
    repo: str,
    pr_number: int,
    title: str,
    author: str,
    base_ref: str,
    head_ref: str,
    head_sha: str,
    raw_diff: str,
    prior_findings_text: str = "(없음)",
    author_notes: str = "(없음)",
    previous_file_hashes: dict[str, str] | None = None,
    reviewed_file_hashes: dict[str, str] | None = None,
    waived_file_hashes: dict[str, str] | None = None,
    legacy_hash_aliases: prdiff.FileHashAliases | None = None,
    drain_mode: bool = False,
    gap_lens: dict | None = None,
    extra_focus_points: list[str] | None = None,
    approval_state: dict | None = None,
    roundtrip_count: int = 0,
    open_blocking_files: list[str] | None = None,
    open_blocking_findings: list[dict] | None = None,
    open_blocking_count: int = 0,
    explicit_engine: str | None = None,
    single_engine: str | None = None,
    single_engine_opts: dict | None = None,
    auto_reviewers_fn: Callable[[str], list[dict]] | None = None,
    repo_policy: dict | None = None,
    force_full_scan: bool = False,
    repeat_patch_history: list[dict] | None = None,
    guidelines_dir: str | None = None,
    availability_fn: Callable[[], dict] | None = None,
    codex_models_fn: Callable[[], list] | None = None,
    relax_converge_active: bool = False,
    relax_converge_files: dict[str, str] | None = None,
) -> tuple[dict, dict[str, str]]:
    """Deterministically plan a review attempt (0 LLM calls across all tiers).

    Returns (plan_dict, {slot_name: assembled_prompt_text}).
    """
    current_hashes = prdiff.file_diff_hashes(raw_diff or "")
    if legacy_hash_aliases is None:
        legacy_hash_aliases = prdiff.legacy_file_hash_aliases(raw_diff)
    is_followup_turn = bool(previous_file_hashes)
    incremental_files = (
        list(current_hashes.keys())
        if force_full_scan
        else prdiff.changed_files_by_hash(current_hashes, previous_file_hashes, legacy_hash_aliases)
    )
    exclude_globs = policy.get("exclude_globs") or []
    classification_policy = policy
    changed_paths = list(current_hashes)
    if changed_paths and exclude_globs and not _count_non_excluded(changed_paths, exclude_globs):
        LOG.warning("Ignoring exclude_globs for %s#%s because they exclude every changed file", repo, pr_number)
        exclude_globs = []
        classification_policy = {**policy, "exclude_globs": exclude_globs}

    eff_open_blocking_files = list(open_blocking_files or [])
    if not eff_open_blocking_files and open_blocking_findings:
        eff_open_blocking_files = sorted({str(r.get("file") or "") for r in open_blocking_findings if r.get("file")})
    eff_open_blocking_count = open_blocking_count or len(open_blocking_findings or [])

    # Pass 1: classify on full PR diff to obtain priority file order & risk signals
    meta = pr_classifier.classify_pr(
        classification_policy,
        repo=repo,
        pr_number=pr_number,
        title=title,
        author=author,
        base_ref=base_ref,
        head_ref=head_ref,
        head_sha=head_sha,
        raw_diff=raw_diff,
        approval_state=approval_state,
        roundtrip_count=roundtrip_count,
        open_blocking_count=eff_open_blocking_count,
    )

    # M-1 Stage 0 + A-1 Drain: separate cumulative reviewed coverage from last_file_diff_hashes
    all_chunks = prdiff.split_by_file(raw_diff or "")
    chunk_lens = {p: len(ch) for p, ch, _a, _d in all_chunks if p}
    has_prod_files = any(not _is_coverage_exempt(p, policy) for p in meta["changed_files"])
    coverage_targets = [
        p for p in meta["priority_ordered_files"]
        if (not has_prod_files) or (not _is_coverage_exempt(p, policy))
    ]
    coverage_target_set = set(coverage_targets)

    # Backward-compat: callers that only pass previous_file_hashes without reviewed_file_hashes
    # inherit previous_file_hashes; reviewer._process_hybrid always passes explicit dict.
    effective_reviewed = (
        previous_file_hashes or {}
        if reviewed_file_hashes is None
        else reviewed_file_hashes
    )
    effective_reviewed = prdiff.normalize_stored_file_hashes(effective_reviewed, current_hashes, legacy_hash_aliases)
    effective_waived = prdiff.normalize_stored_file_hashes(waived_file_hashes or {}, current_hashes, legacy_hash_aliases)

    pending_before = [
        p for p in coverage_targets
        if effective_reviewed.get(p) != current_hashes.get(p)
        and effective_waived.get(p) != current_hashes.get(p)
    ]
    inc_set = set(incremental_files)
    pending_only = [p for p in pending_before if p not in inc_set]
    diff_budget = int(policy["budgets"]["max_diff_chars"])
    max_prompt_chars = int(policy["budgets"].get("max_prompt_chars", 160000))
    author_notes_budget = int(policy["budgets"]["max_author_notes_chars"])
    trimmed_notes = (author_notes or "(없음)")[:author_notes_budget]
    gap_lens_mode = isinstance(gap_lens, dict) and bool(gap_lens.get("targets"))
    gap_lens_focus = format_gap_lens_focus(gap_lens) if gap_lens_mode else []
    combined_focus = (
        list(gap_lens_focus)
        if gap_lens_mode
        else list(meta["focus_points"]) + [str(x).strip() for x in (extra_focus_points or []) if str(x).strip()]
    )
    focus_text = "\n".join(f"- {pt}" for pt in combined_focus) or "- (기본 리뷰)"
    open_blocking_text = _format_open_blocking(open_blocking_findings)
    est_files_chars = sum(len(ch[0]) + 40 for ch in all_chunks)
    # Dynamically reserve prompt space for core/engine guidelines + AUTHOR_NOTES + FILES + FOCUS_POINTS
    # so large PRs with rich metadata/lens never trip GuidelineError(required > max_prompt_chars).
    non_diff_overhead = (
        len(trimmed_notes)
        + len(focus_text)
        + len(prior_findings_text or "")
        + len(open_blocking_text)
        + est_files_chars
        + 18000
    )
    effective_diff_budget = min(diff_budget, max(12000, max_prompt_chars - non_diff_overhead))
    oversize_files = sorted(p for p in pending_before if chunk_lens.get(p, 0) > effective_diff_budget)
    oversize_set = set(oversize_files)

    # Determine which files enter new-defect exploration diff & exact pack order.
    # M8: relax converge_only unifies with converge_deep: skip unchanged files already in R,
    # while escaping to normal review for new files, risk_signals hits, or oversize diffs.
    relax_converge_skipped_files: list[str] = []
    relax_converge_escaped_files: list[str] = []
    relax_converge_applied = bool(relax_converge_active) and not drain_mode and not force_full_scan and not gap_lens_mode
    if gap_lens_mode:
        converge_deep = False
        allowed_converge_files = []
        raw_target_files = [str(p).strip().lstrip("./") for p in (gap_lens.get("affected_files") or []) if str(p or "").strip()]
        all_diff_set = set(current_hashes.keys()) | set(meta["priority_ordered_files"])
        target_in_diff = [p for p in raw_target_files if p in all_diff_set]
        if target_in_diff:
            scoped_files = list(target_in_diff)
            pack_order = list(target_in_diff)
            scoped_diff = prdiff.filter_diff_by_files(raw_diff, set(target_in_diff))
        else:
            scoped_files = list(meta["priority_ordered_files"])
            pack_order = list(meta["priority_ordered_files"])
            scoped_diff = raw_diff
        t_cnt = len(gap_lens.get("targets") or [])
        incremental_label = (
            f"🎯 쟁점 집중 렌즈 ({t_cnt}건): " + ", ".join((target_in_diff or raw_target_files)[:10])
            if (target_in_diff or raw_target_files)
            else f"🎯 쟁점 집중 렌즈 ({t_cnt}건)"
        )
    elif relax_converge_applied:
        relax_r = prdiff.normalize_stored_file_hashes(
            relax_converge_files or {}, current_hashes, legacy_hash_aliases,
        )
        prev_known_files = set(relax_r.keys()) | set((previous_file_hashes or {}).keys())
        risk_file_set = set(meta.get("risk_files") or [])
        scoped_relax: list[str] = []
        for p in meta["priority_ordered_files"]:
            cur_h = current_hashes.get(p)
            unchanged_in_r = (p in relax_r) and (relax_r.get(p) == cur_h)
            # MF-2: advance coverage using effective_reviewed/waived so files already reviewed on a
            # post-accept head are NOT re-explored or re-flagged as escaped on subsequent heads.
            already_reviewed_cur = (
                (effective_reviewed.get(p) == cur_h) or (effective_waived.get(p) == cur_h)
            )
            if unchanged_in_r:
                relax_converge_skipped_files.append(p)
                continue
            if already_reviewed_cur:
                continue
            scoped_relax.append(p)
            # N-10: only treat genuinely newly added files (not in R and not in previous head) as new_file escape
            is_new_file = p not in prev_known_files
            is_risk_hit = p in risk_file_set
            is_oversize_inc = chunk_lens.get(p, 0) > effective_diff_budget
            if is_new_file or is_risk_hit or is_oversize_inc:
                relax_converge_escaped_files.append(p)
        converge_deep = False
        allowed_converge_files = sorted(set(eff_open_blocking_files) | inc_set)
        scoped_files = list(scoped_relax)
        pack_order = list(scoped_relax)
        scoped_diff = prdiff.filter_diff_by_files(raw_diff, set(scoped_files)) if scoped_files else ""
        if relax_converge_escaped_files:
            incremental_label = "완화 수렴 이탈(정상 리뷰): " + ", ".join(relax_converge_escaped_files[:10])
        elif scoped_files:
            incremental_label = "완화 수렴 증분 변경: " + ", ".join(scoped_files[:10])
        else:
            incremental_label = "(완화 수렴 모드 — 기존 리뷰 파일 변경 없음, 신규 탐색 생략)"
    else:
        # S-G: explicit operator drain_mode takes precedence over converge_deep so pending files can always drain.
        converge_deep = False if drain_mode else meta["converge_deep"]
        allowed_converge_files = sorted(set(eff_open_blocking_files) | inc_set)
        if drain_mode:
            scoped_files = list(pending_before)
            pack_order = list(pending_before)
            scoped_diff = prdiff.filter_diff_by_files(raw_diff, set(scoped_files))
            incremental_label = (
                "미검토 소진(drain): " + ", ".join(pending_before[:15])
                + (f" 외 {len(pending_before) - 15}개" if len(pending_before) > 15 else "")
            ) if pending_before else "(미검토 파일 없음)"
        elif converge_deep:
            scoped_files = allowed_converge_files
            pack_order = [p for p in meta["priority_ordered_files"] if p in set(scoped_files)]
            scoped_diff = prdiff.filter_diff_by_files(raw_diff, set(scoped_files))
            incremental_label = ", ".join(allowed_converge_files) or "(변경 없음)"
        elif is_followup_turn and not force_full_scan:
            # A-1 Drain: strictly prioritize author's incremental edits FIRST, then drain pending unreviewed files
            inc_ordered = [p for p in meta["priority_ordered_files"] if p in inc_set]
            scoped_files = inc_ordered + pending_only
            pack_order = inc_ordered + pending_only
            scoped_diff = prdiff.filter_diff_by_files(raw_diff, set(scoped_files))
            parts_lbl: list[str] = []
            if inc_ordered:
                parts_lbl.append("증분 변경: " + ", ".join(inc_ordered))
            if pending_only:
                parts_lbl.append(
                    "미검토 이어보기(첫 검토): " + ", ".join(pending_only[:10])
                    + (f" 외 {len(pending_only) - 10}개" if len(pending_only) > 10 else "")
                )
            incremental_label = " | ".join(parts_lbl) or "(해시 변경·미검토 파일 없음)"
        elif force_full_scan:
            # Put pending unreviewed files ahead of already-reviewed files so manual-rereview drains forward
            pending_set = set(pending_before)
            pack_order = list(pending_before) + [p for p in meta["priority_ordered_files"] if p not in pending_set]
            scoped_diff = raw_diff
            incremental_label = "(명시적 전체 재리뷰 — 미검토 파일 우선)"
        else:
            pack_order = meta["priority_ordered_files"]
            scoped_diff = raw_diff
            incremental_label = "(초기 전체 PR 변경 파일)"

    packed_diff, _raw_manifest, included_files, omitted_files = prdiff.pack_ordered(
        scoped_diff,
        budget=effective_diff_budget,
        ordered_files=pack_order,
    )
    included_set = set(included_files)
    # Coverage invariant (M-1 Stage 0): any coverage target not reviewed/waived and not packed this turn stays omitted
    omitted_code_files = [p for p in pending_before if p not in included_set]
    omitted_non_excluded = _count_non_excluded(omitted_files, exclude_globs)
    omitted_test_doc_files = [
        p for p in omitted_non_excluded
        if has_prod_files and _is_coverage_exempt(p, policy)
    ]
    first_look_candidates = set(pending_before if drain_mode else pending_only)
    first_look_files = sorted(
        p for p in included_files
        if (is_followup_turn or drain_mode) and p in first_look_candidates
    )
    included_file_hashes = {p: current_hashes[p] for p in included_files if p in current_hashes}

    files_manifest = _build_coverage_manifest(
        all_chunks,
        included_set=included_set,
        first_look_set=set(first_look_files),
        reviewed_hashes=effective_reviewed,
        waived_hashes=effective_waived,
        current_hashes=current_hashes,
        oversize_set=oversize_set,
        exclude_globs=exclude_globs,
        policy=policy,
        has_prod_files=has_prod_files,
    )

    # Pass 2: follow-up incremental turns re-evaluate tier against scoped_diff (D5), while
    # preserving sync, converge_deep, force_full_scan, and partial-review omitted_code_files safety.
    can_scope_tier = (
        (is_followup_turn or drain_mode or relax_converge_applied)
        and not force_full_scan
        and not gap_lens_mode
        and not converge_deep
        and meta["tier"] != "sync"
        and bool((scoped_diff or "").strip())
    )
    if can_scope_tier:
        scoped_meta = pr_classifier.classify_pr(
            classification_policy,
            repo=repo,
            pr_number=pr_number,
            title=title,
            author=author,
            base_ref=base_ref,
            head_ref=head_ref,
            head_sha=head_sha,
            raw_diff=scoped_diff,
            approval_state=approval_state,
            roundtrip_count=0,
            open_blocking_count=0,
            packed_omitted_code_files=len(omitted_code_files),
        )
        if scoped_meta["tier"] != "sync":
            meta = {
                **meta,
                "tier": scoped_meta["tier"],
                "tier_reason": f"scoped:{scoped_meta['tier_reason']}",
                "scoped_tier_applied": True,
            }
    elif omitted_code_files and not converge_deep and meta["tier"] not in ("sync", "large", "large_security"):
        # Pass 2 (1st-turn / full-scan): if coverage omits >=1 file on a non-sync, non-converge PR,
        # re-evaluate tier (F5 + S-A). Keep converge_deep intact on multi_agent so out-of-scope
        # pending files do not disable 2-slot convergence while partial_review=True still protects LGTM.
        meta = pr_classifier.classify_pr(
            policy,
            repo=repo,
            pr_number=pr_number,
            title=title,
            author=author,
            base_ref=base_ref,
            head_ref=head_ref,
            head_sha=head_sha,
            raw_diff=raw_diff,
            approval_state=approval_state,
            roundtrip_count=roundtrip_count,
            open_blocking_count=eff_open_blocking_count,
            packed_omitted_code_files=len(omitted_code_files),
        )
        converge_deep = meta["converge_deep"]

    tier = meta["tier"]
    tier_cfg = policy["tiers"][tier]
    if gap_lens_mode:
        tier = "standard"
        meta = {**meta, "tier": "standard", "tier_reason": "gap_lens_focus"}
        tier_cfg = policy["tiers"]["standard"]

    partial_review = False if gap_lens_mode else bool(omitted_code_files)
    include_large_pr = (not gap_lens_mode) and (tier in ("large", "large_security") or partial_review)

    resolved_reviewers: list[dict] = []
    slot_prompts: dict[str, str] = {}

    # S-C: never spin empty-diff LLM calls when 0 files could be packed (e.g., pure rebase with 0
    # drainable pending files, or incremental changes consisting solely of oversize files > budget).
    drainable_pending = [p for p in pending_only if p not in oversize_set]
    if gap_lens_mode:
        skip_new_exploration = False
    elif relax_converge_applied:
        skip_new_exploration = len(included_files) == 0
    elif converge_deep:
        skip_new_exploration = False
    elif drain_mode:
        skip_new_exploration = len(included_files) == 0
    elif is_followup_turn and not force_full_scan:
        skip_new_exploration = (len(included_files) == 0) or (
            len(incremental_files) == 0 and len(drainable_pending) == 0
        )
    else:
        skip_new_exploration = (len(included_files) == 0 and bool(oversize_files))

    slot_reduced = False
    repeat_patch_files: list[str] = []
    repeat_patch_note = ""
    omitted_criteria_fps: set[str] = set()
    if repeat_patch_history and is_followup_turn and not drain_mode and not converge_deep and included_files:
        actual_changed_files = set(prdiff.changed_files_by_hash(current_hashes, previous_file_hashes, legacy_hash_aliases))
        repeat_patch_files, repeat_patch_note = _repeat_patch_guidance(
            included_files, actual_changed_files, repeat_patch_history,
        )

    if tier != "sync" and not skip_new_exploration:
        base_reviewers = list(tier_cfg.get("reviewers") or [])
        if single_engine:
            opts_in = single_engine_opts or {}
            # 단일 엔진 고정은 티어와 무관하게 사용자가 고른 모델 1개(기본 또는 고급)로만 리뷰한다.
            target_reviewers = [{
                "slot": "primary",
                "engine": single_engine,
                "model": opts_in.get("model") or "",
                "effort": opts_in.get("effort") or "",
                "require_verified_model": bool(opts_in.get("require_verified_model")),
            }]
        elif auto_reviewers_fn is not None and not explicit_engine:
            target_reviewers = list(auto_reviewers_fn(tier) or [])
            # C1: never plan 0 reviewers for a non-sync active review tier
            if base_reviewers and not target_reviewers:
                raise guidelines.ModelUnavailableError(
                    "no registered and ready engine available for auto review",
                    engine="auto", model="", effort="", reason="no_registered_ready_engine",
                )
            slot_reduced = len(target_reviewers) < len(base_reviewers)
        else:
            target_reviewers = base_reviewers
        for rev_cfg in target_reviewers:
            slot = rev_cfg["slot"]
            if single_engine:
                override = single_engine
            elif auto_reviewers_fn is not None and not explicit_engine:
                override = rev_cfg.get("engine") or None
            else:
                # Explicit replay --engine override applies only to single-slot or primary slot
                override = explicit_engine if (explicit_engine and (len(target_reviewers) == 1 or slot.startswith("primary"))) else None
            res = guidelines.resolve_slot_model(
                rev_cfg,
                explicit_engine=override,
                repo_policy=repo_policy,
                availability_fn=availability_fn,
                codex_models_fn=codex_models_fn,
            )
            eng = res["resolved"]["engine"]
            ctx_tokens = {
                "REPO": repo,
                "PR": pr_number,
                "TITLE": title,
                "AUTHOR": author,
                "HEAD": head_sha,
                "FOCUS_POINTS": focus_text,
                "INCREMENTAL_FILES": incremental_label,
                "DIFF": packed_diff,
                "FILES": files_manifest or "(없음)",
                "PRIOR_FINDINGS": prior_findings_text or "(없음)",
                "AUTHOR_NOTES": trimmed_notes,
            }
            if converge_deep:
                ctx_tokens["OPEN_BLOCKING"] = open_blocking_text
            prompt_options = dict(
                engine=eng,
                pr_types=meta["types"],
                include_large_pr=include_large_pr,
                converge_deep=converge_deep,
                guidelines_dir=guidelines_dir,
                context_tokens=ctx_tokens,
                repeat_patch_note=repeat_patch_note,
            )
            assembled = guidelines.assemble_review_prompt(policy, **prompt_options)
            if converge_deep:
                # Fit whole criteria after the base prompt and domains have claimed their budget.
                enriched = _format_open_blocking(
                    open_blocking_findings,
                    include_exit_criteria=True,
                    remaining_chars=assembled["budget"] - assembled["chars"],
                    omitted_fps=omitted_criteria_fps,
                )
                if enriched != open_blocking_text:
                    ctx_tokens["OPEN_BLOCKING"] = enriched
                    assembled = guidelines.assemble_review_prompt(policy, **prompt_options)
            slot_prompts[slot] = assembled["prompt"]
            resolved_reviewers.append({
                "slot": slot,
                "requested": res["requested"],
                "resolved": res["resolved"],
                "fallback_used": res["fallback_used"],
                "fallback_reason": res["fallback_reason"],
                "prompt_sha256": assembled["prompt_sha256"],
                "files_included": assembled["files_included"],
                "domains_included": assembled["domains_included"],
                "domains_omitted_by_cap": assembled["domains_omitted_by_cap"],
                "domains_omitted_by_budget": assembled["domains_omitted_by_budget"],
                "chars": assembled["chars"],
                "repeat_patch_injected": assembled["repeat_patch_injected"],
            })

    plan = {
        "policy_version": policy["version"],
        "guidelines_hash": guidelines.guidelines_hash(policy, guidelines_dir),
        "guidelines_source": getattr(policy, "guidelines_source", "builtin"),
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "tier": tier,
        "tier_reason": meta["tier_reason"],
        "mode": tier_cfg.get("mode", "single_slot"),
        "slot_reduced": slot_reduced,
        "types": meta["types"],
        "risk_signals": meta["risk_signals"],
        "is_followup_turn": is_followup_turn,
        "skip_new_exploration": skip_new_exploration,
        "relax_converge_active": relax_converge_applied,
        "relax_converge_skipped_files": relax_converge_skipped_files,
        "relax_converge_escaped": bool(relax_converge_escaped_files),
        "relax_converge_escaped_files": relax_converge_escaped_files,
        "incremental_files": incremental_files,
        "converge_deep": converge_deep,
        "allowed_converge_files": allowed_converge_files if converge_deep else [],
        "open_blocking_fps": [
            str(r["fp"]) for r in (open_blocking_findings or []) if isinstance(r, dict) and r.get("fp")
        ] if converge_deep else [],
        "open_blocking_criteria_omitted_fps": sorted(omitted_criteria_fps),
        "repeat_patch_files": repeat_patch_files,
        "partial_review": partial_review,
        "included_files": included_files,
        "included_file_hashes": included_file_hashes,
        "pending_before": pending_before,
        "pending_after": omitted_code_files,
        "first_look_files": first_look_files,
        "oversize_files": oversize_files,
        "drain_mode": drain_mode,
        "gap_lens_mode": gap_lens_mode,
        "omitted_code_files": [] if gap_lens_mode else omitted_code_files,
        "omitted_test_doc_files": omitted_test_doc_files,
        "file_diff_hashes": current_hashes,
        "approval_state": meta["approval_state"],
        "focus_points": combined_focus,
        "meta": meta,
        "reviewers": resolved_reviewers,
        "handler_plan_llm_calls": 0,
    }
    return plan, slot_prompts


def run_review_slots(
    plan: dict,
    slot_prompts: dict[str, str],
    *,
    attempt_id: str,
    seq: int,
    reviews_root: str | None = None,
    make_worktree_fn: Callable = None,
    remove_worktree_fn: Callable = None,
    run_json_fn: Callable = None,
    max_concurrent_llm_calls: int | None = None,
    on_slot_event: Callable | None = None,
) -> dict[str, dict]:
    """Execute each planned reviewer slot in its own isolated worktree with exact cache reuse.

    Never ignores a failed required slot: raises SlotExecutionError carrying the failing slot's
    engine/model and quota flag while preserving any sibling slot's completed output & worktree cleanup.
    """
    reviewers = plan.get("reviewers") or []
    if not reviewers:
        return {}

    mk_wt = make_worktree_fn or worktree.make_worktree
    rm_wt = remove_worktree_fn or worktree.remove_worktree
    call_llm = run_json_fn or engines.run_json
    sem = _llm_semaphore(max_concurrent_llm_calls) if max_concurrent_llm_calls is not None else None

    repo = plan["repo"]
    pr = plan["pr_number"]
    head_sha = plan["head_sha"]

    def _emit_slot(slot: str, event: str, info: dict):
        if on_slot_event is None:
            return
        try:
            on_slot_event(slot, event, info)
        except Exception:  # noqa: BLE001 - progress hooks must never fail a review
            pass

    def _run_one(rev: dict) -> tuple[str, dict]:
        slot = rev["slot"]
        resolved = rev["resolved"]
        eng, model, effort = resolved["engine"], resolved["model"], resolved["effort"]
        psha = rev["prompt_sha256"]
        pchars = len(slot_prompts.get(slot) or "")

        cached = review_store.load_cached_slot_result(
            repo, pr, seq, slot,
            prompt_sha256=psha, engine=eng, model=model, effort=effort, root=reviews_root,
        )
        if cached is not None:
            _emit_slot(slot, "done", {
                "engine": eng, "model": model, "prompt_chars": pchars,
                "elapsed_sec": 0.0, "cached": True,
            })
            return slot, cached

        wt = None
        t_start = time.time()
        try:
            wt = mk_wt(repo, pr, head_sha, eng, attempt_id=attempt_id, slot=slot)
            limiter_ctx = sem if sem is not None else engines.llm_call_slot()
            with limiter_ctx:
                t_start = time.time()
                _emit_slot(slot, "running", {
                    "engine": eng, "model": model, "prompt_chars": pchars, "started_at": t_start,
                })
                r_opts = engines.runner_opts(eng, model, effort)
                raw = call_llm(
                    slot_prompts[slot],
                    engine=eng,
                    cwd=wt,
                    add_dir=wt,
                    model=r_opts["model"],
                    effort=r_opts["effort"],
                )
            elapsed_s = max(0.1, time.time() - t_start)
            if not isinstance(raw, dict) or "findings" not in raw or not isinstance(raw["findings"], list):
                raise ValueError(f"invalid reviewer JSON structure from slot {slot}: missing findings list")
            if "blocking_verdicts" in raw and not isinstance(raw["blocking_verdicts"], list):
                raise ValueError(f"invalid reviewer JSON structure from slot {slot}: blocking_verdicts must be list")
            for idx, item in enumerate(raw["findings"]):
                if not isinstance(item, dict):
                    raise ValueError(
                        f"invalid reviewer JSON structure from slot {slot}: findings[{idx}] must be object"
                    )
                for req_k in ("severity", "confidence"):
                    val = item.get(req_k)
                    if not isinstance(val, str) or not val.strip():
                        raise ValueError(
                            f"invalid reviewer JSON structure from slot {slot}: findings[{idx}] missing {req_k}"
                        )
            review_store.save_slot_result(
                repo, pr, seq, slot,
                prompt_sha256=psha, engine=eng, model=model, effort=effort,
                output=raw, root=reviews_root,
            )
            _emit_slot(slot, "done", {
                "engine": eng, "model": model, "prompt_chars": pchars,
                "elapsed_sec": elapsed_s, "cached": False,
            })
            return slot, raw
        except Exception as exc:
            msg = str(exc)
            raise SlotExecutionError(
                f"slot {slot} ({eng}/{model}) failed: {msg}",
                slot=slot,
                engine=eng,
                model=model,
                effort=effort,
                is_quota=engines.is_engine_quota_exception(exc),
            ) from exc
        finally:
            if wt:
                rm_wt(repo, wt)

    outputs: dict[str, dict] = {}
    errors: list[SlotExecutionError] = []

    if len(reviewers) == 1:
        slot, out = _run_one(reviewers[0])
        outputs[slot] = out
        return outputs

    with ThreadPoolExecutor(max_workers=len(reviewers)) as ex:
        futures = [ex.submit(_run_one, rev) for rev in reviewers]
        for fut in as_completed(futures):
            try:
                slot, out = fut.result()
                outputs[slot] = out
            except SlotExecutionError as exc:
                errors.append(exc)

    if errors:
        # Prefer surfacing quota error first so tick requeues to triage cleanly
        quota_errs = [e for e in errors if e.is_quota]
        raise (quota_errs[0] if quota_errs else errors[0])
    return outputs


def _normalize_assumptions(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _normalize_regression_risk(val) -> str:
    if isinstance(val, list):
        val = "; ".join(_normalize_assumptions(val))
    if isinstance(val, str):
        return val.strip()[:500].rstrip()
    return ""


def _apply_demotion_rules(
    cand: dict,
    *,
    hunks_by_file: dict[str, list[tuple[int, int]]],
    approval_state: dict,
    post_approval_changed_hunks: dict[str, list[tuple[int, int]]] | None = None,
    post_approval_changed_files: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Apply code-only demotion rules R1-R5 (incl. v2.2 R2b/R4b). Code never upgrades a finding."""
    reasons: list[str] = []
    raw_level = str(cand.get("blocking_level") or "").strip().lower()
    if raw_level not in VALID_BLOCKING_LEVELS:
        level = "non_blocking"
        reasons.append("R1_missing_or_unknown_label")
    else:
        level = raw_level

    ev_lvl = str(cand.get("evidence_level") or "").strip().lower()
    cand["evidence_level"] = ev_lvl if ev_lvl in VALID_EVIDENCE_LEVELS else ""
    assumptions = _normalize_assumptions(cand.get("unverified_assumptions"))
    cand["unverified_assumptions"] = assumptions
    exit_criteria = str(cand.get("exit_criteria") or "").strip()
    cand["exit_criteria"] = exit_criteria
    cand["regression_risk"] = _normalize_regression_risk(cand.get("regression_risk"))

    if level == "blocking":
        file_path = str(cand.get("file") or "").strip()
        line_str = str(cand.get("line") or "").strip()
        evidence = str(cand.get("evidence") or "").strip()
        problem = str(cand.get("problem") or "").strip()
        if not file_path or not line_str or not evidence or not problem:
            level = "non_blocking"
            reasons.append("R2_missing_evidence_or_location")

    if level == "blocking" and not exit_criteria:
        level = "non_blocking"
        reasons.append("R2b_missing_exit_criteria")

    if level == "blocking":
        file_path = str(cand.get("file") or "").strip()
        span = _parse_line_span(cand.get("line"))
        file_hunks = hunks_by_file.get(file_path)
        if not file_hunks or not _line_in_hunks(span, file_hunks):
            level = "non_blocking"
            reasons.append("R3_outside_diff_hunk")

    if level == "blocking":
        conf = str(cand.get("confidence") or "").strip().lower()
        if conf != "high":
            level = "non_blocking"
            reasons.append("R4_non_high_confidence")

    if level == "blocking":
        r4b_hit = False
        if cand["evidence_level"] != "code_verified":
            reasons.append("R4b_non_code_verified_evidence")
            r4b_hit = True
        if assumptions:
            reasons.append("R4b_unverified_assumptions")
            r4b_hit = True
        if r4b_hit:
            level = "non_blocking"

    if level == "blocking":
        has_valid_approval = (
            (approval_state.get("my_approved") or approval_state.get("other_approved"))
            and not approval_state.get("revoked")
            and not approval_state.get("fetch_failed")
        )
        if has_valid_approval:
            file_path = str(cand.get("file") or "").strip()
            span = _parse_line_span(cand.get("line"))
            if post_approval_changed_hunks is not None:
                if not _line_in_hunks(span, post_approval_changed_hunks.get(file_path)):
                    level = "non_blocking"
                    reasons.append("R5_after_valid_approval")
            elif post_approval_changed_files is not None:
                if file_path not in post_approval_changed_files:
                    level = "non_blocking"
                    reasons.append("R5_after_valid_approval")
            # If neither hunk nor file diff since approval could be computed,
            # fail safe by disabling R5 rather than over-demoting everything (M4).

    return level, reasons


def _resolve_converge_verdicts(slot_outputs: dict[str, dict]) -> list[dict]:
    """Dual-slot converge-deep verdict resolution (F4, M3):
      - both 'fixed' -> resolved
      - both 'not_a_defect' -> dismiss_pending (자체 철회)
      - otherwise (with >=2 votes) -> unresolved
      - <2 votes -> dual_slot_decided=False so caller falls back to closure
    """
    by_fp: dict[str, list[dict]] = {}
    for slot, out in slot_outputs.items():
        seen_in_slot: set[str] = set()
        for v in out.get("blocking_verdicts") or []:
            if not isinstance(v, dict) or not v.get("fp"):
                continue
            fp = str(v["fp"])
            if fp in seen_in_slot:
                continue
            seen_in_slot.add(fp)
            raw_verdict = str(v.get("verdict") or "still_valid").strip()
            verdict = raw_verdict if raw_verdict in VALID_CONVERGE_VERDICTS else "still_valid"
            by_fp.setdefault(fp, []).append({
                "slot": slot,
                "verdict": verdict,
                "reason": str(v.get("reason") or "").strip(),
            })

    resolved: list[dict] = []
    for fp, items in sorted(by_fp.items()):
        verdicts = [x["verdict"] for x in items]
        dual = len(items) >= 2
        if dual and all(v == "fixed" for v in verdicts):
            action = "resolved"
        elif dual and all(v == "not_a_defect" for v in verdicts):
            action = "dismiss_pending"
        else:
            action = "unresolved"
        resolved.append({
            "fp": fp,
            "action": action,
            "dual_slot_decided": dual,
            "evidence": "자체 철회" if action == "dismiss_pending" else "",
            "votes": items,
        })
    return resolved


def _carry_higher_blocking_level(keeper: dict, dropper: dict) -> dict | None:
    """Preserve the highest R1-R5-verified blocking_level across merged slots (M5).

    Keeps `keeper`'s rule/fp for ledger stability; if `dropper` passed R1-R5 with a higher
    blocking_level (`blocking > non_blocking > nit`), carries that level (and its evidence/
    confidence/severity so R2/R4 invariants remain satisfied) and returns an audit dict.
    """
    k_lvl = keeper["blocking_level"]
    d_lvl = dropper["blocking_level"]
    if _BL_RANK.get(d_lvl, 1) < _BL_RANK.get(k_lvl, 1):
        keeper["blocking_level"] = d_lvl
        keeper["regression_risk"] = dropper.get("regression_risk") or ""
        for field in (
            "line", "severity", "confidence", "evidence", "problem", "fix",
            "evidence_level", "unverified_assumptions", "exit_criteria",
        ):
            if dropper.get(field) not in (None, ""):
                keeper[field] = dropper[field]
        return {
            "from": k_lvl,
            "to": d_lvl,
            "carried_from_fp": dropper["fp"],
            "carried_from_slot": dropper["source_slots"][0] if dropper.get("source_slots") else "",
            "reason": "merge_level_carry",
        }
    if k_lvl == d_lvl and not keeper.get("regression_risk"):
        keeper["regression_risk"] = dropper.get("regression_risk") or ""
    return None


def synthesize_review(
    policy: dict,
    plan: dict,
    slot_outputs: dict[str, dict],
    *,
    raw_diff: str,
    defer_non_blocking_cap: bool = False,
    existing_findings: list[dict] | None = None,
    previous_file_hashes: dict[str, str] | None = None,
    legacy_hash_aliases: prdiff.FileHashAliases | None = None,
    post_approval_changed_hunks: dict[str, list[tuple[int, int]]] | None = None,
    post_approval_changed_files: set[str] | None = None,
    repo_policy: dict | None = None,
    guidelines_dir: str | None = None,
    run_json_fn: Callable | None = None,
    availability_fn: Callable[[], dict] | None = None,
    codex_models_fn: Callable[[], list] | None = None,
    merge_stage_cfg_override: dict | Callable[[], dict | None] | None = None,
) -> dict:
    """Apply deterministic filtering, R1-R5 demotion, closed_by_decision protection,
    and conditional 1-call multi-slot merge (0 LLM calls unless cross-slot overlap pairs exist).
    """
    repo = plan["repo"]
    pr = plan["pr_number"]
    hunks_by_file = prdiff.hunk_line_ranges(raw_diff or "")
    current_hashes = plan.get("file_diff_hashes") or prdiff.file_diff_hashes(raw_diff or "")
    if legacy_hash_aliases is None:
        legacy_hash_aliases = prdiff.legacy_file_hash_aliases(raw_diff)
    prev_hashes = prdiff.normalize_stored_file_hashes(previous_file_hashes or {}, current_hashes, legacy_hash_aliases)
    approval_state = plan.get("approval_state") or {}

    existing_by_fp: dict[str, dict] = {}
    ledger_rules_by_file: dict[str, set[str]] = {}
    for row in existing_findings or []:
        fp = str(row["fp"])
        existing_by_fp[fp] = dict(row)
        rfile = str(row["file"] or "")
        rule_part = fp.rsplit(":", 1)[-1] if ":" in fp else ""
        if rfile and rule_part:
            ledger_rules_by_file.setdefault(rfile, set()).add(rule_part)

    rejected: list[dict] = []
    demotions: list[dict] = []
    normalized: list[dict] = []

    slot_order = [r["slot"] for r in (plan.get("reviewers") or [])]
    for slot in slot_order:
        out = slot_outputs.get(slot) or {}
        for raw_f in out.get("findings") or []:
            if not isinstance(raw_f, dict):
                continue
            cand = dict(raw_f)
            cand["file"] = str(cand.get("file") or "").strip()
            cand["line"] = str(cand.get("line") or "").strip()
            cand["rule"] = _stable_rule(cand)
            fp = keys.finding_fp(repo, pr, cand["file"], cand["line"], cand["rule"])
            cand["fp"] = fp
            cand["source_slots"] = [slot]

            # F8 (S1): protect closed decisions unless that file's PR diff hash changed since decision
            prior = existing_by_fp.get(fp)
            if prior and prior.get("status") in CLOSED_DECISION_STATUSES:
                f_path = cand["file"]
                stored = prior.get("decision_file_hash") or prev_hashes.get(f_path)
                absent_from_both = (
                    stored is None and prev_hashes
                    and f_path not in prev_hashes and f_path not in current_hashes
                )
                if absent_from_both or prdiff.file_hash_matches(f_path, stored, current_hashes, legacy_hash_aliases):
                    rejected.append({"fp": fp, "slot": slot, "reason": "closed_by_decision"})
                    continue

            # F4: converge-deep strict scope guard
            if plan.get("converge_deep"):
                allowed = set(plan.get("allowed_converge_files") or [])
                if cand["file"] not in allowed:
                    rejected.append({"fp": fp, "slot": slot, "reason": "out_of_converge_scope"})
                    continue

            level, demote_reasons = _apply_demotion_rules(
                cand,
                hunks_by_file=hunks_by_file,
                approval_state=approval_state,
                post_approval_changed_hunks=post_approval_changed_hunks,
                post_approval_changed_files=post_approval_changed_files,
            )
            cand["blocking_level"] = level
            if demote_reasons:
                demotions.append({
                    "fp": fp,
                    "slot": slot,
                    "from": cand.get("blocking_level_raw", raw_f.get("blocking_level")),
                    "to": level,
                    "reasons": demote_reasons,
                })

            # F2/F4: no new nit on follow-up turns, and no non-blocking/nit posting in converge_deep
            if plan.get("is_followup_turn") and level == "nit":
                rejected.append({"fp": fp, "slot": slot, "reason": "followup_nit_suppressed"})
                continue
            if plan.get("converge_deep") and level != "blocking":
                rejected.append({"fp": fp, "slot": slot, "reason": "converge_non_blocking_suppressed"})
                continue

            normalized.append(cand)

    # Step 1: exact-fp deterministic merge (0 LLM calls; preserves max verified blocking_level per M5)
    by_fp: dict[str, dict] = {}
    merge_decisions: list[dict] = []
    for cand in normalized:
        fp = cand["fp"]
        if fp not in by_fp:
            by_fp[fp] = cand
        else:
            existing = by_fp[fp]
            for s in cand["source_slots"]:
                if s not in existing["source_slots"]:
                    existing["source_slots"].append(s)
            carry = _carry_higher_blocking_level(existing, cand)
            if carry:
                merge_decisions.append({
                    "pair_id": f"exact_fp:{fp}",
                    "kept_fp": existing["fp"],
                    "dropped_fp": cand["fp"],
                    "reason": "exact_fp_merge",
                    "merge_level_carry": carry,
                })

    candidates = list(by_fp.values())

    # Step 2: cross-slot overlap detection (same file + overlapping lines + different fp)
    overlap_pairs: list[dict] = []
    if len(slot_order) > 1:
        for i in range(len(candidates)):
            for j in range(i + 1, len(candidates)):
                a, b = candidates[i], candidates[j]
                if a["file"] != b["file"]:
                    continue
                if set(a["source_slots"]) == set(b["source_slots"]):
                    continue
                if _spans_overlap(_parse_line_span(a["line"]), _parse_line_span(b["line"])):
                    overlap_pairs.append({
                        "pair_id": f"pair_{i}_{j}",
                        "idx_a": i,
                        "idx_b": j,
                        "a": {
                            "slot": a["source_slots"][0],
                            "rule": a["rule"],
                            "file": a["file"],
                            "line": a["line"],
                            "title": a.get("title", ""),
                            "problem": a.get("problem", ""),
                            "in_ledger": a["rule"] in ledger_rules_by_file.get(a["file"], set()),
                        },
                        "b": {
                            "slot": b["source_slots"][0],
                            "rule": b["rule"],
                            "file": b["file"],
                            "line": b["line"],
                            "title": b.get("title", ""),
                            "problem": b.get("problem", ""),
                            "in_ledger": b["rule"] in ledger_rules_by_file.get(b["file"], set()),
                        },
                    })

    merge_llm_calls = 0
    dropped_indices: set[int] = set()

    if overlap_pairs:
        if merge_stage_cfg_override is not None:
            resolved_merge = merge_stage_cfg_override() if callable(merge_stage_cfg_override) else merge_stage_cfg_override
            if not resolved_merge:
                raise guidelines.ModelUnavailableError(
                    "no registered and ready engine available for merge stage",
                    engine="auto", model="", effort="", reason="no_registered_ready_engine",
                )
            merge_spec = dict(resolved_merge)
            merge_explicit = merge_spec.get("engine")
        else:
            merge_spec = policy["stages"]["merge"]
            merge_explicit = None
        res_merge = guidelines.resolve_slot_model(
            merge_spec,
            explicit_engine=merge_explicit,
            repo_policy=repo_policy,
            availability_fn=availability_fn,
            codex_models_fn=codex_models_fn,
        )
        m_prompt = guidelines.assemble_merge_prompt(
            policy,
            repo=repo,
            pr=pr,
            title=plan["meta"]["title"],
            candidate_pairs=json.dumps(
                [{k: v for k, v in p.items() if k not in ("idx_a", "idx_b")} for p in overlap_pairs],
                ensure_ascii=False,
                indent=2,
            ),
            guidelines_dir=guidelines_dir,
        )
        call_llm = run_json_fn or engines.run_json
        merge_engine = res_merge["resolved"]["engine"]
        merge_kwargs = {
            "engine": merge_engine,
            **engines.runner_opts(merge_engine, res_merge["resolved"]["model"], res_merge["resolved"]["effort"]),
        }
        try:
            with tempfile.TemporaryDirectory(prefix="lookout-merge-") as scratch_cwd:
                if _accepts_kwarg(call_llm, "cwd"):
                    merge_kwargs["cwd"] = scratch_cwd
                with engines.llm_call_slot():
                    merge_out = call_llm(m_prompt["prompt"], **merge_kwargs)
        except Exception as exc:
            raise engines.StageEngineError(
                f"merge stage ({merge_engine}) failed: {exc}",
                engine=merge_engine,
                stage="merge",
                cause=exc,
            ) from exc
        merge_llm_calls = 1
        dec_map = {
            str(d.get("pair_id")): d
            for d in (merge_out.get("decisions") or [])
            if isinstance(d, dict) and d.get("pair_id")
        }
        primary_slot = slot_order[0] if slot_order else "primary"
        for pair in overlap_pairs:
            dec = dec_map.get(pair["pair_id"])
            if not dec or not dec.get("same_root_cause"):
                continue
            ia, ib = pair["idx_a"], pair["idx_b"]
            if ia in dropped_indices or ib in dropped_indices:
                continue
            ca, cb = candidates[ia], candidates[ib]
            # Rule priority (for fp stability): 1) existing ledger rule -> 2) primary slot -> 3) first candidate
            a_in_ledger = pair["a"]["in_ledger"]
            b_in_ledger = pair["b"]["in_ledger"]
            if b_in_ledger and not a_in_ledger:
                keep_idx, drop_idx = ib, ia
            elif a_in_ledger and not b_in_ledger:
                keep_idx, drop_idx = ia, ib
            elif primary_slot in cb["source_slots"] and primary_slot not in ca["source_slots"]:
                keep_idx, drop_idx = ib, ia
            else:
                keep_idx, drop_idx = ia, ib
            keeper, dropper = candidates[keep_idx], candidates[drop_idx]
            for s in dropper["source_slots"]:
                if s not in keeper["source_slots"]:
                    keeper["source_slots"].append(s)
            carry = _carry_higher_blocking_level(keeper, dropper)
            dropped_indices.add(drop_idx)
            rec = {
                "pair_id": pair["pair_id"],
                "kept_fp": keeper["fp"],
                "dropped_fp": dropper["fp"],
                "reason": str(dec.get("reason") or ""),
            }
            if carry:
                rec["merge_level_carry"] = carry
            merge_decisions.append(rec)

    merged = [c for idx, c in enumerate(candidates) if idx not in dropped_indices]

    # Prioritize risk files within the same blocking level and severity.
    bl_rank = {"blocking": 0, "non_blocking": 1, "nit": 2}
    sev_rank = {"high": 0, "medium": 1, "low": 2}
    conf_rank = {"high": 0, "medium": 1, "low": 2}
    risk_files = set((plan.get("meta") or {}).get("risk_files") or [])
    merged.sort(
        key=lambda f: (
            bl_rank.get(f["blocking_level"], 1),
            sev_rank.get(str(f.get("severity") or "medium").lower(), 1),
            0 if f["file"] in risk_files else 1,
            conf_rank.get(str(f.get("confidence") or "medium").lower(), 1),
            f["file"],
            f["rule"],
        )
    )

    max_findings = policy["budgets"]["max_findings"]
    max_non_blocking = policy["budgets"].get("max_non_blocking_findings", max_findings)
    max_nits = policy["budgets"]["max_nit_findings"]
    final_findings: list[dict] = []
    non_blocking_count = 0
    nit_count = 0
    for f in merged:
        bl = f["blocking_level"]
        if bl != "blocking" and len(final_findings) >= max_findings:
            rejected.append({"fp": f["fp"], "reason": "max_findings_cap"})
            continue
        if bl == "nit":
            if nit_count >= max_nits:
                rejected.append({"fp": f["fp"], "reason": "max_nit_cap"})
                continue
            nit_count += 1
        elif bl == "non_blocking":
            sev = str(f.get("severity") or "medium").strip().lower()
            conf = str(f.get("confidence") or "medium").strip().lower()
            if sev == "low":
                rejected.append({"fp": f["fp"], "reason": "non_blocking_low_severity_dropped"})
                continue
            if conf != "high" and sev != "high":
                rejected.append({"fp": f["fp"], "reason": "non_blocking_low_confidence_dropped"})
                continue
            if non_blocking_count >= max_non_blocking and (not defer_non_blocking_cap or max_non_blocking == 0):
                rejected.append({"fp": f["fp"], "reason": "max_non_blocking_cap"})
                continue
            non_blocking_count += 1
        final_findings.append(f)

    converge_verdicts: list[dict] = []
    if plan.get("converge_deep"):
        allowed_verdict_fps = set(plan.get("open_blocking_fps") or [])
        for cv in _resolve_converge_verdicts(slot_outputs):
            # n-3: enforce allowlist unconditionally (even when allowed_verdict_fps is empty)
            if cv["fp"] not in allowed_verdict_fps:
                rejected.append({"fp": cv["fp"], "reason": "converge_verdict_unknown_fp"})
                continue
            converge_verdicts.append(cv)

    # Patch Circuit Breaker (v2.2 + S-2): detect files with blocking findings across >=2 distinct heads,
    # excluding same-fp unresolved reminders so untouched open findings never look like repeat patches.
    prior_blocking_by_file: dict[str, set[str]] = {}
    for row in (existing_findings or []):
        rfile = str(row.get("file") or "")
        rfp = str(row.get("fp") or "")
        if (
            rfile
            and row.get("head_sha")
            and row.get("head_sha") != plan.get("head_sha")
            and (row.get("blocking_level") or "blocking") == "blocking"
            # S3: superseded 는 head 이동·PR 종료로 게시 전에 폐기된 후보 — 실제 반복 차단 이력이 아니다.
            and row.get("status") not in ("rejected", "pending_verify", "superseded")
        ):
            prior_blocking_by_file.setdefault(rfile, set()).add(rfp)
    circuit_breaker_files = sorted({
        f["file"] for f in final_findings
        if f["blocking_level"] == "blocking"
        and any(prev_fp != f["fp"] for prev_fp in prior_blocking_by_file.get(f["file"], ()))
    })

    blocking_count = sum(1 for f in final_findings if f["blocking_level"] == "blocking")
    non_blocking_count = sum(1 for f in final_findings if f["blocking_level"] == "non_blocking")
    nit_final_count = sum(1 for f in final_findings if f["blocking_level"] == "nit")

    return {
        "repo": repo,
        "pr_number": pr,
        "head_sha": plan["head_sha"],
        "tier": plan["tier"],
        "findings": final_findings,
        "circuit_breaker_files": circuit_breaker_files,
        "counts": {
            "blocking": blocking_count,
            "non_blocking": non_blocking_count,
            "nit": nit_final_count,
            "rejected": len(rejected),
        },
        "demotions": demotions,
        "rejected": rejected,
        "merge_decisions": merge_decisions,
        "converge_verdicts": converge_verdicts,
        "handler_merge_llm_calls": merge_llm_calls,
    }
