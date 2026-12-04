"""prcommenter: 검증된 finding들을 PR당 1개 묶음 댓글로 게시.

Ethan 봇 스타일 — 이모지/severity 데코 없이, 시니어 동료의 대화체 평문으로
번호 매긴 지적을 묶어서 한 댓글에. finding별 마커를 댓글 안에 심어 멱등성/closure
추적은 유지. dry_run_comments면 렌더+기록만(미게시).
"""
import json
import os
import re
from urllib.parse import quote

from . import db, feedback, ghclient, guidelines, profiles, review_store, reviewer
from .config import CFG

BOT_PREFIX = "🤖 "
FEEDBACK_SENTINEL = "리뷰가 도움이 되었나요?"
FEEDBACK_SCHEMA_PREFIX = "<!-- hermes:feedback-schema "
LARGE_PR_NOTICE_MARKER = "<!-- hermes:large-pr-notice -->"
CIRCUIT_BREAKER_MARKER = "<!-- hermes:circuit-breaker -->"
_BLOCKING_LABELS = {"blocking": "[차단]", "non_blocking": "[비차단]", "nit": "[nit]"}


def _feedback_schema_marker(reviewer_login: str = "") -> str:
    """Machine-readable opt-in feedback schema attached ONLY to blocking review comments.

    Contains pure schema metadata (no imperative instructions) so opting-in author agents
    know the exact hidden reply tag format without any prompt-injection risk or UI noise.
    """
    rev = (reviewer_login or "").strip()
    rev_attr = f' reviewer="{rev}"' if rev else ""
    return (
        f'<!-- hermes:feedback-schema{rev_attr} verdicts="effective|excessive" '
        f"tag='<!-- lookout:fb{rev_attr} rule=\"<rule>\" verdict=\"effective|excessive\" reason=\"...\" -->' -->"
    )


def _feedback_footer(subject: str) -> str:
    reasons = "오탐 / 맥락 부족 / 영향 과장 / 중복 / 톤" if subject == "코드" else "사실 오류 / 맥락 부족 / 불명확 / 중복 / 톤"
    return "\n".join([
        "---",
        f"이 {subject} 리뷰가 도움이 되었나요? 이 댓글에 👍 / 👎 반응을 남겨주세요.",
        f"도움이 안 됐다면 가능할 때 짧게 이유를 남겨주세요: {reasons}",
    ])


def _review_subject(policy: dict) -> str:
    return "문서" if policy.get("profile_type") == "doc" else "코드"


def _feedback_subject(policy: dict, posted_bodies) -> str:
    if any(FEEDBACK_SENTINEL in b for b in posted_bodies):
        return ""
    return _review_subject(policy)


def _marker(fp: str) -> str:
    return f"<!-- hermes:fp={fp} -->"


def _exclude_self(logins: list[str], self_login: str = "") -> list[str]:
    me = (self_login or "").strip().lstrip("@").lower()
    if not me:
        return logins
    return [login for login in logins if login.lower() != me]


def _resolve_mention_targets(repo: str, pr: int, meta: dict, *, fetch: bool) -> list[str]:
    """PR assignee가 지정돼 있으면 작성자 대신 assignee를 멘션한다.

    게시 직전 최신 PR assignees를 우선 확인하고, 조회 실패 시 저장된 assignees로 폴백한다.
    봇 계정(my_login) 자신이 assignee에 들어 있으면 셀프 멘션을 막기 위해 제외하고,
    남는 담당자가 없으면 원작성자(author)로 폴백한다.
    """
    author = meta.get("author", "")
    assignees = ghclient.normalize_logins(meta.get("assignees"))
    me = ""
    if fetch:
        me = ghclient.my_login()
        try:
            info = ghclient.pr_view(repo, pr)
        except ghclient.GhError:
            info = None
        if isinstance(info, dict):
            assignees = ghclient.pr_assignees(info)
            author = (info.get("author") or {}).get("login") or author
    targets = _exclude_self(assignees, me)
    if targets:
        return targets
    return _exclude_self(ghclient.normalize_logins(author), me)


def _mention_prefix(target) -> str:
    mentions = ghclient.normalize_logins(target)
    return (" ".join(f"@{login}" for login in mentions) + " ") if mentions else ""


def _intro(target, n: int, mention: bool, custom: str = "", subject: str = "코드") -> str:
    who = _mention_prefix(target) if mention else ""
    custom = (custom or "").strip()
    if custom:  # LLM이 PR마다 쓴 인트로 사용
        return who + custom
    # fallback (LLM 인트로 없을 때)
    if n == 1:
        return f"{who}{subject} 확인하다가 아래 한 가지는 머지 전에 한 번 더 보면 좋을 것 같아 코멘트 남깁니다."
    return f"{who}{subject} 확인하다가 아래 {n}가지는 머지 전에 한 번 더 보완하면 좋아 보여 코멘트 남깁니다."


def _lang(path: str) -> str:
    p = (path or "").lower()
    if p.endswith((".ts", ".tsx")):
        return "ts"
    if p.endswith((".js", ".jsx")):
        return "js"
    if p.endswith((".yml", ".yaml")):
        return "yaml"
    if p.endswith(".py"):
        return "python"
    if p.endswith(".json"):
        return "json"
    return ""


def _finding_label(f, detail: dict | None = None) -> str:
    try:
        bl = f["blocking_level"]
    except (KeyError, IndexError, TypeError):
        bl = None
    bl_s = str(bl or "").strip()
    if bl_s == "non_blocking" and isinstance(detail, dict) and detail.get("demoted_from") == "blocking":
        return "[비차단 · 검증된 결함]"
    return _BLOCKING_LABELS.get(bl_s, "")


def _block(idx: int, f, numbered: bool) -> str:
    detail = json.loads(f["body"]) if f["body"] else {}
    loc = f"`{f['file']}`" + (f":{f['line']}" if f["line"] else "")
    title = (f["title"] or "").strip()
    label = _finding_label(f, detail)
    prefix = f"{label} " if label else ""
    parts = []
    if title:  # 제목 있을 때만 — 빈 제목으로 '****' 깨지는 것 방지
        parts += [(f"{idx}. " if numbered else "") + f"**{prefix}{title}**", ""]
    elif numbered:
        parts += [f"**{idx}. {label}**" if label else f"**{idx}.**", ""]
    elif label:
        parts += [f"**{label}**", ""]
    parts += ["**문제**", (detail.get("problem", "") or "").strip()]
    ev = (detail.get("evidence") or "").strip()
    if ev:
        # 위치를 코드블록 바로 위 캡션으로 붙여 코드와 연결
        parts += ["", loc, f"```{_lang(f['file'])}", ev, "```"]
    else:
        parts += ["", loc]
    fix = (detail.get("fix") or "").strip()
    if fix:
        parts += ["", "**제안**", fix]
    exit_c = (detail.get("exit_criteria") or "").strip()
    if exit_c:
        parts += ["", "**종료 조건**", exit_c]
    # S-3: expose R6b demote provenance so authors distinguish verified defects from open questions
    if detail.get("demoted_from") == "blocking" and detail.get("demote_reason"):
        dcat = detail.get("demote_category") or "verified"
        dev = detail.get("demote_evidence") or ""
        ev_s = f" (`{dev}`)" if dev else ""
        parts += ["", f"> 검증 강등 근거 (`{dcat}`{ev_s}): {str(detail['demote_reason']).strip()}"]
    impact = (detail.get("impact") or "").strip()
    if impact:
        parts += ["", "**영향**", impact]
    decision = (detail.get("required_decision") or "").strip()
    if decision:
        parts += ["", "**결정 필요**", decision]
    parts += ["", _marker(f["fp"])]
    return "\n".join(parts)


def render_bundle(target, findings, mention: bool = True, intro: str = "",
                  subject: str = "코드", feedback_subject: str = "",
                  large_pr_notice: str = "",
                  circuit_breaker_banner: str = "") -> str:
    numbered = len(findings) > 1  # 단일이면 번호 생략 (인트로가 이미 '한 가지')
    blocks = [BOT_PREFIX + _intro(target, len(findings), mention, intro, subject), ""]
    if circuit_breaker_banner:
        blocks.append(circuit_breaker_banner)
        blocks.append("")
    if large_pr_notice:
        blocks.append(large_pr_notice)
        blocks.append("")
    for i, f in enumerate(findings, 1):
        blocks.append(_block(i, f, numbered))
        blocks.append("")
    if feedback_subject:
        blocks.append(_feedback_footer(feedback_subject))
    return "\n".join(blocks).rstrip()


def _hybrid_circuit_breaker_banner(meta: dict, fresh_blocking_files: set[str] | None = None) -> str:
    # S-2: intersect candidate circuit-breaker files with actually posted blocking files
    cb_files = meta.get("circuit_breaker_files") or []
    if fresh_blocking_files is not None:
        cb_files = [p for p in cb_files if p in fresh_blocking_files]
    if not cb_files:
        return ""
    gpolicy = guidelines.load_policy()
    msg = gpolicy["comment_intros"]["circuit_breaker"]
    files_md = ", ".join(f"`{p}`" for p in cb_files[:10])
    return f"> ⚠️ {msg}\n> - 반복 차단 파일: {files_md}\n{CIRCUIT_BREAKER_MARKER}"


COVERAGE_STATUS_MARKER = "<!-- hermes:coverage-status -->"


def _details_section(summary: str, items: list[str]) -> str:
    body = "\n".join(items)
    return f"<details>\n<summary>{summary}</summary>\n\n{body}\n\n</details>"


def _hybrid_large_notice(meta: dict, posted_bodies: list[str]) -> str:
    omitted = meta.get("omitted_code_files") or []
    omitted_td = meta.get("omitted_test_doc_files") or []
    first_look = meta.get("first_look_files") or []
    oversize = meta.get("oversize_files") or []
    already_noticed = any(LARGE_PR_NOTICE_MARKER in b for b in posted_bodies)

    if already_noticed:
        # S-5: on follow-up turns, show concise coverage delta when files were drained or still unreviewed
        if not (omitted or first_look):
            return ""
        lines = ["> **커버리지 현황 업데이트**"]
        if first_look:
            fl_md = ", ".join(f"`{p}`" for p in first_look[:8]) + (
                f" 외 {len(first_look) - 8}개" if len(first_look) > 8 else ""
            )
            lines.append(f"- 이번 턴 첫 검토(소진): {fl_md}")
        if omitted or oversize:
            rem_items = [f"- `{p}`" for p in omitted[:30]]
            if len(omitted) > 30:
                rem_items.append(f"- 외 {len(omitted) - 30}개")
            if oversize:
                rem_items.append(
                    "- 단일 파일 예산 초과(oversize, 운영자 확인 필요): "
                    + ", ".join(f"`{p}`" for p in oversize[:5])
                )
            summary = (
                f"잔여 미검토 프로덕션 파일 ({len(omitted)}개)"
                if omitted
                else f"단일 파일 예산 초과 ({len(oversize)}개)"
            )
            lines.append("")
            lines.append(_details_section(summary, rem_items))
        lines.append(COVERAGE_STATUS_MARKER)
        return "\n".join(lines)

    if not (meta.get("partial_review") or meta.get("hybrid_tier") in ("large", "large_security")):
        return ""
    gpolicy = guidelines.load_policy()
    if omitted:
        detail_items = [f"- `{p}`" for p in omitted[:30]]
        if len(omitted) > 30:
            detail_items.append(f"- 외 {len(omitted) - 30}개")
        if oversize:
            detail_items.append(
                "- 단일 파일 예산 초과(oversize): " + ", ".join(f"`{p}`" for p in oversize[:5])
            )
        if omitted_td:
            detail_items.append(f"- 함께 생략된 테스트·문서 파일: {len(omitted_td)}개")
        summary = f"미검토 파일 목록 ({len(omitted)}개)"
        if omitted_td:
            summary += f" · 생략된 테스트·문서 ({len(omitted_td)}개)"
        return (
            f"> {gpolicy['comment_intros']['large_pr_notice']}\n\n"
            f"{_details_section(summary, detail_items)}\n"
            f"{LARGE_PR_NOTICE_MARKER}"
        )
    if omitted_td:
        td_items = [f"- `{p}`" for p in omitted_td[:30]]
        if len(omitted_td) > 30:
            td_items.append(f"- 외 {len(omitted_td) - 30}개")
        return (
            "> 변경 규모가 커서 가능하면 기능 단위로 분할을 권장합니다. "
            "변경 파일이 많으면 일부 파일이 자동 리뷰 대상에서 제외될 수 있습니다. "
            f"(프로덕션 코드 파일은 전수 검토했고, 테스트·문서 파일 {len(omitted_td)}개는 diff 예산으로 생략했습니다.)\n\n"
            f"{_details_section(f'생략된 테스트·문서 파일 목록 ({len(omitted_td)}개)', td_items)}\n"
            f"{LARGE_PR_NOTICE_MARKER}"
        )
    return (
        "> 변경 규모가 커서 가능하면 기능 단위로 분할을 권장합니다. "
        "변경 파일이 많으면 일부 파일이 자동 리뷰 대상에서 제외될 수 있습니다. "
        f"(이번 턴에서는 코드 파일 전수 검토를 완료했습니다.)\n{LARGE_PR_NOTICE_MARKER}"
    )


_LINE_RANGE_RE = re.compile(r"L?(\d+)(?:\s*[-–~]\s*L?(\d+))?")
_AMBIGUOUS_NAMES = {"index.ts", "index.tsx", "index.js", "index.jsx", "index.py", "route.ts", "page.tsx", "layout.tsx", "__init__.py"}


def _short_display_path(path: str) -> str:
    p = (path or "").strip()
    if not p:
        return ""
    base = os.path.basename(p)
    if base.lower() in _AMBIGUOUS_NAMES and "/" in p:
        parts = [x for x in p.split("/") if x]
        return "/".join(parts[-2:])
    return base


def _github_loc_link(repo: str, head_sha: str, file_path: str, line: str) -> str:
    p = (file_path or "").strip().lstrip("/")
    ln = str(line or "").strip()
    disp_file = _short_display_path(p) or p
    disp = f"{disp_file}:{ln}" if ln else disp_file
    if not (repo and head_sha and p):
        return f"`{p}`" + (f":{ln}" if ln else "")
    anchor = ""
    if ln:
        m = _LINE_RANGE_RE.search(ln)
        if m:
            start, end = m.group(1), m.group(2)
            anchor = f"#L{start}-L{end}" if end else f"#L{start}"
    url = f"https://github.com/{repo}/blob/{head_sha}/{quote(p, safe='/')}{anchor}"
    return f"[`{disp}`]({url})"


def _one_line(text: str, limit: int = 240) -> str:
    s = " ".join((text or "").split())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _first_paragraph_summary(text: str, limit: int = 260) -> str:
    """Take only the leading summary paragraph (before sub-bullets) so 1-line items don't cut mid-bullet."""
    raw = (text or "").strip()
    if not raw:
        return ""
    first_para = raw.split("\n", 1)[0].strip()
    if not first_para:
        first_para = raw
    return _one_line(first_para, limit=limit)


def _is_blocking_row(f) -> bool:
    try:
        bl = f["blocking_level"]
    except (KeyError, IndexError, TypeError):
        bl = None
    return bl in (None, "", "blocking")


def _hybrid_intro_line(
    target,
    head_sha: str,
    fresh: list,
    *,
    mention: bool,
    force: bool,
    has_blocking: bool,
    lgtm_ready: bool,
    partial_review: bool,
) -> str:
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    if not fresh:
        if partial_review:
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위에서는 차단 결함이 없으나, 미검토 프로덕션 파일이 남아 승인을 보류합니다."
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지를 막는 차단 결함은 확인되지 않았습니다. PR 규모 관련 안내만 남깁니다."
    all_reminding = force and not any(f["comment_id"] in (None, "", "exists") for f in fresh)
    if all_reminding and has_blocking:
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 이전 라운드의 미해결 차단 항목을 다시 확인해 주세요."
    if has_blocking:
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지 전 확인·수정이 필요한 차단 항목을 정리했습니다."
    if lgtm_ready:
        return f"{BOT_PREFIX}{who}{sha_s}기준 LGTM with comments — 머지를 막는 차단 결함은 없고, 참고용 비차단 의견만 남깁니다."
    return f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위의 비차단 참고 사항을 남깁니다. (잔여 차단 조건 해소 전까지 승인을 보류합니다.)"


def _hybrid_blocking_item(idx: int, f, repo: str, head_sha: str, *, numbered: bool, reminding: bool) -> str:
    detail = json.loads(f["body"]) if f["body"] else {}
    label = _finding_label(f, detail) or "[차단]"
    title = (f["title"] or "").strip() or "차단 지적"
    loc_link = _github_loc_link(repo, head_sha, f["file"], f["line"])
    prev_cid = str(f["comment_id"] or "").strip() if "comment_id" in f.keys() else ""
    if reminding and prev_cid.startswith("https://"):
        loc_part = f"([이전 지적]({prev_cid}) · {loc_link})"
    else:
        loc_part = f"({loc_link})"
    prefix = f"{idx}. " if numbered else "- "
    lines = [f"{prefix}**{label} {title}** {loc_part}"]
    problem = _first_paragraph_summary(detail.get("problem", ""), limit=320)
    if problem:
        prob_key = "미해결 사유" if (reminding and prev_cid.startswith("https://")) else "문제"
        lines.append(f"   - **{prob_key}**: {problem}")
    fix = _one_line(detail.get("fix", ""), limit=260)
    exit_c = _one_line(detail.get("exit_criteria", ""), limit=220)
    if fix and fix != exit_c and not (reminding and prev_cid.startswith("https://")):
        lines.append(f"   - **제안**: {fix}")
    if exit_c:
        lines.append(f"   - **종료 조건**: {exit_c}")
    lines.append(_marker(f["fp"]))
    return "\n".join(lines)


def _hybrid_non_blocking_item(f, repo: str, head_sha: str) -> str:
    detail = json.loads(f["body"]) if f["body"] else {}
    label = _finding_label(f, detail) or "[비차단]"
    title = (f["title"] or "").strip() or "참고 사항"
    loc_link = _github_loc_link(repo, head_sha, f["file"], f["line"])
    summary = _first_paragraph_summary(detail.get("problem") or detail.get("fix") or "", limit=260)
    demote_note = ""
    if detail.get("demoted_from") == "blocking" and detail.get("demote_reason"):
        dcat = detail.get("demote_category") or "verified"
        dev = detail.get("demote_evidence") or ""
        ev_s = f", `{dev}`" if dev else ""
        demote_note = f" *(강등 근거: `{dcat}`{ev_s} — {_one_line(str(detail['demote_reason']), limit=140)})*"
    body = f": {summary}" if summary else ""
    return f"- **{label} {title}** ({loc_link}){body}{demote_note}\n{_marker(f['fp'])}"


def render_hybrid_bundle(
    target,
    findings,
    *,
    repo: str,
    head_sha: str,
    meta: dict,
    mention: bool = True,
    force: bool = False,
    lgtm_ready: bool = False,
    feedback_subject: str = "",
    large_pr_notice: str = "",
    circuit_breaker_banner: str = "",
    reviewer_login: str = "",
) -> str:
    """Clean pio-aligned hybrid comment format: 🤖 prefix, SHA permalinks, compact non-blocking, 1-line unverified note."""
    blocking_rows = [f for f in findings if _is_blocking_row(f)]
    non_blocking_rows = [f for f in findings if not _is_blocking_row(f)]
    has_blocking = bool(blocking_rows)

    blocks = [
        _hybrid_intro_line(
            target, head_sha, findings,
            mention=mention, force=force, has_blocking=has_blocking,
            lgtm_ready=lgtm_ready, partial_review=bool(meta.get("partial_review")),
        ),
        "",
    ]
    if circuit_breaker_banner:
        blocks += [circuit_breaker_banner, ""]
    if large_pr_notice:
        blocks += [large_pr_notice, ""]

    if blocking_rows:
        numbered = len(blocking_rows) > 1
        for i, f in enumerate(blocking_rows, 1):
            reminding = force and (("comment_id" in f.keys()) and f["comment_id"] not in (None, "", "exists"))
            blocks.append(_hybrid_blocking_item(i, f, repo, head_sha, numbered=numbered, reminding=reminding))
            blocks.append("")

    if non_blocking_rows:
        if blocking_rows:
            blocks += ["아래는 비차단 참고 사항입니다.", ""]
        for f in non_blocking_rows:
            blocks.append(_hybrid_non_blocking_item(f, repo, head_sha))
        blocks.append("")

    omitted_prod = len(meta.get("omitted_code_files") or [])
    omitted_td = len(meta.get("omitted_test_doc_files") or [])
    if omitted_prod:
        limit_line = f"정적 코드 검토 기준이며 미검토 프로덕션 {omitted_prod}개 파일과 테스트·실기기 실행은 미검증입니다."
    elif omitted_td:
        limit_line = f"정적 코드 검토 기준이며 생략된 테스트·문서 {omitted_td}개 파일과 테스트·실기기 실행은 미검증입니다."
    else:
        limit_line = "정적 코드 검토 기준이며 테스트·실기기 실행은 미검증입니다."
    blocks.append(limit_line)

    # Hidden opt-in feedback schema ONLY on comments containing blocking findings (never LGTM / non-blocking-only).
    if has_blocking:
        blocks.append(_feedback_schema_marker(reviewer_login))
    return "\n".join(blocks).rstrip()


def _hybrid_intro(fresh: list, *, force: bool, has_blocking: bool) -> str:
    gpolicy = guidelines.load_policy()
    intros = gpolicy["comment_intros"]
    if not fresh:
        return "머지를 막는 차단 결함은 확인되지 않았습니다. PR 규모 관련 안내만 남깁니다."
    if force and not any(f["comment_id"] in (None, "", "exists") for f in fresh):
        return intros["reminder"]
    if has_blocking:
        return intros["blocking"]
    return intros["non_blocking_only"]


def _hybrid_terminal(c, card, repo_policy: dict, *, blocking_posted: bool, pr_info: dict | None = None):
    """Unified commenter terminal transition for hybrid cards (M1, S9, S13)."""
    repo, pr = card["repo"], card["pr_number"]
    refreshed = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    meta = json.loads(refreshed["payload"] or "{}") if refreshed and refreshed["payload"] else {}
    att = c.execute(
        "SELECT seq, head_sha, tier, policy_version, guidelines_hash, file_diff_hashes, included_file_hashes, manifest_path "
        "FROM review_attempts WHERE attempt_id=?",
        (card["key"],),
    ).fetchone()
    hashes = json.loads(att["file_diff_hashes"] or "{}") if att and att["file_diff_hashes"] else {}
    inc_hashes = json.loads(att["included_file_hashes"] or "{}") if att and att["included_file_hashes"] else {}
    mpath = att["manifest_path"] if att and att["manifest_path"] else ""
    seq = att["seq"] if att else meta.get("hybrid_attempt_seq")
    if seq:
        # S13: finalize manifest.json LAST (after comment-draft.md is written)
        manifest_payload = {
            "attempt_id": card["key"],
            "head_sha": (att["head_sha"] if att else card["head_sha"]) or "",
            "tier": (att["tier"] if att else meta.get("hybrid_tier")) or "",
            "policy_version": (att["policy_version"] if att else 1) or 1,
            "guidelines_hash": (att["guidelines_hash"] if att else "") or "",
            "file_diff_hashes": hashes,
            "included_files": sorted(inc_hashes.keys()),
            "pending_before": list(meta.get("pending_before") or []),
            "pending_after": list(meta.get("omitted_code_files") or []),
            "oversize_files": list(meta.get("oversize_files") or []),
            "status": "completed",
            "blocking_posted": bool(blocking_posted),
        }
        if meta.get("hybrid_synthesis_counts"):
            manifest_payload["counts"] = meta["hybrid_synthesis_counts"]
        mpath = review_store.finalize_turn_manifest(repo, pr, int(seq), manifest_payload)

    db.complete_attempt(
        c, card["key"], file_diff_hashes=hashes, included_file_hashes=inc_hashes,
        merge_coverage=not bool(meta.get("skip_new_exploration")),
        blocking_posted=blocking_posted,
        manifest_path=mpath or "", status="completed",
    )
    review_store.project_state_md(c, repo, pr)

    # S9: check if PR head moved while this card was in flight -> stale_head blocks LGTM
    stale_head = False
    info = pr_info
    if info is None:
        try:
            info = ghclient.pr_view(repo, pr)
        except ghclient.GhError:
            info = None
    cur_head = (info or {}).get("headRefOid") or ""
    if cur_head and cur_head != refreshed["head_sha"]:
        stale_head = True

    blockers = db.lgtm_blockers(c, refreshed, stale_head=stale_head)
    if not blockers:
        terminal = repo_policy["no_finding_terminal"]
        db.set_status(c, card["id"], terminal)
        db.log_event(c, "comment_lgtm_with_comments", card["key"], {"terminal": terminal})
    else:
        db.set_status(c, card["id"], "commented")
        if stale_head:
            db.log_event(c, "comment_stale_head_blocked_lgtm", card["key"], {"blockers": blockers})


def process(c, card):
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    intro = meta.get("intro", "")
    force = bool(meta.get("force_post"))  # 미해결 리마인드 — 기존 댓글 있어도 다시 게시
    # A PR author can reply after review/verify but before this irreversible post.
    # Re-check only findings that have already been posted and can therefore have
    # a linked reply.
    reviewer.refresh_author_decisions(c, card)
    # 예전엔 보류가 하나라도 있으면 묶음 전체를 잡았다. 그러면 작성자 답변을
    # 기다리는 지적 하나가 무관한 신규 지적까지 묶어 세운다 — #10066 재현에서
    # prod 회귀와 신규 결함이 매 패스 그렇게 묶여 못 나갔다. 과잉 재제기를 고쳤더니
    # 이번엔 진짜 지적이 안 나가는 상태가 됐다. 보류는 그 지적만 빼고 나머지는 낸다.
    held = db.pending_decision_findings(c, repo, pr)
    if held:
        db.log_event(c, "comment_held_author_decision", card["key"],
                     {"held": [f["fp"] for f in held]})

    postable = db.postable_findings_for_card(c, card["id"])
    comment_policy = policy.get("comment_policy", "global")
    effective_dry_run = bool(CFG["dry_run_comments"]) or comment_policy == "dry_run"
    silent = comment_policy == "silent"

    posted_bodies = []
    already = False
    if not silent:
        existing = ghclient.list_review_comments(repo, pr)
        posted_bodies = [com["body"] for com in existing if com.get("body")]
        already = any("hermes:fp" in b for b in posted_bodies)

    # force면 마커 중복 무시하고 전부 게시, 아니면 아직 안 올라간 것만.
    #
    # 다만 **남이 올려 우리가 받아만 둔 지적**(comment_id='exists')은 force 여도
    # 제외한다. 리마인드는 "내가 올린 지적이 아직 안 고쳐졌다" 고 다시 말하는
    # 장치인데, 남의 지적까지 태우면 내 이름으로 그 사람 지적을 전문 재게시하게
    # 된다. 같은 PR 에 인스턴스가 여러 대 붙어 있어서(#10066 은 4대) 양쪽이 서로의
    # 지적을 번갈아 재촉하는 모양이 된다.
    #
    # 이 조합은 2회차 리뷰에서만 나타난다 — 1회차엔 남의 지적을 그 자리에서
    # exists 로 받고 끝나지만(force=false), 그다음 리뷰에서 closure 가 그걸
    # unresolved 로 판정하면 force 가 켜지고 마커 검사를 통째로 건너뛴다.
    #
    # force 가 마커 검사를 건너뛰어도 되는 건 **내가 전에 올린** 지적뿐이다. 이번
    # 리뷰에서 처음 나온 지적(comment_id 없음)은 force 여도 마커를 본다 — 남이 이미
    # 올린 것이면 받아만 둔다. 안 그러면 리마인드 묶음에 실려 남의 지적이 "지난
    # 리뷰의 아래 지적" 이라는 문구와 함께 내 이름으로 나간다(#10066: breadceo 가
    # 2분 전에 올린 지적을 그대로 재게시했다).
    fresh = []
    for f in postable:
        reminding = force and f["comment_id"] not in (None, "", "exists")
        if not reminding and any(
                feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            db.set_finding_status(c, f["id"], "posted", comment_id="exists")
        else:
            fresh.append(f)

    # F5 + S5: large PR split notice emitted once per PR via dedicated marker
    large_notice = _hybrid_large_notice(meta, posted_bodies) if hybrid else ""

    if not fresh and not large_notice:
        # 조용히 끝내면 "댓글 없이 댓글완료"로 남아 원인을 못 찾는다.
        db.log_event(c, "comment_nothing_to_post", card["key"],
                     {"force": force, "postable": len(postable),
                      "held_author_decision": len(held),
                      "card_findings": len(db.findings_for_card(c, card["id"]))})
        if hybrid:
            _hybrid_terminal(c, card, policy, blocking_posted=False)
        else:
            db.set_status(c, card["id"], "commented")
        return

    if force:  # 1회성 플래그 — 게시할 게 확정된 뒤에만 소진
        meta.pop("force_post", None)
        c.execute("UPDATE cards SET payload=? WHERE id=?",
                  (json.dumps(meta, ensure_ascii=False), card["id"]))

    # "지난 리뷰의 아래 지적…" 은 묶음 전부가 내가 전에 올린 것일 때만 참이다.
    # 처음 올리는 지적이 섞이면 기본 인트로로 낸다.
    if force and any(f["comment_id"] in (None, "", "exists") for f in fresh):
        intro = ""
    fresh_blocking_rows = [f for f in fresh if _is_blocking_row(f)]
    has_blocking = bool(fresh_blocking_rows)
    fresh_blocking_files = {f["file"] for f in fresh_blocking_rows if f["file"]}

    cb_banner = (
        _hybrid_circuit_breaker_banner(meta, fresh_blocking_files=fresh_blocking_files)
        if (hybrid and has_blocking) else ""
    )
    subject = _review_subject(policy)
    mention = (bool(fresh) if hybrid else False) or force or (not already)
    targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent)
    if hybrid:
        lgtm_ready = (not has_blocking) and (not db.lgtm_blockers(c, card))
        rev_login = ""
        if has_blocking and not silent:
            try:
                rev_login = ghclient.my_login() or ""
            except Exception:  # noqa: BLE001
                rev_login = ""
        body = render_hybrid_bundle(
            targets, fresh,
            repo=repo, head_sha=card["head_sha"] or "", meta=meta,
            mention=mention, force=force, lgtm_ready=lgtm_ready,
            feedback_subject=_feedback_subject(policy, posted_bodies),
            large_pr_notice=large_notice,
            circuit_breaker_banner=cb_banner,
            reviewer_login=rev_login,
        )
    else:
        body = render_bundle(targets, fresh, mention=mention, intro=intro,
                             subject=subject,
                             feedback_subject=_feedback_subject(policy, posted_bodies),
                             large_pr_notice=large_notice,
                             circuit_breaker_banner=cb_banner)
    if hybrid and meta.get("hybrid_attempt_seq"):
        review_store.write_turn_text(repo, pr, int(meta["hybrid_attempt_seq"]), "comment-draft.md", body + "\n")
    fps = [f["fp"] for f in fresh]
    actually_posted = False
    pr_info = None
    pr_open = True
    stale_head_now = False
    if hybrid and lgtm_ready and not force:
        try:
            pr_info = ghclient.pr_view(repo, pr)
            if isinstance(pr_info, dict):
                if pr_info.get("state") and pr_info.get("state") != "OPEN":
                    pr_open = False
                cur_h = pr_info.get("headRefOid") or ""
                if cur_h and cur_h != (card["head_sha"] or ""):
                    stale_head_now = True
        except ghclient.GhError:
            pr_info = None

    # 비차단만 있는 LGTM with comments 카드가 리뷰 도중 새 커밋/머지로 stale 된 경우:
    # 댓글도 승인도 없는 유령 'commented' 카드를 남기지 않고 attempt를 마감 + archive + 새 커밋 카드 생성 (M4).
    if hybrid and lgtm_ready and not force and (not pr_open or stale_head_now):
        att = c.execute(
            "SELECT seq, head_sha, tier, policy_version, guidelines_hash, file_diff_hashes, included_file_hashes, manifest_path "
            "FROM review_attempts WHERE attempt_id=?",
            (card["key"],),
        ).fetchone()
        hashes = json.loads(att["file_diff_hashes"] or "{}") if att and att["file_diff_hashes"] else {}
        inc_hashes = json.loads(att["included_file_hashes"] or "{}") if att and att["included_file_hashes"] else {}
        mpath = (att["manifest_path"] if att else "") or ""
        seq = att["seq"] if att else meta.get("hybrid_attempt_seq")
        if seq:
            mpath = review_store.finalize_turn_manifest(repo, pr, int(seq), {
                "attempt_id": card["key"],
                "head_sha": (att["head_sha"] if att else card["head_sha"]) or "",
                "tier": (att["tier"] if att else meta.get("hybrid_tier")) or "",
                "policy_version": (att["policy_version"] if att else 1) or 1,
                "guidelines_hash": (att["guidelines_hash"] if att else "") or "",
                "file_diff_hashes": hashes,
                "included_files": sorted(inc_hashes.keys()),
                "pending_before": list(meta.get("pending_before") or []),
                "pending_after": list(meta.get("omitted_code_files") or []),
                "oversize_files": list(meta.get("oversize_files") or []),
                "status": "partial_failed",
                "blocking_posted": False,
            })
        db.complete_attempt(
            c, card["key"], file_diff_hashes=hashes, included_file_hashes=inc_hashes,
            merge_coverage=False, blocking_posted=False,
            manifest_path=mpath or "", status="partial_failed",
        )
        for f in fresh:
            db.set_finding_status(c, f["id"], "superseded", comment_id="SUPERSEDED")
        db.set_status(c, card["id"], "archived")
        review_store.project_state_md(c, repo, pr)
        db.log_event(
            c,
            "comment_stale_head_superseded" if stale_head_now else "comment_pr_closed_skipped",
            card["key"],
            {"head": card["head_sha"], "new_head": (pr_info or {}).get("headRefOid") or "",
             "state": (pr_info or {}).get("state") or "", "fps": fps},
        )
        if pr_open and stale_head_now and not (pr_info or {}).get("isDraft"):
            from . import router
            try:
                router.ensure_pr_cards(c, repo, pr, source="comment-superseded")
            except Exception as exc:  # noqa: BLE001 - best-effort replacement card
                db.log_event(c, "comment_superseded_refresh_error", card["key"], {"error": str(exc)[:200]})
        return

    is_own_pr = False
    if hybrid and lgtm_ready and policy.get("approval_allowed"):
        try:
            is_own_pr = bool(meta.get("author")) and meta.get("author") == ghclient.my_login()
        except Exception:  # noqa: BLE001 - best-effort check
            is_own_pr = False
    # H1: dry_run_comments / silent 정책이면 defer하지 않고 정상 경로 사용.
    # 규모 이슈(large_pr_notice)는 비차단이므로 통합 Approve 본문에 함께 언급하기 위해 defer한다.
    defer_to_approve = bool(
        hybrid and lgtm_ready and policy.get("approval_allowed")
        and not is_own_pr and not force
        and not silent and not effective_dry_run
        and (bool(fresh) or bool(large_notice))
    )
    if defer_to_approve:
        # 1번 통합 Approve + M3: defer된 정확한 finding id 집합과 large_pr_notice를 payload에 기록해 approver로 전달한다.
        meta["deferred_finding_ids"] = [int(f["id"]) for f in fresh]
        if large_notice:
            meta["deferred_large_notice"] = large_notice
        else:
            meta.pop("deferred_large_notice", None)
        c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                  (json.dumps(meta, ensure_ascii=False), db.now(), card["id"]))
        db.log_event(c, "comment_deferred_to_approve", card["key"],
                     {"fps": fps, "count": len(fresh), "has_large_notice": bool(large_notice)})
    elif silent:
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id="SILENT")
        db.log_event(c, "comment_silent", card["key"], {"fps": fps, "body": body})
    elif effective_dry_run:
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id="DRYRUN")
        db.log_event(c, "comment_dryrun", card["key"], {"fps": fps, "body": body})
    else:
        out = ghclient.pr_comment(repo, pr, body)
        for f in fresh:
            db.set_finding_status(c, f["id"], "posted", comment_id=out or "posted")
        db.log_event(c, "comment_posted", card["key"], {"fps": fps, "url": out, "body": body})
        actually_posted = True

    if hybrid:
        # S2 + M-1 A-1 + S-B: count toward roundtrip_count only when actually posted (or opt-in dryrun)
        # AND at least one blocking finding is NOT a first-look finding created on THIS head
        # (reminders of an unresolved first-look finding on later heads DO count toward roundtrip_count).
        has_roundtrip_blocking = False
        cur_card_head = card["head_sha"] or ""
        for f in fresh_blocking_rows:
            try:
                fdet = json.loads(f["body"]) if f["body"] else {}
            except ValueError:
                fdet = {}
            is_created_first_look = (
                isinstance(fdet, dict)
                and bool(fdet.get("first_look"))
                and (f["head_sha"] or "") == cur_card_head
            )
            if not is_created_first_look:
                has_roundtrip_blocking = True
                break
        count_for_roundtrip = has_roundtrip_blocking and (
            actually_posted or bool(CFG.get("count_dryrun_roundtrip", False))
        )
        _hybrid_terminal(c, card, policy, blocking_posted=count_for_roundtrip, pr_info=pr_info)
    else:
        db.set_status(c, card["id"], "commented")


def publish_dryrun(c, card) -> bool:
    """Operator override: publish a previously rendered dry-run bundle (hybrid-aware, S3)."""
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    intro = meta.get("intro", "")
    dry = c.execute(
        "SELECT * FROM findings WHERE card_id=? AND comment_id='DRYRUN' ORDER BY id",
        (card["id"],),
    ).fetchall()
    existing = ghclient.list_review_comments(repo, pr)
    posted_bodies = [com["body"] for com in existing if com.get("body")]
    large_notice = _hybrid_large_notice(meta, posted_bodies) if hybrid else ""
    if not dry and not large_notice:
        return False

    already = any("hermes:fp" in b for b in posted_bodies)
    fresh = []
    for f in dry:
        if any(feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            db.set_finding_status(c, f["id"], "posted", comment_id="exists")
        else:
            fresh.append(f)
    if not fresh and not large_notice:
        if not hybrid or card["status"] not in ("lgtm", "archived", "done"):
            db.set_status(c, card["id"], "commented")
        return True

    fresh_blocking_rows = [f for f in fresh if _is_blocking_row(f)]
    has_blocking = bool(fresh_blocking_rows)
    fresh_blocking_files = {f["file"] for f in fresh_blocking_rows if f["file"]}

    # nit-4: match process() semantics — intersect CB files with actually posted blocking files
    cb_banner = (
        _hybrid_circuit_breaker_banner(meta, fresh_blocking_files=fresh_blocking_files)
        if (hybrid and has_blocking) else ""
    )
    subject = _review_subject(policy)
    mention = (bool(fresh) if hybrid else False) or (not already)
    targets = _resolve_mention_targets(repo, pr, meta, fetch=mention)
    if hybrid:
        lgtm_ready = (not has_blocking) and (not db.lgtm_blockers(c, card))
        rev_login = ""
        if has_blocking:
            try:
                rev_login = ghclient.my_login() or ""
            except Exception:  # noqa: BLE001
                rev_login = ""
        body = render_hybrid_bundle(
            targets, fresh,
            repo=repo, head_sha=card["head_sha"] or "", meta=meta,
            mention=mention, force=False, lgtm_ready=lgtm_ready,
            feedback_subject=_feedback_subject(policy, posted_bodies),
            large_pr_notice=large_notice,
            circuit_breaker_banner=cb_banner,
            reviewer_login=rev_login,
        )
    else:
        body = render_bundle(targets, fresh, mention=mention, intro=intro,
                             subject=subject,
                             feedback_subject=_feedback_subject(policy, posted_bodies),
                             large_pr_notice=large_notice,
                             circuit_breaker_banner=cb_banner)
    out = ghclient.pr_comment(repo, pr, body)
    for f in fresh:
        db.set_finding_status(c, f["id"], "posted", comment_id=out or "posted")
    if hybrid and has_blocking:
        # nit-4: exclude creation-turn first_look findings from blocking_posted roundtrip count
        cur_card_head = card["head_sha"] or ""
        has_roundtrip_blocking = False
        for f in fresh_blocking_rows:
            try:
                fdet = json.loads(f["body"]) if f["body"] else {}
            except ValueError:
                fdet = {}
            is_created_first_look = (
                isinstance(fdet, dict)
                and bool(fdet.get("first_look"))
                and (f["head_sha"] or "") == cur_card_head
            )
            if not is_created_first_look:
                has_roundtrip_blocking = True
                break
        if has_roundtrip_blocking:
            c.execute(
                "UPDATE review_attempts SET blocking_posted=1, updated_at=? WHERE attempt_id=?",
                (db.now(), card["key"]),
            )
    db.log_event(c, "comment_dryrun_published", card["key"],
                 {"fps": [f["fp"] for f in fresh], "url": out, "body": body})
    # S3: never downgrade an already-terminal hybrid card (e.g. LGTM with comments or archived)
    if not hybrid or card["status"] not in ("lgtm", "archived", "done"):
        db.set_status(c, card["id"], "commented")
    return True
