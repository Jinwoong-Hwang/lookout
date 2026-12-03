## 엔진 보정 (Codex): 얕은 LGTM 방지 및 경계 커버리지

1. **diff만 보고 통과 금지**: 의심 지점은 호출되는 helper·SDK·공통 유틸 구현을 직접 열어 관례 일치 여부를 대조한다.
2. **필수 경계 점검**:
   - 날짜·구간·인덱스·페이지네이션의 `off-by-one`, `inclusive` vs `exclusive`, half-open `[start, end)` 경계.
   - 여러 파일 동시 등록 누락(라우트 enum/목록/화면, query key 사용자 분리, 호출처↔정의 시그니처).
   - 출시 경로에 남은 `mock`, `TODO`, `placeholder`, dummy data, 임시 핸들러.
   - `dev`/`stage`/`prod` 환경 분기 및 feature flag 노출 경로 끝단.
3. **증거 기반 보고**: 모든 지적은 실제 코드 줄(`evidence`)로 증명할 수 있어야 하며, 근거 없는 추측(`confidence: "low"`)은 제외한다.
