"""prreviewer: review the PR head in a detached worktree, emit findings.

Read-only on the target repo. Stale heads are skipped (router/monitor create a
fresh review card for the new head).
"""
import concurrent.futures
import hashlib
import json as _json
import os
import re
import threading
import time

from . import (db, doc_planner, engines, feedback, ghclient, guidelines, handler, keys, ledger,
               pathway_auditor, pr_classifier, prdiff, profiles, progress, prompt_tpl, review_store, worktree)
from .config import CFG

ACTIONABLE_SEVERITY_DOC = {"blocking", "should-fix"}
# 작성자 답변이 한 번 붙은 finding — 근거 없이 되돌리지 않는다
DECIDED = {"dismissed", "deferred", "dismiss_pending", "defer_pending"}
# 그 중 보류는 코드 근거로 재개하지 않는다 — 아래 _run_closure 참고
DEFERRED = {"deferred", "defer_pending"}

# closure 는 지적 하나만 판단한다. 그 지적의 파일은 prefer 로 반드시 싣고, 나머지
# 파일은 이 예산만큼만 곁들인다 — 예전엔 PR 전체 diff 를 40,000자씩 지적마다
# 다시 보냈고 그게 #10066 프롬프트 비용의 46%였다.
CLOSURE_DIFF_CHARS = 4000


def _stale_check(card) -> tuple[bool, dict | None]:
    info = ghclient.pr_view(card["repo"], card["pr_number"])
    if info.get("state") != "OPEN":
        return True, info
    return info["headRefOid"] != card["head_sha"], info


def _is_stale(card) -> bool:
    stale, _ = _stale_check(card)
    return stale


def _check_findings(result: dict, where: str) -> dict:
    """지적마다 severity · confidence 가 있어야 한다 — 없으면 아래 필터가 조용히 버려 실제 지적이 있는
    리뷰가 LGTM 이 된다(실측: agy 가 형식을 바꿔 답해 high 13건이 전부 사라짐). 형식 위반은 실패로 올려
    다시 돌게 한다."""
    findings = result.get("findings", [])
    if not isinstance(findings, list):
        raise ValueError(f"{where}: findings must be a list")
    for f in findings:
        if not (isinstance(f, dict) and all(isinstance(f.get(k), str) and f[k].strip()
                                            for k in ("severity", "confidence"))):
            keys = sorted(f) if isinstance(f, dict) else type(f).__name__
            raise ValueError(f"{where}: finding without severity/confidence (keys={keys})")
    return result


def _actionable_conf(policy: dict) -> set[str]:
    return {"high"} if policy.get("min_confidence") == "high" else {"high", "medium"}


def _payload(card) -> dict:
    try:
        return _json.loads(card["payload"]) if card["payload"] else {}
    except _json.JSONDecodeError:
        return {}


def _save_payload(c, card_id: int, meta: dict):
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card_id,)).fetchone()
    cur = _payload(row) if row else {}
    if isinstance(cur, dict):
        # Diff acquisition and progress updates can happen after meta was read.
        for key in ("progress", "merge_base_sha", "merge_base_head", "merge_base_base_ref"):
            if key in cur and (key != "progress" or key not in meta):
                meta = {**meta, key: cur[key]}
    c.execute("UPDATE cards SET payload=? WHERE id=?",
              (_json.dumps(meta, ensure_ascii=False), card_id))


def _stable_rule(f: dict) -> str:
    rule = (f.get("rule") or "").strip()
    if rule:
        return rule
    # line 을 넣으면 줄이 밀릴 때마다 rule 이 새로 생겨 지문에서 line 을 뺀 효과가
    # 사라진다 — 모델이 rule 을 안 줄 때의 폴백도 위치에 흔들리지 않아야 한다
    raw = "|".join(str(f.get(k, "")) for k in ("category", "title", "file"))
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:48] or "doc-finding"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def _verified_reply(verdict: dict, replies: list[dict]):
    comment_id = str(verdict.get("reply_comment_id") or "")
    evidence = (verdict.get("reply_evidence") or "").strip()
    if not comment_id or not evidence:
        return None
    return next((reply for reply in replies
                 if str(reply.get("id")) == comment_id
                 and evidence in (reply.get("body") or "")), None)


def _is_withdrawal(pf, reply: dict, verdict: dict, c=None) -> bool:
    """이 회신이 '기존 결정의 철회' 인가.

    두 방향으로 한 번씩 틀렸다. 처음엔 철회 경로가 아예 없어 봇도 사람도 못 여는
    일방통행이었고(셀프 1회차), 열어 주자 판정기가 **원래 보류 문구를 그대로
    인용해** 스스로 해제했다(셀프 2회차). 그래서 id 가 다를 것을 요구했는데,
    이번엔 같은 댓글을 고쳐 철회하는 경로가 막혔다(셀프 3회차).

    그래서 id 가 아니라 근거 문장으로 가른다 — 결정 당시 저장해 둔 인용과 겹치지
    않는 문장을 들고 와야 철회다. 같은 글을 고쳐 새 문장을 적었으면 그것도 철회다.

    같은 문장의 일부나 확장을 인용하는 것도 막는다(`A in B` 양방향) — 문장이
    '다르다' 만 보면 판정기가 같은 보류 문구의 앞뒤를 조금 늘려 통과시킬 수 있다.
    완전한 판별은 결정 당시 회신 본문의 지문을 저장해야 가능하고, 이건 그 전의
    휴리스틱이다.
    """
    # 설계 v2 M6: 추정 완화 수락은 "<kind>:<id>@r<revision>" 로 저장한다 — 같은 답글이면 revision 꼬리를
    # 떼고 비교해, 이미 결정 근거로 쓴 답글을 새 철회 근거로 보지 않는다.
    stored_id, _sep, rev = str(pf["decision_comment_id"] or "").partition("@r")
    if str(reply["id"]) != stored_id:
        return True
    fresh = (verdict.get("reply_evidence") or "").strip()
    if rev and c is not None:
        # F11: 추정 완화 수락의 근거는 원문 revision·본문 해시·인용으로 보존된다(finding 에는 URL 라벨만 있다).
        # 같은 본문이거나 수락한 인용이 그대로 남아 있으면 철회가 아니다.
        from . import relax_infer  # lazy: relax_infer → relax → commenter/approver
        kind, _c, cid = stored_id.partition(":")
        acc = c.execute(
            """SELECT body_sha256, quote FROM pr_relax_requests WHERE finding_id=? AND origin='inferred'
                 AND origin_kind=? AND origin_comment_id=? AND status='accepted' ORDER BY id DESC LIMIT 1""",
            (int(pf["id"]), kind, cid),
        ).fetchone()
        if acc is not None:
            body = str(reply.get("body") or "")
            if hashlib.sha256(body.encode("utf-8")).hexdigest() == (acc["body_sha256"] or ""):
                return False
            quote = relax_infer._norm_quote(acc["quote"] or "")
            if quote and quote in relax_infer._norm_quote(body):
                return False
            fresh_n = relax_infer._norm_quote(fresh)
            if not fresh_n or (quote and (fresh_n in quote or quote in fresh_n)):
                return False
            return True
    stored = (pf["decision_evidence"] or "").strip()
    if not fresh or not stored:
        return False  # 비교할 근거가 없으면 열지 않는다
    return fresh not in stored and stored not in fresh


def _verified_follow_up(verdict: dict, reply: dict | None) -> str:
    """Keep only a follow-up reference copied verbatim from the verified reply."""
    follow_up = (verdict.get("follow_up") or "").strip()
    token = r"(?:https?://\S+|[A-Z][A-Z0-9_]*-\d+|#\d+)"
    return (follow_up if reply and re.fullmatch(token, follow_up)
            and follow_up in (reply.get("body") or "") else "")


def _nothing_changed(card, pf, head, newest_reply, cache) -> bool:
    """마지막 판정 이후 이 지적에 관해 달라진 게 없으면 다시 묻지 않는다.

    #10066 에서 closure 35회 중 26회가 "아무것도 안 바뀜" 결론이었다.

    건너뛰면 status 가 그대로 남는다. 그래서 posted 인 지적은 다시 올라가지 않는다
    — 코드도 안 바뀌고 작성자 말도 없는데 매 라운드 같은 말을 반복하던 것을 여기서
    끊는다. 이미 unresolved 로 내려간 지적은 종전대로 리마인드 대상이다.

    같은 head 에서의 재확인(commenter 가 게시 직전에 부르는 것)은 건너뛰지 않는다.
    그게 리뷰 패스의 오판을 되돌린 적이 실제로 있어서, 마지막 방어선으로 남긴다.
    """
    since = pf["last_judged_head"]
    if not since or since == head:
        return False
    if (pf["last_seen_reply"] or "") != newest_reply:
        return False  # 새 회신이 왔거나 기존 글이 고쳐졌다
    if since not in cache:
        cache[since] = worktree.changed_files_between(card["repo"], since, head)
    changed = cache[since]
    if changed is None:
        return False  # 뭐가 바뀌었는지 모르면 판정한다
    # commenter also calls reviewer for the pre-post closure pass.
    from . import commenter

    paths = commenter._blocking_target_paths(pf)
    return bool(paths) and not any(commenter._path_hits(path, changed) for path in paths)


def _is_hybrid_card(card, repo_policy: dict) -> bool:
    if profiles.pipeline_of(card, repo_policy) != "hybrid":
        return False
    gpolicy = guidelines.load_policy()
    return guidelines.supports_hybrid(gpolicy, repo_policy)


def _doc_blocking_level(severity: str | None) -> str:
    return "blocking" if str(severity or "").strip().lower() == "blocking" else "non_blocking"


def _validate_doc_related(finding: dict, plan: dict | None, wt: str | None) -> list[dict]:
    """M9-5 + F7: Validate doc `related` paths while `wt` still exists (before remove_worktree).

    A related path is accepted only if it is in `plan['changed_files']` OR exists in `wt`
    AND (when `plan['epic_roots']` is non-empty) resides under one of this PR's `epic_roots`.
    """
    raw = finding.get("related")
    if not isinstance(raw, list):
        return []
    from . import commenter as _commenter
    allowed_rel = {_commenter.normalize_doc_path(p) for p in ((plan or {}).get("changed_files") or []) if p}
    epic_roots = [
        _commenter.normalize_doc_path(r).rstrip("/")
        for r in ((plan or {}).get("epic_roots") or []) if r
    ]
    primary_file = _commenter.normalize_doc_path(finding.get("file") or "")
    rel_out: list[dict] = []
    seen_rel: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        rf = _commenter.normalize_doc_path(item.get("file") or "")
        if (not rf or rf == primary_file or rf.startswith("<") or rf.startswith("http")
                or ".." in rf.split("/") or rf in seen_rel):
            continue
        if rf in allowed_rel:
            in_scope = True
        elif bool(wt) and epic_roots and os.path.isfile(os.path.join(wt, rf)):
            in_scope = any(rf == er or rf.startswith(er + "/") for er in epic_roots)
        else:
            in_scope = False
        if not in_scope:
            continue
        seen_rel.add(rf)
        rel_out.append({"file": rf, "line": str(item.get("line") or "").strip()})
        if len(rel_out) >= 2:
            break
    return rel_out


def _doc_finding_touches_changed(finding: dict, changed_files: set[str] | None) -> bool:
    """M9-3 + F7: True when a doc finding touches `prev_head..head` via file, related, or evidence paths.

    Uses the exact same path normalization/extraction helpers as closure `_nothing_changed`.
    """
    if changed_files is None:
        return True  # fail-safe fallback when prev_head diff is unavailable (force-push/gc)
    if not changed_files:
        return False
    from . import commenter as _commenter
    norm_changed = {_commenter.normalize_doc_path(p) for p in changed_files if p}

    candidates: set[str] = set()
    primary = _commenter.normalize_doc_path(finding.get("file") or "")
    if primary and not primary.startswith("<"):
        candidates.add(primary)

    rel_list = finding.get("_validated_related")
    if rel_list is None:
        rel_list = finding.get("related") if isinstance(finding.get("related"), list) else []
    for item in rel_list or []:
        if not isinstance(item, dict):
            continue
        rf = _commenter.normalize_doc_path(item.get("file") or "")
        if rf and not rf.startswith("<"):
            candidates.add(rf)

    candidates |= _commenter.extract_doc_paths_from_text(str(finding.get("evidence") or ""))
    return any(_commenter._path_hits(cand, norm_changed) for cand in candidates)


def _select_doc_findings(
    raw_findings: list[dict],
    *,
    repo: str,
    pr: int,
    open_my_fps: set[str],
    remaining: int,
    should_fix_budget: int,
    extra_blocking_slots: int,
    changed_since_pub: set[str] | None,
) -> list[dict]:
    """M5 + M9 + F5 + S1: Filter already-open fps, dedupe keeping higher severity,
    prioritize blocking, optimize non-touch/touch placement across remaining + exception slots.
    """
    def _fp_of(f: dict) -> str:
        if f.get("_fp"):
            return str(f["_fp"])
        return keys.finding_fp(repo, pr, f.get("file", "?"), f.get("line", "?"), _stable_rule(f))

    def _is_blk(f: dict) -> bool:
        return str(f.get("severity") or "").strip().lower() == "blocking"

    # Dedupe by fp while keeping blocking if the same fp appears with both severities.
    eligible_by_fp: dict[str, dict] = {}
    order: list[str] = []
    for f in raw_findings:
        fp = _fp_of(f)
        if fp in open_my_fps:
            continue
        prev = eligible_by_fp.get(fp)
        if prev is None:
            eligible_by_fp[fp] = f
            order.append(fp)
        elif _is_blk(f) and not _is_blk(prev):
            eligible_by_fp[fp] = f

    eligible = [eligible_by_fp[fp] for fp in order]
    blockings = [f for f in eligible if _is_blk(f)]
    non_blockings = [f for f in eligible if not _is_blk(f)]

    # When extra_blocking_slots > 0, place non-touch blocking items into general `remaining` slots
    # first so touch blocking items can still use `extra_blocking_slots` (maximal coverage).
    if extra_blocking_slots > 0 and remaining > 0:
        non_touch_blk = [f for f in blockings if not _doc_finding_touches_changed(f, changed_since_pub)]
        touch_blk = [f for f in blockings if _doc_finding_touches_changed(f, changed_since_pub)]
        ordered_blk = non_touch_blk + touch_blk
    else:
        ordered_blk = blockings

    selected: list[dict] = []
    used_fps: set[str] = set()
    should_fix_used = 0

    # Pass 1: fill pure residual slots (blocking first, then should-fix <= should_fix_budget)
    for f in ordered_blk:
        if len(selected) >= remaining:
            break
        selected.append(f)
        used_fps.add(_fp_of(f))
    for f in non_blockings:
        if len(selected) >= remaining or should_fix_used >= should_fix_budget:
            break
        selected.append(f)
        used_fps.add(_fp_of(f))
        should_fix_used += 1

    # Pass 2: new-commit exception slots (touching changed_since_pub blocking findings only)
    if extra_blocking_slots > 0:
        added_extra = 0
        for f in blockings:
            if added_extra >= extra_blocking_slots:
                break
            fp = _fp_of(f)
            if fp in used_fps:
                continue
            if not _doc_finding_touches_changed(f, changed_since_pub):
                continue
            selected.append(f)
            used_fps.add(fp)
            added_extra += 1

    return selected


def _finding_blocking_level(row) -> str:
    try:
        val = row["blocking_level"]
    except (KeyError, IndexError, TypeError):
        val = None
    return val or "blocking"


VALID_DECISION_KINDS = (
    "disputed_guard", "proof_requested", "pending_observation",
    "deferred", "accepted_exception",
)


_CLOSURE_TOOL_LINE_KO = (
    "현재 동작과 수정 여부는 워크트리의 파일·호출자·가드를 `Read`/`Grep`/`Glob`으로 직접 확인한다. "
    "이전 동작 비교가 필요하고 Merge base에 SHA가 있으면 `git show <merge-base>:<path>`로 원문을 연다."
)
_CLOSURE_INPUT_ONLY_LINE_KO = (
    "이 실행은 읽기 전용 도구(`Read`/`Grep`/`Glob`/`Bash`/`git`)가 비활성화된 입력 전용(input-only) 판정이다. "
    "도구를 호출하거나 `<invoke>`·`<parameter>` XML을 출력하지 말고, 아래 제공된 Diff와 백엔드 검증 회신만으로 "
    'JSON 객체 하나만 반환한다. Diff 밖 파일 확인이 필수라 단정할 수 없으면 `"status": "unresolved"`로 보수 판정한다.'
)
_CLOSURE_TOOL_LINE_EN_RE = re.compile(
    r"Use\s+Read/Grep/Glob\s+to\s+check\s+the\s+actual\s+current\s+code,\s+and\s+read\s+the\s+PR\s+conversation\."
)
_CLOSURE_INPUT_ONLY_LINE_EN = (
    "This call runs in input-only mode with all tools disabled. "
    "Do NOT invoke tools or emit <invoke>/<parameter> XML. Judge solely from the provided diff and replies "
    'and output a single JSON object (return "status": "unresolved" if unprovided files are required).'
)
_PSEUDO_TOOL_XML_RE = re.compile(r"<\s*(?:invoke|parameter|function_calls|tool_call)\b", re.I)
_AGY_COMMAND_PERM_RE = re.compile(
    r'required the ["\']?command["\']? permission|tool permission auto-denied',
    re.I,
)
_CLOSURE_AGY_TOOL_LINE_KO = (
    "현재 동작과 수정 여부는 워크트리의 파일을 `read_file` 도구와 아래 현재 Diff로 직접 확인한다. "
    "쉘 명령(`git show`, `git diff`, 파이프·리다이렉션 등)은 헤드리스 환경에서 권한 중단될 수 있으므로 실행하지 않는다."
)


def _adapt_closure_prompt_for_input_only(prompt: str) -> str:
    """Replace tool-usage directives when running closure with `input_only=True` (`--tools ""`)."""
    out = str(prompt or "")
    replaced = False
    if _CLOSURE_TOOL_LINE_KO in out:
        out = out.replace(_CLOSURE_TOOL_LINE_KO, _CLOSURE_INPUT_ONLY_LINE_KO)
        replaced = True
    out2, n_en = _CLOSURE_TOOL_LINE_EN_RE.subn(_CLOSURE_INPUT_ONLY_LINE_EN, out)
    if n_en:
        out = out2
        replaced = True
    if not replaced:
        out = f"[실행 제약 — 입력 전용(input-only)] {_CLOSURE_INPUT_ONLY_LINE_KO}\n\n{out}"
    return out


def _adapt_closure_prompt_for_agy(prompt: str) -> str:
    """Steer headless `agy` closure away from shell commands (`git show`, etc.) that trigger ask-aborts."""
    out = str(prompt or "")
    if _CLOSURE_TOOL_LINE_KO in out:
        return out.replace(_CLOSURE_TOOL_LINE_KO, _CLOSURE_AGY_TOOL_LINE_KO)
    return out


def _is_pseudo_tool_call_error(exc: BaseException) -> bool:
    """Detect non-JSON output where an input-only model emitted raw tool-call XML (e.g. `<invoke>`)."""
    msg = str(exc or "")
    return bool(_PSEUDO_TOOL_XML_RE.search(msg))


def _is_agy_command_permission_error(exc: BaseException) -> bool:
    """Detect headless `agy` turn abort caused by an unlisted shell command hitting `ask`."""
    msg = str(exc or "")
    return bool(_AGY_COMMAND_PERM_RE.search(msg))


def _run_closure(c, card, priors, diff, engine, wt, policy,
                 author: dict, all_replies: list[dict], plan=None, opts=None,
                 *, hybrid: bool = False, file_hashes: dict[str, str] | None = None,
                 gpolicy: dict | None = None):
    """Re-judge previous findings using backend-verified PR-author replies.

    회신은 카드당 한 번만 모은다. 예전엔 지적마다 '그 지적의 봇 댓글 뒤 창' 을
    다시 훑었는데, 그 창 규칙이 #10066 에서 회신을 통째로 놓친 원인이었다.
    지금은 작성자가 쓴 글 전부를 후보로 넘기고, 어느 지적에 대한 답인지는
    판정기가 고른다 — 인용 검증과 운영자 게이트가 뒤를 받는다.
    """
    prompt_file = profiles.prompt_name(policy, "closure")
    opts = opts or engines.run_opts(c, card)
    # Use the raw diff so the manifest and target lookup cover the entire PR.
    sources = {}
    for r in all_replies:
        sources[r["source"]] = sources.get(r["source"], 0) + 1
    db.log_event(c, "closure_replies_collected", card["key"],
                 {"count": len(all_replies), "sources": sources,
                  "chars": sum(len(r["body"]) for r in all_replies)})
    # 시각이 아니라 내용 지문 — 본문·댓글 '수정' 도 새 답변으로 잡아야 한다
    newest_reply = ghclient.replies_digest(all_replies)
    head = card["head_sha"]
    if hybrid:
        shared_manifest = prdiff.file_manifest(diff)
        renamed = prdiff.rename_sources(diff)
        current = db.get_card(c, card["key"]) or card
        merge_base = prdiff.merge_base_for_head(_payload(current), head, current["base_sha"] or "HEAD")
        gp = gpolicy or guidelines.load_policy()
    changed_cache = {}
    judged = set()
    is_doc = (policy or {}).get("profile_type") == "doc"
    author_login = (author.get("login") or "").strip()
    extra_assignees = [
        a for a in ghclient.normalize_logins(author.get("assignees"))
        if a.lower() != author_login.lower()
    ]
    author_label = (
        f"{author_login} (assignees: {', '.join(extra_assignees)})"
        if extra_assignees else author_login
    )

    closure_jobs: list[tuple[dict, list[dict], str, dict, str]] = []
    closure_snap: dict[int, object] = {}
    from . import relax_infer  # lazy: relax_infer → relax → commenter/approver
    for pf in priors:
        if is_doc and not (db.is_my_post(pf["comment_id"]) or pf["comment_id"] == "exists"):
            # M12: unpublished DRYRUN/SILENT rows are never closure targets in doc profile.
            continue
        is_non_blocking = _finding_blocking_level(pf) != "blocking"
        if (hybrid or is_doc) and is_non_blocking:
            # F2② + S7 + doc F2 parity (M4-3): 비차단·nit는 새 작성자 회신이 도착했을 때만 closure 실행.
            if not all_replies or (pf["last_seen_reply"] or "") == newest_reply:
                continue
            # 이미 같은 head에서 최종 종료(resolved/dismissed/deferred)된 비차단 지적은 회신 해시 변동만으로 재판정하지 않음
            if pf["status"] in ("resolved", "dismissed", "deferred") and (pf["last_judged_head"] or "") == head:
                continue
        decision_head = pf["decision_head"]
        if pf["status"] in DECIDED and decision_head == head:
            continue
        if is_doc and (pf["last_judged_head"] or "") == head and (pf["last_seen_reply"] or "") == newest_reply:
            # M4-2: 같은 head + 같은 회신 지문이면 doc closure를 생략한다(reviewer·commenter 양쪽 공통).
            db.log_event(c, "finding_closure_skipped", card["key"],
                         {"fp": pf["fp"], "status": pf["status"],
                          "since": pf["last_judged_head"], "reason": "doc_same_head"})
            continue
        if _nothing_changed(card, pf, head, newest_reply, changed_cache):
            db.log_event(c, "finding_closure_skipped", card["key"],
                         {"fp": pf["fp"], "status": pf["status"],
                          "since": pf["last_judged_head"]})
            continue

        # 이미 근거로 쓴 회신은 예산과 무관하게 남긴다
        replies = ghclient.trim_author_replies(
            all_replies, pinned=str(pf["decision_comment_id"] or "").split("@r", 1)[0])
        detail = _json.loads(pf["body"]) if pf["body"] else {}
        if hybrid:
            target_file = pf["file"] or ""
            old_path = renamed.get(target_file, "")
            local_target = (worktree.local_file_diff(card["repo"], merge_base, head, target_file,
                                                    context_lines=8, old_path=old_path)
                            if merge_base and target_file and old_path is not None else None)
            cdiff, cdiff_meta = prdiff.pack_target_file(
                diff, target_file, budget=CLOSURE_DIFF_CHARS, local_target_diff=local_target)
            target_diff_ok = bool(cdiff and (not isinstance(cdiff_meta, dict) or (cdiff_meta.get("found") and not cdiff_meta.get("truncated"))))
            cprompt = guidelines.assemble_closure_prompt(
                gp,
                tokens={
                    "REPO": card["repo"], "PR": card["pr_number"], "HEAD": head,
                    "MERGE_BASE": merge_base or "(미확인)",
                    "FILE": pf["file"] or "", "LINE": pf["line"] or "",
                    "TITLE": pf["title"] or "", "PROBLEM": detail.get("problem", ""),
                    "EXIT_CRITERIA": handler.format_exit_criteria(detail, include_refuted_callers=True) or "(미기재)",
                    "DIFF": cdiff, "FILES": shared_manifest,
                    "STATUS": pf["status"], "AUTHOR": author_label,
                    "REPLIES_JSON": _json.dumps(replies, ensure_ascii=False),
                },
            )["prompt"]
        else:
            cdiff, cfiles, _ = prdiff.pack(diff, CLOSURE_DIFF_CHARS, prefer=[pf["file"]])
            target_diff_ok = bool(cdiff and (not pf["file"] or pf["file"] in cdiff))
            cprompt = prompt_tpl.render(
                prompt_file, FILE=pf["file"], LINE=pf["line"], TITLE=pf["title"],
                PROBLEM=detail.get("problem", ""), DIFF=cdiff, FILES=cfiles,
                STATUS=pf["status"],
                AUTHOR=author_label,
                REPLIES_JSON=_json.dumps(replies, ensure_ascii=False),
                PLAN_JSON=doc_planner.dumps(plan or {}),
            )
        call_opts = dict(opts)
        full_prompt = cprompt
        # 비차단 closure는 대상 파일 diff가 온전히 포함된 경우에만 worktree 툴 탐색 없이 input_only=True로 빠르게 판정.
        # --tools "" 상태에서 Read/Grep/Glob 지시가 남으면 Claude가 생 `<invoke>` XML을 텍스트로 출력하므로 프롬프트도 맞춘다.
        if (hybrid or is_doc) and is_non_blocking and target_diff_ok:
            call_opts["input_only"] = True
            cprompt = _adapt_closure_prompt_for_input_only(cprompt)
        elif hybrid and engine == "agy":
            cprompt = _adapt_closure_prompt_for_agy(cprompt)
        closure_jobs.append((pf, replies, cprompt, call_opts, full_prompt))
        # 설계 v2 M6: LLM 호출 직전의 행 버전 — 호출 중 운영자 결정이 먼저 오면 결과를 폐기한다.
        snap_row = c.execute("SELECT updated_at FROM findings WHERE id=?", (pf["id"],)).fetchone()
        closure_snap[int(pf["id"])] = snap_row["updated_at"] if snap_row else None

    abort_ev = threading.Event()

    def _exec_closure_call(cprompt: str, full_prompt: str, call_opts: dict):
        if hybrid and abort_ev.is_set():
            return None, RuntimeError("closure aborted after prior error"), ""
        retried_with_tools = ""
        try:
            with engines.llm_call_slot():
                if hybrid and abort_ev.is_set():
                    return None, RuntimeError("closure aborted after prior error"), ""
                try:
                    return engines.run_json(cprompt, engine=engine, cwd=wt, add_dir=wt, **call_opts), None, ""
                except Exception as first_exc:  # noqa: BLE001
                    if call_opts.get("input_only") and wt and _is_pseudo_tool_call_error(first_exc):
                        if hybrid and abort_ev.is_set():
                            return None, RuntimeError("closure aborted after prior error"), ""
                        retried_with_tools = "input_only_to_tools"
                        fb_opts = dict(call_opts)
                        fb_opts["input_only"] = False
                        return (
                            engines.run_json(full_prompt, engine=engine, cwd=wt, add_dir=wt, **fb_opts),
                            None,
                            retried_with_tools,
                        )
                    if engine == "agy" and not call_opts.get("input_only") and _is_agy_command_permission_error(first_exc):
                        if hybrid and abort_ev.is_set():
                            return None, RuntimeError("closure aborted after prior error"), ""
                        retried_with_tools = "agy_command_to_input_only"
                        fb_opts = dict(call_opts)
                        fb_opts["input_only"] = True
                        return (
                            engines.run_json(
                                _adapt_closure_prompt_for_input_only(full_prompt),
                                engine=engine, cwd=wt, add_dir=wt, **fb_opts,
                            ),
                            None,
                            retried_with_tools,
                        )
                    raise
        except Exception as exc:  # noqa: BLE001
            if hybrid:
                abort_ev.set()
            return None, exc, retried_with_tools

    max_workers = min(len(closure_jobs), max(1, engines._LLM_LIMITER._limit())) if closure_jobs else 1
    if len(closure_jobs) <= 1 or max_workers <= 1:
        job_results = [_exec_closure_call(cp, fp_txt, co) for _, _, cp, co, fp_txt in closure_jobs]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_exec_closure_call, cp, fp_txt, co) for _, _, cp, co, fp_txt in closure_jobs]
            job_results = []
            for f in futs:
                res = f.result()
                job_results.append(res)
                if hybrid and res[1] is not None:
                    abort_ev.set()
                    for rem in futs:
                        rem.cancel()

    closure_superseded: list[int] = []
    pending_raise: BaseException | None = None
    try:
        for job, result in zip(closure_jobs, job_results):
            with db.immediate_tx(c):
                # F10: 판정 결과의 성공·오류 쓰기를 해석 당시 finding 버전·대상 head 조건으로 한 트랜잭션에 묶는다.
                pending_raise = _apply_closure_verdict(
                    c, card, job, result, closure_snap=closure_snap, head=head, hybrid=hybrid, is_doc=is_doc,
                    engine=engine, file_hashes=file_hashes, newest_reply=newest_reply, judged=judged,
                    superseded=closure_superseded,
                )
            if pending_raise is not None:
                break
    finally:
        relax_infer.settle_sources_for_requests(c, closure_superseded)
    if pending_raise is not None:
        raise pending_raise
    return judged


def _apply_closure_verdict(c, card, job, result, *, closure_snap, head, hybrid, is_doc, engine, file_hashes,
                           newest_reply, judged, superseded) -> BaseException | None:
    """One finding's closure result, inside the caller's `immediate_tx`. Returns an exception to raise after commit."""
    from . import relax_infer  # lazy: relax_infer → relax → commenter/approver
    pf, replies = job[0], job[1]
    verdict, err = result[0], result[1]
    fallback_mode = str(result[2]) if len(result) > 2 and result[2] else ""
    if fallback_mode:
        ev_type = (
            "finding_closure_agy_command_fallback"
            if fallback_mode == "agy_command_to_input_only"
            else "finding_closure_input_only_fallback"
        )
        db.log_event(c, ev_type, card["key"], {
            "fp": pf["fp"], "engine": engine, "mode": fallback_mode, "recovered": err is None,
        })
    cur_row = c.execute("SELECT updated_at FROM findings WHERE id=?", (pf["id"],)).fetchone()
    card_row = c.execute("SELECT head_sha FROM cards WHERE id=?", (card["id"],)).fetchone()
    if (cur_row is None or cur_row["updated_at"] != closure_snap.get(int(pf["id"]))
            or card_row is None or (card_row["head_sha"] or "") != (card["head_sha"] or "")):
        # 운영자(또는 추정 완화 수락)가 먼저 결정했거나 대상 head 가 바뀌었다 — 성공·실패 결과 모두 폐기(M6 CAS).
        db.log_event(c, "finding_closure_discarded_stale", card["key"], {"fp": pf["fp"]})
        return None
    if err is not None:
        e = err
        if hybrid:
            # Should-fix #4 + S6: hybrid에서는 closure 예외 시 기존 결정 필드를 지우지 않고
            # 실제 closure 엔진 정보를 실어 전파한다.
            db.log_event(c, "finding_closure_error", card["key"],
                         {"fp": pf["fp"], "error": str(e), "preserved_status": pf["status"],
                          "engine": engine})
            if isinstance(e, engines.StageEngineError):
                return e
            wrapped = engines.StageEngineError(
                f"closure ({engine}) failed: {e}", engine=engine, stage="closure", cause=e
            )
            wrapped.__cause__ = e
            return wrapped
        db.clear_finding_decision(c, pf["id"], "unresolved")
        # 판정한 것으로 친다 — 실패를 '조용히 넘어간 지적' 으로 두면 LGTM 을
        # 막으려던 의도가 쿨다운에 먹힌다
        judged.add(pf["fp"])
        db.log_event(c, "finding_closure_error", card["key"],
                     {"fp": pf["fp"], "error": str(e)})
        return None
    status = verdict.get("status")
    if status not in {"resolved", "dismissed", "deferred", "unresolved"}:
        status = "resolved" if verdict.get("resolved") else "unresolved"
    evidence = (verdict.get("evidence") or "").strip()
    verified_reply = _verified_reply(verdict, replies)
    follow_up = _verified_follow_up(verdict, verified_reply) if status == "deferred" else ""
    raw_dk = str(verdict.get("decision_kind") or "").strip().lower()
    decision_kind = raw_dk if raw_dk in VALID_DECISION_KINDS else None
    dec_hash = (file_hashes or {}).get(pf["file"])
    if (status in {"dismissed", "deferred"} and verified_reply and pf["status"] in {"dismissed", "deferred"}
            and "@r" in str(pf["decision_comment_id"] or "")
            and not _is_withdrawal(pf, verified_reply, verdict, c)):
        # M10: 운영자가 수락한 추정 완화 결정(`@r`)의 출처를 다시 근거로 든 판정은 blocking/non-blocking 과
        # 무관하게 독립 근거가 아니다 — 처분명이 달라도 기존 이관·기한·출처를 그대로 둔다.
        db.set_finding_status(c, pf["id"], pf["status"])
        db.mark_finding_judged(c, pf["id"], head, newest_reply)
        judged.add(pf["fp"])
        db.log_event(c, "finding_closure_kept_accepted_relax", card["key"],
                     {"fp": pf["fp"], "status": pf["status"], "verdict_status": status,
                      "reply_comment_id": verified_reply.get("id")})
        return None
    # 설계 v2 M6 단일 처리 주체: 같은 답글에서 추정 완화 요청이 대기·거절 중이면 closure 는 그 답글로
    # 철회·이관을 결정하지 않는다(코드 수정 resolved 만 허용, 그때 대기 요청은 superseded).
    if status == "resolved":
        if not evidence and relax_infer.has_pending_inferred(c, int(pf["id"])):
            # F10: 코드 수정 근거가 없는 resolved 는 진행 중인 운영자 결정을 덮지 않는다.
            db.log_event(c, "finding_closure_resolved_without_evidence", card["key"],
                         {"fp": pf["fp"], "status": pf["status"]})
            db.mark_finding_judged(c, pf["id"], head, newest_reply)
            judged.add(pf["fp"])
            return None
        superseded += relax_infer.supersede_pending_for_finding(c, int(pf["id"]), "closure_resolved")
    elif verified_reply and status in {"dismissed", "deferred"} and relax_infer.closure_blocked_by_inferred(
            c, int(pf["id"]), str(verified_reply.get("id") or "")):
        db.log_event(c, "finding_closure_deferred_to_inferred", card["key"],
                     {"fp": pf["fp"], "status": status, "reply_comment_id": verified_reply.get("id")})
        db.mark_finding_judged(c, pf["id"], head, newest_reply)
        judged.add(pf["fp"])
        return None
    elif verified_reply and status in {"dismissed", "deferred"}:
        superseded += relax_infer.supersede_pending_for_finding(c, int(pf["id"]), "closure_decided")
    if (hybrid or is_doc) and _finding_blocking_level(pf) != "blocking":
        # F2 + F8: hybrid·doc 비차단·권장 보완은 검증된 작성자 회신 시 운영자 대기 없이 즉시 dismissed/deferred.
        if status in {"dismissed", "deferred"} and pf["status"] == status \
                and "@r" in str(pf["decision_comment_id"] or ""):
            # F11: 추정 완화 수락으로 이미 같은 상태면 결정 출처·후속 참조를 다시 쓰지 않는다.
            db.set_finding_status(c, pf["id"], status)
        elif status in {"dismissed", "deferred"} and verified_reply:
            db.set_finding_decision(
                c, pf["id"], status, card["head_sha"], verified_reply["id"],
                (verdict.get("reply_evidence") or "").strip(), follow_up,
                decision_file_hash=dec_hash, decision_kind=decision_kind,
            )
        elif status == "resolved":
            db.set_finding_status(c, pf["id"], "resolved")
        db.mark_finding_judged(c, pf["id"], head, newest_reply)
        judged.add(pf["fp"])
        return None
    if pf["status"] in {"dismissed", "deferred"} and status == pf["status"]:
        # A new head rechecks the decision, but keeps the accepted author's
        # original evidence/reference unless current code refutes it.
        db.set_finding_status(c, pf["id"], status)
    elif status in {"dismissed", "deferred"} and verified_reply:
        status = "dismiss_pending" if status == "dismissed" else "defer_pending"
        db.set_finding_decision(
            c, pf["id"], status, card["head_sha"], verified_reply["id"],
            (verdict.get("reply_evidence") or "").strip(),
            follow_up,
            decision_file_hash=dec_hash, decision_kind=decision_kind,
        )
    elif (pf["status"] in DECIDED and status == "unresolved" and verified_reply
          and _is_withdrawal(pf, verified_reply, verdict, c)):
        # 작성자가 답을 뒤집었다 — 검증된 인용이 근거다. 보류 유지 분기보다
        # 먼저 와야 한다. 안 그러면 철회 경로가 아예 막혀, 봇도 사람도 못 여는
        # 일방통행이 된다.
        #
        # 단 '결정 근거로 이미 쓴 그 글' 은 철회 근거가 될 수 없다 — 판정기가
        # 원래 보류 문구를 그대로 인용해 스스로 열어버린다(셀프 리뷰 2회차).
        db.clear_finding_decision(c, pf["id"], status)
    elif pf["status"] in DEFERRED and status != "resolved":
        # 보류는 "고장 난 걸 아는데 지금 안 고친다" 는 뜻이라, "아직 고장 나
        # 있다" 는 코드 근거로는 재개될 수 없다 — 동어반복이기 때문이다.
        # #10066 재현에서 판정기가 작성자가 보류한 내용을 그대로 인용해
        # (심지어 "PO 결정 대기" 라고 적힌 코드 주석까지) 재개를 시도했고,
        # 게시 직전 재확인이 아니었으면 리마인드가 다시 나갔다. 철회는
        # 작성자의 새 회신이나 운영자만 할 수 있다.
        status = pf["status"]
        db.set_finding_status(c, pf["id"], status)
    elif pf["status"] in DECIDED and status != "resolved" and not evidence:
        # 새 head 재확인에서 반박 근거가 없으면 이전 결정을 그대로 둔다.
        # 예전엔 dismissed/deferred 만 지켜서, 운영자 수용을 기다리던 *_pending
        # 이 다음 커밋에 조용히 unresolved 로 떨어져 리마인드가 다시 나갔다.
        status = pf["status"]
        db.set_finding_status(c, pf["id"], status)
    elif status in {"dismissed", "deferred"}:
        status = "unresolved"
        db.clear_finding_decision(c, pf["id"], status)
    else:
        db.clear_finding_decision(c, pf["id"], status)
    db.mark_finding_judged(c, pf["id"], head, newest_reply)
    judged.add(pf["fp"])
    db.log_event(c, "finding_closure", card["key"],
                 {"fp": pf["fp"], "status": status,
                  "replies_seen": len(replies),
                  "evidence": evidence,
                  "reply_comment_id": verified_reply["id"] if verified_reply else "",
                  "reply_evidence": (verdict.get("reply_evidence") or "").strip()})
    return None


def refresh_author_decisions(c, card):
    """Last responsible moment for replies posted while review/verify ran."""
    priors = db.posted_findings_for_closure(c, card["repo"], card["pr_number"])
    if not priors:
        return
    try:
        author = ghclient.pr_author_identity(card["repo"], card["pr_number"])
        replies = ghclient.collect_author_replies(card["repo"], card["pr_number"], author)
        # pr_diff는 대형 PR에서 DiffTooLarge(=GhError)를 던져 아래 except가 삼킨다.
        # 그러면 작성자 회신 재확인이 조용히 건너뛰어지므로 로컬 폴백을 쓴다.
        diff = prdiff.fetch(c, card)
    except ghclient.GhError as e:
        db.log_event(c, "closure_context_error", card["key"], {"error": str(e)})
        return
    repo_policy = profiles.policy_from_card(card)
    hybrid = _is_hybrid_card(card, repo_policy)
    engine = card["engine"] or "claude"
    opts = None
    file_hashes = None
    if hybrid:
        gpolicy = review_store.attempt_guidelines(c, card) or guidelines.load_policy()
        single_eng, single_opts = engines.single_engine_spec(c, card)
        if single_eng:
            # 단일 엔진 고정: 사용자가 고른 모델 1개(기본 또는 고급)로 closure 도 수행
            stage_cfg = {
                "slot": "closure",
                "engine": single_eng,
                "model": (single_opts or {}).get("model") or "",
                "effort": (single_opts or {}).get("effort") or "",
                "require_verified_model": bool((single_opts or {}).get("require_verified_model")),
            }
            res_cl = guidelines.resolve_slot_model(
                stage_cfg, explicit_engine=single_eng, repo_policy=repo_policy,
            )
        elif engines.is_auto_pool_configured(c) or (card["engine"] or "") == engines.AUTO_ENGINE:
            try:
                card_meta = _json.loads(card["payload"] or "{}") if card["payload"] else {}
            except ValueError:
                card_meta = {}
            card_tier = str(card_meta.get("hybrid_tier") or "") if isinstance(card_meta, dict) else ""
            auto_cl = engines.auto_stage_slot(
                c, "closure", commit_state=True, repo_policy=repo_policy,
                model_axis=("base" if card_tier == "light" else ""), policy=gpolicy,
            )
            if not auto_cl:
                raise guidelines.ModelUnavailableError(
                    "no registered and ready engine available for closure stage",
                    engine="auto", model="", effort="", reason="no_registered_ready_engine",
                )
            res_cl = guidelines.resolve_slot_model(
                auto_cl, explicit_engine=auto_cl["engine"], repo_policy=repo_policy,
            )
        else:
            res_cl = guidelines.resolve_slot_model(gpolicy["stages"]["closure"], repo_policy=repo_policy)
        engine = res_cl["resolved"]["engine"]
        opts = engines.runner_opts(engine, res_cl["resolved"]["model"], res_cl["resolved"]["effort"])
        file_hashes = prdiff.file_diff_hashes(diff)
    elif engine == engines.AUTO_ENGINE:
        # M5: legacy/doc card with engine='auto' must resolve to a concrete registered+ready engine
        # (보조 단계라 단계 SWRR 을 쓴다 — 1차 리뷰 카운터를 소비하지 않는다)
        real_eng = engines.pick_auto_engine(
            c, commit_state=True, repo_policy=repo_policy, state_key=db.AUTO_STAGE_RR_STATE,
        )
        if not real_eng:
            raise guidelines.ModelUnavailableError(
                "no registered and ready engine available for legacy closure",
                engine="auto", model="", effort="", reason="no_registered_ready_engine",
            )
        engine = real_eng
        opts = engines.resolve(engines.review_defaults(c), engine)
    wt = None
    try:
        if hybrid:
            wt = worktree.make_worktree(
                card["repo"], card["pr_number"], card["head_sha"], engine,
                attempt_id=card["key"], slot="commenter-recheck",
            )
        else:
            wt = worktree.make_worktree(card["repo"], card["pr_number"], card["head_sha"], engine)
        _run_closure(
            c, card, priors, diff, engine, wt, repo_policy, author, replies,
            opts=opts, hybrid=hybrid, file_hashes=file_hashes, gpolicy=gpolicy if hybrid else None,
        )
    finally:
        if wt:
            worktree.remove_worktree(card["repo"], wt)


def _process_hybrid(c, card, repo_policy: dict):
    """v2.1 hybrid review pipeline (code profile only; deterministic planning + isolated slots)."""
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    gpolicy = review_store.attempt_guidelines(c, card) or guidelines.load_policy()
    ghash = guidelines.guidelines_hash(gpolicy)
    meta = _payload(card)

    raw_diff = prdiff.fetch(c, card)
    current_hashes = prdiff.file_diff_hashes(raw_diff)
    legacy_hash_aliases = prdiff.legacy_file_hash_aliases(raw_diff)
    db.normalize_review_file_hashes(c, repo, pr, current_hashes, legacy_hash_aliases)
    prev_state = db.get_pr_review_state(c, repo, pr)
    prev_hashes = prev_state["last_file_diff_hashes"] if prev_state else None
    reviewed_hashes = prev_state["reviewed_file_hashes"] if prev_state else {}
    waived_hashes = prev_state["waived_file_hashes"] if prev_state else {}

    review_store.write_guidelines_snapshot(repo, pr, gpolicy)
    att = db.reserve_attempt(
        c, card["key"], card["id"], repo, pr, head,
        policy_version=gpolicy["version"], guidelines_hash=ghash,
    )
    if att["guidelines_hash"] != ghash:
        # Another worker may have reserved this attempt after the first lookup.
        saved_policy = review_store.load_guidelines_snapshot(repo, pr, att["guidelines_hash"])
        if saved_policy is not None:
            gpolicy, ghash = saved_policy, att["guidelines_hash"]
    seq = att["seq"]
    roundtrip_count = db.record_roundtrip_if_due(
        c, repo, pr, card["key"], current_hashes, legacy_hash_aliases=legacy_hash_aliases)

    priors = db.prior_open_findings(c, repo, pr, card["id"])
    open_blocking_rows = [
        pf for pf in priors
        if pf["status"] in ("posted", "confirmed", "unresolved")
        and _finding_blocking_level(pf) == "blocking"
    ]
    open_blocking_files = [pf["file"] for pf in open_blocking_rows if pf["file"]]

    # M4: Ensure head_ref and approval_state are populated from authoritative pr_view
    pr_info = None
    if not meta.get("head_ref") or not isinstance(meta.get("approval_state"), dict):
        try:
            pr_info = ghclient.pr_view(repo, pr)
        except ghclient.GhError as e:
            pr_info = None
            db.log_event(c, "hybrid_pr_view_error", card["key"], {"error": str(e)})
    head_ref = meta.get("head_ref") or (pr_info.get("headRefName") if isinstance(pr_info, dict) else "") or ""
    if isinstance(meta.get("approval_state"), dict):
        approval_state = dict(meta["approval_state"])
    else:
        approval_state = ghclient.approval_state_from_pr_view(pr_info)

    try:
        author_identity = ghclient.pr_author_identity(repo, pr)
        author_replies = ghclient.collect_author_replies(repo, pr, author_identity)
        if author_replies:
            try:
                feedback.ingest_from_replies(c, repo, pr, author_replies, pr_info=pr_info)
            except Exception:  # noqa: BLE001 - feedback ingest must never block review
                pass
    except ghclient.GhError as e:
        author_identity, author_replies = {}, []
        db.log_event(c, "closure_context_error", card["key"], {"error": str(e)})
    prior_findings_text, author_notes = ledger.build(c, repo, pr, author_replies)

    explicit_engine = meta.get("replay_engine") or None
    single_engine, single_engine_opts = (None, None)
    if not explicit_engine and meta.get("review_mode") == "single" and (card["engine"] or "") in engines.ENGINES:
        single_engine = card["engine"]
        single_engine_opts = engines.stamp(c, card)
    elif (card["engine"] or "") == engines.AUTO_ENGINE:
        engines.stamp(c, card)
    use_auto_pool = (
        not single_engine
        and not explicit_engine
        and (engines.is_auto_pool_configured(c) or (card["engine"] or "") == engines.AUTO_ENGINE)
    )
    force_full_scan = meta.get("source") in ("manual-rereview", "rereview")
    drain_mode = meta.get("source") == "coverage-drain"
    gap_lens = (
        meta.get("gap_lens")
        if (meta.get("source") == "gap-lens-rereview" and isinstance(meta.get("gap_lens"), dict))
        else None
    )
    gap_lens_mode = bool(gap_lens and gap_lens.get("targets"))

    # S-E: Review Lens is strictly 1st-turn only (not prev_hashes, not drain_mode, not gap_lens_mode).
    # Follow-up turns reuse cached lens in context.md only (0 LLM calls, never injected into follow-up focus).
    review_lens = {"status": "skipped", "llm_calls": 0, "bullets": []}
    is_first_turn = not bool(prev_hashes)
    if CFG.get("enable_review_lens", True) and not drain_mode and not gap_lens_mode:
        if is_first_turn:
            pr_body_text = next(
                (str(r.get("body") or "") for r in (author_replies or []) if r.get("source") == "body"),
                "",
            )
            if len(pr_body_text.strip()) >= 40:
                pre_meta = pr_classifier.classify_pr(
                    gpolicy,
                    repo=repo,
                    pr_number=pr,
                    title=meta.get("title", ""),
                    author=meta.get("author", ""),
                    base_ref=card["base_sha"] or "",
                    head_ref=head_ref,
                    head_sha=head,
                    raw_diff=raw_diff,
                    approval_state=approval_state,
                    roundtrip_count=roundtrip_count,
                    open_blocking_count=len(open_blocking_rows),
                )
                # L1: lazy callable so cached/skipped review_lens never advances AUTO_RR_STATE
                lens_override = (
                    (lambda: engines.auto_stage_slot(
                        c, "review_lens", commit_state=True, repo_policy=repo_policy, policy=gpolicy,
                    ))
                    if use_auto_pool else None
                )
                lens_model_settings = ({
                    "pool": engines.auto_pool(c),
                    "defaults": engines.review_defaults(c),
                    "light": engines.light_models(c),
                    "deep": engines.deep_models(c),
                    "advanced": engines.advanced_models(c),
                } if use_auto_pool else None)
                t_lens = time.time()
                progress.update_card_progress(c, card["id"], {
                    "phase": "lens", "phase_started_at": t_lens, "tier": pre_meta["tier"],
                })
                review_lens = handler.prepare_review_lens(
                    gpolicy,
                    repo=repo,
                    pr_number=pr,
                    title=meta.get("title", ""),
                    author=meta.get("author", ""),
                    tier=pre_meta["tier"],
                    pr_body=pr_body_text,
                    changed_files=pre_meta["changed_files"],
                    risk_signals=pre_meta["risk_signals"],
                    repo_policy=repo_policy,
                    single_engine=single_engine,
                    single_engine_opts=single_engine_opts,
                    stage_cfg_override=lens_override,
                    stage_model_settings=lens_model_settings,
                )
                if review_lens.get("status") == "generated":
                    progress.record_stage_timing(c, card["key"], "lens", time.time() - t_lens, tier=pre_meta["tier"])
                if review_lens.get("status") == "fallback":
                    db.log_event(c, "review_lens_fallback", card["key"], {"error": review_lens.get("error", "")})
                elif review_lens.get("status") in ("generated", "cached"):
                    db.log_event(c, "review_lens_ready", card["key"], {
                        "status": review_lens["status"],
                        "bullets": len(review_lens.get("bullets") or []),
                    })
        else:
            cached_lens = review_store.load_review_lens(repo, pr)
            if cached_lens:
                review_lens = {**cached_lens, "status": "context_only", "llm_calls": 0}

    lens_focus_bullets = (
        (review_lens.get("bullets") or None)
        if (is_first_turn and review_lens.get("status") in ("generated", "cached"))
        else None
    )

    # L2: pin auto-picked slot configs on first plan of an attempt so retries reuse cached slot outputs
    def _pick_or_reuse_auto_reviewers(tier_name: str) -> list[dict]:
        pinned = meta.get("pinned_auto_slots")
        if (
            isinstance(pinned, dict)
            and pinned.get("tier") == tier_name
            and isinstance(pinned.get("reviewers"), list)
            and pinned["reviewers"]
        ):
            reg = set(engines.registered_engines(c))
            avail = engines.availability()
            if all(r.get("engine") in reg and avail.get(r.get("engine"), {}).get("ready") for r in pinned["reviewers"]):
                return list(pinned["reviewers"])
        picked = engines.auto_reviewers_for_tier(
            c, gpolicy, tier_name, commit_state=True, repo_policy=repo_policy,
            prefer_exclude=(set(gap_lens.get("exclude_engines") or []) if gap_lens_mode else None),
            force_model_axis=("deep" if gap_lens_mode else ""),
        )
        if picked:
            meta["pinned_auto_slots"] = {"tier": tier_name, "reviewers": picked}
            _save_payload(c, card["id"], meta)
        return picked

    repeat_patch_history = db.repeat_patch_history(c, repo, pr, exclude_head=head)
    relax_converge_active = bool(prev_state and prev_state.get("relax_mode") == "converge_only")
    relax_converge_files = (prev_state.get("relax_converge_files") or {}) if relax_converge_active else None
    plan, slot_prompts = handler.plan_review(
        gpolicy,
        repo=repo,
        pr_number=pr,
        title=meta.get("title", ""),
        author=meta.get("author", ""),
        base_ref=card["base_sha"] or "",
        head_ref=head_ref,
        head_sha=head,
        raw_diff=raw_diff,
        prior_findings_text=prior_findings_text,
        author_notes=author_notes,
        previous_file_hashes=prev_hashes,
        reviewed_file_hashes=reviewed_hashes,
        waived_file_hashes=waived_hashes,
        legacy_hash_aliases=legacy_hash_aliases,
        drain_mode=drain_mode,
        gap_lens=gap_lens,
        extra_focus_points=lens_focus_bullets,
        approval_state=approval_state,
        roundtrip_count=roundtrip_count,
        open_blocking_files=open_blocking_files,
        open_blocking_findings=[dict(r) for r in open_blocking_rows],
        open_blocking_count=len(open_blocking_rows),
        explicit_engine=explicit_engine,
        single_engine=single_engine,
        single_engine_opts=single_engine_opts,
        auto_reviewers_fn=(_pick_or_reuse_auto_reviewers if use_auto_pool else None),
        repo_policy=repo_policy,
        force_full_scan=force_full_scan,
        repeat_patch_history=repeat_patch_history,
        relax_converge_active=relax_converge_active,
        relax_converge_files=relax_converge_files,
    )
    if relax_converge_active:
        c.execute(
            """UPDATE pr_review_state
               SET relax_converge_skipped_count=?,
                   relax_converge_escaped_head=CASE WHEN ? THEN ? ELSE relax_converge_escaped_head END,
                   updated_at=?
               WHERE repo=? AND pr_number=?""",
            (
                len(plan.get("relax_converge_skipped_files") or []),
                1 if plan.get("relax_converge_escaped") else 0,
                head, db.now(), repo, pr,
            ),
        )
        if plan.get("relax_converge_escaped"):
            db.log_event(c, "relax_converge_escaped", card["key"], {
                "head": head, "escaped_files": plan.get("relax_converge_escaped_files") or [],
            })

    c.execute(
        "UPDATE review_attempts SET tier=?, file_diff_hashes=?, included_file_hashes=?, updated_at=? WHERE attempt_id=?",
        (
            plan["tier"],
            _json.dumps(current_hashes, sort_keys=True, ensure_ascii=False),
            _json.dumps(plan.get("included_file_hashes") or {}, sort_keys=True, ensure_ascii=False),
            db.now(),
            card["key"],
        ),
    )
    review_store.write_meta(repo, pr, plan["meta"])
    review_store.write_context(repo, pr, plan["meta"], author_notes=author_notes, review_lens=review_lens)
    review_store.write_turn_json(repo, pr, seq, "plan.json", plan)

    meta["head_ref"] = head_ref
    meta["hybrid_attempt_seq"] = seq
    meta["hybrid_tier"] = plan["tier"]
    meta["hybrid_tier_reason"] = str(plan.get("tier_reason") or "")
    meta["slot_reduced"] = bool(plan.get("slot_reduced"))
    if meta["slot_reduced"]:
        db.log_event(c, "hybrid_slot_reduced", card["key"], {
            "tier": plan["tier"],
            "actual_slots": len(plan.get("reviewers") or []),
            "expected_slots": len((gpolicy["tiers"].get(plan["tier"]) or {}).get("reviewers") or []),
        })
    meta["hybrid_reviewer_engines"] = [
        (r.get("resolved") or {}).get("engine", "")
        for r in (plan.get("reviewers") or [])
        if (r.get("resolved") or {}).get("engine")
    ]
    meta["hybrid_reviewer_models"] = [
        {
            "slot": r.get("slot") or "",
            "engine": (r.get("resolved") or {}).get("engine") or "",
            "model": (r.get("resolved") or {}).get("model") or "",
            "effort": (r.get("resolved") or {}).get("effort") or "",
        }
        for r in (plan.get("reviewers") or [])
        if (r.get("resolved") or {}).get("engine")
    ]
    meta["partial_review"] = bool(plan["partial_review"])
    meta["omitted_code_files"] = list(plan.get("omitted_code_files") or [])
    meta["omitted_test_doc_files"] = list(plan.get("omitted_test_doc_files") or [])
    meta["first_look_files"] = list(plan.get("first_look_files") or [])
    meta["oversize_files"] = list(plan.get("oversize_files") or [])
    meta["pending_before"] = list(plan.get("pending_before") or [])
    meta["included_files_count"] = len(plan.get("included_files") or [])
    meta["skip_new_exploration"] = bool(plan.get("skip_new_exploration"))
    meta.pop("slot_failed", None)
    meta.pop("sync_human_check", None)
    _save_payload(c, card["id"], meta)

    newest_reply = ghclient.replies_digest(author_replies)

    def _run_hybrid_closure(targets: list, slot_name: str) -> set[str]:
        filtered = [
            pf for pf in targets
            if not (
                _finding_blocking_level(pf) != "blocking"
                and (not author_replies or (pf["last_seen_reply"] or "") == newest_reply)
            )
        ]
        if not filtered:
            return set()
        if single_engine:
            cl_stage_cfg = {
                "slot": "closure",
                "engine": single_engine,
                "model": (single_engine_opts or {}).get("model") or "",
                "effort": (single_engine_opts or {}).get("effort") or "",
                "require_verified_model": bool((single_engine_opts or {}).get("require_verified_model")),
            }
            res_cl = guidelines.resolve_slot_model(
                cl_stage_cfg, explicit_engine=single_engine, repo_policy=repo_policy,
            )
        elif use_auto_pool:
            auto_cl = engines.auto_stage_slot(
                c, "closure",
                prefer_exclude=set(meta.get("hybrid_reviewer_engines") or []),
                commit_state=True,
                repo_policy=repo_policy,
                model_axis=("base" if plan["tier"] == "light" else ""),
                policy=gpolicy,
            )
            if not auto_cl:
                raise guidelines.ModelUnavailableError(
                    "no registered and ready engine available for closure stage",
                    engine="auto", model="", effort="", reason="no_registered_ready_engine",
                )
            res_cl = guidelines.resolve_slot_model(
                auto_cl, explicit_engine=auto_cl["engine"], repo_policy=repo_policy,
            )
        else:
            res_cl = guidelines.resolve_slot_model(gpolicy["stages"]["closure"], repo_policy=repo_policy)
        cl_eng = res_cl["resolved"]["engine"]
        cl_opts = engines.runner_opts(cl_eng, res_cl["resolved"]["model"], res_cl["resolved"]["effort"])
        wt_cl = None
        try:
            wt_cl = worktree.make_worktree(repo, pr, head, cl_eng, attempt_id=card["key"], slot=slot_name)
            return _run_closure(
                c, card, filtered, raw_diff, cl_eng, wt_cl, repo_policy,
                author_identity, author_replies, opts=cl_opts, hybrid=True,
                file_hashes=current_hashes,
            )
        finally:
            if wt_cl:
                worktree.remove_worktree(repo, wt_cl)

    # F5 + S16: sync PR -> run closure on existing priors (if any), then human check only (0 review LLM calls)
    if plan["tier"] == "sync":
        _run_hybrid_closure(priors, "closure-sync")
        meta["sync_human_check"] = True
        _save_payload(c, card["id"], meta)
        mpath = review_store.finalize_turn_manifest(repo, pr, seq, {
            "attempt_id": card["key"], "head_sha": head, "tier": "sync",
            "policy_version": gpolicy["version"], "guidelines_hash": ghash,
            "file_diff_hashes": current_hashes, "status": "completed",
        })
        db.complete_attempt(c, card["key"], file_diff_hashes=current_hashes,
                            merge_coverage=False, blocking_posted=False, manifest_path=mpath, status="completed")
        review_store.project_state_md(c, repo, pr)
        db.set_status_if_active(c, card["id"], "commented")
        db.log_event(c, "hybrid_sync_human_check", card["key"], {"reason": plan["tier_reason"]})
        return

    # Closure on prior open findings:
    # In converge_deep mode, open_blocking_rows are evaluated by dual-slot blocking_verdicts first;
    # any open blocking fp missing dual-slot verdicts falls back to closure AFTER slots run (M3).
    judged: set[str] = set()
    pre_closure_targets = [
        pf for pf in priors
        if not (plan["converge_deep"] and pf in open_blocking_rows)
    ]
    planned_slots = {}
    for rev in (plan.get("reviewers") or []):
        sname = rev["slot"]
        rres = rev.get("resolved") or {}
        planned_slots[sname] = {
            "engine": rres.get("engine") or "",
            "model": rres.get("model") or "",
            "prompt_chars": len(slot_prompts.get(sname) or ""),
            "status": "pending",
        }
    if pre_closure_targets:
        t_cl = time.time()
        progress.update_card_progress(c, card["id"], {
            "phase": "closure", "phase_started_at": t_cl,
            "tier": plan["tier"], "has_closure": True,
            "closure_items": len(pre_closure_targets), "slots": planned_slots,
        })
        judged |= _run_hybrid_closure(pre_closure_targets, "closure")
        progress.record_stage_timing(
            c, card["key"], "closure", time.time() - t_cl,
            tier=plan["tier"], items=len(pre_closure_targets),
        )
    else:
        judged |= _run_hybrid_closure(pre_closure_targets, "closure")

    t_slots = time.time()
    progress.update_card_progress(c, card["id"], {
        "phase": "slots", "phase_started_at": t_slots,
        "tier": plan["tier"], "has_closure": bool(pre_closure_targets),
        "closure_items": len(pre_closure_targets), "slots": planned_slots,
    })

    def _on_slot_event(sname: str, ev: str, info: dict):
        if ev == "running":
            progress.update_slot_progress_threadsafe(
                card["id"], card["key"], sname,
                {"status": "running", "started_at": info.get("started_at", time.time())},
            )
        elif ev == "done":
            timing = None if info.get("cached") else {
                "elapsed_sec": info.get("elapsed_sec", 0.1),
                "engine": info.get("engine", ""),
                "model": info.get("model", ""),
                "tier": plan["tier"],
                "prompt_chars": info.get("prompt_chars", 0),
            }
            progress.update_slot_progress_threadsafe(
                card["id"], card["key"], sname,
                {"status": "done", "elapsed_sec": round(float(info.get("elapsed_sec") or 0.0), 2)},
                timing=timing,
            )

    try:
        slot_outputs = handler.run_review_slots(
            plan, slot_prompts, attempt_id=card["key"], seq=seq,
            on_slot_event=_on_slot_event,
        )
    except Exception:
        meta["slot_failed"] = True
        _save_payload(c, card["id"], meta)
        db.complete_attempt(c, card["key"], file_diff_hashes=current_hashes,
                            merge_coverage=False, blocking_posted=False, status="partial_failed")
        review_store.project_state_md(c, repo, pr)
        raise

    t_merge = time.time()
    progress.update_card_progress(c, card["id"], {
        "phase": "merge", "phase_started_at": t_merge,
    })

    # M4: Compute exact hunk-level diff since approved head for R5
    post_approval_changed_hunks = None
    has_valid_approval = (
        (approval_state.get("my_approved") or approval_state.get("other_approved"))
        and not approval_state.get("revoked")
        and not approval_state.get("fetch_failed")
    )
    if has_valid_approval and approval_state.get("approved_head_sha"):
        post_approval_changed_hunks = worktree.changed_hunks_between(
            repo, approval_state["approved_head_sha"], head
        )

    existing_rows = [dict(r) for r in c.execute(
        "SELECT * FROM findings WHERE repo=? AND pr_number=?", (repo, pr)
    ).fetchall()]
    syn = handler.synthesize_review(
        gpolicy, plan, slot_outputs,
        defer_non_blocking_cap=True,
        raw_diff=raw_diff,
        existing_findings=existing_rows,
        previous_file_hashes=prev_hashes,
        legacy_hash_aliases=legacy_hash_aliases,
        post_approval_changed_hunks=post_approval_changed_hunks,
        repo_policy=repo_policy,
        merge_stage_cfg_override=(
            # 단일 엔진 고정: 병합도 고정 엔진 + 찍힌(검증된) Base 모델로 — 다른 엔진(claude/opus)을 부르지 않는다
            {"slot": "merge", "engine": single_engine,
             "model": (single_engine_opts or {}).get("model") or "",
             "effort": (single_engine_opts or {}).get("effort") or ""}
            if single_engine
            else (lambda: engines.auto_stage_slot(
                c, "merge", commit_state=True, repo_policy=repo_policy, policy=gpolicy,
            ))
            if use_auto_pool else None
        ),
    )
    if len(planned_slots) >= 2:
        progress.record_stage_timing(c, card["key"], "merge", time.time() - t_merge, tier=plan["tier"])
    review_store.write_turn_json(repo, pr, seq, "synthesis.json", syn)

    # Apply converge-deep dual-slot verdicts strictly to injected open_blocking_rows (F4 + M3 + N2)
    open_blocking_fps = {pf["fp"] for pf in open_blocking_rows}
    omitted_criteria_fps = set(plan.get("open_blocking_criteria_omitted_fps") or [])
    converge_decided_fps: set[str] = set()
    for cv in syn.get("converge_verdicts") or []:
        if not cv.get("dual_slot_decided") or cv["fp"] not in open_blocking_fps:
            continue
        if cv["action"] == "resolved" and cv["fp"] in omitted_criteria_fps:
            continue
        row = c.execute("SELECT * FROM findings WHERE repo=? AND pr_number=? AND fp=?",
                        (repo, pr, cv["fp"])).fetchone()
        if not row:
            continue
        if cv["action"] == "resolved":
            db.set_finding_status(c, row["id"], "resolved")
        elif cv["action"] == "dismiss_pending":
            db.set_finding_decision(
                c, row["id"], "dismiss_pending", head, "", cv["evidence"] or "자체 철회",
                decision_file_hash=current_hashes.get(row["file"]),
            )
        else:
            db.set_finding_status(c, row["id"], "unresolved")
        converge_decided_fps.add(cv["fp"])
        judged.add(cv["fp"])

    # Standard closure also handles a unanimous "fixed" when a slot lacked full exit criteria.
    if plan["converge_deep"] and open_blocking_rows:
        missing_converge = [pf for pf in open_blocking_rows if pf["fp"] not in converge_decided_fps]
        if missing_converge:
            judged |= _run_hybrid_closure(missing_converge, "closure-converge-fallback")

    repeat_blocking = False
    first_look_set = set(plan.get("first_look_files") or [])
    for f in syn["findings"]:
        fp = f["fp"]
        bl = f["blocking_level"]
        is_first_look = bool(f.get("file") and f["file"] in first_look_set)
        body = _json.dumps({
            "problem": f.get("problem", ""),
            "fix": f.get("fix", ""),
            "evidence": f.get("evidence", ""),
            "evidence_level": f.get("evidence_level") or "",
            "unverified_assumptions": f.get("unverified_assumptions") or [],
            "exit_criteria": f.get("exit_criteria") or "",
            "regression_risk": f.get("regression_risk") or "",
            "blocking_level": bl,
            "first_look": is_first_look,
            "source_slots": f.get("source_slots") or [],
        }, ensure_ascii=False)
        if not db.upsert_finding(
            c, card["id"], repo, pr, head, fp,
            title=f.get("title", ""), body=body,
            file=f.get("file"), line=f.get("line"),
            severity=f.get("severity"), confidence=f.get("confidence"),
            status="pending_verify", blocking_level=bl,
        ):
            existing_f = c.execute(
                "SELECT status, COALESCE(blocking_level, 'blocking') AS bl, comment_id FROM findings WHERE repo=? AND pr_number=? AND fp=?",
                (repo, pr, fp),
            ).fetchone()
            previous = db.revalidate_finding(
                c, card["id"], repo, pr, head, fp,
                title=f.get("title", ""), body=body,
                file=f.get("file"), line=f.get("line"),
                severity=f.get("severity"), confidence=f.get("confidence"),
                current_file_hash=current_hashes.get(f.get("file")),
            )
            # M-2 + MF-1: preserve blocking_level strictly on sticky rows only.
            # On non-sticky rows, revalidate_finding already reset status='pending_verify' and cleared
            # the prior decision, so we MUST honor the new synthesized `bl` (never override R4b demotion).
            if previous == "sticky":
                if existing_f and bl != existing_f["bl"]:
                    db.log_event(c, "sticky_level_change_suppressed", card["key"], {
                        "fp": fp, "previous_status": existing_f["status"],
                        "kept_level": existing_f["bl"], "attempted_level": bl,
                    })
            else:
                c.execute("UPDATE findings SET blocking_level=? WHERE repo=? AND pr_number=? AND fp=?",
                          (bl, repo, pr, fp))
            # foreign(exists) 행은 다시 나와도 내 리마인드(force_post) 근거가 아니다(Astra M1).
            if (bl == "blocking" and previous in {"posted", "confirmed", "unresolved"}
                    and (existing_f["comment_id"] if existing_f else None) != "exists"):
                repeat_blocking = True

    for pf in db.recoverable_pending_findings(c, card):
        db.reattach_finding(c, pf["id"], card["id"], "pending_verify")
    to_verify = len(db.findings_for_card(c, card["id"], status="pending_verify"))

    # F2: only blocking unresolved findings participate in remind/force_post
    all_unresolved_blocking = [
        pf for pf in db.unresolved_findings(c, repo, pr)
        if _finding_blocking_level(pf) == "blocking"
    ]
    judged_unresolved_blocking = [pf for pf in all_unresolved_blocking if pf["fp"] in judged]
    # M1: 남이 올려 받아만 둔(exists) 지적은 closure 판정·LGTM 차단 대상으로는 남기되,
    # 내 리마인드(confirmed 재부착 → 게시 묶음)·force_post 근거로는 쓰지 않는다.
    unresolved_blocking = [pf for pf in judged_unresolved_blocking if pf["comment_id"] != "exists"]
    foreign_unresolved_blocking = [pf for pf in judged_unresolved_blocking if pf["comment_id"] == "exists"]
    for pf in unresolved_blocking:
        db.reattach_finding(c, pf["id"], card["id"], "confirmed")
    for pf in foreign_unresolved_blocking:
        db.reattach_finding(c, pf["id"], card["id"], pf["status"])
    for pf in db.pending_blocking_decision_findings(c, repo, pr):
        db.reattach_finding(c, pf["id"], card["id"], pf["status"])

    if unresolved_blocking or repeat_blocking:
        meta["force_post"] = True
        meta["intro"] = gpolicy["comment_intros"]["reminder"]
    else:
        meta.pop("force_post", None)
    meta["hybrid_synthesis_counts"] = syn["counts"]
    meta["circuit_breaker_files"] = list(syn.get("circuit_breaker_files") or [])
    _save_payload(c, card["id"], meta)

    refreshed = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    # S5: large/large_security PRs route through commenter so the once-per-PR split notice is emitted
    # (commenter still allows lgtm if omitted_code_files == 0 and no blockers remain).
    needs_large_notice = plan["tier"] in ("large", "large_security") or plan["partial_review"]

    if to_verify:
        # S13: manifest.json is written LAST when the attempt finishes in commenter._hybrid_terminal
        db.set_status_if_active(c, card["id"], "verifying")
        db.log_event(c, "hybrid_review_findings", card["key"],
                     {"tier": plan["tier"], "to_verify": to_verify, "counts": syn["counts"]})
    elif unresolved_blocking or needs_large_notice:
        db.set_status_if_active(c, card["id"], "commenting")
    else:
        mpath = review_store.finalize_turn_manifest(repo, pr, seq, {
            "attempt_id": card["key"], "head_sha": head, "tier": plan["tier"],
            "policy_version": gpolicy["version"], "guidelines_hash": ghash,
            "file_diff_hashes": current_hashes,
            "included_files": plan.get("included_files") or [],
            "pending_before": plan.get("pending_before") or [],
            "pending_after": plan.get("pending_after") or [],
            "oversize_files": plan.get("oversize_files") or [],
            "status": "completed",
            "counts": syn["counts"],
        })
        blockers = db.lgtm_blockers(c, refreshed)
        db.complete_attempt(
            c, card["key"],
            file_diff_hashes=current_hashes,
            included_file_hashes=plan.get("included_file_hashes") or {},
            merge_coverage=(not bool(plan.get("skip_new_exploration")) and not gap_lens_mode),
            blocking_posted=False, manifest_path=mpath, status="completed",
        )
        review_store.project_state_md(c, repo, pr)
        if gap_lens_mode:
            from . import health
            glr = health.build_gap_lens_resolution(
                c, refreshed, meta, outcome=("blocked" if blockers else "cleared"),
            )
            if glr:
                meta["gap_lens_resolution"] = glr
                _save_payload(c, card["id"], meta)
                db.log_event(
                    c,
                    "gap_lens_blocked" if blockers else "gap_lens_cleared",
                    card["key"],
                    {
                        "digest_id": glr.get("digest_id"),
                        "target_count": glr.get("target_count"),
                        "outcome": glr.get("status"),
                        "reviewer_models": glr.get("reviewer_models"),
                    },
                )
        if blockers:
            db.set_status_if_active(c, card["id"], "commented")
            db.log_event(c, "hybrid_review_blocked_lgtm", card["key"], {"blockers": blockers})
        else:
            terminal = repo_policy["no_finding_terminal"]
            db.set_status_if_active(c, card["id"], terminal)
            db.log_event(c, "review_lgtm", card["key"], {"tier": plan["tier"], "terminal": terminal})


def process(c, card):
    repo, pr, head = card["repo"], card["pr_number"], card["head_sha"]
    policy = profiles.policy_from_card(card)
    stale, stale_info = _stale_check(card)
    if stale:
        db.set_status(c, card["id"], "archived")
        new_head = (stale_info or {}).get("headRefOid") or ""
        pr_state = (stale_info or {}).get("state") or ""
        db.log_event(c, "review_stale_skipped", card["key"],
                     {"head": head, "new_head": new_head, "state": pr_state})
        if pr_state == "OPEN" and not (stale_info or {}).get("isDraft"):
            from . import router
            try:
                router.ensure_pr_cards(c, repo, pr, source="review-superseded")
            except Exception as exc:  # noqa: BLE001 - best-effort replacement card
                db.log_event(c, "review_superseded_refresh_error", card["key"], {"error": str(exc)[:200]})
        return

    if not db.set_status_if_active(c, card["id"], "reviewing"):
        return
    t_rev_start = time.time()
    progress.update_card_progress(c, card["id"], {
        "stage": "reviewing", "phase": "prep",
        "started_at": t_rev_start, "phase_started_at": t_rev_start,
    }, replace=True)
    if _is_hybrid_card(card, policy):
        _process_hybrid(c, card, policy)
        return
    # M5: legacy/doc cards with engine='auto' resolve to a concrete registered+ready engine before stamping
    if (card["engine"] or "") == engines.AUTO_ENGINE:
        real_eng = engines.pick_auto_engine(c, commit_state=True, repo_policy=policy)
        if not real_eng:
            raise guidelines.ModelUnavailableError(
                "no registered and ready engine available for legacy/doc review",
                engine="auto", model="", effort="", reason="no_registered_ready_engine",
            )
        db.set_engine(c, card["id"], real_eng)
        card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    opts = engines.stamp(c, card)  # 지금 기본값의 모델 · effort — 이 카드의 검증까지 같은 값
    raw_diff = prdiff.fetch(c, card)
    diff, manifest = prdiff.pack_logged(c, card, raw_diff)
    legacy_current_hashes = prdiff.file_diff_hashes(raw_diff or "")
    legacy_pr_state = db.get_pr_review_state(c, repo, pr) or {}
    legacy_relax_converge = legacy_pr_state.get("relax_mode") == "converge_only"
    legacy_relax_r = (legacy_pr_state.get("relax_converge_files") or {}) if legacy_relax_converge else {}
    legacy_reviewed = (legacy_pr_state.get("reviewed_file_hashes") or {}) if legacy_relax_converge else {}
    # MF-1 + MF-2: skip files unchanged from R OR already reviewed at their current hash
    legacy_known_hashes = {**legacy_relax_r, **legacy_reviewed}
    legacy_relax_new_or_changed = [
        p for p, h in legacy_current_hashes.items()
        if legacy_known_hashes.get(p) != h
    ] if legacy_relax_converge else []
    legacy_relax_skip_all = legacy_relax_converge and bool(legacy_known_hashes) and not legacy_relax_new_or_changed
    meta = _payload(card)
    engine = card["engine"] or "claude"
    is_doc = policy.get("profile_type") == "doc"
    if is_doc:
        # F1 + F3 + M12: 새 head 리뷰 진입 시 기존 카드 리마인드 대기를 무효화하고,
        # 오염 행을 선행 복구한 뒤 이전 head의 미게시 DRYRUN 행을 superseded로 정리한다.
        db.clear_doc_reminders(c, repo, pr, exclude_card_id=card["id"])
        sup_stale = db.supersede_stale_dryrun_findings(c, repo, pr, head)
        if sup_stale:
            db.log_event(c, "stale_dryrun_superseded", card["key"],
                         {"count": sup_stale, "head": head})
    priors = db.prior_open_findings(c, repo, pr, card["id"])
    try:
        author_identity = ghclient.pr_author_identity(repo, pr)
        author_replies = ghclient.collect_author_replies(repo, pr, author_identity)
        if author_replies:
            try:
                feedback.ingest_from_replies(c, repo, pr, author_replies, pr_info=None)
            except Exception:  # noqa: BLE001 - feedback ingest must never block review
                pass
    except ghclient.GhError as e:
        author_identity, author_replies = {}, []
        db.log_event(c, "closure_context_error", card["key"], {"error": str(e)})
    # doc은 closure 이후 LLM을 실제로 부를 때 1회만 원장을 만든다(중복 원격 조회 제거).
    prior_findings, author_notes = ("", "") if is_doc else ledger.build(c, repo, pr, author_replies)
    # 전사는 doc 프로필 프롬프트만 쓴다 — 코드 리뷰는 원장으로 대체됐다
    conversation = ghclient.pr_conversation(repo, pr) if is_doc else ""
    plan = None
    judged: set[str] = set()
    doc_slot_ctx: dict | None = None
    doc_open_blocking_rows: list = []
    doc_changed_since_pub: set[str] | None = None
    doc_changed_hunks_since_pub: dict[str, list[list[int]]] | None = None
    doc_skipped_llm = False
    doc_recoverable_rows: list = []

    wt = None
    try:
        wt = worktree.make_worktree(repo, pr, head, engine)
        if is_doc:
            changed_files = ghclient.pr_changed_files(repo, pr)
            plan = doc_planner.build_plan(repo, pr, wt, raw_diff, changed_files, policy)
            meta["doc_review_plan"] = plan
            _save_payload(c, card["id"], meta)
            db.log_event(c, "doc_review_plan", card["key"], plan)
            if plan.get("summary_only"):
                meta["doc_summary"] = {
                    "summary": "",
                    "needs_human_review": True,
                    "human_review_reason": (
                        f"large PR: {plan.get('changed_file_count')} files, "
                        f"{plan.get('diff_lines')} diff lines, "
                        f"{len(plan.get('epic_roots') or [])} epic roots"
                    ),
                }
                _save_payload(c, card["id"], meta)
                db.log_event(c, "doc_summary_planned", card["key"], meta["doc_summary"])
            judged = _run_closure(c, card, priors, raw_diff, engine, wt, policy,
                                  author_identity, author_replies, plan, opts=opts)
            # M3 + M9 + F5 + S1 + S2: closure 직후 PR 전체 U와 통합 예산을 계산한다.
            if not plan.get("summary_only"):
                doc_open_blocking_rows = db.open_my_blocking_findings(c, repo, pr)
                in_flight_blk = db.in_flight_blocking_count(c, repo, pr, exclude_card_id=card["id"])
                u_open = len(doc_open_blocking_rows) + in_flight_blk
                in_flight_ids = db.in_flight_pending_finding_ids(c, repo, pr, exclude_card_id=card["id"])
                doc_recoverable_rows = [
                    r for r in db.recoverable_pending_findings(c, card)
                    if int(r["id"]) not in in_flight_ids
                ]
                cap = 6 if policy.get("max_findings") is None else max(0, int(policy["max_findings"]))
                max_should_fix = 2 if policy.get("max_should_fix") is None else max(0, int(policy["max_should_fix"]))
                min_new_blocking = 2 if policy.get("new_commit_min_blocking") is None else max(0, int(policy["new_commit_min_blocking"]))
                hard_ceiling = 10 if policy.get("hard_open_blocking_ceiling") is None else max(0, int(policy["hard_open_blocking_ceiling"]))
                last_pub_head = db.get_last_published_head(c, repo, pr)
                is_new_commit = bool(last_pub_head and last_pub_head != head)
                hard_room = max(0, hard_ceiling - u_open)
                hard_hit = hard_room == 0
                remaining = min(hard_room, max(0, cap - u_open))
                can_exc = is_new_commit and (not hard_hit) and remaining < min_new_blocking
                extra_blk = min(hard_room - remaining, max(0, min_new_blocking - remaining)) if can_exc else 0
                total_budget = remaining + extra_blk
                should_fix_budget = min(max_should_fix, remaining)
                pr_changed_set = set(changed_files or [])
                raw_changed_since_pub = (
                    worktree.changed_files_between(repo, last_pub_head, head)
                    if is_new_commit else None
                )
                doc_changed_since_pub = (
                    raw_changed_since_pub & pr_changed_set
                    if raw_changed_since_pub is not None else None
                )
                raw_hunks_since_pub = (
                    worktree.changed_hunks_between(repo, last_pub_head, head)
                    if (is_new_commit and doc_changed_since_pub) else (
                        {} if (is_new_commit and doc_changed_since_pub is not None) else None
                    )
                )
                doc_changed_hunks_since_pub = (
                    {
                        p: [[s, e] for s, e in ranges]
                        for p, ranges in sorted(raw_hunks_since_pub.items())
                        if p in pr_changed_set and ranges
                    }
                    if raw_hunks_since_pub is not None else None
                )
                prior_round_capped = False
                has_unpublished_drafts = bool(sup_stale or doc_recoverable_rows)
                if is_new_commit:
                    prev_pub_count = int(c.execute(
                        """SELECT COUNT(*) n FROM findings
                           WHERE repo=? AND pr_number=? AND head_sha=?
                             AND status NOT IN ('rejected')""",
                        (repo, pr, last_pub_head),
                    ).fetchone()["n"])
                    prior_round_capped = (prev_pub_count >= cap) or (u_open >= cap)
                    if not has_unpublished_drafts:
                        sup_cnt = int(c.execute(
                            """SELECT COUNT(*) n FROM findings
                               WHERE repo=? AND pr_number=? AND status='superseded'""",
                            (repo, pr),
                        ).fetchone()["n"])
                        has_unpublished_drafts = sup_cnt > 0
                if legacy_relax_skip_all:
                    remaining = 0
                    extra_blk = 0
                    total_budget = 0
                    should_fix_budget = 0
                doc_slot_ctx = {
                    "u": u_open,
                    "cap": cap,
                    "recoverable": len(doc_recoverable_rows),
                    "remaining": remaining,
                    "extra_blocking": extra_blk,
                    "total_budget": total_budget,
                    "should_fix_budget": should_fix_budget,
                    "is_new_commit": is_new_commit,
                    "last_published_head": last_pub_head,
                    "prior_round_capped": prior_round_capped,
                    "has_unpublished_drafts": has_unpublished_drafts,
                    "hard_ceiling": hard_ceiling,
                    "hard_ceiling_hit": hard_hit,
                    "skipped_llm": total_budget == 0,
                    "relax_converge_only": legacy_relax_skip_all,
                }
                meta["doc_slot"] = doc_slot_ctx
                _save_payload(c, card["id"], meta)
                if legacy_relax_converge:
                    skipped_n = sum(1 for p, h in legacy_current_hashes.items() if legacy_relax_r.get(p) == h)
                    escaped_n = any(
                        p not in legacy_known_hashes for p in legacy_current_hashes
                    ) if legacy_known_hashes else False
                    c.execute(
                        """UPDATE pr_review_state
                           SET relax_converge_skipped_count=?,
                               relax_converge_escaped_head=CASE WHEN ? THEN ? ELSE relax_converge_escaped_head END,
                               updated_at=?
                           WHERE repo=? AND pr_number=?""",
                        (skipped_n, 1 if escaped_n else 0, head, db.now(), repo, pr),
                    )
                if total_budget == 0:
                    doc_skipped_llm = True
                    result = {"findings": []}
                    audit_result = {"findings": []}
                    db.log_event(c, "doc_review_slot_exhausted", card["key"], doc_slot_ctx)
            if not doc_skipped_llm:
                # F10: 활성 반복 금지 원장(열린 게시 지적 + 적용 중 결정)만 전달, 1회만 조회.
                prior_findings, author_notes = ledger.build_for_doc(c, repo, pr, author_replies)
                context = doc_planner.build_context(wt, diff, changed_files, plan)
                prompt_max = (doc_slot_ctx["total_budget"] if doc_slot_ctx
                              else (6 if policy.get("max_findings") is None else max(0, int(policy["max_findings"]))))
                prompt_sf = (doc_slot_ctx["should_fix_budget"] if doc_slot_ctx
                             else (2 if policy.get("max_should_fix") is None else max(0, int(policy["max_should_fix"]))))
                prompt_plan = dict(plan)
                if doc_slot_ctx is not None:
                    prompt_plan["is_rereview"] = bool(doc_slot_ctx.get("is_new_commit"))
                    if doc_changed_since_pub is not None:
                        prompt_plan["changed_since_last_review"] = sorted(doc_changed_since_pub)
                    if doc_changed_hunks_since_pub is not None:
                        prompt_plan["changed_hunks_since_last_review"] = doc_changed_hunks_since_pub
                    if doc_slot_ctx.get("is_new_commit"):
                        prompt_plan["rereview_convergence_exempt"] = bool(
                            doc_slot_ctx.get("prior_round_capped")
                            or doc_slot_ctx.get("has_unpublished_drafts")
                        )
                prompt = prompt_tpl.render(
                    profiles.prompt_name(policy, "review", engine),
                    REPO=repo, PR=pr, TITLE=meta.get("title", ""),
                    AUTHOR=meta.get("author", ""), HEAD=head, DIFF=diff, FILES=manifest,
                    CONVERSATION=conversation, PRIOR_FINDINGS=prior_findings,
                    AUTHOR_NOTES=author_notes, MAX_FINDINGS=prompt_max,
                    MAX_SHOULD_FIX=prompt_sf,
                    REVIEW_MODE=plan["review_mode"], PLAN_JSON=doc_planner.dumps(prompt_plan),
                    DOC_CONTEXT=context,
                )
        else:
            judged = _run_closure(c, card, priors, raw_diff, engine, wt, policy,
                                  author_identity, author_replies, opts=opts)
            if legacy_relax_converge:
                skipped_n = sum(1 for p, h in legacy_current_hashes.items() if legacy_relax_r.get(p) == h)
                escaped_n = any(
                    p not in legacy_known_hashes for p in legacy_current_hashes
                ) if legacy_known_hashes else False
                c.execute(
                    """UPDATE pr_review_state
                       SET relax_converge_skipped_count=?,
                           relax_converge_escaped_head=CASE WHEN ? THEN ? ELSE relax_converge_escaped_head END,
                           updated_at=?
                       WHERE repo=? AND pr_number=?""",
                    (skipped_n, 1 if escaped_n else 0, head, db.now(), repo, pr),
                )
            if legacy_relax_skip_all:
                doc_skipped_llm = True
                result = {"findings": []}
                audit_result = {"findings": []}
                db.log_event(c, "legacy_review_relax_converge_skipped", card["key"], {"head": head})
            else:
                prompt = prompt_tpl.render(
                    profiles.prompt_name(policy, "review", engine),
                    REPO=repo, PR=pr, TITLE=meta.get("title", ""),
                    AUTHOR=meta.get("author", ""), HEAD=head, DIFF=diff, FILES=manifest,
                    CONVERSATION=conversation, PRIOR_FINDINGS=prior_findings,
                    AUTHOR_NOTES=author_notes, MAX_FINDINGS=policy["max_findings"],
                )
        if not doc_skipped_llm:
            t_leg = time.time()
            progress.update_card_progress(c, card["id"], {
                "phase": "slots", "phase_started_at": t_leg,
                "slots": {"primary": {
                    "engine": engine, "model": (opts or {}).get("model") or "",
                    "prompt_chars": len(prompt), "status": "running", "started_at": t_leg,
                }},
            })
            result = engines.run_json(
                prompt, engine=engine, cwd=wt, add_dir=wt,
                check=lambda r: _check_findings(r, "review"), **opts,
            )
            progress.record_stage_timing(
                c, card["key"], "review_slot", time.time() - t_leg,
                engine=engine, model=(opts or {}).get("model") or "",
                prompt_chars=len(prompt), slot="primary",
            )
            progress.update_card_progress(c, card["id"], {
                "phase": "merge", "phase_started_at": time.time(),
                "slots": {"primary": {"status": "done", "elapsed_sec": round(time.time() - t_leg, 2)}},
            })
            if is_doc:
                # M9-5: wt가 제거되기 전에 related 파일 존재를 검증해 둔다.
                for item in (result.get("findings") or []):
                    if isinstance(item, dict):
                        item["_validated_related"] = _validate_doc_related(item, plan, wt)
            audit_result = {"findings": []}
            meta.pop("pathway_audit_invalid", None)
            if (not is_doc and CFG.get("pathway_audit_enabled", True)
                    and pathway_auditor.should_run(raw_diff)):
                audit_prompt = prompt_tpl.render(
                    "pathway_review.md",
                    REPO=repo, PR=pr, TITLE=meta.get("title", ""),
                    AUTHOR=meta.get("author", ""), HEAD=head, DIFF=diff, FILES=manifest,
                    PRIOR_FINDINGS=prior_findings, AUTHOR_NOTES=author_notes,
                    CURRENT_FINDINGS=_json.dumps(result.get("findings") or [], ensure_ascii=False),
                    MAX_FINDINGS=min(3, int(policy["max_findings"])),
                )
                db.log_event(c, "pathway_audit_started", card["key"], {"engine": engine})
                try:
                    audit_result = engines.run_json(
                        audit_prompt, engine=engine, cwd=wt, add_dir=wt,
                        check=lambda r: _check_findings(pathway_auditor.validate_result(r), "pathway audit"),
                        **opts,
                    )
                except Exception as e:  # Audit failure must preserve the primary review and block LGTM.
                    if engines.is_quota_error(str(e)):
                        raise
                    meta["pathway_audit_invalid"] = True
                    db.log_event(c, "pathway_audit_invalid", card["key"], {"error": str(e)})
                else:
                    db.log_event(c, "pathway_audit_completed", card["key"], {
                        "engine": engine,
                        "coverage": len(audit_result.get("coverage") or []),
                        "findings": len(audit_result.get("findings") or []),
                    })
            _save_payload(c, card["id"], meta)
    finally:
        if wt:
            worktree.remove_worktree(repo, wt)

    findings = [f for f in (result.get("findings") or [])
                if (f.get("confidence") in _actionable_conf(policy))]
    if not is_doc:
        audit_findings = [f for f in (audit_result.get("findings") or [])
                          if (f.get("confidence") in _actionable_conf(policy))]
        findings = pathway_auditor.merge_findings(
            findings, audit_findings, int(policy["max_findings"]))
        findings = findings[: int(policy["max_findings"])]
    else:
        findings = [f for f in findings if f.get("severity") in ACTIONABLE_SEVERITY_DOC]
        if doc_slot_ctx is not None:
            open_my_fps = db.open_my_posted_fps(c, repo, pr) | db.in_flight_pending_fps(
                c, repo, pr, exclude_card_id=card["id"]
            )
            # F5: 복구 후보(recoverable_pending_findings)와 신규 후보를 하나의 통합 예산으로 선별한다.
            combined_pool: list[dict] = []
            for rpf in doc_recoverable_rows:
                try:
                    rdet = _json.loads(rpf["body"]) if rpf["body"] else {}
                except ValueError:
                    rdet = {}
                rdet = rdet if isinstance(rdet, dict) else {}
                combined_pool.append({
                    "_recoverable_row": rpf,
                    "_fp": rpf["fp"],
                    "file": rpf["file"] or "",
                    "line": rpf["line"] or "",
                    "severity": rpf["severity"] or "blocking",
                    "evidence": rdet.get("evidence", ""),
                    "_validated_related": rdet.get("related") if isinstance(rdet.get("related"), list) else [],
                })
            combined_pool.extend(findings)
            findings = _select_doc_findings(
                combined_pool,
                repo=repo,
                pr=pr,
                open_my_fps=open_my_fps,
                remaining=doc_slot_ctx["remaining"],
                should_fix_budget=doc_slot_ctx["should_fix_budget"],
                extra_blocking_slots=doc_slot_ctx["extra_blocking"],
                changed_since_pub=doc_changed_since_pub,
            )
        else:
            cap_fb = 6 if policy.get("max_findings") is None else max(0, int(policy["max_findings"]))
            findings = findings[:cap_fb]

    # LLM이 쓴 인트로를 카드 payload에 저장 → commenter가 사용 (매번 다른 인트로)
    intro = (result.get("intro") or "").strip()
    if intro:
        meta["intro"] = intro
        _save_payload(c, card["id"], meta)

    if is_doc and plan and plan.get("summary_only"):
        meta["doc_summary"] = {
            "summary": result.get("summary", ""),
            "needs_human_review": result.get("needs_human_review", True),
            "human_review_reason": result.get("human_review_reason", ""),
        }
        _save_payload(c, card["id"], meta)
        db.log_event(c, "doc_summary", card["key"], meta["doc_summary"])
        # S4 + Should-Fix 6: summary_only 종료 기준도 doc 차단(U + foreign 차단 + 결정 대기)과 일치시킨다.
        open_my_blk = db.open_my_blocking_findings(c, repo, pr)
        foreign_blk_n = db.open_foreign_blocking_findings_count(c, repo, pr)
        decisions = db.pending_decision_findings(c, repo, pr)
        if open_my_blk or foreign_blk_n or decisions:
            db.set_status_if_active(c, card["id"], "commented")
            db.log_event(c, "doc_summary_blocked", card["key"],
                         {"open_blocking": len(open_my_blk), "foreign_blocking": foreign_blk_n,
                          "pending_decisions": len(decisions)})
            return
        db.set_status_if_active(c, card["id"], policy["no_finding_terminal"])
        return

    repeat_finding = False
    selected_rec_ids: set[int] = set()
    selected_fps: set[str] = set()
    for f in findings:
        if is_doc and f.get("_recoverable_row") is not None:
            # F5: 통합 예산에 통과한 복구 후보만 현재 head_sha로 갱신하며 재부착한다.
            rpf = f["_recoverable_row"]
            selected_rec_ids.add(int(rpf["id"]))
            selected_fps.add(str(rpf["fp"]))
            db.reattach_finding(c, rpf["id"], card["id"], "pending_verify", head_sha=head)
            continue
        rule = _stable_rule(f)
        fp = keys.finding_fp(repo, pr, f.get("file", "?"), f.get("line", "?"), rule)
        selected_fps.add(fp)
        # body stores problem + fix-direction together as JSON
        body_dict = {
            "problem": f.get("problem", ""), "fix": f.get("fix", ""),
            "evidence": f.get("evidence", ""),
            "category": f.get("category", ""),
            "impact": f.get("impact", ""),
            "required_decision": f.get("required_decision", ""),
        }
        if is_doc:
            rel_out = f.get("_validated_related")
            if rel_out is None:
                rel_out = _validate_doc_related(f, plan, None)
            if rel_out:
                body_dict["related"] = rel_out
        body = _json.dumps(body_dict, ensure_ascii=False)
        doc_bl = _doc_blocking_level(f.get("severity")) if is_doc else None
        if not db.upsert_finding(
            c, card["id"], repo, pr, head, fp,
            title=f.get("title", ""), body=body,
            file=f.get("file"), line=f.get("line"),
            severity=f.get("severity"), confidence=f.get("confidence"),
            status="pending_verify",
            blocking_level=doc_bl,
        ):
            prior_cid = c.execute(
                "SELECT comment_id FROM findings WHERE repo=? AND pr_number=? AND fp=?",
                (repo, pr, fp),
            ).fetchone()
            previous = db.revalidate_finding(
                c, card["id"], repo, pr, head, fp,
                title=f.get("title", ""), body=body,
                file=f.get("file"), line=f.get("line"),
                severity=f.get("severity"), confidence=f.get("confidence"),
                blocking_level=doc_bl,
                current_file_hash=legacy_current_hashes.get(f.get("file")),
            )
            # foreign(exists) 지적의 재등장은 내 리마인드 근거가 아니다(Astra M1).
            repeat_finding = repeat_finding or (
                previous in {"posted", "confirmed", "unresolved"}
                and (prior_cid["comment_id"] if prior_cid else None) != "exists"
            )

    # Interrupted attempts can leave unverified findings on an obsolete card.
    # Always verify them against this head rather than silently blocking LGTM.
    # (doc 프로필은 위 통합 예산에서 선별된 복구 후보만 재부착하고, 같은 카드 재개에서 탈락한
    # 기존 pending_verify 행은 superseded로 정리해 verify 집합이 예산을 넘지 않게 한다 — F5)
    if is_doc:
        for rpf in doc_recoverable_rows:
            if (int(rpf["card_id"]) == int(card["id"])
                    and int(rpf["id"]) not in selected_rec_ids
                    and str(rpf["fp"]) not in selected_fps):
                db.set_finding_status(c, rpf["id"], "superseded")
    else:
        for pf in db.recoverable_pending_findings(c, card):
            db.reattach_finding(c, pf["id"], card["id"], "pending_verify")
    to_verify = len(db.findings_for_card(c, card["id"], status="pending_verify"))
    # MF-1 + R2-SF-1: persist full diff hashes for M9 sticky, but only mark files actually included in packed `diff` as reviewed
    packed_hashes = prdiff.file_diff_hashes(diff or "")
    reviewed_subset = {p: legacy_current_hashes[p] for p in packed_hashes if p in legacy_current_hashes}
    db.record_legacy_file_hashes(
        c, repo, pr, head, legacy_current_hashes,
        mark_reviewed=not doc_skipped_llm,
        reviewed_subset=reviewed_subset,
    )

    if is_doc:
        # F1 + M8 + M9 + S4: reviewer는 doc_reminder_plan만 기록한다(실제 DRYRUN 게시 대기
        # doc_reminder_ready는 commenter가 DRYRUN 완료 후에만 발급).
        open_blk_now = db.open_my_blocking_findings(c, repo, pr)
        is_new_commit_doc = bool(doc_slot_ctx and doc_slot_ctx.get("is_new_commit"))
        pending = db.pending_decision_findings(c, repo, pr)
        if is_new_commit_doc and open_blk_now:
            meta["doc_reminder_plan"] = {
                "head": head,
                "fps": [r["fp"] for r in open_blk_now],
                "count": len(open_blk_now),
            }
        else:
            meta.pop("doc_reminder_plan", None)
        meta.pop("doc_reminder", None)
        meta.pop("doc_reminder_ready", None)
        meta.pop("force_post", None)
        _save_payload(c, card["id"], meta)
        if to_verify:
            db.set_status_if_active(c, card["id"], "verifying")
            db.log_event(c, "review_findings", card["key"],
                         {"count": to_verify, "unresolved": len(open_blk_now),
                          "pending_decisions": len(pending), "engine": engine})
        elif meta.get("doc_reminder_plan"):
            db.set_status_if_active(c, card["id"], "commenting")
        elif (open_blk_now or db.open_foreign_blocking_findings_count(c, repo, pr)
              or pending or db.in_flight_blocking_count(c, repo, pr, exclude_card_id=card["id"])):
            db.set_status_if_active(c, card["id"], "commented")
            db.log_event(c, "review_open_findings_block_lgtm", card["key"],
                         {"count": len(open_blk_now) + db.open_foreign_blocking_findings_count(c, repo, pr)
                          + db.in_flight_blocking_count(c, repo, pr, exclude_card_id=card["id"])})
        else:
            db.set_status_if_active(c, card["id"], policy["no_finding_terminal"])
            db.log_event(c, "review_lgtm", card["key"], {"engine": engine})
        return

    # UNIQUE(repo, pr, fp) keeps a repeated finding on its original row. Closure
    # marks it unresolved; attach that row to this attempt so it is not lost.
    #
    # 단, 이번 라운드에 실제로 다시 판정한 것만 끌어온다. 코드도 안 바뀌고 작성자
    # 말도 없어 건너뛴 지적을 매번 다시 올리면, 같은 말을 8번 반복하는 원래 증상이
    # 그대로 남는다(#10066). 건너뛴 지적은 제 카드에 unresolved 로 남아 있다가
    # 다음에 뭔가 달라지면 그때 다시 나간다.
    all_unresolved = db.unresolved_findings(c, repo, pr)
    unresolved = [pf for pf in all_unresolved if pf["fp"] in judged]
    quiet = len(all_unresolved) - len(unresolved)
    if quiet:
        db.log_event(c, "review_unresolved_quiet", card["key"], {"count": quiet})
    for pf in unresolved:
        if pf["comment_id"] == "exists":
            # M1: foreign 지적은 내 리마인드 묶음(confirmed)에 싣지 않는다 — 상태만 유지해 따라오게 한다.
            db.reattach_finding(c, pf["id"], card["id"], pf["status"])
        else:
            db.reattach_finding(c, pf["id"], card["id"], "confirmed")
    reminding_unresolved = [pf for pf in unresolved if pf["comment_id"] != "exists"]
    pending = db.pending_decision_findings(c, repo, pr)
    for pf in pending:
        db.reattach_finding(c, pf["id"], card["id"], pf["status"])
    if reminding_unresolved or repeat_finding:
        meta["force_post"] = True
        meta["intro"] = "지난 리뷰의 아래 지적이 아직 반영되지 않은 것 같아 다시 확인 부탁드립니다."
        _save_payload(c, card["id"], meta)
    if unresolved:
        db.log_event(c, "review_prior_unresolved", card["key"],
                     {"count": len(unresolved), "engine": engine})

    # 리마인드 대상과 LGTM 차단 대상은 다르다. 쿨다운으로 말을 아끼는 것과 "문제가
    # 없다" 고 선언하는 것은 별개인데, 한 변수로 둬서 조용히 넘어간 미해결 지적이
    # 있어도 카드가 lgtm 으로 갔다(셀프 리뷰 지적).
    if to_verify:
        db.set_status_if_active(c, card["id"], "verifying")
        db.log_event(c, "review_findings", card["key"],
                     {"count": to_verify, "unresolved": len(unresolved),
                      "pending_decisions": len(pending), "engine": engine})
    elif all_unresolved:
        db.set_status_if_active(c, card["id"], "commenting")
    elif db.open_findings_count(c, repo, pr):
        # 재판정을 건너뛴 지적이 posted 로 남아 있다 — 조용히 두되 LGTM 은 막는다
        db.set_status_if_active(c, card["id"], "commented")
        db.log_event(c, "review_open_findings_block_lgtm", card["key"],
                     {"count": db.open_findings_count(c, repo, pr)})
    elif meta.get("pathway_audit_invalid"):
        db.set_status_if_active(c, card["id"], "commented")
    elif pending:
        db.set_status_if_active(c, card["id"], "commented")
        db.log_event(c, "review_author_decision_pending", card["key"],
                     {"count": len(pending)})
    else:
        terminal = policy["no_finding_terminal"]
        db.set_status_if_active(c, card["id"], terminal)
        event_type = "review_doc_no_findings" if is_doc else "review_lgtm"
        db.log_event(c, event_type, card["key"],
                     {"summary": result.get("summary"), "engine": engine, "terminal": terminal})
