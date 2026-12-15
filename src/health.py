"""Cached remote observations and live, deterministic risk signals for board cards."""
import bisect
import fcntl
import json
import logging
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone

from . import approver, config, db, ghclient, settings, worktree

CFG = config.CFG
LOG = logging.getLogger(__name__)
BOARD_STATUSES = ("commented", "approve_blocked")
GAP_SIGNAL_STATUSES = ("approve_blocked", "approving", "done")
SCALARS = ("commits_total", "comments_total", "reviews_total", "changed_files")
REMOTE_METRICS = (*SCALARS, "non_merge_commits", "non_author_review_turns",
                  "distinct_reviewers", "max_file_churn")
_PR_COMMITS_REST_LIMIT = 250
_MAX_FOREIGN_ACTIVITY_ITEMS = 40
_LGTM_SHORT_RE = re.compile(
    r"^(?:🤖\s*)?(?:[0-9a-f]{7,40}\s*(?:기준\s*)?)?(?:lgtm|looks good(?: to me)?|approved?|ship it|👍+|🙌+|고생하셨습니다|수고하셨습니다|감사합니다|확인했습니다|좋습니다|통과)[\s.!~🎉✅👍]*$",
    re.I,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


class _BudgetExhausted(TimeoutError):
    """The shared refresh window expired, independently of the PR being collected."""


def get(c, repo, pr):
    return c.execute("SELECT * FROM pr_health_signals WHERE repo=? AND pr_number=?", (repo, pr)).fetchone()


def observe_scalar_state(c, repo, pr, info):
    """Mark complete scalar observations for refresh, without advancing the card."""
    def total(key):
        value = info.get(key)
        return value.get("totalCount") if isinstance(value, dict) else None

    head = info.get("headRefOid")
    counts = (total("commits"), total("comments"), total("reviews"), info.get("changedFiles"))
    if info.get("state") != "OPEN" or not head or any(type(n) is not int or n < 0 for n in counts):
        return
    deadline = db.now() - CFG["risk_filter_thresholds"]["health_refresh_ttl_seconds"]
    c.execute("""
        INSERT INTO pr_health_signals(repo, pr_number, head_sha, commits_total, comments_total,
                                      reviews_total, changed_files)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo, pr_number) DO UPDATE SET
            head_sha=excluded.head_sha, commits_total=excluded.commits_total,
            comments_total=excluded.comments_total, reviews_total=excluded.reviews_total,
            changed_files=excluded.changed_files, dirty=1,
            non_merge_commits=CASE WHEN head_sha=excluded.head_sha THEN non_merge_commits END,
            non_author_review_turns=CASE WHEN head_sha=excluded.head_sha THEN non_author_review_turns END,
            distinct_reviewers=CASE WHEN head_sha=excluded.head_sha THEN distinct_reviewers END,
            max_file_churn=CASE WHEN head_sha=excluded.head_sha THEN max_file_churn END,
            metrics_json=CASE WHEN head_sha=excluded.head_sha THEN metrics_json END,
            refreshed_at=CASE WHEN head_sha=excluded.head_sha THEN refreshed_at END,
            last_error=CASE WHEN head_sha=excluded.head_sha THEN last_error END,
            retry_after=CASE WHEN head_sha=excluded.head_sha THEN retry_after END
        WHERE head_sha<>excluded.head_sha OR commits_total IS NOT excluded.commits_total
              OR comments_total IS NOT excluded.comments_total OR reviews_total IS NOT excluded.reviews_total
              OR changed_files IS NOT excluded.changed_files OR refreshed_at IS NULL OR refreshed_at<=?
        """, (repo, pr, head, *counts, deadline))


def observe_live_pr_meta(c, repo: str, pr: int, head: str, info: dict | None):
    """Store live `merge_status`/`pr_activity` in `pr_health_signals.metrics_json` without touching `cards` or `dirty`."""
    if not isinstance(info, dict) or info.get("state") != "OPEN" or not head:
        return
    has_merge_signal = any(k in info and info.get(k) for k in ("mergeable", "mergeStateStatus"))
    ms = ghclient.merge_status_from_pr_info(info) if has_merge_signal else None
    act = ghclient.pr_activity_from_pr_info(info)
    if not ms and not act:
        return
    row = get(c, repo, pr)
    if row is None or row["head_sha"] != head:
        return
    meta = _object(row["metrics_json"])
    changed = False
    if ms:
        prev_ms = meta.get("live_merge_status") if isinstance(meta.get("live_merge_status"), dict) else {}
        if {k: v for k, v in prev_ms.items() if k != "synced_at"} != {k: v for k, v in ms.items() if k != "synced_at"}:
            meta["live_merge_status"] = ms
            changed = True
    if act:
        prev_act = meta.get("live_pr_activity") if isinstance(meta.get("live_pr_activity"), dict) else {}
        if {k: v for k, v in prev_act.items() if k != "synced_at"} != {k: v for k, v in act.items() if k != "synced_at"}:
            meta["live_pr_activity"] = act
            changed = True
    if changed:
        c.execute(
            "UPDATE pr_health_signals SET metrics_json=? WHERE repo=? AND pr_number=? AND head_sha=?",
            (json.dumps(meta, ensure_ascii=False), repo, pr, head),
        )


def _timeout(deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _BudgetExhausted("PR evidence budget exhausted")
    return min(limit, remaining)


@contextmanager
def _budgeted_timeout(deadline, limit):
    timeout = _timeout(deadline, limit)
    try:
        yield timeout
    except subprocess.TimeoutExpired as exc:
        if timeout < limit or time.monotonic() >= deadline:
            raise _BudgetExhausted("PR evidence budget exhausted") from exc
        raise


def _activity(repo, pr, deadline):
    prefix = f"repos/{repo}/pulls/{pr}"
    with _budgeted_timeout(deadline, 15) as timeout:
        info = json.loads(ghclient._run(["api", prefix], timeout=timeout).stdout)
    if not isinstance(info, dict):
        raise ValueError("expected PR metadata")
    if info.get("state") != "open":
        return info, [], {}

    def entries(route):
        with _budgeted_timeout(deadline, 15) as timeout:
            output = ghclient._run(["api", f"{route}?per_page=100", "--paginate", "-q", ".[] | @json"],
                                   timeout=timeout).stdout
        # gh serializes object values as compact JSON (one object per line).
        rows = [json.loads(line) for line in output.splitlines() if line.strip()]
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError("expected PR evidence objects")
        return rows

    commits = entries(f"{prefix}/commits")
    return info, commits, {
        "issue": entries(f"repos/{repo}/issues/{pr}/comments"),
        "review": entries(f"{prefix}/reviews"),
        "inline": entries(f"{prefix}/comments"),
    }


def _commit_sampled(info, commits, head):
    """Identify the REST endpoint's capped prefix and reject other incomplete histories."""
    if not commits or commits[-1].get("sha") == head:
        return False
    total = info.get("commits")
    if type(total) is int and total > _PR_COMMITS_REST_LIMIT and len(commits) == _PR_COMMITS_REST_LIMIT:
        return True
    raise ValueError("commit collection did not reach the expected head")


def _identity(actor):
    value = actor.get("id")
    login = str(actor.get("login") or "").casefold()
    return (str(value) if value is not None else "", login)


def _author_matcher(info):
    authors = [_identity(actor) for actor in [info.get("user") or {}, *(info.get("assignees") or [])]]
    ids = {uid for uid, _ in authors if uid}
    logins = {login for _, login in authors if login}
    fallback = {login for uid, login in authors if not uid and login}

    def matches(actor):
        uid, login = _identity(actor)
        return (uid in ids or login in fallback) if uid else login in logins

    return matches


def _timeline(info, entries):
    """Yield one item per source and remote id, excluding diagnostic posts and pending reviews."""
    authors = _author_matcher(info)
    seen = set()
    for source, items in entries.items():
        for item in items:
            ident = (source, item.get("id"))
            actor = item.get("user") or {}
            date = item.get("submitted_at") if source == "review" else item.get("created_at")
            if ident in seen or not ident[1] or not date or item.get("state") == "PENDING":
                continue
            seen.add(ident)
            if ghclient.is_diagnostic_comment(item.get("body"), _identity(actor)[1]):
                continue
            yield source, item, actor, date, authors(actor)


def _review_metrics(info, commits, entries, allowlist):
    authors = _author_matcher(info)
    epochs = sorted({
        date for commit in commits
        if authors(commit.get("author") or {}) or authors(commit.get("committer") or {})
        if (date := ((commit.get("commit") or {}).get("committer") or {}).get("date"))
    })
    activities = list(_timeline(info, entries))
    ids_by_login = defaultdict(set)
    for _, _, actor, _, _ in activities:
        uid, login = _identity(actor)
        if uid and login:
            ids_by_login[login].add(uid)

    def reviewer_id(actor):
        uid, login = _identity(actor)
        known = ids_by_login[login]
        return uid or (next(iter(known)) if len(known) == 1 else login)

    lookout = {reviewer_id(actor) for _, item, actor, _, _ in activities
               if ghclient.FP_MARKER in (item.get("body") or "")}
    allowed_bots = {login.casefold().removesuffix("[bot]") for login in allowlist}
    turns, reviewers = set(), set()
    for _, item, actor, date, author in activities:
        _, login = _identity(actor)
        identity = reviewer_id(actor)
        if author or not identity:
            continue
        if actor.get("type") == "Bot" and login.removesuffix("[bot]") not in allowed_bots:
            continue
        turns.add(bisect.bisect_right(epochs, date))
        reviewers.add("lookout" if identity in lookout else ("actor", identity))
    return len(turns), len(reviewers)


def _norm_login(login: str | None) -> str:
    return str(login or "").strip().casefold().removesuffix("[bot]")


def _cached_my_norm_login() -> str:
    """0-API read of already-cached GitHub viewer login (never triggers an extra `gh api user` call)."""
    for attr in ("_MY_LOGIN", "_my_login_cache"):
        val = getattr(ghclient, attr, None)
        if isinstance(val, str) and val.strip():
            return _norm_login(val)
    return ""


def _is_own_lookout_post(
    body: str,
    norm_actor: str,
    my_actor: str,
    *,
    url: str = "",
    my_posted_urls: set[str] | None = None,
    my_posted_fps: set[str] | None = None,
) -> bool:
    if not ghclient.is_bot_body(body):
        return False
    if url and my_posted_urls and url in my_posted_urls:
        return True
    if my_actor and norm_actor:
        return norm_actor == my_actor
    if my_posted_urls is not None or my_posted_fps is not None:
        # DB-backed 0-API fallback when viewer login is not yet cached:
        # treat FP-marked comments as ours only when our DB recorded posting that URL or FP.
        if ghclient.FP_MARKER in (body or ""):
            fps = [fp for fp, *_ in ghclient.parse_findings(body or "")]
            if fps:
                return bool(my_posted_fps and any(fp in my_posted_fps for fp in fps))
    return True


def _foreign_activity_summary(
    info,
    commits,
    entries,
    allowlist,
    *,
    repo: str = "",
    pr: int = 0,
    my_login: str | None = None,
    my_posted_urls: set[str] | None = None,
    my_posted_fps: set[str] | None = None,
) -> dict:
    """0-LLM, 0-extra-API summary of non-author, non-own-Lookout reviewer activity from REST timeline."""
    my_actor = _norm_login(my_login) if my_login is not None else _cached_my_norm_login()
    all_commits = list(commits or [])
    chosen = None
    for cm in reversed(all_commits):
        parents = cm.get("parents")
        if isinstance(parents, list) and len(parents) >= 2:
            continue
        chosen = cm
        break
    if chosen is None and all_commits:
        chosen = all_commits[-1]
    cmeta = (chosen.get("commit") or {}) if isinstance(chosen, dict) else {}
    floor_iso = str(
        (cmeta.get("committer") or {}).get("date")
        or (cmeta.get("author") or {}).get("date")
        or ""
    )
    anchor_sha = str((chosen.get("sha") if isinstance(chosen, dict) else "") or "")
    head_sha = str((info.get("head") or {}).get("sha") or "")
    recent_round_commits = {s for s in (head_sha, anchor_sha) if s}
    if all_commits and anchor_sha and any(str(cm.get("sha") or "") == anchor_sha for cm in all_commits):
        for cm in reversed(all_commits):
            sha_c = str(cm.get("sha") or "")
            if sha_c:
                recent_round_commits.add(sha_c)
            if sha_c == anchor_sha:
                break

    allowed_bots = {_norm_login(b) for b in (allowlist or []) if b}
    activities = sorted(
        _timeline(info, entries),
        key=lambda r: (r[3], r[0], str(r[1].get("id") or "")),
    )

    latest_review_by_actor: dict[str, dict] = {}
    for source, item, actor, date, is_author in activities:
        body = str(item.get("body") or "")
        norm_actor = _norm_login(actor.get("login"))
        item_url = str(item.get("html_url") or "").strip()
        if is_author or _is_own_lookout_post(
            body, norm_actor, my_actor, url=item_url,
            my_posted_urls=my_posted_urls, my_posted_fps=my_posted_fps,
        ) or ghclient.is_relax_comment(body):
            continue
        if source == "review":
            st = str(item.get("state") or "").upper()
            if st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                if norm_actor:
                    latest_review_by_actor[norm_actor] = {
                        "id": str(item.get("id") or ""),
                        "state": st,
                        "date": str(date or ""),
                    }

    url_pat = (
        re.compile(
            rf"^https://github\.com/{re.escape(repo)}/pull/{int(pr)}#(issuecomment-\d+|discussion_r\d+|pullrequestreview-\d+)$",
            re.I,
        )
        if repo and pr
        else None
    )

    items: list[dict] = []
    changes_requested_reviewers: list[str] = []
    cr_seen: set[str] = set()
    for source, item, actor, date, is_author in activities:
        raw_body = str(item.get("body") or "")
        cid_str = str(item.get("id") or "")
        if not cid_str or is_author:
            continue
        login_raw = str(actor.get("login") or "").strip()
        norm_actor = _norm_login(login_raw)
        if not norm_actor:
            continue
        raw_url_chk = str(item.get("html_url") or "").strip()
        if _is_own_lookout_post(
            raw_body, norm_actor, my_actor, url=raw_url_chk,
            my_posted_urls=my_posted_urls, my_posted_fps=my_posted_fps,
        ) or ghclient.is_relax_comment(raw_body):
            continue
        if str(actor.get("type") or "").casefold() == "bot" and norm_actor not in allowed_bots:
            continue

        cleaned = _HTML_COMMENT_RE.sub("", raw_body).strip()
        updated_at = str(item.get("updated_at") or date or "")
        review_state = str(item.get("state") or "").upper() if source == "review" else ""
        if source == "review" and review_state == "DISMISSED":
            continue

        latest_rev = latest_review_by_actor.get(norm_actor)
        reviewer_approved_after = bool(
            latest_rev is not None
            and latest_rev["state"] == "APPROVED"
            and str(date or "") < latest_rev["date"]
        )
        if reviewer_approved_after and source != "inline":
            continue

        is_cur = False
        is_carried = False
        if source == "review":
            if review_state == "APPROVED" and (not cleaned or _LGTM_SHORT_RE.fullmatch(cleaned)):
                continue
            if not cleaned and review_state != "CHANGES_REQUESTED":
                continue
            commit_id = str(item.get("commit_id") or "")
            is_cur = (commit_id in recent_round_commits) if commit_id else ((not floor_iso) or str(date) >= floor_iso)
            is_carried = (
                not is_cur
                and latest_rev is not None
                and latest_rev["id"] == cid_str
                and latest_rev["state"] == "CHANGES_REQUESTED"
            )
            if not is_cur and not is_carried:
                continue
            if latest_rev is not None and latest_rev["id"] == cid_str and latest_rev["state"] == "CHANGES_REQUESTED":
                if norm_actor not in cr_seen:
                    cr_seen.add(norm_actor)
                    changes_requested_reviewers.append(login_raw)
        elif source == "inline":
            if not cleaned:
                continue
            orig_cid = str(item.get("original_commit_id") or item.get("commit_id") or "")
            edited_after = bool(floor_iso and str(date) < floor_iso <= updated_at)
            is_cur = (orig_cid in recent_round_commits) or edited_after or ((not orig_cid) and ((not floor_iso) or str(date) >= floor_iso))
            if not is_cur:
                continue
        else:
            if not cleaned or _LGTM_SHORT_RE.fullmatch(cleaned):
                continue
            edited_after = bool(floor_iso and str(date) < floor_iso <= updated_at)
            is_cur = (not floor_iso) or str(date) >= floor_iso or edited_after
            if not is_cur:
                continue

        raw_url = str(item.get("html_url") or "").strip()
        safe_url = raw_url if (url_pat and url_pat.fullmatch(raw_url)) else ""
        items.append({
            "ref_id": f"{source}:{cid_str}",
            "source": source,
            "author": login_raw,
            "created_at": str(date or ""),
            "updated_at": updated_at,
            "review_state": review_state,
            "path": str(item.get("path") or "")[:200],
            "line": str(item.get("line") or item.get("original_line") or "")[:20],
            "url": safe_url,
            "round": "current" if is_cur else "carried",
        })

    if len(items) > _MAX_FOREIGN_ACTIVITY_ITEMS:
        cr_items = [x for x in items if x["review_state"] == "CHANGES_REQUESTED"]
        other_items = [x for x in items if x["review_state"] != "CHANGES_REQUESTED"]
        rem = max(0, _MAX_FOREIGN_ACTIVITY_ITEMS - len(cr_items))
        items = sorted(cr_items + (other_items[-rem:] if rem > 0 else []), key=lambda x: (x["created_at"], x["ref_id"]))

    return {
        "floor_iso": floor_iso,
        "items": items,
        "changes_requested_reviewers": changes_requested_reviewers,
    }


def _merge_base(path, base, head, deadline):
    if not base or not head:
        return None

    def call(*args):
        with _budgeted_timeout(deadline, 5) as timeout:
            return worktree._git(path, *args, check=False, offline=True, timeout=timeout)

    def has_commit(sha):
        result = call("cat-file", "-e", f"{sha}^{{commit}}")
        if result.returncode == 0:
            return True
        if result.returncode == 1 or "Not a valid object name" in result.stderr:
            return False
        raise RuntimeError("could not check a commit in the local mirror")

    if not has_commit(base) or not has_commit(head):
        return None
    result = call("merge-base", base, head)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise RuntimeError("could not calculate the local merge base")
    merge_base = result.stdout.strip()
    if not merge_base or not has_commit(merge_base):
        return None
    return merge_base


def _churn(repo, base, head, deadline):
    path = os.path.join(config.path(CFG["repo_cache_dir"]), worktree._slug(repo))
    if not os.path.isdir(os.path.join(path, ".git")):
        return None, None
    merge_base = _merge_base(path, base, head, deadline)
    if not merge_base:
        return None, None
    with _budgeted_timeout(deadline, 5) as timeout:
        proc = worktree._git(path, "log", "--no-merges", "--no-renames", "--name-only", "-z",
                             "--format=%x00%x00", f"{merge_base}..{head}", offline=True,
                             timeout=timeout)
    changes = Counter()
    # In -z output filenames are NUL-terminated and commits are separated by empty fields.
    for block in proc.stdout.split("\0\0"):
        changes.update(set(block.removeprefix("\0").removeprefix("\n").split("\0")) - {""})
    return max(changes.values(), default=0), merge_base


def _refresh(c):
    thresholds = CFG["risk_filter_thresholds"]
    budget = thresholds["health_batch_budget_seconds"]
    deadline = time.monotonic() + budget
    minimum_remaining = min(8, budget / 2)
    rows = c.execute("""
        SELECT h.* FROM pr_health_signals h WHERE dirty=1
          AND (retry_after IS NULL OR retry_after<=?)
          AND EXISTS (SELECT 1 FROM cards WHERE repo=h.repo AND pr_number=h.pr_number
                      AND head_sha=h.head_sha AND status IN ('commented', 'approve_blocked'))
        ORDER BY COALESCE(refreshed_at, 0), repo, pr_number LIMIT ?
        """, (db.now(), thresholds["health_batch_per_tick"])).fetchall()
    refreshed = 0
    for row in rows:
        if deadline - time.monotonic() < minimum_remaining:
            break
        repo, pr, head = row["repo"], row["pr_number"], row["head_sha"]
        # Compare the full observation as well as head. A newer monitor observation or
        # completed refresh wins over a slow response from another process.
        match = """ WHERE repo=? AND pr_number=? AND head_sha=? AND dirty=1
                    AND commits_total IS ? AND comments_total IS ? AND reviews_total IS ?
                    AND changed_files IS ? AND refreshed_at IS ? AND retry_after IS ?
                    AND EXISTS (SELECT 1 FROM cards WHERE repo=? AND pr_number=?
                                AND head_sha=? AND status IN ('commented','approve_blocked'))"""
        args = (repo, pr, head, *(row[k] for k in SCALARS), row["refreshed_at"],
                row["retry_after"], repo, pr, head)
        try:
            info, commits, entries = _activity(repo, pr, deadline)
            if info.get("state") != "open" or (info.get("head") or {}).get("sha") != head:
                raise ValueError("remote PR state or head changed")
            sampled = _commit_sampled(info, commits, head)
            if sampled:
                with _budgeted_timeout(deadline, 15) as timeout:
                    observed = ghclient.pr_view(repo, pr, timeout=timeout)
                if observed.get("state") != "OPEN" or observed.get("headRefOid") != head:
                    raise ValueError("remote PR state or head changed during sample collection")
            turns, reviewers = _review_metrics(info, commits, entries, thresholds["health_review_bot_allowlist"])
            my_urls: set[str] = set()
            my_fps: set[str] = set()
            for fr in c.execute(
                "SELECT fp, comment_id FROM findings WHERE repo=? AND pr_number=?",
                (repo, pr),
            ).fetchall():
                cid_val = str(fr["comment_id"] or "").strip()
                if cid_val and db.is_my_post(cid_val):
                    my_urls.add(cid_val)
                    if fr["fp"]:
                        my_fps.add(str(fr["fp"]))
            foreign_activity = _foreign_activity_summary(
                info, commits, entries, thresholds["health_review_bot_allowlist"],
                repo=repo, pr=pr, my_posted_urls=my_urls, my_posted_fps=my_fps,
            )
            non_merge = sum(len(commit.get("parents") or []) <= 1 for commit in commits)
            churn, merge_base = _churn(repo, (info.get("base") or {}).get("sha"), head, deadline)
            prev_meta = _object(row["metrics_json"])
            meta = {"sampled": sampled, "sampled_commits": len(commits), "merge_base": merge_base,
                    "activity_counts": {source: len(items) for source, items in entries.items()},
                    "foreign_activity": foreign_activity}
            for keep_k in ("live_merge_status", "live_pr_activity"):
                if isinstance(prev_meta.get(keep_k), dict):
                    meta[keep_k] = prev_meta[keep_k]
        except _BudgetExhausted:
            break
        except Exception as exc:
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) and time.monotonic() >= deadline:
                break
            LOG.debug("PR health refresh failed for %s#%s (%s)", repo, pr, type(exc).__name__)
            c.execute("UPDATE pr_health_signals SET last_error=?, retry_after=?" + match,
                      (type(exc).__name__, db.now() + 300, *args))
            continue
        refreshed += c.execute("""
            UPDATE pr_health_signals SET non_merge_commits=?, non_author_review_turns=?,
                distinct_reviewers=?, max_file_churn=?, metrics_json=?, dirty=0,
                refreshed_at=?, last_error=NULL, retry_after=NULL
            """ + match, (non_merge, turns, reviewers, churn, json.dumps(meta), db.now(), *args)).rowcount
    return refreshed


def refresh_dirty_batch(c=None):
    """Refresh bounded subsets of dirty rows after the caller releases fast.lock."""
    if c is not None:
        return _refresh(c)
    lock_path = config.path("logs/health-refresh.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        with db.connect() as conn:
            return _refresh(conn)


def _object(raw):
    try:
        obj = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _card_evidence(c, card):
    payload = _object(card["payload"])
    if card["status"] != "approve_blocked":
        return payload
    source_id, attempt_id = payload.get("review_card_id"), payload.get("review_attempt_id")
    if type(source_id) is int and attempt_id:
        linked = c.execute("""SELECT 1 FROM cards WHERE id=? AND key=? AND kind='review'
                              AND repo=? AND pr_number=? AND head_sha=?""",
                           (source_id, attempt_id, card["repo"], card["pr_number"], card["head_sha"])).fetchone()
        if linked:
            return payload
    review = approver.gate_source_review(c, card)
    return None if review is None else _object(review["payload"])


def _repeated_reminders(c, repo, pr):
    publications = defaultdict(set)
    rows = c.execute("""
        SELECT e.detail FROM events e WHERE e.type IN ('comment_posted', 'comment_post_recovered')
          AND e.key IN (SELECT key FROM cards WHERE repo=? AND pr_number=?)
        """, (repo, pr)).fetchall()
    for row in rows:
        detail = _object(row["detail"])
        url = detail.get("url")
        if not db.is_my_post(url):
            continue
        fps = detail.get("fps") or []
        if not fps:
            ids = detail.get("ids") or []
            ids = [item for item in ids if type(item) is int] if isinstance(ids, list) else []
            if ids:
                placeholders = ",".join("?" for _ in ids)
                fps = [f["fp"] for f in c.execute(f"""SELECT fp FROM findings
                           WHERE repo=? AND pr_number=? AND id IN ({placeholders})""", (repo, pr, *ids))]
        if not isinstance(fps, list):
            continue
        marker = re.search(r"#issuecomment-(\d+)$", str(url))
        post_identity = marker[1] if marker else str(url)
        for fp in fps:
            if isinstance(fp, str) and fp:
                publications[fp].add(post_identity)
    return sum(len(urls) >= 2 for urls in publications.values())


def evaluate_card_risks(c, card, health_row, *, open_blocking=None, thresholds=None):
    if card["status"] not in BOARD_STATUSES:
        return {"risks": [], "metrics": {}}
    limits = {**(settings.risk_thresholds(c) if thresholds is None else CFG["risk_filter_thresholds"]), **(thresholds or {})}
    repo, pr = card["repo"], card["pr_number"]
    meta = _card_evidence(c, card)
    current = health_row if health_row is not None and health_row["head_sha"] == card["head_sha"] else None
    metrics = {key: current[key] if current is not None else None for key in REMOTE_METRICS}
    if open_blocking is None:
        open_blocking = {"mine": db.open_blocking_findings_count(c, repo, pr),
                         "foreign": db.open_foreign_blocking_findings_count(c, repo, pr)}
    sampled = bool(_object(current["metrics_json"]).get("sampled")) if current is not None else False
    metrics.update(open_blocking=open_blocking, partial_review=None if meta is None else bool(meta.get("partial_review")),
                   sampled=sampled,
                   circuit_breaker_files=None if meta is None else (meta.get("circuit_breaker_files") or []),
                   repeated_reminder_count=_repeated_reminders(c, repo, pr),
                   refreshed_at=current["refreshed_at"] if current is not None else None,
                   state=("stale" if current["dirty"] and current["refreshed_at"] else
                          "fresh" if not current["dirty"] else "pending") if current is not None else "unknown")

    def at_least(key, limit):
        return metrics[key] is not None and metrics[key] >= limits[limit]

    risks = []
    if metrics["circuit_breaker_files"] or (at_least("max_file_churn", "min_file_churn")
                                           and at_least("non_author_review_turns", "min_churn_turns")):
        risks.append("regression_suspect")
    if metrics["repeated_reminder_count"]:
        risks.append("repeat_feedback")
    if at_least("non_author_review_turns", "min_review_turns") and at_least("distinct_reviewers", "min_distinct_reviewers"):
        risks.append("multi_reviewer_churn")
    if metrics["partial_review"] or (at_least("changed_files", "min_large_files")
                                     and at_least("non_merge_commits", "min_commits")):
        risks.append("scope_bloat")
    return {"risks": risks, "metrics": metrics}


def review_completed_timestamp(c, card) -> float | None:
    """Resolve the UTC epoch timestamp when our source review for this card finished (0-API)."""
    if card is None:
        return None
    src = approver.gate_source_review(c, card) if card["kind"] == "approve" else card
    if src is not None:
        ev = c.execute(
            """SELECT ts FROM events
               WHERE key=? AND type IN ('review_lgtm', 'comment_nothing_to_post')
               ORDER BY id DESC LIMIT 1""",
            (src["key"],),
        ).fetchone()
        if ev and ev["ts"]:
            return float(ev["ts"])
        att = c.execute(
            """SELECT updated_at FROM review_attempts
               WHERE attempt_id=? AND status='completed'
               ORDER BY seq DESC LIMIT 1""",
            (src["key"],),
        ).fetchone()
        if att and att["updated_at"]:
            return float(att["updated_at"])
        if src["updated_at"]:
            return float(src["updated_at"])
    if card["kind"] == "approve":
        ev = c.execute(
            """SELECT ts FROM events
               WHERE key=? AND type IN ('approve_gate_created', 'approve_gate_reactivated')
               ORDER BY id DESC LIMIT 1""",
            (card["key"],),
        ).fetchone()
        if ev and ev["ts"]:
            return float(ev["ts"])
    return None


def epoch_to_iso_utc(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str | None) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def evaluate_triage_hold(
    merge_status: dict | None,
    pr_activity: dict | None,
    *,
    stale_days: int = 14,
    dormant_days: int = 30,
    now_ts: float | None = None,
) -> dict:
    """Deterministic, fail-open evaluator for stale (`last_commit_at`) & conflicting PRs.

    - Only `mergeable == CONFLICTING` or `merge_state == DIRTY` counts as a conflict
      (`BEHIND`, `UNKNOWN`, and missing metadata are NOT conflicts).
    - Missing `last_commit_at` stays `age_tier='unknown'` (fail-open: never hidden).
    """
    ms = merge_status if isinstance(merge_status, dict) else {}
    act = pr_activity if isinstance(pr_activity, dict) else {}
    stale_d = max(1, int(stale_days))
    dormant_d = max(stale_d, int(dormant_days))
    now = float(time.time() if now_ts is None else now_ts)

    mergeable = str(ms.get("mergeable") or "").strip().upper()
    merge_state = str(ms.get("merge_state") or "").strip().upper()
    base_ref = str(ms.get("base_ref") or "").strip()
    is_conflict = (mergeable == "CONFLICTING") or (merge_state == "DIRTY")
    is_behind = (merge_state == "BEHIND") and not is_conflict

    pr_created_at = str(act.get("pr_created_at") or "").strip()
    pr_updated_at = str(act.get("pr_updated_at") or "").strip()
    last_commit_at = str(act.get("last_commit_at") or "").strip()
    commit_ts = _parse_iso_utc(last_commit_at)
    age_days: int | None = None
    if commit_ts is not None:
        age_days = max(0, int((now - commit_ts) // 86400))

    if age_days is None:
        age_tier = "unknown"
    elif age_days >= dormant_d:
        age_tier = "dormant"
    elif age_days >= stale_d:
        age_tier = "stale"
    elif age_days >= 7:
        age_tier = "aging"
    else:
        age_tier = "active"

    reasons: list[str] = []
    if is_conflict:
        reasons.append("conflict")
    if age_tier == "dormant":
        reasons.append("dormant")
    elif age_tier == "stale":
        reasons.append("stale")

    if is_conflict and age_tier not in ("stale", "dormant"):
        sort_rank = 0
    elif age_tier == "stale" and is_conflict:
        sort_rank = 1
    elif age_tier == "stale":
        sort_rank = 2
    elif age_tier == "dormant" and is_conflict:
        sort_rank = 3
    elif age_tier == "dormant":
        sort_rank = 4
    else:
        sort_rank = 9

    return {
        "is_held": bool(reasons),
        "reasons": reasons,
        "is_conflict": is_conflict,
        "is_behind": is_behind,
        "base_ref": base_ref,
        "age_days": age_days,
        "age_tier": age_tier,
        "stale_days": stale_d,
        "dormant_days": dormant_d,
        "hold_sort_rank": sort_rank,
        "pr_created_at": pr_created_at,
        "pr_updated_at": pr_updated_at,
        "last_commit_at": last_commit_at,
    }


def evaluate_foreign_gap_signal(c, card, health_row, *, latest_pass_gap: dict | None = None) -> dict | None:
    """0-LLM, 0-API Stage 1 signal for approve_blocked/done cards showing foreign comments vs our review."""
    if card is None or card["status"] not in GAP_SIGNAL_STATUSES:
        return None
    rev_ts = review_completed_timestamp(c, card)
    rev_iso = epoch_to_iso_utc(rev_ts)
    current = health_row if (health_row is not None and health_row["head_sha"] == card["head_sha"]) else None
    meta = _object(current["metrics_json"]) if current is not None else {}
    fa = meta.get("foreign_activity") if isinstance(meta.get("foreign_activity"), dict) else None

    if current is None:
        health_state = "unknown"
    elif current["dirty"] and current["refreshed_at"]:
        health_state = "stale"
    elif current["dirty"]:
        health_state = "pending"
    elif fa is None:
        health_state = "uncollected"
    else:
        health_state = "fresh"

    items = list(fa.get("items") or []) if isinstance(fa, dict) else []
    cr_reviewers = list(fa.get("changes_requested_reviewers") or []) if isinstance(fa, dict) else []

    pre_items: list[dict] = []
    post_items: list[dict] = []
    reviewers: list[str] = []
    rev_seen: set[str] = set()
    latest_at = ""
    for it in items:
        if not isinstance(it, dict):
            continue
        author = str(it.get("author") or "").strip()
        if author and _norm_login(author) not in rev_seen:
            rev_seen.add(_norm_login(author))
            reviewers.append(author)
        created = str(it.get("created_at") or "")
        updated = str(it.get("updated_at") or created)
        if created > latest_at:
            latest_at = created
        if rev_iso and (created > rev_iso or updated > rev_iso):
            post_items.append(it)
        else:
            pre_items.append(it)

    for cr in cr_reviewers:
        if cr and _norm_login(cr) not in rev_seen:
            rev_seen.add(_norm_login(cr))
            reviewers.append(cr)

    total_count = len(pre_items) + len(post_items)
    has_signal = bool(total_count > 0 or cr_reviewers)

    # Determine whether Stage 2 pass_gap digest already verified current head clean with no new comments (Q9)
    verified_clean = False
    gap_digest_summary = None
    pending = 0
    incomplete = False
    if isinstance(latest_pass_gap, dict) and latest_pass_gap.get("status") == "ready":
        cur_cm = current["comments_total"] if current is not None else None
        cur_rv = current["reviews_total"] if current is not None else None
        stale_act = bool(
            (cur_cm is not None and latest_pass_gap.get("comments_total") is not None and int(cur_cm) > int(latest_pass_gap["comments_total"]))
            or (cur_rv is not None and latest_pass_gap.get("reviews_total") is not None and int(cur_rv) > int(latest_pass_gap["reviews_total"]))
        )
        stale_head = bool(card["head_sha"] and latest_pass_gap.get("head_sha") != card["head_sha"])
        counts = latest_pass_gap.get("verdict_counts") or {}
        missed_n = int(counts.get("likely_missed_blocker") or 0)
        needs_n = int(counts.get("needs_check") or 0)
        needs_review_n = int(latest_pass_gap.get("needs_review_count") or 0)
        unclassified_n = int(latest_pass_gap.get("unclassified_count") or 0)
        pending = max(int(latest_pass_gap.get("pending_count") or 0), needs_review_n + unclassified_n)
        incomplete = bool(pending or stale_head or stale_act)
        gap_digest_summary = {
            "pending_count": pending,
            "focus_count": latest_pass_gap.get("focus_count"),
            "legacy": bool(latest_pass_gap.get("legacy")),
            "id": latest_pass_gap.get("id"),
            "stale_head": stale_head,
            "stale_activity": stale_act,
            "missed_count": missed_n,
            "needs_check_count": needs_n,
            "needs_review_count": needs_review_n,
            "unclassified_count": unclassified_n,
            "non_blocking_count": int(counts.get("contract_non_blocking") or 0),
            "ledger_count": int(counts.get("already_in_ledger") or 0),
            "total_groups": int(latest_pass_gap.get("group_count") or 0),
        }
        if (
            not incomplete
            and not latest_pass_gap.get("legacy")
            and not cr_reviewers
            and missed_n == 0
            and needs_n == 0
            and needs_review_n == 0
            and unclassified_n == 0
        ):
            verified_clean = True

    # Focused gap-lens termination record (Q4): when a gap-lens rereview on this exact head
    # concluded with 0 blockers (non_blocking/rejected) and no new foreign comments arrived since,
    # break the approve_blocked <-> hold_and_recheck loop cleanly.
    gap_lens_res_out = None
    try:
        card_payload = _object(card["payload"])
    except Exception:  # noqa: BLE001
        card_payload = {}
    raw_glr = card_payload.get("gap_lens_resolution") if isinstance(card_payload, dict) else None
    if isinstance(raw_glr, dict) and raw_glr.get("status") == "cleared":
        res_head = str(raw_glr.get("head_sha") or "")
        res_at = raw_glr.get("resolved_at")
        res_iso = epoch_to_iso_utc(float(res_at)) if res_at else ""
        cur_cm = current["comments_total"] if current is not None else None
        cur_rv = current["reviews_total"] if current is not None else None
        glr_stale_head = bool(card["head_sha"] and res_head != card["head_sha"])
        glr_stale_act = bool(
            (cur_cm is not None and raw_glr.get("comments_total") is not None and int(cur_cm) > int(raw_glr["comments_total"]))
            or (cur_rv is not None and raw_glr.get("reviews_total") is not None and int(cur_rv) > int(raw_glr["reviews_total"]))
            or (latest_at and res_iso and latest_at > res_iso)
        )
        if gap_digest_summary:
            # An older digest alone cannot clear a gate. A completed review of its
            # exact targets is independent evidence, even after a prompt upgrade.
            legacy = latest_pass_gap.get("legacy")
            legacy_mismatch = legacy and (
                raw_glr.get("digest_id") != latest_pass_gap.get("id")
                or not res_head or not res_at or not current
                or not (missed_n + needs_n)
                or raw_glr.get("target_count") != missed_n + needs_n
                or any(current[k] is None or current[k] != latest_pass_gap.get(k)
                       or current[k] != raw_glr.get(k) for k in ("comments_total", "reviews_total")))
            glr_stale_act = bool(glr_stale_act or incomplete or legacy_mismatch or latest_pass_gap.get("focus_remaining")
                                 or latest_pass_gap.get("external_count")
                                 or not raw_glr.get("digest_id")
                                 or raw_glr["digest_id"] not in (latest_pass_gap.get("id"),
                                                                latest_pass_gap.get("cleared_by_digest")))
        glr_active = bool(not glr_stale_head and not glr_stale_act)
        raw_outcomes = raw_glr.get("outcomes")
        if not isinstance(raw_outcomes, list) and raw_glr.get("review_card_id"):
            try:
                raw_outcomes = _collect_gap_lens_outcomes(c, int(raw_glr["review_card_id"]))
            except Exception:  # noqa: BLE001
                raw_outcomes = []
        gap_lens_res_out = {
            "status": "cleared",
            "active": glr_active,
            "stale_head": glr_stale_head,
            "stale_activity": glr_stale_act,
            "digest_id": raw_glr.get("digest_id"),
            "target_count": int(raw_glr.get("target_count") or 0),
            "target_titles": list(raw_glr.get("target_titles") or [])[:5],
            "resolved_at": res_at,
            "review_card_id": raw_glr.get("review_card_id"),
            "reviewer_models": list(raw_glr.get("reviewer_models") or [])[:4],
            "non_blocking_count": int(raw_glr.get("non_blocking_count") or 0),
            "rejected_count": int(raw_glr.get("rejected_count") or 0),
            "outcomes": list(raw_outcomes or [])[:6],
        }
        if glr_active and not cr_reviewers:
            verified_clean = True

    needs_confirm = bool(
        card["status"] == "approve_blocked"
        and has_signal
        and not verified_clean
    )

    return {
        "has_signal": has_signal,
        "needs_confirm": needs_confirm,
        "verified_clean": verified_clean,
        "health_state": health_state,
        "refreshed_at": current["refreshed_at"] if current is not None else None,
        "review_completed_at": rev_ts,
        "review_completed_iso": rev_iso,
        "total_count": total_count,
        "pre_review_count": len(pre_items),
        "post_review_count": len(post_items),
        "reviewers": reviewers,
        "changes_requested_reviewers": cr_reviewers,
        "latest_at": latest_at,
        "pass_gap_digest": gap_digest_summary,
        "gap_lens_resolution": gap_lens_res_out,
    }


_NB_RATIONALE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*)?(?:비차단(?:으로\s*판정한)?\s*(?:이유|사유|근거|판단)|강등\s*(?:이유|사유|근거))(?:\*\*)?\s*[:：]\s*(.+)$"
)
_DEMOTE_CAT_KO = {
    "platform_runtime_assumption": "플랫폼·런타임 미확인 전제",
    "base_unexpanded": "기존 동작 · 범위 미확대",
    "debug_or_test_only_caller": "디버그·테스트 전용 호출자",
    "documented_intended_tradeoff": "문서화된 의도적 트레이드오프",
    "low_practical_impact": "실무 실익 부족 · 경계선 참고",
    "rare_recoverable_edge": "드물고 복구 가능한 제한적 영향",
    "verified": "검증 확인",
}


def _extract_gap_lens_rationale(body: dict, *, status: str, verify_reason: str = "") -> str:
    """Extract a concise Korean explanation of why a focused gap-lens finding was non-blocking/rejected."""
    demote_reason = str(body.get("demote_reason") or "").strip()
    if demote_reason:
        cat = str(body.get("demote_category") or "").strip()
        cat_ko = _DEMOTE_CAT_KO.get(cat, "")
        txt = f"[{cat_ko}] {demote_reason}" if cat_ko else demote_reason
        return " ".join(txt.split())[:360]

    if status == "rejected" and verify_reason:
        return " ".join(str(verify_reason).split())[:360]

    problem = str(body.get("problem") or "").strip()
    for line in problem.splitlines():
        m = _NB_RATIONALE_RE.match(line.strip())
        if m and m.group(1).strip():
            return " ".join(m.group(1).strip().split())[:360]

    if verify_reason:
        return " ".join(str(verify_reason).split())[:360]
    if problem:
        return " ".join(problem.split())[:260]
    return ""


def _collect_gap_lens_outcomes(c, review_card_id: int, card_key: str = "") -> list[dict]:
    """Collect per-finding rationale summaries produced by a `gap-lens-rereview` review card."""
    if not review_card_id:
        return []
    key = card_key
    if not key:
        crow = c.execute("SELECT key FROM cards WHERE id=?", (int(review_card_id),)).fetchone()
        key = str(crow["key"] or "") if crow else ""
    verify_reasons: dict[str, str] = {}
    if key:
        try:
            vevs = c.execute(
                "SELECT detail FROM events WHERE key=? AND type='finding_verified' ORDER BY id ASC",
                (key,),
            ).fetchall()
            for ev in vevs:
                d = _object(ev["detail"])
                fp = str(d.get("fp") or "")
                rsn = str(d.get("reason") or "").strip()
                if fp and rsn:
                    verify_reasons[fp] = rsn
        except Exception:  # noqa: BLE001
            pass
    rows = c.execute(
        """SELECT id, fp, title, file, line, status, COALESCE(blocking_level, 'blocking') AS bl, body
           FROM findings WHERE card_id=? ORDER BY id ASC""",
        (int(review_card_id),),
    ).fetchall()
    out: list[dict] = []
    for r in rows[:6]:
        b = _object(r["body"])
        st = str(r["status"] or "")
        bl = str(r["bl"] or "blocking")
        outcome = "rejected" if st == "rejected" else ("non_blocking" if bl != "blocking" else "blocking")
        rationale = _extract_gap_lens_rationale(b, status=st, verify_reason=verify_reasons.get(str(r["fp"] or ""), ""))
        unverified = b.get("unverified_assumptions")
        residual = ""
        if isinstance(unverified, list) and unverified:
            residual = " ".join(str(unverified[0] or "").split())[:220]
        out.append({
            "finding_id": int(r["id"]),
            "title": str(r["title"] or "")[:160],
            "file": str(r["file"] or ""),
            "line": str(r["line"] or ""),
            "outcome": outcome,
            "demote_category": str(b.get("demote_category") or ""),
            "rationale": rationale,
            "residual_check": residual,
            "foreign_reviewer": str(b.get("foreign_reviewer") or ""),
        })
    return out


def build_gap_lens_resolution(c, card, meta: dict, *, outcome: str) -> dict | None:
    """Build a loop-terminating resolution summary for a completed `gap-lens-rereview` card."""
    if not isinstance(meta, dict) or meta.get("source") != "gap-lens-rereview":
        return None
    gl = meta.get("gap_lens")
    if not isinstance(gl, dict) or not gl.get("targets"):
        return None
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"] or ""
    comments_total = gl.get("comments_total")
    reviews_total = gl.get("reviews_total")
    try:
        hrow = c.execute(
            "SELECT comments_total, reviews_total, head_sha FROM pr_health_signals WHERE repo=? AND pr_number=?",
            (repo, pr),
        ).fetchone()
        if hrow is not None and (hrow["head_sha"] or "") == head:
            if hrow["comments_total"] is not None:
                comments_total = max(int(comments_total or 0), int(hrow["comments_total"]))
            if hrow["reviews_total"] is not None:
                reviews_total = max(int(reviews_total or 0), int(hrow["reviews_total"]))
    except Exception:  # noqa: BLE001
        pass
    rows = c.execute(
        "SELECT status, COALESCE(blocking_level, 'blocking') AS bl FROM findings WHERE card_id=?",
        (card["id"],),
    ).fetchall()
    nb_n = sum(1 for r in rows if r["status"] in ("posted", "confirmed", "unresolved") and r["bl"] != "blocking")
    rej_n = sum(1 for r in rows if r["status"] == "rejected")
    outcomes = _collect_gap_lens_outcomes(c, int(card["id"]), str(card["key"] or ""))
    models: list[str] = []
    for m in (meta.get("hybrid_reviewer_models") or []):
        if isinstance(m, dict):
            eng = str(m.get("engine") or "").strip()
            mod = str(m.get("model") or "").strip()
            eff = str(m.get("effort") or "").strip()
            s = f"{eng}/{mod}" if (eng and mod) else (mod or eng)
            if eff and s:
                s = f"{s} ({eff})"
            if s and s not in models:
                models.append(s)
    return {
        "status": "cleared" if outcome == "cleared" else "blocked",
        "head_sha": head,
        "digest_id": gl.get("digest_id"),
        "lens_keys": list(gl.get("carried_keys") or []) + [t["lens_key"] for t in gl["targets"] if t.get("lens_key")],
        "comments_total": comments_total,
        "reviews_total": reviews_total,
        "target_count": len(gl.get("targets") or []),
        "target_titles": [str(t.get("plain_title") or "")[:120] for t in (gl.get("targets") or [])[:5]],
        "resolved_at": int(db.now()),
        "review_card_id": int(card["id"]),
        "reviewer_models": models[:4],
        "non_blocking_count": nb_n,
        "rejected_count": rej_n,
        "outcomes": outcomes,
    }
