## 공통 계약 3(심층 수렴 모드): 출력 — JSON ONLY (다른 텍스트 금지)

지금은 **누적 왕복 3턴 이상 심층 수렴 모드**다. 아래 두 가지만 수행한다:
1. 아래 `열린 차단 지적 목록`의 **모든 `fp`**에 대해 `blocking_verdicts` 배열에 판정(`still_valid | fixed | not_a_defect`)을 빠짐없이 기재한다.
2. 열린 차단 파일 ∪ 이번 턴 증분 파일 안에서만 새로 확인된 `code_verified` `blocking` 결함이 있으면 `findings`에 보고한다(범위 밖 신규 결함, 미확인 추측, `non_blocking`·`nit`은 보고하지 않는다).

### 열린 차단 지적 목록 (반드시 모든 `fp`에 판정 기재)
{OPEN_BLOCKING}

반드시 아래 JSON 객체 하나만 출력한다. 코드펜스 밖 설명이나 서문을 붙이지 않는다.

```json
{
  "lgtm": false,
  "summary": "<PR 수렴 점검 한 줄 요약, 한국어>",
  "blocking_verdicts": [
    {
      "fp": "<위 목록의 fp 문자열 그대로>",
      "verdict": "still_valid|fixed|not_a_defect",
      "reason": "<현재 코드·작성자 회신 기준 판정 근거 1-2문장>"
    }
  ],
  "findings": [
    {
      "file": "<저장소 상대 경로>",
      "line": "<줄 번호 또는 범위, 예: 123 또는 120-130>",
      "rule": "<short-kebab-slug, 이 결함의 고유 식별자>",
      "blocking_level": "blocking",
      "evidence_level": "code_verified",
      "unverified_assumptions": [],
      "exit_criteria": "<무엇이 수정·확인되면 이 항목을 닫을 수 있는지 한 줄 종료 조건>",
      "regression_risk": "<선택 문자열. 수정 시 보존해야 할 코드로 확인한 인접 호출자나 기존 동작 한 줄. 없으면 빈 문자열>",
      "severity": "high|medium",
      "confidence": "high",
      "title": "<한 줄 한국어 제목 — 필수>",
      "evidence": "<문제가 되는 실제 코드 줄 그대로 인용 (1-6줄)>",
      "problem": "<첫 줄에 '어떤 상황/입력 → 가드 통과 호출 경로 → 무슨 결과' 한 줄 요약. 실제 심볼/경로 명시.>",
      "fix": "<구체적 수정 방향(다른 호출자·회귀 반경 확인 포함). '~좋겠습니다' 톤.>"
    }
  ]
}
```
