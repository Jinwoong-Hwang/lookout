"""Shared read-only repo file loader & server-verified code citation extractor.

Guarantees that code snippets and GitHub `#L` links shown in `finding_review` and
`comment_digest` (`pass_gap`) are extracted literally by the server from the exact
`head_sha` commit in the local repo cache mirror — never paraphrased or fabricated
by an LLM.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Callable
from urllib.parse import quote

from . import config, worktree

CFG = config.CFG

DEFAULT_FILE_BUDGET = 36000
DEFAULT_PER_FILE_LIMIT = 12000
DEFAULT_MAX_EXTRA_FILES = 3
DEFAULT_MAX_CITATIONS = 5
DEFAULT_MAX_SNIPPET_LINES = 6

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CAMEL_SYM_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9]{4,40}|use[A-Z][A-Za-z0-9]{3,35})(?![A-Za-z0-9_])"
)
_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:tsx?|jsx?|py|go|kt|java|swift|rb|rs|vue|svelte|css|scss|json|ya?ml))(?![A-Za-z0-9_.-])"
)
_TEST_SUFFIXES = (
    ".test.ts", ".test.tsx", ".test.js", ".test.jsx",
    ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx",
    ".snap",
)
_LINE_HINT_RE = re.compile(r"(?::|(?<![A-Za-z0-9])L)(\d{1,5})(?:\s*[-~]\s*L?(\d{1,5}))?|(\d{1,5})\s*행")


def _safe_rel_path(path: str | None) -> str:
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    if not p or "\x00" in p or "\n" in p or "\r" in p:
        return ""
    parts = p.split("/")
    if any(seg in ("", "..") for seg in parts):
        return ""
    return p


def _mirror_dir(repo: str) -> str:
    if not _REPO_RE.fullmatch(repo or ""):
        return ""
    return os.path.join(config.path(CFG["repo_cache_dir"]), worktree._slug(repo))


def _mirror_has_commit(mirror: str, head_sha: str) -> bool:
    if not mirror or not _SHA_RE.fullmatch(head_sha or ""):
        return False
    if not os.path.isdir(os.path.join(mirror, ".git")):
        return False
    chk = worktree._git(mirror, "cat-file", "-e", f"{head_sha}^{{commit}}", check=False, offline=True, timeout=5)
    return chk.returncode == 0


def read_file_lines(
    repo: str,
    head_sha: str,
    path: str,
    *,
    redact_fn: Callable[[str], str] | None = None,
) -> list[str] | None:
    """Strictly offline read of a single file's lines at `head_sha` from the local mirror."""
    rel = _safe_rel_path(path)
    if not rel:
        return None
    mirror = _mirror_dir(repo)
    if not _mirror_has_commit(mirror, head_sha):
        return None
    res = worktree._git(mirror, "show", f"{head_sha}:{rel}", check=False, offline=True, timeout=5)
    if res.returncode != 0 or res.stdout is None:
        return None
    raw = res.stdout
    if "\x00" in raw:
        return None
    if redact_fn is not None:
        raw = redact_fn(raw)
    return raw.splitlines()


def _pick_best_tree_hit(hits: list[str], primary_dirs: list[str]) -> str:
    if len(hits) == 1:
        return hits[0]
    if not hits or not primary_dirs:
        return ""
    # Prefer the unique file sharing the longest directory prefix with primary files
    scored: list[tuple[int, str]] = []
    for h in hits:
        h_parts = h.split("/")[:-1]
        best = 0
        for pd in primary_dirs:
            p_parts = pd.split("/")
            common = 0
            for a, b in zip(h_parts, p_parts):
                if a == b:
                    common += 1
                else:
                    break
            if common > best:
                best = common
        scored.append((best, h))
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored[0][0] >= 2 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return ""


def _slice_numbered_lines(lines: list[str], cap: int, hint_lines: list[int] | None = None) -> tuple[str, bool]:
    """Format 1-based numbered lines within `cap` chars, preserving windows around `hint_lines` when truncated."""
    full = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines, start=1))
    if len(full) <= cap:
        return full, False
    total = len(lines)
    valid_hints = sorted({ln for ln in (hint_lines or []) if 1 <= ln <= total})
    if not valid_hints:
        return full[:cap] + f"\n... (이하 생략, 총 {total}행)", True

    # Build merged [start, end] 1-based windows around hinted lines (+ head context)
    windows: list[list[int]] = [[1, min(total, 40)]]
    for h in valid_hints[:6]:
        windows.append([max(1, h - 25), min(total, h + 30)])
    windows.sort()
    merged: list[list[int]] = []
    for s, e in windows:
        if merged and s <= merged[-1][1] + 5:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    parts: list[str] = []
    used = 0
    prev_end = 0
    for s, e in merged:
        if s > prev_end + 1:
            sep = f"... ({prev_end + 1}~{s - 1}행 생략) ...\n"
            parts.append(sep)
            used += len(sep)
        for ln_no in range(s, e + 1):
            row = f"{ln_no}: {lines[ln_no - 1]}\n"
            if used + len(row) > cap:
                parts.append(f"... (예산 상한으로 이하 생략, 총 {total}행)")
                return "".join(parts).rstrip(), True
            parts.append(row)
            used += len(row)
        prev_end = e
    if prev_end < total:
        parts.append(f"... ({prev_end + 1}~{total}행 생략, 총 {total}행)")
    return "".join(parts).rstrip(), True


def load_repo_files(
    repo: str,
    head_sha: str,
    *,
    primary_paths: list[str] | tuple[str, ...] = (),
    mention_texts: list[str] | tuple[str, ...] = (),
    changed_files: list[str] | tuple[str, ...] = (),
    budget: int = DEFAULT_FILE_BUDGET,
    per_file_limit: int = DEFAULT_PER_FILE_LIMIT,
    max_extra_files: int = DEFAULT_MAX_EXTRA_FILES,
    redact_fn: Callable[[str], str] | None = None,
) -> dict:
    """Load numbered read-only source files at `head_sha` from the local mirror.

    Returns dict with keys:
      available, formatted_text, loaded_paths, missing_paths, lines_by_path, sha16
    """
    mirror = _mirror_dir(repo)
    norm_primary = []
    seen: set[str] = set()
    for p in primary_paths:
        rel = _safe_rel_path(p)
        if rel and rel not in seen:
            seen.add(rel)
            norm_primary.append(rel)

    if not _mirror_has_commit(mirror, head_sha):
        return {
            "available": False,
            "formatted_text": "",
            "loaded_paths": [],
            "missing_paths": list(norm_primary),
            "lines_by_path": {},
            "sha16": "none",
        }

    ordered_paths: list[str] = list(norm_primary)
    primary_dirs = [os.path.dirname(p) for p in norm_primary if "/" in p]
    norm_changed = [_safe_rel_path(p) for p in changed_files]
    norm_changed = [p for p in norm_changed if p]
    changed_set = set(norm_changed)

    joined_mentions = "\n".join(str(t or "") for t in mention_texts if t)
    hint_lines: list[int] = []
    for m in _LINE_HINT_RE.finditer(joined_mentions):
        for g in (m.group(1), m.group(3)):
            if g and g.isdigit():
                hint_lines.append(int(g))

    # Resolve explicit filenames and CamelCase/useHook symbols referenced in comments/context
    explicit_files: list[str] = []
    ef_seen: set[str] = set()
    for m in _FILENAME_RE.finditer(joined_mentions):
        cand_f = _safe_rel_path(m.group(1))
        if cand_f and cand_f.casefold() not in ef_seen:
            ef_seen.add(cand_f.casefold())
            explicit_files.append(cand_f)

    extra_syms: list[str] = []
    sym_seen: set[str] = set()
    for m in _CAMEL_SYM_RE.finditer(joined_mentions):
        sym = m.group(1)
        if sym.casefold() not in sym_seen:
            sym_seen.add(sym.casefold())
            extra_syms.append(sym)

    # First prioritize changed files mentioned directly
    for ef in explicit_files:
        if ef in changed_set and ef not in seen:
            seen.add(ef)
            ordered_paths.append(ef)

    # Then resolve up to `max_extra_files` non-diff files from the offline git tree
    if (explicit_files or extra_syms) and max_extra_files > 0:
        ls = worktree._git(mirror, "ls-tree", "-r", "--name-only", head_sha, check=False, offline=True, timeout=6)
        if ls.returncode == 0 and ls.stdout:
            tree_paths = [p.strip() for p in ls.stdout.splitlines() if p.strip()]
            tree_set = set(tree_paths)
            seen_basenames = {os.path.basename(p).casefold() for p in seen}
            seen_stems = {os.path.splitext(os.path.basename(p))[0].casefold() for p in seen}
            added_extra = 0
            for ef in explicit_files:
                if added_extra >= max_extra_files:
                    break
                if ef in seen:
                    continue
                if ef in tree_set:
                    seen.add(ef)
                    seen_basenames.add(os.path.basename(ef).casefold())
                    seen_stems.add(os.path.splitext(os.path.basename(ef))[0].casefold())
                    ordered_paths.append(ef)
                    added_extra += 1
                    continue
                bn_cf = os.path.basename(ef).casefold()
                if "/" not in ef and bn_cf in seen_basenames:
                    continue
                hits = [
                    tp for tp in tree_paths
                    if tp not in seen
                    and os.path.basename(tp).casefold() == bn_cf
                    and not tp.endswith(_TEST_SUFFIXES)
                ]
                pick = _pick_best_tree_hit(hits, primary_dirs)
                if pick:
                    seen.add(pick)
                    seen_basenames.add(bn_cf)
                    seen_stems.add(os.path.splitext(os.path.basename(pick))[0].casefold())
                    ordered_paths.append(pick)
                    added_extra += 1
            for sym in extra_syms:
                if added_extra >= max_extra_files:
                    break
                sym_cf = sym.casefold()
                if sym_cf in seen_stems:
                    continue
                hits = [
                    tp for tp in tree_paths
                    if tp not in seen
                    and os.path.splitext(os.path.basename(tp))[0].casefold() == sym_cf
                    and not tp.endswith(_TEST_SUFFIXES)
                ]
                pick = _pick_best_tree_hit(hits, primary_dirs)
                if pick:
                    seen.add(pick)
                    seen_basenames.add(os.path.basename(pick).casefold())
                    seen_stems.add(sym_cf)
                    ordered_paths.append(pick)
                    added_extra += 1

    # Finally include remaining changed files if budget allows
    for p in norm_changed:
        if p not in seen:
            seen.add(p)
            ordered_paths.append(p)

    blocks: list[str] = []
    loaded: list[str] = []
    missing: list[str] = []
    lines_by_path: dict[str, list[str]] = {}
    used = 0
    primary_set = set(norm_primary)

    for path in ordered_paths:
        if used >= budget - 400:
            if path in primary_set:
                missing.append(path)
            continue
        res = worktree._git(mirror, "show", f"{head_sha}:{path}", check=False, offline=True, timeout=5)
        if res.returncode != 0 or not res.stdout:
            if path in primary_set:
                missing.append(path)
            continue
        raw = res.stdout
        if "\x00" in raw:
            if path in primary_set:
                missing.append(path)
            continue
        if redact_fn is not None:
            raw = redact_fn(raw)
        lines = raw.splitlines()
        cap = min(per_file_limit, budget - used)
        snippet, _trunc = _slice_numbered_lines(lines, cap, hint_lines=hint_lines)
        header = f"=== FILE: {path} ({len(lines)} lines) ===\n"
        block = header + snippet + "\n"
        blocks.append(block)
        loaded.append(path)
        lines_by_path[path] = lines
        used += len(block)

    text = "\n".join(blocks).strip()
    sha16 = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else "none"
    return {
        "available": True,
        "formatted_text": text,
        "loaded_paths": loaded,
        "missing_paths": missing,
        "lines_by_path": lines_by_path,
        "sha16": sha16,
    }


def build_blob_url(repo: str, head_sha: str, path: str, start_line: int, end_line: int | None = None) -> str:
    """Build a canonical GitHub blob URL anchored to exact line numbers at `head_sha`."""
    if not _REPO_RE.fullmatch(repo or "") or not _SHA_RE.fullmatch(head_sha or ""):
        return ""
    rel = _safe_rel_path(path)
    if not rel or start_line < 1:
        return ""
    quoted = "/".join(quote(seg, safe="-_.~") for seg in rel.split("/"))
    anchor = f"L{int(start_line)}"
    if end_line is not None and int(end_line) > int(start_line):
        anchor += f"-L{int(end_line)}"
    return f"https://github.com/{repo}/blob/{head_sha}/{quoted}#{anchor}"


def verify_code_citations(
    raw_citations: object,
    *,
    repo: str,
    head_sha: str,
    lines_by_path: dict[str, list[str]] | None = None,
    allow_mirror_lookup: bool = False,
    max_citations: int = DEFAULT_MAX_CITATIONS,
    max_snippet_lines: int = DEFAULT_MAX_SNIPPET_LINES,
    redact_fn: Callable[[str], str] | None = None,
    sanitize_fn: Callable[[str, int], str] | None = None,
) -> tuple[list[dict], int]:
    """Validate LLM-submitted `{path, start_line, end_line, role}` against actual lines at `head_sha`.

    Extracts literal source code directly from the server (never trusts LLM-quoted text)
    and attaches canonical GitHub `blob/<head>/<path>#L...` links.
    Returns `(verified_citations, rejected_count)`.
    """
    if not isinstance(raw_citations, list):
        return [], 0
    cache: dict[str, list[str] | None] = dict(lines_by_path or {})
    verified: list[dict] = []
    seen_keys: set[tuple[str, int, int]] = set()
    rejected = 0

    for item in raw_citations:
        if len(verified) >= max_citations:
            break
        if not isinstance(item, dict):
            rejected += 1
            continue
        rel = _safe_rel_path(item.get("path"))
        if not rel:
            rejected += 1
            continue
        try:
            s_line = int(item.get("start_line") or item.get("line") or 0)
        except (TypeError, ValueError):
            rejected += 1
            continue
        raw_end = item.get("end_line")
        try:
            e_line = int(raw_end) if raw_end not in (None, "") else s_line
        except (TypeError, ValueError):
            e_line = s_line
        if s_line < 1:
            rejected += 1
            continue
        if e_line < s_line:
            e_line = s_line

        lines = cache.get(rel)
        if lines is None and rel not in cache and allow_mirror_lookup:
            lines = read_file_lines(repo, head_sha, rel, redact_fn=redact_fn)
            cache[rel] = lines
        if not lines or s_line > len(lines):
            rejected += 1
            continue

        clamped_end = min(len(lines), e_line, s_line + max_snippet_lines - 1)
        dedupe_key = (rel, s_line, clamped_end)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        snippet_rows: list[dict] = []
        for ln_no in range(s_line, clamped_end + 1):
            txt = str(lines[ln_no - 1])
            if redact_fn is not None:
                txt = redact_fn(txt)
            snippet_rows.append({"line": ln_no, "text": txt[:240]})
        snippet_text = "\n".join(f"{r['line']:>4} | {r['text']}" for r in snippet_rows)

        raw_role = str(item.get("role") or item.get("note") or "").strip()
        role = sanitize_fn(raw_role, 160) if sanitize_fn is not None else raw_role[:160]
        url = build_blob_url(repo, head_sha, rel, s_line, clamped_end)
        loc_label = f"{os.path.basename(rel)}:L{s_line}" + (f"-L{clamped_end}" if clamped_end > s_line else "")

        verified.append({
            "path": rel,
            "start_line": s_line,
            "end_line": clamped_end,
            "loc_label": loc_label,
            "role": role,
            "snippet": snippet_text,
            "lines": snippet_rows,
            "url": url,
            "provenance": "repo_verified",
            "verified": True,
        })

    return verified, rejected


def summarize_provenance(
    verified_citations: list[dict],
    *,
    unverified_checks: int = 0,
    has_comment_sources: bool = False,
) -> dict:
    """Compute a deterministic provenance summary badge for a finding review or pass-gap group."""
    code_n = len(verified_citations or [])
    if code_n > 0 and unverified_checks == 0:
        level = "code_verified"
        label = f"실제 코드 확인 ({code_n}건)"
    elif code_n > 0:
        level = "partial_code"
        label = f"코드 {code_n}건 · 미확인 {unverified_checks}건"
    elif has_comment_sources:
        level = "comment_only"
        label = "댓글 원문만 인용 (코드 미검증)"
    else:
        level = "unverified"
        label = "근거 미확인"
    return {
        "level": level,
        "label": label,
        "code_verified_count": code_n,
        "unverified_check_count": int(unverified_checks),
        "has_comment_sources": bool(has_comment_sources),
    }
