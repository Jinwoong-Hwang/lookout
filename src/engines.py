"""Review-engine dispatcher. A card's `engine` selects which LLM CLI runs the
review/verify stages: 'claude' (Claude Code), 'codex' (OpenAI Codex),
or 'agy' (Google Antigravity CLI)."""
import contextlib
import json
import os
import re
import subprocess
import threading
import time

from . import agy_runner, claude_runner, codex_runner, config, db

ENGINES = ("claude", "codex", "agy")
AUTO_ENGINE = "auto"
REVIEW_MODES = (AUTO_ENGINE, *ENGINES)


class EngineError(RuntimeError):
    pass


class StageEngineError(EngineError):
    """Engine error annotated with the actual engine & stage that failed (S6)."""

    def __init__(self, message: str, *, engine: str, stage: str = "", cause: Exception | None = None):
        super().__init__(message)
        self.engine = engine
        self.stage = stage
        self.cause = cause


class _DynamicConcurrencyLimiter:
    """Process-wide dynamic LLM concurrency cap honoring CFG['max_concurrent_llm_calls'] (S10)."""

    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0

    def _limit(self) -> int:
        try:
            return max(1, int(config.CFG.get("max_concurrent_llm_calls") or 4))
        except (TypeError, ValueError):
            return 4

    @contextlib.contextmanager
    def acquire(self):
        with self._cond:
            while self._active >= self._limit():
                self._cond.wait()
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify_all()


_LLM_LIMITER = _DynamicConcurrencyLimiter()


@contextlib.contextmanager
def llm_call_slot():
    with _LLM_LIMITER.acquire():
        yield


# ── 쿼터/레이트리밋 판별 ─────────────────────────────────────────────────────
# 이건 "코드가 틀려서 실패"가 아니라 "지금은 못 돈다"이다. 재시도 예산을 태우고
# 카드를 죽이는 대신 대기목록으로 돌려보내야 한다. 숫자 429는 sha/경로에 우연히
# 섞일 수 있어 단독으로는 쓰지 않는다.
_QUOTA_MARKERS = (
    "usage limit",          # codex: You've hit your usage limit
    "usage_limit",
    "limit reached",        # claude: Claude usage limit reached
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota",
    "resource_exhausted",   # agy/gemini: RESOURCE_EXHAUSTED
    "resource exhausted",
    "credit balance",
    "out of credits",
)


def is_quota_error(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _QUOTA_MARKERS)


def quota_retry_hint(text: str) -> str:
    """엔진이 알려주는 재시도 시각(예: "try again at 8:25 PM")을 그대로 뽑아온다."""
    m = re.search(r"try again (?:at|after|in) ([^.\n|]{1,40})", text or "", re.I)
    return m.group(1).strip() if m else ""


def run(prompt: str, engine: str = "claude", **kw) -> str:
    if engine == "codex":
        return codex_runner.run(prompt, **kw)
    if engine == "agy":
        return agy_runner.run(prompt, **kw)
    return claude_runner.run(prompt, **kw)


def run_json(prompt: str, engine: str = "claude", **kw) -> dict:
    """엔진 응답을 dict 로 돌려준다 — 모델이 배열로 답해도 호출부가 죽지 않게."""
    return claude_runner.parse_obj(run(prompt, engine=engine, **kw))


# ── 가용성 검사 (설치 + 로그인) ──────────────────────────────────────────────
# 대시보드가 "안 되는 엔진" 버튼을 비활성화하는 데 사용. 매 5초 폴링이 security
# 서브프로세스를 반복 호출하지 않도록 짧게 캐시한다.
_CACHE = {"at": 0.0, "data": None}
_TTL = 60.0


def _installed(bin_name: str) -> bool:
    """resolve_bin이 실제 실행 가능한 절대경로를 찾으면 설치된 것으로 본다.
    (못 찾으면 bare 이름을 그대로 돌려주므로 절대경로+존재 여부로 구분)"""
    resolved = config.resolve_bin(bin_name)
    return os.path.isabs(resolved) and os.path.isfile(resolved) and os.access(resolved, os.X_OK)


def _claude_logged_in() -> bool:
    # 1) credentials 파일 (Linux/일부 설정)
    if os.path.isfile(os.path.expanduser("~/.claude/.credentials.json")):
        return True
    # 2) ~/.claude.json 의 oauthAccount.emailAddress (로그인 1회 이상 시 캐시됨)
    try:
        with open(os.path.expanduser("~/.claude.json"), encoding="utf-8") as f:
            if ((json.load(f).get("oauthAccount") or {}).get("emailAddress")):
                return True
    except (OSError, ValueError):
        pass
    # 3) macOS Keychain 항목 존재 — -w 없이 메타만 조회하므로 프롬프트/시크릿 노출 없음
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials"],
            capture_output=True, timeout=4)
        if r.returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _codex_logged_in() -> bool:
    p = os.path.expanduser("~/.codex/auth.json")
    try:
        return os.path.isfile(p) and os.path.getsize(p) > 0
    except OSError:
        return False


def _agy_logged_in() -> bool:
    # 1) API key / ADC 인증 모드 (env 또는 env_file)
    env = config.subprocess_env()
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH"):
        if (env.get(key) or "").strip():
            return True
    # 2) OAuth 로그인: agy 상태 파일 존재 AND macOS Keychain 자격 증명 존재
    # (/logout 시 Keychain 항목이 삭제되므로 상태 파일 단독 오탐을 방지하고,
    # 타 gemini-cli만 설치된 환경에서는 상태 파일 부재로 오탐을 방지한다.)
    state_path = os.path.expanduser("~/.gemini/antigravity-cli/jetski_state.pbtxt")
    if not os.path.isfile(state_path):
        return False
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", "gemini"],
            capture_output=True, timeout=4)
        if r.returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


_LOGIN_FN = {"claude": _claude_logged_in, "codex": _codex_logged_in, "agy": _agy_logged_in}


def _status(engine: str) -> dict:
    bin_name = config.CFG.get(f"{engine}_bin") or engine
    inst = _installed(bin_name)
    li = bool(inst and _LOGIN_FN[engine]())
    return {"installed": inst, "logged_in": li, "ready": bool(inst and li)}


def availability(force: bool = False) -> dict:
    """{engine: {installed, logged_in, ready}} — 60초 캐시."""
    now = time.time()
    if not force and _CACHE["data"] is not None and (now - _CACHE["at"]) < _TTL:
        return _CACHE["data"]
    data = {e: _status(e) for e in ENGINES}
    _CACHE["at"], _CACHE["data"] = now, data
    return data


def is_ready(engine: str) -> bool:
    return availability().get(engine, {}).get("ready", False)


# ── 자동 리뷰 기본값 (엔진 · 모델 · effort) ─────────────────────────────────────
# 대시보드 ⚙ 설정이 유일한 출처다(DB meta review_defaults). config 의 default_review_engine ·
# claude_model · claude_effort · codex_model · codex_effort 는 db.init 이 한 번만 옮긴다.
# 엔진은 카드가 만들어질 때, 모델 · effort 는 리뷰가 **시작될 때** 정해져 카드에 찍힌다(stamp)
# — 그 카드의 검증 · 경로 감사는 찍힌 값을 그대로 쓴다.
LATEST = "latest"   # codex: 모델 목록 1순위를 그때그때 따른다
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-haiku-5-5")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORTS = {"claude": CLAUDE_EFFORTS, "codex": CODEX_EFFORTS, "agy": AGY_EFFORTS}
CODEX_MODELS_CACHE = os.path.expanduser("~/.codex/models_cache.json")
CODEX_CONFIG = os.path.expanduser("~/.codex/config.toml")
# 모델 이름은 CLI 인자로 그대로 넘어간다 — '-' 로 시작하면 플래그로 읽히므로 막는다
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}$")


def codex_models(path: str = None) -> list:
    """[{slug, efforts}] — codex 모델 목록(~/.codex/models_cache.json) 중 보이는 것, 우선순위 순.
    이름을 코드에 박지 않아야 codex 가 새 모델을 내도 따라간다. 목록이 없으면 []."""
    try:
        with open(path or CODEX_MODELS_CACHE, encoding="utf-8") as f:
            models = json.load(f).get("models") or []
    except (OSError, ValueError, AttributeError):
        return []
    listed = [m for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str)
              and m["slug"] and m.get("visibility", "list") == "list"]
    listed.sort(key=lambda m: m.get("priority", 999))
    out = []
    for m in listed:
        levels = m.get("supported_reasoning_levels") or []
        efforts = [(e.get("effort") if isinstance(e, dict) else e) for e in levels]
        out.append({"slug": m["slug"], "efforts": [e for e in efforts if e in CODEX_EFFORTS]})
    return out


def codex_config_default(path: str = None) -> dict:
    """codex 가 -m 없이 쓰는 모델 · effort — ~/.codex/config.toml 맨 위 키. 못 읽으면 빈 값.
    (python 3.10 이라 tomllib 이 없다. 위쪽 두 줄만 필요해서 첫 [표] 전까지만 본다)"""
    out = {"model": "", "effort": ""}
    try:
        with open(path or CODEX_CONFIG, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            break
        m = re.match(r'^(model|model_reasoning_effort)\s*=\s*"([^"]*)"', s)
        if m:
            out["model" if m.group(1) == "model" else "effort"] = m.group(2)
    return out


def _clean(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def is_review_mode_ready(engine: str) -> bool:
    """'auto' is ready when at least one CLI engine is ready; single engines check is_ready()."""
    if engine == AUTO_ENGINE:
        avail = availability()
        return any(avail.get(e, {}).get("ready") for e in ENGINES)
    return is_ready(engine)


def normalize_defaults(data, strict: bool = False):
    """{engine, <엔진>:{model,effort} …} 로 다듬는다. 빈 모델은 Claude 만 config 값으로 채우고
    codex · agy 는 '그 CLI 기본' 이라는 뜻으로 둔다.
    strict 면 틀린 값이 하나라도 있을 때 None(대시보드 저장), 아니면 틀린 칸만 기본값으로(읽기)."""
    data = data if isinstance(data, dict) else {}
    bad = False
    engine = data.get("engine")
    if engine not in REVIEW_MODES:
        bad, engine = True, "claude"
    out = {"engine": engine}
    for eng in ENGINES:
        efforts = EFFORTS[eng]
        part = data.get(eng) if isinstance(data.get(eng), dict) else {}
        model, effort = _clean(part.get("model")), _clean(part.get("effort"))
        if model and model != LATEST and not _MODEL_RE.match(model):
            bad, model = True, ""
        if eng != "codex" and model == LATEST:   # '최신' 은 목록이 있는 codex 만
            bad, model = True, ""
        if eng == "claude" and not model:
            model = _clean(config.CFG.get("claude_model")) or CLAUDE_MODELS[0]
        if effort and effort not in efforts:
            bad, effort = True, ""
        out[eng] = {"model": model, "effort": effort}
    return None if strict and bad else out


def review_defaults(c) -> dict:
    """지금 자동 리뷰 기본값. 저장된 게 없거나 깨졌으면 config 에서 만든 값."""
    raw = db.get_meta(c, db.REVIEW_DEFAULTS)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return normalize_defaults(data if isinstance(data, dict) else db.review_defaults_from_config())


def save_review_defaults(c, data):
    """대시보드 저장. 틀린 값이 있으면 아무것도 바꾸지 않고 None."""
    clean = normalize_defaults(data, strict=True)
    if clean is None:
        return None
    db.set_meta(c, db.REVIEW_DEFAULTS, json.dumps(clean, ensure_ascii=False))
    return clean


def resolve(defaults: dict, engine: str) -> dict:
    """설정값을 실제로 넘길 {model, effort} 로 푼다 — 'latest' 는 목록 1순위, 빈 codex 모델 ·
    effort 는 ~/.codex/config.toml 값. 고른 effort 를 그 모델이 지원하지 않으면 모델 기본으로."""
    if engine == AUTO_ENGINE:
        return {"model": "티어별 자동", "effort": ""}
    part = (defaults or {}).get(engine) or {}
    model, effort = part.get("model") or "", part.get("effort") or ""
    if engine == "claude":
        return {"model": model or _clean(config.CFG.get("claude_model")) or CLAUDE_MODELS[0],
                "effort": effort}
    if engine != "codex":   # agy: 빈 값이면 --model/--effort 없이 agy 기본
        return {"model": model, "effort": effort}
    listed = codex_models()
    base = codex_config_default()
    if model == LATEST:
        model = listed[0]["slug"] if listed else ""
    model = model or base["model"]
    # effort 를 안 주면 codex 는 -m 과 상관없이 config.toml 의 model_reasoning_effort 를 쓴다
    effort = effort or base["effort"]
    supported = next((m["efforts"] for m in listed if m["slug"] == model), None)
    if effort and supported and effort not in supported:
        effort = ""
    return {"model": model, "effort": effort}


def stamp(c, card) -> dict:
    """리뷰를 시작하는 순간의 기본값으로 이 카드의 모델 · effort 를 정해 찍는다.
    같은 카드를 다시 리뷰하면(재시도 · 대기열 복귀) 그때의 기본값으로 다시 찍힌다."""
    engine = card["engine"] or "claude"
    if engine == AUTO_ENGINE:
        db.set_run_opts(c, card["id"], "", "")
        db.log_event(c, "review_engine", card["key"], {"engine": AUTO_ENGINE, "model": "", "effort": ""})
        return {"model": "", "effort": ""}
    opts = resolve(review_defaults(c), engine)
    db.set_run_opts(c, card["id"], opts["model"], opts["effort"])
    db.log_event(c, "review_engine", card["key"], {"engine": engine, **opts})
    return opts


def run_opts(c, card) -> dict:
    """이 카드가 엔진에 넘길 {model, effort}. 찍힌 값이 있으면 그것, 없으면(이 기능 전 카드) 지금 기본값."""
    if (card["engine"] or "") == AUTO_ENGINE:
        return {"model": "", "effort": ""}
    if "model" in card.keys() and card["model"] is not None:
        return {"model": card["model"], "effort": card["effort"] or ""}
    return resolve(review_defaults(c), card["engine"] or "claude")


def single_engine_spec(c, card, meta: dict | None = None) -> tuple[str | None, dict | None]:
    """Return (engine, opts) when a hybrid card explicitly pinned a single engine
    (review_mode == 'single' and engine in ENGINES), else (None, None) for auto mode."""
    if meta is None:
        try:
            meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        except ValueError:
            meta = {}
    eng = (card["engine"] or "").strip()
    if meta.get("review_mode") == "single" and eng in ENGINES:
        return eng, run_opts(c, card)
    return None, None


def default_engine(c) -> str:
    """Engine for automatic review cards.

    Prefer the ready engine (or 'auto' when any engine is ready) chosen in the dashboard.
    Otherwise pick the first ready engine so installs where that runner is unavailable still schedule reviews.
    """
    configured = review_defaults(c)["engine"]
    avail = availability()
    if configured == AUTO_ENGINE:
        if any(avail.get(e, {}).get("ready") for e in ENGINES):
            return AUTO_ENGINE
        return configured
    if avail.get(configured, {}).get("ready"):
        return configured
    ready = [e for e in ENGINES if avail.get(e, {}).get("ready")]
    if ready:
        return ready[0]
    return configured
