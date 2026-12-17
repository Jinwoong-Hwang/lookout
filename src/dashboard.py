"""Local Kanban dashboard (stdlib only).

  python -m src.dashboard      # then open http://127.0.0.1:8788

Board view + operator actions (start / rereview / ignore / unblock).
"""
import json
import logging
import os
import re
import sqlite3
import subprocess
import csv
import datetime
import hashlib
import io
import ipaddress
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import (approver, comment_digest, commenter, config, db, diagnostic, engines, feedback, finding_review, ghclient, health,
               guideline_api, guideline_store, guidelines, handler, keys, model_catalog, poller, pr_classifier, profiles,
               progress, recap, relax, relax_infer, relax_review, review_store, review_submission, router, settings, tick, ui, worktree)
from .config import CFG

LOG = logging.getLogger(__name__)


def _kick_fast_stages():
    """Run `--fast-stages` via kick_tick while preserving 0-arg lambda mocks in legacy tests."""
    try:
        kick_tick("fast-stages")
    except TypeError:
        kick_tick()


def kick_tick(mode: str = ""):
    """클릭 즉시 tick을 깨워 리뷰/승인이 바로 시작되게 함 (5분 주기 대기 회피).
    - mode="" (기본): Fast Loop (fast.lock) + Slow Loop (tick.lock) 시도.
    - mode="fast": Fast Loop만 실행 (tick.lock 무관).
    - mode="fast-stages": commenting->lgtm->approve_blocked만 실행 (blocking=True, tick.lock 무관).
    - mode="slow": Slow Loop만 실행 (tick.lock)."""
    cmd = [os.sys.executable, "-m", "src.tick"]
    if mode in ("fast", "fast-stages", "slow"):
        cmd.append(f"--{mode}")
    try:
        subprocess.Popen(cmd,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:  # noqa: BLE001
        pass

DASHBOARD_HOST = CFG.get("dashboard_host", "127.0.0.1")
PORT = int(CFG.get("dashboard_port", 8788))
WRITE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in
                       CFG.get("dashboard_write_networks", ["127.0.0.0/8", "::1/128"]))

LANES = [
    ("triage", "📥 리뷰 대상", ["triage"], False),
    ("intake", "⏳ 대기열", ["intake"], False),
    ("reviewing", "🔍 리뷰 진행", ["reviewing", "verifying", "commenting", "lgtm"], False),
    ("commented", "💬 피드백 완료", ["commented"], False),
    ("approve_blocked", "🔒 승인 대기", ["approve_blocked", "approving", "review_posting"], False),
    ("done", "🏁 머지 대기", ["done"], False),
    ("failed", "⚠️ 실패", ["failed"], False),
]


@lru_cache(maxsize=64)
def _coverage_scope(root, repo, pr, digest, filenames):
    """Cache immutable classifications across board polls, never the review or waiver state."""
    policy = review_store.load_guidelines_snapshot(repo, pr, digest, root=root)
    if not policy:
        raise LookupError("Missing review policy snapshot")
    # The planner ignores exclusions that would remove the entire diff.
    paths = handler.non_excluded_paths(list(filenames), policy.get("exclude_globs") or []) or list(filenames)
    required, _ = handler.coverage_targets_for(paths, policy)
    return paths, required


def _coverage_summary(c, card, meta, state):
    """Only report verified coverage of this completed attempt at its original policy."""
    attempt = meta.get("review_attempt_id") if card["kind"] == "approve" else card["key"]
    current = state.get("last_file_diff_hashes")
    if (not current or not attempt or attempt != state.get("last_completed_attempt_id")
            or not card["head_sha"] or card["head_sha"] != state.get("last_completed_head")):
        return None
    row = c.execute("SELECT guidelines_hash FROM review_attempts WHERE attempt_id=? AND status='completed'",
                    (attempt,)).fetchone()
    if not row or not row["guidelines_hash"]:
        return None
    try:
        paths, required = _coverage_scope(review_store.reviews_root(), card["repo"], card["pr_number"],
                                          row["guidelines_hash"], tuple(current))
    except LookupError:
        return None
    reviewed = state.get("reviewed_file_hashes") or {}
    waived = state.get("waived_file_hashes") or {}
    seen = {p for p in paths if current[p] and reviewed.get(p) == current[p]}
    missing = [p for p in required if p not in seen]
    skipped = [p for p in missing if current[p] and waived.get(p) == current[p]]
    optional = sorted(set(paths).difference(required, seen))
    excluded = sorted(set(current).difference(paths))
    return {
        "required_total": len(required), "required_reviewed": len(required) - len(missing),
        "waived": skipped, "optional_omitted": optional, "excluded": excluded,
        "required_pending": sorted(set(missing).difference(skipped)),
        "optional_reviewed": len(paths) - len(required) - len(optional),
    }


def build_board():
    with db.connect() as c:
        cards = c.execute(
            # kind='issue' 는 걷어낸 이슈 작업 기능의 옛 카드다 — 라이브 DB 에 남아 있어도
            # 리뷰 보드에 PR 카드처럼 섞이지 않게 뺀다.
            "SELECT * FROM cards WHERE kind NOT IN ('root','issue') AND status!='archived'"
            " ORDER BY updated_at DESC"
        ).fetchall()
        # 머지 대기(done) 레인에 같은 PR 의 구형 커밋 카드가 중복 노출되지 않게 최신 1건만 유지
        active_pr_heads = {
            (r["repo"], r["pr_number"]): (r["head_sha"] or "")
            for r in cards if r["status"] != "done"
        }
        seen_done_prs: set[tuple[str, int]] = set()
        deduped_cards = []
        for r in cards:
            if r["status"] == "done":
                prk = (r["repo"], r["pr_number"])
                if prk in seen_done_prs:
                    continue
                if prk in active_pr_heads and active_pr_heads[prk] and r["head_sha"] and active_pr_heads[prk] != r["head_sha"]:
                    continue
                seen_done_prs.add(prk)
            deduped_cards.append(r)
        cards = deduped_cards
        done_keys = [card["key"] for card in cards if card["status"] == "done"]
        done_event_by_key: dict[str, tuple[str, float]] = {}
        if done_keys:
            ph = ",".join("?" for _ in done_keys)
            for r in c.execute(
                f"""SELECT key, type, ts FROM events
                    WHERE key IN ({ph})
                      AND type IN ('approve_done','approve_already_by_me','approve_dryrun','lgtm_own_pr','approve_skipped_policy')
                    ORDER BY id DESC""",
                tuple(done_keys),
            ).fetchall():
                if r["key"] not in done_event_by_key:
                    done_event_by_key[r["key"]] = (r["type"], float(r["ts"] or 0))
        out = []
        timing_stats = progress.load_timing_stats(c)
        pool_configured = engines.is_auto_pool_configured(c)
        gpolicy_cached = None
        if pool_configured:
            try:
                gpolicy_cached = guidelines.load_policy()
            except Exception:  # noqa: BLE001 - N2: never break /api/board on policy.json error
                gpolicy_cached = None
        attempt_counts = {
            (r["repo"], r["pr_number"]): int(r["n"])
            for r in c.execute(
                "SELECT repo, pr_number, COUNT(*) n FROM review_attempts WHERE status='completed' GROUP BY repo, pr_number"
            ).fetchall()
        }
        legacy_review_counts = {
            (r["repo"], r["pr_number"]): int(r["n"])
            for r in c.execute(
                "SELECT repo, pr_number, COUNT(*) n FROM cards WHERE (kind='review' AND status IN ('commented','lgtm','done')) OR kind='approve' GROUP BY repo, pr_number"
            ).fetchall()
        }
        # S1: 내 열린 차단 · 타 리뷰어(exists) 열린 차단 · 차단 작성자 결정 대기를 따로 센다(행당 1개 사유).
        open_blocking_counts: dict[tuple[str, int], int] = {}
        foreign_blocking_counts: dict[tuple[str, int], int] = {}
        pending_blocking_counts: dict[tuple[str, int], int] = {}
        for r in c.execute(
            "SELECT repo, pr_number, "
            "SUM(CASE WHEN status IN ('posted','confirmed','unresolved') AND COALESCE(comment_id,'') != 'exists' THEN 1 ELSE 0 END) mine, "
            "SUM(CASE WHEN status IN ('posted','confirmed','unresolved') AND comment_id = 'exists' THEN 1 ELSE 0 END) foreign_n, "
            "SUM(CASE WHEN status IN ('dismiss_pending','defer_pending') THEN 1 ELSE 0 END) pending_n "
            f"FROM findings WHERE {db.BLOCKING_SQL} "
            "AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending') "
            "GROUP BY repo, pr_number"
        ).fetchall():
            k = (r["repo"], r["pr_number"])
            open_blocking_counts[k] = int(r["mine"] or 0)
            foreign_blocking_counts[k] = int(r["foreign_n"] or 0)
            pending_blocking_counts[k] = int(r["pending_n"] or 0)
        # M2: PR 단위 차단(타 리뷰어 열린 차단·차단 결정 대기)은 원래 카드가 보관(archived)돼도
        # 현재 카드에서 보이고 처리할 수 있어야 한다 — PR 마다 가장 최근 review 카드에 함께 싣는다.
        newest_review_by_pr: dict[tuple[str, int], int] = {}
        for card in cards:
            if card["kind"] == "review":
                k = (card["repo"], card["pr_number"])
                newest_review_by_pr[k] = max(newest_review_by_pr.get(k, 0), int(card["id"]))
        closure_history_by_pr: dict[tuple[str, int], list[dict]] = {}
        dismissed_split_by_pr: dict[tuple[str, int], list[int]] = {}  # [accepted, withdrawn]
        active_prs = {(card["repo"], card["pr_number"]) for card in cards}
        health_by_pr = {(row["repo"], row["pr_number"]): row
                        for row in c.execute("SELECT * FROM pr_health_signals") if (row["repo"], row["pr_number"]) in active_prs}
        latest_diagnostics = {}
        for row in c.execute("""
            SELECT repo, pr_number, id, status, verdict, head_sha FROM pr_diagnostics
            WHERE id IN (
                SELECT MAX(id) FROM pr_diagnostics
                WHERE NOT (status='failed' AND error='cancelled')
                GROUP BY repo, pr_number
            )
            """):
            pr_key = (row["repo"], row["pr_number"])
            if pr_key in active_prs:
                latest_diagnostics[pr_key] = {key: row[key] for key in ("id", "status", "verdict", "head_sha")}
        relax_by_pr = relax.bulk_pr_relax_summaries(c, active_prs) if active_prs else {}
        stale_pr_days = settings.effective(c, "stale_pr_days")
        dormant_pr_days = settings.effective(c, "dormant_pr_days")
        try:
            latest_pass_gap_by_pr = comment_digest.bulk_latest_pass_gap_digests(c, active_prs) if active_prs else {}
        except sqlite3.OperationalError:
            latest_pass_gap_by_pr = {}
        acked_foreign_tokens_by_pr: dict[tuple[str, int], set[str]] = {}
        if active_prs:
            for r in c.execute(
                """SELECT c.repo, c.pr_number, e.detail
                   FROM events e
                   JOIN cards c ON c.key = e.key
                   WHERE c.kind='review'
                     AND e.type IN ('comment_posted', 'comment_dryrun_published')"""
            ).fetchall():
                pk = (r["repo"], r["pr_number"])
                if pk not in active_prs or not r["detail"]:
                    continue
                try:
                    det = json.loads(r["detail"])
                except ValueError:
                    continue
                btxt = str((det or {}).get("body") or "") if isinstance(det, dict) else ""
                for m in commenter._FOREIGN_ACK_RE.finditer(btxt):
                    toks = acked_foreign_tokens_by_pr.setdefault(pk, set())
                    for tok in m.group(1).split(","):
                        tok = tok.strip()
                        if tok:
                            toks.add(tok)
            for r in c.execute(
                """SELECT id, card_id, repo, pr_number, head_sha, title, file, line, status,
                          blocking_level, comment_id, updated_at,
                          decision_kind, decision_evidence, decision_follow_up, decision_comment_id
                   FROM findings
                   WHERE status IN ('dismissed', 'deferred', 'resolved')
                   ORDER BY id DESC"""
            ).fetchall():
                k = (r["repo"], r["pr_number"])
                if k not in active_prs:
                    continue
                if r["status"] == "dismissed":
                    sp = dismissed_split_by_pr.setdefault(k, [0, 0, 0])
                    ev_s = (r["decision_evidence"] or "").strip()
                    if ev_s in ("operator override", approver.NON_BLOCKING_DELETE_EVIDENCE) or ev_s.startswith(("relax_request:", "self_relax:")):
                        sp[1] += 1
                    elif ev_s == approver.LOCAL_ACCEPT_EVIDENCE:
                        sp[2] += 1
                    else:
                        sp[0] += 1
                bucket = closure_history_by_pr.setdefault(k, [])
                if len(bucket) < 20:
                    bucket.append({
                        "id": int(r["id"]),
                        "card_id": int(r["card_id"]) if r["card_id"] is not None else None,
                        "head_sha": r["head_sha"] or "",
                        "title": r["title"] or "",
                        "file": r["file"] or "",
                        "line": r["line"] or "",
                        "status": r["status"] or "",
                        "blocking_level": (r["blocking_level"] if "blocking_level" in r.keys() else None) or "",
                        "comment_id": r["comment_id"],
                        "updated_at": r["updated_at"],
                        "decision_kind": r["decision_kind"] or "",
                        "decision_evidence": (r["decision_evidence"] or "")[:240],
                        "decision_follow_up": (r["decision_follow_up"] or "")[:160],
                        "decision_comment_id": r["decision_comment_id"] or "",
                    })
        for card in cards:
            meta = json.loads(card["payload"]) if card["payload"] else {}
            if isinstance(meta, str):  # tolerate legacy double-encoded payloads
                meta = json.loads(meta)
            findings = []
            f_rows = db.findings_for_card(c, card["id"])
            if not f_rows and card["kind"] == "approve":
                f_rows = _approve_card_non_blocking_findings(c, card, meta)
            pr_key0 = (card["repo"], card["pr_number"])
            if card["kind"] == "review" and newest_review_by_pr.get(pr_key0) == card["id"]:
                seen_ids = {int(f["id"]) for f in f_rows}
                extra_rows = list(db.open_foreign_blocking_findings(c, card["repo"], card["pr_number"]))
                extra_rows += list(db.pending_blocking_decision_findings(c, card["repo"], card["pr_number"]))
                # F8: 최신 doc 카드에는 보관된 이전 카드가 소유한 내 게시 열린 차단과 기존 결정 대기(비차단 포함)를 표시한다.
                if profiles.policy_from_card(card).get("profile_type") == "doc":
                    extra_rows += list(db.open_my_blocking_findings(c, card["repo"], card["pr_number"]))
                    extra_rows += list(db.pending_decision_findings(c, card["repo"], card["pr_number"]))
                f_rows = list(f_rows)
                for xr in extra_rows:
                    if int(xr["id"]) not in seen_ids:
                        seen_ids.add(int(xr["id"]))
                        f_rows.append(xr)
            try:
                disp_by_fid = relax.latest_dispositions_by_finding_ids(c, [int(f["id"]) for f in f_rows])
            except sqlite3.OperationalError:
                disp_by_fid = {}
            for f in f_rows:
                detail = json.loads(f["body"]) if f["body"] else {}
                findings.append({
                    "card_id": f["card_id"],
                    "head_sha": f["head_sha"] or "",
                    "foreign": f["comment_id"] == "exists",
                    "id": f["id"], "status": f["status"], "severity": f["severity"],
                    "confidence": f["confidence"], "file": f["file"], "line": f["line"],
                    "title": f["title"], "problem": detail.get("problem", ""),
                    "fix": detail.get("fix", ""),
                    "exit_criteria": detail.get("exit_criteria") or "",
                    "blocking_level": (f["blocking_level"] if "blocking_level" in f.keys() else None) or "",
                    "decision_kind": (f["decision_kind"] if "decision_kind" in f.keys() else None) or "",
                    "demoted_from": detail.get("demoted_from") or "",
                    "demote_category": detail.get("demote_category") or "",
                    "demote_reason": detail.get("demote_reason") or "",
                    "signal_score": detail.get("signal_score"),
                    "suppressed_reason": detail.get("suppressed_reason") or "",
                    "rejected_reason": detail.get("rejected_reason") or "",
                    "comment_id": f["comment_id"],
                    "foreign_comment_url": detail.get("foreign_comment_url") or "",
                    "foreign_reviewer": detail.get("foreign_reviewer") or "",
                    "foreign_question_comment_url": detail.get("foreign_question_comment_url") or "",
                    "foreign_question_head_sha": detail.get("foreign_question_head_sha") or "",
                    "foreign_ack_posted": bool(
                        f["comment_id"] == "exists"
                        and commenter._foreign_fp_token(f["fp"]) in acked_foreign_tokens_by_pr.get(pr_key0, set())
                    ),
                    "decision_comment_id": f["decision_comment_id"],
                    "decision_evidence": f["decision_evidence"],
                    "decision_follow_up": f["decision_follow_up"],
                    "latest_disposition": disp_by_fid.get(int(f["id"])),
                    "updated_at": f["updated_at"],
                })
            # 마지막 게시 시도가 조용히 끝났으면 그 사유를 카드가 말해야 한다 —
            # "댓글완료" 만 보이면 운영자가 DB 를 열어야 이유를 안다(실사용 지적)
            qrow = c.execute(
                "SELECT detail FROM events WHERE key=? AND type='comment_nothing_to_post' "
                "ORDER BY id DESC LIMIT 1", (card["key"],)).fetchone()
            quiet = json.loads(qrow["detail"]) if qrow and qrow["detail"] else None
            if quiet and c.execute(
                    "SELECT 1 FROM events WHERE key=? AND type IN "
                    "('comment_posted','comment_dryrun') AND id > "
                    "(SELECT MAX(id) FROM events WHERE key=? AND type='comment_nothing_to_post')"
                    " LIMIT 1", (card["key"], card["key"])).fetchone():
                quiet = None      # 그 뒤에 실제로 게시됐으면 사유를 띄우지 않는다
            ev = c.execute(
                "SELECT id, type, detail FROM events WHERE key=? AND type IN "
                "('comment_dryrun','comment_posted','comment_dryrun_published','comment_post_recovered') ORDER BY id",
                (card["key"],),
            ).fetchall()
            last_pub_id = max(
                (int(e["id"]) for e in ev if e["type"] in ("comment_posted", "comment_dryrun_published", "comment_post_recovered")),
                default=0,
            )
            comments = []
            url_idx: dict[str, int] = {}
            for e in ev:
                if e["type"] == "comment_dryrun" and last_pub_id and int(e["id"]) < last_pub_id:
                    continue
                d = json.loads(e["detail"]) if e["detail"] else {}
                item = {"type": e["type"], "body": d.get("body", ""), "url": d.get("url", "")}
                u = (item["url"] or "").strip()
                if u and u in url_idx:
                    prev = comments[url_idx[u]]
                    if item["body"] and not prev["body"]:
                        comments[url_idx[u]] = item
                    continue
                if u:
                    url_idx[u] = len(comments)
                comments.append(item)
            approve_comment = ""
            submission = None
            receipt = meta.get("review_comment_receipt") if card["kind"] == "approve" else None
            comment_done = bool(receipt and not meta.get("approved_after_comment"))
            if card["kind"] == "approve":
                if card["status"] == "approve_blocked" or (card["status"] == "done" and comment_done):
                    try:
                        submission = review_submission.preview(c, card)
                    except Exception as exc:  # noqa: BLE001 - tolerate minimal test schemas
                        LOG.warning("review_submission.preview failed (%s)", type(exc).__name__)
                        submission = None
                if card["status"] == "done":
                    aev = c.execute(
                        "SELECT detail FROM events WHERE key=? AND type IN ('approve_done','approve_dryrun') ORDER BY id DESC LIMIT 1",
                        (card["key"],),
                    ).fetchone()
                    if aev and aev["detail"]:
                        try:
                            approve_comment = (json.loads(aev["detail"]).get("body") or "").strip()
                        except ValueError:
                            approve_comment = ""
                if card["status"] == "done" and comment_done:
                    approve_comment = receipt["body"]
                if not approve_comment:
                    try:
                        approve_comment = approver.preview_approve_body(c, card)
                    except Exception:  # noqa: BLE001 - tolerate minimal test schemas
                        approve_comment = ""
            # review 전용 publish_dryrun 버튼 근거. approve·진행중·archived·silent 카드에는 절대 켜지 않는다(M4 + F1).
            card_pol = profiles.policy_from_card(card)
            has_doc_reminder_pending = (
                card["kind"] == "review"
                and card["status"] in ("commented", "lgtm", "done")
                and card_pol.get("comment_policy") != "silent"
                and card_pol.get("profile_type") == "doc"
                and commenter._valid_doc_reminder_ready(
                    c, card, meta, db.open_my_blocking_findings(c, card["repo"], card["pr_number"])
                ) is not None
            )
            has_foreign_ack_pending = (
                card["kind"] == "review"
                and card["status"] in ("commented", "lgtm", "done")
                and card_pol.get("comment_policy") != "silent"
                and commenter._valid_foreign_ack_ready(
                    c, card, meta, db.open_foreign_blocking_findings(c, card["repo"], card["pr_number"])
                ) is not None
            )
            dryrun_pending = (
                card["kind"] == "review"
                and card["status"] in ("commented", "lgtm", "done")
                and card_pol.get("comment_policy") != "silent"
                and (db.dryrun_findings_for_card(c, card["id"]) > 0 or has_doc_reminder_pending or has_foreign_ack_pending)
            )
            # M4: 승인 게이트의 근거 review 에 남은 미게시 DRYRUN 지적 수(None = 근거 미해석·미확인).
            dryrun_findings_count = None
            gate_source_id = None
            approve_blockers: list[str] = []
            if card["kind"] == "approve" and card["status"] in ("approve_blocked", "approving"):
                try:
                    dryrun_findings_count = approver.gate_dryrun_findings_count(c, card)
                    src_row = approver.gate_source_review(c, card)
                    gate_source_id = int(src_row["id"]) if src_row is not None else None
                except Exception:  # noqa: BLE001 - tolerate minimal test schemas
                    dryrun_findings_count = None
                if profiles.pipeline_of(card) == "hybrid":
                    try:
                        approve_blockers = approver.current_blockers(c, card)
                    except Exception:  # noqa: BLE001
                        approve_blockers = []
            clo = db.closure_counts(c, card["repo"], card["pr_number"])
            err = ""
            if card["status"] == "failed":
                g = c.execute(
                    "SELECT detail FROM events WHERE key=? AND type='review_gave_up'"
                    " ORDER BY id DESC LIMIT 1", (card["key"],)).fetchone()
                d = json.loads(g["detail"]) if (g and g["detail"]) else {}
                reason = d.get("error") or ""
                if not reason:  # 구버전 이벤트엔 error가 없다 — trace 마지막 줄로 대체
                    t = c.execute(
                        "SELECT detail FROM events WHERE key=? AND type='stage_error'"
                        " ORDER BY id DESC LIMIT 1", (card["key"],)).fetchone()
                    if t and t["detail"]:
                        tr = (json.loads(t["detail"]).get("trace") or "").strip()
                        # trace 마지막 줄은 예외 메시지에 섞인 stderr 꼬리라 무의미할 수 있다.
                        # 뒤에서부터 실제 예외 줄(XxxError: ...)을 먼저 찾는다.
                        lines = [x.strip() for x in tr.splitlines() if x.strip()]
                        hit = next((x for x in reversed(lines) if re.search(r"\w+Error: ", x)), "")
                        reason = (hit or (lines[-1] if lines else ""))[:300]
                err = f"[{d.get('stage', 'reviewer')}] {reason}".strip()
            elif card["status"] == "triage":
                q = c.execute(
                    "SELECT detail FROM events WHERE key=? AND type='review_quota_paused'"
                    " ORDER BY id DESC LIMIT 1", (card["key"],)).fetchone()
                if q and q["detail"]:
                    d = json.loads(q["detail"])
                    at = d.get("retry_at")
                    err = (f"⏸ {d.get('engine', '')} 토큰 소진으로 대기열 복귀"
                           + (f" · {at} 이후 재시도" if at else ""))
            if meta.get("pathway_audit_invalid") and card["status"] != "triage":
                audit = c.execute(
                    "SELECT detail FROM events WHERE key=? AND type='pathway_audit_invalid'"
                    " ORDER BY id DESC LIMIT 1", (card["key"],)).fetchone()
                detail = json.loads(audit["detail"]) if audit and audit["detail"] else {}
                err = "경로 감사 실패 · 승인 차단: " + str(detail.get("error") or "감사 결과를 확인할 수 없습니다")[:300]
            pr_st = db.get_pr_review_state(c, card["repo"], card["pr_number"]) or {}
            blockers = db.lgtm_blockers(c, card) if card["kind"] == "review" else []
            auto_preview = meta.get("auto_preview")
            if (
                card["status"] == "triage"
                and isinstance(auto_preview, dict)
                and auto_preview.get("tier")
                and pool_configured
                and gpolicy_cached is not None
            ):
                try:
                    revs = engines.auto_reviewers_for_tier(
                        c, gpolicy_cached, auto_preview["tier"], commit_state=False,
                        repo_policy=profiles.policy_from_card(card),
                    )
                    if revs:
                        s_lbl, s_mods = pr_classifier.format_reviewer_preview(revs)
                        auto_preview = {
                            **auto_preview,
                            "short_label": s_lbl,
                            "models": s_mods,
                            "slots": len(revs),
                        }
                except Exception:  # noqa: BLE001 - best-effort live preview
                    pass
            pr_key = (card["repo"], card["pr_number"])
            prior_reviews = attempt_counts.get(pr_key, 0) or legacy_review_counts.get(pr_key, 0)
            open_blocking_n = open_blocking_counts.get(pr_key, 0)
            signals = health.evaluate_card_risks(
                c, card, health_by_pr.get(pr_key),
                open_blocking={"mine": open_blocking_n, "foreign": foreign_blocking_counts.get(pr_key, 0)},
            )
            foreign_gap = health.evaluate_foreign_gap_signal(
                c, card, health_by_pr.get(pr_key),
                latest_pass_gap=latest_pass_gap_by_pr.get(pr_key),
            )
            card_progress = progress.compute_card_progress(c, card, meta, timing_stats)
            done_mode = ""
            approved_at = 0
            if card["status"] == "done":
                ev_type, ev_ts = done_event_by_key.get(card["key"], ("", 0.0))
                if comment_done:
                    done_mode = "comment_only"
                elif ev_type == "lgtm_own_pr":
                    done_mode = "own_pr"
                elif ev_type == "approve_dryrun":
                    done_mode = "dryrun"
                elif ev_type == "approve_skipped_policy":
                    done_mode = "policy_skip"
                else:
                    done_mode = "approved"
                approved_at = 0 if comment_done else int(ev_ts or card["updated_at"] or 0)
            h_row_cur = health_by_pr.get(pr_key)
            h_meta_cur = (
                health._object(h_row_cur["metrics_json"])
                if (h_row_cur is not None and h_row_cur["head_sha"] == card["head_sha"])
                else {}
            )
            merge_status = meta.get("merge_status") if isinstance(meta.get("merge_status"), dict) else None
            if isinstance(h_meta_cur.get("live_merge_status"), dict):
                merge_status = h_meta_cur["live_merge_status"]
            pr_activity = meta.get("pr_activity") if isinstance(meta.get("pr_activity"), dict) else None
            if isinstance(h_meta_cur.get("live_pr_activity"), dict):
                pr_activity = h_meta_cur["live_pr_activity"]
            triage_hold = health.evaluate_triage_hold(
                merge_status, pr_activity,
                stale_days=stale_pr_days, dormant_days=dormant_pr_days,
            )
            ap_tier = (auto_preview.get("tier") if isinstance(auto_preview, dict) else "") or ""
            ap_risks = (auto_preview.get("risk_signals") if isinstance(auto_preview, dict) else None)
            rp_type = (meta.get("review_policy") or {}).get("profile_type") if isinstance(meta.get("review_policy"), dict) else ""
            insights = pr_classifier.extract_pr_insights(
                title=meta.get("title") or "",
                head_ref=meta.get("head_ref") or "",
                pr_number=card["pr_number"],
                tier=meta.get("hybrid_tier") or ap_tier,
                profile_type=rp_type or "",
                partial_review=bool(meta.get("partial_review")),
                sync_human_check=bool(meta.get("sync_human_check")),
                risk_signals=ap_risks,
            )
            pipeline = profiles.pipeline_of(card)
            out.append({
                "pathway_audit_invalid": bool(meta.get("pathway_audit_invalid")),
                "progress": card_progress,
                "pipeline": pipeline,
                "hybrid_tier": meta.get("hybrid_tier") or "",
                "hybrid_tier_reason": meta.get("hybrid_tier_reason") or (auto_preview.get("tier_reason") if isinstance(auto_preview, dict) else "") or "",
                "auto_preview": auto_preview,
                "insights": insights,
                "health_risks": signals["risks"],
                "health_metrics": signals["metrics"],
                "foreign_gap": foreign_gap,
                "gap_lens": (
                    meta.get("gap_lens")
                    if (meta.get("source") == "gap-lens-rereview" and isinstance(meta.get("gap_lens"), dict))
                    else None
                ),
                "gap_lens_resolution": (
                    meta.get("gap_lens_resolution")
                    if isinstance(meta.get("gap_lens_resolution"), dict)
                    else None
                ),
                "latest_diagnostic": latest_diagnostics.get(pr_key),
                "relax": relax_by_pr.get(pr_key),
                "prior_reviews": int(prior_reviews),
                "open_blocking": int(open_blocking_n),
                "foreign_blocking": int(foreign_blocking_counts.get(pr_key, 0)),
                "pending_blocking": int(pending_blocking_counts.get(pr_key, 0)),
                "lgtm_blockers": blockers,
                "approve_blockers": approve_blockers,
                "dryrun_findings_count": dryrun_findings_count,
                "gate_source_review_id": gate_source_id,
                "dry_run_approve": bool(CFG.get("dry_run_approve")) or settings.is_post_paused(c),
                "head_sha": card["head_sha"] or "",
                "partial_review": bool(meta.get("partial_review")),
                "sync_human_check": bool(meta.get("sync_human_check")),
                "omitted_code_files": list(meta.get("omitted_code_files") or []),
                "oversize_files": list(meta.get("oversize_files") or []),
                "circuit_breaker_files": list(meta.get("circuit_breaker_files") or []),
                "roundtrip_count": int(pr_st.get("roundtrip_count") or 0),
                "coverage": (_coverage_summary(c, card, meta, pr_st)
                             if pipeline == "hybrid" else None),
                "reviewed_files_count": len(pr_st.get("reviewed_file_hashes") or {}),
                "waived_files_count": len(pr_st.get("waived_file_hashes") or {}),
                "id": card["id"], "kind": card["kind"], "status": card["status"],
                "engine": card["engine"] or "claude",
                "model": card["model"] or "", "effort": card["effort"] or "",
                "repo": card["repo"], "pr": card["pr_number"],
                "head": (card["head_sha"] or "")[:10], "blocked": card["blocked"],
                "title": meta.get("title", ""), "url": meta.get("url", ""),
                "author": meta.get("author", ""),
                "findings": findings, "comments": comments,
                "approve_comment": approve_comment,
                "review_submission": submission,
                "review_receipt": receipt,
                "review_head": card["head_sha"] if card["kind"] == "approve" else None,
                "done_mode": done_mode,
                "approved_at": approved_at,
                "merge_status": merge_status,
                "triage_hold": triage_hold,
                "dryrun_pending": dryrun_pending,
                "feedback": feedback.latest_for_card(c, card["id"]),
                "quiet": quiet,
                "closure": {"resolved": clo.get("resolved", 0),
                            "dismissed": clo.get("dismissed", 0),
                            "accepted": dismissed_split_by_pr.get(pr_key, [0, 0, 0])[0],
                            "withdrawn": dismissed_split_by_pr.get(pr_key, [0, 0, 0])[1],
                            "local_accepted": dismissed_split_by_pr.get(pr_key, [0, 0, 0])[2],
                            "deferred": clo.get("deferred", 0),
                            "unresolved": clo.get("unresolved", 0),
                            "pending": clo.get("dismiss_pending", 0) + clo.get("defer_pending", 0)},
                "closure_history": closure_history_by_pr.get(pr_key, []),
                "error": err,
            })
        return out


ACTIVE_REVIEW = ("intake", "reviewing", "verifying", "commenting")


def kick_approve_async(card_id: int):
    """Run approver.process_gate in a background daemon thread immediately on unblock,
    independent of tick.lock so approvals finish in ~1-2s even during long review waves."""
    def _run():
        try:
            with db.connect() as c:
                card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                if card and card["kind"] == "approve" and card["status"] == "approving":
                    approver.process_gate(c, card)
        except Exception as exc:  # noqa: BLE001
            try:
                with db.connect() as c:
                    card = c.execute("SELECT key FROM cards WHERE id=?", (card_id,)).fetchone()
                    if card:
                        db.log_event(c, "approve_async_error", card["key"], {"error": str(exc)[:300]})
                        db.log_event(c, "stage_error", card["key"],
                                     {"stage": "approver", "async": True, "trace": str(exc)[:500]})
            except Exception:
                pass
    threading.Thread(target=_run, name=f"approve-{card_id}", daemon=True).start()


# 마지막 거부 사유(unblock 즉시 피드백용, N2). 대시보드 프로세스 메모리에만 둔다.
_LAST_ACTION_REASON: dict[int, tuple[str, bool]] = {}


def submit_review(data):
    """Comment requests can never fall through to the legacy unblock action."""
    try:
        card_id = int(data.get("card_id") or 0)
        with db.connect() as c:
            result = review_submission.submit(c, card_id, data)
        if result.get("ok") and result.get("mode") == "approve":
            kick_approve_async(card_id)
        return result
    except Exception as exc:
        LOG.warning("review submission failed (%s)", type(exc).__name__)
        return {"ok": False, "reason": "처리 결과를 확인할 수 없습니다. 보드를 새로고침하고 게시 기록을 확인하세요."}


def do_action_detail(action, card_id, engine=None, model_tier=None, *, digest_id=None, approve_note=None) -> dict:
    _LAST_ACTION_REASON.pop(card_id, None)
    ok = do_action(action, card_id, engine, model_tier=model_tier, digest_id=digest_id, approve_note=approve_note)
    out = {"ok": bool(ok)}
    held = _LAST_ACTION_REASON.pop(card_id, None)
    if held:
        out["reason"], out["review_restored"] = held
    return out


def _card_model_tier(c, card) -> str | None:
    """이 카드(또는 approve 카드의 같은 head 리뷰 카드)가 쓴 단일 모델 등급. 없으면 None."""
    rows = [card]
    if card["kind"] != "review":
        prior = c.execute(
            """SELECT * FROM cards WHERE repo=? AND pr_number=? AND head_sha=? AND kind='review'
               ORDER BY id DESC LIMIT 1""",
            (card["repo"], card["pr_number"], card["head_sha"]),
        ).fetchone()
        rows = [prior] if prior else []
    for r in rows:
        meta = engines._card_meta(r)
        if meta.get("review_mode") == "single" and meta.get("single_model_tier") in engines.SINGLE_MODEL_TIERS:
            return engines.single_model_tier(meta)
    return None


def _resolve_model_tier(c, card, chosen_engine, model_tier) -> str | None:
    """단일 엔진이면 'base'/'deep'/'advanced', Auto 면 None. 꺼진 축을 고르면 False."""
    if chosen_engine not in engines.ENGINES:
        return None
    tier = model_tier if model_tier in engines.SINGLE_MODEL_TIERS else None
    if tier is None:
        inherited = _card_model_tier(c, card)
        tier = inherited if (inherited and (card["engine"] or "") == chosen_engine) else "base"
    if tier == "advanced" and not (engines.advanced_models(c).get(chosen_engine) or {}).get("enabled"):
        return False
    if tier == "deep" and not (engines.deep_models(c).get(chosen_engine) or {}).get("enabled"):
        return False
    return tier


def do_action(action, card_id, engine=None, model_tier=None, *, digest_id=None, approve_note=None):
    if engine not in engines.REVIEW_MODES:
        engine = None
    if model_tier not in engines.SINGLE_MODEL_TIERS:
        model_tier = None
    kick = False
    kick_mode = ""
    approve_card_id = None
    stop_target = None
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        if not card:
            return False
        if action == "start" and card["kind"] == "review" and card["status"] == "triage":
            chosen_engine = engine if engine in engines.REVIEW_MODES else "claude"
            if not engines.is_review_mode_ready(chosen_engine, c=c):  # 미등록/미로그인 엔진 차단 (C1 + H3)
                db.log_event(c, "operator_start_blocked", card["key"], {"engine": chosen_engine})
                return False
            tier = _resolve_model_tier(c, card, chosen_engine, model_tier or "base")
            if tier is False:
                db.log_event(c, "operator_start_blocked", card["key"],
                             {"engine": chosen_engine, "reason": "advanced_model_disabled"})
                return False
            review_mode = "auto" if chosen_engine == engines.AUTO_ENGINE else "single"
            meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
            meta["review_mode"] = review_mode
            if tier:
                meta["single_model_tier"] = tier
            else:
                meta.pop("single_model_tier", None)
            meta.pop("pinned_auto_slots", None)  # N4: fresh manual start re-picks via SWRR
            c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                      (json.dumps(meta, ensure_ascii=False), db.now(), card["id"]))
            db.set_engine(c, card["id"], chosen_engine)
            db.set_status(c, card["id"], "intake")
            db.log_event(c, "operator_start", card["key"],
                         {"engine": chosen_engine, "review_mode": review_mode,
                          **({"model_tier": tier} if tier else {})})
            kick = True
        elif action == "ignore":
            db.set_status(c, card["id"], "archived")
            db.log_event(c, "operator_ignore", card["key"])
        elif action == "retry" and card["status"] == "failed":
            # L8: failed approve cards return to approve_blocked (intake is not processed for kind='approve')
            if card["kind"] == "approve":
                db.set_status(c, card["id"], "approve_blocked", blocked=1)
                db.log_event(c, "operator_retry", card["key"], {"to": "approve_blocked"})
            else:
                db.set_status(c, card["id"], "intake")
                db.log_event(c, "operator_retry", card["key"],
                             {"engine": card["engine"], "to": "intake"})
                kick = True
        elif action == "unblock" and card["kind"] == "approve" and card["status"] == "approve_blocked":
            # N2: known blocker 면 CLI 와 같은 hold(게이트 archive + review 복귀)를 즉시 수행하고 거부한다.
            held = approver.hold_unblock_if_blocked(c, card)
            if held["blockers"]:
                _LAST_ACTION_REASON[card_id] = (approver.blocker_labels(
                    held["blockers"], db.open_foreign_blocking_findings_count(c, card["repo"], card["pr_number"])),
                    bool(held["review_restored"]))
                return False
            clean_note = approver.sanitize_approve_note(approve_note) if approve_note is not None else ""
            if clean_note:
                db.merge_payload(c, card["id"], {"operator_approve_note": clean_note})
            elif approve_note is not None:
                db.merge_payload(c, card["id"], {"operator_approve_note": ""})
            if not db.gate(c, card, "approving", blocked=0, event="operator_unblock"):
                return False
            approve_card_id = card["id"]
        elif action == "publish_dryrun" and card["kind"] == "review":
            if not commenter.publish_dryrun(c, card):
                return False
        elif action == "rereview":
            # H2: default to card's own engine (or prior review card's engine); only override when explicitly passed
            chosen_engine = (engine if engine in engines.REVIEW_MODES
                             else (card["engine"] if card["kind"] == "review" else None))
            if not chosen_engine:
                prior = c.execute(
                    """SELECT engine FROM cards
                       WHERE repo=? AND pr_number=? AND head_sha=? AND kind='review'
                       ORDER BY id DESC LIMIT 1""",
                    (card["repo"], card["pr_number"], card["head_sha"]),
                ).fetchone()
                chosen_engine = prior["engine"] if prior and prior["engine"] else engines.default_engine(c)
            if not engines.is_review_mode_ready(chosen_engine, c=c):
                db.log_event(c, "operator_rereview_blocked", card["key"],
                             {"engine": chosen_engine})
                return False
            tier = _resolve_model_tier(c, card, chosen_engine, model_tier)
            if tier is False:
                db.log_event(c, "operator_rereview_blocked", card["key"],
                             {"engine": chosen_engine, "reason": "advanced_model_disabled"})
                return False
            if not router.create_rereview(c, card["id"], chosen_engine, model_tier=tier):
                return False
            kick = True
        elif action == "gap_lens_rereview":
            chosen_engine = (
                engine if engine in engines.REVIEW_MODES
                else (engines.AUTO_ENGINE if engines.is_auto_pool_configured(c) else None)
            )
            if not chosen_engine:
                prior = c.execute(
                    """SELECT engine FROM cards
                       WHERE repo=? AND pr_number=? AND head_sha=? AND kind='review'
                       ORDER BY id DESC LIMIT 1""",
                    (card["repo"], card["pr_number"], card["head_sha"]),
                ).fetchone()
                chosen_engine = prior["engine"] if prior and prior["engine"] else engines.default_engine(c)
            if not engines.is_review_mode_ready(chosen_engine, c=c):
                db.log_event(c, "operator_rereview_blocked", card["key"],
                             {"engine": chosen_engine, "mode": "gap_lens"})
                return False
            req_tier = model_tier
            if chosen_engine in engines.ENGINES and req_tier is None:
                if (engines.deep_models(c).get(chosen_engine) or {}).get("enabled"):
                    req_tier = "deep"
            tier = _resolve_model_tier(c, card, chosen_engine, req_tier)
            if tier is False:
                db.log_event(c, "operator_rereview_blocked", card["key"],
                             {"engine": chosen_engine, "reason": "advanced_model_disabled", "mode": "gap_lens"})
                return False
            try:
                did = int(digest_id) if digest_id not in (None, "") else 0
            except (TypeError, ValueError):
                did = 0
            if not router.create_rereview(c, card["id"], chosen_engine, model_tier=tier, gap_lens_digest_id=did):
                return False
            kick = True
        elif action == "stop" and card["status"] in ACTIVE_REVIEW:
            prev_status = card["status"]
            try:
                p_obj = json.loads(card["payload"] or "{}") if card["payload"] else {}
                if not isinstance(p_obj, dict):
                    p_obj = {}
            except ValueError:
                p_obj = {}
            src_id = p_obj.get("rereview_source_card_id")
            if src_id is None and p_obj.get("source") in ("manual-rereview", "coverage-drain", "gap-lens-rereview"):
                m_src = re.search(r":rereview:(\d+)(?:$|:)", card["key"] or "")
                if m_src:
                    src_id = int(m_src.group(1))
            src_card = None
            if src_id is not None:
                try:
                    src_id_int = int(src_id)
                except (TypeError, ValueError):
                    src_id_int = 0
                if src_id_int > 0 and src_id_int != int(card["id"]):
                    cand = c.execute(
                        """SELECT * FROM cards
                           WHERE id=? AND repo=? AND pr_number=? AND head_sha=? AND status='archived'""",
                        (src_id_int, card["repo"], int(card["pr_number"]), card["head_sha"]),
                    ).fetchone()
                    other_active = c.execute(
                        """SELECT 1 FROM cards
                           WHERE repo=? AND pr_number=? AND kind IN ('review','approve')
                             AND status!='archived' AND id!=? LIMIT 1""",
                        (card["repo"], int(card["pr_number"]), int(card["id"])),
                    ).fetchone()
                    if cand is not None and other_active is None:
                        src_card = cand
            if src_card is not None:
                db.set_status(c, card["id"], "archived")
                c.execute(
                    "UPDATE findings SET status='superseded', updated_at=? WHERE card_id=? AND status='pending_verify'",
                    (db.now(), card["id"]),
                )
                orig_st = p_obj.get("rereview_source_status") or ""
                if src_card["kind"] == "approve":
                    restore_status = orig_st if orig_st in ("approve_blocked", "done") else "approve_blocked"
                    db.set_status(
                        c, src_card["id"], restore_status,
                        blocked=(1 if restore_status == "approve_blocked" else 0),
                    )
                else:
                    restore_status = orig_st if orig_st in ("commented", "lgtm", "done") else "commented"
                    db.set_status(c, src_card["id"], restore_status)
                db.log_event(c, "review_stopped", card["key"], {
                    "from": prev_status,
                    "restored_card_id": int(src_card["id"]),
                    "restored_status": restore_status,
                })
                if prev_status != "intake":
                    stop_target = (card["repo"], card["pr_number"])
            elif prev_status == "intake":
                db.set_status(c, card["id"], "triage")
                db.log_event(c, "review_stopped", card["key"], {
                    "from": prev_status, "triage_card_id": int(card["id"]),
                })
            else:
                db.set_status(c, card["id"], "archived")  # terminal → 워커가 되살리지 않음
                c.execute(
                    "UPDATE findings SET status='superseded', updated_at=? WHERE card_id=? AND status='pending_verify'",
                    (db.now(), card["id"]),
                )
                p_obj["source"] = "review-stopped"
                new_key = keys.rereview_key(
                    card["repo"], int(card["pr_number"]), card["head_sha"] or "", int(card["id"])
                )
                triage_id = db.upsert_card(
                    c, new_key, "review", card["repo"], int(card["pr_number"]), status="triage",
                    head_sha=card["head_sha"], base_sha=card["base_sha"], payload=p_obj,
                )
                if card["engine"]:
                    db.set_engine(c, triage_id, card["engine"])
                db.log_event(c, "review_stopped", card["key"], {
                    "from": prev_status, "triage_card_id": int(triage_id),
                })
                stop_target = (card["repo"], card["pr_number"])
        elif action == "override_partial_review" and card["kind"] == "review" and card["status"] == "commented":
            # M-1 + m5: verify status inside BEGIN IMMEDIATE so concurrent drain cannot race with override
            try:
                c.execute("BEGIN IMMEDIATE")
                fresh = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if not fresh or fresh["kind"] != "review" or fresh["status"] != "commented":
                    c.execute("ROLLBACK")
                    return False
                waived_hashes: dict[str, str] = {}
                try:
                    cmeta = json.loads(fresh["payload"] or "{}") if fresh["payload"] else {}
                except ValueError:
                    cmeta = {}
                omitted = list(cmeta.get("omitted_code_files") or [])
                if omitted:
                    att_row = c.execute(
                        "SELECT file_diff_hashes FROM review_attempts WHERE attempt_id=?",
                        (fresh["key"],),
                    ).fetchone()
                    if att_row and att_row["file_diff_hashes"]:
                        try:
                            fh = json.loads(att_row["file_diff_hashes"])
                            waived_hashes = {p: fh[p] for p in omitted if p in fh}
                        except ValueError:
                            waived_hashes = {}
                db.set_partial_review_override(
                    c, fresh["repo"], fresh["pr_number"], True,
                    head_sha=fresh["head_sha"], waived_hashes=waived_hashes or None,
                )
                db.log_event(c, "operator_override_partial_review", fresh["key"],
                             {"head": fresh["head_sha"], "waived_count": len(waived_hashes)})
                c.execute("COMMIT")
            except Exception:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            if not db.lgtm_blockers(c, fresh):
                info = ghclient.pr_view(fresh["repo"], fresh["pr_number"])
                if (info.get("state") == "OPEN" and not info.get("isDraft")
                        and info.get("headRefOid") == fresh["head_sha"]):
                    if db.gate(c, fresh, profiles.policy_from_card(fresh)["no_finding_terminal"]):
                        kick = True
                        kick_mode = "fast-stages"
            if profiles.pipeline_of(fresh) == "hybrid":
                review_store.project_state_md(c, fresh["repo"], fresh["pr_number"])
        elif action == "drain_coverage" and card["kind"] == "review" and card["status"] == "commented":
            chosen_engine = (card["engine"] if card["engine"] in engines.REVIEW_MODES
                             else (engine if engine in engines.REVIEW_MODES else engines.default_engine(c)))
            if not engines.is_review_mode_ready(chosen_engine, c=c):
                db.log_event(c, "operator_drain_blocked", card["key"], {"engine": chosen_engine})
                return False
            tier = _resolve_model_tier(c, card, chosen_engine, model_tier)
            if tier is False:
                db.log_event(c, "operator_drain_blocked", card["key"],
                             {"engine": chosen_engine, "reason": "advanced_model_disabled"})
                return False
            if not router.create_coverage_drain(c, card["id"], chosen_engine, model_tier=tier):
                return False
            kick = True
        elif action == "override_sync_human_check" and card["kind"] == "review" and card["status"] == "commented":
            try:
                c.execute("BEGIN IMMEDIATE")
                fresh = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if not fresh or fresh["kind"] != "review" or fresh["status"] != "commented":
                    c.execute("ROLLBACK")
                    return False
                db.set_sync_human_check_override(
                    c, fresh["repo"], fresh["pr_number"], True, head_sha=fresh["head_sha"]
                )
                db.log_event(c, "operator_override_sync_human_check", fresh["key"], {"head": fresh["head_sha"]})
                c.execute("COMMIT")
            except Exception:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            if not db.lgtm_blockers(c, fresh):
                info = ghclient.pr_view(fresh["repo"], fresh["pr_number"])
                if (info.get("state") == "OPEN" and not info.get("isDraft")
                        and info.get("headRefOid") == fresh["head_sha"]):
                    if db.gate(c, fresh, profiles.policy_from_card(fresh)["no_finding_terminal"]):
                        kick = True
                        kick_mode = "fast-stages"
            if profiles.pipeline_of(fresh) == "hybrid":
                review_store.project_state_md(c, fresh["repo"], fresh["pr_number"])
        else:
            return False
    if stop_target:
        worktree.kill_review_process(*stop_target)  # 진행 중 LLM 프로세스 강제 종료
    if approve_card_id is not None:
        kick_approve_async(approve_card_id)
    if kick:
        if kick_mode == "fast-stages":
            _kick_fast_stages()
        elif kick_mode:
            kick_tick(kick_mode)
        else:
            kick_tick()
    return True


_ACTIVE_OR_NEWER_REVIEW = ("intake", "triage", "reviewing", "verifying", "commenting", "commented", "lgtm")


def _approve_card_non_blocking_findings(c, card, meta: dict | None = None) -> list:
    """approve 카드에 표시되는 비차단·참고(non_blocking/nit) 지적 집합(deferred + same-head confirmed/posted)."""
    rows: list = []
    seen: set[int] = set()
    if isinstance(meta, dict) and "deferred_finding_ids" in meta:
        ids = [int(x) for x in (meta.get("deferred_finding_ids") or []) if str(x).isdigit()]
        if ids:
            ph = ",".join("?" for _ in ids)
            for r in c.execute(
                f"""SELECT * FROM findings
                    WHERE id IN ({ph}) AND repo=? AND pr_number=?
                      AND status IN ('confirmed', 'posted')
                      AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
                    ORDER BY id""",
                (*ids, card["repo"], card["pr_number"]),
            ).fetchall():
                seen.add(int(r["id"]))
                rows.append(r)
    if card["head_sha"]:
        for r in c.execute(
            """SELECT * FROM findings
               WHERE repo=? AND pr_number=? AND head_sha=?
                 AND status IN ('confirmed', 'posted')
                 AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')
               ORDER BY id""",
            (card["repo"], card["pr_number"], card["head_sha"]),
        ).fetchall():
            if int(r["id"]) not in seen:
                seen.add(int(r["id"]))
                rows.append(r)
    rows.sort(key=lambda r: int(r["id"]))
    return rows


def _dismiss_non_blocking_finding(
    finding_id,
    card_id=None,
    head_sha=None,
    expected_status=None,
    expected_comment_id=None,
    expected_updated_at=None,
) -> dict:
    """운영자가 비차단·참고(non_blocking/nit) 지적을 대시보드에서 삭제(제외)한다.

    - blocking / NULL(레거시 blocking) 지적은 거부한다(`not_non_blocking`).
    - approve(approve_blocked) · review(commented/lgtm/done) 카드에 실제 표시 중인 열린 비차단
      지적(`confirmed`/`posted`/`unresolved`)만 처리하며, GitHub 네트워크 호출·LGTM 전이를 일으키지 않는다.
    - status='dismissed' + NON_BLOCKING_DELETE_EVIDENCE 로 기록하고, approve 카드의 deferred_finding_ids
      에서 해당 id 를 제거해 승인 예정 댓글·DRYRUN 게시·목록에서 즉시 제외한다.
    """
    allowed_statuses = {"confirmed", "posted", "unresolved"}
    with db.connect() as c:
        finding = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        if not finding:
            return {"ok": False, "reason": "finding_state"}
        bl = (finding["blocking_level"] if "blocking_level" in finding.keys() else None) or ""
        if bl.strip().lower() not in {"non_blocking", "nit"}:
            return {"ok": False, "reason": "not_non_blocking"}
        if finding["status"] not in allowed_statuses:
            return {"ok": False, "reason": "finding_state"}
        if expected_status and finding["status"] != expected_status:
            return {"ok": False, "reason": "finding_changed"}
        if expected_comment_id is not None and (finding["comment_id"] or "") != expected_comment_id:
            return {"ok": False, "reason": "finding_changed"}
        if expected_updated_at is not None:
            try:
                if float(finding["updated_at"]) != float(expected_updated_at):
                    return {"ok": False, "reason": "finding_changed"}
            except (TypeError, ValueError):
                return {"ok": False, "reason": "finding_changed"}

        repo, pr = finding["repo"], int(finding["pr_number"])
        if card_id:
            card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
            if not card or card["repo"] != repo or int(card["pr_number"]) != pr:
                return {"ok": False, "reason": "card_mismatch"}
        else:
            card = c.execute("SELECT * FROM cards WHERE id=?", (finding["card_id"],)).fetchone()
            if not card:
                return {"ok": False, "reason": "card_required"}
        if card["kind"] == "approve":
            if card["status"] != "approve_blocked":
                return {"ok": False, "reason": "card_not_editable"}
        elif card["kind"] == "review":
            if card["status"] not in ("commented", "lgtm", "done"):
                return {"ok": False, "reason": "card_not_editable"}
        else:
            return {"ok": False, "reason": "card_mismatch"}
        if head_sha is not None and (card["head_sha"] or "") != str(head_sha):
            return {"ok": False, "reason": "head_mismatch"}

        was_posted = db.is_my_post(finding["comment_id"])
        foreign = (finding["comment_id"] or "") == "exists"
        try:
            with db.immediate_tx(c):
                cur_card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if (
                    not cur_card
                    or cur_card["status"] != card["status"]
                    or (cur_card["head_sha"] or "") != (card["head_sha"] or "")
                ):
                    return {"ok": False, "reason": "card_changed"}
                cur_f = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
                if not cur_f or cur_f["status"] not in allowed_statuses:
                    return {"ok": False, "reason": "finding_changed"}
                cur_bl = (cur_f["blocking_level"] if "blocking_level" in cur_f.keys() else None) or ""
                if cur_bl.strip().lower() not in {"non_blocking", "nit"}:
                    return {"ok": False, "reason": "not_non_blocking"}
                if int(finding_id) in db.in_flight_pending_finding_ids(c, repo, pr):
                    return {"ok": False, "reason": "finding_in_flight"}
                try:
                    cur_meta = json.loads(cur_card["payload"]) if cur_card["payload"] else {}
                    if not isinstance(cur_meta, dict):
                        cur_meta = {}
                except ValueError:
                    cur_meta = {}
                if cur_card["kind"] == "approve":
                    shown_ids = {int(r["id"]) for r in _approve_card_non_blocking_findings(c, cur_card, cur_meta)}
                    if int(finding_id) not in shown_ids:
                        return {"ok": False, "reason": "not_on_board"}
                else:
                    if int(cur_f["card_id"]) != int(cur_card["id"]):
                        return {"ok": False, "reason": "not_on_board"}

                dec_file_hash = None
                att_row = c.execute(
                    """SELECT file_diff_hashes FROM review_attempts
                       WHERE repo=? AND pr_number=? AND head_sha=? AND status='completed'
                       ORDER BY seq DESC LIMIT 1""",
                    (repo, pr, cur_card["head_sha"] or ""),
                ).fetchone()
                if att_row and att_row["file_diff_hashes"]:
                    try:
                        dec_file_hash = json.loads(att_row["file_diff_hashes"]).get(cur_f["file"])
                    except ValueError:
                        dec_file_hash = None
                if not dec_file_hash:
                    pr_st = db.get_pr_review_state(c, repo, pr) or {}
                    dec_file_hash = (pr_st.get("last_file_diff_hashes") or {}).get(cur_f["file"])

                ts = db.now()
                upd = c.execute(
                    """UPDATE findings SET status='dismissed', decision_head=?, decision_comment_id='',
                         decision_evidence=?, decision_follow_up=NULL,
                         decision_file_hash=COALESCE(?, decision_file_hash),
                         decision_kind='dismissed', updated_at=?
                       WHERE id=? AND status=? AND COALESCE(comment_id,'')=? AND updated_at=?""",
                    (
                        cur_card["head_sha"] or "",
                        approver.NON_BLOCKING_DELETE_EVIDENCE,
                        dec_file_hash,
                        ts,
                        int(finding_id),
                        finding["status"],
                        finding["comment_id"] or "",
                        finding["updated_at"],
                    ),
                )
                if upd.rowcount != 1:
                    return {"ok": False, "reason": "finding_changed"}

                if cur_card["kind"] == "approve" and "deferred_finding_ids" in cur_meta:
                    raw_ids = cur_meta.get("deferred_finding_ids")
                    if isinstance(raw_ids, list):
                        new_ids = [x for x in raw_ids if not (str(x).isdigit() and int(x) == int(finding_id))]
                        if len(new_ids) != len(raw_ids):
                            cur_meta = {**cur_meta, "deferred_finding_ids": new_ids}
                            c.execute(
                                "UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                                (json.dumps(cur_meta, ensure_ascii=False), ts, cur_card["id"]),
                            )

                db.log_event(c, "operator_non_blocking_deleted", cur_card["key"], {
                    "finding_id": int(finding_id),
                    "source_card_id": int(cur_f["card_id"]),
                    "blocking_level": cur_bl.strip().lower(),
                    "was_posted": was_posted,
                    "foreign": foreign,
                })
                if cur_card["kind"] == "approve":
                    remaining_nb = len(_approve_card_non_blocking_findings(c, cur_card, cur_meta))
                else:
                    remaining_nb = int(c.execute(
                        """SELECT COUNT(*) n FROM findings
                           WHERE card_id=? AND status IN ('confirmed','posted','unresolved')
                             AND COALESCE(blocking_level, '') IN ('non_blocking', 'nit')""",
                        (cur_card["id"],),
                    ).fetchone()["n"])
        except sqlite3.OperationalError:
            return {"ok": False, "reason": "database_locked"}

        if profiles.pipeline_of(cur_card) == "hybrid":
            try:
                review_store.project_state_md(c, repo, pr)
            except Exception:  # noqa: BLE001 - best-effort projection
                pass

    return {
        "ok": True,
        "transitioned": False,
        "card_id": int(card["id"]),
        "remaining_blockers": [],
        "remaining_open_blocking": 0,
        "remaining_foreign_blocking": 0,
        "remaining_pending_blocking": 0,
        "remaining_non_blocking": remaining_nb,
        "was_posted": was_posted,
        "stale_head": False,
    }


def _restore_finding(
    finding_id,
    card_id=None,
    head_sha=None,
    expected_status=None,
    expected_comment_id=None,
    expected_updated_at=None,
) -> dict:
    """철회·삭제된(`status='dismissed'`) 지적을 다시 활성 상태(`confirmed`/`posted`)로 되돌린다.

    - 비차단(`non_blocking`/`nit`): `approve_blocked` 카드의 `deferred_finding_ids`에 다시 추가해
      승인 예정 댓글·목록에 복원한다(GitHub 호출 없음).
    - 차단(`blocking`/NULL): 복원 후 대상이 `approve_blocked` 게이트이면 `approver._hold_for_blockers`로
      게이트를 닫고 근거 리뷰 카드를 `commented`로 되살린다. `review`/`lgtm`이면 `commented`로 되돌린다.
    """
    with db.connect() as c:
        finding = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        if not finding or finding["status"] != "dismissed":
            return {"ok": False, "reason": "finding_state"}
        if expected_status and finding["status"] != expected_status:
            return {"ok": False, "reason": "finding_changed"}
        if expected_comment_id is not None and (finding["comment_id"] or "") != expected_comment_id:
            return {"ok": False, "reason": "finding_changed"}
        if expected_updated_at is not None:
            try:
                if float(finding["updated_at"]) != float(expected_updated_at):
                    return {"ok": False, "reason": "finding_changed"}
            except (TypeError, ValueError):
                return {"ok": False, "reason": "finding_changed"}

        repo, pr = finding["repo"], int(finding["pr_number"])
        if card_id:
            card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
            if not card or card["repo"] != repo or int(card["pr_number"]) != pr:
                return {"ok": False, "reason": "card_mismatch"}
        else:
            card = c.execute("SELECT * FROM cards WHERE id=?", (finding["card_id"],)).fetchone()
            if not card:
                return {"ok": False, "reason": "card_required"}
        if card["kind"] == "approve":
            if card["status"] != "approve_blocked":
                return {"ok": False, "reason": "card_not_editable"}
        elif card["kind"] == "review":
            if card["status"] not in ("commented", "lgtm", "done"):
                return {"ok": False, "reason": "card_not_editable"}
        else:
            return {"ok": False, "reason": "card_mismatch"}
        if head_sha is not None and (card["head_sha"] or "") != str(head_sha):
            return {"ok": False, "reason": "head_mismatch"}

        bl0 = (finding["blocking_level"] if "blocking_level" in finding.keys() else None) or ""
        is_nb0 = bl0.strip().lower() in {"non_blocking", "nit"}
        if card["kind"] == "review" and card["status"] == "done" and not is_nb0:
            return {"ok": False, "reason": "card_not_editable"}

        card_reopened = False
        revived_card_id = None
        gate_closed = False
        src_review_id = None
        try:
            with db.immediate_tx(c):
                cur_card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if (
                    not cur_card
                    or cur_card["status"] != card["status"]
                    or (cur_card["head_sha"] or "") != (card["head_sha"] or "")
                ):
                    return {"ok": False, "reason": "card_changed"}
                cur_f = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
                if not cur_f or cur_f["status"] != "dismissed":
                    return {"ok": False, "reason": "finding_changed"}
                if int(finding_id) in db.in_flight_pending_finding_ids(c, repo, pr):
                    return {"ok": False, "reason": "finding_in_flight"}

                cur_bl = (cur_f["blocking_level"] if "blocking_level" in cur_f.keys() else None) or ""
                is_nb = cur_bl.strip().lower() in {"non_blocking", "nit"}
                if cur_card["kind"] == "review" and cur_card["status"] == "done" and not is_nb:
                    return {"ok": False, "reason": "card_not_editable"}

                src_review = approver.gate_source_review(c, cur_card) if cur_card["kind"] == "approve" else None
                src_review_id = int(src_review["id"]) if src_review is not None else None
                same_head = bool(cur_card["head_sha"]) and (cur_f["head_sha"] or "") == (cur_card["head_sha"] or "")
                same_card = int(cur_f["card_id"]) == int(cur_card["id"])
                same_src = src_review_id is not None and int(cur_f["card_id"]) == src_review_id
                cid_val = (cur_f["comment_id"] or "").strip()
                if is_nb:
                    allowed_scope = (same_head or same_src) if cur_card["kind"] == "approve" else same_card
                else:
                    allowed_scope = (
                        same_head or same_card or same_src
                        or cid_val == "exists" or db.is_my_post(cid_val)
                    )
                if not allowed_scope:
                    return {"ok": False, "reason": "not_on_board"}

                restored_status = "posted" if cid_val else "confirmed"
                prev_ev = (cur_f["decision_evidence"] or "").strip()
                ts = db.now()
                upd = c.execute(
                    """UPDATE findings SET status=?, decision_head=NULL, decision_comment_id=NULL,
                         decision_evidence=NULL, decision_follow_up=NULL,
                         decision_file_hash=NULL, decision_kind=NULL, updated_at=?
                       WHERE id=? AND status='dismissed' AND COALESCE(comment_id,'')=? AND updated_at=?""",
                    (restored_status, ts, int(finding_id), finding["comment_id"] or "", finding["updated_at"]),
                )
                if upd.rowcount != 1:
                    return {"ok": False, "reason": "finding_changed"}

                try:
                    cur_meta = json.loads(cur_card["payload"]) if cur_card["payload"] else {}
                    if not isinstance(cur_meta, dict):
                        cur_meta = {}
                except ValueError:
                    cur_meta = {}

                if is_nb and cur_card["kind"] == "approve" and restored_status == "confirmed":
                    raw_ids = cur_meta.get("deferred_finding_ids")
                    if isinstance(raw_ids, list):
                        merged_ids = sorted({int(x) for x in raw_ids if str(x).isdigit()} | {int(finding_id)})
                        if merged_ids != raw_ids:
                            cur_meta = {**cur_meta, "deferred_finding_ids": merged_ids}
                            c.execute(
                                "UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                                (json.dumps(cur_meta, ensure_ascii=False), ts, cur_card["id"]),
                            )

                if not is_nb and cur_card["kind"] == "review" and cur_card["status"] == "lgtm":
                    cas_reopen = c.execute(
                        "UPDATE cards SET status='commented', updated_at=? WHERE id=? AND status='lgtm'",
                        (ts, cur_card["id"]),
                    )
                    card_reopened = cas_reopen.rowcount == 1

                db.log_event(c, "operator_finding_restored", cur_card["key"], {
                    "finding_id": int(finding_id),
                    "source_card_id": int(cur_f["card_id"]),
                    "restored_status": restored_status,
                    "blocking_level": cur_bl.strip().lower() or "blocking",
                    "previous_evidence": prev_ev[:200],
                    "card_reopened": card_reopened,
                })
        except sqlite3.OperationalError:
            return {"ok": False, "reason": "database_locked"}

        remaining_blockers: list[str] = []
        if not is_nb and cur_card["kind"] == "approve":
            blockers = approver.current_blockers(c, cur_card)
            if blockers:
                outcome: dict = {}
                remaining_blockers = approver._hold_for_blockers(
                    c, cur_card, approver.gate_source_review(c, cur_card),
                    blockers, "operator_restore_recheck", outcome=outcome,
                )
                gate_closed = bool(outcome.get("gate_closed"))
                if outcome.get("review_restored") and src_review_id is not None:
                    revived_card_id = src_review_id
        elif not is_nb and cur_card["kind"] == "review":
            fresh_card = c.execute("SELECT * FROM cards WHERE id=?", (cur_card["id"],)).fetchone()
            if fresh_card is not None:
                remaining_blockers = list(db.lgtm_blockers(c, fresh_card))

        if profiles.pipeline_of(cur_card) == "hybrid":
            try:
                review_store.project_state_md(c, repo, pr)
            except Exception:  # noqa: BLE001 - best-effort projection
                pass

    return {
        "ok": True,
        "transitioned": False,
        "restored_status": restored_status,
        "is_non_blocking": is_nb,
        "card_id": int(cur_card["id"]),
        "revived_card_id": revived_card_id,
        "gate_closed": gate_closed,
        "card_reopened": card_reopened,
        "remaining_blockers": remaining_blockers,
        "stale_head": False,
    }


def _resolve_action_card(c, finding, card_id=None):
    """finding 결정을 기록할 '현재' review 카드(M2).

    - 화면이 보낸 card_id 가 있으면 그 카드만 본다(finding 과 같은 repo·PR 이어야 한다). 틀리면
      다른 카드로 대체하지 않고 거부한다(F6).
    - 없으면(구 API 하위호환) finding 의 원 카드가 commented 일 때만 허용한다. 대체 카드 탐색은 하지
      않는다 — 화면이 본 카드가 아닐 수 있다(`card_required`).
    - 그 카드보다 더 새 review 시도(triage·진행 중·완료 대기)가 같은 PR 에 있으면 거부한다 — 옛 commented
      카드가 선택돼 새 시도와 엇갈린 전이를 만들지 않게.
    반환: (card_row | None, reason)
    """
    repo, pr = finding["repo"], finding["pr_number"]
    if card_id:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["kind"] != "review" or card["repo"] != repo or card["pr_number"] != pr:
            return None, "card_mismatch"
    else:
        card = c.execute("SELECT * FROM cards WHERE id=?", (finding["card_id"],)).fetchone()
        if not card or card["kind"] != "review" or card["status"] != "commented":
            return None, "card_required"
    if card["status"] != "commented":
        return None, "card_not_commented"
    newer = c.execute(
        f"""SELECT 1 FROM cards WHERE kind='review' AND repo=? AND pr_number=? AND id>?
             AND status IN ({','.join('?' * len(_ACTIVE_OR_NEWER_REVIEW))}) LIMIT 1""",
        (repo, pr, card["id"], *_ACTIVE_OR_NEWER_REVIEW),
    ).fetchone()
    if newer:
        return None, "newer_attempt"
    return card, ""


def do_finding_action_detail(action, finding_id, card_id=None, head_sha=None, expected_status=None,
                             expected_comment_id=None, expected_updated_at=None, *,
                             post_comment: bool = False, reason: str = "",
                             include_review_summary: bool = False,
                             force_publish_dryrun: bool = False,
                             comment_mode: str = "auto",
                             decision_question: str = "",
                             verification_method: str = "") -> dict:
    """운영자 finding 결정(답변 수용 · 내 의견 철회 · 타 리뷰어 차단 로컬 해제 · 타 리뷰어 확인 질문 공유).

    M2: 화면에서 본 대상 review 카드·head·finding 관측 상태를 검증하고, 원격 PR 이 현재 OPEN·비draft·
    같은 head 일 때만 결정한다. 조회 실패·불일치·모호성이면 결정을 기록하지 않고 거부한다. 기록은
    짧은 BEGIN IMMEDIATE 안에서 finding·카드·더 새 시도를 다시 읽고 조건부 UPDATE → blocker 재계산 →
    commented→terminal CAS → 이벤트까지 원자적으로 하며, commit 이 성공한 전이만 kick 한다.

    F6: head_sha 는 접두가 아니라 전체 SHA 일치만 받는다. finding 버전(status·comment_id·updated_at)은
    화면이 보낸 값(없으면 원격 조회 전에 읽은 값)과 tx 안에서 조건부 UPDATE 로 다시 대조한다.
    """
    if action == "dismiss_non_blocking":
        return _dismiss_non_blocking_finding(
            finding_id,
            card_id=card_id,
            head_sha=head_sha,
            expected_status=expected_status,
            expected_comment_id=expected_comment_id,
            expected_updated_at=expected_updated_at,
        )
    if action == "restore_finding":
        return _restore_finding(
            finding_id,
            card_id=card_id,
            head_sha=head_sha,
            expected_status=expected_status,
            expected_comment_id=expected_comment_id,
            expected_updated_at=expected_updated_at,
        )
    if action not in {"accept_author_decision", "operator_dismiss", "foreign_share_question"}:
        return {"ok": False, "reason": "bad_action"}
    allowed = ({"dismiss_pending", "defer_pending"} if action == "accept_author_decision"
               else {"posted", "confirmed", "unresolved", "dismiss_pending", "defer_pending"})
    norm_mode = str(comment_mode or "auto").strip().lower()
    if action == "operator_dismiss" and post_comment:
        if norm_mode not in {"", "auto", "release_non_blocking", "release_needs_check", "release_override"}:
            return {"ok": False, "reason": "bad_comment_mode"}
    kick = False
    remaining_blockers: list[str] = []
    counts = {"open": 0, "foreign": 0, "pending": 0}
    comment_posted = False
    comment_url = ""
    comment_error = ""
    resolved_comment_mode = ""
    review_summary_included = False
    with db.connect() as c:
        finding = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        if not finding or finding["status"] not in allowed:
            return {"ok": False, "reason": "finding_state"}
        if action == "foreign_share_question" and (finding["comment_id"] or "") != "exists":
            return {"ok": False, "reason": "not_foreign_finding"}
        if expected_status and finding["status"] != expected_status:
            return {"ok": False, "reason": "finding_changed"}
        if expected_comment_id is not None and (finding["comment_id"] or "") != expected_comment_id:
            return {"ok": False, "reason": "finding_changed"}
        if expected_updated_at is not None:
            try:
                if float(finding["updated_at"]) != float(expected_updated_at):
                    return {"ok": False, "reason": "finding_changed"}
            except (TypeError, ValueError):
                return {"ok": False, "reason": "finding_changed"}
        card, why = _resolve_action_card(c, finding, card_id)
        if card is None:
            return {"ok": False, "reason": why}
        if head_sha is not None and (card["head_sha"] or "") != str(head_sha):
            return {"ok": False, "reason": "head_mismatch"}
        repo, pr = finding["repo"], finding["pr_number"]
        if action == "operator_dismiss" and post_comment and (finding["comment_id"] or "") == "exists":
            if norm_mode == "release_override" and not str(reason or "").strip():
                return {"ok": False, "reason": "reason_required"}
            if norm_mode in {"", "auto"} and include_review_summary and not str(reason or "").strip():
                try:
                    rv_chk = c.execute(
                        """SELECT result_json FROM pr_finding_reviews
                           WHERE finding_id=? AND status='ready'
                           ORDER BY id DESC LIMIT 1""",
                        (finding_id,),
                    ).fetchone()
                    rv_j = json.loads(rv_chk["result_json"]) if (rv_chk and rv_chk["result_json"]) else None
                except (sqlite3.OperationalError, ValueError, TypeError):
                    rv_j = None
                if isinstance(rv_j, dict) and str(rv_j.get("blocking_verdict") or "").strip().lower() == "keep_blocking":
                    return {"ok": False, "reason": "reason_required"}
        try:
            info = ghclient.pr_view(repo, pr)
        except ghclient.GhError:
            return {"ok": False, "reason": "pr_view_failed"}
        if not isinstance(info, dict) or info.get("state") != "OPEN" or info.get("isDraft"):
            return {"ok": False, "reason": "pr_not_open"}
        if info.get("headRefOid") != card["head_sha"]:
            return {"ok": False, "reason": "head_moved", "stale_head": True}

        if action == "foreign_share_question":
            share_res = relax.post_foreign_release_comment(
                c,
                finding=finding,
                card=card,
                reason=reason,
                include_review_summary=include_review_summary,
                force_publish_dryrun=force_publish_dryrun,
                comment_mode="hold_question",
                decision_question=decision_question,
                verification_method=verification_method,
            )
            comment_posted = bool(share_res.get("comment_posted"))
            comment_url = str(share_res.get("comment_url") or "")
            comment_error = str(share_res.get("comment_error") or "")
            resolved_comment_mode = str(share_res.get("comment_mode") or "hold_question")
            review_summary_included = bool(share_res.get("review_summary_included"))
            card_pol = profiles.policy_from_card(card)
            is_doc_counts = (profiles.pipeline_of(card, card_pol) != "hybrid"
                             and card_pol.get("profile_type") == "doc")
            counts = {
                "open": db.open_blocking_findings_count(c, repo, pr),
                "foreign": db.open_foreign_blocking_findings_count(c, repo, pr),
                "pending": len(
                    db.pending_decision_findings(c, repo, pr)
                    if is_doc_counts
                    else db.pending_blocking_decision_findings(c, repo, pr)
                ),
            }
            return {
                "ok": True,
                "transitioned": False,
                "card_id": int(card["id"]),
                "remaining_blockers": [],
                "remaining_open_blocking": counts["open"],
                "remaining_foreign_blocking": counts["foreign"],
                "remaining_pending_blocking": counts["pending"],
                "stale_head": False,
                "comment_posted": comment_posted,
                "comment_url": comment_url,
                "comment_error": comment_error,
                "comment_mode": resolved_comment_mode,
                "review_summary_included": review_summary_included,
            }

        try:
            with db.immediate_tx(c):
                tx_res = relax.apply_finding_decision_in_tx(
                    c,
                    finding=finding,
                    card=card,
                    action=action,
                )
                kick = bool(tx_res["transitioned"])
                remaining_blockers = list(tx_res["remaining_blockers"])
        except relax.FindingDecisionStale as stale:
            return {"ok": False, "reason": str(stale)}
        card_pol = profiles.policy_from_card(card)
        is_doc_counts = (profiles.pipeline_of(card, card_pol) != "hybrid"
                         and card_pol.get("profile_type") == "doc")
        counts = {
            "open": db.open_blocking_findings_count(c, repo, pr),
            "foreign": db.open_foreign_blocking_findings_count(c, repo, pr),
            "pending": len(
                db.pending_decision_findings(c, repo, pr)
                if is_doc_counts
                else db.pending_blocking_decision_findings(c, repo, pr)
            ),
        }
        try:
            meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        except ValueError:
            meta = {}
        if isinstance(meta, dict) and meta.get("review_pipeline") == "hybrid":
            review_store.project_state_md(c, repo, pr)
        if post_comment and action == "operator_dismiss" and (finding["comment_id"] or "") == "exists":
            share_res = relax.post_foreign_release_comment(
                c,
                finding=finding,
                card=card,
                reason=reason,
                include_review_summary=include_review_summary,
                force_publish_dryrun=force_publish_dryrun,
                comment_mode=norm_mode or "auto",
                decision_question=decision_question,
                verification_method=verification_method,
            )
            comment_posted = bool(share_res.get("comment_posted"))
            comment_url = str(share_res.get("comment_url") or "")
            comment_error = str(share_res.get("comment_error") or "")
            resolved_comment_mode = str(share_res.get("comment_mode") or "")
            review_summary_included = bool(share_res.get("review_summary_included"))
    if kick:
        _kick_fast_stages()
    return {
        "ok": True,
        "transitioned": kick,
        "card_id": int(card["id"]),
        "remaining_blockers": remaining_blockers,
        "remaining_open_blocking": counts["open"],
        "remaining_foreign_blocking": counts["foreign"],
        "remaining_pending_blocking": counts["pending"],
        "stale_head": False,
        "comment_posted": comment_posted,
        "comment_url": comment_url,
        "comment_error": comment_error,
        "comment_mode": resolved_comment_mode,
        "review_summary_included": review_summary_included,
    }


def do_finding_action(action, finding_id, card_id=None, head_sha=None, expected_status=None):
    return bool(do_finding_action_detail(action, finding_id, card_id, head_sha, expected_status).get("ok"))


def _finding_action_from_post(data) -> dict:
    """/api/finding-action 요청 해석(F6). 화면은 card_id·head_sha 를 항상 보낸다 — 값이 있는데
    해석할 수 없으면 대체 카드로 넘어가지 않고 거부한다."""
    raw_card = data.get("card_id")
    target_card = None
    if raw_card not in (None, ""):
        try:
            target_card = int(raw_card)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "card_mismatch"}
        if target_card <= 0:
            return {"ok": False, "reason": "card_mismatch"}
    try:
        fid = int(data.get("finding_id", 0))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "finding_state"}
    cid = data.get("expected_comment_id")
    upd = data.get("expected_updated_at")
    head = data.get("head_sha")
    return do_finding_action_detail(
        data.get("action"), fid,
        card_id=target_card,
        head_sha=None if head in (None, "") else str(head),
        expected_status=str(data.get("expected_status") or "") or None,
        expected_comment_id=None if cid is None else str(cid),
        expected_updated_at=None if upd in (None, "") else upd,
        post_comment=bool(data.get("post_comment")),
        reason=str(data.get("reason") or ""),
        include_review_summary=bool(data.get("include_review_summary")),
        force_publish_dryrun=bool(data.get("force_publish_dryrun")),
        comment_mode=str(data.get("comment_mode") or "auto"),
        decision_question=str(data.get("decision_question") or ""),
        verification_method=str(data.get("verification_method") or ""),
    )


AUTHOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\]/]{0,63}$")


def build_authors():
    """사람별 뷰의 자동 리뷰 토글 — 추적 중인 작성자 + 지금 보드에 카드가 있는 작성자
    + 토글이 켜진 작성자(카드가 없어도 끌 수 있어야 한다).

    자동 리뷰 값은 DB 토글만 본다(config 는 읽지 않는다). watch_authors 는 여전히 config
    라서 매번 다시 읽는다 — 대시보드는 오래 떠 있는 프로세스다."""
    try:
        cfg = config.load()
    except (OSError, ValueError):
        cfg = CFG
    with db.connect() as c:
        settings = db.auto_review_settings(c)
        on_board = db.live_review_authors(c)
    watched = {a for a in (cfg.get("watch_authors") or []) if isinstance(a, str) and a}
    turned_on = {login for login, on in settings.items() if on}
    return [{"login": login, "auto_review": settings.get(login, False)}
            for login in sorted(watched | on_board | turned_on, key=str.lower)]


def build_review_defaults():
    """⚙ 자동 리뷰 기본값 — 저장된 값, 등록/비율 풀, 실제 해석 모델, 선택 목록."""
    with db.connect() as c:
        d = engines.review_defaults(c)
        pool = engines.auto_pool(c)
        light = engines.light_models(c)
        deep = engines.deep_models(c)
        adv = engines.advanced_models(c)
        cooldowns = engines.active_cooldowns(c)
        agy = engines.agy_catalog(c)
    engines.refresh_agy_catalog_soon(agy)   # 오래됐으면 뒤에서 — 새 목록은 다음 폴링에 나온다
    codex_listed = engines.codex_models()
    agy_listed = engines.agy_models()
    codex_cfg = engines.codex_config_default()
    codex_eff_model = codex_cfg["model"] or engines.effective_model("codex", "")
    return {**d,
            **guideline_store.guidelines_status(),
            "catalog_source": model_catalog.catalog_source(),
            "catalog_warning": model_catalog.catalog_warning(),
            "pool": pool,
            "light": light,
            "deep": deep,
            "advanced": adv,
            "cooldowns": cooldowns,
            "resolved": {e: engines.resolve(d, e, agy=agy) for e in engines.REVIEW_MODES},
            "resolved_light": {e: engines.resolve_light(light, e) for e in engines.ENGINES},
            "resolved_deep": {e: engines.resolve_deep(deep, e) for e in engines.ENGINES},
            "resolved_advanced": {e: engines.resolve_advanced(adv, e) for e in engines.ENGINES},
            "options": {
                "claude": {"models": list(engines.CLAUDE_MODELS),
                           "efforts": list(engines.CLAUDE_EFFORTS)},
                "codex": {"models": codex_listed,
                          "efforts": list(engines.CODEX_EFFORTS),
                          # resolve() 와 같은 우선순위(config.toml → codex_model)로 선택기 기본 모델을 맞춘다
                          "config": {**codex_cfg, "model": codex_eff_model}},
                # agy: `agy models` 를 계열로 묶은 것(models), 기본 계열·effort(config), 경량/심층/고급 프리셋(presets)
                "agy": {"models": agy["models"],
                        "efforts": list(engines.AGY_EFFORTS),
                        "config": agy["default"],
                        "presets": agy_listed},
                "advanced_efforts": list(engines.ADVANCED_EFFORTS),
                "light_defaults": engines.DEFAULT_LIGHT_MODELS,
                "deep_defaults": engines.DEFAULT_DEEP_MODELS,
                "advanced_defaults": engines.DEFAULT_ADVANCED_MODELS,
                "codex_sol_forbidden_efforts": sorted(
                    set(engines.CODEX_EFFORTS)
                    - set(engines.MODEL_EFFORT_CONTRACT.get(engines.CODEX_SOL_MODEL, ()))
                ) if engines.CODEX_SOL_MODEL in engines.MODEL_EFFORT_CONTRACT else sorted(engines.CODEX_SOL_FORBIDDEN_EFFORTS),
                "effort_contract": {m: list(v) for m, v in engines.MODEL_EFFORT_CONTRACT.items()},
                "agy_family_contract": {p: list(v) for p, v in engines.AGY_FAMILY_CONTRACT.items()},
            }}


class DatabaseBusy(RuntimeError):
    """다른 연결이 쓰기 잠금을 쥐고 있어 저장하지 못했다 — 아무것도 바뀌지 않았고 다시 시도하면 된다."""


def do_review_defaults(data):
    """⚙ 저장. 다음에 시작하는 리뷰부터 적용된다 — 돌고 있는 리뷰는 시작할 때 찍힌 모델로 끝난다.

    입력 자체의 검증(형식 · 계약)은 DB 와 무관하므로 먼저 하고, DB 상태에 기대는 읽기 · 검증
    (이전 값 · 풀 등록 여부)은 저장과 같은 BEGIN IMMEDIATE 트랜잭션 안에서 한다 — 동시 저장이
    engine=codex + pool.codex 미등록 같은 어긋난 조합이나 낡은 이벤트 from 값을 남기지 않는다."""
    if not isinstance(data, dict):
        return False
    pool_in = data.get("pool")
    light_in = data.get("light")
    deep_in = data.get("deep")
    adv_in = data.get("advanced")
    # 하나라도 틀리면 review_defaults · auto_pool · light · deep · advanced 를 건드리지 않는다
    if "pool" in data and engines.normalize_auto_pool(pool_in, strict=True) is None:
        return False
    if "light" in data and engines.normalize_light_models(light_in, strict=True) is None:
        return False
    if "deep" in data and engines.normalize_deep_models(deep_in, strict=True) is None:
        return False
    if "advanced" in data and engines.normalize_advanced_models(adv_in, strict=True) is None:
        return False
    if engines.normalize_defaults(data, strict=True) is None:
        return False
    with db.connect() as c:
        try:
            c.execute("BEGIN IMMEDIATE")   # 잠금 대기 초과도 아래 OperationalError 처리로
            before = engines.review_defaults(c)
            before_pool = engines.auto_pool(c)
            before_light = engines.light_models(c)
            before_deep = engines.deep_models(c)
            before_adv = engines.advanced_models(c)
            effective_pool = (engines.normalize_auto_pool(pool_in, strict=True)
                              if "pool" in data else before_pool)
            # L6: check single-engine default against effective pool (when pool provided or already configured)
            req_eng = data.get("engine")
            if ("pool" in data or engines.is_auto_pool_configured(c)) and req_eng in engines.ENGINES:
                if not effective_pool.get(req_eng, {}).get("enabled"):
                    c.execute("ROLLBACK")
                    return False
            saved = engines.save_review_defaults(c, data)
            saved_pool = engines.save_auto_pool(c, pool_in) if "pool" in data else before_pool
            saved_light = engines.save_light_models(c, light_in) if "light" in data else before_light
            saved_deep = engines.save_deep_models(c, deep_in) if "deep" in data else before_deep
            saved_adv = engines.save_advanced_models(c, adv_in) if "advanced" in data else before_adv
            if saved is None or saved_pool is None or saved_light is None or saved_deep is None or saved_adv is None:
                c.execute("ROLLBACK")
                return False
            db.log_event(c, "operator_review_defaults", None,
                         {"from": before, "to": saved, "pool_from": before_pool, "pool_to": saved_pool,
                          "light_from": before_light, "light_to": saved_light,
                          "deep_from": before_deep, "deep_to": saved_deep,
                          "advanced_from": before_adv, "advanced_to": saved_adv})
            c.execute("COMMIT")
        except sqlite3.OperationalError as e:
            # 잠금 경합(database is locked · busy)은 데이터를 건드리지 않은 일시 오류 — 재시도 가능으로 알린다
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise DatabaseBusy(str(e)) from e
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
    return True


UI_REFRESH_OPTIONS = (5, 10, 20, 30)


def build_settings():
    """⚙ 일반 설정 — 폴링/새로고침 + db.meta 핫리로드 1순위 5종 + 안전 실효 상태."""
    with db.connect() as c:
        poll_min = tick.poll_interval_minutes(c)
        raw_ui = db.get_meta(c, "ui_refresh_seconds")
        try:
            ui_sec = int(raw_ui) if raw_ui is not None else 5
        except (TypeError, ValueError):
            ui_sec = 5
        if ui_sec not in UI_REFRESH_OPTIONS:
            ui_sec = 5
        try:
            last_poll = float(db.get_meta(c, "last_poll", "0") or 0)
        except (TypeError, ValueError):
            last_poll = 0.0
        try:
            poll_started = float(db.get_meta(c, "poll_started_at", "0") or 0)
        except (TypeError, ValueError):
            poll_started = 0.0
        overrides, defaults, sources = settings.snapshot_overrides(c)
        safety = settings.dry_run_status(c)
    now_ts = time.time()
    return {
        "poller_interval_minutes": poll_min,
        "ui_refresh_seconds": ui_sec,
        "ui_refresh_options": list(UI_REFRESH_OPTIONS),
        "last_poll": last_poll,
        "polling": bool(poll_started > 0 and (now_ts - poll_started) < 180),
        "server_ts": now_ts,
        "effective": overrides,
        "overrides": overrides,
        "defaults": defaults,
        "sources": sources,
        "safety": safety,
    }


def do_settings(data):
    """⚙ 일반 설정 저장 — 폴링/새로고침 및 db.meta 핫리로드 1순위 5종 부분 업데이트."""
    if not isinstance(data, dict):
        return False
    has_poll = "poller_interval_minutes" in data
    has_ui = "ui_refresh_seconds" in data
    poll_min = None
    ui_sec = None
    if has_poll:
        poll_in = data.get("poller_interval_minutes")
        if isinstance(poll_in, bool):
            return False
        try:
            poll_min = int(poll_in)
        except (TypeError, ValueError):
            return False
        if not (1 <= poll_min <= 30):
            return False
    if has_ui:
        ui_in = data.get("ui_refresh_seconds")
        if isinstance(ui_in, bool):
            return False
        try:
            ui_sec = int(ui_in)
        except (TypeError, ValueError):
            return False
        if ui_sec not in UI_REFRESH_OPTIONS:
            return False
    ov_updates = {}
    if "overrides" in data:
        if not isinstance(data["overrides"], dict):
            return False
        ov_updates.update(data["overrides"])
    for key in settings.SCHEMA:
        if key in data:
            ov_updates[key] = data[key]
    reset_keys = data.get("reset") or ()
    if not isinstance(reset_keys, (list, tuple)):
        return False
    if not (has_poll or has_ui or ov_updates or reset_keys):
        return False
    for key, val in ov_updates.items():
        if key not in settings.SCHEMA:
            return False
        if val is not None:
            try:
                settings.validate_value(key, val)
            except ValueError:
                return False
    for key in reset_keys:
        if not isinstance(key, str) or key not in settings.SCHEMA:
            return False
    with db.connect() as c:
        before = {}
        after = {}
        if has_poll:
            before["poller_interval_minutes"] = tick.poll_interval_minutes(c)
            db.set_meta(c, "poller_interval_minutes", str(poll_min))
            after["poller_interval_minutes"] = poll_min
        if has_ui:
            before["ui_refresh_seconds"] = int(db.get_meta(c, "ui_refresh_seconds", "5") or 5)
            db.set_meta(c, "ui_refresh_seconds", str(ui_sec))
            after["ui_refresh_seconds"] = ui_sec
        if ov_updates or reset_keys:
            ov_before, ov_after = settings.apply_updates(c, ov_updates, reset_keys=reset_keys)
            before.update(ov_before)
            after.update(ov_after)
        db.log_event(c, "operator_dashboard_settings", None, {"from": before, "to": after})
    return True


def do_author_setting(login, enabled):
    """사람별 자동 리뷰 on/off. 새로 만들어지는 카드(새 PR·새 커밋)부터 적용된다 —
    지금 Triage 에 있는 카드는 건드리지 않는다. 켜는 순간 쌓여 있던 리뷰가 한꺼번에
    돌고 댓글이 내 이름으로 나가면 안 되기 때문이다. 대기 카드는 카드에서 직접 시작."""
    if not isinstance(login, str) or not AUTHOR_RE.match(login) or not isinstance(enabled, bool):
        return False
    with db.connect() as c:
        db.set_auto_review(c, login, enabled)
        db.log_event(c, "operator_auto_review", None, {"login": login, "auto_review": enabled})
    return True


_TRIAGE_BRIEF_CACHE: dict[tuple[int, str], tuple[float, dict]] = {}
_TRIAGE_BRIEF_TTL = 600.0
_COMMENT_BODY_CACHE: dict[tuple[str, str], str] = {}
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _repo_is_known_for_comment_fetch(repo: str) -> bool:
    """Allow on-demand GitHub comment fetch only for valid repo slugs configured or tracked in DB."""
    if not _REPO_SLUG_RE.fullmatch(repo):
        return False
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return False
    if repo in (CFG.get("allowlist") or ()) or repo in (CFG.get("issue_repos") or ()):
        return True
    try:
        with db.connect() as c:
            row = c.execute("SELECT 1 FROM cards WHERE repo=? LIMIT 1", (repo,)).fetchone()
            return row is not None
    except Exception:  # noqa: BLE001
        return False


def fetch_comment_body(repo: str, url: str) -> dict:
    """0-LLM on-demand fetch + cache for legacy `comment_posted` rows missing `body` in DB."""
    repo = str(repo or "").strip()
    if not _repo_is_known_for_comment_fetch(repo):
        return {"ok": False, "body": ""}
    m = re.search(r"issuecomment-(\d+)", str(url or ""))
    if not m:
        return {"ok": False, "body": ""}
    cid = m.group(1)
    key = (repo, cid)
    if key in _COMMENT_BODY_CACHE:
        return {"ok": True, "body": _COMMENT_BODY_CACHE[key]}
    try:
        body = ghclient.issue_comment_body(repo, cid)
    except Exception:  # noqa: BLE001
        return {"ok": False, "body": ""}
    if body:
        _COMMENT_BODY_CACHE[key] = body
    return {"ok": bool(body), "body": body}


_PR_HEADING_RE = re.compile(r"^#{1,4}\s+(.+?)\s*$")
_PR_STACK_QUOTE_RE = re.compile(
    r"(?:스택|stack)\s*(\d+\s*/\s*\d+)", re.IGNORECASE,
)
_PR_STACK_REF_RE = re.compile(r"(?:앞|이전|선행|base|prev(?:ious)?)\s*(?:PR\s*)?#(\d+)", re.IGNORECASE)
_PR_RELEASE_DATE_RE = re.compile(
    r"(\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2})\s*([^,.\n|()]{0,18}?(?:배포|릴리즈|프리즈|freeze|release))",
    re.IGNORECASE,
)
_PR_BOILERPLATE_HEADING_RE = re.compile(
    r"배포\s*일정|리뷰\s*처리\s*방침|체크리스트|checklist|merge\s*policy|code\s*freeze|"
    r"리뷰어\s*안내|스택\s*구성|pr\s*스택|stack\s*plan",
    re.IGNORECASE,
)
_PR_PURPOSE_HEADING_RE = re.compile(
    r"요약|개요|목적|배경|변경\s*(?:내용|사항|요약)|핵심\s*변경|작업\s*내용|"
    r"summary|overview|what|why|background|changes|motivation|tl;?dr",
    re.IGNORECASE,
)
_PR_EMPTY_CHECK_RE = re.compile(r"^[-*]\s*\[[ xX]\]\s*$")
_PR_HR_RE = re.compile(r"^(?:---+|\*\*\*+|___+)$")
_PR_STACK_NOISE_LINE_RE = re.compile(
    r"^>\s*(?:\*{0,2}(?:스택|stack)\s*\d+\s*/\s*\d+|베이스\s*브랜치|base\s*branch|앞\s*PR|선행\s*PR|이\s*PR은\s*#)",
    re.IGNORECASE,
)

_RISK_SIGNAL_META: dict[str, tuple[str, str]] = {
    "auth_token_boundary": ("🔐 인증·토큰·세션 경계", "high"),
    "env_secret_ci": ("🔑 환경변수·시크릿·CI 파이프라인", "high"),
    "unsafe_html_redirect": ("⚠️ HTML 삽입·리다이렉트 보안", "high"),
    "payment_permission": ("💳 결제·권한 분기", "high"),
}
_SHARED_MODULE_PATH_RE = re.compile(
    r"(?:^|/)(?:shared|common|core|hooks|store|stores|navigation|bridge|api|services)/|"
    r"(?:^|/)(?:package\.json|tsconfig[^/]*\.json|\.github/workflows/|[^/]*pipeline[^/]*\.ya?ml)$",
    re.IGNORECASE,
)
_CONFIG_EXTS = (".json", ".yml", ".yaml", ".toml", ".gradle", ".podspec", ".plist", ".ini", ".cfg")


def _risk_signal_label(sig_id: str) -> tuple[str, str]:
    meta = _RISK_SIGNAL_META.get(sig_id)
    if meta:
        return meta
    return (f"⚠️ {sig_id}", "warn")


def _short_file_name(path: str) -> str:
    parts = [p for p in str(path or "").strip().split("/") if p]
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return parts[0] if parts else ""


def _parse_pr_body(raw: str) -> dict:
    """Strip HTML comments and boilerplate from PR body; extract concise purpose excerpt + meta chips."""
    text = _HTML_COMMENT_RE.sub("", raw or "")
    lines = [ln.rstrip() for ln in text.splitlines()]
    cleaned_lines: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        cleaned_lines.append(s)
    while cleaned_lines and cleaned_lines[-1] == "":
        cleaned_lines.pop()
    full_text = "\n".join(cleaned_lines)[:3000]
    if not full_text:
        return {"excerpt": "", "full": "", "truncated": False, "meta_chips": []}

    meta_chips: list[str] = []

    def _add_chip(chip: str) -> None:
        c = chip.strip()
        if c and c not in meta_chips and len(meta_chips) < 3:
            meta_chips.append(c)

    # Scan for stack / release metadata across full body
    m_stack = _PR_STACK_QUOTE_RE.search(full_text)
    if m_stack:
        stack_num = re.sub(r"\s+", "", m_stack.group(1))
        m_ref = _PR_STACK_REF_RE.search(full_text)
        _add_chip(f"📚 스택 {stack_num} · 앞 #{m_ref.group(1)}" if m_ref else f"📚 스택 {stack_num}")
    m_rel = _PR_RELEASE_DATE_RE.search(full_text)
    if m_rel:
        rel_txt = re.sub(r"\s+", " ", f"{m_rel.group(1)} {m_rel.group(2)}").strip()
        _add_chip(f"📅 {rel_txt[:28]}")

    # Split into heading sections
    sections: list[tuple[str, str, list[str]]] = []  # (kind, heading_line, body_lines)
    cur_kind = "normal"
    cur_heading = ""
    cur_lines: list[str] = []

    def _flush() -> None:
        if cur_heading or cur_lines:
            sections.append((cur_kind, cur_heading, list(cur_lines)))

    for ln in cleaned_lines:
        if not ln:
            continue
        hm = _PR_HEADING_RE.match(ln)
        if hm:
            _flush()
            htext = hm.group(1).strip()
            if _PR_BOILERPLATE_HEADING_RE.search(htext):
                cur_kind = "boilerplate"
                if not any(ch.startswith("📅") for ch in meta_chips) and re.search(r"배포|방침|freeze", htext, re.IGNORECASE):
                    _add_chip("📅 배포 일정·리뷰 방침 포함")
            elif _PR_PURPOSE_HEADING_RE.search(htext):
                cur_kind = "purpose"
            else:
                cur_kind = "normal"
            cur_heading = ln
            cur_lines = []
            continue
        cur_lines.append(ln)
    _flush()

    def _filter_prose(raw_lines: list[str], *, drop_leading_quotes: bool) -> list[str]:
        out: list[str] = []
        started = False
        for ln in raw_lines:
            if _PR_HR_RE.match(ln) or _PR_EMPTY_CHECK_RE.match(ln):
                continue
            if _PR_STACK_NOISE_LINE_RE.match(ln):
                continue
            if drop_leading_quotes and not started and ln.startswith(">"):
                continue
            started = True
            out.append(ln)
        return out

    def _collect_excerpt(chosen: list[tuple[str, str, list[str]]], *, drop_leading_quotes: bool) -> list[str]:
        picked: list[str] = []
        for _k, hline, blines in chosen:
            prose = _filter_prose(blines, drop_leading_quotes=drop_leading_quotes)
            if not prose:
                continue
            if hline and not picked and len(chosen) > 1:
                picked.append(hline)
            for ln in prose:
                if ln.startswith("|") and picked:
                    return picked
                picked.append(ln)
                if len(picked) >= 6:
                    return picked
        return picked

    purpose_secs = [s for s in sections if s[0] == "purpose"]
    normal_secs = [s for s in sections if s[0] == "normal"]

    ex_lines = _collect_excerpt(purpose_secs, drop_leading_quotes=False)
    if not ex_lines:
        ex_lines = _collect_excerpt(normal_secs, drop_leading_quotes=True)
    if not ex_lines:
        # Fallback: entire body was boilerplate/quotes -> take first 6 cleaned lines
        non_empty = [ln for ln in cleaned_lines if ln and not _PR_HR_RE.match(ln)]
        for ln in non_empty:
            if ln.startswith("|") and ex_lines:
                break
            ex_lines.append(ln)
            if len(ex_lines) >= 6:
                break

    all_non_empty = [ln for ln in cleaned_lines if ln]
    excerpt = "\n".join(ex_lines)
    truncated = len(ex_lines) < len(all_non_empty) or len(excerpt) > 450
    if len(excerpt) > 450:
        excerpt = excerpt[:447].rstrip() + "…"
    return {
        "excerpt": excerpt,
        "full": full_text,
        "truncated": truncated,
        "meta_chips": meta_chips,
    }


def _clean_pr_body(raw: str) -> tuple[str, str, bool]:
    """Strip HTML comments and noise from PR body; return (excerpt, full_clean, truncated)."""
    parsed = _parse_pr_body(raw)
    return parsed["excerpt"], parsed["full"], parsed["truncated"]


def _common_dir_prefix(dir_lists: list[list[str]]) -> list[str]:
    if len(dir_lists) < 2:
        return []
    prefix = list(dir_lists[0])
    for d in dir_lists[1:]:
        i = 0
        lim = min(len(prefix), len(d))
        while i < lim and prefix[i] == d[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    return prefix


def _meaningful_area_label(rel_dirs: list[str], *, empty_label: str = "(root)") -> str:
    if not rel_dirs:
        return empty_label
    # Drop boilerplate wrapper segments ('src', 'lib') when other meaningful dirs exist
    filtered = [seg for seg in rel_dirs if seg not in ("src", "lib")]
    use = filtered or rel_dirs
    return "/".join(use[:2])


def _smart_areas_from_files(files: list[dict], limit: int = 5) -> tuple[str, list[dict]]:
    """Group changed files into readable feature areas, stripping shared monorepo prefixes."""
    paths: list[str] = []
    for f in files or []:
        p = str((f.get("path") if isinstance(f, dict) else f) or "").strip()
        if p:
            paths.append(p)
    if not paths:
        return "", []

    dir_lists = [p.split("/")[:-1] for p in paths]
    common = _common_dir_prefix(dir_lists)

    # Try grouping relative to strict common prefix
    areas_prefix = ""
    counts: dict[str, int] = {}
    if common:
        rel_counts: dict[str, int] = {}
        for d in dir_lists:
            rel = d[len(common):]
            lbl = _meaningful_area_label(rel, empty_label="(base)")
            rel_counts[lbl] = rel_counts.get(lbl, 0) + 1
        if len(rel_counts) >= 2:
            areas_prefix = "/".join(common)
            counts = rel_counts

    if not counts:
        # Check if 1 dominant 2-segment bucket holds >= 70% of files (e.g. 37 monorepo files + 1 package.json)
        top2_groups: dict[str, list[list[str]]] = {}
        for d in dir_lists:
            key = "/".join(d[:2]) if len(d) >= 2 else (d[0] if d else "(root)")
            top2_groups.setdefault(key, []).append(d)
        dom_key, dom_dirs = max(top2_groups.items(), key=lambda kv: len(kv[1]))
        refined = False
        if len(dom_dirs) >= 4 and len(dom_dirs) / len(dir_lists) >= 0.70 and dom_key != "(root)":
            dom_common = _common_dir_prefix(dom_dirs)
            if len(dom_common) >= 2:
                sub_counts: dict[str, int] = {}
                for d in dom_dirs:
                    rel = d[len(dom_common):]
                    lbl = _meaningful_area_label(rel, empty_label="(base)")
                    sub_counts[lbl] = sub_counts.get(lbl, 0) + 1
                if len(sub_counts) >= 2:
                    areas_prefix = "/".join(dom_common)
                    counts = dict(sub_counts)
                    for k, ds in top2_groups.items():
                        if k == dom_key:
                            continue
                        out_lbl = k if k == "(root)" else f"/{k}"
                        counts[out_lbl] = counts.get(out_lbl, 0) + len(ds)
                    refined = True
        if not refined:
            for d in dir_lists:
                lbl = _meaningful_area_label(d, empty_label="(root)") if len(d) >= 3 else (
                    "/".join(d) if d else "(root)"
                )
                counts[lbl] = counts.get(lbl, 0) + 1

    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return areas_prefix, [{"area": a, "count": n} for a, n in ranked]


def _top_areas_from_files(files: list[dict], limit: int = 4) -> list[dict]:
    return _smart_areas_from_files(files, limit=limit)[1]


def _change_profile_from_files(files: list[dict], policy: dict) -> dict:
    """Compute 0-LLM code/test/doc-config counts, hotspot files, and shared/core module hits."""
    exclude_globs = list(policy.get("exclude_globs") or [])
    types_cfg = policy.get("types") or {}
    test_globs = list((types_cfg.get("test_only") or {}).get("path_globs") or [])
    text_globs = list((types_cfg.get("text_only") or {}).get("path_globs") or [])

    code_count = code_add = code_del = 0
    test_count = test_lines = 0
    doc_config_count = doc_config_lines = 0
    hotspots_raw: list[dict] = []
    shared_files: list[str] = []
    total_non_excluded_lines = 0

    for f in files or []:
        if isinstance(f, dict):
            path = str(f.get("path") or "").strip()
            add = int(f.get("additions") or 0)
            dl = int(f.get("deletions") or 0)
        else:
            path = str(f or "").strip()
            add = dl = 0
        if not path or pr_classifier._matches_any_glob(path, exclude_globs):
            continue
        delta = add + dl
        total_non_excluded_lines += delta
        lower_p = path.lower()
        is_test = pr_classifier._matches_any_glob(path, test_globs)
        is_text = pr_classifier._matches_any_glob(path, text_globs)
        is_config = lower_p.endswith(_CONFIG_EXTS)

        if is_test:
            test_count += 1
            test_lines += delta
        elif is_text or is_config:
            doc_config_count += 1
            doc_config_lines += delta
        else:
            code_count += 1
            code_add += add
            code_del += dl

        if not is_test and _SHARED_MODULE_PATH_RE.search(path):
            shared_files.append(path)

        if delta > 0:
            hotspots_raw.append({
                "path": path,
                "name": _short_file_name(path),
                "additions": add,
                "deletions": dl,
                "lines": delta,
            })

    hotspots_raw.sort(key=lambda x: (-x["lines"], x["path"]))
    hotspots = []
    denom = max(total_non_excluded_lines, 1)
    for h in hotspots_raw[:3]:
        hotspots.append({**h, "share": round(h["lines"] / denom, 2)})

    return {
        "code_count": code_count,
        "code_additions": code_add,
        "code_deletions": code_del,
        "code_lines": code_add + code_del,
        "test_count": test_count,
        "test_lines": test_lines,
        "doc_config_count": doc_config_count,
        "doc_config_lines": doc_config_lines,
        "hotspots": hotspots,
        "shared_files": shared_files,
    }


def _build_structural_signals(
    *,
    files_list: list[dict],
    policy: dict,
    risk_signals: list[str],
    saved_risk_files: list[str],
    file_profile: dict,
    files_count: int,
) -> list[dict]:
    """Build fact-based 0-LLM structural risk signals with Korean labels and file evidence."""
    signals: list[dict] = []
    file_paths = [
        str((f.get("path") if isinstance(f, dict) else f) or "").strip()
        for f in (files_list or [])
    ]
    file_paths = [p for p in file_paths if p]
    sig_cfg_by_id = {
        s.get("id"): s for s in (policy.get("risk_signals") or []) if isinstance(s, dict) and s.get("id")
    }

    # 1. Policy risk signals (with Korean label + matched file names)
    for sid in risk_signals or []:
        lbl, sev = _risk_signal_label(sid)
        scfg = sig_cfg_by_id.get(sid) or {}
        sglobs = scfg.get("path_globs") or []
        matched = [p for p in file_paths if sglobs and pr_classifier._matches_any_glob(p, sglobs)]
        if not matched and saved_risk_files:
            matched = (
                [p for p in saved_risk_files if sglobs and pr_classifier._matches_any_glob(p, sglobs)]
                or list(saved_risk_files)
            )
        if matched:
            short = [_short_file_name(p) for p in matched[:3]]
            detail = ", ".join(short) + (f" 외 {len(matched) - 3}개" if len(matched) > 3 else "")
        else:
            detail = "diff 패턴 감지"
        signals.append({
            "kind": f"risk:{sid}",
            "level": sev,
            "label": lbl,
            "detail": detail,
            "files": matched[:5],
        })

    # 2. Missing tests for substantial production code changes
    code_count = int(file_profile.get("code_count") or 0)
    code_lines = int(file_profile.get("code_lines") or 0)
    code_add = int(file_profile.get("code_additions") or 0)
    code_del = int(file_profile.get("code_deletions") or 0)
    test_count = int(file_profile.get("test_count") or 0)
    if test_count == 0 and (code_lines >= 80 or code_count >= 4):
        signals.append({
            "kind": "no_tests",
            "level": "warn",
            "label": "⚠️ 테스트 변경 없음",
            "detail": f"프로덕션 코드 {code_count}파일 (+{code_add}/-{code_del}) 변경 대비 테스트 0개",
            "files": [],
        })

    # 3. Shared / core / infra module impact
    shared_files = list(file_profile.get("shared_files") or [])
    if shared_files:
        short_s = [_short_file_name(p) for p in shared_files[:3]]
        detail = ", ".join(short_s) + (f" 외 {len(shared_files) - 3}개" if len(shared_files) > 3 else "")
        signals.append({
            "kind": "shared_module",
            "level": "warn",
            "label": f"🌐 공용·기반 모듈 수정 ({len(shared_files)}개)",
            "detail": detail,
            "files": shared_files[:5],
        })

    # 4. Single-file change concentration (hotspot)
    hotspots = file_profile.get("hotspots") or []
    if files_count >= 3 and hotspots:
        top = hotspots[0]
        if int(top.get("lines") or 0) >= 100 and float(top.get("share") or 0) >= 0.45:
            pct = int(round(float(top["share"]) * 100))
            signals.append({
                "kind": "hotspot",
                "level": "info",
                "label": "🔥 변경 집중 파일",
                "detail": f"{top['name']} (+{top['additions']}/-{top['deletions']}, 전체의 {pct}%)",
                "files": [top["path"]],
            })

    # 5. Large scope / partial review pressure
    if files_count >= 20 or code_lines >= 1000:
        signals.append({
            "kind": "large_scope",
            "level": "warn",
            "label": "📦 대형 변경 (부분 검토 가능)",
            "detail": f"코드 {code_count}파일 ({code_lines}줄) — 핵심 변경 파일 우선 확인 권장",
            "files": [],
        })

    return signals


def build_triage_brief(card_id: int, *, force_refresh: bool = False) -> dict | None:
    """0-LLM on-demand briefing for a triage card modal (cached per card_id + head_sha)."""
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card:
            return None
        repo, pr = card["repo"], int(card["pr_number"])
        head = card["head_sha"] or ""
        cache_key = (int(card["id"]), head)
        if not force_refresh:
            cached = _TRIAGE_BRIEF_CACHE.get(cache_key)
            if cached and (time.time() - cached[0]) < _TRIAGE_BRIEF_TTL:
                return cached[1]

        meta = json.loads(card["payload"] or "{}") if card["payload"] else {}
        pr_st = db.get_pr_review_state(c, repo, pr) or {}
        prev_head = pr_st.get("last_completed_head") or ""
        turns = int(c.execute(
            "SELECT COUNT(*) n FROM review_attempts WHERE repo=? AND pr_number=? AND status='completed'",
            (repo, pr),
        ).fetchone()["n"])
        if not turns:
            turns = int(c.execute(
                "SELECT COUNT(*) n FROM cards WHERE repo=? AND pr_number=? AND ((kind='review' AND status IN ('commented','lgtm','done')) OR kind='approve')",
                (repo, pr),
            ).fetchone()["n"])
        if not prev_head and turns > 0:
            prev_row = c.execute(
                "SELECT head_sha FROM review_attempts WHERE repo=? AND pr_number=? AND status='completed' ORDER BY seq DESC LIMIT 1",
                (repo, pr),
            ).fetchone()
            if prev_row:
                prev_head = prev_row["head_sha"] or ""

        # S1: 타 리뷰어(exists) 미해결 차단도 이전 회차 차단에 포함하되 출처를 표시한다.
        # 목록은 최근 10건까지만 보여 주고 전체 건수는 따로 전달한다.
        open_blocking_where = (
            "WHERE repo=? AND pr_number=? "
            "AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending') "
            f"AND {db.BLOCKING_SQL}"
        )
        open_blocking_rows = c.execute(
            "SELECT id, title, file, line, status, head_sha, comment_id FROM findings "
            f"{open_blocking_where} ORDER BY id DESC LIMIT 10",
            (repo, pr),
        ).fetchall()
        open_blocking_total = int(c.execute(
            f"SELECT COUNT(*) n FROM findings {open_blocking_where}", (repo, pr),
        ).fetchone()["n"])
        timing_stats = progress.load_timing_stats(c)
        gpolicy = guidelines.load_policy()
        auto_preview = meta.get("auto_preview") if isinstance(meta.get("auto_preview"), dict) else None
        use_pool = engines.is_auto_pool_configured(c)
        brief_repo_pol = profiles.policy_from_card(card)

    def _preview_reviewers(t):
        # 이 콜백은 위 연결이 닫힌 뒤(GitHub 조회 후) 불리므로 자기 연결을 연다
        with db.connect() as c2:
            return engines.auto_reviewers_for_tier(
                c2, gpolicy, t, commit_state=False, repo_policy=brief_repo_pol,
            )
    rev_fn = _preview_reviewers if use_pool else None

    # Fetch 0-LLM GitHub metadata on demand (graceful fallback on GhError)
    gh_error = ""
    brief_raw: dict = {}
    try:
        brief_raw = ghclient.pr_brief(repo, pr) or {}
    except Exception as exc:  # noqa: BLE001
        gh_error = str(exc)

    files_list = brief_raw.get("files") if isinstance(brief_raw.get("files"), list) else []
    if brief_raw and files_list:
        try:
            fresh_preview = pr_classifier.preview_auto_plan(
                gpolicy, repo=repo, pr_number=pr, info=brief_raw, reviewers_override_fn=rev_fn,
            )
            if fresh_preview:
                auto_preview = fresh_preview
        except Exception:  # noqa: BLE001
            pass

    ap = auto_preview or {}
    tier = ap.get("tier") or meta.get("hybrid_tier") or "standard"
    models = list(ap.get("models") or [])
    files_count = int(brief_raw.get("changedFiles") or ap.get("files") or len(files_list) or 0)
    additions = int(brief_raw.get("additions") if brief_raw.get("additions") is not None else (ap.get("additions") or 0))
    deletions = int(brief_raw.get("deletions") if brief_raw.get("deletions") is not None else (ap.get("deletions") or 0))
    changed_lines = additions + deletions
    risk_signals = list(ap.get("risk_signals") or [])
    saved_risk_files: list[str] = []
    try:
        saved_meta = review_store.load_meta(repo, pr)
        if isinstance(saved_meta, dict) and (saved_meta.get("head_sha") == head or not risk_signals):
            for rs in (saved_meta.get("risk_signals") or []):
                if rs and rs not in risk_signals:
                    risk_signals.append(rs)
            saved_risk_files = [str(p) for p in (saved_meta.get("risk_files") or []) if p]
    except Exception:  # noqa: BLE001
        pass

    # Commits from pr_brief (most recent first)
    raw_commits = brief_raw.get("commits") if isinstance(brief_raw.get("commits"), list) else []
    commits = []
    for cm in reversed(raw_commits):
        if not isinstance(cm, dict):
            continue
        oid = str(cm.get("oid") or "")[:10]
        headline = str(cm.get("messageHeadline") or "").strip()
        if not headline:
            headline = str(cm.get("messageBody") or "").splitlines()[0].strip() if cm.get("messageBody") else ""
        authors = cm.get("authors") or []
        c_author = ""
        if isinstance(authors, list) and authors:
            a0 = authors[0] if isinstance(authors[0], dict) else {}
            c_author = a0.get("login") or a0.get("name") or ""
        commits.append({"sha": oid, "title": headline[:140], "author": c_author})
    commits_count = len(raw_commits)

    parsed_body = _parse_pr_body(brief_raw.get("body") or "")
    excerpt = parsed_body["excerpt"]
    full_body = parsed_body["full"]
    body_truncated = parsed_body["truncated"]
    meta_chips = parsed_body["meta_chips"]

    areas_prefix, top_areas = _smart_areas_from_files(files_list, limit=5)
    file_profile = _change_profile_from_files(files_list, gpolicy)
    structural_signals = _build_structural_signals(
        files_list=files_list,
        policy=gpolicy,
        risk_signals=risk_signals,
        saved_risk_files=saved_risk_files,
        file_profile=file_profile,
        files_count=files_count,
    )

    # Reuse cached review_lens bullets, pr_summary & declared_non_goals if available (0 LLM calls!)
    focus_points: list[str] = []
    pr_summary = ""
    declared_non_goals: list[str] = []
    lens_cached = False
    try:
        cached_lens = review_store.load_review_lens(repo, pr)
        if isinstance(cached_lens, dict):
            pr_summary = str(cached_lens.get("pr_summary") or "").strip()
            declared_non_goals = [
                str(x).strip() for x in (cached_lens.get("declared_non_goals") or [])[:3] if str(x or "").strip()
            ]
            bullets = handler.format_review_lens_bullets(cached_lens)
            if bullets:
                focus_points.extend(bullets[:6])
                lens_cached = True
            elif pr_summary or declared_non_goals:
                lens_cached = True
    except Exception:  # noqa: BLE001
        pass
    if not focus_points and files_list:
        try:
            cls_meta = pr_classifier.classify_pr(
                gpolicy, repo=repo, pr_number=pr,
                title=brief_raw.get("title") or meta.get("title") or "",
                author=meta.get("author") or "",
                base_ref=brief_raw.get("baseRefName") or "",
                head_ref=brief_raw.get("headRefName") or meta.get("head_ref") or "",
                head_sha=head, raw_diff="", files_override=files_list,
                roundtrip_count=int(pr_st.get("roundtrip_count") or 0),
                open_blocking_count=open_blocking_total,
            )
            # Filter out items already surfaced cleanly in structural_signals / hotspots
            focus_points = [
                pt for pt in (cls_meta.get("focus_points") or [])
                if not str(pt).startswith(("우선 검토 파일:", "고위험 신호 감지:"))
            ][:5]
        except Exception:  # noqa: BLE001
            pass

    # Follow-up delta since previous reviewed head (0-LLM GitHub compare)
    followup = None
    compare_url = ""
    if turns > 0 or prev_head or open_blocking_rows:
        comp: dict = {}
        if prev_head and head and prev_head != head:
            try:
                comp = ghclient.compare_commits(repo, prev_head, head) or {}
            except Exception:  # noqa: BLE001
                comp = {}
            compare_url = comp.get("html_url") or f"https://github.com/{repo}/compare/{prev_head[:10]}...{head[:10]}"
        followup = {
            "turns": turns,
            "prev_head": prev_head[:10] if prev_head else "",
            "head_changed": bool(prev_head and head and prev_head != head),
            "compare_url": compare_url,
            "delta_commits_count": int(comp.get("ahead_by") or len(comp.get("commits") or [])),
            "delta_commits": list(comp.get("commits") or [])[:6],
            "delta_files_count": int(comp.get("total_files") or 0),
            "delta_additions": int(comp.get("total_additions") or 0),
            "delta_deletions": int(comp.get("total_deletions") or 0),
            "delta_files": list(comp.get("files") or [])[:8],
            "open_blocking": [
                {
                    "id": int(r["id"]),
                    "title": r["title"] or "",
                    "file": r["file"] or "",
                    "line": r["line"] or "",
                    "status": r["status"] or "",
                    "foreign": (r["comment_id"] or "") == "exists",
                }
                for r in open_blocking_rows
            ],
            "open_blocking_total": open_blocking_total,
        }

    # Empirical duration estimate
    dur = progress.estimate_triage_duration(
        timing_stats, tier, models=models, changed_lines=changed_lines,
        is_followup=turns > 0, open_blocking=open_blocking_total,
    )

    # Human pre-inspection recommendation signals
    hc_reasons: list[str] = []
    if tier == "sync":
        hc_reasons.append("Sync/릴리즈 PR (자동 승인 차단)")
    if files_count >= 30 or changed_lines >= 800:
        hc_reasons.append(f"대형 변경 ({files_count}파일, +{additions}/-{deletions})")
    if risk_signals:
        risk_ko = [_risk_signal_label(s)[0].split(" ", 1)[-1] for s in risk_signals]
        hc_reasons.append(f"민감 경로 감지 ({', '.join(risk_ko)})")
    if open_blocking_total:
        hc_reasons.append(f"이전 회차 미해결 차단 {open_blocking_total}건")
    if turns >= 3 or int(pr_st.get("roundtrip_count") or 0) >= 2:
        hc_reasons.append(f"반복 리뷰 진행 중 ({turns}회차)")

    level = "low"
    if tier == "sync" or len(hc_reasons) >= 2 or bool(open_blocking_rows) or bool(risk_signals):
        level = "high" if (tier == "sync" or len(hc_reasons) >= 2) else "medium"
    elif hc_reasons:
        level = "medium"

    pr_url = brief_raw.get("url") or meta.get("url") or f"https://github.com/{repo}/pull/{pr}"
    res = {
        "card_id": int(card["id"]),
        "head": head[:10],
        "human_check": {
            "recommended": bool(hc_reasons),
            "level": level,
            "reasons": hc_reasons,
        },
        "forecast": {
            "tier": tier,
            "short_label": ap.get("short_label") or "",
            "models": models,
            "slots": int(ap.get("slots") or len(models) or 1),
            "reason": ap.get("reason") or (f"변경 {files_count}파일 (+{additions}/-{deletions})" if files_count else ""),
            "est_sec": dur["est_sec"],
            "est_label": dur["label"],
            "est_basis": dur["basis"],
        },
        "overview": {
            "pr_summary": pr_summary,
            "meta_chips": meta_chips,
            "body_excerpt": excerpt,
            "body_full": full_body,
            "body_truncated": body_truncated,
            "commits_count": commits_count,
            "commits": commits[:10],
            "files_count": files_count,
            "additions": additions,
            "deletions": deletions,
            "areas_prefix": areas_prefix,
            "top_areas": top_areas,
            "file_profile": {
                "code_count": file_profile["code_count"],
                "code_lines": file_profile["code_lines"],
                "test_count": file_profile["test_count"],
                "test_lines": file_profile["test_lines"],
                "doc_config_count": file_profile["doc_config_count"],
                "hotspots": file_profile["hotspots"],
            },
            "risk_signals": risk_signals,
            "structural_signals": structural_signals,
            "focus_points": focus_points,
            "declared_non_goals": declared_non_goals,
            "lens_cached": lens_cached,
        },
        "followup": followup,
        "links": {
            "pr_url": pr_url,
            "files_url": f"{pr_url}/files",
            "commits_url": f"{pr_url}/commits",
            "compare_url": compare_url,
        },
        "gh_error": gh_error,
    }
    if not gh_error:
        _TRIAGE_BRIEF_CACHE[cache_key] = (time.time(), res)
    return res


def build_issues():
    """에픽별 뷰 — product-hub 이슈를 GitHub 네이티브 sub-issue 관계로 묶어 보여준다.

    읽기 전용이다. 리뷰 보드(build_board)와 섞지 않는다 — 이슈에는 head·finding·
    closure 가 없고, 섞으면 레인·사람별 뷰에 PR 이 아닌 카드가 뜬다. 상태 open 만
    싣는다: 옛 작업 기능 시절 카드(spec_blocked 등)는 폴러가 목록에서 다시 보기
    전까지 보이지 않는다."""
    with db.connect() as c:
        rows = c.execute(
            "SELECT id, repo, pr_number, payload, updated_at FROM cards"
            " WHERE kind='issue' AND status=? ORDER BY pr_number DESC",
            (poller.ISSUE_OPEN,)).fetchall()
    out = []
    for r in rows:
        meta = json.loads(r["payload"]) if r["payload"] else {}
        out.append({
            "id": r["id"], "repo": r["repo"], "pr": r["pr_number"],
            "display": meta.get("display") or f"#{r['pr_number']}",
            "title": meta.get("title", ""), "url": meta.get("url", ""),
            "assignees": meta.get("assignees") or [],
            "labels": meta.get("labels") or [],
            # 폴러가 아직 안 돈 옛 카드는 비어 있다 — 빈 값이 곧 '소속 없음'이다
            "issue_type": meta.get("issue_type", ""),
            "parent": meta.get("parent") or None,
            "sub": meta.get("sub") or {},
            "ticket_status": meta.get("ticket_status", ""),
            "ticket_board": meta.get("ticket_board", ""),
            "target_date": meta.get("target_date", ""),
            "start_date": meta.get("start_date", ""),
            "updated_at": r["updated_at"],
        })
    return out


def refresh_poll(scope: str = "review"):
    """Run the poller now (bypass the interval).

    보고 있는 뷰의 소스만 갱신한다 — 에픽별에서 누른 새로고침이 PR 폴링까지 돌면
    리뷰 카드가 예고 없이 늘어난다."""
    with db.connect() as c:
        if scope == "issues":
            before = len(db.cards_in(c, [poller.ISSUE_OPEN], kind="issue"))
            poller.poll_issues(c)
            after = len(db.cards_in(c, [poller.ISSUE_OPEN], kind="issue"))
            return {"added": max(0, after - before), "total": after}
        before = len(db.cards_in(c, ["triage"], kind="review"))
        poller.poll(c)
        try:
            feedback.sync_open_feedback(c, limit=10)
        except Exception:  # noqa: BLE001 - best-effort live feedback sync
            pass
        db.set_meta(c, "last_poll", str(time.time()))
    try:
        tick.run_fast_once(include_poll=False, include_monitor=True, include_health=False, blocking=False)
    except Exception:  # noqa: BLE001
        LOG.exception("refresh_poll fast loop failed")
    with db.connect() as c:
        after = len(db.cards_in(c, ["triage"], kind="review"))
    return {"added": max(0, after - before), "total": after}


def _host_allowed(client_ip_obj, host: str) -> bool:
    """Validate Host header to block DNS rebinding on local mutation endpoints."""
    if not isinstance(host, str) or not host.strip():
        return False
    try:
        parsed = urlparse(f"http://{host.strip()}")
    except ValueError:
        return False
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False
    allowed = {"127.0.0.1", "localhost", "::1"}
    cfg_host = str(CFG.get("dashboard_host") or "").strip().lower()
    if cfg_host and cfg_host not in ("0.0.0.0", "::", "*"):
        allowed.add(cfg_host)
    for extra in CFG.get("dashboard_allowed_hosts") or ():
        if isinstance(extra, str) and extra.strip():
            allowed.add(extra.strip().lower())
    if hostname in allowed:
        return True
    try:
        host_ip = ipaddress.ip_address(hostname)
        if getattr(host_ip, "ipv4_mapped", None):
            host_ip = host_ip.ipv4_mapped
        return host_ip.is_loopback if client_ip_obj.is_loopback else any(host_ip in net for net in WRITE_NETWORKS)
    except ValueError:
        pass
    # Loopback clients must never accept arbitrary external domains (DNS rebinding).
    if client_ip_obj.is_loopback:
        return False
    # Explicit LAN clients may use dotless LAN hostnames or mDNS `.local`.
    return "." not in hostname or hostname.endswith(".local")


def _api_host_allowed(client_ip: str, origin: str, host: str) -> bool:
    """Block DNS rebinding and cross-origin reads across all GET /api/* routes."""
    try:
        ip = ipaddress.ip_address(client_ip)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
    except ValueError:
        return False
    if host and not _host_allowed(ip, host):
        return False
    return not origin or (bool(host) and urlparse(origin).netloc == host)


def mutation_allowed(client_ip: str, action_header: str, origin: str, host: str) -> bool:
    """Writes are local-operator only; Host allowlist + custom header block CSRF/DNS rebinding."""
    try:
        ip = ipaddress.ip_address(client_ip)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
    except ValueError:
        return False
    if not any(ip in network for network in WRITE_NETWORKS) or action_header != "1":
        return False
    if host and not _host_allowed(ip, host):
        return False
    return not origin or (bool(host) and urlparse(origin).netloc == host)


def build_mentions():
    with db.connect() as c:
        rows = db.list_mentions(c)
        return [{
            "id": r["id"],
            "channel": r["channel_name"] or r["channel_id"],
            "user": r["user_name"] or r["user_id"],
            "text": r["text"], "ts": r["ts"],
            "permalink": r["permalink"], "status": r["status"],
        } for r in rows]


def _feedback_row(r, include_private=False):
    reactions = json.loads(r["reactions"]) if r["reactions"] else {}
    replies = json.loads(r["author_replies"]) if r["author_replies"] else []
    outcome = json.loads(r["outcome"]) if r["outcome"] else {}
    payload = json.loads(r["payload"]) if r["payload"] else {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    up = int(reactions.get("+1") or 0)
    down = int(reactions.get("-1") or 0)
    confused = int(reactions.get("confused") or 0)
    raw_af = outcome.get("agent_feedback") if isinstance(outcome.get("agent_feedback"), list) else []
    agent_fb = [
        {
            "rule": str(x.get("rule") or ""),
            "verdict": str(x.get("verdict") or ""),
            "reason": str(x.get("reason") or ""),
            "url": str(x.get("url") or ""),
        }
        for x in raw_af if isinstance(x, dict) and x.get("rule") and x.get("verdict")
    ]
    effective = sum(1 for x in agent_fb if x["verdict"] == "effective")
    excessive = sum(1 for x in agent_fb if x["verdict"] == "excessive")
    has_feedback = bool(up or down or confused or replies or effective or excessive)
    acknowledged = bool(outcome.get("acknowledged"))
    out = {
        "id": r["id"], "repo": r["repo"], "pr": r["pr_number"],
        "card_id": r["card_id"], "profile": r["profile_type"],
        "snapshot_type": r["snapshot_type"], "status": r["status"] or "archived",
        "title": payload.get("title", ""), "comment_url": r["comment_url"],
        "created_at": r["created_at"],
        "reactions": {
            "+1": up,
            "-1": down,
            "confused": confused,
            "total_count": int(reactions.get("total_count") or 0),
        },
        "up": up,
        "down": down,
        "confused": confused,
        "replies": len(replies),
        "effective": effective,
        "excessive": excessive,
        "agent_feedback": agent_fb,
        "has_feedback": has_feedback,
        "acknowledged": acknowledged,
        "unread": bool(has_feedback and not acknowledged),
        "needs_inspection": bool(down or confused or replies or excessive),
    }
    if include_private:
        out["author_replies"] = [
            {k: reply.get(k, "") for k in ("id", "url", "created_at")}
            for reply in replies
        ]
        out["outcome"] = outcome
    return out


def _feedback_filters(params):
    where, vals = [], []
    def first(name, default=""):
        return (params.get(name) or [default])[0]
    for col, name in (("s.repo", "repo"), ("s.profile_type", "profile"), ("s.snapshot_type", "snapshot_type")):
        val = first(name).strip()
        if val:
            where.append(f"{col}=?")
            vals.append(val)
    pr = first("pr").strip()
    if pr:
        where.append("s.pr_number=?")
        vals.append(int(pr))
    card_id = first("card_id").strip()
    if card_id:
        where.append("s.card_id=?")
        vals.append(int(card_id))
    needs = first("needs_inspection").strip().lower()
    if needs in ("1", "true", "yes"):
        where.append("(json_extract(s.reactions, '$.\"-1\"') > 0 OR json_extract(s.reactions, '$.confused') > 0 OR json_array_length(s.author_replies) > 0)")
    limit = max(1, min(int(first("limit", "25") or 25), 500))
    return where, vals, limit


def build_feedback(params=None, include_private=False):
    params = params or {}
    where, vals, limit = _feedback_filters(params)
    clause = "WHERE " + " AND ".join(where) if where else ""
    with db.connect() as c:
        rows = c.execute(
            f"""SELECT s.*, c.payload, c.status
               FROM review_feedback_snapshots s
               LEFT JOIN cards c ON c.id=s.card_id
               {clause}
               ORDER BY s.created_at DESC, s.id DESC
               LIMIT ?""",
            (*vals, limit * 2),
        ).fetchall()
        out = []
        seen = set()
        for r in rows:
            dedupe_key = (r["card_id"], r["comment_id"])
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            out.append(_feedback_row(r, include_private=include_private))
            if len(out) >= limit:
                break
        return out


def do_feedback_action(action, snapshot_id):
    """Operator ack/unack (read state) for a feedback snapshot."""
    if action not in ("ack", "unack"):
        return False
    with db.connect() as c:
        row = c.execute(
            "SELECT id, outcome FROM review_feedback_snapshots WHERE id=?",
            (int(snapshot_id),),
        ).fetchone()
        if not row:
            return False
        try:
            outcome = json.loads(row["outcome"] or "{}") if row["outcome"] else {}
            if not isinstance(outcome, dict):
                outcome = {}
        except ValueError:
            outcome = {}
        if action == "ack":
            outcome["acknowledged"] = True
            outcome["ack_at"] = db.now()
        else:
            outcome.pop("acknowledged", None)
            outcome.pop("ack_at", None)
        c.execute(
            "UPDATE review_feedback_snapshots SET outcome=? WHERE id=?",
            (json.dumps(outcome, ensure_ascii=False), int(snapshot_id)),
        )
    return True


def build_feedback_detail(snapshot_id):
    with db.connect() as c:
        row = c.execute(
            """SELECT s.*, c.payload, c.status
               FROM review_feedback_snapshots s
               LEFT JOIN cards c ON c.id=s.card_id
               WHERE s.id=?""",
            (int(snapshot_id),),
        ).fetchone()
        return _feedback_row(row, include_private=True) if row else None


def build_feedback_csv(params=None):
    rows = build_feedback(params or {}, include_private=False)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=[
        "id", "repo", "pr", "card_id", "profile", "snapshot_type", "status",
        "title", "comment_url", "created_at", "up", "down", "confused",
        "replies", "needs_inspection",
    ])
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _csv_cell(row.get(k, "")) for k in writer.fieldnames})
    return out.getvalue()


def _csv_cell(value):
    if not isinstance(value, str):
        return value
    stripped = value.lstrip(" \t\r\n")
    if stripped[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


_DEF_ISSUE_URL_RE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/(\d+)"
)
_DEF_REPO_NUM_RE = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")
_DEF_HASH_NUM_RE = re.compile(r"(?<![A-Za-z0-9_/#])#(\d+)\b")
_DEF_DUE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def _extract_issue_ref_and_url(repo: str, *texts: str) -> tuple[str, str]:
    """Extract canonical follow-up issue reference label and GitHub URL from text sources."""
    for txt in texts:
        s = str(txt or "").strip()
        if not s:
            continue
        m_url = _DEF_ISSUE_URL_RE.search(s)
        if m_url:
            slug, kind, num = m_url.group(1), m_url.group(2), m_url.group(3)
            return f"{slug}#{num}", m_url.group(0)
        m_repo = _DEF_REPO_NUM_RE.search(s)
        if m_repo:
            slug, num = m_repo.group(1), m_repo.group(2)
            return f"{slug}#{num}", f"https://github.com/{slug}/issues/{num}"
        m_num = _DEF_HASH_NUM_RE.search(s)
        if m_num and repo and "/" in repo:
            num = m_num.group(1)
            return f"#{num}", f"https://github.com/{repo}/issues/{num}"
    return "", ""


def build_deferred(params=None) -> dict:
    """📌 후속 이관 추적 뷰 — `deferred`/`defer_pending` 지적의 수·유형·이슈 연결·기한 현황을 집계한다."""
    params = params or {}
    repo_filter = (
        params.get("repo", [""])[0] if isinstance(params.get("repo"), list) else (params.get("repo") or "")
    ).strip()
    today_str = datetime.datetime.now().astimezone().strftime("%Y-%m-%d")

    with db.connect() as c:
        where = "f.status IN ('deferred', 'defer_pending')"
        args: list = []
        if repo_filter and repo_filter != "all":
            where += " AND f.repo=?"
            args.append(repo_filter)
        rows = c.execute(
            f"""SELECT f.id, f.repo, f.pr_number, f.card_id, f.title, f.file, f.line,
                       f.severity, f.blocking_level, f.status, f.decision_kind,
                       f.decision_evidence, f.decision_follow_up, f.comment_id, f.updated_at
                FROM findings f
                WHERE {where}
                ORDER BY f.updated_at DESC, f.id DESC""",
            args,
        ).fetchall()

        fids = [int(r["id"]) for r in rows]
        disp_by_fid: dict[int, dict] = {}
        if fids:
            try:
                placeholders = ",".join("?" for _ in fids)
                for dr in c.execute(
                    f"""SELECT finding_id, disposition, defect_status, reason,
                               follow_up_ref, follow_up_due, decided_by_login, created_at
                        FROM pr_finding_dispositions
                        WHERE finding_id IN ({placeholders}) AND disposition='accept_defer'
                        ORDER BY id DESC""",
                    fids,
                ).fetchall():
                    disp_by_fid.setdefault(int(dr["finding_id"]), dict(dr))
            except sqlite3.OperationalError:
                disp_by_fid = {}

        card_cache: dict[tuple[str, int], dict] = {}
        repo_prs = {(r["repo"], int(r["pr_number"])) for r in rows}
        for rp, pn in repo_prs:
            cr = c.execute(
                """SELECT id, status, payload FROM cards
                   WHERE repo=? AND pr_number=? AND kind='review'
                   ORDER BY id DESC LIMIT 1""",
                (rp, pn),
            ).fetchone()
            meta = {}
            if cr and cr["payload"]:
                try:
                    meta = json.loads(cr["payload"]) or {}
                except ValueError:
                    meta = {}
            card_cache[(rp, pn)] = {
                "card_id": int(cr["id"]) if cr else None,
                "card_status": (cr["status"] or "") if cr else "",
                "pr_title": str(meta.get("title") or ""),
                "pr_url": str(meta.get("url") or f"https://github.com/{rp}/pull/{pn}"),
                "author": str(meta.get("author") or ""),
            }

    items: list[dict] = []
    repo_counts: dict[str, int] = {}
    author_counts: dict[str, int] = {}
    confirmed_cnt = pending_cnt = blk_cnt = nb_cnt = with_issue_cnt = with_due_cnt = overdue_cnt = 0

    for r in rows:
        fid = int(r["id"])
        repo = r["repo"]
        pr = int(r["pr_number"])
        disp = disp_by_fid.get(fid) or {}
        cinfo = card_cache.get((repo, pr)) or {}

        raw_bl = str(r["blocking_level"] or "").strip()
        bl = raw_bl if raw_bl in ("non_blocking", "nit") else "blocking"
        is_confirmed = r["status"] == "deferred"

        explicit_ref = str(disp.get("follow_up_ref") or "").strip()
        dfu_text = str(r["decision_follow_up"] or "").strip()
        ev_text = str(r["decision_evidence"] or "").strip()
        reason_text = str(disp.get("reason") or "").strip()

        fu_ref, fu_url = _extract_issue_ref_and_url(repo, explicit_ref, dfu_text, ev_text)
        if not fu_ref and explicit_ref and not explicit_ref.startswith("운영자 메모:"):
            fu_ref = explicit_ref
        elif not fu_ref and dfu_text and not dfu_text.startswith(("운영자 메모:", "기한:")):
            fu_ref = dfu_text

        fu_due = str(disp.get("follow_up_due") or "").strip()
        if not fu_due and "기한:" in dfu_text:
            m_due = re.search(r"기한:\s*([^)\n]+)", dfu_text)
            if m_due:
                fu_due = m_due.group(1).strip()

        has_issue = bool(fu_url or (fu_ref and not fu_ref.startswith("운영자 메모:")))
        overdue = False
        if fu_due:
            m_d = _DEF_DUE_DATE_RE.match(fu_due)
            if m_d and m_d.group(1) < today_str:
                overdue = True

        confirmed_cnt += 1 if is_confirmed else 0
        pending_cnt += 0 if is_confirmed else 1
        blk_cnt += 1 if bl == "blocking" else 0
        nb_cnt += 0 if bl == "blocking" else 1
        with_issue_cnt += 1 if has_issue else 0
        with_due_cnt += 1 if fu_due else 0
        overdue_cnt += 1 if overdue else 0
        repo_counts[repo] = repo_counts.get(repo, 0) + 1
        auth_k = cinfo.get("author") or "(unknown)"
        author_counts[auth_k] = author_counts.get(auth_k, 0) + 1

        summary_note = reason_text or ev_text
        if len(summary_note) > 220:
            summary_note = summary_note[:217].rstrip() + "…"

        items.append({
            "id": fid,
            "repo": repo,
            "pr": pr,
            "card_id": cinfo.get("card_id"),
            "card_status": cinfo.get("card_status") or "",
            "pr_title": cinfo.get("pr_title") or "",
            "pr_url": cinfo.get("pr_url") or f"https://github.com/{repo}/pull/{pr}",
            "author": cinfo.get("author") or "",
            "title": r["title"] or "",
            "file": r["file"] or "",
            "line": r["line"] or "",
            "severity": r["severity"] or "",
            "blocking_level": bl,
            "status": r["status"],
            "is_foreign": (r["comment_id"] or "") == "exists",
            "follow_up_ref": fu_ref,
            "follow_up_url": fu_url,
            "has_issue_ref": has_issue,
            "follow_up_due": fu_due,
            "overdue": overdue,
            "note": summary_note,
            "decided_by": disp.get("decided_by_login") or "",
            "updated_at": float(r["updated_at"] or 0),
        })

    return {
        "summary": {
            "total": len(items),
            "confirmed_deferred": confirmed_cnt,
            "pending_deferred": pending_cnt,
            "blocking_count": blk_cnt,
            "non_blocking_count": nb_cnt,
            "with_issue_ref": with_issue_cnt,
            "missing_issue_ref": len(items) - with_issue_cnt,
            "with_due": with_due_cnt,
            "overdue_count": overdue_cnt,
            "by_repo": [{"repo": k, "count": v} for k, v in sorted(repo_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
            "by_author": [{"author": k, "count": v} for k, v in sorted(author_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
        },
        "items": items,
    }


def build_recap():
    """🗂 세션 요약 뷰 — 최근 7일. 날마다 묶음 · 잡무 · 복사용 텍스트."""
    with db.connect() as c:
        rows = recap.recent(c, days=7)
        settings = recap.settings(c)
        used = recap.engine_opts(c)
    days = []
    for r in rows:
        v = recap.view(r)
        v["text"] = recap.recap_text(v)
        days.append(v)
    # engine: 실제로 돌 엔진 · 모델 라벨(고른 엔진을 못 쓰면 대신 도는 엔진), engine_used: 그 엔진
    return {"enabled": settings["enabled"], "settings": settings, "slots": recap.slots(),
            "lead": recap.lead_minutes(), "weekdays_only": recap.weekdays_only(),
            "engine": recap.engine_label(opts=used), "engine_used": used[0],
            "today": datetime.date.today().isoformat(), "days": days}


def do_recap(data):
    if data.get("action") == "settings":
        # 저장 — 켜기는 다음 분의 launchd 잡부터, 엔진 · 모델은 다음에 만드는 요약부터 적용된다
        with db.connect() as c:
            before = recap.settings(c)
            saved = recap.save_settings(c, {k: data.get(k) for k in ("enabled", "engine", *engines.ENGINES)})
            if saved is None:
                return False
            db.log_event(c, "operator_recap_settings", None, {"from": before, "to": saved})
        return True
    if data.get("action") != "generate":
        return False
    day = str(data.get("day") or datetime.date.today().isoformat())
    if not recap.DAY_RE.fullmatch(day) or day > datetime.date.today().isoformat():
        return False
    # 별도 프로세스로 — codex 가 수십 초 걸린다. 이미 돌고 있으면 그쪽 lock 에 막혀 바로 끝난다.
    try:
        subprocess.Popen([os.sys.executable, "-m", "src.recap", "--now", day],
                         cwd=config.HERMES_HOME, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def do_mention_action(action, mention_id):
    if action not in ("read", "archive"):
        return False
    with db.connect() as c:
        if not c.execute("SELECT 1 FROM mentions WHERE id=?", (mention_id,)).fetchone():
            return False
        db.set_mention_status(c, mention_id, "read" if action == "read" else "archived")
    return True


def build_ui_settings() -> dict:
    """대시보드 외관 설정(테마 · 액센트 · 밀도 · 폰트 · 사이드바) — DB meta 저장소."""
    try:
        with db.connect() as c:
            raw = db.get_meta(c, ui.UI_SETTINGS_KEY)
        parsed = json.loads(raw) if raw else None
    except (OSError, ValueError, TypeError):
        parsed = None
    return ui.normalize_ui_settings(parsed)


def do_ui_settings(data):
    """대시보드 외관 설정 저장 — 부분 패치를 기존 설정과 병합해 검증 후 meta 에 기록."""
    if not isinstance(data, dict):
        return None
    with db.connect() as c:
        raw = db.get_meta(c, ui.UI_SETTINGS_KEY)
        try:
            current = json.loads(raw) if raw else None
        except (ValueError, TypeError):
            current = None
        saved = ui.normalize_ui_settings(data, base=current, stamp=True)
        db.set_meta(c, ui.UI_SETTINGS_KEY, json.dumps(saved, ensure_ascii=False))
    return saved


def _json_for_script(obj) -> str:
    return (json.dumps(obj, ensure_ascii=False)
            .replace("</", r"<\/")
            .replace("\u2028", r"\u2028")
            .replace("\u2029", r"\u2029"))


HTML = ui.build_html()
# 화면 코드(HTML/JS) 버전 — 모든 응답 헤더에 싣는다. 열려 있던 창은 5초 폴링 때 자기 버전과 비교해
# 다르면 스스로 새로 고친다. update.sh 가 데몬을 다시 띄워도 창은 옛 화면을 그대로 쓰고 있었다.
def _compute_ui_version() -> str:
    h = hashlib.sha1(HTML.encode())
    for url_path in sorted(guideline_api.STATIC_FILES):
        asset = guideline_api.read_static_asset(url_path)
        if asset is not None:
            h.update(b"\x00")
            h.update(url_path.encode())
            h.update(b"\x00")
            h.update(asset[0])
    return h.hexdigest()[:12]


UI_VERSION = _compute_ui_version()


_DIAGNOSTIC_ACTIONS = {
    "/api/diagnostic/start": "start",
    "/api/diagnostic/cancel": "cancel",
    "/api/diagnostic/post": "post",
    "/api/diagnostic/reconcile": "reconcile",
}

_DIGEST_ACTIONS = {
    "/api/comment-digest/start": "start",
    "/api/comment-digest/cancel": "cancel",
}


def _digest_post_kwargs(action, data):
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    if action == "start":
        engine = data.get("engine", "")
        force = data.get("force", False)
        if not isinstance(engine, str) or (engine and engine not in engines.ENGINES) or type(force) is not bool:
            raise ValueError("invalid engine or force setting")
        return {"card_id": _diagnostic_id(data.get("card_id")), "engine": engine, "force": force}
    return {"digest_id": _diagnostic_id(data.get("digest_id"))}


def _diagnostic_id(value):
    if type(value) is not int or not (0 < value < 2**63):
        raise ValueError("invalid id")
    return value


def _diagnostic_post_kwargs(action, data):
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    if action == "start":
        engine = data.get("engine", "")
        advanced = data.get("use_advanced", True)
        if not isinstance(engine, str) or (engine and engine not in engines.ENGINES) or type(advanced) is not bool:
            raise ValueError("invalid engine or advanced setting")
        return {"card_id": _diagnostic_id(data.get("card_id")), "engine": engine, "use_advanced": advanced}
    kwargs = {"diag_id": _diagnostic_id(data.get("diagnostic_id"))}
    if action == "post":
        body = data.get("comment_body")
        head = data.get("confirmed_remote_head", "")
        force = data.get("force_publish_dryrun", False)
        if not isinstance(body, str) or not isinstance(head, str) or len(head) > 64 or type(force) is not bool:
            raise ValueError("invalid post data")
        kwargs.update(comment_body=body, confirmed_remote_head=head, force_publish_dryrun=force)
    return kwargs


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Lookout-UI", UI_VERSION)
        if ctype.startswith("text/html") or ctype.startswith("text/css") or ctype.startswith("application/javascript"):
            self.send_header("Cache-Control", "no-store")   # 새로 고칠 때 옛 화면이 캐시에서 나오지 않게
        try:
            self.end_headers()
            self.wfile.write(body.encode() if isinstance(body, str) else body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        if path.startswith("/api/"):
            if not _api_host_allowed(self.client_address[0], self.headers.get("Origin", ""),
                                     self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
        if path == "/" or path.startswith("/index"):
            html = (HTML.replace("__LANES__", _json_for_script(LANES))
                    .replace("__UI_SETTINGS__", _json_for_script(build_ui_settings()))
                    .replace("__UI_VERSION__", UI_VERSION)
                    .replace("__FEEDBACK_PROMPT__", _json_for_script(feedback.AGENT_FEEDBACK_PROMPT)))
            self._send(200, html, "text/html; charset=utf-8")
        elif path == "/api/board":
            self._send(200, json.dumps(build_board(), ensure_ascii=False))
        elif path == "/api/diagnostic":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            try:
                keys = [key for key in ("id", "card_id") if key in params]
                if len(keys) != 1 or len(params[keys[0]]) != 1:
                    raise ValueError("expected id or card_id")
                key = keys[0]
                value = _diagnostic_id(int(params[key][0]))
            except ValueError:
                self._send(400, '{"ok":false,"error":"invalid_request"}')
                return
            with db.connect() as c:
                item = diagnostic.lookup(c, **{("diag_id" if key == "id" else key): value})
            self._send(item.pop("http_status", 200), json.dumps(item, ensure_ascii=False))
        elif path == "/api/comment-digest":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            try:
                keys_q = [k for k in ("id", "card_id") if k in params]
                if len(keys_q) != 1 or len(params[keys_q[0]]) != 1:
                    raise ValueError("expected id or card_id")
                k0 = keys_q[0]
                v0 = _diagnostic_id(int(params[k0][0]))
            except ValueError:
                self._send(400, '{"ok":false,"error":"invalid_request"}')
                return
            with db.connect() as c:
                item = comment_digest.lookup(c, **{("digest_id" if k0 == "id" else k0): v0})
            self._send(item.pop("http_status", 200), json.dumps(item, ensure_ascii=False))
        elif path == "/api/relax":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            repo_q = (params.get("repo") or [""])[0]
            try:
                pr_q = int((params.get("pr") or ["0"])[0])
            except ValueError:
                self._send(400, '{"ok":false,"reason":"invalid_pr"}')
                return
            if not repo_q or pr_q <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                relax_review.recover_orphans(c)
                relax_infer.recover_orphans(c)
                finding_review.recover_orphans(c)
                card_ok, _why = relax.resolve_commented_card(c, repo_q, pr_q)
                latest_card = c.execute(
                    "SELECT head_sha FROM cards WHERE repo=? AND pr_number=? AND kind='review' ORDER BY id DESC LIMIT 1",
                    (repo_q, pr_q),
                ).fetchone()
                cur_head = (latest_card["head_sha"] or "") if latest_card else ""
                reqs = relax.list_pr_relax_requests(c, repo_q, pr_q)
                rev_map = {int(r["id"]): int(r.get("revision") or 1) for r in reqs}
                rv_map = relax_review.latest_reviews_by_request_ids(
                    c, [int(r["id"]) for r in reqs], current_head=cur_head, revisions_by_id=rev_map
                )
                for r_item in reqs:
                    r_item["latest_review"] = rv_map.get(int(r_item["id"]))
                open_blk_fids = [
                    int(row["id"])
                    for row in c.execute(
                        """SELECT id FROM findings
                           WHERE repo=? AND pr_number=?
                             AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
                             AND (blocking_level IS NULL OR blocking_level='' OR blocking_level='blocking')""",
                        (repo_q, pr_q),
                    ).fetchall()
                ]
                fr_map = finding_review.latest_reviews_by_finding_ids(c, open_blk_fids, current_head=cur_head)
                payload = {
                    "ok": True,
                    "summary": relax.pr_relax_summary(c, repo_q, pr_q),
                    "requests": reqs,
                    "inferred_sources": relax_infer.list_sources(c, repo_q, pr_q),
                    "can_decide_finding": card_ok is not None,
                    "finding_reviews": {str(k): v for k, v in fr_map.items()},
                }
            self._send(200, json.dumps(payload, ensure_ascii=False))
        elif path == "/api/relax/template":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            try:
                cid = int((params.get("card_id") or ["0"])[0])
            except ValueError:
                self._send(400, '{"ok":false,"reason":"invalid_card_id"}')
                return
            scope = (params.get("scope") or ["pr"])[0]
            action = (params.get("action") or ["converge_only"])[0]
            if scope not in relax.VALID_SCOPES or action not in relax.VALID_ACTIONS_BY_SCOPE[scope]:
                self._send(400, '{"ok":false,"reason":"invalid_scope_or_action"}')
                return
            diag_url = (params.get("diag_url") or [""])[0]
            fid_raw = (params.get("finding_id") or [""])[0]
            with db.connect() as c:
                card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
                if not card:
                    self._send(404, '{"ok":false,"reason":"card_not_found"}')
                    return
                f_dict = None
                if fid_raw.isdigit():
                    fr = c.execute("SELECT * FROM findings WHERE id=?", (int(fid_raw),)).fetchone()
                    if fr:
                        f_dict = dict(fr)
                tpl = relax.build_author_request_template(
                    c, card, scope=scope, action=action, finding=f_dict, diag_url=diag_url,
                )
            self._send(200, json.dumps({"ok": True, "template": tpl}, ensure_ascii=False))
        elif path == "/api/triage-brief":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            try:
                cid = int((params.get("card_id") or ["0"])[0])
                force = (params.get("refresh") or ["0"])[0] in ("1", "true")
                brief = build_triage_brief(cid, force_refresh=force)
            except ValueError:
                brief = None
            self._send(200 if brief else 404, json.dumps(brief or {}, ensure_ascii=False))
        elif path == "/api/comment-body":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            repo_q = (params.get("repo") or [""])[0]
            url_q = (params.get("url") or [""])[0]
            self._send(200, json.dumps(fetch_comment_body(repo_q, url_q), ensure_ascii=False))
        elif path == "/api/issues":
            self._send(200, json.dumps(build_issues(), ensure_ascii=False))
        elif path == "/api/authors":
            self._send(200, json.dumps(build_authors(), ensure_ascii=False))
        elif path == "/api/mentions":
            self._send(200, json.dumps(build_mentions(), ensure_ascii=False))
        elif path == "/api/feedback":
            try:
                body = json.dumps(build_feedback(params), ensure_ascii=False)
            except ValueError:
                self._send(400, "{}")
                return
            self._send(200, body)
        elif path == "/api/deferred":
            self._send(200, json.dumps(build_deferred(params), ensure_ascii=False))
        elif path == "/api/feedback/export.csv":
            try:
                body = build_feedback_csv(params)
            except ValueError:
                self._send(400, "{}")
                return
            self._send(200, body, "text/csv; charset=utf-8")
        elif path.startswith("/api/feedback/"):
            try:
                item = build_feedback_detail(path.rsplit("/", 1)[-1])
            except ValueError:
                item = None
            self._send(200 if item else 404, json.dumps(item or {}, ensure_ascii=False))
        elif path == "/api/engines":
            self._send(200, json.dumps(engines.availability(), ensure_ascii=False))
        elif path == "/api/review-defaults":
            self._send(200, json.dumps(build_review_defaults(), ensure_ascii=False))
        elif path == "/api/settings":
            self._send(200, json.dumps(build_settings(), ensure_ascii=False))
        elif path == "/api/ui-settings":
            self._send(200, json.dumps(build_ui_settings(), ensure_ascii=False))
        elif path == "/api/recap":
            self._send(200, json.dumps(build_recap(), ensure_ascii=False))
        elif path.startswith("/static/"):
            asset = guideline_api.read_static_asset(path)
            if asset is None:
                self._send(404, "{}")
            else:
                self._send(200, asset[0], asset[1])
        elif path in ("/api/model-catalog", "/api/guidelines", "/api/guidelines/file", "/api/guidelines/test"):
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            if path == "/api/model-catalog":
                self._send(200, json.dumps(guideline_api.get_model_catalog(), ensure_ascii=False))
            elif path == "/api/guidelines":
                self._send(200, json.dumps(guideline_api.get_guidelines_overview(), ensure_ascii=False))
            elif path == "/api/guidelines/file":
                code, payload = guideline_api.get_guideline_file((params.get("path") or [""])[0])
                self._send(code, json.dumps(payload, ensure_ascii=False))
            else:
                run_id = (params.get("run_id") or [None])[0]
                code, payload = guideline_api.get_guideline_test(run_id)
                self._send(code, json.dumps(payload, ensure_ascii=False))
        else:
            self._send(404, "{}")

    def do_POST(self):
        if not mutation_allowed(
                self.client_address[0], self.headers.get("X-Lookout-Action", ""),
                self.headers.get("Origin", ""), self.headers.get("Host", "")):
            self._send(403, '{"ok":false}')
            return
        diagnostic_action = _DIAGNOSTIC_ACTIONS.get(self.path)
        if diagnostic_action:
            self._do_diagnostic_post(diagnostic_action)
            return
        digest_action = _DIGEST_ACTIONS.get(self.path)
        if digest_action:
            self._do_digest_post(digest_action)
            return
        if self.path in ("/api/relax/review-start", "/api/relax/review-cancel"):
            self._do_relax_review_post("start" if self.path.endswith("start") else "cancel")
            return
        if self.path in ("/api/finding-review/start", "/api/finding-review/cancel"):
            self._do_finding_review_post("start" if self.path.endswith("start") else "cancel")
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            self._send(400, '{"ok":false,"error":"invalid_content_length"}')
            return
        if n < 0:
            self._send(400, '{"ok":false,"error":"invalid_content_length"}')
            return
        if n > guideline_api.MAX_POST_BYTES:
            self._send(413, '{"ok":false,"error":"payload_too_large"}')
            return
        try:
            data = json.loads(self.rfile.read(n) or "{}")
        except ValueError:
            self._send(400, '{"ok":false,"error":"invalid_json"}')
            return
        if self.path == "/api/model-catalog":
            code, payload = guideline_api.post_model_catalog(data)
            self._send(code, json.dumps(payload, ensure_ascii=False))
            return
        if self.path == "/api/guidelines/file":
            code, payload = guideline_api.post_guideline_file(data)
            self._send(code, json.dumps(payload, ensure_ascii=False))
            return
        if self.path == "/api/guidelines/preview":
            code, payload = guideline_api.post_guideline_preview(data)
            self._send(code, json.dumps(payload, ensure_ascii=False))
            return
        if self.path == "/api/guidelines/test/start":
            code, payload = guideline_api.post_guideline_test_start(data)
            self._send(code, json.dumps(payload, ensure_ascii=False))
            return
        if self.path == "/api/guidelines/test/cancel":
            code, payload = guideline_api.post_guideline_test_cancel(data)
            self._send(code, json.dumps(payload, ensure_ascii=False))
            return
        if self.path == "/api/refresh":
            self._send(200, json.dumps(refresh_poll(data.get("scope", "review"))))
            return
        if self.path == "/api/action":
            if data.get("action") in ("review_comment", "review_approve", "review_check", "review_reset"):
                self._send(200, json.dumps(submit_review(data), ensure_ascii=False))
                return
            self._send(200, json.dumps(do_action_detail(
                data.get("action"), int(data.get("card_id", 0)), data.get("engine"),
                model_tier=data.get("model_tier"), digest_id=data.get("digest_id"),
                approve_note=data.get("approve_note")), ensure_ascii=False))
            return
        elif self.path == "/api/finding-action":
            self._send(200, json.dumps(_finding_action_from_post(data)))
            return
        elif self.path == "/api/mention-action":
            ok = do_mention_action(data.get("action"), int(data.get("mention_id", 0)))
        elif self.path == "/api/feedback-action":
            ok = do_feedback_action(data.get("action"), int(data.get("snapshot_id", 0)))
        elif self.path == "/api/author-setting":
            ok = do_author_setting(data.get("login"), data.get("auto_review"))
        elif self.path == "/api/review-defaults":
            try:
                ok = do_review_defaults(data)
            except (DatabaseBusy, sqlite3.OperationalError):
                self._send(503, json.dumps({"ok": False, "error": "database_locked", "retryable": True}))
                return
        elif self.path == "/api/settings":
            ok = do_settings(data)
            self._send(200 if ok else 400, json.dumps({"ok": ok, **(build_settings() if ok else {"error": "invalid_request"})}, ensure_ascii=False))
            return
        elif self.path == "/api/ui-settings":
            saved = do_ui_settings(data)
            if saved is None:
                self._send(400, '{"ok":false}')
                return
            self._send(200, json.dumps({"ok": True, "settings": saved}, ensure_ascii=False))
            return
        elif self.path == "/api/recap":
            ok = do_recap(data)
        elif self.path == "/api/relax/sync":
            try:
                repo_q = str(data.get("repo") or "")
                pr_q = int(data.get("pr") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            if not repo_q or pr_q <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            try:
                with db.connect() as c:
                    res = relax.sync_pr_relax_requests(c, repo_q, pr_q)
                    relax_infer.dispatch_queued(c)
                self._send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
            except Exception as exc:  # noqa: BLE001
                self._send(200, json.dumps({"ok": False, "reason": str(exc)[:200]}, ensure_ascii=False))
            return
        elif self.path == "/api/relax/decision":
            try:
                req_id = int(data.get("request_id") or 0)
                fid_raw = data.get("finding_id")
                fid_val = int(fid_raw) if fid_raw not in (None, "") else None
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax.apply_manual_decision(
                    c,
                    req_id,
                    decision=str(data.get("decision") or ""),
                    applied_action=(str(data["applied_action"]) if data.get("applied_action") else None),
                    finding_id=fid_val,
                    note=str(data.get("note") or ""),
                    follow_up_ref=str(data.get("follow_up_ref") or ""),
                    follow_up_due=str(data.get("follow_up_due") or ""),
                )
            if res.get("transitioned"):
                _kick_fast_stages()
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/reinterpret":
            try:
                repo_q = str(data.get("repo") or "")
                pr_q = int(data.get("pr") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            if not repo_q or pr_q <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            try:
                with db.connect() as c:
                    res = relax_infer.reinterpret_pr(c, repo_q, pr_q)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "reason": str(exc)[:200]}
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/promote":
            try:
                req_id = int(data.get("request_id") or 0)
            except (ValueError, TypeError):
                req_id = 0
            if req_id <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax_infer.promote_low_confidence(c, req_id)
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/source-ignore":
            try:
                src_id = int(data.get("source_id") or 0)
            except (ValueError, TypeError):
                src_id = 0
            if src_id <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax_infer.ignore_source(c, src_id)
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/source-restore":
            try:
                src_id = int(data.get("source_id") or 0)
            except (ValueError, TypeError):
                src_id = 0
            if src_id <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax_infer.restore_source(c, src_id)
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/batch-decision":
            decisions = data.get("decisions")
            try:
                src_id = int(data.get("source_id") or 0)
            except (ValueError, TypeError):
                src_id = 0
            if src_id <= 0 or not isinstance(decisions, list) or not decisions or len(decisions) > 20 \
                    or not all(isinstance(d, dict) for d in decisions):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            clean = [{
                "request_id": d.get("request_id"),
                "decision": str(d.get("decision") or ""),
                "applied_action": (str(d["applied_action"]) if d.get("applied_action") else None),
                "note": str(d.get("note") or ""),
                "follow_up_ref": str(d.get("follow_up_ref") or ""),
                "follow_up_due": str(d.get("follow_up_due") or ""),
            } for d in decisions]
            with db.connect() as c:
                res = relax_infer.decide(c, clean, source_id=src_id)
            if res.get("transitioned"):
                _kick_fast_stages()
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path in ("/api/relax/source-reply-publish", "/api/relax/source-reply-reconcile"):
            try:
                src_id = int(data.get("source_id") or 0)
            except (ValueError, TypeError):
                src_id = 0
            if src_id <= 0:
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                if self.path.endswith("publish"):
                    res = relax_infer.publish_source_reply(
                        c, src_id, force_publish_dryrun=bool(data.get("force_publish_dryrun", False)))
                else:
                    res = relax_infer.reconcile_source_reply(c, src_id)
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/self":
            try:
                card_id = int(data.get("card_id") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax.apply_self_relax(
                    c,
                    card_id,
                    action=str(data.get("action") or "converge_only"),
                    note=str(data.get("note") or ""),
                )
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/publish-reply":
            try:
                req_id = int(data.get("request_id") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax.publish_relax_reply(
                    c,
                    req_id,
                    force_publish_dryrun=bool(data.get("force_publish_dryrun", False)),
                )
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/reconcile-reply":
            try:
                req_id = int(data.get("request_id") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax.reconcile_relax_reply(c, req_id)
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/relax/clear-mode":
            try:
                repo_q = str(data.get("repo") or "")
                pr_q = int(data.get("pr") or 0)
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"reason":"invalid_request"}')
                return
            with db.connect() as c:
                res = relax.clear_relax_mode(
                    c,
                    repo_q,
                    pr_q,
                    resume_triage=bool(data.get("resume_triage", False)),
                )
            if res.get("promoted_card_id"):
                _kick_fast_stages()
            self._send(200, json.dumps(res, ensure_ascii=False))
            return
        elif self.path == "/api/finding-disposition":
            try:
                fid_raw = data.get("finding_id")
                if isinstance(fid_raw, bool) or fid_raw is None:
                    raise ValueError("finding_id")
                fid_val = int(fid_raw)
                if fid_val <= 0:
                    raise ValueError("finding_id")
                hf_raw = data.get("hard_floor_flag", False)
                if not isinstance(hf_raw, bool):
                    raise ValueError("hard_floor_flag")
                post_cmt_raw = data.get("post_comment", False)
                inc_sum_raw = data.get("include_review_summary", False)
                force_pub_raw = data.get("force_publish_dryrun", False)
                if not all(isinstance(v, bool) for v in (post_cmt_raw, inc_sum_raw, force_pub_raw)):
                    raise ValueError("post_comment_flags")
            except (ValueError, TypeError):
                self._send(400, '{"ok":false,"error":"invalid_request"}')
                return
            try:
                with db.connect() as c:
                    res = relax.record_finding_disposition(
                        c,
                        finding_id=fid_val,
                        disposition=str(data.get("disposition") or ""),
                        defect_status=str(data.get("defect_status") or "unverified"),
                        reason=str(data.get("reason") or ""),
                        follow_up_ref=str(data.get("follow_up_ref") or ""),
                        follow_up_due=str(data.get("follow_up_due") or ""),
                        decision_question=str(data.get("decision_question") or ""),
                        verification_method=str(data.get("verification_method") or ""),
                        reopen_condition=str(data.get("reopen_condition") or ""),
                        hard_floor_flag=hf_raw,
                        post_comment=post_cmt_raw,
                        include_review_summary=inc_sum_raw,
                        force_publish_dryrun=force_pub_raw,
                    )
            except sqlite3.OperationalError:
                self._send(503, '{"ok":false,"error":"db_busy"}')
                return
            if res.get("transitioned"):
                _kick_fast_stages()
            err_code = res.get("error") or ""
            status = 200 if res.get("ok") else (
                404 if err_code == "finding_not_found" else (
                    503 if err_code == "remote_unavailable" else (
                        400 if err_code in ("invalid_disposition", "invalid_defect_status", "follow_up_required", "decision_question_required", "reason_required") else 409
                    )
                )
            )
            self._send(status, json.dumps(res, ensure_ascii=False))
            return
        else:
            self._send(404, "{}")
            return
        self._send(200, json.dumps({"ok": ok}))


    def _do_diagnostic_post(self, action):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 20000:
                raise ValueError("invalid body size")
            kwargs = _diagnostic_post_kwargs(action, json.loads(self.rfile.read(size)))
        except (UnicodeDecodeError, ValueError):
            self._send(400, '{"ok":false,"error":"invalid_request"}')
            return
        handler = {
            "start": diagnostic.start_diagnostic,
            "cancel": diagnostic.cancel_diagnostic,
            "post": diagnostic.post_diagnostic,
            "reconcile": diagnostic.reconcile_diagnostic,
        }[action]
        try:
            with db.connect() as c:
                result = handler(c, **kwargs)
        except sqlite3.OperationalError:
            self._send(503, '{"ok":false,"error":"database_locked"}')
            return
        self._send(result.pop("http_status", 200), json.dumps(result, ensure_ascii=False))

    def _do_relax_review_post(self, action):
        """S3: Bounded JSON body, strict object/type validation, and DB busy handling for relax review APIs."""
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 20000:
                raise ValueError("invalid body size")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("expected JSON object")
            if action == "start":
                req_id = _diagnostic_id(payload.get("request_id"))
                raw_eng = payload.get("engine")
                if raw_eng is not None and not isinstance(raw_eng, str):
                    raise ValueError("invalid engine type")
                eng = (raw_eng or "").strip()
                if eng and eng not in engines.ENGINES:
                    raise ValueError("invalid engine")
                kwargs = {"request_id": req_id, "engine": eng}
            else:
                kwargs = {"review_id": _diagnostic_id(payload.get("review_id"))}
        except (UnicodeDecodeError, ValueError):
            self._send(400, '{"ok":false,"error":"invalid_request"}')
            return
        fn = relax_review.start_relax_review if action == "start" else relax_review.cancel_relax_review
        try:
            with db.connect() as c:
                result = fn(c, **kwargs)
        except sqlite3.OperationalError:
            self._send(503, '{"ok":false,"error":"database_locked"}')
            return
        self._send(result.pop("http_status", 200), json.dumps(result, ensure_ascii=False))

    def _do_finding_review_post(self, action):
        """Bounded JSON body, strict type validation, and DB busy handling for blocking finding review APIs."""
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 20000:
                raise ValueError("invalid body size")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("expected JSON object")
            if action == "start":
                fid = _diagnostic_id(payload.get("finding_id"))
                raw_eng = payload.get("engine")
                if raw_eng is not None and not isinstance(raw_eng, str):
                    raise ValueError("invalid engine type")
                eng = (raw_eng or "").strip()
                if eng and eng not in engines.ENGINES:
                    raise ValueError("invalid engine")
                raw_force = payload.get("force", False)
                if not isinstance(raw_force, bool):
                    raise ValueError("invalid force flag")
                kwargs = {"finding_id": fid, "engine": eng, "force": raw_force}
            else:
                kwargs = {"review_id": _diagnostic_id(payload.get("review_id"))}
        except (UnicodeDecodeError, ValueError):
            self._send(400, '{"ok":false,"error":"invalid_request"}')
            return
        fn = finding_review.start_finding_review if action == "start" else finding_review.cancel_finding_review
        try:
            with db.connect() as c:
                result = fn(c, **kwargs)
        except sqlite3.OperationalError:
            self._send(503, '{"ok":false,"error":"database_locked"}')
            return
        self._send(result.pop("http_status", 200), json.dumps(result, ensure_ascii=False))

    def _do_digest_post(self, action):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 20000:
                raise ValueError("invalid body size")
            kwargs = _digest_post_kwargs(action, json.loads(self.rfile.read(size)))
        except (UnicodeDecodeError, ValueError):
            self._send(400, '{"ok":false,"error":"invalid_request"}')
            return
        fn = {
            "start": comment_digest.start_digest,
            "cancel": comment_digest.cancel_digest,
        }[action]
        try:
            with db.connect() as c:
                result = fn(c, **kwargs)
        except sqlite3.OperationalError:
            self._send(503, '{"ok":false,"error":"database_locked"}')
            return
        self._send(result.pop("http_status", 200), json.dumps(result, ensure_ascii=False))


def _fast_sync_once():
    """Run one Fast Loop pass (0 LLM calls, independent of slow review tick.lock),
    then wake the Slow Loop worker if queued review cards are waiting and tick.lock is free."""
    try:
        config.reload_if_changed()
    except Exception:  # noqa: BLE001
        LOG.exception("fast_sync config reload failed")
    try:
        tick.run_fast_once(include_poll=True, include_monitor=True, blocking=False)
    except Exception:  # noqa: BLE001
        LOG.exception("fast_sync loop failed")
    try:
        with db.connect() as c:
            diagnostic.recover_orphans(c)
            comment_digest.recover_orphans(c)
            relax_review.recover_orphans(c)
            finding_review.recover_orphans(c)
        if tick.has_pending_slow_work() and not tick.is_slow_busy():
            kick_tick("slow")
    except Exception:  # noqa: BLE001
        LOG.exception("fast_sync orphan recovery failed")


def _start_fast_sync_loop(stop_event: threading.Event | None = None):
    if not CFG.get("fast_sync_enabled", True):
        return None
    interval = max(5, int(CFG.get("fast_sync_interval_seconds", 30)))
    ev = stop_event or threading.Event()

    def _loop():
        if ev.wait(2.0):
            return
        while not ev.is_set():
            _fast_sync_once()
            ev.wait(interval)

    t = threading.Thread(target=_loop, name="fast-sync-loop", daemon=True)
    t.start()
    return t


def main(*, start_fast_sync: bool | None = None):
    db.init()
    run_fast_sync = bool(CFG.get("fast_sync_enabled", True)) if start_fast_sync is None else bool(start_fast_sync)
    if run_fast_sync:
        with db.connect() as c:
            diagnostic.recover_orphans(c)
            comment_digest.recover_orphans(c)
            relax_review.recover_orphans(c)
            finding_review.recover_orphans(c)
        _start_fast_sync_loop()
    server = ThreadingHTTPServer((DASHBOARD_HOST, PORT), Handler)
    print(f"[dashboard] http://{DASHBOARD_HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
