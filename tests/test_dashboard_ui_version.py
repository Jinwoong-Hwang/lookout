"""업데이트 뒤 열려 있던 창이 새 화면 코드를 스스로 다시 불러오는지 — 서버가 화면 버전을 모든 응답에 싣고,
페이지는 자기 버전을 품고 있다가 폴링 때 다르면 새로 고친다."""
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from src import config, dashboard, db


class UiVersionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        p = mock.patch.dict(config.CFG, {"db_path": os.path.join(self.dir, "t.sqlite")})
        p.start()
        self.addCleanup(p.stop)
        db.init()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_page_carries_its_version_and_is_not_cached(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
            self.assertEqual(r.headers["X-Lookout-UI"], dashboard.UI_VERSION)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertIn(f"const UI_VERSION='{dashboard.UI_VERSION}';", html)
        self.assertNotIn("__UI_VERSION__", html)

    def test_api_responses_carry_the_version_the_page_compares(self):
        with urllib.request.urlopen(self.base + "/api/recap") as r:
            self.assertEqual(r.headers["X-Lookout-UI"], dashboard.UI_VERSION)
        # 페이지는 /api/board 응답 헤더를 보고, 다르면 새로 고친다(설정 창이 열려 있으면 기다린다)
        self.assertIn("rb.headers.get('X-Lookout-UI')", dashboard.HTML)
        self.assertIn("location.reload()", dashboard.HTML)

    def test_version_follows_the_page_code(self):
        self.assertEqual(len(dashboard.UI_VERSION), 12)
        self.assertEqual(dashboard.UI_VERSION, dashboard._compute_ui_version())

    def test_board_and_html_expose_hybrid_tier_reason_and_axis_labels(self):
        self.assertIn("TIER_AXIS_LABEL", dashboard.HTML)
        self.assertIn("TIER_LABEL_KO", dashboard.HTML)
        self.assertIn("RISK_SIGNAL_KO", dashboard.HTML)
        self.assertIn("formatTierLabelJS", dashboard.HTML)
        self.assertIn("formatTierReasonJS", dashboard.HTML)
        self.assertIn("hybrid_tier_reason", dashboard.HTML)
        with db.connect() as c:
            cid = db.upsert_card(
                c,
                "pr-auto-review:zigbang/ceo-client#9999:review:1",
                "review",
                "zigbang/ceo-client",
                9999,
                "commented",
                head_sha="a" * 40,
                payload={
                    "title": "test: unit",
                    "author": "dev",
                    "hybrid_tier": "light",
                    "hybrid_tier_reason": "light(types=['test_only'],lines=20,files=1)",
                },
            )
            c.execute("UPDATE cards SET engine='auto' WHERE id=?", (cid,))
        self.assertTrue(cid)
        board = dashboard.build_board()
        card = next(x for x in board if x["pr"] == 9999)
        self.assertEqual(card["hybrid_tier"], "light")
        self.assertEqual(card["hybrid_tier_reason"], "light(types=['test_only'],lines=20,files=1)")

        node = shutil.which("node")
        if node:
            import subprocess
            from tests.test_advanced_models import _js_fn
            html = dashboard.HTML
            consts = html[html.index("const TIER_AXIS_LABEL="):html.index("function formatTierLabelJS(")]
            js_code = (
                consts
                + "\n" + _js_fn(html, "formatTierLabelJS")
                + "\n" + _js_fn(html, "_fmtReasonParamsJS")
                + "\n" + _js_fn(html, "formatTierReasonJS")
                + """
const cases = [
  ['gap_lens_focus', '쟁점 집중 렌즈'],
  ['scoped:default_standard', '증분 범위 · 기본 표준'],
  ['scoped:uncertain->standard', '증분 범위 · 분류 미확정→표준'],
  ["scoped:light(types=['test_only'],lines=20,files=1)", '증분 범위 · 경량 대상 (테스트 전용 · 20줄 · 1파일)'],
  ['large_or_omitted+risk(auth_token_boundary)', '대형/생략 + 인증·토큰·세션 경계'],
  ['converge_deep(rt=2,open_blocking=1)', '심층 수렴 (왕복 2회 · 미해결 차단 1건)'],
  ['sync_pattern(branch:release/1.0)', '동기화 PR (브랜치: release/1.0)'],
];
for (const [inp, exp] of cases) {
  const got = formatTierReasonJS(inp);
  if (got !== exp) {
    console.error('MISMATCH', inp, 'got=', got, 'exp=', exp);
    process.exit(1);
  }
}
console.log('TIER_REASON_KO_OK');
"""
            )
            proc = subprocess.run([node, "-e", js_code], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("TIER_REASON_KO_OK", proc.stdout)

    def test_coverage_uses_completed_head_and_saved_policy_for_approval(self):
        from src import guidelines, review_store

        repo, pr, head = "owner/repo", 23, "b" * 40
        attempt = "review:coverage"
        policy = guidelines.load_policy()
        with mock.patch.dict(config.CFG, reviews_dir=self.dir):
            review_store.write_guidelines_snapshot(repo, pr, policy)
            with db.connect() as c:
                cid = db.upsert_card(c, attempt, "review", repo, pr, head_sha=head, status="archived")
                db.reserve_attempt(c, attempt, cid, repo, pr, head, guidelines_hash=guidelines.guidelines_hash(policy))
                db.complete_attempt(c, attempt,
                                    file_diff_hashes={"core.py": "1", "docs/run.sh": "2", "docs/help.md": "3",
                                                      "pkg/readme.ko.md": "4", "yarn.lock": "5"},
                                    included_file_hashes={"core.py": "1", "docs/run.sh": "old", "gone": "old",
                                                          "docs/help.md": "3"})
                db.set_partial_review_override(c, repo, pr, head_sha=head, waived_hashes={"docs/run.sh": "2"})
                meta = {"review_pipeline": "hybrid", "review_attempt_id": attempt, "review_card_id": cid}
                db.upsert_card(c, "approve:coverage", "approve", repo, pr, "approve_blocked", head, payload=meta)
            summary = dashboard.build_board()[0]["coverage"]
            self.assertEqual(summary, {"required_total": 2, "required_reviewed": 1,
                                       "waived": ["docs/run.sh"], "optional_reviewed": 1,
                                       "excluded": ["yarn.lock"], "required_pending": [],
                                       "optional_omitted": ["pkg/readme.ko.md"]})
            with db.connect() as c:
                c.execute("UPDATE pr_review_state SET last_completed_head='older'")
            self.assertIsNone(dashboard.build_board()[0]["coverage"])

    def test_detail_modal_unifies_findings_ledger_and_separates_digest_brief(self):
        import json
        import subprocess
        from tests.test_advanced_models import _js_fn

        html = dashboard.HTML
        self.assertNotIn('<div class="lbl">이전 리뷰', html)
        self.assertIn("✨ 전체 리뷰어 미해결 쟁점 요약", html)
        self.assertIn("사람·봇·Lookout 스레드 통합", html)
        self.assertIn("리뷰 지적 · 완화", html)
        self.assertIn('id="relaxHistGroup"', html)
        self.assertIn("누적 처리 이력", html)
        self.assertIn(".modal-detail .mbody > .tbrief-fold", html)
        self.assertIn(".modal-detail #digestPanelHost.cd-collapsed", html)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        helpers = (
            "esc", "escA", "repoShort", "findingOutcomeBadge", "dryrunApproveWarn",
            "renderDigestHostHtml", "clearDigestTimer", "clearRelaxReviewTimer",
        )
        open_modal_src = html[html.index("function openModal("):html.index("function clearDigestTimer()")]
        fn_code = "\n".join(_js_fn(html, n) for n in helpers) + "\n" + open_modal_src
        harness = r"""
const SEVC={critical:'#fb7185',high:'#fb7185',medium:'#fbbf24',low:'#60a5fa'};
const LOCAL_ACCEPT_EV='operator local accept (foreign)';
const BLK_LABEL={open_blocking:'미해결 차단',foreign_blocking_open:'타 리뷰어 차단'};
const TRIAGE_BRIEF_CACHE={};
const window={};
function pill(c){return 'color:'+c;}
function stripe(c){return c;}
function repoColor(){return '#60a5fa';}
function smeta(s){return {c:'#60a5fa',ko:s};}
function prCatMeta(){return {c:'#60a5fa',ic:'🐛',l:'수정'};}
function stripHtmlComments(s){return String(s||'');}
function renderMiniMd(s){return esc(s);}
function closeDiag(){}
function rdLabel(e){return e||'auto';}
function formatTierLabelJS(t){return t;}
function formatTierReasonJS(r){return r;}
function groupAreasJS(){return [];}
function mergeReadinessInfo(k){return [k,'#4ade80'];}
function fmtWaitAge(){return null;}
function fadAttrs(){return '';}
function renderFindingDispositionBadge(){return '';}
function renderFindingDispositionDrawer(){return '';}
function renderModalProgress(){return '';}
function renderTriageBriefBody(){return '';}
function renderTriageLinks(){return '';}
function loadTriageBrief(){}
function loadRelaxPanel(){}
function loadDigestPanel(){}
function loadCommentBody(){}

const modalEl={className:'', innerHTML:''};
const ovEl={classList:{add(){}, remove(){}}};
const document={
  getElementById(id){
    if(id==='modal')return modalEl;
    if(id==='ov')return ovEl;
    return null;
  }
};
""" + fn_code + r"""
openModal({
  id: 501, kind: 'review', status: 'commented', pipeline: 'hybrid',
  repo: 'zigbang/ceo-client', pr: 1349, head: '53854997b7', author: 'dev',
  title: 'fix: sample', url: 'https://github.com/zigbang/ceo-client/pull/1349',
  engine: 'auto', hybrid_tier: 'standard', prior_reviews: 2, roundtrip_count: 1,
  lgtm_blockers: ['open_blocking'], open_blocking: 1,
  findings: [
    {id: 11, status: 'posted', blocking_level: 'blocking', severity: 'high', confidence: 'high', file: 'src/a.ts', line: 10, title: '활성 내 차단', problem: 'p1', comment_id: 'https://github.com/zigbang/ceo-client/pull/1349#issuecomment-11'},
    {id: 12, status: 'dismissed', blocking_level: 'blocking', severity: 'medium', confidence: 'high', file: 'src/b.ts', line: 20, title: '현재 카드에서 철회된 지적', problem: 'p2', decision_evidence: 'relax_request:inferred:https://github.com/zigbang/ceo-client/pull/1349#issuecomment-99'}
  ],
  closure: {resolved: 2, dismissed: 1, accepted: 1, withdrawn: 0, local_accepted: 0, deferred: 0, unresolved: 1, pending: 0},
  closure_history: [
    {id: 12, title: '현재 카드에서 철회된 지적', file: 'src/b.ts', line: 20, status: 'dismissed', decision_evidence: 'relax_request:inferred:https://github.com/zigbang/ceo-client/pull/1349#issuecomment-99'},
    {id: 9, title: '이전 라운드 해결 지적', file: 'src/old.ts', line: 5, status: 'resolved', decision_evidence: ''}
  ],
  comments: []
});
const html=modalEl.innerHTML;
const gate={id:502,kind:'approve',status:'approve_blocked',pipeline:'hybrid',repo:'owner/repo',pr:23,
  title:'coverage',findings:[],comments:[],omitted_code_files:['docs/run.sh'],
  coverage:{required_reviewed:1,required_total:2,waived:['docs/run.sh'],optional_reviewed:1,
            optional_omitted:['docs/<tag>.md'],excluded:['yarn.lock']}};
openModal(gate);
const approved=modalEl.innerHTML;
openModal({...gate,approve_blockers:['foreign_blocking_open']});
console.log(JSON.stringify({html,approved,held:modalEl.innerHTML}));
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        result = json.loads(proc.stdout)
        rendered = result["html"]
        self.assertIn("필수 검토 1/2개", result["approved"])
        self.assertIn("정책 제외 1개", result["approved"])
        self.assertIn("선택 파일 1개 생략", result["approved"])
        self.assertIn("필수 파일 1개 수동 생략", result["approved"])
        self.assertIn("docs/&lt;tag&gt;.md", result["approved"])
        self.assertNotIn("미검토 파일 목록", result["approved"])
        self.assertIn("차단 없음", result["approved"])
        self.assertIn("승인 보류", result["held"])
        self.assertNotIn("차단 없음", result["held"])
        self.assertIn("내 지적 · 1건 (차단 1)", rendered)
        self.assertEqual(rendered.count("현재 카드에서 철회된 지적"), 1)
        self.assertIn("이전 라운드 해결 지적", rendered)
        self.assertIn("작성자 답글 완화 요청(추정) 수락으로 철회됨", rendered)
        self.assertIn("원본 답글 ↗", rendered)
        self.assertNotIn("relax_request:inferred:", rendered)
        self.assertNotIn("⚠️ 미해결", rendered)

    def test_build_board_deduplicates_superseded_dryrun_comments(self):
        with db.connect() as c:
            # 1) comment_dryrun followed by comment_dryrun_published -> only published 1 item remains
            k1 = "pr-auto-review:zigbang/product-hub#6546:review:1"
            db.upsert_card(c, k1, "review", "zigbang/product-hub", 6546, "commented", head_sha="a" * 40)
            db.log_event(c, "comment_dryrun", k1, {"body": "draft body", "fps": ["fp1"]})
            db.log_event(c, "comment_dryrun_published", k1, {
                "body": "draft body",
                "url": "https://github.com/zigbang/product-hub/pull/6546#issuecomment-1",
                "fps": ["fp1"],
            })

            # 2) dryrun only (not yet published) -> draft stays visible
            k2 = "pr-auto-review:zigbang/product-hub#6547:review:1"
            db.upsert_card(c, k2, "review", "zigbang/product-hub", 6547, "commented", head_sha="b" * 40)
            db.log_event(c, "comment_dryrun", k2, {"body": "pending draft", "fps": ["fp2"]})

            # 3) published followed by a newer dryrun -> older dryrun dropped, published + newer dryrun kept
            k3 = "pr-auto-review:zigbang/product-hub#6548:review:1"
            db.upsert_card(c, k3, "review", "zigbang/product-hub", 6548, "commented", head_sha="c" * 40)
            db.log_event(c, "comment_dryrun", k3, {"body": "old draft", "fps": ["fp3"]})
            db.log_event(c, "comment_dryrun_published", k3, {
                "body": "published body",
                "url": "https://github.com/zigbang/product-hub/pull/6548#issuecomment-2",
                "fps": ["fp3"],
            })
            db.log_event(c, "comment_post_recovered", k3, {
                "url": "https://github.com/zigbang/product-hub/pull/6548#issuecomment-2",
                "fps": ["fp3"],
            })
            db.log_event(c, "comment_dryrun", k3, {"body": "follow-up draft", "fps": ["fp4"]})

        board = {x["pr"]: x for x in dashboard.build_board()}
        self.assertEqual(len(board[6546]["comments"]), 1)
        self.assertEqual(board[6546]["comments"][0]["type"], "comment_dryrun_published")
        self.assertEqual(board[6546]["comments"][0]["url"], "https://github.com/zigbang/product-hub/pull/6546#issuecomment-1")

        self.assertEqual(len(board[6547]["comments"]), 1)
        self.assertEqual(board[6547]["comments"][0]["type"], "comment_dryrun")

        self.assertEqual(
            [(cm["type"], cm["body"]) for cm in board[6548]["comments"]],
            [("comment_dryrun_published", "published body"), ("comment_dryrun", "follow-up draft")],
        )
        self.assertIn("미게시 초안 (DRYRUN)", dashboard.HTML)


if __name__ == "__main__":
    unittest.main()
