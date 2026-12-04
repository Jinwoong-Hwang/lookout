"""Conditional focused review for interaction and failure pathways."""
import re


_CODE_FILE = re.compile(
    r"\.(?:[cm]?[jt]sx?|py|rb|go|rs|java|kt|swift|vue|svelte)$"
)
_TEST_FILE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|fixtures?|snapshots?)/|"
    r"(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$|"
    r"_test\.go$|\.(?:test|spec)\.[^/]+$|\.snap$"
)
_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$")
_PATHWAY_SIGNAL = re.compile(
    r"\b(?:onPress|onClick|onSubmit|onRetry|onClose|onFocus|onBlur|"
    r"onMount|onUnmount|useEffect|useLayoutEffect|retry|resend|refresh|reconnect|"
    r"onFailure|onFailed|onError|catch|reject|throw|"
    r"navigate|router\.(?:push|replace)|addListener|removeListener|queue|flush|"
    r"enqueue|dequeue|worker|consume|setCallback|completionHandler)\b",
    re.IGNORECASE,
)
_ACTION_SIGNAL = re.compile(
    r"\b(?:[Ss]end|[Ss]ubmit)(?:[A-Z]\w*|_\w+|\b)"
)
_HANDLER_ACTION_SIGNAL = re.compile(
    r"\bhandle_?(?:press|click|submit|send|retry|resend|refresh|reconnect|"
    r"failure|failed|error|close|focus|blur)\w*\b",
    re.IGNORECASE,
)


def _is_production_code_header(line: str) -> bool:
    match = _DIFF_HEADER.match(line)
    if not match:
        return False
    new_path = match.group(2)
    return bool(_CODE_FILE.search(new_path) and not _TEST_FILE.search(new_path))


def should_run(diff: str) -> bool:
    """Return whether added code changes an interaction/failure pathway."""
    in_code_file = False
    for line in (diff or "").splitlines():
        if line.startswith("diff --git "):
            in_code_file = _is_production_code_header(line)
            continue
        if not in_code_file or not line.startswith(("+", "-")):
            continue
        if line.startswith(("+++", "---")):
            continue
        changed = line[1:]
        if changed.lstrip().startswith(("//", "#", "/*", "*", "<!--")):
            continue
        if (_PATHWAY_SIGNAL.search(changed) or _ACTION_SIGNAL.search(changed)
                or _HANDLER_ACTION_SIGNAL.search(changed)):
            return True
    return False


def _format_structured_item(item: dict) -> str:
    """Convert a structured dict item (e.g. evidence object) into a readable string."""
    file_part = str(item.get("file") or item.get("path") or "").strip()
    line_part = str(item.get("line") or item.get("lines") or "").strip()
    detail_part = ""
    for key in ("expression", "code", "snippet", "detail", "symbol", "text", "note"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            detail_part = val.strip()
            break
    if file_part:
        loc = f"{file_part}:{line_part}" if line_part else file_part
        return f"{loc} — {detail_part}" if detail_part else loc
    if detail_part:
        return detail_part
    parts = [f"{k}={v}" for k, v in item.items() if isinstance(v, (str, int, float)) and str(v).strip()]
    return ", ".join(parts)


def _normalize_str_list(value, *, split_arrows: bool = False) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if split_arrows:
            return [part.strip() for part in re.split(r"\s*(?:->|→)\s*", text) if part.strip()]
        return [text]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    out.append(text)
            elif isinstance(item, dict):
                text = _format_structured_item(item)
                if text:
                    out.append(text)
        return out
    return []


def _normalize_sink(row: dict, field: str) -> str | None:
    if field not in row:
        return None
    val = row[field]
    if val is None:
        return "none"
    if isinstance(val, str):
        return val.strip() or "none"
    if isinstance(val, list):
        items = _normalize_str_list(val)
        return ", ".join(items) if items else "none"
    return None


def _normalize_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


def validate_result(result: dict) -> dict:
    """Fail closed when the focused pass did not prove which paths it checked."""
    coverage = result.get("coverage") if isinstance(result, dict) else None
    if not isinstance(coverage, list) or not coverage:
        raise ValueError("pathway audit coverage must be a non-empty list")
    required_text = ("outcome", "entry_point", "trigger")
    sink_fields = ("success_sink", "failure_sink")
    normalized_coverage: list[dict] = []
    problems: list[str] = []

    for idx, row in enumerate(coverage):
        if not isinstance(row, dict):
            problems.append(f"row {idx}: not an object")
            continue
        bad_fields: list[str] = []
        norm_row = dict(row)

        for field in required_text:
            val = row.get(field)
            if isinstance(val, str) and val.strip():
                norm_row[field] = val.strip()
            else:
                bad_fields.append(field)

        for field in sink_fields:
            sink = _normalize_sink(row, field)
            if sink is not None:
                norm_row[field] = sink
            else:
                bad_fields.append(field)

        handler_chain = _normalize_str_list(row.get("handler_chain"), split_arrows=True)
        if handler_chain:
            norm_row["handler_chain"] = handler_chain
        else:
            bad_fields.append("handler_chain")

        evidence = _normalize_str_list(row.get("evidence"))
        if evidence:
            norm_row["evidence"] = evidence
        else:
            bad_fields.append("evidence")

        covered = _normalize_bool(row.get("covered_by_change"))
        if covered is not None:
            norm_row["covered_by_change"] = covered
        else:
            bad_fields.append("covered_by_change")

        if bad_fields:
            problems.append(f"row {idx}: {', '.join(bad_fields)}")
        else:
            normalized_coverage.append(norm_row)

    if problems:
        detail = "; ".join(problems[:3])
        if len(problems) > 3:
            detail += f"; +{len(problems) - 3} more"
        raise ValueError(f"pathway audit coverage rows are incomplete ({detail})")
    findings = result.get("findings", [])
    if not isinstance(findings, list):
        raise ValueError("pathway audit findings must be a list")
    return {**result, "coverage": normalized_coverage, "findings": findings}


def build_repair_prompt(previous_result: dict, error: str) -> str:
    """Build a focused schema-repair prompt for an almost-valid pathway audit JSON."""
    import json
    return (
        "Your previous pathway audit JSON failed schema validation.\n"
        f"Validation error: {error}\n\n"
        "Fix ONLY the invalid or missing fields in `coverage` using the actual code in the worktree, "
        "and return the complete JSON object with `coverage` and `findings`.\n"
        "Requirements for every `coverage` row:\n"
        "- `outcome`, `entry_point`, `trigger`, `success_sink`, `failure_sink`: non-empty strings "
        "(use \"none\" if a path genuinely has no failure or success sink; never omit or use null).\n"
        "- `handler_chain`: non-empty JSON array of non-empty strings.\n"
        "- `evidence`: non-empty JSON array of non-empty strings (\"file:line — expression\").\n"
        "- `covered_by_change`: JSON boolean (`true` or `false`).\n\n"
        "Previous JSON:\n"
        f"{json.dumps(previous_result, ensure_ascii=False)}\n\n"
        "Return JSON only."
    )


def _finding_key(finding: dict) -> tuple[str, str]:
    identity = (finding.get("rule") or finding.get("title") or "").strip()
    return str(finding.get("file") or ""), identity


def merge_findings(primary: list[dict], audit: list[dict], limit: int) -> list[dict]:
    """Dedupe both passes and retain the highest-impact findings within the cap."""
    def impact(finding):
        severity = {"high": 0, "medium": 1}.get(finding.get("severity"), 2)
        confidence = {"high": 0, "medium": 1}.get(finding.get("confidence"), 2)
        return severity, confidence

    unique: dict[tuple[str, str], tuple[int, dict]] = {}
    all_findings: list[dict] = list(primary or []) + list(audit or [])
    for index, finding in enumerate(all_findings):
        key = _finding_key(finding)
        current = unique.get(key)
        if current is None:
            unique[key] = (index, finding)
        elif impact(finding) < impact(current[1]):
            unique[key] = (current[0], finding)

    ordered = [finding for _, finding in sorted(
        unique.values(), key=lambda item: (*impact(item[1]), item[0])
    )]
    return ordered[:max(0, int(limit))]
