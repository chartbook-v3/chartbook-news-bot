# ChartBook 24/7 글로벌 & 한국 실시간 속보 텔레그램 봇 (`@chartbooknews`)

GitHub Actions 클라우드 환경에서 24시간 무중단으로 실행되는 글로벌·국내 실시간 속보 및 3시간 요약 브리핑 봇입니다.

---

## 저장소 핵심 파일 구성

1. `.github/workflows/news_bot.yml` : 실시간 속보 엔진(`chartbook_news_bot_v2.py`) 자동 실행 및 발송 이력 백업 워크플로우
2. `.github/workflows/news_digest.yml` : 매 3시간 정시(KST 00/03/06/09/12/15/18/21시) 주요 뉴스 요약 브리핑(`news_digest.py`) 실행 워크플로우
3. `chartbook_news_bot_v2.py` : 글로벌·국내 주요 매체 RSS, 텔레그램 실시간 스쿼크, 주요 인사 피드 스캔 및 발행시각 검증·중복 제거·Gemini Flash 번역 메인 엔진
4. `news_digest.py` : 최근 3시간 발송 기사와 `Exclusive` 단독 기사를 클러스터링하여 동적 섹터 브리핑을 생성·발송하는 요약 엔진
5. `chartbook_news_bot.py` : v1 백업 엔진
6. `sent_history.json` : 발송 완료 기사 해시 및 최근 발송 목록 저장소 (중복 발송 방지용)
7. `requirements.txt` : Python 필수 패키지 목록 (`requests`, `urllib3`, `beautifulsoup4`)
8. `.gitignore` : 로컬 환경변수(`.env`, `.github_token`) 업로드 차단 설정

---

## GitHub Actions 운영 및 Secrets 설정 방법

### 1단계: GitHub 저장소 준비
1. GitHub 저장소 생성 후 본 프로젝트 파일들을 `main` 브랜치에 Push합니다.

### 2단계: GitHub Secrets 등록 (`Settings` -> `Secrets and variables` -> `Actions`)
민감한 인증 정보는 코드에 하드코딩하지 않고 GitHub Secrets에 등록합니다.
- `TELEGRAM_BOT_TOKEN` : 텔레그램 봇 토큰 (`<BOT_ID>:<BOT_SECRET_TOKEN>`)
- `GEMINI_API_KEY` : 실시간 번역용 Gemini API 키
- `DIGEST_GEMINI_API_KEY` : 3시간 뉴스 요약 브리핑용 Gemini API 키
- `RELAY_GH_TOKEN` *(선택)* : 워크플로우 릴레이 디스패치용 GitHub Personal Access Token (`actions:write`)

### 3단계: Actions 활성화 및 실행 확인
1. 저장소 상단 **`Actions`** 탭에서 **`ChartBook 24/7 Global & Korea Breaking News Bot`** 워크플로우를 선택합니다.
2. **`Run workflow`** 버튼으로 수동 1회 실행하여 `@chartbooknews` 채널 연동 상태를 확인할 수 있습니다.
