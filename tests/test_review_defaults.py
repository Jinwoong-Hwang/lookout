"""자동 리뷰 기본값(엔진 · 모델 · effort) — 대시보드 ⚙ 가 유일한 출처.

config 값은 처음 한 번만 옮긴다. 모델 · effort 는 리뷰가 시작될 때 카드에 찍히고,
그 카드의 리뷰 · 경로 감사 · 검증은 찍힌 값을 그대로 엔진에 넘긴다.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from src import (config, dashboard, db, engines, ghclient, guidelines, ledger, prdiff, profiles, prompt_tpl,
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
# `agy models` · `agy -p /model --output-format json` 이 실제로 내는 모양(1.5.23)
AGY_MODELS_OUT = ("gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
                  "gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)\n"
                  "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
                  "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n")
AGY_MODEL_OUT = json.dumps({"conversation_id": "", "status": "SUCCESS", "command": {"name": "model", "data": {
    "id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)", "effort": "high", "is_default": False}}})
HYDROGEN = {"slug": "gemini-4-hydrogen", "efforts": ["low", "medium", "high", "xhigh"]}
AGY_DEFAULT = {"model": "gemini-4-hydrogen", "effort": "high"}


def _agy_cat(at=None, models=(HYDROGEN,), default=AGY_DEFAULT):
    return {"at": time.time() if at is None else at, "models": [dict(m) for m in models],
            "default": dict(default)}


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


class AgyListTest(unittest.TestCase):
    """agy 는 모델을 「계열 + effort」로 고른다 — 목록을 계열로 묶고, 넘길 값을 agy 가 받아들이는 모양으로 푼다."""

    def test_models_are_grouped_into_families_with_their_efforts(self):
        self.assertEqual(engines.parse_agy_models(AGY_MODELS_OUT), [HYDROGEN])

    def test_single_agy_slot_verifies_family_effort_against_cli_ids(self):
        ids = [line.split()[0] for line in AGY_MODELS_OUT.splitlines()]
        for model_id in ids:
            with self.subTest(model_id=model_id):
                opts = self._agy(model_id)
                slot = dict(engine="agy", require_verified_model=True, **opts)
                result = guidelines.resolve_slot_model(
                    slot, explicit_engine="agy", availability_fn=lambda: {"agy": {"ready": True}},
                    agy_models_fn=lambda: ids,
                )
                self.assertFalse(result["fallback_used"])
                self.assertEqual(result["resolved"], dict(engine="agy", **opts))
                self.assertEqual(engines.runner_opts(**result["resolved"]), opts)

    def test_single_agy_slot_cannot_substitute_effort_or_bypass_restrictions(self):
        family = HYDROGEN["slug"]
        for model, effort, ids, policy, reason in (
            (family, "high", [family + "-xhigh"], None, "model_not_found"),
            (family, "", [family + "-high"], None, "model_not_found"),
            (family, "high", [], None, "model_list_unverified"),
            (family, "high", [family + "-high"], {"allowed_models": {"agy": ["other"]}}, "repo_policy_disallowed_model"),
            ("gemini-4-neon", "low", ["gemini-4-neon-low"], None, "effort_forbidden_for_model"),
        ):
            with self.subTest(model=model, effort=effort, ids=ids, policy=policy):
                with self.assertRaises(guidelines.ModelUnavailableError) as err:
                    guidelines.resolve_slot_model(
                        dict(engine="agy", model=model, effort=effort, require_verified_model=True),
                        repo_policy=policy, availability_fn=lambda: {"agy": {"ready": True}},
                        agy_models_fn=lambda: ids,
                    )
                self.assertTrue(err.exception.reason.startswith(reason + ":"), err.exception.reason)

    def test_odd_lines_are_kept_whole_or_skipped(self):
        out = engines.parse_agy_models(
            "Fetching available models...\n"         # 탭 없는 줄(스피너)
            "claude-opus-5-5\tClaude Opus 5.5\n"     # effort 변형이 아닌 모델
            "foo-max\tFoo Max\n"                     # 이름만 effort 로 끝나고 라벨은 아니다
            "--yolo\tX (High)\n"                     # CLI 플래그로 읽힐 이름
            "\tLabel only\n")
        self.assertEqual(out, [{"slug": "claude-opus-5-5", "efforts": []},
                               {"slug": "foo-max", "efforts": []}])

    def test_default_is_the_family_and_effort_agy_uses_without_flags(self):
        self.assertEqual(engines.parse_agy_default(AGY_MODEL_OUT), AGY_DEFAULT)
        for bad in ("", "not json", '{"status":"ERROR"}', '{"command":"x"}',
                    json.dumps({"command": {"data": {"id": "-x", "effort": "high"}}})):
            with self.subTest(bad=bad):
                self.assertEqual(engines.parse_agy_default(bad), {"model": "", "effort": ""})

    def _agy(self, model, effort="", cat=None):
        return engines.resolve({"agy": {"model": model, "effort": effort}}, "agy",
                               agy=_agy_cat() if cat is None else cat)

    def test_empty_model_is_what_agy_would_pick(self):
        self.assertEqual(self._agy(""), AGY_DEFAULT)
        self.assertEqual(self._agy("", "low"), {"model": "gemini-4-hydrogen", "effort": "low"})
        # 기본 계열에 없는 effort 를 넘기면 agy 가 실패한다 — 빼고 기본 effort 로
        self.assertEqual(self._agy("", "max"), AGY_DEFAULT)

    def test_effort_the_family_does_not_have_is_dropped(self):
        self.assertEqual(self._agy("gemini-4-hydrogen", "max"), {"model": "gemini-4-hydrogen", "effort": ""})
        self.assertEqual(self._agy("gemini-4-hydrogen", "xhigh"),
                         {"model": "gemini-4-hydrogen", "effort": "xhigh"})

    def test_typed_name_with_effort_is_split_so_efforts_do_not_conflict(self):
        # agy: --model gemini-4-hydrogen-high --effort low 는 "conflicts" 로 실패한다
        self.assertEqual(self._agy("gemini-4-hydrogen-high"), AGY_DEFAULT)
        self.assertEqual(self._agy("gemini-4-hydrogen-high", "low"),
                         {"model": "gemini-4-hydrogen", "effort": "low"})

    def test_ultra_list_orchestrator_and_claude_families(self):
        # Ultra 구독의 `agy models`(1.5.23) 일부 — Orchestrator 는 effort 변형이 없고 이름 끝 '-neon' 은 effort 가 아니다
        models = engines.parse_agy_models(
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "gemini-pro-orchestrator\tOrchestrator (Carbon)\n"
            "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n"
            "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n"
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n")
        self.assertEqual(models, [{"slug": "gemini-pro-orchestrator-neon", "efforts": []},
                                  {"slug": "gemini-pro-orchestrator", "efforts": []},
                                  {"slug": "claude-opus-5-5", "efforts": ["low", "medium", "high"]}])
        cat = _agy_cat(models=models)
        # agy: --effort is not supported for model "gemini-pro-orchestrator" — 빼야 돈다
        self.assertEqual(self._agy("gemini-pro-orchestrator", "high", cat=cat),
                         {"model": "gemini-pro-orchestrator", "effort": ""})
        # agy: claude-opus-5-5 has no "xhigh" effort
        self.assertEqual(self._agy("claude-opus-5-5", "xhigh", cat=cat), {"model": "claude-opus-5-5", "effort": ""})
        self.assertEqual(self._agy("claude-opus-5-5-high", cat=cat), {"model": "claude-opus-5-5", "effort": "high"})

    def test_unlisted_model_and_no_list_are_passed_as_is(self):
        self.assertEqual(self._agy("my-custom", "max"), {"model": "my-custom", "effort": "max"})
        self.assertEqual(self._agy("", "high", cat=engines._no_agy_catalog()), {"model": "", "effort": "high"})


class AgyCatalogTest(unittest.TestCase):
    """목록 · 기본값은 DB meta 에 받아 두고, 리뷰 · 요약은 막 돌기 전에 오래됐으면 새로 받는다."""

    def setUp(self):
        self.c = _mem()
        p = mock.patch.object(engines, "fetch_agy_catalog", return_value=_agy_cat())
        self.fetch = p.start()
        self.addCleanup(p.stop)

    def _store(self, cat):
        db.set_meta(self.c, db.AGY_CATALOG, json.dumps(cat))

    def test_nothing_stored_reads_as_empty_without_asking_agy(self):
        self.assertEqual(engines.agy_catalog(self.c), engines._no_agy_catalog())
        self.fetch.assert_not_called()

    def test_fresh_asks_agy_only_when_stale_and_saves(self):
        got = engines.agy_catalog(self.c, fresh=True)
        self.assertEqual((got["models"], got["default"]), ([HYDROGEN], AGY_DEFAULT))
        engines.agy_catalog(self.c, fresh=True)        # 방금 받았다 — 다시 묻지 않는다
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(engines.agy_catalog(self.c)["models"], [HYDROGEN])

    def test_stale_default_is_not_pinned_when_agy_cannot_answer(self):
        self._store(_agy_cat(at=time.time() - engines.AGY_CATALOG_TTL - 1,
                             default={"model": "gemini-old", "effort": "high"}))
        self.fetch.return_value = None
        cat = engines.agy_catalog(self.c, fresh=True)
        self.assertEqual(engines.resolve({"agy": {"model": "", "effort": ""}}, "agy", agy=cat),
                         {"model": "", "effort": ""})   # --model 없이 agy 가 고른다
        self.assertEqual(engines.agy_catalog(self.c)["default"]["model"], "gemini-old")  # 화면용으로는 남는다

    def test_stored_names_are_filtered_again(self):
        self._store({"at": time.time(), "models": [{"slug": "--yolo", "efforts": ["high"]}, HYDROGEN,
                                                   {"slug": "x", "efforts": ["ultra", "low"]}],
                     "default": {"model": "-c", "effort": "turbo"}})
        cat = engines.agy_catalog(self.c)
        self.assertEqual(cat["models"], [HYDROGEN, {"slug": "x", "efforts": ["low"]}])
        self.assertEqual(cat["default"], {"model": "", "effort": ""})

    def test_stamp_pins_the_current_agy_default(self):
        engines.save_review_defaults(self.c, {"engine": "agy", "agy": {"model": "", "effort": ""}})
        cid = db.upsert_card(self.c, "review:9", "review", "o/r", 9, "intake", "h")
        db.set_engine(self.c, cid, "agy")
        self.assertEqual(engines.stamp(self.c, db.get_card(self.c, "review:9")), AGY_DEFAULT)
        card = db.get_card(self.c, "review:9")
        self.assertEqual((card["model"], card["effort"]), ("gemini-4-hydrogen", "high"))


class AgyBackgroundRefreshTest(unittest.TestCase):
    """대시보드는 5초마다 묻는데 agy 는 몇 초 걸린다 — 뒤에서 받고, 받는 동안은 있던 것을 보인다."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for p in (mock.patch.dict(config.CFG, {**CFG, "db_path": os.path.join(tmp, "t.sqlite")}),
                  mock.patch.object(engines, "fetch_agy_catalog", return_value=_agy_cat()),
                  mock.patch.object(engines, "is_ready", return_value=True),
                  mock.patch.dict(engines._AGY_BG, {"tried": 0.0})):
            p.start()
            self.addCleanup(p.stop)
        db.init()

    def _wait(self):
        for _ in range(250):
            if not engines._AGY_BG["lock"].locked():
                return
            time.sleep(0.02)
        self.fail("agy 목록을 받는 스레드가 끝나지 않았다")

    def test_stale_list_is_refreshed_once_in_the_background(self):
        self.assertTrue(engines.refresh_agy_catalog_soon(engines.agy_catalog()))
        self._wait()
        self.assertEqual(engines.agy_catalog()["models"], [HYDROGEN])
        self.assertFalse(engines.refresh_agy_catalog_soon(engines.agy_catalog()))   # 새것이다
        self.assertEqual(engines.fetch_agy_catalog.call_count, 1)

    def test_failed_fetch_waits_before_asking_again(self):
        engines.fetch_agy_catalog.return_value = None
        self.assertTrue(engines.refresh_agy_catalog_soon(engines.agy_catalog()))
        self._wait()
        self.assertFalse(engines.refresh_agy_catalog_soon(engines.agy_catalog()))
        self.assertEqual(engines.agy_catalog(), engines._no_agy_catalog())

    def test_engine_that_is_not_ready_is_not_asked(self):
        engines.is_ready.return_value = False
        self.assertFalse(engines.refresh_agy_catalog_soon(engines.agy_catalog()))
        engines.fetch_agy_catalog.assert_not_called()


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
        for p in (mock.patch.dict(config.CFG, {**CFG, "db_path": os.path.join(tmp, "t.sqlite")}),
                  mock.patch.object(engines, "refresh_agy_catalog_soon", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        db.init()

    def test_agy_shows_its_listed_families_and_what_the_default_is(self):
        got = dashboard.build_review_defaults()
        self.assertEqual(got["options"]["agy"]["models"], [])      # 아직 못 받았다 — agy 기본만
        self.assertEqual(got["resolved"]["agy"], {"model": "", "effort": ""})
        with db.connect() as c:
            db.set_meta(c, db.AGY_CATALOG, json.dumps(_agy_cat()))
        got = dashboard.build_review_defaults()
        self.assertEqual(got["options"]["agy"]["models"], [HYDROGEN])
        self.assertEqual(got["options"]["agy"]["config"], AGY_DEFAULT)
        self.assertEqual(got["resolved"]["agy"], AGY_DEFAULT)
        engines.refresh_agy_catalog_soon.assert_called()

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
