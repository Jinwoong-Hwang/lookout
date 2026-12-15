"""Thin wrappers around the `gh` CLI. Uses the operator's own auth.

Intake reads are deterministic (no LLM). Mutations (comment/approve) are guarded
by dry-run flags in the workers, not here.
"""
import hashlib
import json
import logging
import re
import subprocess
import time

from . import config

GH = config.resolve_bin(config.CFG["gh_bin"])
LOG = logging.getLogger(__name__)
DIAGNOSTIC_MARKER_PREFIX = "<!-- hermes:diagnostic "
_DIAGNOSTIC_MARKER = re.compile(r"<!-- hermes:diagnostic [^<>\r\n]+ -->")


def is_diagnostic_comment(body: str, login: str = "", my_login: str = "") -> bool:
    if login and my_login and login.casefold() != my_login.casefold():
        return False
    lines = (body or "").rstrip().splitlines()
    return bool(lines and _DIAGNOSTIC_MARKER.fullmatch(lines[-1].strip()))


FP_MARKER = "<!-- hermes:fp="
_PRIOR_OPEN_MARKER = re.compile(r"<!-- hermes:prior-open [^<>\r\n]+ -->")
RELAX_POST_MARKER_PREFIX = "<!-- hermes:relax-post="
_RELAX_POST_MARKER_RE = re.compile(r"<!-- hermes:relax-post=[A-Za-z0-9_-]{8,64} -->")
RELAX_TOKEN_RE = re.compile(r"\[lookout:relax[ \t]+([^\]\r\n]+)\](?!:)")
RELAX_REPLY_TOKEN_RE = re.compile(r"\[lookout:relax-reply[ \t]+([^\]\r\n]+)\](?!:)")
_RELAX_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_UNCLOSED_HTML_COMMENT_RE = re.compile(r"<!--.*$", re.S)
_LINK_REF_DEF_RE = re.compile(r"^[ ]{0,3}\[[^\]]+\]:[ \t]*\S")


def strip_ignored_markdown(text: str) -> str:
    """Strip HTML comments (closed or unclosed), link reference defs, fenced/indented code blocks, quotes, and invisible chars.

    Inline backtick spans (e.g. `` `[lookout:relax ...]` ``) are intentionally preserved (M3/S6/SF-2).
    """
    raw = _HTML_COMMENT_RE.sub("", text or "")
    raw = _UNCLOSED_HTML_COMMENT_RE.sub("", raw)
    raw = _RELAX_INVISIBLE_RE.sub("", raw)
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in raw.splitlines():
        if fence_char:
            m_close = re.match(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$", line)
            if m_close and m_close.group(1)[0] == fence_char and len(m_close.group(1)) >= fence_len:
                fence_char = ""
                fence_len = 0
            continue
        m_open = re.match(r"^[ ]{0,3}(`{3,}|~{3,})", line)
        if m_open:
            fence_char = m_open.group(1)[0]
            fence_len = len(m_open.group(1))
            continue
        # 4-space or tab indented code block
        if line.startswith("    ") or line.startswith("\t"):
            continue
        # Any depth of markdown quote (> , >> , > > , etc.)
        if re.match(r"^[ ]{0,3}>", line):
            continue
        # SF-2: CommonMark link reference definitions ([label]: url) are invisible on GitHub
        if _LINK_REF_DEF_RE.match(line):
            continue
        out.append(line)
    return "\n".join(out)


def is_relax_reply_comment(body: str) -> bool:
    """True when a comment is a Lookout relax reply (token or trailing post nonce marker)."""
    text = body or ""
    lines = text.rstrip().splitlines()
    if lines and _RELAX_POST_MARKER_RE.fullmatch(lines[-1].strip()):
        return True
    cleaned = strip_ignored_markdown(text)
    return bool(RELAX_REPLY_TOKEN_RE.search(cleaned))


def is_relax_request_comment(body: str) -> bool:
    """True when a comment contains an active (non-quoted, non-fenced, non-HTML-comment) relax token."""
    cleaned = strip_ignored_markdown(body or "")
    return bool(RELAX_TOKEN_RE.search(cleaned))


def is_relax_comment(body: str) -> bool:
    """True for either a relax request or a relax reply comment (M5 isolation)."""
    return is_relax_reply_comment(body) or is_relax_request_comment(body)


def is_bot_body(body: str) -> bool:
    """True when a comment body carries any Lookout review/reminder marker."""
    text = body or ""
    return FP_MARKER in text or bool(_PRIOR_OPEN_MARKER.search(text))
# PR 본문이 길면(설계 문서째 붙는 PR이 있다) 대화 예산을 혼자 다 먹는다.
PR_BODY_CHARS = 8000
# closure 프롬프트에 실어 보낼 작성자 회신 수 상한(본문은 별도로 항상 포함)
# closure 프롬프트에 실을 작성자 회신 총량. 건수가 아니라 문자로 끊는다 —
# #10066 은 회신이 14건이라 "최신 10건" 이면 가장 오래된 1라운드 회신(보류
# 근거가 거기 있다)이 잘렸다. 예산은 넉넉히 두고, 호출 횟수로 비용을 잡는다.
AUTHOR_REPLY_CHARS = 40000
# 버려도 되는 글 한 덩이의 상한. CI 실패 로그 덤프가 #10066 에서 60,211자로
# 대화의 71%를 먹었는데, 순서대로 버리면 값싼 지적 목록이 먼저 밀려난다.
MAX_DROPPABLE_PART = 6000
# 봇 코멘트 안에서 지적 제목 줄을 고를 때 건너뛸 소제목(commenter._block 의 라벨)
_BLOCK_LABELS = {"문제", "제안", "영향", "결정 필요", "결정", "수정", "근거"}
_HEADING = re.compile(r"^(?:\d+\.\s+)?\*\*(.+?)\*\*\s*$", re.M)
_SUMMARY_HEADING = re.compile(r"^<summary>(.+?)</summary>\s*$", re.M)
_TITLE_PREFIX_RE = re.compile(r"^(?:\d+\.\s*)?(?:[🔴🟡🔵]\s*)?(?:\[[^\]]*\]\s*)*")
_TITLE_SUFFIX_RE = re.compile(r"\s+[—–-]\s*상세 보기\s*$")


class GhError(RuntimeError):
    pass


class DiffTooLarge(GhError):
    """GitHub refuses diffs over 20,000 lines (HTTP 406). Callers fall back to a
    local `git diff` in the cached clone."""


def _run(args, check=True, input_text=None, timeout=None):
    proc = subprocess.run([GH, *args], capture_output=True, text=True, env=config.subprocess_env(),
                          input=input_text, timeout=timeout)
    if check and proc.returncode != 0:
        raise GhError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def pr_view(repo: str, pr: int, *, timeout=None) -> dict:
    """Authoritative fresh head/base/state. Never trust webhook payload head."""
    fields = "number,headRefOid,baseRefName,headRefName,state,isDraft,title,author,assignees,url,mergeable,mergeStateStatus,reviewDecision,reviews,statusCheckRollup,files,createdAt,updatedAt,commits"
    proc = _run(["pr", "view", str(pr), "--repo", repo, "--json", fields],
                **({"timeout": timeout} if timeout is not None else {}))
    return json.loads(proc.stdout)


def pr_brief(repo: str, pr: int) -> dict:
    """0-LLM triage briefing snapshot from GitHub (body, commits, size, files)."""
    fields = "number,title,body,url,headRefOid,baseRefName,headRefName,additions,deletions,changedFiles,commits,files,isDraft,state"
    proc = _run(["pr", "view", str(pr), "--repo", repo, "--json", fields])
    return json.loads(proc.stdout)


def issue_comment_body(repo: str, comment_id: str) -> str:
    """Fetch a single GitHub issue comment body by numeric comment ID (0-LLM)."""
    cid = str(comment_id or "").strip()
    if not cid.isdigit():
        return ""
    proc = _run(["api", f"repos/{repo}/issues/comments/{cid}", "--jq", ".body"])
    return (proc.stdout or "").strip()


def issue_comment(repo: str, comment_id: str, *, timeout=None) -> dict | None:
    """One issue comment in the `issue_comments` shape, or None when GitHub says it no longer exists."""
    cid = str(comment_id or "").strip()
    if not cid.isdigit():
        return None
    try:
        proc = _run([
            "api", f"repos/{repo}/issues/comments/{cid}",
            "-H", "Accept: application/vnd.github+json",
            "-q", "{id, html_url, body, created_at, updated_at, user: .user.login, "
                  "user_id: (.user.id|tostring), user_type: (.user.type // \"\")}",
        ], **({"timeout": timeout} if timeout is not None else {}))
    except GhError as exc:
        if "404" in str(exc) or "Not Found" in str(exc):
            return None
        raise
    return json.loads(proc.stdout)


def compare_commits(repo: str, base_sha: str, head_sha: str) -> dict:
    """0-LLM GitHub compare between a previously reviewed head and the current head."""
    if not base_sha or not head_sha or base_sha == head_sha:
        return {}
    proc = _run(["api", f"repos/{repo}/compare/{base_sha}...{head_sha}"])
    raw = json.loads(proc.stdout or "{}")
    commits = []
    for c in (raw.get("commits") or [])[:20]:
        cm = c.get("commit") or {}
        msg = (cm.get("message") or "").splitlines()
        title = msg[0].strip() if msg else ""
        author = ((c.get("author") or {}).get("login")
                  or (cm.get("author") or {}).get("name") or "")
        commits.append({
            "sha": str(c.get("sha") or "")[:10],
            "title": title[:160],
            "author": author,
        })
    files_raw = raw.get("files") or []
    files = []
    total_add = 0
    total_del = 0
    for f in files_raw:
        add = int(f.get("additions") or 0)
        dlt = int(f.get("deletions") or 0)
        total_add += add
        total_del += dlt
        if len(files) < 20:
            files.append({
                "path": f.get("filename") or "",
                "status": f.get("status") or "",
                "additions": add,
                "deletions": dlt,
            })
    return {
        "ahead_by": int(raw.get("ahead_by") or len(commits)),
        "commits": commits,
        "total_files": len(files_raw),
        "total_additions": total_add,
        "total_deletions": total_del,
        "files": files,
        "html_url": raw.get("html_url") or f"https://github.com/{repo}/compare/{base_sha[:10]}...{head_sha[:10]}",
    }


def compare_changed_paths(repo: str, base_sha: str, head_sha: str) -> dict:
    """Stale-head 판정용 엄격 비교(표시용 compare_commits 와 별개, Astra M6).

    반환: {"status": GitHub compare status ("ahead"/"behind"/"diverged"/"identical"/""),
           "complete": 응답 files 필드가 존재하고 모든 항목에 filename 이 있는가,
           "file_count": files 길이(필드 누락 시 None),
           "paths": 변경 경로 + rename 이전 경로(previous_filename) 집합}
    조회·파싱 실패는 GhError 로 올린다 — 호출자는 이를 '무관 증명 실패'로 다룬다.
    GitHub compare 는 변경 파일을 첫 페이지에만, 최대 300개까지 돌려준다.
    """
    if not base_sha or not head_sha:
        raise GhError("compare_changed_paths: missing sha")
    proc = _run(["api", f"repos/{repo}/compare/{base_sha}...{head_sha}"])
    try:
        raw = json.loads(proc.stdout or "")
    except ValueError as e:
        raise GhError(f"compare_changed_paths: invalid JSON: {e}") from e
    if not isinstance(raw, dict):
        raise GhError("compare_changed_paths: unexpected payload")
    files = raw.get("files")
    if not isinstance(files, list):
        return {"status": str(raw.get("status") or ""), "complete": False,
                "file_count": None, "paths": set()}
    paths: set[str] = set()
    complete = True
    for f in files:
        name = f.get("filename") if isinstance(f, dict) else None
        if not name:
            complete = False
            continue
        paths.add(str(name))
        prev = f.get("previous_filename")
        if prev:
            paths.add(str(prev))
        elif f.get("status") == "renamed":
            # Astra F7: rename 인데 이전 경로가 없으면 옛 이름에 걸린 지적과의 교집합을 증명할 수 없다.
            complete = False
    return {"status": str(raw.get("status") or ""), "complete": complete,
            "file_count": len(files), "paths": paths}


def approval_state_from_pr_view(info: dict | None, *, my_login_fn=None) -> dict:
    """Derive deterministic R5 approval_state from a `pr_view` payload (M4).

    Never invokes network calls when no APPROVED reviews exist.
    """
    if not isinstance(info, dict):
        return {
            "my_approved": False,
            "other_approved": False,
            "revoked": False,
            "approved_head_sha": "",
            "fetch_failed": True,
        }
    reviews = info.get("reviews")
    if not isinstance(reviews, list):
        reviews = []
    decision = str(info.get("reviewDecision") or "").strip().upper()

    # Track latest decisive review state per reviewer login (chronological order from GitHub)
    latest_by_reviewer: dict[str, tuple[str, str]] = {}
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        state = str(rev.get("state") or "").strip().upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        login = str(((rev.get("author") or {}).get("login") if isinstance(rev.get("author"), dict) else "") or "").strip().lower()
        if not login:
            continue
        commit = rev.get("commit")
        oid = str(commit.get("oid") or "") if isinstance(commit, dict) else ""
        latest_by_reviewer[login] = (state, oid)

    active_approvals = [(login, oid) for login, (st, oid) in latest_by_reviewer.items() if st == "APPROVED"]
    has_changes_requested = any(st == "CHANGES_REQUESTED" for st, _ in latest_by_reviewer.values())
    revoked = (
        (decision == "CHANGES_REQUESTED")
        or has_changes_requested
        or (not active_approvals and any(st == "DISMISSED" for st, _ in latest_by_reviewer.values()))
    )

    my_approved = False
    other_approved = False
    approved_head_sha = ""
    if active_approvals:
        me = ""
        try:
            fn = my_login_fn or my_login
            me = (fn() or "").strip().lower()
        except Exception:  # noqa: BLE001
            me = ""
        for login, oid in active_approvals:
            if me and login == me:
                my_approved = True
            else:
                other_approved = True
            if oid:
                approved_head_sha = oid
    elif decision == "APPROVED":
        # reviewDecision says APPROVED even if reviews array wasn't provided (e.g. minimal mock)
        other_approved = True

    return {
        "my_approved": my_approved,
        "other_approved": other_approved,
        "revoked": revoked,
        "approved_head_sha": approved_head_sha,
        "fetch_failed": False,
    }


def normalize_logins(items) -> list[str]:
    """Normalize str/dict/iterable of GitHub logins into deduplicated non-empty logins."""
    raw = [items] if isinstance(items, (str, dict)) else list(items or [])
    seen = set()
    out = []
    for item in raw:
        login = (item.get("login") if isinstance(item, dict) else item) or ""
        login = str(login).strip().lstrip("@")
        key = login.lower()
        if login and key not in seen:
            seen.add(key)
            out.append(login)
    return out


def pr_assignees(info: dict) -> list[str]:
    """Extract deduplicated non-empty assignee logins from a `gh pr view` payload."""
    return normalize_logins((info or {}).get("assignees"))


def pr_list_open(repo: str) -> list:
    fields = "number,headRefOid,author,isDraft,state,title,url"
    proc = _run(["pr", "list", "--repo", repo, "--state", "open", "--limit", "100", "--json", fields])
    return json.loads(proc.stdout)


def pr_states(refs: list[tuple[str, int]], batch_size: int = 75) -> dict:
    """Fetch state/head for tracked PRs with one GraphQL call per bounded batch."""
    unique = list(dict.fromkeys((repo, int(pr)) for repo, pr in refs))
    out, errors = {}, []
    for start in range(0, len(unique), batch_size):
        batch = unique[start:start + batch_size]
        grouped = {}
        for repo, pr in batch:
            if repo.count("/") != 1 or not all(repo.split("/", 1)):
                exc = GhError(f"invalid GitHub repository: {repo!r}")
                errors.append(exc)
                LOG.warning("Skipping malformed PR ref %r#%s: %s", repo, pr, exc)
                continue
            grouped.setdefault(repo, []).append(pr)
        if not grouped:
            continue
        fields, aliases = [], {}
        for repo_idx, (repo, prs) in enumerate(grouped.items()):
            owner, name = repo.split("/", 1)
            pr_fields = []
            for pr_idx, pr in enumerate(prs):
                alias = f"p{pr_idx}"
                aliases[(f"r{repo_idx}", alias)] = (repo, pr)
                pr_fields.append(
                    f"{alias}: pullRequest(number: {pr}) "
                    "{ number state headRefOid isDraft baseRefName mergeable mergeStateStatus reviewDecision "
                    "createdAt updatedAt author { login } changedFiles "
                    "commits(last: 1) { totalCount nodes { commit { committedDate authoredDate statusCheckRollup { state } } } } "
                    "comments(last: 1) { totalCount nodes { databaseId updatedAt } } reviews(first: 1) { totalCount } }"
                )
            fields.append(
                f"r{repo_idx}: repository(owner: {json.dumps(owner)}, "
                f"name: {json.dumps(name)}) {{ {' '.join(pr_fields)} }}"
            )
        query = "query { " + " ".join(fields) + " }"
        try:
            proc = _run(["api", "graphql", "-f", f"query={query}"], check=False)
            payload = json.loads(proc.stdout)
            if not payload.get("data"):
                detail = proc.stderr.strip() or repr(payload.get("errors") or payload)
                raise GhError(f"GitHub GraphQL failed: {detail}")
            if proc.returncode != 0 or payload.get("errors"):
                LOG.warning(
                    "GitHub GraphQL batch returned partial data: returncode=%s errors=%r stderr=%s",
                    proc.returncode, payload.get("errors"), proc.stderr.strip(),
                )
        except (GhError, json.JSONDecodeError) as exc:
            errors.append(exc)
            LOG.warning("GitHub GraphQL batch failed: %s", exc)
            continue
        data = payload.get("data") or {}
        for (repo_alias, pr_alias), ref in aliases.items():
            info = (data.get(repo_alias) or {}).get(pr_alias)
            if info and info.get("state") and info.get("headRefOid"):
                out[ref] = info
    if errors and not out:
        raise errors[0]
    return out


def merge_status_from_pr_info(info: dict | None) -> dict | None:
    """Normalize merge readiness fields from either GraphQL `pr_states` or `gh pr view`.

    Returns None when the payload lacks merge/check fields (e.g. minimal test stubs).
    """
    if not isinstance(info, dict):
        return None
    has_any = any(
        k in info for k in ("mergeable", "mergeStateStatus", "reviewDecision", "statusCheckRollup", "commits")
    )
    if not has_any:
        return None

    mergeable = str(info.get("mergeable") or "").strip().upper()
    merge_state = str(info.get("mergeStateStatus") or "").strip().upper()
    review_decision = str(info.get("reviewDecision") or "").strip().upper()
    is_draft = bool(info.get("isDraft"))
    base_ref = str(info.get("baseRefName") or "").strip()

    checks_state = "NONE"
    # 1. GraphQL pr_states shape: commits.nodes[0].commit.statusCheckRollup.state
    commits = info.get("commits")
    if isinstance(commits, dict):
        nodes = commits.get("nodes") or []
        if nodes and isinstance(nodes[0], dict):
            rollup = ((nodes[0].get("commit") or {}).get("statusCheckRollup") or {})
            st = str(rollup.get("state") or "").strip().upper()
            if st == "SUCCESS":
                checks_state = "SUCCESS"
            elif st in ("FAILURE", "ERROR"):
                checks_state = "FAILURE"
            elif st in ("PENDING", "EXPECTED"):
                checks_state = "PENDING"
            else:
                checks_state = "NONE"
    # 2. gh pr view shape: statusCheckRollup = [...]
    elif isinstance(info.get("statusCheckRollup"), list):
        rollup = info.get("statusCheckRollup") or []
        if rollup:
            fail_set = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
            ok_set = {"SUCCESS", "SKIPPED", "NEUTRAL"}
            has_fail = False
            has_pending = False
            for ch in rollup:
                if not isinstance(ch, dict):
                    continue
                status = str(ch.get("status") or "").strip().upper()
                conclusion = str(ch.get("conclusion") or "").strip().upper()
                state = str(ch.get("state") or "").strip().upper()
                if conclusion in fail_set or state in fail_set:
                    has_fail = True
                elif (status and status != "COMPLETED") or state in ("PENDING", "EXPECTED") or (
                    conclusion and conclusion not in ok_set
                ):
                    has_pending = True
            if has_fail:
                checks_state = "FAILURE"
            elif has_pending:
                checks_state = "PENDING"
            else:
                checks_state = "SUCCESS"

    reasons: list[str] = []
    if is_draft or merge_state == "DRAFT":
        reasons.append("draft")
    if mergeable == "CONFLICTING" or merge_state == "DIRTY":
        reasons.append("conflict")
    if review_decision == "CHANGES_REQUESTED":
        reasons.append("changes_requested")
    if checks_state == "FAILURE":
        reasons.append("ci_failed")
    elif checks_state == "PENDING":
        reasons.append("ci_pending")
    if review_decision == "REVIEW_REQUIRED":
        reasons.append("review_required")
    if merge_state == "BEHIND":
        reasons.append("behind")
    if merge_state == "BLOCKED" and not reasons:
        reasons.append("blocked")

    if reasons:
        readiness = reasons[0]
    elif mergeable == "MERGEABLE" and checks_state in ("SUCCESS", "NONE"):
        readiness = "ready"
    elif mergeable == "UNKNOWN" or not mergeable:
        readiness = "unknown"
    else:
        readiness = "ready"

    return {
        "readiness": readiness,
        "reasons": reasons,
        "mergeable": mergeable,
        "merge_state": merge_state,
        "review_decision": review_decision,
        "checks_state": checks_state,
        "is_draft": is_draft,
        "base_ref": base_ref,
        "synced_at": int(time.time()),
    }


def pr_activity_from_pr_info(info: dict | None) -> dict | None:
    """Normalize PR creation/activity/last-commit timestamps from GraphQL `pr_states` or `gh pr view`.

    Returns None when the payload lacks timestamp fields (e.g. minimal test stubs -> fail-open).
    """
    if not isinstance(info, dict):
        return None
    pr_created_at = str(info.get("createdAt") or "").strip()
    pr_updated_at = str(info.get("updatedAt") or "").strip()
    last_commit_at = ""
    commits = info.get("commits")
    if isinstance(commits, dict):
        nodes = commits.get("nodes") or []
        if nodes and isinstance(nodes[-1], dict):
            cm = nodes[-1].get("commit") or {}
            if isinstance(cm, dict):
                last_commit_at = str(cm.get("committedDate") or cm.get("authoredDate") or "").strip()
    elif isinstance(commits, list) and commits:
        last_cm = commits[-1]
        if isinstance(last_cm, dict):
            last_commit_at = str(last_cm.get("committedDate") or last_cm.get("authoredDate") or "").strip()
    if not (pr_created_at or pr_updated_at or last_commit_at):
        return None
    return {
        "pr_created_at": pr_created_at,
        "pr_updated_at": pr_updated_at,
        "last_commit_at": last_commit_at,
        "synced_at": int(time.time()),
    }


def issue_list(repo: str, assignee: str = None, title_prefixes=None,
               limit: int = 100) -> list:
    """Open issues for the issue view (에픽별).

    `gh issue list`는 PR을 섞어 주지 않으므로 여기서 얻는 번호는 이슈 번호다.
    title_prefixes는 서버가 못 걸러주는 조건([FE] 같은 제목 태그)이라 클라이언트에서 건다."""
    # issueType/parent/subIssuesSummary 는 GitHub 네이티브 sub-issue 관계다. 목록
    # 한 번에 딸려 오므로 에픽 소속을 알아내는 데 추가 호출이 들지 않는다.
    fields = ("number,title,url,labels,assignees,updatedAt,author,"
              "issueType,parent,subIssuesSummary,projectItems")
    args = ["issue", "list", "--repo", repo, "--state", "open",
            "--limit", str(limit), "--json", fields]
    if assignee:
        args += ["--assignee", assignee]
    rows = json.loads(_run(args).stdout)
    if title_prefixes:
        rows = [r for r in rows
                if any((r.get("title") or "").startswith(p) for p in title_prefixes)]
    return rows


def issue_dates(repo: str, numbers) -> dict:
    """{번호: {"target": "YYYY-MM-DD"|"", "start": ...}} — 기한별 뷰용.

    Target/Start date 는 Project 커스텀 필드가 아니라 org 단위 issue field 라
    `gh issue list --json` 으로는 안 나온다(projectItems 에는 status 만 실린다).
    GraphQL 별칭으로 한 번에 묻는다 — 부모 에픽 번호도 같이 넘겨 상속에 쓴다."""
    numbers = sorted({int(n) for n in numbers})
    if not numbers:
        return {}
    owner, name = repo.split("/", 1)
    out = {}
    for i in range(0, len(numbers), 50):   # 쿼리 복잡도 한도를 넘지 않게 잘라 묻는다
        chunk = numbers[i:i + 50]
        parts = "".join(
            f"i{n}:issue(number:{n}){{number issueFieldValues(first:30){{nodes{{"
            "... on IssueFieldDateValue{value field{... on IssueFieldDate{name}}}}}}"
            for n in chunk)
        query = f'query{{repository(owner:"{owner}",name:"{name}"){{{parts}}}}}'
        # 없는 번호 하나가 NOT_FOUND 를 내도 gh 는 비정상 종료한다 — 부분 응답을 살린다
        proc = _run(["api", "graphql", "-f", f"query={query}"], check=False)
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            data = {}
        if not data.get("data"):
            raise GhError(f"gh api graphql (issue dates) failed: {proc.stderr.strip()}")
        repo_node = (data.get("data") or {}).get("repository") or {}
        for node in repo_node.values():
            if not node:
                continue   # 지워졌거나 권한 밖인 번호
            dates = {"target": "", "start": ""}
            for v in (node.get("issueFieldValues") or {}).get("nodes") or []:
                fname = ((v or {}).get("field") or {}).get("name")
                if fname == "Target date":
                    dates["target"] = v.get("value") or ""
                elif fname == "Start date":
                    dates["start"] = v.get("value") or ""
            out[node["number"]] = dates
    return out


def pr_diff(repo: str, pr: int) -> str:
    """Unified diff via the API. Raises DiffTooLarge when the PR exceeds GitHub's
    20k-line diff cap — worktree.local_diff() computes it from the clone instead."""
    args = ["pr", "diff", str(pr), "--repo", repo]
    proc = _run(args, check=False)
    if proc.returncode != 0 and "escape sequences" in proc.stderr:
        # gh 2.100+ 는 diff 에 ESC 바이트가 있으면 파이프 출력을 거부한다(#10255 는
        # 번들 JS 를 품은 patches/*.patch 를 지웠다). 받는 쪽은 터미널이 아니라
        # 프롬프트라 원문 그대로가 맞다 — 플래그를 모르는 구버전 gh 를 위해 거부됐을 때만 붙인다.
        proc = _run(args + ["--allow-escape-sequences"], check=False)
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if "too_large" in err or "exceeded the maximum number of lines" in err:
            raise DiffTooLarge(err)
        raise GhError(f"gh pr diff {pr} --repo {repo} failed: {err}")
    return proc.stdout


def pr_changed_files(repo: str, pr: int) -> list[str]:
    proc = _run(["pr", "diff", str(pr), "--repo", repo, "--name-only"])
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def pr_comment(repo: str, pr: int, body: str, *, timeout=60) -> str:
    proc = _run(["pr", "comment", str(pr), "--repo", repo, "--body", body],
                **({"timeout": timeout} if timeout is not None else {}))
    return proc.stdout.strip()


_MY_LOGIN = None


def my_login(*, timeout=None) -> str:
    global _MY_LOGIN
    if _MY_LOGIN is None or timeout is not None:
        proc = _run(["api", "user", "-q", ".login"], check=False,
                    **({"timeout": timeout} if timeout is not None else {}))
        login = proc.stdout.strip() if proc.returncode == 0 else ""
        if login:
            _MY_LOGIN = login
            return login
        return ""
    return _MY_LOGIN


def my_approved(repo: str, pr: int, head_sha: str = None) -> bool:
    """True only if *I* approved the requested head.

    GitHub keeps old review records after pushes. A previous APPROVED review by
    me must not suppress a new explicit approval for the current head.
    """
    me = my_login()
    if not me:
        return False
    proc = _run([
        "api", f"repos/{repo}/pulls/{pr}/reviews",
        "--paginate", "-q", ".[] | @json",
    ], check=False)
    if proc.returncode != 0:
        return False
    reviews = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            reviews.append(json.loads(line))
        except json.JSONDecodeError:
            return False
    mine = [r for r in reviews if ((r.get("user") or {}).get("login") == me)]
    # A later COMMENT does not revoke an earlier approval.
    mine = [r for r in mine if r.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}]
    if not mine:
        return False
    latest = mine[-1]
    if latest.get("state") != "APPROVED":
        return False
    return not head_sha or latest.get("commit_id") == head_sha


def pr_review_comment(repo: str, pr: int, body: str, commit_id: str) -> dict:
    """Submit only a COMMENT review, pinned to the head reviewed by the operator."""
    if not commit_id or not body.strip():
        raise ValueError("missing review target or body")
    payload = json.dumps({"event": "COMMENT", "commit_id": commit_id, "body": body}, ensure_ascii=False)
    proc = _run(["api", "--method", "POST", f"repos/{repo}/pulls/{int(pr)}/reviews", "--input", "-"],
                input_text=payload, timeout=30)
    return json.loads(proc.stdout)


def find_review_comment(repo: str, pr: int, head: str, marker: str) -> dict | None:
    """Strict recovery read. Never infer success from a different user or review event."""
    me = my_login()
    if not me:
        raise GhError("missing review author")
    proc = _run(["api", f"repos/{repo}/pulls/{int(pr)}/reviews", "--paginate", "-q", ".[] | @json"],
                timeout=30)
    for line in proc.stdout.splitlines():
        review = json.loads(line)
        if (review.get("state") == "COMMENTED" and review.get("commit_id") == head
                and (review.get("user") or {}).get("login") == me
                and marker in (review.get("body") or "")):
            return review
    return None


def pr_approve(repo: str, pr: int, body: str, commit_id: str | None = None) -> str:
    """PR 승인. commit_id 가 있으면 REST reviews API 로 그 커밋에 서버 측 바인딩한다(Astra r2 M2).

    `gh pr review --approve` 는 대상 커밋을 지정할 수 없어 전송 시점의 최신 커밋에 승인이 붙는다.
    commit_id 가 없으면 기존 동작(하위 호환). 반환: CLI/API 표준 출력(REST 는 review JSON).
    """
    if commit_id:
        payload = json.dumps({"event": "APPROVE", "commit_id": commit_id, "body": body}, ensure_ascii=False)
        proc = _run(["api", "--method", "POST", f"repos/{repo}/pulls/{int(pr)}/reviews", "--input", "-"],
                    input_text=payload)
        return proc.stdout.strip()
    proc = _run(["pr", "review", str(pr), "--repo", repo, "--approve", "--body", body])
    return proc.stdout.strip()


def _finding_title(segment: str, fallback: str) -> str:
    for pattern in (_HEADING, _SUMMARY_HEADING):
        for candidate in pattern.findall(segment):
            title = _TITLE_PREFIX_RE.sub("", candidate.strip())
            title = _TITLE_SUFFIX_RE.sub("", title).strip()
            if title and title not in _BLOCK_LABELS:
                return title
    return fallback


def parse_findings(body: str):
    """봇 리뷰 코멘트에서 (fp, 제목, 위치) 를 뽑는다 — 우리가 쓴 마커가 근거다."""
    out, rest = [], body
    for fp in re.findall(r"<!-- hermes:fp=(.+?) -->", body):
        segment, _, rest = rest.partition(f"<!-- hermes:fp={fp} -->")
        _, _, tail = fp.partition("#")
        _, _, loc = tail.partition(":")
        where, _, rule = loc.rpartition(":")
        out.append((fp, _finding_title(segment, rule), where, rule))
    return out


def compact_findings(login: str, body: str) -> str:
    """봇 리뷰 코멘트를 지적 한 줄씩으로 줄인다 — doc 프로필의 대화 전사용."""
    lines = [f"- [{login}] {title} — {where} (rule: {rule})"
             for _fp, title, where, rule in parse_findings(body)]
    return "이미 올라간 지적:\n" + "\n".join(lines) if lines else ""


def other_bot_findings(repo: str, pr: int, my: str):
    """다른 인스턴스가 올린 지적 — 제목·위치만. 상태는 우리 DB 에 없어서 모른다.

    #10066 은 인스턴스 4대가 붙어 55행 중 41행이 남의 것이었다. 이걸 빼면
    리뷰어가 남이 이미 지적한 것을 다시 만든다.
    """
    seen, out = set(), []
    for args, login_key in (
        ([f"repos/{repo}/issues/{pr}/comments"], "user"),
        ([f"repos/{repo}/pulls/{pr}/comments"], "user"),
        ([f"repos/{repo}/pulls/{pr}/reviews"], "user"),
    ):
        proc = _run(["api", *args, "--paginate",
                     "-q", f".[] | {{login: .{login_key}.login, body}}"], check=False)
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            login = d.get("login", "?")
            if login == my:
                continue
            for fp, title, where, rule in parse_findings(d.get("body") or ""):
                if rule in seen:
                    continue
                seen.add(rule)
                out.append({"login": login, "fp": fp, "title": title,
                            "where": where, "rule": rule})
    return out


def _clip_body(body: str, limit: int = PR_BODY_CHARS) -> str:
    """머리와 꼬리를 남기고 가운데를 줄인다 — '보류' 표는 보통 본문 끝에 붙는다."""
    if len(body) <= limit:
        return body
    half = limit // 2
    return f"{body[:half]}\n…(본문 중략)…\n{body[-half:]}"


def _droppable(login: str, author: str, body: str) -> bool:
    """예산이 모자랄 때 먼저 버려도 되는 글 — 작성자가 손으로 쓴 글만 지킨다."""
    return not (login and login == author and not is_bot_body(body))


def _fit_conversation(parts: list, limit_chars: int) -> str:
    """작성자 글은 지키고, 잡음 → 오래된 봇 글 순으로 뺀다.

    뒤에서 N자만 남기던 방식은 봇 인스턴스가 여럿이면 창을 봇 코멘트로만 채워서,
    정작 근거가 되는 작성자 해명이 먼저 잘려 나갔다(#10066: 대화 127k자 중 남은
    16k자가 전부 봇 코멘트였다).
    """
    # 1단계: 덩치 큰 잡음(로그 덤프)부터 통째로 — 자리 순서보다 이게 먼저다
    kept = [p for p in parts if not (p[0] and len(p[1]) > MAX_DROPPABLE_PART)]
    dropped = len(kept) != len(parts)
    # 2단계: 그래도 넘치면 오래된 것부터
    i = 0
    while i < len(kept) and len("\n\n".join(t for _, t in kept)) > limit_chars:
        if kept[i][0]:
            kept.pop(i)
            dropped = True
        else:
            i += 1
    text = "\n\n".join(t for _, t in kept)
    if not text:
        return "(이전 대화 없음)"
    if dropped:
        text = "…(오래된 봇 댓글 생략)\n\n" + text
    if len(text) > limit_chars:  # 작성자 글만으로도 넘치면 최신 쪽을 남긴다
        text = "…(이전 대화 생략)\n\n" + text[-limit_chars:]
    return text


def pr_conversation(repo: str, pr: int, limit_chars: int = 24000) -> str:
    """Compact transcript of the PR discussion: PR body + general comments +
    inline review comments (includes the bot's own past findings and the author's
    replies).

    본문을 함께 넣는다 — 작성자는 '이 지적은 보류' 를 댓글이 아니라 PR 본문 표에
    적어 두는 경우가 많은데, 지금까지 본문은 리뷰어에게 전달되지 않았다(#10066).

    봇 코멘트는 compact_findings 로 지적 한 줄씩 줄여 싣는다 — 목록으로만 쓰이는
    글이라 원문을 다 넣으면 예산을 혼자 먹고, 밀려서 잘리면 같은 문제를 새 지문으로
    다시 찾는다. 예산은 작성자 글(본문·회신) 먼저, 남는 만큼 최신 지적 순으로.
    """
    parts = []  # (버려도 되나, 본문)
    author = ""
    pv = _run(["pr", "view", str(pr), "--repo", repo,
               "--json", "author,body,comments"], check=False)
    if pv.returncode == 0:
        try:
            data = json.loads(pv.stdout)
            author = (data.get("author") or {}).get("login", "")
            body = (data.get("body") or "").strip()
            if body:
                parts.append((False, f"[PR 본문 · {author or '?'}] {_clip_body(body)}"))
            for cm in (data.get("comments") or []):
                a = (cm.get("author") or {}).get("login", "?")
                text = (cm.get("body") or "").strip()
                if not text or is_diagnostic_comment(text, a, _MY_LOGIN or "") or is_relax_comment(text):
                    continue
                if FP_MARKER in text:
                    text = compact_findings(a, text)
                    if text:
                        parts.append((True, text))
                    continue
                if _PRIOR_OPEN_MARKER.search(text):
                    continue
                parts.append((_droppable(a, author, text), f"[{a}] {text}"))
        except json.JSONDecodeError:
            pass
    rc = _run(["api", f"repos/{repo}/pulls/{pr}/comments", "--paginate",
               "-q", ".[] | {login: .user.login, path, line, body}"], check=False)
    if rc.returncode == 0:
        for line in rc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            body = (d.get("body") or "").strip()
            if not body:
                continue
            login = d.get("login", "?")
            if is_diagnostic_comment(body, login, _MY_LOGIN or "") or is_relax_comment(body):
                continue
            if FP_MARKER in body:  # 인라인도 봇 지적이면 같은 규칙으로 줄인다
                compact = compact_findings(login, body)
                if compact:
                    parts.append((True, compact))
                continue
            if _PRIOR_OPEN_MARKER.search(body):
                continue
            parts.append((
                _droppable(login, author, body),
                f"[{login} on {d.get('path', '')}:{d.get('line', '')}] {body}",
            ))
    return _fit_conversation(parts, limit_chars)


def list_review_comments(repo: str, pr: int) -> list:
    """Existing bot comments — used for idempotency marker checks."""
    proc = _run([
        "api", f"repos/{repo}/issues/{pr}/comments",
        "--paginate", "-q", ".[] | {id, body, login: .user.login, html_url}",
    ], check=False)
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def list_review_comments_strict(repo: str, pr: int, *, timeout=None) -> list:
    """list_review_comments 와 같지만 조회 실패를 GhError 로 올린다(빈 목록과 구분 — 재게시 판단용)."""
    proc = _run([
        "api", f"repos/{repo}/issues/{pr}/comments",
        "--paginate", "-q", ".[] | {id, body, login: .user.login, html_url}",
    ], **({"timeout": timeout} if timeout is not None else {}))
    out = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError("expected a comment object")
                out.append(item)
            except ValueError as e:
                raise GhError(f"list_review_comments_strict: invalid JSON: {e}") from e
    return out


def issue_comments(repo: str, pr: int) -> list:
    """Issue comments for feedback snapshots and relax protocol sync."""
    proc = _run([
        "api", f"repos/{repo}/issues/{pr}/comments",
        "--paginate",
        "-H", "Accept: application/vnd.github+json",
        "-q", ".[] | {id, html_url, body, created_at, updated_at, user: .user.login, "
              "user_id: (.user.id|tostring), user_type: (.user.type // \"\")}",
    ])
    out = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def pr_author_identity(repo: str, pr: int) -> dict:
    """작성자·담당자(assignee) 신원 + PR 본문. 본문과 담당자 회신도 '보류' 근거가 된다."""
    proc = _run([
        "api", f"repos/{repo}/pulls/{pr}",
        "-q", '{login: .user.login, id: (.user.id|tostring), '
              'assignees: [(.assignees // [])[] | {login: .login, id: (.id|tostring)}], '
              'body: (.body // ""), created_at}',
    ])
    return json.loads(proc.stdout)


def _author_record(source: str, ident, login: str, created_at: str, url: str,
                   body: str) -> dict:
    """출처가 다르면 id 공간도 다르다 — (출처, id) 를 합쳐 한 값으로 쓴다.

    이슈 코멘트·리뷰·리뷰 코멘트는 서로 다른 번호 체계라, 그냥 id 만 저장하면
    나중에 어느 글이었는지 되짚을 수 없다.
    """
    return {"id": f"{source}:{ident}", "source": source, "author": login,
            "created_at": created_at or "", "url": url or "", "body": body}


def collect_author_replies(repo: str, pr: int, author: dict) -> list[dict]:
    """작성자·담당자(assignee)가 직접 쓴 글을 네 출처에서 모은다 — 오래된 순.

    closure 가 /issues/comments 하나만 읽고 있었다. #10066 실측으로 작성자 회신
    10라운드 중 9라운드가 PR '리뷰 본문'(/pulls/reviews)에 있었고, 판정기에 닿은
    건 작성자 글 32,469자 중 2,529자(7.8%)뿐이었다.

    이관된 PR에서는 assignee가 실제 수정·답글을 맡으므로 assignee의 immutable user id도
    함께 인정한다. 봇이 쓴 글(FP_MARKER 포함)은 제외한다 — 작성자/담당자도 자기 인스턴스를
    돌리면 그 리뷰 코멘트가 같은 author_id 로 올라와 회신으로 섞이기 때문이다.
    """
    author_id = str(author.get("id") or "")
    login = author.get("login", "")
    allowed: dict[str, str] = {}
    if author_id:
        allowed[author_id] = login
    for item in author.get("assignees") or []:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "")
        if aid:
            allowed.setdefault(aid, item.get("login") or "")
    out = []

    body = (author.get("body") or "").strip()
    if body:
        out.append(_author_record(
            "body", "pr", login, author.get("created_at", ""),
            f"https://github.com/{repo}/pull/{pr}", _clip_body(body)))

    def take(source, args, url_key="html_url"):
        proc = _run(args, check=False)
        if proc.returncode != 0:
            return
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = (d.get("body") or "").strip()
            cid = str(d.get("author_id") or "")
            if not text or is_bot_body(text) or not cid or cid not in allowed:
                continue
            if source == "issue" and (
                is_diagnostic_comment(text, d.get("login") or allowed[cid], _MY_LOGIN or "")
                or is_relax_comment(text)
            ):
                continue
            out.append(_author_record(source, d.get("id"), allowed[cid],
                                      d.get("created_at", ""), d.get(url_key, ""), text))

    q = "{id, author_id: (.user.id|tostring), login: .user.login, created_at, body, html_url}"
    take("issue", ["api", f"repos/{repo}/issues/{pr}/comments", "--paginate", "-q", f".[] | {q}"])
    take("review", ["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate",
                    "-q", ".[] | {id, author_id: (.user.id|tostring), "
                          "created_at: .submitted_at, body, html_url}"])
    take("review_comment", ["api", f"repos/{repo}/pulls/{pr}/comments", "--paginate",
                            "-q", f".[] | {q}"])
    return sorted(out, key=lambda r: (r["created_at"], r["id"]))


def replies_digest(replies: list[dict]) -> str:
    """작성자 글 전체의 지문. 생성 시각만 보면 '수정' 을 놓친다.

    #10066 의 작성자는 보류 표를 PR 본문에 나중에 추가했다. 본문·댓글을 고치면
    created_at 은 그대로이므로, 시각만 기준으로 삼으면 정작 우리가 기다리던 답변이
    왔는데도 closure 를 건너뛴다(셀프 리뷰 지적).
    """
    h = hashlib.sha1()
    for r in sorted(replies, key=lambda x: str(x.get("id"))):
        h.update(str(r.get("id")).encode())
        h.update(b"\x00")
        h.update((r.get("body") or "").encode())
        h.update(b"\x00")
    return h.hexdigest()


def trim_author_replies(replies: list[dict], pinned: str = "",
                        budget: int = AUTHOR_REPLY_CHARS) -> list[dict]:
    """예산을 넘으면 오래된 것부터 뺀다. 단 pinned(이미 결정 근거로 인용된 글)와
    PR 본문은 남긴다 — 보류 근거는 대개 가장 오래된 회신에 있어서, 최신부터
    담다가 끊으면 정작 필요한 글이 먼저 사라진다."""
    keep = [r for r in replies if r["source"] == "body" or r["id"] == pinned]
    rest = [r for r in replies if r not in keep]
    used = sum(len(r["body"]) for r in keep)
    chosen = list(keep)
    for r in reversed(rest):  # 최신부터 채운다
        if used + len(r["body"]) > budget:
            continue
        chosen.append(r)
        used += len(r["body"])
    return sorted(chosen, key=lambda r: (r["created_at"], r["id"]))


def comment_reactions(repo: str, comment_id: str) -> dict:
    """Count reactions on one issue comment."""
    proc = _run([
        "api", f"repos/{repo}/issues/comments/{comment_id}/reactions",
        "--paginate",
        "-H", "Accept: application/vnd.github+json",
        "-q", ".[].content",
    ])
    counts = {"+1": 0, "-1": 0, "confused": 0, "total_count": 0}
    for line in proc.stdout.splitlines():
        content = line.strip()
        if content in counts:
            counts[content] += 1
        counts["total_count"] += 1
    return counts
