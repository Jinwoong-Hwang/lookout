"""Local Kanban dashboard (stdlib only).

  python -m src.dashboard      # then open http://127.0.0.1:8788

Board view + operator actions (start / rereview / ignore / unblock).
"""
import json
import logging
import os
import re
import subprocess
import csv
import datetime
import hashlib
import io
import ipaddress
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import (approver, comment_digest, commenter, config, db, diagnostic, engines, feedback, ghclient,
               guideline_api, guideline_store, health, keys, model_catalog, poller, profiles, recap,
               review_store, router, settings, tick, worktree)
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
    이미 도는 tick이 있으면 flock 때문에 새 프로세스는 즉시 종료(무해)."""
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
    ("triage", "📥 Triage (리뷰 대기)"),
    ("intake", "⏳ 시작됨"),
    ("reviewing", "🔍 리뷰 중"),
    ("verifying", "🧪 검증 중"),
    ("commenting", "✍️ 댓글 작성"),
    ("commented", "💬 댓글 완료"),
    ("lgtm", "✅ LGTM"),
    ("approve_blocked", "🔒 승인 대기"),
    ("approving", "🚀 승인 중"),
    ("done", "🏁 완료 · 머지 대기"),
    ("failed", "⚠️ 실패 (재시도 필요)"),
]

def build_board():
    with db.connect() as c:
        cards = c.execute(
            # kind='issue' 는 걷어낸 이슈 작업 기능의 옛 카드다 — 라이브 DB 에 남아 있어도
            # 리뷰 보드에 PR 카드처럼 섞이지 않게 뺀다.
            "SELECT * FROM cards WHERE kind NOT IN ('root','issue') AND status!='archived'"
            " ORDER BY updated_at DESC"
        ).fetchall()
        active_prs = {(card["repo"], int(card["pr_number"])) for card in cards}
        health_by_pr = {
            (r["repo"], int(r["pr_number"])): r
            for r in c.execute("SELECT * FROM pr_health_signals").fetchall()
            if (r["repo"], int(r["pr_number"])) in active_prs
        } if active_prs else {}
        latest_diagnostics = {}
        if active_prs:
            for row in c.execute("""
                SELECT repo, pr_number, id, status, verdict, head_sha FROM pr_diagnostics
                WHERE id IN (
                    SELECT MAX(id) FROM pr_diagnostics
                    WHERE NOT (status='failed' AND error='cancelled')
                    GROUP BY repo, pr_number
                )
            """).fetchall():
                pk = (row["repo"], int(row["pr_number"]))
                if pk in active_prs:
                    latest_diagnostics[pk] = {k: row[k] for k in ("id", "status", "verdict", "head_sha")}
        stale_pr_days = settings.effective(c, "stale_pr_days")
        dormant_pr_days = settings.effective(c, "dormant_pr_days")
        try:
            latest_pass_gap_by_pr = comment_digest.bulk_latest_pass_gap_digests(c, active_prs) if active_prs else {}
        except sqlite3.OperationalError:
            latest_pass_gap_by_pr = {}
        out = []
        for card in cards:
            meta = json.loads(card["payload"]) if card["payload"] else {}
            if isinstance(meta, str):  # tolerate legacy double-encoded payloads
                meta = json.loads(meta)
            findings = []
            for f in db.findings_for_card(c, card["id"]):
                detail = json.loads(f["body"]) if f["body"] else {}
                findings.append({
                    "id": f["id"], "status": f["status"], "severity": f["severity"],
                    "confidence": f["confidence"], "file": f["file"], "line": f["line"],
                    "title": f["title"], "problem": detail.get("problem", ""),
                    "fix": detail.get("fix", ""),
                    "comment_id": f["comment_id"],
                    "decision_comment_id": f["decision_comment_id"],
                    "decision_evidence": f["decision_evidence"],
                    "decision_follow_up": f["decision_follow_up"],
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
                "SELECT type, detail FROM events WHERE key=? AND type IN ('comment_dryrun','comment_posted','comment_dryrun_published') ORDER BY id",
                (card["key"],),
            ).fetchall()
            comments = []
            for e in ev:
                d = json.loads(e["detail"]) if e["detail"] else {}
                comments.append({"type": e["type"], "body": d.get("body", ""), "url": d.get("url", "")})
            dryrun_pending = c.execute(
                "SELECT 1 FROM findings WHERE card_id=? AND comment_id='DRYRUN' LIMIT 1",
                (card["id"],),
            ).fetchone() is not None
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
            pr_key = (card["repo"], int(card["pr_number"]))
            h_row = health_by_pr.get(pr_key)
            signals = health.evaluate_card_risks(c, card, h_row)
            foreign_gap = health.evaluate_foreign_gap_signal(
                c, card, h_row,
                latest_pass_gap=latest_pass_gap_by_pr.get(pr_key),
            )
            h_meta_cur = health._object(h_row["metrics_json"]) if h_row is not None else {}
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
            out.append({
                "pathway_audit_invalid": bool(meta.get("pathway_audit_invalid")),
                "id": card["id"], "kind": card["kind"], "status": card["status"],
                "engine": card["engine"] or "claude",
                "model": card["model"] or "", "effort": card["effort"] or "",
                "repo": card["repo"], "pr": card["pr_number"],
                "head": (card["head_sha"] or "")[:10], "blocked": card["blocked"],
                "title": meta.get("title", ""), "url": meta.get("url", ""),
                "author": meta.get("author", ""),
                "health_risks": signals["risks"],
                "health_metrics": signals["metrics"],
                "latest_diagnostic": latest_diagnostics.get(pr_key),
                "foreign_gap": foreign_gap,
                "merge_status": merge_status,
                "triage_hold": triage_hold,
                "findings": findings, "comments": comments,
                "dryrun_pending": dryrun_pending,
                "feedback": feedback.latest_for_card(c, card["id"]),
                "quiet": quiet,
                "closure": {"resolved": clo.get("resolved", 0),
                            "dismissed": clo.get("dismissed", 0),
                            "deferred": clo.get("deferred", 0),
                            "unresolved": clo.get("unresolved", 0),
                            "pending": clo.get("dismiss_pending", 0) + clo.get("defer_pending", 0)},
                "error": err,
            })
        return out


ACTIVE_REVIEW = ("intake", "reviewing", "verifying", "commenting")


def do_action(action, card_id, engine="claude"):
    if engine not in engines.ENGINES:
        engine = "claude"
    kick = False
    stop_target = None
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        if not card:
            return False
        if action == "start" and card["kind"] == "review" and card["status"] == "triage":
            if not engines.is_ready(engine):  # 로그인/설치 안 된 엔진으로 시작 차단
                db.log_event(c, "operator_start_blocked", card["key"], {"engine": engine})
                return False
            db.set_engine(c, card["id"], engine)
            db.set_status(c, card["id"], "intake")
            db.log_event(c, "operator_start", card["key"], {"engine": engine})
            kick = True
        elif action == "ignore":
            db.set_status(c, card["id"], "archived")
            db.log_event(c, "operator_ignore", card["key"])
        elif action == "retry" and card["status"] == "failed":
            db.set_status(c, card["id"], "intake")
            db.log_event(c, "operator_retry", card["key"],
                         {"engine": card["engine"], "to": "intake"})
            kick = True
        elif action == "unblock" and card["kind"] == "approve":
            db.set_status(c, card["id"], "approving", blocked=0)
            db.log_event(c, "operator_unblock", card["key"])
            kick = True
        elif action == "publish_dryrun" and card["kind"] == "review":
            if not commenter.publish_dryrun(c, card):
                return False
        elif action == "rereview":
            chosen_engine = card["engine"] if card["kind"] == "review" else None
            if not chosen_engine:
                prior = c.execute(
                    """SELECT engine FROM cards
                       WHERE repo=? AND pr_number=? AND head_sha=? AND kind='review'
                       ORDER BY id DESC LIMIT 1""",
                    (card["repo"], card["pr_number"], card["head_sha"]),
                ).fetchone()
                chosen_engine = prior["engine"] if prior and prior["engine"] else engines.default_engine(c)
            if not engines.is_ready(chosen_engine):
                db.log_event(c, "operator_rereview_blocked", card["key"],
                             {"engine": chosen_engine})
                return False
            if not router.create_rereview(c, card["id"], chosen_engine):
                return False
            kick = True
        elif action == "override_partial_review" and card["kind"] == "review" and card["status"] == "commented":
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
            if profiles.pipeline_of(fresh) == "hybrid":
                review_store.project_state_md(c, fresh["repo"], fresh["pr_number"])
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
            else:
                db.set_status(c, card["id"], "archived")  # terminal → 워커가 되살리지 않음
                db.log_event(c, "review_stopped", card["key"], {"from": prev_status})
                stop_target = (card["repo"], card["pr_number"])
        else:
            return False
    if stop_target:
        worktree.kill_review_process(*stop_target)  # 진행 중 LLM 프로세스 강제 종료
    if kick:
        _kick_fast_stages() if action == "override_partial_review" else kick_tick()
    return True


def do_finding_action_detail(action, finding_id, card_id=None, head_sha=None, expected_status=None) -> dict:
    if action not in {"accept_author_decision", "operator_dismiss"}:
        return {"ok": False, "reason": "invalid_action"}
    kick = False
    with db.connect() as c:
        finding = c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        allowed = ({"dismiss_pending", "defer_pending"} if action == "accept_author_decision"
                   else {"posted", "confirmed", "unresolved", "dismiss_pending", "defer_pending"})
        if not finding or finding["status"] not in allowed:
            return {"ok": False, "reason": "finding_state"}
        if expected_status and finding["status"] != expected_status:
            return {"ok": False, "reason": "finding_state"}
        target_cid = int(card_id) if card_id else int(finding["card_id"])
        card = c.execute("SELECT * FROM cards WHERE id=?", (target_cid,)).fetchone()
        if not card or card["kind"] != "review" or card["status"] != "commented":
            card = c.execute(
                """SELECT * FROM cards
                   WHERE repo=? AND pr_number=? AND kind='review' AND status='commented'
                   ORDER BY id DESC LIMIT 1""",
                (finding["repo"], finding["pr_number"]),
            ).fetchone()
            if not card:
                return {"ok": False, "reason": "card_not_commented"}
        if (card["repo"], card["pr_number"]) != (finding["repo"], finding["pr_number"]):
            return {"ok": False, "reason": "card_mismatch"}
        if head_sha and (card["head_sha"] or "") != head_sha:
            return {"ok": False, "reason": "stale_head"}
        accepted = ("deferred" if action == "accept_author_decision"
                    and finding["status"] == "defer_pending" else "dismissed")
        if action == "operator_dismiss":
            evidence = (
                approver.LOCAL_ACCEPT_EVIDENCE
                if (finding["comment_id"] or "") == "exists"
                else "operator override"
            )
            db.set_finding_decision(c, finding_id, accepted, card["head_sha"], "", evidence)
        else:
            db.set_finding_status(c, finding_id, accepted)
        db.log_event(c, "operator_author_decision", card["key"],
                     {"finding_id": finding_id, "status": accepted,
                      "comment_id": finding["decision_comment_id"],
                      "manual_override": action == "operator_dismiss"})
        if profiles.pipeline_of(card) == "hybrid":
            can_lgtm = not db.lgtm_blockers(c, card)
            review_store.project_state_md(c, card["repo"], card["pr_number"])
        else:
            is_doc = profiles.policy_from_card(card).get("profile_type") == "doc"
            if is_doc:
                blockers = (
                    db.open_my_blocking_count(c, finding["repo"], finding["pr_number"])
                    + db.open_foreign_blocking_findings_count(c, finding["repo"], finding["pr_number"])
                    + len(db.pending_decision_findings(c, finding["repo"], finding["pr_number"]))
                )
            else:
                blockers = c.execute(
                    """SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=?
                       AND status IN ('posted','confirmed','unresolved','pending_verify',
                                      'dismiss_pending','defer_pending')""",
                    (finding["repo"], finding["pr_number"]),
                ).fetchone()["n"]
            meta = json.loads(card["payload"] or "{}")
            can_lgtm = (not blockers) and (not meta.get("pathway_audit_invalid"))
        if can_lgtm:
            info = ghclient.pr_view(finding["repo"], finding["pr_number"])
            if (info.get("state") == "OPEN" and not info.get("isDraft")
                    and info.get("headRefOid") == card["head_sha"]):
                db.set_status(c, card["id"], profiles.policy_from_card(card)["no_finding_terminal"])
                kick = True
    if kick:
        _kick_fast_stages()
    return {"ok": True, "status": accepted, "transitioned": kick}


def do_finding_action(action, finding_id, card_id=None, head_sha=None, expected_status=None):
    return bool(do_finding_action_detail(action, finding_id, card_id, head_sha, expected_status).get("ok"))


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
    """⚙ 자동 리뷰 기본값 — 저장된 값, 그게 지금 실제로 무엇으로 풀리는지, 고를 수 있는 목록."""
    with db.connect() as c:
        d = engines.review_defaults(c)
        agy = engines.agy_catalog(c)
    engines.refresh_agy_catalog_soon(agy)   # 오래됐으면 뒤에서 — 새 목록은 다음 폴링에 나온다
    codex_listed = engines.codex_models()
    return {**d,
            **guideline_store.guidelines_status(),
            "catalog_source": model_catalog.catalog_source(),
            "catalog_warning": model_catalog.catalog_warning(),
            "resolved": {e: engines.resolve(d, e, agy=agy) for e in engines.ENGINES},
            "options": {
                "claude": {"models": list(engines.CLAUDE_MODELS),
                           "efforts": list(engines.CLAUDE_EFFORTS)},
                "codex": {"models": codex_listed,
                          "efforts": list(engines.CODEX_EFFORTS),
                          "config": engines.codex_config_default()},
                # agy: `agy models` 를 계열로 묶은 것, config = 모델을 안 주면 agy 가 쓰는 계열 · effort
                "agy": {"models": agy["models"], "efforts": list(engines.AGY_EFFORTS),
                        "config": agy["default"]},
            }}


def do_review_defaults(data):
    """⚙ 저장. 다음에 시작하는 리뷰부터 적용된다 — 돌고 있는 리뷰는 시작할 때 찍힌 모델로 끝난다."""
    with db.connect() as c:
        before = engines.review_defaults(c)
        saved = engines.save_review_defaults(c, data)
        if saved is None:
            return False
        db.log_event(c, "operator_review_defaults", None, {"from": before, "to": saved})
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
    """Validate Host header to block DNS rebinding on local dashboard endpoints."""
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


UI_REFRESH_OPTIONS = (5, 10, 20, 30)


def build_settings() -> dict:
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


def do_settings(data) -> bool:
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
    out = {
        "id": r["id"], "repo": r["repo"], "pr": r["pr_number"],
        "card_id": r["card_id"], "profile": r["profile_type"],
        "snapshot_type": r["snapshot_type"], "status": r["status"] or "archived",
        "title": payload.get("title", ""), "comment_url": r["comment_url"],
        "created_at": r["created_at"],
        "reactions": {
            "+1": int(reactions.get("+1") or 0),
            "-1": int(reactions.get("-1") or 0),
            "confused": int(reactions.get("confused") or 0),
            "total_count": int(reactions.get("total_count") or 0),
        },
        "up": int(reactions.get("+1") or 0),
        "down": int(reactions.get("-1") or 0),
        "confused": int(reactions.get("confused") or 0),
        "replies": len(replies),
        "needs_inspection": bool(int(reactions.get("-1") or 0) or int(reactions.get("confused") or 0) or replies),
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
            (*vals, limit),
        ).fetchall()
        return [_feedback_row(r, include_private=include_private) for r in rows]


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


HTML = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lookout</title>
<script>(function(){try{var p=localStorage.getItem('lookout_theme')||'auto';
var t=p==='auto'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):p;
document.documentElement.setAttribute('data-theme',t);}catch(e){}})();</script>
<style>
:root{--bg:#11151c;--panel:#1b212b;--panel2:#232b38;--line:#333d4d;--ink:#f1f5fb;
--muted:#9fabbe;--dim:#6b7688;--accent:#2dd4bf;--purple:#a78bfa;--good:#4ade80;--warn:#fbbf24;--bad:#fb7185;
--header-bg:rgba(17,21,28,.86);--shadow:rgba(0,0,0,.28);
--btn-accent-bg:#2dd4bf;--btn-accent-fg:#06101f;--btn-accent-bd:#2dd4bf;
--btn-purple-bg:#a78bfa;--btn-purple-fg:#0a0612;--btn-purple-bd:#a78bfa;
--btn-blue-bg:#60a5fa;--btn-blue-fg:#06101f;--btn-blue-bd:#60a5fa;}
:root[data-theme="light"]{--bg:#eceef3;--panel:#f5f6f9;--panel2:#ffffff;--line:#e0e3ea;--ink:#243040;
--muted:#677488;--dim:#a3abb8;--accent:#3aa99c;--purple:#9a7ee8;--good:#56b87f;--warn:#d99a3e;--bad:#ec7a8f;
--header-bg:rgba(245,246,249,.9);--shadow:rgba(40,55,80,.08);
--btn-accent-bg:#d6f2ed;--btn-accent-fg:#137a6d;--btn-accent-bd:#aee3da;
--btn-purple-bg:#ebe3fc;--btn-purple-fg:#6f4cc4;--btn-purple-bd:#d6c8f5;
--btn-blue-bg:#dbeafe;--btn-blue-fg:#1d4ed8;--btn-blue-bd:#bfdbfe;}
:root[data-theme="light"] .card{box-shadow:0 1px 2px var(--shadow)}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font-size:14px;line-height:1.5;
font-family:-apple-system,BlinkMacSystemFont,"Pretendard",Roboto,sans-serif;-webkit-font-smoothing:antialiased;
display:flex;flex-direction:column;overflow:hidden}
header{position:sticky;top:0;z-index:20;padding:13px 22px;display:flex;align-items:center;gap:12px;
background:var(--header-bg);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0;font-weight:750;letter-spacing:-.01em}
.sub{color:var(--muted);font-size:12.5px}
.shell{flex:1 1 auto;min-height:0;display:flex}
.side{flex:0 0 194px;min-width:0;border-right:1px solid var(--line);background:var(--panel);
  padding:12px 10px 18px;display:flex;flex-direction:column;gap:2px;overflow-y:auto}
.side .grp{font-size:10.5px;letter-spacing:.09em;text-transform:uppercase;color:var(--dim);
  padding:12px 11px 5px;font-weight:700}
.side button{width:100%;text-align:left;border:none;background:transparent;color:var(--muted);
  padding:8px 11px;border-radius:9px;font:inherit;font-size:13px;display:flex;
  align-items:center;justify-content:space-between;gap:8px}
.side button:hover{background:var(--panel2);color:var(--ink)}
.side button.active{background:var(--btn-accent-bg);color:var(--btn-accent-fg);font-weight:700}
.side .cnt{background:var(--panel2);border-radius:20px;padding:1px 8px;font-size:11px;color:var(--muted)}
.side button.active .cnt{background:rgba(0,0,0,.14);color:inherit}
.main{flex:1 1 auto;min-width:0;min-height:0;display:flex;flex-direction:column}
@media (max-width:860px){
  .shell{flex-direction:column}
  .side{flex:0 0 auto;flex-direction:row;flex-wrap:wrap;border-right:none;
    border-bottom:1px solid var(--line);padding:8px 10px}
  .side .grp{display:none}
  .side button{width:auto}
}
.board{flex:1 1 auto;min-height:0;display:flex;gap:12px;padding:18px;overflow-x:auto;overflow-y:hidden;align-items:stretch}
.board.stack{display:block;overflow-y:auto;overflow-x:hidden}
.toggle{display:flex;gap:6px;margin-left:6px}
.toggle button.active{background:var(--btn-accent-bg);color:var(--btn-accent-fg);border-color:var(--btn-accent-bd);font-weight:650}
.sec{margin:0 0 16px}
.sec h2{font-size:14px;margin:0 0 10px;padding-bottom:7px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
.sec .cards{display:flex;flex-direction:row;flex-wrap:wrap;gap:10px;padding:0}
.sec .card{width:262px}
.sec h2 .h2r{margin-left:auto}
button.artog{font-size:11.5px;padding:3px 10px;color:var(--muted)}
button.artog.on{background:var(--btn-accent-bg);border-color:var(--btn-accent-bd);color:var(--btn-accent-fg)}
.idle{display:flex;flex-wrap:wrap;gap:8px}
.idlep{display:inline-flex;gap:6px;align-items:center;font-size:12.5px;color:var(--muted);
  padding:3px 3px 3px 10px;border:1px solid var(--line);border-radius:20px;background:var(--panel)}
.statuspill{font-size:11px;font-weight:650;padding:2px 9px;border-radius:20px;white-space:nowrap}
.col{background:var(--panel);border:1px solid var(--line);border-radius:14px;min-width:272px;max-width:300px;flex:0 0 auto;display:flex;flex-direction:column;max-height:100%}
.col h2{flex:0 0 auto;font-size:12.5px;font-weight:700;margin:0;padding:13px 15px;border-bottom:1px solid var(--line);color:var(--ink);display:flex;justify-content:space-between;align-items:center;gap:8px}
.col h2 .lh{display:flex;align-items:center;gap:8px}
.col .n{background:var(--panel2);border-radius:20px;padding:1px 9px;color:var(--muted);font-size:11.5px}
.cards{padding:11px;display:flex;flex-direction:column;gap:11px;min-height:30px}
.col .cards{flex:1 1 auto;overflow-y:auto;min-height:0}
.card{position:relative;background:var(--panel2);border:1px solid var(--line);border-left:4px solid var(--dim);border-radius:11px;padding:13px;cursor:pointer;transition:border-color .14s,transform .08s,box-shadow .14s}
.card:hover{border-color:var(--accent);transform:translateY(-1px);box-shadow:0 6px 18px var(--shadow)}
.pr{font-size:13px;font-weight:700;color:var(--ink);display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:7px}
.pr .num{font-size:14.5px}
.pr a{color:var(--ink);text-decoration:none}
.title{font-size:13px;color:var(--ink);opacity:.92;margin-bottom:9px;line-height:1.45;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block}
.high{background:var(--bad)}.medium{background:var(--warn)}.low{background:var(--accent)}
.btns{display:flex;gap:7px;margin-top:11px}
/* 🤖 자동 리뷰 기본값 — 엔진 하나를 고르고(라디오), 엔진마다 모델 · effort */
header h1,header button,header .sub{white-space:nowrap}
button.rdbtn{font-size:12px;font-weight:600;padding:5px 11px;color:var(--muted);min-width:0;flex-shrink:1;
  overflow:hidden;text-overflow:ellipsis}
button.rdbtn b{color:var(--ink);font-weight:700}
button.rdbtn .warn{color:var(--warn)}
.modal.rdmodal{max-width:620px}
.rdlead{color:var(--muted);font-size:13px;line-height:1.6;margin:4px 0 16px}
.rdeng{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:0 0 10px;background:var(--panel2)}
.rdeng.on{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.rdeng.off .rdname,.rdeng.off .rdfields{opacity:.6}
.rdeng .rdhead{display:flex;align-items:center;gap:10px;cursor:pointer;min-height:24px}
.rdeng.off .rdhead{cursor:not-allowed}
.rdeng .rdhead input{accent-color:var(--accent);width:16px;height:16px;margin:0;flex:0 0 auto}
.rdeng .rdname{font-weight:750;font-size:14px}
.rdeng .rdtag{margin-left:auto;font-size:11.5px;font-weight:700;color:var(--btn-accent-fg);background:var(--btn-accent-bg);
  border:1px solid var(--btn-accent-bd);border-radius:20px;padding:1px 9px;white-space:nowrap}
.rdeng .rdstate{margin-left:auto;font-size:11.5px;color:var(--warn);white-space:nowrap}
.rdeng .rdfields{display:grid;grid-template-columns:minmax(0,1fr) 150px;gap:10px;margin:10px 0 0 26px}
.rdeng .rdfields label{display:flex;flex-direction:column;gap:4px;font-size:11px;color:var(--dim);font-weight:600;min-width:0}
.rdeng select,.rdeng .rdin{font:inherit;font-size:13px;color:var(--ink);background:var(--bg);border:1px solid var(--line);
  border-radius:8px;padding:6px 8px;width:100%;min-width:0}
.rdeng .rdin{margin-top:6px;font-family:ui-monospace,Menlo,monospace}
.rdeng .rdnow{margin:8px 0 0 26px;font-size:11.5px;color:var(--dim)}
.rdeng .rdnow.dirty{color:var(--warn)}
.rdfoot{display:flex;align-items:center;gap:8px;margin-top:16px;flex-wrap:wrap}
.rdfoot .rdhint{font-size:12px;color:var(--muted);flex:1 1 260px}
.rdfoot .rdbtns{display:flex;gap:8px;margin-left:auto}
.rev .revl{font-size:11.5px;color:var(--dim);font-weight:600;align-self:center;flex:0 0 auto}
.rev button{min-width:0;padding-left:6px;padding-right:6px}
@media (max-width:600px){.rdeng .rdfields{grid-template-columns:1fr;margin-left:0}.rdeng .rdnow{margin-left:0}}
@media (max-width:1100px){#autoNote{display:none}}
@media (max-width:960px){button.rdbtn b{display:none}#sub{display:none}}
.rev{display:flex;flex-wrap:wrap;gap:7px;margin-top:11px}
.rev button{flex:1 1 auto}
.rev button:disabled{background:var(--panel);border-color:var(--line);color:var(--dim);filter:none;cursor:not-allowed}
.engnote{margin-top:11px;font-size:11.5px;color:var(--warn);line-height:1.45;
  background:rgba(251,191,36,.08);border:1px solid rgba(251,191,36,.32);border-radius:9px;padding:8px 10px}
.engnote code{background:var(--bg);padding:1px 5px;border-radius:5px;color:var(--warn)}
button{font:inherit;font-size:12.5px;font-weight:600;border:1px solid var(--line);background:var(--panel2);
color:var(--ink);border-radius:9px;padding:7px 12px;cursor:pointer;transition:filter .12s,transform .05s}
button:hover{filter:brightness(1.13)}
button:active{transform:translateY(1px)}
button:disabled{opacity:.6;cursor:default}
button.go{background:var(--btn-accent-bg);border-color:var(--btn-accent-bd);color:var(--btn-accent-fg);font-weight:700}
button.claude{background:var(--btn-accent-bg);border-color:var(--btn-accent-bd);color:var(--btn-accent-fg);font-weight:700}
button.codex{background:var(--btn-purple-bg);border-color:var(--btn-purple-bd);color:var(--btn-purple-fg);font-weight:700}
button.agy{background:var(--btn-blue-bg);border-color:var(--btn-blue-bd);color:var(--btn-blue-fg);font-weight:700}
button.stop{background:transparent;border-color:var(--bad);color:var(--bad)}
button.stop:hover{background:var(--bad);color:#1a0608}
.filterbar{display:flex;gap:7px;flex-wrap:wrap;padding:11px 22px;border-bottom:1px solid var(--line);
  position:sticky;top:51px;z-index:15;background:var(--header-bg);backdrop-filter:blur(8px)}
.chip{font-size:12px;font-weight:600;border:1px solid var(--line);background:var(--panel2);color:var(--muted);
  border-radius:20px;padding:5px 12px;cursor:pointer;display:flex;align-items:center;gap:6px}
.chip:hover{filter:brightness(1.12)}
.chip.on{background:var(--btn-accent-bg);color:var(--btn-accent-fg);border-color:var(--btn-accent-bd)}
.chip b{font-weight:700}
.rdot{width:8px;height:8px;border-radius:50%;display:inline-block;flex:0 0 auto}
.repopill{font-size:10.5px;font-weight:650;padding:2px 8px;border-radius:20px;border:1px solid var(--line);
  display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.toggle{margin-left:4px;border:1px solid var(--line);border-radius:9px;overflow:hidden;gap:0}
.toggle button{border:none;border-radius:0;background:transparent;color:var(--muted);padding:7px 13px}
.toggle button.active{background:var(--btn-accent-bg);color:var(--btn-accent-fg);font-weight:700}
/* ignore: small, muted, corner — hard to hit by accident, asks to confirm */
.xbtn{position:absolute;top:7px;right:7px;font-size:11px;line-height:1;color:var(--muted);
background:transparent;border:none;padding:3px 5px;border-radius:6px;opacity:.4}
.xbtn:hover{opacity:1;color:var(--bad);background:var(--panel)}
.empty{color:var(--muted);font-size:11px;text-align:center;padding:8px 0}
/* modal */
.ov{position:fixed;inset:0;z-index:1000;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;padding:24px}
.ov.show{display:flex}
.modal{background:var(--panel);border:1px solid var(--line);border-radius:14px;max-width:720px;width:100%;max-height:86vh;overflow:auto;padding:22px}
.modal h3{margin:0 0 6px;font-size:18px}
.finding{border:1px solid var(--line);border-left:4px solid var(--dim);border-radius:11px;padding:14px;margin:12px 0;background:var(--panel2)}
.finding .ft{font-weight:700;font-size:14px;margin-bottom:7px;color:var(--ink)}
.finding .meta{font-size:12px;color:var(--muted);margin-bottom:9px;display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.lbl{font-size:11.5px;font-weight:700;color:var(--accent);margin-top:14px;margin-bottom:4px;letter-spacing:.03em;text-transform:uppercase}
.cmt{background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:13px;white-space:pre-wrap;font-size:12.5px;line-height:1.5;margin-top:8px}
.close{float:right;cursor:pointer;color:var(--muted);font-weight:600}
.close:hover{color:var(--ink)}
.modal code{font-family:ui-monospace,Menlo,monospace;font-size:12px;background:var(--bg);padding:1px 6px;border-radius:5px;color:var(--accent)}
.msub{color:var(--muted);font-size:12.5px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px}
.msub a{color:var(--accent);word-break:break-all}
.mlink{margin:10px 0}.mlink a{color:var(--accent);font-weight:600}
.pre{white-space:pre-wrap;word-break:break-word;font-size:13.5px;line-height:1.65;color:var(--ink)}
.lbl2{font-size:11.5px;font-weight:700;color:var(--muted);margin-top:12px;margin-bottom:3px}
.sevtag{font-size:11px;font-weight:700;padding:1px 8px;border-radius:20px;text-transform:uppercase}
.fstatus{margin-left:auto;font-size:11px;color:var(--dim)}
.errline{margin-top:6px;font-size:11px;line-height:1.35;color:#fb7185;overflow:hidden;
  display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;word-break:break-all}
.errline.warn{color:#fbbf24}
.toast{position:fixed;left:50%;bottom:28px;transform:translateX(-50%) translateY(12px);
  background:var(--panel2);color:var(--ink);border:1px solid var(--accent);
  padding:11px 18px;border-radius:12px;font-size:13.5px;font-weight:600;
  box-shadow:0 8px 30px rgba(0,0,0,.45);opacity:0;pointer-events:none;z-index:100;
  display:flex;align-items:center;gap:9px;transition:opacity .18s,transform .18s}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.spin{width:13px;height:13px;border:2px solid var(--accent);border-top-color:transparent;
  border-radius:50%;display:inline-block;animation:sp .7s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.pill{font-size:11px;padding:2px 8px;border-radius:20px;background:var(--panel);border:1px solid var(--line);color:var(--muted);white-space:nowrap}
/* mentions */
.mentions{padding:14px 18px 0}
.mentions h2{font-size:14px;margin:0 0 10px;display:flex;gap:8px;align-items:center}
.mlist{display:flex;flex-direction:column;gap:8px}
.m{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:11px 13px;display:flex;gap:12px;align-items:flex-start}
.m.read{opacity:.55}
.m .body{flex:1;min-width:0}
.m .meta{font-size:11px;color:var(--muted);margin-bottom:4px}
.m .meta b{color:var(--ink)}
.m .txt{font-size:13px;line-height:1.45;white-space:pre-wrap;word-break:break-word}
.m .acts{display:flex;gap:6px;flex:0 0 auto}
.m a.open{text-decoration:none}
.mempty{color:var(--muted);font-size:12px;padding:4px 0 12px}
.unreaddot{width:8px;height:8px;border-radius:50%;background:var(--accent);flex:0 0 auto;margin-top:5px}
/* 에픽별 — 읽기 전용 목록. 행을 누르면 GitHub 이슈가 열린다 */
.esec{margin:0 0 18px}
.ehead{display:flex;gap:9px;align-items:center;padding:0 2px 8px;border-bottom:1px solid var(--line);
  font-size:13px;color:var(--ink);text-decoration:none}
a.ehead:hover .etitle{color:var(--accent)}
.ehead .enum{flex:0 0 auto;font-weight:700;font-variant-numeric:tabular-nums}
.ehead .etitle{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:650}
.ehead .ebits{flex:0 0 auto;display:flex;gap:5px;align-items:center}
.ehead .n{background:var(--panel2);border-radius:20px;padding:1px 9px;color:var(--muted);font-size:11px}
.erows{display:flex;flex-direction:column;margin:10px 0 0 15px;border:1px solid var(--line);
  border-left:3px solid var(--line);border-radius:10px;background:var(--panel);overflow:hidden}
.irow{display:flex;gap:10px;align-items:center;padding:9px 13px;border-top:1px solid var(--line);
  color:var(--ink);text-decoration:none;font-size:12.5px}
.irow:first-child{border-top:none}
.irow:hover{background:var(--panel2)}
.irow .inum{flex:0 0 auto;font-weight:700;font-variant-numeric:tabular-nums}
.irow .ititle{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.irow .imeta{flex:0 0 auto;display:flex;gap:5px;align-items:center;color:var(--muted);font-size:11.5px}
.esec .empty{margin:8px 0 0 15px;text-align:left}
/* 기한별 — 에픽별과 같은 이슈를 Target date 로 묶는다 */
.duebar{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 16px}
.ehead.late .enum{color:#fb7185}
.irow .iepic{flex:0 1 auto;max-width:28%;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  color:var(--muted);font-size:11.5px}
/* 세션 요약 — 하루씩 본다. 같은 일을 다룬 세션 묶음을 시간순으로, 묶음 밖 세션은 잡무 */
.rc{max-width:900px;margin:0 auto 48px}
.rcnav{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:0 0 26px}
.rcday{display:flex;flex-direction:column;align-items:flex-start;padding:6px 12px;border-radius:10px;
  background:var(--panel);color:var(--muted);font-weight:500;line-height:1.35}
.rcday b{font-size:13px;color:var(--ink);font-weight:650;font-variant-numeric:tabular-nums}
.rcday b i{font-style:normal;color:var(--accent);font-size:11px;margin-left:4px}
.rcday span{font-size:11px}
.rcday.on{background:var(--panel2);border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.rcbar{display:flex;align-items:center;gap:10px 12px;flex-wrap:wrap;margin:0 0 14px;padding:10px 12px 10px 10px;
  border:1px solid var(--line);border-radius:12px;background:var(--panel)}
.rcbar .rcdesc{font-size:12.5px;color:var(--muted);line-height:1.5}
.rcbar .rcdesc b{color:var(--ink);font-weight:650}
.rcbar .grow{flex:1 1 auto}
.rcbar .rcmodel{font-size:11.5px;color:var(--dim);white-space:nowrap}
.rcsw{display:inline-flex;align-items:center;gap:8px;padding:5px 12px 5px 7px;border-radius:999px;white-space:nowrap;color:var(--muted)}
.rcsw .track{position:relative;width:30px;height:17px;border-radius:999px;background:var(--line);flex:0 0 auto;transition:background .15s}
.rcsw .knob{position:absolute;top:2px;left:2px;width:13px;height:13px;border-radius:50%;background:#fff;
  box-shadow:0 1px 2px rgba(0,0,0,.35);transition:left .15s}
.rcsw.on{color:var(--ink);border-color:var(--accent)}
.rcsw.on .track{background:var(--accent)}
.rcsw.on .knob{left:15px}
.rcsw:disabled{opacity:.6;cursor:wait}
.rcmodelbtn{white-space:nowrap}
.rchead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.rchead h2{font-size:21px;margin:0;font-weight:750;letter-spacing:-.02em}
.rchead .acts{margin-left:auto;display:flex;gap:6px}
.rcsub{display:flex;gap:6px 16px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:12.5px;margin:8px 0 26px}
.rcsub .model{color:var(--dim)}
.rcsec{margin:0 0 26px}
.rcsec h3{display:flex;gap:7px;align-items:center;font-size:12.5px;font-weight:700;color:var(--muted);margin:0 0 9px}
.rcsec h3 .n{color:var(--dim);font-weight:600}
.rgroup{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:13px 16px 11px;margin:0 0 8px}
:root[data-theme="light"] .rgroup{box-shadow:0 1px 2px var(--shadow)}
.rtitle{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.rtitle .t{font-size:15px;font-weight:700;letter-spacing:-.01em}
.rkey{font-size:11.5px;font-weight:700;color:var(--muted);background:var(--panel);border:1px solid var(--line);
  border-radius:6px;padding:1px 6px;font-variant-numeric:tabular-nums;white-space:nowrap}
.rfacts{margin-left:auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.rfacts a{color:var(--accent);text-decoration:none;font-weight:600}
.rfacts a:hover{text-decoration:underline}
.rmark{font-size:11px;font-weight:650;color:var(--muted);border:1px solid var(--line);border-radius:20px;padding:0 7px}
.rsum{font-size:13.5px;line-height:1.7;margin:7px 0 0}
.slist{margin:10px 0 0;padding:7px 0 0;border-top:1px solid var(--line)}
.srow{display:grid;grid-template-columns:92px minmax(0,1fr) auto;gap:12px;align-items:baseline;padding:3px 0;
  font-size:12.5px;line-height:1.55}
.srow .stime{font-variant-numeric:tabular-nums;color:var(--dim);white-space:nowrap}
.srow .ssum{color:var(--muted)}
.srow .srepo{font-size:11.5px;color:var(--dim);white-space:nowrap;cursor:default}
.rgroup.rcchore{background:transparent;box-shadow:none;border:1px dashed var(--line);padding:8px 16px}
.rcnote{padding:12px 16px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);font-size:13px;margin:0 0 18px}
.serr{color:var(--bad);font-size:12.5px;white-space:pre-wrap;word-break:break-word;margin:0 0 18px;padding:10px 14px;
  border:1px solid var(--bad);border-radius:10px}
@media (max-width:700px){.srow{grid-template-columns:78px minmax(0,1fr)}.srow .srepo{display:none}.rcbar .grow{display:none}}
</style><link rel="stylesheet" href="/static/guidelines.css?v=__UI_VERSION__"></head><body>
<header><h1>👁 Lookout</h1>
<button id="refreshBtn" onclick="refresh()">🔄 PR 가져오기</button>
<span class="sub" id="sub">로딩…</span>
<button id="glBtn" onclick="openGuidelinesModal()" title="리뷰 지침 · 관점 편집 및 테스트">📝 지침</button>
<button id="rdBtn" class="rdbtn" onclick="openReviewDefaults()" title="자동 리뷰 기본값 — 엔진 · 모델 · effort">🤖 자동 리뷰</button>
<button id="themeBtn" onclick="cycleTheme()" title="테마 전환 (시스템 · 라이트 · 다크)" style="margin-left:auto">🖥 시스템</button>
<span class="sub" id="autoNote" style="margin-left:12px">5초마다 자동 새로고침</span></header>
<div class="shell">
<nav class="side">
  <div class="grp">PR 리뷰</div>
  <button id="tLane" class="active" onclick="setView('lane')"><span>🗂 레인별</span><span class="cnt" id="cLane">0</span></button>
  <button id="tAuthor" onclick="setView('author')"><span>👤 사람별</span><span class="cnt" id="cAuthor">0</span></button>
  <button id="tFeedback" onclick="setView('feedback')"><span>💬 리뷰 피드백</span><span class="cnt" id="cFeedback">0</span></button>
  <div class="grp">이슈</div>
  <button id="tEpic" onclick="setView('epic')"><span>🎯 에픽별</span><span class="cnt" id="cEpic">0</span></button>
  <button id="tDue" onclick="setView('due')"><span>📅 기한별</span><span class="cnt" id="cDue">0</span></button>
  <div class="grp">기록</div>
  <button id="tRecap" onclick="setView('recap')"><span>🗂 세션 요약</span><span class="cnt" id="cRecap">0</span></button>
</nav>
<div class="main">
<div class="filterbar" id="filterbar"></div>
<section class="mentions" id="mentions" style="display:none"></section>
<div class="board" id="board"></div>
</div>
</div>
<div class="ov" id="ov"><div class="modal" id="modal"></div></div>
<script>
const LANES=__LANES__;
const UI_VERSION='__UI_VERSION__';
// Slack 미연동 — 멘션 섹션 숨김. Slack 연결 시 true 로 바꾸면 부활.
const SHOW_MENTIONS=false;
// ── 테마 (시스템/라이트/다크) — 클릭 순환, localStorage 저장 ──
const THEME_KEY='lookout_theme';
const THEME_ORDER=['auto','light','dark'];
const THEME_LABEL={auto:'🖥 시스템',light:'☀️ 라이트',dark:'🌙 다크'};
function themePref(){return localStorage.getItem(THEME_KEY)||'auto';}
function resolveTheme(p){return p==='auto'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):p;}
function isLight(){return resolveTheme(themePref())==='light';}
function renderThemeBtn(){const b=document.getElementById('themeBtn');if(b)b.textContent=THEME_LABEL[themePref()];}
function applyTheme(){document.documentElement.setAttribute('data-theme',resolveTheme(themePref()));renderThemeBtn();}
function repaintBoard(){try{render();}catch(e){}}
function cycleTheme(){const o=THEME_ORDER;localStorage.setItem(THEME_KEY,o[(o.indexOf(themePref())+1)%o.length]);applyTheme();repaintBoard();}
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{if(themePref()==='auto'){applyTheme();repaintBoard();}});
// 색 hex를 비율만큼 어둡게 (라이트모드에서 연한 pill 글자색을 진하게)
function darken(hex,f){const h=hex.replace('#','');const n=parseInt(h.length===3?h.split('').map(x=>x+x).join(''):h,16);
  return '#'+[(n>>16)&255,(n>>8)&255,n&255].map(x=>Math.round(x*f).toString(16).padStart(2,'0')).join('');}
// 상태/심각도/repo 색 pill 인라인 스타일 — 라이트모드는 글자색을 어둡게
function pill(c){return isLight()
  ? `background:${c}22;color:${darken(c,.5)};border:1px solid ${c}66`
  : `background:${c}22;color:${c};border:1px solid ${c}55`;}
function stripe(c){return isLight()?darken(c,.72):c;}  // 카드/finding 좌측 컬러 스트라이프
applyTheme();
let DATA=[];let FEEDBACK=[];let ISSUES=[];let AUTHORS=[];let VIEW='lane';let REPO='all';
let LANE_SCROLL={};
// 엔진 가용성 — 초기엔 낙관적(true)으로 두고 /api/engines 응답으로 갱신
let ENGINES={claude:{installed:true,logged_in:true,ready:true},codex:{installed:true,logged_in:true,ready:true},agy:{installed:true,logged_in:true,ready:true}};
function engReady(e){return !!(ENGINES&&ENGINES[e]&&ENGINES[e].ready);}
let RD=null;       // /api/review-defaults — 자동 리뷰 기본값
let RD_DRAFT=null; // ⚙ 창을 연 동안 고치는 값 — 5초 새로고침이 덮지 않는다
let RD_CUSTOM={};  // 엔진별 모델 직접 입력 칸 — prompt() 는 Lookout.app(WKWebView)에서 안 뜬다
function engReason(e){const s=ENGINES&&ENGINES[e];
  if(!s)return '상태 확인 중';
  if(!s.installed)return e+' CLI 미설치';
  if(!s.logged_in)return e+' 로그인 필요';
  return '';}
const STATUS_META={
  triage:{c:'#2dd4bf',ko:'대기'}, intake:{c:'#6b7688',ko:'시작됨'},
  reviewing:{c:'#fbbf24',ko:'리뷰중'}, verifying:{c:'#fbbf24',ko:'검증중'},
  commenting:{c:'#fbbf24',ko:'댓글작성'}, commented:{c:'#4ade80',ko:'댓글완료'},
  lgtm:{c:'#4ade80',ko:'LGTM'}, approve_blocked:{c:'#a78bfa',ko:'승인대기'},
  approving:{c:'#a78bfa',ko:'승인중'}, done:{c:'#6b7688',ko:'완료'},
  failed:{c:'#fb7185',ko:'실패'}};
function smeta(s){return STATUS_META[s]||{c:'#6b7688',ko:s};}
function esc(s){return (s||"").replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]))}
function repoShort(r){return (r||'').split('/')[1]||r;}
const REPO_COLORS=['#2dd4bf','#a78bfa','#fbbf24','#60a5fa','#4ade80','#fb7185'];
function repoColor(r){let h=0;for(const ch of (r||''))h=(h*31+ch.charCodeAt(0))>>>0;return REPO_COLORS[h%REPO_COLORS.length];}
function setRepo(r){REPO=r;renderFilter();render();}
function isIssueView(){return VIEW==='epic'||VIEW==='due';}
function viewData(){const src=isIssueView()?ISSUES:DATA;return REPO==='all'?src:src.filter(c=>c.repo===REPO);}
function viewFeedbackData(){return REPO==='all'?FEEDBACK:FEEDBACK.filter(f=>f.repo===REPO);}
function filterSource(){return VIEW==='feedback'?FEEDBACK:isIssueView()?ISSUES:DATA;}
function normalizeRepo(){const src=filterSource();if(REPO!=='all'&&!src.some(x=>x.repo===REPO))REPO='all';}
function renderFilter(){
  normalizeRepo();
  const src=filterSource();
  const repos=[...new Set(src.map(c=>c.repo))].sort();
  const bar=document.getElementById('filterbar');
  let h=`<button class="chip ${REPO==='all'?'on':''}" onclick="setRepo('all')">전체 <b>${src.length}</b></button>`;
  repos.forEach(r=>{const n=src.filter(c=>c.repo===r).length;const col=repoColor(r);
    const on=REPO===r;
    const onStyle=on?(isLight()?`background:${col}2e;color:${darken(col,.5)};border-color:${col}66`:`background:${col};color:#06101f;border-color:${col}`):'';
    h+=`<button class="chip ${on?'on':''}" style="${onStyle}" onclick="setRepo('${r}')"><span class="rdot" style="background:${col}"></span>${esc(repoShort(r))} <b>${n}</b></button>`;});
  bar.innerHTML=h;
}
const VIEW_TABS=[['tLane','lane'],['tAuthor','author'],['tFeedback','feedback'],['tEpic','epic'],['tDue','due'],['tRecap','recap']];
function setView(v){VIEW=v;
  for(const [id,name] of VIEW_TABS)
    document.getElementById(id).classList.toggle('active',v===name);
  document.getElementById('refreshBtn').textContent=isIssueView()?'🔄 이슈 가져오기':'🔄 PR 가져오기';
  document.getElementById('filterbar').style.display=v==='recap'?'none':'';
  renderFilter();render();}
function renderSideCounts(){
  document.getElementById('cLane').textContent=DATA.length;
  document.getElementById('cAuthor').textContent=DATA.length;
  document.getElementById('cFeedback').textContent=FEEDBACK.length;
  document.getElementById('cEpic').textContent=ISSUES.length;
  document.getElementById('cDue').textContent=ISSUES.filter(c=>dueOf(c).date).length;
  document.getElementById('cRecap').textContent=
    ((RECAP.days||[]).find(d=>d.day===ymd(new Date()))||{}).count||0;
}
function forceRender(){render_();}
async function load(){
  const [rb,re,rf,ri,ra,rs,rr]=await Promise.all([fetch('/api/board'),fetch('/api/engines'),fetch('/api/feedback'),fetch('/api/issues'),fetch('/api/authors'),fetch('/api/recap'),fetch('/api/review-defaults')]);
  // 서버가 새 화면 코드로 바뀌었으면(업데이트) 다시 불러온다 — 설정 창을 열어 둔 동안은 기다린다
  const uiv=rb.headers.get('X-Lookout-UI');
  if(uiv&&uiv!==UI_VERSION&&!document.getElementById('ov').classList.contains('show')){location.reload();return;}
  DATA=await rb.json();
  try{FEEDBACK=await rf.json();}catch(e){FEEDBACK=[];}
  try{ISSUES=await ri.json();}catch(e){ISSUES=[];}
  try{AUTHORS=await ra.json();}catch(e){AUTHORS=[];}
  try{RECAP=await rs.json();}catch(e){RECAP={days:[]};}
  try{ENGINES=await re.json();}catch(e){}
  try{RD=await rr.json();}catch(e){}
  if(RESTORE_REPO){REPO=RESTORE_REPO;RESTORE_REPO=null;}
  document.getElementById('sub').textContent=
    isIssueView()?ISSUES.length+'개 이슈':DATA.length+'개 카드';
  renderRdBtn();
  renderSideCounts();
  renderFilter();
  render();
  if(SHOW_MENTIONS)loadMentions();
}
const ENG_NAME={claude:'Claude',codex:'Codex',agy:'Agy'};
const RD_ENGINES=['codex','claude','agy'];
function rdLabel(e,o){return [ENG_NAME[e]||e,(o&&o.model)||`${e} 기본`,o&&o.effort].filter(Boolean).join(' · ');}
// 헤더 버튼 — 자동 리뷰가 지금 무엇으로 도는지. 고른 엔진을 못 쓰면 ⚠ (준비된 다른 엔진으로 돈다)
function renderRdBtn(){const b=document.getElementById('rdBtn');if(!b||!RD||!RD.resolved)return;
  const e=RD.engine,ok=engReady(e);
  b.innerHTML=`🤖 자동 리뷰 <b>${esc(rdLabel(e,RD.resolved[e]))}</b>${ok?'':' <span class="warn">⚠</span>'}`;
  b.title=ok?'자동 리뷰 기본값 — 엔진 · 모델 · effort'
    :`${ENG_NAME[e]||e} 를 지금 쓸 수 없습니다(${engReason(e)}) — 준비된 다른 엔진으로 리뷰합니다`;}
// 고른 모델이 지원하는 effort(codex · agy) — 'latest' 는 목록 1순위, '' 는 그 CLI 기본(codex config.toml · agy 기본)
function rdEfforts(e,model){const o=RD.options[e];
  if(e!=='codex'&&e!=='agy')return o.efforts;
  let slug=model==='latest'?((o.models[0]||{}).slug||''):model;
  if(!slug)slug=(o.config||{}).model||'';
  const m=o.models.find(x=>x.slug===slug);
  if(e==='agy'&&m)return m.efforts;   // agy 목록의 모델은 가진 effort 만 — 없으면(Orchestrator) --effort 를 거부한다
  return m&&m.efforts.length?m.efforts:o.efforts;}
function rdModelOpts(e,cur){
  if(e==='codex'){const o=RD.options.codex;const first=(o.models[0]||{}).slug;
    const opts=[['latest','최신 — 목록 1순위'+(first?` (${first})`:'')],
      ['','codex 기본 — config.toml'+(o.config.model?` (${o.config.model})`:'')],
      ...o.models.map(m=>[m.slug,m.slug])];
    if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+' (목록에 없음)']);
    return opts;}
  // agy 는 `agy models` 를 계열로 묶은 목록 — 기본(빈 값)에 지금 agy 가 쓰는 계열 · effort 를 보인다
  if(e==='agy'){const o=RD.options.agy,b=o.config||{};
    const now=[b.model,b.effort].filter(Boolean).join(' · ');
    const opts=[['','agy 기본'+(now?` (${now})`:'')],...o.models.map(m=>[m.slug,m.slug])];
    if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+(o.models.length?' (목록에 없음)':'')]);
    return [...opts,['__custom','직접 입력…']];}
  // claude 는 목록에서 아니면 직접 입력
  const opts=RD.options[e].models.map(m=>[m,m]);
  if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur]);
  return [...opts,['__custom','직접 입력…']];}
// 빈 effort 가 무엇으로 도는지 — codex 는 config.toml, agy 는 모델도 비워 뒀을 때만 agy 기본 effort 를 안다
function rdEffortOpts(e,model){
  const list=rdEfforts(e,model),cfg=(RD.options[e]||{}).config||{};
  if(!list.length)return [['','없음 — 이 모델은 effort 를 고르지 않습니다']];
  const base=e==='codex'||(e==='agy'&&!model)?cfg.effort||'':'';
  return [['',base?`기본 (${base})`:(e==='codex'?'기본':'모델 기본')],...list.map(x=>[x,x])];}
function rdSaved(){return {engine:RD.engine,claude:RD.claude,codex:RD.codex,agy:RD.agy};}
function rdDirty(){return JSON.stringify(RD_DRAFT)!==JSON.stringify(rdSaved());}
function openReviewDefaults(){
  if(!RD||!RD.options){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  RD_DRAFT=JSON.parse(JSON.stringify(rdSaved()));
  RD_CUSTOM={};
  renderRd();document.getElementById('ov').classList.add('show');}
// 엔진 카드 — 라디오가 '자동 리뷰에 쓸 엔진', 아래 칸은 그 엔진을 쓸 때의 모델 · effort.
// (위에 엔진 버튼을 따로 두면 탭처럼 보여서, 누른 엔진 아래에 다른 엔진 설정이 들어간 것처럼 읽혔다)
function rdNow(e){const d=RD_DRAFT[e];
  return RD[e].model===d.model&&RD[e].effort===d.effort
    ?`실제로 돌 모델: ${esc(rdLabel(e,RD.resolved[e]))}`:'바뀜 — 저장하면 다음 리뷰부터 적용';}
function rdCard(e){const d=RD_DRAFT,on=d.engine===e,ok=engReady(e),cur=d[e];
  const sel=(k,opts,v)=>`<select onchange="rdSet('${e}.${k}',this.value)">`
    +opts.map(([val,t])=>`<option value="${escA(val)}"${val===v?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  const tag=on?'<span class="rdtag">자동 리뷰에 사용</span>'
    :(ok?'':`<span class="rdstate">${esc(engReason(e))}</span>`);
  return `<div class="rdeng${on?' on':''}${ok?'':' off'}">
    <label class="rdhead"><input type="radio" name="rdeng"${on?' checked':''}${ok?'':' disabled'} onchange="rdSet('engine','${e}')">
      <span class="rdname">${ENG_NAME[e]}</span>${tag}</label>
    <div class="rdfields">
      <label>모델${sel('model',rdModelOpts(e,cur.model),RD_CUSTOM[e]?'__custom':cur.model)}${RD_CUSTOM[e]
        ?`<input class="rdin" value="${escA(cur.model)}" placeholder="${e==='claude'?'예: claude-opus-5-5':'모델 이름'}" spellcheck="false" oninput="rdTyped('${e}',this.value)">`:''}</label>
      <label>effort${sel('effort',rdEffortOpts(e,cur.model),cur.effort)}</label>
    </div>
    <div class="rdnow${rdNow(e).startsWith('바뀜')?' dirty':''}" id="rdnow-${e}">${rdNow(e)}</div></div>`;}
function renderRd(){
  const m=document.getElementById('modal');
  m.className='modal rdmodal';
  m.innerHTML=`<span class="close" onclick="closeM()">✕ 닫기</span><h3>🤖 자동 리뷰 기본값</h3>
    ${typeof renderConfigWarningsHtml==='function'?renderConfigWarningsHtml(RD):''}
    <div class="rdlead">새 PR · 새 커밋을 자동 리뷰할 엔진을 하나 고르고, 엔진마다 쓸 모델과 effort 를 정합니다.
      Triage 카드에서 리뷰 버튼을 누르면 그 엔진의 모델로 돕니다.</div>
    ${RD_ENGINES.map(rdCard).join('')}
    ${typeof renderModelCatalogMount==='function'?renderModelCatalogMount():''}
    <div class="rdfoot"><span class="rdhint">저장하면 다음에 시작하는 리뷰부터 적용됩니다. 이미 돌고 있는 리뷰는 시작할 때의 모델로 끝납니다.</span>
      <span class="rdbtns"><button onclick="closeM()">취소</button><button class="go" id="rdSave"${rdDirty()?'':' disabled'} onclick="saveRd(event)">저장</button></span></div>`;
  if(typeof initModelCatalogPanel==='function')initModelCatalogPanel();}
function rdSet(path,v){const d=RD_DRAFT;
  if(path==='engine'){d.engine=v;renderRd();return;}
  const [e,k]=path.split('.');
  if(k==='model'&&v==='__custom')RD_CUSTOM[e]=true;   // 지금 값을 채운 입력 칸을 편다
  else{if(k==='model')RD_CUSTOM[e]=false;d[e][k]=v;}
  if((e==='codex'||e==='agy')&&k==='model'&&d[e].effort&&!rdEfforts(e,d[e].model).includes(d[e].effort))
    d[e].effort='';  // 새 모델이 지원하지 않는 effort 는 기본으로
  renderRd();}
// 직접 입력은 글자마다 다시 그리면 커서가 날아가므로 저장 버튼 · 안내 줄만 고친다
function rdTyped(e,v){RD_DRAFT[e].model=v.trim();
  const n=document.getElementById('rdnow-'+e);
  if(n){n.innerHTML=rdNow(e);n.classList.toggle('dirty',rdNow(e).startsWith('바뀜'));}
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
async function saveRd(e){e.stopPropagation();
  let j={};
  try{const r=await fetch('/api/review-defaults',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(RD_DRAFT)});j=await r.json();}catch(err){}
  if(!j.ok){showToast('저장하지 못했습니다 — 모델 이름을 확인하세요',false);return;}
  try{RD=await (await fetch('/api/review-defaults')).json();}catch(err){}
  renderRdBtn();closeM();
  showToast('저장됨 — 다음 리뷰부터 '+esc(rdLabel(RD.engine,RD.resolved[RD.engine])),false);}
// Triage 카드의 리뷰 버튼 — 지금 쓸 수 있는 엔진만 한 줄로. 못 쓰는 엔진까지 비활성 버튼으로 늘어놓으면
// 카드마다 줄이 하나 더 생긴다(엔진 상태는 🤖 자동 리뷰 창에서 본다)
function reviewButtons(id){
  const ready=['claude','codex','agy'].filter(engReady);
  if(!ready.length)
    return `<div class="engnote">⚠️ 리뷰 엔진 미설정 — <code>claude</code>, <code>codex</code> 또는 <code>agy</code> CLI 로그인이 필요합니다.</div>`;
  return '<div class="rev"><span class="revl">리뷰</span>'+ready.map(e=>
    `<button class="${e}" title="${escA(RD&&RD.resolved?rdLabel(e,RD.resolved[e])+' 로 리뷰':ENG_NAME[e]+' 로 리뷰')}" onclick="act(event,'start',${id},'${e}')">${ENG_NAME[e]}</button>`
  ).join('')+'</div>';
}
async function loadMentions(){
  const r=await fetch('/api/mentions');const M=await r.json();
  const wrap=document.getElementById('mentions');wrap.style.display='';
  const unread=M.filter(m=>m.status==='unread').length;
  let h=`<h2>📢 멘션 / 확인요청 ${unread?`<span class="pill">안읽음 ${unread}</span>`:''}</h2>`;
  if(!M.length){wrap.innerHTML=h+'<div class="mempty">아직 멘션 없음</div>';return;}
  h+='<div class="mlist">';
  M.forEach(m=>{
    const dot=m.status==='unread'?'<span class="unreaddot"></span>':'<span style="width:8px;flex:0 0 auto"></span>';
    const open=m.permalink?`<a class="open" href="${m.permalink}" target="_blank"><button>열기↗</button></a>`:'';
    h+=`<div class="m ${m.status==='unread'?'':'read'}">${dot}
      <div class="body"><div class="meta"><b>@${esc(m.user)}</b> · ${esc(m.channel)}</div>
      <div class="txt">${esc(m.text)}</div></div>
      <div class="acts">${open}
      ${m.status==='unread'?`<button onclick="mAct(${m.id},'read')">읽음</button>`:''}
      <button onclick="mAct(${m.id},'archive')">✕</button></div></div>`;
  });
  wrap.innerHTML=h+'</div>';
}
async function mAct(id,action){
  await fetch('/api/mention-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action,mention_id:id})});
  loadMentions();
}
// 5초 폴링이 보드를 통째로 다시 그린다 — 보드 안에서 타이핑 중이면 그 사이클은 건너뛴다.
function typingInBoard(){
  const a=document.activeElement;
  if(!a||!/^(TEXTAREA|INPUT)$/.test(a.tagName))return false;
  const board=document.getElementById('board');
  return !!(board&&board.contains(a));
}
function render(){
  if(typingInBoard())return;          // 입력 중에는 보드를 건드리지 않는다
  return render_();
}
function render_(){VIEW==='feedback'?renderFeedback():VIEW==='author'?renderByAuthor()
    :VIEW==='epic'?renderEpics():VIEW==='due'?renderDue():VIEW==='recap'?renderRecap():renderLanes(LANES);}
// ── 세션 요약 — 날마다 같은 일을 다룬 세션끼리 묶고, 세션마다 한 줄. 묶음 밖 세션은 잡무 ──
let RECAP={days:[]};
const RC_WD='일월화수목금토';
let RC_DAY='';  // 보고 있는 날 — 5초 새로고침에도 유지, 페이지를 새로 열면 오늘부터
let RC_WANT='';  // #recap/YYYY-MM-DD 로 열렸을 때 — 데이터가 오면 그날로 간다
function rcHm(ts){if(!ts)return '?';const d=new Date(ts*1000);return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');}
function rcDate(day){const [y,m,d]=day.split('-').map(Number);return {m,d,w:RC_WD[new Date(y,m-1,d).getDay()]};}
function rcPr(u){const m=u.match(/\\/([^/]+)\\/pull\\/(\\d+)/);return `<a href="${escA(u)}" target="_blank" title="${escA(u)}">${esc(m?m[1]+'#'+m[2]:u)}</a>`;}
function rcTitle(t){
  const m=(t||'').match(/^([A-Z][A-Z0-9]+-\\d+)\\s+(.+)$/);
  return m?`<span class="rkey">${esc(m[1])}</span><span class="t">${esc(m[2])}</span>`:`<span class="t">${esc(t)}</span>`;
}
function rcSpan(list){
  const s=list.map(x=>x.start).filter(Boolean),e=list.map(x=>x.end).filter(Boolean);
  return s.length&&e.length?rcHm(Math.min(...s))+'–'+rcHm(Math.max(...e)):'';
}
function rcSession(s){
  const repo=s.repo||'';const tip=[repo,s.branch,s.title].filter(Boolean).join(' · ');
  const a=rcHm(s.start),b=rcHm(s.end);
  return `<div class="srow"><span class="stime">${a===b?a:a+'–'+b}</span>`
    +`<span class="ssum">${esc(s.summary||s.title||'(요약 없음)')}</span>`
    +(repo?`<span class="srepo" title="${escA(tip)}">${esc(repo)}</span>`:'<span></span>')
    +`</div>`;
}
function rcStatus(d){
  if(d.status==='none')return ['아직 없음','#9fabbe'];
  if(d.status==='running')return ['만드는 중','#fbbf24'];
  if(d.status==='failed')return ['실패','#fb7185'];
  if(d.status==='empty')return ['세션 없음','#9fabbe'];
  return d.final?['하루 전체','#4ade80']:[rcHm(d.window_end)+'까지','#60a5fa'];
}
function rcChip(d,today){
  const t=rcDate(d.day);
  const sub=d.status==='none'?'아직 없음':d.status==='running'?'만드는 중':d.status==='failed'?'실패':d.status==='empty'?'세션 없음'
    :`세션 ${d.count}`+(d.final?'':` · ${rcHm(d.window_end)}까지`);
  return `<button class="rcday${d.day===RC_DAY?' on':''}" onclick="rcPick('${escA(d.day)}')">`
    +`<b>${String(t.m).padStart(2,'0')}-${String(t.d).padStart(2,'0')} (${t.w})${d.day===today?'<i>오늘</i>':''}</b><span>${esc(sub)}</span></button>`;
}
function rcPick(day){RC_DAY=day;renderRecap();document.getElementById('board').scrollTop=0;}
function rcGroup(g){
  // 완료 · 진행 같은 판정 대신 세션 기록에 있는 사실만 — PR · 생성/머지 · 커밋
  const facts=[...(g.prs||[]).map(rcPr),...(g.marks||[]).map(m=>`<span class="rmark">${esc(m)}</span>`),
    g.commits?`<span>커밋 ${g.commits}</span>`:''].filter(Boolean).join('');
  return `<div class="rgroup"><div class="rtitle">${rcTitle(g.title)}`
    +(facts?`<span class="rfacts">${facts}</span>`:'')+`</div>`
    +(g.summary?`<div class="rsum">${esc(g.summary)}</div>`:'')
    +((g.sessions||[]).length?`<div class="slist">${g.sessions.map(rcSession).join('')}</div>`:'')+`</div>`;
}
function rcDayBody(d,today){
  const t=rcDate(d.day);const [sl,sc]=rcStatus(d);
  const groups=d.groups||[],chores=d.chores||[];
  const span=rcSpan([...groups.flatMap(g=>g.sessions||[]),...chores]);
  let h=`<div class="rchead"><h2>${t.m}월 ${t.d}일 ${t.w}요일</h2>`
    +`<span class="statuspill" style="${pill(sc)}">${d.status==='running'?'<span class="spin"></span> ':''}${esc(sl)}</span>`
    +`<span class="acts"><button onclick="recapGenerate('${escA(d.day)}')" title="세션이 그대로여도 엔진으로 다시 만든다">`
    +`${d.status==='none'?'✨ 지금 만들기':'↻ 다시 만들기'}</button>`
    +(d.count?`<button onclick="recapCopy('${escA(d.day)}')" title="텍스트로 클립보드에 복사">📋 복사</button>`:'')+`</span></div>`;
  const sub=[];
  if(d.count)sub.push(`<span>세션 ${d.count}개${span?' · '+span:''}</span>`);
  if(groups.length)sub.push(`<span>묶음 ${groups.length}</span>`);
  if(chores.length)sub.push(`<span>잡무 ${chores.length}</span>`);
  if(d.model)sub.push(`<span class="model">${esc(d.model)}</span>`);
  h+=`<div class="rcsub">${sub.join('')}</div>`;
  if(d.status==='failed')h+=`<div class="serr">${esc(d.error||'')} (시도 ${d.attempts}회)${d.count?' — 아래는 지난번 요약입니다':''}</div>`;
  if(d.status==='none')h+=`<div class="rcnote">${d.day===today?'오늘':'이날'} 요약이 아직 없습니다. ✨ 지금 만들기를 누르면 지금까지의 세션으로 만듭니다.</div>`;
  else if(d.status==='empty')h+=`<div class="rcnote">이날은 에이전트 세션이 없습니다.</div>`;
  if(groups.length)h+=`<section class="rcsec">${groups.map(rcGroup).join('')}</section>`;
  if(chores.length)h+=`<section class="rcsec"><h3>잡무<span class="n">${chores.length}</span></h3>`
    +`<div class="rgroup rcchore">${chores.map(rcSession).join('')}</div></section>`;
  return h;
}
function renderRecap(){
  const board=document.getElementById('board');const top=board.scrollTop;
  board.className='board stack';
  const R=RECAP||{days:[]};
  const days=[...(R.days||[])];
  if(R.today&&!days.some(d=>d.day===R.today))days.unshift({day:R.today,status:'none',count:0,groups:[],chores:[]});
  if(R.today&&RC_WANT){if(days.some(d=>d.day===RC_WANT))RC_DAY=RC_WANT;RC_WANT='';}
  if(!days.some(d=>d.day===RC_DAY))RC_DAY=(days[0]||{}).day||'';
  const d=days.find(x=>x.day===RC_DAY);
  const on=!!R.enabled;
  // 자동 요약 설정 줄은 날짜 탭과 따로, 그 위에 — 스위치를 맨 앞에 두고 그 뜻을 바로 옆에 쓴다.
  // (날짜 탭 줄 오른쪽 끝에 붙이면 탭이 많을 때 밀려 내려가고, 탭과 설정이 한 덩어리로 읽혔다)
  const desc=on?`<b>${esc(rcWhen(R))}</b> 에 자동으로 만들고 알림을 띄웁니다`
    :`<b>자동으로 만들지 않습니다</b> — 필요할 때 ✨ 지금 만들기로 만드세요`;
  let h=`<div class="rc"><div class="rcbar">`
    +`<button class="rcsw${on?' on':''}" id="rcsw" role="switch" aria-checked="${on}" onclick="recapToggle()"`
    +` title="${on?'누르면 자동 요약을 끕니다 — 만든 요약은 그대로 남습니다':'누르면 자동 요약을 켭니다'}">`
    +`<span class="track"><span class="knob"></span></span>자동 요약 ${on?'켜짐':'꺼짐'}</button>`
    +`<span class="rcdesc" title="${on?`슬롯 ${R.lead||0}분 전에 오늘 것을 갱신하고, 다음 날 첫 슬롯에 지난 날을 하루 전체로 확정합니다`:'꺼져 있어도 ✨ 지금 만들기 · ↻ 다시 만들기는 동작합니다'}">${desc}</span>`
    +`<span class="grow"></span><span class="rcmodel"${rcFallback(R)?` title="고른 엔진(${escA(ENG_NAME[R.settings.engine]||'')})을 지금 쓸 수 없어 이 엔진으로 만듭니다"`:''}>`
    +`${rcFallback(R)?'⚠ ':''}${esc(R.engine||'')}</span>`
    +`<button class="rcmodelbtn" onclick="openRecapSettings()" title="요약에 쓸 엔진 · 모델 · effort">⚙ 엔진 · 모델</button></div>`
    +`<div class="rcnav">${days.map(x=>rcChip(x,R.today)).join('')}</div>`;
  if(d)h+=rcDayBody(d,R.today);
  board.innerHTML=h+`</div>`;board.scrollTop=top;
}
function rcFallback(R){return !!(R.settings&&R.engine_used&&R.settings.engine!==R.engine_used);}
function rcWhen(R){return (R.slots||[]).join(' · ')+(R.weekdays_only?' (평일)':'');}
// 자동 요약 스위치 — 누르는 즉시 저장. 엔진 · 모델 · effort 는 그대로 둔다
async function recapToggle(){
  const s=(RECAP&&RECAP.settings)||null;if(!s){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  const want=!s.enabled,b=document.getElementById('rcsw');if(b)b.disabled=true;
  let j={};
  try{const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({...s,action:'settings',enabled:want})});j=await r.json();}catch(err){}
  if(!j.ok){if(b)b.disabled=false;showToast('바꾸지 못했습니다',false);return;}
  try{RECAP=await (await fetch('/api/recap')).json();}catch(err){}
  if(VIEW==='recap')renderRecap();
  showToast(want?`자동 요약을 켰어요 — ${esc(rcWhen(RECAP))} 에 만들고 알림을 띄웁니다`
    :'자동 요약을 껐어요 — 지금까지 만든 요약은 그대로 남아 있어요',false);}
// ⚙ 엔진 · 모델 — 요약에 쓸 엔진과 엔진마다의 모델 · effort. 카드 · 목록 · 고르는 방식은 자동 리뷰 창과 같다
const RC_ENGINES=['codex','claude','agy'];
let RCS_DRAFT=null,RCS_CUSTOM={};
function rcsSaved(){const s=(RECAP&&RECAP.settings)||{};
  return JSON.parse(JSON.stringify({enabled:!!s.enabled,engine:s.engine||'codex',
    ...Object.fromEntries(RC_ENGINES.map(e=>[e,s[e]||{model:'',effort:''}]))}));}
function rcsDirty(){return JSON.stringify(RCS_DRAFT)!==JSON.stringify(rcsSaved());}
function openRecapSettings(){
  if(!RECAP||!RECAP.settings||!RD||!RD.options){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  RCS_DRAFT=rcsSaved();RCS_CUSTOM={};renderRcs();document.getElementById('ov').classList.add('show');}
function rcsCard(e){const d=RCS_DRAFT,on=d.engine===e,ok=engReady(e),cur=d[e];
  const sel=(k,opts,v)=>`<select onchange="rcsSet('${e}.${k}',this.value)">`
    +opts.map(([val,t])=>`<option value="${escA(val)}"${val===v?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  const tag=on?(ok?'<span class="rdtag">요약에 사용</span>':`<span class="rdstate">${esc(engReason(e))} — 다른 엔진으로 만듭니다</span>`)
    :(ok?'':`<span class="rdstate">${esc(engReason(e))}</span>`);
  return `<div class="rdeng${on?' on':''}${ok?'':' off'}">
    <label class="rdhead"><input type="radio" name="rcseng"${on?' checked':''}${ok?'':' disabled'} onchange="rcsSet('engine','${e}')">
      <span class="rdname">${ENG_NAME[e]}</span>${tag}</label>
    <div class="rdfields">
      <label>모델${sel('model',rdModelOpts(e,cur.model),RCS_CUSTOM[e]?'__custom':cur.model)}${RCS_CUSTOM[e]
        ?`<input class="rdin" value="${escA(cur.model)}" placeholder="${e==='claude'?'예: claude-sonnet-5-5':'모델 이름'}" spellcheck="false" oninput="rcsTyped('${e}',this.value)">`:''}</label>
      <label>effort${sel('effort',rdEffortOpts(e,cur.model),cur.effort)}</label>
    </div></div>`;}
function renderRcs(){
  const m=document.getElementById('modal');m.className='modal rdmodal';
  m.innerHTML=`<span class="close" onclick="closeM()">✕ 닫기</span><h3>🗂 세션 요약 엔진 · 모델</h3>
    <div class="rdlead">요약에 쓸 엔진을 하나 고르고, 엔진마다 쓸 모델과 effort 를 정합니다. 자동으로 만들 때도,
      ✨ 지금 만들기 · ↻ 다시 만들기를 누를 때도 이걸 씁니다. 고른 엔진을 쓸 수 없으면(설치 · 로그인 안 됨) 쓸 수 있는 엔진으로 만듭니다.
      자동 요약을 켜고 끄는 건 바깥의 <b>자동 요약</b> 스위치에서 합니다.</div>
    ${RC_ENGINES.map(rcsCard).join('')}
    <div class="rdfoot"><span class="rdhint">저장하면 다음에 만드는 요약부터 적용됩니다.</span>
      <span class="rdbtns"><button onclick="closeM()">취소</button><button class="go" id="rcsSave"${rcsDirty()?'':' disabled'} onclick="saveRcs(event)">저장</button></span></div>`;}
function rcsSet(path,v){const d=RCS_DRAFT;
  if(path==='engine'){d.engine=v;renderRcs();return;}
  const [e,k]=path.split('.');
  if(k==='model'&&v==='__custom')RCS_CUSTOM[e]=true;   // 지금 값을 채운 입력 칸을 편다
  else{if(k==='model')RCS_CUSTOM[e]=false;d[e][k]=v;}
  if((e==='codex'||e==='agy')&&k==='model'&&d[e].effort&&!rdEfforts(e,d[e].model).includes(d[e].effort))
    d[e].effort='';  // 새 모델이 지원하지 않는 effort 는 기본으로
  renderRcs();}
// 직접 입력은 글자마다 다시 그리면 커서가 날아가므로 저장 버튼만 고친다
function rcsTyped(e,v){RCS_DRAFT[e].model=v.trim();const b=document.getElementById('rcsSave');if(b)b.disabled=!rcsDirty();}
async function saveRcs(e){e.stopPropagation();
  let j={};
  try{const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({...RCS_DRAFT,action:'settings'})});j=await r.json();}catch(err){}
  if(!j.ok){showToast('저장하지 못했습니다 — 모델 이름을 확인하세요',false);return;}
  try{RECAP=await (await fetch('/api/recap')).json();}catch(err){}
  closeM();if(VIEW==='recap')renderRecap();
  showToast('저장됨 — 다음 요약부터 '+esc(RECAP.engine||''),false);}
async function recapGenerate(day){
  const d=(RECAP.days||[]).find(x=>x.day===day);
  if(d&&d.status==='running'){showToast('이미 만드는 중입니다',false);return;}
  try{
    const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action:'generate',day})});
    if(!(await r.json()).ok){showToast('시작하지 못했습니다',false);return;}
  }catch(e){showToast('시작하지 못했습니다',false);return;}
  showToast(`${day.slice(5)} 요약을 만드는 중 — 30초~1분`,true);
  setTimeout(load,1500);
}
async function recapCopy(day){
  const text=((RECAP.days||[]).find(x=>x.day===day)||{}).text||'';let ok=false;
  try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  if(!ok){
    const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
    try{ok=document.execCommand('copy');}catch(e){}
    ta.remove();
  }
  showToast(ok?'복사됨':'복사 실패',false);
}
function renderFeedback(){
  const list=viewFeedbackData();
  const board=document.getElementById('board');board.className='board stack';board.innerHTML='';
  const sec=document.createElement('div');sec.className='sec';
  const inspect=list.filter(f=>f.needs_inspection).length;
  sec.innerHTML=`<h2>🧭 리뷰 피드백 <span class="n">${list.length}</span>${inspect?`<span class="pill">확인 ${inspect}</span>`:''}</h2>`;
  const cc=document.createElement('div');cc.className='mlist';
  if(!list.length)cc.innerHTML='<div class="empty">아직 수집된 피드백 없음</div>';
  list.forEach(f=>cc.appendChild(feedbackItem(f)));
  sec.appendChild(cc);board.appendChild(sec);
}
function feedbackItem(f){
  const el=document.createElement('div');el.className=`m ${f.needs_inspection?'':'read'}`;
  const rc=repoColor(f.repo);const open=f.comment_url?`<a class="open" href="${f.comment_url}" target="_blank" onclick="event.stopPropagation()"><button>댓글↗</button></a>`:'';
  el.innerHTML=`<span class="rdot" style="background:${rc};margin-top:5px"></span>
    <div class="body"><div class="meta"><b>${esc(repoShort(f.repo))}#${f.pr}</b> · ${esc(f.profile)} · ${esc(f.snapshot_type)} · ${esc(f.status)}</div>
    <div class="txt">${esc(f.title||'(제목없음)')}</div>
    <div class="meta">👍 ${f.up||0} · 👎 ${f.down||0} · 😕 ${f.confused||0} · 💬 ${f.replies||0}</div></div>
    <div class="acts">${open}</div>`;
  el.onclick=()=>openFeedbackModal(f);
  return el;
}
// 에픽별 — product-hub 이슈를 에픽 ▸ 태스크로 묶어 **보여주기만** 한다. 소속은 GitHub
// 네이티브 sub-issue 관계(issue_type/parent)를 그대로 쓴다 — 제목 태그로 추정하지 않는다.
// 에픽이 내게 할당되지 않아 카드가 없어도, 자식이 들고 온 parent 정보로 머리글을 세운다.
// 티켓 진행상태 = GitHub Project 의 Status 필드(읽기 전용). 순서는 '지금 고를 것부터'다.
const TICKET_ORDER=['Ready dev','Developing','Acceptance Test','Ready FV',
  'Feature Verification','Ready RT','Regression Test','Ready Deploy','Done',
  'In requirement','Backlog','NextPatch','Next Patch'];
function trank(s){const i=TICKET_ORDER.indexOf(s);return i<0?99:i;}
function tcolor(s){
  if(s==='Ready dev')return '#4ade80';
  if(s==='Backlog'||s==='In requirement')return '#6b7688';
  if(s==='NextPatch'||s==='Next Patch')return '#a78bfa';
  return s?'#60a5fa':'#6b7688';
}
function epicGroups(list){
  const G=new Map();
  const get=k=>{if(!G.has(k))G.set(k,{key:k,head:null,parent:null,rows:[]});return G.get(k);};
  list.forEach(c=>{
    if(c.issue_type==='Epic'){get('n'+c.pr).head=c;return;}   // 에픽은 머리글이지 행이 아니다
    if(c.parent){const g=get('n'+c.parent.number);if(!g.parent)g.parent=c.parent;g.rows.push(c);return;}
    get('none').rows.push(c);
  });
  const out=[...G.values()];
  out.forEach(g=>{
    g.num=g.head?g.head.pr:(g.parent?g.parent.number:0);
    g.rows.sort((a,b)=>trank(a.ticket_status)-trank(b.ticket_status)||b.pr-a.pr);
  });
  // '소속 없음'은 항상 맨 아래, 나머지는 최신 에픽부터
  out.sort((a,b)=>(a.key==='none')-(b.key==='none')||b.num-a.num);
  return out;
}
function tpill(s){return s?`<span class="pill" style="${pill(tcolor(s))}">🎫 ${esc(s)}</span>`:'';}
function epicHead(g){
  if(g.key==='none')
    return `<div class="ehead"><span>📄</span><span class="etitle">소속 없음</span>`
      +`<span class="n">${g.rows.length}</span></div>`;
  const e=g.head,p=g.parent;
  const disp=e?e.display:p.display, title=(e?e.title:p.title)||'(제목없음)', url=(e?e.url:p.url)||'';
  const sub=(e&&e.sub)||{};
  const bits=[];
  if(e)bits.push(tpill(e.ticket_status));
  // GitHub 진행도와 보드 건수는 **다른 수**다(내게 할당 안 된 자식도 세므로) — 출처를 붙여 적는다
  if(sub.total)bits.push(`<span class="pill" title="GitHub 기준 하위 이슈 진행 — 내게 할당되지 않은 것도 포함">GitHub ${sub.done||0}/${sub.total}</span>`);
  if(!e)bits.push(`<span class="pill" title="에픽 자체는 내게 할당되지 않았습니다">보드 밖</span>`);
  const inner=`<span>🎯</span><span class="enum">${esc(disp)}</span><span class="etitle">${esc(title)}</span>`
    +`<span class="n" title="내게 할당된 하위 태스크">${g.rows.length}</span><span class="ebits">${bits.join('')}</span>`;
  return url?`<a class="ehead" href="${esc(url)}" target="_blank">${inner}</a>`:`<div class="ehead">${inner}</div>`;
}
function issueRow(c){
  const el=document.createElement(c.url?'a':'div');el.className='irow';
  if(c.url){el.href=c.url;el.target='_blank';}
  const who=(c.assignees||[]).join(', ');
  el.innerHTML=`<span class="inum">${esc(c.display)}</span>`
    +`<span class="ititle">${esc(c.title)||'(제목없음)'}</span>`
    +`<span class="imeta">${tpill(c.ticket_status)}${c.issue_type&&c.issue_type!=='Task'?`<span class="pill">${esc(c.issue_type)}</span>`:''}`
    +`${who?`<span>${esc(who)}</span>`:''}</span>`;
  return el;
}
function renderEpics(){
  const board=document.getElementById('board');
  const top=board.scrollTop;
  board.className='board stack';board.innerHTML='';
  const groups=epicGroups(viewData());
  if(!groups.length){
    const sec=document.createElement('div');sec.className='sec';
    sec.innerHTML='<div class="empty">가져온 이슈가 없습니다 — config 의 issue_repos 를 확인하세요</div>';
    board.appendChild(sec);return;
  }
  for(const g of groups){
    const sec=document.createElement('div');sec.className='esec';
    sec.innerHTML=epicHead(g);
    if(!g.rows.length){
      const e=document.createElement('div');e.className='empty';e.textContent='내게 할당된 하위 태스크 없음';
      sec.appendChild(e);
    }else{
      const cc=document.createElement('div');cc.className='erows';
      g.rows.forEach(c=>cc.appendChild(issueRow(c)));
      sec.appendChild(cc);
    }
    board.appendChild(sec);
  }
  board.scrollTop=top;
}
// 기한별 — 에픽별과 같은 ISSUES 를 Target date(org issue field)로 묶는다. 읽기 전용.
// 태스크에 기한이 없으면 부모 에픽의 기한을 물려받되 '에픽 기한' 표시로 출처를 밝힌다 —
// 섞어 놓고 말하지 않으면 내가 정한 날짜인지 에픽 일정인지 구분이 안 된다.
const DUE_KEY='lookout_due_range';
let DUE_RANGE=(()=>{try{return localStorage.getItem(DUE_KEY)||'all';}catch(e){return 'all';}})();
function ymd(d){return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');}
function addDays(d,n){const x=new Date(d);x.setDate(x.getDate()+n);return x;}
function dueOf(c){
  if(c.target_date)return {date:c.target_date,inherited:false};
  const p=c.parent&&c.parent.target_date;
  return p?{date:p,inherited:true}:{date:'',inherited:false};
}
function dueRanges(){
  const now=new Date();now.setHours(0,0,0,0);
  const today=ymd(now);
  const wkEnd=ymd(addDays(now,(7-now.getDay())%7));          // 이번 주 일요일까지
  const nwkEnd=ymd(addDays(now,(7-now.getDay())%7+7));
  const moEnd=ymd(new Date(now.getFullYear(),now.getMonth()+1,0));
  return [
    ['all','전체',d=>true],
    ['late','지남',d=>d&&d<today],
    ['week','이번 주',d=>d&&d>=today&&d<=wkEnd],
    ['next','다음 주',d=>d&&d>wkEnd&&d<=nwkEnd],
    ['month','이번 달',d=>d&&d>=today&&d<=moEnd],
    ['later','그 뒤',d=>d&&d>nwkEnd],
    ['none','미지정',d=>!d],
  ];
}
function setDueRange(r){DUE_RANGE=r;try{localStorage.setItem(DUE_KEY,r);}catch(e){}render();}
function dday(date){
  const t=new Date();t.setHours(0,0,0,0);
  const n=Math.round((new Date(date+'T00:00:00')-t)/86400000);
  return n===0?'D-day':n>0?'D-'+n:'D+'+(-n);
}
function dueRow(c,d){
  const el=issueRow(c);
  const meta=el.querySelector('.imeta');
  if(d.inherited)meta.insertAdjacentHTML('afterbegin',`<span class="pill" title="이 티켓엔 기한이 없어 부모 에픽의 Target date 를 썼습니다">에픽 기한</span>`);
  if(c.parent)el.querySelector('.ititle').insertAdjacentHTML('afterend',
    `<span class="iepic" title="${esc(c.parent.title)}">🎯 ${esc(c.parent.display)} ${esc(c.parent.title)}</span>`);
  return el;
}
function renderDue(){
  const board=document.getElementById('board');
  const top=board.scrollTop;
  board.className='board stack';board.innerHTML='';
  const list=viewData().map(c=>({c,d:dueOf(c)}));
  const ranges=dueRanges();
  if(!ranges.some(r=>r[0]===DUE_RANGE))DUE_RANGE='all';
  const bar=document.createElement('div');bar.className='duebar';
  bar.innerHTML=ranges.map(([k,label,f])=>
    `<button class="chip ${DUE_RANGE===k?'on':''}" onclick="setDueRange('${k}')">${label} <b>${list.filter(x=>f(x.d.date)).length}</b></button>`).join('');
  board.appendChild(bar);
  const keep=ranges.find(r=>r[0]===DUE_RANGE)[2];
  const G=new Map();
  list.filter(x=>keep(x.d.date)).forEach(x=>{const k=x.d.date||'';if(!G.has(k))G.set(k,[]);G.get(k).push(x);});
  // 가까운 기한부터, 미지정은 맨 아래
  const keys=[...G.keys()].sort((a,b)=>(!a)-(!b)||a.localeCompare(b));
  if(!keys.length){
    const e=document.createElement('div');e.className='empty';e.textContent='해당 기한의 이슈가 없습니다';
    board.appendChild(e);board.scrollTop=top;return;
  }
  const today=ymd(new Date());
  const WD='일월화수목금토';
  for(const k of keys){
    const rows=G.get(k);
    rows.sort((a,b)=>(a.d.inherited-b.d.inherited)||trank(a.c.ticket_status)-trank(b.c.ticket_status)||b.c.pr-a.c.pr);
    const sec=document.createElement('div');sec.className='esec';
    const head=k
      ?`<div class="ehead${k<today?' late':''}"><span>📅</span><span class="enum">${k} (${WD[new Date(k+'T00:00:00').getDay()]})</span>`
        +`<span class="etitle"></span><span class="n">${rows.length}</span><span class="ebits"><span class="pill">${dday(k)}</span></span></div>`
      :`<div class="ehead"><span>📄</span><span class="etitle">기한 미지정</span><span class="n">${rows.length}</span></div>`;
    sec.innerHTML=head;
    const cc=document.createElement('div');cc.className='erows';
    rows.forEach(x=>cc.appendChild(dueRow(x.c,x.d)));
    sec.appendChild(cc);board.appendChild(sec);
  }
  board.scrollTop=top;
}
function renderLanes(lanes){
  lanes=lanes||LANES;
  const board=document.getElementById('board');
  LANE_SCROLL={left:board.scrollLeft};
  board.querySelectorAll('.col .cards').forEach(cards=>LANE_SCROLL[cards.dataset.lane]=cards.scrollTop);
  const byLane={};lanes.forEach(([k])=>byLane[k]=[]);
  viewData().forEach(c=>{if(byLane[c.status])byLane[c.status].push(c)});
  board.className='board';board.innerHTML='';
  for(const [key,label] of lanes){
    const list=byLane[key]||[];
    const col=document.createElement('div');col.className='col';
    col.innerHTML=`<h2><span class="lh"><span class="dot" style="background:${smeta(key).c}"></span>${label}</span><span class="n">${list.length}</span></h2>`;
    const cc=document.createElement('div');cc.className='cards';cc.dataset.lane=key;
    if(!list.length)cc.innerHTML='<div class="empty">—</div>';
    list.forEach(c=>cc.appendChild(tile(c)));
    col.appendChild(cc);board.appendChild(col);
  }
  board.scrollLeft=LANE_SCROLL.left||0;
  board.querySelectorAll('.col .cards').forEach(cards=>cards.scrollTop=LANE_SCROLL[cards.dataset.lane]||0);
}
function renderByAuthor(){
  const byA={};viewData().forEach(c=>{(byA[c.author||'(unknown)']=byA[c.author||'(unknown)']||[]).push(c)});
  const board=document.getElementById('board');board.className='board stack';board.innerHTML='';
  Object.keys(byA).sort((a,b)=>byA[b].length-byA[a].length).forEach(author=>{
    const list=byA[author];
    const sec=document.createElement('div');sec.className='sec';
    sec.innerHTML=`<h2>👤 ${esc(author)} <span class="n">${list.length}</span><span class="h2r">${autoToggle(author)}</span></h2>`;
    const cc=document.createElement('div');cc.className='cards';
    list.forEach(c=>cc.appendChild(tile(c)));
    sec.appendChild(cc);board.appendChild(sec);
  });
  // 다음 PR 부터 먹는 설정이라, 지금 카드가 없는 사람도 켜고 끌 수 있어야 한다
  if(REPO==='all'){
    const idle=AUTHORS.filter(a=>!byA[a.login]);
    if(idle.length){
      const sec=document.createElement('div');sec.className='sec';
      sec.innerHTML=`<h2>👥 지금 카드 없음 <span class="n">${idle.length}</span></h2><div class="idle">${
        idle.map(a=>`<span class="idlep">@${esc(a.login)} ${autoToggle(a.login)}</span>`).join('')}</div>`;
      board.appendChild(sec);
    }
  }
}
function escA(s){return esc(s).replace(/"/g,'&quot;');}
function autoToggle(login){
  const a=AUTHORS.find(x=>x.login===login);if(!a)return '';
  const tip=(a.auto_review?'자동 리뷰 켜짐 — 새 PR·새 커밋을 Triage 없이 바로 리뷰합니다':'자동 리뷰 꺼짐 — 새 PR 은 Triage 에서 기다립니다')
    +'. repo 정책이 막은 곳(예: product-hub)은 켜도 Triage 로 갑니다. 설정은 DB 에 저장돼 재시작·업데이트 후에도 유지됩니다.';
  return `<button class="artog ${a.auto_review?'on':''}" data-login="${escA(a.login)}" data-on="${a.auto_review?1:0}" title="${escA(tip)}" onclick="toggleAutoReview(event,this)">🤖 자동 리뷰 ${a.auto_review?'ON':'OFF'}</button>`;
}
async function toggleAutoReview(e,btn){e.stopPropagation();
  const login=btn.dataset.login, next=btn.dataset.on!=='1';
  if(next&&!confirm(`@${login} 의 새 PR·새 커밋을 Triage 없이 바로 리뷰할까요?\n리뷰가 끝나면 댓글이 자동으로 나갑니다(dry_run_comments 설정을 따름).\n지금 Triage 에 있는 카드는 그대로입니다 — 필요하면 카드에서 직접 시작하세요.`))return;
  btn.disabled=true;
  let j={};
  try{const r=await fetch('/api/author-setting',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({login,auto_review:next})});j=await r.json();}catch(err){}
  showToast(j.ok?(next?`@${login} 자동 리뷰 켬 — 다음 PR·커밋부터`:`@${login} 자동 리뷰 끔 — 다음 PR 부터 Triage 대기`):'바꿀 수 없습니다',false);
  load();}
function tile(c){
  const el=document.createElement('div');el.className='card';
  const dots=c.findings.map(f=>`<span class="dot ${f.severity||'low'}"></span>`).join('');
  let btns='', xbtn='';
  if(c.status==='triage'){
    btns=reviewButtons(c.id);
    xbtn=`<button class="xbtn" title="목록에서 제외" onclick="ignoreCard(event,${c.id})">✕</button>`;
  }
  if(c.status==='failed'){
    btns=`<div class="btns"><button class="go" onclick="act(event,'retry',${c.id})">↻ 재시도</button></div>`;
    xbtn=`<button class="xbtn" title="목록에서 제외" onclick="ignoreCard(event,${c.id})">✕</button>`;
  }
  if(c.status==='approve_blocked')btns=`<div class="btns"><button class="go" onclick="act(event,'unblock',${c.id})">🔓 승인(Unblock)</button></div>`;
  if((c.kind==='review'&&['commented','lgtm','done'].includes(c.status))||(c.kind==='approve'&&['approve_blocked','done'].includes(c.status)))
    btns+=`<div class="btns"><button class="go" onclick="reReview(event,${c.id})">🔄 재리뷰</button></div>`;
  if(['intake','reviewing','verifying','commenting'].includes(c.status))
    btns=`<div class="btns"><button class="stop" onclick="stopReview(event,${c.id})">🛑 리뷰 중지</button></div>`;
  if(c.dryrun_pending)
    btns+=`<div class="btns"><button class="go" onclick="publishDryRun(event,${c.id})">💬 dry-run 댓글 게시</button></div>`;
  const sm=smeta(c.status);
  el.style.borderLeftColor=stripe(sm.c);
  const statusPill=`<span class="statuspill" style="${pill(sm.c)}">${c.pathway_audit_invalid&&c.status==='commented'?'⚠️ 경로 감사 실패 · 승인 차단':sm.ko}</span>`;
  const enginePill=(c.status!=='triage')?`<span class="pill" title="${escA(rdLabel(c.engine,c))}">${esc(c.model?[c.model,c.effort].filter(Boolean).join(' · '):c.engine)}</span>`:'';
  const clo=c.closure&&(c.closure.resolved||c.closure.dismissed||c.closure.deferred||c.closure.unresolved||c.closure.pending)?`<span class="pill">✅${c.closure.resolved} ↪️${c.closure.deferred||0} ⚠️${c.closure.unresolved} 🧑‍⚖️${c.closure.pending||0}</span>`:'';
  const fb=c.feedback&&(c.feedback.up||c.feedback.down||c.feedback.confused||c.feedback.replies)
    ?`<span class="pill" title="리뷰 피드백 스냅샷">👍${c.feedback.up||0} 👎${c.feedback.down||0} 💬${c.feedback.replies||0}</span>`:'';
  const inspect=c.feedback&&c.feedback.needs_inspection?`<span class="pill" style="${pill('#fbbf24')}">피드백 확인</span>`:'';
  // 운영자가 눌러야 넘어가는 카드는 숫자 하나로 묻히면 안 된다 — 다른 카운터 옆에
  // 🧑‍⚖️2 로만 떠서 '댓글완료' 로 읽혔다(실사용 지적)
  // 칩 하나로 '무엇이 내 차례고 나머지는 왜 조용한가' 를 같이 말한다. 둘로 나눴더니
  // 같은 내용을 다른 말로 두 번 하는 꼴이었다.
  const todo=c.closure&&c.closure.pending||0;
  const dup=c.quiet&&c.quiet.postable||0;
  const gate=(todo||dup)?`<span class="pill" style="${pill(todo?'#a78bfa':'#6b7688')}">${
    todo?`🧑‍⚖️ 내 결정 ${todo}건`:''}${todo&&dup?' · ':''}${dup?`남이 올림 ${dup}`:''}</span>`:'';
  const quiet='';
  const rc=repoColor(c.repo);
  const repoPill=`<span class="repopill" style="${pill(rc)}"><span class="rdot" style="background:${rc}"></span>${esc(repoShort(c.repo))}</span>`;
  el.innerHTML=`${xbtn}<div class="pr">${repoPill} <span class="num">#${c.pr}</span></div>
    <div class="title">${esc(c.title)||'(제목없음)'}</div>
    <div class="row">${statusPill}<span class="pill">${esc(c.author)}</span>${enginePill}${inspect}${gate}</div>
    ${quiet?`<div class="row">${quiet}</div>`:''}
    <div class="row"><span>@${c.head}</span>${dots?`<span class="row">${dots} ${c.findings.length}건</span>`:''}${clo}${fb}</div>
    ${c.error?`<div class="errline ${c.status==='triage'?'warn':''}" title="${esc(c.error)}">${esc(c.error)}</div>`:''}${btns}`;
  el.onclick=()=>openModal(c);
  return el;
}
const SEVC={high:'#fb7185',medium:'#fbbf24',low:'#2dd4bf'};
function openModal(c){
  const m=document.getElementById('modal');const sm=smeta(c.status);
  let html=`<span class="close" onclick="closeM()">✕ 닫기</span>
    <h3>#${c.pr} ${esc(c.title)}</h3>
    <div class="msub">${esc(c.repo)} · @${esc(c.author)} · <code>${c.head}</code>${c.status!=='triage'?' · '+esc(rdLabel(c.engine,c)):''}
      <span class="statuspill" style="${pill(sm.c)}">${sm.ko}</span></div>`;
  if(c.url)html+=`<div class="mlink"><a href="${c.url}" target="_blank">GitHub에서 열기 ↗</a></div>`;
  if(c.error)html+=`<div class="lbl">실패 사유</div><div class="pre">${esc(c.error)}</div>`;
  if(c.closure&&(c.closure.resolved||c.closure.dismissed||c.closure.deferred||c.closure.unresolved||c.closure.pending))
    html+=`<div class="lbl">이전 지적 추적</div><div class="pre">✅ ${c.closure.resolved} 해결 · ⏭️ ${c.closure.dismissed||0} 해명 수용 · ↪️ ${c.closure.deferred||0} 후속 작업 · ⚠️ ${c.closure.unresolved} 미해결 · 🧑‍⚖️ ${c.closure.pending||0} 운영자 판단</div>`;
  if(c.feedback&&(c.feedback.up||c.feedback.down||c.feedback.confused||c.feedback.replies)){
    html+=`<div class="lbl">리뷰 피드백</div><div class="pre">👍 ${c.feedback.up||0} · 👎 ${c.feedback.down||0} · 😕 ${c.feedback.confused||0} · 💬 ${c.feedback.replies||0}${c.feedback.needs_inspection?' · 확인 필요':''}</div>`;
  }
  if(c.findings.length){
    // 5건을 한 줄로 늘어놓고 전부에 🧑‍⚖️ 버튼을 달아 두면, 무엇이 내 차례인지
    // 하나하나 읽어야 안다. '내가 할 일' 을 기준으로 묶는다.
    const mine=f=>['dismiss_pending','defer_pending'].includes(f.status);
    const others=f=>f.comment_id==='exists';
    const groups=[
      {k:'gate', t:'내 결정이 필요합니다', rows:c.findings.filter(mine)},
      {k:'ours', t:'내가 올린 지적', rows:c.findings.filter(f=>!mine(f)&&!others(f))},
      {k:'them', t:'남이 이미 올림 — 할 일 없음', rows:c.findings.filter(f=>!mine(f)&&others(f))},
    ].filter(g=>g.rows.length);
    html+=`<div class="lbl">리뷰 결과 · ${c.findings.length}건</div>`;
    groups.forEach(g=>{
      const open=g.k==='gate'?' open':'';
      html+=`<details class="grp"${open}><summary>${g.k==='gate'?'🧑‍⚖️ ':''}${g.t} · ${g.rows.length}건</summary>`;
      g.rows.forEach(f=>{const sc=SEVC[f.severity]||'#6b7688';
        html+=`<div class="finding" style="border-left-color:${stripe(sc)}">
          <div class="ft">${esc(f.title)}</div>
          <div class="meta">
            <span class="sevtag" style="${pill(sc)}">${esc(f.severity||'?')}</span>
            <span>확신도 ${esc(f.confidence||'?')}</span><span>·</span>
            <code>${esc(f.file||'')}${f.line?(':'+esc(f.line)):''}</code>
            <span class="fstatus">${esc(f.status)}</span>
          </div>
          <div class="pre">${esc(f.problem)}</div>
          ${f.fix?`<div class="lbl2">제안</div><div class="pre">${esc(f.fix)}</div>`:''}
          ${g.k==='them'?`<div class="pre">다른 인스턴스가 같은 지적을 이미 올렸습니다. 같은 말을 반복하지 않으려고 이 묶음에서 뺐고, 작성자는 그쪽 댓글에 답하면 됩니다.</div>`:''}
          ${g.k==='gate'?`<div class="lbl2">작성자가 이렇게 답했습니다</div><div class="pre">${esc(f.decision_evidence||'')}</div>${f.status==='defer_pending'?`<div class="lbl2">후속 참조</div><div class="pre">${esc(f.decision_follow_up||'후속 참조 없음')}</div>`:''}<div class="btns"><button class="go" onclick="acceptAuthorDecision(event,${f.id},'accept_author_decision')">🧑‍⚖️ 이 답변 수용</button></div>`:''}
          ${f.status==='deferred'||f.status==='dismissed'?`<div class="lbl2">작성자 결정 근거</div><div class="pre">${esc(f.decision_evidence||'')}</div>`:''}
          ${g.k==='ours'&&['posted','confirmed','unresolved'].includes(f.status)?`<div class="btns"><button class="go" onclick="acceptAuthorDecision(event,${f.id},'operator_dismiss')">🙅 내가 접기 (오탐·불필요)</button></div>`:''}
        </div>`});
      html+='</details>';
    });
  }else html+='<p class="sub">아직 finding 없음</p>';
  if(c.comments.length){html+='<div class="lbl">게시된 / 게시될 댓글</div>';
    c.comments.forEach(cm=>{const pending=(cm.type==='comment_dryrun'&&c.dryrun_pending);
      html+=`<div class="cmt">${esc(cm.body)}</div>${cm.url?`<div class="msub"><a href="${cm.url}" target="_blank">${esc(cm.url)}</a></div>`:`<div class="msub">${pending?'(dry-run · 미게시)':'(dry-run preview)'}</div>`}`});
    if(c.dryrun_pending)
      html+=`<div class="btns"><button class="go" onclick="publishDryRun(event,${c.id})">💬 dry-run 댓글 게시</button></div>`;}
  m.className='modal';
  m.innerHTML=html;document.getElementById('ov').classList.add('show');
}
function openFeedbackModal(f){
  const m=document.getElementById('modal');const rc=repoColor(f.repo);
  let html=`<span class="close" onclick="closeM()">✕ 닫기</span>
    <h3>${esc(repoShort(f.repo))}#${f.pr} 리뷰 피드백</h3>
    <div class="msub">${esc(f.repo)} · card #${f.card_id} · snapshot #${f.id}
      <span class="statuspill" style="${pill(f.needs_inspection?'#fbbf24':'#4ade80')}">${f.needs_inspection?'확인 필요':'수집됨'}</span></div>
    <div class="row"><span class="repopill" style="${pill(rc)}"><span class="rdot" style="background:${rc}"></span>${esc(f.profile)}</span><span class="pill">${esc(f.snapshot_type)}</span><span class="pill">${esc(f.status)}</span></div>
    <div class="title" style="margin-top:12px">${esc(f.title)||'(제목없음)'}</div>
    <div class="lbl">반응</div><div class="pre">👍 ${f.up||0} · 👎 ${f.down||0} · 😕 ${f.confused||0} · 💬 ${f.replies||0}</div>`;
  if(f.comment_url)html+=`<div class="mlink"><a href="${f.comment_url}" target="_blank">GitHub 댓글 열기 ↗</a></div>`;
  html+=`<div class="lbl">API</div><div class="pre">/api/feedback/${f.id}</div>`;
  m.className='modal';
  m.innerHTML=html;document.getElementById('ov').classList.add('show');
}
function closeM(){if(typeof closeGuidelinesModal==='function')closeGuidelinesModal();document.getElementById('ov').classList.remove('show')}
document.getElementById('ov').onclick=e=>{if(e.target.id==='ov')closeM()};
const ACT_MSG={start:'리뷰 시작 — 곧 분석을 시작합니다 ⏳',rereview:'재리뷰 시작 — 곧 분석을 시작합니다 🔄',unblock:'승인 진행 중 🔓',ignore:'목록에서 제외됨',stop:'리뷰 중지됨 🛑'};
async function act(e,action,id,engine){e.stopPropagation();
  showToast(ACT_MSG[action]||'처리됨', action!=='ignore');
  let j={};
  try{const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action,card_id:id,engine:engine||'claude'})});j=await r.json();}catch(err){}
  if(['start','rereview'].includes(action)&&j&&j.ok===false)
    showToast(action==='rereview'?'재리뷰를 시작할 수 없습니다 — PR/head 상태를 확인하세요':'시작할 수 없습니다 — '+(engine?engReason(engine)||'엔진 상태 확인':'엔진 상태 확인'),false);
  load();}
function showToast(msg,spin){
  let t=document.getElementById('toast');
  if(!t){t=document.createElement('div');t.id='toast';t.className='toast';document.body.appendChild(t);}
  t.innerHTML=(spin?'<span class="spin"></span>':'')+msg;
  t.classList.add('show');clearTimeout(window._tt);
  window._tt=setTimeout(()=>t.classList.remove('show'),2600);
}
function stopReview(e,id){e.stopPropagation();
  if(confirm('이 리뷰를 강제 중지할까요? (진행 중인 분석을 종료하고 목록에서 제외)'))act(e,'stop',id);}
function reReview(e,id){e.stopPropagation();
  if(confirm('커밋 변경 없이 현재 head를 다시 리뷰할까요? 기존 승인 대기 게이트는 취소됩니다.'))act(e,'rereview',id);}
function ignoreCard(e,id){e.stopPropagation();
  if(confirm('이 PR을 목록에서 제외할까요? (리뷰하지 않음)'))act(e,'ignore',id);}
function publishDryRun(e,id){e.stopPropagation();
  if(confirm('dry-run 댓글을 실제 GitHub PR 댓글로 게시할까요?'))act(e,'publish_dryrun',id);}
async function acceptAuthorDecision(e,id,action){e.stopPropagation();
  if(!confirm(action==='operator_dismiss'?'이 지적을 운영자 판단으로 직접 수용할까요?':'작성자의 미반영/후속 결정을 수용할까요? 이 지적은 더 이상 LGTM을 막지 않습니다.'))return;
  const r=await fetch('/api/finding-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action,finding_id:id})});
  const j=await r.json();showToast(j.ok?'작성자 결정 수용됨':'수용할 수 없습니다',false);closeM();load();}
async function refresh(){
  const b=document.getElementById('refreshBtn');const old=b.textContent;
  b.textContent='가져오는 중…';b.disabled=true;
  try{
    const r=await fetch('/api/refresh',{method:'POST',
      headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({scope:isIssueView()?'issues':'review'})});const j=await r.json();
    await load();
    b.textContent=j.added>0?`+${j.added}건 추가`:'최신 상태';
  }catch(e){b.textContent='실패';}
  setTimeout(()=>{b.textContent=old;b.disabled=false;},1800);
}
// 알림을 누르면 #recap(/YYYY-MM-DD) 으로 열린다 — 날짜가 있으면 그날을 연다.
// Lookout.app 창이 이미 떠 있으면 페이지를 다시 읽지 않고 hash 만 바뀌므로 hashchange 도 본다.
function openFromHash(){const m=location.hash.match(/^#recap(?:\/(\d{4}-\d{2}-\d{2}))?$/);if(m){if(m[1])RC_WANT=m[1];setView('recap');}}
openFromHash();addEventListener('hashchange',openFromHash);
// 앱(macapp)이 화면 프로세스를 갈아 끼울 때 넘겨준 보기 상태(VIEW/REPO)를 되살린다.
// JS 의 location.reload() 는 같은 WebContent 프로세스를 다시 써서 쌓인 그래픽 메모리가 안 풀렸다(2026-11-25 측정).
let RESTORE_REPO=null;
try{const s=JSON.parse(sessionStorage.getItem('lookout_restore')||'null');
  sessionStorage.removeItem('lookout_restore');
  // REPO 는 데이터가 온 뒤에 되돌린다 — 지금 setView 하면 빈 목록 기준 normalizeRepo 가 'all' 로 덮는다
  if(s){RESTORE_REPO=s.REPO||null;setView(s.VIEW||'lane');}}catch(e){}
// 앱이 화면 프로세스를 갈아 끼우기 전에 묻는다 — 저장 안 한 입력이 페이지 어디에든 있으면 미룬다.
// 글자 칸은 그려진 값(defaultValue)에서 바뀌었는지로 본다 — 접힌 패널에 숨은 칸도 다시 펼치면 그대로라 센다.
// 체크박스·라디오와 화면에 없는 초안은 각 기능의 dirty 판정으로 본다. 설정 창은 열려 있을 때만 — 닫으면 버린 것이다.
window.lookoutBusy=()=>{
  const shown=id=>{const e=document.getElementById(id);return !!e&&e.getClientRects().length>0;};
  return [...document.querySelectorAll('textarea,input')].some(e=>(e.tagName==='TEXTAREA'||/^(text|search|url|email|number|tel)$/.test(e.type))&&e.value!==e.defaultValue)
    ||(shown('rdSave')&&rdDirty())||(shown('rcsSave')&&rcsDirty())||!!(window.glBusy&&window.glBusy());};
load();setInterval(load,5000);
</script><script src="/static/guidelines.js?v=__UI_VERSION__"></script></body></html>"""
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
            html = (HTML.replace("__LANES__", json.dumps(LANES, ensure_ascii=False))
                    .replace("__UI_VERSION__", UI_VERSION))
            self._send(200, html, "text/html; charset=utf-8")
        elif path == "/api/board":
            self._send(200, json.dumps(build_board(), ensure_ascii=False))
        elif path == "/api/diagnostic":
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            try:
                keys_q = [key for key in ("id", "card_id") if key in params]
                if len(keys_q) != 1 or len(params[keys_q[0]]) != 1:
                    raise ValueError("expected id or card_id")
                key = keys_q[0]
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
            if not mutation_allowed(self.client_address[0], "1", self.headers.get("Origin", ""),
                                    self.headers.get("Host", "")):
                self._send(403, '{"ok":false}')
                return
            self._send(200, json.dumps(build_settings(), ensure_ascii=False))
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
        config.reload_if_changed()
        diagnostic_action = _DIAGNOSTIC_ACTIONS.get(self.path)
        if diagnostic_action:
            self._do_diagnostic_post(diagnostic_action)
            return
        digest_action = _DIGEST_ACTIONS.get(self.path)
        if digest_action:
            self._do_digest_post(digest_action)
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
        if self.path == "/api/settings":
            ok = do_settings(data)
            self._send(200 if ok else 400, json.dumps({"ok": ok, **(build_settings() if ok else {"error": "invalid_request"})}, ensure_ascii=False))
            return
        if self.path == "/api/refresh":
            self._send(200, json.dumps(refresh_poll(data.get("scope", "review"))))
            return
        if self.path == "/api/action":
            ok = do_action(data.get("action"), int(data.get("card_id", 0)),
                           data.get("engine", "claude"))
        elif self.path == "/api/finding-action":
            ok = do_finding_action(data.get("action"), int(data.get("finding_id", 0)))
        elif self.path == "/api/mention-action":
            ok = do_mention_action(data.get("action"), int(data.get("mention_id", 0)))
        elif self.path == "/api/author-setting":
            ok = do_author_setting(data.get("login"), data.get("auto_review"))
        elif self.path == "/api/review-defaults":
            ok = do_review_defaults(data)
        elif self.path == "/api/recap":
            ok = do_recap(data)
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
        fn = {
            "start": diagnostic.start_diagnostic,
            "cancel": diagnostic.cancel_diagnostic,
            "post": diagnostic.post_diagnostic,
            "reconcile": diagnostic.reconcile_diagnostic,
        }[action]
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


def main():
    db.init()
    with db.connect() as c:
        diagnostic.recover_orphans(c)
        comment_digest.recover_orphans(c)
    server = ThreadingHTTPServer((DASHBOARD_HOST, PORT), Handler)
    print(f"[dashboard] http://{DASHBOARD_HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
