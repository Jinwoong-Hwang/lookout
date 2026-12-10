"""Detached git worktrees for read-only review (ADR-009).

One blob-filtered local clone per repo (repos/<owner>__<repo>) shares its object
store across worktrees. PR head (incl. forks) is fetched via refs/pull/<n>/head.
The worktree is detached and NEVER pushed; target code is read-only.
"""
import base64
import hashlib
import os
import re
import shutil
import subprocess
import threading

from . import config

CFG = config.CFG
GH = config.resolve_bin(CFG["gh_bin"])
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9._-]+")

# 같은 repo의 git 작업(fetch/worktree add·remove/clone)을 직렬화 — 동시 리뷰 시
# index.lock 등 충돌 방지. 다른 repo끼리는 별도 락이라 병렬 유지. (RLock = 재진입)
_repo_locks = {}
_locks_guard = threading.Lock()


def _repo_lock(repo: str) -> "threading.RLock":
    with _locks_guard:
        return _repo_locks.setdefault(repo, threading.RLock())


def _slug(repo: str) -> str:
    return repo.replace("/", "__")


def kill_review_process(repo: str, pr: int, head_sha: str | None = None):
    """이 PR의 진행 중 리뷰(claude/codex/agy) 프로세스를 강제 종료.
    워커는 worktree(`<slug>__pr<pr>__<head[:8]>…`)를 --add-dir/-C 로 넘기므로 그 경로로 매칭.
    `head_sha`가 주어지면 해당 구 커밋 head의 프로세스만 종료해 새 커밋 리뷰를 건드리지 않는다."""
    head_prefix = (head_sha or "").strip()[:8]
    if head_prefix:
        pattern = f"{_slug(repo)}__pr{pr}__{head_prefix}"
    else:
        pattern = f"{_slug(repo)}__pr{pr}__"
    subprocess.run(["pkill", "-f", pattern], capture_output=True)


def _git_env():
    env = config.subprocess_env()
    env["LC_ALL"] = "C"
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
    if token:
        # Launchd cannot answer GitHub credential prompts. Feed git the same
        # token gh uses, without depending on global credential-helper state.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.setdefault("GIT_CONFIG_COUNT", "1")
        env.setdefault("GIT_CONFIG_KEY_0", "http.https://github.com/.extraheader")
        env.setdefault("GIT_CONFIG_VALUE_0", f"AUTHORIZATION: basic {basic}")
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _git(repo_dir, *args, check=True, timeout=600, offline=False):
    env = _git_env()
    if offline:
        # The cache is a partial clone. Even cat-file or diff can fetch a missing object.
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    proc = subprocess.run(["git", "-C", repo_dir, *args],
                          capture_output=True, text=True, timeout=timeout,
                          env=env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:300]}")
    return proc


def ensure_clone(repo: str) -> str:
    base = config.path(CFG["repo_cache_dir"])
    os.makedirs(base, exist_ok=True)
    repo_dir = os.path.join(base, _slug(repo))
    with _repo_lock(repo):
        if not os.path.isdir(os.path.join(repo_dir, ".git")):
            # gh handles auth; blob:none keeps the clone small
            proc = subprocess.run(
                [GH, "repo", "clone", repo, repo_dir, "--", "--filter=blob:none"],
                capture_output=True, text=True, timeout=900,
                env=config.subprocess_env(),
            )
            if proc.returncode != 0:
                raise RuntimeError(f"clone {repo} failed: {proc.stderr.strip()[:300]}")
    return repo_dir


def worktree_path_for(
    repo: str,
    pr: int,
    head_sha: str,
    *,
    attempt_id: str = "",
    slot: str = "",
) -> str:
    """Build deterministic worktree path; isolated per (attempt_id, slot) when provided.

    Always preserves `<slug>__pr<pr>__` prefix so `kill_review_process` still matches every slot.
    """
    wt_base = config.path(CFG["worktree_dir"])
    if not attempt_id and not slot:
        return os.path.join(wt_base, f"{_slug(repo)}__pr{pr}__{head_sha[:10]}")
    att_hash = hashlib.sha1((attempt_id or "default").encode("utf-8")).hexdigest()[:8]
    safe_slot = _SAFE_TAG_RE.sub("-", (slot or "main").strip()).strip("-")[:32] or "main"
    return os.path.join(wt_base, f"{_slug(repo)}__pr{pr}__{head_sha[:8]}__{att_hash}__{safe_slot}")


def sanitize_worktree(wt: str, engine: str = ""):
    """Remove runner-breaking / prompt-injection files from a disposable detached worktree."""
    # mise.toml이 있으면 codex/claude 실행 시 mise가 'untrusted'로 막음(rc=1).
    # 일회용 detached 트리라 제거해도 무해(diff는 프롬프트에 그대로 있음).
    for f in ("mise.toml", ".mise.toml", "mise/config.toml", ".config/mise/config.toml"):
        p = os.path.join(wt, f)
        if os.path.isfile(p) or os.path.islink(p):
            try:
                os.remove(p)
            except OSError:
                pass
    # agy는 워크스페이스의 GEMINI.md/AGENTS.md/.agents/.gemini를 항상 시스템 규칙으로
    # 로드한다. PR 작성자가 넣은 지시가 주입되지 않도록 agy 카드에서만 일회용 트리에서
    # 제거한다(변경 내용 자체는 diff로 프롬프트에 포함되어 리뷰 가능).
    if engine == "agy":
        for f in ("GEMINI.md", "AGENTS.md"):
            p = os.path.join(wt, f)
            if os.path.isfile(p) or os.path.islink(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        for d in (".agents", ".gemini"):
            p = os.path.join(wt, d)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.islink(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def make_worktree(
    repo: str,
    pr: int,
    head_sha: str,
    engine: str = "",
    *,
    attempt_id: str = "",
    slot: str = "",
) -> str:
    repo_dir = ensure_clone(repo)
    wt = worktree_path_for(repo, pr, head_sha, attempt_id=attempt_id, slot=slot)
    os.makedirs(os.path.dirname(wt), exist_ok=True)
    # 같은 repo의 fetch/worktree add는 직렬화 (다른 repo는 병렬)
    with _repo_lock(repo):
        _git(repo_dir, "fetch", "--quiet", "origin", f"pull/{pr}/head")
        if os.path.isdir(wt):
            _git(repo_dir, "worktree", "remove", "--force", wt, check=False)
        _git(repo_dir, "worktree", "add", "--detach", "--force", wt, head_sha)
    sanitize_worktree(wt, engine)
    return wt


def _parse_name_status_z(raw: str) -> set[str]:
    """Parse `git diff --name-status -z -M` output into a set of UTF-8 paths (both old/new on renames)."""
    tokens = [t for t in (raw or "").split("\0") if t != ""]
    paths: set[str] = set()
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if status and status[0] in ("R", "C"):
            if i < len(tokens):
                paths.add(tokens[i])
                i += 1
            if i < len(tokens):
                paths.add(tokens[i])
                i += 1
        else:
            if i < len(tokens):
                paths.add(tokens[i])
                i += 1
    return paths


def changed_files_between(repo: str, a: str, b: str):
    """a..b 사이에 바뀐 파일 집합. 모르면 None — 호출부는 None 을 '건너뛰지 말라'로 읽는다.

    force-push 나 gc 로 옛 sha 가 로컬에 없을 수 있어서, 실패를 '변경 없음'으로
    오해하면 판정을 영영 건너뛰게 된다.
    `-c core.quotepath=false --name-status -z -M`으로 한글/비ASCII 경로 octal-quoting을 방지하고
    rename 이전·이후 경로를 모두 포함한다.
    """
    if not a or not b or a == b:
        return None
    try:
        repo_dir = ensure_clone(repo)
        with _repo_lock(repo):
            proc = _git(
                repo_dir, "-c", "core.quotepath=false",
                "diff", "--name-status", "-z", "-M", f"{a}..{b}",
                check=False,
            )
    except Exception:  # noqa: BLE001 - 알 수 없으면 건너뛰지 않는다
        return None
    if proc.returncode != 0:
        return None
    return _parse_name_status_z(proc.stdout or "")


def changed_hunks_between(repo: str, a: str, b: str) -> dict[str, list[tuple[int, int]]] | None:
    """Compute exact new-side changed hunk line ranges between commit `a` and `b` via `git diff -U0`.

    Returns `{path: [(start, end), ...]}` on success (`{}` if `a == b`), or `None` if either
    commit is missing/unreachable so callers fail safe (disable R5 rather than over-demoting).
    """
    if not a or not b:
        return None
    if a == b:
        return {}
    try:
        from . import prdiff
        repo_dir = ensure_clone(repo)
        with _repo_lock(repo):
            proc = _git(repo_dir, "diff", "-U0", f"{a}..{b}", check=False)
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0:
        return None
    return prdiff.hunk_line_ranges(proc.stdout or "")


def _diff_args(merge_base_sha: str, head_sha: str, context_lines: int) -> tuple[str, ...]:
    return ("diff", "--no-ext-diff", "--no-textconv", "--no-color",
            "--src-prefix=a/", "--dst-prefix=b/", "--full-index", f"-U{context_lines}",
            merge_base_sha, head_sha, "--")


def local_diff_with_base(
    repo: str, pr: int, head_sha: str, base_ref: str, *,
    cached_merge_base: str = "", context_lines: int = 3,
) -> tuple[str, str]:
    """Return the merge-base-to-head diff and the merge base used to compute it."""
    repo_dir = os.path.join(config.path(CFG["repo_cache_dir"]), _slug(repo))
    if head_sha and cached_merge_base and os.path.exists(os.path.join(repo_dir, ".git")):
        with _repo_lock(repo):
            if all(_git(repo_dir, "cat-file", "-e", f"{sha}^{{commit}}",
                        check=False, offline=True).returncode == 0
                   for sha in (head_sha, cached_merge_base)):
                args = _diff_args(cached_merge_base, head_sha, context_lines)
                diff = _git(repo_dir, *args, check=False, timeout=900, offline=True)
                if diff.returncode == 0:
                    return diff.stdout, cached_merge_base
                # A partial clone can have both commits but lack their blobs.
                # The normal local path below allows Git to hydrate those objects.

    repo_dir = ensure_clone(repo)
    tmp_ref = f"refs/lookout/base/pr{pr}"
    with _repo_lock(repo):
        try:
            _git(repo_dir, "fetch", "--quiet", "origin", f"pull/{pr}/head")
            fetched = _git(repo_dir, "fetch", "--quiet", "origin",
                           f"+{base_ref}:{tmp_ref}", check=False)
            base = tmp_ref
            if fetched.returncode != 0:
                if "couldn't find remote ref" not in fetched.stderr:
                    raise RuntimeError(f"git fetch {base_ref} failed: {fetched.stderr.strip()[:300]}")
                _git(repo_dir, "remote", "set-head", "origin", "--auto", check=False)
                base = "origin/HEAD"
            mb = _git(repo_dir, "merge-base", base, head_sha).stdout.strip()
            return _git(repo_dir, *_diff_args(mb, head_sha, context_lines), timeout=900).stdout, mb
        finally:
            _git(repo_dir, "update-ref", "-d", tmp_ref, check=False)


def local_diff(repo: str, pr: int, head_sha: str, base_ref: str) -> str:
    """Three-dot diff for callers that only need the diff text."""
    diff, _ = local_diff_with_base(repo, pr, head_sha, base_ref)
    return diff


def local_file_diff(
    repo: str, merge_base_sha: str, head_sha: str, path: str, *,
    context_lines: int = 8, old_path: str = "",
) -> str | None:
    """Read the target patch from cached objects, including both paths for a rename."""
    repo_dir = os.path.join(config.path(CFG["repo_cache_dir"]), _slug(repo))
    if not (merge_base_sha and head_sha and path and os.path.exists(os.path.join(repo_dir, ".git"))):
        return None
    args = _diff_args(merge_base_sha, head_sha, context_lines)
    paths = (old_path, path) if old_path else (path,)
    if old_path:
        args = ("diff", "-M", *args[1:])
    try:
        with _repo_lock(repo):
            diff = _git(repo_dir, "--literal-pathspecs", *args, *paths,
                        check=False, offline=True)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if diff.returncode != 0 or (old_path and "\nrename from " not in diff.stdout):
        return None
    return diff.stdout


def remove_worktree(repo: str, wt: str):
    repo_dir = os.path.join(config.path(CFG["repo_cache_dir"]), _slug(repo))
    with _repo_lock(repo):
        _git(repo_dir, "worktree", "remove", "--force", wt, check=False)


def gc_worktrees():
    """Prune stale worktree registrations across all cached repos."""
    base = config.path(CFG["repo_cache_dir"])
    if not os.path.isdir(base):
        return
    for slug in os.listdir(base):
        rd = os.path.join(base, slug)
        if os.path.isdir(os.path.join(rd, ".git")):
            _git(rd, "worktree", "prune", check=False)


def gc_repos():
    """캐시 repo의 누적 객체 회수 (제거된 워크트리의 옛 PR-head 객체 등).

    안전성: ① per-repo 락으로 진행 중 fetch/worktree-add와 직렬화,
    ② git gc는 모든 워크트리 HEAD를 루트로 보존하므로 진행 중 리뷰가 체크아웃한
    head_sha 객체는 prune 대상이 아님. worktree prune 먼저 → 제거된 트리 등록을
    정리해 그 객체가 회수 가능해진 뒤 gc."""
    base = config.path(CFG["repo_cache_dir"])
    if not os.path.isdir(base):
        return
    for slug in os.listdir(base):
        rd = os.path.join(base, slug)
        if not os.path.isdir(os.path.join(rd, ".git")):
            continue
        repo = slug.replace("__", "/")  # make_worktree와 동일한 락 키
        with _repo_lock(repo):
            _git(rd, "worktree", "prune", check=False)
            # 진행 중 리뷰의 워크트리가 남아있으면 이번 주기는 건너뜀(다음에 회수).
            # 같은 프로세스 밖의 리뷰 fetch와도 충돌하지 않도록 하는 안전장치.
            wl = _git(rd, "worktree", "list", "--porcelain", check=False)
            if wl.stdout.count("worktree ") > 1:
                continue
            _git(rd, "gc", "--prune=now", "--quiet", check=False, timeout=1200)
