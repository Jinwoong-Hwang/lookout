"""Headless `claude` invocations for the LLM worker stages (ADR-001: LLM only here).

Read-only by construction: tools restricted to Read/Grep/Glob, Edit/Write/Bash
disallowed, target worktree is detached + never pushed (ADR-009).
"""
import json
import subprocess

from . import config

CFG = config.CFG
CLAUDE = config.resolve_bin(CFG["claude_bin"])
MODEL = CFG["claude_model"]
EFFORT = CFG.get("claude_effort")  # low|medium|high|xhigh|max, None = 기본

READONLY_ALLOWED = ["Read", "Grep", "Glob"]
DISALLOWED = ["Write", "Edit", "Bash", "NotebookEdit", "WebFetch", "WebSearch"]

# 느린 엔진이 더 짧은 상한을 갖고 있었다 — codex 는 1200s 인데 claude 는 900s 였고,
# #10066 리뷰가 872s·908s·983s 로 그 경계에 걸려 간헐 실패했다. 큰 PR 에서
# 리뷰를 다 하고도 결과를 버리는 게 제일 아깝다.
RUN_TIMEOUT = int(CFG.get("claude_timeout", 1800))


class ClaudeError(RuntimeError):
    pass


class ClaudeParseError(ClaudeError):
    """Raised when the LLM returned a non-JSON or malformed response (not a CLI/quota failure)."""
    pass


def _one_line_preview(text: str, limit: int) -> str:
    """Collapse newlines/runs of whitespace so single-line error summaries stay readable."""
    return " ".join(str(text or "").split())[:limit]


def run(prompt: str, cwd: str = None, add_dir: str = None, timeout: int = None,
        model: str = None, effort: str = None, input_only: bool = False) -> str:
    """Run claude headless, return the assistant's final text (the `result`).

    model/effort 미지정 시 config 기본(리뷰용 opus/xhigh). 브리핑처럼 가벼운 잡은
    model='haiku', effort='' 로 넘겨 값싸게 돌린다(effort=''면 --effort 미첨부)."""
    mdl = model or MODEL
    args = [CLAUDE, "-p", "--output-format", "json", "--model", mdl]
    if input_only:
        args += ["--tools", "", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"]
    else:
        args = [CLAUDE, "-p", prompt, "--output-format", "json", "--model", mdl,
                "--permission-mode", "bypassPermissions", "--allowedTools", *READONLY_ALLOWED,
                "--disallowedTools", *DISALLOWED]
    eff = EFFORT if effort is None else effort
    # 모델 effort 계약(Fable: medium/high, Opus: medium/high/xhigh) — 이전 카드의 빈 모델 + max 처럼
    # 실제 실행 모델(빈 값이면 config 기본)이 허용하지 않는 effort 는 허용 집합으로 맞춘다.
    from . import engines   # 순환 import 를 피해 여기서 가져온다
    if engines.model_efforts("claude", mdl):
        eff = engines.enforce_effort("claude", mdl, eff or "", EFFORT or "")
    if eff:
        args += ["--effort", eff]
    if add_dir:
        args += ["--add-dir", add_dir]
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout or RUN_TIMEOUT,
                          **({"input": prompt, "env": config.diagnostic_subprocess_env("claude")}
                             if input_only else {"env": config.subprocess_env()}))
    if proc.returncode != 0:
        # 실패 사유는 stderr 맨 끝에 찍히며, --output-format json 에서는 stdout JSON 의 result/error 로만
        # 내려오는 경우도 있어 stderr 가 비면 stdout 에서 원인을 회수한다.
        err_detail = proc.stderr.strip()[-500:]
        if not err_detail and proc.stdout:
            try:
                env = json.loads(proc.stdout)
                if isinstance(env, dict):
                    err_detail = str(
                        env.get("result") or env.get("error") or env.get("subtype") or ""
                    ).strip()[:500]
            except json.JSONDecodeError:
                pass
            if not err_detail:
                err_detail = proc.stdout.strip()[-500:]
        raise ClaudeError(f"claude failed (rc={proc.returncode}): {_one_line_preview(err_detail, 500)}")
    try:
        env = json.loads(proc.stdout)
        return env.get("result", proc.stdout)
    except json.JSONDecodeError:
        return proc.stdout


def parse_obj(text: str) -> dict:
    """엔진 응답을 **dict 로** 돌려준다.

    parse_json 은 배열도 반환한다 — 모델이 `[{...}]` 로 답하면 호출부가
    obj.update()/obj.get() 에서 AttributeError 로 죽는다(실측: 토론 codex 턴).
    한 겹 배열은 풀어주고, 그래도 dict 가 아니면 파싱 실패로 취급한다."""
    out = parse_json(text)
    if isinstance(out, list):
        out = next((x for x in out if isinstance(x, dict)), None)
    if not isinstance(out, dict):
        raise ClaudeParseError(f"expected a JSON object, got {type(out).__name__}: {_one_line_preview(text, 200)}")
    return out


def run_json(prompt: str, **kw) -> dict:
    """Run claude and parse its reply as a JSON object."""
    return parse_obj(run(prompt, **kw))


def parse_json(text: str):
    """응답에서 완결된 JSON 객체를 뽑는다.

    첫 ``` 와 다음 ``` 사이를 그냥 자르면, 본문(proposal 등)에 코드펜스가 들어간
    순간 JSON 이 중간에서 끊긴다 — 실제로 토론의 제안자 응답 3개가 전부 이 경로로
    파싱에 실패했고, 폴백이 응답을 잘라 다음 턴이 반쪽 입력으로 논쟁했다.
    그래서 문자열 리터럴을 인식하며 중괄호 깊이를 세어 **완결된** 객체를 찾는다."""
    t = (text or "").strip()
    if t.startswith("```"):
        nl = t.find("\n")
        if nl != -1:
            t = t[nl + 1:]
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = t.find(opener)
        while start != -1:
            depth, in_str, esc = 0, False, False
            for i in range(start, len(t)):
                ch = t[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(t[start:i + 1])
                        except json.JSONDecodeError:
                            break
            start = t.find(opener, start + 1)
    raise ClaudeParseError(f"could not parse JSON from claude reply: {_one_line_preview(text, 300)}")
