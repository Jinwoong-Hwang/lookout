"""PR diff 획득 + 예산 패킹 (reviewer/verifier 공용).

캐시 클론의 merge-base 기준 diff를 우선 사용한다. 리뷰에서는 파일 단위로,
하이브리드 검증·재판정에서는 대상 파일 위주로 패킹한다.
"""
import codecs
import hashlib
import json
import re

from . import db, ghclient, worktree
from .config import CFG

MAX_DIFF_CHARS = int(CFG.get("max_diff_chars", 120000))
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_INDEX_HEADER_RE = re.compile(r"^index ([0-9a-f]+)\.\.([0-9a-f]+)( \d+)?(\r?\n)", re.MULTILINE)
_DIFF_PATH_SEPARATOR = re.compile(r' (?="?b/)')
_TARGET_TRUNCATED = "\n# Diff 예산 초과로 이하 생략. 워크트리에서 직접 확인.\n"
FileHashAliases = dict[tuple[str, str], str]


def _git_path(path: str) -> str:
    """Decode Git's C-style quoting, including octal-escaped UTF-8 bytes."""
    if path.startswith('"') and path.endswith('"'):
        return codecs.escape_decode(path[1:-1].encode())[0].decode(errors="replace")
    return path


def _diff_header_path(line: str) -> str:
    paths = line.removeprefix("diff --git ").removesuffix("\n")
    # Git leaves spaces unquoted. For an unchanged path, the two halves match
    # after the prefixes even when the path itself contains a ' b/' segment.
    mid = len(paths) // 2
    old, new = paths[:mid], paths[mid + 1:]
    if old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]:
        return new[2:]
    sep = _DIFF_PATH_SEPARATOR.search(paths)
    return _git_path(paths[sep.end():]).removeprefix("b/") if sep else line.strip()


def split_by_file(diff: str):
    """유니파이드 diff를 `diff --git` 경계로 [(path, chunk, added, deleted)] 분해."""
    files, path, buf, added, deleted = [], None, [], 0, 0
    in_hunk = False  # 헤더의 ---/+++ 와 본문의 '---' 삭제 줄을 구분하려면 필요

    def flush():
        if buf:
            files.append((path, "".join(buf), added, deleted))

    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            flush()
            path = _diff_header_path(line)
            buf, added, deleted, in_hunk = [line], 0, 0, False
            continue
        buf.append(line)
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk:
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                deleted += 1
        elif line.startswith(("rename to ", "copy to ")):
            path = _git_path(line.rstrip("\n").split(" ", 2)[2])
        elif line.startswith("+++ ") and line[4:].strip() != "/dev/null":
            new = _git_path(line[4:].rstrip("\n").removesuffix("\t"))
            if new.startswith("b/"):
                path = new[2:]
    flush()
    return files


def pack(diff: str, budget: int = MAX_DIFF_CHARS, prefer=()):
    """(diff_text, manifest, omitted_count) — 파일 청크를 통째로 예산 안에 담는다.

    **추가 라인이 있는 파일(새 동작)** 에 예산을 먼저 주고, 삭제만 있는 파일은 남는
    예산으로 채운다. 대량 삭제 리팩터링에서 지워진 코드가 예산을 다 먹는 것을 막는다.

    `prefer` 로 지목한 파일은 예산과 무관하게 넣는다. 지적 하나를 판정하는 호출에서
    정작 그 지적이 가리키는 파일이 예산에 밀려 빠지면 아무 의미가 없다 — #10066 의
    useLinkImportPress.ts 는 청크가 13,115자라 8,000 예산이면 통째로 사라진다.
    """
    files = split_by_file(diff)
    if not files:
        return diff[:budget], "", 0
    prefer = {p for p in prefer if p}

    total_a = sum(f[2] for f in files)
    total_d = sum(f[3] for f in files)
    if len(diff) <= budget:
        return diff, (f"{len(files)} files changed, +{total_a} / -{total_d} "
                      f"— 전체 diff가 위에 포함됨."), 0

    order = sorted(range(len(files)),
                   key=lambda i: (files[i][0] not in prefer, files[i][2] == 0, i))
    kept, used = set(), 0
    for i in order:
        chunk = files[i][1]
        forced = files[i][0] in prefer
        if not forced and used + len(chunk) > budget:
            continue
        kept.add(i)
        if not forced:  # 지목 파일은 예산에서 빼지 않는다 — 곁들일 몫이 남아야 한다
            used += len(chunk)

    text = "".join(files[i][1] for i in range(len(files)) if i in kept)
    lines = [
        f"{len(files)} files changed, +{total_a} / -{total_d}. "
        f"**위 diff에는 {len(kept)}개 파일만 포함**됐다 (프롬프트 예산 초과). "
        f"`[미포함]` 파일은 diff가 없으니, 판단이 필요하면 워크트리에서 Read/Grep으로 직접 열 것.",
        "",
    ]
    for i, (path, _chunk, a, d) in enumerate(files):
        lines.append(f"{'[포함]  ' if i in kept else '[미포함]'} {path} (+{a}/-{d})")
    return text, "\n".join(lines), len(files) - len(kept)


def file_manifest(diff: str) -> str:
    """List every changed file and its counts in the original diff order."""
    files = [(path, a, d) for path, _, a, d in split_by_file(diff) if path]
    added = sum(a for _, a, _ in files)
    deleted = sum(d for _, _, d in files)
    summary = f"{len(files)} files changed, +{added} / -{deleted}"
    return "\n".join([summary, *(f"{path} (+{a}/-{d})" for path, a, d in files)])


def rename_sources(diff: str) -> dict[str, str | None]:
    """Map renamed destinations to their old paths, or None if the source is unavailable."""
    renames = {}
    if "\nrename " in diff:
        for path, chunk, _, _ in split_by_file(diff):
            if path and "\nrename " in chunk:
                source = re.search(r"^rename from (.+)$", chunk, re.MULTILINE)
                renames[path] = _git_path(source[1]) if source else None
    return renames


def _clip_target_diff(diff: str, budget: int) -> str:
    marker = _TARGET_TRUNCATED if budget >= len(_TARGET_TRUNCATED) else "\n# …\n"[:budget]
    return diff[:budget - len(marker)] + marker


def pack_target_file(
    raw_diff: str, target_file: str, *, budget: int = 12000,
    local_target_diff: str | None = None,
) -> tuple[str, bool]:
    """Pack one file and indicate whether that file's diff was cut."""
    if target_file:
        target = local_target_diff or filter_diff_by_files(raw_diff, {target_file})
        if target:
            if len(target) > budget:
                return _clip_target_diff(target, budget), True
            return target, False

    packed, _, _ = pack(raw_diff, budget, prefer=[target_file])
    # With only oversize chunks, pack can omit every file. Keep some PR context.
    return packed or (_clip_target_diff(raw_diff, budget) if raw_diff else ""), False


def merge_base_for_head(payload: dict, head: str, base_ref: str) -> str:
    if (head and isinstance(payload, dict) and payload.get("merge_base_head") == head
            and payload.get("merge_base_base_ref") == base_ref):
        return payload.get("merge_base_sha") or ""
    return ""


def fetch(c, card) -> str:
    """Return the raw diff before any prompt packing."""
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    diff_source = str(CFG.get("diff_source", "local_first")).strip().lower()
    if diff_source != "api_first":
        if head:
            current = db.get_card(c, card["key"])
            if not current or current["head_sha"] != head:
                current = card
            base_ref = current["base_sha"] or "HEAD"
            try:
                payload = json.loads(current["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            cached_mb = merge_base_for_head(payload, head, base_ref)
            try:
                diff, merge_base = worktree.local_diff_with_base(
                    repo, pr, head, base_ref, cached_merge_base=cached_mb)
            except Exception as exc:
                db.log_event(c, "diff_api_fallback", card["key"],
                             {"head": head, "base": base_ref, "error": type(exc).__name__})
            else:
                if merge_base != cached_mb:
                    db.merge_payload(c, card["id"],
                                     {"merge_base_sha": merge_base, "merge_base_head": head,
                                      "merge_base_base_ref": base_ref})
                    db.log_event(c, "diff_local_primary", card["key"],
                                 {"head": head, "base": base_ref, "merge_base": merge_base,
                                  "chars": len(diff)})
                return diff
        else:
            db.log_event(c, "diff_api_fallback", card["key"], {"reason": "missing_head"})

    try:
        return ghclient.pr_diff(repo, pr)
    except ghclient.DiffTooLarge:
        base_ref = card["base_sha"] or "HEAD"
        diff = worktree.local_diff(repo, pr, head, base_ref)
        db.log_event(c, "diff_local_fallback", card["key"],
                     {"base": base_ref, "chars": len(diff)})
        return diff


def pack_logged(c, card, diff: str, budget: int = MAX_DIFF_CHARS):
    """(packed_diff, manifest) — 절삭이 일어나면 이벤트로 남긴다."""
    packed, manifest, omitted = pack(diff, budget)
    if omitted:
        db.log_event(c, "diff_truncated", card["key"],
                     {"omitted_files": omitted, "total_chars": len(diff), "budget": budget})
    return packed, manifest


def collect(c, card, budget: int = MAX_DIFF_CHARS):
    """(packed_diff, manifest) — fetch + pack 한 번에."""
    return pack_logged(c, card, fetch(c, card), budget)


def file_diff_hashes(diff: str) -> dict[str, str]:
    """Hash the complete file patch excluding Git's source-dependent index header."""
    return {path: _diff_hash(_INDEX_HEADER_RE.sub("", chunk))
            for path, chunk, _, _ in split_by_file(diff or "") if path}


def _diff_hash(chunk: str) -> str:
    return hashlib.sha256(chunk.encode("utf-8")).hexdigest()


def _legacy_path(chunk: str) -> str:
    header = chunk.partition("\n")[0]
    return header.split(" b/", 1)[-1].strip()


def legacy_file_diff_hashes(diff: str) -> dict[str, str]:
    """The pre-normalization path keys and hashes of the original patch bytes."""
    return {_legacy_path(chunk): _diff_hash(chunk)
            for path, chunk, _, _ in split_by_file(diff or "") if path}


def legacy_file_hash_aliases(diff: str) -> FileHashAliases:
    """Map provable legacy (path, hash) pairs onto their canonical file paths."""
    aliases: FileHashAliases = {}
    for path, chunk, _, _ in split_by_file(diff or ""):
        if not path:
            continue
        legacy_path = _legacy_path(chunk)
        digests = {_diff_hash(chunk)}
        index = _INDEX_HEADER_RE.search(chunk)
        if index:
            old, new, mode, newline = index.groups()
            prefix, suffix = chunk[:index.start()], chunk[index.end():]
            for width in range(7, min(len(old), len(new)) + 1):
                if width == len(old) == len(new):
                    continue  # Already covered by the raw chunk hash.
                header = f"index {old[:width]}..{new[:width]}{mode or ''}{newline}"
                digests.add(_diff_hash(prefix + header + suffix))
        for digest in digests:
            aliases[path, digest] = path
            aliases[legacy_path, digest] = path
    return aliases


def file_hash_matches(
    path: str, stored: str | None, current_hashes: dict[str, str],
    legacy_aliases: FileHashAliases,
) -> bool:
    return isinstance(stored, str) and (
        stored == current_hashes.get(path) or legacy_aliases.get((path, stored)) == path
    )


def normalize_stored_file_hashes(
    stored: dict[str, str], current_hashes: dict[str, str], legacy_aliases: FileHashAliases,
) -> dict[str, str]:
    """Upgrade only entries whose legacy bytes match the current patch."""
    normalized = dict(stored)
    for path, digest in stored.items():
        if not isinstance(digest, str):
            continue
        canonical = legacy_aliases.get((path, digest))
        if canonical:
            normalized.pop(path, None)
            normalized[canonical] = current_hashes[canonical]
    return normalized


def changed_files_by_hash(
    current_hashes: dict[str, str],
    previous_hashes: dict[str, str] | None,
    legacy_aliases: FileHashAliases | None = None,
) -> list[str]:
    """Files whose diff chunk hash is new or changed vs the previous completed turn.

    Unifies Update branch, rebase, force-push, and pure rebase under a single deterministic rule:
    a pure rebase with identical per-file diff chunks yields an empty list.
    """
    if not previous_hashes:
        return list(current_hashes.keys())
    if legacy_aliases:
        previous_hashes = normalize_stored_file_hashes(previous_hashes, current_hashes, legacy_aliases)
    return [p for p, h in current_hashes.items() if previous_hashes.get(p) != h]


def filter_diff_by_files(diff: str, allowed_files: set[str]) -> str:
    """Keep only unified diff chunks belonging to `allowed_files`."""
    if not allowed_files:
        return ""
    return "".join(chunk for path, chunk, _a, _d in split_by_file(diff or "") if path in allowed_files)


def hunk_line_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """Parse unified diff hunks into inclusive new-file line ranges {path: [(start, end), ...]}."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    for path, chunk, _a, _d in split_by_file(diff or ""):
        if not path:
            continue
        file_ranges: list[tuple[int, int]] = []
        for line in chunk.splitlines():
            m = _HUNK_RE.match(line)
            if not m:
                continue
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count == 0:
                file_ranges.append((start, start))
            else:
                file_ranges.append((start, start + count - 1))
        ranges[path] = file_ranges
    return ranges


def _trim_doc_context(chunk: str) -> str:
    """Trim only outer context of complete unified hunks, preserving changed line numbers."""
    parts = re.split(r"(?m)(?=^@@ -)", chunk)
    result = [parts[0]]
    for hunk in parts[1:]:
        header, _, body = hunk.partition("\n")
        m = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", header)
        lines = body.splitlines(keepends=True)
        if not m or not lines or any(line[0] not in " +-" for line in lines):
            return chunk
        first = next((i for i, line in enumerate(lines) if line[0] != " "), len(lines))
        if first == len(lines):
            return chunk
        last = len(lines)
        while lines[last - 1].startswith(" "):
            last -= 1
        ranges = []
        for sign, pos in (("-", 1), ("+", 3)):
            count = int(m[pos + 1] or 1)
            if count != sum(line[0] in (" ", sign) for line in lines):
                return chunk
            size = count - first - (len(lines) - last)
            start = int(m[pos]) + first - int(size == 0 and count > 0)
            ranges.append(f"{sign}{start},{size}")
        result.append(f"@@ {' '.join(ranges)} @@\n")
        result.extend(lines[first:last])
    return "".join(result)


def pack_ordered(
    diff: str,
    budget: int = MAX_DIFF_CHARS,
    *,
    ordered_files: list[str] | None = None,
    compact_docs: set[str] | None = None,
    prefer=(),
) -> tuple[str, str, list[str], list[str]]:
    """Pack diff chunks in explicit priority order.

    Returns (packed_diff, manifest, included_files, omitted_files).
    """
    files = split_by_file(diff or "")
    if not files:
        return (diff or "")[:budget], "", [], []
    prefer_set = {p for p in prefer if p}
    rank = {p: idx for idx, p in enumerate(ordered_files or [])}
    fallback_rank = len(rank)

    total_a = sum(f[2] for f in files)
    total_d = sum(f[3] for f in files)
    if len(diff) <= budget:
        all_paths = [f[0] for f in files if f[0]]
        manifest = f"{len(files)} files changed, +{total_a} / -{total_d} — 전체 diff가 위에 포함됨."
        return diff, manifest, all_paths, []

    order = sorted(
        range(len(files)),
        key=lambda i: (
            files[i][0] not in prefer_set,
            rank.get(files[i][0], fallback_rank),
            files[i][2] == 0,
            i,
        ),
    )
    kept, used = set(), 0
    for i in order:
        chunk = files[i][1]
        forced = files[i][0] in prefer_set
        if not forced and used + len(chunk) > budget and compact_docs and files[i][0] in compact_docs:
            compact = _trim_doc_context(chunk)
            if len(compact) < len(chunk):
                path, _, adds, dels = files[i]
                files[i] = (path, compact, adds, dels)
                chunk = compact
        if not forced and used + len(chunk) > budget:
            continue
        kept.add(i)
        if not forced:
            used += len(chunk)

    text = "".join(files[i][1] for i in range(len(files)) if i in kept)
    included = [files[i][0] for i in range(len(files)) if i in kept and files[i][0]]
    omitted = [files[i][0] for i in range(len(files)) if i not in kept and files[i][0]]
    if not omitted:
        return text, f"{len(files)} files changed, +{total_a} / -{total_d} — 문서 주변 문맥만 축소.", included, []
    lines = [
        f"{len(files)} files changed, +{total_a} / -{total_d}. "
        f"**위 diff에는 {len(included)}개 파일만 포함**됐다 (프롬프트 예산 초과). "
        f"`[미포함]` 파일은 diff가 없으니, 판단이 필요하면 워크트리에서 Read/Grep으로 직접 열 것.",
        "",
    ]
    for i, (path, _chunk, a, d) in enumerate(files):
        lines.append(f"{'[포함]  ' if i in kept else '[미포함]'} {path} (+{a}/-{d})")
    return text, "\n".join(lines), included, omitted
