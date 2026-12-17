"""Layered review guideline loader, policy validator, and deterministic prompt assembler.

Single source of truth for hybrid review contracts:
  - guidelines/policy.json (closed vocabulary for types, risk_signals, tiers, stages, budgets)
  - guidelines/00-core/ (scope & blocking_level, dedupe & ledger, single output schema)
  - guidelines/10-domains/ (domain-specific checklists ordered by domain_priority)
  - guidelines/20-engines/ (engine-specific tool usage notes)
  - guidelines/30-stages/ (multi-slot merge prompt)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
try:
    from re import _parser as regex_parser
except ImportError:  # Python 3.10 compatibility
    import sre_parse as regex_parser
from typing import Callable

from . import config, engines
from .model_catalog import _MODEL_RE

SUPPORTED_POLICY_VERSION = 1
REQUIRED_TIERS = ("sync", "large_security", "large", "multi_agent", "deep_single", "light", "standard")
REQUIRED_STAGES = ("verify", "closure", "merge")
REQUIRED_COMMENT_INTROS = ("blocking", "non_blocking_only", "reminder", "large_pr_notice", "circuit_breaker")
_PLACEHOLDER_RE = re.compile(r"\{([A-Z][A-Z0-9_]{1,40})\}")
_OUTPUT_SCHEMA_FILE = "00-core/output-schema.md"
_EXCLUDE_ALL_GLOBS = frozenset(("*", "**", "**/*", "*.*", "./**", "**/*.*"))
_POLICY_LIMITS = {
    "budgets": {
        "max_prompt_chars": (20_000, 400_000),
        "max_diff_chars": (4_000, 300_000),
        "max_author_notes_chars": (1_000, 100_000),
        "max_domain_guidelines": (1, 10),
        "max_findings": (1, 20),
        "max_non_blocking_findings": (0, 20),
        "max_nit_findings": (0, 10),
    },
    "large_pr": {"max_changed_lines": (50, 5_000), "max_changed_files": (5, 200)},
}
DEFAULT_SIGNAL_GATE = {"enabled": True, "reject_below": 70, "blocking_min": 85}
_SIGNAL_GATE_FIELDS = frozenset({"enabled", "reject_below", "blocking_min"})
STAGE_TOKENS = {
    "verify": {
        "required": frozenset("REPO PR HEAD FILE PROBLEM DIFF".split()),
        "allowed": frozenset(
            ("REPO PR PR_TITLE HEAD MERGE_BASE FILE LINE BLOCKING_LEVEL EVIDENCE_LEVEL "
             "UNVERIFIED_ASSUMPTIONS EXIT_CRITERIA REGRESSION_RISK TITLE PROBLEM FIX DIFF "
             "FILES PRIOR_FINDINGS AUTHOR_NOTES SIGNAL_GATE_POLICY").split()
        ),
    },
    "closure": {
        "required": frozenset("REPO PR HEAD FILE PROBLEM DIFF REPLIES_JSON EXIT_CRITERIA".split()),
        "allowed": frozenset(
            "REPO PR TITLE AUTHOR HEAD MERGE_BASE FILE LINE STATUS PROBLEM EXIT_CRITERIA DIFF FILES REPLIES_JSON".split()
        ),
    },
    "merge": {
        "required": frozenset({"CANDIDATE_PAIRS"}),
        "allowed": frozenset("REPO PR TITLE CANDIDATE_PAIRS".split()),
    },
    "review_lens": {
        "required": frozenset({"PR_BODY", "CHANGED_FILES"}),
        "allowed": frozenset("REPO PR TITLE AUTHOR RISK_SIGNALS PR_BODY CHANGED_FILES".split()),
    },
}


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


def _assert_portable_file(base_dir: str | Mapping, rel_path: str, label: str) -> str:
    """Validate that a portable guideline file exists, stays inside base_dir, and has 0 runtime tokens."""
    text = _read_guideline(base_dir, rel_path)
    tokens = sorted(set(_PLACEHOLDER_RE.findall(text)))
    if tokens:
        raise GuidelineError(
            f"portable guideline {label} ({rel_path!r}) must not contain runtime placeholder(s): {tokens}"
        )
    return text


_REPEAT_OPS = tuple(
    op
    for op in (
        getattr(regex_parser, "MAX_REPEAT", None),
        getattr(regex_parser, "MIN_REPEAT", None),
        getattr(regex_parser, "POSSESSIVE_REPEAT", None),
    )
    if op is not None
)
_ATOMIC_GROUP_OP = getattr(regex_parser, "ATOMIC_GROUP", None)


def _nested_quantifiers(parsed, inside_repeat=False):
    for op, arg in parsed:
        if op in _REPEAT_OPS:
            if inside_repeat or _nested_quantifiers(arg[-1], True):
                return True
        elif op == regex_parser.BRANCH:
            if any(_nested_quantifiers(branch, inside_repeat) for branch in arg[1]):
                return True
        elif op == regex_parser.GROUPREF_EXISTS:
            if any(_nested_quantifiers(branch, inside_repeat) for branch in arg[1:] if branch is not None):
                return True
        elif op in (regex_parser.SUBPATTERN, regex_parser.ASSERT, regex_parser.ASSERT_NOT):
            if _nested_quantifiers(arg[-1], inside_repeat):
                return True
        elif _ATOMIC_GROUP_OP is not None and op == _ATOMIC_GROUP_OP and _nested_quantifiers(arg, inside_repeat):
            return True
    return False


def _validate_regex(pat):
    if not isinstance(pat, str) or not pat:
        raise GuidelineError("must be a non-empty regex string")
    if len(pat) > 500:
        raise GuidelineError("regex must be at most 500 characters")
    try:
        if _nested_quantifiers(regex_parser.parse(pat)):
            raise GuidelineError("nested regex quantifiers are prohibited")
        re.compile(pat)
    except (re.error, OverflowError, RecursionError) as exc:
        raise GuidelineError(f"invalid regex: {exc}") from exc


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


def _validate_policy(data: dict, base_dir: str | Mapping, *, issues: list | None = None) -> dict:
    def check(condition, field, message):
        if condition:
            return True
        if issues is None:
            raise GuidelineError(f"{field}: {message}")
        issues.append({"severity": "error", "file": "policy.json", "field": field, "message": message})
        return False

    def validate(field, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (GuidelineError, OSError, UnicodeError) as exc:
            check(False, field, str(exc))

    def mapping(value, field, *, nonempty=False):
        return value if check(isinstance(value, dict) and (value or not nonempty),
                              field, "must be a non-empty object" if nonempty else "must be an object") else {}

    def strings(value, field, *, nonempty=False, unique=False):
        if not check(isinstance(value, list) and (value or not nonempty)
                     and all(isinstance(item, str) and item for item in value),
                     field, "must be a list of non-empty strings"):
            return []
        if unique:
            check(len(value) == len(set(value)), field, "must not contain duplicates")
        return value

    def file(rel, field, *, portable=False):
        if portable:
            validate(field, _assert_portable_file, base_dir, rel, field)
        else:
            validate(field, _read_guideline, base_dir, rel)

    def regexes(items, field):
        if check(isinstance(items, list), field, "must be a list"):
            for index, pattern in enumerate(items):
                validate(f"{field}[{index}]", _validate_regex, pattern)

    if not check(isinstance(data, dict), "policy.json", "root must be a JSON object"):
        return data
    check(type(data.get("version")) is int and data["version"] == SUPPORTED_POLICY_VERSION,
          "version", f"expected {SUPPORTED_POLICY_VERSION}")
    strings(data.get("profile_scope"), "profile_scope", nonempty=True)

    for section, ranges in _POLICY_LIMITS.items():
        limits = mapping(data.get(section), section)
        for key, (low, high) in ranges.items():
            value = limits.get(key)
            check(type(value) is int and low <= value <= high, f"{section}.{key}",
                  f"must be an integer in [{low}, {high}]")

    if "signal_gate" in data:
        sg = mapping(data.get("signal_gate"), "signal_gate")
        unknown_sg = sorted(set(sg) - _SIGNAL_GATE_FIELDS)
        if unknown_sg:
            check(False, "signal_gate", f"unknown field(s): {unknown_sg}")
        if "enabled" in sg:
            check(type(sg["enabled"]) is bool, "signal_gate.enabled", "must be a boolean")
        rb = sg.get("reject_below", DEFAULT_SIGNAL_GATE["reject_below"])
        bm = sg.get("blocking_min", DEFAULT_SIGNAL_GATE["blocking_min"])
        rb_ok = check(type(rb) is int and 0 <= rb <= 100, "signal_gate.reject_below",
                      "must be an integer in [0, 100]")
        bm_ok = check(type(bm) is int and 0 <= bm <= 100, "signal_gate.blocking_min",
                      "must be an integer in [0, 100]")
        if rb_ok and bm_ok:
            check(rb <= bm, "signal_gate.reject_below", "must be <= signal_gate.blocking_min")

    excluded = strings(data.get("exclude_globs"), "exclude_globs")
    for pattern in excluded:
        check(pattern.lstrip("./") not in _EXCLUDE_ALL_GLOBS,
              "exclude_globs", f"match-all pattern is prohibited: {pattern!r}")
    if "coverage_exempt_globs" in data:
        strings(data["coverage_exempt_globs"], "coverage_exempt_globs")

    sync = mapping(data.get("sync_patterns"), "sync_patterns")
    for key in ("branch_regex", "title_regex"):
        regexes(sync.get(key), f"sync_patterns.{key}")

    types = mapping(data.get("types"), "types", nonempty=True)
    for name, value in types.items():
        label = f"types.{name}"
        if not check(isinstance(value, dict), label, "must be an object"):
            continue
        file(value.get("guideline"), f"{label}.guideline", portable=True)
        for key in ("path_globs", "title_prefix"):
            strings(value.get(key), f"{label}.{key}")
        regexes(value.get("added_line_regex"), f"{label}.added_line_regex")
        if "enabled" in value:
            check(type(value["enabled"]) is bool, f"{label}.enabled", "must be a boolean")
        if "trigger_summary" in value:
            summary = value["trigger_summary"]
            check(isinstance(summary, str) and bool(summary.strip()) and not _PLACEHOLDER_RE.search(summary),
                  f"{label}.trigger_summary", "must be non-empty text without runtime placeholders")

    risks = data.get("risk_signals")
    if check(isinstance(risks, list), "risk_signals", "must be a list"):
        seen = set()
        for index, value in enumerate(risks):
            label = f"risk_signals[{index}]"
            if not check(isinstance(value, dict), label, "must be an object"):
                continue
            sid = value.get("id")
            if check(isinstance(sid, str) and bool(sid) and sid not in seen, f"{label}.id",
                     "must be a unique non-empty string"):
                seen.add(sid)
            strings(value.get("path_globs"), f"{label}.path_globs")
            regexes(value.get("added_line_regex"), f"{label}.added_line_regex")

    priority = strings(data.get("domain_priority"), "domain_priority", unique=True)
    check(set(priority) == set(types), "domain_priority", "must match types exactly")

    core = strings(data.get("core_guidelines"), "core_guidelines", nonempty=True, unique=True)
    for rel in core:
        file(rel, "core_guidelines")
    check(core.count(_OUTPUT_SCHEMA_FILE) == 1, "core_guidelines", f"must include {_OUTPUT_SCHEMA_FILE!r} once")

    engines_map = mapping(data.get("engine_guidelines"), "engine_guidelines", nonempty=True)
    for eng, rel in engines_map.items():
        check(eng in engines.ENGINES, f"engine_guidelines.{eng}", "unknown engine")
        file(rel, f"engine_guidelines.{eng}", portable=True)

    portable = mapping(data.get("portable_bundles"), "portable_bundles")
    name = portable.get("skill_name")
    check(isinstance(name, str) and bool(name.strip()), "portable_bundles.skill_name", "must be a non-empty string")
    for role in ("reviewer", "author"):
        field = f"portable_bundles.{role}"
        for rel in strings(portable.get(role), field, nonempty=True, unique=True):
            file(rel, field, portable=True)
    file(portable.get("shared_verify_closure"), "portable_bundles.shared_verify_closure", portable=True)

    stage_files = mapping(data.get("stage_guidelines"), "stage_guidelines")
    for key in ("merge", "large_pr", "converge_output_schema", "verify", "closure"):
        file(stage_files.get(key), f"stage_guidelines.{key}", portable=key == "large_pr")
    stages = mapping(data.get("stages"), "stages")
    for stage in REQUIRED_STAGES:
        check(stage in stages, f"stages.{stage}", "missing required stage")
    for stage, spec in stages.items():
        field = f"stages.{stage}"
        validate(field, _validate_model_spec, spec, field, engine_guidelines=engines_map)

    tiers = mapping(data.get("tiers"), "tiers")
    for name in REQUIRED_TIERS:
        field = f"tiers.{name}"
        tier = mapping(tiers.get(name), field)
        reviewers = tier.get("reviewers")
        if check(isinstance(reviewers, list), f"{field}.reviewers", "must be a list"):
            check(name == "sync" or bool(reviewers), f"{field}.reviewers", "must have at least one slot")
            seen = set()
            for index, slot in enumerate(reviewers):
                slot_label = f"{field}.reviewers[{index}]"
                if not check(isinstance(slot, dict), slot_label, "must be an object"):
                    continue
                sid = slot.get("slot")
                if check(isinstance(sid, str) and bool(sid) and sid not in seen, f"{slot_label}.slot",
                         "must be a unique non-empty string"):
                    seen.add(sid)
                validate(slot_label, _validate_model_spec, slot, slot_label, engine_guidelines=engines_map)
        if name == "light":
            allowed = strings(tier.get("allowed_types"), f"{field}.allowed_types")
            check(set(allowed) <= set(types), f"{field}.allowed_types", "must refer to known types")

    intros = mapping(data.get("comment_intros"), "comment_intros")
    for key in REQUIRED_COMMENT_INTROS:
        value = intros.get(key)
        check(isinstance(value, str) and bool(value.strip()), f"comment_intros.{key}", "must be a non-empty string")
    if "non_blocking_held" in intros:
        val_held = intros.get("non_blocking_held")
        check(isinstance(val_held, str) and bool(val_held.strip()), "comment_intros.non_blocking_held", "must be a non-empty string")
    return data


def load_policy(guidelines_dir: str = None) -> dict:
    """Load and strictly validate guidelines/policy.json."""
    if guidelines_dir is None:
        from .guideline_store import default_store

        return default_store().load_policy()
    policy_path = os.path.join(guidelines_dir, "policy.json")
    if not os.path.isfile(policy_path):
        raise GuidelineError(f"policy.json not found at {policy_path}")
    try:
        with open(_resolve_safe_file(guidelines_dir, "policy.json"), encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=_reject_duplicate_keys)
    except GuidelineError:
        raise
    except (OSError, ValueError) as exc:
        raise GuidelineError(f"failed to read policy.json: {exc}") from exc
    return _validate_policy(data, guidelines_dir)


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
    source = _guideline_source(policy, guidelines_dir)
    paths = sorted(source) if isinstance(source, Mapping) else referenced_files(policy)
    h = hashlib.sha256()
    h.update(b"policy.json\0")
    h.update(json.dumps(policy, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    h.update(b"\0")
    for rel in paths:
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        if isinstance(source, Mapping):
            h.update(source[rel].encode("utf-8"))
        else:
            with open(_resolve_safe_file(source, rel), "rb") as f:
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
    ordered_types = [
        t for t in policy["domain_priority"] if t in requested and policy["types"][t].get("enabled", True)
    ]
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
                # 단일 모드는 계열과 effort를 분리하지만 agy models는 접미사 ID를 준다.
                # 검증에만 전체 ID를 사용하고 runner에는 원래 선택한 두 인자를 유지한다.
                candidate = f"{run_model}-{run_effort}"
                if not run_effort or engines.is_agy_suffix_model(run_model) or candidate not in listed:
                    return False, f"model_not_found:{eng}:{run_model}", {}
                run_model, run_effort = candidate, ""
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


def _guideline_source(policy: dict, guidelines_dir: str | None):
    if guidelines_dir is not None:
        return guidelines_dir
    files = getattr(policy, "guideline_files", None)
    return files if files is not None else default_guidelines_dir()


def _read_guideline(base_dir: str | Mapping, rel_path: str, *, raw=False) -> str:
    if isinstance(base_dir, Mapping):
        if not isinstance(rel_path, str) or rel_path not in base_dir:
            raise GuidelineError(f"missing guideline file: {rel_path!r}")
        body = base_dir[rel_path]
    else:
        full = _resolve_safe_file(base_dir, rel_path)
        with open(full, encoding="utf-8", newline="") as f:
            body = f.read()
    return body if raw else body.replace("\r\n", "\n").replace("\r", "\n").strip()


def _stage_token_errors(stage: str, body: str) -> list[str]:
    contract = STAGE_TOKENS[stage]
    tokens = set(_PLACEHOLDER_RE.findall(body))
    missing = sorted(contract["required"] - tokens)
    unknown = sorted(tokens - contract["allowed"])
    errors = []
    if missing:
        errors.append(f"missing required stage token(s): {missing}")
    if unknown:
        errors.append(f"unsupported stage token(s): {unknown}")
    return errors


def _render_stage(stage: str, body: str, tokens: dict) -> str:
    errors = _stage_token_errors(stage, body)
    if errors:
        raise GuidelineError(f"{stage}: " + ", ".join(errors))
    return _render_text(body, tokens)


def review_lens_body(policy: dict, guidelines_dir: str | None = None, *, raw=False) -> str:
    rel = (policy.get("stage_guidelines") or {}).get("review_lens") or "30-stages/review-lens.md"
    return _read_guideline(_guideline_source(policy, guidelines_dir), rel, raw=raw)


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

    Always preserves core contract, tool usage notes, and the single output schema.
    In converge_deep mode, substitutes the single converge output schema (`blocking_verdicts`)
    and injects `{OPEN_BLOCKING}` so the 1-schema-per-stage invariant holds.
    Drops lowest-priority optional domain guidelines first if total budget is tight.
    """
    base_dir = _guideline_source(policy, guidelines_dir)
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
        "MAX_NON_BLOCKING_FINDINGS": policy["budgets"]["max_non_blocking_findings"],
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
        "guidelines_hash": guidelines_hash(policy, guidelines_dir),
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
    base_dir = _guideline_source(policy, guidelines_dir)
    rel = policy["stage_guidelines"]["merge"]
    raw = _read_guideline(base_dir, rel)
    prompt = _render_stage(
        "merge", raw,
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
        "guidelines_hash": guidelines_hash(policy, guidelines_dir),
        "files_included": [rel],
        "chars": len(prompt),
    }


def signal_gate_config(policy: dict | None) -> dict:
    """Return normalized signal_gate settings from a guideline policy (disabled when absent)."""
    sg = policy.get("signal_gate") if isinstance(policy, dict) else None
    if not isinstance(sg, dict):
        return {"enabled": False, "reject_below": 70, "blocking_min": 85}
    enabled = sg.get("enabled")
    rb = sg.get("reject_below", DEFAULT_SIGNAL_GATE["reject_below"])
    bm = sg.get("blocking_min", DEFAULT_SIGNAL_GATE["blocking_min"])
    rb_i = rb if (type(rb) is int and 0 <= rb <= 100) else DEFAULT_SIGNAL_GATE["reject_below"]
    bm_i = bm if (type(bm) is int and 0 <= bm <= 100) else DEFAULT_SIGNAL_GATE["blocking_min"]
    if rb_i > bm_i:
        rb_i, bm_i = DEFAULT_SIGNAL_GATE["reject_below"], DEFAULT_SIGNAL_GATE["blocking_min"]
    return {
        "enabled": bool(enabled) if type(enabled) is bool else True,
        "reject_below": rb_i,
        "blocking_min": bm_i,
    }


def _format_signal_gate_policy(policy: dict | None) -> str:
    """Render effective signal_gate thresholds for the verifier stage prompt."""
    sg = signal_gate_config(policy)
    if not sg["enabled"]:
        return (
            "비활성 (`signal_gate.enabled: false`) — 코드가 `signal_score` 기반 저실익 기각·점수 강등을 "
            "적용하지 않는다. 코드로 확인된 실제 결함은 점수와 무관하게 `confirmed: true`로 반환하고, "
            "`signal_score`는 참고 지표로만 채점한다."
        )
    rb = sg["reject_below"]
    bm = sg["blocking_min"]
    bands: list[str] = []
    if rb > 0:
        bands.append(f"`0–{rb - 1}`점 저실익 기각 대상")
    else:
        bands.append("저실익 점수 기각 없음(`reject_below: 0`)")
    if rb < bm:
        bands.append(f"`{rb}–{bm - 1}`점 경계선 참고(`allow_verifier_demote: true`일 때 비-치명 영역 비차단 전환)")
    if bm < 100:
        bands.append(f"`{bm}–100`점 차단 확정 유지")
    else:
        bands.append("`100`점 차단 확정 유지")
    return (
        f"활성 (`reject_below: {rb}`, `blocking_min: {bm}`) — "
        + " / ".join(bands)
        + ". 저실익 기각과 고위험(`security_privacy`·`data_loss_or_duplicate`·`unrecoverable_state`)·"
        "`harm_class` 누락·기게시 스레드 보호는 코드가 결정하므로, 코드로 확인된 실제 결함은 "
        "점수가 낮아도 `confirmed: true`와 독립 채점한 `signal_score`를 함께 반환한다."
    )


def assemble_verify_prompt(
    policy: dict,
    *,
    tokens: dict,
    guidelines_dir: str = None,
) -> dict:
    """Render the hybrid 3-way adversarial verify prompt composing portable core + stage adapter."""
    base_dir = _guideline_source(policy, guidelines_dir)
    shared_rel = policy["portable_bundles"]["shared_verify_closure"]
    rel = policy["stage_guidelines"]["verify"]
    shared_body = _read_guideline(base_dir, shared_rel)
    render_tokens = {
        "PR_TITLE": "(미기재)",
        "SIGNAL_GATE_POLICY": _format_signal_gate_policy(policy),
        **tokens,
    }
    stage_body = _render_stage("verify", _read_guideline(base_dir, rel), render_tokens)
    prompt = f"{shared_body}\n\n---\n\n{stage_body}"
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, guidelines_dir),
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
    base_dir = _guideline_source(policy, guidelines_dir)
    shared_rel = policy["portable_bundles"]["shared_verify_closure"]
    rel = policy["stage_guidelines"]["closure"]
    shared_body = _read_guideline(base_dir, shared_rel)
    stage_body = _render_stage("closure", _read_guideline(base_dir, rel), tokens)
    prompt = f"{shared_body}\n\n---\n\n{stage_body}"
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, guidelines_dir),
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
    rel = (policy.get("stage_guidelines") or {}).get("review_lens") or "30-stages/review-lens.md"
    prompt = _render_stage("review_lens", review_lens_body(policy, guidelines_dir), tokens)
    return {
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "guidelines_hash": guidelines_hash(policy, guidelines_dir),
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

    base_dir = _guideline_source(policy, guidelines_dir)
    ghash = guidelines_hash(policy, guidelines_dir)
    portable = policy["portable_bundles"]
    eff_skill_name = (skill_name or "").strip() or (
        portable["skill_name"] if role == "both" else f"{portable['skill_name']}-{role}"
    )

    selected_rels: list[str] = []
    trigger_summaries = {}

    def _add(rel: str):
        if rel not in selected_rels:
            selected_rels.append(rel)

    if role in ("both", "reviewer"):
        for rel in portable["reviewer"]:
            _add(rel)
        # Domain guidelines (only meaningful for reviewer/both)
        all_domains = False
        if isinstance(domains, str):
            d_norm = domains.strip()
            if d_norm == "all":
                all_domains = True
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
            domain = policy["types"][t]
            if all_domains and not domain.get("enabled", True):
                continue
            _add(domain["guideline"])
            if domain.get("trigger_summary"):
                trigger_summaries[domain["guideline"]] = domain["trigger_summary"]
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
        contents.append((rel, _assert_portable_file(base_dir, rel, f"export:{rel}")))

    stamp = (
        f"<!-- Generated from lookout guidelines/ "
        f"(guidelines_hash: {ghash[:16]}, role: {role}, target: {target}) — "
        f"edit lookout/guidelines/ instead -->"
    )

    overrides = getattr(policy, "override_files", ()) if guidelines_dir is None else ()
    if overrides:
        # Escape the comment terminator and line breaks in user-supplied file names.
        names = ", ".join(overrides).replace("--", "&#45;&#45;").replace("\n", " ").replace("\r", " ")
        stamp = (
            f"<!-- Generated from lookout guidelines/ + custom/guidelines/ "
            f"(guidelines_hash: {ghash[:16]}, role: {role}, target: {target}); overrides: {names} -->"
        )

    written_files: list[str] = []

    if fmt == "rules":
        role_title = {
            "both": "PR 코드리뷰 · 작성자 대응 양방향 지침",
            "reviewer": "PR 코드리뷰 지침 (리뷰어용)",
            "author": "PR 리뷰 대응 지침 (작성자용)",
        }[role]
        header = f"# {role_title}\n\n{stamp}\n"
        body = header + "\n" + "\n\n---\n\n".join(
            f"적용 조건: {trigger_summaries[rel]}\n\n{text}" if rel in trigger_summaries else text
            for rel, text in contents
        ) + "\n"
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
        "10-domains/logic-state-async.md": "기능·상태·비동기 핵심 결함(침묵 실패·이중 제출·입력 검증·재시도) 변경 시",
        "10-domains/ui-a11y-compat.md": "UI 핵심 사용자 흐름·모달·웹뷰·플랫폼 호환성 변경 시",
        "10-domains/domain-spec.md": "스펙·수용 조건(AC)·비즈니스 정책 분기 변경 시",
        "10-domains/structure-refactor.md": "아키텍처·공용 타입·API/브리지 계약·복잡도 변경 시",
        "10-domains/test-verification.md": "테스트 추가·수정·mock/단언 변경 시",
        "10-domains/text-and-docs.md": "단순 문구·번역·JSON·문서만 변경 시",
        "10-domains/large-pr.md": "대형 PR(파일 20+ 또는 부분 검토) 시",
    }
    if target != "generic":
        ref_triggers[policy["engine_guidelines"][target]] = "도구 사용법을 확인할 때만 참조"

    ref_lines: list[str] = []
    ref_files: dict[str, str] = {}
    for rel, text in contents:
        fname = _flat_ref_name(rel)
        ref_files[fname] = f"{stamp}\n\n{text}\n"
        trig = trigger_summaries.get(rel) or ref_triggers.get(rel) or rel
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
