"""Bounded, read-only evidence for pass_gap. No raw document is stored in a result."""
import hashlib
import json
import os
import re
import subprocess
import time

from . import code_citations, config, ghclient, worktree

_LINK = re.compile(
    r"(?<![\w./-])(?:https://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/"
    r"|(?:([\w.-]+/[\w.-]+|[\w.-]+))?#)([1-9]\d{0,8})\b", re.ASCII)
_SHA = re.compile(r"[a-f0-9]{40}")
_HINT = re.compile(r"후속|이관|배포 후|배포 뒤|선행|반영|머지|follow.up|depend|blocked by", re.I)
LABELS = {"lens_cleared": "집중 재리뷰 통과 유지", "deferred": "후속 처리 예정 · 현상 잔존", "resolved": "현재 코드에서 해결",
          "prerequisite_met": "선행 조건 충족", "refuted": "기각", "reference": "비차단 참고"}
HIGH = {"security_privacy", "data_loss_or_duplicate", "unrecoverable_state", "core_goal_incomplete"}


_FOLLOW = re.compile(r"후속|이관|배포\s*(?:후|뒤)|미룬|follow.up|defer", re.I)
_DEPENDS = re.compile(r"선행|반영|머지|depend|blocked by", re.I)


def _terms(line):
    # Ignore URL boilerplate. Korean particles otherwise hide short matches.
    words = re.findall(r"[가-힣]{2,}|[a-zA-Z_]{3,}", _LINK.sub("", line).casefold())
    return {word[:2] if "가" <= word[0] <= "힣" else word for word in words}


def _sections(text):
    heading = ""
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^(?:#{1,6}\s|\*\*|__)", stripped):
            heading = stripped if _FOLLOW.search(stripped) else ""
        elif stripped and not re.match(r"^(?:[-*+|]|\d+[.)])", stripped) and not line.startswith(" "):
            heading = ""
        yield line, heading


def _refs(text, repo):
    owner = repo.split("/")[0]
    for match in _LINK.finditer(text):
        name = match[1] or match[2] or repo
        if "/" not in name:
            name = f"{owner}/{name}"
        if name != repo and not (
            name.startswith(owner + "/") and name in config.CFG["allowlist"]
            and (config.CFG.get("repo_profiles", {}).get(name) or {}).get("profile_type") == "doc"
        ):
            continue
        yield name, int(match[3])


def _get(path, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    r = ghclient._run(["api", "--method", "GET", path], check=False, timeout=left)
    return json.loads(r.stdout) if r.returncode == 0 else None


def _included(repo, sha, head, deadline):
    if not (_SHA.fullmatch(sha) and _SHA.fullmatch(head)):
        return "unknown"
    if sha == head:
        return "exact"
    mirror = code_citations._mirror_dir(repo)
    if mirror and os.path.isdir(os.path.join(mirror, ".git")) and deadline > time.monotonic():
        check = worktree._git(mirror, "merge-base", "--is-ancestor", sha, head,
                              offline=True, check=False, timeout=max(.01, deadline - time.monotonic()))
        if check.returncode == 0:
            return "ancestor"
    compare = _get(f"repos/{repo}/compare/{sha}...{head}?per_page=1", deadline) or {}
    status = compare.get("status")
    if status in {"ahead", "identical"}:
        return "ancestor"
    return "absent" if status in {"behind", "diverged"} else "unknown"


def collect(repo, pr, head, body, replies, candidates, deadline, redact):
    """At most three direct references and five GETs. Never follow a returned URL."""
    deadline = min(deadline, time.monotonic() + 8)
    docs = []
    refs = {}
    remaining = 8000

    terms = [_terms(c["body"]) for c in candidates]

    def add(doc, text, limit):
        nonlocal remaining
        text = redact(text)
        limit = min(limit, remaining)
        excerpt = text
        if len(text) > limit:
            lines = text.splitlines()
            if doc["kind"] == "issue":
                # Preserve the leading description and table rows, not only URL neighbours.
                vocabulary = set().union(*terms)
                relevant = {0} | {i for i, line in enumerate(lines) if _terms(line) & vocabulary}
            else:
                relevant = {i for i, (line, heading) in enumerate(_sections(text))
                            if heading or _HINT.search(line) or _LINK.search(line)}
            if relevant:
                def order(i):
                    line = lines[i]
                    if doc["kind"] != "issue" and (sections[i][1] or _FOLLOW.search(line)):
                        return 0
                    if i in relevant:
                        return 1
                    return 2 if i-1 in relevant or i+1 in relevant else 3
                sections = list(_sections(text))
                chosen, left = [], limit
                for i in sorted(range(len(lines)), key=order):
                    if len(lines[i]) + 1 <= left:
                        chosen.append(i)
                        left -= len(lines[i]) + 1
                excerpt = "\n".join(lines[i] for i in sorted(chosen)) or text
        doc.update(text=excerpt[:limit], truncated=len(text) > limit,
                   sha256=hashlib.sha256(text.encode()).hexdigest())
        remaining -= len(doc["text"])
        docs.append(doc)

    add({"id": "pr", "kind": "pr_body"}, body, 3000)
    for reply in replies[:8]:
        if remaining <= 3600:
            break
        add({"id": reply["ref_id"], "kind": "author_reply", "for": reply["for"]},
            reply["body"], min(800, remaining - 3600))
    candidate_ids = {c["ref_id"] for c in candidates}
    sources = [(c["ref_id"], c["body"]) for c in candidates] + [(d["id"], d["text"]) for d in docs]
    for origin, text in sources:
        for line, heading in _sections(text):
            for pos, key in enumerate(_refs(line, repo)):
                if key == (repo, pr):
                    continue
                from_candidate = origin in candidate_ids
                followup = not from_candidate and (heading or _FOLLOW.search(line))
                line_terms = _terms(line)
                overlap = max((len(line_terms & words) for words in terms), default=0)
                if from_candidate and _DEPENDS.search(line):
                    tier = 0
                elif followup:
                    tier = 1 if pos == 0 else 3
                else:
                    tier = 2 if from_candidate else 4
                item = refs.setdefault(key, {"origins": [], "priority": (5, 0), "followup_origins": []})
                item["priority"] = min(item["priority"], (tier, -overlap))
                if followup and origin not in item["followup_origins"]:
                    item["followup_origins"].append(origin)
                if origin not in item["origins"]:
                    item["origins"].append(origin)

    budget = 5
    ordered = sorted(refs, key=lambda k: refs[k]["priority"])
    # Reserve a slot for an explicit author handoff even with many dependency comments.
    first_followup = next((k for k in ordered if refs[k]["followup_origins"]), None)
    if first_followup and first_followup != ordered[0]:
        ordered.remove(first_followup)
        ordered.insert(1, first_followup)
    for name, number in ordered[:3]:
        label = f"{name}#{number}"
        doc = {"id": label, "origins": refs[name, number]["origins"], "kind": "unknown",
               "followup_origins": refs[name, number]["followup_origins"],
               "lookup": "limit", "state": "unknown"}
        docs.append(doc)
        if not budget:
            continue
        try:
            budget -= 1
            issue = _get(f"repos/{name}/issues/{number}", deadline)
            if not issue or issue.get("number") != number or issue.get("url") != f"https://api.github.com/repos/{name}/issues/{number}":
                doc["lookup"] = "unavailable"
                continue
            doc.update(state=issue["state"], updated=issue.get("updated_at"), lookup="ok")
            if "pull_request" not in issue:
                docs.pop()
                add(dict(doc, kind="issue"), (issue.get("title") or "") + "\n" + (issue.get("body") or ""), 1200)
                continue
            doc.update(kind="pull", inclusion="unknown", lookup="limit")
            if name != repo or not budget:
                continue
            budget -= 1
            pull = _get(f"repos/{name}/pulls/{number}", deadline)
            if not pull or pull.get("url") != f"https://api.github.com/repos/{name}/pulls/{number}":
                doc["lookup"] = "unavailable"
                continue
            sha = pull.get("merge_commit_sha") or ""
            doc.update(merged=pull.get("merged") is True, lookup="ok")
            if doc["merged"] and _SHA.fullmatch(sha):
                doc["merge_sha"] = sha
                if sha == head or budget:
                    budget -= int(sha != head)
                    doc["inclusion"] = _included(repo, sha, head, deadline)
        except (subprocess.TimeoutExpired, TimeoutError):
            doc["lookup"] = "timeout"
        except (OSError, ValueError, RuntimeError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
            doc["lookup"] = "unavailable"
    omitted_replies = len(replies) - sum(d["kind"] == "author_reply" for d in docs)
    return {"documents": docs, "omitted": max(0, len(refs) - 3) + omitted_replies}


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def evidence_context(ctx):
    """GitHub updated_at can move without any change to the evidence."""
    if not ctx:
        return {}
    return {**ctx, "documents": [
        {k: v for k, v in doc.items() if k != "updated"} for doc in ctx.get("documents", [])
    ]}


def _group_context(ctx, sources, refs):
    # Keep the PR and replies, plus server-bound citations and direct dependencies.
    # A model cannot hide a dependency explicitly named by a source or its reply.
    docs = ctx.get("documents", [])
    origins = sources.union(d["id"] for d in docs if d["kind"] == "author_reply"
                            and sources.intersection(d["for"]))
    relevant = [d for d in docs if d["kind"] in {"pr_body", "author_reply"}
                or d["id"] in refs or origins.intersection(d.get("origins", []))]
    return {**ctx, "documents": relevant}


def apply_clearance(collected, groups, contract):
    """Only verified identical issues can inherit a previous focused review.

    Model prose, timing relative to our review and digest IDs are not evidence.
    Bind source edits, HEAD, context, risk and code locations before aggregation.
    """
    previous = collected.get("lens_clearance") or {}
    ctx = collected.get("gap_context") or {}
    candidates = sorted((c["ref_id"], c.get("body_sha"), c.get("updated_at"), c.get("review_state"),
                         c.get("is_resolved"), c.get("is_outdated")) for c in collected["candidates"])

    def snapshot(context):
        return _hash([collected["repo"], collected["pr_number"], collected["head_sha"], contract,
                      collected.get("diff_sha"), collected.get("file_context_sha"), candidates, context,
                      collected.get("comments_total"), collected.get("reviews_total"),
                      collected.get("threads_unavailable"), collected.get("threads_truncated")])

    active = any(f["blocking_level"] == "blocking" and f["status"] in
                 {"open", "posted", "confirmed", "unresolved"} for f in collected.get("our_ledger_findings", []))
    if (active or collected.get("local_dryrun_blocking_count") or collected.get("candidates_omitted")
            or collected.get("threads_unavailable") or collected.get("threads_truncated")
            or any(doc.get("lookup", "ok") not in {"ok", "limit"} for doc in ctx.get("documents", []))):
        return
    reusable = set(previous.get("keys", [])) if previous.get("head_sha") == collected["head_sha"] else set()
    evidence = evidence_context(ctx)
    # Pre-change v5 keys are reusable only on an exact full-context match.
    original = snapshot(ctx) if reusable else None
    for group in groups:
        if (group["gap_verdict"] not in {"likely_missed_blocker", "needs_check"}
                or group["external_only"] or group["gap_verdict_downgraded"]):
            continue
        locations = sorted((c["path"], c["start_line"], c["end_line"]) for c in group["code_citations"])
        if not locations:
            continue
        sources = sorted(s["ref_id"] for s in group["sources"])
        refs = sorted(d["id"] for d in group["context_refs"])
        relevant = _group_context(evidence, set(sources), refs)
        if any(d.get("lookup") == "limit" for d in relevant["documents"]):
            continue
        identity = [sources, locations, sorted(group["affected_files"]), group["harm_class"],
                    group["gap_verdict"], sorted(group["related_finding_ids"]), group["category"], refs]
        key = _hash([snapshot(relevant), *identity])
        group["lens_key"] = key
        if not reusable:
            continue
        match = key if key in reusable else _hash([original, *identity])
        if match not in reusable:
            continue
        reusable.remove(match)
        group.update(prior_gap_verdict=group["gap_verdict"], prior_gap_reason=group["gap_reason"],
                     cleared_by_digest=previous["digest_id"], gap_verdict="contract_non_blocking",
                     disposition="lens_cleared", disposition_label=LABELS["lens_cleared"],
                     gap_verdict_label=LABELS["lens_cleared"], group_action_label="집중 재리뷰 통과 유지",
                     gap_reason="같은 커밋에서 같은 지적과 코드 근거를 집중 검토했고 추가 차단 근거가 없습니다.",
                     next_check_point="")


def evaluate(group, collected, source_ids, findings, citations, sanitize):
    """Rebind only evidence reachable from this group's sources, never model URLs."""
    docs = collected.get("gap_context", {}).get("documents", [])
    ids = group.get("context_ref_ids")
    ids = {s for s in ids if isinstance(s, str)} if isinstance(ids, list) else set()
    authors = [d for d in docs if d["id"] in ids and
               (d["kind"] == "pr_body" or d["kind"] == "author_reply" and source_ids.intersection(d["for"]))]
    origins = source_ids.union(d["id"] for d in authors)
    linked = [d for d in docs if d["id"] in ids and origins.intersection(d.get("origins", []))]
    harm = str(group.get("harm_class") or "unknown")
    if harm not in HIGH | {"limited", "none"}:
        harm = "unknown"
    disposition = str(group.get("disposition") or "")
    base = str(group.get("code_verdict") or "")
    verdict = str(group.get("gap_verdict") or "")
    conflict = any(f["blocking_level"] == "blocking" and f["status"] in
                   {"posted", "confirmed", "unresolved", "open"} for f in findings)
    result = {
        "harm_class": harm,
        "context_refs": [{key: doc[key] for key in ("id", "kind", "lookup", "state", "inclusion", "truncated")
                          if key in doc} for doc in authors + linked],
        "disposition": "", "external_only": False,
    }
    if verdict == "likely_missed_blocker":
        return result, ""
    if base == "likely_missed_blocker":
        return result, "blocking_code"
    if conflict or (harm in HIGH and disposition not in {"resolved", "refuted"}):
        return result, "risk_conflict"
    if group.get("check_kind") == "prerequisite" and not citations and not group.get("affected_files"):
        pulls = [d for d in linked if d["kind"] == "pull" and source_ids.intersection(d["origins"])]
        result["external_only"] = True
        if (disposition == "prerequisite_met" and harm == "none" and len(pulls) == 1
                and pulls[0].get("merged") and pulls[0]["inclusion"] in {"exact", "ancestor"}
                and verdict == "contract_non_blocking"):
            result["disposition"] = disposition
            return result, ""
        return result, "unverified_prerequisite"
    if disposition == "prerequisite_met":
        return result, "unverified_prerequisite"
    if verdict == "already_in_ledger":
        if any(f["status"] in {"resolved", "deferred", "dismissed", "rejected", "non_blocking", "nit"}
               or f["blocking_level"] in {"non_blocking", "nit"} for f in findings):
            return result, ""
        return result, "no_matching_ledger_finding"
    if verdict != "contract_non_blocking":
        return result, ""
    if collected.get("gap_context") and (harm == "unknown" or base != "contract_non_blocking"):
        return result, "unverified_impact"
    if disposition in {"refuted", "resolved", "deferred"} and not citations:
        return result, "no_verified_code_citation"
    if disposition == "deferred":
        quote = str(group.get("defer_quote") or "").strip()
        issue_quote = str(group.get("issue_quote") or "").strip()
        if harm not in {"none", "limited"} or base != "contract_non_blocking":
            return result, "unverified_impact"
        result["disposition"] = "reference"
        result["followup_unverified"] = True
        for author in authors:
            if len(quote) < 8 or quote not in author["text"]:
                continue
            for issue in linked:
                if (issue["kind"] == "issue" and author["id"] in issue.get("followup_origins", [])
                        and issue["state"] == "open" and len(issue_quote) >= 8
                        and issue_quote in issue["text"] and issue["id"] in {
                            f"{r}#{n}" for r, n in _refs(quote, collected["repo"])}):
                    result.update(disposition="deferred", followup_unverified=False,
                                  defer_quote=sanitize(quote, 240), issue_quote=sanitize(issue_quote, 240))
                    return result, ""
        return result, ""
    result["disposition"] = disposition if disposition in {"resolved", "refuted"} else "reference"
    return result, ""
