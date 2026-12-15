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
  python -m src.cli models list|validate [--json]
  python -m src.cli guidelines status|init-custom|validate|reset|preview|test ...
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


def cmd_models(rest):
    import argparse
    from . import model_catalog

    if not rest or rest[0] not in ("list", "validate"):
        print("usage: hermes models <list|validate> [--json]", file=sys.stderr)
        sys.exit(2)
    sub, *sub_rest = rest
    ap = argparse.ArgumentParser(prog=f"hermes models {sub}")
    ap.add_argument("--json", dest="as_json", action="store_true")
    args = ap.parse_args(sub_rest)

    if sub == "list":
        cat = model_catalog.load_catalog()
        out = {
            "source": model_catalog.catalog_source(),
            "warning": model_catalog.catalog_warning(),
            "catalog": cat,
        }
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        print(f"source: {out['source']}")
        if out["warning"]:
            print(f"warning: {out['warning']}")
        print("claude models:", ", ".join((cat.get("engines") or {}).get("claude", {}).get("models") or []))
        print("agy fallback models:", ", ".join((cat.get("engines") or {}).get("agy", {}).get("fallback_models") or []))
        print("effort_contracts:")
        for model, efforts in sorted((cat.get("effort_contracts") or {}).items()):
            print(f"  {model}: {', '.join(efforts)}")
        print("agy_family_contracts:")
        for prefix, efforts in sorted((cat.get("agy_family_contracts") or {}).items()):
            print(f"  {prefix}*: {', '.join(efforts)}")
        return

    # validate
    custom_path = model_catalog._custom_path()
    issues = []
    if custom_path.is_file():
        try:
            raw = json.loads(custom_path.read_bytes(), object_pairs_hook=model_catalog._unique_keys)
            model_catalog.validate_custom_catalog(raw)
        except (OSError, ValueError, RecursionError) as exc:
            issues.append({"severity": "error", "file": str(custom_path), "message": str(exc)})
    out = {
        "ok": not issues,
        "custom_path": str(custom_path),
        "exists": custom_path.is_file(),
        "source": model_catalog.catalog_source(),
        "warning": model_catalog.catalog_warning(),
        "issues": issues,
    }
    if args.as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif out["ok"]:
        print(f"OK ({out['source']})")
    else:
        for item in issues:
            print(f"[error] {item['file']}: {item['message']}", file=sys.stderr)
    if not out["ok"]:
        sys.exit(1)


def cmd_guidelines(rest):
    import argparse
    import os
    from pathlib import Path
    from . import config, guideline_store, guideline_test, guidelines

    if not rest or rest[0] not in ("status", "init-custom", "validate", "reset", "preview", "test"):
        print("usage: hermes guidelines <status|init-custom|validate|reset|preview|test> ...", file=sys.stderr)
        sys.exit(2)
    sub, *sub_rest = rest

    if sub == "status":
        ap = argparse.ArgumentParser(prog="hermes guidelines status")
        ap.add_argument("--json", dest="as_json", action="store_true")
        args = ap.parse_args(sub_rest)
        store = guideline_store.default_store()
        st = guideline_store.guidelines_status()
        policy = store.load_policy()
        ghash = guidelines.guidelines_hash(policy)
        files = store.list_files()
        overrides = [f for f in files if f["source"] in ("override", "custom")]
        out = {
            **st,
            "guidelines_hash": ghash,
            "override_dir": str(store.override_dir) if store.override_dir else None,
            "override_count": len(overrides),
            "overrides": overrides,
        }
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        print(f"source: {out['guidelines_source']}")
        print(f"hash:   {ghash[:16]}")
        if out["override_dir"]:
            print(f"custom: {out['override_dir']}")
        if out["guidelines_warning"]:
            print(f"warning: {out['guidelines_warning']}")
        if overrides:
            print(f"overrides ({len(overrides)}):")
            for item in overrides:
                print(f"  [{item['source']}] {item['path']}")
        else:
            print("overrides: (none)")
        return

    if sub == "init-custom":
        ap = argparse.ArgumentParser(prog="hermes guidelines init-custom")
        ap.add_argument("--dir", dest="custom_dir", default=None)
        ap.add_argument("--json", dest="as_json", action="store_true")
        args = ap.parse_args(sub_rest)
        res = guideline_store.init_custom_dir(args.custom_dir)
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        print(f"initialized custom guidelines dir: {res['guidelines_dir']}")
        for path in res["created"]:
            print(f"  + {path}")
        if not res["created"]:
            print("  (already initialized — existing files preserved)")
        return

    if sub == "validate":
        ap = argparse.ArgumentParser(prog="hermes guidelines validate")
        ap.add_argument("--override-dir", default=None)
        ap.add_argument("--json", dest="as_json", action="store_true")
        args = ap.parse_args(sub_rest)
        if args.override_dir:
            builtin_dir = Path(os.path.realpath(config.path("guidelines")))
            ov_dir = Path(os.path.realpath(os.path.expanduser(args.override_dir)))
            store = guideline_store.GuidelineStore(builtin_dir, ov_dir, lkg_path=None)
        else:
            store = guideline_store.default_store()
        issues = store.validate()
        if not any(i.get("severity") == "error" for i in issues):
            policy = store.load_policy()
            issues.extend(guideline_test.run_regex_smoke_in_subprocess(guideline_test.collect_policy_regexes(policy)))
        ok = not any(i.get("severity") == "error" for i in issues)
        out = {"ok": ok, "issues": issues}
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif ok:
            print(f"OK ({len(issues)} warning(s))")
            for i in issues:
                print(f"  [{i['severity']}] {i['file']} {i['field']}: {i['message']}")
        else:
            for i in issues:
                print(f"  [{i['severity']}] {i['file']} {i['field']}: {i['message']}", file=sys.stderr)
        if not ok:
            sys.exit(1)
        return

    if sub == "reset":
        ap = argparse.ArgumentParser(prog="hermes guidelines reset")
        ap.add_argument("rel_path")
        args = ap.parse_args(sub_rest)
        removed = guideline_store.default_store().delete_file(args.rel_path)
        if removed:
            print(f"reset {args.rel_path} to builtin")
        else:
            print(f"no override found for {args.rel_path}")
        return

    if sub == "preview":
        ap = argparse.ArgumentParser(prog="hermes guidelines preview")
        ap.add_argument("repo")
        ap.add_argument("pr", type=int)
        ap.add_argument("--override-dir", default=None)
        ap.add_argument("--no-custom", action="store_true")
        ap.add_argument("--diff-file", default=None)
        ap.add_argument("--title", default="")
        ap.add_argument("--engine", default=None, choices=engines.ENGINES)
        ap.add_argument("--show-prompt", action="store_true")
        ap.add_argument("--json", dest="as_json", action="store_true")
        args = ap.parse_args(sub_rest)
        diff_text = Path(args.diff_file).read_text(encoding="utf-8") if args.diff_file else None
        res = guideline_test.preview_review_plan(
            repo=args.repo,
            pr_number=args.pr,
            title=args.title,
            diff_text=diff_text,
            override_dir=args.override_dir,
            engine=args.engine,
            no_custom=args.no_custom,
            offline=bool(args.diff_file),
        )
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif not res.get("ok"):
            for i in res.get("validation") or []:
                print(f"[{i['severity']}] {i['file']} {i['field']}: {i['message']}", file=sys.stderr)
            sys.exit(1)
        else:
            cls = res["classification"]
            dom = res["domains"]
            diff = res["builtin_diff_summary"]
            print(f"PR: {args.repo}#{args.pr} | hash={res['guidelines_hash'][:12]} ({res['guidelines_source']})")
            print(f"tier: {cls['tier']} ({cls['tier_reason']})")
            print(f"types: {', '.join(cls['pr_types']) or '(none)'} | risks: {', '.join(cls['risk_signals']) or '(none)'}")
            print(f"domains included: {', '.join(dom['included']) or '(none)'}")
            if dom["disabled"]:
                print(f"domains disabled: {', '.join(dom['disabled'])}")
            for s in res["resolved_slots"]:
                print(f"  slot {s['slot']}: {s['engine']}/{s['model']} ({s['effort'] or 'default'})")
            for p in res["prompts"]:
                print(f"  prompt {p['slot']}: {p['chars']}/{p['budget']} chars ({p['usage_pct']}%)")
                if args.show_prompt:
                    print("--- PROMPT START ---")
                    print(p["prompt"])
                    print("--- PROMPT END ---")
            if diff["guidelines_hash_changed"]:
                print(
                    f"vs builtin: tier {diff['builtin_tier']} -> {diff['candidate_tier']}, "
                    f"+domains={diff['domains_added']}, -domains={diff['domains_removed']}, "
                    f"chars_delta={diff['prompt_chars_delta']:+d}"
                )
        return

    # test
    ap = argparse.ArgumentParser(prog="hermes guidelines test")
    ap.add_argument("repo")
    ap.add_argument("pr", type=int)
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("--override-dir", default=None)
    ap.add_argument("--no-custom", action="store_true")
    ap.add_argument("--engine", default=None, choices=engines.ENGINES)
    ap.add_argument("--axis", default="base", choices=("base", "deep", "advanced"))
    ap.add_argument("--auto", dest="auto_mode", action="store_true")
    ap.add_argument("--local-repo", default="")
    ap.add_argument("--base", dest="base_ref", default="")
    ap.add_argument("--head", dest="head_sha", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--json", dest="as_json", action="store_true")
    args = ap.parse_args(sub_rest)

    est = guideline_test.estimate_sandbox_cost(
        args.repo, args.pr, compare=args.compare, auto_mode=args.auto_mode, local_repo=args.local_repo,
    )
    if not args.as_json:
        print(
            f"[sandbox] {args.repo}#{args.pr} mode={est['mode']} compare={args.compare} "
            f"est_llm={est['estimated_llm_calls']['min']}..{est['estimated_llm_calls']['max']} "
            f"clone={'yes' if est['needs_clone'] else 'no'}"
        )
        print(f"[note] {est['non_determinism_note']}")
    started = guideline_test.start_sandbox_test(
        args.repo,
        args.pr,
        compare=args.compare,
        override_dir=args.override_dir,
        no_custom=args.no_custom,
        engine=args.engine,
        model_axis=args.axis,
        auto_mode=args.auto_mode,
        local_repo=args.local_repo,
        base_ref=args.base_ref,
        head_sha=args.head_sha,
        title=args.title,
    )
    if not started.get("ok"):
        if args.as_json:
            print(json.dumps(started, ensure_ascii=False, indent=2))
        else:
            print(f"error: {started.get('message') or started.get('error')}", file=sys.stderr)
        sys.exit(1)

    try:
        final = guideline_test.wait_sandbox_test(started["run_id"])
    except KeyboardInterrupt:
        print("\ncancelled sandbox test", file=sys.stderr)
        sys.exit(130)

    if args.as_json:
        print(json.dumps(final, ensure_ascii=False, indent=2))
    else:
        print(f"run_id={final.get('run_id')} status={final.get('status')}")
        if final.get("compare") and final.get("comparison"):
            s = final["comparison"]["summary"]
            print(
                f"A/B findings: A={s['a_total']} B={s['b_total']} "
                f"(+{s['added']} added, -{s['removed']} removed, ~{s['level_changed']} level_changed, ={s['unchanged']} unchanged)"
            )
            if final.get("tier_changed"):
                print(f"tier changed: {final['arm_a'].get('tier')} -> {final['arm_b'].get('tier')}")
        elif final.get("arm"):
            arm = final["arm"]
            print(
                f"arm status={arm.get('status')} card={arm.get('card_status')} "
                f"findings={len(arm.get('findings') or [])} elapsed={arm.get('elapsed_seconds')}s"
            )
        if final.get("error"):
            print(f"error: {final['error']}", file=sys.stderr)
    if final.get("status") != "done":
        sys.exit(1)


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
    elif cmd == "models":
        cmd_models(rest)
    elif cmd == "guidelines":
        cmd_guidelines(rest)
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
