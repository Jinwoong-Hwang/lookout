# Lookout 기여 가이드 (Contributing Guide)

Lookout은 여러 공동작업자가 함께 유지보수하는 프로젝트입니다.
불필요한 재작업과 대형 PR 충돌을 줄이면서도 작은 수정은 빠르게 반영할 수 있도록 **변경 규모·영향도 기반 3단계 워크플로우**를 따릅니다.

---

## 1. 작업 유형별 진행 방식 (3단계 트랙)

| 트랙 | 대상 작업 | 이슈 필요 여부 | 진행 흐름 |
|---|---|---|---|
| **Track A** | 오타, 문서 보완, 테스트 추가, 명백한 1~2파일 소규모 버그 수정 | 선택 | 바로 PR 생성 가능 (관련 이슈가 있으면 연결) |
| **Track B** | 재현 가능한 일반 버그 수정, 기존 동작·설정을 바꾸지 않는 작은 개선 | 권장 (동시 생성 가능) | 버그/이슈 등록 + PR 동시 제출 (`Closes #번호`) |
| **Track C** | 새 기능 추가, 기본값(`config.example.json`)·DB 스키마·API·UI/UX·보안 경계·`update.sh` 변경, 외부 의존성 추가, 대규모 리팩토링(예: 500줄 이상 또는 다수 모듈 변경) | **필수 (사전 채택)** | 기능 제안 이슈 등록 → 검토·합의(`accepted` 라벨) → 구현 PR |

### Track C 진행 원칙
- 구현 전에 `✨ 기능 제안 / 구조 변경` 이슈로 **① 해결하려는 문제 ② 제안 내용 ③ 기존 기본 동작 영향 ④ (크다면) PR 분할 계획**을 먼저 합의합니다.
- 메인테이너 또는 공동작업자 검토 후 **`accepted`** 라벨이 붙으면 구현을 시작합니다.
- 중복 작업을 막기 위해 착수할 이슈의 **`Assignee`** 를 본인으로 지정합니다.

---

## 2. 개발자 작업 흐름

### 브랜치 정책
- **공동작업자(Collaborator)**: 본 레포 내에서 직접 작업 브랜치를 생성해 `main`으로 PR을 올립니다.
  - 권장 접두사: `feat/*`, `fix/*`, `docs/*`, `chore/*`
  - 관련 이슈 번호가 있으면 포함하는 것을 권장합니다. (예: `feat/21-work-flow`, `fix/34-recap-slot`)
- **외부 기여자(External)**: 개인 포크(fork)에서 브랜치를 생성해 `origin/main`으로 PR을 올립니다.
- **`main` 브랜치 직접 푸시는 금지**합니다. 모든 변경은 PR을 통해 반영합니다.
- **AI 코딩 에이전트**: Claude Code·Codex·Antigravity 등 작업 에이전트는 레포 루트의 [AGENTS.md](AGENTS.md) · [CLAUDE.md](CLAUDE.md)를 통해 이 절차를 자동으로 따릅니다.

### 작업 단계
1. **최신 `main` 기준 브랜치 생성**
   ```bash
   git fetch origin
   git switch -c feat/<이슈번호>-<짧은-설명> origin/main
   ```
   > 실제 운영 중인 `~/lookout` clone은 `./update.sh` 배포 타겟이므로 직접 개발하지 말고, 별도 개발 clone 또는 `git worktree`에서 작업하세요.
2. **구현 및 로컬 검증** (아래 [4. 로컬 검증](#4-로컬-검증-ci-도입-전-필수) 참고)
3. **브랜치 푸시 및 PR 생성**
   - 작업 초반에 방향 피드백이 필요하면 **Draft PR**로 먼저 공유할 수 있습니다.
   - PR 본문에 연결 이슈를 명시합니다.
     - 단일 PR로 이슈가 완료되면: `Closes #이슈번호`
     - 분할 PR의 중간 단계이면: `Refs #이슈번호` (마지막 PR에 `Closes #이슈번호`)
4. **리뷰 반영 및 머지**
   - 리뷰 코멘트를 반영하고, **최소 1명 이상 Approve** 를 받은 뒤 머지합니다.

---

## 3. PR 작성 및 코드 품질 기준

- **1 PR = 1 주제**: 리뷰어가 한 번에 판단할 수 있는 크기를 유지합니다. 변경이 크면 논리 단위(예: 기반 로직 → API/CLI → UI)로 나누어 순차 PR로 올립니다.
- **하위 호환 및 기본값 안전성**: 기존 사용자의 `config.json`과 기본 동작을 깨지 않도록 유지하고, 새 동작이나 실험 기능은 가급적 opt-in 설정으로 제공합니다.
- **로컬·보안 경계 준수**:
  - 대시보드 로컬 바인딩(`127.0.0.1`) 및 Host/Origin 검증 경계를 약화시키지 않습니다.
  - 외부 CDN(스크립트·폰트·스타일)을 추가하지 않습니다.
  - 데모 실행(`run-demo.py`)이 라이브 데몬/DB/외부 GitHub 상태를 건드리지 않도록 분리합니다.
- **업그레이드 안전성**: DB 마이그레이션은 멱등하게 작성하고, `./update.sh`·`./install.sh` 실행 경로에 부작용이 없는지 확인합니다.

---

## 4. 로컬 검증 (CI 도입 전 필수)

GitHub Actions CI 도입 전까지 PR을 열거나 업데이트할 때 로컬에서 아래 검증을 실행하고 **결과를 PR 본문에 기재**합니다.

```bash
# 전체 단위·통합 테스트
python3 -m unittest discover -s tests

# JS 파일을 수정한 경우 구문 검사
node --check <수정한-JS-파일>   # 예: node --check src/web/guidelines.js

# 공백/충돌 마커 점검
git diff --check
```

- UI나 대시보드 동작을 수정한 경우 `python3 run-demo.py [포트]`로 로컬 화면을 확인하고, 가능하면 스크린샷을 PR 본문에 첨부합니다.

---

## 5. 리뷰 및 머지 기준

- **필수 승인**: 작성자 외 다른 공동작업자(또는 메인테이너) **최소 1명 Approve** 가 필요합니다.
- **셀프 머지 금지**: 머지 권한이 있더라도 Approve 없이 본인 PR을 직접 머지하지 않습니다.
- **미해결 코멘트 정리**: 모든 리뷰 코멘트가 해소(반영 또는 합의)된 상태에서 머지합니다.
- **머지 방식**: `main` 히스토리를 PR 단위 1커밋으로 유지하기 위해 **Squash and merge** 를 권장합니다.
- **브랜치 정리**: 머지 완료 후 원격 작업 브랜치를 삭제합니다.

---

## 6. 이슈 라벨 안내

- **유형**: `bug` (버그) · `enhancement` (기능/개선) · `documentation` (문서)
- **상태**:
  - `needs-triage`: 신규 등록, 검토 대기
  - `needs-discussion`: 범위·설계 방향 논의 중
  - `accepted`: 채택 완료 (구현 착수 가능)
  - `wontfix` / `duplicate`: 미채택 또는 중복

---

## 참고: 레포 관리자 권장 GitHub 설정

- **Branch Protection / Rulesets (`main`)**: PR 필수, 최소 1명 Approve 필수, Force push 및 브랜치 삭제 금지
- **Pull Requests 설정**: `Allow squash merging` 기본, `Automatically delete head branches` 활성화
- **Labels**: `needs-triage`, `needs-discussion`, `accepted` 라벨 생성
