"""Review-engine dispatcher. A card's `engine` selects which LLM CLI runs the
review/verify stages: 'claude' (Claude Code), 'codex' (OpenAI Codex),
or 'agy' (Google Antigravity CLI)."""
import contextlib
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time

from . import agy_runner, claude_runner, codex_runner, config, db, model_catalog
from .model_catalog import _MODEL_RE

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


_NON_QUOTA_ERROR_PREFIXES = (
    "could not parse json",
    "expected a json object",
    "invalid reviewer json",
)


def is_engine_quota_exception(exc: Exception) -> bool:
    """Return True only for genuine LLM CLI quota/rate-limit exceptions.

    Excludes JSON parse/schema errors (whose messages quote model output that may
    incidentally mention 'rate limit' or 'quota') and GitHub API (`GhError`) failures.
    """
    cur: Exception | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (claude_runner.ClaudeParseError, ValueError, TypeError, KeyError, json.JSONDecodeError)):
            return False
        if type(cur).__name__ == "GhError":
            return False
        cur = getattr(cur, "cause", None) or getattr(cur, "__cause__", None)
    msg = str(exc or "").strip().lower()
    if any(p in msg for p in _NON_QUOTA_ERROR_PREFIXES):
        return False
    return is_quota_error(msg)


def quota_retry_hint(text: str) -> str:
    """엔진이 알려주는 재시도 시각(예: "try again at 8:25 PM")을 그대로 뽑아온다."""
    m = re.search(r"try again (?:at|after|in) ([^.\n|]{1,40})", text or "", re.I)
    return m.group(1).strip() if m else ""


DEFAULT_QUOTA_COOLDOWN_SEC = 1800   # 30분 (재시도 힌트가 없을 때)
MIN_QUOTA_COOLDOWN_SEC = 60         # 최소 1분
MAX_QUOTA_COOLDOWN_SEC = 21600      # 최대 6시간


def _parse_quota_cooldown_seconds(
    error_text: str,
    *,
    now: float | None = None,
    default_seconds: int = DEFAULT_QUOTA_COOLDOWN_SEC,
) -> int:
    """에러 메시지의 재시도 힌트(상대 시간 또는 시각)를 초 단위로 해석해 안전 범위로 제한한다."""
    text = error_text or ""
    hint = quota_retry_hint(text)
    rel_target = hint
    if not rel_target:
        m_ctx = re.search(
            r"\b(?:retry|wait|reset(?:s)?|resumes?|available)\s+(?:in|after)\s+([^.\n|]{1,40})",
            text,
            re.I,
        )
        rel_target = m_ctx.group(1).strip() if m_ctx else ""
    # 1) 상대 시간: "in 15 minutes", "1h 30m", "45s", "2 hours" 등 (재시도 문맥 내에서만 추출)
    rel_matches = (
        re.findall(
            r"(\d+)\s*(hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)\b",
            rel_target,
            re.I,
        )
        if rel_target
        else []
    )
    if rel_matches:
        total = 0
        for num_s, unit in rel_matches:
            n = int(num_s)
            u = unit.lower()
            if u.startswith("h"):
                total += n * 3600
            elif u.startswith("m"):
                total += n * 60
            else:
                total += n
        if total > 0:
            return max(MIN_QUOTA_COOLDOWN_SEC, min(MAX_QUOTA_COOLDOWN_SEC, total))
    # 2) 시각 힌트: "8:25 PM", "20:25" (hint가 추출된 경우에만 오탐 방지)
    if hint:
        m_t = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", hint, re.I)
        if m_t:
            hh = int(m_t.group(1))
            mm = int(m_t.group(2) or 0)
            ampm = (m_t.group(3) or "").lower()
            if ampm == "pm" and 1 <= hh <= 11:
                hh += 12
            elif ampm == "am" and hh == 12:
                hh = 0
            if 0 <= hh <= 23 and 0 <= mm <= 59 and (ampm or m_t.group(2) is not None):
                ts = time.time() if now is None else float(now)
                dt_now = datetime.datetime.fromtimestamp(ts)
                dt_target = dt_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if dt_target <= dt_now:
                    dt_target += datetime.timedelta(days=1)
                diff = int((dt_target - dt_now).total_seconds())
                if diff > 0:
                    return max(MIN_QUOTA_COOLDOWN_SEC, min(MAX_QUOTA_COOLDOWN_SEC, diff))
    return max(MIN_QUOTA_COOLDOWN_SEC, min(MAX_QUOTA_COOLDOWN_SEC, int(default_seconds)))


def _load_cooldowns_raw(c) -> dict:
    raw = db.get_meta(c, db.ENGINE_COOLDOWNS)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def active_cooldowns(c, *, now: float | None = None) -> dict[str, dict]:
    """현재 쿨다운이 유효한(until > now) 엔진 맵을 돌려준다."""
    ts = db.now() if now is None else float(now)
    raw = _load_cooldowns_raw(c)
    out: dict[str, dict] = {}
    for eng in ENGINES:
        entry = raw.get(eng)
        if not isinstance(entry, dict):
            continue
        try:
            until = float(entry.get("until") or 0)
        except (TypeError, ValueError):
            continue
        if until > ts:
            out[eng] = {
                "until": until,
                "remaining_seconds": max(1, int(until - ts)),
                "at": float(entry.get("at") or 0),
                "retry_hint": str(entry.get("retry_hint") or ""),
                "reason": str(entry.get("reason") or ""),
            }
    return out


def mark_engine_cooldown(
    c,
    engine: str,
    error_text: str = "",
    *,
    seconds: int | None = None,
    now: float | None = None,
) -> dict | None:
    """쿼터/레이트리밋 소진 엔진을 임시 쿨다운에 등록해 다른 엔진으로 자동 우회시킨다."""
    if engine not in ENGINES:
        return None
    ts = db.now() if now is None else float(now)
    dur = (
        max(MIN_QUOTA_COOLDOWN_SEC, min(MAX_QUOTA_COOLDOWN_SEC, int(seconds)))
        if seconds is not None
        else _parse_quota_cooldown_seconds(error_text, now=ts)
    )
    until = ts + dur
    cur = active_cooldowns(c, now=ts)
    prev = cur.get(engine)
    if prev and float(prev.get("until") or 0) > until:
        until = float(prev["until"])
    entry = {
        "until": until,
        "at": ts,
        "retry_hint": quota_retry_hint(error_text),
        "reason": (error_text or "")[:180],
    }
    store = {e: {k: v for k, v in info.items() if k != "remaining_seconds"} for e, info in cur.items()}
    store[engine] = entry
    db.set_meta(c, db.ENGINE_COOLDOWNS, json.dumps(store, ensure_ascii=False))
    return {**entry, "remaining_seconds": max(1, int(until - ts))}


def clear_engine_cooldown(c, engine: str | None = None) -> dict:
    """엔진 쿨다운을 해제한다 (engine=None 이면 전체 해제)."""
    if engine is None:
        db.set_meta(c, db.ENGINE_COOLDOWNS, "{}")
        return {}
    cur = _load_cooldowns_raw(c)
    cur.pop(engine, None)
    db.set_meta(c, db.ENGINE_COOLDOWNS, json.dumps(cur, ensure_ascii=False))
    return active_cooldowns(c)


def is_engine_cooling(c, engine: str) -> bool:
    """Return True when `engine` currently has an active quota cooldown."""
    return engine in active_cooldowns(c)


def run(prompt: str, engine: str = "claude", **kw) -> str:
    if engine == "codex":
        return codex_runner.run(prompt, **kw)
    if engine == "agy":
        return agy_runner.run(prompt, **kw)
    return claude_runner.run(prompt, **kw)


def run_json(prompt: str, engine: str = "claude", check=None, **kw) -> dict:
    """엔진 응답을 dict 로 돌려준다 — 모델이 배열로 답해도 호출부가 죽지 않게.
    check 는 호출부의 형식 검증(틀리면 ValueError)으로, 통과한 값을 돌려준다. agy 는 JSON 대신 글로 답하거나
    키를 빼는 일이 잦아(실측: gemini-4-neon 의 마크다운 리뷰, coverage 없는 경로 점검) 같은 대화에서 바로잡게
    한다 — 다른 엔진은 검증 실패가 그대로 올라간다."""
    if engine == "agy":
        kw.update(expect_json=True, check=check)
    obj = claude_runner.parse_obj(run(prompt, engine=engine, **kw))
    return check(obj) if check else obj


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
_BUILTIN_CATALOG = model_catalog.builtin_catalog()
_ENGINE_MODELS = _BUILTIN_CATALOG["engines"]
BUILTIN_CLAUDE_MODELS = tuple(_ENGINE_MODELS["claude"]["models"])
BUILTIN_AGY_FALLBACK_MODELS = tuple(_ENGINE_MODELS["agy"]["fallback_models"])
BUILTIN_MODEL_EFFORT_CONTRACT = {m: tuple(e) for m, e in _BUILTIN_CATALOG["effort_contracts"].items()}
BUILTIN_AGY_FAMILY_CONTRACT = {p: tuple(e) for p, e in _BUILTIN_CATALOG["agy_family_contracts"].items()}
CLAUDE_EFFORTS = tuple(_ENGINE_MODELS["claude"]["efforts"])
CODEX_EFFORTS = tuple(_ENGINE_MODELS["codex"]["efforts"])
AGY_EFFORTS = tuple(_ENGINE_MODELS["agy"]["efforts"])
EFFORTS = {"claude": CLAUDE_EFFORTS, "codex": CODEX_EFFORTS, "agy": AGY_EFFORTS}
# 고급 모델(엄격 감사 · 독립 검증)은 low/medium/high/xhigh 를 허용한다 (모델별 계약으로 최종 제한).
ADVANCED_EFFORTS = ("low", "medium", "high", "xhigh")
_EFFORT_ORDER = CODEX_EFFORTS
# codex 기본 모델 gpt-6.2-sol 은 low/medium/high/xhigh 를 허용한다 (max/ultra 제외).
CODEX_SOL_MODEL = _ENGINE_MODELS["codex"]["sol_model"]
CODEX_SOL_MIN_EFFORT = min(BUILTIN_MODEL_EFFORT_CONTRACT[CODEX_SOL_MODEL], key=_EFFORT_ORDER.index)
CODEX_SOL_FORBIDDEN_EFFORTS = frozenset(_EFFORT_ORDER[:_EFFORT_ORDER.index(CODEX_SOL_MIN_EFFORT)])
_CLAUDE_LIGHT_FALLBACK = _ENGINE_MODELS["claude"]["light_fallback"]
_AGY_EFFORT_SUFFIXES = tuple(_ENGINE_MODELS["agy"]["effort_suffixes"])
AGY_ADVANCED_PREFIX = _ENGINE_MODELS["agy"]["advanced_prefix"]
_AGY_LEVEL_MODELS = _ENGINE_MODELS["agy"]["level_models"]
_AGY_NEON_PREFIX = _AGY_LEVEL_MODELS["neon_high"].removesuffix("high")
_DEFAULT_CODEX_MODELS_CACHE = os.path.expanduser("~/.codex/models_cache.json")
_DEFAULT_CODEX_CONFIG = os.path.expanduser("~/.codex/config.toml")
CODEX_MODELS_CACHE = _DEFAULT_CODEX_MODELS_CACHE
CODEX_CONFIG = _DEFAULT_CODEX_CONFIG
_AGY_MODELS_CACHE = {"at": 0.0, "data": None}
_AGY_MODELS_LOCK = threading.Lock()
_AGY_MODELS_TTL = 300.0


def __getattr__(name: str):
    if name == "CLAUDE_MODELS":
        return tuple(model_catalog._runtime_catalog()["engines"]["claude"]["models"])
    if name == "AGY_FALLBACK_MODELS":
        return tuple(model_catalog._runtime_catalog()["engines"]["agy"]["fallback_models"])
    if name == "MODEL_EFFORT_CONTRACT":
        return model_catalog._runtime_catalog()["effort_contracts"]
    if name == "AGY_FAMILY_CONTRACT":
        return model_catalog._runtime_catalog()["agy_family_contracts"]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _catalog_attr(name: str):
    # Module attribute lookup honors both __getattr__ and legacy monkeypatches.
    return getattr(sys.modules[__name__], name)

# 사용자 에이전트 등록(활성화) + Auto 모드 가중치 비율 기본값:
# Claude는 기본 등록, Codex·Agy는 사용자 옵션(opt-in).
DEFAULT_AUTO_POOL = {
    "claude": {"enabled": True, "weight": 3},
    "codex": {"enabled": False, "weight": 6},
    "agy": {"enabled": False, "weight": 1},
}

# 엔진별 경량 모델(보조·요약·렌즈·완화 해석) 기본값 — 모두 opt-in. 켜면 보조 단계에 지정 모델을 쓴다.
DEFAULT_LIGHT_MODELS = {
    "claude": {"enabled": False, "model": _CLAUDE_LIGHT_FALLBACK["model"], "effort": "medium"},
    "codex": {"enabled": False, "model": CODEX_SOL_MODEL, "effort": CODEX_SOL_MIN_EFFORT},
    "agy": {"enabled": False, "model": _AGY_LEVEL_MODELS["neon_medium"], "effort": ""},
}

# 엔진별 심층 모델(3-Axis 중간 축) 기본값 — 모두 opt-in. 켜면 고위험·대형 1차 리뷰 및 단일 심층 선택에 쓴다.
DEFAULT_DEEP_MODELS = {
    "claude": {"enabled": False, "model": "claude-opus-5-5", "effort": "high"},
    "codex": {"enabled": False, "model": CODEX_SOL_MODEL, "effort": "xhigh"},
    "agy": {"enabled": False, "model": _AGY_LEVEL_MODELS["neon_high"], "effort": ""},
}

# 엔진별 고급 모델(2-Tier) 기본값 — 모두 opt-in. 켜면 엄격 감사(2nd slot) · 독립 검증 · closure 에 쓴다.
DEFAULT_ADVANCED_MODELS = {
    "claude": {"enabled": False, "model": "claude-fable-5-2", "effort": "high"},
    "codex": {"enabled": False, "model": "gpt-6.2-astra", "effort": "high"},
    "agy": {"enabled": False, "model": _AGY_LEVEL_MODELS["carbon_high"], "effort": ""},
}


def _is_codex_sol(model: str) -> bool:
    return model == CODEX_SOL_MODEL


def _agy_family(model: str):
    for prefix, allowed in _catalog_attr("AGY_FAMILY_CONTRACT").items():
        if (model or "").startswith(prefix):
            return prefix, allowed
    return None


def is_agy_suffix_model(model: str) -> bool:
    """접미사가 effort 를 정하는 agy 모델인가 (알려진 계열이거나 -low…-max 로 끝남)."""
    return bool(_agy_family(model)) or (model or "").endswith(_AGY_EFFORT_SUFFIXES)


def model_efforts(engine: str, model: str):
    """그 모델이 허용하는 effort(agy 는 접미사) 튜플. 계약이 없는 모델이면 None."""
    if engine == "agy":
        fam = _agy_family(model)
        return fam[1] if fam else None
    return _catalog_attr("MODEL_EFFORT_CONTRACT").get(model or "")


def effort_contract_ok(engine: str, model: str, effort: str, *, require_explicit: bool = False) -> bool:
    """모델 · effort 조합이 계약을 지키는가. require_explicit 이면(실행 직전 게이트) codex 계약
    모델의 빈 effort 도 거부한다 — 빈 값은 config.toml 의 effort 가 새어 들어오기 때문이다."""
    model, effort = model or "", effort or ""
    if engine == "agy":
        fam = _agy_family(model)
        if not fam:
            return True
        return model[len(fam[0]):] in fam[1] and not effort
    allowed = model_efforts(engine, model)
    if not allowed:
        return True
    if not effort:
        return not (require_explicit and engine == "codex")
    return effort in allowed


def enforce_effort(engine: str, model: str, effort: str, default_effort: str = "") -> str:
    """계약 모델이면 effort 를 허용 집합 안으로 맞춘다. 빈 effort 는 CLI 기본(default_effort)이 허용될 때만
    빈 값으로 둔다. agy 접미사 모델은 언제나 ''. 계약 없는 모델은 그대로."""
    model, effort = model or "", effort or ""
    if engine == "agy" and is_agy_suffix_model(model):
        return ""
    allowed = _catalog_attr("MODEL_EFFORT_CONTRACT").get(model)
    if not allowed or effort in allowed:
        return effort
    if not effort and (default_effort or "") in allowed:
        return default_effort   # CLI 기본이 계약 안이면 그 값을 명시적으로 넘긴다
    return "high" if "high" in allowed else allowed[-1]


def enforce_agy_model(model: str) -> str:
    """알려진 agy 계열인데 접미사가 계약 밖이면 가장 가까운 허용 접미사로 올리거나 내린다
    (예: neon-low → neon-medium, carbon-xhigh → carbon-high). 그 밖은 그대로."""
    fam = _agy_family(model or "")
    if not fam:
        return model or ""
    prefix, allowed = fam
    suffix = model[len(prefix):]
    if suffix in allowed:
        return model
    rank = _EFFORT_ORDER.index(suffix) if suffix in _EFFORT_ORDER else len(_EFFORT_ORDER)
    lower = [a for a in allowed if _EFFORT_ORDER.index(a) <= rank]
    return prefix + (lower[-1] if lower else allowed[0])


def _runner(engine: str):
    return {"claude": claude_runner, "codex": codex_runner, "agy": agy_runner}.get(engine)


def engine_default_effort(engine: str) -> str:
    """effort 를 넘기지 않을 때 각 CLI 가 실제로 쓸 effort(runner 의 기본 → config → config.toml)."""
    if engine == "codex":
        return codex_config_default()["effort"]
    runner_default = _clean(getattr(_runner(engine), "EFFORT", None))
    return runner_default or _clean(config.CFG.get(f"{engine}_effort"))


def effective_model(engine: str, model: str) -> str:
    """runner 가 실제로 쓸 모델 — 빈 값이면 runner 기본(MODEL) → config → (codex) config.toml 모델."""
    if model:
        return model
    runner_default = _clean(getattr(_runner(engine), "MODEL", None)) or _clean(config.CFG.get(f"{engine}_model"))
    if engine == "codex":
        return runner_default or codex_config_default()["model"]
    return runner_default


def effective_effort(engine: str, model: str, effort: str) -> str:
    """runner 가 실제로 쓸 effort — 빈 값이면 runner 기본 effort. agy 접미사 모델은 언제나 ''."""
    if engine == "agy" and is_agy_suffix_model(effective_model(engine, model)):
        return ""
    return effort or engine_default_effort(engine)


def runner_opts(engine: str, model: str, effort: str) -> dict:
    """해석된 {model, effort} 를 runner 인자로. 빈 effort 를 None 으로 바꾸면 runner 가 config 의
    effort 를 되살리므로, agy 접미사 모델은 '' 를 보존하고 계약 모델은 허용 집합으로 맞춘다.
    모델이 비면 runner 가 쓸 기본 모델(effective_model) 기준으로 계약을 적용한다."""
    model, effort = model or "", effort or ""
    if engine == "agy":
        run_model = enforce_agy_model(effective_model("agy", model))
        if is_agy_suffix_model(run_model):
            return {"model": run_model, "effort": ""}
        return {"model": model or None, "effort": effort or None}
    run_model = effective_model(engine, model)
    if run_model:
        effort = enforce_effort(engine, run_model, effort, engine_default_effort(engine))
    return {"model": model or None, "effort": effort or None}


def agy_models_verified(force: bool = False) -> list[str]:
    """`agy models` CLI 로 **확인된** 모델 ID 목록(5분 캐시). 조회에 실패하면 [] — 실행 게이트는
    이 목록을 쓴다(확인 못 하면 고급 모델은 Fail-Closed)."""
    now = time.time()
    with _AGY_MODELS_LOCK:
        if not force and _AGY_MODELS_CACHE["data"] is not None and now - _AGY_MODELS_CACHE["at"] < _AGY_MODELS_TTL:
            return list(_AGY_MODELS_CACHE["data"])
        found: list[str] = []
        bin_path = config.resolve_bin(config.CFG.get("agy_bin") or "agy")
        if os.path.isabs(bin_path) and os.path.isfile(bin_path) and os.access(bin_path, os.X_OK):
            try:
                proc = subprocess.run(
                    [bin_path, "models"],
                    capture_output=True, text=True, timeout=5,
                    env=config.subprocess_env(),
                )
                if proc.returncode == 0:
                    for raw in proc.stdout.splitlines():
                        clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|\r", "", raw).strip()
                        if not clean or clean.startswith("Fetching"):
                            continue
                        tok = clean.split()[0]
                        if _MODEL_RE.match(tok) and tok not in found:
                            found.append(tok)
            except (OSError, subprocess.SubprocessError):
                pass
        _AGY_MODELS_CACHE["at"] = now
        _AGY_MODELS_CACHE["data"] = list(found)
        return list(found)


def agy_models(force: bool = False) -> list[str]:
    """대시보드 선택지용 agy 모델 목록 — 확인된 목록, 조회 실패 시에만 프리셋(AGY_FALLBACK_MODELS).
    프리셋은 '쓸 수 있다'는 확인이 아니다: 실행 게이트는 agy_models_verified 를 쓴다."""
    found = agy_models_verified(force)
    return list(found) if found else list(_catalog_attr("AGY_FALLBACK_MODELS"))


def _codex_home_path(explicit: str | None, module_default: str, orig_default: str, filename: str) -> str:
    """Resolve Codex config/cache file honoring explicit path, test patch, and runner CODEX_HOME env."""
    if explicit:
        return explicit
    if module_default != orig_default:
        return module_default
    codex_home = _clean(config.subprocess_env().get("CODEX_HOME"))
    if codex_home:
        return os.path.join(os.path.expanduser(codex_home), filename)
    return module_default


def codex_models(path: str = None) -> list:
    """[{slug, efforts}] — codex 모델 목록(CODEX_HOME 또는 ~/.codex/models_cache.json) 중 보이는 것, 우선순위 순.
    이름을 코드에 박지 않아야 codex 가 새 모델을 내도 따라간다. 목록이 없으면 []."""
    target = _codex_home_path(path, CODEX_MODELS_CACHE, _DEFAULT_CODEX_MODELS_CACHE, "models_cache.json")
    try:
        with open(target, encoding="utf-8") as f:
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
    """codex 가 -m 없이 쓰는 모델 · effort — CODEX_HOME 또는 ~/.codex/config.toml 맨 위 키. 못 읽으면 빈 값.
    tomllib(3.11+)으로 읽고, 없거나 파일이 TOML 로 깨졌으면 첫 [표] 전까지 "…" · '…' 문자열만 본다."""
    out = {"model": "", "effort": ""}
    target = _codex_home_path(path, CODEX_CONFIG, _DEFAULT_CODEX_CONFIG, "config.toml")
    try:
        with open(target, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return out
    try:
        import tomllib
        data = tomllib.loads(text)
    except Exception:  # noqa: BLE001 - ImportError(3.10) 또는 TOMLDecodeError → 줄 단위로 읽는다
        data = None
    if isinstance(data, dict):
        for key, name in (("model", "model"), ("model_reasoning_effort", "effort")):
            if isinstance(data.get(key), str):
                out[name] = data[key]
        return out
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            break
        m = re.match(r"""^(model|model_reasoning_effort)\s*=\s*(?:"([^"]*)"|'([^']*)')""", s)
        if m:
            out["model" if m.group(1) == "model" else "effort"] = m.group(2) if m.group(2) is not None else m.group(3)
    return out


def _clean(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def is_review_mode_ready(engine: str, c=None) -> bool:
    """C1 + H3: 'auto' requires >=1 registered AND ready engine; single engine checks registration when pool configured."""
    avail = availability()
    if engine == AUTO_ENGINE:
        if c is not None:
            reg = registered_engines(c)
            return any(avail.get(e, {}).get("ready") for e in reg)
        return any(avail.get(e, {}).get("ready") for e in ENGINES)
    if engine not in ENGINES:
        return False
    if c is not None and is_auto_pool_configured(c) and engine not in registered_engines(c):
        return False
    return bool(avail.get(engine, {}).get("ready"))


# ── agy 모델 목록 · 기본값 ───────────────────────────────────────────────────────
# agy 는 모델을 「계열 + effort」로 고른다. `agy models` 는 effort 가 붙은 이름(gemini-4-hydrogen-high)을
# 늘어놓지만 `--model gemini-4-hydrogen --effort high` 도 같은 것을 고른다. 붙은 이름에 다른 effort 를
# 같이 주거나, 계열에 없는 effort 를 주면 agy 는 시작도 않고 실패한다. 그래서 목록을 계열로 묶어 모델 칸은
# 계열을, effort 칸은 그 계열이 가진 effort 를 고르게 한다(codex 목록과 같은 모양).
# 목록 · 기본값은 agy 서버에 물어야 해서(한 번에 몇 초) DB meta 에 받아 두고 모두 그것을 읽는다 —
# 대시보드는 뒤에서 새로 받고, 리뷰 · 요약은 막 돌기 전에 오래됐으면 그 자리에서 새로 받는다.
AGY_CATALOG_TTL = 600.0   # 이보다 오래된 목록 · 기본값은 다시 묻는다(agy 에서 /model 로 기본을 바꿨을 수 있다)
AGY_RETRY = 120.0         # 대시보드: 못 받았으면 이만큼 뒤에 다시 묻는다
_AGY_LABEL_EFFORT = re.compile(r"\(([^()]+)\)\s*$")   # 'Gemini 4 Hydrogen (XHigh)' 의 XHigh
_AGY_BG = {"lock": threading.Lock(), "tried": 0.0}


def _no_agy_catalog() -> dict:
    return {"at": 0.0, "models": [], "default": {"model": "", "effort": ""}}


def _agy_split(slug: str, effort) -> tuple:
    """effort 가 붙은 이름을 (계열, effort) 로. 이름 끝이 '-<effort>' 가 아니면 (이름, '')."""
    effort = _clean(effort).lower()
    if effort in AGY_EFFORTS and slug.endswith("-" + effort) and len(slug) > len(effort) + 1:
        return slug[:-len(effort) - 1], effort
    return slug, ""


def parse_agy_models(text: str) -> list:
    """`agy models` 출력(줄마다 '이름<TAB>라벨')을 계열로 묶는다 → [{slug, efforts}], agy 가 늘어놓은 순서.
    라벨 끝 '(High)' 와 이름 끝 '-high' 가 맞을 때만 effort 변형으로 본다. 아니면 그 이름 하나가 모델이다."""
    fams = {}
    for line in (text or "").splitlines():
        slug, tab, label = line.partition("\t")
        slug = slug.strip()
        if not tab or not _MODEL_RE.match(slug):
            continue
        m = _AGY_LABEL_EFFORT.search(label)
        base, effort = _agy_split(slug, m.group(1) if m else "")
        fam = fams.setdefault(base, {"slug": base, "efforts": []})
        if effort and effort not in fam["efforts"]:
            fam["efforts"].append(effort)
    for fam in fams.values():
        fam["efforts"].sort(key=AGY_EFFORTS.index)
    return list(fams.values())


def parse_agy_default(text: str) -> dict:
    """`agy -p /model --output-format json` → {model: 계열, effort} — 모델을 주지 않으면 agy 가 쓰는 것."""
    try:
        obj = json.loads(text or "null")
    except ValueError:
        obj = None
    cmd = obj.get("command") if isinstance(obj, dict) else None
    data = cmd.get("data") if isinstance(cmd, dict) else None
    data = data if isinstance(data, dict) else {}
    slug = _clean(data.get("id"))
    if not _MODEL_RE.match(slug):
        return {"model": "", "effort": ""}
    model, effort = _agy_split(slug, data.get("effort"))
    if not effort and _clean(data.get("effort")).lower() in AGY_EFFORTS:
        effort = _clean(data.get("effort")).lower()
    return {"model": model, "effort": effort}


def fetch_agy_catalog():
    """agy 에 모델 목록과 지금 기본값을 묻는다 — 둘 다 토큰을 쓰지 않는다. 목록을 못 받으면 None."""
    models = parse_agy_models(agy_runner.query("models"))
    if not models:
        return None
    default = parse_agy_default(agy_runner.query("-p", "/model", "--output-format", "json"))
    return {"at": time.time(), "models": models, "default": default}


def _read_agy_catalog(c) -> dict:
    try:
        data = json.loads(db.get_meta(c, db.AGY_CATALOG) or "null")
    except (sqlite3.Error, ValueError):   # meta 테이블이 아직 없거나 값이 깨졌다
        data = None
    out = _no_agy_catalog()
    if not isinstance(data, dict):
        return out
    # 이름은 CLI 인자로 넘어가므로 저장된 것도 다시 거른다
    out["models"] = [{"slug": m["slug"], "efforts": [e for e in m.get("efforts") or [] if e in AGY_EFFORTS]}
                     for m in data.get("models") or []
                     if isinstance(m, dict) and isinstance(m.get("slug"), str) and _MODEL_RE.match(m["slug"])]
    d = data.get("default") if isinstance(data.get("default"), dict) else {}
    model, effort = _clean(d.get("model")), _clean(d.get("effort"))
    out["default"] = {"model": model if _MODEL_RE.match(model) else "",
                      "effort": effort if effort in AGY_EFFORTS else ""}
    at = data.get("at")
    out["at"] = float(at) if isinstance(at, (int, float)) and out["models"] else 0.0
    return out


def _save_agy_catalog(c, cat: dict):
    db.set_meta(c, db.AGY_CATALOG, json.dumps(cat, ensure_ascii=False))


def agy_catalog(c=None, fresh: bool = False) -> dict:
    """받아 둔 agy 모델 목록 · 기본값 {at, models, default}. 받은 적이 없으면 빈 목록.

    fresh 는 리뷰 · 요약을 막 돌리려는 참에 쓴다 — 목록이 오래됐으면 그 자리에서 새로 받고, 못 받으면
    빈 목록을 돌려준다. 오래된 기본값을 --model 로 못 박느니 agy 가 고르게 둔다."""
    if c is None:
        try:
            with db.connect() as conn:
                return agy_catalog(conn, fresh)
        except sqlite3.Error:
            return _no_agy_catalog()
    cat = _read_agy_catalog(c)
    if fresh and time.time() - cat["at"] >= AGY_CATALOG_TTL:
        got = fetch_agy_catalog()
        if not got:
            return _no_agy_catalog()
        _save_agy_catalog(c, got)
        return _read_agy_catalog(c)
    return cat


def refresh_agy_catalog_soon(cat: dict) -> bool:
    """대시보드용 — 받아 둔 목록이 오래됐으면 뒤에서 새로 받는다. 대시보드는 5초마다 묻는데 agy 는 몇 초
    걸려서, 받는 동안은 있던 목록을 그대로 보여 주고 다음 폴링에 새 목록이 나온다. 새로 받기 시작하면 True."""
    now = time.time()
    if now - (cat or {}).get("at", 0.0) < AGY_CATALOG_TTL or now - _AGY_BG["tried"] < AGY_RETRY:
        return False
    if not is_ready("agy") or not _AGY_BG["lock"].acquire(blocking=False):
        return False
    _AGY_BG["tried"] = now
    target_db = config.CFG.get("db_path")

    def work():
        try:
            got = fetch_agy_catalog()
            if got and target_db and config.CFG.get("db_path") == target_db and os.path.isfile(target_db):
                with db.connect() as c:
                    _save_agy_catalog(c, got)
        except (OSError, sqlite3.Error):
            pass
        finally:
            _AGY_BG["lock"].release()

    threading.Thread(target=work, name="agy-catalog", daemon=True).start()
    return True


def normalize_defaults(data, strict: bool = False):
    """{engine, <엔진>:{model,effort} …} 로 다듬는다. 빈 모델은 Claude 만 config 값으로 채우고
    codex · agy 는 '그 CLI 기본' 이라는 뜻으로 둔다.
    strict 면 틀린 값이 하나라도 있을 때 None(대시보드 저장), 아니면 틀린 칸만 기본값으로(읽기)."""
    bad = not isinstance(data, dict)
    data = data if isinstance(data, dict) else {}
    engine = data.get("engine")
    if engine not in REVIEW_MODES:
        bad, engine = True, "claude"
    out = {"engine": engine}
    for eng in ENGINES:
        efforts = EFFORTS[eng]
        if eng in data and not isinstance(data.get(eng), dict):
            bad = True
        part = data.get(eng) if isinstance(data.get(eng), dict) else {}
        model, effort = _clean(part.get("model")), _clean(part.get("effort"))
        if model and model != LATEST and not _MODEL_RE.match(model):
            bad, model = True, ""
        if eng != "codex" and model == LATEST:   # '최신' 은 목록이 있는 codex 만
            bad, model = True, ""
        if eng == "claude" and not model:
            model = _clean(config.CFG.get("claude_model")) or _catalog_attr("CLAUDE_MODELS")[0]
        if effort and effort not in efforts:
            bad, effort = True, ""
        # 모델 자체의 effort · 접미사 계약 (Sol high/xhigh, Opus medium~xhigh, Fable · Astra medium/high …)
        if eng == "agy" and _agy_family(model):
            if not effort_contract_ok("agy", model, ""):
                bad, model = True, enforce_agy_model(model)  # strict 거부, 읽기는 가장 가까운 허용 접미사로 보정
            effort = ""                        # 접미사가 effort — 따로 넘기지 않는다
        elif effort and not effort_contract_ok(eng, model, effort):
            bad, effort = True, enforce_effort(eng, model, effort)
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


def normalize_auto_pool(data, strict: bool = False):
    """Normalize per-engine registration (`enabled`) and Auto-mode ratio (`weight`).

    Defaults: claude enabled=True (default), codex/agy enabled=False (opt-in).
    At least one engine must be enabled with weight >= 1.
    """
    bad = not isinstance(data, dict)
    data = data if isinstance(data, dict) else {}
    out = {}
    for eng in ENGINES:
        dflt = DEFAULT_AUTO_POOL[eng]
        if eng in data and not isinstance(data.get(eng), dict):
            bad = True
        part = data.get(eng) if isinstance(data.get(eng), dict) else {}
        raw_en = part.get("enabled", dflt["enabled"])
        if not isinstance(raw_en, bool):
            bad = True
            enabled = bool(dflt["enabled"])
        else:
            enabled = raw_en
        raw_w = part.get("weight", dflt["weight"])
        try:
            weight = int(raw_w)
        except (TypeError, ValueError):
            bad = True
            weight = dflt["weight"]
        if weight < 0 or weight > 100:
            bad = True
            weight = dflt["weight"]
        if enabled and weight < 1:
            bad = True
            weight = max(1, dflt["weight"])
        out[eng] = {"enabled": enabled, "weight": weight}
    if not any(out[e]["enabled"] and out[e]["weight"] >= 1 for e in ENGINES):
        bad = True
        out["claude"] = {"enabled": True, "weight": max(1, out["claude"]["weight"])}
    return None if strict and bad else out


def is_auto_pool_configured(c) -> bool:
    return bool(db.get_meta(c, db.AUTO_POOL))


def auto_pool(c) -> dict:
    raw = db.get_meta(c, db.AUTO_POOL)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return normalize_auto_pool(data if isinstance(data, dict) else DEFAULT_AUTO_POOL)


def save_auto_pool(c, data):
    clean = normalize_auto_pool(data, strict=True)
    if clean is None:
        return None
    prev = auto_pool(c) if is_auto_pool_configured(c) else None
    db.set_meta(c, db.AUTO_POOL, json.dumps(clean, ensure_ascii=False))
    # L1: pool이 실제로 바뀌었을 때만 RR 상태 리셋 (모델/effort만 저장 시 비율 진행 보존)
    if prev != clean:
        db.set_meta(c, db.AUTO_RR_STATE, "{}")
        db.set_meta(c, db.AUTO_STAGE_RR_STATE, "{}")
    return clean


def _normalize_tier_models(data, defaults: dict, strict: bool = False):
    """엔진별 심층/고급 모델 {enabled, model, effort} 를 다듬는다.
    strict 면 틀린 값이 하나라도 있을 때 None(대시보드 저장), 아니면 틀린 칸만 기본값으로(읽기).
    루트나 엔진 칸이 dict 가 아니면(예: "advanced": [], {"codex": true}) strict 에서 거부한다."""
    bad = not isinstance(data, dict)
    data = data if isinstance(data, dict) else {}
    out = {}
    for eng in ENGINES:
        dflt = defaults[eng]
        if eng in data and not isinstance(data.get(eng), dict):
            bad = True
        part = data.get(eng) if isinstance(data.get(eng), dict) else {}
        raw_en = part.get("enabled", dflt["enabled"])
        if isinstance(raw_en, bool):
            enabled = raw_en
        else:
            bad, enabled = True, bool(dflt["enabled"])
        default_model = enforce_agy_model(dflt["model"]) if eng == "agy" else dflt["model"]
        raw_model = part.get("model", default_model)
        if raw_model is not None and not isinstance(raw_model, str):
            bad, raw_model = True, default_model
        model = _clean(raw_model)
        if model and (model == LATEST or not _MODEL_RE.match(model)):
            bad, model = True, ""
        if not model:
            if enabled:
                bad = True
            model = default_model
        default_effort = dflt["effort"]
        if eng != "agy":
            default_effort = enforce_effort(eng, model, default_effort or "high")
        raw_eff = part.get("effort", default_effort)
        if raw_eff is not None and not isinstance(raw_eff, str):
            bad, raw_eff = True, default_effort
        effort = _clean(raw_eff)
        if eng == "agy":
            fam = _agy_family(model)
            if fam or model.endswith(_AGY_EFFORT_SUFFIXES):
                suffix_ok = (model[len(fam[0]):] in fam[1] if fam else
                             model.rsplit("-", 1)[-1] in BUILTIN_AGY_FAMILY_CONTRACT[_AGY_NEON_PREFIX])
                if not suffix_ok:
                    bad = True
                    model, effort = default_model, default_effort
                elif effort:
                    bad, effort = True, ""
            elif effort and effort not in ADVANCED_EFFORTS:
                bad, effort = True, ""
        else:
            if not effort:
                effort = default_effort
            elif effort not in ADVANCED_EFFORTS or not effort_contract_ok(eng, model, effort):
                bad, effort = True, default_effort
        out[eng] = {"enabled": enabled, "model": model, "effort": effort}
    return None if strict and bad else out


def normalize_advanced_models(data, strict: bool = False):
    """엔진별 고급 모델 설정 정규화. strict=True 면 잘못된 항목에 None (원자적 거부)."""
    return _normalize_tier_models(data, DEFAULT_ADVANCED_MODELS, strict=strict)


def normalize_light_models(data, strict: bool = False):
    """엔진별 경량 모델 설정 정규화. strict=True 면 잘못된 항목에 None (원자적 거부)."""
    return _normalize_tier_models(data, DEFAULT_LIGHT_MODELS, strict=strict)


def light_models(c) -> dict:
    raw = db.get_meta(c, db.LIGHT_MODELS)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return normalize_light_models(data if isinstance(data, dict) else DEFAULT_LIGHT_MODELS)


def save_light_models(c, data):
    """대시보드 저장. 틀린 값이 있으면 아무것도 바꾸지 않고 None."""
    clean = normalize_light_models(data, strict=True)
    if clean is None:
        return None
    db.set_meta(c, db.LIGHT_MODELS, json.dumps(clean, ensure_ascii=False))
    return clean


def resolve_light(light_cfg: dict, engine: str) -> dict:
    """대시보드 표시용 — 이 엔진의 경량 모델 {enabled, model, effort}."""
    part = ((light_cfg or {}).get(engine) or {}) if isinstance(light_cfg, dict) else {}
    dflt = DEFAULT_LIGHT_MODELS.get(engine) or {"enabled": False, "model": "", "effort": ""}
    model = _clean(part.get("model")) or dflt["model"]
    effort = _clean(part.get("effort"))
    if engine == "agy" and model.endswith(_AGY_EFFORT_SUFFIXES):
        effort = ""
    elif engine != "agy":
        effort = effort if effort in ADVANCED_EFFORTS else (dflt["effort"] or "medium")
    return {"enabled": bool(part.get("enabled")), "model": model, "effort": effort}


def normalize_deep_models(data, strict: bool = False):
    """엔진별 심층 모델 설정 정규화. strict=True 면 잘못된 항목에 None (원자적 거부)."""
    return _normalize_tier_models(data, DEFAULT_DEEP_MODELS, strict=strict)


def deep_models(c) -> dict:
    raw = db.get_meta(c, db.DEEP_MODELS)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return normalize_deep_models(data if isinstance(data, dict) else DEFAULT_DEEP_MODELS)


def save_deep_models(c, data):
    """대시보드 저장. 틀린 값이 있으면 아무것도 바꾸지 않고 None."""
    clean = normalize_deep_models(data, strict=True)
    if clean is None:
        return None
    db.set_meta(c, db.DEEP_MODELS, json.dumps(clean, ensure_ascii=False))
    return clean


def resolve_deep(deep_cfg: dict, engine: str) -> dict:
    """대시보드 표시용 — 이 엔진의 심층 모델 {enabled, model, effort}."""
    part = ((deep_cfg or {}).get(engine) or {}) if isinstance(deep_cfg, dict) else {}
    dflt = DEFAULT_DEEP_MODELS.get(engine) or {"enabled": False, "model": "", "effort": ""}
    model = _clean(part.get("model")) or dflt["model"]
    effort = _clean(part.get("effort"))
    if engine == "agy" and model.endswith(_AGY_EFFORT_SUFFIXES):
        effort = ""
    elif engine != "agy":
        effort = effort if effort in ADVANCED_EFFORTS else (dflt["effort"] or "high")
    return {"enabled": bool(part.get("enabled")), "model": model, "effort": effort}


def advanced_models(c) -> dict:
    raw = db.get_meta(c, db.ADVANCED_MODELS)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return normalize_advanced_models(data if isinstance(data, dict) else DEFAULT_ADVANCED_MODELS)


def save_advanced_models(c, data):
    """대시보드 저장. 틀린 값이 있으면 아무것도 바꾸지 않고 None."""
    clean = normalize_advanced_models(data, strict=True)
    if clean is None:
        return None
    db.set_meta(c, db.ADVANCED_MODELS, json.dumps(clean, ensure_ascii=False))
    return clean


def resolve_advanced(adv_cfg: dict, engine: str) -> dict:
    """대시보드 표시용 — 이 엔진의 고급 모델 {enabled, model, effort}."""
    part = ((adv_cfg or {}).get(engine) or {}) if isinstance(adv_cfg, dict) else {}
    dflt = DEFAULT_ADVANCED_MODELS.get(engine) or {"enabled": False, "model": "", "effort": ""}
    model = _clean(part.get("model")) or dflt["model"]
    effort = _clean(part.get("effort"))
    if engine == "agy" and model.endswith(_AGY_EFFORT_SUFFIXES):
        effort = ""
    elif engine != "agy":
        effort = effort if effort in ADVANCED_EFFORTS else "high"
    return {"enabled": bool(part.get("enabled")), "model": model, "effort": effort}


def registered_engines(c) -> list[str]:
    pool = auto_pool(c)
    return [e for e in ENGINES if pool.get(e, {}).get("enabled")]


def swrr_pick(
    weights: dict[str, int],
    state: dict[str, int] | None = None,
    *,
    exclude: set[str] | None = None,
) -> tuple[str | None, dict[str, int]]:
    """Nginx Smooth Weighted Round-Robin (deterministic, zero-clustering ratio balancer)."""
    excluded = set(exclude or ())
    active = {e: int(w) for e, w in weights.items() if int(w) > 0 and e not in excluded}
    if not active:
        return None, dict(state or {})
    cur = {e: int((state or {}).get(e, 0)) for e in active}
    total = sum(active.values())
    for e, w in active.items():
        cur[e] += w
    order_idx = {e: i for i, e in enumerate(ENGINES)}
    chosen = max(active.keys(), key=lambda e: (cur[e], active[e], -order_idx.get(e, 99)))
    cur[chosen] -= total
    next_state = dict(state or {})
    next_state.update(cur)
    return chosen, next_state


def _repo_allowed_engines(repo_policy: dict | None) -> set[str] | None:
    if not isinstance(repo_policy, dict):
        return None
    allowed = repo_policy.get("allowed_engines")
    if isinstance(allowed, list) and allowed:
        return set(str(x) for x in allowed)
    return None


def _eligible_weights(
    c,
    availability_fn=None,
    repo_policy: dict | None = None,
    *,
    exclude_cooldowns: bool = True,
) -> dict[str, int]:
    """registered + ready (+ repo-allowed) 엔진의 Auto 가중치.
    exclude_cooldowns=True 일 때 쿨다운 중이지 않은 엔진이 하나라도 남아 있으면 쿨다운 엔진을 자동 우회한다."""
    pool = auto_pool(c)
    avail = (availability_fn or availability)()
    allowed_engs = _repo_allowed_engines(repo_policy)
    base = {
        e: int(pool[e]["weight"])
        for e in ENGINES
        if pool.get(e, {}).get("enabled")
        and int(pool[e].get("weight") or 0) > 0
        and avail.get(e, {}).get("ready")
        and (allowed_engs is None or e in allowed_engs)
    }
    if not base or not exclude_cooldowns:
        return base
    cooled = set(active_cooldowns(c).keys())
    if not cooled:
        return base
    fresh = {e: w for e, w in base.items() if e not in cooled}
    return fresh or base


def _load_rr_state(c, key: str) -> dict:
    raw_state = db.get_meta(c, key)
    try:
        state = json.loads(raw_state) if raw_state else {}
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _deep_enabled_set(c) -> set[str]:
    return {e for e, v in deep_models(c).items() if (v or {}).get("enabled")}


def _advanced_enabled_set(c) -> set[str]:
    return {e for e, v in advanced_models(c).items() if (v or {}).get("enabled")}


def _prefer_subset(weights: dict[str, int], exclude: set[str] | None, prefer: set[str] | None) -> dict[str, int]:
    """prefer 엔진이 (exclude 를 뺀) 후보와 겹치면 그 부분집합만, 아니면 전체 후보."""
    if not prefer:
        return weights
    excluded = set(exclude or ())
    sub = {e: w for e, w in weights.items() if e in prefer and e not in excluded}
    return sub or weights


def pick_auto_engine(
    c,
    *,
    exclude: set[str] | None = None,
    commit_state: bool = True,
    availability_fn=None,
    repo_policy: dict | None = None,
    state_key: str | None = None,
    prefer_engines: set[str] | None = None,
) -> str | None:
    """Pick the next Auto-mode engine from registered + ready (+ repo-allowed) engines via SWRR.

    state_key 기본은 1차 리뷰 SWRR(db.AUTO_RR_STATE). 보조 단계는 db.AUTO_STAGE_RR_STATE 를 넘겨
    1차 리뷰 비율(3:6:1)을 왜곡하지 않는다. prefer_engines 가 후보와 겹치면 그 안에서 먼저 고른다."""
    key = state_key or db.AUTO_RR_STATE
    weights = _eligible_weights(c, availability_fn, repo_policy)
    if not weights:
        return None
    weights = _prefer_subset(weights, exclude, prefer_engines)
    # L1: BEGIN IMMEDIATE around RR read-modify-write when committing outside an active tx
    use_tx = bool(commit_state and not c.in_transaction)
    try:
        if use_tx:
            c.execute("BEGIN IMMEDIATE")
        state = _load_rr_state(c, key)
        chosen, next_state = swrr_pick(weights, state, exclude=exclude)
        if chosen and commit_state:
            db.set_meta(c, key, json.dumps(next_state, ensure_ascii=False))
        if use_tx:
            c.execute("COMMIT")
        return chosen
    except Exception:
        if use_tx and c.in_transaction:
            c.execute("ROLLBACK")
        raise


def _clamp_advanced_effort(effort: str) -> str:
    return effort if effort in ADVANCED_EFFORTS else "high"


def resolve_auto_slot(
    c,
    engine: str,
    *,
    tier: str = "",
    stage: str = "",
    role: str = "",
    model_axis: str = "",
    use_advanced: bool = False,
    use_deep: bool = False,
    has_blocking: bool = True,
    codex_models_fn=None,
    agy_models_fn=None,
) -> dict:
    """Resolve a policy model axis or infer the axis for a legacy caller."""
    blocking_verify = stage == "verify" and has_blocking
    audit = role == "audit"
    if model_axis:
        if model_axis == "standard":
            model_axis = "base"
        if model_axis not in ("light", "base", "deep", "advanced"):
            raise ValueError(f"unknown model axis: {model_axis!r}")
        want_adv = model_axis == "advanced"
        want_deep = model_axis in ("deep", "advanced")
        is_light = model_axis == "light"
        if model_axis == "base":
            level = "mid"
        elif is_light:
            level = "light"
        elif want_adv and blocking_verify and not audit:
            level = "blocking"
        else:
            level = "deep"
    else:
        want_adv = bool(use_advanced)
        want_deep = bool(
            use_deep or want_adv or audit or stage == "closure"
            or (not stage and tier in ("deep_single", "large"))
        )
        is_light = (
            (not want_adv and not want_deep)
            and (tier == "light" or stage in ("review_lens", "merge", "relax_infer", "comment_digest"))
        )
        if audit:
            level = "deep"
        elif is_light:
            level = "light"
        elif blocking_verify:
            level = "blocking"
        elif want_deep:
            level = "deep"
        else:
            level = "mid"

    adv = (advanced_models(c).get(engine) or {}) if want_adv else {}
    if adv.get("enabled"):
        model = adv.get("model") or DEFAULT_ADVANCED_MODELS[engine]["model"]
        adv_effort = _clamp_advanced_effort(adv.get("effort") or "high")
        if engine in ("claude", "codex"):
            # 고급 모델 자체의 계약도 지킨다(예: 고급 칸에 Sol 을 넣었으면 medium 대신 high).
            # require_verified_model: 확인된 모델 목록에서 찾지 못하면 게이트가 보류한다(사용자 지정 ID 포함)
            return {"engine": engine, "model": model, "effort": enforce_effort(engine, model, adv_effort),
                    "require_verified_model": True}
        effort = "" if is_agy_suffix_model(model) else adv_effort
        return {"engine": engine, "model": model, "effort": effort, "require_verified_model": True}

    deep = (deep_models(c).get(engine) or {}) if want_deep else {}
    if deep.get("enabled"):
        model = deep.get("model") or DEFAULT_DEEP_MODELS[engine]["model"]
        deep_effort = _clamp_advanced_effort(deep.get("effort") or DEFAULT_DEEP_MODELS[engine]["effort"] or "high")
        if engine in ("claude", "codex"):
            return {"engine": engine, "model": model, "effort": enforce_effort(engine, model, deep_effort),
                    "require_verified_model": True}
        effort = "" if is_agy_suffix_model(model) else deep_effort
        return {"engine": engine, "model": model, "effort": effort, "require_verified_model": True}

    defaults = review_defaults(c)
    opts = resolve(defaults, engine)
    model = opts.get("model") or ""
    effort = opts.get("effort") or ""
    if is_light:
        light = light_models(c).get(engine) or {}
        if light.get("enabled"):
            l_model = light.get("model") or DEFAULT_LIGHT_MODELS[engine]["model"]
            l_effort = _clamp_advanced_effort(light.get("effort") or DEFAULT_LIGHT_MODELS[engine]["effort"] or "medium")
            if engine in ("claude", "codex"):
                return {"engine": engine, "model": l_model, "effort": enforce_effort(engine, l_model, l_effort),
                        "require_verified_model": True}
            effort_out = "" if is_agy_suffix_model(l_model) else l_effort
            return {"engine": engine, "model": l_model, "effort": effort_out, "require_verified_model": True}
    if engine == "claude":
        if level == "light":
            model, effort = _CLAUDE_LIGHT_FALLBACK["model"], _CLAUDE_LIGHT_FALLBACK["effort"]
        elif level == "mid":
            effort = "medium"
        elif level == "blocking":
            effort = "high"
        else:
            effort = effort if effort in ("high", "xhigh") else "high"
        effort = enforce_effort("claude", model, effort, engine_default_effort("claude"))
    elif engine == "codex":
        if not model or _is_codex_sol(model):
            # gpt-6.2-sol(또는 모델 미지정 = codex 기본) 계약: low/medium/high/xhigh (max/ultra 제외).
            # light/mid → medium, blocking → high, deep → high/xhigh 후 실효 계약(enforce_effort)으로 맞춘다.
            sol = model or CODEX_SOL_MODEL
            if level in ("light", "mid"):
                effort = "medium"
            elif level == "blocking":
                effort = "high"
            else:
                effort = effort if effort in ("high", "xhigh") else "high"
            effort = enforce_effort("codex", sol, effort)
        else:
            if level == "light":
                effort = "low"
            elif level == "mid":
                effort = "medium"
            elif level == "blocking":
                effort = "high"
            else:
                effort = effort if effort in ("high", "xhigh") else "high"
            # M6: verify scaled effort is actually supported by the resolved codex model
            listed = (codex_models_fn or codex_models)()
            supported = next((m.get("efforts") for m in listed if m.get("slug") == model), None)
            if effort and supported and effort not in supported:
                effort = ""
            effort = enforce_effort("codex", model, effort, engine_default_effort("codex"))
    elif engine == "agy":
        require_verified = False
        avail_agy = set((agy_models_fn or agy_models)() or [])
        eff_agy = effective_model("agy", model)
        neon = eff_agy.startswith(_AGY_NEON_PREFIX)
        neon_medium = _AGY_LEVEL_MODELS["neon_medium"]
        neon_high = _AGY_LEVEL_MODELS["neon_high"]
        neon_xhigh = _AGY_LEVEL_MODELS["neon_xhigh"]
        if level in ("light", "mid"):
            if ((not model or model in (neon_high, neon_xhigh)) and neon_medium in avail_agy
                    and effort_contract_ok("agy", neon_medium, "")):
                model = neon_medium
                eff_agy = model
        elif level == "blocking":
            # 차단 verify 는 기본 모델이 비었거나(runner 기본 포함) Neon 인 경우에만 Neon-high 를 요구한다.
            # config.agy_model 등에 사용자 지정 비-Neon 모델이나 Neon-xhigh 가 설정돼 있으면 유지한다(S1·M2).
            if not eff_agy or (neon and eff_agy != neon_xhigh):
                model = enforce_agy_model(neon_high)
                eff_agy = model
            require_verified = eff_agy.startswith(_AGY_NEON_PREFIX)
        else:
            if (model != neon_xhigh and (not model or neon) and neon_high in avail_agy
                    and effort_contract_ok("agy", neon_high, "")):
                model = neon_high
                eff_agy = model
        if is_agy_suffix_model(eff_agy):
            effort = ""
        elif level == "light":
            effort = "low"
        elif level == "mid":
            effort = "medium"
        elif level == "blocking":
            effort = "high"
        if require_verified:
            return {"engine": engine, "model": model, "effort": effort, "require_verified_model": True}
    return {"engine": engine, "model": model, "effort": effort}


def auto_reviewers_for_tier(
    c,
    policy: dict,
    tier: str,
    *,
    commit_state: bool = True,
    availability_fn=None,
    repo_policy: dict | None = None,
    codex_models_fn=None,
    agy_models_fn=None,
    prefer_exclude: set[str] | None = None,
    force_model_axis: str = "",
) -> list[dict]:
    """Build tier reviewer slot configs strictly from registered + ready (+ repo-allowed) engines.

    Slot 0(primary): 1차 리뷰 SWRR(db.AUTO_RR_STATE) — 3:6:1 비율을 그대로 지킨다.
    Slot 1+(adversarial, 2-slot 티어): 남은 엔진 중 고급 모델이 켜진 엔진을 먼저, 단계 SWRR
    (db.AUTO_STAGE_RR_STATE) 로 고른다 — 1차 비율을 건드리지 않는다. role=audit, 고급 모델 사용.
    남은 엔진이 없으면(단일 엔진) 그 엔진의 고급 모델이 켜졌을 때만 같은 엔진으로 감사 슬롯을 더한다."""
    tier_cfg = (policy.get("tiers") or {}).get(tier) or {}
    base_slots = list(tier_cfg.get("reviewers") or [])
    if not base_slots:
        return []
    weights = _eligible_weights(c, availability_fn, repo_policy)
    if not weights:
        return []
    adv_set = _advanced_enabled_set(c)
    use_tx = bool(commit_state and not c.in_transaction)
    picked_specs: list[tuple[dict, str, str]] = []   # (policy slot, engine, default role)
    try:
        if use_tx:
            c.execute("BEGIN IMMEDIATE")
        review_state = _load_rr_state(c, db.AUTO_RR_STATE)
        stage_state = _load_rr_state(c, db.AUTO_STAGE_RR_STATE)
        stage_touched = False

        excl = {str(x).strip().lower() for x in (prefer_exclude or ()) if str(x).strip()}
        primary_pool = {e: w for e, w in weights.items() if e not in excl} if excl else weights
        if not primary_pool:
            primary_pool = weights
        primary_eng, review_state = swrr_pick(primary_pool, review_state)
        if primary_eng:
            picked = {primary_eng}
            picked_specs.append((base_slots[0], primary_eng, "primary"))
            for rev in base_slots[1:]:
                axis = rev.get("model_axis") or ""
                wants_advanced = axis == "advanced" if axis else rev.get("role", "audit") == "audit"
                remaining = {e: w for e, w in weights.items() if e not in picked}
                if remaining:
                    # Case A: 다른 엔진이 남아 있다 — 고급 모델 켜진 엔진 우선, 단계 SWRR
                    cand = _prefer_subset(remaining, None, adv_set if wants_advanced else None)
                    eng, stage_state = swrr_pick(cand, stage_state)
                    stage_touched = True
                    if not eng:
                        break
                    picked.add(eng)
                    picked_specs.append((rev, eng, "audit"))
                elif wants_advanced and primary_eng in adv_set and len(picked_specs) == 1:
                    # Case B: 단일 엔진 — 고급 모델이 켜졌을 때만 같은 엔진으로 엄격 감사(Base + Advanced)
                    picked_specs.append((rev, primary_eng, "audit"))
                else:
                    break
        if commit_state and picked_specs:
            db.set_meta(c, db.AUTO_RR_STATE, json.dumps(review_state, ensure_ascii=False))
            if stage_touched:
                db.set_meta(c, db.AUTO_STAGE_RR_STATE, json.dumps(stage_state, ensure_ascii=False))
        if use_tx:
            c.execute("COMMIT")
    except Exception:
        if use_tx and c.in_transaction:
            c.execute("ROLLBACK")
        raise

    # N3: resolve model/effort (which may read files / run agy models) AFTER releasing write tx
    out: list[dict] = []
    forced_axis = str(force_model_axis or "").strip().lower()
    for spec, eng, default_role in picked_specs:
        role = spec.get("role", default_role)
        slot_opts = resolve_auto_slot(
            c, eng, tier=tier, role=role, use_advanced=(role == "audit"),
            model_axis=(forced_axis or spec.get("model_axis") or ""),
            codex_models_fn=codex_models_fn, agy_models_fn=agy_models_fn,
        )
        entry = {
            "slot": spec["slot"],
            "engine": slot_opts["engine"],
            "model": slot_opts["model"],
            "effort": slot_opts["effort"],
        }
        if slot_opts.get("require_verified_model"):
            entry["require_verified_model"] = True
        out.append(entry)
    return out


def auto_stage_slot(
    c,
    stage: str,
    *,
    prefer_exclude: set[str] | None = None,
    commit_state: bool = True,
    availability_fn=None,
    repo_policy: dict | None = None,
    codex_models_fn=None,
    agy_models_fn=None,
    has_blocking: bool = True,
    policy: dict | None = None,
    model_axis: str = "",
) -> dict | None:
    """Pick a registered+ready engine for an auxiliary stage (review_lens/verify/closure/merge).

    단계 SWRR(db.AUTO_STAGE_RR_STATE)만 쓴다 — 1차 리뷰 비율(db.AUTO_RR_STATE)은 건드리지 않는다.
    advanced 축은 고급 모델이 켜진 엔진을 먼저 고른다."""
    spec = ((policy or {}).get("stages") or {}).get(stage) or {}
    axis = model_axis or spec.get("model_axis") or ""
    role = spec.get("role") or ""
    if axis:
        want_adv = axis == "advanced"
        want_deep = axis == "deep"
    else:
        want_adv = stage == "verify" and has_blocking
        want_deep = stage == "closure"
    if want_adv:
        prefer = _advanced_enabled_set(c) or _deep_enabled_set(c) or None
    elif want_deep:
        prefer = _deep_enabled_set(c) or None
    else:
        prefer = None
    kw = dict(commit_state=commit_state, availability_fn=availability_fn, repo_policy=repo_policy,
              state_key=db.AUTO_STAGE_RR_STATE, prefer_engines=prefer)
    eng = pick_auto_engine(c, exclude=prefer_exclude, **kw)
    if not eng and prefer_exclude:
        eng = pick_auto_engine(c, exclude=None, **kw)
    if not eng:
        return None
    slot = resolve_auto_slot(
        c, eng, stage=stage, role=role, model_axis=axis,
        use_advanced=want_adv, use_deep=want_deep, has_blocking=has_blocking,
        codex_models_fn=codex_models_fn, agy_models_fn=agy_models_fn,
    )
    return {"slot": stage, **slot}


def resolve(defaults: dict, engine: str, agy: dict = None) -> dict:
    """설정값을 실제로 넘길 {model, effort} 로 푼다 — 'latest' 는 목록 1순위, 빈 codex 모델 ·
    effort 는 ~/.codex/config.toml 값, 빈 agy 모델은 받아 둔 agy 기본(agy=agy_catalog()).
    고른 effort 를 그 모델이 지원하지 않으면 모델 기본으로."""
    if engine == AUTO_ENGINE:
        return {"model": "티어별 자동", "effort": ""}
    part = (defaults or {}).get(engine) or {}
    model, effort = part.get("model") or "", part.get("effort") or ""
    if engine == "claude":
        return contract_opts("claude", model or _clean(config.CFG.get("claude_model")) or _catalog_attr("CLAUDE_MODELS")[0],
                             effort)
    if engine != "codex":
        if agy is not None:
            return _resolve_agy(model, effort, agy)
        return contract_opts(engine, model, effort)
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
    # 빈 effort 는 config.toml effort 를 상속한다 — 그 값도 이 모델이 지원하지 않으면 지원하는 값을 명시한다
    if not effort and supported and base["effort"] and base["effort"] not in supported:
        effort = "high" if "high" in supported else supported[-1]
    # 최종 모델(빈 값이면 runner 가 쓸 codex_model · config.toml 모델)의 계약 — Sol 은 high/xhigh 만
    return contract_opts("codex", model, effort)


def contract_opts(engine: str, model: str, effort: str) -> dict:
    """{model, effort} 에 실제 실행 모델의 effort 계약을 적용한다. agy 계열의 계약 밖 접미사
    (예: 이전 카드의 neon-low)는 가장 가까운 허용 모델로 바꿔 명시한다."""
    if engine == "agy":
        run_model = effective_model("agy", model)
        lifted = enforce_agy_model(run_model)
        if lifted != run_model:
            model = lifted
    eff = enforce_effort(engine, effective_model(engine, model), effort or "", engine_default_effort(engine))
    return {"model": model or "", "effort": eff}


SINGLE_MODEL_TIERS = ("base", "deep", "advanced")


def _card_meta(card) -> dict:
    try:
        meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
    except (ValueError, TypeError, KeyError, IndexError):
        meta = {}
    return meta if isinstance(meta, dict) else {}


def single_model_tier(meta: dict | None) -> str:
    """단일 엔진 리뷰에서 사용자가 고른 모델 등급 — 'deep'/'advanced' 가 아니면 'base'(표준)."""
    tier = (meta or {}).get("single_model_tier") if isinstance(meta, dict) else None
    return tier if tier in ("deep", "advanced") else "base"


def _resolve_agy(model: str, effort: str, cat: dict) -> dict:
    """빈 모델은 지금 agy 기본으로 채운다(받아 둔 목록이 없으면 비워 두어 --model 없이 agy 기본).
    effort 가 붙은 이름(gemini-4-hydrogen-high)은 계열과 effort 로 나누고, 그 계열에 없는 effort 는 뺀다
    — agy 는 둘 다 시작도 않고 실패한다."""
    cat = cat or _no_agy_catalog()
    fams = {m["slug"]: m["efforts"] for m in cat["models"]}
    if model and model not in fams:   # 직접 입력한 effort 붙은 이름 — 고른 effort 가 있으면 그게 이긴다
        model, eff = next(((s, e) for s, effs in fams.items() for e in effs if model == f"{s}-{e}"),
                          (model, ""))
        effort = effort or eff
    from_default = not model
    if from_default:
        model = cat["default"]["model"]
    supported = fams.get(model)   # 목록에 없으면 None — 모르니 그대로 넘긴다
    if effort and supported is not None and effort not in supported:
        effort = ""   # effort 변형이 없는 모델(Orchestrator)은 --effort 자체를 거부한다
    if from_default and model and not effort:   # 모델 · effort 를 다 안 줬을 때 agy 가 쓰는 그대로
        effort = cat["default"]["effort"]
    return {"model": model, "effort": effort}


def stamp(c, card) -> dict:
    """리뷰를 시작하는 순간의 기본값으로 이 카드의 모델 · effort 를 정해 찍는다.
    같은 카드를 다시 리뷰하면(재시도 · 대기열 복귀) 그때의 기본값으로 다시 찍힌다.

    단일 엔진 + 'deep'/'advanced' 등급을 고른 카드는 그 엔진의 심층/고급 모델 1개로 찍는다
    (꺼져 있으면 Base 로 몰래 내리지 않고 ModelUnavailableError)."""
    engine = card["engine"] or "claude"
    if engine == AUTO_ENGINE:
        db.set_run_opts(c, card["id"], "", "")
        db.log_event(c, "review_engine", card["key"], {"engine": AUTO_ENGINE, "model": "", "effort": ""})
        return {"model": "", "effort": ""}
    meta = _card_meta(card)
    stier = single_model_tier(meta)
    if meta.get("review_mode") == "single" and stier in ("deep", "advanced"):
        if stier == "advanced":
            if not (advanced_models(c).get(engine) or {}).get("enabled"):
                from . import guidelines
                raise guidelines.ModelUnavailableError(
                    f"advanced model for {engine} is disabled",
                    engine=engine, model="", effort="", reason="advanced_model_disabled",
                )
            slot = resolve_auto_slot(c, engine, use_advanced=True)
        else:
            if not (deep_models(c).get(engine) or {}).get("enabled"):
                from . import guidelines
                raise guidelines.ModelUnavailableError(
                    f"deep model for {engine} is disabled",
                    engine=engine, model="", effort="", reason="deep_model_disabled",
                )
            slot = resolve_auto_slot(c, engine, use_deep=True)
        opts = {"model": slot.get("model") or "", "effort": slot.get("effort") or ""}
        db.set_run_opts(c, card["id"], opts["model"], opts["effort"])
        db.log_event(c, "review_engine", card["key"], {"engine": engine, "tier": stier, **opts})
        return {**opts, "require_verified_model": True}
    opts = resolve(review_defaults(c), engine, agy=agy_catalog(c, fresh=True) if engine == "agy" else None)
    db.set_run_opts(c, card["id"], opts["model"], opts["effort"])
    db.log_event(c, "review_engine", card["key"], {"engine": engine, **opts})
    return opts


def run_opts(c, card) -> dict:
    """이 카드가 엔진에 넘길 {model, effort}. 찍힌 값이 있으면 그것, 없으면(이 기능 전 카드) 지금 기본값."""
    if (card["engine"] or "") == AUTO_ENGINE:
        return {"model": "", "effort": ""}
    if "model" in card.keys() and card["model"] is not None:
        # 계약 이전에 찍힌 값(예: Sol/medium)도 실행 직전에 계약으로 맞춘다
        return contract_opts(card["engine"] or "claude", card["model"], card["effort"] or "")
    meta = _card_meta(card)
    engine = card["engine"] or "claude"
    stier = single_model_tier(meta)
    if meta.get("review_mode") == "single" and engine in ENGINES:
        if stier == "advanced" and (advanced_models(c).get(engine) or {}).get("enabled"):
            slot = resolve_auto_slot(c, engine, use_advanced=True)
            return {"model": slot.get("model") or "", "effort": slot.get("effort") or ""}
        if stier == "deep" and (deep_models(c).get(engine) or {}).get("enabled"):
            slot = resolve_auto_slot(c, engine, use_deep=True)
            return {"model": slot.get("model") or "", "effort": slot.get("effort") or ""}
    return resolve(review_defaults(c), engine, agy=agy_catalog(c) if engine == "agy" else None)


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
        opts = dict(run_opts(c, card))
        if single_model_tier(meta) in ("deep", "advanced"):
            opts["require_verified_model"] = True
        return eng, opts
    return None, None


def default_engine(c) -> str:
    """Engine for automatic review cards (C1 + H3 registration-aware).

    When auto_pool is configured (or configured == 'auto'), only registered & ready
    engines are eligible. Otherwise preserves legacy fallback to first ready engine.
    """
    configured = review_defaults(c)["engine"]
    avail = availability()
    pool_on = is_auto_pool_configured(c)
    reg = registered_engines(c)
    if configured == AUTO_ENGINE:
        if any(avail.get(e, {}).get("ready") for e in reg):
            return AUTO_ENGINE
        return configured
    if pool_on:
        if configured in reg and avail.get(configured, {}).get("ready"):
            return configured
        ready_reg = [e for e in reg if avail.get(e, {}).get("ready")]
        if ready_reg:
            return AUTO_ENGINE if len(ready_reg) > 1 else ready_reg[0]
        return reg[0] if reg else configured
    if avail.get(configured, {}).get("ready"):
        return configured
    ready = [e for e in ENGINES if avail.get(e, {}).get("ready")]
    if ready:
        return ready[0]
    return configured
