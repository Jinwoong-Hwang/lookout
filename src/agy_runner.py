"""Headless `agy` (Google Antigravity CLI) invocations for LLM review stages.

Read-only by construction: `--sandbox` isolates shell commands inside the OS
sandbox (no network, no writes/reads outside the worktree), while session-only
`--settings` locks `agentMode="plan"`, `toolPermission="proceed-in-sandbox"`, and
`allowNonWorkspaceAccess=false` so user settings (`always-proceed` etc.) cannot
weaken isolation. `read_file` is scoped to the canonical worktree path (no globs,
which `--sandbox` rejects), `deny` rules (which win over `allow`) block commands
with exec/file-write/network flags, and sensitive env vars (`GH_TOKEN`,
`GITHUB_TOKEN`, etc.) are stripped from the subprocess environment (ADR-001, ADR-009).

Headless agy ends the run the moment it needs an approval it cannot ask for
(reported as `denied_actions`), so the session must never need one:
`proceed-in-sandbox` auto-approves any non-denied command *inside* the sandbox
(before, an unlisted command or a glob argument asked → the run died mid-review),
and only a request to run *outside* the sandbox still asks. When a run stops
anyway, or a JSON stage gets prose back, the same conversation is resumed with a
corrective message (`--conversation`) instead of throwing the work away.

Prompts are sent over stdin as NDJSON (`--input-format stream-json`) so large
120KB+ PR diffs never hit OS `ARG_MAX` limits or non-TTY stdin hangs.
"""
import json
import os
import subprocess
import sys
import tempfile

from . import claude_runner, config

CFG = config.CFG
AGY = config.resolve_bin(CFG.get("agy_bin") or "agy")
MODEL = CFG.get("agy_model")    # None -> agy default
EFFORT = CFG.get("agy_effort")  # low|medium|high|xhigh|max, None -> agy default
RUN_TIMEOUT = int(CFG.get("agy_timeout") or 600)

# agy는 모델에 별도 Grep/Glob 도구 대신 read_file + run_command를 노출하고,
# command(...) 규칙은 토큰 프리픽스 매칭을 사용한다(파이프된 각 명령도 개별 검사,
# `>` 리다이렉션은 별도 차단). deny 가 allow 보다 우선한다(실측: deny command(*) 를
# 더하면 allow 한 grep 도 막힌다). 위험 옵션이 있거나 모델이 검증용으로 시도할 수 있는
# 명령은 deny 로 두어 TOOL_ERROR 를 받고 폴백하게 한다. 목록에 없는 명령은
# proceed-in-sandbox 가 sandbox 안에서 돌린다 — 쓰기는 sandbox 가 막는다(실측).
# allow 는 그 모드에서 결과가 같지만, 읽기 전용으로 쓰라고 정한 명령의 목록으로 남겨 둔다.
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
            # request-review 는 목록에 없는 명령 · 글롭 인자마다 승인을 물었고, 헤드리스는 그 자리에서
            # 실행을 끝냈다. sandbox 안 명령은 자동 승인, sandbox 밖으로 나가려는 것만 묻는다.
            "toolPermission": "proceed-in-sandbox",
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


class AgyStopped(AgyError):
    """헤드리스라 승인을 받을 수 없는 동작을 만나 agy 가 실행을 끝냈다. 그때까지의 응답은 중간
    문장일 뿐이라 쓰지 않는다 — 대화(conversation_id)를 이어서 마저 끝내게 할 수 있다."""

    def __init__(self, msg: str, conversation_id: str = "", actions: list = ()):
        super().__init__(msg)
        self.conversation_id = conversation_id
        self.actions = list(actions)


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


def _stopped_actions(result_obj: dict, stderr: str) -> list:
    """헤드리스라 승인을 못 받아 건너뛴 동작들. 있으면 agy 는 그 자리에서 실행을 끝낸 것이다.
    `denied_actions`(1.5.x JSON 결과)를 쓰고, 없으면 stderr 의 'auto-denied' 안내로 안다.
    deny 규칙에 걸린 명령은 여기 들지 않는다 — 그건 TOOL_ERROR 를 받고 실행이 이어진다."""
    raw = result_obj.get("denied_actions")
    actions = [a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
               for a in (raw if isinstance(raw, list) else [raw] if raw else [])]
    if not actions and "auto-denied" in (stderr or ""):
        actions = ["(stderr: auto-denied)"]
    return [a[:200] for a in actions]


def _parse_result(stdout: str, stderr: str = "") -> tuple:
    """Parse `stream-json` NDJSON (or single JSON) output → (final text, conversation_id).

    Fail closed whenever stream-json events were seen but no completed non-empty
    `result.response` was emitted — returning raw NDJSON or stale intermediate
    `step_update` deltas would let parse_obj pick up metadata or mid-turn text
    and silently turn a failure into a zero-finding LGTM. A run that stopped at an
    approval it could not get raises AgyStopped even if it left a mid-turn sentence
    in `response` ("관련 호출부를 확인 중입니다…").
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
        conv = str(result_obj.get("conversation_id") or "")
        status = str(result_obj.get("status") or "").upper()
        if status and status != "SUCCESS":
            detail = (result_obj.get("error") or result_obj.get("message")
                      or result_obj.get("response") or _clean_stderr(stderr))
            raise AgyError(f"agy failed (status={status}): {str(detail).strip()[-500:]}")
        if result_obj.get("error"):
            raise AgyError(f"agy failed: {str(result_obj['error']).strip()[-500:]}")
        detail = _clean_stderr(stderr)
        suffix = f": {detail}" if detail else ""
        stopped = _stopped_actions(result_obj, stderr)
        if stopped:
            raise AgyStopped(f"agy stopped at an action headless mode cannot approve "
                             f"({'; '.join(stopped)[:300]}){suffix}", conv, stopped)
        finished_reason = result_obj.get("finished_reason")
        if finished_reason:
            raise AgyError(f"agy terminated early (finished_reason={finished_reason}){suffix}")
        resp = result_obj.get("response")
        if isinstance(resp, str) and resp.strip():
            return resp, conv
        raise AgyError(f"agy returned no response{suffix}")

    if saw_event or not (stdout or "").strip():
        detail = _clean_stderr(stderr)
        suffix = f": {detail}" if detail else ""
        raise AgyError(f"agy returned no response{suffix}")
    return stdout, ""


def _extract_result(stdout: str, stderr: str = "") -> str:
    return _parse_result(stdout, stderr)[0]


# 모든 호출 앞에 붙는 실행 환경 규칙 — 헤드리스 agy 가 실행을 끝내 버리는 길(sandbox 밖 실행 요청)과,
# 끝난 줄 모르고 중간 문장으로 답하는 길(서브에이전트를 띄우고 기다림)을 막는다. 실측한 실패들이다.
RULES = """[실행 환경 — 반드시 지킬 것]
- 셸 명령은 네트워크 없는 읽기 전용 sandbox 에서 돈다. 명령이 실패하거나 거부되면 같은 명령을 다시 시도하거나 sandbox 밖에서 실행해 달라고 하지 말고, read_file 과 다른 명령으로 계속한다.
- 서브에이전트(invoke_subagent)를 쓰지 않는다. 조사는 직접 하고, 무엇을 기다리겠다는 말로 답을 끝내지 않는다.
- 이 한 번의 답으로 일을 끝내고, 아래 지시가 정한 형식의 최종 결과만 답한다.

"""
# 끊기거나 형식이 틀린 답을 같은 대화에서 바로잡는 횟수 — 처음 실행까지 합쳐 최대 1 + 이만큼 돈다
MAX_FOLLOWUPS = 2
_STOPPED_NUDGE = ("방금 하려던 동작은 허용되지 않아 건너뛰었다: {actions}. 다시 시도하거나 sandbox 밖 실행을 "
                  "요청하지 말고, 멈춘 곳에서 이어서 일을 끝낸 뒤 처음 지시가 정한 형식의 최종 결과만 답하라.")
_JSON_NUDGE = ("방금 답은 처음 지시가 요구한 형식이 아니다({why}). 서브에이전트나 다른 결과를 기다리지 말고, 남은 확인이 "
               "있으면 직접 마친 뒤 JSON 객체 하나만 답하라 — 앞뒤 설명 · 마크다운 · 코드펜스 없이. 키 이름과 값의 "
               "종류는 아래 형식 그대로 쓴다(이름을 바꾸거나 빼지 말 것).\n\n{spec}")
# JSON 을 받는 프롬프트는 모두 출력 형식을 'JSON ONLY' / 'JSON only' 로 시작하는 마지막 절에 둔다(diff 같은 큰
# 내용은 그 앞). 바로잡을 때 형식을 다시 보여 주지 않으면 모델이 키 이름을 지어낸다 — 실측: problem/fix/confidence
# 대신 body/suggestion 으로 답해, confidence 없는 지적 13건이 리뷰어 필터에서 전부 사라졌다.
_SPEC_MARKERS = ("JSON ONLY", "JSON only")
_SPEC_LIMIT = 6000


def _output_spec(prompt: str) -> str:
    """프롬프트 끝의 출력 형식 절(마지막 'JSON ONLY' 줄부터 끝까지). 못 찾으면 빈 문자열."""
    at = max(prompt.rfind(m) for m in _SPEC_MARKERS)
    if at < 0:
        return ""
    return prompt[prompt.rfind("\n", 0, at) + 1:][:_SPEC_LIMIT].strip()


def _format_problem(text: str, check) -> str:
    """JSON 답이 쓸 만하면 빈 문자열, 아니면 무엇이 틀렸는지 — 바로잡는 메시지에 그대로 실린다.
    check 는 호출부의 형식 검증(예: 경로 점검의 coverage, 지적의 severity · confidence)."""
    try:
        obj = claude_runner.parse_obj(text)
    except claude_runner.ClaudeError:
        return "JSON 객체가 아님"
    if check is None:
        return ""
    try:
        check(obj)
    except (ValueError, TypeError, KeyError) as e:
        return str(e)[:300] or type(e).__name__
    return ""


def _turn(args: list, message: str, conversation: str, cwd, timeout) -> tuple:
    """agy 한 번 — conversation 이 있으면 그 대화를 이어서. → (final text, conversation_id)"""
    full = args + (["--conversation", conversation] if conversation else [])
    ndjson_in = json.dumps(
        {"event": "user", "message": {"content": message}},
        ensure_ascii=False,
    ) + "\n"
    proc = subprocess.run(
        full,
        cwd=cwd,
        input=ndjson_in,
        capture_output=True,
        text=True,
        timeout=timeout or RUN_TIMEOUT,
        env=_subprocess_env(),
    )
    if proc.returncode != 0:
        parts = [p for p in (_extract_stdout_error(proc.stdout), _clean_stderr(proc.stderr)) if p]
        detail = " | ".join(parts)[-500:] if parts else _clean_stderr(proc.stdout)
        raise AgyError(f"agy failed (rc={proc.returncode}): {detail}")
    text, conv = _parse_result(proc.stdout, proc.stderr)
    return text, conv or conversation


def run(prompt: str, cwd: str = None, add_dir: str = None, timeout: int = None,
        model: str = None, effort: str = None, input_only: bool = False,
        expect_json: bool = False, check=None) -> str:
    """Run agy headless in read-only mode, returning the assistant's final text.

    승인을 못 받아 멈췄거나(AgyStopped), expect_json 인데 JSON 객체가 아니거나 check(호출부 형식 검증)에
    걸리는 답이 오면 같은 대화를 이어 바로잡게 한다(최대 MAX_FOLLOWUPS 번). 그래도 안 되면 멈춘 건
    AgyStopped, 형식은 마지막 답을 그대로 돌려줘 호출부의 검증 실패로 남긴다 — 빈 결과로 때우지 않는다."""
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

    message, conversation = RULES + prompt, ""
    for followup in range(MAX_FOLLOWUPS + 1):
        last = followup == MAX_FOLLOWUPS
        try:
            text, conversation = _turn(args, message, conversation, cwd, eff_timeout + 15)
        except AgyStopped as e:
            if last or not e.conversation_id:
                raise
            conversation = e.conversation_id
            message = _STOPPED_NUDGE.format(actions="; ".join(e.actions)[:300])
            print(f"agy: resuming {conversation} after a stop ({message[:120]})", file=sys.stderr)
            continue
        problem = _format_problem(text, check) if expect_json else ""
        if not problem or last or not conversation:
            return text
        message = _JSON_NUDGE.format(why=problem, spec=_output_spec(prompt) or "(처음 지시의 출력 형식)")
        print(f"agy: resuming {conversation} for format ({problem}; got: {text[:80]!r})", file=sys.stderr)
    return text


QUERY_TIMEOUT = 30


def query(*args: str, timeout: int = QUERY_TIMEOUT) -> str:
    """토큰을 쓰지 않는 agy 조회(`agy models` · `agy -p /model`)의 stdout. 실패하면 빈 문자열.

    대화를 만들지 않는 명령만 넘긴다. 리뷰와 같은 최소 환경변수로, 아무 레포도 아닌 임시
    디렉토리에서 돌린다(레포 설정이 기본 모델을 바꾸지 않게)."""
    try:
        proc = subprocess.run(
            [AGY, *args],
            cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""
