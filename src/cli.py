"""Operator CLI.

  python -m src.cli status            board summary
  python -m src.cli list [status]     list cards (optionally by lane)
  python -m src.cli findings <card>   findings for a review card
  python -m src.cli logs [n]          recent events
  python -m src.cli start <card> [claude|codex|agy]   start review on a triaged PR
  python -m src.cli ignore <card>     dismiss a triaged PR from the list
  python -m src.cli unblock <card>    approve a blocked approve-gate card
  python -m src.cli override-partial-review <card>  clear partial_review LGTM blocker for card head
  python -m src.cli override-sync-check <card>      clear sync_human_check LGTM blocker for card head
  python -m src.cli export-guidelines [--format skill|rules] [--role both|reviewer|author] [--target generic|claude|codex|agy] [--domains all|core-only|<types>] [--out <path>]
  python -m src.cli publish-dryrun <card>  post a dry-run comment to GitHub
  python -m src.cli feedback-snapshot <card>  capture feedback for one card
  python -m src.cli feedback-weekly   capture weekly open-PR feedback samples
  python -m src.cli tick              run one maintenance tick now
  python -m src.cli recap [YYYY-MM-DD]       (re)make that day's session recap now (default today)
  python -m src.cli recap show [YYYY-MM-DD]  print a day's recap (default today and yesterday)
"""
import json
import sys

from . import approver, commenter, db, engines, feedback, tick
from .config import CFG


def _fmt_ts(ts):
    import datetime
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def cmd_status():
    db.init()
    with db.connect() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM cards GROUP BY status ORDER BY status").fetchall()
        print("== Board ==")
        for r in rows:
            print(f"  {r['status']:<16} {r['n']}")
        blocked = c.execute(
            "SELECT id, repo, pr_number, head_sha FROM cards WHERE kind='approve' AND blocked=1 AND status='approve_blocked'"
        ).fetchall()
        if blocked:
            print("\n== Approve gates waiting (run: unblock <id>) ==")
            for b in blocked:
                print(f"  #{b['id']} {b['repo']}#{b['pr_number']} @{b['head_sha'][:10]}")


def cmd_list(status=None):
    db.init()
    with db.connect() as c:
        if status:
            rows = c.execute("SELECT * FROM cards WHERE status=? ORDER BY updated_at DESC", (status,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM cards ORDER BY updated_at DESC LIMIT 50").fetchall()
        for r in rows:
            blk = " [BLOCKED]" if r["blocked"] else ""
            print(f"#{r['id']:<4} {r['kind']:<7} {r['status']:<16} {r['repo']}#{r['pr_number']} @{(r['head_sha'] or '')[:10]}{blk}")


def cmd_findings(card_id):
    db.init()
    with db.connect() as c:
        rows = db.findings_for_card(c, int(card_id))
        for f in rows:
            print(f"[{f['status']}] {f['severity']}/{f['confidence']} {f['file']}:{f['line']} — {f['title']}")


def cmd_logs(n=30):
    db.init()
    with db.connect() as c:
        rows = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(n),)).fetchall()
        for r in reversed(rows):
            detail = f" {r['detail']}" if r["detail"] else ""
            print(f"{_fmt_ts(r['ts'])} {r['type']:<22} {r['key'] or ''}{detail}")


def cmd_start(card_id, engine="claude"):
    if engine not in engines.ENGINES:
        print(f"engine must be one of: {', '.join(engines.ENGINES)}")
        return
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["kind"] != "review" or card["status"] != "triage":
            print("not a triaged review card")
            return
        db.set_engine(c, card["id"], engine)
        db.set_status(c, card["id"], "intake")
        db.log_event(c, "operator_start", card["key"], {"engine": engine})
        print(f"started review on #{card_id} with {engine}; runs on next tick")


def cmd_ignore(card_id):
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card:
            print("no such card")
            return
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "operator_ignore", card["key"])
        print(f"ignored #{card_id}")


def cmd_stop(card_id):
    from . import worktree
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["status"] not in ("intake", "reviewing", "verifying", "commenting"):
            print("not an active review card")
            return
        repo, pr = card["repo"], card["pr_number"]
        db.set_status(c, card["id"], "archived")
        db.log_event(c, "review_stopped", card["key"], {"from": card["status"]})
    worktree.kill_review_process(repo, pr)
    print(f"stopped review #{card_id} ({repo}#{pr}) — LLM 프로세스 종료 + archived")


def cmd_unblock(card_id):
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["kind"] != "approve":
            print("not an approve card")
            return
        if card["status"] != "approve_blocked":
            # M3: archived·done·approving 게이트를 다시 approving 으로 덮어쓰지 않는다.
            print(f"cannot unblock #{card_id}: status is {card['status']} (only approve_blocked)",
                  file=sys.stderr)
            return
        # N2: known blocker 면 대시보드와 같은 hold(게이트 archive + review 복귀)를 즉시 수행하고 사유를 알린다.
        held = approver.hold_unblock_if_blocked(c, card)
        if held["blockers"]:
            foreign = db.open_foreign_blocking_findings_count(c, card["repo"], card["pr_number"])
            print(f"refused #{card_id}: 잔여 차단 조건 — {approver.blocker_labels(held['blockers'], foreign)}"
                  f" · {approver.hold_notice(held['review_restored'])}", file=sys.stderr)
            return
        # M4: 댓글은 DRYRUN 인데 승인은 실제로 나가는 분리 운용을 클릭 시점에 알린다.
        dry_n = approver.gate_dryrun_findings_count(c, card)
        approve_mode = "승인도 DRYRUN" if CFG.get("dry_run_approve") else "승인은 실제 전송"
        if dry_n is None:
            print(f"warning: 미게시 DRYRUN 지적 확인 불가(근거 review 미해석) · {approve_mode}", file=sys.stderr)
        elif dry_n:
            print(f"warning: 미게시 DRYRUN 지적 {dry_n}건 · {approve_mode}", file=sys.stderr)
        if not db.gate(c, card, "approving", blocked=0, event="operator_unblock"):
            print(f"cannot unblock #{card_id}: gate changed concurrently", file=sys.stderr)
            return
        print(f"unblocked #{card_id}; will be re-verified + approved on next tick")


def cmd_publish_dryrun(card_id):
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["kind"] != "review":
            print("not a review card")
            return
        if commenter.publish_dryrun(c, card):
            print(f"published dry-run comment for #{card_id} ({card['repo']}#{card['pr_number']})")
        else:
            print("no dry-run comment to publish")


def cmd_override_partial_review(card_id):
    from . import dashboard
    db.init()
    if dashboard.do_action("override_partial_review", int(card_id)):
        print(f"overrode partial_review for #{card_id}")
    else:
        print(f"cannot override partial_review for #{card_id} (must be a commented review card)")


def cmd_drain_coverage(card_id):
    from . import dashboard
    db.init()
    if dashboard.do_action("drain_coverage", int(card_id)):
        print(f"queued coverage drain for #{card_id}")
    else:
        print(f"cannot drain coverage for #{card_id} (must be a commented partial_review card)")


def cmd_override_sync_check(card_id):
    from . import dashboard
    db.init()
    if dashboard.do_action("override_sync_human_check", int(card_id)):
        print(f"overrode sync_human_check for #{card_id}")
    else:
        print(f"cannot override sync_human_check for #{card_id} (must be a commented review card)")


def cmd_export_guidelines(rest):
    import argparse
    from . import guidelines

    ap = argparse.ArgumentParser(prog="hermes export-guidelines")
    ap.add_argument("--format", dest="fmt", default="skill", choices=("skill", "rules"))
    ap.add_argument("--role", default="both", choices=("both", "reviewer", "author"))
    ap.add_argument("--target", default="generic", choices=("generic", "claude", "codex", "agy"))
    ap.add_argument("--domains", default="all")
    ap.add_argument("--name", dest="skill_name", default=None)
    ap.add_argument("--out", dest="out_path", default=None)
    args = ap.parse_args(rest)

    policy = guidelines.load_policy()
    res = guidelines.export_agent_bundle(
        policy,
        fmt=args.fmt,
        role=args.role,
        target=args.target,
        domains=args.domains,
        out_path=args.out_path,
        skill_name=args.skill_name,
    )
    if args.out_path:
        print(
            f"exported {res['format']} bundle (role={res['role']}, target={res['target']}, "
            f"hash={res['guidelines_hash'][:12]}, files={len(res['written_files'])}) -> {args.out_path}"
        )
    elif res["format"] == "rules":
        print(res["content"], end="")
    else:
        print(res["skill_md"], end="")


def cmd_feedback_snapshot(card_id):
    db.init()
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if not card or card["kind"] != "review":
            print("not a review card")
            return
        rows = feedback.snapshot_card(c, card, "manual")
        print(f"captured {len(rows)} feedback snapshot(s) for #{card_id}")


def cmd_feedback_weekly():
    db.init()
    with db.connect() as c:
        n = feedback.weekly_open(c)
    print(f"captured {n} weekly feedback snapshot(s)")


def cmd_recap(rest):
    import datetime
    from . import recap
    if rest[:1] == ["show"]:
        db.init()
        today = datetime.date.today()
        days = rest[1:2] or [(today - datetime.timedelta(days=1)).isoformat(), today.isoformat()]
        with db.connect() as c:
            for day in days:
                row = recap.get(c, day)
                if not row:
                    print(f"== {day}: no recap\n")
                    continue
                print(f"== [{row['status']}] {row['model'] or ''}")
                print(recap.recap_text(recap.view(row)) + (f"\n{row['error']}" if row["error"] else ""))
                print()
    elif len(rest) <= 1:
        print(f"recap: {recap.run_now(rest[0] if rest else None)}")
    else:
        print(__doc__)


def main(argv):
    if not argv:
        print(__doc__)
        return
    cmd, *rest = argv
    if cmd == "status":
        cmd_status()
    elif cmd == "list":
        cmd_list(rest[0] if rest else None)
    elif cmd == "findings":
        cmd_findings(rest[0])
    elif cmd == "logs":
        cmd_logs(rest[0] if rest else 30)
    elif cmd == "start":
        cmd_start(rest[0], rest[1] if len(rest) > 1 else "claude")
    elif cmd == "ignore":
        cmd_ignore(rest[0])
    elif cmd == "stop":
        cmd_stop(rest[0])
    elif cmd == "unblock":
        cmd_unblock(rest[0])
    elif cmd == "publish-dryrun":
        cmd_publish_dryrun(rest[0])
    elif cmd == "override-partial-review":
        cmd_override_partial_review(rest[0])
    elif cmd == "drain-coverage":
        cmd_drain_coverage(rest[0])
    elif cmd == "override-sync-check":
        cmd_override_sync_check(rest[0])
    elif cmd == "export-guidelines":
        cmd_export_guidelines(rest)
    elif cmd == "feedback-snapshot":
        cmd_feedback_snapshot(rest[0])
    elif cmd == "feedback-weekly":
        cmd_feedback_weekly()
    elif cmd == "recap":
        cmd_recap(rest)
    elif cmd == "tick":
        tick.main()
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
