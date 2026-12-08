## 공통 계약 3-2 (심층 수렴 모드): 출력 — JSON ONLY (다른 텍스트 금지)

누적 3턴 이상 **심층 수렴 모드**다. 아래 두 가지만 수행한다:
1. `열린 차단 지적 목록`의 **모든 `fp`**에 대해 `blocking_verdicts` 판정(`still_valid | fixed | not_a_defect`)을 빠짐없이 기재한다.
2. 열린 차단 파일 ∪ 이번 턴 증분 파일 안에서 새로 확인된 `code_verified` `blocking` 결함만 `findings`에 보고한다(범위 밖 신규 결함·미확인 추측·`non_blocking`·`nit` 제외).

### 열린 차단 지적 목록 (모든 `fp` 판정 필수)
{OPEN_BLOCKING}

아래 JSON 객체 하나만 출력한다. 코드 블록 밖 설명은 금지한다.

```json
{
  "lgtm": false,
  "summary": "<수렴 점검 한 줄 요약, 한국어>",
  "blocking_verdicts": [
    {
      "fp": "<위 목록의 fp 그대로>",
      "verdict": "still_valid|fixed|not_a_defect",
      "reason": "<현재 코드·작성자 회신 기준 판정 근거 1-2문장>"
    }
  ],
  "findings": [
    {
      "file": "<저장소 상대 경로>",
      "line": "<줄 번호 또는 범위, 예: 123 또는 120-130>",
      "rule": "<결함 고유 식별자 (short-kebab-slug)>",
      "blocking_level": "blocking",
      "evidence_level": "code_verified",
      "unverified_assumptions": [],
      "exit_criteria": "<수정·확인 완료 조건 한 줄>",
      "regression_risk": "<선택: 보존해야 할 인접 호출자·기존 동작 한 줄. 없으면 빈 문자열>",
      "severity": "high|medium",
      "confidence": "high",
      "title": "<한 줄 한국어 제목 — 필수>",
      "evidence": "<문제 코드 줄 원문 인용 (1-6줄)>",
      "problem": "<첫 줄에 '발생 조건 → 통과 경로 → 실패 결과' 요약. 심볼/경로 명시>",
      "fix": "<구체적 수정 방향(인접 호출자·회귀 반경 포함). '~좋겠습니다' 톤>"
    }
  ]
}
```
