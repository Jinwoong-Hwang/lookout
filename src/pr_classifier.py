"""Deterministic, zero-LLM PR metadata extractor, multi-label classifier, and tier selector.

Every vocabulary term (types, risk_signals, exclude_globs, sync_patterns, large_pr thresholds)
is loaded from guidelines/policy.json so identical inputs always yield the exact same tier,
domain guidelines, priority-ordered file list, and focus points.
"""
from __future__ import annotations

import datetime
import fnmatch
import re
from pathlib import PurePosixPath

from . import prdiff


def match_glob(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against globs supporting `**/` at root or nested depths."""
    norm = (path or "").lstrip("./")
    pat = (pattern or "").lstrip("./")
    if not norm or not pat:
        return False
    if fnmatch.fnmatch(norm, pat):
        return True
    if "**/" in pat:
        # Handle zero-directory match for `**/` (e.g. `**/tests/**` matching `tests/a.py`)
        collapsed = pat.replace("**/", "", 1)
        if fnmatch.fnmatch(norm, collapsed):
            return True
        if "**/" in collapsed and match_glob(norm, collapsed):
            return True
    try:
        if PurePosixPath(norm).match(pat):
            return True
    except ValueError:
        pass
    # Base filename match for simple patterns like `*.lock`, `yarn.lock`
    if "/" not in pat and fnmatch.fnmatch(PurePosixPath(norm).name, pat):
        return True
    return False


def is_coverage_exempt(path: str, policy: dict) -> bool:
    """Use the same required-file boundary for scheduling and approval."""
    p = PurePosixPath(path)
    if p.name.upper() in {"AGENTS.MD", "CLAUDE.MD", "SKILL.MD", "GEMINI.MD", "AGENTS.OVERRIDE.MD"}:
        return False
    globs = policy.get("coverage_exempt_globs")
    if globs is None:
        tests = (policy.get("types", {}).get("test_only") or {}).get("path_globs", [])
        globs = [*tests, "**/docs/*.md", "**/docs/*.rst", "**/docs/*.adoc", "**/docs/*.svg",
                 "**/README.md", "**/CHANGELOG.md", "**/CONTRIBUTING.md", "*.md", "*.mdx"]
    protected = {part.lower() for part in p.parts[:-1]} & {
        "prompt", "prompts", "instructions", "guidelines", "rules", "commands", "agents",
    }
    if p.suffix.lower() in (".md", ".mdx") and protected:
        # Broad globs never reach instruction directories; only a glob naming each of them opts in.
        return any(protected <= {part.lower() for part in PurePosixPath(g).parts} and match_glob(path, g)
                   for g in globs)
    # Canonicalize only standard document names, after protecting instruction paths.
    # Keep the exemption opt-in through the corresponding policy glob.
    doc = re.fullmatch(
        r"(README|CHANGELOG|CONTRIBUTING)(?:\.[a-z]{2,3}(?:[-_][a-z]{4})?(?:[-_](?:[a-z]{2}|[0-9]{3}))?)?\.md",
        p.name, re.IGNORECASE | re.ASCII,
    )
    if doc and f"**/{doc[1].upper()}.md" in globs:
        return True
    return any(match_glob(path, g) if "/" in g else
               (len(p.parts) == 1 and fnmatch.fnmatch(p.name, g)) for g in globs)


def _matches_any_glob(path: str, globs: list[str]) -> bool:
    return any(match_glob(path, g) for g in (globs or []))


def _added_lines_from_chunk(chunk: str) -> list[str]:
    out = []
    in_hunk = False
    for line in (chunk or "").splitlines():
        if line.startswith("@@"):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
    return out


def _matches_any_regex(lines: list[str], patterns: list[str]) -> bool:
    if not lines or not patterns:
        return False
    compiled = [re.compile(p) for p in patterns]
    for line in lines:
        for cre in compiled:
            if cre.search(line):
                return True
    return False


def _is_sync_pr(policy: dict, *, title: str, head_ref: str, base_ref: str) -> tuple[bool, str]:
    sync_pat = policy["sync_patterns"]
    for pat in sync_pat.get("branch_regex") or []:
        cre = re.compile(pat)
        if head_ref and cre.search(head_ref):
            return True, f"branch:{pat}"
    for pat in sync_pat.get("title_regex") or []:
        if title and re.search(pat, title):
            return True, f"title:{pat}"
    return False, ""


def _default_approval_state(raw: dict | None) -> dict:
    src = raw if isinstance(raw, dict) else {}
    return {
        "my_approved": bool(src.get("my_approved", False)),
        "other_approved": bool(src.get("other_approved", False)),
        "approved_head_sha": str(src.get("approved_head_sha") or ""),
        "revoked": bool(src.get("revoked", False)),
        "fetch_failed": bool(src.get("fetch_failed", False)),
    }


def classify_pr(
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
    approval_state: dict | None = None,
    roundtrip_count: int = 0,
    open_blocking_count: int = 0,
    packed_omitted_code_files: int = 0,
    data_complete: bool = True,
    files_override: list[dict] | None = None,
) -> dict:
    """Extract PR metadata, multi-label types, risk signals, priority file order, and tier."""
    if files_override is not None and not (raw_diff or ""):
        chunks = [
            (
                str(f.get("path") or ""),
                "",
                int(f.get("additions") or 0),
                int(f.get("deletions") or 0),
            )
            for f in files_override
            if isinstance(f, dict) and f.get("path")
        ]
    else:
        chunks = prdiff.split_by_file(raw_diff or "")
    exclude_globs = policy.get("exclude_globs") or []

    included_entries = []
    excluded_files = []
    for path, chunk, added, deleted in chunks:
        if not path:
            continue
        if _matches_any_glob(path, exclude_globs):
            excluded_files.append(path)
        else:
            included_entries.append((path, chunk, added, deleted, _added_lines_from_chunk(chunk)))

    changed_files = [e[0] for e in included_entries]
    additions = sum(e[2] for e in included_entries)
    deletions = sum(e[3] for e in included_entries)
    changed_lines = additions + deletions
    changed_files_count = len(included_entries)

    types_cfg = policy["types"]
    text_globs = (types_cfg.get("text_only") or {}).get("path_globs") or []
    test_globs = (types_cfg.get("test_only") or {}).get("path_globs") or []
    skill_doc_globs = (types_cfg.get("skill_instruction_docs") or {}).get("path_globs") or []

    def _is_skill_doc(path: str) -> bool:
        return bool(skill_doc_globs) and _matches_any_glob(path, skill_doc_globs)

    def _is_pure_text(path: str) -> bool:
        return _matches_any_glob(path, text_globs) and not _is_skill_doc(path)

    def _is_pure_test(path: str) -> bool:
        return _matches_any_glob(path, test_globs) and not _is_skill_doc(path)

    # Tiering keeps text and test files out of production even when approval still requires them.
    def _is_non_prod(path: str) -> bool:
        return (
            is_coverage_exempt(path, policy)
            or _matches_any_glob(path, test_globs)
            or _matches_any_glob(path, text_globs)
        )

    prod_entries = [e for e in included_entries if not _is_non_prod(e[0])]
    prod_changed_lines = sum(e[2] + e[3] for e in prod_entries)
    prod_changed_files_count = len(prod_entries)

    large_cfg = policy["large_pr"]
    is_large_pr = (
        prod_changed_lines > large_cfg["max_changed_lines"]
        or prod_changed_files_count > large_cfg["max_changed_files"]
    )
    is_sync, sync_reason = _is_sync_pr(policy, title=title or "", head_ref=head_ref or "", base_ref=base_ref or "")

    # Match risk signals on production files only so mock tokens/keywords in tests do not escalate tiers
    matched_risk_signals: list[str] = []
    risk_files: set[str] = set()
    for sig in policy.get("risk_signals") or []:
        sid = sig["id"]
        sig_globs = sig.get("path_globs") or []
        sig_regex = sig.get("added_line_regex") or []
        hit = False
        for path, _chunk, _a, _d, added_lines in prod_entries:
            if _matches_any_glob(path, sig_globs) or _matches_any_regex(added_lines, sig_regex):
                risk_files.add(path)
                hit = True
        if hit and sid not in matched_risk_signals:
            matched_risk_signals.append(sid)

    matched_types: list[str] = []
    # Pure text_only / test_only require ALL non-excluded files to stay within those globs;
    # when all files are trivial (text/test), skip code-domain matching so tests don't collide with ui/logic/spec.
    all_text = bool(included_entries) and all(_is_pure_text(p) for p, *_ in included_entries)
    all_test = bool(included_entries) and all(_is_pure_test(p) for p, *_ in included_entries)
    all_trivial = bool(included_entries) and all(
        _is_pure_text(p) or _is_pure_test(p)
        for p, *_ in included_entries
    )
    if all_text:
        matched_types.append("text_only")
    if all_test:
        matched_types.append("test_only")
    if all_trivial and not (all_text or all_test):
        if any(_is_pure_test(p) for p, *_ in included_entries):
            matched_types.append("test_only")
        if any(_is_pure_text(p) for p, *_ in included_entries):
            matched_types.append("text_only")

    lower_title = (title or "").strip().lower()
    if not all_trivial:
        for tname, tcfg in types_cfg.items():
            if tname in ("text_only", "test_only"):
                continue
            t_globs = tcfg.get("path_globs") or []
            t_prefixes = [p.lower() for p in (tcfg.get("title_prefix") or [])]
            t_regex = tcfg.get("added_line_regex") or []

            scan_entries = included_entries if tname == "skill_instruction_docs" else prod_entries
            if not scan_entries:
                continue
            hit = any(lower_title.startswith(pref) for pref in t_prefixes)
            if not hit:
                for path, _chunk, _a, _d, added_lines in scan_entries:
                    if _matches_any_glob(path, t_globs) or _matches_any_regex(added_lines, t_regex):
                        hit = True
                        break
            if hit and tname not in matched_types:
                matched_types.append(tname)

    # Order matched types strictly by domain_priority
    priority_index = {t: i for i, t in enumerate(policy["domain_priority"])}
    matched_types.sort(key=lambda t: priority_index.get(t, 999))

    # Classification uncertainty (N2): 0 matched types, or text/test mixed with code type
    non_trivial_types = [t for t in matched_types if t not in ("text_only", "test_only")]
    trivial_types = [t for t in matched_types if t in ("text_only", "test_only")]
    uncertain = (len(matched_types) == 0) or (bool(trivial_types) and bool(non_trivial_types))

    # Risk first, then production files, related tests, other tests and text.
    stems = {PurePosixPath(e[0]).stem.lower() for e in prod_entries}

    def priority(path: str) -> int:
        if not _is_non_prod(path):
            return 0
        if _matches_any_glob(path, test_globs):
            stem = re.sub(r"^test_|(?:_test|\.test|\.spec)$", "", PurePosixPath(path).stem.lower())
            return 1 if stem in stems else 2
        return 3

    ordered_entries = sorted(
        included_entries,
        key=lambda e: (
            e[0] not in risk_files,
            priority(e[0]),
            -e[2],
            e[0],
        ),
    )
    priority_ordered_files = [e[0] for e in ordered_entries]

    # Converge-deep mode (F4): evaluated freshly each turn (stateless)
    converge_eligible = (roundtrip_count >= 3) and (open_blocking_count >= 1)

    # Deterministic tier selection in strict v2.1 priority order
    light_cfg = policy["tiers"]["light"]
    light_allowed = set(light_cfg.get("allowed_types") or ["text_only", "test_only"])
    light_max_lines = int(light_cfg.get("max_changed_lines", 200))
    light_max_files = int(light_cfg.get("max_changed_files", 20))

    has_partial_pressure = is_large_pr or (packed_omitted_code_files > 0)
    is_deep_structure = (
        "structure_refactor" in matched_types
        and (prod_changed_lines >= 150 or prod_changed_files_count >= 5)
    )
    if is_sync:
        tier, tier_reason = "sync", f"sync_pattern({sync_reason})"
    elif has_partial_pressure and matched_risk_signals:
        tier, tier_reason = "large_security", f"large_or_omitted+risk({','.join(matched_risk_signals)})"
    elif has_partial_pressure:
        tier, tier_reason = "large", f"large_or_omitted(prod_lines={prod_changed_lines},prod_files={prod_changed_files_count},omitted={packed_omitted_code_files})"
    elif matched_risk_signals or converge_eligible:
        reasons = []
        if matched_risk_signals:
            reasons.append(f"risk({','.join(matched_risk_signals)})")
        if converge_eligible:
            reasons.append(f"converge_deep(rt={roundtrip_count},open_blocking={open_blocking_count})")
        tier, tier_reason = "multi_agent", "+".join(reasons)
    elif ("domain_spec" in matched_types or is_deep_structure or prod_changed_lines >= 300):
        tier, tier_reason = (
            "deep_single",
            f"deep(types={matched_types},prod_lines={prod_changed_lines},prod_files={prod_changed_files_count})",
        )
    elif (
        matched_types
        and set(matched_types) <= light_allowed
        and changed_lines <= light_max_lines
        and changed_files_count <= light_max_files
        and not matched_risk_signals
        and not uncertain
        and data_complete
    ):
        tier, tier_reason = "light", f"light(types={matched_types},lines={changed_lines},files={changed_files_count})"
    else:
        tier = "standard"
        tier_reason = "uncertain->standard" if uncertain else "default_standard"

    # Converge-deep requires a 2-slot tier (multi_agent or large_security);
    # 1-slot `large` and 0-slot `sync` disable converge_deep so closure handles open blocking (M3).
    converge_deep = bool(converge_eligible and tier in ("multi_agent", "large_security"))

    # Deterministic focus points (no LLM required)
    focus_points: list[str] = []
    if matched_risk_signals:
        focus_points.append(f"고위험 신호 감지: {', '.join(matched_risk_signals)}")
    if converge_deep:
        focus_points.append(
            f"심층 수렴 모드(왕복 {roundtrip_count}회, 열린 차단 {open_blocking_count}건): "
            "열린 차단 지적과 증분 변경 지점에 집중하고 범위 밖 발산을 금지"
        )
    if has_partial_pressure:
        focus_points.append(
            f"대형/부분 검토(코드 {changed_files_count}파일, {changed_lines}줄): "
            "핵심 우선 파일 중심으로 확실한 결함만 검토"
        )
    if priority_ordered_files:
        focus_points.append(f"우선 검토 파일: {', '.join(priority_ordered_files[:5])}")

    return {
        "repo": repo,
        "pr_number": int(pr_number),
        "title": title or "",
        "author": author or "",
        "base_ref": base_ref or "",
        "head_ref": head_ref or "",
        "head_sha": head_sha or "",
        "collected_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "data_complete": bool(data_complete),
        "additions": additions,
        "deletions": deletions,
        "changed_lines": changed_lines,
        "changed_files_count": changed_files_count,
        "prod_changed_lines": prod_changed_lines,
        "prod_changed_files_count": prod_changed_files_count,
        "changed_files": changed_files,
        "excluded_files": excluded_files,
        "is_large_pr": is_large_pr,
        "is_sync_pr": is_sync,
        "sync_reason": sync_reason,
        "types": matched_types,
        "risk_signals": matched_risk_signals,
        "risk_files": sorted(risk_files),
        "uncertain": uncertain,
        "priority_ordered_files": priority_ordered_files,
        "approval_state": _default_approval_state(approval_state),
        "roundtrip_count": int(roundtrip_count),
        "open_blocking_count": int(open_blocking_count),
        "converge_deep": converge_deep,
        "tier": tier,
        "tier_reason": tier_reason,
        "focus_points": focus_points,
    }


def _short_model_name(engine: str, model: str) -> str:
    m = (model or "").strip()
    if m.startswith("claude-"):
        return m[len("claude-"):]
    return m or engine


def format_reviewer_preview(reviewers: list[dict]) -> tuple[str, list[str]]:
    """Build (short_label, full_models_list) from resolved reviewer slot specs."""
    models: list[str] = []
    short_parts: list[str] = []
    for rev in reviewers:
        eng = rev.get("engine") or ""
        mod = rev.get("model") or ""
        eff = rev.get("effort") or ""
        models.append(f"{mod or eng} ({eff})" if eff else (mod or eng))
        short_parts.append(_short_model_name(eng, mod))
    if not reviewers:
        return "사람확인(0-LLM)", []
    if len(reviewers) == 1:
        return short_parts[0], models
    return "+".join(short_parts), models


def preview_auto_plan(
    policy: dict,
    *,
    repo: str,
    pr_number: int,
    info: dict,
    reviewers_override_fn=None,
) -> dict | None:
    """0-LLM, 0-extra-API-call deterministic Auto-mode preview for Triage cards.

    Uses `info['files']` (from `gh pr view --json ...,files`), title, and branch refs.
    Returns None if `files` metadata is absent (e.g. legacy mock/minimal pr_view).
    """
    files = info.get("files")
    if not isinstance(files, list):
        return None
    meta = classify_pr(
        policy,
        repo=repo,
        pr_number=pr_number,
        title=info.get("title") or "",
        author=(info.get("author") or {}).get("login", "") if isinstance(info.get("author"), dict) else "",
        base_ref=info.get("baseRefName") or "",
        head_ref=info.get("headRefName") or "",
        head_sha=info.get("headRefOid") or "",
        raw_diff="",
        files_override=files,
    )
    tier = meta["tier"]
    if reviewers_override_fn is not None:
        reviewers = list(reviewers_override_fn(tier) or [])
    else:
        tier_cfg = (policy.get("tiers") or {}).get(tier) or {}
        reviewers = list(tier_cfg.get("reviewers") or [])
    short_label, models = format_reviewer_preview(reviewers)

    bits = [f"변경 {meta['changed_files_count']}파일 (+{meta['additions']}/-{meta['deletions']})"]
    if meta["risk_signals"]:
        bits.append(f"리스크: {', '.join(meta['risk_signals'])}")
    return {
        "tier": tier,
        "tier_reason": meta["tier_reason"],
        "short_label": short_label,
        "models": models,
        "slots": len(reviewers),
        "files": meta["changed_files_count"],
        "additions": meta["additions"],
        "deletions": meta["deletions"],
        "risk_signals": meta["risk_signals"],
        "reason": " · ".join(bits),
    }


_TICKET_TITLE_RE = re.compile(r"(?<![A-Za-z0-9-])([A-Z]{2,6}-\d{2,6})\b")
_TICKET_BRANCH_RE = re.compile(r"(?:^|[/_\-])([A-Za-z]{2,6}-\d{2,6})(?=$|[/_\-])")
_TICKET_EXCLUDE_PREFIXES = frozenset({
    "UTF", "ISO", "HTTP", "HTTPS", "TLS", "AES", "SHA", "RSA", "JWT", "API", "SDK",
    "CLI", "PR", "UI", "UX", "RN", "IOS", "MAC", "WIN", "CPU", "GPU", "RAM", "SQL",
    "CSS", "DOM", "URL", "URI", "DNS", "TCP", "UDP", "SSL", "SSH", "E2E", "A11Y",
    "I18N", "L10N", "GPT", "LLM", "NODE", "NPM", "PNG", "JPG", "SVG", "PDF", "CSV",
    "ON", "TO", "BY", "IN", "AT", "OF", "AS", "UP", "NO", "OR", "IF", "IS", "BE",
    "DO", "GO", "FOR", "AND", "THE", "NOT", "FROM", "WITH", "INTO", "OVER",
    "FIX", "FEAT", "DOCS", "TEST", "MAIN", "DEV", "VER", "REV",
})
_PR_REF_RE = re.compile(r"(?<![A-Za-z0-9/])#(\d{2,6})\b")
_HOTFIX_TITLE_RE = re.compile(r"(?i)\b(?:hotfix|backmerge|cherry-pick)\b|역머지|\[MASTER\]")
_HOTFIX_BRANCH_RE = re.compile(r"(?i)^(?:hotfix|backmerge|sync|release)/")
_CONV_DOCS_RE = re.compile(r"(?i)^(?:\[[^\]]+\]\s*)*docs?(?:\([^)]*\))?\s*:")
_CONV_FIX_RE = re.compile(r"(?i)^(?:\[[^\]]+\]\s*)*(?:fix|bugfix)(?:\([^)]*\))?\s*:")
_CONV_REFACTOR_RE = re.compile(r"(?i)^(?:\[[^\]]+\]\s*)*(?:refactor|perf|style)(?:\([^)]*\))?\s*:")
_CONV_CHORE_RE = re.compile(r"(?i)^(?:\[[^\]]+\]\s*)*(?:chore|ci|build|deps|test)(?:\([^)]*\))?\s*:")
_CONV_FEAT_RE = re.compile(r"(?i)^(?:\[[^\]]+\]\s*)*feat(?:ure)?(?:\([^)]*\))?\s*:")
_KO_FIX_RE = re.compile(r"회귀|버그|오류|무한\s*로딩|튀는\s*문제|크래시|누락|수정")
_KO_REFACTOR_RE = re.compile(r"리팩터|리팩토링|정리|제거|최적화|보완|개선")
_KO_FEAT_RE = re.compile(r"추가|신규|도입|이관|지원|구현")


def extract_pr_insights(
    *,
    title: str = "",
    head_ref: str = "",
    pr_number: int = 0,
    tier: str = "",
    profile_type: str = "",
    partial_review: bool = False,
    sync_human_check: bool = False,
    risk_signals: list[str] | None = None,
) -> dict:
    """0-LLM deterministic PR category, ticket IDs, related PRs, and risk bucket."""
    t = (title or "").strip()
    br = (head_ref or "").strip()
    br_low = br.lower()

    if sync_human_check or _HOTFIX_BRANCH_RE.match(br) or _HOTFIX_TITLE_RE.search(t):
        category = "hotfix"
    elif profile_type == "doc" or _CONV_DOCS_RE.match(t) or br_low.startswith("docs/"):
        category = "docs"
    elif _CONV_FIX_RE.match(t):
        category = "fix"
    elif _CONV_REFACTOR_RE.match(t):
        category = "refactor"
    elif _CONV_CHORE_RE.match(t):
        category = "chore"
    elif _CONV_FEAT_RE.match(t):
        category = "feat"
    elif br_low.startswith(("fix/", "bugfix/")):
        category = "fix"
    elif br_low.startswith(("refactor/", "perf/")):
        category = "refactor"
    elif br_low.startswith(("chore/", "ci/", "build/", "deps/")):
        category = "chore"
    elif _KO_FIX_RE.search(t):
        category = "fix"
    elif _KO_REFACTOR_RE.search(t):
        category = "refactor"
    elif br_low.startswith(("feat/", "feature/")) or _KO_FEAT_RE.search(t):
        category = "feat"
    else:
        category = "other"

    tickets: list[str] = []
    seen_t: set[str] = set()
    for m in _TICKET_TITLE_RE.finditer(t):
        tok = m.group(1).upper()
        prefix = tok.split("-", 1)[0]
        if prefix in _TICKET_EXCLUDE_PREFIXES or tok in seen_t:
            continue
        seen_t.add(tok)
        tickets.append(tok)
        if len(tickets) >= 3:
            break
    if len(tickets) < 3 and br:
        for m in _TICKET_BRANCH_RE.finditer(br):
            tok = m.group(1).upper()
            prefix = tok.split("-", 1)[0]
            if prefix in _TICKET_EXCLUDE_PREFIXES or tok in seen_t:
                continue
            seen_t.add(tok)
            tickets.append(tok)
            if len(tickets) >= 3:
                break

    related_prs: list[int] = []
    seen_p: set[int] = {int(pr_number or 0)}
    for m in _PR_REF_RE.finditer(t):
        num = int(m.group(1))
        if num not in seen_p:
            seen_p.add(num)
            related_prs.append(num)
            if len(related_prs) >= 3:
                break

    tier_l = (tier or "").strip().lower()
    rsigs = list(risk_signals or [])
    if tier_l in ("large_security", "security") or any("security" in s or "auth" in s for s in rsigs):
        risk = "security"
    elif partial_review or tier_l == "large":
        risk = "large"
    elif tier_l in ("light", "standard"):
        risk = "quick"
    else:
        risk = "normal"

    return {
        "category": category,
        "tickets": tickets,
        "primary_ticket": tickets[0] if tickets else "",
        "related_prs": related_prs,
        "risk": risk,
    }
