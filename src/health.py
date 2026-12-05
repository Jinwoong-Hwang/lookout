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

from . import approver, config, db, ghclient, settings, worktree

CFG = config.CFG
LOG = logging.getLogger(__name__)
BOARD_STATUSES = ("commented", "approve_blocked")
SCALARS = ("commits_total", "comments_total", "reviews_total", "changed_files")
REMOTE_METRICS = (*SCALARS, "non_merge_commits", "non_author_review_turns",
                  "distinct_reviewers", "max_file_churn")
_PR_COMMITS_REST_LIMIT = 250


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
            non_merge = sum(len(commit.get("parents") or []) <= 1 for commit in commits)
            churn, merge_base = _churn(repo, (info.get("base") or {}).get("sha"), head, deadline)
            meta = {"sampled": sampled, "sampled_commits": len(commits), "merge_base": merge_base,
                    "activity_counts": {source: len(items) for source, items in entries.items()}}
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
