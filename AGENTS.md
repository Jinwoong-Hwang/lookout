# Lookout 에이전트 작업 규칙

이 저장소에서 코드 수정·버그 수정·기능 추가·이슈/PR 작업을 수행할 때 따르는 실행 규칙이다. 상세 정책 정본은 [CONTRIBUTING.md](CONTRIBUTING.md)에 둔다.

## 1. 착수 전 트랙 판별과 이슈 게이트

작업을 시작하기 전에 [CONTRIBUTING.md](CONTRIBUTING.md) 기준으로 변경을 **Track A / B / C**로 분류한다.

- **Track C** (새 기능, `config.example.json` 기본값·DB 스키마·API·UI/UX·보안 경계·`update.sh` 변경, 외부 의존성 추가, 500줄+ 또는 다수 모듈 변경):
  - 연결된 `accepted` 이슈가 없으면 **코드를 수정하기 전에** [.github/ISSUE_TEMPLATE/feature_proposal.yml](.github/ISSUE_TEMPLATE/feature_proposal.yml) 항목으로 이슈 초안을 작성해 등록·합의 여부를 사용자에게 먼저 확인한다.
- **Track B** (재현 가능한 일반 버그, 기존 동작을 깨지 않는 작은 개선):
  - 먼저 열린 이슈 중복을 확인한다(`gh issue list --state open`).
  - 연결 이슈가 없으면 [.github/ISSUE_TEMPLATE/bug_report.yml](.github/ISSUE_TEMPLATE/bug_report.yml) 항목으로 이슈 초안을 제시하고 등록(`--assignee @me`) 여부를 확인한다.
- **Track A** (오타, 문서·테스트 보강, 명백한 1~2파일 소규모 버그):
  - 이슈 없이 바로 브랜치 생성 및 PR로 진행할 수 있다.

## 2. 브랜치와 작업 공간

- `main`에 직접 커밋·푸시하지 않는다. 최신 `origin/main`에서 `feat/*`, `fix/*`, `docs/*`, `chore/*` 브랜치를 생성한다(이슈 번호가 있으면 `fix/<번호>-<짧은-설명>` 형식).
- 실운영 배포 타겟(`~/lookout`)에서 직접 개발하지 않고 별도 개발 clone 또는 `git worktree`에서 작업한다.

## 3. 구현 불변식

- 기존 사용자의 `config.json`과 기본 동작 하위 호환을 유지한다(신규 동작은 opt-in 우선).
- 대시보드 로컬 바인딩(`127.0.0.1`)·Host/Origin 검증을 유지하고, 외부 CDN을 추가하지 않으며, `run-demo.py`가 라이브 데몬·DB·외부 GitHub 상태를 건드리지 않게 분리한다.
- DB 마이그레이션은 멱등하게 작성하고 `update.sh`·`install.sh` 영향을 점검한다.

## 4. PR 전 필수 로컬 검증

커밋·PR 전 아래 검증을 직접 실행하고 통과 결과를 PR 본문에 기재한다.

```bash
python3 -m unittest discover -s tests
node --check <수정한-JS-파일>   # JS를 수정한 경우
git diff --check
```

- UI 변경 시 `python3 run-demo.py [포트]`로 동작을 확인한다.

## 5. 이슈·PR 작성과 외부 쓰기 승인

- 이슈·PR 본문에 사내 PR 번호, 민감한 코드/대화 원문, 개인 로컬 경로를 노출하지 않고 **일반화된 재현 절차**로 작성한다.
- PR 본문은 [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) 구조로 작성하고 단일 완료 시 `Closes #<번호>`, 분할 PR 중간 단계는 `Refs #<번호>`를 적는다.
- `gh issue create`, `git push`, `gh pr create`는 사용자 확인 후 실행한다. 다른 리뷰어의 Approve 없이 셀프 머지하지 않는다.
