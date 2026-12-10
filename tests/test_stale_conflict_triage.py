"""Unit tests for stale (`last_commit_at`) & conflicting PR triage hold policy and UI helpers."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from src import config, dashboard, db, ghclient, health, monitor, router, settings

REPO = "zigbang/ceo-client"
PR = 750
HEAD1 = "1111111111111111111111111111111111111111"
HEAD2 = "2222222222222222222222222222222222222222"


def _iso_days_ago(days: int, *, now: datetime) -> str:
    return (now - timedelta(days=days, hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


class StaleConflictTriageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = config.CFG["db_path"]
        config.CFG["db_path"] = os.path.join(self.tmp.name, "test.sqlite")
        db.init()
        self.c = self.enterContext(db.connect())
        self.now = datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        config.CFG["db_path"] = self.orig_db
        self.tmp.cleanup()

    def test_pr_activity_from_pr_info_handles_graphql_list_and_stub(self):
        gql_info = {
            "createdAt": "2026-10-01T00:00:00Z",
            "updatedAt": "2026-12-08T00:00:00Z",
            "commits": {"totalCount": 3, "nodes": [{"commit": {"committedDate": "2026-11-01T00:00:00Z"}}]},
        }
        a1 = ghclient.pr_activity_from_pr_info(gql_info)
        self.assertEqual(a1["last_commit_at"], "2026-11-01T00:00:00Z")
        self.assertEqual(a1["pr_created_at"], "2026-10-01T00:00:00Z")

        view_info = {
            "createdAt": "2026-10-01T00:00:00Z",
            "commits": [
                {"committedDate": "2026-10-02T00:00:00Z"},
                {"committedDate": "2026-11-15T00:00:00Z"},
            ],
        }
        a2 = ghclient.pr_activity_from_pr_info(view_info)
        self.assertEqual(a2["last_commit_at"], "2026-11-15T00:00:00Z")
        self.assertIsNone(ghclient.pr_activity_from_pr_info({"state": "OPEN"}))

    def test_evaluate_triage_hold_tiers_conflicts_fail_open_and_sort_order(self):
        now_ts = self.now.timestamp()
        # Missing metadata -> fail-open (never hidden)
        unk = health.evaluate_triage_hold(None, None, now_ts=now_ts)
        self.assertFalse(unk["is_held"])
        self.assertEqual(unk["age_tier"], "unknown")

        # UNKNOWN / BEHIND are NOT conflicts
        behind = health.evaluate_triage_hold(
            {"mergeable": "UNKNOWN", "merge_state": "BEHIND", "base_ref": "master"},
            {"last_commit_at": _iso_days_ago(2, now=self.now)},
            now_ts=now_ts,
        )
        self.assertFalse(behind["is_conflict"])
        self.assertTrue(behind["is_behind"])
        self.assertFalse(behind["is_held"])

        # Aging (10d) -> badge only, not held
        aging = health.evaluate_triage_hold(
            {"mergeable": "MERGEABLE", "merge_state": "CLEAN"},
            {"last_commit_at": _iso_days_ago(10, now=self.now)},
            now_ts=now_ts,
        )
        self.assertFalse(aging["is_held"])
        self.assertEqual(aging["age_tier"], "aging")

        # Fresh conflict -> rank 0
        c_fresh = health.evaluate_triage_hold(
            {"mergeable": "CONFLICTING", "merge_state": "DIRTY", "base_ref": "master"},
            {"last_commit_at": _iso_days_ago(1, now=self.now)},
            now_ts=now_ts,
        )
        self.assertTrue(c_fresh["is_held"])
        self.assertEqual(c_fresh["reasons"], ["conflict"])

        # Stale (16d) -> rank 2; Stale+conflict -> rank 1
        s_only = health.evaluate_triage_hold(
            {"mergeable": "MERGEABLE", "merge_state": "CLEAN"},
            {"last_commit_at": _iso_days_ago(16, now=self.now)},
            now_ts=now_ts,
        )
        s_conf = health.evaluate_triage_hold(
            {"mergeable": "CONFLICTING", "merge_state": "DIRTY"},
            {"last_commit_at": _iso_days_ago(16, now=self.now)},
            now_ts=now_ts,
        )
        # Dormant (45d) -> rank 4; Dormant+conflict -> rank 3
        d_only = health.evaluate_triage_hold(
            {"mergeable": "MERGEABLE", "merge_state": "CLEAN"},
            {"last_commit_at": _iso_days_ago(45, now=self.now)},
            now_ts=now_ts,
        )
        d_conf = health.evaluate_triage_hold(
            {"mergeable": "CONFLICTING", "merge_state": "DIRTY"},
            {"last_commit_at": _iso_days_ago(45, now=self.now)},
            now_ts=now_ts,
        )
        self.assertEqual(d_only["reasons"], ["dormant"])
        self.assertEqual(
            [c_fresh["hold_sort_rank"], s_conf["hold_sort_rank"], s_only["hold_sort_rank"],
             d_conf["hold_sort_rank"], d_only["hold_sort_rank"]],
            [0, 1, 2, 3, 4],
        )

    def test_settings_overrides_for_stale_and_conflict_policy(self):
        self.assertEqual(settings.effective(self.c, "stale_pr_days"), 14)
        self.assertEqual(settings.effective(self.c, "dormant_pr_days"), 30)
        self.assertFalse(settings.effective(self.c, "hold_auto_review_stale_conflict"))
        settings.apply_updates(self.c, {
            "stale_pr_days": 10,
            "dormant_pr_days": 21,
            "hold_auto_review_stale_conflict": True,
        })
        self.assertEqual(settings.effective(self.c, "stale_pr_days"), 10)
        self.assertEqual(settings.effective(self.c, "dormant_pr_days"), 21)
        self.assertTrue(settings.effective(self.c, "hold_auto_review_stale_conflict"))
        with self.assertRaises(ValueError):
            settings.apply_updates(self.c, {"stale_pr_days": 0})

    def test_monitor_syncs_live_meta_on_triage_without_bumping_updated_at_and_recovers(self):
        cid = db.upsert_card(
            self.c, f"review:{REPO}#{PR}@{HEAD1[:10]}", "review", REPO, PR, "triage",
            head_sha=HEAD1, payload={"title": "Old PR", "author": "dev1"},
        )
        self.c.execute("UPDATE cards SET updated_at=1000.0 WHERE id=?", (cid,))
        card = self.c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
        info_conflict = {
            "state": "OPEN", "headRefOid": HEAD1, "baseRefName": "master",
            "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY",
            "createdAt": "2026-10-01T00:00:00Z", "updatedAt": "2026-12-01T00:00:00Z",
            "commits": {"nodes": [{"commit": {"committedDate": "2026-12-08T00:00:00Z"}}]},
        }
        monitor.process_triage(self.c, card, info=info_conflict)
        row = self.c.execute("SELECT payload, updated_at FROM cards WHERE id=?", (cid,)).fetchone()
        self.assertEqual(row["updated_at"], 1000.0)
        meta = json.loads(row["payload"])
        self.assertEqual(meta["merge_status"]["mergeable"], "CONFLICTING")
        self.assertEqual(meta["pr_activity"]["last_commit_at"], "2026-12-08T00:00:00Z")

        # Conflict resolved without new push -> automatically returns to MERGEABLE
        info_clean = {**info_conflict, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
        monitor.process_triage(self.c, card, info=info_clean)
        meta2 = json.loads(self.c.execute("SELECT payload FROM cards WHERE id=?", (cid,)).fetchone()["payload"])
        self.assertEqual(meta2["merge_status"]["mergeable"], "MERGEABLE")

    def test_router_holds_auto_review_when_conflicting_or_stale_and_wakes_on_clean_push(self):
        settings.apply_updates(self.c, {"hold_auto_review_stale_conflict": True})
        db.set_auto_review(self.c, "alice", True)
        base_info = {
            "number": PR, "state": "OPEN", "isDraft": False,
            "title": "Feature", "url": f"https://github.com/{REPO}/pull/{PR}",
            "baseRefName": "master", "headRefName": "feat/x",
            "author": {"login": "alice"}, "assignees": [],
        }
        now_utc = datetime.now(timezone.utc)
        # 1) Conflicting PR from auto_review author -> held in triage
        conflict_info = {
            **base_info, "headRefOid": HEAD1,
            "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY",
            "createdAt": _iso_days_ago(1, now=now_utc),
            "commits": [{"committedDate": _iso_days_ago(0, now=now_utc)}],
        }
        with patch.object(ghclient, "pr_view", return_value=conflict_info), \
             patch.object(router, "_author_ok", return_value=True), \
             patch("src.profiles.policy_for_repo", return_value={"profile_type": "code", "auto_review": True}):
            router.ensure_pr_cards(self.c, REPO, PR, source="poller")
        c1 = self.c.execute("SELECT status, payload FROM cards WHERE kind='review' AND head_sha=?", (HEAD1,)).fetchone()
        self.assertEqual(c1["status"], "triage")
        ev = self.c.execute("SELECT detail FROM events WHERE type='review_held_stale_or_conflict'").fetchone()
        self.assertIsNotNone(ev)
        self.assertIn("conflict", json.loads(ev["detail"])["reasons"])

        # 2) Clean push on HEAD2 -> archives old triage and enters intake automatically!
        clean_info = {
            **base_info, "headRefOid": HEAD2,
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "createdAt": _iso_days_ago(1, now=now_utc),
            "commits": [{"committedDate": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")}],
        }
        with patch.object(ghclient, "pr_view", return_value=clean_info), \
             patch.object(router, "_author_ok", return_value=True), \
             patch("src.profiles.policy_for_repo", return_value={"profile_type": "code", "auto_review": True}):
            router.ensure_pr_cards(self.c, REPO, PR, source="poller")
        c1_after = self.c.execute("SELECT status FROM cards WHERE kind='review' AND head_sha=?", (HEAD1,)).fetchone()
        c2 = self.c.execute("SELECT status FROM cards WHERE kind='review' AND head_sha=?", (HEAD2,)).fetchone()
        self.assertEqual(c1_after["status"], "archived")
        self.assertEqual(c2["status"], "intake")

    def test_build_board_and_js_confirm_helpers_smoke(self):
        old_iso = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cid = db.upsert_card(
            self.c, f"review:{REPO}#{PR}@{HEAD1[:10]}", "review", REPO, PR, "triage",
            head_sha=HEAD1,
            payload={
                "title": "Ancient PR", "author": "dev1",
                "merge_status": {"mergeable": "CONFLICTING", "merge_state": "DIRTY", "base_ref": "master"},
                "pr_activity": {"pr_created_at": old_iso, "last_commit_at": old_iso},
            },
        )
        self.c.commit()
        cards = dashboard.build_board()
        card = next(x for x in cards if x["id"] == cid)
        self.assertTrue(card["triage_hold"]["is_held"])
        self.assertTrue(card["triage_hold"]["is_conflict"])
        self.assertEqual(card["triage_hold"]["age_tier"], "dormant")

        if not shutil.which("node") or "triage-hold-bucket" not in dashboard.HTML:
            return
        html = dashboard.HTML
        self.assertIn("triage-hold-bucket", html)
        self.assertIn("새 커밋을 push하면 자동으로 다시 나타납니다", html)
        self.assertIn("hold_auto_review_stale_conflict", html)
        blocks = []
        pos = 0
        while True:
            s = html.find("<script>", pos)
            if s < 0:
                break
            e = html.find("</script>", s)
            blocks.append(html[s + 8:e])
            pos = e + 9
        js = "\n;\n".join(blocks)
        i1 = js.index("function buildStartConfirmMsg(")
        i2 = js.index("function clearDigestTimer(")
        harness = f"""
{js[i1:i2]}
const held = {{ triage_hold: {{ is_held: true, is_conflict: true, base_ref: 'master', age_tier: 'dormant', age_days: 40 }} }};
const sm = buildStartConfirmMsg(held);
if (!sm.includes('머지 충돌') || !sm.includes('40일')) throw new Error('start confirm failed: ' + sm);
const am = buildApproveConfirmMsg({{ triage_hold: {{ is_conflict: true, base_ref: 'master' }}, foreign_gap: {{ needs_confirm: false }} }});
if (!am.includes('머지 충돌')) throw new Error('approve conflict confirm failed: ' + am);
if (buildStartConfirmMsg({{ triage_hold: {{ is_held: false }} }}) !== '') throw new Error('active should not confirm');
console.log('STALE_CONFLICT_JS_OK');
"""
        proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STALE_CONFLICT_JS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
