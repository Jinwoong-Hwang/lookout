#!/usr/bin/env python3
"""Lookout review quality metrics. Keep evaluation data under the local .eval/ directory."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

HOME = os.path.dirname(os.path.abspath(__file__))
if HOME not in sys.path:
    sys.path.insert(0, HOME)

from src import eval_metrics  # noqa: E402


def _eval_root() -> Path:
    return Path(HOME) / ".eval"


def _default_live_db() -> str:
    local_db = os.path.join(HOME, "db", "kanban.sqlite")
    if os.path.isfile(local_db):
        return local_db
    home_db = os.path.expanduser("~/hermes-pr/db/kanban.sqlite")
    if os.path.isfile(home_db):
        return home_db
    return local_db


def _resolve_live_db(arg_db: str) -> tuple[str, bool]:
    if arg_db:
        return os.path.abspath(os.path.expanduser(arg_db)), False
    local_db = os.path.abspath(os.path.join(HOME, "db", "kanban.sqlite"))
    chosen = os.path.abspath(os.path.expanduser(_default_live_db()))
    return chosen, (os.path.realpath(chosen) != os.path.realpath(local_db))


def _notify_db_source(db_path: str, *, used_fallback: bool, always_stderr: bool = False) -> None:
    if used_fallback:
        print(f"체크아웃 DB가 없어 기본 경로를 읽습니다: {db_path}", file=sys.stderr)
    elif always_stderr:
        print(f"읽은 DB: {db_path}", file=sys.stderr)


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, data: Any) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ── Subcommand: telemetry (Track A, Read-Only) ────────────────────────────────


def cmd_telemetry(args: argparse.Namespace) -> int:
    db_path, used_fallback = _resolve_live_db(args.db)
    data = eval_metrics.compute_live_telemetry(db_path, days=args.days)
    _notify_db_source(
        data["db_path"],
        used_fallback=used_fallback,
        always_stderr=bool(args.json and not args.out),
    )
    out_text = (
        json.dumps(data, ensure_ascii=False, indent=2)
        if args.json
        else eval_metrics.format_telemetry_markdown(data)
    )
    if args.out:
        out_p = Path(os.path.expanduser(args.out))
        _ensure_dir(out_p.parent)
        out_p.write_text(out_text + "\n", encoding="utf-8")
        print(f"텔레메트리 저장 완료: {out_p} (DB: {data['db_path']})")
    else:
        print(out_text)
    return 0


# ── Subcommand: init-dataset ──────────────────────────────────────────────────


def cmd_init_dataset(args: argparse.Namespace) -> int:
    db_path, used_fallback = _resolve_live_db(args.db)
    suite = args.suite or "core-v1"
    out_path = Path(os.path.expanduser(args.out)) if args.out else (_eval_root() / "datasets" / f"{suite}.json")
    if out_path.exists() and not args.force:
        raise SystemExit(f"이미 데이터셋이 존재합니다: {out_path} (덮어쓰려면 --force 사용)")
    ds = eval_metrics.build_dataset_draft(db_path, suite_name=suite, per_category=args.per_category)
    _notify_db_source(ds["source_db"], used_fallback=used_fallback)
    _write_json(out_path, ds)
    print(f"로컬 데이터셋 초안 생성 완료: {out_path} (총 {len(ds['cases'])}건 · DB: {ds['source_db']})")
    for c in ds["cases"]:
        mc = len(c["rubric"]["must_catch"])
        mnb = len(c["rubric"]["must_not_block"])
        print(f"  - [{c['category']:<15}] {c['repo']}#{c['pr_number']} @{c['head_sha'][:10]} | gate={c['rubric']['expected_gate']:<12} | must_catch={mc}, must_not_block={mnb}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Lookout 장기 리뷰 품질 평가 하네스")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tel = sub.add_parser("telemetry", help="라이브 DB 읽기 전용 품질 텔레메트리 (비용 0)")
    p_tel.add_argument("--db", default="", help="SQLite DB 경로 (기본: db/kanban.sqlite)")
    p_tel.add_argument("--days", type=int, default=None, help="최근 N일만 집계")
    p_tel.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    p_tel.add_argument("--out", default="", help="결과 저장 파일 경로")
    p_tel.set_defaults(func=cmd_telemetry)

    p_init = sub.add_parser("init-dataset", help="라이브 DB에서 층화 골든 PR 데이터셋 초안 생성 (.eval/datasets/)")
    p_init.add_argument("--suite", default="core-v1", help="데이터셋 이름 (기본: core-v1)")
    p_init.add_argument("--per-category", type=int, default=3, help="유형별 PR 수 (기본: 3 -> 총 15건)")
    p_init.add_argument("--db", default="", help="SQLite DB 경로")
    p_init.add_argument("--out", default="", help="출력 JSON 경로")
    p_init.add_argument("--force", action="store_true", help="기존 파일 덮어쓰기")
    p_init.set_defaults(func=cmd_init_dataset)

    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
