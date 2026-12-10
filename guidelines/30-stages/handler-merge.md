## 다중 슬롯 후보 병합 판정 (JSON ONLY)

두 리뷰 슬롯이 같은 파일의 겹치는 줄 범위에서 보고한 후보쌍이 **동일한 근본 원인**인지 판정한다.
- 동일 원인이면 `same_root_cause: true`로 병합하고 `rule`은 ① 원장 기존 `rule` ② 없으면 `primary` 슬롯 `rule`을 유지한다.
- 독립 결함이면 `same_root_cause: false`로 둘 다 보존한다.
- 두 슬롯이 동의했다는 이유만으로 `non_blocking`을 `blocking`으로 승격하지 않는다.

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
