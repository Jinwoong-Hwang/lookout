"""prcommenter: 검증된 finding들을 PR당 1개 묶음 댓글로 게시.

Ethan 봇 스타일 — 이모지/severity 데코 없이, 시니어 동료의 대화체 평문으로
번호 매긴 지적을 묶어서 한 댓글에. finding별 마커를 댓글 안에 심어 멱등성/closure
추적은 유지. dry_run_comments면 렌더+기록만(미게시).
"""
import json
import os
import re
import uuid
from urllib.parse import quote

from . import db, feedback, ghclient, guidelines, profiles, review_store, reviewer, settings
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
        f"tag='lookout:fb{rev_attr} rule=\"<rule>\" verdict=\"effective|excessive\" reason=\"...\"' -->"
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


_NO_INFO = object()


def _resolve_mention_targets(repo: str, pr: int, meta: dict, *, fetch: bool, pr_info=_NO_INFO) -> list[str]:
    """PR assignee가 지정돼 있으면 작성자 대신 assignee를 멘션한다.

    게시 직전 최신 PR assignees를 우선 확인하고, 조회 실패 시 저장된 assignees로 폴백한다.
    봇 계정(my_login) 자신이 assignee에 들어 있으면 셀프 멘션을 막기 위해 제외하고,
    남는 담당자가 없으면 원작성자(author)로 폴백한다.

    Astra F2: hybrid 게시는 게시 직전 가드가 본 PR 응답(`pr_info`)을 그대로 넘긴다. 이때는 PR 을
    다시 조회하지 않는다 — 가드와 멘션이 서로 다른 원격 상태를 보는 일을 없앤다(None 이면 저장값 사용).
    """
    author = meta.get("author", "")
    assignees = ghclient.normalize_logins(meta.get("assignees"))
    me = ""
    if fetch:
        me = ghclient.my_login()
        if pr_info is not _NO_INFO:
            info = pr_info
        else:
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


_DOC_CATEGORY_LABELS = {
    "ambiguity": "모호한 정의",
    "missing-contract": "계약 누락",
    "cross-doc-drift": "문서 간 불일치",
    "untestable-requirement": "검증 불가",
    "codegen-blocker": "구현 차단",
    "privacy-risk": "개인정보 위험",
    "rollout-risk": "배포 위험",
}

_DOC_MODE_LABELS = {
    "prd_quality": "PRD 품질",
    "artifact_consistency": "문서 간 정합성",
    "implementation_readiness": "구현 계약 완결성",
    "testability": "검증 가능성",
    "summary_only": "대형 PR 요약",
}

_DOC_REPLY_GUIDE = (
    "반영하지 않을 항목은 번호와 제목을 적고 '의도한 설계' 또는 '후속 처리'와 이유를 답글로 남겨 주세요. "
    "다음 리뷰에 반영됩니다."
)


def _row_field(f, key: str, default=""):
    try:
        val = f[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if val is None else val


def _doc_severity_badge(f) -> tuple[str, str]:
    sev = str(_row_field(f, "severity", "") or "").strip().lower()
    if sev == "blocking":
        return "🔴", "필수 결정"
    return "🟡", "권장 보완"


def _doc_table_cell(text: str, limit: int = 80) -> str:
    s = _sanitize_inline_note(text, limit=limit)
    return s.replace("|", "｜").replace("<", "＜").replace(">", "＞")


def _doc_related_links(detail: dict, *, repo: str, head_sha: str, primary_file: str,
                       allowed_paths: set[str] | None) -> list[str]:
    rel = detail.get("related")
    if not isinstance(rel, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    p_norm = (primary_file or "").strip().lstrip("/")
    for item in rel:
        if not isinstance(item, dict):
            continue
        rf = str(item.get("file") or "").strip().lstrip("/")
        if not rf or rf == p_norm or rf.startswith("<") or rf.startswith("http") or ".." in rf.split("/") or rf in seen:
            continue
        if allowed_paths is not None and rf not in allowed_paths:
            continue
        seen.add(rf)
        rl = str(item.get("line") or "").strip()
        out.append(_github_loc_link(repo, head_sha, rf, rl))
        if len(out) >= 2:
            break
    return out


def _doc_compact_item(
    idx: int,
    f,
    *,
    repo: str,
    head_sha: str,
    allowed_paths: set[str] | None = None,
) -> str:
    try:
        detail = json.loads(f["body"]) if f["body"] else {}
        if not isinstance(detail, dict):
            detail = {}
    except (ValueError, TypeError):
        detail = {}
    emoji, grade = _doc_severity_badge(f)
    cat_key = str(detail.get("category") or "").strip().lower()
    cat_lbl = _DOC_CATEGORY_LABELS.get(cat_key, "")
    tag = f"[{grade} · {cat_lbl}]" if cat_lbl else f"[{grade}]"
    title = _sanitize_inline_note(str(_row_field(f, "title", "") or ""), limit=140) or "문서 확인 항목"
    primary_file = str(_row_field(f, "file", "") or "")
    primary_line = str(_row_field(f, "line", "") or "")
    loc_link = _github_loc_link(repo, head_sha, primary_file, primary_line)
    rel_links = _doc_related_links(
        detail, repo=repo, head_sha=head_sha, primary_file=primary_file, allowed_paths=allowed_paths,
    )
    loc_all = " ↔ ".join([loc_link, *rel_links]) if rel_links else loc_link

    # M2: full-line bold header so ghclient._HEADING / parse_findings recovers clean title
    lines = [f"**{idx}. {emoji} {tag} {title}**", f"📍 {loc_all}"]

    problem = _sanitize_inline_note(_first_paragraph_summary(detail.get("problem", ""), limit=320), limit=320)
    if problem:
        lines.append(f"- **문제**: {problem}")

    decision = _sanitize_inline_note(detail.get("required_decision", ""), limit=320)
    fix = _sanitize_inline_note(detail.get("fix", ""), limit=300)
    is_blocking = grade == "필수 결정"
    # M7: show one primary action by severity, move secondary action into <details>
    secondary_label = ""
    secondary_text = ""
    if is_blocking:
        if decision:
            lines.append(f"- **결정**: {decision}")
            if fix and fix != decision:
                secondary_label, secondary_text = "수정 방향", fix
        elif fix:
            lines.append(f"- **수정**: {fix}")
    else:
        if fix:
            lines.append(f"- **수정**: {fix}")
            if decision and decision != fix:
                secondary_label, secondary_text = "결정", decision
        elif decision:
            lines.append(f"- **결정**: {decision}")

    evidence = _sanitize_inline_note(detail.get("evidence", ""), limit=360)
    impact = _sanitize_inline_note(detail.get("impact", ""), limit=280)
    detail_items: list[str] = []
    if evidence:
        detail_items.append(f"- **근거**: {evidence}")
    if impact:
        detail_items.append(f"- **영향**: {impact}")
    if secondary_text:
        detail_items.append(f"- **{secondary_label}**: {secondary_text}")

    if detail_items:
        summary_parts = [p for p, present in (("근거", bool(evidence)), ("영향", bool(impact)), (secondary_label, bool(secondary_text))) if present]
        summary_txt = "·".join(summary_parts) + " 보기"
        lines.append("")
        lines.append(_details_section(summary_txt, detail_items))

    # M9: single marker immediately after </details> (or visible bullets), indent 0
    lines.append(_marker(f["fp"]))
    return "\n".join(lines)


def _doc_scope_footer(meta: dict | None) -> str:
    plan = (meta or {}).get("doc_review_plan") if isinstance(meta, dict) else None
    mode_lbl = ""
    has_media = True
    if isinstance(plan, dict):
        mode_lbl = _DOC_MODE_LABELS.get(str(plan.get("review_mode") or "").strip(), "")
        has_media = bool(plan.get("image_present") or plan.get("binary_present"))
    scope_part = f"검토 범위: {mode_lbl}" if mode_lbl else "검토 범위: 문서 정합성"
    if has_media:
        return f"{scope_part} · 이미지·Figma·외부 링크 내용은 보지 않았습니다."
    return f"{scope_part} · Figma·외부 링크 내용은 보지 않았습니다."


def render_doc_bundle(
    target,
    findings,
    *,
    repo: str = "",
    head_sha: str = "",
    mention: bool = True,
    intro: str = "",
    meta: dict | None = None,
    reviewer_login: str = "",
    feedback_subject: str = "",
    large_pr_notice: str = "",
    circuit_breaker_banner: str = "",
) -> str:
    """Scannable Option-A format for `doc` profile reviews (M1-M9, S1-S4, S7 + hidden feedback schema)."""
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    blocking_n = sum(1 for f in findings if _doc_severity_badge(f)[1] == "필수 결정")
    should_n = len(findings) - blocking_n
    counts = []
    if blocking_n:
        counts.append(f"🔴 필수 결정 {blocking_n}")
    if should_n:
        counts.append(f"🟡 권장 보완 {should_n}")
    count_tail = f" — {' · '.join(counts)}" if counts else ""
    head_line = f"{BOT_PREFIX}{who}{sha_s}기준 문서 리뷰 결과 {len(findings)}건{count_tail}".strip()
    clean_intro = _sanitize_inline_note(intro, limit=240)
    if clean_intro:
        head_line = f"{head_line}\n{clean_intro}"

    blocks = [head_line, ""]
    if circuit_breaker_banner:
        blocks += [circuit_breaker_banner, ""]
    if large_pr_notice:
        blocks += [large_pr_notice, ""]

    # S7: render compact 4-column summary table (without location col, M5) when >= 3 findings
    if len(findings) >= 3:
        tbl = [
            "| # | 구분 | 유형 | 핵심 이슈 |",
            "|---:|---|---|---|",
        ]
        for i, f in enumerate(findings, 1):
            emoji, grade = _doc_severity_badge(f)
            try:
                det = json.loads(f["body"]) if f["body"] else {}
            except (ValueError, TypeError):
                det = {}
            cat_lbl = _DOC_CATEGORY_LABELS.get(str((det if isinstance(det, dict) else {}).get("category") or "").strip().lower(), "확인")
            t_cell = _doc_table_cell(str(_row_field(f, "title", "") or "문서 확인 항목"), limit=80)
            tbl.append(f"| {i} | {emoji} {grade} | {cat_lbl} | {t_cell} |")
        blocks += ["\n".join(tbl), ""]

    plan = (meta or {}).get("doc_review_plan") if isinstance(meta, dict) else None
    allowed_paths = None
    if isinstance(plan, dict) and isinstance(plan.get("changed_files"), list) and plan["changed_files"]:
        allowed_paths = set(str(p).strip().lstrip("/") for p in plan["changed_files"] if p)

    for i, f in enumerate(findings, 1):
        blocks += [_doc_compact_item(i, f, repo=repo, head_sha=head_sha, allowed_paths=allowed_paths), ""]

    blocks.append(_doc_scope_footer(meta))
    blocks.append(_DOC_REPLY_GUIDE)
    if findings:
        blocks.append(_feedback_schema_marker(reviewer_login))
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
        lines = ["> **자동 리뷰 범위 안내**"]
        if first_look:
            fl_md = ", ".join(f"`{p}`" for p in first_look[:8]) + (
                f" 외 {len(first_look) - 8}개" if len(first_look) > 8 else ""
            )
            lines.append(f"- 이번에 추가로 검토한 파일: {fl_md}")
        if omitted or oversize:
            rem_items = [f"- `{p}`" for p in omitted[:30]]
            if len(omitted) > 30:
                rem_items.append(f"- 외 {len(omitted) - 30}개")
            if oversize:
                rem_items.append(
                    "- 단일 파일 크기 제한 초과: "
                    + ", ".join(f"`{p}`" for p in oversize[:5])
                )
            summary = (
                f"이번 자동 리뷰에서 제외된 파일 ({len(omitted)}개)"
                if omitted
                else f"단일 파일 크기 제한 초과 ({len(oversize)}개)"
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


_LINE_RANGE_RE = re.compile(r"^\s*L?(\d+)(?:\s*[-–~]\s*L?(\d+))?")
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
    # M4: synthetic cross-document placeholders (e.g. <cross-artifact>) must never become 404 blob URLs
    if p.startswith("<"):
        clean_ln = _sanitize_inline_note(ln, limit=80)
        return f"교차 문서 ({clean_ln})" if clean_ln else "교차 문서"
    disp_file = _short_display_path(p) or p
    disp = f"{disp_file}:{ln}" if ln else disp_file
    if not (repo and head_sha and p):
        return f"`{p}`" + (f":{ln}" if ln else "")
    anchor = ""
    if ln:
        m = _LINE_RANGE_RE.match(ln)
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


_INLINE_NOTE_MARKERS = re.compile(
    r"<!--|-->|hermes:|lookout:fb|\[fb:|```+|</?(?:details|summary)(?:\b[^>]*>)?|[\x00-\x1f\x7f-\x9f]",
    re.IGNORECASE,
)


def _sanitize_inline_note(text, limit=220) -> str:
    if not isinstance(text, str):
        return ""
    return _one_line(_INLINE_NOTE_MARKERS.sub(" ", text), limit=limit)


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
    blockers: list | None = None,
) -> str:
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    if not fresh:
        if blockers is not None:
            # Astra S3: 보류 사유는 canonical blocker 를 그대로 설명한다(partial_review 와 foreign 공존,
            # waiver 뒤 foreign 단독 등). 메타의 partial_review 플래그만으로 사유를 추정하지 않는다.
            others = [b for b in blockers if b != "partial_review"]
            other_s = ", ".join(db.BLOCKER_LABELS.get(b, b) for b in others)
            if "partial_review" in blockers and others:
                return (f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위에서 신규 차단 결함은 없으나, 미검토 프로덕션 파일과 "
                        f"잔여 차단 조건({other_s})이 남아 승인을 보류합니다.")
            if "partial_review" in blockers:
                return f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위에서는 차단 결함이 없으나, 미검토 프로덕션 파일이 남아 승인을 보류합니다."
            if others:
                return f"{BOT_PREFIX}{who}{sha_s}기준으로 PR 규모 관련 안내를 남깁니다. (잔여 차단 조건({other_s}) 해소 전까지 승인을 보류합니다.)"
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지를 막는 차단 결함은 확인되지 않았습니다. PR 규모 관련 안내만 남깁니다."
        if partial_review:
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위에서는 차단 결함이 없으나, 미검토 프로덕션 파일이 남아 승인을 보류합니다."
        if not lgtm_ready:
            # M1: 규모 안내만 남았어도 foreign 차단·작성자 결정 대기 등 잔여 차단이 있으면
            # "차단 결함 없음" 이라고 쓰지 않는다(#1330 F128 이 exists 로 숨은 경우).
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 PR 규모 관련 안내를 남깁니다. (잔여 차단 조건 해소 전까지 승인을 보류합니다.)"
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지를 막는 차단 결함은 확인되지 않았습니다. PR 규모 관련 안내만 남깁니다."
    all_reminding = force and all(db.is_my_post(f["comment_id"]) for f in fresh)
    if all_reminding and has_blocking:
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 이전 라운드의 미해결 차단 항목을 다시 확인해 주세요."
    if has_blocking:
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지 전 확인·수정이 필요한 차단 항목을 정리했습니다."
    if lgtm_ready:
        return f"{BOT_PREFIX}{who}{sha_s}기준 LGTM with comments — 머지를 막는 차단 결함은 없고, 참고용 비차단 의견만 남깁니다."
    return f"{BOT_PREFIX}{who}{sha_s}기준으로 검토한 범위의 비차단 참고 사항을 남깁니다. (잔여 차단 조건 해소 전까지 승인을 보류합니다.)"


def _hybrid_blocking_item(
    idx: int, f, repo: str, head_sha: str, *, numbered: bool, reminding: bool,
    stale_exception: bool = False,
) -> str:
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
    if not reminding and not stale_exception:
        reg_risk = _sanitize_inline_note(detail.get("regression_risk"))
        if reg_risk:
            lines.append(f"   - **회귀 주의**: {reg_risk}")
    refuted_note = ""
    callers = detail.get("refuted_callers")
    if isinstance(callers, list):
        clean_callers = filter(None, (_sanitize_inline_note(caller) for caller in callers))
        refuted_note = _one_line(", ".join(clean_callers), limit=220)
        if refuted_note:
            refuted_note = f"*(검증 제외 호출자: {refuted_note})*"
    if exit_c:
        suffix = f" {refuted_note}" if refuted_note else ""
        lines.append(f"   - **종료 조건**: {exit_c}{suffix}")
    elif refuted_note:
        lines.append(f"   - {refuted_note}")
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
    blockers: list | None = None,
    stale_exception: bool = False,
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
            blockers=blockers,
        ),
        "",
    ]
    if circuit_breaker_banner:
        blocks += [circuit_breaker_banner, ""]
    # Option B: when findings exist, omit the top large-PR/coverage block so authors focus on findings;
    # keep the concise 1-line unverified footer (and preserve hidden LARGE_PR_NOTICE_MARKER once if present).
    hidden_large_marker = ""
    if large_pr_notice:
        if not findings:
            blocks += [large_pr_notice, ""]
        elif LARGE_PR_NOTICE_MARKER in large_pr_notice:
            hidden_large_marker = LARGE_PR_NOTICE_MARKER

    if blocking_rows:
        numbered = len(blocking_rows) > 1
        for i, f in enumerate(blocking_rows, 1):
            reminding = force and (("comment_id" in f.keys()) and db.is_my_post(f["comment_id"]))
            blocks.append(_hybrid_blocking_item(
                i, f, repo, head_sha, numbered=numbered, reminding=reminding, stale_exception=stale_exception,
            ))
            blocks.append("")

    if non_blocking_rows:
        if blocking_rows:
            blocks += ["아래는 비차단 참고 사항입니다.", ""]
        for f in non_blocking_rows:
            blocks.append(_hybrid_non_blocking_item(f, repo, head_sha))
        blocks.append("")

    omitted_prod = len(meta.get("omitted_code_files") or [])
    omitted_td = len(meta.get("omitted_test_doc_files") or [])
    if omitted_prod and omitted_td:
        limit_line = (
            f"정적 코드 검토 기준이며, 변경량이 커서 제외된 {omitted_prod + omitted_td}개 파일"
            f"(코드 {omitted_prod} · 테스트·문서 {omitted_td})과 테스트·실기기 실행은 미검증입니다."
        )
    elif omitted_prod:
        limit_line = f"정적 코드 검토 기준이며, 변경량이 커서 제외된 {omitted_prod}개 파일과 테스트·실기기 실행은 미검증입니다."
    elif omitted_td:
        limit_line = f"정적 코드 검토 기준이며, 변경량이 커서 제외된 테스트·문서 {omitted_td}개 파일과 테스트·실기기 실행은 미검증입니다."
    else:
        limit_line = "정적 코드 검토 기준이며 테스트·실기기 실행은 미검증입니다."
    blocks.append(limit_line)
    if hidden_large_marker:
        blocks.append(hidden_large_marker)

    # Hidden opt-in feedback schema ONLY on comments containing blocking findings (never LGTM / non-blocking-only).
    if has_blocking:
        blocks.append(_feedback_schema_marker(reviewer_login))
    return "\n".join(blocks).rstrip()


def _hybrid_intro(fresh: list, *, force: bool, has_blocking: bool) -> str:
    gpolicy = guidelines.load_policy()
    intros = gpolicy["comment_intros"]
    if not fresh:
        return "머지를 막는 차단 결함은 확인되지 않았습니다. PR 규모 관련 안내만 남깁니다."
    if force and all(db.is_my_post(f["comment_id"]) for f in fresh):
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


# 근거 `경로:행` — 확장자 없는 파일(config/Dockerfile:7, Makefile:12)도 포함한다(Astra F7).
# 문자 하나 이상을 요구해 시각(12:30) 같은 숫자 토큰은 제외한다. 넓게 잡을수록 '무관' 증명이
# 어려워지는 보수적 방향이다.
# Astra r2 M6: 실제 Git 경로 문자 — Next.js 동적 라우트 `[slug]`·`[...id]`·`[[...opt]]`, 라우트 그룹
# `(group)`, 병렬 라우트 `@modal` 등 — 를 세그먼트 안의 '짝이 맞는' 괄호로 허용한다. 짝이 없는 여는
# 괄호(산문 "(src/a.ts:3)" 의 앞 괄호)는 경로에 넣지 않는다.
_PATH_SEG = r"(?:[\w.@+-]|\[\[[\w.@+-]*\]\]|\[[\w.@+-]*\]|\([\w.@+-]*\))+"
_EVIDENCE_PATH_RE = re.compile(rf"(?<![\w/.\-\])])((?:{_PATH_SEG}/)*{_PATH_SEG}):L?\d+")
STALE_EXCEPTION_MAX_FILES = 20


class _StaleCard(Exception):
    """정리하려던 카드가 그 사이 다른 작업자(monitor·운영자·다음 시도)에게 넘어갔다."""


def _blocking_target_paths(f) -> set[str] | None:
    """지적이 기대는 경로: 지적 file + body 근거에 적힌 `파일:행` 경로(S2).

    파일을 식별할 수 없으면 None — 그 지적에는 '무관 변경' 예외를 적용하지 않는다.
    """
    file = str(f["file"] or "").strip()
    if not file:
        return None
    if file.startswith("./"):
        file = file[2:]
    paths = {file.lstrip("/")}
    try:
        detail = json.loads(f["body"]) if f["body"] else {}
    except ValueError:
        detail = {}
    if isinstance(detail, dict):
        for key in ("evidence", "problem", "fix", "exit_criteria"):
            val = detail.get(key)
            if not isinstance(val, str):
                continue
            for m in _EVIDENCE_PATH_RE.finditer(val):
                p = m.group(1)
                if not re.search(r"[A-Za-z_]", p.rsplit("/", 1)[-1]):
                    continue  # 시각(12:30) 같은 숫자 토큰
                if p.startswith("./"):
                    p = p[2:]
                paths.add(p.lstrip("/"))
    return paths


def _path_hits(target: str, changed: set[str]) -> bool:
    if target in changed:
        return True
    if "/" not in target:  # 근거에 basename 만 있으면 같은 이름의 변경 파일과 보수적으로 겹친다고 본다
        return any(p == target or p.endswith("/" + target) for p in changed)
    return False


def _prove_unrelated_head_change(card, new_head: str, blocking_rows) -> tuple[bool, dict]:
    """옛 SHA 기준 차단 게시 예외의 충분조건(Astra M6) — 하나라도 못 증명하면 False.

    1) compare status == "ahead" (old 가 new 의 조상)  2) files 필드가 완전하고 ≤ 20개
    3) 모든 차단 지적의 대상 경로(file + 근거 file:line)가 식별되고, 변경 경로·rename 이전 경로와 교집합 없음.
    성공 시 detail["_changed"] 에 변경 경로 집합을 담는다(비차단 행 개별 선별용, 이벤트에는 남기지 않음).
    """
    old = card["head_sha"] or ""
    detail: dict = {"old": old, "new": new_head}
    targets: set[str] = set()
    for f in blocking_rows:
        tp = _blocking_target_paths(f)
        if not tp:
            detail["reason"] = "target_unknown"
            detail["fp"] = f["fp"]
            return False, detail
        targets |= tp
    try:
        cmp = ghclient.compare_changed_paths(card["repo"], old, new_head)
    except ghclient.GhError as e:
        detail["reason"] = "compare_error"
        detail["error"] = str(e)[:200]
        return False, detail
    cmp = cmp if isinstance(cmp, dict) else {}
    detail["status"] = cmp.get("status") or ""
    detail["file_count"] = cmp.get("file_count")
    if cmp.get("status") != "ahead":
        detail["reason"] = "not_ahead"
        return False, detail
    count = cmp.get("file_count")
    if not cmp.get("complete") or not isinstance(count, int):
        detail["reason"] = "incomplete"
        return False, detail
    if count > STALE_EXCEPTION_MAX_FILES:
        detail["reason"] = "too_many_files"
        return False, detail
    changed = set(cmp.get("paths") or set())
    hit = sorted(t for t in targets if _path_hits(t, changed))
    if hit:
        detail["reason"] = "target_changed"
        detail["hit"] = hit[:10]
        return False, detail
    detail["reason"] = "unrelated"
    detail["targets"] = sorted(targets)[:20]
    detail["_changed"] = changed
    return True, detail


def _public_detail(detail: dict | None) -> dict:
    return {k: v for k, v in (detail or {}).items() if not str(k).startswith("_")}


def _pre_post_guard(c, card, meta: dict | None = None, *, blocking_rows) -> tuple[str, dict | None, dict]:
    """게시·approve 이월 직전 공통 PR 상태 확인(Astra M5 · F2).

    반환 decision:
      proceed        — OPEN·동일 head (또는 pr_view 일시 실패이고 이미 관측한 이동·draft 가 없을 때: fail-open)
      proceed_stale  — OPEN·head 이동이지만 차단 게시가 M6 무관 변경 증명을 통과(LGTM 은 계속 stale 차단)
      closed         — CLOSED/MERGED: force 여부와 무관하게 게시·이월·대체 카드 0회
      draft          — draft 전환(동일 head) 또는 draft 보류 중 조회 실패: 게시 보류, 자동 대체 카드 없음
      supersede      — 그 밖의 head 이동: 게시 0회, 새 head 재리뷰로 인계

    이미 확인한 원격 상태(monitor 가 본 새 head = payload monitor_observed_head, 저장된 draft_hold)는
    조회 실패만으로 잊지 않는다. 그 해제에는 성공한 원격 관측이 필요하다.
    """
    meta = meta if isinstance(meta, dict) else {}
    try:
        info = ghclient.pr_view(card["repo"], card["pr_number"])
    except ghclient.GhError as e:
        db.log_event(c, "comment_pr_view_error", card["key"], {"error": str(e)[:200]})
        if meta.get("draft_hold"):
            return "draft", None, {"draft": True, "view_error": True}
        observed = meta.get("monitor_observed_head") or ""
        if observed and observed != (card["head_sha"] or ""):
            info = {"state": "OPEN", "headRefOid": observed, "isDraft": False, "observed_by": "monitor"}
        else:
            return "proceed", None, {}
    if not isinstance(info, dict):
        return "proceed", None, {}
    state = info.get("state") or ""
    if state and state != "OPEN":
        return "closed", info, {"state": state}
    cur = info.get("headRefOid") or ""
    if cur and meta.get("monitor_observed_head") and info.get("observed_by") != "monitor":
        # 성공한 최신 관측이 monitor 의 이전 관측을 대체한다(다음 조회 실패 때 낡은 head 로 판단하지 않게).
        meta.pop("monitor_observed_head", None)
        _pop_payload_keys(c, card["id"], "monitor_observed_head")
    moved = bool(cur) and cur != (card["head_sha"] or "")
    if info.get("isDraft"):
        return ("supersede" if moved else "draft"), info, {"draft": True}
    if not moved:
        return "proceed", info, {}
    if blocking_rows:
        ok, detail = _prove_unrelated_head_change(card, cur, blocking_rows)
        db.log_event(c, "comment_stale_compare", card["key"], {**_public_detail(detail), "unrelated": ok})
        return ("proceed_stale" if ok else "supersede"), info, detail
    return "supersede", info, {"old": card["head_sha"], "new": cur}


def _split_stale_rows(fresh: list, changed: set) -> tuple[list, list]:
    """무관 예외 게시(proceed_stale)에서 행 단위 선별(Astra F7).

    차단 행은 이미 증명을 통과했다. 비차단·nit 행은 자기 대상 경로가 식별되고 변경 경로와 겹치지
    않을 때만 옛 SHA 묶음에 남기고, 나머지는 개별 제외한다.
    """
    keep, drop = [], []
    for f in fresh:
        if _is_blocking_row(f):
            keep.append(f)
            continue
        tp = _blocking_target_paths(f)
        if tp is None or any(_path_hits(t, changed) for t in tp):
            drop.append(f)
        else:
            keep.append(f)
    return keep, drop


def _release_rows(c, card, rows, ts) -> tuple[list[int], list[int]]:
    """이번 시도가 소유한 행만 조건부로 되돌린다(Astra M7).

    - 내가 실제로 올린 지적(URL·posted·APPROVED)의 리마인드: 열린 상태일 때만 unresolved(URL 보존).
    - 그 밖의 미게시 후보(comment_id 없음·DRYRUN·SILENT·SUPERSEDED)·이번 턴 중복: 관측 상태 그대로일 때만
      superseded/SUPERSEDED. exists(foreign)는 호출자가 넘기지 않는다.
    """
    superseded_ids, restored_ids = [], []
    for f in rows:
        if f["comment_id"] == "exists":
            continue
        if db.is_my_post(f["comment_id"]):
            cur = c.execute(
                "UPDATE findings SET status='unresolved', updated_at=? "
                "WHERE id=? AND card_id=? AND status IN ('confirmed','unresolved','pending_verify') AND comment_id=?",
                (ts, f["id"], card["id"], f["comment_id"]),
            )
            if cur.rowcount:
                restored_ids.append(int(f["id"]))
        else:
            cur = c.execute(
                "UPDATE findings SET status='superseded', comment_id='SUPERSEDED', updated_at=? "
                "WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?",
                (ts, f["id"], card["id"], f["status"], f["comment_id"] or ""),
            )
            if cur.rowcount:
                superseded_ids.append(int(f["id"]))
    return superseded_ids, restored_ids


def _abandon_attempt(c, card, meta, *, fresh, new_dups, decision: str, pr_info, detail: dict,
                     expected_status: str = "commenting", replacement: bool = True) -> bool:
    """supersede/closed 정리(Astra M7 · S4) — 이번 시도가 소유한 상태만 조건부로 되돌린다.

    카드 CAS·finding 갱신·attempt 마감(DB)은 짧은 BEGIN IMMEDIATE 하나로 묶고, manifest 파일 쓰기는
    커밋 뒤에 한다(파일 실패가 DB 정리를 되돌리지 않음 — manifest 없는 partial_failed 는 복구 가능한
    상태다). replacement 요청은 state.md projection 실패와 독립적으로 수행한다.
    """
    repo, pr = card["repo"], card["pr_number"]
    ts = db.now()
    manifest_job = None
    try:
        with db.immediate_tx(c):
            cas = c.execute(
                "UPDATE cards SET status='archived', updated_at=? WHERE id=? AND status=?",
                (ts, card["id"], expected_status),
            )
            if cas.rowcount != 1:
                raise _StaleCard()
            superseded_ids, restored_ids = _release_rows(c, card, list(fresh) + list(new_dups), ts)
            att = c.execute(
                "SELECT seq, status, head_sha, tier, policy_version, guidelines_hash, file_diff_hashes, "
                "included_file_hashes, manifest_path FROM review_attempts WHERE attempt_id=?",
                (card["key"],),
            ).fetchone()
            # monitor 등이 이미 종료한 attempt(superseded/completed)는 덮어쓰지 않는다.
            if att is not None and att["status"] == "running":
                hashes = json.loads(att["file_diff_hashes"] or "{}") if att["file_diff_hashes"] else {}
                inc_hashes = json.loads(att["included_file_hashes"] or "{}") if att["included_file_hashes"] else {}
                mpath = att["manifest_path"] or ""
                seq = att["seq"] or meta.get("hybrid_attempt_seq")
                if seq:
                    mpath = os.path.join(review_store.turn_dir(repo, pr, int(seq)), "manifest.json")
                    manifest_job = (int(seq), {
                        "attempt_id": card["key"],
                        "head_sha": att["head_sha"] or card["head_sha"] or "",
                        "tier": att["tier"] or meta.get("hybrid_tier") or "",
                        "policy_version": att["policy_version"] or 1,
                        "guidelines_hash": att["guidelines_hash"] or "",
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
                    manifest_path=mpath, status="partial_failed",
                )
            event = "comment_pr_closed_skipped" if decision == "closed" else "comment_stale_head_superseded"
            db.log_event(c, event, card["key"], {
                "head": card["head_sha"], "new_head": (pr_info or {}).get("headRefOid") or "",
                "state": (pr_info or {}).get("state") or "",
                "fps": [f["fp"] for f in fresh] + [f["fp"] for f in new_dups],
                "superseded_ids": superseded_ids, "restored_unresolved_ids": restored_ids,
                "draft": bool((pr_info or {}).get("isDraft")),
                "from_status": expected_status,
                "compare": {k: v for k, v in (detail or {}).items() if k in ("reason", "status", "file_count", "hit")},
            })
    except _StaleCard:
        actual = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
        db.log_event(c, "comment_abandon_card_moved", card["key"],
                     {"decision": decision, "actual": actual["status"] if actual else None})
        return False
    if manifest_job is not None:
        try:
            review_store.finalize_turn_manifest(repo, pr, manifest_job[0], manifest_job[1])
        except Exception as exc:  # noqa: BLE001 - DB 정리는 이미 커밋됨
            db.log_event(c, "comment_abandon_manifest_error", card["key"], {"error": str(exc)[:200]})
    if replacement and decision == "supersede" and not (pr_info or {}).get("isDraft"):
        from . import router
        try:
            router.ensure_pr_cards(c, repo, pr, source="comment-superseded")
        except Exception as exc:  # noqa: BLE001 - best-effort replacement card
            db.log_event(c, "comment_superseded_refresh_error", card["key"], {"error": str(exc)[:200]})
    try:
        review_store.project_state_md(c, repo, pr)
    except Exception as exc:  # noqa: BLE001 - projection 은 파생 산출물
        db.log_event(c, "comment_abandon_projection_error", card["key"], {"error": str(exc)[:200]})
    return True


def close_out_review_card(c, card, pr_info, *, decision: str = "closed", detail: dict | None = None) -> bool:
    """monitor 종료 경로(Astra F3): 어떤 상태의 review 카드든 게시 전 정리와 같은 소유권별 정리를 한다.

    이 카드에 붙은 열린 후보(confirmed·unresolved·pending_verify) 중 foreign(exists)을 뺀 행을 넘겨
    _abandon_attempt 와 같은 규칙으로 되돌리고, running attempt 를 partial_failed 로 닫는다.
    replacement 는 만들지 않는다. 이미 archived 인 카드는 CAS 에서 걸러지므로 반복 처리해도 멱등이다.
    """
    if card["kind"] != "review" or card["status"] == "archived":
        return False
    meta = json.loads(card["payload"]) if card["payload"] else {}
    meta = meta if isinstance(meta, dict) else {}
    rows = c.execute(
        "SELECT * FROM findings WHERE card_id=? AND status IN ('confirmed','unresolved','pending_verify') "
        "AND COALESCE(comment_id,'') != 'exists' ORDER BY id",
        (card["id"],),
    ).fetchall()
    return _abandon_attempt(c, card, meta, fresh=rows, new_dups=[], decision=decision, pr_info=pr_info,
                            detail=detail or {}, expected_status=card["status"], replacement=False)


def _draft_hold_gate(c, card, meta) -> str:
    """draft 로 게시를 보류해 둔 카드의 재확인(Astra F2 · r2 M3).

    반환:
      hold     — 조회 실패·비정상 응답, 또는 같은 head 의 draft 가 여전함: 보류 유지(게시 0회).
      stop     — 성공한 관측이 종료(MERGED/CLOSED) 또는 draft 인 채 head 이동: hold 를 풀어 게시 가드로
                 넘기지 않고 이 자리에서 소유권별 정리(close_out)로 끝낸다. 직후 조회가 실패해도 댓글 0회.
      release  — 성공한 OPEN·non-draft 관측: 이때만 보류를 풀고 일반 경로(가드)로 넘긴다.
    """
    try:
        info = ghclient.pr_view(card["repo"], card["pr_number"])
    except ghclient.GhError as e:
        db.log_event(c, "comment_draft_hold_view_error", card["key"], {"error": str(e)[:200]})
        return "hold"
    if not isinstance(info, dict):
        return "hold"
    state = info.get("state") or ""
    cur = info.get("headRefOid") or ""
    moved = bool(cur) and cur != (card["head_sha"] or "")
    if state and state != "OPEN":
        close_out_review_card(c, card, info, decision="closed", detail={"state": state, "draft_hold": True})
        return "stop"
    if info.get("isDraft"):
        if not moved:
            return "hold"
        close_out_review_card(c, card, info, decision="supersede",
                              detail={"old": card["head_sha"], "new": cur, "draft_hold": True})
        return "stop"
    if not state:
        return "hold"  # 상태를 확인하지 못한 응답은 해제 근거가 아니다
    meta.pop("draft_hold", None)
    _pop_payload_keys(c, card["id"], "draft_hold")
    return "release"


def _pop_payload_keys(c, card_id: int, *keys) -> None:
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card_id,)).fetchone()
    try:
        cur = json.loads(row["payload"]) if row and row["payload"] else {}
    except (TypeError, ValueError):
        cur = {}
    if not isinstance(cur, dict):
        return
    changed = False
    for k in keys:
        if k in cur:
            cur.pop(k)
            changed = True
    if changed:
        c.execute("UPDATE cards SET payload=? WHERE id=?", (json.dumps(cur, ensure_ascii=False), card_id))


def _mark_rows(c, card, rows, *, comment_id: str) -> list[int]:
    """관측한 행 버전이 그대로일 때만 posted/<comment_id> 로 기록한다(카드·상태·comment_id CAS)."""
    done = []
    ts = db.now()
    for f in rows:
        cur = c.execute(
            "UPDATE findings SET status='posted', comment_id=?, updated_at=? "
            "WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?",
            (comment_id, ts, f["id"], card["id"], f["status"], f["comment_id"] or ""),
        )
        if cur.rowcount:
            done.append(int(f["id"]))
    return done


_POST_NONCE_RE = "<!-- hermes:post={} -->"


def _roundtrip_blocking(card, fresh_blocking_rows) -> bool:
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
            return True
    return False


def process(c, card):
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    intro = meta.get("intro", "")
    force = bool(meta.get("force_post"))  # 미해결 리마인드 — 기존 댓글 있어도 다시 게시
    if hybrid and meta.get("draft_hold") and _draft_hold_gate(c, card, meta) != "release":
        return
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
    effective_dry_run = bool(CFG["dry_run_comments"]) or settings.is_post_paused(c) or comment_policy == "dry_run"
    silent = comment_policy == "silent"
    pending = meta.get("pending_post") if isinstance(meta.get("pending_post"), dict) else None

    posted_bodies = []
    existing = []
    already = False
    if not silent:
        # F4: 직전 전송의 성공 여부를 확인해야 하는 경우엔 조회 실패를 '댓글 없음'으로 보지 않는다.
        existing = (ghclient.list_review_comments_strict(repo, pr) if pending
                    else ghclient.list_review_comments(repo, pr))
        existing = [com for com in existing if not ghclient.is_diagnostic_comment(com.get("body"))]
        posted_bodies = [com["body"] for com in existing if com.get("body")]
        already = any("hermes:fp" in b for b in posted_bodies)

    if pending:
        marker = _POST_NONCE_RE.format(pending.get("nonce") or "")
        landed = next((com for com in existing if marker in (com.get("body") or "")), None)
        if landed is not None:
            # 성공 응답 유실: 이미 올라간 댓글을 재게시하지 않고 그 URL 로 기록만 마친다.
            url = (f"https://github.com/{repo}/pull/{pr}#issuecomment-{landed['id']}"
                   if landed.get("id") else "posted")
            ids = {int(x) for x in (pending.get("ids") or [])}
            landed_findings = [f for f in postable if int(f["id"]) in ids]
            _mark_rows(c, card, landed_findings, comment_id=url)
            _pop_payload_keys(c, card["id"], "force_post", "pending_post")
            db.log_event(c, "comment_post_recovered", card["key"],
                         {"url": url, "ids": sorted(ids), "fps": [f["fp"] for f in landed_findings]})
            if hybrid:
                _hybrid_terminal(c, card, policy, blocking_posted=bool(pending.get("blocking_posted")))
            else:
                db.set_status(c, card["id"], "commented")
            return
        _pop_payload_keys(c, card["id"], "pending_post")
        db.log_event(c, "comment_post_retry", card["key"], {"nonce": pending.get("nonce")})

    # M5-1: DB 에 아무것도 쓰기 전에 메모리에서 소유권을 분류한다.
    #
    # - existing_foreign: 이미 comment_id='exists'(남이 올려 받아만 둔 지적). GitHub 마커 조회
    #   결과(빈 목록·조회 실패 포함)와 무관하게 내 게시 묶음에 절대 넣지 않는다(Astra M1).
    # - 내 게시 이력(URL·posted·APPROVED, Astra F4): 영속 소유권이 마커 매칭보다 우선한다. 자기 마커가
    #   보여도 절대 exists 로 바꾸지 않는다. force 면 리마인드로 다시 내고, force 가 아니면 이미 올린
    #   지적이므로 그대로 둔다.
    # - new_dups: 이번 턴 처음 나온 지적(또는 미게시 기록)인데 남의 마커가 이미 있으면 받아만 둔다.
    existing_foreign = [f for f in postable if f["comment_id"] == "exists"]
    mine_kept = []
    new_dups = []
    fresh = []
    for f in postable:
        if f["comment_id"] == "exists":
            continue
        if db.is_my_post(f["comment_id"]):
            (fresh if force else mine_kept).append(f)
            continue
        if any(feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            new_dups.append(f)
        else:
            fresh.append(f)

    # F5 + S5: large PR split notice emitted once per PR via dedicated marker
    large_notice = _hybrid_large_notice(meta, posted_bodies) if hybrid else ""

    if not fresh and not new_dups and not large_notice:
        # M5-2 / S9: 실제 후보·마커 채택·규모 안내가 전혀 없는 순수 no-op.
        # 조용히 끝내면 "댓글 없이 댓글완료"로 남아 원인을 못 찾는다.
        db.log_event(c, "comment_nothing_to_post", card["key"],
                     {"force": force, "postable": len(postable),
                      "held_author_decision": len(held),
                      "foreign_kept": len(existing_foreign),
                      "mine_kept": len(mine_kept),
                      "card_findings": len(db.findings_for_card(c, card["id"]))})
        if hybrid:
            _hybrid_terminal(c, card, policy, blocking_posted=False)
        else:
            db.set_status(c, card["id"], "commented")
        return

    fresh_blocking_rows = [f for f in fresh if _is_blocking_row(f)]
    pr_info = None
    stale_exception = False
    if hybrid:
        # M5-3: 게시 또는 approve 이월이 가능한 모든 hybrid 경로의 부작용 직전 공통 확인.
        decision, pr_info, guard_detail = _pre_post_guard(c, card, meta, blocking_rows=fresh_blocking_rows)
        if decision in ("closed", "supersede"):
            _abandon_attempt(c, card, meta, fresh=fresh, new_dups=new_dups,
                             decision=decision, pr_info=pr_info, detail=guard_detail)
            return
        if decision == "draft":
            if not meta.get("draft_hold"):
                db.merge_payload(c, card["id"], {"draft_hold": card["head_sha"] or ""})
                db.log_event(c, "comment_draft_held", card["key"],
                             {"head": card["head_sha"], "fps": [f["fp"] for f in fresh]})
            return
        if decision == "proceed_stale":
            stale_exception = True
            fresh, dropped = _split_stale_rows(fresh, guard_detail.get("_changed") or set())
            if dropped:
                with db.immediate_tx(c):
                    sup, rest = _release_rows(c, card, dropped, db.now())
                db.log_event(c, "comment_stale_rows_excluded", card["key"],
                             {"fps": [f["fp"] for f in dropped], "superseded_ids": sup, "restored_ids": rest})
            db.log_event(c, "comment_stale_head_exception_post", card["key"], {
                "head": card["head_sha"], "new_head": (pr_info or {}).get("headRefOid") or "",
                "fps": [f["fp"] for f in fresh_blocking_rows],
            })

    # M5-4: 허용된 경로에서만 중복(exists) 반영(관측 행 버전 CAS) → 게시 → 성공 뒤 force 소진.
    _mark_rows(c, card, new_dups, comment_id="exists")

    if not fresh and not large_notice:
        # 신규 중복만 받아 둔 경우 — 게시 0회. foreign 차단이면 foreign_blocking_open 으로 LGTM 이 막힌다.
        db.log_event(c, "comment_nothing_to_post", card["key"],
                     {"force": force, "postable": len(postable),
                      "held_author_decision": len(held),
                      "new_duplicates": len(new_dups),
                      "foreign_kept": len(existing_foreign),
                      "mine_kept": len(mine_kept),
                      "card_findings": len(db.findings_for_card(c, card["id"]))})
        if hybrid:
            _hybrid_terminal(c, card, policy, blocking_posted=False, pr_info=pr_info)
        else:
            db.set_status(c, card["id"], "commented")
        return

    # "지난 리뷰의 아래 지적…" 은 묶음 전부가 내가 전에 올린 것일 때만 참이다.
    # 처음 올리는 지적이 섞이면 기본 인트로로 낸다.
    if force and not all(db.is_my_post(f["comment_id"]) for f in fresh):
        intro = ""
    has_blocking = bool(fresh_blocking_rows)
    fresh_blocking_files = {f["file"] for f in fresh_blocking_rows if f["file"]}

    cb_banner = (
        _hybrid_circuit_breaker_banner(meta, fresh_blocking_files=fresh_blocking_files)
        if (hybrid and has_blocking) else ""
    )
    subject = _review_subject(policy)
    mention = (bool(fresh) if hybrid else False) or force or (not already)
    if hybrid:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent, pr_info=pr_info)
    else:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent)
    lgtm_ready = False
    if hybrid:
        canon = db.lgtm_blockers(c, card)
        lgtm_ready = (not has_blocking) and (not stale_exception) and (not canon)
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
            blockers=canon + (["stale_head"] if stale_exception else []),
            stale_exception=stale_exception,
        )
    elif policy.get("profile_type") == "doc":
        rev_login = ""
        if not silent:
            try:
                rev_login = ghclient.my_login() or ""
            except Exception:  # noqa: BLE001
                rev_login = ""
        body = render_doc_bundle(
            targets, fresh,
            repo=repo, head_sha=card["head_sha"] or "",
            mention=mention, intro=intro,
            meta=meta, reviewer_login=rev_login,
            large_pr_notice=large_notice,
            circuit_breaker_banner=cb_banner,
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
    roundtrip_blocking = hybrid and _roundtrip_blocking(card, fresh_blocking_rows)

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
        patch = {"deferred_finding_ids": [int(f["id"]) for f in fresh],
                 "deferred_large_notice": large_notice or None}
        db.merge_payload(c, card["id"], patch)
        if not large_notice:
            _pop_payload_keys(c, card["id"], "deferred_large_notice")
        db.log_event(c, "comment_deferred_to_approve", card["key"],
                     {"fps": fps, "count": len(fresh), "has_large_notice": bool(large_notice)})
    elif silent:
        _mark_rows(c, card, fresh, comment_id="SILENT")
        db.log_event(c, "comment_silent", card["key"], {"fps": fps, "body": body})
    elif effective_dry_run:
        _mark_rows(c, card, fresh, comment_id="DRYRUN")
        db.log_event(c, "comment_dryrun", card["key"], {"fps": fps, "body": body})
    else:
        # F4: 전송 전에 nonce 를 남겨 '응답 유실(이미 게시됨)' 과 '확정 실패' 를 다음 시도에서 구분한다.
        # 전송이 예외로 끝나면 force·행 상태(기존 URL 포함)를 그대로 두고 재시도에 맡긴다.
        nonce = uuid.uuid4().hex[:16]
        db.merge_payload(c, card["id"], {"pending_post": {
            "nonce": nonce, "ids": [int(f["id"]) for f in fresh],
            "blocking_posted": bool(roundtrip_blocking), "at": db.now()}})
        out = ghclient.pr_comment(repo, pr, body + "\n" + _POST_NONCE_RE.format(nonce))
        _mark_rows(c, card, fresh, comment_id=out or "posted")
        _pop_payload_keys(c, card["id"], "pending_post")
        db.log_event(c, "comment_posted", card["key"], {"fps": fps, "url": out, "body": body})
        actually_posted = True
    if force:  # 1회성 플래그 — 게시(또는 정책상 기록)가 확정된 뒤에만 소진
        _pop_payload_keys(c, card["id"], "force_post")

    if hybrid:
        # S2 + M-1 A-1 + S-B: count toward roundtrip_count only when actually posted (or opt-in dryrun)
        # AND at least one blocking finding is NOT a first-look finding created on THIS head
        # (reminders of an unresolved first-look finding on later heads DO count toward roundtrip_count).
        count_for_roundtrip = roundtrip_blocking and (
            actually_posted or bool(CFG.get("count_dryrun_roundtrip", False))
        )
        _hybrid_terminal(c, card, policy, blocking_posted=count_for_roundtrip, pr_info=pr_info)
    else:
        db.set_status(c, card["id"], "commented")


def publish_dryrun(c, card) -> bool:
    """Operator override: publish a previously rendered dry-run bundle (hybrid-aware, S3).

    Astra F5: 게시 대상은 아직 열린(posted·confirmed·unresolved) DRYRUN 행뿐이다 — 철회·수용·해결·결정
    대기 행은 다시 열지 않는다. 경고 건수·버튼(db.publishable_dryrun_count)과 같은 조건이다.
    중복 채택도 가드 뒤에서 카드·상태·comment_id CAS 로만 기록한다.
    """
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    intro = meta.get("intro", "")
    dry = db.publishable_dryrun_findings(c, card["id"])
    existing = ghclient.list_review_comments(repo, pr)
    existing = [com for com in existing if not ghclient.is_diagnostic_comment(com.get("body"))]
    posted_bodies = [com["body"] for com in existing if com.get("body")]
    # 수동 게시 재시도 시 게시할 지적이 없고 이미 큰 PR 안내가 나간 뒤면 중복 안내를 다시 게시하지 않는다.
    already_large = any(LARGE_PR_NOTICE_MARKER in b for b in posted_bodies)
    large_notice = "" if (not dry and already_large) else (_hybrid_large_notice(meta, posted_bodies) if hybrid else "")
    if not dry and not large_notice:
        return False

    already = any("hermes:fp" in b for b in posted_bodies)
    fresh = []
    new_dups = []
    for f in dry:
        if any(feedback.marker_matches(f["fp"], b) for b in posted_bodies):
            new_dups.append(f)
        else:
            fresh.append(f)
    # M5: 수동 게시도 자동 게시와 같은 PR 상태 가드를 쓴다(중복만 있는 경우 포함). 이미 끝난 attempt 의
    # coverage 를 다시 마감하지 않도록, 가드를 통과하지 못하면 아무것도 쓰지 않고 거부만 한다.
    pr_info = None
    stale_exception = False
    if hybrid:
        decision, pr_info, guard_detail = _pre_post_guard(
            c, card, meta, blocking_rows=[f for f in fresh if _is_blocking_row(f)])
        if decision not in ("proceed", "proceed_stale"):
            db.log_event(c, "publish_dryrun_refused", card["key"], {
                "decision": decision,
                "state": (pr_info or {}).get("state") or "",
                "new_head": (pr_info or {}).get("headRefOid") or "",
                "compare": {k: v for k, v in (guard_detail or {}).items() if k in ("reason", "status", "file_count", "hit")},
            })
            return False
        if decision == "proceed_stale":
            stale_exception = True
            fresh, dropped = _split_stale_rows(fresh, guard_detail.get("_changed") or set())
            db.log_event(c, "publish_dryrun_stale_exception", card["key"],
                         {"head": card["head_sha"], "new_head": (pr_info or {}).get("headRefOid") or "",
                          "excluded": [f["fp"] for f in dropped]})
    _mark_rows(c, card, new_dups, comment_id="exists")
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
    if hybrid:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention, pr_info=pr_info)
        canon = db.lgtm_blockers(c, card)
        lgtm_ready = (not has_blocking) and (not canon)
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
            blockers=canon,
            stale_exception=stale_exception,
        )
    elif policy.get("profile_type") == "doc":
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention)
        rev_login = ""
        try:
            rev_login = ghclient.my_login() or ""
        except Exception:  # noqa: BLE001
            rev_login = ""
        body = render_doc_bundle(
            targets, fresh,
            repo=repo, head_sha=card["head_sha"] or "",
            mention=mention, intro=intro,
            meta=meta, reviewer_login=rev_login,
            large_pr_notice=large_notice,
            circuit_breaker_banner=cb_banner,
        )
    else:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention)
        body = render_bundle(targets, fresh, mention=mention, intro=intro,
                             subject=subject,
                             feedback_subject=_feedback_subject(policy, posted_bodies),
                             large_pr_notice=large_notice,
                             circuit_breaker_banner=cb_banner)
    out = ghclient.pr_comment(repo, pr, body)
    marked = _mark_rows(c, card, fresh, comment_id=out or "posted")
    changed_during_send = [f["fp"] for f in fresh if int(f["id"]) not in marked]
    if changed_during_send:
        # 전송 도중 철회·수용된 행: 결정을 덮지 않는다(댓글에는 이미 포함됐음을 기록).
        db.log_event(c, "publish_dryrun_row_changed", card["key"], {"fps": changed_during_send, "url": out})
    if hybrid and has_blocking and _roundtrip_blocking(card, fresh_blocking_rows):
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
