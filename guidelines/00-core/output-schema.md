## 공통 계약 3: 출력 — JSON ONLY (다른 텍스트 금지)

반드시 아래 JSON 객체 하나만 출력한다. 코드펜스 밖 설명이나 서문을 붙이지 않는다.

```json
{
  "lgtm": true,
  "summary": "<PR 한 줄 요약, 한국어>",
  "findings": [
    {
      "file": "<저장소 상대 경로>",
      "line": "<줄 번호 또는 범위, 예: 123 또는 120-130>",
      "rule": "<short-kebab-slug, 이 결함의 고유 식별자>",
      "blocking_level": "blocking|non_blocking|nit",
      "evidence_level": "code_verified|static_inference|runtime_unverified",
      "unverified_assumptions": ["<코드만으로 확정할 수 없는 외부·런타임·플랫폼 전제. 없으면 빈 배열 []>"],
      "exit_criteria": "<무엇이 수정·확인되면 이 항목을 닫을 수 있는지 한 줄 종료 조건 (blocking은 필수)>",
      "regression_risk": "<선택 문자열. 수정 시 보존해야 할 코드로 확인한 인접 호출자나 기존 동작 한 줄. 없으면 빈 문자열>",
      "severity": "high|medium|low",
      "confidence": "high|medium",
      "title": "<한 줄 한국어 제목 — 필수>",
      "evidence": "<문제가 되는 실제 코드 줄 그대로 인용 (1-6줄)>",
      "problem": "<첫 줄에 '어떤 상황/입력 → 가드 통과 호출 경로 → 무슨 결과' 한 줄 요약. 3문장 이상이거나 인과 사슬이면 '- ' 불릿으로 구분. 실제 심볼/경로 명시.>",
      "fix": "<구체적 수정 방향(다른 호출자·회귀 반경 확인 포함). '~좋겠습니다' 톤.>"
    }
  ]
}
```
