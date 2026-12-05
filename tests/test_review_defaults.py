"""자동 리뷰 기본값(엔진 · 모델 · effort) — 대시보드 ⚙ 가 유일한 출처.

config 값은 처음 한 번만 옮긴다. 모델 · effort 는 리뷰가 시작될 때 카드에 찍히고,
그 카드의 리뷰 · 경로 감사 · 검증은 찍힌 값을 그대로 엔진에 넘긴다.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from src import (config, dashboard, db, engines, ghclient, ledger, prdiff, profiles, prompt_tpl,
                 reviewer, verifier, worktree)

MODELS = {"models": [
    {"slug": "gpt-b", "visibility": "list", "priority": 2,
     "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
    {"slug": "gpt-a", "visibility": "list", "priority": 1,
     "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "ultra"}]},
    {"slug": "gpt-hidden", "visibility": "hide", "priority": 0},
]}
TOML = 'model = "gpt-b"\nmodel_reasoning_effort = "high"\n\n[profiles.x]\nmodel = "nope"\n'
CFG = {"default_review_engine": "codex", "claude_model": "claude-opus-5",
       "claude_effort": "xhigh", "codex_model": None, "agy_model": None, "agy_effort": None}


def _mem():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    c.execute("ALTER TABLE cards ADD COLUMN engine TEXT")
    return c


class CodexFilesMixin:
    """~/.codex 대신 임시 모델 목록 · config.toml 을 읽게 한다."""

    def use_codex_files(self, models=MODELS, toml=TOML):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        mpath, tpath = os.path.join(tmp, "models_cache.json"), os.path.join(tmp, "config.toml")
        with open(mpath, "w", encoding="utf-8") as f:
            json.dump(models, f)
        with open(tpath, "w", encoding="utf-8") as f:
            f.write(toml)
        for name, value in (("CODEX_MODELS_CACHE", mpath), ("CODEX_CONFIG", tpath)):
            p = mock.patch.object(engines, name, value)
            p.start()
            self.addCleanup(p.stop)


class MigrationTest(unittest.TestCase):
    def test_config_is_moved_once_and_then_ignored(self):
        c = _mem()
        with mock.patch.dict(config.CFG, CFG):
            db._migrate_review_defaults_from_config(c)
        with mock.patch.dict(config.CFG, {**CFG, "default_review_engine": "claude",
                                          "claude_model": "claude-sonnet-5-5"}):
            db._migrate_review_defaults_from_config(c)   # 다시 돌아도 덮지 않는다
            got = engines.review_defaults(c)
        self.assertEqual(got, {"engine": "codex",
                               "claude": {"model": "claude-opus-5", "effort": "xhigh"},
                               "codex": {"model": "", "effort": ""},
                               "agy": {"model": "", "effort": ""}})
        self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE type='review_defaults_migrated'")
                         .fetchone()[0], 1)

    def test_init_adds_card_columns_to_an_old_db(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "old.sqlite")
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE cards (id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, kind TEXT"
                    " NOT NULL, repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT,"
                    " base_sha TEXT, status TEXT NOT NULL, blocked INTEGER NOT NULL DEFAULT 0,"
                    " assignee TEXT, payload TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        old.close()
        with mock.patch.dict(config.CFG, {"db_path": path}):
            db.init()
            with db.connect() as c:
                cols = {r["name"] for r in c.execute("PRAGMA table_info(cards)")}
                self.assertTrue({"engine", "model", "effort"} <= cols)
                self.assertIsNotNone(db.get_meta(c, db.REVIEW_DEFAULTS))


class NormalizeTest(unittest.TestCase):
    # claude-opus-5-5 는 medium/high/xhigh 계약 — max 는 저장 거부(Base·Advanced 계약)
    OK = {"engine": "codex", "claude": {"model": "claude-opus-5-5", "effort": "xhigh"},
          "codex": {"model": "latest", "effort": "ultra"},
          "agy": {"model": "", "effort": "high"}}

    def test_valid_values_are_kept(self):
        self.assertEqual(engines.normalize_defaults(self.OK, strict=True), self.OK)

    def test_custom_claude_model_with_suffix_is_allowed(self):
        data = {**self.OK, "claude": {"model": "claude-opus-5-5[1m]", "effort": ""}}
        self.assertEqual(engines.normalize_defaults(data, strict=True)["claude"]["model"],
                         "claude-opus-5-5[1m]")

    def test_bad_values_are_refused_on_save(self):
        bad = [
            {**self.OK, "engine": "gpt"},
            {**self.OK, "codex": {"model": "--dangerously-bypass", "effort": ""}},  # CLI 플래그
            {**self.OK, "codex": {"model": "-c", "effort": ""}},
            {**self.OK, "claude": {"model": "opus; rm -rf /", "effort": ""}},
            {**self.OK, "claude": {"model": "latest", "effort": ""}},              # claude 엔 최신 없음
            {**self.OK, "claude": {"model": "claude-opus-5-5", "effort": "ultra"}},
            {**self.OK, "codex": {"model": "gpt-a", "effort": 'high" -c x="y'}},
            {**self.OK, "agy": {"model": "latest", "effort": ""}},                # agy 도 목록이 없다
            {**self.OK, "agy": {"model": "--yolo", "effort": ""}},
            {**self.OK, "agy": {"model": "", "effort": "ultra"}},
        ]
        for data in bad:
            with self.subTest(data=data):
                self.assertIsNone(engines.normalize_defaults(data, strict=True))

    def test_save_keeps_old_value_when_refused(self):
        c = _mem()
        engines.save_review_defaults(c, self.OK)
        self.assertIsNone(engines.save_review_defaults(c, {**self.OK, "engine": "x"}))
        self.assertEqual(engines.review_defaults(c), self.OK)

    def test_broken_stored_value_reads_as_config(self):
        c = _mem()
        db.set_meta(c, db.REVIEW_DEFAULTS, "{not json")
        with mock.patch.dict(config.CFG, CFG):
            self.assertEqual(engines.review_defaults(c)["engine"], "codex")


class ResolveTest(CodexFilesMixin, unittest.TestCase):
    def setUp(self):
        self.use_codex_files()

    def _codex(self, model, effort=""):
        return engines.resolve({"codex": {"model": model, "effort": effort}}, "codex")

    def test_listed_models_follow_priority_and_skip_hidden(self):
        self.assertEqual([m["slug"] for m in engines.codex_models()], ["gpt-a", "gpt-b"])

    def test_latest_is_the_first_listed_model(self):
        self.assertEqual(self._codex("latest", "ultra"), {"model": "gpt-a", "effort": "ultra"})

    def test_empty_codex_model_and_effort_come_from_config_toml(self):
        self.assertEqual(engines.codex_config_default(), {"model": "gpt-b", "effort": "high"})
        self.assertEqual(self._codex(""), {"model": "gpt-b", "effort": "high"})
        # 모델만 고르면 effort 는 codex 가 config.toml 에서 읽는 값 그대로다
        self.assertEqual(self._codex("gpt-a"), {"model": "gpt-a", "effort": "high"})

    def test_effort_the_model_does_not_support_falls_back(self):
        self.assertEqual(self._codex("gpt-b", "ultra"), {"model": "gpt-b", "effort": ""})

    def test_claude_effort_empty_means_no_flag(self):
        got = engines.resolve({"claude": {"model": "claude-sonnet-5-5", "effort": ""}}, "claude")
        self.assertEqual(got, {"model": "claude-sonnet-5-5", "effort": ""})

    def test_agy_empty_means_agy_default_not_the_claude_model(self):
        # 빈 모델을 Claude 처럼 config claude_model 로 채우면 agy 에 Claude 모델 이름이 넘어간다
        with mock.patch.dict(config.CFG, {"claude_model": "claude-opus-5"}):
            got = engines.resolve({"agy": {"model": "", "effort": ""}}, "agy")
            saved = engines.normalize_defaults({"engine": "agy"})["agy"]
        self.assertEqual(got, {"model": "", "effort": ""})
        self.assertEqual(saved, {"model": "", "effort": ""})
        self.assertEqual(engines.resolve({"agy": {"model": "gemini-x", "effort": "max"}}, "agy"),
                         {"model": "gemini-x", "effort": "max"})

    def test_missing_codex_files_leave_codex_to_choose(self):
        self.use_codex_files(models={}, toml="")
        self.assertEqual(self._codex("latest"), {"model": "", "effort": ""})


class StampTest(CodexFilesMixin, unittest.TestCase):
    def setUp(self):
        self.use_codex_files()
        self.c = _mem()
        engines.save_review_defaults(self.c, {
            "engine": "codex", "claude": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "codex": {"model": "latest", "effort": "low"}})
        self.id = db.upsert_card(self.c, "review:1", "review", "o/r", 1, "intake", "h")
        db.set_engine(self.c, self.id, "codex")

    def _card(self):
        return db.get_card(self.c, "review:1")

    def test_stamp_records_what_the_review_runs_with(self):
        self.assertEqual(engines.stamp(self.c, self._card()), {"model": "gpt-a", "effort": "low"})
        card = self._card()
        self.assertEqual((card["model"], card["effort"]), ("gpt-a", "low"))
        detail = json.loads(self.c.execute(
            "SELECT detail FROM events WHERE type='review_engine'").fetchone()[0])
        self.assertEqual(detail, {"engine": "codex", "model": "gpt-a", "effort": "low"})

    def test_later_stages_keep_the_stamp_even_if_defaults_change(self):
        engines.stamp(self.c, self._card())
        engines.save_review_defaults(self.c, {
            "engine": "codex", "claude": {"model": "claude-opus-5-5", "effort": ""},
            "codex": {"model": "gpt-b", "effort": "high"}})
        self.assertEqual(engines.run_opts(self.c, self._card()), {"model": "gpt-a", "effort": "low"})

    def test_switching_engine_drops_the_old_stamp(self):
        engines.stamp(self.c, self._card())
        db.set_engine(self.c, self.id, "claude")
        self.assertIsNone(self._card()["model"])
        self.assertEqual(engines.run_opts(self.c, self._card()),
                         {"model": "claude-opus-5-5", "effort": "xhigh"})


class DefaultEngineTest(unittest.TestCase):
    def setUp(self):
        self.c = _mem()
        engines.save_review_defaults(self.c, {"engine": "claude"})

    def _avail(self, claude, codex):
        return mock.patch.object(engines, "availability", return_value={
            "claude": {"ready": claude}, "codex": {"ready": codex}})

    def test_dashboard_choice_wins_when_ready(self):
        with self._avail(True, True), mock.patch.dict(config.CFG, {"default_review_engine": "codex"}):
            self.assertEqual(engines.default_engine(self.c), "claude")

    def test_only_ready_engine_is_used_when_choice_is_down(self):
        with self._avail(False, True):
            self.assertEqual(engines.default_engine(self.c), "codex")


class StagesPassStampTest(CodexFilesMixin, unittest.TestCase):
    """리뷰 · 경로 감사 · 검증이 모두 찍힌 모델 · effort 로 엔진을 부른다."""

    def setUp(self):
        self.use_codex_files()
        self.c = _mem()
        engines.save_review_defaults(self.c, {
            "engine": "codex", "claude": {"model": "claude-opus-5-5", "effort": ""},
            "codex": {"model": "gpt-a", "effort": "ultra"}})
        self.id = db.upsert_card(self.c, "review:1", "review", "o/r", 7, "intake", "head",
                                 payload={"title": "t", "author": "a", "review_policy": {
                                     "profile_type": "code", "max_findings": 8,
                                     "min_confidence": "medium"}})
        db.set_engine(self.c, self.id, "codex")
        self.calls = []

    def _run(self, prompt, **kw):
        self.calls.append((prompt, kw.get("model"), kw.get("effort")))
        if prompt == "pathway_review.md":
            return {"coverage": [], "findings": []}
        return {"findings": [], "summary": "", "confirmed": True}

    def _common(self):
        diff = "diff --git a/src/a.tsx b/src/a.tsx\n+onPress={() => retry().catch(onError)}\n"
        return [mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "headRefOid": "head"}),
                mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "a"}),
                mock.patch.object(ghclient, "collect_author_replies", return_value=[]),
                mock.patch.object(ledger, "build", return_value=("", "")),
                mock.patch.object(prdiff, "fetch", return_value=diff),
                mock.patch.object(prdiff, "pack_logged", return_value=(diff, "M")),
                mock.patch.object(worktree, "make_worktree", return_value="/tmp/wt"),
                mock.patch.object(worktree, "remove_worktree"),
                mock.patch.object(prompt_tpl, "render", side_effect=lambda name, **_kw: name),
                mock.patch.object(engines, "run_json", side_effect=self._run),
                mock.patch.dict(reviewer.CFG, {"pathway_audit_enabled": True})]

    def _with(self, patches, fn):
        for p in patches:
            p.start()
        try:
            fn()
        finally:
            for p in reversed(patches):
                p.stop()

    def test_review_and_audit_use_the_stamp(self):
        self._with(self._common(), lambda: reviewer.process(self.c, db.get_card(self.c, "review:1")))
        self.assertEqual([c[0] for c in self.calls], ["review.codex.md", "pathway_review.md"])
        self.assertTrue(all(c[1:] == ("gpt-a", "ultra") for c in self.calls), self.calls)

    def test_verifier_uses_the_stamp_not_new_defaults(self):
        engines.stamp(self.c, db.get_card(self.c, "review:1"))
        engines.save_review_defaults(self.c, {"engine": "codex", "codex": {"model": "gpt-b"}})
        self.c.execute("UPDATE cards SET status='verifying' WHERE id=?", (self.id,))
        db.upsert_finding(self.c, self.id, "o/r", 7, "head", "o/r#7:a.tsx:rule", "제목",
                          json.dumps({"problem": "p"}), "src/a.tsx", "1", "medium", "high",
                          "pending_verify")
        patches = self._common() + [mock.patch.object(profiles, "policy_from_card", return_value={
            "profile_type": "code", "no_confirmed_terminal": "commenting"})]
        self._with(patches, lambda: verifier.process(self.c, db.get_card(self.c, "review:1")))
        self.assertEqual(self.calls[-1][1:], ("gpt-a", "ultra"))


class DashboardApiTest(CodexFilesMixin, unittest.TestCase):
    def setUp(self):
        self.use_codex_files()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        p = mock.patch.dict(config.CFG, {**CFG, "db_path": os.path.join(tmp, "t.sqlite")})
        p.start()
        self.addCleanup(p.stop)
        db.init()

    def test_get_shows_saved_resolved_and_choices(self):
        got = dashboard.build_review_defaults()
        self.assertEqual(got["engine"], "codex")
        self.assertEqual(got["codex"], {"model": "", "effort": ""})
        self.assertEqual(got["resolved"]["codex"], {"model": "gpt-b", "effort": "high"})
        self.assertEqual([m["slug"] for m in got["options"]["codex"]["models"]], ["gpt-a", "gpt-b"])
        self.assertEqual(got["options"]["codex"]["config"], {"model": "gpt-b", "effort": "high"})
        self.assertIn("claude-opus-5-5", got["options"]["claude"]["models"])

    def test_save_logs_before_and_after(self):
        data = {"engine": "claude", "claude": {"model": "claude-sonnet-5-5", "effort": "high"},
                "codex": {"model": "latest", "effort": ""}, "agy": {"model": "", "effort": "max"}}
        self.assertTrue(dashboard.do_review_defaults(data))
        self.assertEqual(dashboard.build_review_defaults()["resolved"]["claude"],
                         {"model": "claude-sonnet-5-5", "effort": "high"})
        with db.connect() as c:
            detail = json.loads(c.execute("SELECT detail FROM events WHERE"
                                          " type='operator_review_defaults'").fetchone()[0])
        self.assertEqual(detail["from"]["engine"], "codex")
        self.assertEqual(detail["to"], data)

    def test_save_refuses_bad_model(self):
        self.assertFalse(dashboard.do_review_defaults(
            {"engine": "codex", "codex": {"model": "--yolo", "effort": ""}}))
        self.assertEqual(dashboard.build_review_defaults()["engine"], "codex")

    def test_board_shows_the_stamped_model(self):
        with db.connect() as c:
            cid = db.upsert_card(c, "review:1", "review", "o/r", 1, "reviewing", "h",
                                 payload={"title": "t", "author": "a"})
            db.set_engine(c, cid, "codex")
            db.set_run_opts(c, cid, "gpt-a", "high")
        card = next(x for x in dashboard.build_board() if x["id"] == cid)
        self.assertEqual((card["engine"], card["model"], card["effort"]), ("codex", "gpt-a", "high"))


if __name__ == "__main__":
    unittest.main()
