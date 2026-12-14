"""Lookout long-term review quality evaluation metrics, schemas, and blind A/B scorer.

Design principles:
- Import-safe: zero side effects, zero live DB mutations, zero GitHub writes.
- Strict read-only SQLite access (`mode=ro`) for online live telemetry & candidate mining.
- Versioned schemas (`RUN_SCHEMA_VERSION`, `METRIC_SCHEMA_VERSION`) so raw normalized
  runs stored locally under `.eval/runs/` can be re-scored at zero LLM cost whenever
  rubrics or metric formulas evolve.
- Python 3.10+ compatible.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import random
import re
import sqlite3
from collections import Counter, defaultdict
from typing import Any

RUN_SCHEMA_VERSION = "1.0"
DATASET_SCHEMA_VERSION = "1.0"
METRIC_SCHEMA_VERSION = "v1"

SUPPORTED_METRIC_VERSIONS = ("v1",)

DEFAULT_GUARDRAILS = {
    "max_fp_overblock_rate": 0.20,
    "max_must_catch_miss_rate": 0.20,
    "min_citation_grounding_rate": 0.85,
    "max_p90_duration_sec": 900.0,
}

AUDIT_LABELS = frozenset({"TP-Block", "TP-Note", "Over-block", "FP"})

_TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣_]{2,}")
_STOP_TOKENS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "into", "not",
    "있는", "없는", "경우", "발생", "처리", "확인", "필요", "가능", "수정", "코드",
    "리뷰", "지적", "차단", "비차단", "문제", "오류", "누락", "검증",
})


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_local_ts(ts: Any) -> str:
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError):
        return "-"


def _fmt_local_day(ts: Any) -> str:
    if not ts:
        return "unknown"
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OSError):
        return "unknown"


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except (ValueError, TypeError):
        return default


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return round(float(sorted_vals[idx]), 2)


def _ratio(num: int | float, den: int | float) -> float | None:
    if not den:
        return None
    return round(float(num) / float(den), 4)


def _f_beta(precision: float | None, recall: float | None, beta: float) -> float | None:
    if precision is None or recall is None:
        return None
    b2 = beta * beta
    denom = b2 * precision + recall
    if denom <= 0:
        return 0.0
    return round((1.0 + b2) * precision * recall / denom, 4)


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    abs_path = os.path.abspath(os.path.expanduser(db_path))
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"SQLite DB not found: {abs_path}")
    conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _is_foreign_finding(row: Any) -> bool:
    cid = str(_row_get(row, "comment_id") or "").strip()
    if cid:
        return cid == "exists"
    body = _safe_json_loads(_row_get(row, "body"), {})
    return bool(body.get("foreign_comment_url"))


def _resolve_digest_result_json(
    c: sqlite3.Connection,
    row: Any,
    *,
    has_reused_col: bool,
    orig_cache: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    raw = _row_get(row, "result_json")
    if raw:
        return _safe_json_loads(raw, {})
    if has_reused_col:
        reused_id = _row_get(row, "reused_from_id")
        if reused_id:
            oid = int(reused_id)
            if oid not in orig_cache:
                orig = c.execute(
                    "SELECT result_json FROM pr_comment_digests WHERE id = ?",
                    (oid,),
                ).fetchone()
                orig_cache[oid] = _safe_json_loads(orig["result_json"], {}) if orig else {}
            return orig_cache[oid]
    return {}


def _latest_pass_gap_digests_by_pr(
    c: sqlite3.Connection,
    *,
    cutoff: float | None = None,
) -> tuple[int, dict[tuple[str, int], tuple[Any, dict[str, Any]]]]:
    """Return (ready_rows_count, {(repo, pr_number): (row, parsed_result_json)}) for latest ready pass_gap per PR."""
    cols = {r["name"] for r in c.execute("PRAGMA table_info(pr_comment_digests)").fetchall()}
    has_reused = "reused_from_id" in cols
    sel_cols = "id, repo, pr_number, head_sha, result_json" + (", reused_from_id" if has_reused else "")
    dg_where = " WHERE status='ready'" + (" AND created_at >= ?" if cutoff is not None else "")
    dg_args = (cutoff,) if cutoff is not None else ()
    rows = c.execute(
        f"SELECT {sel_cols} FROM pr_comment_digests{dg_where} ORDER BY id DESC",
        dg_args,
    ).fetchall()
    orig_cache: dict[int, dict[str, Any]] = {}
    latest_by_pr: dict[tuple[str, int], tuple[Any, dict[str, Any]]] = {}
    for d in rows:
        key = (str(d["repo"]), int(d["pr_number"]))
        if key in latest_by_pr:
            continue
        rj = _resolve_digest_result_json(c, d, has_reused_col=has_reused, orig_cache=orig_cache)
        pg = rj.get("pass_gap")
        if not isinstance(pg, dict) or not pg:
            continue
        if rj.get("mode") not in (None, "", "pass_gap"):
            continue
        latest_by_pr[key] = (d, rj)
    return len(rows), latest_by_pr


def _extract_group_files(grp: dict[str, Any]) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        p = str(raw or "").strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if p and p not in seen:
            seen.add(p)
            files.append(p)

    aff = grp.get("affected_files")
    if isinstance(aff, list):
        for path in aff:
            if isinstance(path, str):
                _add(path)
    if not files:
        for key in ("code_citations", "sources"):
            items = grp.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        _add(item.get("path"))
    return files


# ── Track A: Online Live Telemetry (Read-Only) ────────────────────────────────


def compute_live_telemetry(db_path: str, *, days: int | None = None) -> dict[str, Any]:
    """Compute read-only review quality telemetry from Lookout's SQLite DB."""
    c = _open_ro_sqlite(db_path)
    try:
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cutoff = None
        if days is not None and days > 0:
            cutoff = datetime.datetime.now(datetime.timezone.utc).timestamp() - float(days) * 86400.0

        def _where_ts(col: str = "created_at") -> tuple[str, tuple[Any, ...]]:
            if cutoff is None:
                return "", ()
            return f" WHERE {col} >= ?", (cutoff,)

        w_sql, w_args = _where_ts("created_at")
        cards = c.execute(f"SELECT * FROM cards{w_sql}", w_args).fetchall()
        review_cards = [r for r in cards if r["kind"] == "review"]
        ts_vals = [float(r["created_at"]) for r in cards if r["created_at"]]

        by_repo: Counter[str] = Counter()
        by_tier: Counter[str] = Counter()
        by_engine_model: Counter[str] = Counter()
        gap_lens_cards: list[dict[str, Any]] = []
        for r in review_cards:
            by_repo[str(r["repo"] or "?")] += 1
            p = _safe_json_loads(r["payload"], {})
            by_tier[str(p.get("hybrid_tier") or "unset")] += 1
            eng = str(r["engine"] or "?")
            mod = str(r["model"] or "?")
            by_engine_model[f"{eng}/{mod}"] += 1
            if "gap_lens" in str(r["key"] or "") or p.get("gap_lens_focus") or p.get("gap_lens_resolution"):
                glr = p.get("gap_lens_resolution") or {}
                gap_lens_cards.append({
                    "card_id": int(r["id"]),
                    "repo": r["repo"],
                    "pr_number": int(r["pr_number"]),
                    "status": r["status"],
                    "resolution": glr.get("status") if isinstance(glr, dict) else None,
                })

        findings = c.execute(f"SELECT * FROM findings{w_sql}", w_args).fetchall()
        own_blk_status: Counter[str] = Counter()
        foreign_blk_status: Counter[str] = Counter()
        non_blk_status: Counter[str] = Counter()
        by_day_own_blk: dict[str, Counter[str]] = defaultdict(Counter)

        for f in findings:
            bl = str(f["blocking_level"] or "blocking")
            st = str(f["status"] or "unknown")
            if bl != "blocking":
                non_blk_status[st] += 1
                continue
            if _is_foreign_finding(f):
                foreign_blk_status[st] += 1
            else:
                own_blk_status[st] += 1
                by_day_own_blk[_fmt_local_day(f["created_at"])][st] += 1

        own_total = sum(own_blk_status.values())
        own_rejected = own_blk_status["rejected"]
        own_resolved = own_blk_status["resolved"]
        own_deferred = own_blk_status["deferred"]
        own_dismissed = own_blk_status["dismissed"]
        own_closed = own_resolved + own_deferred + own_dismissed

        # Finding re-reviews & code citation grounding
        fr_own: Counter[str] = Counter()
        fr_foreign: Counter[str] = Counter()
        evidence_downgraded = 0
        citations_verified = 0
        citations_rejected = 0
        if "pr_finding_reviews" in tables:
            for r in c.execute(f"SELECT status, verdict, result_json FROM pr_finding_reviews{w_sql}", w_args).fetchall():
                rj = _safe_json_loads(r["result_json"], {})
                label = str(r["verdict"] or r["status"] or "unknown")
                if rj.get("is_foreign"):
                    fr_foreign[label] += 1
                else:
                    fr_own[label] += 1
                if rj.get("evidence_downgraded"):
                    evidence_downgraded += 1
                for cit in (rj.get("code_citations") or []):
                    if isinstance(cit, dict) and cit.get("verified"):
                        citations_verified += 1
                citations_rejected += int(rj.get("rejected_citation_count") or 0)

        dispositions: Counter[str] = Counter()
        if "pr_finding_dispositions" in tables:
            for r in c.execute(f"SELECT disposition FROM pr_finding_dispositions{w_sql}", w_args).fetchall():
                dispositions[str(r["disposition"] or "unknown")] += 1

        # Pass-gap recall signal (latest ready pass_gap digest per PR)
        digests_ready = 0
        digests_with_pass_gap = 0
        pass_gap_verdicts: Counter[str] = Counter()
        pass_gap_actions: Counter[str] = Counter()
        if "pr_comment_digests" in tables:
            digests_ready, latest_pg_by_pr = _latest_pass_gap_digests_by_pr(c, cutoff=cutoff)
            for _d, rj in latest_pg_by_pr.values():
                pg = rj.get("pass_gap")
                if not isinstance(pg, dict) or not pg:
                    continue
                digests_with_pass_gap += 1
                for k, v in (pg.get("verdict_counts") or {}).items():
                    pass_gap_verdicts[str(k)] += int(v or 0)
                ra = pg.get("recommended_action")
                if isinstance(ra, dict):
                    ra_s = str(ra.get("action") or ra.get("code") or ra.get("label") or "unknown")
                else:
                    ra_s = str(ra or "unknown")
                pass_gap_actions[ra_s] += 1

        # Convergence & Latency (completed attempts only for round counts & durations)
        rounds_dist: Counter[int] = Counter()
        durations: list[float] = []
        attempts_total = 0
        unique_attempt_prs = 0
        if "review_attempts" in tables:
            att_by_pr: dict[tuple[str, int], int] = defaultdict(int)
            for a in c.execute(f"SELECT repo, pr_number, status, created_at, updated_at FROM review_attempts{w_sql}", w_args).fetchall():
                attempts_total += 1
                if a["status"] != "completed":
                    continue
                att_by_pr[(str(a["repo"]), int(a["pr_number"]))] += 1
                if a["created_at"] and a["updated_at"] and float(a["updated_at"]) >= float(a["created_at"]):
                    durations.append(float(a["updated_at"]) - float(a["created_at"]))
            unique_attempt_prs = len(att_by_pr)
            for cnt in att_by_pr.values():
                rounds_dist[cnt] += 1
        durations.sort()
        single_round_prs = rounds_dist.get(1, 0)
        high_round_prs = sum(cnt for r_num, cnt in rounds_dist.items() if r_num >= 5)

        pg_items_total = sum(pass_gap_verdicts.values())
        pg_missed = pass_gap_verdicts.get("likely_missed_blocker", 0)
        cit_total = citations_verified + citations_rejected

        return {
            "metric_schema_version": METRIC_SCHEMA_VERSION,
            "generated_at": _utc_now_iso(),
            "db_path": os.path.abspath(os.path.expanduser(db_path)),
            "window_days": days,
            "overview": {
                "period_start": _fmt_local_ts(min(ts_vals)) if ts_vals else "-",
                "period_end": _fmt_local_ts(max(ts_vals)) if ts_vals else "-",
                "total_cards": len(cards),
                "review_cards": len(review_cards),
                "unique_prs": len({(r["repo"], int(r["pr_number"])) for r in cards}),
                "total_findings": len(findings),
                "by_repo": dict(by_repo.most_common()),
                "by_tier": dict(by_tier.most_common()),
                "by_engine_model": dict(by_engine_model.most_common(12)),
            },
            "precision": {
                "own_blocking_total": own_total,
                "own_blocking_status": dict(own_blk_status),
                "foreign_blocking_total": sum(foreign_blk_status.values()),
                "foreign_blocking_status": dict(foreign_blk_status),
                "non_blocking_total": sum(non_blk_status.values()),
                "verifier_rejection_rate": _ratio(own_rejected, own_total),
                "closed_own_blocking_total": own_closed,
                "resolved_rate": _ratio(own_resolved, own_closed),
                "valid_defect_rate": _ratio(own_resolved + own_deferred, own_closed),
                "dismissed_rate": _ratio(own_dismissed, own_closed),
                "deferred_rate": _ratio(own_deferred, own_closed),
                "finding_reviews_own": dict(fr_own),
                "finding_reviews_foreign": dict(fr_foreign),
                "dispositions": dict(dispositions),
                "by_day_own_blocking": {d: dict(cnt) for d, cnt in sorted(by_day_own_blk.items())},
            },
            "recall": {
                "digests_ready": digests_ready,
                "digests_with_pass_gap": digests_with_pass_gap,
                "pass_gap_items_total": pg_items_total,
                "pass_gap_verdicts": dict(pass_gap_verdicts),
                "pass_gap_actions": dict(pass_gap_actions),
                "likely_missed_blocker_rate": _ratio(pg_missed, pg_items_total),
                "gap_lens_cards": gap_lens_cards,
            },
            "grounding": {
                "citations_verified": citations_verified,
                "citations_rejected": citations_rejected,
                "citation_grounding_rate": _ratio(citations_verified, cit_total),
                "evidence_downgraded_count": evidence_downgraded,
            },
            "convergence": {
                "review_attempts_total": attempts_total,
                "unique_attempt_prs": unique_attempt_prs,
                "rounds_distribution": {str(k): v for k, v in sorted(rounds_dist.items())},
                "single_round_rate": _ratio(single_round_prs, unique_attempt_prs),
                "high_round_5plus_rate": _ratio(high_round_prs, unique_attempt_prs),
                "max_rounds": max(rounds_dist.keys()) if rounds_dist else 0,
                "completed_attempts": len(durations),
                "p50_duration_sec": _percentile(durations, 0.50),
                "p90_duration_sec": _percentile(durations, 0.90),
            },
        }
    finally:
        c.close()


def _fmt_pct(val: float | None) -> str:
    return f"{val * 100:.1f}%" if val is not None else "N/A"


def _fmt_dur(sec: float | None) -> str:
    if sec is None:
        return "N/A"
    if sec < 60:
        return f"{sec:.1f}s"
    return f"{sec / 60.0:.1f}m ({sec:.0f}s)"


def format_telemetry_markdown(t: dict[str, Any]) -> str:
    ov = t["overview"]
    pr = t["precision"]
    rc = t["recall"]
    gr = t["grounding"]
    cv = t["convergence"]
    win = f"최근 {t['window_days']}일" if t.get("window_days") else "전체 기간"
    lines = [
        f"# Lookout 라이브 리뷰 품질 텔레메트리 ({win})",
        f"- 생성 시각: `{t['generated_at']}` · 지표 스키마: `{t['metric_schema_version']}`",
        *([f"- DB: `{t['db_path']}`"] if t.get("db_path") else []),
        f"- 관측 기간: `{ov['period_start']}` ~ `{ov['period_end']}` · 고유 PR **{ov['unique_prs']}건** · 리뷰 카드 **{ov['review_cards']}건** · 지적 **{ov['total_findings']}건**",
        "",
        "## 핵심 4축 요약",
        "| 축 | 지표 | 수치 | 비고 |",
        "|---|---|---|---|",
        f"| 정밀도 | Verifier 사전 기각률 (자체 차단) | **{_fmt_pct(pr['verifier_rejection_rate'])}** | `{pr['own_blocking_status'].get('rejected', 0)}/{pr['own_blocking_total']}` |",
        f"| 정밀도 | 종료 자체 차단 실제 수정률 (`resolved`) | **{_fmt_pct(pr['resolved_rate'])}** | 유효 결함 인정률(수정+추후반영) **{_fmt_pct(pr['valid_defect_rate'])}** |",
        f"| 정밀도 | 종료 자체 차단 철회·오탐률 (`dismissed`) | **{_fmt_pct(pr['dismissed_rate'])}** | 종료 `{pr['closed_own_blocking_total']}`건 기준 |",
        f"| 재현율 | 통과 간극 누락 가능성 (`likely_missed_blocker`) | **{_fmt_pct(rc['likely_missed_blocker_rate'])}** | 대조 `{rc['digests_with_pass_gap']}`건 / 항목 `{rc['pass_gap_items_total']}`건 |",
        f"| 근거 신뢰 | 서버 검증 코드 인용 통과율 | **{_fmt_pct(gr['citation_grounding_rate'])}** | 검증 `{gr['citations_verified']}` · 기각 `{gr['citations_rejected']}` · 자동 전환 `{gr['evidence_downgraded_count']}`건 |",
        f"| 수렴·지연 | 1회 완료율 / 5회+ 장기 라운드율 | **{_fmt_pct(cv['single_round_rate'])}** / **{_fmt_pct(cv['high_round_5plus_rate'])}** | 최대 `{cv['max_rounds']}`회 (`{cv['unique_attempt_prs']}` PR) |",
        f"| 수렴·지연 | 완료 소요 시간 (P50 / P90) | **{_fmt_dur(cv['p50_duration_sec'])}** / **{_fmt_dur(cv['p90_duration_sec'])}** | 완료 시도 `{cv['completed_attempts']}`건 |",
    ]
    by_day = pr.get("by_day_own_blocking") or {}
    if by_day:
        lines.extend(["", "## 일별 자체 차단 추이"])
        for day, cnts in by_day.items():
            summary = ", ".join(f"{k}={v}" for k, v in sorted(cnts.items()))
            lines.append(f"- `{day}`: {summary}")
    return "\n".join(lines)


# ── Track B: Stratified Golden Dataset Builder (Read-Only) ────────────────────


def _finding_rubric_entry(f: Any, *, source: str) -> dict[str, Any]:
    body = _safe_json_loads(f["body"], {})
    problem = str(body.get("problem") or body.get("summary") or "").strip()
    return {
        "id": f"f-{f['id']}",
        "source": source,
        "file": str(f["file"] or "").strip(),
        "line": str(f["line"] or "").strip(),
        "title": str(f["title"] or "").strip(),
        "fp": str(f["fp"] or "").strip(),
        "keywords": sorted(_tokenize(f"{f['title'] or ''} {problem} {f['fp'] or ''}"))[:12],
        "notes": problem[:240],
    }


def build_dataset_draft(
    db_path: str,
    *,
    suite_name: str = "core-v1",
    per_category: int = 3,
) -> dict[str, Any]:
    """Mine stratified Golden PR cases with initial rubric hints from read-only live DB."""
    c = _open_ro_sqlite(db_path)
    try:
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        review_cards = c.execute("SELECT * FROM cards WHERE kind='review' ORDER BY updated_at DESC").fetchall()
        findings = c.execute("SELECT * FROM findings ORDER BY id ASC").fetchall()

        c_by_pr: dict[tuple[str, int], list[Any]] = defaultdict(list)
        for r in review_cards:
            c_by_pr[(str(r["repo"]), int(r["pr_number"]))].append(r)

        f_by_pr: dict[tuple[str, int], list[Any]] = defaultdict(list)
        for f in findings:
            f_by_pr[(str(f["repo"]), int(f["pr_number"]))].append(f)

        # Pass-gap missed blockers by PR (evaluate only each PR's latest ready pass_gap digest)
        pg_missed_by_pr: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        if "pr_comment_digests" in tables:
            _ready_cnt, latest_pg_by_pr = _latest_pass_gap_digests_by_pr(c)
            for key, (d, rj) in latest_pg_by_pr.items():
                pg = rj.get("pass_gap")
                if not isinstance(pg, dict):
                    continue
                vc = pg.get("verdict_counts") or {}
                if int(vc.get("likely_missed_blocker") or 0) <= 0:
                    continue
                # Extract missed topics from groups matching comment_digest.py pass_gap schema
                missed_entries: list[dict[str, Any]] = []
                for grp in (rj.get("groups") or []):
                    if not isinstance(grp, dict):
                        continue
                    gv = str(grp.get("gap_verdict") or "").strip()
                    if gv == "likely_missed_blocker":
                        title = str(grp.get("plain_title") or "").strip()
                        problem = str(grp.get("plain_problem") or "").strip()
                        reason = str(grp.get("gap_reason") or "").strip()
                        notes_parts: list[str] = []
                        for part in (problem, reason):
                            if part and part not in notes_parts:
                                notes_parts.append(part)
                        notes = " — ".join(notes_parts)
                        files = _extract_group_files(grp)
                        file_val = files[0] if len(files) == 1 else ""
                        missed_entries.append({
                            "id": f"pg-{d['pr_number']}-{len(missed_entries) + 1}",
                            "source": "pass_gap_likely_missed_blocker",
                            "file": file_val,
                            "line": "",
                            "title": title or "타 리뷰어 차단 쟁점",
                            "fp": "",
                            "keywords": sorted(_tokenize(f"{title} {problem} {reason}"))[:12],
                            "notes": notes[:240],
                        })
                if not missed_entries:
                    missed_entries.append({
                        "id": f"pg-{d['pr_number']}-1",
                        "source": "pass_gap_likely_missed_blocker",
                        "file": "",
                        "line": "",
                        "title": str(pg.get("summary") or "타 리뷰어 차단 쟁점")[:120],
                        "fp": "",
                        "keywords": sorted(_tokenize(str(pg.get("summary") or "")))[:12],
                        "notes": str(pg.get("summary") or "")[:240],
                    })
                pg_missed_by_pr[key] = missed_entries

        pools: dict[str, list[tuple[float, tuple[str, int], dict[str, Any]]]] = {
            "recall_bug": [],
            "recall_gap": [],
            "precision_fp": [],
            "convergence": [],
            "clean_lgtm_edge": [],
        }

        for key, rcs in c_by_pr.items():
            repo, pr = key
            fs = f_by_pr[key]
            latest = rcs[0]
            earliest = rcs[-1]
            lp = _safe_json_loads(latest["payload"], {})
            heads_ordered: list[str] = []
            for r in reversed(rcs):
                h = str(r["head_sha"] or "").strip()
                if h and h not in heads_ordered:
                    heads_ordered.append(h)

            own_blk = [f for f in fs if (f["blocking_level"] or "blocking") == "blocking" and not _is_foreign_finding(f)]
            res_blk = [f for f in own_blk if f["status"] == "resolved"]
            dis_blk = [f for f in own_blk if f["status"] == "dismissed"]
            rej_blk = [f for f in own_blk if f["status"] == "rejected"]

            # For cold-start bug recall, prefer the head_sha where the blocking finding was FIRST detected!
            first_bug_head = (
                str(res_blk[0]["head_sha"] or "") if res_blk and res_blk[0]["head_sha"]
                else (heads_ordered[0] if heads_ordered else str(latest["head_sha"] or ""))
            )
            first_fp_head = (
                str((dis_blk or rej_blk)[0]["head_sha"] or "") if (dis_blk or rej_blk) and (dis_blk or rej_blk)[0]["head_sha"]
                else str(latest["head_sha"] or "")
            )
            latest_head = str(latest["head_sha"] or "")
            base_sha = str(latest["base_sha"] or earliest["base_sha"] or "")
            title = str(lp.get("title") or "")

            if res_blk:
                pools["recall_bug"].append((
                    float(len(res_blk)),
                    key,
                    {
                        "repo": repo,
                        "pr_number": pr,
                        "title": title,
                        "head_sha": first_bug_head,
                        "base_sha": base_sha,
                        "replay_heads": [first_bug_head],
                        "expected_gate": "block",
                        "must_catch": [_finding_rubric_entry(f, source="resolved_blocking") for f in res_blk[:6]],
                        "must_not_block": [_finding_rubric_entry(f, source=f["status"]) for f in (dis_blk + rej_blk)[:4]],
                        "selection_reason": f"resolved_blocking={len(res_blk)}",
                    },
                ))
            if key in pg_missed_by_pr:
                pools["recall_gap"].append((
                    float(len(pg_missed_by_pr[key])),
                    key,
                    {
                        "repo": repo,
                        "pr_number": pr,
                        "title": title,
                        "head_sha": latest_head,
                        "base_sha": base_sha,
                        "replay_heads": [latest_head],
                        "expected_gate": "block",
                        "must_catch": pg_missed_by_pr[key],
                        "must_not_block": [_finding_rubric_entry(f, source=f["status"]) for f in (dis_blk + rej_blk)[:4]],
                        "selection_reason": f"pass_gap_missed={len(pg_missed_by_pr[key])}",
                    },
                ))
            if dis_blk or rej_blk:
                score = len(dis_blk) * 2.0 + len(rej_blk)
                pools["precision_fp"].append((
                    score,
                    key,
                    {
                        "repo": repo,
                        "pr_number": pr,
                        "title": title,
                        "head_sha": first_fp_head,
                        "base_sha": base_sha,
                        "replay_heads": [first_fp_head],
                        "expected_gate": "block" if res_blk else "pass_or_note",
                        "must_catch": [_finding_rubric_entry(f, source="resolved_blocking") for f in res_blk[:4]],
                        "must_not_block": [_finding_rubric_entry(f, source=f["status"]) for f in (dis_blk + rej_blk)[:6]],
                        "selection_reason": f"dismissed={len(dis_blk)},verifier_rejected={len(rej_blk)}",
                    },
                ))
            if len(heads_ordered) >= 3:
                # Pick first and last head for multi-commit convergence testing
                conv_heads = [heads_ordered[0], heads_ordered[-1]]
                pools["convergence"].append((
                    float(len(heads_ordered)),
                    key,
                    {
                        "repo": repo,
                        "pr_number": pr,
                        "title": title,
                        "head_sha": heads_ordered[-1],
                        "base_sha": base_sha,
                        "replay_heads": conv_heads,
                        "expected_gate": "pass_or_note" if latest["status"] in ("archived", "done", "lgtm") else "block",
                        "must_catch": [_finding_rubric_entry(f, source="resolved_blocking") for f in res_blk[:4]],
                        "must_not_block": [_finding_rubric_entry(f, source=f["status"]) for f in (dis_blk + rej_blk)[:4]],
                        "selection_reason": f"distinct_heads={len(heads_ordered)},cards={len(rcs)}",
                    },
                ))
            if not own_blk and latest["status"] in ("archived", "done") and key not in pg_missed_by_pr:
                is_partial = bool(lp.get("partial_review"))
                pools["clean_lgtm_edge"].append((
                    (10.0 if is_partial else 0.0) + float(latest["updated_at"] or 0) / 1e12,
                    key,
                    {
                        "repo": repo,
                        "pr_number": pr,
                        "title": title,
                        "head_sha": latest_head,
                        "base_sha": base_sha,
                        "replay_heads": [latest_head],
                        "expected_gate": "pass_or_note",
                        "must_catch": [],
                        "must_not_block": [],
                        "selection_reason": "clean_partial_review" if is_partial else "clean_lgtm",
                    },
                ))

        # Select uniquely across categories (prioritize recall_gap & precision_fp so rare categories aren't starved)
        chosen_keys: set[tuple[str, int]] = set()
        cases: list[dict[str, Any]] = []
        cat_order = ("recall_gap", "precision_fp", "recall_bug", "convergence", "clean_lgtm_edge")
        selected_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for cat in cat_order:
            sorted_pool = sorted(pools[cat], key=lambda x: x[0], reverse=True)
            for _sc, key, item in sorted_pool:
                if len(selected_by_cat[cat]) >= per_category:
                    break
                if key in chosen_keys:
                    continue
                chosen_keys.add(key)
                slug = f"{item['repo'].split('/')[-1]}-{item['pr_number']}"
                case_obj = {
                    "case_id": f"{cat}:{slug}",
                    "category": cat,
                    "repo": item["repo"],
                    "pr_number": item["pr_number"],
                    "title": item["title"],
                    "head_sha": item["head_sha"],
                    "base_sha": item["base_sha"],
                    "replay_heads": item["replay_heads"],
                    "selection_reason": item["selection_reason"],
                    "rubric": {
                        "expected_gate": item["expected_gate"],
                        "must_catch": item["must_catch"],
                        "must_not_block": item["must_not_block"],
                    },
                }
                selected_by_cat[cat].append(case_obj)

        for cat in ("recall_bug", "recall_gap", "precision_fp", "convergence", "clean_lgtm_edge"):
            cases.extend(selected_by_cat[cat])

        return {
            "dataset_schema_version": DATASET_SCHEMA_VERSION,
            "suite_name": suite_name,
            "created_at": _utc_now_iso(),
            "source_db": os.path.abspath(os.path.expanduser(db_path)),
            "note": "로컬 전용 골든 벤치마크 데이터셋 — 절대 Git에 커밋하지 마세요.",
            "cases": cases,
        }
    finally:
        c.close()


# ── Track B: Deterministic Matching & Versioned Scoring ───────────────────────


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    toks = {t.lower() for t in _TOKEN_RE.findall(text)}
    return {t for t in toks if t not in _STOP_TOKENS and not t.isdigit()}
