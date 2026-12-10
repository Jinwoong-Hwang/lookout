"""Headless `codex exec` invocations (read-only sandbox).

Mirrors claude_runner: read-only review engine. Captures the agent's final
message via `-o <file>` for reliable parsing.
"""
import os
import subprocess
import tempfile

from . import config

CFG = config.CFG
# 리뷰용 상한. 엔진별로 따로 두되 설정에서 올릴 수 있게 한다.
RUN_TIMEOUT = int(CFG.get("codex_timeout", 1200))
CODEX = config.resolve_bin(CFG.get("codex_bin", "codex"))
MODEL = CFG.get("codex_model")  # None -> codex default


class CodexError(RuntimeError):
    pass


# 프롬프트는 **stdin** 으로 넘긴다. argv 로 주면 2KB 정도만 넘어도 codex 프로세스가
# 신호로 즉사한다(rc=-9, stderr 비어 있음). 플래그·훅·모델과 무관하게 재현되고
# 리뷰 프롬프트는 진작 그 크기를 넘는다. `-` 는 codex 가 문서화한 stdin 경로다.
STDIN_MARKER = "-"


def _signal_hint(rc: int) -> str:
    if rc >= 0:
        return ""
    return (f" [신호 {-rc} 로 종료 — 프롬프트를 argv 로 넘기면 큰 입력에서 즉사한다."
            f" stdin({STDIN_MARKER}) 경로를 쓰는지 확인]")


# codex는 stderr 앞부분에 배너/MCP 연결 실패/훅 로그를 쏟고, 진짜 실패 사유(usage
# limit, 인증 만료 등)는 맨 끝 줄에 찍는다. 앞에서 자르면 모든 실패가 똑같은
# "rmcp transport closed"로 보여 원인 파악이 불가능해진다 — 잡음을 걷고 뒤에서 남긴다.
_NOISE = ("rmcp::transport", "Reading additional input from stdin", "hook: ")
_BANNER = ("OpenAI Codex v", "--------", "workdir:", "model:", "provider:",
           "approval:", "sandbox:", "reasoning effort:", "reasoning summaries:",
           "session id:", "tokens used:")


def _clean_stderr(text: str, limit: int = 500) -> str:
    out, seen = [], set()
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(_BANNER) or any(n in s for n in _NOISE) or s in seen:
            continue
        seen.add(s)  # 같은 ERROR 줄을 여러 번 찍으므로 중복 제거
        out.append(s)
    return (" | ".join(out) or (text or "").strip())[-limit:]


def run(prompt: str, cwd: str = None, add_dir: str = None, timeout: int = None,
        model: str = None, effort: str = None, input_only: bool = False) -> str:
    """model/effort 를 안 주면 config(codex_model) → ~/.codex/config.toml 순으로 따른다.
    리뷰는 그 기본을 쓰고, 세션 요약처럼 따로 정한 잡만 넘긴다."""
    out_fd, out_path = tempfile.mkstemp(suffix=".txt", prefix="codex_")
    os.close(out_fd)
    args = [
        CODEX, "exec",
        "--sandbox", "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "--color", "never",
        "-o", out_path,
    ]
    if input_only:
        args += ["--ignore-user-config", "--ignore-rules", "--disable", "shell_tool",
                 "--disable", "unified_exec", "--disable", "apps", "--disable", "plugins",
                 "-c", 'web_search="disabled"']
    if cwd:
        args += ["-C", cwd]
    if model or MODEL:
        args += ["-m", model or MODEL]
    # 모델 effort 계약(gpt-6.2-sol 은 high/xhigh 만) — 넘겨받은 effort 든 config.toml 기본이든 실제 실행
    # 모델 기준으로 맞춘다. 순환 import 를 피해 여기서 가져온다.
    from . import engines
    toml = engines.codex_config_default()
    run_effort = engines.enforce_effort("codex", model or MODEL or toml["model"], effort or "", toml["effort"])
    # 빈 effort 에 config.toml 기본이 계약 안이면 codex 에 맡긴다(-c 생략) — 계약 밖일 때만 명시한다
    effort = None if (not effort and run_effort == toml["effort"]) else (run_effort or None)
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    args.append(STDIN_MARKER)
    try:
        proc = subprocess.run(args, cwd=cwd, input=prompt, capture_output=True, text=True,
                              timeout=timeout or RUN_TIMEOUT,
                              env=(config.diagnostic_subprocess_env("codex") if input_only
                                   else config.subprocess_env()))
        if proc.returncode != 0:
            raise CodexError(f"codex failed (rc={proc.returncode}): "
                             f"{_clean_stderr(proc.stderr)}{_signal_hint(proc.returncode)}")
        with open(out_path, encoding="utf-8") as f:
            text = f.read().strip()
        return text or proc.stdout
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass
