## 엔진 보정 (Codex): diff 바깥 구현 대조 및 4대 경계 점검

1. **diff 바깥 관례 대조**: 변경 코드가 호출하는 helper·SDK·공통 유틸의 실제 구현을 열어 시그니처와 관례 일치 여부를 확인한다.
2. **4대 경계 필수 점검**:
   - 날짜·구간·인덱스·페이지네이션의 `off-by-one`, `inclusive`/`exclusive`, half-open `[start, end)` 경계.
   - 다중 파일 동시 등록 누락(라우트 enum·목록·화면, 사용자별 query key 분리, 호출처↔정의 시그니처).
   - 출시 경로에 남은 `mock`, `TODO`, `placeholder`, dummy data, 임시 핸들러.
   - `dev`/`stage`/`prod` 환경 분기 및 feature flag 노출 끝단.
3. **차단 근거 확인**: diff 바깥 호출자·상위 가드·`base` 원문에 의존하는 추론은 해당 근거를 워크트리에서 직접 확인한 뒤에만 `blocking`으로 판정한다.
