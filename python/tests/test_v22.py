"""
v2.2 감사(Audit) · 완성도 폴리싱 회귀 테스트
==============================================
1) 윈도우 원클릭 .bat — v2.1 에서 streamlit 점검 뒤 오류 안내 블록이 그대로 붙어 있어
   정상 설치 환경에서도 대시보드가 열리지 않던 폴스루 버그의 재발 방지.
   (CRLF·UTF-8·chcp 65001·포트 인자 검증·goto 라벨 존재까지 함께 확인)
2) AI 공급자 쿨다운 — 429(Retry-After 포함)·5xx·연결 실패·인증 오류 뒤에는 같은 공급자를
   건너뛰고 다른 공급자/룰베이스로 넘어간다. 키 저장(clear_cooldowns)으로 즉시 해제된다.
3) 환율 폴백 신선도 — 실시간(YAHOO) / 캐시(CACHED) / 기본값(DEFAULT)을 source·as_of·
   age_min·stale 로 구분한다.
4) 서머타임 판정 — 월(月)만 보던 예전 규칙이 틀리던 3월 1~7일·11월 1일 새벽을 기준일로 검증.
5) 프리플라이트 입력 검증 — 0원·음수·글자 금액과 잘못된 티커를 브로커 호출 전에 막는다.
6) SQLite 동시성 — WAL 확인, 병렬 쓰기, init_db 동시 실행(마이그레이션 경합).
"""

import os
import sys
import threading
import time
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, bat_block_paren_problems  # noqa: E402

import ai_agent          # noqa: E402
import database as db     # noqa: E402
import diagnostics       # noqa: E402
import market_data       # noqa: E402
import preflight         # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATS = ("1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat", "3-자동매매_백그라운드_시작.bat")


def bat_path(name):
    """배포본(.bat)과 메일 첨부본(.bat.txt) 둘 다 허용한다.

    사용자가 메일에 담긴 압축을 풀면 .bat 은 .bat.txt 로 들어 있고, 필요한 것만
    직접 .bat 로 이름을 바꿔 쓴다. 그래서 설치기 내부 테스트가 파일 이름 때문에
    빨간불을 띄우면 안 된다. 둘 다 없으면 None.
    """
    for cand in (name, name + ".txt"):
        path = os.path.join(ROOT, cand)
        if os.path.exists(path):
            return path
    return None


def bat_text(name):
    """실행 파일 본문. 파일이 아예 없으면(사용자가 지운 경우) 테스트를 건너뛴다."""
    path = bat_path(name)
    if path is None:
        raise unittest.SkipTest(f"{name} / {name}.txt 가 없어 배포 검사를 건너뜁니다")
    with open(path, "rb") as f:
        return f.read().decode("utf-8")


# ---------------------------------------------------------------------------
# 1) 원클릭 .bat
# ---------------------------------------------------------------------------
class TestBatLaunchers(unittest.TestCase):
    def test_bats_are_crlf_utf8_with_codepage(self):
        for name in BATS:
            path = bat_path(name)
            if path is None:
                raise unittest.SkipTest(f"{name} 없음 — 배포 검사 건너뜀")
            with open(path, "rb") as f:
                raw = f.read()
            raw.decode("utf-8")                       # UTF-8 로 읽혀야 한다
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), f"{name}: CRLF 아님")
            self.assertIn(b"chcp 65001", raw, f"{name}: 코드페이지 설정 없음")

    def test_dashboard_bat_does_not_abort_after_healthy_check(self):
        """v2.1 회귀: streamlit 정상 설치 → '가상환경 손상' 오류로 exit /b 1 되던 문제."""
        text = bat_text("2-AI_트레이딩봇_실행.bat")
        lines = [l.strip() for l in text.splitlines()]
        idx = next(i for i, l in enumerate(lines) if 'import streamlit' in l)
        after = [l for l in lines[idx + 1:] if l and not l.startswith("rem")]
        self.assertTrue(after[0].startswith("if errorlevel 1 goto :NO_STREAMLIT"),
                        f"streamlit 실패는 설치 안내로 보내야 한다: {after[0]}")
        # 점검 직후에 오류 안내(echo/pause/exit)가 끼어 있으면 정상 환경에서도 종료된다
        self.assertFalse(after[1].startswith("echo [오류]"),
                         f"점검 직후 오류 블록이 실행된다(폴스루): {after[1]}")

    def test_dashboard_bat_validates_port_argument(self):
        text = bat_text("2-AI_트레이딩봇_실행.bat")
        # v2.2 핫픽스: 숫자 검증을 블록 안 findstr 파이프에서 블록 밖 서브루틴으로 옮겼다.
        self.assertIn("call :CHECK_PORT", text)
        self.assertIn('for /f "delims=0123456789"', text)    # 숫자 아닌 글자 거부
        self.assertIn("GTR 65535", text)                   # 포트 범위
        self.assertNotIn('if not "%1"=="" set "PORT=%1"', text)

    def test_all_goto_labels_exist(self):
        for name in BATS:
            text = bat_text(name)
            labels = {l.strip()[1:].split()[0].upper()
                      for l in text.splitlines() if l.strip().startswith(":")
                      and not l.strip().startswith("::") and len(l.strip()) > 1}
            gotos = set()
            for line in text.splitlines():
                low = line.strip().lower()
                if low.startswith("goto :"):
                    gotos.add(line.strip().split(":", 1)[1].split()[0].upper())
            missing = gotos - labels
            self.assertFalse(missing, f"{name}: 없는 라벨로 이동 {missing}")

    def test_bats_declare_current_version(self):
        for name in BATS:
            text = bat_text(name)
            self.assertIn("v2.5", text, f"{name}: 버전 표기 갱신 필요")
            self.assertNotIn("v2.1", text, f"{name}: v2.1 표기가 남아 있음")

    # --- 2026-11-15 재배포: "1단계부터 안 된다" 원인 제거 확인 -----------------
    def test_bats_do_not_use_delayed_expansion(self):
        """지연 확장이 켜져 있으면 폴더 경로의 ! 가 변수로 해석되어 값이 깨진다."""
        for name in BATS:
            text = bat_text(name)
            self.assertNotIn("EnableDelayedExpansion", text, f"{name}: 지연 확장 제거 필요")

    def test_installer_never_closes_silently_and_finds_python_anywhere(self):
        text = bat_text("1-클릭_자동설치.bat")
        self.assertIn("call :MAIN", text)          # 어떤 오류에서도 창이 유지되는 구조
        self.assertIn("설치로그.txt", text)         # 단계별 기록 남기기
        self.assertIn("%LOCALAPPDATA%", text)       # PATH 밖 설치본 탐색
        self.assertIn("winget", text)               # 파이썬이 없을 때 선택지
        self.assertIn("--no-cache-dir", text)       # pip 실패 시 재시도
        self.assertIn("--retries", text)            # 타임아웃·재시도 명시
        self.assertIn("ensurepip", text)            # 반쯤 만들어진 .venv 복구

    def test_mail_rename_guide_is_shipped(self):
        """메일용 압축은 .bat → .bat.txt 로 들어간다 — 이름 바꾸기 안내가 같이 가야 한다.

        안내문(0-먼저_읽어주세요.txt)은 사용자가 읽고 지울 수 있다. 그럴 때 이 검사는
        건너뛴다 — 일반 설치 환경이 빨간불이 되는 이유가 되면 안 된다.
        """
        path = os.path.join(ROOT, "0-먼저_읽어주세요.txt")
        if not os.path.exists(path):
            raise unittest.SkipTest("0-먼저_읽어주세요.txt 없음 — 배포 패키지 검사 건너뜀")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(".bat.txt", text)
        self.assertIn("F2", text)
        self.assertIn("1-클릭_자동설치.bat", text)

    # --- 2026-11-15 핫픽스: "CMD 창이 잠깐 떴다가 바로 닫힘" 재발 방지 ---------
    def test_no_unescaped_parentheses_inside_blocks(self):
        """if (...)·for (...) 블록 안에 이스케이프 안 된 괄호가 있으면 cmd 가 파일 전체를
        문법 오류로 중단한다 — pause 에도 닿지 못하고 창만 사라진다(실제 사고).

        cmd 는 블록을 실행 전에 통째로 파싱하므로 조건이 거짓이어도(인자 없이 더블클릭)
        똑같이 죽는다. 그래서 이 검사는 실행 경로와 무관하게 모든 블록을 본다.
        """
        for name in BATS:
            problems = bat_block_paren_problems(bat_text(name))
            self.assertEqual(problems, [],
                             f"{name}: cmd 파서 오류 위험 {problems[:3]}")

    def test_dashboard_bat_never_echoes_parens_inside_block(self):
        """v2.2 사고 지점(포트 안내 echo) 재현 — 블록 안 echo 에 괄호가 없어야 한다."""
        text = bat_text("2-AI_트레이딩봇_실행.bat")
        for line in text.splitlines():
            s = line.strip()
            if s.lower().startswith("echo") and ("PORT" in s or "포트" in s):
                self.assertNotIn("(", s, f"블록 안에서 위험한 echo: {s}")
                self.assertNotIn(")", s, f"블록 안에서 위험한 echo: {s}")

    def test_dashboard_bat_validates_port_without_block_parens(self):
        text = bat_text("2-AI_트레이딩봇_실행.bat")
        self.assertIn("call :CHECK_PORT", text)          # 검증은 블록 밖 서브루틴
        self.assertIn(":CHECK_PORT_BAD", text)
        self.assertNotIn("echo(%~1|", text)             # 블록 안 echo( 트릭 제거


# ---------------------------------------------------------------------------
# 2) AI 공급자 쿨다운
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, code=200, payload=None, text="", headers=None):
        self.status_code = code
        self._payload = payload if payload is not None else {}
        self.text = text or str(self._payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


class TestAICooldown(BaseTest):
    def setUp(self):
        super().setUp()
        ai_agent.clear_cooldowns()
        db.set_settings({"cloud_api_key": "test-key-123456", "use_local_ai": "false",
                         "cloud_base_url": "https://cloud.example/api/v1"})

    def tearDown(self):
        ai_agent.clear_cooldowns()
        super().tearDown()

    def test_429_sets_cooldown_and_skips_next_call(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(url)
            return _Resp(429, text="rate limited", headers={"Retry-After": "42"})

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            ok, msg = ai_agent.call_llm([{"role": "user", "content": "hi"}])
            self.assertFalse(ok)
            self.assertIn("429", msg)
            cooldowns = ai_agent.provider_cooldowns()
            self.assertEqual(len(cooldowns), 1, cooldowns)
            self.assertAlmostEqual(cooldowns[0]["remaining_s"], 42, delta=3)

            # 두 번째 호출은 네트워크를 다시 때리지 않고 쿨다운을 알려 준다
            before = len(calls)
            ok2, msg2 = ai_agent.call_llm([{"role": "user", "content": "hi"}])
            self.assertFalse(ok2)
            self.assertEqual(len(calls), before, "쿨다운 중에는 호출하면 안 된다")
            self.assertIn("쿨다운", msg2)

    def test_connection_failure_sets_short_cooldown(self):
        import requests

        with mock.patch("ai_agent.requests.post", side_effect=requests.Timeout("down")):
            ok, msg = ai_agent.call_llm([{"role": "user", "content": "hi"}])
        self.assertFalse(ok)
        self.assertIn("통신 실패", msg)
        cd = ai_agent.provider_cooldowns()
        self.assertEqual(len(cd), 1)
        self.assertLessEqual(cd[0]["remaining_s"], ai_agent.COOLDOWN_CONNECTION + 1)
        self.assertIn("연결", cd[0]["reason"])

    def test_auth_error_cooldown_is_longer(self):
        with mock.patch("ai_agent.requests.post", return_value=_Resp(401, text="bad key")):
            ai_agent.call_llm([{"role": "user", "content": "hi"}])
        cd = ai_agent.provider_cooldowns()
        self.assertEqual(len(cd), 1)
        self.assertGreater(cd[0]["remaining_s"], ai_agent.COOLDOWN_RATE_LIMIT)
        self.assertIn("인증", cd[0]["reason"])

    def test_local_failure_falls_back_to_cloud_same_call(self):
        db.set_settings({"use_local_ai": "true", "ai_chain": "local_first",
                         "local_ai_url": "http://localhost:11434/v1",
                         "cloud_base_url": "https://cloud.example/api/v1"})
        import requests
        hits = []

        def fake_post(url, headers=None, json=None, timeout=None):
            hits.append(url)
            if "localhost" in url:
                raise requests.Timeout("ollama down")
            return _Resp(200, {"choices": [{"message": {"content": "OK"}}],
                               "usage": {"total_tokens": 7}})

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            ok, content = ai_agent.call_llm([{"role": "user", "content": "hi"}])
            self.assertTrue(ok, content)
            self.assertEqual(content, "OK")
            self.assertEqual(len(hits), 2, "로컬 실패 → 클라우드 폴백이 같은 호출에서 일어나야 한다")
            # 다음 호출은 로컬을 건너뛰고 클라우드만 부른다
            ok2, _ = ai_agent.call_llm([{"role": "user", "content": "hi"}])
            self.assertTrue(ok2)
            self.assertIn("cloud.example", hits[-1])
            self.assertEqual(sum("localhost" in h for h in hits), 1)

    def test_clear_cooldowns_unblocks(self):
        with mock.patch("ai_agent.requests.post", return_value=_Resp(503, text="server")):
            ai_agent.call_llm([{"role": "user", "content": "hi"}])
        self.assertTrue(ai_agent.provider_cooldowns())
        ai_agent.clear_cooldowns()
        self.assertEqual(ai_agent.provider_cooldowns(), [])
        with mock.patch("ai_agent.requests.post",
                        return_value=_Resp(200, {"choices": [{"message": {"content": "OK"}}]})):
            ok, content = ai_agent.call_llm([{"role": "user", "content": "hi"}])
        self.assertTrue(ok)

    def test_key_override_ignores_cooldown(self):
        with mock.patch("ai_agent.requests.post", return_value=_Resp(429, text="rate limited")):
            ai_agent.call_llm([{"role": "user", "content": "hi"}])
        self.assertTrue(ai_agent.provider_cooldowns())
        with mock.patch("ai_agent.requests.post",
                        return_value=_Resp(200, {"choices": [{"message": {"content": "OK"}}]})):
            ok, content = ai_agent.call_llm([{"role": "user", "content": "hi"}],
                                           key_override="another-key-123456",
                                           base_url_override="https://cloud.example/api/v1")
        self.assertTrue(ok, content)

    def test_success_does_not_leave_cooldown(self):
        with mock.patch("ai_agent.requests.post",
                        return_value=_Resp(200, {"choices": [{"message": {"content": "OK"}}]})):
            ok, _ = ai_agent.call_llm([{"role": "user", "content": "hi"}])
        self.assertTrue(ok)
        self.assertEqual(ai_agent.provider_cooldowns(), [])

    def test_status_banner_reports_cooldown(self):
        with mock.patch("ai_agent.requests.post", return_value=_Resp(429, text="rate limited")):
            ai_agent.call_llm([{"role": "user", "content": "hi"}])
        with mock.patch.object(ai_agent, "test_local_connection", return_value=(False, "꺼짐")):
            status = ai_agent.get_ai_system_status()
        self.assertTrue(status["cooldowns"])
        self.assertIn("쿨다운", status["status"])
        self.assertIn("active_model", status)

    def test_analyze_skips_llm_when_headlines_empty(self):
        db.set_settings({"cloud_api_key": "test-key-123456", "use_local_ai": "false"})
        with mock.patch("ai_agent.requests.post") as post:
            res = ai_agent.analyze_news_sentiment("AAPL", [{"title": "   ", "publisher": ""}])
        post.assert_not_called()
        self.assertEqual(res["engine"], "RULE")
        self.assertIn("생략", res.get("llm_error", ""))


# ---------------------------------------------------------------------------
# 3) 환율 폴백 신선도
# ---------------------------------------------------------------------------
class TestExchangeRateFallback(unittest.TestCase):
    def setUp(self):
        market_data.clear_cache()

    def tearDown(self):
        market_data.clear_cache()

    def test_live_value_is_marked_fresh(self):
        payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 1350.5,
                                                  "previousClose": 1340.0}}]}}
        with mock.patch.object(market_data, "_get_json", return_value=payload):
            data = market_data.fetch_exchange_rate(use_cache=False)
        self.assertEqual(data["source"], "YAHOO")
        self.assertFalse(data["stale"])
        self.assertEqual(data["age_min"], 0.0)
        self.assertTrue(data["as_of"])

    def test_cache_fallback_reports_age_and_stale(self):
        market_data._cache[("rate", "USDKRW")] = (
            time.time() - 3600,
            {"rate": 1330.0, "change": 0.0, "change_pct": 0.0, "source": "YAHOO",
             "as_of": "2026-11-14 09:00:00", "age_min": 0.0, "stale": False},
        )
        with mock.patch.object(market_data, "_get_json", return_value=None):
            data = market_data.fetch_exchange_rate(use_cache=False)
        self.assertEqual(data["source"], "CACHED")
        self.assertTrue(data["stale"])
        self.assertGreater(data["age_min"], 30)
        self.assertEqual(data["as_of"], "2026-11-14 09:00:00")
        self.assertEqual(data["rate"], 1330.0)

    def test_default_fallback_is_marked_stale(self):
        with mock.patch.object(market_data, "_get_json", return_value=None):
            data = market_data.fetch_exchange_rate(use_cache=False)
        self.assertEqual(data["source"], "DEFAULT")
        self.assertTrue(data["stale"])
        self.assertIsNone(data["age_min"])
        self.assertEqual(data["rate"], 1337.00)


# ---------------------------------------------------------------------------
# 4) 서머타임 판정
# ---------------------------------------------------------------------------
class TestDstCheck(unittest.TestCase):
    def test_march_early_march_is_standard_time(self):
        # 2027-03-03 은 아직 표준시(EST). 예전 '3~10월 = -0400' 규칙은 여기서 거짓 WARN 을 냈다.
        now = datetime(2027, 3, 3, 12, 0, tzinfo=ZoneInfo("America/New_York"))
        consistent, anchors_ok, detail = diagnostics._dst_check(now)
        self.assertTrue(consistent, detail)
        self.assertTrue(anchors_ok, detail)

    def test_november_first_before_switch_is_daylight_time(self):
        # 2026-11-01 00:30 (전환 전) 은 아직 EDT(-0400)
        now = datetime(2026, 11, 1, 0, 30, tzinfo=ZoneInfo("America/New_York"))
        consistent, _anchors, detail = diagnostics._dst_check(now)
        self.assertTrue(consistent, detail)

    def test_market_check_passes_on_both_edges(self):
        for now in (datetime(2027, 3, 3, 12, 0, tzinfo=ZoneInfo("America/New_York")),
                    datetime(2026, 11, 1, 0, 30, tzinfo=ZoneInfo("America/New_York")),
                    datetime(2026, 7, 15, 12, 0, tzinfo=ZoneInfo("America/New_York"))):
            checks = diagnostics._market_checks(now)
            self.assertEqual(checks[0]["status"], "PASS", f"{now}: {checks[0]['detail']}")

    def test_anchor_dates_checked(self):
        _consistent, anchors_ok, detail = diagnostics._dst_check()
        self.assertTrue(anchors_ok, detail)
        self.assertIn("1/15 -0500", detail)
        self.assertIn("7/15 -0400", detail)


# ---------------------------------------------------------------------------
# 5) 프리플라이트 입력 검증
# ---------------------------------------------------------------------------
class _FakeBroker:
    def __init__(self):
        self.orders = []

    def get_token(self, force=False):
        return "token-abcdef"

    def get_price(self, symbol):
        return 100.0

    def get_balance(self):
        return {"buying_power_usd": 50.0, "cash_usd": 50.0}

    def place_order(self, symbol, side, qty, price, order_type="LIMIT", dry_run=False,
                    **_kw):
        self.orders.append({"symbol": symbol, "qty": qty, "dry_run": dry_run})
        return {"ok": True, "message": "드라이런", "request": {"body": {"symbol": symbol}}}


class TestPreflightValidation(unittest.TestCase):
    def test_validate_order_usd(self):
        self.assertEqual(preflight.validate_order_usd(10), (10.0, ""))
        for bad in (0, -5, "abc", None, float("nan"), float("inf")):
            value, error = preflight.validate_order_usd(bad)
            self.assertIsNone(value, f"{bad!r} 는 거부되어야 한다")
            self.assertTrue(error, f"{bad!r} 오류 문구 없음")
        value, error = preflight.validate_order_usd(0.5)
        self.assertIsNone(value)
        self.assertIn("최소 주문", error)

    def test_symbol_validation(self):
        for good in ("AAPL", "BRK-B", "SPY", "qqq"):
            self.assertTrue(preflight.is_valid_symbol(good), good)
        for bad in ("", "애플", "AA PL", "TOOLONGSYMBOL", "12AB", "AA$B"):
            self.assertFalse(preflight.is_valid_symbol(bad), bad)

    def _run(self, broker, **kwargs):
        with mock.patch.object(preflight, "check_public_ip",
                               return_value={"ok": True, "ip": "1.2.3.4", "error": None}), \
                mock.patch.object(preflight, "build_broker", return_value=broker):
            return preflight.run_preflight("TOSS", **kwargs)

    def test_zero_amount_fails_before_broker_call(self):
        broker = _FakeBroker()
        res = self._run(broker, order_usd=0)
        dry = [s for s in res["steps"] if s["key"] == "dryrun"][0]
        self.assertEqual(dry["status"], preflight.FAIL)
        self.assertIn("0보다 커야", dry["detail"])
        self.assertEqual(broker.orders, [], "금액이 잘못되면 주문 페이로드를 만들지 않는다")
        self.assertEqual(len(res["steps"]), 5, "5단계 구성은 유지한다")

    def test_bad_symbol_fails_quote_step(self):
        broker = _FakeBroker()
        res = self._run(broker, symbol="애플", order_usd=10)
        quote = [s for s in res["steps"] if s["key"] == "quote"][0]
        self.assertEqual(quote["status"], preflight.FAIL)
        self.assertIn("종목 코드", quote["detail"])

    def test_valid_inputs_pass(self):
        broker = _FakeBroker()
        res = self._run(broker, symbol="AAPL", order_usd=10)
        self.assertTrue(res["ok"], res["summary"])
        self.assertEqual(res["passed"], 5)
        self.assertEqual(broker.orders[0]["dry_run"], True)


# ---------------------------------------------------------------------------
# 7) 환율 신선도 표시 (보고서·대시보드)
# ---------------------------------------------------------------------------
class TestRateHonesty(BaseTest):
    def _stale_rate(self):
        market_data.clear_cache()
        market_data._cache[("rate", "USDKRW")] = (
            time.time() - 1800,
            {"rate": 1400.0, "change": 0.0, "change_pct": 0.0, "source": "YAHOO",
             "as_of": "2026-11-14 20:00:00", "age_min": 0.0, "stale": False},
        )

    def tearDown(self):
        market_data.clear_cache()
        super().tearDown()

    def test_report_labels_cached_rate(self):
        import report

        self._stale_rate()
        with mock.patch.object(market_data, "_get_json", return_value=None):
            text = report.generate_daily_report("PAPER")
        self.assertIn("캐시", text)
        self.assertIn("1,400.00원", text)
        self.assertNotIn("- **실시간 환율** 1달러 = **1,400.00원**", text)

    def test_report_labels_live_rate(self):
        import report

        market_data.clear_cache()
        payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 1350.0,
                                                  "previousClose": 1340.0}}]}}
        with mock.patch.object(market_data, "_get_json", return_value=payload):
            text = report.generate_daily_report("PAPER")
        self.assertIn("실시간 환율", text)
        self.assertIn("1,350.00원", text)

    def test_dashboard_shows_rate_source(self):
        import streamlit as st
        from streamlit.testing.v1 import AppTest

        # 앞선 테스트가 같은 프로세스에서 앱을 렌더해 st.cache_data 에 환율이 남아 있을 수 있다
        st.cache_data.clear()
        self._stale_rate()
        with mock.patch.object(market_data, "_get_json", return_value=None):
            at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=300)
            at.run()
        self.assertEqual([e.value for e in at.exception], [])
        captions = [c.value for c in at.caption]
        joined = " | ".join(captions)
        self.assertIn("환율 출처", joined)
        self.assertIn("캐시", joined)
        self.assertIn("실시간 환율이 아니어서", joined)


class TestLiveDbGuard(unittest.TestCase):
    """v2.2: 테스트 프로세스가 실운용 DB 를 건드리지 않는지 확인한다."""

    def test_support_redirects_db_path_away_from_live_db(self):
        import _support  # noqa: F401 — import 자체가 가드 역할을 한다

        live = os.path.join(ROOT, "data", "trading.db")
        self.assertNotEqual(os.path.abspath(db.DB_PATH), os.path.abspath(live),
                            "테스트가 실운용 DB(data/trading.db)를 가리키고 있다")
        self.assertTrue(os.environ.get("QUANTBOT_DB"), "테스트 DB 환경변수가 없다")


# ---------------------------------------------------------------------------
# Windows 환경 대응 (메일 첨부본 이름 · 파일 잠금) — 리눅스에서도 함께 검증한다
# ---------------------------------------------------------------------------
class TestWindowsTolerance(unittest.TestCase):
    def test_bat_path_accepts_mail_txt_variant(self):
        """.bat 이 .bat.txt 로만 있어도 찾아야 한다(메일 첨부 압축을 그대로 푼 경우)."""
        import tempfile as _tf

        with _tf.TemporaryDirectory() as d:
            name = os.path.join(d, "2-AI_트레이딩봇_실행.bat.txt")
            with open(name, "w", encoding="utf-8") as f:
                f.write("@echo off")
            with mock.patch.dict(globals(), {"ROOT": d}):
                self.assertEqual(bat_path("2-AI_트레이딩봇_실행.bat"), name)
                self.assertEqual(bat_text("2-AI_트레이딩봇_실행.bat"), "@echo off")
                self.assertIsNone(bat_path("없는파일.bat"))
                with self.assertRaises(unittest.SkipTest):
                    bat_text("없는파일.bat")

    def test_temp_cleanup_survives_windows_lock(self):
        """WinError 32(다른 프로세스가 파일을 사용 중) 때문에 테스트가 빨간불이 되면 안 된다."""
        from unittest import mock as _mock

        from _support import cleanup_temp_dir, make_temp_dir

        tmp = make_temp_dir()
        with open(os.path.join(tmp.name, "test.db"), "w", encoding="utf-8") as f:
            f.write("x")
        with _mock.patch("shutil.rmtree", side_effect=PermissionError(32, "in use")), \
                _mock.patch("time.sleep"):
            self.assertFalse(cleanup_temp_dir(tmp))      # 예외가 아니라 False 로 끝난다
        # 잠금이 플린 뒤에는 실제로 지워진다(임시 폴더가 쌓이지 않는다)
        self.assertTrue(cleanup_temp_dir(tmp))
        self.assertFalse(os.path.isdir(tmp.name), "마지막에는 흔적을 남기지 않는다")

    def test_cleanup_after_leftover_sqlite_connection(self):
        """닫지 않은 SQLite 커넥션이 남아 있어도 임시 폴더 정리가 예외로 터지지 않아야 한다."""
        import sqlite3

        from _support import cleanup_temp_dir, make_temp_dir

        tmp = make_temp_dir()
        path = os.path.join(tmp.name, "left.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (a)")
        conn.commit()                      # 일부러 닫지 않는다(예전 Windows 오류 재현)
        self.assertIsInstance(cleanup_temp_dir(tmp), bool)   # 예외 없이 bool 반환
        conn.close()
        self.assertTrue(cleanup_temp_dir(tmp))
        self.assertFalse(os.path.isdir(tmp.name))


# ---------------------------------------------------------------------------
# 5-1) 1회 점검(주문 없음) — 돈이 없으면 후보를 보여도 주문 불가를 알린다
# ---------------------------------------------------------------------------
class TestQuickCheckAffordable(BaseTest):
    def test_zero_cash_reports_cannot_buy(self):
        import engine
        from _support import full_quote

        db.set_settings({"bot_budget_usd": 0, "max_order_usd": 5.0})
        db.set_budget_cap("PAPER", 0.0)
        db.update_cash("PAPER", 0.0)
        quotes = {t: full_quote(t, price=100.0) for t in engine.get_universe()}
        with mock.patch.object(engine.market_data, "fetch_stock_data",
                               side_effect=lambda t, **kw: quotes.get(t)), \
                mock.patch.object(engine.market_data, "fetch_exchange_rate",
                                  return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch.object(engine, "get_regime",
                                  return_value={"state": "BULL", "price": 600.0, "sma": 560.0,
                                                "period": 200, "trail_mult": 3.0}):
            qc = engine.quick_check("PAPER")
        self.assertTrue(qc["candidates"], "진입 조건을 통과한 후보는 그대로 보여 준다")
        self.assertFalse(qc["can_buy"])
        self.assertIn("예수금", qc["can_buy_reason"])


# ---------------------------------------------------------------------------
# 6) SQLite 동시성
# ---------------------------------------------------------------------------
class TestSqliteConcurrency(BaseTest):
    def test_journal_mode_is_wal(self):
        self.assertEqual(db.journal_mode(), "wal")

    def test_parallel_writers_do_not_raise_locked(self):
        errors = []
        start = threading.Barrier(8)

        def worker(n):
            try:
                start.wait(timeout=10)
                for i in range(15):
                    db.add_trade("PAPER", "AAPL", "BUY", 100.0 + i, 0.01,
                                 reason=f"동시성{n}-{i}")
                    db.set_setting(f"conc_key_{n}", i)
                    db.get_portfolio_summary("PAPER")
            except Exception as exc:      # noqa: BLE001 — 실패 원인을 모아 단언한다
                errors.append(f"thread {n}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=90)
        self.assertEqual(errors, [], f"동시 쓰기 실패: {errors[:3]}")
        self.assertEqual(len(db.get_trades(limit=500, broker="PAPER")), 8 * 15)

    def test_concurrent_init_db_creates_single_schema(self):
        path = db.DB_PATH
        db.remove_with_retry(path)
        for suffix in ("-wal", "-shm"):
            db.remove_with_retry(path + suffix)
        errors = []
        start = threading.Barrier(6)

        def boot(n):
            try:
                start.wait(timeout=10)
                db.init_db(initial_cash=37.40)
            except Exception as exc:      # noqa: BLE001
                errors.append(f"init {n}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=boot, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        self.assertEqual(errors, [], f"동시 init_db 실패: {errors[:3]}")
        from contextlib import closing

        with closing(db.get_connection()) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("positions", tables)
        self.assertNotIn("positions_legacy", tables)
        self.assertEqual(db.integrity_check(), ["ok"])


# ---------------------------------------------------------------------------
# 10) 사용성 간결화 (2026-11-15 요청) — "파일 하나만 실행" · "첫 화면은 핵심만"
# ---------------------------------------------------------------------------
class TestUxSimplicity(unittest.TestCase):
    def test_installer_runs_tests_quietly_and_shows_only_summary(self):
        """설치 5단계: 테스트 60초 출력을 화면에 쏟지 않고 요약 한 줄만 보여 준다."""
        text = bat_text("1-클릭_자동설치.bat")
        self.assertIn('-m unittest discover -s tests -q > "%TESTLOG%"', text)
        self.assertIn("검증 통과 (504/504)", text)
        self.assertIn('findstr /i /c:"FAIL:" /c:"ERROR:"', text)   # 실패할 때만 상세

    def test_installer_skips_final_pause_when_called_automatically(self):
        text = bat_text("1-클릭_자동설치.bat")
        self.assertIn('if not "%~1"=="/auto" pause >nul', text)
        self.assertIn('if "%~1"=="/auto" echo', text)

    def test_dashboard_bat_installs_then_runs_in_one_step(self):
        """.venv 가 없으면 설치기를 스스로 불러 설치까지 끝낸 뒤 대시보드를 연다."""
        text = bat_text("2-AI_트레이딩봇_실행.bat")
        self.assertIn('if not exist ".venv\\Scripts\\python.exe" call :AUTO_INSTALL', text)
        self.assertIn('call "1-클릭_자동설치.bat" /auto', text)
        self.assertIn(":NO_INSTALLER", text)


class TestAppFirstScreen(BaseTest):
    """첫 화면은 핵심 4가지 + 접이식 '자세히' — 위젯 키는 기존 테스트와 호환 유지."""

    APP = os.path.join(ROOT, "app.py")

    def _run(self):
        import streamlit as st
        import market_data
        from streamlit.testing.v1 import AppTest

        st.cache_data.clear()
        patchers = [
            mock.patch.object(market_data, "fetch_exchange_rate",
                              return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0,
                                            "source": "TEST", "stale": False, "age_min": 0.0}),
            mock.patch.object(market_data, "fetch_stock_data", return_value=None),
            mock.patch.object(market_data, "fetch_history", return_value=[]),
            mock.patch.object(market_data, "vix_snapshot",
                              return_value={"ok": False, "hot": False, "level": None,
                                            "sma": None, "reason": "테스트"}),
        ]
        for p in patchers:
            p.start()
        try:
            at = AppTest.from_file(self.APP, default_timeout=240)
            at.run()
        finally:
            mock.patch.stopall()
        self.assertEqual([str(e.value) for e in at.exception], [],
                         f"예외: {[str(e.value) for e in at.exception]}")
        return at

    def test_top_line_status_and_big_start_button(self):
        at = self._run()
        buttons = [b.label for b in at.button]
        self.assertTrue(any("자동매매 시작" in b or "자동매매 정지" in b for b in buttons), buttons)
        joined = " ".join(str(m.value) for m in at.markdown)
        self.assertIn("모의투자", joined)                 # 현재 모드가 한 줄로 보인다

    def test_three_asset_cards_are_first(self):
        at = self._run()
        labels = [m.label for m in at.metric]
        for need in ("총 자산", "현금 (살 수 있는 돈)", "오늘 수익률"):
            self.assertIn(need, labels)
        # 원금·순수익 분리는 그대로 유지된다
        for need in ("누적 입금 원금", "현재 평가자산", "전략 순수익", "TWR (시간가중)"):
            self.assertIn(need, labels)

    def test_holdings_show_plain_korean_one_liner(self):
        db.upsert_position("PAPER", "AAPL", 0.026, 354.88, current_price=300.0)
        at = self._run()
        tables = [d.value for d in at.dataframe]
        cols = [list(t.columns) for t in tables if hasattr(t, "columns")]
        self.assertTrue(any("오늘의 판단" in c for c in cols), cols)
        cells = " ".join(str(v) for t in tables for v in t.get("오늘의 판단", []))
        self.assertTrue(cells, "판단 문구가 비어 있다")
        self.assertNotIn("RSI14", cells)                  # 어려운 지표 이름을 그대로 쓰지 않는다

    def test_advanced_details_are_folded(self):
        at = self._run()
        labels = " ".join(e.label for e in at.expander)
        for need in ("봇 상태", "AI 엔진", "자산·회계", "자산 추이", "최근 체결"):
            self.assertIn(need, labels)


if __name__ == "__main__":
    unittest.main()
