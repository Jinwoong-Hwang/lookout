"""Isolated worker subprocess for 0-LLM regex smoke, preview, and sandbox dry-run / A-B tests.

Run via:
  python3 -m src.guideline_test_worker --mode regex-smoke
  python3 -m src.guideline_test_worker --mode preview --spec <path>
  LOOKOUT_SANDBOX=1 python3 -m src.guideline_test_worker --mode sandbox --spec <path>
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path


class WriteViolation(AssertionError):
    """Raised when sandboxed code attempts any GitHub write (pr_comment / pr_approve)."""


def _run_regex_smoke(patterns: list[dict]) -> dict:
    from . import guideline_test

    issues: list[dict] = []
    for item in patterns or []:
        field = str(item.get("field") or "regex")
        pat = item.get("pattern")
        if not isinstance(pat, str) or not pat:
            continue
        try:
            cre = re.compile(pat)
            for sample in guideline_test._ADVERSARIAL_CORPUS:
                cre.search(sample)
        except (re.error, OverflowError, RecursionError) as exc:
            issues.append({
                "severity": "error",
                "file": "policy.override.json",
                "field": field,
                "message": f"regex smoke error: {exc}",
            })
    return {"ok": not issues, "issues": issues}


def _trace_matched_rules(policy: dict, *, title: str, raw_diff: str) -> list[dict]:
    """Return human-readable match evidence for each matched type and risk_signal."""
    from . import pr_classifier, prdiff

    chunks = prdiff.split_by_file(raw_diff or "")
    exclude_globs = policy.get("exclude_globs") or []
    entries = []
    for path, chunk, _a, _d in chunks:
        if not path:
            continue
        if pr_classifier._matches_any_glob(path, exclude_globs):
            continue
        entries.append((path, pr_classifier._added_lines_from_chunk(chunk)))

    matched: list[dict] = []
    lower_title = (title or "").strip().lower()
    types_cfg = policy.get("types") or {}
    text_globs = (types_cfg.get("text_only") or {}).get("path_globs") or []
    test_globs = (types_cfg.get("test_only") or {}).get("path_globs") or []
    skill_doc_globs = (types_cfg.get("skill_instruction_docs") or {}).get("path_globs") or []

    def _is_skill_doc(path: str) -> bool:
        return bool(skill_doc_globs) and pr_classifier._matches_any_glob(path, skill_doc_globs)

    def _is_non_prod(path: str) -> bool:
        return (
            pr_classifier.is_coverage_exempt(path, policy)
            or pr_classifier._matches_any_glob(path, test_globs)
            or pr_classifier._matches_any_glob(path, text_globs)
        )

    prod_entries = [e for e in entries if not _is_non_prod(e[0])]

    for tname in policy.get("domain_priority") or list(types_cfg):
        tcfg = types_cfg.get(tname)
        if not isinstance(tcfg, dict):
            continue
        reasons: list[str] = []
        samples: list[str] = []
        globs = tcfg.get("path_globs") or []
        prefixes = [p.lower() for p in (tcfg.get("title_prefix") or [])]
        regexes = tcfg.get("added_line_regex") or []

        if tname in ("text_only", "test_only"):
            if entries and all(
                pr_classifier._matches_any_glob(p, globs) and not _is_skill_doc(p)
                for p, _ in entries
            ):
                reasons.append("all_files_path_glob")
                samples.extend(p for p, _ in entries[:3])
        else:
            scan_entries = entries if tname == "skill_instruction_docs" else prod_entries
            if not scan_entries:
                continue
            for pref in prefixes:
                if lower_title.startswith(pref):
                    reasons.append(f"title_prefix:{pref}")
                    break
            for path, added_lines in scan_entries:
                if pr_classifier._matches_any_glob(path, globs):
                    if "path_glob" not in reasons:
                        reasons.append("path_glob")
                    if path not in samples and len(samples) < 5:
                        samples.append(path)
                if pr_classifier._matches_any_regex(added_lines, regexes):
                    if "added_line_regex" not in reasons:
                        reasons.append("added_line_regex")
                    if path not in samples and len(samples) < 5:
                        samples.append(path)
        if reasons:
            matched.append({
                "kind": "type",
                "id": tname,
                "enabled": tcfg.get("enabled", True) is not False,
                "reasons": reasons,
                "samples": samples,
            })

    for sig in policy.get("risk_signals") or []:
        sid = sig.get("id") or ""
        sglobs = sig.get("path_globs") or []
        sregex = sig.get("added_line_regex") or []
        reasons = []
        samples = []
        for path, added_lines in entries:
            if pr_classifier._matches_any_glob(path, sglobs):
                if "path_glob" not in reasons:
                    reasons.append("path_glob")
                if path not in samples and len(samples) < 5:
                    samples.append(path)
            if pr_classifier._matches_any_regex(added_lines, sregex):
                if "added_line_regex" not in reasons:
                    reasons.append("added_line_regex")
                if path not in samples and len(samples) < 5:
                    samples.append(path)
        if reasons:
            matched.append({
                "kind": "risk_signal",
                "id": sid,
                "enabled": True,
                "reasons": reasons,
                "samples": samples,
            })
    return matched


def _plan_with_store(store, spec: dict, runtime: dict) -> dict:
    from . import guidelines, handler, pr_classifier

    policy = store.load_policy()
    avail = runtime.get("availability") or {
        "claude": {"installed": True, "logged_in": True, "ready": True},
        "codex": {"installed": True, "logged_in": True, "ready": True},
        "agy": {"installed": True, "logged_in": True, "ready": True},
    }
    codex_list = runtime.get("codex_models") or [
        {"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high", "xhigh"]},
    ]
    explicit_engine = spec.get("engine") or None

    # Always compute classification + domains even if model availability fails
    meta = pr_classifier.classify_pr(
        policy,
        repo=spec["repo"],
        pr_number=int(spec["pr_number"]),
        title=spec["title"],
        author=spec["author"],
        base_ref=spec["base_ref"],
        head_ref=spec["head_ref"],
        head_sha=spec["head_sha"],
        raw_diff=spec["diff_text"],
    )
    types_cfg = policy.get("types") or {}
    matched_types = list(meta.get("types") or [])
    disabled_types = [
        t for t in matched_types
        if isinstance(types_cfg.get(t), dict) and types_cfg[t].get("enabled", True) is False
    ]

    plan_error = None
    plan = None
    prompts_map: dict[str, str] = {}
    try:
        plan, prompts_map = handler.plan_review(
            policy,
            repo=spec["repo"],
            pr_number=int(spec["pr_number"]),
            title=spec["title"],
            author=spec["author"],
            base_ref=spec["base_ref"],
            head_ref=spec["head_ref"],
            head_sha=spec["head_sha"],
            raw_diff=spec["diff_text"],
            explicit_engine=explicit_engine,
            availability_fn=lambda: avail,
            codex_models_fn=lambda: codex_list,
        )
    except (guidelines.ModelUnavailableError, guidelines.GuidelineError) as exc:
        plan_error = str(exc)

    resolved_slots: list[dict] = []
    prompts_out: list[dict] = []
    domains_included: list[str] = []
    domains_omitted_by_cap: list[str] = []
    domains_omitted_by_budget: list[str] = []
    total_prompt_chars = 0

    if plan is not None:
        for idx, rev in enumerate(plan.get("reviewers") or []):
            slot_name = rev.get("slot") or f"slot-{idx}"
            res = rev.get("resolved") or {}
            req = rev.get("requested") or {}
            resolved_slots.append({
                "slot": slot_name,
                "engine": res.get("engine") or req.get("engine") or "",
                "model": res.get("model") or req.get("model") or "",
                "effort": res.get("effort") or req.get("effort") or "",
                "fallback_used": bool(rev.get("fallback_used")),
            })
            prompt_text = prompts_map.get(slot_name, "")
            chars = len(prompt_text)
            total_prompt_chars += chars
            budget = int(policy["budgets"]["max_prompt_chars"])
            prompts_out.append({
                "slot": slot_name,
                "prompt": prompt_text,
                "chars": chars,
                "budget": budget,
                "usage_pct": round((chars / budget) * 100.0, 1) if budget > 0 else 0.0,
                "files_included": list(rev.get("files_included") or []),
                "domains_included": list(rev.get("domains_included") or []),
            })
            if idx == 0:
                domains_included = list(rev.get("domains_included") or [])
                domains_omitted_by_cap = list(rev.get("domains_omitted_by_cap") or [])
                domains_omitted_by_budget = list(rev.get("domains_omitted_by_budget") or [])
    else:
        sel, omitted = guidelines.select_domain_guidelines(
            policy,
            matched_types,
            include_large_pr=bool(meta.get("is_large_pr")),
        )
        domains_included = list(sel)
        domains_omitted_by_cap = list(omitted)

    return {
        "policy": policy,
        "guidelines_hash": guidelines.guidelines_hash(policy),
        "guidelines_source": getattr(policy, "guidelines_source", "builtin"),
        "active_overrides": list(getattr(policy, "override_files", ()) or ()),
        "meta": meta,
        "disabled_types": disabled_types,
        "domains_included": domains_included,
        "domains_omitted_by_cap": domains_omitted_by_cap,
        "domains_omitted_by_budget": domains_omitted_by_budget,
        "resolved_slots": resolved_slots,
        "prompts": prompts_out,
        "total_prompt_chars": total_prompt_chars,
        "plan_error": plan_error,
    }


def _mode_preview(spec_path: str) -> int:
    from . import guideline_store, guideline_test

    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    builtin_dir = Path(os.path.realpath(spec["builtin_dir"]))
    raw_ov = spec.get("override_dir")
    override_dir = Path(os.path.realpath(raw_ov)) if raw_ov else None

    builtin_store = guideline_store.GuidelineStore(builtin_dir, None)
    cand_store = guideline_store.GuidelineStore(builtin_dir, override_dir)

    issues = cand_store.validate()
    has_errors = any(i.get("severity") == "error" for i in issues)
    if has_errors:
        out = {
            "ok": False,
            "validation": issues,
            "guidelines_hash": "",
            "active_overrides": [],
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    cand_policy = cand_store.load_policy()
    smoke = _run_regex_smoke(guideline_test.collect_policy_regexes(cand_policy))
    if not smoke["ok"]:
        issues.extend(smoke["issues"])
        out = {
            "ok": False,
            "validation": issues,
            "guidelines_hash": "",
            "active_overrides": list(getattr(cand_policy, "override_files", ()) or ()),
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    runtime = spec.get("runtime") or {}
    cand_res = _plan_with_store(cand_store, spec, runtime)
    base_res = _plan_with_store(builtin_store, spec, runtime)
    matched_rules = _trace_matched_rules(
        cand_res["policy"], title=spec["title"], raw_diff=spec["diff_text"],
    )

    cand_domains = set(cand_res["domains_included"])
    base_domains = set(base_res["domains_included"])
    diff_summary = {
        "guidelines_hash_changed": cand_res["guidelines_hash"] != base_res["guidelines_hash"],
        "tier_changed": cand_res["meta"]["tier"] != base_res["meta"]["tier"],
        "builtin_tier": base_res["meta"]["tier"],
        "candidate_tier": cand_res["meta"]["tier"],
        "domains_added": sorted(cand_domains - base_domains),
        "domains_removed": sorted(base_domains - cand_domains),
        "prompt_chars_delta": cand_res["total_prompt_chars"] - base_res["total_prompt_chars"],
    }

    out = {
        "ok": True,
        "validation": issues,
        "guidelines_hash": cand_res["guidelines_hash"],
        "guidelines_source": cand_res["guidelines_source"],
        "active_overrides": cand_res["active_overrides"],
        "classification": {
            "pr_types": list(cand_res["meta"].get("types") or []),
            "risk_signals": list(cand_res["meta"].get("risk_signals") or []),
            "tier": cand_res["meta"].get("tier") or "",
            "tier_reason": cand_res["meta"].get("tier_reason") or "",
            "is_large_pr": bool(cand_res["meta"].get("is_large_pr")),
            "is_sync": bool(cand_res["meta"].get("is_sync_pr")),
            "changed_files": list(cand_res["meta"].get("changed_files") or []),
            "excluded_files": list(cand_res["meta"].get("excluded_files") or []),
            "matched_rules": matched_rules,
        },
        "domains": {
            "included": cand_res["domains_included"],
            "omitted_by_cap": cand_res["domains_omitted_by_cap"],
            "omitted_by_budget": cand_res["domains_omitted_by_budget"],
            "disabled": cand_res["disabled_types"],
        },
        "resolved_slots": cand_res["resolved_slots"],
        "prompts": cand_res["prompts"],
        "plan_error": cand_res["plan_error"],
        "builtin_diff_summary": diff_summary,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _update_state(state_path: Path, updates: dict) -> dict:
    from . import guideline_test

    cur = guideline_test._read_json_safe(state_path) or {}
    cur.update(updates)
    cur["updated_at"] = time.time()
    guideline_test._atomic_write_json(state_path, cur)
    return cur


def _pr_fingerprint(config_mod, repo: str, pr: int) -> dict:
    proc = subprocess.run(
        [config_mod.resolve_bin(config_mod.CFG["gh_bin"]), "api", f"repos/{repo}/pulls/{pr}",
         "-q", "{updated_at, comments, review_comments}"],
        capture_output=True, text=True, env=config_mod.subprocess_env(), timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr fingerprint failed: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout)


def _run_sandbox_arm(
    spec: dict,
    arm_name: str,
    *,
    override_dir: str | None,
    pinned_auto_slots: dict | None = None,
) -> dict:
    """Execute one completely isolated hybrid review arm (builtin or candidate)."""
    from . import config, guideline_store, guideline_test

    run_dir = Path(spec["run_dir"])
    arm_db = run_dir / f"{arm_name}.sqlite"
    if arm_db.exists():
        arm_db.unlink()
    base_db = Path(spec["base_db"])
    if base_db.is_file():
        shutil.copy2(base_db, arm_db)

    config.CFG["db_path"] = str(arm_db)
    config.CFG["worktree_dir"] = str(run_dir / f"worktrees_{arm_name}")
    config.CFG["reviews_dir"] = str(run_dir / f"reviews_{arm_name}")
    config.CFG["repo_cache_dir"] = spec["shared_repos_dir"]
    config.CFG["review_pipeline"] = "hybrid"
    config.CFG["dry_run_comments"] = True
    config.CFG["dry_run_approve"] = True
    config.CFG["notify_enabled"] = False
    config.CFG["count_dryrun_roundtrip"] = False

    # Override guideline_store.default_store independently of config.CFG["custom_dir"]
    # so both Arm A (builtin guidelines) and Arm B (candidate guidelines) share the same
    # effective model catalog (SF-E).
    builtin_dir = Path(os.path.realpath(spec["builtin_dir"]))
    arm_ov = Path(os.path.realpath(override_dir)) if override_dir else None
    arm_store = guideline_store.GuidelineStore(builtin_dir, arm_ov, lkg_path=None)
    orig_default_store = guideline_store.default_store
    guideline_store.default_store = lambda: arm_store

    from . import approver, commenter, db, engines, ghclient, guidelines, notify, prdiff, reviewer, verifier, worktree

    db.init()

    orig_pr_comment = ghclient.pr_comment
    orig_pr_approve = ghclient.pr_approve
    orig_pr_review_comment = ghclient.pr_review_comment
    orig_notify_send = notify.send
    orig_prdiff_fetch = prdiff.fetch
    orig_pr_view = ghclient.pr_view
    orig_pr_author_identity = ghclient.pr_author_identity
    orig_collect_author_replies = ghclient.collect_author_replies
    orig_list_review_comments = ghclient.list_review_comments
    orig_other_bot_findings = ghclient.other_bot_findings
    orig_my_login = ghclient.my_login
    orig_pr_conversation = ghclient.pr_conversation
    orig_pr_changed_files = ghclient.pr_changed_files
    orig_make_worktree = worktree.make_worktree
    orig_remove_worktree = worktree.remove_worktree
    orig_changed_files_between = worktree.changed_files_between
    orig_changed_hunks_between = worktree.changed_hunks_between

    def _blocked_write(*_a, **_k):
        raise WriteViolation("sandbox: GitHub 쓰기 시도가 물리적으로 차단됐다")

    ghclient.pr_comment = _blocked_write
    ghclient.pr_approve = _blocked_write
    ghclient.pr_review_comment = _blocked_write
    notify.send = lambda *_a, **_k: None

    repo = spec["repo"]
    pr = int(spec["pr_number"])
    local_repo = spec.get("local_repo") or ""
    t0 = time.time()
    before_fp = None
    pr_unchanged = True

    @contextlib.contextmanager
    def _maybe_local_lock():
        if local_repo:
            with guideline_test.acquire_local_repo_lock(local_repo):
                yield
        else:
            yield

    try:
        with _maybe_local_lock():
            if local_repo:
                if not os.path.isdir(local_repo):
                    raise RuntimeError(f"local_repo not found: {local_repo}")
                base_ref = spec.get("base_ref") or "main"
                head_sha = spec.get("head_sha") or subprocess.check_output(
                    ["git", "-C", local_repo, "rev-parse", "HEAD"], text=True,
                ).strip()
                pr_info = {
                    "number": pr,
                    "state": "OPEN",
                    "isDraft": False,
                    "title": spec.get("title") or f"Sandbox {repo}#{pr}",
                    "url": f"https://github.com/{repo}/pull/{pr}",
                    "baseRefName": base_ref,
                    "headRefName": "sandbox-local",
                    "headRefOid": head_sha,
                    "author": {"login": "local-author"},
                    "assignees": [{"login": "local-author"}],
                    "reviews": [],
                }

                def _local_prdiff_fetch(_c, card):
                    bref = card["base_sha"] or base_ref
                    return subprocess.check_output(
                        ["git", "-C", local_repo, "diff", f"{bref}...{card['head_sha']}"], text=True,
                    )

                def _local_make_wt(_repo, pr_n, hsha, engine="", *, attempt_id="", slot=""):
                    wt = worktree.worktree_path_for(repo, pr_n, hsha, attempt_id=attempt_id, slot=slot)
                    os.makedirs(os.path.dirname(wt), exist_ok=True)
                    if os.path.isdir(wt):
                        subprocess.run(["git", "-C", local_repo, "worktree", "remove", "--force", wt], capture_output=True)
                    subprocess.run(
                        ["git", "-C", local_repo, "worktree", "add", "--detach", "--force", wt, hsha],
                        check=True, capture_output=True,
                    )
                    worktree.sanitize_worktree(wt, engine)
                    return wt

                def _local_remove_wt(_repo, wt):
                    subprocess.run(["git", "-C", local_repo, "worktree", "remove", "--force", wt], capture_output=True)
                    if os.path.isdir(wt):
                        shutil.rmtree(wt, ignore_errors=True)

                def _local_changed_files(_repo, a, b):
                    if not a or not b:
                        return None
                    if a == b:
                        return set()
                    p = subprocess.run(["git", "-C", local_repo, "diff", "--name-only", f"{a}..{b}"],
                                       capture_output=True, text=True)
                    return {ln.strip() for ln in p.stdout.splitlines() if ln.strip()} if p.returncode == 0 else None

                def _local_changed_hunks(_repo, a, b):
                    if not a or not b:
                        return None
                    if a == b:
                        return {}
                    p = subprocess.run(["git", "-C", local_repo, "diff", "-U0", f"{a}..{b}"],
                                       capture_output=True, text=True)
                    return prdiff.hunk_line_ranges(p.stdout or "") if p.returncode == 0 else None

                ghclient.pr_view = lambda _r, _p: pr_info
                ghclient.pr_author_identity = lambda _r, _p: {"login": "local-author", "assignees": ["local-author"]}
                ghclient.collect_author_replies = lambda _r, _p, _a: []
                ghclient.list_review_comments = lambda _r, _p: []
                ghclient.other_bot_findings = lambda *_a, **_k: []
                ghclient.my_login = lambda: "sandbox-bot"
                ghclient.pr_conversation = lambda *_a, **_k: []
                ghclient.pr_changed_files = lambda *_a, **_k: []
                prdiff.fetch = _local_prdiff_fetch
                worktree.make_worktree = _local_make_wt
                worktree.remove_worktree = _local_remove_wt
                worktree.changed_files_between = _local_changed_files
                worktree.changed_hunks_between = _local_changed_hunks
            else:
                before_fp = _pr_fingerprint(config, repo, pr)
                pr_info = orig_pr_view(repo, pr)
                base_ref = spec.get("base_ref") or (pr_info.get("baseRefName") if isinstance(pr_info, dict) else "main") or "main"
                head_sha = spec.get("head_sha") or (pr_info.get("headRefOid") if isinstance(pr_info, dict) else "")
                if not head_sha:
                    raise RuntimeError(f"cannot determine head_sha for {repo}#{pr}")

            key = f"sandbox:{spec['run_id']}:{arm_name}:{repo}#{pr}:{head_sha}"
            payload = {
                "title": pr_info.get("title") or spec.get("title") or "",
                "url": pr_info.get("url") or f"https://github.com/{repo}/pull/{pr}",
                "author": ((pr_info.get("author") or {}).get("login") if isinstance(pr_info.get("author"), dict) else "") or "author",
                "head_ref": pr_info.get("headRefName") or "",
                "approval_state": ghclient.approval_state_from_pr_view(pr_info),
                "review_pipeline": "hybrid",
            }
            if spec.get("auto_mode"):
                card_engine = engines.AUTO_ENGINE
                if isinstance(pinned_auto_slots, dict) and pinned_auto_slots.get("reviewers"):
                    payload["pinned_auto_slots"] = pinned_auto_slots
            else:
                card_engine = spec["engine"]
                payload["review_mode"] = "single"
                payload["single_model_tier"] = spec.get("model_axis") or "base"

            with db.connect() as c:
                c.execute("DELETE FROM cards WHERE key=?", (key,))
                card_id = db.upsert_card(c, key, "review", repo, pr, "intake", head_sha, base_ref, payload=payload)
                c.execute("UPDATE cards SET engine=? WHERE id=?", (card_engine, card_id))

            quota_hit = False
            stage_error = None
            for stage_name, fn, want in (
                ("reviewer", reviewer.process, "intake"),
                ("verifier", verifier.process, "verifying"),
                ("commenter", commenter.process, "commenting"),
                ("create_gate", approver.create_gate, "lgtm"),
            ):
                with db.connect() as c:
                    card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                    if card["status"] != want:
                        continue
                    try:
                        fn(c, card)
                    except WriteViolation:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if engines.is_quota_error(str(exc)):
                            quota_hit = True
                        stage_error = f"{stage_name}: {exc}"
                        break

            if not local_repo and before_fp is not None:
                after_fp = _pr_fingerprint(config, repo, pr)
                pr_unchanged = (before_fp == after_fp)

            with db.connect() as c:
                card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                card_payload = json.loads(card["payload"] or "{}") if card["payload"] else {}
                rows = c.execute(
                    "SELECT * FROM findings WHERE card_id=? ORDER BY id", (card_id,),
                ).fetchall()
                findings_out = []
                for r in rows:
                    detail = {}
                    try:
                        detail = json.loads(r["body"] or "{}")
                    except ValueError:
                        pass
                    findings_out.append({
                        "fp": r["fp"],
                        "file": r["file"],
                        "line": r["line"],
                        "title": r["title"],
                        "severity": r["severity"],
                        "blocking_level": r["blocking_level"] or "",
                        "status": r["status"],
                        "rule": detail.get("rule") or "",
                        "problem": detail.get("problem") or "",
                    })
                dryrun_ev = c.execute(
                    "SELECT detail FROM events WHERE key=? AND type='comment_dryrun' ORDER BY id DESC LIMIT 1",
                    (key,),
                ).fetchone()
                dryrun_body = ""
                if dryrun_ev and dryrun_ev["detail"]:
                    try:
                        dryrun_body = json.loads(dryrun_ev["detail"]).get("body") or ""
                    except ValueError:
                        pass
                att = c.execute(
                    "SELECT * FROM review_attempts WHERE card_id=? ORDER BY rowid DESC LIMIT 1", (card_id,),
                ).fetchone()

            policy = arm_store.load_policy()
            return {
                "arm": arm_name,
                "status": "error" if stage_error else "ok",
                "stage_error": stage_error,
                "quota_hit": quota_hit,
                "card_status": card["status"],
                "elapsed_seconds": round(time.time() - t0, 2),
                "head_sha": head_sha,
                "guidelines_hash": guidelines.guidelines_hash(policy),
                "guidelines_source": getattr(policy, "guidelines_source", "builtin"),
                "tier": (att["tier"] if att and "tier" in att.keys() else "") or card_payload.get("tier") or "",
                "pinned_auto_slots": card_payload.get("pinned_auto_slots"),
                "findings": findings_out,
                "dryrun_comment": dryrun_body,
                "pr_unchanged": pr_unchanged,
            }
    finally:
        guideline_store.default_store = orig_default_store
        ghclient.pr_comment = orig_pr_comment
        ghclient.pr_approve = orig_pr_approve
        ghclient.pr_review_comment = orig_pr_review_comment
        ghclient.pr_view = orig_pr_view
        ghclient.pr_author_identity = orig_pr_author_identity
        ghclient.collect_author_replies = orig_collect_author_replies
        ghclient.list_review_comments = orig_list_review_comments
        ghclient.other_bot_findings = orig_other_bot_findings
        ghclient.my_login = orig_my_login
        ghclient.pr_conversation = orig_pr_conversation
        ghclient.pr_changed_files = orig_pr_changed_files
        prdiff.fetch = orig_prdiff_fetch
        worktree.make_worktree = orig_make_worktree
        worktree.remove_worktree = orig_remove_worktree
        worktree.changed_files_between = orig_changed_files_between
        worktree.changed_hunks_between = orig_changed_hunks_between
        notify.send = orig_notify_send
        if local_repo and os.path.isdir(local_repo):
            subprocess.run(["git", "-C", local_repo, "worktree", "prune"], capture_output=True)


def _mode_sandbox(spec_path: str) -> int:
    from . import guideline_test

    if os.environ.get(guideline_test.SANDBOX_ENV) != "1":
        print(f"refused: {guideline_test.SANDBOX_ENV}=1 is required to run sandbox worker", file=sys.stderr)
        return 2

    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    run_id = spec["run_id"]
    run_dir = Path(spec["run_dir"])
    state_path = run_dir / "state.json"

    try:
        if spec.get("compare"):
            _update_state(state_path, {"status": "running", "phase": "running_a"})
            arm_a = _run_sandbox_arm(spec, "builtin", override_dir=None)
            _update_state(state_path, {"phase": "running_b", "arm_a": arm_a})
            pinned = arm_a.get("pinned_auto_slots") if spec.get("auto_mode") else None
            arm_b = _run_sandbox_arm(
                spec,
                "candidate",
                override_dir=spec.get("candidate_override_dir"),
                pinned_auto_slots=pinned,
            )
            _update_state(state_path, {"phase": "comparing"})
            comparison = guideline_test.compare_findings(arm_a["findings"], arm_b["findings"])
            tier_changed = bool(arm_a.get("tier") and arm_b.get("tier") and arm_a["tier"] != arm_b["tier"])
            _update_state(
                state_path,
                {
                    "status": "done",
                    "phase": "done",
                    "finished_at": time.time(),
                    "arm_a": arm_a,
                    "arm_b": arm_b,
                    "comparison": comparison,
                    "tier_changed": tier_changed,
                    "pr_unchanged": bool(arm_a["pr_unchanged"] and arm_b["pr_unchanged"]),
                    "quota_hit": bool(arm_a["quota_hit"] or arm_b["quota_hit"]),
                },
            )
        else:
            _update_state(state_path, {"status": "running", "phase": "running"})
            ov = None if spec.get("no_custom") else spec.get("candidate_override_dir")
            arm = _run_sandbox_arm(spec, "candidate", override_dir=ov)
            _update_state(
                state_path,
                {
                    "status": "done",
                    "phase": "done",
                    "finished_at": time.time(),
                    "arm": arm,
                    "pr_unchanged": bool(arm["pr_unchanged"]),
                    "quota_hit": bool(arm["quota_hit"]),
                },
            )
        return 0
    except WriteViolation as exc:
        _update_state(
            state_path,
            {"status": "failed", "phase": "failed", "error": f"write_violation: {exc}", "finished_at": time.time()},
        )
        return 4
    except Exception as exc:  # noqa: BLE001
        _update_state(
            state_path,
            {
                "status": "failed",
                "phase": "failed",
                "error": str(exc),
                "traceback": traceback.format_exc()[:2000],
                "finished_at": time.time(),
            },
        )
        return 1
    finally:
        active = guideline_test._read_json_safe(guideline_test._active_meta_path())
        if active and active.get("run_id") == run_id:
            guideline_test._active_meta_path().unlink(missing_ok=True)
        shared_repos = Path(spec.get("shared_repos_dir") or "")
        if shared_repos.is_dir():
            for child in shared_repos.iterdir():
                if (child / ".git").is_dir():
                    subprocess.run(["git", "-C", str(child), "worktree", "prune"], capture_output=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guideline_test_worker")
    ap.add_argument("--mode", required=True, choices=("regex-smoke", "preview", "sandbox"))
    ap.add_argument("--spec", default="")
    args = ap.parse_args(argv)

    if args.mode == "regex-smoke":
        raw = Path(args.spec).read_text(encoding="utf-8") if args.spec else sys.stdin.read()
        data = json.loads(raw or "{}")
        res = _run_regex_smoke(data.get("patterns") or [])
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.mode == "preview":
        return _mode_preview(args.spec)
    return _mode_sandbox(args.spec)


if __name__ == "__main__":
    sys.exit(main())
