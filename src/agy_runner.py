"""Headless `agy` (Google Antigravity CLI) invocations for LLM review stages.

Read-only by construction: `--sandbox` isolates shell commands inside the OS
sandbox (no network, no writes/reads outside the worktree), while session-only
`--settings` locks `agentMode="plan"`, `toolPermission="request-review"`, and
`allowNonWorkspaceAccess=false` so user settings (`always-proceed` etc.) cannot
weaken isolation. `read_file` is scoped to the canonical worktree path (no globs,
which `--sandbox` rejects), `allow` contains only pure stdout commands with no
exec/file-write flags, and sensitive env vars (`GH_TOKEN`, `GITHUB_TOKEN`, etc.)
are stripped from the subprocess environment (ADR-001, ADR-009).

Prompts are sent over stdin as NDJSON (`--input-format stream-json`) so large
120KB+ PR diffs never hit OS `ARG_MAX` limits or non-TTY stdin hangs.
"""
import json
import os
import subprocess

from . import config

CFG = config.CFG
AGY = config.resolve_bin(CFG.get("agy_bin") or "agy")
MODEL = CFG.get("agy_model")    # None -> agy default
EFFORT = CFG.get("agy_effort")  # low|medium|high|xhigh|max, None -> agy default
RUN_TIMEOUT = int(CFG.get("agy_timeout") or 600)

# agy는 모델에 별도 Grep/Glob 도구 대신 read_file + run_command를 노출하고,
# command(...) 규칙은 토큰 프리픽스 매칭을 사용한다(파이프된 각 명령도 개별 검사,
# `>` 리다이렉션은 별도 차단). 임의 실행·파일 쓰기 옵션이 없는 순수 stdout 명령만
# allow하고, 위험 옵션이 있거나 모델이 검증용으로 시도할 수 있는 명령은 명시적
# deny로 두어 ask에 의한 턴 중단 대신 TOOL_ERROR를 받고 폴백하게 한다.
READONLY_COMMAND_ALLOW = (
    "command(grep)",
    "command(ls)",
    "command(git ls-files)",
    "command(head)",
    "command(tail)",
    "command(wc)",
    "command(cat)",
    "command(cut)",
    "command(tr)",
    "command(nl)",
    "command(stat)",
    "command(pwd)",
)
READONLY_DENY = (
    "write_file(*)",
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
    # DoS 방지: tail -f / -F / --follow 무한 대기 차단
    "command(tail -f)",
    "command(tail -F)",
    "command(tail --follow)",
    # 위험 옵션이 있는 탐색·유틸·git 명령 (명시적 deny → TOOL_ERROR 후 grep/git ls-files로 폴백)
    "command(rg)",
    "command(fd)",
    "command(ag)",
    "command(egrep)",
    "command(fgrep)",
    "command(find)",
    "command(file)",
    "command(sort)",
    "command(uniq)",
    "command(tree)",
    "command(sed)",
    "command(awk)",
    "command(bat)",
    "command(less)",
    "command(more)",
    "command(readlink)",
    "command(realpath)",
    "command(true)",
    "command(false)",
    "command(git -C)",
    "command(git grep)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
    "command(git rev-parse)",
    "command(git cat-file)",
    "command(git merge-base)",
    "command(git check-ignore)",
    "command(git status)",
    "command(git blame)",
    "command(git branch)",
    # 인터프리터·쉘·테스트 러너·변경/네트워크/기타 명령 (ask로 빠지면 헤드리스 턴이
    # 중단되므로 명시적 deny로 돌려 정적 코드 리뷰로 계속 진행하게 한다)
    "command(sh)",
    "command(bash)",
    "command(zsh)",
    "command(python)",
    "command(python3)",
    "command(node)",
    "command(bun)",
    "command(deno)",
    "command(ruby)",
    "command(perl)",
    "command(npm)",
    "command(npx)",
    "command(pnpm)",
    "command(yarn)",
    "command(pytest)",
    "command(jest)",
    "command(vitest)",
    "command(tsc)",
    "command(eslint)",
    "command(make)",
    "command(go)",
    "command(cargo)",
    "command(swift)",
    "command(cd)",
    "command(echo)",
    "command(printf)",
    "command(basename)",
    "command(dirname)",
    "command(jq)",
    "command(xargs)",
    "command(diff)",
    "command(env)",
    "command(which)",
    "command(test)",
    "command([)",
    "command(tee)",
    "command(dd)",
    "command(chmod)",
    "command(chown)",
    "command(ln)",
    "command(rmdir)",
    "command(curl)",
    "command(wget)",
    "command(gh)",
    "command(rm)",
    "command(mv)",
    "command(cp)",
    "command(touch)",
    "command(mkdir)",
    "command(open)",
    "command(osascript)",
    "command(pbcopy)",
    "command(pbpaste)",
)

_INVALID_PATH_CHARS = frozenset("*?[]()\n\r")

# agy는 gh/GitHub·Slack·타 LLM 시크릿을 쓸 일이 없다. 쉘 변수 확장으로
# GH_TOKEN 등이 PR 댓글에 유출되지 않도록 최소 환경변수만 전달한다.
_ENV_ALLOW = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM", "LANG",
    "MISE_TRUSTED_CONFIG_PATHS",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
))


def _subprocess_env() -> dict:
    full = config.subprocess_env()
    return {
        k: v for k, v in full.items()
        if k in _ENV_ALLOW or k.startswith("LC_")
    }


def _worktree_git_read_dirs(wt_real: str) -> list[str]:
    """Return read-only git metadata dirs for a linked git worktree, if any.

    A linked worktree's `.git` is a regular file containing `gitdir: <path>`
    pointing outside the worktree (e.g. `<repo_cache>/<slug>/.git/worktrees/<wt>`),
    and `<gitdir>/commondir` points to the shared `.git` directory. Granting
    read-only access to those git metadata directories lets `git ls-files` work
    inside `--sandbox` without exposing the parent working tree.
    """
    dot_git = os.path.join(wt_real, ".git")
    if not os.path.isfile(dot_git) or os.path.islink(dot_git):
        return []
    try:
        with open(dot_git, encoding="utf-8") as f:
            first = f.readline().strip()
    except OSError:
        return []
    if not first.startswith("gitdir:"):
        return []
    raw_gitdir = first.split("gitdir:", 1)[1].strip()
    if not raw_gitdir:
        return []
    gitdir = os.path.realpath(
        raw_gitdir if os.path.isabs(raw_gitdir) else os.path.join(wt_real, raw_gitdir)
    )
    if not os.path.isdir(gitdir) or not os.path.isfile(os.path.join(gitdir, "HEAD")):
        return []
    dirs = [gitdir]
    commondir_file = os.path.join(gitdir, "commondir")
    if os.path.isfile(commondir_file) and not os.path.islink(commondir_file):
        try:
            with open(commondir_file, encoding="utf-8") as f:
                rel_common = f.readline().strip()
        except OSError:
            rel_common = ""
        if rel_common:
            commondir = os.path.realpath(
                rel_common if os.path.isabs(rel_common) else os.path.join(gitdir, rel_common)
            )
            if (os.path.isdir(commondir)
                    and os.path.isfile(os.path.join(commondir, "HEAD"))
                    and commondir not in dirs):
                dirs.append(commondir)
    return [d for d in dirs if not any(ch in _INVALID_PATH_CHARS for ch in d)]


def _readonly_settings(target_dir: str | None, *, input_only=False) -> str:
    """Build session-only `--settings` JSON with `read_file` scoped to target_dir.

    `--sandbox` populates its OS Seatbelt read allowlist from `read_file(...)`
    rules and rejects globs (`/**`, `*`), so pass a canonical directory path
    without globs. If target_dir is omitted, fail closed by denying `read_file(*)`.
    """
    deny = list(READONLY_DENY)
    if target_dir:
        real = os.path.realpath(target_dir)
        if any(ch in _INVALID_PATH_CHARS for ch in real):
            raise ValueError(f"invalid target_dir for agy sandbox: {real!r}")
        read_rules = [f"read_file({real})"] + [
            f"read_file({d})" for d in _worktree_git_read_dirs(real)
        ]
    else:
        read_rules = []
        deny.append("read_file(*)")
    if input_only:
        # agy는 command(...)에 토큰 프리픽스 매칭을 사용하므로, allow에서 빠진
        # READONLY_COMMAND_ALLOW 12종과 command(git)도 명시적으로 deny해야 ask 턴 중단을 막는다.
        for rule in (*READONLY_COMMAND_ALLOW, "command(git)", "command(*)"):
            if rule not in deny:
                deny.append(rule)
    return json.dumps(
        {
            "agentMode": "plan",
            "toolPermission": "request-review",
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": read_rules if input_only else [*read_rules, *READONLY_COMMAND_ALLOW],
                "deny": deny,
            },
        },
        separators=(",", ":"),
    )


class AgyError(RuntimeError):
    pass


# glog 정보 줄이나 스택트레이스 프레임은 걷어내고 실제 실패 원인이 남는 뒤쪽을 보존한다.
# Wraps: 줄에는 ResourceExhausted 등 실제 원인 메시지가 담기므로 제거하지 않는다.
_NOISE_PREFIXES = (
    "I0", "I1", "I2", "I3", "I4", "I5", "I6", "I7", "I8", "I9",
    "-- stack trace:", "| ", "runtime.", "google3/", "Error types:",
)


def _clean_stderr(text: str, limit: int = 500) -> str:
    out, seen = [], set()
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(_NOISE_PREFIXES) or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return (" | ".join(out) or (text or "").strip())[-limit:]


def _extract_stdout_error(stdout: str) -> str:
    """Extract error messages emitted as NDJSON events on stdout (e.g. rc != 0)."""
    errs = []
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        event = obj.get("event")
        if event == "error":
            msg = obj.get("error") or obj.get("message")
            if msg:
                errs.append(str(msg).strip())
        elif event == "result" and isinstance(obj.get("result"), dict):
            res = obj["result"]
            msg = res.get("error") or res.get("message")
            if msg:
                errs.append(str(msg).strip())
    return " | ".join(errs)[-500:]


def _extract_result(stdout: str, stderr: str = "") -> str:
    """Parse `stream-json` NDJSON (or single JSON) output and return the final text.

    Fail closed whenever stream-json events were seen but no completed non-empty
    `result.response` was emitted — returning raw NDJSON or stale intermediate
    `step_update` deltas would let parse_obj pick up metadata or mid-turn text
    and silently turn a failure into a zero-finding LGTM.
    """
    saw_event = False
    result_obj = None
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        event = obj.get("event")
        if event is not None:
            saw_event = True
        if event == "result" and isinstance(obj.get("result"), dict):
            result_obj = obj["result"]
        elif event == "error":
            err = obj.get("error") or obj.get("message") or line
            raise AgyError(f"agy stream error: {str(err)[:500]}")
        elif event is None and "response" in obj and result_obj is None:
            saw_event = True
            result_obj = obj

    if result_obj is not None:
        status = str(result_obj.get("status") or "").upper()
        if status and status != "SUCCESS":
            detail = (result_obj.get("error") or result_obj.get("message")
                      or result_obj.get("response") or _clean_stderr(stderr))
            raise AgyError(f"agy failed (status={status}): {str(detail).strip()[-500:]}")
        if result_obj.get("error"):
            raise AgyError(f"agy failed: {str(result_obj['error']).strip()[-500:]}")
        finished_reason = result_obj.get("finished_reason")
        if finished_reason:
            detail = _clean_stderr(stderr)
            suffix = f": {detail}" if detail else ""
            raise AgyError(f"agy terminated early (finished_reason={finished_reason}){suffix}")
        resp = result_obj.get("response")
        if isinstance(resp, str) and resp.strip():
            return resp
        detail = _clean_stderr(stderr)
        suffix = f": {detail}" if detail else ""
        raise AgyError(f"agy returned no response{suffix}")

    if saw_event or not (stdout or "").strip():
        detail = _clean_stderr(stderr)
        suffix = f": {detail}" if detail else ""
        raise AgyError(f"agy returned no response{suffix}")
    return stdout


def run(prompt: str, cwd: str = None, add_dir: str = None, timeout: int = None,
        model: str = None, effort: str = None, input_only: bool = False) -> str:
    """Run agy headless in read-only mode, returning the assistant's final text."""
    # worktree.kill_review_process()는 argv의 worktree 경로(`<slug>__pr<pr>__`)로
    # 프로세스를 찾으므로 --add-dir에 작업 디렉토리를 항상 실어준다.
    target_dir = add_dir or cwd
    eff_timeout = max(1, int(timeout or RUN_TIMEOUT))
    args = [
        AGY,
        "--sandbox",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--print-timeout", f"{eff_timeout}s",
        "--disable-slash-commands",
        "--settings", _readonly_settings(target_dir, input_only=input_only),
    ]
    mdl = MODEL if model is None else model
    if mdl:
        # 알려진 계열의 계약 밖 접미사(이전 카드의 gemini-4-neon-low 등)는 가장 가까운 허용 모델로 —
        # 순환 import 를 피해 여기서 가져온다.
        from . import engines
        mdl = engines.enforce_agy_model(mdl)
        args += ["--model", mdl]
    eff = EFFORT if effort is None else effort
    # 접미사가 effort 를 정하는 모델(gemini-4-*-high 등)에는 --effort 를 붙이지 않는다 —
    # config 의 agy_effort(예: xhigh)가 되살아나 접미사 계약을 깨는 것을 막는다.
    if mdl and mdl.endswith(("-low", "-medium", "-high", "-xhigh", "-max")):
        eff = ""
    if eff:
        args += ["--effort", eff]
    if target_dir:
        args += ["--add-dir", target_dir]

    ndjson_in = json.dumps(
        {"event": "user", "message": {"content": prompt}},
        ensure_ascii=False,
    ) + "\n"
    proc = subprocess.run(
        args,
        cwd=cwd,
        input=ndjson_in,
        capture_output=True,
        text=True,
        timeout=eff_timeout + 15,
        env=_subprocess_env(),
    )
    if proc.returncode != 0:
        parts = [p for p in (_extract_stdout_error(proc.stdout), _clean_stderr(proc.stderr)) if p]
        detail = " | ".join(parts)[-500:] if parts else _clean_stderr(proc.stdout)
        raise AgyError(f"agy failed (rc={proc.returncode}): {detail}")
    return _extract_result(proc.stdout, proc.stderr)
