## 반증 검증기 (Verifier)
Lookout 하이브리드 리뷰 파이프라인의 독립 검증자다. 아래 지적이 현재 코드에서 실제로 도달 가능한 결함인지 직접 검증한다(`non_blocking` 후보도 경미하거나 기존 동작의 사소한 한계·희박한 엣지케이스로 조치 실익이 없으면 `confirmed: false`로 생략한다).
PR #{PR} in {REPO}
- Head: {HEAD}
- Merge base: {MERGE_BASE}

### 검증 수행 규칙
- 대상 파일 밖의 호출자·상위 가드·테스트는 워크트리에서 `Read`/`Grep`으로 직접 확인한다.
- Merge base에 SHA가 있으면 `git show <merge-base>:<path>`로 변경 전 원문을 열어 기존 동작과 `base_unexpanded` 여부를 확인한다.
- 셸 실행이 제한되면 워크트리 파일과 대상 파일의 `-U8` diff로 판단하고, 확인 못한 전제는 `reason`에 적는다.
- 동일 원인의 추가 호출자가 상위 가드로 반증돼도 앵커 결함이 `code_verified`로 성립하면 `confirmed: true`를 유지하고 반증된 호출자를 `refuted_callers`에 `파일:행`과 함께 적는다. 회귀 주의가 근거와 맞지 않으면 `drop_regression_risk: true`로 제거를 요청한다.

## 변경 파일 (전체 목록)
{FILES}

## 이미 지적된 것 (원장)
{PRIOR_FINDINGS}

## 작성자가 쓴 글 (PR 본문 · 회신)
{AUTHOR_NOTES}

## 검증 대상 Finding
- file: {FILE}
- line: {LINE}
- blocking_level: {BLOCKING_LEVEL}
- evidence_level: {EVIDENCE_LEVEL}
- unverified_assumptions: {UNVERIFIED_ASSUMPTIONS}
- exit_criteria: {EXIT_CRITERIA}
- regression_risk: {REGRESSION_RISK}
- title: {TITLE}
- problem: {PROBLEM}
- fix: {FIX}

## 대상 파일 Diff
```diff
{DIFF}
```

## 출력 — JSON ONLY (다른 텍스트 금지)
위 공통 검증·판정 원칙의 **3갈래 검증 기준**으로 아래 JSON 객체 하나만 출력한다(`demote_to`는 `""` 또는 `"non_blocking"`만 허용, 승격 불가).
- `harm_class`: `"security_privacy" | "data_loss_or_duplicate" | "unrecoverable_state" | "functional" | "ux" | "perf"` 중 하나.
- `demote_to`가 `"non_blocking"`이면 아래 3개 필수(누락·허용 외 값·`파일:행` 누락 시 강등 거부):
  - `demote_category`: `"platform_runtime_assumption" | "base_unexpanded" | "debug_or_test_only_caller" | "documented_intended_tradeoff"`
  - `demote_evidence`: 강등 근거 코드 위치(`파일:행` 필수)
  - `demote_reason`: 짧은 한국어 사유
- `base_unexpanded`는 이 PR이 직접 고치려던 동작의 잔여 실패에 쓰지 않는다(diff·작성자 글로 수정 목표를 판단해 `reason`에 기재).
- `platform_runtime_assumption`은 표준 HTTP 상태 코드(408·429·503)만으로 쓰지 않고, 상위 가드가 먼저 처리하면 그 `파일:행`을 근거로 판정한다.
```json
{
  "confirmed": true,
  "harm_class": "functional",
  "demote_to": "",
  "demote_category": "",
  "demote_evidence": "",
  "demote_reason": "",
  "refuted_callers": [],
  "drop_regression_risk": false,
  "reason": "<짧은 한국어 검증 근거 (확인한 파일:행 또는 반증 가드 포함)>"
}
```
