"""Review-engine dispatcher. A card's `engine` selects which LLM CLI runs the
review/verify stages: 'claude' (Claude Code), 'codex' (OpenAI Codex),
or 'agy' (Google Antigravity CLI)."""
import json
import os
import re
import sqlite3
import subprocess
import threading
import time

from . import agy_runner, claude_runner, codex_runner, config, db

ENGINES = ("claude", "codex", "agy")


class EngineError(RuntimeError):
    pass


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


DEFAULT_QUOTA_COOLDOWN_SEC = 1800
MIN_QUOTA_COOLDOWN_SEC = 60
MAX_QUOTA_COOLDOWN_SEC = 21600


def _cooldown_meta_key(engine: str) -> str:
    return f"engine_quota_cooldown:{engine}"


def mark_engine_cooldown(c, engine: str, error_text: str = "", *, seconds: int = DEFAULT_QUOTA_COOLDOWN_SEC) -> float:
    """Record a bounded temporary quota cooldown timestamp for an LLM engine."""
    if engine not in ENGINES:
        return 0.0
    dur = max(MIN_QUOTA_COOLDOWN_SEC, min(MAX_QUOTA_COOLDOWN_SEC, int(seconds or DEFAULT_QUOTA_COOLDOWN_SEC)))
    until = db.now() + dur
    db.set_meta(c, _cooldown_meta_key(engine), str(until))
    return until


def engine_cooldown_until(c, engine: str) -> float:
    if engine not in ENGINES:
        return 0.0
    try:
        until = float(db.get_meta(c, _cooldown_meta_key(engine), "0") or 0)
    except (TypeError, ValueError):
        return 0.0
    return until if until > db.now() else 0.0


def is_engine_cooling(c, engine: str) -> bool:
    return engine_cooldown_until(c, engine) > 0.0


def clear_engine_cooldown(c, engine: str) -> None:
    if engine in ENGINES:
        c.execute("DELETE FROM meta WHERE k=?", (_cooldown_meta_key(engine),))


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

    def work():
        try:
            got = fetch_agy_catalog()
            if got:
                with db.connect() as c:
                    _save_agy_catalog(c, got)
        finally:
            _AGY_BG["lock"].release()

    threading.Thread(target=work, name="agy-catalog", daemon=True).start()
    return True


def normalize_defaults(data, strict: bool = False):
    """{engine, <엔진>:{model,effort} …} 로 다듬는다. 빈 모델은 Claude 만 config 값으로 채우고
    codex · agy 는 '그 CLI 기본' 이라는 뜻으로 둔다.
    strict 면 틀린 값이 하나라도 있을 때 None(대시보드 저장), 아니면 틀린 칸만 기본값으로(읽기)."""
    data = data if isinstance(data, dict) else {}
    bad = False
    engine = data.get("engine")
    if engine not in ENGINES:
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


def resolve(defaults: dict, engine: str, agy: dict = None) -> dict:
    """설정값을 실제로 넘길 {model, effort} 로 푼다 — 'latest' 는 목록 1순위, 빈 codex 모델 ·
    effort 는 ~/.codex/config.toml 값, 빈 agy 모델은 받아 둔 agy 기본(agy=agy_catalog()).
    고른 effort 를 그 모델이 지원하지 않으면 모델 기본으로."""
    part = (defaults or {}).get(engine) or {}
    model, effort = part.get("model") or "", part.get("effort") or ""
    if engine == "claude":
        return {"model": model or _clean(config.CFG.get("claude_model")) or CLAUDE_MODELS[0],
                "effort": effort}
    if engine != "codex":
        return _resolve_agy(model, effort, agy)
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
    같은 카드를 다시 리뷰하면(재시도 · 대기열 복귀) 그때의 기본값으로 다시 찍힌다."""
    engine = card["engine"] or "claude"
    opts = resolve(review_defaults(c), engine, agy=agy_catalog(c, fresh=True) if engine == "agy" else None)
    db.set_run_opts(c, card["id"], opts["model"], opts["effort"])
    db.log_event(c, "review_engine", card["key"], {"engine": engine, **opts})
    return opts


def run_opts(c, card) -> dict:
    """이 카드가 엔진에 넘길 {model, effort}. 찍힌 값이 있으면 그것, 없으면(이 기능 전 카드) 지금 기본값."""
    if "model" in card.keys() and card["model"] is not None:
        return {"model": card["model"], "effort": card["effort"] or ""}
    engine = card["engine"] or "claude"
    return resolve(review_defaults(c), engine, agy=agy_catalog(c) if engine == "agy" else None)


def default_engine(c) -> str:
    """Engine for automatic review cards.

    Prefer the ready engine chosen in the dashboard. Otherwise pick the first
    ready engine so installs where that runner is unavailable still schedule reviews.
    """
    configured = review_defaults(c)["engine"]
    avail = availability()
    if avail.get(configured, {}).get("ready"):
        return configured
    ready = [e for e in ENGINES if avail.get(e, {}).get("ready")]
    if ready:
        return ready[0]
    return configured
