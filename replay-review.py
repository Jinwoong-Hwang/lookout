#!/usr/bin/env python3
"""리뷰 파이프라인을 게시 없이 실제 PR 로 재현한다.

리뷰 로직을 고친 뒤 "정말 안 올라가는가"를 확인하는 자리다. 단위 테스트는 붙인
가짜 회신으로 돌지만, #10066 의 버그는 실제 댓글 모양(묶음·리뷰 본문·작성자
계정의 봇 글)에서만 드러났다. 그래서 진짜 PR, 진짜 엔진으로 돌리되 게시만 막는다.

안전장치 세 겹:
  1. 스크래치 DB — 라이브(~/hermes-pr/db)를 .backup 으로 복사해 그 사본만 건드린다
  2. dry_run_comments / dry_run_approve 강제
  3. ghclient.pr_comment·pr_approve 를 예외 함수로 교체 — dry-run 플래그가
     어디선가 꺼져 있어도 게시가 물리적으로 불가능하다
  그리고 실행 전후로 PR 의 코멘트 수와 updatedAt 을 대조해 무변경을 확인한다.

clone 캐시는 라이브와 공유한다(zigbang-client 는 1.2G 라 재클론이 비현실적).
worktree 는 스크래치에 만들고 끝나면 prune 한다.

엔진은 config.default_review_engine 을 따른다(--engine 으로 덮어쓴다). 두 엔진의
리뷰 프롬프트가 갈리고 closure 응답 형식도 엔진마다 다를 수 있어, 배포 전에는
양쪽 다 돌려보는 편이 안전하다.

사용:
  python3 replay-review.py zigbang/zigbang-client 10066
  python3 replay-review.py zigbang/zigbang-client 10066 --engine claude
  python3 replay-review.py zigbang/zigbang-client 10066 --second-pass

--second-pass 는 "커밋 하나 더 얹은 head" 를 흉내낸다. 1차 실행 뒤 '마지막으로
판정한 시점' 을 head 의 **실제 부모 커밋**으로 돌려놓고 한 번 더 돌린다. 가짜
sha 를 쓰면 두 커밋 사이 변경 파일을 계산할 수 없어 호출 게이트가 늘 '모름' 으로
빠지므로, 실제 조상이어야 한다. 이 경로로만 확인되는 것 둘 —
  · 작성자 회신이 한 번뿐인 상태에서 새 커밋이 와도 보류가 유지되는가
  · 달라진 게 없는 지적의 closure 호출을 실제로 건너뛰는가

종료 코드:
  0 = 게시될 것 없음
  1 = 드라이런 댓글 초안 생성됨
  2 = 실행 전후 PR 외부 변경 감지
  3 = 파이프라인 단계 실행 실패
  4 = GitHub 쓰기 차단 위반 (pr_comment / pr_approve 호출 시도)
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback

HOME = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HOME)

from src import config  # noqa: E402




class StageFailed(RuntimeError):
    """단계가 깨졌다 — 뒤 단계·2차를 이어가면 같은 실패를 반복한다."""


class WriteViolation(AssertionError):
    """드라이런 쓰기 가드 위반 — 전용 종료 코드 4로 분리한다."""


def log(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def gh_text(args):
    proc = subprocess.run([config.resolve_bin(config.CFG["gh_bin"]), *args],
                          capture_output=True, text=True, env=config.subprocess_env())
    if proc.returncode != 0:
        raise SystemExit(f"gh 실패: {' '.join(args)}\n{proc.stderr.strip()[:400]}")
    return proc.stdout.strip()


def gh_json(args):
    """`gh api -q` 는 스칼라를 따옴표 없이 뱉는다 — 객체를 뽑는 질의에만 쓸 것."""
    out = gh_text(args)
    return json.loads(out) if out else None


def pr_fingerprint(repo, pr):
    """게시 무변경을 확인할 지문 — 코멘트 수 + 마지막 갱신 시각."""
    info = gh_json(["api", f"repos/{repo}/pulls/{pr}",
                    "-q", "{updated_at, comments, review_comments}"])
    return info


def copy_live_db(dest):
    live = os.path.expanduser("~/hermes-pr/db/kanban.sqlite")
    if not os.path.isfile(live):
        live = config.path("db/kanban.sqlite")
    if os.path.exists(dest):
        os.remove(dest)
    if not os.path.isfile(live):
        return "(fresh)"
    src = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    src.backup(dst)
    src.close()
    dst.close()
    return live


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("pr", type=int)
    # 기본값은 운영 설정을 따른다 — 검증은 실제로 도는 엔진으로 해야 의미가 있다.
    # claude 로만 확인하면 closure 계약(reply_comment_id + 정확한 연속 인용)을
    # 그 엔진이 지켰다는 증거일 뿐이고, 리뷰 프롬프트도 엔진별로 갈린다.
    valid_engines = ("claude", "codex", "agy")
    default_engine = config.CFG.get("default_review_engine") or "codex"
    if default_engine not in valid_engines:
        default_engine = "codex"
    ap.add_argument("--engine", default=None, choices=valid_engines,
                    help=f"명시적 엔진 오버라이드 (미지정 시 legacy={default_engine}, hybrid=policy.json 티어 프리셋)")
    ap.add_argument("--pipeline", default="legacy", choices=("legacy", "hybrid"),
                    help="실행할 리뷰 파이프라인 (legacy | hybrid)")
    ap.add_argument("--workdir", default=os.path.join(HOME, ".replay"))
    ap.add_argument("--share-repo-cache", action="store_true",
                    help="운영 repo_cache_dir(~/hermes-pr/repos)를 공유한다 (기본은 완전 격리)")
    ap.add_argument("--isolate-cache", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--count-dryrun-roundtrip", action="store_true",
                    help="드라이런 blocking 초안도 roundtrip_count에 포함 (수렴 테스트 전용)")
    ap.add_argument("--head", action="append", default=[],
                    help="지정 head SHA를 순서대로 리플레이 (여러 번 지정 시 다중 head 패스)")
    ap.add_argument("--local-repo", default="",
                    help="오프라인 로컬 Git 저장소 경로 (GitHub API 호출 없이 다중 head 리플레이)")
    ap.add_argument("--base", default="",
                    help="명시적 비교 base ref/SHA (--local-repo 또는 특정 base 지정 시)")
    ap.add_argument("--title", default="",
                    help="PR 제목 (--local-repo 오프라인 모드용)")
    ap.add_argument("--override-dir", default="",
                    help="명시적 커스텀 지침 디렉터리 오버라이드 (hybrid 파이프라인)")
    ap.add_argument("--no-custom", action="store_true",
                    help="커스텀 지침을 무시하고 내장 guidelines/만으로 실행")
    ap.add_argument("--second-pass", action="store_true",
                    help="새 커밋이 온 상황을 흉내내 한 번 더 돌린다")
    args = ap.parse_args()
    args.explicit_engine = args.engine
    if args.engine is None:
        args.engine = default_engine

    run_dir = os.path.join(args.workdir, args.pipeline)
    os.makedirs(run_dir, exist_ok=True)
    db_path = os.path.join(run_dir, "replay.sqlite")
    live = copy_live_db(db_path)
    log(f"DB 사본: {live} → {db_path} (pipeline={args.pipeline})")

    # run-demo.py 와 같은 방식 — CFG 를 덮은 뒤에 import 해야 반영된다
    config.CFG["db_path"] = db_path
    config.CFG["worktree_dir"] = os.path.join(run_dir, "worktrees")
    config.CFG["reviews_dir"] = os.path.join(run_dir, "reviews")
    config.CFG["review_pipeline"] = args.pipeline
    if args.share_repo_cache and not args.isolate_cache:
        shared_repos = os.path.expanduser("~/hermes-pr/repos")
        if os.path.isdir(shared_repos):
            config.CFG["repo_cache_dir"] = shared_repos
        else:
            config.CFG["repo_cache_dir"] = os.path.join(run_dir, "repos")
    else:
        # S8a: complete scratch isolation by default
        config.CFG["repo_cache_dir"] = os.path.join(run_dir, "repos")
    config.CFG["dry_run_comments"] = True
    config.CFG["dry_run_approve"] = True
    config.CFG["notify_enabled"] = False
    config.CFG["count_dryrun_roundtrip"] = bool(args.count_dryrun_roundtrip)

    from src import (  # noqa: E402
        approver, commenter, db, ghclient, guideline_store, guideline_test,
        notify, prdiff, prompt_tpl, reviewer, verifier, worktree,
    )
    from pathlib import Path  # noqa: E402

    orig_default_store = guideline_store.default_store
    if args.no_custom or args.override_dir:
        builtin_dir = Path(os.path.realpath(config.path("guidelines")))
        ov_dir = None if args.no_custom else Path(os.path.realpath(os.path.expanduser(args.override_dir)))
        custom_store = guideline_store.GuidelineStore(builtin_dir, ov_dir, lkg_path=None)
        guideline_store.default_store = lambda: custom_store

    saw = watch_prompts(prompt_tpl)

    # 라이브 DB 사본은 그 시점 스키마 그대로다 — 운영은 tick 이 db.init() 으로
    # 마이그레이션하므로, 재현도 같은 단계를 거쳐야 새 칼럼이 생긴다.
    db.init()

    orig_pr_comment = ghclient.pr_comment
    orig_pr_approve = ghclient.pr_approve
    orig_pr_review_comment = ghclient.pr_review_comment
    orig_notify_send = notify.send
    orig_prompt_render = getattr(prompt_tpl, "_orig_render", None)
    orig_prdiff_fetch = prdiff.fetch
    orig_pr_view = ghclient.pr_view
    orig_pr_author_identity = ghclient.pr_author_identity
    orig_collect_author_replies = ghclient.collect_author_replies
    orig_list_review_comments = ghclient.list_review_comments
    orig_other_bot_findings = ghclient.other_bot_findings
    orig_my_login = ghclient.my_login
    orig_pr_conversation = ghclient.pr_conversation
    orig_pr_changed_files = ghclient.pr_changed_files
    orig_make_worktree = worktree.make_worktree
    orig_remove_worktree = worktree.remove_worktree
    orig_changed_files_between = worktree.changed_files_between
    orig_changed_hunks_between = worktree.changed_hunks_between

    def blocked(*_a, **_k):
        raise WriteViolation("replay: GitHub 쓰기 시도가 차단됐다")

    ghclient.pr_comment = blocked
    ghclient.pr_approve = blocked
    ghclient.pr_review_comment = blocked
    notify.send = lambda *_a, **_k: None  # S8c: suppress macOS notifications during replay

    local_repo = os.path.abspath(args.local_repo) if args.local_repo else ""
    replay_ctx = {"head_sha": "", "base_ref": args.base or ""}
    local_lock_cm = guideline_test.acquire_local_repo_lock(local_repo) if local_repo else None
    if local_lock_cm is not None:
        local_lock_cm.__enter__()

    try:
        if local_repo:
            if not os.path.isdir(local_repo):
                raise SystemExit(f"--local-repo 경로가 없습니다: {local_repo}")
            if not replay_ctx["base_ref"]:
                replay_ctx["base_ref"] = "main"
            heads = list(args.head) if args.head else [
                subprocess.check_output(["git", "-C", local_repo, "rev-parse", "HEAD"], text=True).strip()
            ]
            pr_info = {
                "number": args.pr,
                "state": "OPEN",
                "isDraft": False,
                "title": args.title or f"Local replay {args.repo}#{args.pr}",
                "url": f"https://github.com/{args.repo}/pull/{args.pr}",
                "baseRefName": replay_ctx["base_ref"],
                "headRefName": "replay-local",
                "headRefOid": heads[0],
                "author": {"login": "local-author"},
                "assignees": [{"login": "local-author"}],
                "reviews": [],
            }
            before = None

            def _local_pr_view(_repo, _pr):
                return {**pr_info, "headRefOid": replay_ctx["head_sha"] or heads[-1]}

            def _local_prdiff_fetch(_c, card):
                bref = card["base_sha"] or replay_ctx["base_ref"]
                # M1: three-dot diff matches GitHub PR diff / worktree.local_diff semantics (merge-base..head)
                return subprocess.check_output(
                    ["git", "-C", local_repo, "diff", f"{bref}...{card['head_sha']}"], text=True,
                )

            def _local_make_wt(_repo, pr, hsha, engine="", *, attempt_id="", slot=""):
                wt = worktree.worktree_path_for(args.repo, pr, hsha, attempt_id=attempt_id, slot=slot)
                os.makedirs(os.path.dirname(wt), exist_ok=True)
                if os.path.isdir(wt):
                    subprocess.run(["git", "-C", local_repo, "worktree", "remove", "--force", wt], capture_output=True)
                subprocess.run(["git", "-C", local_repo, "worktree", "add", "--detach", "--force", wt, hsha],
                               check=True, capture_output=True)
                # M2: apply same mise.toml & agy prompt-injection sanitization as production make_worktree
                worktree.sanitize_worktree(wt, engine)
                return wt

            def _local_remove_wt(_repo, wt):
                subprocess.run(["git", "-C", local_repo, "worktree", "remove", "--force", wt], capture_output=True)
                if os.path.isdir(wt):
                    shutil.rmtree(wt, ignore_errors=True)

            def _local_changed_files(_repo, a, b):
                if not a or not b:
                    return None
                if a == b:
                    return set()
                p = subprocess.run(["git", "-C", local_repo, "diff", "--name-only", f"{a}..{b}"],
                                   capture_output=True, text=True)
                if p.returncode != 0:
                    return None
                return {ln.strip() for ln in p.stdout.splitlines() if ln.strip()}

            def _local_changed_hunks(_repo, a, b):
                if not a or not b:
                    return None
                if a == b:
                    return {}
                p = subprocess.run(["git", "-C", local_repo, "diff", "-U0", f"{a}..{b}"],
                                   capture_output=True, text=True)
                if p.returncode != 0:
                    return None
                return prdiff.hunk_line_ranges(p.stdout or "")

            ghclient.pr_view = _local_pr_view
            ghclient.pr_author_identity = lambda _r, _p: {"login": "local-author", "assignees": ["local-author"]}
            ghclient.collect_author_replies = lambda _r, _p, _a: []
            ghclient.list_review_comments = lambda _r, _p: []
            ghclient.other_bot_findings = lambda *_a, **_k: []
            ghclient.my_login = lambda: "replay-bot"
            ghclient.pr_conversation = lambda *_a, **_k: []
            ghclient.pr_changed_files = lambda *_a, **_k: []
            prdiff.fetch = _local_prdiff_fetch
            worktree.make_worktree = _local_make_wt
            worktree.remove_worktree = _local_remove_wt
            worktree.changed_files_between = _local_changed_files
            worktree.changed_hunks_between = _local_changed_hunks
        else:
            before = pr_fingerprint(args.repo, args.pr)
            pr_info = orig_pr_view(args.repo, args.pr)
            if args.base:
                replay_ctx["base_ref"] = args.base
            elif isinstance(pr_info, dict) and pr_info.get("baseRefName"):
                replay_ctx["base_ref"] = pr_info["baseRefName"]
            heads = list(args.head) if args.head else [
                pr_info.get("headRefOid") or gh_text(["api", f"repos/{args.repo}/pulls/{args.pr}", "-q", ".head.sha"])
            ]
            # S8(d): when replaying explicit/multiple historical heads against a real GitHub PR,
            # compute per-head diffs locally via worktree.local_diff instead of ghclient.pr_diff
            # (which always returns the PR's latest head diff) and match pr_view headRefOid to the pass head.
            if args.head:
                def _head_scoped_prdiff_fetch(_c, card):
                    bref = card["base_sha"] or replay_ctx["base_ref"] or "HEAD"
                    return worktree.local_diff(card["repo"], card["pr_number"], card["head_sha"], bref)

                def _head_scoped_pr_view(r, p):
                    info = orig_pr_view(r, p)
                    if isinstance(info, dict) and replay_ctx["head_sha"]:
                        return {**info, "headRefOid": replay_ctx["head_sha"]}
                    return info

                prdiff.fetch = _head_scoped_prdiff_fetch
                ghclient.pr_view = _head_scoped_pr_view

        log(f"{args.repo}#{args.pr} @ {heads[0][:10]} · engine={args.engine} · pipeline={args.pipeline}"
            + (f" · heads={len(heads)}" if len(heads) > 1 else "")
            + (" · local-repo" if local_repo else ""))

        posted = 0
        try:
            for idx, h in enumerate(heads, 1):
                replay_ctx["head_sha"] = h
                label = f"{idx}차"
                posted += run_pass(db, ghclient, reviewer, verifier, commenter, approver, worktree,
                                   args, h, label=label, seen=saw, pr_info=pr_info,
                                   explicit_base=replay_ctx["base_ref"])
        except WriteViolation as e:
            log(f"!! 쓰기 차단 위반: {e}")
            return 4
        except StageFailed as e:
            log(f"!! {e} — 중단한다")
            return 3
        if args.second_pass and len(heads) == 1 and not local_repo:
            head = heads[0]
            replay_ctx["head_sha"] = head
            parent = gh_text(["api", f"repos/{args.repo}/commits/{head}",
                              "-q", ".parents[0].sha"])
            log("")
            log(f"=== 2차: 새 커밋이 온 상황 — 판정 시점을 부모 커밋 {parent[:10]} 로 ===")
            with db.connect() as c:
                n = c.execute(
                    """UPDATE findings SET decision_head=? WHERE repo=? AND pr_number=?
                       AND decision_head IS NOT NULL AND decision_head!=''""",
                    (parent, args.repo, args.pr)).rowcount
                m = c.execute(
                    """UPDATE findings SET last_judged_head=? WHERE repo=? AND pr_number=?
                       AND last_judged_head IS NOT NULL AND last_judged_head!=''""",
                    (parent, args.repo, args.pr)).rowcount
            changed = worktree.changed_files_between(args.repo, parent, head)
            log(f"결정 {n}건 · 판정시점 {m}건 되돌림 · 그 사이 변경 파일 "
                f"{len(changed) if changed is not None else '모름'}개")
            try:
                posted += run_pass(db, ghclient, reviewer, verifier, commenter, approver, worktree,
                                   args, head, label="2차", seen=saw, pr_info=pr_info,
                                   explicit_base=replay_ctx["base_ref"])
            except WriteViolation as e:
                log(f"!! 쓰기 차단 위반: {e}")
                return 4
            except StageFailed as e:
                log(f"!! {e} — 중단한다")
                return 3

        if not local_repo:
            after = pr_fingerprint(args.repo, args.pr)
            log("")
            if before != after:
                log(f"!! PR 이 변했다 — before={before} after={after}")
                return 2
            log(f"PR 무변경 확인 — 코멘트 {after['comments']}건 · "
                f"리뷰코멘트 {after['review_comments']}건 · updated_at {after['updated_at']}")
        if posted:
            log(f"!! 게시될 뻔한 묶음 {posted}건")
            return 1
        log("게시될 것 없음")
        return 0
    finally:
        ghclient.pr_comment = orig_pr_comment
        ghclient.pr_approve = orig_pr_approve
        ghclient.pr_review_comment = orig_pr_review_comment
        ghclient.pr_view = orig_pr_view
        ghclient.pr_author_identity = orig_pr_author_identity
        ghclient.collect_author_replies = orig_collect_author_replies
        ghclient.list_review_comments = orig_list_review_comments
        ghclient.other_bot_findings = orig_other_bot_findings
        ghclient.my_login = orig_my_login
        ghclient.pr_conversation = orig_pr_conversation
        ghclient.pr_changed_files = orig_pr_changed_files
        prdiff.fetch = orig_prdiff_fetch
        worktree.make_worktree = orig_make_worktree
        worktree.remove_worktree = orig_remove_worktree
        worktree.changed_files_between = orig_changed_files_between
        worktree.changed_hunks_between = orig_changed_hunks_between
        notify.send = orig_notify_send
        guideline_store.default_store = orig_default_store
        if orig_prompt_render is not None:
            prompt_tpl.render = orig_prompt_render
            if hasattr(prompt_tpl, "_orig_render"):
                delattr(prompt_tpl, "_orig_render")
        if local_repo and os.path.isdir(local_repo):
            subprocess.run(["git", "-C", local_repo, "worktree", "prune"], capture_output=True)
        if local_lock_cm is not None:
            local_lock_cm.__exit__(None, None, None)


def watch_prompts(prompt_tpl):
    """지적 하나를 판정하는 프롬프트에 **그 지적의 파일**이 실제로 들어갔는지 센다.

    #10066 에서 검증자는 지적 3건을 그 3건의 파일이 전부 빠진 diff 로 판정했다.
    예산에 밀려 빠진 것이라 이벤트로는 "71개 빠짐" 까지만 보이고, 빠진 것이 하필
    판정 대상이었다는 사실은 안 남는다. 사후에 그걸 알아내려고 실제 diff 를 다시
    패킹해 대조해야 했다 — 여기서 세 두면 다음부터는 실행 로그에 바로 뜬다.
    """
    seen, real = [], prompt_tpl.render
    prompt_tpl._orig_render = real

    def render(name, **kw):
        f, diff = kw.get("FILE"), kw.get("DIFF")
        if f and diff is not None:
            seen.append((name, f, f"b/{f}\n" in diff))
        return real(name, **kw)

    prompt_tpl.render = render
    return seen


def report_prompts(seen, label):
    if not seen:
        return
    missing = [(n, f) for n, f, ok in seen if not ok]
    log(f"[{label}] 판정 프롬프트 {len(seen)}건 중 대상 파일이 빠진 것 {len(missing)}건")
    for name, f, ok in seen:
        log(f"    {'O' if ok else 'X'} {name:<22} {f}")
    del seen[:]


def run_pass(db, ghclient, reviewer, verifier, commenter, approver, worktree, args, head, label,
             seen=(), pr_info=None, explicit_base=""):
    repo, pr = args.repo, args.pr
    key = f"replay:{args.pipeline}:{repo}#{pr}:{label}:{head}"
    with db.connect() as c:
        base = c.execute(
            """SELECT * FROM cards WHERE repo=? AND pr_number=? AND kind='review'
               ORDER BY id DESC LIMIT 1""", (repo, pr)).fetchone()
        payload = json.loads(base["payload"]) if base and base["payload"] else {}
        payload.pop("force_post", None)
        payload.pop("intro", None)
        if isinstance(pr_info, dict):
            payload.setdefault("title", pr_info.get("title") or "")
            payload.setdefault("url", pr_info.get("url") or "")
            payload.setdefault("author", ((pr_info.get("author") or {}).get("login") if isinstance(pr_info.get("author"), dict) else "") or "")
            payload["head_ref"] = pr_info.get("headRefName") or payload.get("head_ref") or ""
            payload["approval_state"] = ghclient.approval_state_from_pr_view(pr_info)
        payload["review_pipeline"] = args.pipeline
        if args.explicit_engine:
            payload["replay_engine"] = args.explicit_engine
        else:
            payload.pop("replay_engine", None)
        c.execute("DELETE FROM cards WHERE key=?", (key,))
        base_sha = explicit_base or (base["base_sha"] if base else None) or (
            pr_info.get("baseRefName") if isinstance(pr_info, dict) else None
        )
        card_id = db.upsert_card(c, key, "review", repo, pr, "intake", head,
                                 base_sha, payload=payload)
        c.execute("UPDATE cards SET engine=? WHERE id=?", (args.engine, card_id))
        priors = db.prior_open_findings(c, repo, pr, card_id)
        log(f"[{label}] 카드 #{card_id} ({args.pipeline}) · 기존 지적 {len(priors)}건")
        for p in priors:
            log(f"    [{p['status']}] {p['fp'].rsplit(':', 1)[-1]}")

    for name, fn, want in (("reviewer", reviewer.process, "intake"),
                           ("verifier", verifier.process, "verifying"),
                           ("commenter", commenter.process, "commenting"),
                           ("create_gate", approver.create_gate, "lgtm")):
        with db.connect() as c:
            card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            if card["status"] != want:
                log(f"[{label}] {name} 건너뜀 (status={card['status']})")
                continue
            t0 = time.time()
            try:
                fn(c, card)
            except WriteViolation:
                raise
            except Exception:
                log(f"[{label}] {name} 실패\n{traceback.format_exc()}")
                report_prompts(seen, label)
                report(db, repo, pr, card_id, key, label)
                # 단계가 깨진 뒤 2차를 이어가면 같은 실패를 한 번 더 반복할 뿐이다
                raise StageFailed(f"{label} {name}")
            log(f"[{label}] {name} 완료 {time.time() - t0:.0f}s")

    report_prompts(seen, label)
    return report(db, repo, pr, card_id, key, label)


def report(db, repo, pr, card_id, key, label):
    with db.connect() as c:
        card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        log(f"[{label}] 카드 최종 상태: {card['status']}")

        skipped = c.execute(
            "SELECT COUNT(*) n FROM events WHERE key=? AND type='finding_closure_skipped'",
            (key,)).fetchone()["n"]
        log(f"[{label}] closure 판정 (건너뜀 {skipped}건)")
        for e in c.execute("SELECT detail FROM events WHERE key=? AND type='finding_closure'",
                           (key,)):
            d = json.loads(e["detail"])
            src = d.get("reply_comment_id") or "-"
            log(f"    {d['status']:<14} {d['fp'].rsplit(':', 1)[-1][:46]:<48} 근거={src}")

        log(f"[{label}] 지적 상태")
        for f in c.execute(
                """SELECT * FROM findings WHERE repo=? AND pr_number=?
                   AND status NOT IN ('resolved','rejected') ORDER BY id""", (repo, pr)):
            note = (f["decision_evidence"] or "").replace("\n", " ")[:60]
            log(f"    [{f['status']:<14}] {f['fp'].rsplit(':', 1)[-1][:46]}"
                + (f"  ← {note}" if note else ""))

        posted = 0
        for e in c.execute("SELECT type, detail FROM events WHERE key=? AND type LIKE 'comment%'",
                           (key,)):
            log(f"[{label}] {e['type']}")
            if e["type"] in ("comment_posted", "comment_dryrun"):
                posted += 1
                if e["detail"]:
                    body = (json.loads(e["detail"]).get("body") or "")
                    log("--- 게시될 뻔한 본문 ---")
                    print(body, flush=True)
                    log("--- 끝 ---")
        return posted


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        cache_dir = config.path(config.CFG.get("repo_cache_dir", "repos"))
        if os.path.isdir(cache_dir):
            for d in os.listdir(cache_dir):
                rd = os.path.join(cache_dir, d)
                if os.path.isdir(os.path.join(rd, ".git")):
                    subprocess.run(["git", "-C", rd, "worktree", "prune"],
                                   capture_output=True)
    sys.exit(code)
