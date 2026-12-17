"""prcommenter: 검증된 finding들을 PR당 1개 묶음 댓글로 게시.

Ethan 봇 스타일 — 이모지/severity 데코 없이, 시니어 동료의 대화체 평문으로
번호 매긴 지적을 묶어서 한 댓글에. finding별 마커를 댓글 안에 심어 멱등성/closure
추적은 유지. dry_run_comments면 렌더+기록만(미게시).
"""
import fcntl
import hashlib
import json
import os
import re
import threading
import uuid
from urllib.parse import quote

from . import db, feedback, ghclient, guidelines, profiles, review_store, reviewer, settings, verifier
from .config import CFG

BOT_PREFIX = "🤖 "
FEEDBACK_SENTINEL = "리뷰가 도움이 되었나요?"
FEEDBACK_SCHEMA_PREFIX = "<!-- hermes:feedback-schema "
LARGE_PR_NOTICE_MARKER = "<!-- hermes:large-pr-notice -->"
CIRCUIT_BREAKER_MARKER = "<!-- hermes:circuit-breaker -->"
_FOREIGN_ACK_RE = re.compile(r"<!--\s*hermes:foreign-block-ack=([^>]+?)\s*-->")
_BLOCKING_LABELS = {"blocking": "[차단]", "non_blocking": "[비차단]", "nit": "[nit]"}


def _foreign_fp_token(fp: str) -> str:
    return hashlib.sha256(str(fp or "").encode("utf-8")).hexdigest()[:12]


def _foreign_ack_marker(fps) -> str:
    tokens = sorted({_foreign_fp_token(fp) for fp in (fps or []) if fp})
    if not tokens:
        return ""
    return f"<!-- hermes:foreign-block-ack={','.join(tokens)} -->"


def _extract_acked_foreign_tokens(existing_comments: list, my_login: str) -> set[str]:
    """Return foreign-blocker fp tokens already acknowledged by `my_login` on this PR."""
    my_cf = (my_login or "").strip().casefold()
    acked: set[str] = set()
    for com in existing_comments or []:
        if not isinstance(com, dict):
            continue
        login = str(com.get("login") or com.get("user") or "").strip().casefold()
        if my_cf and login != my_cf:
            continue
        if not my_cf and login:
            continue
        body = str(com.get("body") or "")
        for m in _FOREIGN_ACK_RE.finditer(body):
            for tok in m.group(1).split(","):
                t = tok.strip()
                if t:
                    acked.add(t)
    return acked


def _unacked_foreign_blocking_findings(open_foreign: list, existing_comments: list, my_login: str) -> list:
    if not open_foreign:
        return []
    acked = _extract_acked_foreign_tokens(existing_comments, my_login)
    return [f for f in open_foreign if f["fp"] and _foreign_fp_token(f["fp"]) not in acked]


def _record_foreign_origin(c, rows: list, foreign_meta_by_id: dict[int, tuple[str, str]]) -> None:
    """Persist matched foreign comment URL & reviewer login inside findings.body JSON (best-effort)."""
    if not rows or not foreign_meta_by_id:
        return
    for f in rows:
        fid = int(f["id"])
        meta_pair = foreign_meta_by_id.get(fid)
        if not meta_pair:
            continue
        url, login = meta_pair
        url_s = url if (isinstance(url, str) and url.startswith("https://")) else ""
        login_s = str(login or "").strip()
        if not url_s and not login_s:
            continue
        row = c.execute("SELECT body FROM findings WHERE id=?", (fid,)).fetchone()
        if row is None:
            continue
        try:
            detail = json.loads(row["body"]) if row["body"] else {}
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            continue
        changed = False
        if url_s and detail.get("foreign_comment_url") != url_s:
            detail["foreign_comment_url"] = url_s
            changed = True
        if login_s and detail.get("foreign_reviewer") != login_s:
            detail["foreign_reviewer"] = login_s
            changed = True
        if changed:
            c.execute(
                "UPDATE findings SET body=? WHERE id=?",
                (json.dumps(detail, ensure_ascii=False), fid),
            )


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
    if detail.get("reopened_after_relax"):
        parts += ["", "> 🔁 **완화 수락 후 재발**: 이전 완화 수용 이후 변경된 코드(hunk)에서 동일 문제가 다시 확인되었습니다."]
    # S-3: expose R6b demote provenance so authors distinguish verified defects from open questions
    if detail.get("demoted_from") == "blocking" and detail.get("demote_reason"):
        dev = detail.get("demote_evidence") or ""
        ev_s = f" (`{dev}`)" if dev else ""
        parts += ["", f"> 비차단 전환 사유{ev_s}: {str(detail['demote_reason']).strip()}"]
    impact = (detail.get("impact") or "").strip()
    if impact:
        parts += ["", "**영향**", impact]
    decision = (detail.get("required_decision") or "").strip()
    if decision:
        parts += ["", "**결정 필요**", decision]
    parts += ["", _marker(f["fp"])]
    return "\n".join(parts)


def _fmt_single_model(entry: dict) -> str:
    eng = str(entry.get("engine") or "").strip()
    mdl = str(entry.get("model") or "").strip()
    eff = str(entry.get("effort") or "").strip()
    if not eng and not mdl:
        return ""
    base = f"{eng}/{mdl}" if (eng and mdl) else (eng or mdl)
    return f"{base} ({eff})" if eff else base


def format_model_signature_line(meta: dict | None, card=None) -> str:
    """Format a compact footer recording the exact agent/model/effort used for review quality evaluation."""
    m = meta if isinstance(meta, dict) else {}
    rev_parts: list[str] = []
    for entry in (m.get("hybrid_reviewer_models") or []):
        if isinstance(entry, dict):
            s = _fmt_single_model(entry)
            if s and s not in rev_parts:
                rev_parts.append(s)
    if not rev_parts and card is not None:
        c_eng = str((card["engine"] if "engine" in card.keys() else "") or "").strip()
        if c_eng and c_eng != "auto":
            s = _fmt_single_model({
                "engine": c_eng,
                "model": (card["model"] if "model" in card.keys() else "") or "",
                "effort": (card["effort"] if "effort" in card.keys() else "") or "",
            })
            if s:
                rev_parts.append(s)
    ver_s = ""
    vm = m.get("verify_model")
    if isinstance(vm, dict):
        ver_s = _fmt_single_model(vm)
    bits: list[str] = []
    if rev_parts:
        bits.append(f"리뷰 모델: {' · '.join(rev_parts)}")
    if ver_s:
        bits.append(f"검증: {ver_s}")
    if not bits:
        return ""
    return f"<sub>{' | '.join(bits)}</sub>"


def render_bundle(target, findings, mention: bool = True, intro: str = "",
                  subject: str = "코드", feedback_subject: str = "",
                  large_pr_notice: str = "",
                  circuit_breaker_banner: str = "",
                  model_signature: str = "") -> str:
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
    if model_signature:
        blocks.append(model_signature)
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

_DOC_MODE_GUIDES = {
    "prd_quality": "PRD 요구사항의 모호함·해석 충돌을 구현 착수 전에 점검",
    "artifact_consistency": "문서 간 충돌·계약 누락 등 구현·테스트 결과가 달라질 수 있는 지점만 점검",
    "implementation_readiness": "Spec·아키텍처의 API·상태·예외 등 구현 계약 누락을 점검",
    "testability": "AC·Feature·TC가 명시된 요구사항을 실제로 검증할 수 있는지 점검",
    "summary_only": "대형 문서 PR의 사람 검토 필요 범위 요약",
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
    """F7: `related` entries were already validated against the repo worktree before storage,
    so unchanged same-epic doc files remain linkable (still blocking traversal/external/primary).
    """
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
        seen.add(rf)
        rl = str(item.get("line") or "").strip()
        out.append(_github_loc_link(repo, head_sha, rf, rl))
        if len(out) >= 2:
            break
    return out


_DEDUP_NORM_RE = re.compile(r"[^\w가-힣]+")
_DEDUP_CONTRACT_NT_RE = re.compile(r"n['’]t\b")
_DEDUP_CANNOT_RE = re.compile(r"\bcannot\b")
_DEDUP_KO_POLARITY_TOKENS = (
    "미확인", "불가", "없", "않", "미정", "모호", "제외", "차단", "실패", "여부", "누락", "충돌",
)
_DEDUP_EN_POLARITY_TOKENS = frozenset({
    "not", "no", "never", "unable", "unknown", "unclear", "missing",
    "unverified", "without", "fail", "fails", "failed", "forbidden",
    "blocked", "invalid", "error", "denied", "disallowed", "prohibited",
})


def _norm_dedup(text: str) -> str:
    return _DEDUP_NORM_RE.sub(" ", (text or "").lower()).strip()


def _polarity_signature(raw_text: str) -> frozenset[str]:
    low = (raw_text or "").lower()
    low = _DEDUP_CONTRACT_NT_RE.sub(" not", low)
    low = _DEDUP_CANNOT_RE.sub("can not", low)
    norm = _DEDUP_NORM_RE.sub(" ", low).strip()
    words = set(norm.split())
    sigs = {f"ko:{tok}" for tok in _DEDUP_KO_POLARITY_TOKENS if tok in norm}
    sigs |= {f"en:{tok}" for tok in (words & _DEDUP_EN_POLARITY_TOKENS)}
    return frozenset(sigs)


def _is_near_duplicate(a: str, b: str) -> bool:
    """Return True when two Korean/English sentences say substantially the same thing.

    Avoids dropping longer sentences that carry extra conditions/locations/numbers or
    different polarity/uncertainty qualifiers (e.g. '가능' vs '가능 여부 미확인', 'can' vs 'can not').
    """
    na, nb = _norm_dedup(a), _norm_dedup(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if _polarity_signature(a) != _polarity_signature(b):
        return False
    if na in nb or nb in na:
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        if len(shorter) / max(1, len(longer)) >= 0.70:
            return True
    ta, tb = set(na.split()), set(nb.split())
    if not ta or not tb:
        return False
    overlap = len(ta & tb)
    smaller = min(len(ta), len(tb))
    larger = max(len(ta), len(tb))
    return smaller >= 3 and (overlap / smaller) >= 0.85 and (smaller / larger) >= 0.65


def _doc_compact_item(
    idx: int,
    f,
    *,
    repo: str,
    head_sha: str,
    allowed_paths: set[str] | None = None,
    shown_problem_in_table: str = "",
) -> str:
    try:
        detail = json.loads(f["body"]) if f["body"] else {}
        if not isinstance(detail, dict):
            detail = {}
    except (ValueError, TypeError):
        detail = {}
    emoji, grade = _doc_severity_badge(f)
    title = _sanitize_inline_note(str(_row_field(f, "title", "") or ""), limit=140) or "문서 확인 항목"
    primary_file = str(_row_field(f, "file", "") or "")
    primary_line = str(_row_field(f, "line", "") or "")
    loc_link = _github_loc_link(repo, head_sha, primary_file, primary_line)
    rel_links = _doc_related_links(
        detail, repo=repo, head_sha=head_sha, primary_file=primary_file, allowed_paths=allowed_paths,
    )
    loc_all = " ↔ ".join([loc_link, *rel_links]) if rel_links else loc_link

    # Single-level collapsible item: keep summary compact (grade/category already shown in table).
    summary_line = f"{idx}. {emoji} {title} — 상세 보기"
    body_lines: list[str] = [f"📍 {loc_all}"]
    seen_texts: list[str] = [title]
    if shown_problem_in_table:
        seen_texts.append(shown_problem_in_table)

    def _add_unique(label: str, text: str) -> bool:
        if not text:
            return False
        if any(_is_near_duplicate(text, prev) for prev in seen_texts):
            return False
        seen_texts.append(text)
        body_lines.append(f"- **{label}**: {text}")
        return True

    # Only include - **문제** inside <details> when not already shown in full in the summary table.
    problem = _sanitize_inline_note(_first_paragraph_summary(detail.get("problem", ""), limit=320), limit=320)
    if problem and (not shown_problem_in_table or shown_problem_in_table.endswith("…")):
        if not _is_near_duplicate(problem, title) and (not shown_problem_in_table or problem != shown_problem_in_table):
            seen_texts.append(problem)
            body_lines.append(f"- **문제**: {problem}")

    decision = _sanitize_inline_note(detail.get("required_decision", ""), limit=320)
    fix = _sanitize_inline_note(detail.get("fix", ""), limit=300)
    is_blocking = grade == "필수 결정"
    secondary_label = ""
    secondary_text = ""
    if is_blocking:
        if decision:
            _add_unique("결정", decision)
            if fix:
                secondary_label, secondary_text = "수정 방향", fix
        elif fix:
            _add_unique("수정", fix)
    else:
        if fix:
            _add_unique("수정", fix)
            if decision:
                secondary_label, secondary_text = "결정", decision
        elif decision:
            _add_unique("결정", decision)

    evidence = _sanitize_inline_note(detail.get("evidence", ""), limit=360)
    impact = _sanitize_inline_note(detail.get("impact", ""), limit=280)
    _add_unique("근거", evidence)
    _add_unique("영향", impact)
    if secondary_text:
        _add_unique(secondary_label, secondary_text)

    # M1 + M9: standalone <details>/<summary> with blank lines, marker immediately after </details>
    return f"{_details_section(summary_line, body_lines)}\n{_marker(f['fp'])}"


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


def _doc_mode_guide(meta: dict | None) -> str:
    plan = (meta or {}).get("doc_review_plan") if isinstance(meta, dict) else None
    mode = str(plan.get("review_mode") or "").strip() if isinstance(plan, dict) else ""
    return _DOC_MODE_GUIDES.get(mode, _DOC_MODE_GUIDES["artifact_consistency"])


def _prior_open_sentinel(count: int) -> str:
    """M10: Bot comment sentinel without fp markers so reminder comments are never collected as author replies."""
    return f"<!-- hermes:prior-open n={max(0, int(count))} -->"


def _render_doc_prior_open_block(
    prior_open: list,
    *,
    pending_decisions: int = 0,
    hard_ceiling_hit: bool = False,
) -> str:
    """M10 + S10 + S11: Top unresolved summary block using blockquote + plain list.

    Never uses full-line `**...**`, `<summary>`, or `<!-- hermes:fp=... -->` markers so
    `ghclient._finding_title`, `parse_findings`, and `feedback` snapshots stay clean.
    """
    if not prior_open and not pending_decisions and not hard_ceiling_hit:
        return ""
    lines: list[str] = []
    if prior_open:
        lines.append(f"> 이전 미해결 🔴 {len(prior_open)}건")
        for row in prior_open:
            raw_title = _sanitize_inline_note(str(_row_field(row, "title", "") or "문서 확인 항목"), limit=90)
            cid = str(_row_field(row, "comment_id", "") or "").strip()
            if cid.startswith("http://") or cid.startswith("https://"):
                lines.append(f"> - {raw_title} — [원 댓글]({cid})")
            else:
                lines.append(f"> - {raw_title}")
    if pending_decisions:
        lines.append(f"> - 결정 확인 대기 {int(pending_decisions)}건")
    if hard_ceiling_hit:
        lines.append("> - 미해결 🔴이 상한에 도달해 신규 탐색을 중단했습니다. 기존 항목을 먼저 정리해 주세요.")
    return "\n".join(lines)


def render_doc_reminder(
    target,
    prior_open,
    *,
    repo: str = "",
    head_sha: str = "",
    mention: bool = True,
    meta: dict | None = None,
    pending_decisions: int = 0,
    hard_ceiling_hit: bool = False,
    model_signature: str = "",
    hold_blocker_refs: list[dict] | None = None,
    foreign_ack_fps: list[str] | None = None,
) -> str:
    """M10 + S12: Short reminder comment when a new commit has 0 new findings but unresolved 🔴 remain."""
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    line1 = f"{BOT_PREFIX}{who}{sha_s}기준 **문서 리뷰 미해결 리마인드**입니다.".strip()
    line2 = f"신규 지적은 없고, 이전 라운드의 필수 결정 **{len(prior_open)}건**이 아직 미해결 상태입니다."
    blocks = [f"{line1}\n{line2}", ""]
    top_blk = _render_doc_prior_open_block(
        prior_open,
        pending_decisions=pending_decisions,
        hard_ceiling_hit=hard_ceiling_hit,
    )
    if top_blk:
        blocks += [top_blk, ""]
    foreign_notice = _render_hold_blocker_notice(
        None, hold_blocker_refs, repo, head_sha, has_non_blocking=False, has_blocking=True,
    )
    if foreign_notice:
        blocks += [foreign_notice, ""]
    blocks.append(_doc_scope_footer(meta))
    blocks.append(_DOC_REPLY_GUIDE)
    if model_signature:
        blocks.append(model_signature)
    blocks.append(_prior_open_sentinel(len(prior_open)))
    ack_m = _foreign_ack_marker(
        foreign_ack_fps or [r.get("fp") for r in (hold_blocker_refs or []) if r.get("kind") == "foreign" and r.get("fp")]
    )
    if ack_m:
        blocks.append(ack_m)
    return "\n".join(blocks).rstrip()


def render_doc_foreign_ack(
    target,
    hold_blocker_refs: list[dict],
    *,
    repo: str = "",
    head_sha: str = "",
    mention: bool = True,
    meta: dict | None = None,
    blockers: list | None = None,
    model_signature: str = "",
    foreign_ack_fps: list[str] | None = None,
) -> str:
    """Standalone doc-review notice when 0 new findings exist but open foreign blocking findings hold approval."""
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    blks = list(blockers or [])
    foreign_only = (not blks) or blks == ["foreign_blocking_open"]
    line1 = f"{BOT_PREFIX}{who}{sha_s}기준 **자동 문서 리뷰**입니다.".strip()
    if foreign_only:
        line2 = "추가 필수 결정 지적은 없으며, 아래 타 리뷰어의 차단 지적이 해소되면 승인 가능합니다."
    else:
        reasons = ", ".join(db.BLOCKER_LABELS.get(b, b) for b in blks)
        line2 = f"신규 필수 결정 지적은 없으나, 아래 타 리뷰어 차단 지적 및 잔여 차단 조건({reasons}) 해소 전까지 승인을 보류합니다."
    blocks = [f"{line1}\n{line2}", ""]
    notice = _render_hold_blocker_notice(
        blks or ["foreign_blocking_open"], hold_blocker_refs, repo, head_sha,
        has_non_blocking=False, foreign_ack_only=True,
    )
    if notice:
        blocks += [notice, ""]
    blocks.append(_doc_scope_footer(meta))
    if model_signature:
        blocks.append(model_signature)
    ack_m = _foreign_ack_marker(
        foreign_ack_fps or [r.get("fp") for r in (hold_blocker_refs or []) if r.get("kind") == "foreign" and r.get("fp")]
    )
    if ack_m:
        blocks.append(ack_m)
    return "\n".join(blocks).rstrip()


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
    prior_open: list | None = None,
    pending_decisions: int = 0,
    hard_ceiling_hit: bool = False,
    model_signature: str = "",
    hold_blocker_refs: list[dict] | None = None,
    foreign_ack_fps: list[str] | None = None,
) -> str:
    """Collapsible scannable format for `doc` profile reviews (purpose guide + optional top unresolved block + summary table + deduped per-item <details>)."""
    prior_list = list(prior_open or [])
    if not findings and prior_list:
        return render_doc_reminder(
            target, prior_list,
            repo=repo, head_sha=head_sha, mention=mention, meta=meta,
            pending_decisions=pending_decisions, hard_ceiling_hit=hard_ceiling_hit,
            model_signature=model_signature,
            hold_blocker_refs=hold_blocker_refs,
            foreign_ack_fps=foreign_ack_fps,
        )
    if not findings and hold_blocker_refs:
        return render_doc_foreign_ack(
            target, hold_blocker_refs,
            repo=repo, head_sha=head_sha, mention=mention, meta=meta,
            model_signature=model_signature,
            foreign_ack_fps=foreign_ack_fps,
        )
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    blocking_n = sum(1 for f in findings if _doc_severity_badge(f)[1] == "필수 결정")
    should_n = len(findings) - blocking_n
    counts = []
    if blocking_n:
        counts.append(f"🔴 **필수 결정 {blocking_n}**")
    if should_n:
        counts.append(f"🟡 **권장 보완 {should_n}**")
    count_tail = f" — {' · '.join(counts)}" if counts else ""

    guide = _doc_mode_guide(meta)
    line1 = f"{BOT_PREFIX}{who}{sha_s}기준 **자동 문서 리뷰**입니다. *({guide})*".strip()
    clean_intro = _sanitize_inline_note(intro, limit=240)
    if prior_list:
        line2 = f"검토 결과 **신규 {len(findings)}건**{count_tail} *(이전 미해결 🔴 {len(prior_list)}건)*"
    else:
        line2 = f"검토 결과 **{len(findings)}건**{count_tail}"
    if clean_intro and not _is_near_duplicate(clean_intro, guide):
        line2 = f"{line2} · {clean_intro}"

    blocks = [f"{line1}\n{line2}", ""]
    top_blk = _render_doc_prior_open_block(
        prior_list,
        pending_decisions=pending_decisions,
        hard_ceiling_hit=hard_ceiling_hit,
    )
    if top_blk:
        blocks += [top_blk, ""]
    if circuit_breaker_banner:
        blocks += [circuit_breaker_banner, ""]
    if large_pr_notice:
        blocks += [large_pr_notice, ""]

    # Always show the scannable 4-column summary table (bold title + 1-line problem summary)
    # and track the exact problem text shown per item so <details> never repeats it verbatim.
    shown_problems: list[str] = []
    if findings:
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
            det = det if isinstance(det, dict) else {}
            cat_lbl = _DOC_CATEGORY_LABELS.get(str(det.get("category") or "").strip().lower(), "확인")
            raw_title = str(_row_field(f, "title", "") or "문서 확인 항목")
            t_cell = _doc_table_cell(raw_title, limit=72)
            p_raw = _sanitize_inline_note(_first_paragraph_summary(det.get("problem", ""), limit=140), limit=140)
            p_cell = _doc_table_cell(p_raw, limit=140)
            if p_cell and not _is_near_duplicate(p_raw, raw_title):
                issue_cell = f"**{t_cell}** — {p_cell}"
                shown_problems.append(p_raw)
            else:
                issue_cell = f"**{t_cell}**"
                shown_problems.append("")
            tbl.append(f"| {i} | {emoji} {grade} | {cat_lbl} | {issue_cell} |")
        blocks += ["\n".join(tbl), ""]

    plan = (meta or {}).get("doc_review_plan") if isinstance(meta, dict) else None
    allowed_paths = None
    if isinstance(plan, dict) and isinstance(plan.get("changed_files"), list) and plan["changed_files"]:
        allowed_paths = set(str(p).strip().lstrip("/") for p in plan["changed_files"] if p)

    for i, f in enumerate(findings, 1):
        shown_p = shown_problems[i - 1] if i - 1 < len(shown_problems) else ""
        blocks += [_doc_compact_item(
            i, f, repo=repo, head_sha=head_sha,
            allowed_paths=allowed_paths, shown_problem_in_table=shown_p,
        ), ""]

    foreign_notice = _render_hold_blocker_notice(
        None, hold_blocker_refs, repo, head_sha, has_non_blocking=False, has_blocking=True,
    )
    if foreign_notice:
        blocks += [foreign_notice, ""]

    blocks.append(_doc_scope_footer(meta))
    blocks.append(_DOC_REPLY_GUIDE)
    if model_signature:
        blocks.append(model_signature)
    if findings:
        blocks.append(_feedback_schema_marker(reviewer_login))
    if prior_list:
        blocks.append(_prior_open_sentinel(len(prior_list)))
    ack_m = _foreign_ack_marker(
        foreign_ack_fps or [r.get("fp") for r in (hold_blocker_refs or []) if r.get("kind") == "foreign" and r.get("fp")]
    )
    if ack_m:
        blocks.append(ack_m)
    return "\n".join(blocks).rstrip()


def _hybrid_circuit_breaker_banner(meta: dict, fresh_blocking_files: set[str] | None = None,
                                   *, gpolicy: dict | None = None) -> str:
    # S-2: intersect candidate circuit-breaker files with actually posted blocking files
    cb_files = meta.get("circuit_breaker_files") or []
    if fresh_blocking_files is not None:
        cb_files = [p for p in cb_files if p in fresh_blocking_files]
    if not cb_files:
        return ""
    gpolicy = gpolicy or guidelines.load_policy()
    msg = gpolicy["comment_intros"]["circuit_breaker"]
    files_md = ", ".join(f"`{p}`" for p in cb_files[:10])
    return f"> ⚠️ {msg}\n> - 반복 차단 파일: {files_md}\n{CIRCUIT_BREAKER_MARKER}"


COVERAGE_STATUS_MARKER = "<!-- hermes:coverage-status -->"


def _details_section(summary: str, items: list[str]) -> str:
    body = "\n".join(items)
    return f"<details>\n<summary>{summary}</summary>\n\n{body}\n\n</details>"


def _hybrid_large_notice(meta: dict, posted_bodies: list[str], *, gpolicy: dict | None = None) -> str:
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
    gpolicy = gpolicy or guidelines.load_policy()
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
    r"<!--|-->|hermes:|lookout:fb|lookout:relax|\[fb:|```+|</?(?:details|summary)(?:\b[^>]*>)?|[\x00-\x1f\x7f-\x9f]",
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
    intros: dict | None = None,
    foreign_ack_only: bool = False,
) -> str:
    who = _mention_prefix(target) if mention else ""
    sha_s = f"`{head_sha[:10]}` " if head_sha else ""
    if not fresh:
        if foreign_ack_only:
            blks = list(blockers or [])
            others = [b for b in blks if b != "foreign_blocking_open"]
            if not others:
                return f"{BOT_PREFIX}{who}{sha_s}기준으로 추가 차단 지적은 없으며, 아래 타 리뷰어의 차단 지적이 해소되면 승인 가능합니다."
            other_s = ", ".join(db.BLOCKER_LABELS.get(b, b) for b in others)
            return (
                f"{BOT_PREFIX}{who}{sha_s}기준으로 신규 차단 지적은 없으나, "
                f"아래 타 리뷰어 차단 지적 및 잔여 차단 조건({other_s}) 해소 전까지 승인을 보류합니다."
            )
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
    if intros is None and (has_blocking or lgtm_ready or fresh):
        try:
            intros = guidelines.load_policy()["comment_intros"]
        except (guidelines.GuidelineError, OSError, KeyError):
            # Posting may resume an older attempt after its policy becomes unavailable.
            pass
    if all_reminding and has_blocking:
        if intros:
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 {intros['reminder']}"
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 이전 라운드의 미해결 차단 항목을 다시 확인해 주세요."
    if has_blocking:
        if intros:
            return f"{BOT_PREFIX}{who}{sha_s}기준으로 {intros['blocking']}"
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 머지 전 확인·수정이 필요한 차단 항목을 정리했습니다."
    if lgtm_ready:
        if intros:
            message = intros["non_blocking_only"]
            if not message.startswith("LGTM with comments"):
                message = f"LGTM with comments — {message}"
            return f"{BOT_PREFIX}{who}{sha_s}기준 {message}"
        return f"{BOT_PREFIX}{who}{sha_s}기준 LGTM with comments — 머지를 막는 차단 결함은 없고, 참고용 비차단 의견만 남깁니다."
    held_msg = (
        (intros.get("non_blocking_held") if isinstance(intros, dict) else None)
        or "검토한 범위에서 신규 차단 결함은 없으며, 아래 항목은 머지 전 수정이 필수는 아닌 비차단 참고 사항입니다."
    )
    if blockers is None:
        return f"{BOT_PREFIX}{who}{sha_s}기준으로 {held_msg} (잔여 차단 조건 해소 전까지 승인을 보류합니다.)"
    return f"{BOT_PREFIX}{who}{sha_s}기준으로 {held_msg}"


def _collect_hold_blocker_refs(
    c,
    repo: str,
    pr: int,
    existing: list,
    my_login: str,
    blockers: list,
    *,
    include_foreign: bool = False,
) -> list[dict]:
    """Collect clickable GitHub links for open foreign/own blocking findings causing approval hold."""
    refs: list[dict] = []
    blk_set = set(blockers or [])
    if include_foreign or "foreign_blocking_open" in blk_set:
        for f in db.open_foreign_blocking_findings(c, repo, pr):
            matched_com, _own = _find_marker_owner_comment(f["fp"], existing, my_login)
            url = ""
            reviewer = ""
            if matched_com is not None:
                cand_url = _comment_url_for(repo, pr, matched_com)
                if cand_url.startswith("https://"):
                    url = cand_url
                reviewer = str(matched_com.get("login") or "").strip()
            if not url or not reviewer:
                try:
                    det = json.loads(f["body"]) if f["body"] else {}
                except (ValueError, TypeError):
                    det = {}
                if isinstance(det, dict):
                    if not url:
                        cand_saved = str(det.get("foreign_comment_url") or "").strip()
                        if cand_saved.startswith("https://"):
                            url = cand_saved
                    if not reviewer:
                        reviewer = str(det.get("foreign_reviewer") or "").strip()
            refs.append({
                "kind": "foreign",
                "fp": f["fp"] or "",
                "title": (f["title"] or "").strip() or "타 리뷰어 차단 지적",
                "url": url,
                "reviewer": reviewer,
                "file": f["file"] or "",
                "line": f["line"] or "",
            })
    if "open_blocking" in blk_set:
        for f in db.open_my_blocking_findings(c, repo, pr):
            cid = str(f["comment_id"] or "").strip()
            refs.append({
                "kind": "mine",
                "fp": f["fp"] or "",
                "title": (f["title"] or "").strip() or "이전 차단 지적",
                "url": cid if cid.startswith("https://") else "",
                "reviewer": "",
                "file": f["file"] or "",
                "line": f["line"] or "",
            })
    return refs


def _render_hold_blocker_notice(
    blockers: list | None,
    hold_blocker_refs: list[dict] | None,
    repo: str,
    head_sha: str,
    *,
    has_non_blocking: bool,
    has_blocking: bool = False,
    foreign_ack_only: bool = False,
) -> str:
    """Render a clear blockquote explaining why approval is held (with links to foreign/prior blockers)."""
    refs = list(hold_blocker_refs or [])
    blks = list(blockers or [])
    if has_blocking:
        refs = [r for r in refs if r.get("kind") == "foreign"]
        if not refs:
            return ""
        head_line = "> ⏸ **함께 확인이 필요한 타 리뷰어 차단 지적** (아래 지적도 함께 해소되어야 승인 가능합니다):"
    else:
        if not refs and not blks:
            return ""
        if has_non_blocking:
            foreign_only = (
                blks == ["foreign_blocking_open"]
                or (not blks and refs and all(r.get("kind") == "foreign" for r in refs))
            )
            if foreign_only:
                head_line = (
                    "> ⏸ **승인 보류 사유**: 아래 비차단 항목은 수정 필수가 아니며, "
                    "타 리뷰어의 아래 차단 지적이 해소되면 승인 가능합니다."
                )
            else:
                reasons = ", ".join(db.BLOCKER_LABELS.get(b, b) for b in blks)
                if reasons:
                    head_line = (
                        f"> ⏸ **승인 보류 사유**: 아래 비차단 항목은 수정 필수가 아니며, "
                        f"잔여 차단 조건({reasons}) 해소 전까지 승인을 보류합니다."
                    )
                else:
                    head_line = (
                        "> ⏸ **승인 보류 사유**: 아래 비차단 항목은 수정 필수가 아니며, "
                        "잔여 차단 조건 해소 전까지 승인을 보류합니다."
                    )
        else:
            if not refs:
                return ""
            foreign_only = (
                blks == ["foreign_blocking_open"]
                or (not blks and refs and all(r.get("kind") == "foreign" for r in refs))
            )
            if foreign_ack_only and foreign_only:
                head_line = "> ⏸ **해소 시 승인 가능한 타 리뷰어 차단 지적**:"
            elif foreign_ack_only and blks:
                reasons = ", ".join(db.BLOCKER_LABELS.get(b, b) for b in blks)
                head_line = f"> ⏸ **승인 보류 사유** ({reasons}):"
            else:
                head_line = "> ⏸ **미해결 차단 지적**:"

    lines = [head_line]
    for ref in refs:
        title = str(ref.get("title") or "").strip() or (
            "타 리뷰어 차단 지적" if ref.get("kind") == "foreign" else "이전 차단 지적"
        )
        url = str(ref.get("url") or "").strip()
        reviewer = str(ref.get("reviewer") or "").strip()
        kind = ref.get("kind")
        if kind == "foreign":
            who_tag = f"`{reviewer}` 리뷰" if reviewer else "타 리뷰어 리뷰"
            if url.startswith("https://"):
                lines.append(f"> - [{title}]({url}) ({who_tag})")
            elif ref.get("file"):
                loc = _github_loc_link(repo, head_sha, ref["file"], ref.get("line") or "")
                lines.append(f"> - {title} ({loc} · {who_tag})")
            else:
                lines.append(f"> - {title} ({who_tag})")
        else:
            if url.startswith("https://"):
                lines.append(f"> - [{title}]({url}) (이전 차단 지적)")
            elif ref.get("file"):
                loc = _github_loc_link(repo, head_sha, ref["file"], ref.get("line") or "")
                lines.append(f"> - {title} ({loc} · 이전 차단 지적)")
            else:
                lines.append(f"> - {title} (이전 차단 지적)")
    return "\n".join(lines)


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
    if detail.get("reopened_after_relax"):
        lines.append("   - **🔁 완화 수락 후 재발**: 이전 완화 수용 이후 변경된 코드(hunk)에서 동일 문제가 다시 확인되었습니다.")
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
        dev = detail.get("demote_evidence") or ""
        ev_s = f" `{dev}` —" if dev else ""
        demote_note = f" *(비차단 전환 사유:{ev_s} {_one_line(str(detail['demote_reason']), limit=140)})*"
    reopen_note = " *(🔁 완화 수락 후 재발 — 변경된 hunk 근거)*" if detail.get("reopened_after_relax") else ""
    body = f": {summary}" if summary else ""
    return f"- **{label} {title}** ({loc_link}){body}{reopen_note}{demote_note}\n{_marker(f['fp'])}"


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
    gpolicy: dict | None = None,
    hold_blocker_refs: list[dict] | None = None,
    foreign_ack_only: bool = False,
    foreign_ack_fps: list[str] | None = None,
) -> str:
    """Clean structured hybrid comment format: 🤖 prefix, SHA permalinks, compact non-blocking, 1-line unverified note."""
    blocking_rows = [f for f in findings if _is_blocking_row(f)]
    non_blocking_rows = [f for f in findings if not _is_blocking_row(f)]
    has_blocking = bool(blocking_rows)

    blocks = [
        _hybrid_intro_line(
            target, head_sha, findings,
            mention=mention, force=force, has_blocking=has_blocking,
            lgtm_ready=lgtm_ready, partial_review=bool(meta.get("partial_review")),
            blockers=blockers,
            intros=gpolicy["comment_intros"] if gpolicy else None,
            foreign_ack_only=foreign_ack_only,
        ),
        "",
    ]
    if not has_blocking and not lgtm_ready:
        hold_notice = _render_hold_blocker_notice(
            blockers, hold_blocker_refs, repo, head_sha,
            has_non_blocking=bool(non_blocking_rows),
            foreign_ack_only=foreign_ack_only,
        )
        if hold_notice:
            blocks += [hold_notice, ""]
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
        foreign_co_notice = _render_hold_blocker_notice(
            blockers, hold_blocker_refs, repo, head_sha,
            has_non_blocking=bool(non_blocking_rows),
            has_blocking=True,
        )
        if foreign_co_notice:
            blocks += [foreign_co_notice, ""]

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
    sig_line = format_model_signature_line(meta)
    if sig_line:
        blocks.append(sig_line)
    if hidden_large_marker:
        blocks.append(hidden_large_marker)
    ack_m = _foreign_ack_marker(
        foreign_ack_fps or [r.get("fp") for r in (hold_blocker_refs or []) if r.get("kind") == "foreign" and r.get("fp")]
    )
    if ack_m:
        blocks.append(ack_m)

    # Hidden opt-in feedback schema ONLY on comments containing blocking findings (never LGTM / non-blocking-only).
    if has_blocking:
        blocks.append(_feedback_schema_marker(reviewer_login))
    return "\n".join(blocks).rstrip()


_ISSUECOMMENT_ID_RE = re.compile(r"#issuecomment-(\d+)$")


def _index_section(f) -> str:
    try:
        bl = f["blocking_level"]
    except (KeyError, IndexError, TypeError):
        bl = None
    bl_s = str(bl or "").strip()
    if bl_s in ("", "blocking"):
        return "blocking"
    return "nit" if bl_s == "nit" else "non_blocking"


def posted_index_entries(findings, renderer: str) -> list[dict]:
    """M2: 렌더러가 본문에 찍는 순서·섹션·표시 번호를 그대로 번호표로 만든다.

    - hybrid: 차단은 렌더 순서대로 1..n, 비차단·nit 는 섹션 안에서 1..m(본문은 번호 없이 나열).
    - doc: 요약 표의 `#`(전역 1..n). 섹션은 `필수 결정`=blocking, 그 밖 non_blocking.
    - legacy: 전역 1..n. 섹션은 blocking_level.
    """
    rows = list(findings or [])
    out: list[dict] = []
    if renderer == "hybrid":
        blocking = [f for f in rows if _is_blocking_row(f)]
        rest = [f for f in rows if not _is_blocking_row(f)]
        for i, f in enumerate(blocking, 1):
            out.append({"section": "blocking", "display_no": i, "fp": f["fp"]})
        counters: dict[str, int] = {}
        for f in rest:
            sec = _index_section(f)
            counters[sec] = counters.get(sec, 0) + 1
            out.append({"section": sec, "display_no": counters[sec], "fp": f["fp"]})
        return out
    for i, f in enumerate(rows, 1):
        if renderer == "doc":
            sec = "blocking" if _doc_severity_badge(f)[1] == "필수 결정" else "non_blocking"
        else:
            sec = _index_section(f)
        out.append({"section": sec, "display_no": i, "fp": f["fp"]})
    return out


def _record_posted_index(c, card, rows, *, renderer: str, post_key: str, posted: bool) -> None:
    """M2: 게시/dry-run/silent 본문의 번호표를 기록한다. 실패해도 게시 흐름은 막지 않는다."""
    try:
        entries = posted_index_entries(rows, renderer)
        if not entries:
            return
        m = _ISSUECOMMENT_ID_RE.search(str(post_key or ""))
        db.record_posted_index(
            c, card["repo"], int(card["pr_number"]), post_key, entries,
            card_id=int(card["id"]), head_sha=card["head_sha"] or "", renderer=renderer,
            posted=posted, comment_id=(m.group(1) if m else ""),
        )
    except Exception as exc:  # noqa: BLE001 - index is advisory for relax inference only
        db.log_event(c, "posted_index_error", card["key"], {"error": str(exc)[:200]})


def _record_landed_index(c, card, pending: dict, url: str, landed: dict) -> None:
    """F02: nonce 로 착지를 복구한 게시물에도 일반 게시와 같은 번호표를 남긴다.

    전송 전에 `pending_post` 에 고정한 번호표를 우선 쓰고, 없으면(이전 버전 pending) 착지 본문을 역파싱한다.
    """
    try:
        if pending.get("reminder_only"):
            return
        entries = pending.get("posted_index")
        renderer = str(pending.get("index_renderer") or "")
        if not isinstance(entries, list) or not entries:
            from . import relax_infer  # lazy: relax_infer → relax → commenter
            renderer, entries = relax_infer.parse_index_from_body(str(landed.get("body") or ""))
            if not entries:
                return
        m = _ISSUECOMMENT_ID_RE.search(str(url or ""))
        db.record_posted_index(
            c, card["repo"], int(card["pr_number"]), url, entries,
            card_id=int(card["id"]), head_sha=str(pending.get("head") or card["head_sha"] or ""),
            renderer=renderer, posted=True, comment_id=(m.group(1) if m else str(landed.get("id") or "")),
        )
    except Exception as exc:  # noqa: BLE001 - index is advisory for relax inference only
        db.log_event(c, "posted_index_error", card["key"], {"error": str(exc)[:200]})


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

    is_gap_lens = meta.get("source") == "gap-lens-rereview" and isinstance(meta.get("gap_lens"), dict)
    db.complete_attempt(
        c, card["key"], file_diff_hashes=hashes, included_file_hashes=inc_hashes,
        merge_coverage=(not bool(meta.get("skip_new_exploration")) and not is_gap_lens),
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
    if is_gap_lens and not stale_head:
        from . import health
        glr = health.build_gap_lens_resolution(
            c, refreshed, meta, outcome=("blocked" if blockers else "cleared"),
        )
        if glr:
            meta["gap_lens_resolution"] = glr
            c.execute("UPDATE cards SET payload=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), card["id"]))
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
_DOC_PLAIN_PATH_RE = re.compile(
    r"(?:^|[\s`\"'(\[「])(\.?/?[A-Za-z0-9가-힣_./-]+\.(?:tsx|jsx|yaml|yml|md|feature|json|txt|csv|sql|py|ts|js|kt|swift|java))(?![A-Za-z0-9_])(?::L?\d+(?:[-–]\d+)?)?"
)
STALE_EXCEPTION_MAX_FILES = 20


_TRAILING_LINE_RE = re.compile(r":L?\d+(?:[-–]\d+)?$")


def normalize_doc_path(raw: str) -> str:
    """F7: Shared path normalization for closure `_nothing_changed` and new-commit touch checks."""
    p = str(raw or "").strip().strip("`")
    p = _TRAILING_LINE_RE.sub("", p)
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def extract_doc_paths_from_text(text: str) -> set[str]:
    """F7: Shared extraction of both `file:line` and plain `file.ext` paths from evidence text."""
    out: set[str] = set()
    if not isinstance(text, str) or not text:
        return out
    for m in _EVIDENCE_PATH_RE.finditer(text):
        p = normalize_doc_path(m.group(1))
        if p and re.search(r"[A-Za-z가-힣_]", p.rsplit("/", 1)[-1]):
            out.add(p)
    for m in _DOC_PLAIN_PATH_RE.finditer(text):
        p = normalize_doc_path(m.group(1))
        if p and not p.startswith("http") and ".." not in p.split("/"):
            out.add(p)
    return out


class _StaleCard(Exception):
    """정리하려던 카드가 그 사이 다른 작업자(monitor·운영자·다음 시도)에게 넘어갔다."""


def _blocking_target_paths(f) -> set[str] | None:
    """지적이 기대는 경로: 지적 file + 검증된 related + body 근거에 적힌 경로(S2 + F7).

    파일을 식별할 수 없으면 None — 그 지적에는 '무관 변경' 예외를 적용하지 않는다.
    """
    file = normalize_doc_path(f["file"] or "")
    paths: set[str] = set()
    if file and not file.startswith("<"):
        paths.add(file)
    try:
        detail = json.loads(f["body"]) if f["body"] else {}
    except ValueError:
        detail = {}
    if isinstance(detail, dict):
        # F7: validated `related` paths also belong to a finding's target paths so closure
        # re-runs when only the opposing doc in a cross-doc-drift finding is edited.
        rel_items = detail.get("related")
        if isinstance(rel_items, list):
            for item in rel_items:
                if not isinstance(item, dict):
                    continue
                rf = normalize_doc_path(item.get("file") or "")
                if rf and not rf.startswith("<") and not rf.startswith("http") and ".." not in rf.split("/"):
                    paths.add(rf)
        for key in ("evidence", "problem", "fix", "exit_criteria"):
            val = detail.get(key)
            if not isinstance(val, str):
                continue
            paths |= extract_doc_paths_from_text(val)
    return paths or None


def _path_hits(target: str, changed: set[str]) -> bool:
    norm = normalize_doc_path(target)
    if not norm:
        return False
    if norm in changed:
        return True
    if "/" not in norm:  # 근거에 basename 만 있으면 같은 이름의 변경 파일과 보수적으로 겹친다고 본다
        return any(p == norm or p.endswith("/" + norm) for p in changed)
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


def _comment_url_for(repo: str, pr: int, com: dict) -> str:
    url = str(com.get("html_url") or "").strip()
    if url:
        return url
    cid = com.get("id")
    if cid:
        return f"https://github.com/{repo}/pull/{pr}#issuecomment-{cid}"
    return "posted"


def _find_marker_owner_comment(fp: str, existing_comments: list, my_login: str) -> tuple[dict | None, str]:
    """M1-3 + F3: Return `(matching_comment, ownership)` where ownership is:
    - `'mine'`: matched comment belongs to `my_login`
    - `'foreign'`: matched comment belongs to another login (and `my_login` is known)
    - `'unknown'`: matched comment exists, but `my_login` is unavailable (never downgrade to `'exists'`)
    - `''`: no matching marker comment found
    """
    my_cf = (my_login or "").strip().casefold()
    first_other = None
    for com in existing_comments or []:
        body = com.get("body") or ""
        if not feedback.marker_matches(fp, body):
            continue
        login = str(com.get("login") or "").strip().casefold()
        if my_cf and login and login == my_cf:
            return com, "mine"
        if first_other is None:
            first_other = com
    if first_other is not None:
        if not my_cf:
            return first_other, "unknown"
        return first_other, "foreign"
    return None, ""


def _is_reopened_for_head(f, head: str) -> bool:
    """F10: True when this finding was reopened from `resolved` on `head` and must post fresh."""
    if not head:
        return False
    try:
        det = json.loads(f["body"]) if f["body"] else {}
    except (ValueError, TypeError):
        return False
    return isinstance(det, dict) and str(det.get("reopened_from_resolved") or "") == head


def _strip_reopened_flag(raw_body: str) -> str:
    try:
        det = json.loads(raw_body or "{}")
    except (ValueError, TypeError):
        return raw_body or ""
    if isinstance(det, dict) and "reopened_from_resolved" in det:
        det.pop("reopened_from_resolved", None)
        return json.dumps(det, ensure_ascii=False)
    return raw_body or ""


def _mark_rows(
    c,
    card,
    rows,
    *,
    comment_id: str,
    preserve_my_post: bool = True,
    init_judged_head: str = "",
    init_seen_reply: str | None = None,
) -> list[int]:
    """관측한 행 버전이 그대로일 때만 posted/<comment_id> 로 기록한다(카드·상태·comment_id CAS).

    M1 + F4 + F10 + S9: 이미 실제 GitHub 게시 이력(`is_my_post`)이 있는 행은 DRYRUN·SILENT·실제 재게시·
    응답 유실 복구 어느 경로에서도 원 댓글 URL을 덮어쓰지 않고 보존한다. 새 리마인드 댓글 URL은
    게시 이벤트에만 기록하며, 신규 게시 행만 `last_judged_head`/`last_seen_reply`를 초기화하고(M4)
    `reopened_from_resolved` 1회성 플래그를 정리한다(F10).
    """
    done = []
    ts = db.now()
    is_non_post_target = comment_id in db.NON_POST_COMMENT_IDS
    is_real_post_target = db.is_my_post(comment_id)
    for f in rows:
        orig_cid = f["comment_id"] or ""
        has_upd = ("updated_at" in f.keys()) and (f["updated_at"] is not None)
        upd_clause = " AND updated_at=?" if has_upd else ""
        upd_arg = (f["updated_at"],) if has_upd else ()
        if preserve_my_post and db.is_my_post(orig_cid):
            target_status = "unresolved" if is_non_post_target else "posted"
            cur = c.execute(
                "UPDATE findings SET status=?, updated_at=? "
                f"WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?{upd_clause}",
                (target_status, ts, f["id"], card["id"], f["status"], orig_cid, *upd_arg),
            )
            if cur.rowcount:
                done.append(int(f["id"]))
            continue
        new_body = _strip_reopened_flag(f["body"]) if is_real_post_target else f["body"]
        if is_real_post_target and init_judged_head:
            cur = c.execute(
                "UPDATE findings SET status='posted', comment_id=?, body=?, "
                "last_judged_head=COALESCE(NULLIF(last_judged_head,''), ?), "
                "last_seen_reply=COALESCE(last_seen_reply, ?), updated_at=? "
                f"WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?{upd_clause}",
                (comment_id, new_body, init_judged_head, init_seen_reply or "", ts,
                 f["id"], card["id"], f["status"], orig_cid, *upd_arg),
            )
        else:
            cur = c.execute(
                "UPDATE findings SET status='posted', comment_id=?, body=?, updated_at=? "
                f"WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?{upd_clause}",
                (comment_id, new_body, ts, f["id"], card["id"], f["status"], orig_cid, *upd_arg),
            )
        if cur.rowcount:
            done.append(int(f["id"]))
    return done


_POST_NONCE_RE = "<!-- hermes:post={} -->"
_IN_FLIGHT_LEASE_SEC = 300
_ACTIVE_PUBLISH_LOCK = threading.Lock()
_ACTIVE_PUBLISH_KEYS: set[tuple[str, int]] = set()
_ACTIVE_PUBLISH_FDS: dict[tuple[str, int], int] = {}


def _publish_key(c, card_id: int) -> tuple[str, int]:
    try:
        row = c.execute("PRAGMA database_list").fetchone()
        db_file = (row["file"] if row and "file" in row.keys() else (row[2] if row else "")) or ""
    except Exception:  # noqa: BLE001
        db_file = ""
    return (os.path.realpath(db_file) if db_file else f"mem:{id(c)}", int(card_id))


def _publish_lock_path(pub_key: tuple[str, int]) -> str | None:
    db_id, card_id = pub_key
    if not db_id or db_id.startswith("mem:"):
        return None
    lock_dir = os.path.join(os.path.dirname(db_id), ".publish-locks")
    os.makedirs(lock_dir, exist_ok=True)
    digest = hashlib.sha256(f"{db_id}:{card_id}".encode("utf-8")).hexdigest()[:32]
    return os.path.join(lock_dir, f"{digest}.lock")


def _acquire_publish_slot(pub_key: tuple[str, int]) -> bool:
    """R4-1: Acquire both in-process slot and cross-process OS advisory flock."""
    with _ACTIVE_PUBLISH_LOCK:
        if pub_key in _ACTIVE_PUBLISH_KEYS:
            return False
        lpath = _publish_lock_path(pub_key)
        fd = None
        if lpath:
            fd = os.open(lpath, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            _ACTIVE_PUBLISH_FDS[pub_key] = fd
        _ACTIVE_PUBLISH_KEYS.add(pub_key)
        return True


def _release_publish_slot(pub_key: tuple[str, int]) -> None:
    with _ACTIVE_PUBLISH_LOCK:
        _ACTIVE_PUBLISH_KEYS.discard(pub_key)
        fd = _ACTIVE_PUBLISH_FDS.pop(pub_key, None)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _is_publish_slot_active(pub_key: tuple[str, int]) -> bool:
    """R4-1: True if the card's publish slot is currently held in this process OR another live OS process."""
    with _ACTIVE_PUBLISH_LOCK:
        if pub_key in _ACTIVE_PUBLISH_KEYS:
            return True
        lpath = _publish_lock_path(pub_key)
        if not lpath or not os.path.exists(lpath):
            return False
        fd = os.open(lpath, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        return False


def _row_snapshots(rows) -> dict[str, dict]:
    """R4-3: Capture pre-POST finding version snapshots for lost-response recovery CAS."""
    out: dict[str, dict] = {}
    for f in rows:
        out[str(int(f["id"]))] = {
            "card_id": int(f["card_id"]),
            "status": f["status"],
            "comment_id": f["comment_id"] or "",
            "updated_at": f["updated_at"],
        }
    return out


def _apply_pending_snapshots(rows, snapshots) -> list:
    """R4-3: Overlay pre-POST snapshot fields onto rows so `_mark_rows` rejects rows mutated mid-POST."""
    if not isinstance(snapshots, dict) or not snapshots:
        return list(rows)
    out = []
    for f in rows:
        snap = snapshots.get(str(int(f["id"])))
        if isinstance(snap, dict):
            d = dict(f)
            if "card_id" in snap:
                d["card_id"] = snap["card_id"]
            if "status" in snap:
                d["status"] = snap["status"]
            if "comment_id" in snap:
                d["comment_id"] = snap["comment_id"]
            if "updated_at" in snap:
                d["updated_at"] = snap["updated_at"]
            out.append(d)
        else:
            out.append(f)
    return out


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
    gpolicy = review_store.attempt_guidelines(c, card) if hybrid else None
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
        # F4 + R4-5: 직전 전송(pending_post) 또는 소유권 확인 재시도(owner_check_pending)에서는
        # 조회 실패를 '댓글 없음'으로 오인하지 않고 strict 조회 실패 시 commenting에 머물러 재시도한다.
        if pending:
            existing = ghclient.list_review_comments_strict(repo, pr)
        elif meta.get("owner_check_pending"):
            try:
                existing = ghclient.list_review_comments_strict(repo, pr)
            except ghclient.GhError as e:
                db.log_event(c, "comment_comments_fetch_deferred", card["key"],
                             {"pending_post": False, "owner_check_pending": True,
                              "error": str(e)[:200]})
                return
        else:
            existing = ghclient.list_review_comments(repo, pr)
        existing = [
            com for com in existing
            if not ghclient.is_diagnostic_comment(com.get("body"))
            and not ghclient.is_relax_comment(com.get("body"))
        ]
        posted_bodies = [com["body"] for com in existing if com.get("body")]
        already = any("hermes:fp" in b for b in posted_bodies)

    if pending:
        p_nonce = str(pending.get("nonce") or "")
        pub_key = _publish_key(c, card["id"])
        if _is_publish_slot_active(pub_key):
            return
        marker = _POST_NONCE_RE.format(p_nonce)
        landed = next((com for com in existing if marker in (com.get("body") or "")), None)
        if landed is not None:
            # 성공 응답 유실: 이미 올라간 댓글을 재게시하지 않고 그 URL 로 기록만 마친다.
            url = (f"https://github.com/{repo}/pull/{pr}#issuecomment-{landed['id']}"
                   if landed.get("id") else "posted")
            ids = {int(x) for x in (pending.get("ids") or [])}
            landed_findings = [f for f in postable if int(f["id"]) in ids]
            snap_rows = _apply_pending_snapshots(landed_findings, pending.get("snapshots"))
            is_doc_rec = (not hybrid) and policy.get("profile_type") == "doc"
            init_reply = meta.get("verify_replies_digest")
            rec_status = ""
            with db.immediate_tx(c):
                cur_rec = c.execute("SELECT status, payload FROM cards WHERE id=?", (card["id"],)).fetchone()
                m_rec = json.loads(cur_rec["payload"]) if (cur_rec and cur_rec["payload"]) else {}
                if (not cur_rec or not isinstance(m_rec.get("pending_post"), dict)
                        or str(m_rec["pending_post"].get("nonce") or "") != p_nonce):
                    return
                rec_status = cur_rec["status"]
                marked = _mark_rows(
                    c, card, snap_rows, comment_id=url,
                    init_judged_head=(card["head_sha"] or "") if is_doc_rec else "",
                    init_seen_reply=(init_reply if isinstance(init_reply, str) else None) if is_doc_rec else None,
                )
                changed_rec = [f["fp"] for f in landed_findings if int(f["id"]) not in marked]
                if changed_rec:
                    db.log_event(c, "comment_post_recovered_row_changed", card["key"],
                                 {"fps": changed_rec, "url": url})
                if is_doc_rec:
                    db.set_last_published_head(
                        c, repo, pr, str(pending.get("head") or card["head_sha"] or ""), card_id=card["id"]
                    )
                if hybrid and pending.get("blocking_posted"):
                    c.execute(
                        "UPDATE review_attempts SET blocking_posted=1, updated_at=? WHERE attempt_id=?",
                        (db.now(), card["key"]),
                    )
                for k in ("force_post", "pending_post", "owner_check_pending",
                          "doc_reminder", "doc_reminder_plan", "doc_reminder_ready"):
                    m_rec.pop(k, None)
                c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                          (json.dumps(m_rec, ensure_ascii=False), db.now(), card["id"]))
                if not hybrid and rec_status not in ("lgtm", "archived", "done"):
                    db.set_status(c, card["id"], "commented")
                _record_landed_index(c, card, pending, url, landed)
                db.log_event(c, "comment_post_recovered", card["key"],
                             {"url": url, "ids": sorted(ids), "fps": [f["fp"] for f in landed_findings]})
            if hybrid and rec_status not in ("archived", "done"):
                _hybrid_terminal(c, card, policy, blocking_posted=bool(pending.get("blocking_posted")))
            return
        pending_at = float(pending.get("at") or 0)
        if pending.get("in_flight") and pending_at and (db.now() - pending_at) < _IN_FLIGHT_LEASE_SEC:
            return
        with db.immediate_tx(c):
            cur_clr = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
            if cur_clr and cur_clr["payload"]:
                m_clr = json.loads(cur_clr["payload"])
                if isinstance(m_clr.get("pending_post"), dict) and str(m_clr["pending_post"].get("nonce") or "") == p_nonce:
                    m_clr.pop("pending_post", None)
                    c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                              (json.dumps(m_clr, ensure_ascii=False), db.now(), card["id"]))
        db.log_event(c, "comment_post_retry", card["key"], {"nonce": p_nonce})

    is_doc = (not hybrid) and policy.get("profile_type") == "doc"
    my_login = ""
    if not silent:
        try:
            my_login = ghclient.my_login() or ""
        except Exception:  # noqa: BLE001
            my_login = ""

    # M5-1 + M1-3 + F3: DB 에 아무것도 쓰기 전에 메모리에서 소유권을 분류한다.
    existing_foreign = [f for f in postable if f["comment_id"] == "exists"]
    mine_kept = []
    mine_restored: list[tuple] = []  # (row, restored_url)
    unknown_owner = []
    new_dups = []
    foreign_meta_by_id: dict[int, tuple[str, str]] = {}
    fresh = []
    for f in postable:
        if f["comment_id"] == "exists":
            continue
        if db.is_my_post(f["comment_id"]):
            (fresh if force else mine_kept).append(f)
            continue
        # F10: 해결(resolved) 후 현 head에서 재발한 행은 과거 댓글 마커로 되돌리지 않고 신규로 게시한다.
        if _is_reopened_for_head(f, card["head_sha"] or ""):
            fresh.append(f)
            continue
        matched_com, ownership = _find_marker_owner_comment(f["fp"], existing, my_login)
        if matched_com is not None:
            if ownership == "mine":
                mine_restored.append((f, _comment_url_for(repo, pr, matched_com)))
            elif ownership == "foreign":
                new_dups.append(f)
                foreign_meta_by_id[int(f["id"])] = (
                    _comment_url_for(repo, pr, matched_com),
                    str(matched_com.get("login") or "").strip(),
                )
            else:
                # F3: my_login 실패로 소유자를 확정할 수 없으면 foreign('exists')로 덮어쓰지 않고 보류한다.
                unknown_owner.append(f)
        else:
            fresh.append(f)

    # M1-3: 내 계정 댓글에서 마커가 확인된 오염 행은 exists가 아니라 원 URL로 자가 치유한다.
    for row_f, orig_url in mine_restored:
        _mark_rows(c, card, [row_f], comment_id=orig_url, preserve_my_post=False)
        mine_kept.append(row_f)

    # R3-2 + R4-5: my_login 실패로 마커 소유자를 확정할 수 없으면 owner_check_pending을 남기고
    # commenting에 머물러 다음 재시도에서 반드시 strict 목록 조회로 소유권을 확정한 뒤 재개한다.
    if unknown_owner:
        db.merge_payload(c, card["id"], {"owner_check_pending": True})
        db.log_event(c, "comment_owner_retry_deferred", card["key"], {
            "unknown_fps": [f["fp"] for f in unknown_owner],
            "fresh_deferred": len(fresh),
            "mine_restored": len(mine_restored),
        })
        return
    if meta.get("owner_check_pending"):
        _pop_payload_keys(c, card["id"], "owner_check_pending")
        meta.pop("owner_check_pending", None)

    # F5 + S5: large PR split notice emitted once per PR via dedicated marker
    large_notice = _hybrid_large_notice(meta, posted_bodies, gpolicy=gpolicy) if hybrid else ""
    doc_prior_open = db.open_my_blocking_findings(c, repo, pr) if is_doc else []
    doc_reminder_plan = (
        meta.get("doc_reminder_plan")
        if (is_doc and isinstance(meta.get("doc_reminder_plan"), dict))
        else (meta.get("doc_reminder") if (is_doc and isinstance(meta.get("doc_reminder"), dict)) else None)
    )
    doc_reminder_only = bool(is_doc and (not fresh) and doc_reminder_plan and doc_prior_open)
    pre_open_foreign_blk = db.open_foreign_blocking_findings(c, repo, pr) if (hybrid or is_doc) else []
    pre_unacked_foreign = _unacked_foreign_blocking_findings(pre_open_foreign_blk, existing, my_login)

    if not fresh and not new_dups and not large_notice and not doc_reminder_only and not pre_unacked_foreign:
        if is_doc and (doc_reminder_plan or meta.get("doc_reminder_ready")):
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
        if meta.get("foreign_ack_ready"):
            _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        # M5-2 / S9 / F3: 실제 후보·마커 채택·규모 안내가 전혀 없는 순수 no-op.
        # 단 unknown_owner가 남아 있으면 소유권 미확정 재시도 대상이므로 절대 done으로 내리지 않는다.
        db.log_event(c, "comment_nothing_to_post", card["key"],
                     {"force": force, "postable": len(postable),
                      "held_author_decision": len(held),
                      "foreign_kept": len(existing_foreign),
                      "mine_kept": len(mine_kept),
                      "owner_unknown": len(unknown_owner),
                      "card_findings": len(db.findings_for_card(c, card["id"]))})
        if hybrid:
            _hybrid_terminal(c, card, policy, blocking_posted=False)
        elif (is_doc and not doc_prior_open and not held and not unknown_owner
              and not db.open_foreign_blocking_findings_count(c, repo, pr)):
            db.set_status(c, card["id"], policy["no_confirmed_terminal"])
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
    _record_foreign_origin(c, new_dups, foreign_meta_by_id)

    if hybrid and fresh:
        # Only fresh findings compete for the publication budget. Existing
        # markers and owner recovery must be resolved before choosing winners.
        dropped = verifier._enforce_post_verify_non_blocking_cap(
            c, card, gpolicy or guidelines.load_policy(), candidates=fresh,
        )
        fresh = [f for f in fresh if f["fp"] not in dropped]

    open_foreign_blk = db.open_foreign_blocking_findings(c, repo, pr) if (hybrid or is_doc) else []
    unacked_foreign_blk = _unacked_foreign_blocking_findings(open_foreign_blk, existing, my_login)
    foreign_ack_only = bool(
        (hybrid or is_doc) and not fresh and not large_notice and not doc_reminder_only and unacked_foreign_blk
    )

    if not fresh and not large_notice and not doc_reminder_only and not foreign_ack_only:
        if is_doc and (doc_reminder_plan or meta.get("doc_reminder_ready")):
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
        if meta.get("foreign_ack_ready"):
            _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        # 신규 중복만 받아 둔 경우(비차단만 있거나 이미 안내한 차단 집합) — 게시 0회.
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
        _hybrid_circuit_breaker_banner(meta, fresh_blocking_files=fresh_blocking_files, gpolicy=gpolicy)
        if (hybrid and has_blocking) else ""
    )
    subject = _review_subject(policy)
    mention = (
        (bool(fresh) or foreign_ack_only if hybrid else (bool(fresh) or doc_reminder_only or foreign_ack_only if is_doc else False))
        or force or (not already)
    )
    if hybrid:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent, pr_info=pr_info)
    else:
        targets = _resolve_mention_targets(repo, pr, meta, fetch=mention and not silent)
    lgtm_ready = False
    _index_renderer = "hybrid" if hybrid else ("doc" if is_doc else "legacy")
    foreign_ack_fps = [f["fp"] for f in open_foreign_blk if f["fp"]]
    if hybrid:
        canon = db.lgtm_blockers(c, card)
        lgtm_ready = (not has_blocking) and (not stale_exception) and (not canon)
        rev_login = my_login if (has_blocking and not silent) else ""
        blockers_list = canon + (["stale_head"] if stale_exception else [])
        hold_refs = (
            _collect_hold_blocker_refs(
                c, repo, pr, existing, my_login, blockers_list,
                include_foreign=bool(open_foreign_blk),
            )
            if ((not has_blocking and not lgtm_ready) or open_foreign_blk) else []
        )
        body = render_hybrid_bundle(
            targets, fresh,
            repo=repo, head_sha=card["head_sha"] or "", meta=meta,
            mention=mention, force=force, lgtm_ready=lgtm_ready,
            feedback_subject=_feedback_subject(policy, posted_bodies),
            large_pr_notice=large_notice,
            circuit_breaker_banner=cb_banner,
            reviewer_login=rev_login,
            blockers=blockers_list,
            stale_exception=stale_exception,
            gpolicy=gpolicy,
            hold_blocker_refs=hold_refs,
            foreign_ack_only=foreign_ack_only,
            foreign_ack_fps=foreign_ack_fps,
        )
    elif is_doc:
        rev_login = my_login if not silent else ""
        fresh_fps = {f["fp"] for f in fresh}
        prior_for_render = [r for r in doc_prior_open if r["fp"] not in fresh_fps]
        doc_slot = meta.get("doc_slot") if isinstance(meta.get("doc_slot"), dict) else {}
        hard_hit = bool(doc_slot.get("hard_ceiling_hit"))
        doc_foreign_refs = (
            _collect_hold_blocker_refs(
                c, repo, pr, existing, my_login, ["foreign_blocking_open"], include_foreign=True,
            )
            if open_foreign_blk else []
        )
        if foreign_ack_only:
            doc_blks = db.lgtm_blockers(c, card)
            body = render_doc_foreign_ack(
                targets, doc_foreign_refs,
                repo=repo, head_sha=card["head_sha"] or "",
                mention=mention, meta=meta, blockers=doc_blks,
                model_signature=format_model_signature_line(meta, card),
                foreign_ack_fps=foreign_ack_fps,
            )
        elif doc_reminder_only:
            body = render_doc_reminder(
                targets, doc_prior_open,
                repo=repo, head_sha=card["head_sha"] or "",
                mention=mention, meta=meta, model_signature=format_model_signature_line(meta, card),
                pending_decisions=len(held), hard_ceiling_hit=hard_hit,
                hold_blocker_refs=doc_foreign_refs, foreign_ack_fps=foreign_ack_fps,
            )
        else:
            body = render_doc_bundle(
                targets, fresh,
                repo=repo, head_sha=card["head_sha"] or "",
                mention=mention, intro=intro,
                meta=meta, model_signature=format_model_signature_line(meta, card), reviewer_login=rev_login,
                large_pr_notice=large_notice,
                circuit_breaker_banner=cb_banner,
                prior_open=prior_for_render,
                pending_decisions=len(held),
                hard_ceiling_hit=hard_hit,
                hold_blocker_refs=doc_foreign_refs, foreign_ack_fps=foreign_ack_fps,
            )
    else:
        body = render_bundle(targets, fresh, mention=mention, intro=intro,
                             subject=subject,
                             feedback_subject=_feedback_subject(policy, posted_bodies),
                             large_pr_notice=large_notice,
                             circuit_breaker_banner=cb_banner,
                             model_signature=format_model_signature_line(meta, card))
    if hybrid and meta.get("hybrid_attempt_seq"):
        review_store.write_turn_text(repo, pr, int(meta["hybrid_attempt_seq"]), "comment-draft.md", body + "\n")
    fps = [f["fp"] for f in fresh]
    actually_posted = False
    roundtrip_blocking = hybrid and _roundtrip_blocking(card, fresh_blocking_rows)

    is_own_pr = False
    if hybrid and lgtm_ready and policy.get("approval_allowed"):
        try:
            is_own_pr = bool(meta.get("author")) and meta.get("author") == (my_login or ghclient.my_login())
        except Exception:  # noqa: BLE001 - best-effort check
            is_own_pr = False
    # H1 + B8: dry_run_comments / dry_run_approve / silent 정책이면 defer하지 않고 정상 경로 사용.
    # dry_run_approve=True 에서 비차단을 approve로 미루면 approver가 DRYRUN 처리해 작성자에게 전달되지 않는다.
    # 규모 이슈(large_pr_notice)는 비차단이므로 통합 Approve 본문에 함께 언급하기 위해 defer한다.
    defer_to_approve = bool(
        hybrid and lgtm_ready and policy.get("approval_allowed")
        and not CFG.get("dry_run_approve")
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
        if not doc_reminder_only and not foreign_ack_only:
            _record_posted_index(c, card, fresh, renderer=_index_renderer, post_key=f"silent:{card['key']}", posted=False)
        if is_doc:
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
        _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        db.log_event(c, "comment_silent", card["key"], {"fps": fps, "body": body, "foreign_ack_only": foreign_ack_only})
    elif effective_dry_run:
        _mark_rows(c, card, fresh, comment_id="DRYRUN")
        if not doc_reminder_only and not foreign_ack_only:
            _record_posted_index(c, card, fresh, renderer=_index_renderer, post_key=f"dryrun:{card['key']}", posted=False)
        if is_doc:
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan")
            if doc_reminder_only:
                # F1: commenter가 DRYRUN을 완료한 리마인드만 doc_reminder_ready로 게시 대기를 발급한다.
                db.merge_payload(c, card["id"], {"doc_reminder_ready": {
                    "head": card["head_sha"] or "",
                    "fps": [r["fp"] for r in doc_prior_open],
                    "count": len(doc_prior_open),
                }})
            else:
                _pop_payload_keys(c, card["id"], "doc_reminder_ready")
        if foreign_ack_only:
            db.merge_payload(c, card["id"], {"foreign_ack_ready": {
                "head": card["head_sha"] or "",
                "fps": foreign_ack_fps,
                "count": len(foreign_ack_fps),
            }})
        else:
            _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        db.log_event(c, "comment_dryrun", card["key"],
                     {"fps": fps, "body": body, "reminder_only": doc_reminder_only, "foreign_ack_only": foreign_ack_only})
    else:
        # F4 + R3-1 + R3-4: PR 단위 하드 상한(in-flight 포함) 검사·nonce 선점·전송·단일 트랜잭션 정산.
        pub_key = _publish_key(c, card["id"])
        if not _acquire_publish_slot(pub_key):
            return
        try:
            nonce = uuid.uuid4().hex[:16]
            shrank = False
            with db.immediate_tx(c):
                cur_row = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if not cur_row or cur_row["status"] != "commenting":
                    return
                cur_meta = json.loads(cur_row["payload"]) if cur_row["payload"] else {}
                if isinstance(cur_meta.get("pending_post"), dict):
                    return
                if is_doc and not doc_reminder_only and not foreign_ack_only:
                    kept_fresh, ceiling_deferred = _cap_doc_fresh_by_hard_ceiling(
                        c, repo, pr, policy, fresh, exclude_card_id=card["id"]
                    )
                    if ceiling_deferred:
                        shrank = True
                        ts_def = db.now()
                        for df in ceiling_deferred:
                            c.execute(
                                "UPDATE findings SET status='superseded', updated_at=? "
                                "WHERE id=? AND card_id=? AND status=? AND COALESCE(comment_id,'')=?",
                                (ts_def, df["id"], card["id"], df["status"], df["comment_id"] or ""),
                            )
                        db.log_event(c, "comment_ceiling_deferred", card["key"],
                                     {"fps": [df["fp"] for df in ceiling_deferred]})
                        fresh = kept_fresh
                        fps = [f["fp"] for f in fresh]
                        if not fresh and not large_notice:
                            if doc_reminder_plan and doc_prior_open:
                                doc_reminder_only = True
                            else:
                                _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
                                db.set_status(c, card["id"], "commented")
                                return
                cur_meta["pending_post"] = {
                    "nonce": nonce,
                    "ids": [int(f["id"]) for f in fresh],
                    "blocking_ids": [int(f["id"]) for f in fresh if _is_blocking_row(f)],
                    "snapshots": _row_snapshots(fresh),
                    "head": card["head_sha"] or "",
                    "index_renderer": _index_renderer,
                    "posted_index": posted_index_entries(fresh, _index_renderer),
                    "reminder_only": bool(doc_reminder_only),
                    "foreign_ack_only": bool(foreign_ack_only),
                    "blocking_posted": bool(roundtrip_blocking),
                    "in_flight": True,
                    "at": db.now(),
                }
                c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                          (json.dumps(cur_meta, ensure_ascii=False), db.now(), card["id"]))
                meta = cur_meta
            if is_doc and shrank:
                fresh_fps = {f["fp"] for f in fresh}
                prior_for_render = [r for r in doc_prior_open if r["fp"] not in fresh_fps]
                hard_hit_now = True
                if doc_reminder_only:
                    body = render_doc_reminder(
                        targets, doc_prior_open,
                        repo=repo, head_sha=card["head_sha"] or "",
                        mention=mention, meta=meta, model_signature=format_model_signature_line(meta, card),
                        pending_decisions=len(held), hard_ceiling_hit=hard_hit_now,
                    )
                else:
                    body = render_doc_bundle(
                        targets, fresh,
                        repo=repo, head_sha=card["head_sha"] or "",
                        mention=mention, intro=intro,
                        meta=meta, model_signature=format_model_signature_line(meta, card), reviewer_login=my_login,
                        large_pr_notice=large_notice,
                        circuit_breaker_banner=cb_banner,
                        prior_open=prior_for_render,
                        pending_decisions=len(held),
                        hard_ceiling_hit=hard_hit_now,
                    )
            try:
                out = ghclient.pr_comment(repo, pr, body + "\n" + _POST_NONCE_RE.format(nonce))
            except Exception:
                with db.immediate_tx(c):
                    cur_err = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
                    if cur_err and cur_err["payload"]:
                        try:
                            m_err = json.loads(cur_err["payload"])
                            if isinstance(m_err.get("pending_post"), dict) and str(m_err["pending_post"].get("nonce") or "") == nonce:
                                m_err["pending_post"]["in_flight"] = False
                                c.execute("UPDATE cards SET payload=? WHERE id=?",
                                          (json.dumps(m_err, ensure_ascii=False), card["id"]))
                        except ValueError:
                            pass
                raise
            init_reply = meta.get("verify_replies_digest")
            settled_archived = False
            with db.immediate_tx(c):
                cur_after = c.execute("SELECT status, payload FROM cards WHERE id=?", (card["id"],)).fetchone()
                m_after = json.loads(cur_after["payload"]) if (cur_after and cur_after["payload"]) else {}
                if (not cur_after or not isinstance(m_after.get("pending_post"), dict)
                        or str(m_after["pending_post"].get("nonce") or "") != nonce):
                    db.log_event(c, "comment_post_nonce_mismatch", card["key"], {"nonce": nonce, "url": out})
                    return
                settled_archived = cur_after["status"] in ("archived", "done")
                _mark_rows(
                    c, card, fresh, comment_id=out or "posted",
                    init_judged_head=(card["head_sha"] or "") if is_doc else "",
                    init_seen_reply=(init_reply if isinstance(init_reply, str) else None) if is_doc else None,
                )
                if out and not doc_reminder_only and not foreign_ack_only:
                    _record_posted_index(c, card, fresh, renderer=_index_renderer, post_key=out, posted=True)
                if is_doc:
                    db.set_last_published_head(c, repo, pr, card["head_sha"] or "", card_id=card["id"])
                for k in ("pending_post", "owner_check_pending", "doc_reminder", "doc_reminder_plan", "doc_reminder_ready", "foreign_ack_ready"):
                    m_after.pop(k, None)
                if force:
                    m_after.pop("force_post", None)
                c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                          (json.dumps(m_after, ensure_ascii=False), db.now(), card["id"]))
                # R4-6: POST 도중 운영자가 보관(archived)·종료한 카드는 자동 게시 정산 시에도 되살리지 않는다.
                if not hybrid and cur_after["status"] not in ("lgtm", "archived", "done"):
                    db.set_status(c, card["id"], "commented")
                db.log_event(c, "comment_posted", card["key"],
                             {"fps": fps, "url": out, "body": body, "reminder_only": doc_reminder_only, "foreign_ack_only": foreign_ack_only})
            actually_posted = True
        finally:
            _release_publish_slot(pub_key)
    if force:  # 1회성 플래그 — 게시(또는 정책상 기록)가 확정된 뒤에만 소진
        _pop_payload_keys(c, card["id"], "force_post")

    if hybrid:
        # S2 + M-1 A-1 + S-B: count toward roundtrip_count only when actually posted (or opt-in dryrun)
        # AND at least one blocking finding is NOT a first-look finding created on THIS head
        # (reminders of an unresolved first-look finding on later heads DO count toward roundtrip_count).
        count_for_roundtrip = roundtrip_blocking and (
            actually_posted or bool(CFG.get("count_dryrun_roundtrip", False))
        )
        if actually_posted and settled_archived:
            if count_for_roundtrip:
                c.execute(
                    "UPDATE review_attempts SET blocking_posted=1, updated_at=? WHERE attempt_id=?",
                    (db.now(), card["key"]),
                )
        else:
            _hybrid_terminal(c, card, policy, blocking_posted=count_for_roundtrip, pr_info=pr_info)
    elif not actually_posted:
        cur_end = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
        if cur_end and cur_end["status"] not in ("lgtm", "archived", "done"):
            db.set_status(c, card["id"], "commented")


def _valid_doc_reminder_ready(c, card, meta: dict, doc_prior_open: list) -> dict | None:
    """F1: Return `doc_reminder_ready` only when it belongs to this head, at least one of its
    recorded fps is still open, this head has not already been published, and no newer active
    review card supersedes this card.
    """
    ready = meta.get("doc_reminder_ready")
    if not isinstance(ready, dict):
        return None
    head = card["head_sha"] or ""
    if (ready.get("head") or "") != head:
        return None
    if db.get_last_published_head(c, card["repo"], card["pr_number"]) == head:
        return None
    newer = c.execute(
        """SELECT 1 FROM cards
           WHERE repo=? AND pr_number=? AND kind='review' AND id>? AND status!='archived'
           LIMIT 1""",
        (card["repo"], card["pr_number"], card["id"]),
    ).fetchone()
    if newer is not None:
        return None
    ready_fps = {str(x) for x in (ready.get("fps") or []) if x}
    open_fps = {str(r["fp"]) for r in doc_prior_open if r["fp"]}
    if not (ready_fps & open_fps):
        return None
    return ready


def _valid_foreign_ack_ready(c, card, meta: dict, open_foreign_blk: list) -> dict | None:
    """Return `foreign_ack_ready` only when it belongs to this head, at least one recorded
    foreign blocking fp is still open, and no newer active review card supersedes this card.
    """
    ready = meta.get("foreign_ack_ready")
    if not isinstance(ready, dict):
        return None
    head = card["head_sha"] or ""
    if (ready.get("head") or "") != head:
        return None
    newer = c.execute(
        """SELECT 1 FROM cards
           WHERE repo=? AND pr_number=? AND kind='review' AND id>? AND status!='archived'
           LIMIT 1""",
        (card["repo"], card["pr_number"], card["id"]),
    ).fetchone()
    if newer is not None:
        return None
    ready_fps = {str(x) for x in (ready.get("fps") or []) if x}
    open_fps = {str(r["fp"]) for r in (open_foreign_blk or []) if r["fp"]}
    if not (ready_fps & open_fps):
        return None
    return ready


def _cap_doc_fresh_by_hard_ceiling(
    c, repo: str, pr: int, policy: dict, fresh: list, *, exclude_card_id: int | None = None
) -> tuple[list, list]:
    """F5 + R3-4: Enforce `hard_open_blocking_ceiling` across PR-wide open AND in-flight blocking findings."""
    hard_ceiling = 10 if policy.get("hard_open_blocking_ceiling") is None else max(0, int(policy["hard_open_blocking_ceiling"]))
    u_now = db.open_my_blocking_count(c, repo, pr) + db.in_flight_blocking_count(
        c, repo, pr, exclude_card_id=exclude_card_id
    )
    room = max(0, hard_ceiling - u_now)
    kept, deferred = [], []
    blk_used = 0
    for f in fresh:
        if _is_blocking_row(f):
            if blk_used < room:
                kept.append(f)
                blk_used += 1
            else:
                deferred.append(f)
        else:
            kept.append(f)
    return kept, deferred


def _recoverable_pending_rows(c, card_id: int, ids: set[int]) -> list:
    """Return finding rows for a card that belong to `pending_post.ids` and are still awaiting URL settlement."""
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    return c.execute(
        f"""SELECT * FROM findings
            WHERE card_id=? AND id IN ({ph})
              AND status IN ('posted','confirmed','unresolved')
              AND (comment_id IS NULL OR comment_id='' OR comment_id IN ('DRYRUN','SILENT'))
            ORDER BY id""",
        (card_id, *sorted(ids)),
    ).fetchall()


def publish_dryrun(c, card) -> bool:
    """Operator override: publish a previously rendered dry-run bundle (hybrid-aware, S3, F1–F5, R3-1–R3-4).

    F1 + R3-1: 최신 카드 상태(진행 중·archived·silent 차단, 단 archived 카드의 미정산 `pending_post`
        원격 착지 복구는 상태를 되살리지 않고 정산), 최신 시도·토큰 유효성, doc PR 상태(OPEN·명시적
        `isDraft is False`·head 일치) 검증.
    F2 + R3-1: 동일 카드 프로세스 내 슬롯 락 + DB `in_flight` 리스 + 단일 `immediate_tx` nonce CAS 정산으로
        장기 전송 중복·응답 유실·보관 경합을 차단한다.
    F3: 최초 댓글 목록 조회도 strict 경로를 사용하고, `my_login`/조회 실패 시 소유권 미확정 보호.
    F5 + R3-4: 선점 시점의 `U + in_flight_blocking_count`를 재확인해 PR 단위 상한 초과를 원천 차단한다.
    """
    latest = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
    if not latest or latest["kind"] != "review":
        return False
    card = latest
    repo, pr = card["repo"], card["pr_number"]
    policy = profiles.policy_from_card(card)
    meta = json.loads(card["payload"]) if card["payload"] else {}
    hybrid = profiles.pipeline_of(card, policy) == "hybrid"
    gpolicy = review_store.attempt_guidelines(c, card) if hybrid else None
    is_doc = (not hybrid) and policy.get("profile_type") == "doc"
    intro = meta.get("intro", "")
    pub_key = _publish_key(c, card["id"])
    pending = meta.get("pending_post") if isinstance(meta.get("pending_post"), dict) else None

    if not pending:
        if card["status"] not in ("commented", "lgtm", "done") or policy.get("comment_policy") == "silent":
            return False
        if settings.is_post_paused(c):
            db.log_event(c, "publish_dryrun_refused", card["key"], {"decision": "post_paused"})
            return False
    elif _is_publish_slot_active(pub_key):
        # R3-1: 같은 카드의 전송이 현재 프로세스에서 아직 진행 중이면 경과 시간과 무관하게 중복 금지.
        return False

    # F2 + F3: 최초 조회 포함 항상 strict 경로로 원격 댓글을 조회해 조회 실패를 '댓글 없음'으로 오인하지 않는다.
    try:
        existing = ghclient.list_review_comments_strict(repo, pr)
    except ghclient.GhError as e:
        db.log_event(c, "publish_dryrun_refused", card["key"], {"decision": "comments_fetch_failed", "error": str(e)})
        return False
    existing = [
        com for com in existing
        if not ghclient.is_diagnostic_comment(com.get("body"))
        and not ghclient.is_relax_comment(com.get("body"))
    ]
    posted_bodies = [com["body"] for com in existing if com.get("body")]

    if pending:
        p_nonce = str(pending.get("nonce") or "")
        marker = _POST_NONCE_RE.format(p_nonce)
        landed = next((com for com in existing if marker in (com.get("body") or "")), None)
        if landed is not None:
            url = _comment_url_for(repo, pr, landed)
            ids = {int(x) for x in (pending.get("ids") or [])}
            init_reply = meta.get("verify_replies_digest")
            settled = False
            landed_fps: list[str] = []
            with db.immediate_tx(c):
                cur_rec = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                if cur_rec:
                    m_rec = json.loads(cur_rec["payload"]) if cur_rec["payload"] else {}
                    if isinstance(m_rec.get("pending_post"), dict) and str(m_rec["pending_post"].get("nonce") or "") == p_nonce:
                        m_rec_pending = dict(m_rec["pending_post"])
                        landed_findings = _recoverable_pending_rows(c, card["id"], ids)
                        snap_rows = _apply_pending_snapshots(landed_findings, m_rec["pending_post"].get("snapshots"))
                        landed_fps = [f["fp"] for f in landed_findings]
                        marked = _mark_rows(
                            c, cur_rec, snap_rows, comment_id=url,
                            init_judged_head=(cur_rec["head_sha"] or "") if is_doc else "",
                            init_seen_reply=(init_reply if isinstance(init_reply, str) else None) if is_doc else None,
                        )
                        changed_rec = [f["fp"] for f in landed_findings if int(f["id"]) not in marked]
                        if changed_rec:
                            db.log_event(c, "comment_post_recovered_row_changed", cur_rec["key"],
                                         {"fps": changed_rec, "url": url})
                        if is_doc:
                            db.set_last_published_head(
                                c, repo, pr, str(pending.get("head") or cur_rec["head_sha"] or ""),
                                card_id=cur_rec["id"],
                            )
                        if hybrid and pending.get("blocking_posted"):
                            c.execute(
                                "UPDATE review_attempts SET blocking_posted=1, updated_at=? WHERE attempt_id=?",
                                (db.now(), cur_rec["key"]),
                            )
                        for k in ("pending_post", "doc_reminder", "doc_reminder_plan", "doc_reminder_ready"):
                            m_rec.pop(k, None)
                        c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                                  (json.dumps(m_rec, ensure_ascii=False), db.now(), cur_rec["id"]))
                        # F1: 보관(archived)·종료 카드는 복구 정산 시에도 상태를 절대 되살리지 않는다.
                        if cur_rec["status"] not in ("lgtm", "archived", "done"):
                            db.set_status(c, cur_rec["id"], "commented")
                        _record_landed_index(c, cur_rec, m_rec_pending, url, landed)
                        db.log_event(c, "comment_post_recovered", cur_rec["key"],
                                     {"url": url, "ids": sorted(ids), "fps": landed_fps,
                                      "reminder_only": bool(pending.get("reminder_only"))})
                        settled = True
            return settled
        pending_at = float(pending.get("at") or 0)
        if _is_publish_slot_active(pub_key) or (
            pending.get("in_flight") and pending_at and (db.now() - pending_at) < _IN_FLIGHT_LEASE_SEC
        ):
            return False
        # R3-1: 동일 nonce CAS로만 미착지 pending_post를 정리한다.
        cleared_pending = False
        with db.immediate_tx(c):
            cur_clr = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
            if cur_clr and cur_clr["payload"]:
                m_clr = json.loads(cur_clr["payload"])
                if isinstance(m_clr.get("pending_post"), dict) and str(m_clr["pending_post"].get("nonce") or "") == p_nonce:
                    if m_clr["pending_post"].get("in_flight") and (db.now() - float(m_clr["pending_post"].get("at") or 0)) < _IN_FLIGHT_LEASE_SEC:
                        return False
                    m_clr.pop("pending_post", None)
                    c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                              (json.dumps(m_clr, ensure_ascii=False), db.now(), card["id"]))
                    cleared_pending = True
        if cleared_pending:
            db.log_event(c, "comment_post_retry", card["key"], {"nonce": p_nonce, "source": "publish_dryrun"})
        if card["status"] not in ("commented", "lgtm", "done") or policy.get("comment_policy") == "silent":
            return False
        if settings.is_post_paused(c):
            db.log_event(c, "publish_dryrun_refused", card["key"], {"decision": "post_paused"})
            return False

    dry = db.publishable_dryrun_findings(c, card["id"])
    try:
        my_login = ghclient.my_login() or ""
    except Exception:  # noqa: BLE001
        my_login = ""
    already_large = any(LARGE_PR_NOTICE_MARKER in b for b in posted_bodies)
    large_notice = (
        _hybrid_large_notice(meta, posted_bodies, gpolicy=gpolicy)
        if hybrid and (dry or not already_large) else ""
    )
    doc_prior_open = db.open_my_blocking_findings(c, repo, pr) if is_doc else []
    doc_reminder_ready = _valid_doc_reminder_ready(c, card, meta, doc_prior_open) if is_doc else None
    has_doc_reminder = bool(doc_reminder_ready and doc_prior_open)
    open_foreign_blk = db.open_foreign_blocking_findings(c, repo, pr) if (hybrid or is_doc) else []
    foreign_ack_ready = _valid_foreign_ack_ready(c, card, meta, open_foreign_blk) if (hybrid or is_doc) else None
    has_foreign_ack = bool(foreign_ack_ready and open_foreign_blk)
    if not dry and not large_notice and not has_doc_reminder and not has_foreign_ack:
        if is_doc and (meta.get("doc_reminder_ready") or meta.get("doc_reminder")):
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
        if meta.get("foreign_ack_ready"):
            _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        return False

    already = any("hermes:fp" in b for b in posted_bodies)
    fresh = []
    new_dups = []
    foreign_meta_by_id: dict[int, tuple[str, str]] = {}
    mine_restored: list[tuple] = []
    unknown_owner = []
    for f in dry:
        if _is_reopened_for_head(f, card["head_sha"] or ""):
            fresh.append(f)
            continue
        matched_com, ownership = _find_marker_owner_comment(f["fp"], existing, my_login)
        if matched_com is not None:
            if ownership == "mine":
                mine_restored.append((f, _comment_url_for(repo, pr, matched_com)))
            elif ownership == "foreign":
                new_dups.append(f)
                foreign_meta_by_id[int(f["id"])] = (
                    _comment_url_for(repo, pr, matched_com),
                    str(matched_com.get("login") or "").strip(),
                )
            else:
                unknown_owner.append(f)
        else:
            fresh.append(f)

    if unknown_owner and not fresh and not large_notice and not has_doc_reminder and not has_foreign_ack:
        db.log_event(c, "publish_dryrun_refused", card["key"],
                     {"decision": "my_login_unavailable", "unknown_fps": [f["fp"] for f in unknown_owner]})
        return False

    # M5 + F1 + R3-1: PR 상태 가드 (doc은 OPEN · 명시적 isDraft is False · headRefOid == card.head_sha 모두 필수).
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
    elif is_doc:
        try:
            pr_info = ghclient.pr_view(repo, pr)
        except ghclient.GhError as e:
            db.log_event(c, "publish_dryrun_refused", card["key"], {"decision": "pr_view_failed", "error": str(e)})
            return False
        if (not isinstance(pr_info, dict)
                or pr_info.get("state") != "OPEN"
                or pr_info.get("isDraft") is not False
                or not pr_info.get("headRefOid")
                or pr_info.get("headRefOid") != (card["head_sha"] or "")):
            db.log_event(c, "publish_dryrun_refused", card["key"], {
                "decision": "pr_not_open_or_head_moved",
                "state": (pr_info or {}).get("state") if isinstance(pr_info, dict) else "",
                "is_draft": (pr_info or {}).get("isDraft") if isinstance(pr_info, dict) else None,
                "new_head": (pr_info or {}).get("headRefOid") if isinstance(pr_info, dict) else "",
            })
            return False

    for row_f, orig_url in mine_restored:
        _mark_rows(c, card, [row_f], comment_id=orig_url, preserve_my_post=False)
    _mark_rows(c, card, new_dups, comment_id="exists")
    _record_foreign_origin(c, new_dups, foreign_meta_by_id)
    if is_doc:
        doc_prior_open = db.open_my_blocking_findings(c, repo, pr)
        doc_reminder_ready = _valid_doc_reminder_ready(c, card, meta, doc_prior_open)
        has_doc_reminder = bool(doc_reminder_ready and doc_prior_open)
    if hybrid or is_doc:
        open_foreign_blk = db.open_foreign_blocking_findings(c, repo, pr)
        unacked_foreign_blk = _unacked_foreign_blocking_findings(open_foreign_blk, existing, my_login)
        foreign_ack_ready = _valid_foreign_ack_ready(c, card, meta, open_foreign_blk)
        has_foreign_ack = bool(
            open_foreign_blk and (foreign_ack_ready or (new_dups and unacked_foreign_blk))
        )
    else:
        open_foreign_blk = []
        has_foreign_ack = False
    if not fresh and not large_notice and not has_doc_reminder and not has_foreign_ack:
        # R3-2: 과거 마커 복원(mine_restored)만으로 POST 0회 상태에서 last_published_head를 이동하지 않는다.
        if is_doc and (meta.get("doc_reminder_ready") or meta.get("doc_reminder")):
            _pop_payload_keys(c, card["id"], "doc_reminder", "doc_reminder_plan", "doc_reminder_ready")
        if meta.get("foreign_ack_ready"):
            _pop_payload_keys(c, card["id"], "foreign_ack_ready")
        cur_chk = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
        if cur_chk and cur_chk["status"] not in ("lgtm", "archived", "done"):
            db.set_status(c, card["id"], "commented")
        return True

    # F1 + F2 + F5 + R3-1 + R3-4: 슬롯 락 + BEGIN IMMEDIATE 트랜잭션 안에서 최신 카드·정책·대기·
    # 대상 행·PR 단위 U(in-flight 포함)를 원자적으로 재검사한 뒤 nonce를 선점한다.
    if not _acquire_publish_slot(pub_key):
        return False
    try:
        nonce = uuid.uuid4().hex[:16]
        claimed_fresh = fresh
        claimed_reminder_only = False
        claimed_foreign_ack_only = False
        claimed_blocking_posted = False
        with db.immediate_tx(c):
            cur_row = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
            if not cur_row or cur_row["status"] not in ("commented", "lgtm", "done"):
                return False
            cur_pol = profiles.policy_from_card(cur_row)
            if cur_pol.get("comment_policy") == "silent":
                return False
            if settings.is_post_paused(c):
                db.log_event(c, "publish_dryrun_refused", card["key"], {"decision": "post_paused"})
                return False
            cur_meta = json.loads(cur_row["payload"]) if cur_row["payload"] else {}
            if isinstance(cur_meta.get("pending_post"), dict):
                return False
            live_dry_by_id = {int(r["id"]): r for r in db.publishable_dryrun_findings(c, card["id"])}
            claimed_fresh = [live_dry_by_id[int(f["id"])] for f in fresh if int(f["id"]) in live_dry_by_id]
            if is_doc:
                claimed_fresh, ceiling_deferred = _cap_doc_fresh_by_hard_ceiling(
                    c, repo, pr, cur_pol, claimed_fresh, exclude_card_id=card["id"]
                )
                if ceiling_deferred:
                    db.log_event(c, "publish_dryrun_ceiling_deferred", card["key"],
                                 {"fps": [f["fp"] for f in ceiling_deferred]})
                doc_prior_open = db.open_my_blocking_findings(c, repo, pr)
                live_ready = _valid_doc_reminder_ready(c, cur_row, cur_meta, doc_prior_open)
                has_doc_reminder = bool(live_ready and doc_prior_open)
            else:
                has_doc_reminder = False
            if hybrid or is_doc:
                open_foreign_blk = db.open_foreign_blocking_findings(c, repo, pr)
                live_fack = _valid_foreign_ack_ready(c, cur_row, cur_meta, open_foreign_blk)
                has_foreign_ack = bool(
                    open_foreign_blk and (live_fack or (new_dups and _unacked_foreign_blocking_findings(open_foreign_blk, existing, my_login)))
                )
            else:
                open_foreign_blk = []
                has_foreign_ack = False
            if not claimed_fresh and not large_notice and not has_doc_reminder and not has_foreign_ack:
                return False
            claimed_reminder_only = bool(is_doc and not claimed_fresh and has_doc_reminder)
            claimed_foreign_ack_only = bool(
                (hybrid or is_doc) and not claimed_fresh and not large_notice and not claimed_reminder_only and has_foreign_ack
            )
            claimed_blocking_rows = [f for f in claimed_fresh if _is_blocking_row(f)]
            claimed_blocking_posted = bool(
                hybrid and claimed_blocking_rows and _roundtrip_blocking(cur_row, claimed_blocking_rows)
            )
            cur_meta["pending_post"] = {
                "nonce": nonce,
                "ids": [int(f["id"]) for f in claimed_fresh],
                "blocking_ids": [int(f["id"]) for f in claimed_blocking_rows],
                "snapshots": _row_snapshots(claimed_fresh),
                "head": cur_row["head_sha"] or "",
                "index_renderer": ("hybrid" if hybrid else ("doc" if is_doc else "legacy")),
                "posted_index": posted_index_entries(
                    claimed_fresh, "hybrid" if hybrid else ("doc" if is_doc else "legacy")),
                "reminder_only": claimed_reminder_only,
                "foreign_ack_only": claimed_foreign_ack_only,
                "blocking_posted": claimed_blocking_posted,
                "in_flight": True,
                "at": db.now(),
            }
            c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                      (json.dumps(cur_meta, ensure_ascii=False), db.now(), card["id"]))
            card = cur_row
            meta = cur_meta

        fresh = claimed_fresh
        fresh_blocking_rows = [f for f in fresh if _is_blocking_row(f)]
        has_blocking = bool(fresh_blocking_rows)
        fresh_blocking_files = {f["file"] for f in fresh_blocking_rows if f["file"]}

        cb_banner = (
            _hybrid_circuit_breaker_banner(meta, fresh_blocking_files=fresh_blocking_files, gpolicy=gpolicy)
            if (hybrid and has_blocking) else ""
        )
        subject = _review_subject(policy)
        mention = (
            (bool(fresh) or claimed_foreign_ack_only if hybrid else (bool(fresh) or claimed_reminder_only or claimed_foreign_ack_only if is_doc else False))
            or (not already)
        )
        foreign_ack_fps = [f["fp"] for f in open_foreign_blk if f["fp"]]
        if hybrid:
            targets = _resolve_mention_targets(repo, pr, meta, fetch=mention, pr_info=pr_info)
            canon = db.lgtm_blockers(c, card)
            lgtm_ready = (not has_blocking) and (not canon)
            rev_login = my_login if has_blocking else ""
            hold_refs = (
                _collect_hold_blocker_refs(
                    c, repo, pr, existing, my_login, canon,
                    include_foreign=bool(open_foreign_blk),
                )
                if ((not has_blocking and not lgtm_ready) or open_foreign_blk) else []
            )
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
                gpolicy=gpolicy,
                hold_blocker_refs=hold_refs,
                foreign_ack_only=claimed_foreign_ack_only,
                foreign_ack_fps=foreign_ack_fps,
            )
        elif is_doc:
            targets = _resolve_mention_targets(repo, pr, meta, fetch=mention, pr_info=pr_info)
            fresh_fps = {f["fp"] for f in fresh}
            prior_for_render = [r for r in doc_prior_open if r["fp"] not in fresh_fps]
            held_n = len(db.pending_decision_findings(c, repo, pr))
            hard_ceiling = 10 if policy.get("hard_open_blocking_ceiling") is None else max(0, int(policy["hard_open_blocking_ceiling"]))
            hard_hit = len(doc_prior_open) >= hard_ceiling
            doc_foreign_refs = (
                _collect_hold_blocker_refs(
                    c, repo, pr, existing, my_login, ["foreign_blocking_open"], include_foreign=True,
                )
                if open_foreign_blk else []
            )
            if claimed_foreign_ack_only:
                doc_blks = db.lgtm_blockers(c, card)
                body = render_doc_foreign_ack(
                    targets, doc_foreign_refs,
                    repo=repo, head_sha=card["head_sha"] or "",
                    mention=mention, meta=meta, blockers=doc_blks,
                    model_signature=format_model_signature_line(meta, card),
                    foreign_ack_fps=foreign_ack_fps,
                )
            elif claimed_reminder_only:
                body = render_doc_reminder(
                    targets, doc_prior_open,
                    repo=repo, head_sha=card["head_sha"] or "",
                    mention=mention, meta=meta, model_signature=format_model_signature_line(meta, card),
                    pending_decisions=held_n, hard_ceiling_hit=hard_hit,
                    hold_blocker_refs=doc_foreign_refs, foreign_ack_fps=foreign_ack_fps,
                )
            else:
                body = render_doc_bundle(
                    targets, fresh,
                    repo=repo, head_sha=card["head_sha"] or "",
                    mention=mention, intro=intro,
                    meta=meta, model_signature=format_model_signature_line(meta, card), reviewer_login=my_login,
                    large_pr_notice=large_notice,
                    circuit_breaker_banner=cb_banner,
                    prior_open=prior_for_render,
                    pending_decisions=held_n,
                    hard_ceiling_hit=hard_hit,
                    hold_blocker_refs=doc_foreign_refs, foreign_ack_fps=foreign_ack_fps,
                )
        else:
            targets = _resolve_mention_targets(repo, pr, meta, fetch=mention)
            body = render_bundle(targets, fresh, mention=mention, intro=intro,
                                 subject=subject,
                                 feedback_subject=_feedback_subject(policy, posted_bodies),
                                 large_pr_notice=large_notice,
                                 circuit_breaker_banner=cb_banner,
                             model_signature=format_model_signature_line(meta, card))

        try:
            out = ghclient.pr_comment(repo, pr, body + "\n" + _POST_NONCE_RE.format(nonce))
        except Exception:
            with db.immediate_tx(c):
                cur_row2 = c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
                if cur_row2 and cur_row2["payload"]:
                    try:
                        m2 = json.loads(cur_row2["payload"])
                        if isinstance(m2.get("pending_post"), dict) and str(m2["pending_post"].get("nonce") or "") == nonce:
                            m2["pending_post"]["in_flight"] = False
                            c.execute("UPDATE cards SET payload=? WHERE id=?",
                                      (json.dumps(m2, ensure_ascii=False), card["id"]))
                    except ValueError:
                        pass
            raise

        init_reply = meta.get("verify_replies_digest")
        # F1 + F2 + R3-1: 소유한 nonce와 행 버전을 단일 BEGIN IMMEDIATE 트랜잭션에서 대조해 정산하고,
        # POST 도중 archived/lgtm/done으로 바뀐 카드 상태는 절대 되살리지 않는다.
        with db.immediate_tx(c):
            cur_after = c.execute("SELECT status, payload FROM cards WHERE id=?", (card["id"],)).fetchone()
            m_after = json.loads(cur_after["payload"]) if (cur_after and cur_after["payload"]) else {}
            if (not cur_after or not isinstance(m_after.get("pending_post"), dict)
                    or str(m_after["pending_post"].get("nonce") or "") != nonce):
                db.log_event(c, "publish_dryrun_nonce_mismatch", card["key"], {"nonce": nonce, "url": out})
                return False
            marked = _mark_rows(
                c, card, fresh, comment_id=out or "posted",
                init_judged_head=(card["head_sha"] or "") if is_doc else "",
                init_seen_reply=(init_reply if isinstance(init_reply, str) else None) if is_doc else None,
            )
            if out and not claimed_reminder_only and not claimed_foreign_ack_only:
                _record_posted_index(
                    c, card, fresh,
                    renderer=("hybrid" if hybrid else ("doc" if is_doc else "legacy")),
                    post_key=out, posted=True,
                )
            changed_during_send = [f["fp"] for f in fresh if int(f["id"]) not in marked]
            if changed_during_send:
                db.log_event(c, "publish_dryrun_row_changed", card["key"], {"fps": changed_during_send, "url": out})
            if is_doc:
                db.set_last_published_head(c, repo, pr, card["head_sha"] or "", card_id=card["id"])
            if claimed_blocking_posted:
                c.execute(
                    "UPDATE review_attempts SET blocking_posted=1, updated_at=? WHERE attempt_id=?",
                    (db.now(), card["key"]),
                )
            for k in ("pending_post", "doc_reminder", "doc_reminder_plan", "doc_reminder_ready", "foreign_ack_ready"):
                m_after.pop(k, None)
            c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                      (json.dumps(m_after, ensure_ascii=False), db.now(), card["id"]))
            if cur_after["status"] not in ("lgtm", "archived", "done"):
                db.set_status(c, card["id"], "commented")
            db.log_event(c, "comment_dryrun_published", card["key"],
                         {"fps": [f["fp"] for f in fresh], "url": out, "body": body,
                          "reminder_only": claimed_reminder_only,
                          "foreign_ack_only": claimed_foreign_ack_only})
        return True
    finally:
        _release_publish_slot(pub_key)
