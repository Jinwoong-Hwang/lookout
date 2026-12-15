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


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_dataset_path(suite: str) -> Path:
    p = Path(os.path.expanduser(suite))
    if p.is_file():
        return p
    cand = _eval_root() / "datasets" / (suite if suite.endswith(".json") else f"{suite}.json")
    if cand.is_file():
        return cand
    raise SystemExit(f"데이터셋을 찾을 수 없습니다: {suite} (확인 경로: {cand})")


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


# ── Subcommand: score / rescore ───────────────────────────────────────────────


def _write_blind(stem: Path, runs: list[dict], dataset: dict, *, diff_only: bool = True) -> None:
    import hashlib

    # Keep the decoder outside the directory handed to reviewers.
    key_dir = _eval_root() / "keys"
    if stem.parent.resolve().is_relative_to(key_dir.resolve()):
        raise SystemExit("검수 시트는 .eval/keys와 분리된 전용 폴더에 저장하세요.")
    digest = hashlib.sha256(str(stem.resolve()).encode()).hexdigest()[:12]
    key_path = key_dir / f"{stem.name}-{digest}.keymap.json"
    packet, key, markdown = eval_metrics.build_blind_comparison(*runs, dataset, diff_only=diff_only)
    _write_json(key_path, key)
    _write_json(Path(f"{stem}.json"), packet)
    Path(f"{stem}.md").write_text(markdown + "\n", encoding="utf-8")
    print(f"블라인드 검수 시트 생성: {stem}.md (키맵: {key_path})")


def _audits_for_run(audits: dict, run: dict) -> dict | None:
    if "human_audits_a" not in audits and "human_audits_b" not in audits:
        return audits
    # Older unblind results only recorded target names.
    by_id = bool(audits.get("run_id_a") or audits.get("run_id_b"))
    field = "run_id" if by_id else "target"
    value = run.get("run_id" if by_id else "target_name")
    matches = [side for side in ("a", "b") if value and audits.get(f"{field}_{side}") == value]
    if len(matches) > 1:
        raise SystemExit(f"검수 결과의 대상이 중복됩니다: {value}")
    return audits[f"human_audits_{matches[0]}"] if matches else None


def cmd_score(args: argparse.Namespace) -> int:
    dataset = _read_json(_resolve_dataset_path(args.suite))
    runs = [_read_json(Path(os.path.expanduser(p))) for p in args.runs]
    if args.blind:
        if len(runs) != 2 or args.out or args.audits:
            raise SystemExit("--blind는 두 실행에만 사용하며 --out, --audits와 함께 사용할 수 없습니다.")
        _write_blind(Path(args.blind).expanduser(), runs, dataset, diff_only=not args.all_cases)
        return 0

    audits = _read_json(Path(os.path.expanduser(args.audits))) if args.audits else {}
    labels = [_audits_for_run(audits, run) for run in runs]
    if all(label is None for label in labels):
        raise SystemExit("검수 라벨과 일치하는 실행이 없습니다.")
    scores = [
        eval_metrics.score_run(run, dataset, metric_version=args.metric_version, human_audits=audit)
        for run, audit in zip(runs, labels)
    ]
    if len(runs) == 1:
        out_txt = json.dumps(scores[0], ensure_ascii=False, indent=2)
    elif len(runs) == 2:
        sa, sb = scores
        out_txt = (
            json.dumps({"target_a": sa, "target_b": sb}, ensure_ascii=False, indent=2)
            if args.json
            else eval_metrics.format_score_comparison_markdown(sa, sb)
        )
    else:
        if args.json:
            out_txt = json.dumps(scores, ensure_ascii=False, indent=2)
        else:
            lines = [
                f"# Lookout 다중 실행 재채점 리더보드 (`metric={args.metric_version}`)",
                "",
                "| Run ID | Target | Ref | F0.5 | Precision | Recall | Over-block | Gate Acc | P90(s) | Guardrails |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
            for s in scores:
                ns = s["north_star"]
                t1 = s["tier1_deterministic"]
                t2 = s["tier2_rubric"]
                lines.append(
                    f"| `{s['run_id']}` | {s['target_name']} | `{s['git_ref']}` | "
                    f"**{eval_metrics._fmt_pct(ns['blocking_f05'])}** | {eval_metrics._fmt_pct(ns['blocking_precision'])} | "
                    f"{eval_metrics._fmt_pct(ns['must_catch_recall'])} | {eval_metrics._fmt_pct(t2['fp_overblock_rate'])} | "
                    f"{eval_metrics._fmt_pct(t1['gate_accuracy'])} | {t1['p90_duration_sec'] or '-'} | "
                    f"{'✅' if s['guardrails_all_pass'] else '❌'} |"
                )
            out_txt = "\n".join(lines)

    if args.out:
        out_p = Path(os.path.expanduser(args.out))
        _ensure_dir(out_p.parent)
        out_p.write_text(out_txt + "\n", encoding="utf-8")
        print(f"채점 결과 저장: {out_p}")
    else:
        print(out_txt)
    return 0


# ── Subcommand: unblind ───────────────────────────────────────────────────────


def cmd_unblind(args: argparse.Namespace) -> int:
    pkt = _read_json(Path(os.path.expanduser(args.blind_json)))
    kmap = _read_json(Path(os.path.expanduser(args.keymap_json)))
    decoded = eval_metrics.unblind_audit_results(pkt, kmap)

    if args.out:
        _write_json(Path(os.path.expanduser(args.out)), decoded)
        print(f"언블라인드 결과 저장: {args.out}")
    else:
        print(json.dumps(decoded, ensure_ascii=False, indent=2))

    if args.merge_rubric:
        ds_path = _resolve_dataset_path(args.merge_rubric)
        ds = _read_json(ds_path)
        enriched, added = eval_metrics.merge_rubric_additions(ds, decoded["rubric_additions"])
        _write_json(ds_path, enriched)
        print(f"데이터셋 루브릭 보강 완료: {ds_path} (+{added}개 항목 반영)")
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

    for cname, chelp in (("score", "저장된 원시 결과 채점 및 A/B 비교"), ("rescore", "새 지표/루브릭으로 기존 원시 결과 무비용 재채점")):
        p_sc = sub.add_parser(cname, help=chelp)
        p_sc.add_argument("--suite", required=True, help="데이터셋 이름 또는 경로")
        p_sc.add_argument("runs", nargs="+", help="원시 실행 JSON 파일 경로 (1개/2개/N개)")
        p_sc.add_argument("--metric-version", default=eval_metrics.METRIC_SCHEMA_VERSION, choices=eval_metrics.SUPPORTED_METRIC_VERSIONS)
        p_sc.add_argument("--audits", default="", help="언블라인드된 사람 검수 JSON 경로")
        p_sc.add_argument("--blind", default="", help="블라인드 검수 시트 출력 prefix 경로 (2개 실행 비교 시)")
        p_sc.add_argument("--all-cases", action="store_true", help="차이 없는 케이스도 블라인드 시트에 포함")
        p_sc.add_argument("--json", action="store_true", help="JSON 형식 출력")
        p_sc.add_argument("--out", default="", help="출력 저장 파일 경로")
        p_sc.set_defaults(func=cmd_score)

    p_ub = sub.add_parser("unblind", help="작성된 블라인드 검수 시트 해독 및 데이터셋 루브릭 역반영")
    p_ub.add_argument("blind_json", help="사람 판정이 기록된 blind.json")
    p_ub.add_argument("keymap_json", help="별도 보관된 blind.keymap.json")
    p_ub.add_argument("--out", default="", help="언블라인드 JSON 저장 경로")
    p_ub.add_argument("--merge-rubric", default="", help="확정된 TP-Block/FP를 반영할 데이터셋 이름/경로")
    p_ub.set_defaults(func=cmd_unblind)

    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
