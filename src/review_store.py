"""Structured local PR review folder store (`reviews/<owner>/<repo>/<pr>/`).

Authority boundary (M1):
  - SQLite is the single source of truth for operational state, findings lifecycle,
    operator/author decisions, completion pointers, and roundtrip_count.
  - `state.md` is strictly a read-only projection of SQLite (never imported back into DB).
  - `context.md` preserves user-edited manual notes across automatic metadata refreshes.
  - `turns/turn-<seq>/` stores immutable attempt artifacts finalized by `manifest.json`.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile

from . import config, db

MANUAL_START = "<!-- MANUAL_NOTES_START -->"
MANUAL_END = "<!-- MANUAL_NOTES_END -->"
_MANUAL_BLOCK_RE = re.compile(
    re.escape(MANUAL_START) + r"(.*?)" + re.escape(MANUAL_END),
    re.DOTALL,
)
_SAFE_PART_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GUIDELINES_HASH_RE = re.compile(r"[0-9a-f]{64}")


def reviews_root(root: str | None = None) -> str:
    if root:
        return root
    raw = str(config.CFG.get("reviews_dir") or "").strip()
    return config.path(raw or "reviews")


def _safe_part(value: str) -> str:
    cleaned = _SAFE_PART_RE.sub("_", str(value or "").strip()).strip("._")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"unsafe path component: {value!r}")
    return cleaned


def pr_dir(repo: str, pr: int, root: str | None = None) -> str:
    if "/" not in (repo or ""):
        raise ValueError(f"repo must be owner/repo: {repo!r}")
    owner, name = repo.split("/", 1)
    return os.path.join(reviews_root(root), _safe_part(owner), _safe_part(name), str(int(pr)))


def turn_dir(repo: str, pr: int, seq: int, root: str | None = None) -> str:
    return os.path.join(pr_dir(repo, pr, root), "turns", f"turn-{int(seq):03d}")


def _atomic_write_text(path: str, content: str):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _atomic_write_json(path: str, data):
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _guidelines_path(repo: str, pr: int, digest: str, root: str | None) -> str:
    return os.path.join(pr_dir(repo, pr, root), f"guidelines-{digest[:16]}.json")


def write_guidelines_snapshot(repo: str, pr: int, policy: dict, root: str | None = None) -> str:
    from .guideline_store import snapshot_payload

    data = snapshot_payload(policy)
    path = _guidelines_path(repo, pr, data["guidelines_hash"], root)
    try:
        with open(path, encoding="utf-8") as stream:
            existing = json.load(stream)
    except (FileNotFoundError, ValueError):
        existing = None
    if isinstance(existing, dict) and existing.get("guidelines_hash") not in (None, data["guidelines_hash"]):
        raise ValueError(f"guideline snapshot prefix collision at {path}")
    if existing != data:
        _atomic_write_json(path, data)
    return path


def load_guidelines_snapshot(repo: str, pr: int, digest: str, root: str | None = None) -> dict | None:
    from .guideline_store import policy_from_snapshot

    if not isinstance(digest, str) or not _GUIDELINES_HASH_RE.fullmatch(digest):
        return None
    try:
        with open(_guidelines_path(repo, pr, digest, root), encoding="utf-8") as stream:
            return policy_from_snapshot(json.load(stream), digest)
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        return None


def attempt_guidelines(c, card) -> dict | None:
    attempt = c.execute(
        "SELECT guidelines_hash FROM review_attempts WHERE attempt_id=?", (card["key"],),
    ).fetchone()
    if attempt is None:
        return None
    return load_guidelines_snapshot(card["repo"], card["pr_number"], attempt["guidelines_hash"])


def write_meta(repo: str, pr: int, meta: dict, root: str | None = None) -> str:
    path = os.path.join(pr_dir(repo, pr, root), "meta.json")
    _atomic_write_json(path, meta)
    return path


def load_meta(repo: str, pr: int, root: str | None = None) -> dict | None:
    path = os.path.join(pr_dir(repo, pr, root), "meta.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _extract_manual_notes(context_path: str) -> str:
    if not os.path.isfile(context_path):
        return "\n(여기에 수동 메모를 적으면 메타 재수집 시 그대로 보존됩니다.)\n"
    try:
        with open(context_path, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return "\n(여기에 수동 메모를 적으면 메타 재수집 시 그대로 보존됩니다.)\n"
    m = _MANUAL_BLOCK_RE.search(raw)
    return m.group(1) if m else "\n(여기에 수동 메모를 적으면 메타 재수집 시 그대로 보존됩니다.)\n"


def load_review_lens(repo: str, pr: int, root: str | None = None) -> dict | None:
    path = os.path.join(pr_dir(repo, pr, root), "review-lens.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_review_lens(repo: str, pr: int, lens: dict, root: str | None = None) -> str:
    path = os.path.join(pr_dir(repo, pr, root), "review-lens.json")
    _atomic_write_json(path, lens)
    return path


def write_context(
    repo: str,
    pr: int,
    meta: dict,
    *,
    author_notes: str = "",
    review_lens: dict | None = None,
    root: str | None = None,
) -> str:
    """Write or refresh `context.md` while strictly preserving the manual notes block."""
    path = os.path.join(pr_dir(repo, pr, root), "context.md")
    manual_inner = _extract_manual_notes(path)

    types_str = ", ".join(meta.get("types") or []) or "(미분류 → standard)"
    risks_str = ", ".join(meta.get("risk_signals") or []) or "없음"
    files = meta.get("priority_ordered_files") or meta.get("changed_files") or []
    files_md = "\n".join(f"- `{p}`" for p in files[:30]) or "- (없음)"
    if len(files) > 30:
        files_md += f"\n- ... 외 {len(files) - 30}개 파일"
    focus_md = "\n".join(f"- {pt}" for pt in (meta.get("focus_points") or [])) or "- (없음)"
    notes_excerpt = (author_notes or "").strip()[:2000] or "(없음)"

    lens_section = ""
    if isinstance(review_lens, dict) and (
        review_lens.get("pr_summary") or review_lens.get("bullets") or review_lens.get("declared_non_goals")
    ):
        lens_lines = []
        pr_sum = str(review_lens.get("pr_summary") or "").strip()
        if pr_sum:
            lens_lines.append(f"- [PR 핵심 요약] {pr_sum}")
        lens_lines.extend(f"- {b}" for b in (review_lens.get("bullets") or []))
        for ng in (review_lens.get("declared_non_goals") or []):
            lens_lines.append(f"- [참고·본문 선언 비범위(리뷰어 초점 미주입)] {ng}")
        lens_section = "## 사전 리뷰 관점 (Review Lens)\n" + "\n".join(lens_lines) + "\n\n"

    body = (
        f"# {repo}#{pr} — {meta.get('title', '')}\n\n"
        f"- **작성자**: `{meta.get('author', '')}`\n"
        f"- **브랜치**: `{meta.get('head_ref', '')}` → `{meta.get('base_ref', '')}`\n"
        f"- **검토 HEAD**: `{meta.get('head_sha', '')}`\n"
        f"- **수집 시각**: `{meta.get('collected_at', '')}`\n"
        f"- **규모(제외 glob 적용 후)**: {meta.get('changed_files_count', 0)}파일 / "
        f"+{meta.get('additions', 0)} -{meta.get('deletions', 0)} ({meta.get('changed_lines', 0)}줄)\n"
        f"- **분류 타입**: {types_str}\n"
        f"- **위험 신호**: {risks_str}\n"
        f"- **선택 티어**: `{meta.get('tier', '')}` ({meta.get('tier_reason', '')})\n\n"
        f"## 핵심 검토 초점\n{focus_md}\n\n"
        f"{lens_section}"
        f"## 우선 검토 파일\n{files_md}\n\n"
        f"## 작성자 메모 발췌\n{notes_excerpt}\n\n"
        f"## 수동 메모 (자동 갱신 시 보존)\n"
        f"{MANUAL_START}{manual_inner}{MANUAL_END}\n"
    )
    _atomic_write_text(path, body)
    return path


def project_state_md(c, repo: str, pr: int, root: str | None = None) -> str:
    """Project current SQLite state into read-only `state.md` (never imported back into DB)."""
    projected_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    st = db.get_pr_review_state(c, repo, pr) or {}
    attempts = c.execute(
        "SELECT seq, attempt_id, head_sha, tier, status, blocking_posted FROM review_attempts "
        "WHERE repo=? AND pr_number=? ORDER BY seq DESC LIMIT 10",
        (repo, pr),
    ).fetchall()
    findings = c.execute(
        "SELECT fp, file, line, status, COALESCE(NULLIF(blocking_level, ''), 'blocking') AS bl, "
        "decision_kind, title, comment_id "
        "FROM findings WHERE repo=? AND pr_number=? ORDER BY id",
        (repo, pr),
    ).fetchall()
    latest_card = c.execute(
        "SELECT payload FROM cards WHERE repo=? AND pr_number=? AND kind='review' "
        "ORDER BY id DESC LIMIT 1",
        (repo, pr),
    ).fetchone()
    cb_files = []
    if latest_card and latest_card["payload"]:
        try:
            cb_files = list(json.loads(latest_card["payload"]).get("circuit_breaker_files") or [])
        except ValueError:
            cb_files = []

    open_blocking = [
        f for f in findings
        if f["status"] in ("posted", "confirmed", "unresolved", "pending_verify", "dismiss_pending", "defer_pending")
        and f["bl"] == "blocking"
    ]
    non_blocking_or_closed = [f for f in findings if f not in open_blocking]
    # S1: 합계는 그대로 두고 출처(내 지적 · 타 리뷰어 exists · 작성자 결정 대기 · 검증 대기)를 나눠 보여 준다.
    ob_foreign = sum(1 for f in open_blocking
                     if f["status"] in ("posted", "confirmed", "unresolved") and f["comment_id"] == "exists")
    ob_pending = sum(1 for f in open_blocking if f["status"] in ("dismiss_pending", "defer_pending"))
    ob_verify = sum(1 for f in open_blocking if f["status"] == "pending_verify")
    ob_mine = len(open_blocking) - ob_foreign - ob_pending - ob_verify

    lines = [
        f"# {repo}#{pr} — 현재 상태 (SQLite 투영본)",
        "",
        f"> **읽기 전용 투영본** (`projected_at: {projected_at}`). 정본은 SQLite이며 어떤 파이프라인 판정도 이 파일을 입력으로 읽지 않는다.",
        "",
        f"- **마지막 완료 시도**: `{st.get('last_completed_attempt_id') or '없음'}`",
        f"- **마지막 완료 HEAD**: `{st.get('last_completed_head') or '없음'}`",
        f"- **누적 왕복(`roundtrip_count`)**: `{st.get('roundtrip_count', 0)}`",
        f"- **누적 검토 완료 파일 수**: `{len(st.get('reviewed_file_hashes') or {})}` (운영자 면제 waiver: `{len(st.get('waived_file_hashes') or {})}`)",
        f"- **대형 부분검토 차단 해제 여부**: `{bool(st.get('partial_review_overridden', 0))}`",
        f"- **열린 차단 지적 수**: `{len(open_blocking)}` "
        f"(내 지적 `{ob_mine}` · 타 리뷰어 `{ob_foreign}` · 작성자 결정 대기 `{ob_pending}` · 검증 대기 `{ob_verify}`)",
    ]
    if cb_files:
        lines.append(
            "- **반복 수정 경고 (Circuit Breaker)**: "
            + ", ".join(f"`{p}`" for p in cb_files)
            + " — 바로 땜질 수정 전 호출자·제외 범위·종료 조건 합의 권장"
        )
    lines.extend(["", "## 열린 차단 지적"])
    if open_blocking:
        for f in open_blocking:
            dk = f" `({f['decision_kind']})`" if f["decision_kind"] else ""
            src_tag = " `[타 리뷰어]`" if f["comment_id"] == "exists" else ""
            lines.append(f"- `[{f['status']}]` `[{f['bl']}]`{dk}{src_tag} `{f['file']}:{f['line']}` — {f['title']} (`{f['fp']}`)")
    else:
        lines.append("- 없음")

    lines.append("")
    lines.append("## 비차단·종료 지적 요약")
    if non_blocking_or_closed:
        for f in non_blocking_or_closed:
            dk = f" `({f['decision_kind']})`" if f["decision_kind"] else ""
            lines.append(f"- `[{f['status']}]` `[{f['bl']}]`{dk} `{f['file']}:{f['line']}` — {f['title']}")
    else:
        lines.append("- 없음")

    lines.append("")
    lines.append("## 최근 시도 이력")
    if attempts:
        for a in attempts:
            lines.append(
                f"- `turn-{a['seq']:03d}` (`{a['attempt_id']}`): status=`{a['status']}`, "
                f"tier=`{a['tier'] or '-'}`, head=`{(a['head_sha'] or '')[:10]}`, "
                f"blocking_posted=`{bool(a['blocking_posted'])}`"
            )
    else:
        lines.append("- 없음")

    path = os.path.join(pr_dir(repo, pr, root), "state.md")
    _atomic_write_text(path, "\n".join(lines) + "\n")
    return path


def write_turn_json(repo: str, pr: int, seq: int, filename: str, data, root: str | None = None) -> str:
    path = os.path.join(turn_dir(repo, pr, seq, root), filename)
    _atomic_write_json(path, data)
    return path


def write_turn_text(repo: str, pr: int, seq: int, filename: str, text: str, root: str | None = None) -> str:
    path = os.path.join(turn_dir(repo, pr, seq, root), filename)
    _atomic_write_text(path, text)
    return path


def finalize_turn_manifest(repo: str, pr: int, seq: int, manifest: dict, root: str | None = None) -> str:
    """Write `manifest.json` last so completed turns are unambiguously distinguished from crashes."""
    payload = dict(manifest)
    payload.setdefault("finalized_at", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    return write_turn_json(repo, pr, seq, "manifest.json", payload, root=root)


def load_turn_manifest(repo: str, pr: int, seq: int, root: str | None = None) -> dict | None:
    path = os.path.join(turn_dir(repo, pr, seq, root), "manifest.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_slot_result(
    repo: str,
    pr: int,
    seq: int,
    slot: str,
    *,
    prompt_sha256: str,
    engine: str,
    model: str,
    effort: str,
    output: dict,
    root: str | None = None,
) -> str:
    """Persist immutable slot output along with exact prompt/model identity for safe retry reuse."""
    record = {
        "slot": slot,
        "prompt_sha256": prompt_sha256,
        "engine": engine,
        "model": model,
        "effort": effort,
        "output": output,
    }
    return write_turn_json(repo, pr, seq, f"raw-{_safe_part(slot)}.json", record, root=root)


def load_cached_slot_result(
    repo: str,
    pr: int,
    seq: int,
    slot: str,
    *,
    prompt_sha256: str,
    engine: str,
    model: str,
    effort: str,
    root: str | None = None,
) -> dict | None:
    """Reuse a previously completed slot output iff sha256(prompt)+engine+model+effort match."""
    path = os.path.join(turn_dir(repo, pr, seq, root), f"raw-{_safe_part(slot)}.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    if (
        rec.get("prompt_sha256") == prompt_sha256
        and rec.get("engine") == engine
        and rec.get("model") == model
        and rec.get("effort") == effort
        and isinstance(rec.get("output"), dict)
    ):
        return rec["output"]
    return None
