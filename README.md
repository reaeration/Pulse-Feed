# PulseFeed — AI · 전통 엔지니어링 · 금융 데일리 브리핑 피드 (GitHub Pages + Actions)

해외 중심 주요 AI·기술 뉴스와 핵심 논문, **AI × 전통 엔지니어링 접목 신기술 및 현업 상생·위기 인사이트**, **주식·채권·가상화폐 시장 AI 영향 동향**을 최신 날짜가 맨 위에 오는 SNS 피드 타임라인 형태로 열람하는 독립 웹 앱입니다.

## 주요 특징
- **최신 날짜 상단 고정 SNS 타임라인**: 날짜별 구분선, 카테고리·논문 필터, 자산군(주식 / 채권·금리 / 가상화폐) 필터, 키워드 실시간 검색 지원
- **모바일 하단 고정 탭 바 & PWA 지원**: 스마트폰에서 열면 엄지손가락으로 즉시 전환하는 5탭 바(`전체 / 엔지니어링 / 금융·경제 / 주목 논문 / 북마크`)가 활성화되며, 홈 화면에 네이티브 앱처럼 설치(PWA) 가능
- **매일 오전 7시(KST) 무인 업데이트**: GitHub Actions가 해외 테크·엔지니어링·금융 RSS와 arXiv 최신 논문을 수집한 뒤 **Gemini API (`google-genai`)**로 한국어 브리핑 카드를 생성해 `data/feed.json`에 자동 커밋
- **개인 북마크·인사이트 메모 & Gist 기기 간 동기화**: 브라우저 자동 저장 및 JSON 백업은 물론, 선택 사항으로 GitHub Gist를 연결해 PC와 스마트폰 간 읽음·북마크·메모 상태를 동기화 가능

## 3분 배포 가이드 (PC 로컬 저장 불필요)

### 1단계: GitHub 저장소 생성 및 파일 업로드
1. GitHub에서 새 저장소(예: `pulsefeed`)를 생성합니다 (무료 GitHub Pages 사용 시 Public 권장).
2. 압축 해제한 폴더 안의 모든 파일과 폴더(`.github/`, `data/`, `icons/`, `scripts/`, `.nojekyll`, `index.html`, `manifest.json`, `sw.js`, `README.md`)를 저장소 루트에 그대로 업로드(또는 `git push`)합니다.
   - *주의: `.github` 폴더와 `.nojekyll`은 숨김 파일이므로 누락되지 않도록 폴더 전체를 푸시하거나 GitHub 웹 업로드 시 함께 올려주세요.*

### 2단계: Gemini API 키 등록
1. [Google AI Studio](https://aistudio.google.com/)에서 Gemini API 키를 발급받습니다.
2. GitHub 저장소 상단 **Settings → Secrets and variables → Actions → New repository secret**으로 이동합니다.
3. Name에 `GEMINI_API_KEY`, Secret에 발급받은 API 키를 입력하고 저장합니다.
   - *(선택)* 특정 모델을 지정하려면 **Variables** 탭에 `GEMINI_MODEL` 변수(기본값: `gemini-helium`, 자동 폴백: `gemini-2.5-flash`)를 추가할 수 있습니다.

### 3단계: GitHub Pages 켜기 및 첫 실행 테스트
1. 저장소 **Settings → Pages**에서 **Source**를 `Deploy from a branch`, Branch를 `main` / `/(root)`로 선택하고 **Save**를 누릅니다.
2. 1~2분 뒤 `https://<계정명>.github.io/<저장소명>/` 주소가 활성화됩니다. 이 주소를 PC 브라우저 북마크 바에 고정해 두세요.
3. 저장소 상단 **Actions → Daily AI · Engineering · Finance Briefing → Run workflow** 버튼을 눌러 수동으로 첫 업데이트가 정상 커밋되는지 바로 확인할 수 있습니다. 이후에는 매일 오전 7시경(KST) 자동 실행됩니다.

### 4단계: 스마트폰 홈 화면에 앱(PWA)으로 설치하기
- **Android (Chrome)**: 배포된 GitHub Pages 주소 접속 → 우측 상단 메뉴(`⋮`) 또는 앱 내 **연동 설정 → 홈 화면 앱 설치(PWA)** 선택
- **iPhone / iPad (Safari)**: 배포된 주소 접속 → 하단 공유 버튼 → **홈 화면에 추가** 선택
