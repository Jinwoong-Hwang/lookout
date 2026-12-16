"""Slice 4 tests: Dashboard API routes, security gates, static assets, and JS XSS escape."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from src import config, dashboard, guideline_api, guideline_store, guideline_test, model_catalog

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILTIN_GUIDELINES = Path(os.path.realpath(REPO_ROOT / "guidelines"))


class GuidelinesDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-dash-gl-")))
        self.custom_dir = self.tmp / "custom"
        self.custom_dir.mkdir(parents=True, exist_ok=True)
        self.custom_gl = self.custom_dir / "guidelines"
        self.custom_gl.mkdir(parents=True, exist_ok=True)
        self.custom_models = self.custom_dir / "models.json"

        # Patch config/store/model_catalog to point at isolated temp custom dir (no git repo)
        self._patches = [
            mock.patch.object(config, "HERMES_HOME", self.tmp),
            mock.patch.dict(config.CFG, {"guidelines_dir": str(BUILTIN_GUIDELINES), "custom_dir": "custom", "custom_models_file": "custom/models.json", "custom_guidelines_dir": "custom/guidelines"}),
            mock.patch.object(model_catalog, "_custom_path", return_value=self.custom_models),
            mock.patch.object(model_catalog, "_lkg_path", return_value=self.tmp / "models.lkg.json"),
            mock.patch.object(
                guideline_store,
                "default_store",
                side_effect=lambda: guideline_store.GuidelineStore(
                    BUILTIN_GUIDELINES,
                    self.custom_gl,
                    lkg_path=self.tmp / "lkg.json",
                ),
            ),
            mock.patch.object(guideline_api, "_git_isolation_error", return_value=None),
        ]
        for p in self._patches:
            p.start()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body: dict | bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = b""
        if isinstance(body, dict):
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        if method == "POST":
            hdrs.setdefault("Content-Length", str(len(raw)))
        conn.request(method, path, body=raw if method == "POST" else None, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, data, resp_headers

    def test_security_gates_403_and_413(self) -> None:
        evil = {"Origin": "http://evil.example"}
        for get_path in (
            "/api/model-catalog",
            "/api/guidelines",
            "/api/guidelines/file?path=00-core/scope-and-blocking.md",
            "/api/guidelines/test",
        ):
            status, _, _ = self._req("GET", get_path, headers=evil)
            self.assertEqual(status, 403, f"expected 403 on {get_path}")

        for post_path in (
            "/api/model-catalog",
            "/api/guidelines/file",
            "/api/guidelines/preview",
            "/api/guidelines/test/start",
            "/api/guidelines/test/cancel",
        ):
            # Missing X-Lookout-Action header -> 403
            status, _, _ = self._req("POST", post_path, body=b"")
            self.assertEqual(status, 403, f"expected 403 without header on {post_path}")
            # Evil Origin even with header -> 403
            status, _, _ = self._req("POST", post_path, body=b"", headers={"X-Lookout-Action": "1", **evil})
            self.assertEqual(status, 403, f"expected 403 with evil Origin on {post_path}")

        # Content-Length > 2 MiB rejected with 413 before body read
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/guidelines/file")
        conn.putheader("Host", f"127.0.0.1:{self.port}")
        conn.putheader("X-Lookout-Action", "1")
        conn.putheader("Content-Length", str(guideline_api.MAX_POST_BYTES + 1))
        conn.endheaders()
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 413)
        self.assertEqual(body.get("error"), "payload_too_large")

    def test_static_assets_and_traversal_blocked(self) -> None:
        st, body, hdrs = self._req("GET", "/static/guidelines.css")
        self.assertEqual(st, 200)
        self.assertIn("text/css", hdrs.get("Content-Type", ""))
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn(b".glmodal", body)

        st, body, hdrs = self._req("GET", "/static/guidelines.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", hdrs.get("Content-Type", ""))
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn(b"openGuidelinesModal", body)

        st, _, _ = self._req("GET", "/static/../../etc/passwd")
        self.assertEqual(st, 404)

        # UI_VERSION incorporates static assets (not just dashboard.HTML)
        html_only = hashlib.sha1(dashboard.HTML.encode()).hexdigest()[:12]
        self.assertEqual(len(dashboard.UI_VERSION), 12)
        self.assertNotEqual(dashboard.UI_VERSION, html_only)

    def test_model_catalog_get_save_reject_reset(self) -> None:
        st, raw, _ = self._req("GET", "/api/model-catalog")
        self.assertEqual(st, 200)
        j = json.loads(raw)
        self.assertTrue(j["ok"])
        self.assertEqual(j["source"], "builtin")

        # Valid narrowing + extra model
        st, raw, _ = self._req(
            "POST",
            "/api/model-catalog",
            body={
                "action": "save",
                "data": {
                    "version": 1,
                    "extra_models": {"claude": ["claude-custom-test"]},
                    "effort_contracts": {"gpt-6.2-sol": ["high", "xhigh"]},
                },
            },
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        j = json.loads(raw)
        self.assertEqual(j["source"], "custom")
        self.assertIn("claude-custom-test", j["catalog"]["engines"]["claude"]["models"])

        # Reject widening ("max" not in builtin gpt-6.2-sol contract)
        st, raw, _ = self._req(
            "POST",
            "/api/model-catalog",
            body={
                "action": "save",
                "data": {"version": 1, "effort_contracts": {"gpt-6.2-sol": ["max", "high"]}},
            },
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 400)

        # Guidelines modal preserves sidebar scroll position across re-renders
        st_js, raw_js, _ = self._req("GET", "/static/guidelines.js")
        self.assertEqual(st_js, 200)
        js_txt = raw_js.decode("utf-8")
        self.assertIn("_captureModalScroll", js_txt)
        self.assertIn("nextSide.scrollTop = GL.sideScrollTop", js_txt)

        # Reject unknown top-level key / advanced_prefix override
        st, raw, _ = self._req(
            "POST",
            "/api/model-catalog",
            body={"action": "save", "data": {"version": 1, "engines": {"claude": {"advanced_prefix": "haiku"}}}},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 400)

        # Reset back to builtin
        st, raw, _ = self._req(
            "POST",
            "/api/model-catalog",
            body={"action": "reset"},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["source"], "builtin")

    def test_guidelines_file_validation_save_reset_and_perspectives(self) -> None:
        # Overview (includes extracted markdown headings for UI display fallback)
        st, raw, _ = self._req("GET", "/api/guidelines")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertTrue(ov["ok"])
        self.assertGreater(len(ov["perspectives"]), 0)
        self.assertTrue(any(p.get("heading") for p in ov["perspectives"]))
        self.assertTrue(any(f.get("heading") for f in ov["files"] if f["path"].endswith(".md")))

        # Path traversal & disallowed files -> 400
        for bad_path in ("../config.json", "30-stages/diagnostic.md", "00-core/foo.json"):
            st, _, _ = self._req("GET", f"/api/guidelines/file?path={bad_path}")
            self.assertEqual(st, 400, f"expected 400 GET for {bad_path}")
            st, _, _ = self._req(
                "POST",
                "/api/guidelines/file",
                body={"action": "save", "path": bad_path, "content": "x"},
                headers={"X-Lookout-Action": "1"},
            )
            self.assertEqual(st, 400, f"expected 400 POST for {bad_path}")

        # Stage tokens exposed for 30-stages/verify.md
        st, raw, _ = self._req("GET", "/api/guidelines/file?path=30-stages/verify.md")
        self.assertEqual(st, 200)
        fd = json.loads(raw)
        self.assertIsNotNone(fd["stage_tokens"])
        self.assertGreater(len(fd["stage_tokens"]["required"]), 0)

        # Missing required stage token -> 400 without writing disk
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "save", "path": "30-stages/verify.md", "content": "broken template without tokens"},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 400)
        self.assertFalse((self.custom_gl / "30-stages/verify.md").exists())

        # Nested quantifier ReDoS in policy.override.json -> 400 without writing disk
        bad_policy = json.dumps({"types": {"security": {"added_line_regex": ["(a+)+$"]}}})
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "save", "path": "policy.override.json", "content": bad_policy},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 400)
        self.assertFalse((self.custom_gl / "policy.override.json").exists())

        # Valid save + reset
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "save", "path": "00-core/scope-and-blocking.md", "content": "# Custom Contract\n- rule 1\n"},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        self.assertTrue((self.custom_gl / "00-core/scope-and-blocking.md").is_file())

        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "reset", "path": "00-core/scope-and-blocking.md"},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200)
        self.assertFalse((self.custom_gl / "00-core/scope-and-blocking.md").exists())

        # Perspective toggle + create custom perspective
        first_pid = ov["perspectives"][0]["id"]
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "perspective", "id": first_pid, "enabled": False},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        ov2 = json.loads(raw)["overview"]
        toggled = [p for p in ov2["perspectives"] if p["id"] == first_pid][0]
        self.assertFalse(toggled["enabled"])

        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={
                "action": "perspective",
                "id": "payment_guard",
                "enabled": True,
                "path_globs": ["**/pay/**"],
                "trigger_summary": "결제 경로 변경",
                "content": "# Payment Guard\n- 멱등성 키 검증\n",
            },
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        ov3 = json.loads(raw)["overview"]
        self.assertTrue(any(p["id"] == "payment_guard" for p in ov3["perspectives"]))

        # Resetting a custom perspective file prunes policy.override.json cleanly (no orphan/fallback)
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/file",
            body={"action": "reset", "path": "10-domains/payment_guard.md"},
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        ov4 = json.loads(raw)["overview"]
        self.assertFalse(any(p["id"] == "payment_guard" for p in ov4["perspectives"]))
        self.assertFalse(any(i.get("severity") == "error" for i in ov4["validation"]))
        self.assertNotEqual(ov4["source"], "builtin_fallback")

    def test_preview_with_draft_and_sandbox_lifecycle_mocked(self) -> None:
        # 0-LLM inline preview with unsaved draft
        st, raw, _ = self._req(
            "POST",
            "/api/guidelines/preview",
            body={
                "title": "feat: add payment checkout",
                "diff_text": "diff --git a/src/pay/checkout.py b/src/pay/checkout.py\n+++ b/src/pay/checkout.py\n+def charge(): pass\n",
                "draft_files": {
                    "00-core/scope-and-blocking.md": "# Draft Contract Marker XYZ123\n- check idempotency\n"
                },
            },
            headers={"X-Lookout-Action": "1"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        res = json.loads(raw)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("prompts"), res)
        self.assertIn("Draft Contract Marker XYZ123", res["prompts"][0]["prompt"])

        # Mocked sandbox start / busy 409 / status / cancel
        with mock.patch.object(
            guideline_test,
            "start_sandbox_test",
            return_value={"ok": True, "run_id": "run_test_1", "status": "starting"},
        ):
            st, raw, _ = self._req(
                "POST",
                "/api/guidelines/test/start",
                body={"repo": "org/repo", "pr_number": 42, "compare": True},
                headers={"X-Lookout-Action": "1"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["run_id"], "run_test_1")

        with mock.patch.object(
            guideline_test,
            "start_sandbox_test",
            return_value={"ok": False, "error": "busy", "active_run_id": "run_test_1"},
        ):
            st, _, _ = self._req(
                "POST",
                "/api/guidelines/test/start",
                body={"repo": "org/repo", "pr_number": 42},
                headers={"X-Lookout-Action": "1"},
            )
            self.assertEqual(st, 409)

        with mock.patch.object(
            guideline_test,
            "read_sandbox_status",
            return_value={"run_id": "run_test_1", "status": "done", "comparison": {"summary": {"added": 1}}},
        ):
            st, raw, _ = self._req("GET", "/api/guidelines/test?run_id=run_test_1")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["status"], "done")

        with mock.patch.object(
            guideline_test,
            "cancel_sandbox_test",
            return_value={"ok": True, "run_id": "run_test_1", "status": "cancelled"},
        ):
            st, raw, _ = self._req(
                "POST",
                "/api/guidelines/test/cancel",
                body={"run_id": "run_test_1"},
                headers={"X-Lookout-Action": "1"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["status"], "cancelled")

    def test_guidelines_js_syntax_and_xss_escape(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js_path = REPO_ROOT / "src" / "web" / "guidelines.js"
        cp = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(cp.returncode, 0, cp.stderr)

        smoke = (
            "const fs=require('fs'), vm=require('vm');"
            "const code=fs.readFileSync(process.argv[1],'utf8');"
            "const modal={className:'',innerHTML:''};"
            "const ov={classList:{add(){},remove(){}}};"
            "const ctx={"
            "  window:{},"
            "  document:{getElementById(id){return id==='modal'?modal:(id==='ov'?ov:null);}},"
            "  console,"
            # 실행 상태 조회는 돌지 않는 가짜 타이머 — 조회 중(pollTimer 있음)인지만 본다
            "  setInterval:()=>1, clearInterval(){},"
            "  fetch: async (url)=>({"
            "    status:200,"
            "    json: async ()=> url.includes('/api/guidelines/test/start') ? {ok:true,run_id:'r1',status:'running'}"
            "      : url.includes('/api/guidelines/file')"
            "      ? {ok:true,path:'00-core/scope-and-blocking.md',source:'builtin',"
            "         content:'# 계약 제목\\n\\n- **스코프 (`base` 구분)**: 항목 `code` **bold**\\n- <script>x()</script> [bad](javascript:alert(1))',"
            "         builtin_content:'# 계약 제목',stage_tokens:null}"
            "      : {ok:true,source:'builtin',guidelines_hash:'abc',override_count:0,"
            "         perspectives:["
            "           {id:'security_auth',guideline:'10-domains/security-auth-env.md',enabled:true,source:'builtin',is_builtin:true,heading:''},"
            "           {id:'logic_state_async',guideline:'10-domains/logic-state-async.md',enabled:true,source:'builtin',is_builtin:true,heading:''},"
            "           {id:'ui_a11y_compat',guideline:'10-domains/ui-a11y-compat.md',enabled:true,source:'builtin',is_builtin:true,heading:''},"
            "           {id:'structure_refactor',guideline:'10-domains/structure-refactor.md',enabled:true,source:'builtin',is_builtin:true,heading:''},"
            "           {id:'custom_billing',guideline:'10-domains/custom_billing.md',enabled:true,source:'custom',is_builtin:false,heading:'커스텀 결제 규칙'}"
            "         ],"
            "         files:[{path:'00-core/scope-and-blocking.md',source:'builtin',heading:''},"
            "           {path:'30-stages/review-lens.md',source:'builtin',heading:''},"
            "           ...['claude','codex','agy'].map(e=>({path:'20-engines/'+e+'.md',source:'builtin',heading:''}))]}"
            "  })"
            "};"
            "vm.createContext(ctx);"
            "vm.runInContext('let DATA=[{id:7,repo:\"org/r\",pr:12,title:\"Very long PR title that should be ellipsized in dropdown <PR>\"}];', ctx);"
            "vm.runInContext(code, ctx);"
            "const html=ctx.window.renderConfigWarningsHtml({"
            "  catalog_warning:'<img src=x onerror=alert(1)>',"
            "  guidelines_warning:'<script>bad()</script>'"
            "});"
            "if(html.includes('<img')||html.includes('<script>')) process.exit(2);"
            "if(!html.includes('&lt;img')||!html.includes('&lt;script&gt;')) process.exit(3);"
            "ctx.window.openGuidelinesModal().then(()=>{"
            "  if(!modal.innerHTML.includes('r #12')) process.exit(4);"
            "  if(modal.innerHTML.includes('#undefined')) process.exit(13);"
            "  if(!modal.innerHTML.includes('…')) process.exit(14);"
            "  if(!modal.innerHTML.includes('보안 · 인증 · 환경설정')) process.exit(5);"
            "  for(const lbl of ['기능 · 상태 · 비동기 핵심 결함','UI · 플랫폼 핵심 사용성 결함','아키텍처 · 계약 경계 · 복잡도','사전 리뷰 렌즈 브리프 (Macro-First)','커스텀 결제 규칙']){"
            "    if(!modal.innerHTML.includes(lbl)) process.exit(19);"
            "  }"
            "  for(const oldLbl of ['기능 · 상태 · 비동기 경합','UI · 접근성 · 플랫폼 호환성','구조 변경 · 리팩터 · 타입 경계']){"
            "    if(modal.innerHTML.includes(oldLbl)) process.exit(20);"
            "  }"
            "  if(!modal.innerHTML.includes('1. 스코프 · 입증 책임 · 차단 등급')) process.exit(6);"
            "  for(const e of ['Claude','Codex','AGY']) if(!modal.innerHTML.includes(e+' 도구 사용법')) process.exit(17);"
            "  if(modal.innerHTML.includes('엔진 보정')) process.exit(18);"
            "  if(modal.innerHTML.includes('<PR>')) process.exit(7);"
            "  if(!modal.innerHTML.includes('gl-md-view')||!modal.innerHTML.includes('<h1>계약 제목</h1>')) process.exit(9);"
            "  if(!modal.innerHTML.includes('<strong>스코프 (<code>base</code> 구분)</strong>:')) process.exit(15);"
            "  if(modal.innerHTML.includes('**스코프')) process.exit(16);"
            "  if(modal.innerHTML.includes('<textarea id=\"glTextarea\"')) process.exit(10);"
            "  if(modal.innerHTML.includes('<script>x()')||modal.innerHTML.includes('href=\"javascript:')) process.exit(11);"
            "  ctx.window.glSetViewMode('edit');"
            "  if(!modal.innerHTML.includes('<textarea id=\"glTextarea\"')) process.exit(12);"
            # 앱이 화면을 갈아 끼우기 전에 묻는 glBusy — textarea 가 없는 보기 모드여도 저장 안 한 초안이 있으면 busy
            "  if(ctx.window.glBusy()) process.exit(17);"
            "  ctx.window.glSetInline('diff','+ x');if(!ctx.window.glBusy()) process.exit(19);"
            "  ctx.window.glSetInline('diff','');if(ctx.window.glBusy()) process.exit(20);"
            # 드라이런 시작 요청이 응답하기 전(testRun·run_id 없음)에도, 응답 뒤 상태를 조회하는 동안에도 busy.
            # 창을 닫으면 조회가 멈춰 'running' 이 굳는다 — 그 굳은 상태로 교체를 막으면 안 된다
            "  ctx.window.glSetCard('7');const started=ctx.window.glStartTest(false);"
            "  if(!ctx.window.glBusy()) process.exit(21);"
            "  return started.then(()=>{"
            "    if(!ctx.window.glBusy()) process.exit(22);"
            "    ctx.window.closeGuidelinesModal();"
            "    if(ctx.window.glBusy()) process.exit(23);"
            "    return ctx.window.openGuidelinesModal();"
            "  }).then(()=>{"
            "    ctx.window.glSetViewMode('edit');ctx.window.glOnEdit('unsaved');ctx.window.glSetViewMode('view');"
            "    if(modal.innerHTML.includes('<textarea id=\"glTextarea\"')||!ctx.window.glBusy()) process.exit(18);"
            "  });"
            "}).catch((e)=>{console.error(e);process.exit(8);});"
        )
        cp2 = subprocess.run([node, "-e", smoke, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(cp2.returncode, 0, f"XSS smoke failed: rc={cp2.returncode} {cp2.stderr}")

    def test_lookout_busy_sees_unsaved_input_anywhere(self) -> None:
        # 앱이 화면 프로세스를 갈아 끼우기 전에 묻는 페이지 판정 — 저장 안 한 입력을 하나라도 놓치면 교체 때 날아간다
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        html = dashboard.HTML
        start = html.index("window.lookoutBusy=")
        end_mark = "window.glBusy());};"
        line = html[start:html.index(end_mark, start) + len(end_mark)]
        harness = (
            "let FIELDS,FORMS,RLX,SAVE,RD,RCS,SET,DIAG;const window={};"
            # 검토 결정·보류 해제 폼의 select·체크박스 질의는 FORMS, 나머지 글자 칸 질의는 FIELDS
            "const document={querySelectorAll:s=>s.startsWith('select')?RLX:s.startsWith('[id^=')?FORMS:FIELDS,"
            "  getElementById:id=>SAVE[id]||null};"
            "const rdDirty=()=>RD,rcsDirty=()=>RCS,settingsDirty=()=>SET;"
            # inClosedOv 는 closeM 으로 닫힌 모달(#ov:not(.show)) 안에 남은 칸
            "const f=(tagName,type,value,defaultValue,id='',inClosedOv=false)=>({tagName,type,value,defaultValue,id,"
            "  closest:s=>s==='#ov:not(.show)'&&inClosedOv?{}:null});"
            # shown=false 는 닫힌 모달 안(display:none)이라 그려진 상자가 없는 요소
            "const el=shown=>({getClientRects:()=>({length:shown?1:0})});"
            # touched 는 사용자 change 이벤트가 남기는 data-lk-touched — 코드가 바꾼 값에는 없다
            "const sel=(touched,idx,defIdx)=>({tagName:'SELECT',dataset:touched?{lkTouched:'1'}:{},selectedIndex:idx,"
            "  options:[0,1,2].map(i=>({defaultSelected:i===defIdx}))});"
            "const cb=(touched,checked,defaultChecked)=>({tagName:'INPUT',type:'checkbox',dataset:touched?{lkTouched:'1'}:{},checked,defaultChecked});"
            "const reset=()=>{FIELDS=[];FORMS=[];RLX=[];SAVE={};RD=RCS=SET=false;DIAG=null;delete window.glBusy;};"
            + line +
            "\nconst cases=["
            "  ['빈 페이지',()=>{},false],"
            "  ['그린 값 그대로인 입력칸',()=>{FIELDS=[f('INPUT','text','gpt','gpt')];},false],"
            "  ['고친 입력칸',()=>{FIELDS=[f('INPUT','text','gpt-x','gpt')];},true],"
            "  ['고친 숫자 칸',()=>{FIELDS=[f('INPUT','number','30','14')];},true],"
            # 리뷰 엔진 설정은 저장해도 다시 그리지 않고 닫기만 해서 고친 값이 닫힌 모달에 남는다
            "  ['닫힌 모달에 남은 고친 숫자 칸은 무시',()=>{FIELDS=[f('INPUT','number','30','14','',true)];},false],"
            "  ['닫힌 모달에 남은 고친 textarea 는 무시',()=>{FIELDS=[f('TEXTAREA','textarea','x','','',true)];},false],"
            "  ['value 속성 없는 체크박스·라디오',()=>{FIELDS=[f('INPUT','checkbox','on',''),f('INPUT','radio','on','')];},false],"
            "  ['내용이 그려진 채 손대지 않은 textarea',()=>{FIELDS=[f('TEXTAREA','textarea','{}','{}')];},false],"
            "  ['고친 textarea(접힌 패널에 숨어 있어도)',()=>{FIELDS=[f('TEXTAREA','textarea','{\"x\":1}','{}')];},true],"
            # 검색어는 보기 상태라 앱이 되살린다 — 교체를 미루면 메모리만 쌓인다
            "  ['검색칸은 무시',()=>{FIELDS=[f('INPUT','text','zig','','searchInput')];},false],"
            # 진단 초안 칸은 코드가 서버 초안을 채워 넣어 손대지 않아도 value!==defaultValue 다
            "  ['코드가 채운 진단 초안 칸은 무시',()=>{FIELDS=[f('TEXTAREA','textarea','서버 초안','','diagDraft')];},false],"
            "  ['열린 진단 창에서 고친 초안',()=>{DIAG={edits:new Map([[7,'고침']])};},true],"
            "  ['고친 것 없는 진단 창',()=>{DIAG={edits:new Map()};},false],"
            "  ['닫힌 설정 창들의 dirty 는 무시',()=>{SAVE={rdSave:el(false),rcsSave:el(false),setSave:el(false)};RD=RCS=SET=true;},false],"
            "  ['열린 리뷰 엔진 창 dirty',()=>{SAVE={rdSave:el(true)};RD=true;},true],"
            "  ['열린 요약 설정 창 dirty',()=>{SAVE={rcsSave:el(true)};RCS=true;},true],"
            "  ['열린 일반 설정 창 dirty',()=>{SAVE={setSave:el(true)};SET=true;},true],"
            "  ['열린 설정 창이라도 고친 게 없으면',()=>{SAVE={rdSave:el(true),rcsSave:el(true),setSave:el(true)};},false],"
            "  ['지침 편집기 초안',()=>{window.glBusy=()=>true;},true],"
            "  ['검토 결정 폼에서 직접 바꾼 select',()=>{FORMS=[sel(true,2,0)];},true],"
            "  ['코드가 바꾼 select 는 무시',()=>{FORMS=[sel(false,2,0)];},false],"
            "  ['selected 속성 없는 select 는 첫 옵션이 기본값',()=>{FORMS=[sel(true,0,-1)];},false],"
            "  ['직접 바꾼 체크박스',()=>{FORMS=[cb(true,true,false)];},true],"
            "  ['바꿨다가 되돌린 체크박스',()=>{FORMS=[cb(true,false,false)];},false],"
            "  ['코드가 켠 체크박스는 무시',()=>{FORMS=[cb(false,true,false)];},false],"
            "  ['완화 요청 대상 지적을 골라 둠',()=>{RLX=[{value:'42'}];},true],"
            "  ['완화 요청 대상 지적 미선택',()=>{RLX=[{value:''}];},false],"
            "];"
            "for(const [name,setup,want] of cases){reset();setup();const got=window.lookoutBusy();"
            "  if(got!==want){console.error(name,'want',want,'got',got);process.exit(1);}}"
        )
        cp = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(cp.returncode, 0, cp.stderr)


    def test_auto_filled_release_question_is_not_unsaved_input(self) -> None:
        # 보류 해제 폼은 코드 검증 결과의 질문·확인 방법을 입력칸에 자동으로 채운다.
        # defaultValue 를 같이 맞추지 않으면 lookoutBusy 가 손대지 않은 칸을 '고친 입력'으로 보고 교체를 4시간 미룬다.
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        html = dashboard.HTML
        start = html.index("function syncForeignReleaseReviewOption(fid){")
        fn = html[start:html.index("\nfunction _syncForeignReleaseChrome", start)]
        harness = (
            "const els={};const el=id=>els[id]||(els[id]={id,dataset:{},value:'',defaultValue:'',textContent:'',"
            "  innerHTML:'',hidden:false,disabled:false,checked:false,defaultChecked:false});"
            # 보류 해제 모드: HTML 은 release_non_blocking 에 selected 가 붙어 있다
            "Object.assign(el('frelMode_1'),{value:'release_non_blocking',"
            "  options:[{value:'hold_question',defaultSelected:false},{value:'release_non_blocking',defaultSelected:true}]});"
            "const document={getElementById:el};"
            "const _readyFindingReviewFor=()=>({id:9,result:{decision_question:'Q?',verification_method:'run test'}});"
            "const _foreignReviewVerdict=()=>'needs_check';const pill=()=>'';"
            "const _syncForeignReleaseChrome=()=>{},updateForeignReleasePreview=()=>{};"
            + fn +
            "\nsyncForeignReleaseReviewOption(1);const q=el('frelQ_1'),v=el('frelVer_1');"
            "if(q.value!=='Q?'||v.value!=='run test')process.exit(2);"
            "if(q.value!==q.defaultValue||v.value!==v.defaultValue)process.exit(3);"
            # needs_check 라 hold_question 이 자동 선택되고, 그 모드에선 댓글 게시가 켜진 채 잠기며 요약 포함도 켜진다
            "const m=el('frelMode_1'),p=el('frelPost_1'),r=el('frelRevSum_1');"
            "if(m.value!=='hold_question'||!p.checked||!r.checked)process.exit(4);"
            "if(!m.options[0].defaultSelected||m.options[1].defaultSelected)process.exit(5);"
            "if(!p.defaultChecked||!r.defaultChecked)process.exit(6);"
        )
        cp = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(cp.returncode, 0, cp.stderr)

    def test_auto_checked_disposition_summary_sets_default(self) -> None:
        # 검토 결정 폼은 댓글 게시를 켜면 '재검증 결과 요약 포함'을 자동으로 켠다. 기본값도 같이 맞춰야
        # 사용자가 그걸 끈 것을 lookoutBusy 가 '바뀐 선택'으로 본다(HTML 기본값은 꺼짐이라 그대로면 못 본다).
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        html = dashboard.HTML
        start = html.index("function syncDispReviewOption(fid){")
        fn = html[start:html.index("\nfunction onDispPostChange", start)]
        harness = (
            "const els={};const el=id=>els[id]||(els[id]={id,dataset:{},textContent:'',hidden:false,disabled:false,"
            "  checked:false,defaultChecked:false});const document={getElementById:el};"
            "let RV={id:9};const _readyFindingReviewFor=()=>RV;const updateDispPreview=()=>{};"
            + fn +
            "\nel('dispPost_1').checked=true;syncDispReviewOption(1);const r=el('dispRevSum_1');"
            "if(!r.checked||!r.defaultChecked)process.exit(2);"
            "RV=null;syncDispReviewOption(1);if(r.checked||r.defaultChecked)process.exit(3);"
        )
        cp = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(cp.returncode, 0, cp.stderr)

if __name__ == "__main__":
    unittest.main()
