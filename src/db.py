"""SQLite Kanban store. All state + audit log lives here.

Lanes (cards.status):
  intake -> reviewing -> verifying -> commenting -> monitoring -> lgtm
  approve cards: approve_blocked -> approving -> done
  terminal: done / archived
"""
import json
import sqlite3
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  delivery_id TEXT UNIQUE,
  event_type  TEXT,
  raw         TEXT NOT NULL,
  received_at REAL NOT NULL,
  processed   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cards (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  key        TEXT UNIQUE NOT NULL,
  kind       TEXT NOT NULL,              -- root | review | approve
  repo       TEXT NOT NULL,             -- owner/repo
  pr_number  INTEGER NOT NULL,
  head_sha   TEXT,
  base_sha   TEXT,
  status     TEXT NOT NULL,
  blocked    INTEGER NOT NULL DEFAULT 0,
  assignee   TEXT,
  payload    TEXT,                       -- JSON
  model      TEXT,                       -- 리뷰를 시작할 때 쓴 모델 · effort (engines.stamp)
  effort     TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS findings (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id    INTEGER NOT NULL,
  repo       TEXT NOT NULL,
  pr_number  INTEGER NOT NULL,
  head_sha   TEXT,
  fp         TEXT NOT NULL,              -- fingerprint for dedupe
  title      TEXT,
  body       TEXT,
  file       TEXT,
  line       TEXT,
  severity   TEXT,
  confidence TEXT,
  blocking_level TEXT,                  -- blocking | non_blocking | nit (NULL = legacy blocking)
  status     TEXT NOT NULL,             -- pending_verify|confirmed|rejected|posted|resolved|dismissed|deferred|unresolved
  comment_id TEXT,
  decision_head TEXT,
  decision_comment_id TEXT,
  decision_evidence TEXT,
  decision_follow_up TEXT,
  decision_file_hash TEXT,
  decision_kind TEXT,
  last_judged_head TEXT,              -- closure 를 마지막으로 돌린 head
  last_seen_reply TEXT,               -- 그때 본 작성자 회신 중 가장 최근 시각
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(repo, pr_number, fp)
);

CREATE TABLE IF NOT EXISTS seen_heads (
  repo      TEXT NOT NULL,
  pr_number INTEGER NOT NULL,
  head_sha  TEXT NOT NULL,
  seen_at   REAL NOT NULL,
  PRIMARY KEY (repo, pr_number, head_sha)
);

CREATE TABLE IF NOT EXISTS events (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  ts     REAL NOT NULL,
  key    TEXT,
  type   TEXT NOT NULL,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS review_feedback_snapshots (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id        INTEGER NOT NULL,
  repo           TEXT NOT NULL,
  pr_number      INTEGER NOT NULL,
  head_sha       TEXT,
  profile_type   TEXT,
  snapshot_type  TEXT NOT NULL,          -- pr_closed | weekly_open | manual
  comment_id     TEXT NOT NULL,
  comment_url    TEXT,
  reactions      TEXT,                   -- JSON: +1/-1/confused/total_count
  author_replies TEXT,                   -- JSON array of author replies after bot comment
  outcome        TEXT,                   -- JSON: state, closure counts, etc.
  created_at     REAL NOT NULL,
  UNIQUE(card_id, snapshot_type, comment_id)
);

CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT
);

-- Slack mentions catch-up (separate from PR cards; only unread/read/archived).
CREATE TABLE IF NOT EXISTS mentions (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id     TEXT UNIQUE,                       -- Slack event_id (or channel:ts) — dedupe
  channel_id   TEXT,
  channel_name TEXT,
  user_id      TEXT,
  user_name    TEXT,
  text         TEXT,
  ts           TEXT,
  permalink    TEXT,
  status       TEXT NOT NULL DEFAULT 'unread',    -- unread | read | archived
  created_at   REAL NOT NULL
);

-- id -> display name cache (avoid re-hitting Slack API for the same id).
CREATE TABLE IF NOT EXISTS slack_names (
  id         TEXT PRIMARY KEY,                     -- U… or C…
  kind       TEXT,                                 -- user | channel
  name       TEXT,
  updated_at REAL NOT NULL
);

-- 작성자별 자동 리뷰 on/off — 대시보드 사람별 뷰의 토글이 유일한 출처다. 행이 없으면 OFF.
-- (옛 config 의 auto_review_authors 는 init 때 한 번만 여기로 옮기고 이후엔 읽지 않는다)
CREATE TABLE IF NOT EXISTS author_prefs (
  login       TEXT PRIMARY KEY,
  auto_review INTEGER NOT NULL,                   -- 1 = 자동 리뷰, 0 = triage 대기
  updated_at  REAL NOT NULL
);

-- 세션 요약 — 하루(로컬 날짜)마다 내 에이전트 세션을 일 단위로 묶어 요약한 것 한 벌.
-- 그날은 슬롯마다 그때까지로 다시 만들고, 다음 날 아침 첫 슬롯에 하루 전체로 확정한다.
CREATE TABLE IF NOT EXISTS session_recaps (
  day          TEXT PRIMARY KEY,                  -- YYYY-MM-DD (로컬)
  slot         TEXT,                              -- 마지막으로 만든 차례: HH:MM | final | manual
  window_end   REAL NOT NULL,                     -- 이 시각까지의 세션을 봤다(다음 날 00:00 이상이면 확정)
  status       TEXT NOT NULL,                     -- running | ready | empty | failed
  groups       TEXT,                              -- JSON: [{title, state, refs, summary}]
  sessions     TEXT,                              -- JSON: 세션별 사실(repo·branch·PR·커밋) + 한 줄 요약
  fingerprint  TEXT,                              -- 세션 목록이 그대로면 엔진을 다시 부르지 않는다
  model        TEXT,
  error        TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0,
  created_at   REAL NOT NULL,
  updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS review_attempts (
  seq              INTEGER PRIMARY KEY AUTOINCREMENT,
  attempt_id       TEXT UNIQUE NOT NULL,
  card_id          INTEGER,
  repo             TEXT NOT NULL,
  pr_number        INTEGER NOT NULL,
  head_sha         TEXT NOT NULL,
  tier             TEXT,
  policy_version   INTEGER,
  guidelines_hash  TEXT,
  manifest_path        TEXT,
  file_diff_hashes     TEXT,                -- JSON {path: sha256} (full PR snapshot)
  included_file_hashes TEXT,                -- JSON {path: sha256} (files actually packed in this turn)
  status               TEXT NOT NULL DEFAULT 'running', -- running | completed | partial_failed
  blocking_posted      INTEGER NOT NULL DEFAULT 0,
  created_at           REAL NOT NULL,
  updated_at           REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pr_review_state (
  repo                              TEXT NOT NULL,
  pr_number                         INTEGER NOT NULL,
  last_completed_attempt_id         TEXT,
  last_completed_head               TEXT,
  last_file_diff_hashes             TEXT,       -- JSON {path: sha256} (last seen PR snapshot)
  reviewed_file_hashes              TEXT,       -- JSON {path: sha256} (cumulative actually-reviewed coverage)
  waived_file_hashes                TEXT,       -- JSON {path: sha256} (operator-waived coverage hashes)
  roundtrip_count                   INTEGER NOT NULL DEFAULT 0,
  last_roundtrip_attempt_id         TEXT,
  partial_review_overridden         INTEGER NOT NULL DEFAULT 0,
  partial_review_overridden_head    TEXT,
  sync_human_check_overridden_head  TEXT,
  last_published_head               TEXT,
  relax_mode                        TEXT,
  relax_mode_head                   TEXT,
  relax_mode_request_id             INTEGER,
  relax_converge_files              TEXT,
  relax_converge_escaped_head       TEXT,
  relax_converge_skipped_count      INTEGER NOT NULL DEFAULT 0,
  relax_last_comment_total          INTEGER,
  relax_last_comment_id             TEXT,
  relax_last_comment_updated_at     TEXT,
  relax_last_scan_at                REAL,
  updated_at                        REAL NOT NULL,
  PRIMARY KEY (repo, pr_number)
);

CREATE TABLE IF NOT EXISTS pr_relax_requests (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  repo                   TEXT NOT NULL,
  pr_number              INTEGER NOT NULL,
  request_id             TEXT NOT NULL,
  source_comment_id      TEXT NOT NULL,
  revision               INTEGER NOT NULL DEFAULT 1,
  source_comment_url     TEXT,
  body_sha256            TEXT NOT NULL DEFAULT '',
  comment_updated_at     TEXT,
  requester_id           TEXT NOT NULL DEFAULT '',
  requester_login        TEXT NOT NULL,
  requester_role         TEXT NOT NULL DEFAULT 'author',
  assignees_snapshot     TEXT,
  target_login           TEXT NOT NULL,
  scope                  TEXT NOT NULL,
  requested_action       TEXT NOT NULL,
  target_file            TEXT,
  rule                   TEXT,
  finding_id             INTEGER,
  target_status          TEXT,
  reason_code            TEXT NOT NULL,
  evidence_text          TEXT NOT NULL,
  request_head_sha       TEXT,
  attempt_no             INTEGER NOT NULL DEFAULT 1,
  status                 TEXT NOT NULL,
  invalid_reason         TEXT,
  edited_after_decision  INTEGER NOT NULL DEFAULT 0,
  decision_mode          TEXT,
  applied_action         TEXT,
  decision_reason        TEXT,
  reply_body             TEXT,
  reply_status           TEXT NOT NULL DEFAULT 'none',
  reply_comment_url      TEXT,
  reply_nonce            TEXT,
  created_at             REAL NOT NULL,
  updated_at             REAL NOT NULL,
  origin                 TEXT NOT NULL DEFAULT 'token',
  origin_comment_id      TEXT,
  origin_kind            TEXT,
  quote                  TEXT,
  confidence             REAL,
  source_revision        INTEGER,
  finding_version        REAL,
  UNIQUE(repo, pr_number, source_comment_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_relax_pr_status ON pr_relax_requests(repo, pr_number, status);

CREATE TABLE IF NOT EXISTS pr_roundtrip_events (
  repo            TEXT NOT NULL,
  pr_number       INTEGER NOT NULL,
  base_attempt_id TEXT NOT NULL,
  new_attempt_id  TEXT NOT NULL,
  created_at      REAL NOT NULL,
  PRIMARY KEY (repo, pr_number, base_attempt_id)
);


CREATE TABLE IF NOT EXISTS pr_health_signals (
  repo TEXT NOT NULL,
  pr_number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  commits_total INTEGER,
  non_merge_commits INTEGER,
  comments_total INTEGER,
  reviews_total INTEGER,
  changed_files INTEGER,
  non_author_review_turns INTEGER,
  distinct_reviewers INTEGER,
  max_file_churn INTEGER,
  dirty INTEGER NOT NULL DEFAULT 1,
  metrics_json TEXT,
  refreshed_at REAL,
  last_error TEXT,
  retry_after REAL,
  PRIMARY KEY (repo, pr_number)
);

CREATE TABLE IF NOT EXISTS pr_diagnostics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER,
  repo TEXT NOT NULL,
  pr_number INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  status TEXT NOT NULL,
  engine TEXT NOT NULL,
  model TEXT,
  effort TEXT,
  runner_pid INTEGER,
  run_token TEXT,
  lease_until REAL,
  input_sha256 TEXT,
  trigger_risks_json TEXT,
  verdict TEXT,
  report_md TEXT,
  comment_draft TEXT,
  result_json TEXT,
  post_nonce TEXT,
  posted_body_sha256 TEXT,
  posted_head_sha TEXT,
  confirmed_remote_head TEXT,
  posted_comment_url TEXT,
  error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_diagnostics_repo_pr ON pr_diagnostics(repo, pr_number, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_diag_active_pr ON pr_diagnostics(repo, pr_number)
  WHERE status IN ('running', 'posting');

CREATE TABLE IF NOT EXISTS pr_comment_digests (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id        INTEGER,
  repo           TEXT NOT NULL,
  pr_number      INTEGER NOT NULL,
  head_sha       TEXT NOT NULL,
  status         TEXT NOT NULL,
  engine         TEXT NOT NULL,
  model          TEXT,
  effort         TEXT,
  runner_pid     INTEGER,
  run_token      TEXT,
  lease_until    REAL,
  input_sha256   TEXT,
  reused_from_id INTEGER,
  anchor_at      TEXT,
  group_count    INTEGER NOT NULL DEFAULT 0,
  comments_total INTEGER,
  reviews_total  INTEGER,
  progress_json  TEXT,
  result_json    TEXT,
  error          TEXT,
  created_at     REAL NOT NULL,
  updated_at     REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_digest_repo_pr ON pr_comment_digests(repo, pr_number, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_digest_active_pr ON pr_comment_digests(repo, pr_number)
  WHERE status = 'running';

CREATE TABLE IF NOT EXISTS pr_relax_reviews (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id    INTEGER NOT NULL,
  repo          TEXT NOT NULL,
  pr_number     INTEGER NOT NULL,
  head_sha      TEXT NOT NULL,
  status        TEXT NOT NULL,
  engine        TEXT NOT NULL DEFAULT '',
  model         TEXT,
  effort        TEXT,
  runner_pid    INTEGER,
  run_token     TEXT,
  lease_until   REAL,
  progress_json TEXT,
  verdict       TEXT,
  result_json   TEXT,
  error         TEXT,
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_relax_review_req ON pr_relax_reviews(request_id, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_relax_review_active ON pr_relax_reviews(request_id)
  WHERE status = 'running';

CREATE TABLE IF NOT EXISTS pr_finding_reviews (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  finding_id    INTEGER NOT NULL,
  repo          TEXT NOT NULL,
  pr_number     INTEGER NOT NULL,
  head_sha      TEXT NOT NULL,
  status        TEXT NOT NULL,
  engine        TEXT NOT NULL DEFAULT '',
  model         TEXT,
  effort        TEXT,
  runner_pid    INTEGER,
  run_token     TEXT,
  lease_until   REAL,
  progress_json TEXT,
  verdict       TEXT,
  result_json   TEXT,
  error         TEXT,
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_finding_review_fid ON pr_finding_reviews(finding_id, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_finding_review_active ON pr_finding_reviews(finding_id)
  WHERE status = 'running';

CREATE TABLE IF NOT EXISTS pr_finding_dispositions (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  finding_id           INTEGER NOT NULL,
  repo                 TEXT NOT NULL,
  pr_number            INTEGER NOT NULL,
  head_sha             TEXT NOT NULL,
  disposition          TEXT NOT NULL,
  defect_status        TEXT NOT NULL DEFAULT 'unverified',
  reason               TEXT NOT NULL DEFAULT '',
  follow_up_ref        TEXT NOT NULL DEFAULT '',
  follow_up_due        TEXT NOT NULL DEFAULT '',
  decision_question    TEXT NOT NULL DEFAULT '',
  verification_method  TEXT NOT NULL DEFAULT '',
  reopen_condition     TEXT NOT NULL DEFAULT '',
  decided_by_login     TEXT NOT NULL DEFAULT '',
  same_person_judgment INTEGER NOT NULL DEFAULT 0,
  hard_floor_flag      INTEGER NOT NULL DEFAULT 0,
  comment_url          TEXT NOT NULL DEFAULT '',
  created_at           REAL NOT NULL,
  updated_at           REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_finding_disp_fid ON pr_finding_dispositions(finding_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_finding_disp_pr ON pr_finding_dispositions(repo, pr_number, id DESC);

-- 게시 번호표: 내가 게시(또는 dry-run/silent 기록)한 묶음 본문의 섹션·표시 번호·fp 순서.
-- 결정된 행을 걸러내기 전, 렌더러가 실제로 찍은 순서 그대로 고정한다(추정 완화 요청 대상 확정용).
CREATE TABLE IF NOT EXISTS pr_posted_index (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  repo        TEXT NOT NULL,
  pr_number   INTEGER NOT NULL,
  post_key    TEXT NOT NULL,              -- 게시 댓글 URL | dryrun:<card_key> | silent:<card_key>
  comment_id  TEXT,                       -- 게시 댓글 숫자 ID(있을 때)
  card_id     INTEGER,
  head_sha    TEXT,
  renderer    TEXT,                       -- hybrid | doc | legacy | parsed
  posted      INTEGER NOT NULL DEFAULT 0, -- 1 = 실제 GitHub 게시
  ord         INTEGER NOT NULL,           -- 본문 내 출현 순서(0..)
  section     TEXT NOT NULL,              -- blocking | non_blocking | nit
  display_no  INTEGER NOT NULL,           -- 섹션 안 표시 번호(1..)
  fp          TEXT NOT NULL,
  created_at  REAL NOT NULL,
  UNIQUE(repo, pr_number, post_key, ord)
);
CREATE INDEX IF NOT EXISTS idx_posted_index_cid ON pr_posted_index(repo, pr_number, comment_id);

-- 추정 완화 요청의 원문 소스(1a: issue 댓글). 댓글당 1행, 본문이 바뀌면 revision 이 오른다.
CREATE TABLE IF NOT EXISTS relax_sources (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  repo              TEXT NOT NULL,
  pr_number         INTEGER NOT NULL,
  source_kind       TEXT NOT NULL,          -- issue (1b: review_comment)
  comment_id        TEXT NOT NULL,
  comment_url       TEXT,
  revision          INTEGER NOT NULL DEFAULT 1,
  body              TEXT NOT NULL DEFAULT '',
  body_sha256       TEXT NOT NULL DEFAULT '',
  author_id         TEXT NOT NULL DEFAULT '',
  author_login      TEXT NOT NULL DEFAULT '',
  author_type       TEXT NOT NULL DEFAULT '',
  author_role       TEXT NOT NULL DEFAULT '',
  remote_created_at TEXT,
  remote_updated_at TEXT,
  fetch_complete    INTEGER NOT NULL DEFAULT 0,
  trigger_kind      TEXT NOT NULL DEFAULT '', -- mention | link | mention+link
  trigger_json      TEXT,
  status            TEXT NOT NULL,           -- active | no_trigger | token_owned | unauthorized | held | before_cutoff | deleted
  status_reason     TEXT,
  infer_state       TEXT NOT NULL DEFAULT 'none', -- none | queued | running | done | failed | unknown
  infer_reason      TEXT,
  infer_revision    INTEGER,                 -- 이 revision 에 대해 추론을 (시도)했다
  manual            INTEGER NOT NULL DEFAULT 0,
  not_before        REAL,
  attempts          INTEGER NOT NULL DEFAULT 0,
  engine            TEXT,
  model             TEXT,
  effort            TEXT,
  runner_pid        INTEGER,
  run_token         TEXT,
  lease_until       REAL,
  llm_started_at    REAL,
  result_json       TEXT,
  error             TEXT,
  notified_revision INTEGER,
  reply_status      TEXT NOT NULL DEFAULT 'none',
  reply_body        TEXT,
  reply_nonce       TEXT,
  reply_comment_url TEXT,
  reply_request_ids TEXT,
  run_revision      INTEGER,                 -- 실행(lease)이 소유한 revision (F07)
  run_body_sha256   TEXT,
  run_head_sha      TEXT,                    -- 호출 직전에 고정한 PR head (F05)
  reply_owner       TEXT,                    -- 묶음 회신 게시 시도 소유자 (F15)
  reply_lease_until REAL,
  reply_reason      TEXT,
  created_at        REAL NOT NULL,
  updated_at        REAL NOT NULL,
  UNIQUE(repo, pr_number, source_kind, comment_id)
);
CREATE INDEX IF NOT EXISTS idx_relax_sources_infer ON relax_sources(infer_state);

CREATE INDEX IF NOT EXISTS idx_cards_status ON cards(status);
CREATE INDEX IF NOT EXISTS idx_findings_card ON findings(card_id);
CREATE INDEX IF NOT EXISTS idx_inbox_processed ON inbox(processed);
CREATE INDEX IF NOT EXISTS idx_mentions_status ON mentions(status);
CREATE INDEX IF NOT EXISTS idx_feedback_card ON review_feedback_snapshots(card_id);
CREATE INDEX IF NOT EXISTS idx_events_key_type_ts ON events(key,type,ts);
CREATE INDEX IF NOT EXISTS idx_attempts_repo_pr ON review_attempts(repo,pr_number);
"""


def now() -> float:
    return time.time()


@contextmanager
def connect():
    # autocommit (isolation_level=None): 각 write가 즉시 커밋 → 긴 LLM 호출 동안
    # write 잠금을 안 쥐어서 다른 프로세스(대시보드/다른 tick)가 'database is locked' 안 남.
    conn = sqlite3.connect(config.path(config.CFG["db_path"]), timeout=30, isolation_level=None)
    try:
        # PRAGMA 도 try 안: 디스크 풀/IO 에러로 여기서 터지면 conn 이 안 닫혀 fd 가 샌다
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
    finally:
        conn.close()


def init():
    with connect() as c:
        c.executescript(SCHEMA)
        # migration: rowid-backed `id` added no selectivity; `ts` covers cooldown reads.
        c.execute("DROP INDEX IF EXISTS idx_events_key_type_id")
        # migration: review engine per card (claude | codex)
        cols = [r["name"] for r in c.execute("PRAGMA table_info(cards)").fetchall()]
        if "engine" not in cols:
            c.execute("ALTER TABLE cards ADD COLUMN engine TEXT DEFAULT 'claude'")
        # migration: 리뷰를 시작할 때 쓴 모델 · effort (engines.stamp 가 채운다)
        for name in ("model", "effort"):
            if name not in cols:
                c.execute(f"ALTER TABLE cards ADD COLUMN {name} TEXT")
        finding_cols = {r["name"] for r in c.execute("PRAGMA table_info(findings)").fetchall()}
        for name in ("decision_head", "decision_comment_id", "decision_evidence",
                     "decision_follow_up", "decision_file_hash", "decision_kind",
                     "last_judged_head", "last_seen_reply", "blocking_level"):
            if name not in finding_cols:
                c.execute(f"ALTER TABLE findings ADD COLUMN {name} TEXT")
        pr_state_cols = {r["name"] for r in c.execute("PRAGMA table_info(pr_review_state)").fetchall()}
        for name, col_type in (
            ("partial_review_overridden_head", "TEXT"),
            ("sync_human_check_overridden_head", "TEXT"),
            ("reviewed_file_hashes", "TEXT"),
            ("waived_file_hashes", "TEXT"),
            ("last_published_head", "TEXT"),
            ("relax_mode", "TEXT"),
            ("relax_mode_head", "TEXT"),
            ("relax_mode_request_id", "INTEGER"),
            ("relax_converge_files", "TEXT"),
            ("relax_converge_escaped_head", "TEXT"),
            ("relax_converge_skipped_count", "INTEGER NOT NULL DEFAULT 0"),
            ("relax_last_comment_total", "INTEGER"),
            ("relax_last_comment_id", "TEXT"),
            ("relax_last_comment_updated_at", "TEXT"),
            ("relax_last_scan_at", "REAL"),
        ):
            if name not in pr_state_cols:
                c.execute(f"ALTER TABLE pr_review_state ADD COLUMN {name} {col_type}")
        relax_cols = {r["name"] for r in c.execute("PRAGMA table_info(pr_relax_requests)").fetchall()}
        # 추정(inferred) 자식 행 메타 — UNIQUE 교체 없이 열만 멱등 추가한다(설계 v2 M4).
        for name, col_type in (
            ("origin", "TEXT NOT NULL DEFAULT 'token'"),
            ("origin_comment_id", "TEXT"),
            ("origin_kind", "TEXT"),
            ("quote", "TEXT"),
            ("confidence", "REAL"),
            ("source_revision", "INTEGER"),
            ("finding_version", "REAL"),
        ):
            if name not in relax_cols:
                c.execute(f"ALTER TABLE pr_relax_requests ADD COLUMN {name} {col_type}")
        src_cols = {r["name"] for r in c.execute("PRAGMA table_info(relax_sources)").fetchall()}
        for name, col_type in (
            ("run_revision", "INTEGER"), ("run_body_sha256", "TEXT"), ("run_head_sha", "TEXT"),
            ("reply_owner", "TEXT"), ("reply_lease_until", "REAL"), ("reply_reason", "TEXT"),
        ):
            if name not in src_cols:
                c.execute(f"ALTER TABLE relax_sources ADD COLUMN {name} {col_type}")
        c.execute("CREATE INDEX IF NOT EXISTS idx_relax_origin ON pr_relax_requests(repo, pr_number, origin_comment_id)")
        _init_relax_infer_cutoff(c)
        attempt_cols = {r["name"] for r in c.execute("PRAGMA table_info(review_attempts)").fetchall()}
        if "included_file_hashes" not in attempt_cols:
            c.execute("ALTER TABLE review_attempts ADD COLUMN included_file_hashes TEXT")
        disp_cols = {r["name"] for r in c.execute("PRAGMA table_info(pr_finding_dispositions)").fetchall()}
        if "comment_url" not in disp_cols:
            c.execute("ALTER TABLE pr_finding_dispositions ADD COLUMN comment_url TEXT NOT NULL DEFAULT ''")
        _drop_line_from_fps(c)
        _backfill_doc_blocking_levels(c)
        _migrate_auto_review_from_config(c)
        _migrate_review_defaults_from_config(c)
        _migrate_recap_settings_from_config(c)


RELAX_INFER_SINCE = "relax_infer_since"


def _init_relax_infer_cutoff(c):
    """S4: 추정 완화 요청 자동 추론의 배포 기준 시각(ISO-8601 UTC). 처음 한 번만 기록하고 덮어쓰지 않는다."""
    if get_meta(c, RELAX_INFER_SINCE) is None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES(?, ?)", (RELAX_INFER_SINCE, stamp))


def record_posted_index(
    c, repo: str, pr: int, post_key: str, entries: list[dict], *,
    card_id: int | None = None, head_sha: str = "", renderer: str = "", posted: bool = False,
    comment_id: str = "",
) -> int:
    """M2: 게시물별 번호표를 기록한다. 같은 post_key 는 처음 기록만 남긴다(멱등)."""
    key = str(post_key or "").strip()
    if not key or not entries:
        return 0
    if c.execute(
        "SELECT 1 FROM pr_posted_index WHERE repo=? AND pr_number=? AND post_key=? LIMIT 1",
        (repo, int(pr), key),
    ).fetchone():
        return 0
    ts = now()
    n = 0
    for ord_, e in enumerate(entries):
        c.execute(
            """INSERT OR IGNORE INTO pr_posted_index(
                 repo, pr_number, post_key, comment_id, card_id, head_sha, renderer, posted,
                 ord, section, display_no, fp, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (repo, int(pr), key, str(comment_id or "") or None, card_id, head_sha or None,
             renderer or None, 1 if posted else 0, ord_, str(e["section"]), int(e["display_no"]),
             str(e["fp"]), ts),
        )
        n += 1
    return n


def posted_index_for_comment(c, repo: str, pr: int, comment_id: str) -> list[dict]:
    """M2: 게시 댓글 숫자 ID 의 번호표(ord 순)."""
    rows = c.execute(
        """SELECT * FROM pr_posted_index WHERE repo=? AND pr_number=? AND comment_id=?
           ORDER BY post_key, ord""",
        (repo, int(pr), str(comment_id)),
    ).fetchall()
    if not rows:
        return []
    first_key = rows[0]["post_key"]
    return [dict(r) for r in rows if r["post_key"] == first_key]


AUTO_REVIEW_MIGRATED = "auto_review_authors_migrated"


def _backfill_doc_blocking_levels(c):
    """M2 + F11: Backfill NULL/empty blocking_level on legacy doc findings from severity.

    Respects each owning card's snapshotted `review_policy.profile_type` first so historical
    `code` cards in a repo later switched to `doc` never lose their blocking gate.
    """
    doc_repos = {
        repo for repo, prof in (config.CFG.get("repo_profiles") or {}).items()
        if isinstance(prof, dict) and (prof.get("profile_type") or prof.get("type")) == "doc"
    }
    rows = c.execute(
        """SELECT f.id, f.repo, f.severity, c.payload AS card_payload
           FROM findings f
           LEFT JOIN cards c ON c.id = f.card_id
           WHERE COALESCE(NULLIF(f.blocking_level, ''), '') = ''"""
    ).fetchall()
    for row in rows:
        snap_type = None
        raw_payload = row["card_payload"]
        if raw_payload:
            try:
                meta = json.loads(raw_payload)
                if isinstance(meta, str):
                    meta = json.loads(meta)
                if isinstance(meta, dict):
                    rp = meta.get("review_policy")
                    if isinstance(rp, dict):
                        snap_type = rp.get("profile_type") or rp.get("type")
            except (ValueError, TypeError):
                snap_type = None
        if snap_type is not None:
            is_doc_row = (snap_type == "doc")
        else:
            is_doc_row = (row["repo"] in doc_repos)
        if not is_doc_row:
            continue
        bl = "blocking" if str(row["severity"] or "").strip().lower() == "blocking" else "non_blocking"
        c.execute("UPDATE findings SET blocking_level=? WHERE id=?", (bl, row["id"]))


def _card_author(payload: str) -> str:
    try:
        meta = json.loads(payload) if payload else {}
        if isinstance(meta, str):  # legacy double-encoded payloads
            meta = json.loads(meta)
    except ValueError:
        return ""
    author = meta.get("author", "") if isinstance(meta, dict) else ""
    return author if isinstance(author, str) else ""


def live_review_authors(c) -> set:
    """지금 보드(archived 아닌 review 카드)에 카드가 있는 작성자."""
    rows = c.execute("SELECT payload FROM cards WHERE kind='review'"
                     " AND status!='archived'").fetchall()
    return {a for a in (_card_author(r["payload"]) for r in rows) if a}


def _migrate_auto_review_from_config(c):
    """config 의 auto_review_authors 를 토글로 **한 번만** 옮긴다.

    자동 리뷰는 이제 대시보드 토글만 본다. 그냥 config 를 안 읽으면, 거기 사람을 적어 둔
    인스턴스는 업데이트하는 순간 조용히 자동 리뷰가 꺼진다. 옮긴 뒤엔 meta 에 표시해
    다시 하지 않는다 — config 를 다시 고쳐도 토글이 바뀌지 않는다. 이미 누른 토글은
    덮지 않는다(INSERT OR IGNORE). ["*"]/["all"] 은 사람 단위로 펼친다: watch_authors +
    지금 보드에 카드가 있는 작성자."""
    if get_meta(c, AUTO_REVIEW_MIGRATED):
        return
    listed = [a for a in (config.CFG.get("auto_review_authors") or []) if isinstance(a, str) and a]
    wildcard = any(a in ("*", "all") for a in listed)
    logins = {a for a in listed if a not in ("*", "all")}
    if wildcard:
        logins |= {a for a in (config.CFG.get("watch_authors") or []) if isinstance(a, str) and a}
        logins |= live_review_authors(c)
    for login in sorted(logins):
        c.execute("INSERT OR IGNORE INTO author_prefs(login, auto_review, updated_at)"
                  " VALUES (?,1,?)", (login, now()))
    set_meta(c, AUTO_REVIEW_MIGRATED, "1")
    if listed:
        log_event(c, "auto_review_migrated",
                  detail={"from_config": listed, "seeded_on": sorted(logins)})


REVIEW_DEFAULTS = "review_defaults"
AUTO_POOL = "auto_agent_pool"
AUTO_RR_STATE = "auto_rr_state"
AUTO_STAGE_RR_STATE = "auto_stage_rr_state"   # 엄격 감사(2nd slot) · verify · closure · merge · review_lens · relax_infer · comment_digest 전용 SWRR
LIGHT_MODELS = "light_models"                 # 엔진별 경량 모델(보조·요약·렌즈·완화 해석) 설정
DEEP_MODELS = "deep_models"                   # 엔진별 심층 모델(Opus high · Sol xhigh · Neon high) 설정
ADVANCED_MODELS = "advanced_models"           # 엔진별 고급 모델(Fable · Astra · Carbon) 설정
ENGINE_COOLDOWNS = "engine_cooldowns"         # 쿼터/레이트리밋 소진 엔진 임시 쿨다운 맵
AGY_CATALOG = "agy_catalog"                   # agy 에 물어 둔 모델 목록 · 기본값(engines.agy_catalog) — 설정이 아니라 캐시


def review_defaults_from_config(cfg=None) -> dict:
    """옛 config 의 자동 리뷰 엔진 · 모델 · effort. 검증은 engines.normalize_defaults 가 한다."""
    cfg = config.CFG if cfg is None else cfg
    return {
        "engine": cfg.get("default_review_engine") or "claude",
        "claude": {"model": cfg.get("claude_model") or "", "effort": cfg.get("claude_effort") or ""},
        "codex": {"model": cfg.get("codex_model") or "", "effort": cfg.get("codex_effort") or ""},
        "agy": {"model": cfg.get("agy_model") or "", "effort": cfg.get("agy_effort") or ""},
    }


def _migrate_review_defaults_from_config(c):
    """자동 리뷰 기본값(엔진 · 모델 · effort)을 config 에서 **한 번만** 옮긴다.

    이제 대시보드 ⚙ 설정이 유일한 출처다. 옮긴 값은 지금까지 돌던 그대로라서 업데이트만으로
    리뷰 모델이 바뀌지 않는다. 이후 config 를 고쳐도 리뷰는 읽지 않는다."""
    if get_meta(c, REVIEW_DEFAULTS):
        return
    data = review_defaults_from_config()
    set_meta(c, REVIEW_DEFAULTS, json.dumps(data, ensure_ascii=False))
    log_event(c, "review_defaults_migrated", detail=data)


RECAP_SETTINGS = "recap_settings"


def recap_settings_from_config(cfg=None) -> dict:
    """옛 config 의 세션 요약 설정(recap_enabled · recap_model · recap_effort).
    빈 모델은 'latest'(codex 모델 목록 1순위 — engines.LATEST, 순환 import 라 글자로 둔다),
    빈 effort 는 high — config 시절의 기본값 그대로. 검증은 recap.normalize_settings 가 한다."""
    cfg = config.CFG if cfg is None else cfg
    return {
        "enabled": bool(cfg.get("recap_enabled", False)),
        "model": str(cfg.get("recap_model") or "").strip() or "latest",
        "effort": str(cfg.get("recap_effort") or "").strip() or "high",
    }


def _migrate_recap_settings_from_config(c):
    """세션 요약 켜기 · 모델 · effort 를 config 에서 **한 번만** 옮긴다.

    이제 대시보드 🗂 세션 요약의 ⚙ 설정이 유일한 출처다. config 에 recap_enabled: true 를 적어 둔
    인스턴스가 업데이트 순간 조용히 꺼지지 않게 옮기고, 이후 config 를 고쳐도 읽지 않는다."""
    if get_meta(c, RECAP_SETTINGS):
        return
    data = recap_settings_from_config()
    set_meta(c, RECAP_SETTINGS, json.dumps(data, ensure_ascii=False))
    log_event(c, "recap_settings_migrated", detail=data)


def _fp_without_line(fp: str):
    """옛 지문 repo#pr:file:line:rule → repo#pr:file:rule. 이미 새 형식이면 None.

    파일 경로에는 ':' 이 없으므로, rule 을 떼어낸 나머지에 ':' 이 남아 있으면
    그게 줄 번호다.
    """
    head, hash_, tail = fp.partition("#")
    if not hash_ or ":" not in tail:
        return None
    pr, _, rest = tail.partition(":")
    body, sep, rule = rest.rpartition(":")
    if not sep or ":" not in body:
        return None
    return f"{head}#{pr}:{body.rsplit(':', 1)[0]}:{rule}"


def _drop_line_from_fps(c):
    """지문에서 줄 번호를 뺀다 — 안 하면 기존 지적 전부가 새 지문이 되어 한 번씩
    중복 게시된다. 충돌(같은 file+rule 이 여러 줄에 흩어져 있던 경우)은 최근에
    갱신된 행만 남긴다 — 그게 합쳐져야 할 같은 문제다."""
    rows = c.execute("SELECT id, fp, repo, pr_number, updated_at FROM findings").fetchall()
    plan = {}
    for r in rows:
        new = _fp_without_line(r["fp"])
        if new:
            plan.setdefault((r["repo"], r["pr_number"], new), []).append(r)
    merged = 0
    for (_repo, _pr, new), group in plan.items():
        keep = max(group, key=lambda r: r["updated_at"] or 0)
        for r in group:
            if r["id"] != keep["id"]:
                c.execute("DELETE FROM findings WHERE id=?", (r["id"],))
                merged += 1
        existing = c.execute(
            "SELECT id FROM findings WHERE repo=? AND pr_number=? AND fp=? AND id!=?",
            (_repo, _pr, new, keep["id"])).fetchone()
        if existing:  # 이미 새 형식 행이 있으면 옛 행을 버린다
            c.execute("DELETE FROM findings WHERE id=?", (keep["id"],))
            merged += 1
            continue
        c.execute("UPDATE findings SET fp=? WHERE id=?", (new, keep["id"]))
    if plan:
        log_event(c, "fp_line_migration",
                  detail={"rewritten": len(plan), "merged": merged})


def get_meta(c, k: str, default=None):
    row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_meta(c, k: str, v: str):
    c.execute("INSERT INTO meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


# ---- author prefs -----------------------------------------------------------
def auto_review_settings(c) -> dict:
    """{login: bool} — 토글을 한 번이라도 누른(또는 config 에서 옮겨 온) 작성자."""
    return {r["login"]: bool(r["auto_review"])
            for r in c.execute("SELECT login, auto_review FROM author_prefs")}


def get_auto_review(c, login: str) -> bool:
    """토글 값. 누른 적 없으면 OFF."""
    row = c.execute("SELECT auto_review FROM author_prefs WHERE login=?", (login,)).fetchone()
    return bool(row and row["auto_review"])


def set_auto_review(c, login: str, enabled: bool):
    c.execute(
        "INSERT INTO author_prefs(login, auto_review, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(login) DO UPDATE SET auto_review=excluded.auto_review,"
        " updated_at=excluded.updated_at",
        (login, 1 if enabled else 0, now()))


def log_event(c, type_: str, key: str = None, detail=None):
    c.execute(
        "INSERT INTO events(ts, key, type, detail) VALUES (?,?,?,?)",
        (now(), key, type_, json.dumps(detail, ensure_ascii=False) if detail is not None else None),
    )


# ---- inbox ----------------------------------------------------------------
def enqueue_inbox(c, delivery_id: str, event_type: str, raw: str) -> bool:
    """Returns False if this delivery_id was already seen (dedupe)."""
    try:
        c.execute(
            "INSERT INTO inbox(delivery_id, event_type, raw, received_at) VALUES (?,?,?,?)",
            (delivery_id, event_type, raw, now()),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def pending_inbox(c):
    return c.execute(
        "SELECT * FROM inbox WHERE processed=0 ORDER BY id ASC"
    ).fetchall()


def mark_inbox_done(c, inbox_id: int):
    c.execute("UPDATE inbox SET processed=1 WHERE id=?", (inbox_id,))


# ---- cards ----------------------------------------------------------------
def get_card(c, key: str):
    return c.execute("SELECT * FROM cards WHERE key=?", (key,)).fetchone()


def upsert_card(c, key, kind, repo, pr_number, status, head_sha=None,
                base_sha=None, blocked=0, assignee=None, payload=None):
    existing = get_card(c, key)
    pj = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    if existing:
        c.execute(
            """UPDATE cards SET head_sha=COALESCE(?,head_sha),
               base_sha=COALESCE(?,base_sha), updated_at=? WHERE key=?""",
            (head_sha, base_sha, now(), key),
        )
        return existing["id"]
    c.execute(
        """INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,
           blocked,assignee,payload,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, kind, repo, pr_number, head_sha, base_sha, status,
         blocked, assignee, pj, now(), now()),
    )
    return c.execute("SELECT id FROM cards WHERE key=?", (key,)).fetchone()["id"]


def set_status(c, card_id: int, status: str, blocked=None, assignee=None):
    if blocked is None and assignee is None:
        c.execute("UPDATE cards SET status=?, updated_at=? WHERE id=?", (status, now(), card_id))
    else:
        c.execute(
            "UPDATE cards SET status=?, blocked=COALESCE(?,blocked), assignee=COALESCE(?,assignee), updated_at=? WHERE id=?",
            (status, blocked, assignee, now(), card_id),
        )


def set_status_if_active(c, card_id: int, status: str) -> bool:
    """Transition a card only if it has not been concurrently archived or completed
    (e.g. Fast Loop monitor superseded a stale head or operator stopped the review)."""
    cur = c.execute(
        "UPDATE cards SET status=?, updated_at=? WHERE id=? AND status NOT IN ('archived', 'done')",
        (status, now(), card_id),
    )
    return cur.rowcount > 0


def gate(c, card, to_status: str, blocked=None, event: str = None, detail=None) -> bool:
    """사람 게이트 전이 — 현재 상태를 조건에 넣어 한 번에 바꾼다(CAS).

    읽고→검사하고→쓰는 세 단계로 하면 대시보드가 ThreadingHTTPServer 이고
    connect() 가 autocommit(아래 connect 참고)이라, 같은 카드에 대한 두 요청이
    둘 다 검사를 통과해 게이트가 두 번 열린다(중복 클릭·낡은 탭). UPDATE 의 WHERE
    에 status 를 넣으면 두 번째는 rowcount 0 이 되어 막힌다.

    막혔으면 gate_stale 을 남긴다 — 사람이 눌렀는데 아무 일도 없는 것이 최악이다."""
    cur = card["status"]
    if blocked is None:
        cur_row = c.execute(
            "UPDATE cards SET status=?, updated_at=? WHERE id=? AND status=?",
            (to_status, now(), card["id"], cur))
    else:
        cur_row = c.execute(
            "UPDATE cards SET status=?, blocked=?, updated_at=? WHERE id=? AND status=?",
            (to_status, blocked, now(), card["id"], cur))
    if cur_row.rowcount != 1:
        actual = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
        log_event(c, "gate_stale", card["key"],
                  {"to": to_status, "expected": cur,
                   "actual": actual["status"] if actual else None})
        return False
    if event:
        log_event(c, event, card["key"], detail)
    return True


def set_engine(c, card_id: int, engine: str):
    """엔진을 바꾸면 전에 찍어 둔 모델은 그 엔진 것이라 지운다 — 리뷰를 시작할 때 다시 찍힌다."""
    c.execute("UPDATE cards SET engine=?, model=NULL, effort=NULL, updated_at=? WHERE id=?",
              (engine, now(), card_id))


def set_run_opts(c, card_id: int, model: str, effort: str):
    """이 카드의 리뷰 · 검증이 쓰는 모델 · effort."""
    c.execute("UPDATE cards SET model=?, effort=? WHERE id=?", (model or "", effort or "", card_id))


def cards_in(c, statuses, kind=None):
    """Cards sitting in the given lanes, oldest-touched first.

    이 함수는 status만 본다. 그래서 새 kind가 기존 상태 이름을 하나라도 재사용하면
    그 카드가 남의 스테이지(예: reviewer.process)로 조용히 들어간다. 호출부가 자기
    kind를 넘겨 거르는 것이 유일한 구조적 방어이므로 스테이지 호출은 kind를 명시한다.
    """
    q = ",".join("?" * len(statuses))
    if kind is None:
        return c.execute(
            f"SELECT * FROM cards WHERE status IN ({q}) ORDER BY updated_at ASC", statuses
        ).fetchall()
    return c.execute(
        f"SELECT * FROM cards WHERE status IN ({q}) AND kind=? ORDER BY updated_at ASC",
        (*statuses, kind),
    ).fetchall()


def merge_payload(c, card_id: int, patch: dict) -> dict:
    """payload(JSON)에 키를 병합한다.

    한 카드의 payload를 poller(제목·라벨)·대시보드(추가 지시)·워커(스레드 id)가 각각
    다른 키로 쓴다. 통째로 덮으면 서로의 값을 지우므로 항상 병합한다."""
    row = c.execute("SELECT payload FROM cards WHERE id=?", (card_id,)).fetchone()
    try:
        cur = json.loads(row["payload"]) if row and row["payload"] else {}
    except (TypeError, ValueError):
        cur = {}
    cur.update(patch)
    c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
              (json.dumps(cur, ensure_ascii=False), now(), card_id))
    return cur


# ---- seen heads (ADR-003 onboarding backfill skip) ------------------------
def is_seen_head(c, repo, pr, head) -> bool:
    return c.execute(
        "SELECT 1 FROM seen_heads WHERE repo=? AND pr_number=? AND head_sha=?",
        (repo, pr, head),
    ).fetchone() is not None


def mark_seen_head(c, repo, pr, head):
    c.execute(
        "INSERT OR IGNORE INTO seen_heads(repo,pr_number,head_sha,seen_at) VALUES (?,?,?,?)",
        (repo, pr, head, now()),
    )


# ---- findings -------------------------------------------------------------
def upsert_finding(c, card_id, repo, pr, head, fp, title, body, file, line,
                   severity, confidence, status, blocking_level=None):
    try:
        c.execute(
            """INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,
               file,line,severity,confidence,blocking_level,status,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (card_id, repo, pr, head, fp, title, body, file, str(line),
             severity, confidence, blocking_level, status, now(), now()),
        )
        return True
    except sqlite3.IntegrityError:
        return False  # already known (dedupe by repo/pr/fp)


def findings_for_card(c, card_id, status=None):
    if status:
        return c.execute(
            "SELECT * FROM findings WHERE card_id=? AND status=?", (card_id, status)
        ).fetchall()
    return c.execute("SELECT * FROM findings WHERE card_id=?", (card_id,)).fetchall()


def recoverable_pending_findings(c, card):
    """Unverified findings must follow the PR to its next verification attempt."""
    return c.execute(
        """SELECT f.* FROM findings f JOIN cards source ON source.id=f.card_id
           WHERE f.repo=? AND f.pr_number=? AND f.status='pending_verify'
             AND (f.card_id=? OR source.status NOT IN ('intake','reviewing','verifying','commenting'))""",
        (card["repo"], card["pr_number"], card["id"]),
    ).fetchall()


def postable_findings_for_card(c, card_id):
    """Findings on this card the author still needs to see.

    'unresolved' belongs here next to 'confirmed': the reviewer reattaches a
    prior unresolved finding as 'confirmed' to force a reminder, and the
    commenter's own closure re-check can downgrade it back to 'unresolved'
    moments later.  Selecting 'confirmed' alone dropped that reminder silently.
    """
    return c.execute(
        """SELECT * FROM findings WHERE card_id=?
           AND status IN ('confirmed','unresolved') ORDER BY id""",
        (card_id,),
    ).fetchall()


def prior_open_findings(c, repo, pr, exclude_card_id):
    """Earlier findings that need closure at a new head.

    Dismissed/deferred findings are retained here only so new code can reopen
    them; they are never returned by unresolved_findings for re-commenting.
    """
    return c.execute(
        """SELECT * FROM findings WHERE repo=? AND pr_number=? AND card_id!=?
           AND status IN ('posted','confirmed','unresolved','dismissed','deferred',
                          'dismiss_pending','defer_pending')""",
        (repo, pr, exclude_card_id),
    ).fetchall()


def closure_counts(c, repo, pr):
    rows = c.execute(
        """SELECT status, COUNT(*) n FROM findings
           WHERE repo=? AND pr_number=?
             AND status IN ('resolved','dismissed','deferred','unresolved',
                            'dismiss_pending','defer_pending')
           GROUP BY status""",
        (repo, pr),
    ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def unresolved_findings_count(c, repo, pr) -> int:
    row = c.execute(
        "SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=? AND status='unresolved'",
        (repo, pr),
    ).fetchone()
    return int(row["n"] if row else 0)


OPEN_STATUSES = ("posted", "confirmed", "unresolved", "pending_verify",
                 "dismiss_pending", "defer_pending")


def open_findings_count(c, repo, pr) -> int:
    """이 PR 에 아직 닫히지 않은 지적 수 — LGTM 차단 기준(레거시 호환)."""
    row = c.execute(
        "SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=? "
        f"AND status IN ({','.join('?' * len(OPEN_STATUSES))})",
        (repo, pr, *OPEN_STATUSES),
    ).fetchone()
    return int(row["n"] if row else 0)


# 차단 등급 판정의 단일 SQL 표현. Python 쪽(_is_blocking_row·_finding_blocking_level)은
# NULL 과 구형 빈 문자열('')을 모두 차단으로 본다. COALESCE 만 쓰면 ''를 놓치므로 NULLIF 로 맞춘다.
BLOCKING_SQL = "COALESCE(NULLIF(blocking_level, ''), 'blocking') = 'blocking'"
# 열린(아직 닫히지 않은) 게시·확정 상태 — 차단 집계 대상.
OPEN_POSTED_STATUSES = ("posted", "confirmed", "unresolved")
# comment_id 가 '내가 GitHub 에 실제로 올린 댓글' 의 증거가 아닌 값들.
#  - exists: 남(다른 리뷰어·인스턴스)의 같은 마커가 이미 있어 받아만 둔 지적(foreign 소유)
#  - DRYRUN / SILENT: 정책상 게시하지 않은 기록
#  - SUPERSEDED: head 이동·PR 종료로 게시 전에 폐기된 후보
NON_POST_COMMENT_IDS = ("exists", "DRYRUN", "SILENT", "SUPERSEDED")
MY_POST_SQL = (
    "TRIM(COALESCE(comment_id, ''), ' ' || char(9) || char(10) || char(13)) "
    "NOT IN ('', 'exists', 'DRYRUN', 'SILENT', 'SUPERSEDED')"
)


def is_my_post(comment_id) -> bool:
    """comment_id 가 내 인스턴스의 실제 게시(URL · 'posted' 폴백 · 'APPROVED' 승인 본문)인가."""
    cid = str(comment_id or "").strip()
    return bool(cid) and cid not in NON_POST_COMMENT_IDS


def open_my_blocking_findings(c, repo, pr):
    """M3: 내가 GitHub에 실제 게시한 열린 차단 지적(DRYRUN·SILENT·exists·*_pending 제외)."""
    return c.execute(
        f"""SELECT * FROM findings WHERE repo=? AND pr_number=?
            AND status IN ('posted','confirmed','unresolved')
            AND {BLOCKING_SQL}
            AND {MY_POST_SQL}
            ORDER BY id""",
        (repo, pr),
    ).fetchall()


def open_my_blocking_count(c, repo, pr) -> int:
    row = c.execute(
        f"""SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=?
            AND status IN ('posted','confirmed','unresolved')
            AND {BLOCKING_SQL}
            AND {MY_POST_SQL}""",
        (repo, pr),
    ).fetchone()
    return int(row["n"] if row else 0)


def open_my_posted_fps(c, repo, pr) -> set[str]:
    """M5: 내가 실제 게시한 열린/결정대기 지적 fp 집합(LLM 재출력 시 revalidate·슬롯 잠식 방지)."""
    rows = c.execute(
        f"""SELECT fp FROM findings WHERE repo=? AND pr_number=?
            AND status IN ('posted','confirmed','unresolved','dismiss_pending','defer_pending')
            AND {MY_POST_SQL}""",
        (repo, pr),
    ).fetchall()
    return {str(r["fp"]) for r in rows if r["fp"]}


def _has_reopened_from_resolved(body: str | None) -> bool:
    if not body:
        return False
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return False
    return isinstance(d, dict) and bool(d.get("reopened_from_resolved"))


def in_flight_pending_finding_ids(c, repo: str, pr: int, *, exclude_card_id: int | None = None) -> set[int]:
    """R3-1: Return all finding IDs referenced by any unsettled `pending_post` on this PR's review cards."""
    rows = c.execute(
        """SELECT id, payload FROM cards
           WHERE repo=? AND pr_number=? AND kind='review'
             AND payload LIKE '%pending_post%'""",
        (repo, pr),
    ).fetchall()
    out: set[int] = set()
    for row in rows:
        if exclude_card_id is not None and int(row["id"]) == int(exclude_card_id):
            continue
        try:
            meta = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, TypeError):
            continue
        pending = meta.get("pending_post") if isinstance(meta, dict) else None
        if not isinstance(pending, dict):
            continue
        for raw_id in (pending.get("ids") or []):
            try:
                out.add(int(raw_id))
            except (TypeError, ValueError):
                continue
    return out


def in_flight_pending_fps(c, repo: str, pr: int, *, exclude_card_id: int | None = None) -> set[str]:
    """R4-2: Return fps of findings referenced by unsettled `pending_post` on this PR's review cards."""
    ids = in_flight_pending_finding_ids(c, repo, pr, exclude_card_id=exclude_card_id)
    if not ids:
        return set()
    ph = ",".join("?" * len(ids))
    rows = c.execute(
        f"SELECT fp FROM findings WHERE id IN ({ph}) AND repo=? AND pr_number=?",
        (*sorted(ids), repo, pr),
    ).fetchall()
    return {str(r["fp"]) for r in rows if r["fp"]}


def in_flight_blocking_count(c, repo: str, pr: int, *, exclude_card_id: int | None = None) -> int:
    """R3-4 + R4-2: Count distinct blocking finding IDs reserved in unsettled `pending_post` across cards on this PR
    that are not yet counted in `open_my_blocking_findings` (prevents cross-card U ceiling races)."""
    rows = c.execute(
        """SELECT id, payload FROM cards
           WHERE repo=? AND pr_number=? AND kind='review'
             AND payload LIKE '%pending_post%'""",
        (repo, pr),
    ).fetchall()
    candidate_ids: set[int] = set()
    for row in rows:
        if exclude_card_id is not None and int(row["id"]) == int(exclude_card_id):
            continue
        try:
            meta = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, TypeError):
            continue
        pending = meta.get("pending_post") if isinstance(meta, dict) else None
        if not isinstance(pending, dict):
            continue
        raw_list = pending.get("blocking_ids")
        if raw_list is None:
            raw_list = pending.get("ids") or []
        for raw_id in raw_list:
            try:
                candidate_ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue
    if not candidate_ids:
        return 0
    ph = ",".join("?" * len(candidate_ids))
    r = c.execute(
        f"""SELECT COUNT(*) FROM findings
            WHERE id IN ({ph}) AND repo=? AND pr_number=?
              AND {BLOCKING_SQL}
              AND status NOT IN ('resolved','dismissed','deferred','superseded')
              AND NOT {MY_POST_SQL}""",
        (*sorted(candidate_ids), repo, pr),
    ).fetchone()
    return int(r[0]) if r else 0


def heal_polluted_dryrun_findings(c, repo: str, pr: int) -> set[str]:
    """F3 + R3-7: 과거 실제 게시 성공/복구 이벤트에 기록된 fp가 DRYRUN/SILENT로 오염돼 있으면
    supersede 전에 원 댓글 URL로 멱등 복구하고, URL이 비어 모호한 성공 이력의 정규화 fp 집합을 반환한다.

    - events는 `JOIN cards`로 repo/pr_number/kind를 정확히 동등 비교한다(LIKE 밑줄 와일드카드 금지).
    - 구형 줄 번호 포함 fp도 `_fp_without_line`으로 정규화해 매칭한다.
    - URL이 없는 성공 이벤트의 fp는 폐기를 보류할 수 있도록 반환 집합에 담는다.
    - R3-7: `reopened_from_resolved` 표시가 있는 재발 미게시 행에는 이전 카드의 과거 게시 URL을
      적용하지 않고, 동일 `card_id`의 게시 성공/복구 이벤트만 매칭한다.
    """
    polluted = c.execute(
        """SELECT id, card_id, fp, status, comment_id, body FROM findings
           WHERE repo=? AND pr_number=?
             AND status IN ('posted','confirmed','unresolved')
             AND comment_id IN ('DRYRUN','SILENT')""",
        (repo, pr),
    ).fetchall()
    if not polluted:
        return set()
    evs = c.execute(
        """SELECT c.id AS card_id, e.detail FROM events e
           JOIN cards c ON c.key = e.key
           WHERE c.repo=? AND c.pr_number=? AND c.kind='review'
             AND e.type IN ('comment_posted','comment_dryrun_published','comment_post_recovered')
           ORDER BY e.id ASC""",
        (repo, pr),
    ).fetchall()
    fp_to_url: dict[str, str] = {}
    ambiguous_fps: set[str] = set()
    card_fp_to_url: dict[tuple[int, str], str] = {}
    card_ambiguous_fps: set[tuple[int, str]] = set()
    for ev in evs:
        if not ev["detail"]:
            continue
        try:
            det = json.loads(ev["detail"])
        except (ValueError, TypeError):
            continue
        if not isinstance(det, dict):
            continue
        ev_cid = int(ev["card_id"])
        url = str(det.get("url") or "").strip()
        valid_url = url.startswith("http://") or url.startswith("https://")
        for raw_fp in (det.get("fps") or []):
            if not raw_fp:
                continue
            s_fp = str(raw_fp)
            norm_fp = _fp_without_line(s_fp) or s_fp
            if valid_url:
                fp_to_url.setdefault(norm_fp, url)
                fp_to_url.setdefault(s_fp, url)
                card_fp_to_url.setdefault((ev_cid, norm_fp), url)
                card_fp_to_url.setdefault((ev_cid, s_fp), url)
            else:
                ambiguous_fps.add(norm_fp)
                ambiguous_fps.add(s_fp)
                card_ambiguous_fps.add((ev_cid, norm_fp))
                card_ambiguous_fps.add((ev_cid, s_fp))
    ts = now()
    hold_fps: set[str] = set()
    for row in polluted:
        rfp = str(row["fp"])
        norm_rfp = _fp_without_line(rfp) or rfp
        rcid = int(row["card_id"])
        if _has_reopened_from_resolved(row["body"]):
            orig_url = card_fp_to_url.get((rcid, rfp)) or card_fp_to_url.get((rcid, norm_rfp))
            is_ambig = (rcid, rfp) in card_ambiguous_fps or (rcid, norm_rfp) in card_ambiguous_fps
        else:
            orig_url = fp_to_url.get(rfp) or fp_to_url.get(norm_rfp)
            is_ambig = rfp in ambiguous_fps or norm_rfp in ambiguous_fps
        if orig_url:
            c.execute(
                """UPDATE findings SET comment_id=?, updated_at=?
                   WHERE id=? AND status=? AND comment_id=?""",
                (orig_url, ts, row["id"], row["status"], row["comment_id"]),
            )
        elif is_ambig:
            hold_fps.add(rfp)
    return hold_fps


def clear_doc_reminders(c, repo: str, pr: int, *, exclude_card_id: int | None = None) -> int:
    """F1: 지정 PR의 리뷰 카드들에서 게시 대기/계획 중인 doc 리마인드 토큰을 무효화한다."""
    rows = c.execute(
        """SELECT id, payload FROM cards
           WHERE repo=? AND pr_number=? AND kind='review'
             AND (payload LIKE '%doc_reminder%')""",
        (repo, pr),
    ).fetchall()
    cleared = 0
    ts = now()
    for row in rows:
        if exclude_card_id is not None and int(row["id"]) == int(exclude_card_id):
            continue
        try:
            cur = json.loads(row["payload"]) if row["payload"] else {}
        except (ValueError, TypeError):
            continue
        if not isinstance(cur, dict):
            continue
        changed = False
        for k in ("doc_reminder", "doc_reminder_plan", "doc_reminder_ready"):
            if k in cur:
                cur.pop(k, None)
                changed = True
        if changed:
            c.execute("UPDATE cards SET payload=?, updated_at=? WHERE id=?",
                      (json.dumps(cur, ensure_ascii=False), ts, row["id"]))
            cleared += 1
    return cleared


def supersede_stale_dryrun_findings(c, repo, pr, current_head: str) -> int:
    """M12 + F3 + R3-1: 새 head 리뷰 진입 시 오염 행을 먼저 복구한 뒤(모호 성공 흔적·전송 중 행 보류)
    이전 head의 미게시 DRYRUN 행만 superseded로 정리한다.
    """
    if not current_head:
        return 0
    hold_fps = heal_polluted_dryrun_findings(c, repo, pr)
    pending_ids = in_flight_pending_finding_ids(c, repo, pr)
    clauses = [
        "repo=?", "pr_number=?", "COALESCE(head_sha, '') != ?", PUBLISHABLE_DRYRUN_SQL,
    ]
    params: list = [now(), repo, pr, current_head]
    if hold_fps:
        ph = ",".join("?" * len(hold_fps))
        clauses.append(f"fp NOT IN ({ph})")
        params.extend(sorted(hold_fps))
    if pending_ids:
        ph = ",".join("?" * len(pending_ids))
        clauses.append(f"id NOT IN ({ph})")
        params.extend(sorted(pending_ids))
    return c.execute(
        f"UPDATE findings SET status='superseded', updated_at=? WHERE {' AND '.join(clauses)}",
        tuple(params),
    ).rowcount


def get_last_published_head(c, repo: str, pr: int) -> str:
    """M9 + F6: 이 PR에서 마지막으로 실제 댓글 게시가 완료된 head_sha.

    `pr_review_state.last_published_head`가 비어 있는 구형 PR은 `cards` 동등 비교 조인
    (`c.repo=? AND c.pr_number=? AND c.kind='review'`)으로 실제 게시 성공/복구 이벤트의
    카드 head_sha만 1회 이관한다(SQL LIKE 와일드카드 금지, 가변 findings.head_sha 금지).
    """
    row = c.execute(
        "SELECT last_published_head FROM pr_review_state WHERE repo=? AND pr_number=?",
        (repo, pr),
    ).fetchone()
    if row and row["last_published_head"]:
        return str(row["last_published_head"])
    ev = c.execute(
        """SELECT c.head_sha FROM events e
           JOIN cards c ON c.key = e.key
           WHERE c.repo=? AND c.pr_number=? AND c.kind='review'
             AND e.type IN ('comment_posted','comment_dryrun_published','comment_post_recovered')
             AND COALESCE(c.head_sha, '') != ''
           ORDER BY e.id DESC LIMIT 1""",
        (repo, pr),
    ).fetchone()
    if ev and ev["head_sha"]:
        migrated = str(ev["head_sha"])
        set_last_published_head(c, repo, pr, migrated)
        return migrated
    return ""


def set_last_published_head(c, repo: str, pr: int, head_sha: str, *, card_id: int | None = None):
    """M9 + R4-4: 실제 댓글 게시 완료 시 PR 단위의 last_published_head를 기록한다.

    `card_id`가 주어지면 더 최신 카드(id > card_id)의 게시가 이미 확정된 경우 과거 카드의 지연
    복구로 `last_published_head`를 되감지 않는다.
    """
    if not head_sha:
        return
    if card_id is not None:
        cur_row = c.execute(
            "SELECT last_published_head FROM pr_review_state WHERE repo=? AND pr_number=?",
            (repo, pr),
        ).fetchone()
        cur_head = str(cur_row["last_published_head"] or "") if cur_row else ""
        if cur_head and cur_head != head_sha:
            newer_pub = c.execute(
                """SELECT 1 FROM cards c
                   LEFT JOIN events e ON e.key = c.key
                     AND e.type IN ('comment_posted','comment_dryrun_published','comment_post_recovered')
                   WHERE c.repo=? AND c.pr_number=? AND c.kind='review' AND c.id>?
                     AND (c.head_sha=? OR e.id IS NOT NULL)
                   LIMIT 1""",
                (repo, pr, int(card_id), cur_head),
            ).fetchone()
            if newer_pub is not None:
                return
    ts = now()
    c.execute(
        """INSERT INTO pr_review_state(repo, pr_number, last_published_head, updated_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(repo, pr_number) DO UPDATE SET
             last_published_head = excluded.last_published_head,
             updated_at = excluded.updated_at""",
        (repo, pr, head_sha, ts),
    )


_SAVEPOINT_SEQ = [0]


@contextmanager
def immediate_tx(c):
    """짧은 쓰기 트랜잭션(BEGIN IMMEDIATE).

    호출자가 이미 트랜잭션 안이면 SAVEPOINT 로 격리한다(Astra S2): 내부 예외는 그 SAVEPOINT 까지만
    되돌린 뒤 다시 올리므로, 바깥이 예외를 잡고 commit 해도 내부의 반쪽 쓰기는 남지 않는다.
    """
    if c.in_transaction:
        _SAVEPOINT_SEQ[0] += 1
        sp = f"lookout_sp_{_SAVEPOINT_SEQ[0]}"
        c.execute(f"SAVEPOINT {sp}")
        try:
            yield
        except BaseException:
            c.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            c.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        else:
            c.execute(f"RELEASE SAVEPOINT {sp}")
        return
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    else:
        if c.in_transaction:
            c.execute("COMMIT")


def open_blocking_findings_count(c, repo, pr) -> int:
    """내 인스턴스가 소유한 열린 차단 지적 수(차단 등급 또는 라벨 없는 레거시 NULL/'').

    다른 리뷰어가 이미 올려 중복 억제한 항목(comment_id='exists')은 여기서 세지 않고
    open_foreign_blocking_findings_count 가 따로 센다 — 리마인드 대상은 아니지만
    LGTM 차단에서는 사라지면 안 된다(#1330 F128).
    """
    row = c.execute(
        "SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=? "
        "AND status IN ('posted','confirmed','unresolved') "
        f"AND {BLOCKING_SQL} "
        "AND COALESCE(comment_id, '') != 'exists'",
        (repo, pr),
    ).fetchone()
    return int(row["n"] if row else 0)


def open_foreign_blocking_findings(c, repo, pr):
    """다른 리뷰어가 먼저 올려 중복 억제한(comment_id='exists') 열린 차단 지적."""
    return c.execute(
        "SELECT * FROM findings WHERE repo=? AND pr_number=? "
        "AND status IN ('posted','confirmed','unresolved') "
        f"AND {BLOCKING_SQL} "
        "AND comment_id = 'exists' ORDER BY id",
        (repo, pr),
    ).fetchall()


def open_foreign_blocking_findings_count(c, repo, pr) -> int:
    row = c.execute(
        "SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=? "
        "AND status IN ('posted','confirmed','unresolved') "
        f"AND {BLOCKING_SQL} "
        "AND comment_id = 'exists'",
        (repo, pr),
    ).fetchone()
    return int(row["n"] if row else 0)


# 수동 DRYRUN 게시 가능 조건(Astra F5) — publish_dryrun·승인 경고 건수·게시 버튼이 같은 조건을 쓴다.
# 철회·수용(dismissed/deferred)·해결(resolved)·결정 대기(*_pending)·superseded 행은 다시 열지 않는다.
PUBLISHABLE_DRYRUN_SQL = "status IN ('posted','confirmed','unresolved') AND comment_id='DRYRUN'"


def publishable_dryrun_findings(c, card_id):
    return c.execute(
        f"SELECT * FROM findings WHERE card_id=? AND {PUBLISHABLE_DRYRUN_SQL} ORDER BY id",
        (card_id,),
    ).fetchall()


def dryrun_findings_for_card(c, card_id) -> int:
    """이 review 카드 소속으로 DRYRUN 기록만 남고 실제로 게시되지 않은(아직 게시 가능한) 지적 수."""
    row = c.execute(
        f"SELECT COUNT(*) n FROM findings WHERE card_id=? AND {PUBLISHABLE_DRYRUN_SQL}",
        (card_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


def pending_verify_count(c, repo, pr) -> int:
    row = c.execute(
        "SELECT COUNT(*) n FROM findings WHERE repo=? AND pr_number=? AND status='pending_verify'",
        (repo, pr),
    ).fetchone()
    return int(row["n"] if row else 0)


def pending_blocking_decision_findings(c, repo, pr):
    """작성자 결정(dismiss/defer) 수용을 기다리는 차단 지적 — 소유자(내 댓글·exists) 무관.

    exists 행도 closure·converge 가 *_pending 으로 바꿀 수 있다. 여기서 빼면 그 순간
    차단이 모든 게이트에서 증발한다(Astra M1). 한 행은 status 로 갈리므로
    foreign_blocking_open 과 이중 집계되지 않는다.
    """
    return c.execute(
        f"""SELECT * FROM findings WHERE repo=? AND pr_number=?
           AND status IN ('dismiss_pending','defer_pending')
           AND {BLOCKING_SQL}""",
        (repo, pr),
    ).fetchall()


def get_pr_review_state(c, repo: str, pr: int) -> dict | None:
    row = c.execute(
        "SELECT * FROM pr_review_state WHERE repo=? AND pr_number=?", (repo, pr)
    ).fetchone()
    if not row:
        return None
    out = dict(row)
    for col in ("last_file_diff_hashes", "reviewed_file_hashes", "waived_file_hashes", "relax_converge_files"):
        try:
            parsed = json.loads(out[col]) if out.get(col) else {}
            out[col] = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            out[col] = {}
    return out


def record_legacy_file_hashes(
    c,
    repo: str,
    pr: int,
    head: str,
    file_diff_hashes: dict[str, str],
    *,
    mark_reviewed: bool = True,
    reviewed_subset: dict[str, str] | None = None,
):
    """MF-1 + R2-SF-1: Persist per-file diff hashes for legacy/doc reviews without marking truncated files reviewed."""
    if not file_diff_hashes:
        return
    clean = {str(k): str(v) for k, v in file_diff_hashes.items() if k and v}
    if not clean:
        return
    ts = now()
    existing = get_pr_review_state(c, repo, pr)
    merged_reviewed = dict(existing.get("reviewed_file_hashes") or {}) if existing else {}
    rev_src = clean if reviewed_subset is None else {str(k): str(v) for k, v in reviewed_subset.items() if k and v}
    if mark_reviewed and rev_src:
        merged_reviewed.update(rev_src)
    last_json = json.dumps(clean, sort_keys=True, ensure_ascii=False)
    rev_json = json.dumps(merged_reviewed, sort_keys=True, ensure_ascii=False)
    c.execute(
        """INSERT INTO pr_review_state(
             repo, pr_number, last_completed_head, last_file_diff_hashes,
             reviewed_file_hashes, updated_at
           ) VALUES(?, ?, ?, ?, ?, ?)
           ON CONFLICT(repo, pr_number) DO UPDATE SET
             last_completed_head=COALESCE(NULLIF(excluded.last_completed_head, ''), pr_review_state.last_completed_head),
             last_file_diff_hashes=excluded.last_file_diff_hashes,
             reviewed_file_hashes=CASE WHEN ? THEN excluded.reviewed_file_hashes
                                       ELSE COALESCE(pr_review_state.reviewed_file_hashes, excluded.reviewed_file_hashes) END,
             updated_at=excluded.updated_at""",
        (repo, pr, head or "", last_json, rev_json, ts, 1 if (mark_reviewed and rev_src) else 0),
    )


def normalize_review_file_hashes(c, repo, pr, current_hashes, legacy_aliases):
    """Upgrade matching legacy coverage and decisions without changing their meaning."""
    if not legacy_aliases:
        return
    from . import prdiff

    row = c.execute(
        "SELECT reviewed_file_hashes, waived_file_hashes FROM pr_review_state WHERE repo=? AND pr_number=?",
        (repo, pr),
    ).fetchone()
    if row:
        for col in ("reviewed_file_hashes", "waived_file_hashes"):
            raw = row[col]
            try:
                stored = json.loads(raw or "{}")
            except ValueError:
                continue
            if not isinstance(stored, dict):
                continue
            normalized = prdiff.normalize_stored_file_hashes(stored, current_hashes, legacy_aliases)
            if normalized != stored:
                c.execute(
                    f"UPDATE pr_review_state SET {col}=? WHERE repo=? AND pr_number=? AND {col} IS ?",
                    (json.dumps(normalized, sort_keys=True, ensure_ascii=False), repo, pr, raw),
                )

    decisions = c.execute(
        "SELECT id, file, decision_file_hash FROM findings "
        "WHERE repo=? AND pr_number=? AND decision_file_hash IS NOT NULL",
        (repo, pr),
    ).fetchall()
    for decision in decisions:
        stored = decision["decision_file_hash"]
        path = legacy_aliases.get((decision["file"], stored))
        if path and current_hashes[path] != stored:
            c.execute("UPDATE findings SET decision_file_hash=? WHERE id=? AND decision_file_hash=?",
                      (current_hashes[path], decision["id"], stored))


def set_partial_review_override(
    c,
    repo: str,
    pr: int,
    overridden: bool = True,
    head_sha: str | None = None,
    waived_hashes: dict[str, str] | None = None,
):
    ts = now()
    head_val = (head_sha or "") if overridden else ""
    existing = get_pr_review_state(c, repo, pr)
    merged_waived = dict(existing["waived_file_hashes"]) if (existing and overridden) else {}
    if overridden and waived_hashes:
        merged_waived.update({str(k): str(v) for k, v in waived_hashes.items() if k and v})
    waived_json = json.dumps(merged_waived, sort_keys=True, ensure_ascii=False)
    c.execute(
        """INSERT INTO pr_review_state(
             repo, pr_number, partial_review_overridden, partial_review_overridden_head,
             waived_file_hashes, updated_at
           ) VALUES (?,?,?,?,?,?)
           ON CONFLICT(repo, pr_number) DO UPDATE SET
             partial_review_overridden=excluded.partial_review_overridden,
             partial_review_overridden_head=excluded.partial_review_overridden_head,
             waived_file_hashes=excluded.waived_file_hashes,
             updated_at=excluded.updated_at""",
        (repo, pr, 1 if overridden else 0, head_val, waived_json, ts),
    )


def set_sync_human_check_override(
    c, repo: str, pr: int, overridden: bool = True, head_sha: str | None = None
):
    ts = now()
    head_val = (head_sha or "") if overridden else ""
    c.execute(
        """INSERT INTO pr_review_state(
             repo, pr_number, sync_human_check_overridden_head, updated_at
           ) VALUES (?,?,?,?)
           ON CONFLICT(repo, pr_number) DO UPDATE SET
             sync_human_check_overridden_head=excluded.sync_human_check_overridden_head,
             updated_at=excluded.updated_at""",
        (repo, pr, head_val, ts),
    )


# canonical blocker 의 사람용 이름(승인 본문·CLI·댓글 보류 문구 공통).
BLOCKER_LABELS = {
    "open_blocking": "미해결 차단 지적",
    "foreign_blocking_open": "미해결 타 리뷰어 차단",
    "author_decision_pending": "작성자 결정 확인 대기",
    "pending_verify": "검증 대기",
    "stale_head": "PR head 이동",
    "partial_review": "부분 검토 미완료",
    "sync_human_check": "Sync 사람 확인 필요",
    "slot_failed": "AI 분석 실행 실패",
    "audit_invalid": "경로 감사 실패",
    "gate_source_unknown": "승인 근거 review 확인 불가(재 리뷰 필요)",
    "approve_body_held": "승인 본문 보류 상태",
}


def lgtm_blockers(c, card, *, stale_head: bool = False) -> list[str]:
    """Single canonical LGTM gate predicate shared by reviewer, verifier, commenter, and dashboard.

    Returns an empty list iff the PR card may transition to `lgtm`.
    """
    repo, pr = card["repo"], card["pr_number"]
    card_head = card["head_sha"] or ""
    try:
        meta = json.loads(card["payload"]) if card["payload"] else {}
        if not isinstance(meta, dict):
            meta = {}
    except ValueError:
        meta = {}

    zero_files_oversize = bool(
        meta.get("skip_new_exploration")
        and meta.get("oversize_files")
        and int(meta.get("included_files_count") or 0) == 0
    )
    st = None
    if meta.get("partial_review") or meta.get("sync_human_check") or zero_files_oversize:
        st = get_pr_review_state(c, repo, pr)

    blockers: list[str] = []
    if stale_head:
        blockers.append("stale_head")
    if meta.get("slot_failed"):
        blockers.append("slot_failed")
    if meta.get("pathway_audit_invalid"):
        blockers.append("audit_invalid")
    if (meta.get("partial_review") and config.CFG.get("partial_review_blocks_lgtm", True)) or zero_files_oversize:
        overridden = bool(st and st.get("partial_review_overridden"))
        ov_head = (st or {}).get("partial_review_overridden_head") or ""
        if not (overridden and (not ov_head or ov_head == card_head)):
            blockers.append("partial_review")
    if meta.get("sync_human_check"):
        sync_ov_head = (st or {}).get("sync_human_check_overridden_head") or ""
        if not (sync_ov_head and sync_ov_head == card_head):
            blockers.append("sync_human_check")
    if pending_verify_count(c, repo, pr) > 0:
        blockers.append("pending_verify")
    if open_blocking_findings_count(c, repo, pr) > 0:
        blockers.append("open_blocking")
    if open_foreign_blocking_findings_count(c, repo, pr) > 0:
        blockers.append("foreign_blocking_open")
    if pending_blocking_decision_findings(c, repo, pr):
        blockers.append("author_decision_pending")
    return blockers


def reserve_attempt(
    c,
    attempt_id: str,
    card_id: int | None,
    repo: str,
    pr: int,
    head_sha: str,
    *,
    tier: str = "",
    policy_version: int = 1,
    guidelines_hash: str = "",
) -> dict:
    """Idempotently reserve a review attempt identified by card key (attempt_id)."""
    existing = c.execute(
        "SELECT * FROM review_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if existing:
        return dict(existing)
    ts = now()
    c.execute(
        """INSERT INTO review_attempts(
             attempt_id, card_id, repo, pr_number, head_sha, tier,
             policy_version, guidelines_hash, status, created_at, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,'running',?,?)""",
        (attempt_id, card_id, repo, pr, head_sha, tier, policy_version, guidelines_hash, ts, ts),
    )
    row = c.execute(
        "SELECT * FROM review_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return dict(row)


def complete_attempt(
    c,
    attempt_id: str,
    *,
    file_diff_hashes: dict | None = None,
    included_file_hashes: dict | None = None,
    merge_coverage: bool = True,
    blocking_posted: bool = False,
    manifest_path: str = "",
    status: str = "completed",
) -> dict | None:
    """Mark an attempt completed/partial_failed and advance pr_review_state atomically when completed.

    `last_file_diff_hashes` always records the full PR snapshot seen at this head (used by
    roundtrip_count / F8 fallback / operator_dismiss), while `reviewed_file_hashes` accumulates
    ONLY files actually packed into completed non-skipped review turns (M-1 coverage invariant).
    """
    row = c.execute(
        "SELECT * FROM review_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if not row:
        return None
    ts = now()
    hashes_json = json.dumps(file_diff_hashes or {}, sort_keys=True, ensure_ascii=False)
    inc_hashes = included_file_hashes
    if inc_hashes is None and row["included_file_hashes"]:
        try:
            parsed_inc = json.loads(row["included_file_hashes"])
            inc_hashes = parsed_inc if isinstance(parsed_inc, dict) else None
        except ValueError:
            inc_hashes = None
    inc_json = json.dumps(inc_hashes or {}, sort_keys=True, ensure_ascii=False)
    c.execute(
        """UPDATE review_attempts
           SET status=?, file_diff_hashes=?, included_file_hashes=?, blocking_posted=?, manifest_path=?, updated_at=?
           WHERE attempt_id=?""",
        (status, hashes_json, inc_json, 1 if blocking_posted else 0, manifest_path, ts, attempt_id),
    )
    if status == "completed":
        existing_st = get_pr_review_state(c, row["repo"], row["pr_number"])
        merged_reviewed = dict(existing_st["reviewed_file_hashes"]) if existing_st else {}
        if merge_coverage and inc_hashes:
            merged_reviewed.update({str(k): str(v) for k, v in inc_hashes.items() if k and v})
        reviewed_json = json.dumps(merged_reviewed, sort_keys=True, ensure_ascii=False)
        c.execute(
            """INSERT INTO pr_review_state(
                 repo, pr_number, last_completed_attempt_id, last_completed_head,
                 last_file_diff_hashes, reviewed_file_hashes, updated_at
               ) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(repo, pr_number) DO UPDATE SET
                 last_completed_attempt_id=excluded.last_completed_attempt_id,
                 last_completed_head=excluded.last_completed_head,
                 last_file_diff_hashes=excluded.last_file_diff_hashes,
                 reviewed_file_hashes=excluded.reviewed_file_hashes,
                 updated_at=excluded.updated_at""",
            (row["repo"], row["pr_number"], attempt_id, row["head_sha"], hashes_json, reviewed_json, ts),
        )
    return dict(c.execute("SELECT * FROM review_attempts WHERE attempt_id=?", (attempt_id,)).fetchone())


def record_roundtrip_if_due(
    c,
    repo: str,
    pr: int,
    new_attempt_id: str,
    current_file_hashes: dict[str, str],
    *,
    legacy_hash_aliases=None,
) -> int:
    """Increment roundtrip_count once iff the previous completed attempt posted/reminded >=1 blocking
    finding AND the PR's file diff hashes actually changed. Idempotent per (repo, pr, base_attempt_id).
    """
    st = get_pr_review_state(c, repo, pr)
    if not st or not st.get("last_completed_attempt_id"):
        return 0
    base_id = st["last_completed_attempt_id"]
    if base_id == new_attempt_id:
        return int(st["roundtrip_count"])
    prev_attempt = c.execute(
        "SELECT blocking_posted, file_diff_hashes FROM review_attempts WHERE attempt_id=?",
        (base_id,),
    ).fetchone()
    if not prev_attempt or not prev_attempt["blocking_posted"]:
        return int(st["roundtrip_count"])
    try:
        prev_hashes = json.loads(prev_attempt["file_diff_hashes"] or "{}")
    except ValueError:
        prev_hashes = {}
    if legacy_hash_aliases and isinstance(prev_hashes, dict):
        from . import prdiff

        prev_hashes = prdiff.normalize_stored_file_hashes(
            prev_hashes, current_file_hashes, legacy_hash_aliases)
    if prev_hashes == (current_file_hashes or {}):
        return int(st["roundtrip_count"])
    ts = now()
    cur = c.execute(
        """INSERT OR IGNORE INTO pr_roundtrip_events(
             repo, pr_number, base_attempt_id, new_attempt_id, created_at
           ) VALUES (?,?,?,?,?)""",
        (repo, pr, base_id, new_attempt_id, ts),
    )
    if cur.rowcount > 0:
        c.execute(
            """UPDATE pr_review_state
               SET roundtrip_count = roundtrip_count + 1,
                   last_roundtrip_attempt_id = ?,
                   updated_at = ?
               WHERE repo=? AND pr_number=?""",
            (new_attempt_id, ts, repo, pr),
        )
    updated = get_pr_review_state(c, repo, pr)
    return int(updated["roundtrip_count"]) if updated else 0


def unresolved_findings(c, repo, pr):
    return c.execute(
        "SELECT * FROM findings WHERE repo=? AND pr_number=? AND status='unresolved'",
        (repo, pr),
    ).fetchall()


def pending_decision_findings(c, repo, pr):
    return c.execute(
        """SELECT * FROM findings WHERE repo=? AND pr_number=?
           AND status IN ('dismiss_pending','defer_pending')""",
        (repo, pr),
    ).fetchall()


def posted_findings_for_closure(c, repo, pr):
    """Findings with an actual GitHub comment marker (mine or foreign) that can have an author reply."""
    return c.execute(
        f"""SELECT * FROM findings WHERE repo=? AND pr_number=?
            AND ({MY_POST_SQL} OR comment_id='exists')
            AND status IN ('posted','confirmed','unresolved','dismissed','deferred',
                           'dismiss_pending','defer_pending')""",
        (repo, pr),
    ).fetchall()


def repeat_patch_history(c, repo: str, pr: int, *, exclude_head: str | None = "") -> list[dict]:
    """Return blocking history with evidence of posting by this instance."""
    exclude_head = exclude_head or ""
    rows = c.execute(
        """SELECT * FROM findings WHERE repo=? AND pr_number=?
           AND COALESCE(head_sha,'') != '' AND (? = '' OR head_sha != ?)
           AND status IN ('resolved','posted','confirmed','unresolved')
           AND COALESCE(blocking_level,'') IN ('','blocking')
           ORDER BY file, fp, id""",
        (repo, pr, exclude_head, exclude_head),
    )
    return [dict(row) for row in rows if is_my_post(row["comment_id"])]


def _is_relax_decision_row(row) -> bool:
    if not row:
        return False
    if (row["decision_kind"] or "") == "relax":
        return True
    ev = (row["decision_evidence"] or "").strip()
    return ev.startswith(("relax_request:", "self_relax:"))


def _has_reopened_after_relax(raw_body: str) -> bool:
    try:
        bd = json.loads(raw_body or "{}")
    except (ValueError, TypeError):
        return False
    return isinstance(bd, dict) and bool(bd.get("reopened_after_relax"))


def revalidate_finding(c, card_id, repo, pr, head, fp, title, body, file, line,
                       severity, confidence, blocking_level=None, current_file_hash=None):
    """Move a duplicate fingerprint into fresh verification unless same-head or relax-hash sticky."""
    row = c.execute(
        "SELECT * FROM findings WHERE repo=? AND pr_number=? AND fp=?",
        (repo, pr, fp),
    ).fetchone()
    if not row:
        return "missing"
    # R4-2: 다른 카드의 미정산 pending_post에 묶여 전송 중인 행은 새 재리뷰가 빼앗지 않는다.
    if int(row["id"]) in in_flight_pending_finding_ids(c, repo, pr, exclude_card_id=card_id):
        return "in_flight"
    def meaningful_body(raw):
        try:
            value = json.loads(raw or "{}")
            if isinstance(value, dict):
                return {
                    k: v for k, v in value.items()
                    if v not in (None, "", [], {})
                    and k not in (
                        "source_slots", "blocking_level",
                        "evidence_level", "unverified_assumptions", "exit_criteria",
                        "first_look", "demoted_from", "demote_category", "harm_class",
                        "demote_evidence", "demote_reason", "signal_score",
                        "rejected_reason", "suppressed_reason", "verify_reason",
                        "regression_risk", "refuted_callers", "related",
                        "reopened_from_resolved", "reopened_after_relax",
                    )
                }
            return value
        except (json.JSONDecodeError, AttributeError):
            return raw or ""

    # line 은 비교하지 않는다 — 지문에서 뺀 이유와 같다. 인용 구간은 실행마다
    # 흔들리는데(89-94→87-94→91-94 실측) 그걸 '내용이 바뀌었다' 로 읽으면 작성자
    # 결정이 통째로 지워진다. 위치는 표시용이라 아래에서 값만 갱신한다.
    same_payload = meaningful_body(row["body"]) == meaningful_body(body) and all(
        (row[key] or "") == (str(value) if value is not None else "")
        for key, value in {
            "title": title, "file": file,
            "severity": severity, "confidence": confidence,
        }.items()
    )
    is_relax_dismissed = row["status"] == "dismissed" and _is_relax_decision_row(row)
    # S2: 추정 완화 요청으로 수락한 후속 이관(deferred)도 같은 파일 diff 면 유지한다 —
    # 코드가 바뀌었을 때만(해시 변동) 재검증으로 다시 연다.
    is_relax_deferred = row["status"] == "deferred" and _is_relax_decision_row(row)
    relax_hash_sticky = bool(
        (is_relax_dismissed or is_relax_deferred)
        and current_file_hash
        and row["decision_file_hash"]
        and str(current_file_hash) == str(row["decision_file_hash"])
    )
    sticky = (
        relax_hash_sticky
        or (row["status"] in {"dismiss_pending", "defer_pending"} and same_payload)
        or (
            row["status"] in {"dismissed", "deferred"}
            and (not row["decision_head"] or row["decision_head"] == head)
            and same_payload
        )
    )
    if sticky:
        if (row["line"] or "") != (str(line) if line is not None else ""):
            c.execute("UPDATE findings SET line=? WHERE id=?", (line, row["id"]))
        return "sticky"
    previous = row["status"]
    # F10 + R4-7: 해결 후 재발한 미게시 행은 superseded·재리뷰를 여러 번 거쳐도
    # 실제 게시가 확정될 때까지 reopened_from_resolved 표식을 유지한다.
    preserve_reopen = (previous == "resolved") or (
        (not is_my_post(row["comment_id"])) and _has_reopened_from_resolved(row["body"])
    )
    # M9: 완화 수락 후 파일 코드가 바뀌어 재발한 경우 표식을 붙여 게시 본문·칩에 노출한다.
    reopen_after_relax = is_relax_dismissed or (
        (not is_my_post(row["comment_id"])) and _has_reopened_after_relax(row["body"])
    )
    clear_cid = preserve_reopen or reopen_after_relax
    stored_body = body
    if preserve_reopen or reopen_after_relax:
        try:
            bd = json.loads(body or "{}")
            if isinstance(bd, dict):
                if preserve_reopen:
                    bd["reopened_from_resolved"] = head
                if reopen_after_relax:
                    prior_ref = ""
                    if is_relax_dismissed:
                        prior_ref = str(row["decision_comment_id"] or row["decision_evidence"] or "relax")
                    else:
                        try:
                            old_bd = json.loads(row["body"] or "{}")
                            prior_ref = str(old_bd.get("reopened_after_relax") or "relax") if isinstance(old_bd, dict) else "relax"
                        except (ValueError, TypeError):
                            prior_ref = "relax"
                    bd["reopened_after_relax"] = prior_ref
                stored_body = json.dumps(bd, ensure_ascii=False)
        except (ValueError, TypeError):
            stored_body = body
    c.execute(
        f"""UPDATE findings SET card_id=?,head_sha=?,title=?,body=?,file=?,line=?,
             severity=?,confidence=?,blocking_level=COALESCE(?,blocking_level),
             {"comment_id=NULL," if clear_cid else ""}
             status='pending_verify',decision_head=NULL,
             decision_comment_id=NULL,decision_evidence=NULL,decision_follow_up=NULL,
             decision_file_hash=NULL,decision_kind=NULL,updated_at=?
           WHERE id=?""",
        (card_id, head, title, stored_body, file, str(line), severity, confidence,
         blocking_level, now(), row["id"]),
    )
    return previous


def reattach_finding(c, finding_id, card_id, status, head_sha=None):
    row = c.execute("SELECT repo, pr_number, body FROM findings WHERE id=?", (finding_id,)).fetchone()
    if row and int(finding_id) in in_flight_pending_finding_ids(
        c, row["repo"], row["pr_number"], exclude_card_id=card_id
    ):
        return False
    if head_sha:
        new_body = row["body"] if row else None
        if row and _has_reopened_from_resolved(row["body"]):
            try:
                bd = json.loads(row["body"] or "{}")
                if isinstance(bd, dict):
                    bd["reopened_from_resolved"] = head_sha
                    new_body = json.dumps(bd, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
        c.execute(
            "UPDATE findings SET card_id=?, status=?, head_sha=?, body=COALESCE(?, body), updated_at=? WHERE id=?",
            (card_id, status, head_sha, new_body, now(), finding_id),
        )
    else:
        c.execute("UPDATE findings SET card_id=?, status=?, updated_at=? WHERE id=?",
                  (card_id, status, now(), finding_id))
    return True


def set_finding_status(c, finding_id, status, comment_id=None):
    c.execute(
        "UPDATE findings SET status=?, comment_id=COALESCE(?,comment_id), updated_at=? WHERE id=?",
        (status, comment_id, now(), finding_id),
    )


def mark_finding_judged(c, finding_id, head, newest_reply):
    """closure 를 돌린 시점을 남긴다 — 다음 head 에서 '뭐가 바뀌었나' 의 기준점."""
    c.execute("UPDATE findings SET last_judged_head=?, last_seen_reply=? WHERE id=?",
              (head, newest_reply or "", finding_id))


def set_finding_decision(
    c, finding_id, status, head, comment_id, evidence, follow_up="",
    decision_file_hash=None, decision_kind=None,
):
    """Persist a decision; follow-up references belong to deferred decisions only."""
    c.execute(
        """UPDATE findings SET status=?,decision_head=?,decision_comment_id=?,
             decision_evidence=?,decision_follow_up=?,
             decision_file_hash=COALESCE(?, decision_file_hash),
             decision_kind=COALESCE(?, decision_kind),
             updated_at=? WHERE id=?""",
        (status, head, str(comment_id), evidence,
         follow_up if status in {"defer_pending", "deferred"} and follow_up else None,
         decision_file_hash, decision_kind, now(), finding_id),
    )


def clear_finding_decision(c, finding_id, status):
    c.execute(
        """UPDATE findings SET status=?,decision_head=NULL,decision_comment_id=NULL,
             decision_evidence=NULL,decision_follow_up=NULL,decision_file_hash=NULL,
             decision_kind=NULL,updated_at=? WHERE id=?""",
        (status, now(), finding_id),
    )


# ---- slack mentions -------------------------------------------------------
def insert_mention(c, event_id, channel_id, channel_name, user_id, user_name,
                   text, ts, permalink) -> bool:
    """Returns False if this event_id was already stored (dedupe)."""
    try:
        c.execute(
            """INSERT INTO mentions(event_id,channel_id,channel_name,user_id,
               user_name,text,ts,permalink,status,created_at)
               VALUES (?,?,?,?,?,?,?,?, 'unread', ?)""",
            (event_id, channel_id, channel_name, user_id, user_name, text, ts,
             permalink, now()),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def list_mentions(c, include_archived=False):
    if include_archived:
        return c.execute("SELECT * FROM mentions ORDER BY created_at DESC").fetchall()
    return c.execute(
        "SELECT * FROM mentions WHERE status!='archived' ORDER BY created_at DESC"
    ).fetchall()


def set_mention_status(c, mention_id: int, status: str):
    c.execute("UPDATE mentions SET status=? WHERE id=?", (status, mention_id))


def purge_old(c, days: int = 14) -> dict:
    """N일 지난 종료(archived) 카드 + 거기 묶인 findings/events 삭제.

    살아있는(non-archived) 카드의 데이터는 절대 건드리지 않음. findings/events를
    먼저 지우고(아직 카드 존재) 카드를 지운다. 카드가 이미 사라진 고아 이벤트도 정리.
    열린 지적(OPEN_STATUSES)은 카드가 archived 여도 남긴다 — 아래 주석 참고."""
    cutoff = now() - days * 86400
    sub = "(SELECT id FROM cards WHERE status='archived' AND updated_at < ?)"
    subk = "(SELECT key FROM cards WHERE status='archived' AND updated_at < ?)"
    # 열린 지적(OPEN_STATUSES)과, 아직 열려 있는 PR(root 미-archived)의 억제 이력
    # (dismissed/deferred/rejected)은 보존해 오탐·닫힌 지적이 14일 뒤 되살아나지 않게 한다.
    findings = c.execute(
        f"DELETE FROM findings WHERE card_id IN {sub} "
        f"AND status NOT IN ({','.join('?' * len(OPEN_STATUSES))}) "
        "AND NOT ("
        "  status IN ('dismissed','deferred','rejected') "
        "  AND EXISTS ("
        "    SELECT 1 FROM cards r WHERE r.repo=findings.repo "
        "      AND r.pr_number=findings.pr_number AND r.kind='root' AND r.status!='archived'"
        "  )"
        ")",
        (cutoff, *OPEN_STATUSES)).rowcount
    events = c.execute(f"DELETE FROM events WHERE key IN {subk}", (cutoff,)).rowcount
    cards = c.execute(
        "DELETE FROM cards WHERE status='archived' AND updated_at < ? "
        "AND id NOT IN (SELECT card_id FROM findings)", (cutoff,)
    ).rowcount
    events += c.execute(
        "DELETE FROM events WHERE ts < ? AND key IS NOT NULL "
        "AND key NOT IN (SELECT key FROM cards)", (cutoff,)
    ).rowcount
    return {"cards": cards, "findings": findings, "events": events}


def get_slack_name(c, sid: str):
    row = c.execute("SELECT name FROM slack_names WHERE id=?", (sid,)).fetchone()
    return row["name"] if row else None


def set_slack_name(c, sid: str, kind: str, name: str):
    c.execute(
        """INSERT INTO slack_names(id,kind,name,updated_at) VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind,
           updated_at=excluded.updated_at""",
        (sid, kind, name, now()),
    )
