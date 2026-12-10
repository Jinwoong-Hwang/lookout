"""Event router (ADR-001/002, LLM-free).

Drains the inbox and turns webhook events into Kanban cards:
  - allowlist filter on repository.full_name (ADR-002, shared board)
  - optional author filter (personalization)
  - dedupe via idempotency keys (always OWNER/REPO + head, ADR-002)
  - ALWAYS re-resolves the authoritative head via `gh pr view` (never trusts
    the webhook payload head)
"""
import json

from . import config, db, engines, ghclient, guidelines, keys, pr_classifier, profiles, settings, slack_names
try:
    from . import health
except ImportError:
    health = None

CFG = config.CFG
ALLOWLIST = set(CFG["allowlist"])
WATCH_AUTHORS = set(CFG.get("watch_authors") or [])
MY_SLACK = CFG.get("slack_user_id", "")
MAX_INBOX_RETRIES = 5  # 같은 inbox 항목이 이만큼 실패하면 포기(무한 재시도 방지)
SLACK_WORKSPACE = CFG.get("slack_workspace", "")


def _allowed(repo: str) -> bool:
    return repo in ALLOWLIST


def _author_ok(login: str) -> bool:
    """Track PRs from watched authors (empty watch list = everyone)."""
    return not WATCH_AUTHORS or login in WATCH_AUTHORS


def _initial_status(repo: str, auto: bool) -> str:
    """자동 리뷰가 켜진 작성자는 triage 를 건너뛴다 — `auto` 는 대시보드 토글 값.

    repo 정책(`auto_review: false`, 예: product-hub)이 사람별 토글보다 우선한다."""
    policy = profiles.policy_for_repo(repo)
    if policy.get("auto_review") is False:
        return "triage"
    return "intake" if auto else "triage"


def ensure_pr_cards(c, repo: str, pr: int, source: str = "webhook"):
    """Idempotently ensure root + current-head review cards for a PR."""
    info = ghclient.pr_view(repo, pr)
    if info.get("state") != "OPEN" or info.get("isDraft"):
        return None
    author = (info.get("author") or {}).get("login", "")
    assignees = ghclient.pr_assignees(info)
    if not _author_ok(author):
        db.log_event(c, "skip_author", keys.root_key(repo, pr), {"author": author})
        return None

    head = info["headRefOid"]
    # root card (per PR, head-independent)
    rkey = keys.root_key(repo, pr)
    root_id = db.upsert_card(
        c, rkey, "root", repo, pr, status="monitoring", head_sha=head,
        base_sha=info.get("baseRefName"),
        payload={"title": info.get("title"), "url": info.get("url"),
                 "author": author, "assignees": assignees},
    )

    # review card (per head). New head -> new key -> fresh review.
    vkey = keys.review_key(repo, pr, head)
    auto_preview = None
    if isinstance(info.get("files"), list):
        try:
            gpolicy = guidelines.load_policy()
            preview_pol = profiles.policy_for_repo(repo)   # 실제 플랜과 같은 저장소 정책으로 미리보기
            rev_fn = (
                (lambda t: engines.auto_reviewers_for_tier(
                    c, gpolicy, t, commit_state=False, repo_policy=preview_pol))
                if engines.is_auto_pool_configured(c) else None
            )
            auto_preview = pr_classifier.preview_auto_plan(
                gpolicy, repo=repo, pr_number=pr, info=info, reviewers_override_fn=rev_fn,
            )
        except Exception:  # noqa: BLE001 - preview is best-effort UX metadata
            auto_preview = None
    existing_rev = db.get_card(c, vkey)
    live_ms = ghclient.merge_status_from_pr_info(info)
    live_act = ghclient.pr_activity_from_pr_info(info)
    if existing_rev is None:
        pr_st = db.get_pr_review_state(c, repo, pr) or {}
        relax_paused = pr_st.get("relax_mode") == "paused"
        status = "triage" if relax_paused else _initial_status(repo, db.get_auto_review(c, author))
        held_reasons: list[str] = []
        held_age_days = None
        if status == "intake" and health is not None and settings.effective(c, "hold_auto_review_stale_conflict"):
            h_eval = health.evaluate_triage_hold(
                live_ms,
                live_act,
                stale_days=settings.effective(c, "stale_pr_days"),
                dormant_days=settings.effective(c, "dormant_pr_days"),
            )
            if h_eval["is_held"]:
                status = "triage"
                held_reasons = list(h_eval["reasons"])
                held_age_days = h_eval["age_days"]
        engine = engines.default_engine(c)
        repo_pol = profiles.policy_for_repo(repo)
        pipeline = config.CFG.get("review_pipeline", "legacy")
        # M5: legacy/doc cards must not be assigned 'auto'; resolve to a concrete engine
        if engine == engines.AUTO_ENGINE and (pipeline != "hybrid" or repo_pol.get("profile_type") == "doc"):
            concrete = engines.pick_auto_engine(c, commit_state=False, repo_policy=repo_pol)
            if concrete:
                engine = concrete
        review_mode = "auto" if engine == engines.AUTO_ENGINE else "single"
        rev_payload = {
            "title": info.get("title"), "url": info.get("url"),
            "author": author, "assignees": assignees, "source": source,
            "head_ref": info.get("headRefName") or "",
            "review_policy": repo_pol,
            "review_pipeline": pipeline,
            "review_mode": review_mode,
        }
        if live_ms is not None:
            rev_payload["merge_status"] = live_ms
        if live_act is not None:
            rev_payload["pr_activity"] = live_act
        if auto_preview is not None:
            rev_payload["auto_preview"] = auto_preview
        review_id = db.upsert_card(
            c, vkey, "review", repo, pr, status=status, head_sha=head,
            base_sha=info.get("baseRefName"),
            payload=rev_payload,
        )
        db.set_engine(c, review_id, engine)
        # #698 중복 방지: 새 커밋 review 카드가 생성되면 같은 PR의 구 커밋 triage 카드를 즉시 archive한다.
        old_triages = c.execute(
            """SELECT id, key, head_sha FROM cards
               WHERE repo=? AND pr_number=? AND kind='review'
                 AND status='triage' AND head_sha != ?""",
            (repo, pr, head),
        ).fetchall()
        for ot in old_triages:
            db.set_status(c, ot["id"], "archived")
            db.log_event(c, "triage_superseded", ot["key"], {"old": ot["head_sha"], "new": head})
        db.log_event(c, "review_card_created", vkey,
                     {"head": head, "source": source, "status": status,
                      "engine": engine})
        if relax_paused:
            db.log_event(c, "review_paused_by_relax", vkey, {"head": head, "source": source})
        if held_reasons:
            db.log_event(c, "review_held_stale_or_conflict", vkey,
                         {"head": head, "source": source, "reasons": held_reasons,
                          "age_days": held_age_days})
    elif existing_rev["status"] == "triage" and (auto_preview is not None or live_ms is not None or live_act is not None):
        try:
            emeta = json.loads(existing_rev["payload"] or "{}") if existing_rev["payload"] else {}
        except ValueError:
            emeta = {}
        if isinstance(emeta, dict):
            updated_meta = False
            if auto_preview is not None and not emeta.get("auto_preview"):
                emeta["auto_preview"] = auto_preview
                updated_meta = True
            if live_ms is not None:
                emeta["merge_status"] = live_ms
                updated_meta = True
            if live_act is not None:
                emeta["pr_activity"] = live_act
                updated_meta = True
            if updated_meta:
                c.execute("UPDATE cards SET payload=? WHERE id=?",
                          (json.dumps(emeta, ensure_ascii=False), existing_rev["id"]))
    db.mark_seen_head(c, repo, pr, head)
    return root_id


def _rereview_refused(c, source, source_card_id: int, reason: str, **extra):
    """거부 이유를 남긴다 — 토스트만 뜨고 로그가 없으면 원인을 못 찾는다."""
    detail = {"source_card_id": source_card_id, "reason": reason}
    if source is not None:
        detail["source_status"] = source["status"]
        detail["card_head"] = source["head_sha"]
    detail.update(extra)
    db.log_event(c, "operator_rereview_refused",
                 source["key"] if source is not None else None, detail)
    return None


def _resolve_rereview_key(c, base_key: str) -> tuple[str, int | None]:
    """Return `(key, existing_active_id)` skipping archived stopped-rereview keys."""
    candidate = base_key
    n = 1
    while True:
        row = db.get_card(c, candidate)
        if row is None:
            return candidate, None
        if row["status"] != "archived":
            return candidate, int(row["id"])
        n += 1
        candidate = f"{base_key}:r{n}"


_GAP_LENS_TARGET_VERDICTS = frozenset({"likely_missed_blocker", "needs_check"})


def _prior_review_engines_for_head(c, repo: str, pr: int, head_sha: str) -> list[str]:
    """Collect engine names used by the latest review card on this PR/head for cross-family focus."""
    row = c.execute(
        """SELECT engine, payload FROM cards
           WHERE repo=? AND pr_number=? AND head_sha=? AND kind='review'
           ORDER BY id DESC LIMIT 1""",
        (repo, pr, head_sha),
    ).fetchone()
    if not row:
        return []
    out: list[str] = []
    seen: set[str] = set()
    def _add(val: str):
        s = str(val or "").strip().lower()
        if s and s != engines.AUTO_ENGINE and s not in seen:
            seen.add(s)
            out.append(s)
    try:
        meta = json.loads(row["payload"] or "{}") if row["payload"] else {}
    except ValueError:
        meta = {}
    if isinstance(meta, dict):
        for e in (meta.get("hybrid_reviewer_engines") or []):
            _add(e)
        for m in (meta.get("hybrid_reviewer_models") or []):
            if isinstance(m, dict):
                _add(m.get("engine") or "")
        pinned = meta.get("pinned_auto_slots")
        if isinstance(pinned, dict):
            for r in (pinned.get("reviewers") or []):
                if isinstance(r, dict):
                    _add(r.get("engine") or "")
    _add(row["engine"] or "")
    return out


def extract_gap_lens_spec(
    c,
    repo: str,
    pr: int,
    head_sha: str,
    digest_id: int | None = None,
) -> dict | None:
    """Build a focused gap-lens target snapshot from a ready `pass_gap` digest on the same head.

    Includes both `likely_missed_blocker` and `needs_check` groups (Q3) and captures affected files,
    verified code citations, foreign source references, and prior review engines to avoid repeating
    the same model family's blind spot (Q2).
    """
    row = None
    try:
        if digest_id is not None and int(digest_id) > 0:
            row = c.execute(
                """SELECT id, repo, pr_number, head_sha, status, comments_total, reviews_total, result_json
                   FROM pr_comment_digests
                   WHERE id=? AND repo=? AND pr_number=? AND status='ready'""",
                (int(digest_id), repo, pr),
            ).fetchone()
        else:
            row = c.execute(
                """SELECT id, repo, pr_number, head_sha, status, comments_total, reviews_total, result_json
                   FROM pr_comment_digests
                   WHERE repo=? AND pr_number=? AND head_sha=? AND status='ready'
                     AND result_json LIKE '%"mode": "pass_gap"%'
                   ORDER BY id DESC LIMIT 1""",
                (repo, pr, head_sha),
            ).fetchone()
    except Exception:  # noqa: BLE001 - tolerate minimal test schemas without pr_comment_digests
        return None
    if not row or not row["result_json"]:
        return None
    if head_sha and (row["head_sha"] or "") != head_sha:
        return None
    try:
        res = json.loads(row["result_json"])
    except ValueError:
        return None
    if not isinstance(res, dict) or res.get("mode") != "pass_gap":
        return None

    targets: list[dict] = []
    affected_files: list[str] = []
    seen_files: set[str] = set()

    def _add_file(path_val: str):
        p = str(path_val or "").strip().lstrip("./")
        if p and p not in seen_files:
            seen_files.add(p)
            affected_files.append(p)

    for g in (res.get("groups") or []):
        if not isinstance(g, dict):
            continue
        gv = str(g.get("gap_verdict") or "").strip().lower()
        if gv not in _GAP_LENS_TARGET_VERDICTS:
            continue
        g_files: list[str] = []
        for af in (g.get("affected_files") or []):
            p = str(af or "").strip().lstrip("./")
            if p:
                g_files.append(p)
                _add_file(p)
        cites: list[dict] = []
        for ci in (g.get("code_citations") or [])[:4]:
            if not isinstance(ci, dict):
                continue
            cp = str(ci.get("path") or "").strip().lstrip("./")
            if cp:
                _add_file(cp)
                if cp not in g_files:
                    g_files.append(cp)
            cites.append({
                "path": cp,
                "start_line": ci.get("start_line"),
                "end_line": ci.get("end_line"),
                "role": str(ci.get("role") or "")[:180],
            })
        srcs: list[dict] = []
        for sc in (g.get("sources") or [])[:3]:
            if not isinstance(sc, dict):
                continue
            sp = str(sc.get("path") or "").strip().lstrip("./")
            if sp:
                _add_file(sp)
            srcs.append({
                "author_login": str(sc.get("author_login") or "")[:80],
                "url": str(sc.get("url") or "")[:240],
                "path": sp,
                "line": str(sc.get("line") or "")[:24],
            })
        targets.append({
            "group_id": str(g.get("group_id") or f"g{len(targets) + 1}")[:32],
            "gap_verdict": gv,
            "plain_title": str(g.get("plain_title") or "")[:180],
            "plain_problem": str(g.get("plain_problem") or "")[:400],
            "plain_done_criteria": str(g.get("plain_done_criteria") or "")[:300],
            "gap_reason": str(g.get("gap_reason") or "")[:350],
            "gap_code_evidence": str(g.get("gap_code_evidence") or "")[:280],
            "next_check_point": str(g.get("next_check_point") or "")[:280],
            "affected_files": g_files[:8],
            "code_citations": cites,
            "sources": srcs,
        })
        if len(targets) >= 8:
            break

    if not targets:
        return None

    return {
        "digest_id": int(row["id"]),
        "head_sha": head_sha,
        "comments_total": row["comments_total"],
        "reviews_total": row["reviews_total"],
        "target_count": len(targets),
        "missed_count": sum(1 for t in targets if t["gap_verdict"] == "likely_missed_blocker"),
        "needs_check_count": sum(1 for t in targets if t["gap_verdict"] == "needs_check"),
        "affected_files": affected_files[:20],
        "exclude_engines": _prior_review_engines_for_head(c, repo, pr, head_sha),
        "targets": targets,
    }


def create_rereview(
    c,
    source_card_id: int,
    engine: str,
    model_tier: str | None = None,
    *,
    gap_lens_digest_id: int | None = None,
):
    """Atomically create one same-head review attempt for a terminal card."""
    source = c.execute("SELECT * FROM cards WHERE id=?", (source_card_id,)).fetchone()
    if not source:
        return _rereview_refused(c, None, source_card_id, "card_gone")
    base_key = keys.rereview_key(
        source["repo"], source["pr_number"], source["head_sha"], source_card_id,
    )
    target_key, existing_id = _resolve_rereview_key(c, base_key)
    if existing_id is not None:
        return existing_id
    allowed = (
        source["kind"] == "review" and source["status"] in {"commented", "lgtm", "done"}
    ) or (
        source["kind"] == "approve" and source["status"] in {"approve_blocked", "done"}
    )
    if not allowed:
        return _rereview_refused(c, source, source_card_id, "status_not_eligible")

    info = ghclient.pr_view(source["repo"], source["pr_number"])
    if info.get("state") != "OPEN":
        return _rereview_refused(c, source, source_card_id, "pr_not_open",
                                 pr_state=info.get("state"))
    if info.get("isDraft"):
        return _rereview_refused(c, source, source_card_id, "pr_draft")
    if info.get("headRefOid") != source["head_sha"]:
        # 새 커밋이 올라온 뒤 낡은 카드에서 누른 경우 — poller가 만든 새 카드로 가야 한다.
        return _rereview_refused(c, source, source_card_id, "head_moved",
                                 pr_head=info.get("headRefOid"))

    try:
        c.execute("BEGIN IMMEDIATE")
        source = c.execute("SELECT * FROM cards WHERE id=?", (source_card_id,)).fetchone()
        if not source:
            c.execute("ROLLBACK")
            return _rereview_refused(c, None, source_card_id, "card_gone_race")
        target_key, existing_id = _resolve_rereview_key(c, base_key)
        if existing_id is not None:
            c.execute("COMMIT")
            return existing_id
        allowed = (
            source["kind"] == "review" and source["status"] in {"commented", "lgtm", "done"}
        ) or (
            source["kind"] == "approve" and source["status"] in {"approve_blocked", "done"}
        )
        if not allowed or source["head_sha"] != info["headRefOid"]:
            c.execute("ROLLBACK")
            return _rereview_refused(c, source, source_card_id, "changed_under_us",
                                     pr_head=info.get("headRefOid"))

        gap_lens_spec = None
        if gap_lens_digest_id is not None:
            gap_lens_spec = extract_gap_lens_spec(
                c,
                source["repo"],
                source["pr_number"],
                source["head_sha"],
                digest_id=(int(gap_lens_digest_id) if int(gap_lens_digest_id) > 0 else None),
            )
            if not gap_lens_spec:
                c.execute("ROLLBACK")
                return _rereview_refused(c, source, source_card_id, "gap_lens_no_targets")

        # L7: review_mode is always derived consistently from the chosen engine
        review_mode = "auto" if engine == engines.AUTO_ENGINE else "single"
        review_policy = profiles.policy_for_repo(source["repo"])
        # Re-reviewing an already-commented review card (or any doc review card, S1)
        # defaults to dry_run so the operator can inspect refreshed/supplement findings
        # before posting another GitHub comment (preserve explicit "silent" policies).
        if source["kind"] == "review" and (
            source["status"] == "commented" or review_policy.get("profile_type") == "doc"
        ):
            if review_policy.get("comment_policy") != "silent":
                review_policy["comment_policy"] = "dry_run"
        payload = {
            "title": info.get("title"), "url": info.get("url"),
            "author": (info.get("author") or {}).get("login", ""),
            "assignees": ghclient.pr_assignees(info),
            "head_ref": info.get("headRefName") or "",
            "source": "gap-lens-rereview" if gap_lens_spec else "manual-rereview",
            "rereview_source_card_id": int(source_card_id),
            "rereview_source_status": source["status"],
            "rereview_source_kind": source["kind"],
            "review_policy": review_policy,
            "review_pipeline": config.CFG.get("review_pipeline", "legacy"),
            "review_mode": review_mode,
        }
        if gap_lens_spec:
            payload["gap_lens"] = gap_lens_spec
        if review_mode == "single" and model_tier in engines.SINGLE_MODEL_TIERS:
            payload["single_model_tier"] = model_tier
        target_id = db.upsert_card(
            c, target_key, "review", source["repo"], source["pr_number"],
            status="intake", head_sha=source["head_sha"],
            base_sha=info.get("baseRefName"), payload=payload,
        )
        db.set_engine(c, target_id, engine)
        db.set_status(c, source_card_id, "archived")
        # F1: archived/교체되는 기존 카드의 doc 리마인드 대기를 무효화한다.
        db.clear_doc_reminders(c, source["repo"], source["pr_number"], exclude_card_id=target_id)
        # F3 + R3-1: 오염된 실제 게시 행(comment_id='DRYRUN')을 먼저 원 URL로 복구(모호 성공 흔적·전송 중 행 보류)한 뒤 미게시 DRYRUN만 supersede한다.
        hold_fps = db.heal_polluted_dryrun_findings(c, source["repo"], source["pr_number"])
        pending_ids = db.in_flight_pending_finding_ids(c, source["repo"], source["pr_number"])
        # Same-head re-review replaces unpublished DRYRUN drafts so repeated re-reviews
        # do not accumulate duplicate findings under slightly different slugs.
        sup_clauses = [
            "repo=?", "pr_number=?", "(card_id=? OR head_sha=?)", db.PUBLISHABLE_DRYRUN_SQL,
        ]
        sup_params: list = [db.now(), source["repo"], source["pr_number"], source_card_id, source["head_sha"]]
        if hold_fps:
            ph = ",".join("?" * len(hold_fps))
            sup_clauses.append(f"fp NOT IN ({ph})")
            sup_params.extend(sorted(hold_fps))
        if pending_ids:
            ph = ",".join("?" * len(pending_ids))
            sup_clauses.append(f"id NOT IN ({ph})")
            sup_params.extend(sorted(pending_ids))
        sup = c.execute(
            f"UPDATE findings SET status='superseded', updated_at=? WHERE {' AND '.join(sup_clauses)}",
            tuple(sup_params),
        ).rowcount
        c.execute(
            """UPDATE cards SET status='archived', updated_at=?
               WHERE repo=? AND pr_number=? AND head_sha=?
                 AND kind='approve' AND status='approve_blocked'""",
            (db.now(), source["repo"], source["pr_number"], source["head_sha"]),
        )
        db.log_event(c, "operator_rereview", target_key,
                     {"source_card_id": source_card_id, "engine": engine,
                      "superseded_dryrun": sup,
                      "gap_lens_digest_id": (gap_lens_spec["digest_id"] if gap_lens_spec else None),
                      "gap_lens_targets": (gap_lens_spec["target_count"] if gap_lens_spec else 0),
                      "comment_policy": review_policy.get("comment_policy")})
        c.execute("COMMIT")
        return target_id
    except Exception:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise


def create_coverage_drain(c, source_card_id, engine, model_tier: str | None = None):
    """M-1 A-1 + nit-8: Atomically create one same-head coverage-drain attempt for a commented partial_review card."""
    source = c.execute("SELECT * FROM cards WHERE id=?", (source_card_id,)).fetchone()
    if not source or source["kind"] != "review" or source["status"] != "commented":
        return None
    if "partial_review" not in db.lgtm_blockers(c, source):
        return None
    base_key = f"{keys.rereview_key(source['repo'], source['pr_number'], source['head_sha'], source_card_id)}:drain"
    target_key, existing_id = _resolve_rereview_key(c, base_key)
    if existing_id is not None:
        return existing_id

    info = ghclient.pr_view(source["repo"], source["pr_number"])
    if info.get("state") != "OPEN" or info.get("isDraft") or info.get("headRefOid") != source["head_sha"]:
        return None

    try:
        c.execute("BEGIN IMMEDIATE")
        source = c.execute("SELECT * FROM cards WHERE id=?", (source_card_id,)).fetchone()
        if not source or source["kind"] != "review" or source["status"] != "commented":
            c.execute("ROLLBACK")
            return None
        if "partial_review" not in db.lgtm_blockers(c, source):
            c.execute("ROLLBACK")
            return None
        target_key, existing_id = _resolve_rereview_key(c, base_key)
        if existing_id is not None:
            c.execute("COMMIT")
            return existing_id
        if source["head_sha"] != info.get("headRefOid"):
            c.execute("ROLLBACK")
            return None

        # L7: review_mode is always derived consistently from the chosen engine
        review_mode = "auto" if engine == engines.AUTO_ENGINE else "single"
        payload = {
            "title": info.get("title"), "url": info.get("url"),
            "author": (info.get("author") or {}).get("login", ""),
            "assignees": ghclient.pr_assignees(info),
            "head_ref": info.get("headRefName") or "",
            "source": "coverage-drain",
            "rereview_source_card_id": int(source_card_id),
            "rereview_source_status": source["status"],
            "rereview_source_kind": source["kind"],
            "review_policy": profiles.policy_for_repo(source["repo"]),
            "review_pipeline": "hybrid",
            "review_mode": review_mode,
        }
        if review_mode == "single" and model_tier in engines.SINGLE_MODEL_TIERS:
            payload["single_model_tier"] = model_tier
        target_id = db.upsert_card(
            c, target_key, "review", source["repo"], source["pr_number"],
            status="intake", head_sha=source["head_sha"],
            base_sha=info.get("baseRefName"), payload=payload,
        )
        db.set_engine(c, target_id, engine)
        db.set_status(c, source_card_id, "archived")
        c.execute(
            """UPDATE cards SET status='archived', updated_at=?
               WHERE repo=? AND pr_number=? AND head_sha=?
                 AND kind='approve' AND status='approve_blocked'""",
            (db.now(), source["repo"], source["pr_number"], source["head_sha"]),
        )
        db.log_event(c, "operator_coverage_drain", target_key,
                     {"source_card_id": source_card_id, "engine": engine})
        c.execute("COMMIT")
        return target_id
    except Exception:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise


def _handle_pull_request(c, payload):
    action = payload.get("action")
    if action not in ("opened", "synchronize", "reopened", "ready_for_review"):
        return
    repo = payload["repository"]["full_name"]
    if not _allowed(repo):
        db.log_event(c, "skip_repo", keys.root_key(repo, payload["pull_request"]["number"]))
        return
    pr = payload["pull_request"]["number"]
    ensure_pr_cards(c, repo, pr)


def _handle_slack(c, payload):
    """Store mentions of me (MY_SLACK). 'Mention = anything' per design: any
    message whose text contains <@MY_SLACK>. LLM-free (ADR-001)."""
    ev = payload.get("event", {}) or {}
    if ev.get("type") not in ("message", "app_mention"):
        return
    if ev.get("subtype") or ev.get("bot_id"):  # edits/joins/bot echoes — skip
        return
    text = ev.get("text", "") or ""
    if not MY_SLACK or f"<@{MY_SLACK}>" not in text:
        return
    ch, ts, uid = ev.get("channel", ""), ev.get("ts", ""), ev.get("user", "")
    event_id = payload.get("event_id") or f"{ch}:{ts}"
    permalink = ""
    if SLACK_WORKSPACE and ch and ts:
        permalink = f"https://{SLACK_WORKSPACE}.slack.com/archives/{ch}/p{ts.replace('.', '')}"
    db.insert_mention(
        c, event_id=event_id, channel_id=ch,
        channel_name=slack_names.channel(c, ch),
        user_id=uid, user_name=slack_names.user(c, uid),
        text=text, ts=ts, permalink=permalink,
    )
    db.log_event(c, "slack_mention", event_id, {"channel": ch, "user": uid})


def process_event(c, event_type: str, payload: dict):
    if event_type == "pull_request":
        _handle_pull_request(c, payload)
    elif event_type == "slack":
        _handle_slack(c, payload)
    else:
        # push / issue_comment / pull_request_review handled by monitor stage
        db.log_event(c, "event_noted", detail={"event": event_type})


def drain(c):
    import json
    rows = db.pending_inbox(c)
    for row in rows:
        try:
            payload = json.loads(row["raw"])
        except Exception as e:  # noqa: BLE001 - malformed payload cannot recover
            db.log_event(c, "router_bad_payload", detail={"inbox_id": row["id"], "error": str(e)})
            db.mark_inbox_done(c, row["id"])
            continue
        try:
            process_event(c, row["event_type"], payload)
            db.mark_inbox_done(c, row["id"])
        except Exception as e:  # noqa: BLE001 - keep draining; record failure
            # A transient failure (gh hiccup) should retry on the next drain, but
            # a permanently broken event (deleted repo, revoked access) must not
            # be replayed forever — same give-up shape as tick's stage retries.
            key = f"inbox:{row['id']}"
            db.log_event(c, "router_error", key, {"inbox_id": row["id"], "error": str(e)})
            fails = c.execute(
                "SELECT COUNT(*) n FROM events WHERE key=? AND type='router_error'", (key,),
            ).fetchone()["n"]
            if fails >= MAX_INBOX_RETRIES:
                db.mark_inbox_done(c, row["id"])
                db.log_event(c, "router_gave_up", key,
                             {"inbox_id": row["id"], "event": row["event_type"], "fails": fails})
    return len(rows)
