# AGENTS.md — smart-city-gis

이 저장소에서 작업하는 모든 AI 에이전트(Claude Code, Codex, Gemini CLI, Cursor, OpenCode 등)와 외부 위임(Manus)은 이 파일의 규칙을 따른다.
상위 공용 원칙(역할 분담·안전 규칙)은 공용 멀티 에이전트 규칙서(Orca + Manus v2)를 압축해 아래 "멀티 에이전트 작업 규칙"에 실었고, **저장소 고유 규칙이 우선한다.**

## 저장소 한 줄 요약
- GIS 기반 도시 분석 — 보행성(walkability), 2SFCA 접근성, 등시권, 15분 도시 점수. 강남구 실데이터 대시보드(GitHub Pages)와 PyPI 패키지 `smartcity-gis`.
- Python 3.11+ · 패키지 `smartcity_gis` (`src/smartcity_gis/`) · 공개 저장소 · 기본 브랜치 `main`.

## 디렉터리 지도
| 경로 | 역할 | 수정 |
|---|---|---|
| `src/smartcity_gis/` | `accessibility`, `api_clients`(NSDI·V-World·KOSIS 키), `boundary`, `geometry`, `spatial_stats`, `visualization`, `walkability` | 허용 |
| `tests/` | pytest — `test_osm_collector`, `test_network_isolation`, `test_robustness_lisa`, `test_readme_figures` 등 | 허용 (동작 변경 시 필수) |
| `scripts/` | `fetch_osm_data.py`, `build_dashboard.py`, `robustness_analysis.py` | 허용 |
| `docs/*.md`, `docs/research/robustness.md`, `README.md`, `CHANGELOG.md`, `CITATION.cff` | 설계·데이터 사전·연구 문서 | 허용 (동작 변경 시 함께 갱신) |
| `docs/dashboard/` (`index.html`, `data/*.csv|geojson|json`) | **대시보드 빌드 산출물** (Pages 배포) | 직접 편집 금지 — `build_dashboard.py`로 재생성 |
| `data/actual/`, `data/sample/` | OSM·경계 스냅샷 GeoJSON, walk graph | 직접 편집 금지 — 수집·빌드 스크립트로만 재생성 |
| `docs/index.html` | 대시보드로 리다이렉트하는 정적 페이지 | 원칙적으로 수정 금지 |
| `.github/workflows/` | CI·Pages·PyPI·OSM 대시보드 월간 갱신 | **변경은 제안만** (사용자 승인) |
| `.env`, `data/raw`, `data/interim`, `data/processed`, `results/`, `dist/` | gitignored | 커밋 금지 |

## 실행 · 검증 명령
```bash
pip install -e ".[dev]"                 # dev: pytest, black, ruff(0.17.x 고정), mypy, libpysal, esda 등
ruff check src tests                    # CI 1단계 — 반드시 통과
pytest tests/ -v                        # CI 2단계 (Python 3.11·3.12 매트릭스)
```
- CI(`.github/workflows/ci.yml`): ubuntu + GDAL 설치 → `pip install -e ".[dev]"` → ruff → `pytest tests/ -v`. **현재 CI에는 커버리지 게이트가 없다**(로컬에서 `pytest --cov`로 참고 확인은 가능).
- `ruff` 설정: line-length 100, target py311, select `E,F,W,I,UP,B,SIM`, ignore `E741`(`O` 원점 표기). `docs/dashboard`·`notebooks`는 제외, `scripts/build_dashboard.py`·`tests/*`는 일부 규칙 완화.
- `pages.yml`: `docs/**` 변경이 `main`에 push되면 Pages 배포 후 대시보드 HTML에 `"Smart City GIS"`·`"walkability"` 문자열이 있는지 검증한다(문구 변경 시 이 검증과 함께 확인).
- `update-osm-dashboard.yml`: 매월 1일 19:17 UTC + 수동 실행 — `scripts/fetch_osm_data.py --source geofabrik` → `scripts/build_dashboard.py` → `data/actual`, `docs/dashboard/index.html`, `docs/dashboard/data`를 봇 커밋. **수동으로 같은 파일을 만들지 말고 스크립트로 재생성한다.**
- `publish.yml`: GitHub Release 발행 시 Python 3.11·3.12 테스트 → PyPI 업로드(Trusted Publishing). **버전 올리기·릴리스·배포는 사용자 승인 후에만.**
- 테스트는 네트워크 없이 통과해야 한다(OSM 수집은 모킹·저장 스냅샷 사용).

## 코드 규칙
- Python ≥ 3.11, 공개 함수는 타입 힌트 유지(PUBLIC API 시그니처 변경은 제안 후 확인).
- 의존성: 코어는 geopandas·shapely·pyproj·pandas·numpy·scipy·networkx·requests·python-dotenv. 무거운 `osmnx`/`pandana`(`network`), 시각화(`viz`), 공간통계(`stats`)는 extras로만. 의존성 추가·버전 변경은 사용자 확인.
- 좌표계·거리 정의는 `docs/crs_reference.md`·`docs/network_distance.md`를 따르고, 결과 표는 출처(OSM 추출일, geofabrik 스냅샷)와 방법 버전을 함께 남긴다.
- PR 체크리스트(`.github/PULL_REQUEST_TEMPLATE.md`): 로컬 `pytest tests/ -v`·`ruff` 통과, 타입 힌트, README "구현 현황" 표 갱신, 자격 증명·개인정보·원시 API 응답 미커밋, 데이터 수집 창·CRS·재생성 방법 기재.
- 공개 수치나 문구를 바꾸면 `tests/test_readme_figures.py`와 README·대시보드 문구·수치가 서로 맞는지 확인한다.

## 데이터 · 시크릿
- 환경변수: `NSDI_API_KEY`, `VWORLD_API_KEY`, `KOSIS_API_KEY` (있으면), `OVERPASS_ENDPOINTS`(선택). 실제 키는 `.env`(gitignored) 또는 GitHub Actions Secret에만.
- `.env.example`은 현재 없다 — 필요하면 사용자 확인 후 추가.
- 원시 API 응답·인증키·개인정보를 코드·테스트 픽스처·로그·커밋에 넣지 않는다. 키 존재 여부는 `[ -n "$VAR" ]`로만 확인.
- 스냅샷(`data/actual`, `docs/dashboard/data`)은 봇이 커밋한다. 수동 재생성 결과를 커밋하려면 사용자 승인을 받고, 봇 커밋과 충돌하지 않게 최신 `main` 위에서 작업한다.

## 방법론 · 수치 규율
- 통계 검정(LISA·Benjamini-Hochberg·Moran 등) 로직이나 컷오프를 바꾸면 수치·참고문헌 출처와 민감도(예: `robustness_analysis.py`의 `lisa_edge_sensitivity`)를 문서·PR 본문에 남긴다.
- 계수·p값·점수·클러스터 수치를 보고할 때는 실행 로그·생성 스크립트를 근거로 한다. 표·본문 수치가 어긋나면 고치지 말고 "표 N vs 본문 M"으로 보고한다.
- 출처가 확인되지 않은 문헌·수치는 지어내지 않는다. `docs/research/robustness.json`은 스크립트가 생성한 값만 담는다.

## Git · PR
- 기본 브랜치 `main`. 브랜치 이름은 `docs/…`, `feat/…`, `fix/…` 형식. 커밋은 Conventional Commits(`feat:`, `fix:`, `docs:`, `data:`, `chore:`).
- `CHANGELOG.md`를 동작 변경 시 갱신한다(`[Unreleased]` 절).
- **사용자 승인 없이 `git push`, PR 생성·머지, 릴리스·PyPI 배포, 브랜치 삭제 금지.** 열린 PR이 있는 파일(현재 `CHANGELOG.md` 등)을 고칠 때는 열린 PR과의 충돌을 먼저 확인한다.
- PR 본문에는 변경 요약 / 검증(명령과 결과, 미실행은 "미실행") / 남은 리스크를 적는다.

## 멀티 에이전트 작업 규칙 (Orca)
| 에이전트 (Orca ID) | 이 저장소에서 맡기는 일 |
|---|---|
| Claude Code (`claude`) — 조정자 | 작업 분해, 최종 리뷰, 머지 판단, 커밋·PR 준비(사용자 승인 후) |
| Codex (`codex`) — 분석 워커 | GIS·공간통계 구현, 테스트, 디버깅, 리팩터링 |
| Gemini CLI (`gemini`) — 문서 워커 | README·docs·CHANGELOG 정합성 대조, 긴 문서 요약·교정 |
| Grok·Cursor·OpenCode | 트렌드 검토(Grok), 빠른 패치(Cursor/OpenCode). 민감 계정·결제·외부 발신 금지 |
| Manus (MCP `manus`, `target=sandbox`) | 외부 자료·학술 동향 조사만. 저장소 내 검색·수정에는 호출하지 않는다(크레딧 보호) |

- 병렬 PR 리뷰는 코드 워커(정확성·테스트)와 문서 워커(문서·일관성)를 나눠 돌리고, **GitHub 코멘트·리뷰 등록은 사용자 승인 후에만** 한다.
- 동시 작업 시 워커마다 **별도 `git worktree`**를 쓰고, 같은 파일을 두 워커가 동시에 고치지 않는다.
- 위임 양식: `[목표]` / `[범위]` / `[금지]` / `[검증]` / `[종료 조건]`. 보고 양식: `결론` / `수정 파일` / `실행한 검증: 명령 → 결과` / `남은 리스크·확인 필요`.
- 권한 프롬프트·결제·본인인증을 에이전트가 대신 승인하지 않는다. `MANUS.md`·`AGENTS.md`는 위임 시 첨부될 수 있으므로 비밀값을 적지 않는다.

## 참고 문서
- `README.md` — 개요, 구현 현황, 대시보드
- `docs/ARCHITECTURE.md`, `docs/data_dictionary.md`, `docs/crs_reference.md`, `docs/network_distance.md`
- `docs/research/robustness.md` — LISA·엣지 민감도
- `SECURITY.md` — 취약점 신고 절차(공개 이슈 금지)
