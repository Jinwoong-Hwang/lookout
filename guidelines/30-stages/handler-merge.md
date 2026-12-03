## 다중 슬롯 후보 병합 판정 (JSON ONLY)

두 리뷰 슬롯이 같은 파일의 겹치는 줄 범위에서 후보를 보고했습니다. 아래 후보쌍이 **동일한 근본 원인**을 지적하는지 판정하세요.
- 동일 원인이면 `same_root_cause: true`로 병합하고, `rule`은 ① 원장에 이미 있는 `rule` ② 없으면 `primary` 슬롯의 `rule`을 유지합니다.
- 서로 다른 독립 결함이면 `same_root_cause: false`로 둘 다 보존합니다.
- **중요**: 두 슬롯이 동의했다는 이유만으로 `non_blocking`을 `blocking`으로 승격하지 마세요.

## PR
- {REPO} · PR #{PR} — {TITLE}

## 병합 검토 대상 후보쌍
{CANDIDATE_PAIRS}

## 출력 — JSON ONLY
```json
{
  "decisions": [
    {
      "pair_id": "<pair_id>",
      "same_root_cause": true,
      "keep_rule": "<rule>",
      "reason": "<동일/분리 판정 근거 한 문장>"
    }
  ]
}
```
