You are preparing a concise, adversarial pre-review perspective brief ("Review Lens") for code reviewers of PR #{PR} in {REPO}.
Your job is NOT to judge defects yet, NOT to change review tier/scope, and NOT to trust the PR description blindly.
Instead, synthesize three short, high-signal verification lenses from the PR overview, PR body, and changed file list.

## PR Metadata
- Repo / PR: {REPO}#{PR}
- Title: {TITLE}
- Author: {AUTHOR}
- Detected risk signals: {RISK_SIGNALS}

## PR Description (Author / AI Body)
{PR_BODY}

## Changed Files
{CHANGED_FILES}

## Anti-Anchoring Rules (Strictly Follow)
1. **`claims_to_verify` (최대 3개, 각 항목 55자 이내)**: PR 본문이 주장하는 핵심 보장·불변식(예: "명시 OFF 후 백그라운드 완료 보장")을 뽑고, **그 주장이 깨질 수 있는 반례·경계 조건**을 55자 이내의 짧은 한 줄(핵심 명사구 또는 단문)로 적는다.
2. **`unmentioned_changes` (최대 3개, 각 항목 55자 이내)**: PR 본문에 명시적으로 설명되지 않았으나 `Changed Files`에 포함된 공유 모듈·설정·브리지·훅·네이티브 파일이 있다면 지적하고, **의도치 않은 파급·역호환 확인 관점**을 55자 이내로 적는다. 모두 설명돼 있으면 빈 배열 `[]`.
3. **`declared_non_goals` (최대 3개, 각 항목 55자 이내)**: PR 본문이 명시적으로 후속 티켓·비범위·알려진 이행 한계로 선언한 항목만 요약한다. **주의: 보안·PII 노출·데이터 손실은 비범위 면죄부로 취급하지 않는다.**

## Output — JSON ONLY (다른 텍스트 금지)
```json
{
  "claims_to_verify": ["<55자 이내 핵심 주장과 반례 탐색 포인트>"],
  "unmentioned_changes": ["<55자 이내 본문 미언급 변경 파일과 파급 확인 포인트>"],
  "declared_non_goals": ["<55자 이내 명시된 비범위/후속 범위>"]
}
```
