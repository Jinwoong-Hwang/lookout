"""On-demand, read-only PR blocking comment normalizer & clustering digest (`comment_digest`).

Design contract (v2):
- Zero GitHub mutations (strictly read-only dashboard aid) and zero background auto-LLM calls.
- Deterministic `floor` (last non-merge commit committer date bounded by `seen_heads.seen_at`) +
  `carried_over` unresolved bucket so rebases/base-merges never drop open blockers (M1/M2).
- Reuses REST `health._activity` / `_timeline` / `_author_matcher` with GraphQL `reviewThreads`
  (`fullDatabaseId`, paginated) for resolution annotations only (M3).
- Server-verified exclusions, coverage accounting (`needs_review` + `unclassified`), server-rebound
  citations/URLs, and server-capped `evidence_strength` (M4/M5/Q5).
- Subprocess execution via `engines.run_json(..., input_only=True)` with lease/orphan recovery and
  `input_sha256` cache reuse via `reused_from_id` (M7/Q4/S8).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import code_citations, config, db, engines, gap_context, ghclient, guidelines, health, prdiff, profiles, settings, worktree

_RO_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _fetch_readonly_diff(repo: str, pr: int, base_sha: str, head_sha: str) -> tuple[str, str]:
    """Strictly read-only fixed-SHA remote compare diff (zero DB/card/git-cache mutations)."""
    if _RO_SHA_RE.fullmatch(base_sha or "") and _RO_SHA_RE.fullmatch(head_sha or ""):
        try:
            r = ghclient._run(
                ["api", "-H", "Accept: application/vnd.github.v3.diff", f"repos/{repo}/compare/{base_sha}...{head_sha}"],
                check=False,
                timeout=20,
            )
            if r.returncode == 0 and r.stdout:
                return r.stdout, "github_compare_ro"
        except (ghclient.GhError, OSError, subprocess.TimeoutExpired):
            pass
    return "", "diff_unavailable"


CFG = config.CFG
PROMPT_PATH = "guidelines/30-stages/comment-digest.md"
PASS_GAP_PROMPT_PATH = "guidelines/30-stages/comment-digest-pass-gap.md"
CONTRACT_PATH = "guidelines/00-core/scope-and-blocking.md"
PROMPT_VERSION = "v2"
PASS_GAP_PROMPT_VERSION = "v5"
SCHEMA_VERSION = "v1"
REDACTION_VERSION = "v1"

ELIGIBLE_STATUSES = frozenset({"commented", "approve_blocked", "triage", "done"})
PASS_GAP_STATUSES = frozenset({"approve_blocked", "done"})
PASS_GAP_DIFF_BUDGET = 36000
PASS_GAP_FILE_BUDGET = 36000
PASS_GAP_PER_FILE_LIMIT = 12000
VALID_GAP_VERDICTS = frozenset({
    "likely_missed_blocker",
    "contract_non_blocking",
    "already_in_ledger",
    "needs_check",
})
GAP_VERDICT_LABELS = {
    "likely_missed_blocker": "내 리뷰 누락 의심 · 차단 재검토",
    "contract_non_blocking": "우리 기준 비차단 · 범위 밖",
    "already_in_ledger": "기존 원장 처리됨",
    "needs_check": "확인 필요",
}
GROUP_ACTION_LABELS = {
    "likely_missed_blocker": "권장: 승인 보류 · 차단 전환 검토",
    "contract_non_blocking": "권장: 내 통과 판단 유지 (우리 기준 비차단)",
    "already_in_ledger": "권장: 내 통과 판단 유지 (원장 기처리)",
    "needs_check": "권장: 승인 전 확인 사항 검토",
}
_CAMEL_SYM_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9]{4,40}|use[A-Z][A-Za-z0-9]{3,35})(?![A-Za-z0-9_])")
VALID_CATEGORIES = frozenset({
    "correctness_bug", "security_auth", "data_state", "concurrency_race",
    "error_handling", "api_contract", "performance", "maintainability_scope", "other",
})
CATEGORY_LABELS = {
    "correctness_bug": "동작 오류",
    "security_auth": "보안·인증",
    "data_state": "데이터·상태",
    "concurrency_race": "동시성·경쟁",
    "error_handling": "예외·오류 처리",
    "api_contract": "API·계약",
    "performance": "성능",
    "maintainability_scope": "구조·범위",
    "other": "기타",
}
EVIDENCE_RANK = {"weak": 0, "needs_verification": 1, "strong": 2}
RANK_TO_EVIDENCE = {0: "weak", 1: "needs_verification", 2: "strong"}
VALID_EXCLUDED_REASONS = frozenset({
    "lgtm_or_approval", "pre_anchor", "non_blocking_nit",
    "question_only", "resolved_or_outdated", "noise",
})

_MAX_CANDIDATES = 40
_MAX_BODY_CHARS = 1200
_MAX_THREAD_PAGES = 5
_STARTUP_GRACE_SECONDS = 15
_MAX_HISTORY_PER_PR = 10

# S4: Expanded secret detection & redaction (applied before LLM input AND verified after LLM output)
_PRIVATE_KEY_START = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_PRIVATE_KEY_BLOCK = re.compile(rf"{_PRIVATE_KEY_START}[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_HIGH_CONF_SECRET_RE = re.compile(
    rf"(?<![A-Za-z0-9])AKIA[0-9A-Z]{{16}}"
    rf"|(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{{20,}}"
    rf"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{{20,}}"
    rf"|(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{{10,}}"
    rf"|(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{{20,}}"
    rf"|(?<![A-Za-z0-9])sk-[A-Za-z0-9]{{20,}}"
    rf"|(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{{35}}"
    rf"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{{8,}}\.[A-Za-z0-9_-]{{8,}}\.[A-Za-z0-9_-]{{8,}}"
    rf"|{_PRIVATE_KEY_START}"
)
_KV_SECRET_RE = re.compile(
    r"(?i:\b(?:password|passwd|secret|token|api[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*['\"]?[^\s'\"`]{6,})"
)
_SECRET_RE = re.compile(rf"{_HIGH_CONF_SECRET_RE.pattern}|{_KV_SECRET_RE.pattern}")
_INVISIBLE_RE = re.compile(
    r"[\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e007f]"
)
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL_RE = re.compile(
    r"(?:(?:https?|ftp|file|javascript|data):[^\s<>)\]]+"
    r"|(?<![\w/])(?:www\.[A-Za-z0-9.-]+|//[A-Za-z0-9.-]+\.[A-Za-z]{2,})[^\s<>)\]]*)",
    re.I,
)
_MENTION_RE = re.compile(r"(?<![\w`/])@[A-Za-z0-9][A-Za-z0-9-]*(?![\w/-])")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_DETAILS_RE = re.compile(r"<details\b[^>]*>[\s\S]*?</details>", re.I)
_LGTM_SHORT_RE = re.compile(
    r"^(?:🤖\s*)?(?:[0-9a-f]{7,40}\s*(?:기준\s*)?)?(?:lgtm|looks good(?: to me)?|approved?|ship it|👍+|🙌+|고생하셨습니다|수고하셨습니다|감사합니다|확인했습니다|좋습니다|통과)[\s.!~🎉✅👍]*$",
    re.I,
)
_HEDGE_RE = re.compile(
    r"(?:아마|같습니다|것\s*같|확인\s*부탁|검토\s*부탁|\?\s*$|\bmight\b|\bmaybe\b|\bconsider\b|\bpossibly\b|\bverify\b|\bcould\s+be\b)",
    re.I,
)
_FILE_LOC_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}(?::\d+)?")

_PHASE_META = {
    "starting": ("요약 프로세스 시작 중", 10),
    "collecting": ("PR 커밋·리뷰 스레드 수집 중", 28),
    "analyzing": ("지적 어휘 일반화·유사 쟁점 그룹화 중", 45),
    "validating": ("출처·근거 강도 서버 검증 중", 90),
    "saving": ("요약 결과 저장 중", 96),
}
_VISIBLE_SQL = "NOT (status='failed' AND error='cancelled')"


def _error(code: str, status: int = 409, **fields) -> dict:
    return {"ok": False, "error": code, "http_status": status, **fields}


def normalize_login(login: str | None) -> str:
    """C3: Single normalized login format bridging REST (`foo[bot]`) and GraphQL (`foo`)."""
    return str(login or "").strip().casefold().removesuffix("[bot]")


def redact_secrets(text: str | None, limit: int = 0) -> str:
    """S4: Strip credentials/tokens/PEM blocks before clipping."""
    raw = str(text or "")
    raw = _SECRET_RE.sub("[redacted]", _PRIVATE_KEY_BLOCK.sub("[redacted]", raw))
    return raw[:limit] if limit > 0 else raw


def has_secret(text: str | None) -> bool:
    """R2-N2: Fail-closed output check uses high-confidence token/key patterns; kv patterns are redacted in output."""
    raw = str(text or "")
    return bool(_PRIVATE_KEY_BLOCK.search(raw) or _HIGH_CONF_SECRET_RE.search(raw))


def _sanitize_output_text(text: str | None, limit: int = 400) -> str:
    """M5: Neutralize invisible chars, markdown links, raw URLs, and @mentions in LLM output."""
    s = redact_secrets(text or "")
    s = _INVISIBLE_RE.sub("", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _MENTION_RE.sub("리뷰어", s)
    s = " ".join(s.split()).strip()
    return s[:limit]


def _strict_pr_url(repo: str, pr: int, raw_url: str | None) -> str:
    """M5/D27: Allow only canonical GitHub comment/review links on this exact repo/PR."""
    url = str(raw_url or "").strip()
    if not url:
        return ""
    pat = rf"^https://github\.com/{re.escape(repo)}/pull/{int(pr)}#(issuecomment-\d+|discussion_r\d+|pullrequestreview-\d+)$"
    return url if re.fullmatch(pat, url, re.I) else ""


def _norm_for_substring(text: str | None) -> str:
    # R2-N3: Unescape \u003c / \u003e if LLM echoed JSON-escaped angle brackets verbatim
    s = (text or "").replace("\\u003c", "<").replace("\\u003e", ">").replace("\\u003C", "<").replace("\\u003E", ">")
    return re.sub(r"\s+", " ", s).strip().casefold()


def _clean_excerpt(body: str | None, limit: int = _MAX_BODY_CHARS) -> tuple[str, bool]:
    """S2: Remove HTML comments & collapsed `<details>` boilerplate before clipping."""
    raw = redact_secrets(body or "")
    raw = _HTML_COMMENT_RE.sub("", raw)
    raw = _DETAILS_RE.sub(" [접힌 상세 생략] ", raw)
    raw = _INVISIBLE_RE.sub("", raw).strip()
    truncated = len(raw) > limit
    return raw[:limit], truncated


def _get(c, digest_id: int):
    return c.execute("SELECT * FROM pr_comment_digests WHERE id=?", (int(digest_id),)).fetchone()


def _card(c, card_id: int):
    return c.execute(
        "SELECT * FROM cards WHERE id=? AND kind NOT IN ('root', 'issue')",
        (int(card_id),),
    ).fetchone()


def _is_cancelled(row) -> bool:
    return bool(row) and row["status"] == "failed" and row["error"] == "cancelled"


def _set_progress(c, digest_id: int, token: str, phase: str):
    label, base = _PHASE_META.get(phase, ("요약 진행 중", 20))
    payload = json.dumps(
        {"phase": phase, "label": label, "base_pct": base, "phase_started_at": db.now()},
        ensure_ascii=False,
    )
    c.execute(
        """UPDATE pr_comment_digests SET progress_json=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running'""",
        (payload, db.now(), int(digest_id), token),
    )


def _compute_progress(row) -> dict | None:
    if not row or row["status"] != "running":
        return None
    now = db.now()
    created = float(row["created_at"] or now)
    elapsed = max(0, int(now - created))
    phase, label, base_pct, phase_ts = "starting", _PHASE_META["starting"][0], _PHASE_META["starting"][1], created
    try:
        meta = json.loads(row["progress_json"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if isinstance(meta, dict) and meta.get("phase") in _PHASE_META:
        phase = meta["phase"]
        label, base_pct = _PHASE_META[phase]
        phase_ts = float(meta.get("phase_started_at") or created)
    phase_elapsed = max(0.0, now - phase_ts)
    if phase == "starting":
        pct = min(20, base_pct + int(phase_elapsed * 2.0))
    elif phase == "collecting":
        pct = min(40, base_pct + int(phase_elapsed * 1.5))
    elif phase == "analyzing":
        pct = min(88, base_pct + int(43 * (1.0 - math.exp(-phase_elapsed / 30.0))))
    else:
        pct = base_pct
    return {"phase": phase, "label": label, "pct": int(pct), "elapsed_sec": elapsed}


def _pid_is_digest_worker(pid: int | None, digest_id: int) -> bool:
    """M7/C9: Dedicated regex matching only this comment_digest worker process."""
    if not pid or pid <= 0:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "command="],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    cmd = (proc.stdout or "").strip()
    return bool(re.search(rf"-m\s+src\.comment_digest\s+--id\s+{int(digest_id)}(?:\s|$)", cmd))


def _stop_process(pid: int | None, digest_id: int):
    if not _pid_is_digest_worker(pid, digest_id):
        return
    try:
        os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def _fail(c, digest_id: int, token: str, reason: str) -> bool:
    cur = c.execute(
        """UPDATE pr_comment_digests SET status='failed', error=?, updated_at=?
           WHERE id=? AND run_token=? AND status='running'""",
        (str(reason)[:300], db.now(), int(digest_id), token),
    )
    return cur.rowcount == 1


def recover_orphans(c) -> int:
    """M7/D33: Mark dead or lease-expired running digest workers as failed(orphaned)."""
    now = db.now()
    rows = c.execute("SELECT * FROM pr_comment_digests WHERE status='running'").fetchall()
    recovered = 0
    for row in rows:
        expired = row["lease_until"] is not None and float(row["lease_until"]) < now
        pid = row["runner_pid"]
        age = now - float(row["created_at"] or now)
        dead = (pid is not None and not _pid_is_digest_worker(pid, row["id"])) or (
            pid is None and age > _STARTUP_GRACE_SECONDS
        )
        if expired or dead:
            _stop_process(pid, row["id"])
            if _fail(c, row["id"], row["run_token"] or "", "orphaned"):
                recovered += 1
    return recovered


def _local_dryrun_blocking_count(c, repo: str, pr: int, head: str) -> int:
    """Q3/D36: Zero-LLM count of unpublished local DRYRUN blocking findings for current head."""
    if not head:
        return 0
    row = c.execute(
        f"""SELECT COUNT(*) n FROM findings
            WHERE repo=? AND pr_number=? AND head_sha=?
              AND {db.PUBLISHABLE_DRYRUN_SQL} AND {db.BLOCKING_SQL}""",
        (repo, int(pr), head),
    ).fetchone()
    return int(row["n"]) if row else 0


def _resolve_result_json(c, row) -> tuple[dict | None, dict | None]:
    """Q4: Resolve `COALESCE(row.result_json, orig.result_json)` for reused cache hits."""
    if not row:
        return None, None
    raw = row["result_json"]
    reused_meta = None
    if not raw and row["reused_from_id"]:
        orig = _get(c, row["reused_from_id"])
        if orig and orig["result_json"]:
            raw = orig["result_json"]
            reused_meta = {"reused_from_id": int(orig["id"]), "original_created_at": orig["created_at"]}
    if not raw:
        return None, reused_meta
    try:
        parsed = json.loads(raw)
        return (parsed if isinstance(parsed, dict) else None), reused_meta
    except ValueError:
        return None, reused_meta


def mode_for_card(card) -> str:
    """Select `pass_gap` mode on passing/approved cards (`approve_blocked`, `done`), else `standard`."""
    if card is not None and card["status"] in PASS_GAP_STATUSES:
        return "pass_gap"
    return "standard"


def _resolve_engine_slot(
    c, card, requested_engine: str = "", *, model_axis: str = "light"
) -> tuple[str, str, str] | None:
    """MF1/C8: Resolve verified engine/model/effort via stage SWRR + requested model axis (`light` or `deep`),
    honoring `repo_policy`, quota cooldowns, and `require_verified_model`."""
    avail = engines.availability()
    repo_policy = profiles.policy_from_card(card) if card is not None else None
    reg = list(engines.registered_engines(c))
    candidates: list[tuple[str, dict | None]] = []
    if requested_engine:
        if requested_engine not in engines.ENGINES or not avail.get(requested_engine, {}).get("ready"):
            return None
        candidates = [(requested_engine, None)]
    else:
        seen: set[str] = set()
        # 1) 단계 SWRR(db.AUTO_STAGE_RR_STATE)로 등록+가용(+비쿨다운) 엔진을 비율대로 순환 배정
        slot = engines.auto_stage_slot(
            c,
            "comment_digest",
            commit_state=True,
            availability_fn=lambda: avail,
            repo_policy=repo_policy,
            model_axis=model_axis,
        )
        if slot and slot.get("engine") in engines.ENGINES:
            seen.add(slot["engine"])
            candidates.append((slot["engine"], slot))
        # 2) 폴백 후보: 비쿨다운 등록 엔진 우선 → 쿨다운 엔진 → 기본 엔진
        cooled = set(engines.active_cooldowns(c).keys())
        fallback_engs = [e for e in reg if e not in seen and e in engines.ENGINES and avail.get(e, {}).get("ready")]
        default_eng = engines.default_engine(c)
        if (
            default_eng in engines.ENGINES
            and default_eng not in seen
            and default_eng not in fallback_engs
            and avail.get(default_eng, {}).get("ready")
        ):
            fallback_engs.append(default_eng)
        fallback_engs.sort(key=lambda e: 1 if e in cooled else 0)
        for eng in fallback_engs:
            candidates.append((eng, None))

    for eng, pre_spec in candidates:
        spec = pre_spec or engines.resolve_auto_slot(c, eng, model_axis=model_axis)
        if not spec:
            continue
        model = engines.effective_model(eng, spec.get("model") or "")
        effort = str(spec.get("effort") or "")
        slot_cfg = {**spec, "engine": eng, "model": model, "effort": effort, "require_verified_model": True}
        slot_cfg.pop("fallback", None)
        try:
            res = guidelines.resolve_slot_model(
                slot_cfg,
                explicit_engine=eng,
                repo_policy=repo_policy,
                availability_fn=lambda: avail,
            )
            eff = res["resolved"]
            return str(eff["engine"]), str(eff.get("model") or ""), str(eff.get("effort") or "")
        except (guidelines.ModelUnavailableError, guidelines.GuidelineError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            continue
    return None


def _is_card_eligible(card) -> bool:
    return bool(card) and card["kind"] in ("review", "approve") and card["status"] in ELIGIBLE_STATUSES


def _is_legacy_pass_gap(pg) -> bool:
    return not isinstance(pg, dict) or pg.get("version") != PASS_GAP_PROMPT_VERSION


def lookup(c, *, card_id: int | None = None, digest_id: int | None = None) -> dict:
    """0-LLM, 0-GitHub-API read of latest comment digest state for a card/PR."""
    if digest_id is not None:
        row = _get(c, digest_id)
        if row is None:
            return _error("digest_not_found", 404)
        repo, pr = row["repo"], int(row["pr_number"])
        card = _card(c, row["card_id"]) if row["card_id"] else None
        if _is_cancelled(row):
            row = c.execute(
                f"""SELECT * FROM pr_comment_digests
                    WHERE repo=? AND pr_number=? AND {_VISIBLE_SQL}
                    ORDER BY id DESC LIMIT 1""",
                (repo, pr),
            ).fetchone()
    else:
        if card_id is None:
            return _error("invalid_request", 400)
        card = _card(c, card_id)
        if card is None:
            return _error("card_not_found", 404)
        repo, pr = card["repo"], int(card["pr_number"])
        row = c.execute(
            f"""SELECT * FROM pr_comment_digests
                WHERE repo=? AND pr_number=? AND {_VISIBLE_SQL}
                ORDER BY id DESC LIMIT 1""",
            (repo, pr),
        ).fetchone()

    cur_head = (card["head_sha"] or "") if card else (row["head_sha"] if row else "")
    local_dryrun_n = _local_dryrun_blocking_count(c, repo, pr, cur_head)
    eligible = _is_card_eligible(card) if card else False

    # S9: 0-API stale hint comparing stored counts against pr_health_signals
    stale_head = False
    stale_activity = False
    sig = health.get(c, repo, pr)
    item = None
    if row is not None:
        result, reused_meta = _resolve_result_json(c, row)
        stale_head = bool(cur_head and row["head_sha"] and row["head_sha"] != cur_head)
        if row["status"] == "ready" and sig is not None:
            cur_cm = sig["comments_total"]
            cur_rv = sig["reviews_total"]
            if (cur_cm is not None and row["comments_total"] is not None and int(cur_cm) > int(row["comments_total"])) or (
                cur_rv is not None and row["reviews_total"] is not None and int(cur_rv) > int(row["reviews_total"])
            ):
                stale_activity = True
        item = {
            "id": int(row["id"]),
            "card_id": row["card_id"],
            "repo": repo,
            "pr_number": pr,
            "head_sha": row["head_sha"] or "",
            "status": row["status"],
            "engine": row["engine"] or "",
            "model": row["model"] or "",
            "effort": row["effort"] or "",
            "anchor_at": row["anchor_at"] or "",
            "group_count": int(row["group_count"] or 0),
            "reused_from_id": row["reused_from_id"],
            "reused_meta": reused_meta,
            "result": result,
            "progress": _compute_progress(row),
            "error": row["error"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    rec_mode = mode_for_card(card)
    item_mode = ""
    if item and isinstance(item.get("result"), dict):
        item_mode = str(item["result"].get("mode") or "standard")
        if item_mode == "pass_gap":
            item["legacy"] = _is_legacy_pass_gap(item["result"].get("pass_gap"))
    mode_mismatch = bool(
        item is not None
        and item["status"] == "ready"
        and rec_mode == "pass_gap"
        and item_mode != "pass_gap"
    )

    return {
        "ok": True,
        "eligible": eligible,
        "card_status": card["status"] if card else "",
        "card_head_sha": cur_head,
        "recommended_mode": rec_mode,
        "mode_mismatch": mode_mismatch,
        "stale_head": stale_head,
        "stale_activity": stale_activity,
        "local_dryrun_blocking_count": local_dryrun_n,
        "digest": item,
    }


def bulk_latest_pass_gap_digests(c, pr_keys: set[tuple[str, int]]) -> dict[tuple[str, int], dict]:
    """0-API bulk lookup of latest ready `pass_gap` digest verdict summary per PR (for board badges & confirm gate)."""
    if not pr_keys:
        return {}
    out: dict[tuple[str, int], dict] = {}
    rows = c.execute(
        """SELECT * FROM pr_comment_digests
           WHERE status='ready'
           ORDER BY id DESC"""
    ).fetchall()
    for row in rows:
        pk = (row["repo"], int(row["pr_number"]))
        if pk not in pr_keys or pk in out:
            continue
        result, _ = _resolve_result_json(c, row)
        if not isinstance(result, dict) or result.get("mode") != "pass_gap":
            continue
        pg = result.get("pass_gap") if isinstance(result.get("pass_gap"), dict) else {}
        needs_review_items = result.get("needs_review") if isinstance(result.get("needs_review"), list) else []
        unclassified_items = result.get("unclassified") if isinstance(result.get("unclassified"), list) else []
        out[pk] = {
            "id": int(row["id"]),
            "head_sha": row["head_sha"] or "",
            "status": "ready",
            "group_count": int(row["group_count"] or 0),
            "comments_total": row["comments_total"],
            "reviews_total": row["reviews_total"],
            "verdict_counts": dict(pg.get("verdict_counts") or {}),
            "pending_count": pg.get("pending_count", 0),
            "cleared_by_digest": pg.get("cleared_by_digest"),
            "legacy": _is_legacy_pass_gap(pg),
            "focus_count": len(pg["focus_ids"]) if "focus_ids" in pg else None,
            "focus_remaining": pg.get("focus_remaining", 0),
            "external_count": sum(bool(g.get("external_only")) and g.get("gap_verdict") == "needs_check"
                                  for g in result.get("groups", [])),
            "needs_review_count": len(needs_review_items),
            "unclassified_count": len(unclassified_items),
        }
    return out


def start_digest(c, *, card_id: int, engine: str = "", force: bool = False) -> dict:
    """Start an on-demand comment digest subprocess after eligibility & concurrency checks (M6/M7/D11/D35)."""
    card = _card(c, card_id)
    if not _is_card_eligible(card):
        return _error("card_not_eligible")
    repo, pr, head = card["repo"], int(card["pr_number"]), card["head_sha"] or ""
    if not head:
        return _error("card_not_current")

    # M6/D35: verify remote PR is OPEN and on the card's exact head
    try:
        remote = ghclient.pr_view(repo, pr, timeout=15)
    except (ghclient.GhError, OSError, ValueError, subprocess.TimeoutExpired):
        return _error("remote_unavailable", 503)
    if not isinstance(remote, dict) or remote.get("state") != "OPEN":
        return _error("pr_not_open")
    if remote.get("headRefOid") != head:
        return _error("card_not_current", cur_head=remote.get("headRefOid") or "")

    mode = mode_for_card(card)
    axis = "deep" if mode == "pass_gap" else "light"
    resolved = _resolve_engine_slot(c, card, engine, model_axis=axis)
    if not resolved:
        return _error("model_unavailable")
    eng, model, effort = resolved

    recover_orphans(c)
    token = uuid.uuid4().hex
    lease_sec = int(CFG.get("comment_digest_lease_seconds", 900))
    try:
        with db.immediate_tx(c):
            latest = _card(c, card_id)
            if not _is_card_eligible(latest) or (latest["repo"], int(latest["pr_number"]), latest["head_sha"]) != (repo, pr, head):
                return _error("card_not_current")
            if c.execute(
                "SELECT 1 FROM pr_comment_digests WHERE repo=? AND pr_number=? AND status='running'",
                (repo, pr),
            ).fetchone():
                return _error("digest_active")
            running = int(c.execute(
                "SELECT COUNT(*) n FROM pr_comment_digests WHERE status='running'"
            ).fetchone()["n"])
            if running >= settings.effective(c, "max_concurrent_digests"):
                return _error("digest_limit")
            now = db.now()
            init_prog = json.dumps(
                {"phase": "starting", "label": _PHASE_META["starting"][0],
                 "base_pct": _PHASE_META["starting"][1], "phase_started_at": now,
                 "force": bool(force), "mode": mode},
                ensure_ascii=False,
            )
            digest_id = int(c.execute(
                """INSERT INTO pr_comment_digests(
                     card_id, repo, pr_number, head_sha, status, engine, model, effort,
                     run_token, lease_until, progress_json, created_at, updated_at
                   ) VALUES(?,?,?,?, 'running', ?,?,?,?,?,?,?,?)""",
                (card_id, repo, pr, head, eng, model, effort, token, now + lease_sec, init_prog, now, now),
            ).lastrowid)
    except sqlite3.IntegrityError:
        return _error("digest_active")

    cmd = [sys.executable, "-m", "src.comment_digest", "--id", str(digest_id), "--mode", mode]
    if force:
        cmd.append("--force")
    try:
        child = subprocess.Popen(
            cmd,
            cwd=config.HERMES_HOME,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        _fail(c, digest_id, token, "launch_failed")
        return _error("launch_failed", 500, id=digest_id)

    saved = c.execute(
        """UPDATE pr_comment_digests SET runner_pid=?
           WHERE id=? AND run_token=? AND status='running' AND (runner_pid IS NULL OR runner_pid=?)""",
        (child.pid, digest_id, token, child.pid),
    ).rowcount
    state = _get(c, digest_id)["status"]
    if not saved and state == "failed":
        _stop_process(child.pid, digest_id)
    return {"ok": True, "id": digest_id, "status": state}


def cancel_digest(c, digest_id: int) -> dict:
    with db.immediate_tx(c):
        row = _get(c, digest_id)
        if row is None:
            return _error("digest_not_found", 404)
        if not _fail(c, digest_id, row["run_token"] or "", "cancelled"):
            return _error("digest_not_running")
    _stop_process(row["runner_pid"], digest_id)
    return {"ok": True, "id": int(digest_id), "status": "failed", "error": "cancelled"}


# ── GraphQL thread annotation & REST timeline collection (M1/M2/M3/S1-S7) ──

_THREAD_QUERY = """
query($owner:String!,$name:String!,$pr:Int!,$endCursor:String){
  repository(owner:$owner,name:$name){
    pullRequest(number:$pr){
      reviewThreads(first:100,after:$endCursor){
        pageInfo{ hasNextPage endCursor }
        nodes{
          isResolved
          isOutdated
          comments(first:1){
            nodes{ fullDatabaseId }
          }
        }
      }
    }
  }
}
""".strip()


def fetch_review_thread_states(
    repo: str, pr: int, deadline: float, *, max_pages: int = _MAX_THREAD_PAGES
) -> tuple[dict[str, dict], bool, bool]:
    """M3/MF4/D18/D20: Paginated GraphQL lookup of (isResolved, isOutdated) keyed by root `fullDatabaseId` string.

    Returns (states_map, threads_truncated, threads_unavailable).
    """
    if repo.count("/") != 1:
        return {}, False, True
    owner, name = repo.split("/", 1)
    states: dict[str, dict] = {}
    cursor: str | None = None
    truncated = False
    unavailable = False
    for page in range(max_pages):
        args = [
            "api", "graphql",
            "-f", f"query={_THREAD_QUERY}",
            "-f", f"owner={owner}",
            "-f", f"name={name}",
            "-F", f"pr={int(pr)}",
        ]
        if cursor:
            args += ["-f", f"endCursor={cursor}"]
        try:
            proc = ghclient._run(args, check=False, timeout=health._timeout(deadline, 15))
        except (ghclient.GhError, OSError, subprocess.TimeoutExpired):
            unavailable = True
            break
        if proc.returncode != 0:
            unavailable = True
            break
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            unavailable = True
            break
        rt = (((payload.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads")
        if not isinstance(rt, dict):
            unavailable = True
            break
        for node in rt.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            cnodes = (node.get("comments") or {}).get("nodes") or []
            if not cnodes or not isinstance(cnodes[0], dict):
                continue
            fid = cnodes[0].get("fullDatabaseId")
            if fid is not None and str(fid):
                states[str(fid)] = {
                    "is_resolved": bool(node.get("isResolved")),
                    "is_outdated": bool(node.get("isOutdated")),
                }
        pinfo = rt.get("pageInfo") or {}
        if pinfo.get("hasNextPage") and pinfo.get("endCursor"):
            if page == max_pages - 1:
                truncated = True
                break
            cursor = str(pinfo["endCursor"])
        else:
            break
    return states, truncated, unavailable


def _fetch_head_commit(repo: str, head_sha: str, deadline: float) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha or "", re.I):
        return None
    proc = ghclient._run(["api", f"repos/{repo}/commits/{head_sha}"], check=False, timeout=health._timeout(deadline, 15))
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _compute_floor(c, repo: str, pr: int, head_sha: str, commits: list[dict], deadline: float) -> tuple[str, str, str]:
    """M1/D1'/D16/D17: Deterministic floor from last non-merge commit bounded by `seen_heads.seen_at`.

    Returns (floor_iso, anchor_sha, seen_iso).
    """
    all_commits = list(commits or [])
    if not all_commits or all_commits[-1].get("sha") != head_sha:
        head_obj = _fetch_head_commit(repo, head_sha, deadline)
        if head_obj:
            all_commits.append(head_obj)

    chosen = None
    for cm in reversed(all_commits):
        parents = cm.get("parents")
        if isinstance(parents, list) and len(parents) >= 2:
            continue  # M1/D16: ignore GitHub "Update branch" merge commits
        chosen = cm
        break
    if chosen is None and all_commits:
        chosen = all_commits[-1]

    meta = (chosen.get("commit") or {}) if isinstance(chosen, dict) else {}
    commit_date = (
        (meta.get("committer") or {}).get("date")
        or (meta.get("author") or {}).get("date")
        or ""
    )
    anchor_sha = str((chosen.get("sha") if isinstance(chosen, dict) else "") or head_sha)

    seen_row = c.execute(
        "SELECT seen_at FROM seen_heads WHERE repo=? AND pr_number=? AND head_sha=?",
        (repo, int(pr), head_sha),
    ).fetchone()
    seen_iso = ""
    if seen_row and seen_row["seen_at"]:
        seen_iso = datetime.fromtimestamp(float(seen_row["seen_at"]), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    floor_iso = commit_date
    if floor_iso and seen_iso and seen_iso < floor_iso:
        floor_iso = seen_iso
    elif not floor_iso:
        floor_iso = seen_iso
    return floor_iso, anchor_sha, seen_iso


def _inline_root_id(item: dict, by_id: dict[str, dict]) -> str:
    cur = str(item.get("id") or "")
    visited = set()
    while cur and cur not in visited:
        visited.add(cur)
        parent = (by_id.get(cur) or {}).get("in_reply_to_id")
        if not parent:
            return cur
        cur = str(parent)
    return str(item.get("id") or "")


def _collect_ledger_findings(c, repo: str, pr: int, *, limit: int = 40) -> tuple[list[dict], dict[int, dict]]:
    """Collect recent Lookout ledger findings (all statuses, incl. rejected/non_blocking/closed) for pass-gap comparison."""
    rows = c.execute(
        """SELECT id, head_sha, file, line, title, status, COALESCE(blocking_level, 'blocking') AS bl,
                  severity, confidence, body, decision_kind, decision_evidence, decision_follow_up, comment_id
           FROM findings
           WHERE repo=? AND pr_number=?
           ORDER BY id DESC
           LIMIT ?""",
        (repo, int(pr), int(limit)),
    ).fetchall()
    items: list[dict] = []
    by_id: dict[int, dict] = {}
    for r in rows:
        try:
            body_obj = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            body_obj = {}
        if not isinstance(body_obj, dict):
            body_obj = {}
        rec = {
            "id": int(r["id"]),
            "head": str(r["head_sha"] or "")[:10],
            "file": redact_secrets(str(r["file"] or ""), 180),
            "line": str(r["line"] or "")[:20],
            "title": _sanitize_output_text(r["title"], 140),
            "status": str(r["status"] or ""),
            "blocking_level": str(r["bl"] or ""),
            "severity": str(r["severity"] or ""),
            "foreign": bool(r["comment_id"] == "exists"),
            "demote_reason": _sanitize_output_text(body_obj.get("demote_reason"), 160),
            "decision_kind": str(r["decision_kind"] or ""),
            "decision_evidence": _sanitize_output_text(r["decision_evidence"], 160),
            "follow_up": redact_secrets(r["decision_follow_up"], 160),
            "signal_score": _sanitize_output_text(str(body_obj.get("signal_score", "")), 8),
            "decision_reason": _sanitize_output_text(body_obj.get("rejected_reason") or body_obj.get("suppressed_reason"), 160),
        }
        items.append(rec)
        by_id[rec["id"]] = rec
    return items, by_id


def _preferred_diff_files(candidates: list[dict], changed_files: list[str]) -> list[str]:
    changed_set = set(changed_files)
    basenames: dict[str, list[str]] = {}
    for p in changed_files:
        basenames.setdefault(os.path.basename(p).casefold(), []).append(p)
    prefer: list[str] = []
    seen: set[str] = set()

    def _add(p: str):
        if p and p in changed_set and p not in seen:
            seen.add(p)
            prefer.append(p)

    for cand in candidates:
        _add(str(cand.get("path") or ""))
        body = str(cand.get("body") or "")
        for m in _FILE_LOC_RE.findall(body):
            path_only = m.split(":", 1)[0]
            if path_only in changed_set:
                _add(path_only)
            else:
                for matched in basenames.get(os.path.basename(path_only).casefold(), []):
                    _add(matched)
        body_cf = body.casefold()
        for bn, paths in basenames.items():
            if len(bn) >= 6 and bn in body_cf:
                for p in paths:
                    _add(p)
    return prefer


def _compute_timing_vs_review(cand: dict, review_completed_iso: str) -> str:
    if not review_completed_iso:
        return "unknown"
    created = str(cand.get("created_at") or "")
    updated = str(cand.get("updated_at") or created)
    if not created and not updated:
        return "unknown"
    if created > review_completed_iso or updated > review_completed_iso:
        return "after_review"
    return "before_review"


def collect_and_prepare(
    c, repo: str, pr: int, head_sha: str, deadline: float, *, mode: str = "standard", card=None
) -> dict:
    """M1/M2/M3/S1-S7: Collect PR timeline via REST + GraphQL thread annotations and build candidate set."""
    info, commits, entries = health._activity(repo, pr, deadline)
    if info.get("state") != "open" or (info.get("head") or {}).get("sha") != head_sha:
        raise ValueError("head_changed_during_collection")

    observed = ghclient.pr_view(repo, pr, timeout=health._timeout(deadline, 15))
    if observed.get("state") != "OPEN" or observed.get("headRefOid") != head_sha:
        raise ValueError("head_changed_during_collection")
    changed_files = [redact_secrets(str(f["path"])) for f in (observed.get("files") or []) if isinstance(f, dict) and f.get("path")]

    thread_states, threads_truncated, threads_unavailable = fetch_review_thread_states(repo, pr, deadline)
    floor_iso, anchor_sha, seen_iso = _compute_floor(c, repo, pr, head_sha, commits, deadline)
    # SF2/R2-N1: Include head_sha, anchor_sha, and trailing merge commits only when anchor_sha is in commits
    recent_round_commits = {s for s in (head_sha, anchor_sha) if s}
    if commits and anchor_sha and any(str(cm.get("sha") or "") == anchor_sha for cm in commits):
        for cm in reversed(commits):
            sha_c = str(cm.get("sha") or "")
            if sha_c:
                recent_round_commits.add(sha_c)
            if sha_c == anchor_sha:
                break

    author_matcher = health._author_matcher(info)
    allowed_bots = {
        normalize_login(b)
        for b in ((CFG.get("risk_filter_thresholds") or {}).get("health_review_bot_allowlist") or [])
        if b
    }

    inline_items = entries.get("inline") or []
    inline_by_id = {str(it.get("id")): it for it in inline_items if it.get("id") is not None}

    raw_activities = sorted(
        health._timeline(info, entries),
        key=lambda r: (r[3], r[0], str(r[1].get("id") or "")),
    )

    # Pass 1: Identify author replies & latest review state per non-author reviewer (S6/D29)
    pr_author = health._author_matcher({"user": info.get("user")})
    author_comments: list[dict] = []
    author_inline_by_root: dict[str, list[dict]] = {}
    latest_review_by_actor: dict[str, dict] = {}
    for source, item, actor, date, is_author in raw_activities:
        body = str(item.get("body") or "")
        if ghclient.is_relax_comment(body):
            continue
        is_lookout = ghclient.is_bot_body(body)
        login_raw = str(actor.get("login") or "")
        norm_actor = normalize_login(login_raw)
        if is_author and not is_lookout:
            rec = {
                "ref_id": f"{source}:{item.get('id')}",
                "date": date,
                "body": body,
                "is_pr_author": pr_author(actor),
                "url": _strict_pr_url(repo, pr, item.get("html_url")),
            }
            author_comments.append(rec)
            if source == "inline":
                rid = _inline_root_id(item, inline_by_id)
                author_inline_by_root.setdefault(rid, []).append(rec)
            continue
        if source == "review" and not is_lookout:
            st = str(item.get("state") or "").upper()
            # MF2: Only decisive review states update latest state (COMMENTED replies never clear CHANGES_REQUESTED)
            if st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest_review_by_actor[norm_actor] = {
                    "id": str(item.get("id") or ""),
                    "state": st,
                    "date": date,
                }

    # Resolve our own GitHub login so other developers' Lookout instances are preserved with their real login
    try:
        my_actor = normalize_login(ghclient.my_login(timeout=5))
    except Exception:  # noqa: BLE001
        my_actor = ""

    # DB findings snapshot for Lookout FP splitting (S1/M2/D22)
    db_findings_by_fp: dict[str, dict] = {}
    my_posted_urls: set[str] = set()
    for fr in c.execute(
        "SELECT id, fp, file, line, status, comment_id, COALESCE(blocking_level, 'blocking') AS bl FROM findings WHERE repo=? AND pr_number=?",
        (repo, int(pr)),
    ).fetchall():
        drow = dict(fr)
        db_findings_by_fp[str(fr["fp"])] = drow
        cid_val = str(drow.get("comment_id") or "").strip()
        if cid_val and db.is_my_post(cid_val):
            my_posted_urls.add(cid_val)

    candidates: list[dict] = []
    pre_excluded: list[dict] = []
    lookout_fp_latest: dict[str, dict] = {}
    anon_map: dict[str, str] = {}

    def _anon_label(actor_key: str, author_kind: str) -> str:
        if author_kind == "lookout":
            return "lookout"
        if author_kind == "author":
            return "author"
        return anon_map.setdefault(actor_key, f"reviewer-{len(anon_map) + 1}")

    def _find_author_reply(cand_date: str, actor_login: str, root_id: str = "") -> dict | None:
        if root_id:
            for ar in author_inline_by_root.get(root_id) or []:
                if ar["date"] > cand_date:
                    return {"ref_id": ar["ref_id"], "date": ar["date"], "url": ar["url"]}
        norm_name = normalize_login(actor_login)
        if norm_name:
            # SF10: normalized bot login + word-boundary mention matching
            pat = re.compile(rf"(?<![\w`/])@{re.escape(norm_name)}(?![\w-])", re.I)
            for ar in author_comments:
                if ar["date"] > cand_date and pat.search(ar["body"]):
                    return {"ref_id": ar["ref_id"], "date": ar["date"], "url": ar["url"]}
        return None

    for source, item, actor, date, is_author in raw_activities:
        raw_body = str(item.get("body") or "")
        cid_str = str(item.get("id") or "")
        url = _strict_pr_url(repo, pr, item.get("html_url"))
        if not cid_str or ghclient.is_relax_comment(raw_body):
            continue

        login_raw = str(actor.get("login") or "")
        norm_actor = normalize_login(login_raw)
        is_lookout_body = ghclient.is_bot_body(raw_body)
        is_known_mine = bool(
            (url and url in my_posted_urls)
            or (my_actor and norm_actor and norm_actor == my_actor)
        )
        is_foreign_lookout = bool(
            is_lookout_body
            and not is_known_mine
            and my_actor
            and norm_actor
            and norm_actor != my_actor
        )
        is_own_lookout = bool(is_lookout_body and not is_foreign_lookout)
        if is_own_lookout:
            author_kind = "lookout"
        elif is_foreign_lookout:
            author_kind = "human_reviewer"
        elif is_author:
            continue
        elif str(actor.get("type") or "").casefold() == "bot":
            if norm_actor not in allowed_bots:
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "noise",
                    "note": f"허용 목록 외 봇({login_raw or 'bot'})",
                    "author_login": login_raw, "url": url,
                })
                continue
            author_kind = "other_bot"
        else:
            author_kind = "human_reviewer"

        updated_at = str(item.get("updated_at") or date or "")
        review_state = str(item.get("state") or "").upper() if source == "review" else ""

        # S6/D29: DISMISSED review or reviewer subsequently approved
        if source == "review" and review_state == "DISMISSED":
            pre_excluded.append({
                "ref_id": f"{source}:{cid_str}", "reason": "resolved_or_outdated",
                "note": "철회(DISMISSED)된 리뷰", "author_login": login_raw, "url": url,
            })
            continue
        latest_rev = latest_review_by_actor.get(norm_actor)
        reviewer_approved_after = bool(
            author_kind != "lookout"
            and latest_rev is not None
            and latest_rev["state"] == "APPROVED"
            and date < latest_rev["date"]
        )
        # SF1: Pre-exclude prior review/issue comments when reviewer subsequently approved,
        # but preserve unresolved inline threads as carried with `reviewer_approved_after` badge (M2-①).
        if reviewer_approved_after and source != "inline":
            pre_excluded.append({
                "ref_id": f"{source}:{cid_str}", "reason": "lgtm_or_approval",
                "note": f"리뷰어({login_raw})가 이후 승인(APPROVED)함",
                "author_login": login_raw, "url": url,
            })
            continue

        # S1/D22: Split Lookout bundled issue comments deterministically by FP_MARKER
        if is_lookout_body and ghclient.FP_MARKER in raw_body:
            display_login = f"{login_raw} (Lookout)" if is_foreign_lookout else "Lookout"
            rest_seg = raw_body
            for fp, _title, where, _rule in ghclient.parse_findings(raw_body):
                seg, _, rest_seg = rest_seg.partition(f"<!-- hermes:fp={fp} -->")
                fp_hash = hashlib.sha1(fp.encode("utf-8")).hexdigest()[:8]
                sub_ref = f"{source}:{cid_str}#fp:{fp_hash}"
                f_db = db_findings_by_fp.get(fp) if is_own_lookout else None
                if f_db is not None:
                    if f_db["status"] in ("resolved", "dismissed", "deferred", "superseded", "rejected"):
                        pre_excluded.append({
                            "ref_id": sub_ref, "reason": "resolved_or_outdated",
                            "note": f"Lookout 지적 {f_db['status']}", "author_login": "Lookout", "url": url,
                        })
                        continue
                    if f_db["bl"] not in ("", "blocking"):
                        pre_excluded.append({
                            "ref_id": sub_ref, "reason": "non_blocking_nit",
                            "note": f"Lookout 비차단({f_db['bl']})", "author_login": "Lookout", "url": url,
                        })
                        continue
                excerpt, was_trunc = _clean_excerpt(seg)
                is_open_mine = bool(
                    f_db is not None
                    and f_db["status"] in ("posted", "confirmed", "unresolved")
                    and f_db["bl"] in ("", "blocking")
                    and db.is_my_post(f_db["comment_id"])
                )
                is_cur = (not floor_iso) or (date >= floor_iso) or (updated_at >= floor_iso)
                if not is_cur and not is_open_mine:
                    pre_excluded.append({
                        "ref_id": sub_ref, "reason": "pre_anchor",
                        "note": f"기준 시점 이전 {display_login} 지적", "author_login": display_login, "url": url,
                    })
                    continue
                fp_key = (norm_actor if is_foreign_lookout else "lookout", fp)
                lookout_fp_latest[fp_key] = {
                    "ref_id": sub_ref,
                    "source": source,
                    "actor_key": norm_actor if is_foreign_lookout else "lookout",
                    "anon_actor": _anon_label(norm_actor, "human_reviewer") if is_foreign_lookout else "lookout",
                    "author_login": display_login,
                    "author_kind": "human_reviewer" if is_foreign_lookout else "lookout",
                    "created_at": date,
                    "updated_at": updated_at,
                    "review_state": "",
                    "path": (f_db["file"] if f_db else where) or "",
                    "line": str((f_db["line"] if f_db else "") or ""),
                    "round": "current" if is_cur else "carried",
                    "carried_reason": "open_lookout_blocking" if (not is_cur and is_open_mine) else "",
                    "is_resolved": False,
                    "is_outdated": False,
                    "edited_after_floor": bool(floor_iso and date < floor_iso <= updated_at),
                    "boundary_uncertain": bool(floor_iso and seen_iso and floor_iso <= date < seen_iso),
                    "author_replied_after": _find_author_reply(date, login_raw),
                    "body": excerpt,
                    "body_sha": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16],
                    "truncated": was_trunc,
                    "url": url,
                    "fp": fp,
                }
            continue

        # Skip pure prior-open reminder banners when individual findings are already tracked
        if is_lookout_body:
            continue

        # Review / inline / general issue comment
        excerpt, was_trunc = _clean_excerpt(raw_body)
        if source == "review":
            if review_state == "APPROVED" and (not excerpt or _LGTM_SHORT_RE.fullmatch(excerpt)):
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "lgtm_or_approval",
                    "note": "APPROVED 리뷰", "author_login": login_raw, "url": url,
                })
                continue
            if not excerpt:
                continue
            commit_id = str(item.get("commit_id") or "")
            is_cur = (commit_id in recent_round_commits) if commit_id else ((not floor_iso) or date >= floor_iso)
            is_carried = (
                not is_cur
                and latest_rev is not None
                and latest_rev["id"] == cid_str
                and latest_rev["state"] == "CHANGES_REQUESTED"
            )
            if not is_cur and not is_carried:
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "pre_anchor",
                    "note": "이전 커밋 리뷰", "author_login": login_raw, "url": url,
                })
                continue
            candidates.append({
                "ref_id": f"{source}:{cid_str}",
                "source": source,
                "actor_key": norm_actor,
                "anon_actor": _anon_label(norm_actor, author_kind),
                "author_login": login_raw,
                "author_kind": author_kind,
                "created_at": date,
                "updated_at": updated_at,
                "review_state": review_state,
                "path": "",
                "line": "",
                "round": "current" if is_cur else "carried",
                "carried_reason": "changes_requested" if is_carried else "",
                "is_resolved": False,
                "is_outdated": False,
                "edited_after_floor": False,
                "boundary_uncertain": False,
                "author_replied_after": _find_author_reply(date, login_raw),
                "body": excerpt,
                "body_sha": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16],
                "truncated": was_trunc,
                "url": url,
            })
        elif source == "inline":
            if not excerpt:
                continue
            root_id = _inline_root_id(item, inline_by_id)
            tstate = thread_states.get(root_id) or {}
            is_resolved = bool(tstate.get("is_resolved"))
            is_outdated = bool(tstate.get("is_outdated"))
            if is_resolved:
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "resolved_or_outdated",
                    "note": "해결(Resolved)된 인라인 스레드", "author_login": login_raw, "url": url,
                })
                continue
            # SF3: Prefer original_commit_id (REST commit_id can advance on non-outdated threads)
            orig_cid = str(item.get("original_commit_id") or item.get("commit_id") or "")
            edited_after = bool(floor_iso and date < floor_iso <= updated_at)
            is_cur = (orig_cid in recent_round_commits) or edited_after
            # MF4/R2-N-SF1: Fail-safe when GraphQL thread state is unavailable OR truncated (>500 threads)
            is_root_comment = not bool(item.get("in_reply_to_id"))
            if not is_cur and (threads_unavailable or threads_truncated) and root_id not in thread_states and is_root_comment:
                is_carried = True
                carried_reason = "thread_state_unknown"
            else:
                is_carried = (not is_cur) and (not is_outdated) and (root_id in thread_states)
                carried_reason = "unresolved_thread" if is_carried else ""
            if not is_cur and not is_carried:
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "resolved_or_outdated" if is_outdated else "pre_anchor",
                    "note": "Outdated 스레드" if is_outdated else "이전 커밋 인라인 댓글",
                    "author_login": login_raw, "url": url,
                })
                continue
            candidates.append({
                "ref_id": f"{source}:{cid_str}",
                "source": source,
                "actor_key": norm_actor,
                "anon_actor": _anon_label(norm_actor, author_kind),
                "author_login": login_raw,
                "author_kind": author_kind,
                "created_at": date,
                "updated_at": updated_at,
                "review_state": "",
                "path": str(item.get("path") or ""),
                "line": str(item.get("line") or item.get("original_line") or ""),
                "round": "current" if is_cur else "carried",
                "carried_reason": carried_reason,
                "is_resolved": False,
                "is_outdated": is_outdated,
                "edited_after_floor": edited_after,
                "boundary_uncertain": False,
                "reviewer_approved_after": reviewer_approved_after,
                "author_replied_after": _find_author_reply(date, login_raw, root_id=root_id),
                "body": excerpt,
                "body_sha": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16],
                "truncated": was_trunc,
                "url": url,
            })
        else:
            # General issue comment
            if not excerpt:
                continue
            if _LGTM_SHORT_RE.fullmatch(excerpt):
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "lgtm_or_approval",
                    "note": "단순 LGTM/승인 댓글", "author_login": login_raw, "url": url,
                })
                continue
            edited_after = bool(floor_iso and date < floor_iso <= updated_at)
            is_cur = (not floor_iso) or (date >= floor_iso) or edited_after
            if not is_cur:
                pre_excluded.append({
                    "ref_id": f"{source}:{cid_str}", "reason": "pre_anchor",
                    "note": "기준 시점 이전 일반 댓글", "author_login": login_raw, "url": url,
                })
                continue
            candidates.append({
                "ref_id": f"{source}:{cid_str}",
                "source": source,
                "actor_key": norm_actor,
                "anon_actor": _anon_label(norm_actor, author_kind),
                "author_login": login_raw,
                "author_kind": author_kind,
                "created_at": date,
                "updated_at": updated_at,
                "review_state": "",
                "path": "",
                "line": "",
                "round": "current",
                "carried_reason": "",
                "is_resolved": False,
                "is_outdated": False,
                "edited_after_floor": edited_after,
                "boundary_uncertain": bool(floor_iso and seen_iso and floor_iso <= date < seen_iso),
                "author_replied_after": _find_author_reply(date, login_raw),
                "body": excerpt,
                "body_sha": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16],
                "truncated": was_trunc,
                "url": url,
            })

    candidates.extend(lookout_fp_latest.values())
    # MF3: Priority truncation — NEVER drop `carried` items; prioritize carried > CHANGES_REQUESTED > newest current
    carried_cands = sorted([x for x in candidates if x["round"] == "carried"], key=lambda x: (x["created_at"], x["ref_id"]))
    current_cands = sorted([x for x in candidates if x["round"] != "carried"], key=lambda x: (x["created_at"], x["ref_id"]))
    omitted_list: list[dict] = []
    if len(carried_cands) + len(current_cands) > _MAX_CANDIDATES:
        rem_slots = max(0, _MAX_CANDIDATES - len(carried_cands))
        cr_cur = [x for x in current_cands if x.get("review_state") == "CHANGES_REQUESTED"]
        other_cur = [x for x in current_cands if x.get("review_state") != "CHANGES_REQUESTED"]
        kept_cur: list[dict] = []
        if len(cr_cur) <= rem_slots:
            kept_cur.extend(cr_cur)
            rem2 = rem_slots - len(cr_cur)
            kept_other = other_cur[-rem2:] if rem2 > 0 else []
            dropped = other_cur[:-rem2] if rem2 > 0 else other_cur
            kept_cur.extend(kept_other)
        else:
            kept_cur.extend(cr_cur[-rem_slots:] if rem_slots > 0 else [])
            dropped = (cr_cur[:-rem_slots] if rem_slots > 0 else cr_cur) + other_cur
        for d in dropped:
            omitted_list.append({
                "ref_id": d["ref_id"],
                "author_login": d["author_login"],
                "round": d["round"],
                "path": d["path"],
                "line": d["line"],
                "url": d["url"],
                "excerpt": _sanitize_output_text(d["body"], 100),
            })
        candidates = sorted(carried_cands + kept_cur, key=lambda x: (x["created_at"], x["ref_id"]))
    else:
        candidates = sorted(carried_cands + current_cands, key=lambda x: (x["created_at"], x["ref_id"]))

    result_obj = {
        "mode": "pass_gap" if mode == "pass_gap" else "standard",
        "repo": repo,
        "pr_number": pr,
        "head_sha": head_sha,
        "floor_iso": floor_iso,
        "anchor_sha": anchor_sha,
        "seen_iso": seen_iso,
        "changed_files": changed_files,
        "candidates": candidates,
        "candidates_omitted": len(omitted_list),
        "omitted": omitted_list,
        "pre_excluded": pre_excluded,
        "threads_truncated": threads_truncated,
        "threads_unavailable": threads_unavailable,
        "comments_total": len(entries.get("issue") or []),
        "reviews_total": len(entries.get("review") or []),
        "local_dryrun_blocking_count": _local_dryrun_blocking_count(c, repo, pr, head_sha),
    }

    if result_obj["mode"] == "pass_gap":
        rev_ts = health.review_completed_timestamp(c, card)
        rev_iso = health.epoch_to_iso_utc(rev_ts)
        for cand in candidates:
            cand["timing_vs_review"] = _compute_timing_vs_review(cand, rev_iso)
        ledger_items, ledger_by_id = _collect_ledger_findings(c, repo, pr)
        base_sha = str((info.get("base") or {}).get("sha") or "")
        raw_diff, diff_source = _fetch_readonly_diff(repo, pr, base_sha, head_sha)
        diff_available = bool(raw_diff and diff_source != "diff_unavailable")
        diff_text = ""
        diff_manifest = ""
        diff_omitted_count = 0
        diff_included_files: list[str] = []
        diff_omitted_files: list[str] = []
        if diff_available:
            pref = _preferred_diff_files(candidates, changed_files)
            packed_text, packed_manifest, diff_omitted_count = prdiff.pack(
                raw_diff, budget=PASS_GAP_DIFF_BUDGET, prefer=pref,
            )
            diff_text = redact_secrets(packed_text)
            diff_manifest = redact_secrets(packed_manifest)
            all_diff_files = [p for p, _ch, _a, _d in prdiff.split_by_file(raw_diff) if p]
            inc_set = {p for p, _ch, _a, _d in prdiff.split_by_file(packed_text) if p}
            diff_included_files = [p for p in all_diff_files if p in inc_set]
            diff_omitted_files = [p for p in all_diff_files if p not in inc_set]
        else:
            diff_manifest = "(PR diff를 가져오지 못했습니다. 코드 확인이 필요한 항목은 반드시 needs_check로 판정하세요.)"
            diff_omitted_files = list(changed_files)
        diff_sha = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()[:16] if diff_available else "unavailable"
        pref_paths = _preferred_diff_files(candidates, changed_files)
        cand_texts = [str(x.get("body") or "") for x in candidates]
        fctx = code_citations.load_repo_files(
            repo,
            head_sha,
            primary_paths=pref_paths,
            mention_texts=cand_texts,
            changed_files=changed_files,
            budget=PASS_GAP_FILE_BUDGET,
            per_file_limit=PASS_GAP_PER_FILE_LIMIT,
            redact_fn=redact_secrets,
        )
        replies = {}
        for candidate in candidates:
            if candidate["source"] != "inline":
                continue
            cid = candidate["ref_id"].split(":")[-1]
            root = _inline_root_id(inline_by_id.get(cid, {}), inline_by_id)
            for reply in author_inline_by_root.get(root, []):
                if reply["is_pr_author"] and candidate["created_at"] < reply["date"]:
                    bound = replies.setdefault(reply["ref_id"], {**reply, "for": []})
                    bound["for"].append(candidate["ref_id"])
        context = gap_context.collect(
            repo, pr, head_sha, (info.get("title") or "") + "\n" + (info.get("body") or observed.get("body") or ""),
            sorted(replies.values(), key=lambda x: x["date"], reverse=True), candidates, deadline, redact_secrets,
        ) if candidates else {}
        previous = health._object(card["payload"]).get("gap_lens_resolution") if card else None
        if (isinstance(previous, dict) and previous.get("status") == "cleared" and previous.get("lens_keys")
                and previous.get("head_sha") == head_sha and previous.get("digest_id")
                and all(previous.get(k) == result_obj[k] for k in ("comments_total", "reviews_total"))):
            result_obj["lens_clearance"] = {"digest_id": previous["digest_id"], "head_sha": head_sha,
                                            "keys": previous["lens_keys"]}
        result_obj.update({
            "gap_context": context,
            "review_completed_at": rev_ts,
            "review_completed_iso": rev_iso,
            "our_ledger_findings": ledger_items,
            "our_ledger_by_id": ledger_by_id,
            "diff_available": diff_available,
            "diff_source": diff_source,
            "diff_text": diff_text,
            "diff_manifest": diff_manifest,
            "diff_omitted_count": int(diff_omitted_count),
            "diff_included_files": diff_included_files,
            "diff_omitted_files": diff_omitted_files,
            "diff_sha": diff_sha,
            "file_context_text": fctx["formatted_text"],
            "file_context_paths": fctx["loaded_paths"],
            "file_context_missing": fctx["missing_paths"],
            "file_context_sha": fctx["sha16"],
            "_lines_by_path": fctx["lines_by_path"],
        })

    return result_obj


def _read_local_repo_files(
    repo: str,
    head_sha: str,
    candidates: list[dict],
    changed_files: list[str],
    *,
    budget: int = PASS_GAP_FILE_BUDGET,
) -> tuple[str, list[str], str]:
    """Delegate to shared `code_citations.load_repo_files` (offline read-only `git show`)."""
    fctx = code_citations.load_repo_files(
        repo,
        head_sha,
        primary_paths=_preferred_diff_files(candidates, changed_files),
        mention_texts=[str(c.get("body") or "") for c in candidates],
        changed_files=changed_files,
        budget=budget,
        per_file_limit=PASS_GAP_PER_FILE_LIMIT,
        redact_fn=redact_secrets,
    )
    return fctx["formatted_text"], fctx["loaded_paths"], fctx["sha16"]


def _build_recommended_action(vcounts: dict[str, int]) -> dict[str, str]:
    """Server-derived unambiguous 1-line decision banner for pass_gap results."""
    missed = int(vcounts.get("likely_missed_blocker") or 0)
    needs = int(vcounts.get("needs_check") or 0)
    if missed > 0:
        return {
            "action": "hold_and_recheck",
            "label": "승인 보류 · 차단 재검토 권장",
            "summary": "내 리뷰가 실제 결함을 놓쳤을 가능성이 높습니다. 내 통과 판단을 그대로 승인하지 말고, 아래 지적을 확인한 뒤 재리뷰하거나 수정 후 승인하세요.",
        }
    if needs > 0:
        return {
            "action": "verify_before_approve",
            "label": "승인 전 직접 확인 필요 (판단 유보)",
            "summary": "제공된 diff·파일만으로 차단/통과를 자동 단정할 수 없는 쟁점이 남아 있습니다. 아래 [확인 포인트]를 직접 확인한 뒤 승인 또는 보류를 결정하세요.",
        }
    return {
        "action": "keep_pass",
        "label": "내 통과 판단 유지 권장 (승인 가능)",
        "summary": "타 리뷰어 지적은 모두 우리 기준상 비차단·범위 밖이거나 기존 원장에서 처리된 항목입니다. 내 통과 판단을 유지하고 승인할 수 있습니다.",
    }


def _prompt_template_text(mode: str = "standard") -> str:
    rel = PASS_GAP_PROMPT_PATH if mode == "pass_gap" else PROMPT_PATH
    tpl_path = Path(config.HERMES_HOME) / rel
    return tpl_path.read_text(encoding="utf-8")


def _contract_text() -> str:
    p = Path(config.HERMES_HOME) / CONTRACT_PATH
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _gap_ledger_evidence(collected):
    # The ranking score is bookkeeping. Keep decisions, rationale and locations
    # identical in the model input and cache key.
    return [{k: v for k, v in finding.items() if k != "signal_score"}
            for finding in collected.get("our_ledger_findings") or []]


def compute_input_sha256(
    collected: dict,
    *,
    engine: str,
    model: str,
    effort: str,
) -> str:
    """S8/SF6/D31: Deterministic cache key including prompt body hash, changed_files, pre_excluded, thread flags."""
    mode = "pass_gap" if collected.get("mode") == "pass_gap" else "standard"
    try:
        prompt_sha = hashlib.sha256(_prompt_template_text(mode).encode("utf-8")).hexdigest()[:16]
    except OSError:
        prompt_sha = PASS_GAP_PROMPT_VERSION if mode == "pass_gap" else PROMPT_VERSION
    key_obj = {
        "prompt_version": PROMPT_VERSION,
        "prompt_sha": prompt_sha,
        "schema_version": SCHEMA_VERSION,
        "redaction_version": REDACTION_VERSION,
        "engine": engine,
        "model": model,
        "effort": effort,
        "head_sha": collected["head_sha"],
        "floor_iso": collected["floor_iso"],
        "changed_files": sorted(collected.get("changed_files") or []),
        "threads_truncated": bool(collected.get("threads_truncated")),
        "threads_unavailable": bool(collected.get("threads_unavailable")),
        "candidates_omitted": int(collected.get("candidates_omitted") or 0),
        "pre_excluded": sorted((x.get("ref_id") or "", x.get("reason") or "") for x in (collected.get("pre_excluded") or [])),
        "candidates": [
            (
                x["ref_id"], x["updated_at"], x["body_sha"], x["round"],
                x["is_resolved"], x["is_outdated"], bool(x["author_replied_after"]),
                bool(x.get("reviewer_approved_after")),
            )
            for x in sorted(collected["candidates"], key=lambda item: item["ref_id"])
        ],
    }
    if mode == "pass_gap":
        contract_sha = hashlib.sha256(_contract_text().encode("utf-8")).hexdigest()[:16]
        key_obj.update({
            "mode": "pass_gap",
            "pass_gap_prompt_version": PASS_GAP_PROMPT_VERSION,
            "contract_sha": contract_sha,
            "review_completed_iso": str(collected.get("review_completed_iso") or ""),
            "diff_sha": str(collected.get("diff_sha") or ""),
            "file_context_sha": str(collected.get("file_context_sha") or "none"),
            "context": gap_context.evidence_context(collected.get("gap_context")),
            "lens_clearance": collected.get("lens_clearance"),
            "local_blockers": collected.get("local_dryrun_blocking_count"),
            "activity_counts": [collected.get("comments_total"), collected.get("reviews_total")],
            "ledger_sha": hashlib.sha256(json.dumps(_gap_ledger_evidence(collected), sort_keys=True).encode("utf-8")).hexdigest()[:16],
        })
    return hashlib.sha256(json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _escape_untrusted_tags(text: str) -> str:
    return (text or "").replace("<", "\\u003c").replace(">", "\\u003e")


def _build_prompt(collected: dict) -> str:
    mode = "pass_gap" if collected.get("mode") == "pass_gap" else "standard"
    template = _prompt_template_text(mode)
    llm_payload = {
        "repo": collected["repo"],
        "pr_number": collected["pr_number"],
        "head_sha": collected["head_sha"][:10],
        "floor_at": collected["floor_iso"],
        "anchor_commit": collected["anchor_sha"][:10],
        "changed_files": collected["changed_files"][:120],
        "candidates": [
            {
                "ref_id": x["ref_id"],
                "actor": x["anon_actor"],
                "kind": x["author_kind"],
                "round": x["round"],
                "created_at": x["created_at"],
                "review_state": x["review_state"],
                "path": x["path"],
                "line": x["line"],
                "author_replied_after": bool(x["author_replied_after"]),
                "body": x["body"],
                **({"timing_vs_review": x.get("timing_vs_review", "unknown")} if mode == "pass_gap" else {}),
            }
            for x in collected["candidates"]
        ],
    }
    if mode == "pass_gap":
        llm_payload["review_completed_at"] = str(collected.get("review_completed_iso") or "")
        llm_payload["our_ledger_findings"] = _gap_ledger_evidence(collected)
        llm_payload["gap_context"] = gap_context.evidence_context(collected.get("gap_context"))
    safe_json = _escape_untrusted_tags(json.dumps(llm_payload, ensure_ascii=False, indent=2))
    values = {"__TIMELINE_JSON__": safe_json}
    if mode == "pass_gap":
        values.update({
            "__CONTRACT_TEXT__": _contract_text(),
            "__DIFF_MANIFEST__": _escape_untrusted_tags(str(collected.get("diff_manifest") or "")),
            "__DIFF_TEXT__": _escape_untrusted_tags(str(collected.get("diff_text") or "")),
            "__FILE_CONTEXT_TEXT__": _escape_untrusted_tags(str(collected.get("file_context_text") or "").strip()
                                                            or "(로컬 미러 원본 파일 없음 — diff 기준으로만 보수 판정하세요.)"),
        })
    # One pass: a document containing a placeholder cannot expand another input.
    out = re.sub("|".join(values), lambda m: values[m.group()], template)
    return out


def _has_location_signal(sources: list[dict], changed_files: set[str]) -> bool:
    basenames = {os.path.basename(p).casefold() for p in changed_files if p}
    for src in sources:
        if src.get("path"):
            return True
        body = src.get("body") or ""
        for m in _FILE_LOC_RE.findall(body):
            path_only = m.split(":", 1)[0]
            if path_only in changed_files or os.path.basename(path_only).casefold() in basenames:
                return True
        for bn in basenames:
            if len(bn) >= 5 and bn in body.casefold():
                return True
    return False


def _verify_quote_in_sources(quote: str, sources: list[dict]) -> bool:
    nq = _norm_for_substring(quote)
    if len(nq) < 8:
        return False
    return any(nq in _norm_for_substring(src.get("body") or "") for src in sources)


def validate_and_rebind(raw_llm: dict, collected: dict) -> dict:
    """M4/M5/Q2/Q5/S3/S4: Strictly validate LLM output, rebind metadata, enforce exclusions & evidence cap."""
    if not isinstance(raw_llm, dict):
        raise ValueError("invalid_result: expected JSON object")
    if has_secret(json.dumps(raw_llm, ensure_ascii=False)):
        raise ValueError("invalid_result: secret_detected_in_output")

    repo = collected["repo"]
    pr = int(collected["pr_number"])
    changed_files_set = set(collected["changed_files"])
    ref_map = {x["ref_id"]: x for x in collected["candidates"]}

    groups_out: list[dict] = []
    cited_refs: set[str] = set()

    for idx, g in enumerate(raw_llm.get("groups") or [], start=1):
        if not isinstance(g, dict):
            continue
        raw_srefs = g.get("source_refs") or []
        if not isinstance(raw_srefs, list):
            continue
        seen_in_group: set[str] = set()
        rebound_sources: list[dict] = []
        raw_linked_cands: list[dict] = []
        for sr in raw_srefs:
            if not isinstance(sr, dict):
                continue
            rid = str(sr.get("ref_id") or "").strip()
            if not rid or rid not in ref_map or rid in seen_in_group:
                continue
            seen_in_group.add(rid)
            cand = ref_map[rid]
            raw_linked_cands.append(cand)
            cited_refs.add(rid)
            raw_quote = str(sr.get("quote") or "").strip()
            q_verified = _verify_quote_in_sources(raw_quote, [cand])
            display_quote = (
                _sanitize_output_text(raw_quote, 120)
                if q_verified
                else _sanitize_output_text(cand["body"], 100)
            )
            rebound_sources.append({
                "ref_id": rid,
                "author_login": cand["author_login"],
                "author_kind": cand["author_kind"],
                "actor_key": cand["actor_key"],
                "created_at": cand["created_at"],
                "path": cand["path"],
                "line": cand["line"],
                "round": cand["round"],
                "author_replied_after": cand["author_replied_after"],
                "boundary_uncertain": bool(cand.get("boundary_uncertain")),
                "edited_after_floor": bool(cand.get("edited_after_floor")),
                "reviewer_approved_after": bool(cand.get("reviewer_approved_after")),
                "truncated": bool(cand.get("truncated")),
                "url": _strict_pr_url(repo, pr, cand["url"]),
                "quote": display_quote,
                "quote_verified": q_verified,
                **({"timing_vs_review": cand.get("timing_vs_review", "unknown")} if collected.get("mode") == "pass_gap" else {}),
            })
        if not rebound_sources:
            continue

        cat = str(g.get("category") or "other").strip()
        if cat not in VALID_CATEGORIES:
            cat = "other"
        plain_title = _sanitize_output_text(g.get("plain_title"), 140) or "차단 지적"
        plain_problem = _sanitize_output_text(g.get("plain_problem"), 360)
        plain_done = _sanitize_output_text(g.get("plain_done_criteria"), 260)
        evidence_note = _sanitize_output_text(g.get("evidence_note"), 220)

        source_paths = {s["path"] for s in rebound_sources if s.get("path")}
        allowed_paths = changed_files_set | source_paths
        aff = []
        for fp in (g.get("affected_files") or []):
            if isinstance(fp, str) and fp in allowed_paths and fp not in aff:
                aff.append(fp)
        for sp in sorted(source_paths):
            if sp not in aff:
                aff.append(sp)

        # Q5: Server-capped evidence_strength (LLM may only lower, never exceed deterministic cap)
        llm_ev = str(g.get("evidence_strength") or "needs_verification").strip()
        if llm_ev not in EVIDENCE_RANK:
            llm_ev = "needs_verification"
        has_loc = _has_location_signal(raw_linked_cands, changed_files_set)
        failure_quote = str(g.get("failure_quote") or "").strip()
        fquote_ok = _verify_quote_in_sources(failure_quote, raw_linked_cands)
        hedged = all(bool(_HEDGE_RE.search(c_item.get("body") or "")) for c_item in raw_linked_cands)
        downgrade_reasons: list[str] = []
        if not has_loc:
            downgrade_reasons.append("no_location")
        if not fquote_ok:
            downgrade_reasons.append("quote_unverified")
        if hedged:
            downgrade_reasons.append("hedged")
        if has_loc and fquote_ok and not hedged:
            cap_rank = EVIDENCE_RANK["strong"]
        elif has_loc or fquote_ok:
            cap_rank = EVIDENCE_RANK["needs_verification"]
        else:
            cap_rank = EVIDENCE_RANK["weak"]
        final_rank = min(EVIDENCE_RANK[llm_ev], cap_rank)
        downgraded = final_rank < EVIDENCE_RANK[llm_ev]

        distinct_reviewers = len({s["actor_key"] for s in rebound_sources if s.get("actor_key")})
        has_carried = any(s["round"] == "carried" for s in rebound_sources)
        has_current = any(s["round"] == "current" for s in rebound_sources)
        has_author_reply = any(bool(s.get("author_replied_after")) for s in rebound_sources)

        group_entry = {
            "group_id": f"g{len(groups_out) + 1}",
            "category": cat,
            "category_label": CATEGORY_LABELS[cat],
            "plain_title": plain_title,
            "plain_problem": plain_problem,
            "plain_done_criteria": plain_done,
            "affected_files": aff[:10],
            "evidence_strength": RANK_TO_EVIDENCE[final_rank],
            "evidence_downgraded": downgraded,
            "downgrade_reasons": downgrade_reasons if downgraded else [],
            "evidence_note": evidence_note,
            "distinct_reviewers": distinct_reviewers,
            "source_count": len(rebound_sources),
            "round": "both" if (has_current and has_carried) else ("carried" if has_carried else "current"),
            "has_author_reply": has_author_reply,
            "sources": rebound_sources,
        }

        if collected.get("mode") == "pass_gap":
            # Server-computed timing_vs_review (never trusted to LLM)
            src_timings = {s.get("timing_vs_review", "unknown") for s in rebound_sources}
            has_after = "after_review" in src_timings
            has_before = "before_review" in src_timings
            if has_after and has_before:
                timing_vs_review = "both"
            elif has_after:
                timing_vs_review = "after_review"
            elif has_before:
                timing_vs_review = "before_review"
            else:
                timing_vs_review = "unknown"

            # Server-validated related_finding_ids against actual DB ledger rows
            ledger_by_id = collected.get("our_ledger_by_id") or {}
            rel_ids: list[int] = []
            rel_findings: list[dict] = []
            for raw_fid in (g.get("related_finding_ids") or []):
                try:
                    fid_int = int(raw_fid)
                except (TypeError, ValueError):
                    continue
                if fid_int in ledger_by_id and fid_int not in rel_ids:
                    rel_ids.append(fid_int)
                    lf = ledger_by_id[fid_int]
                    rel_findings.append({
                        "id": lf["id"],
                        "head": lf["head"],
                        "status": lf["status"],
                        "blocking_level": lf["blocking_level"],
                        "file": lf["file"],
                        "line": lf["line"],
                        "title": lf["title"],
                    })

            raw_verdict = str(g.get("gap_verdict") or "needs_check").strip()
            gap_verdict = raw_verdict if raw_verdict in VALID_GAP_VERDICTS else "needs_check"
            gap_reason = _sanitize_output_text(g.get("gap_reason"), 360)
            gap_code_evidence = _sanitize_output_text(g.get("gap_code_evidence"), 260)
            next_check_point = _sanitize_output_text(g.get("next_check_point"), 220)
            gap_downgrade_reason = ""

            diff_available = bool(collected.get("diff_available"))
            diff_omitted_set = set(collected.get("diff_omitted_files") or [])
            file_ctx_set = set(collected.get("file_context_paths") or [])
            lines_by_path = collected.get("_lines_by_path") if isinstance(collected.get("_lines_by_path"), dict) else {}
            raw_cites = g.get("code_citations")
            has_raw_cites = isinstance(raw_cites, list) and len(raw_cites) > 0
            verified_cites, rejected_cites = code_citations.verify_code_citations(
                raw_cites,
                repo=repo,
                head_sha=collected["head_sha"],
                lines_by_path=lines_by_path,
                allow_mirror_lookup=bool(lines_by_path),
                redact_fn=redact_secrets,
                sanitize_fn=_sanitize_output_text,
            )
            provenance = code_citations.summarize_provenance(
                verified_cites,
                has_comment_sources=bool(rebound_sources),
            )
            has_any_code_ctx = diff_available or bool(file_ctx_set)
            details, error = gap_context.evaluate(
                g, collected, seen_in_group, rel_findings, verified_cites, _sanitize_output_text)
            if error == "blocking_code":
                gap_verdict = "likely_missed_blocker"
            elif error:
                gap_verdict, gap_downgrade_reason = "needs_check", error
                next_check_point = next_check_point or (
                    "선행 PR의 병합 커밋이 현재 HEAD에 포함되는지 확인하세요." if details["external_only"]
                    else "현재 HEAD의 실행 경로와 제시된 근거가 일치하는지 확인하세요.")
            if details["disposition"] == "prerequisite_met" and gap_verdict == "contract_non_blocking":
                gap_reason = "병합 커밋이 현재 HEAD에 포함됩니다. 선행 조건만 확인했습니다."
            elif gap_verdict == "already_in_ledger" and not rel_ids:
                gap_verdict = "needs_check"
                gap_downgrade_reason = "no_matching_ledger_finding"
            elif gap_verdict in ("likely_missed_blocker", "contract_non_blocking"):
                if not has_any_code_ctx:
                    gap_verdict = "needs_check"
                    gap_downgrade_reason = "diff_unavailable"
                elif aff and all((f in diff_omitted_set and f not in file_ctx_set) for f in aff):
                    gap_verdict = "needs_check"
                    gap_downgrade_reason = "affected_files_omitted_from_diff"
                elif has_raw_cites and not verified_cites:
                    gap_verdict = "needs_check"
                    gap_downgrade_reason = "all_code_citations_invalid"
                elif lines_by_path and not verified_cites:
                    gap_verdict = "needs_check"
                    gap_downgrade_reason = "no_verified_code_citation"
                elif not gap_code_evidence and not verified_cites:
                    gap_verdict = "needs_check"
                    gap_downgrade_reason = "no_code_evidence"

            if gap_verdict != "contract_non_blocking":
                details["disposition"] = ""
            if gap_downgrade_reason:
                gap_reason = "제출된 근거만으로 최종 판정을 확인할 수 없습니다."
            if gap_downgrade_reason and not next_check_point:
                next_check_point = "현재 커밋에서 해당 파일의 실행 경로와 영향을 확인하세요."
            if error == "blocking_code" and not gap_downgrade_reason:
                gap_reason = "코드에서 확인된 차단 사유는 이관과 별도로 재검토해야 합니다."
            if details.get("followup_unverified") and gap_verdict == "contract_non_blocking":
                gap_reason = "후속 이슈의 범위와 상태는 확인되지 않았습니다. 코드 영향만 평가했습니다."
            group_entry.update({
                **details,
                "disposition_label": gap_context.LABELS.get(details["disposition"], ""),
                "timing_vs_review": timing_vs_review,
                "gap_verdict": gap_verdict,
                "gap_verdict_label": GAP_VERDICT_LABELS[gap_verdict],
                "group_action_label": ("기존 리뷰 유지 · " + gap_context.LABELS[details["disposition"]]
                                       if details["disposition"] else GROUP_ACTION_LABELS[gap_verdict]),
                "gap_verdict_downgraded": bool(gap_downgrade_reason),
                "gap_downgrade_reason": gap_downgrade_reason,
                "gap_reason": gap_reason,
                "gap_code_evidence": gap_code_evidence,
                "code_citations": verified_cites,
                "rejected_citation_count": int(rejected_cites),
                "provenance": provenance,
                "next_check_point": next_check_point if gap_verdict == "needs_check" else "",
                "related_finding_ids": rel_ids,
                "related_findings": rel_findings,
            })

        groups_out.append(group_entry)

    # M4: Server-verified exclusions + contradiction guard -> needs_review
    valid_excluded: list[dict] = list(collected["pre_excluded"])
    llm_excluded_refs: set[str] = set()
    needs_review: list[dict] = []
    needs_review_refs: set[str] = set()

    for ex in raw_llm.get("excluded") or []:
        if not isinstance(ex, dict):
            continue
        rid = str(ex.get("ref_id") or "").strip()
        if not rid or rid not in ref_map or rid in llm_excluded_refs or rid in needs_review_refs:
            continue
        cand = ref_map[rid]
        reason = str(ex.get("reason") or "noise").strip()
        if reason not in VALID_EXCLUDED_REASONS:
            reason = "noise"
        note = _sanitize_output_text(ex.get("note"), 160)

        contradiction = ""
        if cand["round"] == "carried":
            contradiction = "carried_over_cannot_exclude"
        elif reason == "resolved_or_outdated" and not (cand["is_resolved"] or cand["is_outdated"]):
            contradiction = "not_resolved_or_outdated"
        elif reason == "lgtm_or_approval" and not (
            cand["review_state"] == "APPROVED" or _LGTM_SHORT_RE.fullmatch(cand["body"].strip())
        ):
            contradiction = "not_lgtm_or_approval"
        elif reason == "pre_anchor" and cand["round"] == "current":
            contradiction = "after_floor_cannot_be_pre_anchor"
        elif reason == "noise" and cand["author_kind"] != "other_bot":
            # SF5: human/lookout comments cannot be discarded as bot noise
            contradiction = "non_bot_cannot_be_noise"
        elif reason in ("non_blocking_nit", "question_only") and (
            cand["review_state"] == "CHANGES_REQUESTED" or cand["author_kind"] == "lookout"
        ):
            # SF5: explicit CHANGES_REQUESTED or DB-confirmed blocking Lookout finding cannot be dismissed as nit/question
            contradiction = "explicit_blocker_cannot_be_nit"

        if contradiction:
            # If the same ref was already cited in a group, do not double-flag as needs_review
            if rid not in cited_refs:
                needs_review_refs.add(rid)
                needs_review.append({
                    "ref_id": rid,
                    "author_login": cand["author_login"],
                    "author_kind": cand["author_kind"],
                    "round": cand["round"],
                    "path": cand["path"],
                    "line": cand["line"],
                    "url": _strict_pr_url(repo, pr, cand["url"]),
                    "excerpt": _sanitize_output_text(cand["body"], 140),
                    "rejected_reason": reason,
                    "contradiction": contradiction,
                })
            continue

        llm_excluded_refs.add(rid)
        valid_excluded.append({
            "ref_id": rid,
            "reason": reason,
            "note": note,
            "author_login": cand["author_login"],
            "url": _strict_pr_url(repo, pr, cand["url"]),
        })

    # M4/D24: Coverage accounting — expose any candidate silently omitted by LLM
    unclassified: list[dict] = []
    for rid, cand in ref_map.items():
        if rid not in cited_refs and rid not in llm_excluded_refs and rid not in needs_review_refs:
            unclassified.append({
                "ref_id": rid,
                "author_login": cand["author_login"],
                "author_kind": cand["author_kind"],
                "round": cand["round"],
                "path": cand["path"],
                "line": cand["line"],
                "url": _strict_pr_url(repo, pr, cand["url"]),
                "excerpt": _sanitize_output_text(cand["body"], 140),
            })

    current_n = sum(1 for x in collected["candidates"] if x["round"] == "current")
    carried_n = sum(1 for x in collected["candidates"] if x["round"] == "carried")
    headline = _sanitize_output_text(raw_llm.get("headline"), 220)
    if not headline:
        headline = (
            f"핵심 차단 쟁점 {len(groups_out)}건이 정리되었습니다."
            if groups_out else "마지막 변경 이후 남아 있는 차단 지적이 없습니다."
        )
    anchor_reason = _sanitize_output_text(raw_llm.get("anchor_reason"), 220) or (
        f"마지막 non-merge 커밋 {collected['anchor_sha'][:10]} 기준 (새 라운드 후보 {current_n}건 · 이전 라운드 미해결 {carried_n}건)"
    )

    out = {
        "schema_version": SCHEMA_VERSION,
        "boundary": {
            "floor_at": collected["floor_iso"],
            "anchor_sha": collected["anchor_sha"][:10],
            "seen_at": collected["seen_iso"],
            "anchor_reason": anchor_reason,
            "current_candidates": current_n,
            "carried_candidates": carried_n,
            "candidates_omitted": collected["candidates_omitted"],
            "threads_truncated": collected["threads_truncated"],
            "threads_unavailable": bool(collected.get("threads_unavailable")),
            "local_dryrun_blocking_count": collected["local_dryrun_blocking_count"],
        },
        "headline": headline,
        "groups": groups_out,
        "needs_review": needs_review,
        "unclassified": unclassified,
        "omitted": list(collected.get("omitted") or []),
        "excluded": valid_excluded,
    }
    if collected.get("mode") == "pass_gap":
        gap_context.apply_clearance(collected, groups_out, _contract_text())
        vcounts = {k: 0 for k in ("likely_missed_blocker", "contract_non_blocking", "already_in_ledger", "needs_check")}
        tcounts = {"after_review": 0, "before_review": 0, "both": 0, "unknown": 0}
        for grp in groups_out:
            gv = grp.get("gap_verdict") or "needs_check"
            if gv in vcounts:
                vcounts[gv] += 1
            tv = grp.get("timing_vs_review") or "unknown"
            if tv in tcounts:
                tcounts[tv] += 1
        pending = len(needs_review) + len(unclassified) + int(collected.get("candidates_omitted") or 0)
        counts = {k: sum(g["disposition"] == k for g in groups_out) for k in gap_context.LABELS}
        focus = [g["group_id"] for g in groups_out if g["gap_verdict"] in ("likely_missed_blocker", "needs_check")
                 and not g["external_only"]]
        context = collected.get("gap_context", {})
        partial = int(context.get("omitted") or 0) + sum(
            d.get("lookup", "ok") != "ok" or bool(d.get("truncated")) for d in context.get("documents", []))
        rec_action = _build_recommended_action(dict(vcounts, needs_check=vcounts["needs_check"] + pending))
        if pending and not vcounts["likely_missed_blocker"]:
            rec_action["summary"] = "미검토 후보와 남은 확인 사항을 검토한 뒤 승인 여부를 판단하세요."
        if rec_action["action"] == "keep_pass":
            rec_action.update(label="기존 리뷰 유지 권장", summary="검토한 범위에서 추가 차단 근거가 없습니다.")
        parts = [f"{label} {vcounts[k]}건" for k, label in (
            ("likely_missed_blocker", "누락 의심"), ("needs_check", "확인 필요"), ("already_in_ledger", "원장 처리"))
                 if vcounts[k]]
        parts += [f"{gap_context.LABELS[k]} {n}건" for k, n in counts.items() if n]
        if pending:
            parts.append(f"미검토 후보 {pending}건")
        out["headline"] = rec_action["label"]
        out["mode"] = "pass_gap"
        out["pass_gap"] = {
            "version": PASS_GAP_PROMPT_VERSION,
            "cleared_by_digest": (collected.get("lens_clearance") or {}).get("digest_id")
                if counts["lens_cleared"] and rec_action["action"] == "keep_pass" else None,
            "checked_at": health.epoch_to_iso_utc(db.now()),
            "pending_count": pending,
            "partial_context_count": partial,
            "focus_ids": focus[:8],
            "focus_remaining": max(0, len(focus) - 8),
            "disposition_counts": counts,
            "recommended_action": rec_action,
            "summary": " · ".join(parts) or "대조할 쟁점이 없습니다.",
            "review_completed_at": str(collected.get("review_completed_iso") or ""),
            "diff_available": bool(collected.get("diff_available")),
            "diff_omitted_count": int(collected.get("diff_omitted_count") or 0),
            "file_context_count": len(collected.get("file_context_paths") or []),
            "file_context_paths": list(collected.get("file_context_paths") or [])[:12],
            "missing_source_paths": list(collected.get("file_context_missing") or [])[:10],
            "verdict_counts": vcounts,
            "timing_counts": tcounts,
        }
    return out


def _prune_old_rows(c, repo: str, pr: int):
    """S11: Keep latest N rows per PR, never deleting a row referenced by `reused_from_id`."""
    rows = c.execute(
        "SELECT id, reused_from_id FROM pr_comment_digests WHERE repo=? AND pr_number=? ORDER BY id DESC",
        (repo, int(pr)),
    ).fetchall()
    if len(rows) <= _MAX_HISTORY_PER_PR:
        return
    keep_ids = {int(r["id"]) for r in rows[:_MAX_HISTORY_PER_PR]}
    for r in rows[:_MAX_HISTORY_PER_PR]:
        if r["reused_from_id"]:
            keep_ids.add(int(r["reused_from_id"]))
    drop_ids = [int(r["id"]) for r in rows[_MAX_HISTORY_PER_PR:] if int(r["id"]) not in keep_ids]
    if drop_ids:
        c.execute(
            f"DELETE FROM pr_comment_digests WHERE id IN ({','.join('?' * len(drop_ids))})",
            tuple(drop_ids),
        )


def run_digest_job(digest_id: int, *, force: bool = False, mode: str = ""):
    """Worker entrypoint executed in a background subprocess (`python -m src.comment_digest --id N`)."""
    with db.connect() as c:
        row = _get(c, digest_id)
        if not row or row["status"] != "running":
            return
        token = row["run_token"] or ""
        card = _card(c, row["card_id"]) if row["card_id"] else None
        eff_mode = mode if mode in ("standard", "pass_gap") else ""
        if not eff_mode:
            try:
                pmeta = json.loads(row["progress_json"] or "{}")
            except (TypeError, ValueError):
                pmeta = {}
            if isinstance(pmeta, dict) and pmeta.get("mode") in ("standard", "pass_gap"):
                eff_mode = str(pmeta["mode"])
            else:
                eff_mode = mode_for_card(card)
        # Nit: worker self-stamps runner_pid so recovery sees real PID even if parent HTTP thread died after Popen
        c.execute(
            "UPDATE pr_comment_digests SET runner_pid=?, updated_at=? WHERE id=? AND run_token=? AND status='running'",
            (os.getpid(), db.now(), digest_id, token),
        )
        repo, pr, head = row["repo"], int(row["pr_number"]), row["head_sha"] or ""
        eng, model, effort = row["engine"], row["model"] or "", row["effort"] or ""
        lease_until = float(row["lease_until"] or (db.now() + 900))
        try:
            _set_progress(c, digest_id, token, "collecting")
            deadline = time.monotonic() + min(120.0, max(10.0, lease_until - db.now()))
            collected = collect_and_prepare(c, repo, pr, head, deadline, mode=eff_mode, card=card)
            input_sha = compute_input_sha256(collected, engine=eng, model=model, effort=effort)

            # Q4/D9/D32: Cache hit reuse without calling LLM
            if not force:
                orig = c.execute(
                    """SELECT id, group_count, anchor_at FROM pr_comment_digests
                       WHERE repo=? AND pr_number=? AND input_sha256=?
                         AND status='ready' AND result_json IS NOT NULL AND id != ?
                       ORDER BY id DESC LIMIT 1""",
                    (repo, pr, input_sha, digest_id),
                ).fetchone()
                if orig is not None:
                    now = db.now()
                    c.execute(
                        """UPDATE pr_comment_digests
                           SET status='ready', input_sha256=?, reused_from_id=?, anchor_at=?,
                               group_count=?, comments_total=?, reviews_total=?,
                               progress_json=NULL, result_json=NULL, error=NULL, updated_at=?
                           WHERE id=? AND run_token=? AND status='running'""",
                        (
                            input_sha, int(orig["id"]), orig["anchor_at"], int(orig["group_count"] or 0),
                            collected["comments_total"], collected["reviews_total"],
                            now, digest_id, token,
                        ),
                    )
                    _prune_old_rows(c, repo, pr)
                    return

            # Q3/D36: Zero remote candidates -> skip LLM completely
            if not collected["candidates"]:
                local_n = collected["local_dryrun_blocking_count"]
                headline = (
                    f"원격 GitHub에 남아 있는 차단 코멘트가 없습니다. (로컬 미게시 Lookout 차단 {local_n}건 — 아래 리뷰 코멘트 참조)"
                    if local_n else "마지막 변경 이후 남아 있는 차단 코멘트가 없습니다."
                )
                empty_res = validate_and_rebind({"headline": headline, "groups": [], "excluded": []}, collected)
                now = db.now()
                c.execute(
                    """UPDATE pr_comment_digests
                       SET status='ready', input_sha256=?, anchor_at=?, group_count=0,
                           comments_total=?, reviews_total=?, progress_json=NULL,
                           result_json=?, error=NULL, updated_at=?
                       WHERE id=? AND run_token=? AND status='running'""",
                    (
                        input_sha, collected["floor_iso"], collected["comments_total"],
                        collected["reviews_total"], json.dumps(empty_res, ensure_ascii=False),
                        now, digest_id, token,
                    ),
                )
                _prune_old_rows(c, repo, pr)
                return

            _set_progress(c, digest_id, token, "analyzing")
            prompt = _build_prompt(collected)
            remaining = max(30, int(lease_until - db.now() - 15))
            # M7/C7/D38: Strictly input_only=True inside an empty scratch directory
            with tempfile.TemporaryDirectory(prefix="lookout-digest-") as scratch:
                raw_llm = engines.run_json(
                    prompt,
                    engine=eng,
                    model=model,
                    effort=effort,
                    cwd=scratch,
                    add_dir=scratch,
                    timeout=min(remaining, 300),
                    input_only=True,
                )

            _set_progress(c, digest_id, token, "validating")
            validated = validate_and_rebind(raw_llm, collected)

            _set_progress(c, digest_id, token, "saving")
            now = db.now()
            c.execute(
                """UPDATE pr_comment_digests
                   SET status='ready', input_sha256=?, anchor_at=?, group_count=?,
                       comments_total=?, reviews_total=?, progress_json=NULL,
                       result_json=?, error=NULL, updated_at=?
                   WHERE id=? AND run_token=? AND status='running'""",
                (
                    input_sha,
                    collected["floor_iso"],
                    len(validated["groups"]),
                    collected["comments_total"],
                    collected["reviews_total"],
                    json.dumps(validated, ensure_ascii=False),
                    now, digest_id, token,
                ),
            )
            _prune_old_rows(c, repo, pr)
        except Exception as exc:  # noqa: BLE001
            if engines.is_quota_error(str(exc)):
                engines.mark_engine_cooldown(c, eng, str(exc))
            _fail(c, digest_id, token, redact_secrets(str(exc), 280))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", type=int, required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--mode", default="", choices=("", "standard", "pass_gap"))
    ns = parser.parse_args()
    run_digest_job(ns.id, force=ns.force, mode=ns.mode)
