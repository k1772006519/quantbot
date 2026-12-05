# ECC(everything-claude-code) 기준 감사·개선 보고서 — `quant-bot-ecc-test/`

작성 2026-11-15 · 대상 `quant-bot`의 **복사본**(원본 `quant-bot/`은 무변경) · 참고 저장소 `affaan-m/ECC` v2.2.3

---

## 0. 한 줄 요약

ECC의 보안·테스트·코드리뷰 규칙을 우리 봇에 그대로 대 보니 **실제 결함 5건**(비밀값 평문 저장, SQL 식별자 무검증, 목록 조회 무제한, 화면 HTML 미이스케이프, 브로커 실패 원인 유실)이 나왔고, **테스트를 먼저 쓰는 방식(TDD)** 으로 모두 고쳤습니다.
**테스트 504 → 532개 전부 통과**, bandit **MEDIUM 3건 → 0건**, ruff(F·E9) **33건 → 0건**, 커버리지 **84.9% → 85.1%**.

---

## 1. 원본 무결성 (절대 보존 확인)

| 확인 항목 | 값 |
|---|---|
| 작업 전 `quant-bot/data/trading.db` SHA-256 | `38fb8b553601f0ee2664db3018d64724cb0562e78c90fedacab435d8d94b7fb0` |
| 작업 후 `quant-bot/data/trading.db` SHA-256 | `38fb8b553601f0ee2664db3018d64724cb0562e78c90fedacab435d8d94b7fb0` (**동일**) |
| 작업 시작(19:33) 이후 `quant-bot/` 안에서 수정된 파일 | **0개** (`find -newermt`로 확인) |
| 복사본에서 3회 전체 테스트 실행 후 `quant-bot-ecc-test/data/trading.db` 해시 | 작업 전과 **동일** → 테스트가 실운용 DB를 건드리지 않음(v2.2 `QUANTBOT_DB` 가드가 실제로 동작) |

테스트는 전부 `tests/_support.py`의 `TempDBMixin`(임시 폴더 DB)으로만 실행됩니다.

---

## 2. ECC에서 실제로 가져온 것 (적용 근거)

| ECC 문서 | 우리가 취한 규칙 |
|---|---|
| `rules/common/security.md` | 하드코딩 시크릿 금지 · 입력 검증 · SQL 주입 방지 · 에러 메시지에 민감정보 금지 |
| `rules/python/security.md` | bandit 정적 보안 스캔 |
| `rules/common/testing.md` · `rules/python/testing.md` | 테스트 먼저(RED→GREEN→REFACTOR), 80% 커버리지, AAA 구조, 이름으로 행동 설명 |
| `rules/common/code-review.md` | 리뷰 체크리스트(시크릿·에러 처리·데드코드·무제한 쿼리·800줄 소프트 상한·CRITICAL/HIGH/MEDIUM 등급) |
| `rules/common/coding-style.md` | 실패는 조용히 삼키지 않는다 · 경계에서 검증 · 매직넘버 상수화 |
| `rules/python/coding-style.md` · `patterns.md` | 작은 모듈로 분리(테스트 가능한 순수 함수) |
| `.agents/skills/security-review` · `tdd-workflow` | 보안 리뷰 체크리스트, RED 게이트 확인 절차 |
| `commands/security-scan.md`(AgentShield) | **사용 불가** — Node/npx가 이 작업 환경에 없어 `npx ecc-agentshield`를 돌릴 수 없었음. 대신 ECC의 Python 보안 규칙이 지정한 **bandit**으로 같은 범주의 취약점(하드코딩 시크릿·SQL 문자열 조합·subprocess)을 스캔 |
| 에이전트·훅·스킬 프레임워크(`agents/`, `hooks/`, `.claude/`) | **가져오지 않음** — Claude Code 전용 실행 구조라 Streamlit 앱에 이식할 실익이 없음. 규칙(문서)만 적용 |

---

## 3. 감사 결과 — 실제로 고친 것 (모두 테스트 먼저 작성)

### 3-1. [HIGH] 비밀값이 주문·체결 원장에 **평문**으로 저장됐다

- **증거(수정 전 실측)**: v1.8 마스킹 가드는 `decision_logs`·`ai_reflections`·CSV 내보내기에만 걸려 있었고,
  `log_order(message=…)`, `update_order(message=…)`, `add_trade(reason=…)`, `log_safety_event(detail=…)`는 원문을 그대로 저장했습니다.
  ```
  order.message : HTTP 401 Authorization: Bearer sk-live-ABCDEF0123456789   ← 마스킹 안 됨
  trade.reason  : order failed key=sk-live-ABCDEF0123456789                ← 마스킹 안 됨
  ```
  대시보드 '최근 주문/차단 기록' 표는 `o["message"]`를 **그대로 출력**하므로 화면에도 노출됩니다(CSV만 마스킹).
- **수정**: `database._mask_text()`를 두고 저장 직전 4개 경로 모두 `security.mask_text()`를 통과시킴. 실패해도 원문 저장으로 되돌아가지 않고 예외를 던지지 않습니다(로그가 매매를 막지 않는다는 기존 원칙 유지).
- **테스트**: `tests/test_v23_ecc.py::TestSecretsNeverReachLedger` 7건(패턴 시크릿·설정 저장 시크릿·4개 저장 경로·정상 문구 보존).

### 3-2. [MEDIUM] `count_rows(table)`의 SQL 식별자 무검증 (bandit B608)

- **증거**: `SELECT COUNT(*) FROM {table}` — 테이블 이름을 f-string으로 그대로 결합. `count_rows("sqlite_master")`가 27을 반환, 임의 문자열도 조용히 통과.
- **수정**: ①이름 모양 정규식(`^[A-Za-z_][A-Za-z0-9_]*$`) ②`sqlite_master` 존재 확인을 모두 통과한 이름만 큰따옴표로 감싸 조회. 없으면 0.
- **함께 고친 것**: `update_order`는 허용 컬럼 화이트리스트를 **고정 SQL 조각 dict**(`ORDER_UPDATE_COLUMNS`)로 바꾸고, 모르는 필드는 **`ValueError`로 즉시 실패**. 예전에는 오타 필드를 조용히 무시해 체결 수량 반영이 소리 없이 사라질 수 있었습니다.
- **테스트**: `TestIdentifierWhitelist` 4건, `TestUpdateOrderContract` 5건(부분 저장 금지·값 바인딩·`'; DROP TABLE --` 무해 확인 포함). `update_order`는 이전까지 **직접 테스트가 하나도 없던** 함수입니다.

### 3-3. [MEDIUM] 목록 조회 `limit` 무검증 → 음수면 전 테이블 조회

- **증거**: SQLite는 `LIMIT -1`을 '제한 없음'으로 해석. `get_orders(-1)`이 30건 전부 반환, `get_orders(None)`/`get_orders("abc")`는 `TypeError`/`ValueError`로 화면이 죽었습니다.
- **수정**: `_clamp_limit(value, default, maximum=5000)` 도입 → 음수·0·None·문자열은 기본값, 과대값은 5000으로 상한. `get_orders / get_trades / get_snapshots / get_reflections / get_deposits / get_safety_events / get_decision_logs / get_unresolved_orders` 8개 함수에 적용.
- **테스트**: `TestListLimitGuards` 5건(60건을 넣고 `get_orders(-1)`이 50건인지 확인).

### 3-4. [MEDIUM] 대시보드 HTML 미이스케이프 (XSS 표면)

- **증거**: `st.markdown(f"""…{ai['provider']}…{ai['status']}…""", unsafe_allow_html=True)` — LLM 공급자 이름·오류 문구는 외부 문자열인데 그대로 HTML에 들어갔습니다.
- **수정**: `security.escape_html()` 추가, 카드 HTML을 순수 함수 `ui_html.ai_card_html()`로 분리(`ui_html.py`, 39줄)해 앱에서는 한 줄로 호출. 레이아웃 마크업은 그대로, 신뢰할 수 없는 값만 이스케이프.
- **테스트**: `TestHtmlEscape` 3건 + `TestAiCardEscaping` 2건(`<script>`·`<img onerror>`가 태그로 살아나지 않는지, 레이아웃은 유지되는지).

### 3-5. [LOW] 토스 브로커 재시도 — 마지막 실패 원인 유실

- **증거**: `_request`가 `last_exc`를 만들어 두고도 최종 예외에 연결하지 않아(`raise ... from` 없음), 타임아웃·DNS·TLS 원인이 사라지고 5xx의 HTTP 상태도 `raw`에 남지 않았습니다.
- **수정**: `_raise_chained()`로 원인 예외를 연결, 5xx면 `raw["http_status"]` 기록(미확정 주문 재대조에 쓰는 단서).
- **테스트**: `TestTossRetryContext` 2건(`__cause__`가 `RequestException`, `raw["http_status"] == 503`).

### 3-6. [LOW] 조용한 예외 삼킴 2곳 / 데드코드·중복 정리

- `database.init_db()`의 `seed_settings_from_env()` 실패 → `logging` 경고로 남김(설정 미반영을 알 수 없던 문제).
- `safety.apply_risk_profile()`의 안전장치 이벤트 기록 실패 → 경고 로그(비밀값 마스킹 후).
- 데드코드 제거: `engine.apply_fill`의 미사용 `params`, `backtester._true_range`의 미사용 `c`, `kis_broker.get_positions`의 미사용 `rows`, `preflight`의 미사용 `os` import, `safety`의 `field` 이름 섀도잉 3곳, 의미 없는 f-string 12곳.
- 테스트 위생: 중복 dict 키 2곳(`live_unlock_TOSS/KIS`가 두 번), 미사용 변수·import 12건 정리.
- ⚠️ 배포 패키지 검사 테스트(`test_requirements_cover_third_party_imports`)의 **로컬 모듈 목록에 `ui_html` 추가** — 새 모듈을 등록한 것이지 기대값을 낮춘 것이 아닙니다.

---

## 4. 검증 결과 (수정 후)

| 항목 | 원본 `quant-bot/` | `quant-bot-ecc-test/` |
|---|---|---|
| 테스트 | **504 passed** (81초) | **532 passed** (73초) — 신규 28건 포함, 실패 0·건너뜀 0 |
| 커버리지(pytest-cov) | 84.9% (13,350문장 / 2,019미포함) | **85.1%** (13,602문장 / 2,025미포함). 신규 코드 `ui_html.py` 100%, `test_v23_ecc.py` 99% |
| bandit | 33건 (MEDIUM 3, HIGH 0) | **29건 (MEDIUM 0, HIGH 0)** — 남은 29건은 전부 LOW 오탐/의도된 사용 |
| ruff `F,E9` | 33건 | **0건** |
| 원본 대비 변경 | — | 파일 21개 수정 + 신규 3개(`ui_html.py`, `tests/test_v23_ecc.py`, 이 보고서), 합계 +181 / −84줄 |

남은 bandit LOW 29건의 성격(고치지 않은 이유):
- `B110`(11건) try/except/pass — 앱 종료·프로세스 정리·AI 사용량 집계 등 "실패해도 매매에 영향 없는" 경로, 그리고 경보 출력기 자체의 가드(1건). (2건은 위 3-6에서 경고 로그로 바꿈: `seed_settings_from_env`, `apply_risk_profile` 이벤트 기록)
- `B105`(7건) 하드코딩 패스워드 오탐 — `'✅'`, `'/oauth2/token'`, 설정 키 이름 등 문자열.
- `B603/B607`(6건) `subprocess` — `taskkill`·`sys.executable` 고정 인자(사용자 입력 없음).
- `B112`(3건) `except: continue` — 손상된 캐시 행 건너뛰기(의도).
- `B311`(1건) `random.Random(seed)` — 백테스트 부트스트랩(암호 용도 아님).
- `B404`(1건) `subprocess` 모듈 import.

---

## 5. 고치지 않고 **보고만** 하는 것 (다음 단계 후보)

| 등급 | 항목 | 근거 |
|---|---|---|
| MEDIUM | 파일 크기 소프트 상한(800줄) 초과 — `database.py` 2,359줄, `app.py` 2,304줄, `engine.py` 1,479줄 | ECC `code-review.md`·`coding-style.md`. 지금 쪼개면 회귀 위험이 커서 이번 범위에서 제외. 다음 버전에서 `database` → `db_orders/db_positions/db_settings` 분리 제안 |
| MEDIUM | `app.py` 커버리지 61%, `bot_runner.py` 41% | UI·데몬 루프는 Streamlit/프로세스 의존. `bot_runner`의 사이클 함수를 순수 함수로 떼어내면 80%까지 올릴 수 있음 |
| LOW | 남은 `# nosec B608` 3곳 | 모두 화이트리스트/고정 조각/'?' 자리표시자만 쓰는 자리 — 근거를 주석으로 남김 |
| LOW | AgentShield 미실행 | Node/npx 부재. 사용자 PC(윈도우)나 CI에서 `npx ecc-agentshield scan --path .`로 별도 확인 가능 |

---

## 6. 이득이 있었나? (객관 평가)

**있음.** 다만 성격을 나눠 보면:

1. **보안(실질 이득)** — 가장 값어치 있는 부분. ①브로커 오류 원문에 섞인 API 키·토큰이 DB와 대시보드에 남던 경로를 막았고, ②SQL 식별자 주입 표면을 구조적으로 제거했으며, ③외부 문자열이 화면 HTML로 실행되던 표면을 없앴습니다. 셋 다 "지금 당장 터지는 버그"는 아니지만, 실계좌·실키로 돌리는 프로그램에서 **사고가 났을 때 피해가 커지는 종류**입니다.
2. **안정성(작지만 확실)** — 음수/문자 limit로 화면이 죽거나 전 테이블을 읽던 문제, 오타 필드가 조용히 무시되던 문제, 재시도 실패 원인이 사라지던 문제를 없앴습니다.
3. **유지보수(측정 가능)** — ruff 33→0건, `update_order` 등 무테스트 함수 5건 테스트 확보, 카드 HTML이 순수 함수로 분리되어 테스트 가능.
4. **비용** — 실운용 동작(주문·손절·예산·쿨다운 로직)은 **한 줄도 바꾸지 않았습니다**. 바뀐 것은 저장 직전 마스킹, 조회 상한, 검증·예외 처리, 화면 문자열 처리뿐이고 504개 기존 테스트가 그대로 통과하는 것이 그 증거입니다.
5. **한계** — 성능 개선은 없습니다(문제를 찾지 못함). 파일 분할·UI 테스트는 하지 않았습니다(위 5장).

---

## 7. 재현 명령

```bash
# 원본 무결성
sha256sum quant-bot/data/trading.db

# 복사본 전체 테스트(임시 DB만 사용)
cd quant-bot-ecc-test && python3 -m pytest tests -q

# 정적 점검
python3 -m ruff check . --select F,E9
python3 -m bandit -r . -x ./tests

# 커버리지
python3 -m pytest tests -q --cov=. --cov-report=term
```
