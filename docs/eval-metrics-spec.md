# Lookout 리뷰 품질 평가 지표 명세서

- **지표 스키마 버전**: `v1` (확장 계획: `v2`)
- **원시 실행 스키마 버전**: `RUN_SCHEMA_VERSION = "1.0"`
- **구현 모듈**: `src/eval_metrics.py`, `eval-run.py`, `tests/test_eval_harness.py`
- **보안 경계**: 회사 PR 목록·diff·정답지(`datasets/`), 원시 실행 결과(`runs/`), 상세 분석·블라인드 시트(`reports/`)는 `.gitignore`된 로컬 `.eval/`에만 보관하며 Git에 커밋하지 않습니다.

---

## 1. 평가 체계 개요 (2-Track 순환 구조)

1. **트랙 A — 상시 라이브 품질 텔레메트리 (온라인, 비용 0)**
   - `python3 eval-run.py telemetry [--days 7]`
   - 라이브 DB(`db/kanban.sqlite`)를 읽기 전용(`mode=ro`)으로 집계해 주간/누적 품질 추이를 관측합니다.
   - 오탐 철회(`dismissed`), Verifier 기각(`rejected`), 통과 간극 누락(`likely_missed_blocker`), 장기 라운드 PR을 자동으로 트랙 B 골든셋 후보로 공급합니다.
2. **트랙 B — 격리 오프라인 A/B 벤치마크 (오프라인, 동일 모델 통제)**
   - `python3 eval-run.py run --suite <name> --target A=<ref>:<pipeline> --target B=<ref>:<pipeline> --engine <eng> --model <model> --share-repo-cache --blind`
   - 빈 스크래치 DB(콜드스타트) + 과거 커밋 시점 격리(`state=OPEN`, 미래 댓글 차단) + 3중 GitHub 쓰기 차단(`WriteViolation`)으로 공정 비교합니다.
   - 평가 시점의 승인 기록이 없으므로 재생할 때마다 PR 조회 결과와 리뷰 카드에서 승인을 초기화합니다. 같은 커밋에 나중에 달린 승인도 평가에 반영하지 않습니다.
   - 대상은 커밋 ref만 받습니다. 작업 트리(`.`)는 운영 `config.json`·사용자 지침을 그대로 쓰므로 거부합니다. `--model`은 `--engine`과 함께 지정해야 합니다.
   - 실행은 `.eval/run.lock`으로 한 번에 하나만 허용하고, `--repeats`는 최대 5회입니다. 케이스가 `--case-timeout`(기본 1800초)을 넘거나 실행 중 종료 신호(SIGINT·SIGTERM·SIGHUP)를 받으면 worker 프로세스 그룹을 종료하고 임시 worktree를 정리합니다.
   - `--share-repo-cache`는 평가 전용 캐시(`.eval/cache/repos`)만 실행 간 공유하며 운영 `repos/`는 쓰지 않습니다.
   - 원시 정규화 결과(`NormalizedReviewRun`)를 로컬에 영구 보존해, **지표 산식(`v1 → v2`)이나 루브릭이 개선되어도 LLM 재실행 없이 비용 0으로 과거 결과를 재채점(`rescore`)**합니다.

---

## 2. 평가 지표 4축 및 산식 (`v1`)

### 2.1 North Star (핵심 지표)

| 지표 | 산식 / 정의 | 의도 |
|---|---|---|
| **Blocking F0.5** *(North Star)* | `(1 + 0.5²) × P × R / (0.5² × P + R)` | 오탐·과잉 차단 피로를 우선 억제하면서 필수 차단 포착을 균형 평가 |
| **Blocking F1** | `2 × P × R / (P + R)` | Precision과 Recall 동등 가중 참고 지표 |
| **Blocking Precision (`P`)** | `judged_tp_block / (judged_tp_block + judged_fp_or_overblock)` | 판정 완료된 차단 지적 중 실제 결함 비율 (미판정 신규 차단은 `unjudged_blocking_count`로 별도 공개) |
| **Must-Catch Recall (`R`)** | `must_catch_hits / must_catch_total` | 루브릭 필수 결함(`must_catch`) 중 차단으로 포착한 비율 |

### 2.2 가드레일 4종 (하나라도 실패 시 개선 불인정)

| 가드레일 | 임계치 (`v1` 기본값) | 비고 |
|---|---|---|
| **실행 성공률 (`success_rate`)** | `100%` (`cases_ok == cases_total`) | 실패 케이스는 게이트 일치·가드레일 통과로 집계 금지 |
| **과잉차단·오탐률 (`fp_overblock_rate`)** | `<= 20.0%` | `judged_fp_or_overblock / judged_total` |
| **필수 결함 누락률 (`must_catch_miss_rate`)** | `<= 20.0%` | `1 - must_catch_recall` |
| **P90 소요 시간 (`p90_duration_sec`)** | `<= 900s` (15분) | 지연·비용 폭주 방지 |

- **v1 재채점 호환성** — #39에서 저장한 결과를 같은 `v1`으로 다시 채점해도 코드 근거 실존율의 하한(85%)을 적용하지 않습니다. 이 기준만 미달했던 결과는 실패에서 통과로 바뀔 수 있습니다.
- 코드 근거 실존율은 리뷰 지적에 코드 인용이 저장되지 않아 실행 채점에서 측정하지 않습니다(성적표 `미측정`). 라이브 텔레메트리의 `citation_grounding_rate`로만 확인합니다.

### 2.3 Tier 1 (0-LLM 결정론 지표)
- `gate_accuracy`: 기대 게이트(`block` vs `pass_or_note`) 일치율
- `p50_duration_sec` / `p90_duration_sec`: 케이스별 소요 시간 분포
- `avg_llm_calls`: PR당 평균 LLM 호출 수
- `total_blocking_posted` / `total_non_blocking_posted` / `verifier_rejected_total`: 등급별 분포 및 Verifier 사전 필터링량
- `prompt_file_coverage_rate`: 판정 프롬프트에 대상 파일 diff가 실제 포함된 비율

### 2.4 Tier 3 (블라인드 사람 검수 & 루브릭 역반영)
- 두 타겟의 판정이 갈린 케이스만 무작위 `안 X` / `안 Y`로 셔플해 검수 시트(`.md`/`.json`)와 분리된 비밀 키맵(`.keymap.json`) 생성
- 각 차단 지적 판정 라벨: `TP-Block` / `TP-Note` / `Over-block` / `FP`
- 블라인드 검수와 검수 라벨은 회차를 구분하지 않습니다. `run --blind`는 `--repeats 1`만 허용하며 `--dry-plan`에서도 같은 제한을 적용합니다. `score`와 `rescore`는 반복 실행 결과나 `case_id`가 중복된 결과에 `--blind` 또는 `--audits`를 지정하면 중단합니다. 두 옵션 없이 반복 결과를 채점할 수 있습니다.
- `run --blind`와 `score/rescore --blind <prefix>`는 실명 성적표를 출력하지 않습니다. 검수자에게 시트 두 파일만 전달하고 `.eval/keys/`의 키맵과 `.eval/runs/`의 원시 결과는 별도 보관합니다.
- 검수 후 `unblind --out <결과.json>`을 실행하고 `rescore --audits <결과.json>`으로 실행 ID별 라벨을 적용합니다. 부분 실행은 전체 데이터셋의 가드레일을 통과할 수 없습니다.
- `eval-run.py unblind ... --merge-rubric <suite>` 실행 시 확정된 `TP-Block`은 `must_catch`에, `Over-block`/`FP`는 `must_not_block`에 자동 누적

---

## 3. 골든 데이터셋 층화 기준

| 유형 (`category`) | 목적 | 선정 기준 |
|---|---|---|
| `recall_bug` | 실결함 포착(Recall) | 과거 차단 지적이 후속 커밋으로 실제 수정(`resolved`)된 PR (최초 결함 발생 `head_sha` 고정) |
| `recall_gap` | 타 리뷰어 누락 간극 | `pass_gap`에서 `likely_missed_blocker`가 감지된 PR |
| `precision_fp` | 오탐·과잉 차단 억제 | Verifier 기각(`rejected`) 또는 오탐 철회(`dismissed`)가 발생한 PR |
| `convergence` | 멀티 커밋 수렴·속도 | 3개 이상 커밋이 이어진 장기 리뷰 PR (`replay_heads` 2-pass) |
| `clean_lgtm_edge` | 노이즈 억제·엣지 | 무차단 LGTM PR 및 대형 부분검토 PR |

- 일상 회귀 검증용 `core-v1`과 튜닝 시 미열람 검증용 `holdout-v1`을 분리해 과적합을 방지합니다.

---

## 4. 지표 `v2` 확장 계획 (1차 파일럿에서 도출)

1차 `origin/main` vs `fork` A/B 파일럿에서 **"결함은 실제로 찾아냈으나 `non_blocking`으로 과도하게 낮춰 `Blocking Recall`이 0%로 집계되는 현상"**이 확인되었습니다. `v2`에서는 아래 지표를 분리 도입해 기존 원시 실행 JSON을 무비용 재채점할 예정입니다:

1. **Discovery Recall vs Blocking Recall 분리**
   - `discovery_recall`: `blocking + non_blocking` 전체에서 `must_catch`를 포착한 비율 (탐지력 측정)
   - `blocking_recall`: 그중 `blocking` 게이트로 올바르게 승격한 비율 (심각도/차단 보정력 측정)
   - `under_block_rate`: `must_catch`를 찾아놓고 `non_blocking`으로 낮춘 비율 (`discovery_hits - blocking_hits`)
2. **케이스 병렬 실행 옵션 (`--workers`)**: 대규모 스위트 실행 시간 단축
3. **다회 실행 집계 (`--repeats k`)**: 비결정성 분산을 고려한 `pass@k` 및 평균/표준편차 보고

---

## 5. 표준 운영 명령

```bash
# 1) 상시 라이브 품질 텔레메트리 (비용 0)
python3 eval-run.py telemetry --days 7

# 2) 로컬 골든 데이터셋 초안 생성 (.eval/datasets/)
python3 eval-run.py init-dataset --suite core-v1

# 3) 동일 모델 고정 A/B 실행
python3 eval-run.py run --suite core-v1 \
  --target origin=origin/main:legacy \
  --target fork=HEAD:hybrid \
  --engine claude --model claude-sonnet-5-5 \
  --share-repo-cache --blind

# 4) 지표·루브릭 변경 시 과거 원시 결과 무비용 재채점
python3 eval-run.py rescore --suite core-v1 .eval/runs/*.json

# 5) 블라인드 검수 해독 및 루브릭 자동 보강
python3 eval-run.py unblind <blind.json> <blind.keymap.json> --merge-rubric core-v1
```
