<div align="center">

# 👁 Lookout

**개인용 macOS PR 코드리뷰 자동화 대시보드**

Claude · Codex · Agy 멀티 엔진 하이브리드 리뷰 · 한국어 구조화 피드백 · 사람 승인 게이트

![macOS](https://img.shields.io/badge/platform-macOS-000000?logo=apple&logoColor=white)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-2dd4bf)
![Engines](https://img.shields.io/badge/engines-Claude%20%7C%20Codex%20%7C%20Agy-6366f1)
![Tests](https://img.shields.io/badge/unit%20tests-984%20passed-22c55e)

[데모](#-데모) · [핵심 기능](#-핵심-기능) · [설치 방법](#-설치-방법) · [동작 구조](#-동작-구조) · [안전성](#-안전성) · [로드맵](#-로드맵)

<br/>

<img src="docs/screenshots/demo-board.png" alt="Lookout 코드리뷰 칸반 보드 데모 (샘플 데이터)" width="100%" />

<sub>샘플 데이터(<code>acme/*</code>)로 실행한 로컬 대시보드 코드리뷰 보드 화면입니다.</sub>

</div>

---

## ✨ 핵심 기능

Lookout은 내가 추적하는 PR을 로컬 read-only 워크트리에서 자동 분석하고, **본인 GitHub 계정**으로 구조화된 한국어 피드백을 남긴 뒤, **사람의 명시적 승인 게이트**를 거쳐 Approve까지 이어주는 1인 1인스턴스 macOS 도구입니다.

| 기능 | 설명 |
|---|---|
| **⚡ 하이브리드 리뷰 파이프라인** | **결정론(0-LLM) 규칙·티어 분류·게이트**와 **멀티 엔진(Claude · Codex · Agy) LLM 리뷰/검증**을 결합한 파이프라인. PR 규모·위험 신호에 맞춰 티어(`경량 · 표준 · 심화 · 복수 검증`)를 자동 배정하며 카드별 단일 엔진·등급 선택도 가능 |
| **🔎 구조화 피드백 & 독립 검증** | 모든 차단 지적을 `문제 · 제안 · 회귀 주의 · 종료 조건` 형식으로 정리하고, 별도 검증 단계와 원장(ledger) 기반 closure로 중복·오탐을 억제 |
| **🔒 사람 승인 게이트 & 안전장치** | 자동 승인(Auto-approve) 없음. 리뷰한 `head_sha`에만 안전 승인, 피드백 완료 PR 재리뷰는 자동 `dry-run` 초안 저장, 긴급 게시 일시중지 지원 |
| **🤝 협업 · 재검토 워크플로우** | 전체 리뷰어 미해결 쟁점 요약, 코드 흐름 재검토, 타 리뷰어 간극 대조·렌즈 재리뷰, 승인 시 선택적 검증 관점 메모, 방치/충돌 PR 필터 제공 |
| **🎨 10-테마 대시보드 & 지침 설정** | 제로 빌드(Zero-build) 10종 다크·라이트 테마, 재시작 없는 설정 핫리로드, 리뷰 지침 설정 메뉴 및 작성자용 규칙 번들 내보내기 지원 |
| **📊 오프라인 A/B 품질 평가** | GitHub 쓰기 없이(`0-write`) 오리진·포크·모델 간 리뷰 품질·속도를 비교 검증하는 평가 하네스 내장 ([eval-metrics-spec.md](docs/eval-metrics-spec.md)) |

---

## 🎬 데모

> 아래 화면은 실제 저장소가 아닌 **가상 샘플 데이터(`acme/*`)**로 띄운 로컬 대시보드의 **코드리뷰 흐름**만 캡처했습니다.

### 1. 단계별 코드리뷰 보드
상단 히어로 화면처럼 PR이 **`📥 리뷰 대상 → ⏳ 대기열 → 🔍 리뷰 진행 → 💬 피드백 완료 → 🔒 승인 대기 → 🏁 머지 대기`** 레인을 따라 이동합니다.
- **리뷰 대상**: 0-LLM으로 PR 성격(`수정 · 기능 · 개선 · 설정`)과 예상 모델/티어를 미리 표시하고 원클릭 `⚡ Auto 리뷰` 시작
- **리뷰 진행**: 실시간 진행률(`2/3 · 95%`), 검증 모델 표시, 즉시 `🛑 리뷰 중단`
- **승인 대기**: 리뷰 통과 시 macOS 알림과 함께 사람 승인 게이트(`✅ 승인 (Approve)`) 생성

### 2. 피드백 완료 상세 모달 — 차단 지적 · 재검토 · 쟁점 요약

<p align="center">
  <img src="docs/screenshots/demo-review-detail.png" alt="Lookout 피드백 완료 상세 모달 데모 (샘플 데이터)" width="92%" />
</p>

- **차단 / 비차단 분리**: 머지를 막아야 하는 차단 항목과 참고용 비차단 항목을 구분해 파일·라인 근거와 함께 표시
- **즉시 재검토 · 결정 기록**: `🔎 코드 흐름 재검토`, `⚖️ 검토 결정 기록`(차단 유지 · 추가 확인 · 비차단 전환 · 추후 반영 · 오탐 닫기), `✨ 전체 리뷰어 미해결 쟁점 요약`을 한 모달에서 수행

> 오리진 대비 상세 변경 이력은 [docs/fork-vs-origin-changelog.md](docs/fork-vs-origin-changelog.md)에서 확인할 수 있습니다.

---

## 🚀 설치 방법

### 사전 준비 (macOS)

- **GitHub CLI 로그인**: `gh auth login`
- **LLM CLI 1개 이상 로그인**: `claude`, `codex`, `agy` 중 하나 이상
- **기본 도구**: `python3` (3.10+), `git`, Xcode Command Line Tools (`xcode-select --install` — 메뉴바 앱 빌드용)

### 원클릭 설치

```bash
# 오리진 설치
git clone https://github.com/Jinwoong-Hwang/lookout ~/lookout && cd ~/lookout && ./setup.sh
```

<details>
<summary>포크(<code>dev</code> 브랜치)를 직접 시험 설치하려면</summary>

```bash
git clone -b dev https://github.com/lovejaco/lookout ~/lookout && cd ~/lookout && ./setup.sh
```

</details>

`./setup.sh`는 다음 과정을 한 번에 처리합니다.
1. 대화형으로 리뷰 대상 저장소(`allowlist`)와 추적 작성자(`watch_authors`)를 받아 `config.json` 생성
2. macOS 메뉴바 앱(`Lookout.app`) 빌드
3. `launchd` 에이전트 등록 및 실행 → 대시보드 `http://127.0.0.1:8788`

> [!TIP]
> 처음 설치한 직후에는 `config.json`에서 `"dry_run_comments": true`, `"dry_run_approve": true`로 두고 실제 게시 없이 미리보기를 확인한 뒤 `false`로 전환하는 것을 권장합니다.

### 라이브 인스턴스 영향 없이 대시보드만 미리보기

```bash
python3 run-demo.py 8799
# → http://127.0.0.1:8799
```

<details>
<summary><strong>주요 설정 (<code>config.json</code>) · 업데이트 · CLI · 제거 명령 보기</strong></summary>

#### 자주 쓰는 `config.json` 키 (`config.example.json`에 전체 주석 포함)

| 키 | 설명 |
|---|---|
| `allowlist` | 리뷰 대상 `owner/repo` 목록 |
| `watch_authors` | 추적할 PR 작성자 GitHub 아이디 (비우면 전체) |
| `repo_profiles` | 저장소별 리뷰 정책 (문서 전용 `comment-only`, `dry-run` 등) |
| `max_findings_per_review` / `min_confidence` | 리뷰당 최대 지적 수 · 최소 확신도 |
| `max_diff_chars` | 프롬프트 diff 예산 (초과 시 파일 목록으로 안내해 워크트리 직접 열람) |
| `diff_source` | diff 수집 경로 (`local_first` 기본: 로컬 캐시 클론 merge-base diff 우선, 실패 시 GitHub API 자동 폴백 / `api_first`: 기존 API 우선) |
| `partial_review_blocks_lgtm` | diff 예산 초과로 미검토 파일이 남았을 때 자동 LGTM 보류 여부 (기본 `true`) |
| `allow_verifier_demote` | verifier 단독 `blocking → non_blocking` 강등 허용 여부 (기본 `false`: 확정/오탐 기각만 수행) |
| `hold_auto_review_stale_conflict` | 방치·충돌 PR 자동 리뷰 보류 여부 (기본 `false`) |
| `claude_timeout` / `codex_timeout` / `agy_timeout` | 엔진별 리뷰 상한(초) |
| `dry_run_comments` / `dry_run_approve` | 실제 GitHub 댓글 게시·승인 차단 (안전 검증용) |
| `max_concurrent_reviews` | 동시 리뷰 수 |
| `dashboard_host` / `dashboard_port` | 대시보드 바인딩 (기본 `127.0.0.1:8788`) |
| `env_file` | `launchd`에서 `GH_TOKEN`이 필요할 때 읽는 private 환경 파일 |
| `notify_enabled` | 승인 대기 진입 · 엔진 쿼터 소진 시 macOS 알림 |

> 자동 리뷰 기본 엔진·모델·effort·Auto 비율 및 작성자별 자동 리뷰 ON/OFF는 대시보드 UI에서 즉시 설정하며 `db/`에 영구 저장됩니다.

#### 업데이트 & 운영 CLI

```bash
./update.sh --check                                         # origin 기준 새 버전 확인
./update.sh                                                 # 업데이트 + 데몬 재시작 + 앱 재빌드
./hermes status | list [상태] | findings <id> | logs [n]    # 상태·지적·로그 조회
./hermes start <id> [claude|codex|agy] | stop <id>          # 카드 수동 시작·중지
./hermes unblock <id> | publish-dryrun <id>                 # 승인 게이트 해제 · dry-run 실게시
./hermes tick                                               # 파이프라인 1회 수동 실행
./install.sh                                                # 설정/코드 변경 후 launchd 재적용
python3 -m unittest discover -s tests -q                    # 전체 단위 테스트 실행 (984개)
```

#### 완전 제거

```bash
for l in io.hermes.receiver io.hermes.dashboard io.hermes.tick io.hermes.recap io.lookout.app io.lookout.hookdeck; do
  launchctl unload "$HOME/Library/LaunchAgents/$l.plist" 2>/dev/null
  rm -f "$HOME/Library/LaunchAgents/$l.plist"
done
rm -rf /Applications/Lookout.app "$HOME/Applications/Lookout.app"
rm -rf ~/lookout "$HOME/Library/Logs/Lookout"
```

</details>

---

## 🧭 동작 구조

```mermaid
flowchart LR
    Poller["Poller (5분)\n/ Webhook"] --> DB[("SQLite Kanban\n& 원장")]
    UI["대시보드 :8788\n& Lookout.app"] <--> DB
    DB --> Tick["tick (flock 직렬화)"]
    Tick --> Rev["reviewer\n(Read-only Worktree)"]
    Rev --> Ver["verifier\n(독립 검증 · Closure)"]
    Ver -->|차단 지적 있음| Com["commenter\n(한국어 묶음 댓글)"]
    Ver -->|통과 LGTM| Gate["🔒 승인 대기\n(사람 게이트)"]
    Gate -->|사람 클릭| App["approver\n(본인 계정 Approve)"]
```

- **엔진 모델 관리**: Claude · Codex(`config.toml` / `models_cache.json`) · Agy(`agy models` 계열 카탈로그 백그라운드 캐싱 + `proceed-in-sandbox` & `--conversation` 자동 복구)를 통합 지원합니다.
- **병렬성과 직렬화**: `tick`은 `flock`으로 안전하게 직렬화하고, 실제 리뷰 작업은 `max_concurrent_reviews` 한도 내에서 병렬 처리합니다.
- **기타 내장 뷰**: 코드리뷰 외에 작성자별 자동 리뷰 토글, 피드백 이력, 추후 반영, GitHub 네이티브 sub-issue 기반 에픽 현황(읽기 전용), 일별 Claude/Codex 세션 요약 뷰도 함께 제공합니다.

---

## 🛡 안전성

- **Read-only 리뷰 격리**: Detached Git worktree에서 읽기 전용 도구만 허용하고 파일 수정·커밋·푸시·네트워크 호출을 차단합니다. (`agy`는 `--sandbox` + `plan` 모드 + `deny` 규칙 적용)
- **사람 승인 게이트**: 댓글은 자동(또는 `dry-run` 초안)으로 처리하지만 GitHub Approve는 **항상 사람이 직접 확인 후 실행**합니다.
- **로컬 비밀·상태 격리**: `config.json`, `db/`, `worktrees/`, `repos/`, `logs/`, `.eval/` 등은 모두 `.gitignore`로 추적 제외됩니다.
- **자동 디스크 정리**: 리뷰 종료 후 임시 워크트리를 즉시 삭제하고, 캐시 저장소 GC 및 오래된 완료 카드를 주기적으로 정리합니다.

---

## 🗺 로드맵

현재 알려진 한계, 단기·중기 개선 계획, 그리고 향후 팀 협업 아키텍처는 별도 문서에서 관리합니다.

👉 **전체 로드맵 보기: [ROADMAP.md](ROADMAP.md)**

핵심 요약:
- **현재 알려진 버그 · 한계**: 차단(`blocking`) 판정 과보수(Under-blocking), 재검토 판정 비결정성, 멀티 엔진 쿼터/실행 예외, 평가 관측 데이터 초기 단계
- **단기 · 중기 개선**: 차단 임계치 캘리브레이션, 유사 LLM 보조 검토 기능(완화·코드 흐름·댓글 재검토) 용도 분리/통합을 통한 토큰 효율화, 평가 하네스 스키마 `v1.1` · 지표 `v2` · HTML 리포트, **팀 합의 기반 세부 리뷰 지침 리팩토링(후속 과제)**
- **향후 아키텍처**: **LLM 없는 팀 공용 헤드리스 허브 서버(DB + API 전용)** — 최초 리뷰어 분석의 0-LLM 상태 전파(중복 리뷰·토큰 낭비 방지), 의견 충돌 알림 및 LLM 간 통신 API(과탐 방지), 팀 합의 정책 배포

---

## 📚 관련 문서 & 한계

| 문서 | 내용 |
|---|---|
| [ROADMAP.md](ROADMAP.md) | 현재 버그 · 단기/중기 개선 · LLM 없는 팀 공용 허브 아키텍처 |
| [docs/fork-vs-origin-changelog.md](docs/fork-vs-origin-changelog.md) | 오리진 대비 포크 변경 이력 및 단계별 비교 |
| [docs/eval-metrics-spec.md](docs/eval-metrics-spec.md) | 오프라인 리뷰 품질·속도 평가 지표 스펙 |
| [DESIGN.md](DESIGN.md) | 10-테마 대시보드 디자인 시스템 명세 |
| [CHANGELOG.md](CHANGELOG.md) | 릴리스 변경 이력 |

### 한계
- **macOS 전용** (`launchd` · `WKWebView` 메뉴바 앱)
- **1인 1인스턴스** — 공용 호스팅 서비스가 아니며 모든 댓글·승인은 본인 GitHub 계정으로 실행
- LLM 토큰 비용은 본인이 로그인한 `claude` · `codex` · `agy` 사용량으로 소비
