# 온라인 서점 신간 추천 뉴스레터 에이전트

Book Riot의 친근하고 전문적인 큐레이션 톤을 벤치마킹해 **수집 → 선별 → 요약/인사이트 → 자동 검수 → 발행**의 5단계 파이프라인을 자동화하는 Python 프로젝트입니다.

기획 의도, 소스 채택표, 선별/검수 로그 요약, 전체 구조도 및 실행 기록은 [REPORT.md](REPORT.md)에서 확인할 수 있습니다.

## 5단계 파이프라인 구조

1. **수집 (`collector.py`, `sources/`)**
   - API 키 없이 즉시 수집 가능한 3개 기본 소스: `yes24`(`robots.txt` 준수), `bookriot_rss`(영문 피드 `<content:encoded>` + 태그 보존), `aladin_rss`(6개 분야 순수 책소개·ISBN-13·정가)
   - 추가 선택 어댑터: `aladin`, `naver`, `google_books`, `nyt_books_rss`, `fivebooks_rss`, `bookbrowse_rss`, `publishers_weekly_rss`
   - 공통 딕셔너리 정규화 및 ISBN(1차) → 제목(2차) 중복 병합
2. **선별 (`selector.py`)**
   - 10점 만점 채점(적합성·트렌드 4점 / 흥미 키워드 3점 / 소개 구체성 3점), 단순 할인·잡담·수험서 제외, 소스 다양성 확보
   - 선정·탈락 전 항목과 점수·이유를 `data/selected/selection_log.json`에 저장
3. **요약/인사이트 (`summarizer.py`)**
   - Book Riot 스타일 한국어 번역·큐레이션(한 줄 추천사 / 3줄 이내 요약 / 독자 인사이트 / 검수용 원문 근거 문장)
   - Book Riot 요약이 짧거나 절단(`...`)된 경우 `robots.txt` 확인 후 원문 `<article>` 본문을 근거 전용으로 추가 보강
4. **자동 검수 (`reviewer.py`)**
   - 코드 검수(제목·저자·출판사·출처·URL 일치 및 원문 인용문 검증) + LLM 검수(할루시네이션·지어낸 책 제목/수상/통계 검출)
   - 탈락 시 사유 반영 최대 2회 재작성, 최종 실패 건만 건너뛰기(`skipped=true`), 결과를 `data/reviewed/verification_log.json`에 저장
5. **발행 (`publisher.py`)**
   - Discord 웹훅(`embeds`), Slack 웹훅(`blocks`), 이메일(SMTP) 지원 및 검수 통과 0건 시 안전 중단

## 시작하기

```bash
# 1. 환경변수 파일 생성 (.env는 Git에 추적되지 않음)
cp .env.example .env

# 2. 가상환경 생성 및 패키지 설치
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. 1~5단계 통합 실행 (미리보기 및 로컬 아카이브 저장)
python newsletter.py --top-k 4 --max-yes24-per-cat 6

# 4. 실제 Discord/Slack/Email 웹훅 발송 (.env 설정 후)
python newsletter.py --channel discord --send

# 5. 4단계 의도적 오류/할루시네이션 검출 자가 테스트
python newsletter.py --test-review

# 6. 단위 테스트 실행
pytest -v
```

## 보안 주의사항

- 모든 API 키와 웹훅 주소는 `.env` 파일에만 저장하세요.
- `.gitignore`에 `.env`, `.env.*` (`.env.example` 제외), 키 파일, 런타임 산출물(`data/*/*`)이 등록되어 있어 GitHub에 실수로 올라가는 것을 방지합니다.
