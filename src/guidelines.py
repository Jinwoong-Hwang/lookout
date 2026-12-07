"""Layered review guideline loader, policy validator, and deterministic prompt assembler.

Single source of truth for hybrid review contracts:
  - guidelines/policy.json (closed vocabulary for types, risk_signals, tiers, stages, budgets)
  - guidelines/00-core/ (scope & blocking_level, dedupe & ledger, single output schema)
  - guidelines/10-domains/ (domain-specific checklists ordered by domain_priority)
  - guidelines/20-engines/ (engine calibration without overriding output schema)
  - guidelines/30-stages/ (multi-slot merge prompt)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Callable

from . import config, engines
from .model_catalog import _MODEL_RE

SUPPORTED_POLICY_VERSION = 1
REQUIRED_TIERS = ("sync", "large_security", "large", "multi_agent", "deep_single", "light", "standard")
REQUIRED_STAGES = ("verify", "closure", "merge")
REQUIRED_COMMENT_INTROS = ("blocking", "non_blocking_only", "reminder", "large_pr_notice", "circuit_breaker")
_PLACEHOLDER_RE = re.compile(r"\{([A-Z][A-Z0-9_]{1,40})\}")
_OUTPUT_SCHEMA_FILE = "00-core/output-schema.md"


class GuidelineError(ValueError):
    """Fail-fast error for invalid policy, missing files, unknown vocab, or unreplaced tokens."""


class ModelUnavailableError(RuntimeError):
    """Requested engine/model/effort is unavailable and no valid explicit fallback is configured."""

    def __init__(self, message: str, *, engine: str, model: str, effort: str, reason: str):
        super().__init__(message)
        self.engine = engine
        self.model = model
        self.effort = effort
        self.reason = reason


def default_guidelines_dir() -> str:
    return config.path("guidelines")


def _reject_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise GuidelineError(f"duplicate JSON key in policy.json: {k!r}")
        out[k] = v
    return out


def _resolve_safe_file(base_dir: str, rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path.strip() or os.path.isabs(rel_path):
        raise GuidelineError(f"invalid guideline relative path: {rel_path!r}")
    base_real = os.path.realpath(base_dir)
    full = os.path.realpath(os.path.join(base_real, rel_path))
    if not (full == base_real or full.startswith(base_real + os.sep)):
        raise GuidelineError(f"guideline path escapes guidelines dir: {rel_path!r}")
    if not os.path.isfile(full):
        raise GuidelineError(f"missing guideline file: {rel_path!r}")
    return full


def _assert_portable_file(base_dir: str, rel_path: str, label: str) -> str:
    """Validate that a portable guideline file exists, stays inside base_dir, and has 0 runtime tokens."""
    full = _resolve_safe_file(base_dir, rel_path)
    with open(full, encoding="utf-8") as f:
        text = f.read()
    tokens = sorted(set(_PLACEHOLDER_RE.findall(text)))
    if tokens:
        raise GuidelineError(
            f"portable guideline {label} ({rel_path!r}) must not contain runtime placeholder(s): {tokens}"
        )
    return full


def _compile_regex_list(items, label: str):
    if not isinstance(items, list):
        raise GuidelineError(f"{label} must be a list")
    for idx, pat in enumerate(items):
        if not isinstance(pat, str) or not pat:
            raise GuidelineError(f"{label}[{idx}] must be a non-empty string")
        try:
            re.compile(pat)
        except re.error as exc:
            raise GuidelineError(f"invalid regex in {label}[{idx}] ({pat!r}): {exc}") from exc


def _validate_model_spec(spec: dict, label: str, *, allow_fallback: bool = True, engine_guidelines=None):
    if not isinstance(spec, dict):
        raise GuidelineError(f"{label} must be an object")
    axis = spec.get("model_axis")
    if "model_axis" in spec and axis not in ("light", "base", "deep", "advanced"):
        raise GuidelineError(f"{label}.model_axis is invalid: {axis!r}")
    if "role" in spec and spec["role"] not in ("primary", "audit"):
        raise GuidelineError(f"{label}.role is invalid: {spec['role']!r}")
    eng = spec.get("engine")
    if ("engine" in spec or not axis or not allow_fallback) and eng not in engines.ENGINES:
        raise GuidelineError(f"{label}.engine must be one of {engines.ENGINES}: got {eng!r}")
    if eng and engine_guidelines is not None and eng not in engine_guidelines:
        raise GuidelineError(f"{label}.engine {eng!r} has no engine_guidelines entry")
    model = spec.get("model")
    if model is not None:
        if not eng:
            raise GuidelineError(f"{label}.model requires an engine")
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model.strip()):
            raise GuidelineError(f"{label}.model is invalid: {model!r}")
    effort = spec.get("effort")
    if effort is not None and effort != "":
        if not eng:
            raise GuidelineError(f"{label}.effort requires an engine")
        if effort not in engines.EFFORTS[eng]:
            raise GuidelineError(
                f"{label}.effort {effort!r} is not supported by {eng} ({engines.EFFORTS[eng]})"
            )
    if allow_fallback and "fallback" in spec and spec["fallback"] is not None:
        _validate_model_spec(spec["fallback"], f"{label}.fallback", allow_fallback=False,
                             engine_guidelines=engine_guidelines)


def _validate_policy(data: dict, base_dir: str) -> dict:
    if not isinstance(data, dict):
        raise GuidelineError("policy.json root must be a JSON object")
    if data.get("version") != SUPPORTED_POLICY_VERSION:
        raise GuidelineError(
            f"unsupported policy version: {data.get('version')!r} (expected {SUPPORTED_POLICY_VERSION})"
        )

    scope = data.get("profile_scope")
    if not isinstance(scope, list) or not scope or not all(isinstance(x, str) and x for x in scope):
        raise GuidelineError("profile_scope must be a non-empty list of strings")

    budgets = data.get("budgets")
    if not isinstance(budgets, dict):
        raise GuidelineError("budgets must be an object")
    for k in ("max_prompt_chars", "max_diff_chars", "max_author_notes_chars",
              "max_domain_guidelines", "max_findings", "max_nit_findings"):
        v = budgets.get(k)
        if type(v) is not int or v <= 0:
            raise GuidelineError(f"budgets.{k} must be a positive int: got {v!r}")

    large_pr = data.get("large_pr")
    if not isinstance(large_pr, dict):
        raise GuidelineError("large_pr must be an object")
    for k in ("max_changed_lines", "max_changed_files"):
        if type(large_pr.get(k)) is not int or large_pr[k] <= 0:
            raise GuidelineError(f"large_pr.{k} must be a positive int")

    excl = data.get("exclude_globs")
    if not isinstance(excl, list) or not all(isinstance(x, str) and x for x in excl):
        raise GuidelineError("exclude_globs must be a list of non-empty strings")

    sync_pat = data.get("sync_patterns")
    if not isinstance(sync_pat, dict):
        raise GuidelineError("sync_patterns must be an object")
    _compile_regex_list(sync_pat.get("branch_regex"), "sync_patterns.branch_regex")
    _compile_regex_list(sync_pat.get("title_regex"), "sync_patterns.title_regex")

    types_map = data.get("types")
    if not isinstance(types_map, dict) or not types_map:
        raise GuidelineError("types must be a non-empty object")
    for tname, tcfg in types_map.items():
        if not isinstance(tcfg, dict):
            raise GuidelineError(f"types.{tname} must be an object")
        _assert_portable_file(base_dir, tcfg.get("guideline"), f"types.{tname}.guideline")
        for lk in ("path_globs", "title_prefix"):
            if not isinstance(tcfg.get(lk), list) or not all(isinstance(x, str) and x for x in tcfg[lk]):
                raise GuidelineError(f"types.{tname}.{lk} must be a list of non-empty strings")
        _compile_regex_list(tcfg.get("added_line_regex"), f"types.{tname}.added_line_regex")

    risks = data.get("risk_signals")
    if not isinstance(risks, list):
        raise GuidelineError("risk_signals must be a list")
    seen_risk_ids = set()
    for idx, sig in enumerate(risks):
        if not isinstance(sig, dict):
            raise GuidelineError(f"risk_signals[{idx}] must be an object")
        sid = sig.get("id")
        if not isinstance(sid, str) or not sid or sid in seen_risk_ids:
            raise GuidelineError(f"risk_signals[{idx}].id must be a unique non-empty string: {sid!r}")
        seen_risk_ids.add(sid)
        if not isinstance(sig.get("path_globs"), list):
            raise GuidelineError(f"risk_signals[{idx}].path_globs must be a list")
        _compile_regex_list(sig.get("added_line_regex"), f"risk_signals[{idx}].added_line_regex")

    domain_priority = data.get("domain_priority")
    if not isinstance(domain_priority, list) or len(domain_priority) != len(set(domain_priority)):
        raise GuidelineError("domain_priority must be a list without duplicates")
    if set(domain_priority) != set(types_map.keys()):
        raise GuidelineError(
            f"domain_priority must match types exactly: missing={sorted(set(types_map) - set(domain_priority))}, "
            f"unknown={sorted(set(domain_priority) - set(types_map))}"
        )

    core = data.get("core_guidelines")
    if not isinstance(core, list) or not core or len(core) != len(set(core)):
        raise GuidelineError("core_guidelines must be a non-empty list without duplicates")
    for rel in core:
        _resolve_safe_file(base_dir, rel)
    if core.count(_OUTPUT_SCHEMA_FILE) != 1:
        raise GuidelineError(f"core_guidelines must include {_OUTPUT_SCHEMA_FILE!r} exactly once")

    eng_map = data.get("engine_guidelines")
    if not isinstance(eng_map, dict) or not eng_map:
        raise GuidelineError("engine_guidelines must be a non-empty object")
    for eng, rel in eng_map.items():
        if eng not in engines.ENGINES:
            raise GuidelineError(f"unknown engine in engine_guidelines: {eng!r}")
        _assert_portable_file(base_dir, rel, f"engine_guidelines.{eng}")

    portable = data.get("portable_bundles")
    if not isinstance(portable, dict):
        raise GuidelineError("portable_bundles must be an object")
    sname = portable.get("skill_name")
    if not isinstance(sname, str) or not sname.strip():
        raise GuidelineError("portable_bundles.skill_name must be a non-empty string")
    for role_key in ("reviewer", "author"):
        rels = portable.get(role_key)
        if not isinstance(rels, list) or not rels or len(rels) != len(set(rels)):
            raise GuidelineError(f"portable_bundles.{role_key} must be a non-empty list without duplicates")
        for idx, rel in enumerate(rels):
            _assert_portable_file(base_dir, rel, f"portable_bundles.{role_key}[{idx}]")
    shared_vc = portable.get("shared_verify_closure")
    _assert_portable_file(base_dir, shared_vc, "portable_bundles.shared_verify_closure")

    stage_files = data.get("stage_guidelines")
    if not isinstance(stage_files, dict):
        raise GuidelineError("stage_guidelines must be an object")
    for k in ("merge", "large_pr", "converge_output_schema", "verify", "closure"):
        _resolve_safe_file(base_dir, stage_files.get(k))
    _assert_portable_file(base_dir, stage_files["large_pr"], "stage_guidelines.large_pr")

    stages = data.get("stages")
    if not isinstance(stages, dict):
        raise GuidelineError("stages must be an object")
    for st in REQUIRED_STAGES:
        if st not in stages:
            raise GuidelineError(f"missing required stages.{st}")
    for st, stage_spec in stages.items():
        _validate_model_spec(stage_spec, f"stages.{st}", engine_guidelines=eng_map)

    tiers = data.get("tiers")
    if not isinstance(tiers, dict):
        raise GuidelineError("tiers must be an object")
    for tname in REQUIRED_TIERS:
        if tname not in tiers:
            raise GuidelineError(f"missing required tiers.{tname}")
        tcfg = tiers[tname]
        if not isinstance(tcfg, dict) or not isinstance(tcfg.get("reviewers"), list):
            raise GuidelineError(f"tiers.{tname}.reviewers must be a list")
        seen_slots = set()
        for idx, rev in enumerate(tcfg["reviewers"]):
            if not isinstance(rev, dict):
                raise GuidelineError(f"tiers.{tname}.reviewers[{idx}] must be an object")
            slot = rev.get("slot")
            if not isinstance(slot, str) or not slot or slot in seen_slots:
                raise GuidelineError(f"tiers.{tname}.reviewers[{idx}].slot must be unique non-empty string")
            seen_slots.add(slot)
            _validate_model_spec(rev, f"tiers.{tname}.reviewers[{idx}]", engine_guidelines=eng_map)

    intros = data.get("comment_intros")
    if not isinstance(intros, dict):
        raise GuidelineError("comment_intros must be an object")
    for k in REQUIRED_COMMENT_INTROS:
        if not isinstance(intros.get(k), str) or not intros[k].strip():
            raise GuidelineError(f"comment_intros.{k} must be a non-empty string")

    return data


def load_policy(guidelines_dir: str = None) -> dict:
    """Load and strictly validate guidelines/policy.json."""
    base_dir = guidelines_dir or default_guidelines_dir()
    policy_path = os.path.join(base_dir, "policy.json")
    if not os.path.isfile(policy_path):
        raise GuidelineError(f"policy.json not found at {policy_path}")
    try:
        with open(policy_path, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=_reject_duplicate_keys)
    except GuidelineError:
        raise
    except (OSError, ValueError) as exc:
        raise GuidelineError(f"failed to read policy.json: {exc}") from exc
    return _validate_policy(data, base_dir)


def referenced_files(policy: dict) -> list[str]:
    """Return sorted unique relative paths of every guideline markdown file referenced by policy."""
    files = set(policy["core_guidelines"])
    files.update(policy["engine_guidelines"].values())
    files.update(policy["stage_guidelines"].values())
    portable = policy.get("portable_bundles") or {}
    for role_key in ("reviewer", "author"):
        files.update(portable.get(role_key) or [])
    if portable.get("shared_verify_closure"):
        files.add(portable["shared_verify_closure"])
    for tcfg in policy["types"].values():
        files.add(tcfg["guideline"])
    return sorted(files)


def guidelines_hash(policy: dict, guidelines_dir: str = None) -> str:
    """Deterministic SHA-256 over canonical policy JSON and all referenced guideline files."""
    base_dir = guidelines_dir or default_guidelines_dir()
    h = hashlib.sha256()
    h.update(b"policy.json\0")
    h.update(json.dumps(policy, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    h.update(b"\0")
    for rel in referenced_files(policy):
        full = _resolve_safe_file(base_dir, rel)
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        with open(full, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    return h.hexdigest()


def supports_hybrid(policy: dict, repo_policy: dict | None) -> bool:
    """1st-version hybrid pipeline is restricted to profile_scope (e.g. 'code' only; 'doc' stays legacy)."""
    ptype = (repo_policy or {}).get("profile_type") or "code"
    return ptype in policy.get("profile_scope", [])


def select_domain_guidelines(
    policy: dict,
    pr_types: list[str],
    *,
    include_large_pr: bool = False,
) -> tuple[list[str], list[str]]:
    """Select domain guideline files strictly in domain_priority order, bounded by max_domain_guidelines."""
    known = set(policy["types"].keys())
    unknown = [t for t in pr_types if t not in known]
    if unknown:
        raise GuidelineError(f"unknown PR type(s): {unknown}")

    requested = set(pr_types)
    ordered_types = [t for t in policy["domain_priority"] if t in requested]
    max_domains = policy["budgets"]["max_domain_guidelines"]

    selected_files: list[str] = []
    omitted_types: list[str] = []
    for t in ordered_types:
        rel = policy["types"][t]["guideline"]
        if rel in selected_files:
            continue
        if len(selected_files) < max_domains:
            selected_files.append(rel)
        else:
            omitted_types.append(t)

    if include_large_pr:
        large_rel = policy["stage_guidelines"]["large_pr"]
        if large_rel not in selected_files:
            selected_files.append(large_rel)

    return selected_files, omitted_types


def _check_spec_available(
    spec: dict,
    *,
    availability_fn: Callable[[], dict],
    codex_models_fn: Callable[[], list],
    agy_models_fn: Callable[[], list] | None = None,
) -> tuple[bool, str, dict]:
    eng = spec.get("engine")
    model = (spec.get("model") or "").strip()
    effort = (spec.get("effort") or "").strip()

    if eng not in engines.ENGINES:
        raise GuidelineError(f"unsupported engine: {eng!r}")
    if effort and effort not in engines.EFFORTS[eng]:
        return False, f"unsupported_effort:{eng}:{effort}", {}

    avail = availability_fn() or {}
    if not (avail.get(eng) or {}).get("ready", False):
        return False, f"engine_not_ready:{eng}", {}

    # 검증 대상은 spec 의 글자 그대로가 아니라 runner 가 **실제로** 실행할 모델 · effort 다 —
    # 빈 모델은 runner 기본(MODEL) → config(codex_model · agy_model …) → (codex) config.toml 로,
    # 빈 effort 는 runner_opts 가 넘길 값(계약 밖 기본값이면 허용 effort 로 명시) 또는 CLI 기본으로 본다.
    require_verified = bool(spec.get("require_verified_model"))
    run_model = engines.effective_model(eng, model)
    if eng == "agy":
        run_model = engines.enforce_agy_model(run_model)
    # effort 는 보정하지 않고 검증한다 — 명시값이든 빈 값의 CLI 기본(config.toml 등)이든 계약 밖이면 보류.
    run_effort = effort if eng == "agy" else engines.effective_effort(eng, model, effort)

    if require_verified and not run_model:
        return False, f"missing_model:{eng}", {}

    if eng == "codex":
        listed = codex_models_fn() or []
        if not listed and (model or require_verified):
            return False, f"model_list_unverified:{eng}:{run_model}", {}
        if listed and run_model:
            match = next((m for m in listed if m.get("slug") == run_model), None)
            if match is None:
                return False, f"model_not_found:{eng}:{run_model}", {}
            if run_effort and match.get("efforts") and run_effort not in match["efforts"]:
                return False, f"effort_not_supported_by_model:{eng}:{run_model}:{run_effort}", {}
    elif eng == "agy":
        if run_model:
            if not _MODEL_RE.match(run_model):
                return False, f"invalid_model:agy:{run_model}", {}
            # Fail-Closed: 실행될 agy 모델이 확인된 목록에 없으면 임의 전환 없이 보류. 목록을 확인하지
            # 못했으면(조회 실패 · 빈 목록) 프리셋으로 승인하지 않고 고급(Carbon) 모델과
            # require_verified_model 슬롯(고급 · 차단 검증 Neon-high)은 보류한다.
            listed = (agy_models_fn or engines.agy_models_verified)() or []
            if listed and run_model not in listed:
                return False, f"model_not_found:{eng}:{run_model}", {}
            if not listed and (require_verified or run_model.startswith(engines.AGY_ADVANCED_PREFIX)):
                return False, f"model_list_unverified:{eng}:{run_model}", {}
    elif eng == "claude":
        if not model:
            return False, "missing_model:claude", {}
        if not _MODEL_RE.match(model):
            return False, f"invalid_model:claude:{model}", {}

    # 모델 자체의 effort · 접미사 계약 — 목록이 effort 를 비워 두거나 더 넓게 알려도 계약이 우선한다.
    if engines.model_efforts(eng, run_model):
        if not engines.effort_contract_ok(eng, run_model, run_effort, require_explicit=True):
            return False, f"effort_forbidden_for_model:{eng}:{run_model}:{run_effort}", {}

    return True, "ok", {"engine": eng, "model": model, "effort": effort}


def _repo_policy_allows(spec: dict, repo_policy: dict | None) -> tuple[bool, str]:
    """Enforce optional repo_profiles engine/model restrictions (F7 priority #1)."""
    if not isinstance(repo_policy, dict):
        return True, "ok"
    eng = spec.get("engine") or ""
    model = (spec.get("model") or "").strip()

    allowed_engines = repo_policy.get("allowed_engines")
    if isinstance(allowed_engines, (list, tuple, set)) and allowed_engines:
        if eng not in allowed_engines:
            return False, f"repo_policy_disallowed_engine:{eng}"

    allowed_models = repo_policy.get("allowed_models")
    if isinstance(allowed_models, dict) and eng in allowed_models:
        eng_allowed = allowed_models.get(eng) or []
        if eng_allowed and model not in eng_allowed:
            return False, f"repo_policy_disallowed_model:{eng}:{model}"
    elif isinstance(allowed_models, (list, tuple, set)) and allowed_models:
        if model not in allowed_models:
            return False, f"repo_policy_disallowed_model:{eng}:{model}"

    return True, "ok"


def resolve_slot_model(
    slot_cfg: dict,
    *,
    explicit_engine: str | None = None,
    repo_policy: dict | None = None,
    availability_fn: Callable[[], dict] | None = None,
    codex_models_fn: Callable[[], list] | None = None,
    agy_models_fn: Callable[[], list] | None = None,
) -> dict:
    """Resolve one slot's {engine, model, effort} without silent fallback.

    Priority (F7):
      1) repo_profiles restrictions (allowed_engines / allowed_models)
      2) explicit_engine (CLI replay override only; validated strictly)
      3) slot_cfg primary preset
      4) explicit slot_cfg['fallback'] if primary is unavailable/disallowed
    """
    avail_fn = availability_fn or engines.availability
    codex_fn = codex_models_fn or engines.codex_models
    agy_fn = agy_models_fn or engines.agy_models_verified

    if explicit_engine is not None:
        if explicit_engine not in engines.ENGINES:
            raise GuidelineError(f"unsupported explicit engine: {explicit_engine!r}")
        if explicit_engine == slot_cfg.get("engine"):
            requested = dict(slot_cfg)
        else:
            # Explicit replay override switches engine while keeping declared effort if valid
            eff = slot_cfg.get("effort") or ""
            if eff and eff not in engines.EFFORTS[explicit_engine]:
                eff = ""
            default_model = (
                engines.CLAUDE_MODELS[0]
                if explicit_engine == "claude"
                else (codex_fn()[0]["slug"] if explicit_engine == "codex" and codex_fn() else "")
            )
            # 바꾼 엔진이 실제로 쓸 모델(빈 값이면 config 기본 — 예: agy_model 의 Carbon)의 계약으로
            # effort 를 맞춘다(Sol: high/xhigh, Astra · Fable: medium/high, agy 접미사 모델은 '').
            run_default = engines.effective_model(explicit_engine, default_model)
            if engines.model_efforts(explicit_engine, run_default):
                eff = engines.enforce_effort(
                    explicit_engine, run_default, eff, engines.engine_default_effort(explicit_engine))
            requested = {
                "engine": explicit_engine,
                "model": default_model,
                "effort": eff,
                "fallback": slot_cfg.get("fallback"),
                "require_verified_model": bool(slot_cfg.get("require_verified_model")),
            }
    else:
        requested = dict(slot_cfg)
        if requested.get("model_axis") and "engine" not in requested:
            raise GuidelineError("a model-axis-only slot requires Auto routing or an explicit engine")

    def _check_all(spec: dict):
        pol_ok, pol_reason = _repo_policy_allows(spec, repo_policy)
        if not pol_ok:
            return False, pol_reason, {}
        return _check_spec_available(
            spec, availability_fn=avail_fn, codex_models_fn=codex_fn, agy_models_fn=agy_fn,
        )

    ok, reason, resolved = _check_all(requested)
    if ok:
        return {
            "requested": {
                "engine": requested["engine"],
                "model": requested.get("model") or "",
                "effort": requested.get("effort") or "",
            },
            "resolved": resolved,
            "fallback_used": False,
            "fallback_reason": "",
        }

    fb = requested.get("fallback")
    if isinstance(fb, dict):
        fb_ok, fb_reason, fb_resolved = _check_all(fb)
        if fb_ok:
            return {
                "requested": {
                    "engine": requested["engine"],
                    "model": requested.get("model") or "",
                    "effort": requested.get("effort") or "",
                },
                "resolved": fb_resolved,
                "fallback_used": True,
                "fallback_reason": reason,
            }
        raise ModelUnavailableError(
            f"primary ({reason}) and fallback ({fb_reason}) unavailable",
            engine=requested["engine"],
            model=requested.get("model") or "",
            effort=requested.get("effort") or "",
            reason=f"{reason};fallback={fb_reason}",
        )

    raise ModelUnavailableError(
        f"requested model unavailable ({reason}) and no fallback configured",
        engine=requested["engine"],
        model=requested.get("model") or "",
        effort=requested.get("effort") or "",
        reason=reason,
    )


def _render_text(text: str, tokens: dict) -> str:
    # Check template placeholders BEFORE single-pass substitution so user/LLM values
    # containing literals like `${API_URL}` or `{USER_ID}` never trigger false failures (N1).
    template_tokens = set(_PLACEHOLDER_RE.findall(text))
    missing = sorted(t for t in template_tokens if t not in tokens)
    if missing:
        raise GuidelineError(f"unreplaced prompt placeholder(s): {missing}")

    def _sub(match):
        key = match.group(1)
        return str(tokens[key]) if key in tokens else match.group(0)

    return _PLACEHOLDER_RE.sub(_sub, text)


def _read_guideline(base_dir: str, rel_path: str) -> str:
    full = _resolve_safe_file(base_dir, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read().strip()


def assemble_review_prompt(
    policy: dict,
    *,
    engine: str,
    pr_types: list[str],
    context_tokens: dict,
    include_large_pr: bool = False,
    converge_deep: bool = False,
    guidelines_dir: str = None,
    max_prompt_chars: int | None = None,
    repeat_patch_note: str = "",
) -> dict:
    """Deterministically assemble a layered review prompt within total char budget.

    Always preserves core contract, engine calibration, and the single output schema.
    In converge_deep mode, substitutes the single converge output schema (`blocking_verdicts`)
    and injects `{OPEN_BLOCKING}` so the 1-schema-per-stage invariant holds.
    Drops lowest-priority optional domain guidelines first if total budget is tight.
    """
    base_dir = guidelines_dir or default_guidelines_dir()
    if engine not in policy["engine_guidelines"]:
        raise GuidelineError(f"engine {engine!r} has no configured engine guideline")

    required_context_keys = ("REPO", "PR", "TITLE", "AUTHOR", "HEAD", "DIFF", "FILES", "PRIOR_FINDINGS", "AUTHOR_NOTES")
    missing_keys = [k for k in required_context_keys if k not in context_tokens]
    if missing_keys:
        raise GuidelineError(f"missing required context token(s): {missing_keys}")
    if converge_deep and "OPEN_BLOCKING" not in context_tokens:
        raise GuidelineError("missing required context token for converge_deep: ['OPEN_BLOCKING']")

    budget = max_prompt_chars if max_prompt_chars is not None else policy["budgets"]["max_prompt_chars"]
    if type(budget) is not int or budget <= 0:
        raise GuidelineError(f"max_prompt_chars must be a positive int: got {budget!r}")

    render_tokens = {
        "MAX_FINDINGS": policy["budgets"]["max_findings"],
        "MAX_NIT_FINDINGS": policy["budgets"]["max_nit_findings"],
        **context_tokens,
    }
    focus_points = str(context_tokens.get("FOCUS_POINTS") or "(지정된 추가 초점 없음)").strip()
    incremental_files = str(context_tokens.get("INCREMENTAL_FILES") or "(전체 PR 변경 파일)").strip()

    header_prefix = (
        "You are a senior code reviewer running inside a read-only checkout.\n"
        "Use Read/Grep/Glob to verify actual implementation details before reporting.\n\n"
        f"## PR\n"
        f"- {context_tokens['REPO']} · PR #{context_tokens['PR']} — {context_tokens['TITLE']}\n"
        f"- author: {context_tokens['AUTHOR']} · head: {context_tokens['HEAD']}\n\n"
        f"## 핵심 검토 초점\n{focus_points}\n\n"
        f"## 이번 턴 신규 탐색 대상 파일\n{incremental_files}\n\n"
        f"## Diff\n```diff\n{context_tokens['DIFF']}\n```\n\n"
        f"## 변경 파일 및 검토 커버리지\n{context_tokens['FILES']}\n\n"
    )
    header_suffix = (
        f"## 이미 지적된 것 (원장)\n{context_tokens['PRIOR_FINDINGS']}\n\n"
        f"## 작성자가 쓴 글 (PR 본문 · 회신)\n{context_tokens['AUTHOR_NOTES']}"
    )
    header = header_prefix + header_suffix

    core_non_schema = [rel for rel in policy["core_guidelines"] if rel != _OUTPUT_SCHEMA_FILE]
    schema_rel = (
        policy["stage_guidelines"]["converge_output_schema"]
        if converge_deep
        else _OUTPUT_SCHEMA_FILE
    )
    engine_rel = policy["engine_guidelines"][engine]

    core_blocks = [
        (rel, _render_text(_read_guideline(base_dir, rel), render_tokens))
        for rel in core_non_schema
    ]
    engine_block = (engine_rel, _render_text(_read_guideline(base_dir, engine_rel), render_tokens))
    schema_block = (schema_rel, _render_text(_read_guideline(base_dir, schema_rel), render_tokens))

    domain_rels, omitted_by_cap = select_domain_guidelines(
        policy, pr_types, include_large_pr=include_large_pr
    )
    domain_blocks = [
        (rel, _render_text(_read_guideline(base_dir, rel), render_tokens))
        for rel in domain_rels
    ]

    sep = "\n\n---\n\n"
    fixed_parts = [header] + [b for _, b in core_blocks] + [engine_block[1], schema_block[1]]
    fixed_len = sum(len(p) for p in fixed_parts) + len(sep) * (len(fixed_parts) - 1)
    if fixed_len > budget:
        raise GuidelineError(
            f"required prompt sections ({fixed_len} chars) exceed max_prompt_chars ({budget}); "
            "caller must pack DIFF/AUTHOR_NOTES within budget first"
        )

    kept_domains: list[tuple[str, str]] = []
    omitted_by_budget: list[str] = []
    running_len = fixed_len
    for rel, body in domain_blocks:
        add_len = len(sep) + len(body)
        if running_len + add_len <= budget:
            kept_domains.append((rel, body))
            running_len += add_len
        else:
            omitted_by_budget.append(rel)

    note = repeat_patch_note.strip()
    repeat_patch_section = f"## 반복 수정 파일 회귀 점검\n{note}\n\n" if note else ""
    repeat_patch_injected = bool(repeat_patch_section and running_len + len(repeat_patch_section) <= budget)
    if repeat_patch_injected:
        header = header_prefix + repeat_patch_section + header_suffix

    all_blocks = (
        [header]
        + [b for _, b in core_blocks]
        + [b for _, b in kept_domains]
        + [engine_block[1], schema_block[1]]
    )
    prompt = sep.join(all_blocks)

    files_included = (
        [rel for rel, _ in core_blocks]
        + [rel for rel, _ in kept_domains]
        + [engine_rel, schema_rel]
    )
    # Guarantee single output schema inclusion
    if files_included.count(schema_rel) != 1:
        raise GuidelineError("assembled prompt violated single output schema invariant")

    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, base_dir),
        "files_included": files_included,
        "domains_included": [rel for rel, _ in kept_domains],
        "domains_omitted_by_cap": omitted_by_cap,
        "domains_omitted_by_budget": omitted_by_budget,
        "chars": len(prompt),
        "budget": budget,
        "repeat_patch_injected": repeat_patch_injected,
    }


def assemble_merge_prompt(
    policy: dict,
    *,
    repo: str,
    pr: int,
    title: str,
    candidate_pairs: str,
    guidelines_dir: str = None,
) -> dict:
    """Render the multi-slot candidate pair merge prompt (called only when overlap pairs exist)."""
    base_dir = guidelines_dir or default_guidelines_dir()
    rel = policy["stage_guidelines"]["merge"]
    raw = _read_guideline(base_dir, rel)
    prompt = _render_text(
        raw,
        {
            "REPO": repo,
            "PR": pr,
            "TITLE": title,
            "CANDIDATE_PAIRS": candidate_pairs,
        },
    )
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, base_dir),
        "files_included": [rel],
        "chars": len(prompt),
    }


def assemble_verify_prompt(
    policy: dict,
    *,
    tokens: dict,
    guidelines_dir: str = None,
) -> dict:
    """Render the hybrid 3-way adversarial verify prompt composing portable core + stage adapter."""
    base_dir = guidelines_dir or default_guidelines_dir()
    shared_rel = policy["portable_bundles"]["shared_verify_closure"]
    rel = policy["stage_guidelines"]["verify"]
    shared_body = _read_guideline(base_dir, shared_rel)
    stage_body = _render_text(_read_guideline(base_dir, rel), tokens)
    prompt = f"{shared_body}\n\n---\n\n{stage_body}"
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, base_dir),
        "files_included": [shared_rel, rel],
        "chars": len(prompt),
    }


def assemble_closure_prompt(
    policy: dict,
    *,
    tokens: dict,
    guidelines_dir: str = None,
) -> dict:
    """Render the hybrid bidirectional-contract closure prompt composing portable core + stage adapter."""
    base_dir = guidelines_dir or default_guidelines_dir()
    shared_rel = policy["portable_bundles"]["shared_verify_closure"]
    rel = policy["stage_guidelines"]["closure"]
    shared_body = _read_guideline(base_dir, shared_rel)
    stage_body = _render_text(_read_guideline(base_dir, rel), tokens)
    prompt = f"{shared_body}\n\n---\n\n{stage_body}"
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, base_dir),
        "files_included": [shared_rel, rel],
        "chars": len(prompt),
    }


def assemble_review_lens_prompt(
    policy: dict,
    *,
    tokens: dict,
    guidelines_dir: str = None,
) -> dict:
    """Render the lightweight 1st-turn pre-review perspective brief (Review Lens) prompt."""
    base_dir = guidelines_dir or default_guidelines_dir()
    rel = (policy.get("stage_guidelines") or {}).get("review_lens") or "30-stages/review-lens.md"
    prompt = _render_text(_read_guideline(base_dir, rel), tokens)
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, base_dir),
        "files_included": [rel],
        "chars": len(prompt),
    }


def _flat_ref_name(rel_path: str) -> str:
    """Turn '00-core/scope-and-blocking.md' into '00-scope-and-blocking.md'."""
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) >= 2 and parts[0][:2].isdigit():
        return f"{parts[0][:2]}-{parts[-1]}"
    return parts[-1]


def export_agent_bundle(
    policy: dict,
    *,
    fmt: str = "skill",
    role: str = "both",
    target: str = "generic",
    domains: str | list[str] = "all",
    out_path: str | None = None,
    skill_name: str | None = None,
    guidelines_dir: str | None = None,
) -> dict:
    """Deterministically export Lookout's portable guidelines for Codex, Claude Code, and AGY.

    Formats:
      - `skill`: open Agent Skills directory (`SKILL.md` + `references/*.md`), portable across
        Codex CLI, Claude Code, Antigravity (AGY), and Pi.
      - `rules`: single self-contained Markdown rules file (`AGENTS.md`, `CLAUDE.md`,
        `.claude/rules/`, `.gemini/rules/`).

    Zero Lookout runtime placeholders or JSON-ONLY output wrappers are ever included.
    """
    if fmt not in ("skill", "rules"):
        raise GuidelineError(f"unsupported export format: {fmt!r} (expected 'skill' or 'rules')")
    if role not in ("both", "reviewer", "author"):
        raise GuidelineError(f"unsupported export role: {role!r} (expected 'both', 'reviewer', or 'author')")
    if target != "generic":
        if target not in policy["engine_guidelines"]:
            raise GuidelineError(f"unsupported export target: {target!r}")

    base_dir = guidelines_dir or default_guidelines_dir()
    ghash = guidelines_hash(policy, base_dir)
    portable = policy["portable_bundles"]
    eff_skill_name = (skill_name or "").strip() or (
        portable["skill_name"] if role == "both" else f"{portable['skill_name']}-{role}"
    )

    selected_rels: list[str] = []

    def _add(rel: str):
        if rel not in selected_rels:
            selected_rels.append(rel)

    if role in ("both", "reviewer"):
        for rel in portable["reviewer"]:
            _add(rel)
        # Domain guidelines (only meaningful for reviewer/both)
        if isinstance(domains, str):
            d_norm = domains.strip()
            if d_norm == "all":
                domain_types = list(policy["domain_priority"])
                include_large = True
            elif d_norm in ("core-only", "none", ""):
                domain_types = []
                include_large = False
            else:
                domain_types = [x.strip() for x in d_norm.split(",") if x.strip()]
                include_large = False
        else:
            domain_types = [str(x).strip() for x in domains if str(x).strip()]
            include_large = False

        unknown = [t for t in domain_types if t not in policy["types"]]
        if unknown:
            raise GuidelineError(f"unknown domain type(s) in export: {unknown}")
        ordered_domains = [t for t in policy["domain_priority"] if t in set(domain_types)]
        for t in ordered_domains:
            _add(policy["types"][t]["guideline"])
        if include_large:
            _add(policy["stage_guidelines"]["large_pr"])

    if role in ("both", "author"):
        for rel in portable["author"]:
            _add(rel)

    if target != "generic":
        _add(policy["engine_guidelines"][target])

    # Load and enforce zero-placeholder invariant on every exported file
    contents: list[tuple[str, str]] = []
    for rel in selected_rels:
        _assert_portable_file(base_dir, rel, f"export:{rel}")
        contents.append((rel, _read_guideline(base_dir, rel)))

    stamp = (
        f"<!-- Generated from lookout guidelines/ "
        f"(guidelines_hash: {ghash[:16]}, role: {role}, target: {target}) — "
        f"edit lookout/guidelines/ instead -->"
    )

    written_files: list[str] = []

    if fmt == "rules":
        role_title = {
            "both": "PR 코드리뷰 · 작성자 대응 양방향 지침",
            "reviewer": "PR 코드리뷰 지침 (리뷰어용)",
            "author": "PR 리뷰 대응 지침 (작성자용)",
        }[role]
        header = f"# {role_title}\n\n{stamp}\n"
        body = header + "\n" + "\n\n---\n\n".join(text for _, text in contents) + "\n"
        if out_path:
            parent = os.path.dirname(os.path.abspath(out_path))
            os.makedirs(parent, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(body)
            written_files.append(out_path)
        return {
            "format": "rules",
            "role": role,
            "target": target,
            "guidelines_hash": ghash,
            "files_included": selected_rels,
            "content": body,
            "written_files": written_files,
        }

    # fmt == "skill" — front-loaded description & branch-triggered context pointers (writing-for-agents)
    desc_map = {
        "both": (
            "Review PRs or respond to PR review comments with an evidence-first protocol. "
            "Use when reviewing a PR/diff (blocking levels, guard pre-checks, exit criteria) "
            "or evaluating/answering review feedback (3-Gate Stop-Before-Edit, Proof-Back, Circuit Breaker)."
        ),
        "reviewer": (
            "Review PRs and diffs with an evidence-first protocol. "
            "Use when reviewing a PR: enforces code_verified blocking criteria, guard/caller pre-checks, "
            "explicit unverified assumptions, and 1-line exit criteria."
        ),
        "author": (
            "Evaluate and respond to PR review comments before editing code. "
            "Use when answering human or bot PR feedback: enforces 3-Gate Stop-Before-Edit, "
            "5-way explicit decisions, Proof-Back templates, and Patch Circuit Breaker."
        ),
    }

    ref_triggers = {
        "00-core/scope-and-blocking.md": "항상 먼저 읽기(리뷰어) — 스코프·입증 책임·차단 등급 7대 기준",
        "00-core/verification-and-closure.md": "독립 검증·재리뷰·작성자 회신 판정 시 읽기",
        "00-core/author-response-protocol.md": "항상 먼저 읽기(작성자) — 3-Gate·5분기 판정·Proof-Back·Circuit Breaker",
        "10-domains/security-auth-env.md": "인증·토큰·세션·권한·로그·`.env`/CI 변경 시",
        "10-domains/logic-state-async.md": "비동기·상태 전이·동시성·재시도·에러 경계 변경 시",
        "10-domains/ui-a11y-compat.md": "UI 레이아웃·모달·접근성·모바일/웹뷰 호환성 변경 시",
        "10-domains/domain-spec.md": "스펙·수용 조건(AC)·비즈니스 정책 분기 변경 시",
        "10-domains/structure-refactor.md": "공용 타입·브리지 계약·리팩터·모듈 경계 변경 시",
        "10-domains/test-verification.md": "테스트 추가·수정·mock/단언 변경 시",
        "10-domains/text-and-docs.md": "단순 문구·번역·JSON·문서만 변경 시",
        "10-domains/large-pr.md": "대형 PR(파일 20+ 또는 부분 검토) 시",
        "20-engines/claude.md": "Claude 실행 보정 — 구체 값 트레이스·자가 반박",
        "20-engines/codex.md": "Codex 실행 보정 — diff 바깥 구현 대조·4대 경계",
        "20-engines/agy.md": "Antigravity/Gemini 실행 보정 — 확인 사실 압축 보고",
    }

    ref_lines: list[str] = []
    ref_files: dict[str, str] = {}
    for rel, text in contents:
        fname = _flat_ref_name(rel)
        ref_files[fname] = f"{stamp}\n\n{text}\n"
        trig = ref_triggers.get(rel) or rel
        ref_lines.append(f"- `references/{fname}` — {trig}")

    usage_sections: list[str] = []
    if role in ("both", "reviewer"):
        usage_sections.append(
            "## PR 리뷰 절차 (Reviewer Mode)\n"
            "1. `references/00-scope-and-blocking.md`를 읽는다(재리뷰·검증이면 `references/00-verification-and-closure.md` 함께 읽기).\n"
            "2. 변경 파일 성격에 해당하는 `references/10-*.md`만 최대 2~3개 골라 적용한다.\n"
            "3. **완료 기준**: 모든 `blocking` 항목에 `파일:행` 가드 통과 경로·`code_verified`·1줄 종료 조건이 갖춰졌고, 미확인 전제가 남은 항목은 `non_blocking` 확인 질문으로 분리되었다."
        )
    if role in ("both", "author"):
        usage_sections.append(
            "## PR 리뷰 대응 절차 (Author Mode)\n"
            "1. 코드를 수정하기 전에 `references/00-author-response-protocol.md`의 **3-Gate 판별**을 거친다.\n"
            "2. 도달 불가·미확인 전제 지적은 코드를 고치지 않고 **Proof-Back** 또는 **판단 보류**로 답하며, 같은 파일 차단 수정이 2회 이상이면 호출자·제외 범위·종료 조건을 먼저 합의한다.\n"
            "3. **완료 기준**: 모든 지적에 5분기 중 하나의 명시 판정·코드 근거·직접 검증/미검증 한계·원 리뷰어 `@멘션`(봇·본인 제외)이 포함되었다."
        )
    if target != "generic":
        eng_fname = _flat_ref_name(policy["engine_guidelines"][target])
        usage_sections.append(
            f"## 엔진 보정 ({target})\n"
            f"- `references/{eng_fname}`를 함께 적용한다."
        )

    skill_md = (
        f"---\n"
        f"name: {eff_skill_name}\n"
        f"description: {desc_map[role]}\n"
        f"---\n\n"
        f"{stamp}\n\n"
        f"# {eff_skill_name}\n\n"
        + "\n\n".join(usage_sections)
        + "\n\n## 참조 문서 (`references/` — 해당 분기만 선택 읽기)\n"
        + "\n".join(ref_lines)
        + "\n"
    )

    if out_path:
        refs_dir = os.path.join(out_path, "references")
        os.makedirs(refs_dir, exist_ok=True)
        # n-4: remove stale exported reference files not in the current manifest
        for existing_name in os.listdir(refs_dir):
            if existing_name.endswith(".md") and existing_name not in ref_files:
                try:
                    os.remove(os.path.join(refs_dir, existing_name))
                except OSError:
                    pass
        skill_path = os.path.join(out_path, "SKILL.md")
        with open(skill_path, "w", encoding="utf-8") as f:
            f.write(skill_md)
        written_files.append(skill_path)
        for fname, content in ref_files.items():
            rpath = os.path.join(refs_dir, fname)
            with open(rpath, "w", encoding="utf-8") as f:
                f.write(content)
            written_files.append(rpath)

    return {
        "format": "skill",
        "skill_name": eff_skill_name,
        "role": role,
        "target": target,
        "guidelines_hash": ghash,
        "files_included": selected_rels,
        "skill_md": skill_md,
        "references": ref_files,
        "written_files": written_files,
    }
