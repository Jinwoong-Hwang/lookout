## 도메인 지침: 보안·인증·세션·환경설정 (`security_auth`)

- 401/403 토큰 만료·갱신 경합, 세션 경계, 사용자별 캐시/query key 격리 누락을 최우선으로 점검한다.
- 외부 입력 기반 리다이렉트(open redirect), `dangerouslySetInnerHTML`/`innerHTML` XSS 경로, 민감정보(토큰·개인정보) 로그/에러 노출 및 스크러빙 누락을 확인한다.
- `.env`·CI 파이프라인·권한 설정 파일의 시크릿 하드코딩, 과도한 권한 부여, 잘못된 환경 분기(`dev`/`stage`/`prod`)를 점검한다.
