"""Dashboard API handlers for model catalog, layered guidelines, 0-LLM preview, and sandbox tests.

Keeps `dashboard.py` thin while centralizing input validation, pre-save scratch
validation (including ReDoS smoke checks), path allowlist enforcement, and
static asset serving.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from . import config, db, engines, guideline_store, guideline_test, guidelines, model_catalog
from .guidelines import GuidelineError

MAX_POST_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap before reading request body (MF12)
STATIC_FILES = {
    "/static/guidelines.css": ("guidelines.css", "text/css; charset=utf-8"),
    "/static/guidelines.js": ("guidelines.js", "application/javascript; charset=utf-8"),
}
_STAGE_FILE_TO_KEY = {
    "30-stages/verify.md": "verify",
    "30-stages/closure.md": "closure",
    "30-stages/handler-merge.md": "merge",
    "30-stages/review-lens.md": "review_lens",
}


def read_static_asset(url_path: str) -> tuple[bytes, str] | None:
    """Serve only allowlisted static UI assets from `src/web/`."""
    entry = STATIC_FILES.get(url_path)
    if entry is None:
        return None
    filename, ctype = entry
    web_root = Path(os.path.realpath(__file__)).parent / "web"
    target = web_root / filename
    if not target.is_file() or target.is_symlink():
        return None
    return target.read_bytes(), ctype


def _git_isolation_error() -> str | None:
    home = Path(os.path.realpath(config.HERMES_HOME))
    custom_setting = config.CFG.get("custom_dir") or "custom"
    if not isinstance(custom_setting, str) or "\x00" in custom_setting:
        return "custom_dir must be a valid path string."
    custom_dir = Path(os.path.realpath(config.path(custom_setting)))
    return guideline_store._git_isolation_warning(home, custom_dir, config.resolve_bin("git"))


def get_model_catalog() -> dict:
    """Return effective merged model catalog, builtin baseline, custom raw JSON, and status."""
    custom_path = model_catalog._custom_path()
    custom_data = None
    if custom_path.is_file():
        try:
            custom_data = json.loads(custom_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            custom_data = None
    return {
        "ok": True,
        "source": model_catalog.catalog_source(),
        "warning": model_catalog.catalog_warning(),
        "catalog": model_catalog.load_catalog(),
        "builtin": model_catalog._builtin_snapshot()[1],
        "custom": custom_data,
        "custom_path": str(custom_path),
    }


def post_model_catalog(data: dict) -> tuple[int, dict]:
    """Validate and atomically save or reset `custom/models.json`."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "expected JSON object"}
    iso_err = _git_isolation_error()
    if iso_err:
        return 400, {"ok": False, "error": iso_err}
    action = data.get("action")
    if action == "reset":
        try:
            model_catalog.reset_custom_catalog()
            return 200, get_model_catalog()
        except (OSError, model_catalog.CatalogError) as exc:
            return 400, {"ok": False, "error": str(exc)}
    if action == "save":
        payload = data.get("data")
        if not isinstance(payload, dict):
            return 400, {"ok": False, "error": "data must be a JSON object"}
        try:
            model_catalog.save_custom_catalog(payload)
            return 200, get_model_catalog()
        except (OSError, model_catalog.CatalogError) as exc:
            return 400, {"ok": False, "error": str(exc)}
    return 400, {"ok": False, "error": f"unsupported action: {action!r}"}


def _first_md_heading(store: guideline_store.GuidelineStore, rel_path: str) -> str:
    """Extract the first markdown heading from an effective `.md` file for UI display fallback."""
    if not isinstance(rel_path, str) or not rel_path.endswith(".md"):
        return ""
    try:
        text = store.read(rel_path)
    except (OSError, KeyError, GuidelineError):
        return ""
    seen = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        seen += 1
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            if title:
                return title[:80]
        if seen >= 10:
            break
    return ""


def get_guidelines_overview() -> dict:
    """Return guideline inventory, perspectives, hash, validation diagnostics, and warnings."""
    store = guideline_store.default_store()
    st = guideline_store.guidelines_status()
    issues = store.validate()
    policy = store.load_policy()
    files = [
        {**item, "heading": _first_md_heading(store, item["path"])}
        for item in store.list_files()
    ]

    builtin_store = guideline_store.GuidelineStore(store.builtin_dir, None, lkg_path=None)
    builtin_policy = builtin_store.load_policy()
    builtin_types = set((builtin_policy.get("types") or {}).keys())

    types_cfg = policy.get("types") or {}
    perspectives: list[dict] = []
    for pid in policy.get("domain_priority") or list(types_cfg):
        tcfg = types_cfg.get(pid)
        if not isinstance(tcfg, dict):
            continue
        rel = str(tcfg.get("guideline") or f"10-domains/{pid}.md")
        perspectives.append({
            "id": pid,
            "guideline": rel,
            "heading": _first_md_heading(store, rel),
            "enabled": tcfg.get("enabled", True) is not False,
            "source": store.source(rel) or "builtin",
            "is_builtin": pid in builtin_types,
            "path_globs": list(tcfg.get("path_globs") or []),
            "title_prefix": list(tcfg.get("title_prefix") or []),
            "added_line_regex": list(tcfg.get("added_line_regex") or []),
            "trigger_summary": str(tcfg.get("trigger_summary") or ""),
        })

    return {
        "ok": True,
        **st,
        "source": st.get("guidelines_source", "builtin"),
        "warning": st.get("guidelines_warning"),
        "override_count": sum(1 for f in files if f.get("source") in ("override", "custom")),
        "guidelines_hash": guidelines.guidelines_hash(policy),
        "override_dir": str(store.override_dir) if store.override_dir else None,
        "files": files,
        "perspectives": perspectives,
        "budgets": policy.get("budgets") or {},
        "signal_gate": policy.get("signal_gate") or {},
        "comment_intros": policy.get("comment_intros") or {},
        "validation": issues,
    }


def get_guideline_file(rel_path: str) -> tuple[int, dict]:
    """Read effective + builtin text for one allowlisted guideline file."""
    if not isinstance(rel_path, str) or not guideline_store._allowed_path(rel_path):
        return 400, {"ok": False, "error": "invalid_path"}
    store = guideline_store.default_store()
    builtin_file = store.builtin_dir / ("policy.json" if rel_path == guideline_store.OVERRIDE_POLICY else rel_path)
    builtin_content = builtin_file.read_text(encoding="utf-8") if builtin_file.is_file() else ""

    if rel_path == guideline_store.OVERRIDE_POLICY:
        ov_path = (
            guideline_store._safe_path(store.override_dir, rel_path)
            if (store.override_dir is not None and not store._isolation_warning)
            else None
        )
        if ov_path is not None and ov_path.is_file():
            content = ov_path.read_text(encoding="utf-8")
            src = "override"
        else:
            content = "{}\n"
            src = "builtin"
    else:
        ov_path = (
            guideline_store._safe_path(store.override_dir, rel_path)
            if (store.override_dir is not None and not store._isolation_warning)
            else None
        )
        if ov_path is not None and ov_path.is_file():
            content = ov_path.read_text(encoding="utf-8")
            src = "override" if builtin_file.is_file() else "custom"
        elif builtin_file.is_file():
            content = builtin_content
            src = "builtin"
        else:
            return 404, {"ok": False, "error": "not_found"}

    stage_key = _STAGE_FILE_TO_KEY.get(rel_path)
    stage_tokens = None
    if stage_key and stage_key in guidelines.STAGE_TOKENS:
        st_cfg = guidelines.STAGE_TOKENS[stage_key]
        stage_tokens = {
            "stage": stage_key,
            "required": sorted(st_cfg["required"]),
            "allowed": sorted(st_cfg["allowed"]),
        }

    return 200, {
        "ok": True,
        "path": rel_path,
        "source": src,
        "content": content,
        "builtin_content": builtin_content,
        "stage_tokens": stage_tokens,
    }


def _validate_candidate_writes(store: guideline_store.GuidelineStore, writes: dict[str, str]) -> list[dict]:
    """Validate proposed file writes in an isolated temp copy (+ ReDoS smoke) before persisting."""
    tmp_root = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-save-val-")))
    try:
        ov_dst = tmp_root / "override"
        src_ov = store.override_dir if not store._isolation_warning else None
        guideline_test._copy_override_tree(src_ov, ov_dst)
        guideline_test._apply_draft_files(ov_dst, writes)
        tmp_store = guideline_store.GuidelineStore(
            Path(os.path.realpath(store.builtin_dir)), ov_dst, lkg_path=None,
        )
        issues = tmp_store.validate()
        if not any(i.get("severity") == "error" for i in issues):
            tmp_policy = tmp_store.load_policy()
            issues.extend(
                guideline_test.run_regex_smoke_in_subprocess(guideline_test.collect_policy_regexes(tmp_policy))
            )
        return issues
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _prune_custom_domain_from_policy(store: guideline_store.GuidelineStore, rel: str) -> None:
    """When deleting a non-builtin `10-domains/<id>.md`, also remove its custom entry from `policy.override.json`."""
    if not (rel.startswith("10-domains/") and rel.endswith(".md")):
        return
    if (store.builtin_dir / rel).is_file():
        return
    ov_path = guideline_store._safe_path(store.override_dir, guideline_store.OVERRIDE_POLICY)
    if not ov_path.is_file():
        return
    try:
        ov_data = json.loads(ov_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(ov_data, dict):
        return
    types_ov = ov_data.get("types")
    if not isinstance(types_ov, dict):
        return

    builtin_store = guideline_store.GuidelineStore(store.builtin_dir, None, lkg_path=None)
    builtin_types = set((builtin_store.load_policy().get("types") or {}).keys())

    removed_ids = []
    for tid, entry in list(types_ov.items()):
        if tid in builtin_types:
            continue
        target_rel = (entry.get("guideline") if isinstance(entry, dict) else None) or f"10-domains/{tid}.md"
        if target_rel == rel:
            types_ov.pop(tid, None)
            removed_ids.append(tid)

    if not removed_ids:
        return
    if not types_ov:
        ov_data.pop("types", None)
    if isinstance(ov_data.get("domain_priority"), list):
        ov_data["domain_priority"] = [d for d in ov_data["domain_priority"] if d not in removed_ids]
        if not ov_data["domain_priority"]:
            ov_data.pop("domain_priority", None)
    if not ov_data:
        store.delete_file(guideline_store.OVERRIDE_POLICY)
    else:
        store.write_file(guideline_store.OVERRIDE_POLICY, json.dumps(ov_data, ensure_ascii=False, indent=2) + "\n")


def post_guideline_file(data: dict) -> tuple[int, dict]:
    """Save, reset, or update a perspective in `custom/guidelines/` after pre-save validation."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "expected JSON object"}
    store = guideline_store.default_store()
    if store.override_dir is None or store._isolation_warning:
        return 400, {"ok": False, "error": store._isolation_warning or "no override directory configured"}

    action = data.get("action")
    if action == "reset":
        rel = data.get("path")
        if rel == "__all__":
            removed = []
            for item in store.list_files():
                if item["source"] in ("override", "custom"):
                    if store.delete_file(item["path"]):
                        removed.append(item["path"])
            return 200, {"ok": True, "removed": removed, "overview": get_guidelines_overview()}
        if not isinstance(rel, str) or not guideline_store._allowed_path(rel):
            return 400, {"ok": False, "error": "invalid_path"}
        try:
            _prune_custom_domain_from_policy(store, rel)
            removed_one = store.delete_file(rel)
            return 200, {"ok": True, "path": rel, "removed": removed_one, "overview": get_guidelines_overview()}
        except (OSError, GuidelineError) as exc:
            return 400, {"ok": False, "error": str(exc)}

    if action == "save":
        rel = data.get("path")
        content = data.get("content")
        if not isinstance(rel, str) or not guideline_store._allowed_path(rel):
            return 400, {"ok": False, "error": "invalid_path"}
        if not isinstance(content, str):
            return 400, {"ok": False, "error": "content must be a string"}
        if len(content.encode("utf-8")) > guideline_store.MAX_OVERRIDE_BYTES:
            return 400, {"ok": False, "error": "content exceeds 128 KiB"}
        try:
            issues = _validate_candidate_writes(store, {rel: content})
        except GuidelineError as exc:
            return 400, {"ok": False, "error": str(exc)}
        if any(i.get("severity") == "error" for i in issues):
            return 400, {"ok": False, "error": "validation_failed", "validation": issues}
        try:
            store.write_file(rel, content)
        except (OSError, GuidelineError) as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "path": rel, "validation": issues, "overview": get_guidelines_overview()}

    if action == "perspective":
        pid = data.get("id")
        if not isinstance(pid, str) or not guideline_store._TYPE_ID.fullmatch(pid):
            return 400, {"ok": False, "error": "invalid perspective id (^[a-z][a-z0-9_]{1,40}$)"}
        ov_path = guideline_store._safe_path(store.override_dir, guideline_store.OVERRIDE_POLICY)
        ov_data: dict = {}
        if ov_path.is_file():
            try:
                parsed = json.loads(ov_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    ov_data = parsed
            except (OSError, ValueError):
                return 400, {"ok": False, "error": "existing policy.override.json is invalid JSON"}
        types_ov = dict(ov_data.get("types") or {}) if isinstance(ov_data.get("types"), dict) else {}
        entry = dict(types_ov.get(pid) or {}) if isinstance(types_ov.get(pid), dict) else {}
        if "enabled" in data:
            if type(data["enabled"]) is not bool:
                return 400, {"ok": False, "error": "enabled must be bool"}
            entry["enabled"] = data["enabled"]
        for list_key in ("path_globs", "title_prefix", "added_line_regex"):
            if list_key in data:
                entry[list_key] = data[list_key]
        if "trigger_summary" in data and isinstance(data["trigger_summary"], str):
            entry["trigger_summary"] = data["trigger_summary"].strip()
        types_ov[pid] = entry
        ov_data["types"] = types_ov
        ov_text = json.dumps(ov_data, ensure_ascii=False, indent=2) + "\n"

        writes = {guideline_store.OVERRIDE_POLICY: ov_text}
        md_rel = f"10-domains/{pid}.md"
        if "content" in data and data["content"] is not None:
            if not isinstance(data["content"], str):
                return 400, {"ok": False, "error": "content must be a string"}
            if len(data["content"].encode("utf-8")) > guideline_store.MAX_OVERRIDE_BYTES:
                return 400, {"ok": False, "error": "content exceeds 128 KiB"}
            writes[md_rel] = data["content"]

        try:
            issues = _validate_candidate_writes(store, writes)
        except GuidelineError as exc:
            return 400, {"ok": False, "error": str(exc)}
        if any(i.get("severity") == "error" for i in issues):
            return 400, {"ok": False, "error": "validation_failed", "validation": issues}
        try:
            if md_rel in writes:
                store.write_file(md_rel, writes[md_rel])
            store.write_file(guideline_store.OVERRIDE_POLICY, ov_text)
        except (OSError, GuidelineError) as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "id": pid, "validation": issues, "overview": get_guidelines_overview()}

    return 400, {"ok": False, "error": f"unsupported action: {action!r}"}


def post_guideline_preview(data: dict) -> tuple[int, dict]:
    """Run 0-LLM preview (board PR or inline diff + optional unsaved draft_files)."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "expected JSON object"}
    engine = data.get("engine") or None
    if engine is not None and engine not in engines.ENGINES:
        return 400, {"ok": False, "error": f"unsupported engine: {engine!r}"}
    no_custom = bool(data.get("no_custom", False))
    draft_files = data.get("draft_files")
    if draft_files is not None and not isinstance(draft_files, dict):
        return 400, {"ok": False, "error": "draft_files must be an object"}
    card_id = data.get("card_id")
    if card_id is not None:
        if type(card_id) is not int or card_id <= 0:
            return 400, {"ok": False, "error": "invalid card_id"}
    diff_text = data.get("diff_text")
    if diff_text is not None and not isinstance(diff_text, str):
        return 400, {"ok": False, "error": "diff_text must be a string"}
    repo = str(data.get("repo") or "preview/repo")
    pr_number = data.get("pr_number", 1)
    if type(pr_number) is not int or pr_number <= 0:
        return 400, {"ok": False, "error": "invalid pr_number"}
    title = str(data.get("title") or "")
    try:
        res = guideline_test.preview_review_plan(
            repo=repo,
            pr_number=pr_number,
            card_id=card_id,
            title=title,
            diff_text=diff_text,
            draft_files=draft_files,
            engine=engine,
            no_custom=no_custom,
            offline=(diff_text is not None and card_id is None),
        )
        return 200, res
    except (ValueError, GuidelineError, RuntimeError) as exc:
        return 400, {"ok": False, "error": str(exc)}


def post_guideline_test_start(data: dict) -> tuple[int, dict]:
    """Start an isolated sandbox dry-run or A/B comparison worker subprocess."""
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "expected JSON object"}
    repo = str(data.get("repo") or "").strip()
    pr_number = data.get("pr_number")
    card_id = data.get("card_id")
    if card_id is not None:
        if type(card_id) is not int or card_id <= 0:
            return 400, {"ok": False, "error": "invalid card_id"}
        with db.connect() as c:
            card = c.execute("SELECT repo, pr_number FROM cards WHERE id=?", (card_id,)).fetchone()
            if not card:
                return 404, {"ok": False, "error": "card_not_found"}
            repo = card["repo"]
            pr_number = int(card["pr_number"])
    if not repo or type(pr_number) is not int or pr_number <= 0:
        return 400, {"ok": False, "error": "repo and positive int pr_number (or card_id) required"}
    compare = bool(data.get("compare", False))
    auto_mode = bool(data.get("auto_mode", False))
    no_custom = bool(data.get("no_custom", False))
    engine = data.get("engine") or None
    model_axis = str(data.get("model_axis") or "base")
    draft_files = data.get("draft_files")
    if draft_files is not None and not isinstance(draft_files, dict):
        return 400, {"ok": False, "error": "draft_files must be an object"}
    try:
        res = guideline_test.start_sandbox_test(
            repo,
            pr_number,
            compare=compare,
            draft_files=draft_files,
            no_custom=no_custom,
            engine=engine,
            model_axis=model_axis,
            auto_mode=auto_mode,
        )
    except (ValueError, GuidelineError, RuntimeError) as exc:
        return 400, {"ok": False, "error": str(exc)}
    if not res.get("ok") and res.get("error") == "busy":
        return 409, res
    return (200 if res.get("ok") else 400), res


def get_guideline_test(run_id: str | None) -> tuple[int, dict]:
    """Poll one sandbox run or list recent runs."""
    if not run_id:
        return 200, {"ok": True, "runs": guideline_test.list_sandbox_runs(20)}
    try:
        st = guideline_test.read_sandbox_status(run_id)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    if st is None:
        return 404, {"ok": False, "error": "not_found"}
    return 200, {"ok": True, **st}


def post_guideline_test_cancel(data: dict) -> tuple[int, dict]:
    """Cancel a running sandbox worker process group."""
    if not isinstance(data, dict) or not isinstance(data.get("run_id"), str):
        return 400, {"ok": False, "error": "run_id required"}
    try:
        res = guideline_test.cancel_sandbox_test(data["run_id"])
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    if not res.get("ok") and res.get("error") == "not_found":
        return 404, res
    return 200, res
