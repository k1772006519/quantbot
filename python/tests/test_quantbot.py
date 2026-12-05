"""
단위 테스트 (외부 네트워크 사용 없음 — requests는 모두 모의 객체로 대체)
실행:  python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # tests/ (_support)

from _support import cleanup_temp_dir, make_temp_dir  # noqa: E402

import database as db  # noqa: E402


class TempDBMixin:
    def setUp(self):
        self._tmp = make_temp_dir()
        db.DB_PATH = os.path.join(self._tmp.name, "test.db")
        db.init_db(initial_cash=37.40)
        db.set_settings({
            "bot_budget_usd": 37.40,
            "bot_budget_krw": 50000,
            "max_order_usd": 50.0,
            "max_order_krw": 70000,
            "daily_loss_pct": 3.0,
            "duplicate_minutes": 10,
            "live_unlock": "false",
            "force_dry_run": "false",
            "kill_switch": "false",
            "usd_krw_rate": 1337.0,
        })
        db.set_budget_cap("PAPER", 37.40)

    def tearDown(self):
        cleanup_temp_dir(self._tmp)


# ---------------------------------------------------------------------------
class TestDatabase(TempDBMixin, unittest.TestCase):
    def test_tables_and_summary(self):
        summary = db.get_portfolio_summary("PAPER", rate=1337.0)
        self.assertAlmostEqual(summary["total_equity_usd"], 37.40, places=2)
        self.assertEqual(summary["position_count"], 0)
        self.assertAlmostEqual(summary["budget_cap_usd"], 37.40, places=2)

    def test_position_and_trade_helpers(self):
        db.upsert_position("PAPER", "AAPL", 0.026, 354.88, 356.27)
        db.add_trade("PAPER", "AAPL", "BUY", 354.88, 0.026, reason="테스트")
        pos = db.get_positions("PAPER")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["shares"], 0.026, places=6)
        trades = db.get_trades(broker="PAPER")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["broker"], "PAPER")
        summary = db.get_portfolio_summary("PAPER", rate=1337.0)
        self.assertAlmostEqual(summary["stock_value_usd"], round(0.026 * 356.27, 2), places=2)
        db.delete_position("PAPER", "AAPL")
        self.assertEqual(db.get_positions("PAPER"), [])

    def test_snapshot_reflection_deposit(self):
        db.save_snapshot("2026-11-14", 37.5, 20.0, 17.5, 0.2, 0.27, "AAPL", "테스트", broker="PAPER")
        snaps = db.get_snapshots(broker="PAPER")
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]["date"], "2026-11-14")
        db.add_reflection(None, "이슈", "교훈", "규칙")
        self.assertEqual(len(db.get_reflections()), 1)
        db.add_deposit(50000, 1337.0, "테스트 입금")
        self.assertEqual(len(db.get_deposits()), 1)

    def test_broker_isolation(self):
        db.upsert_position("PAPER", "AAPL", 0.026, 350.0, 350.0)
        db.upsert_position("TOSS", "AAPL", 1.0, 180.0, 180.0)
        self.assertEqual(len(db.get_positions("PAPER")),
                         1)
        self.assertEqual(len(db.get_positions("TOSS")), 1)
        self.assertAlmostEqual(db.get_positions("TOSS")[0]["shares"], 1.0)


# ---------------------------------------------------------------------------
class TestPaperBroker(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from brokers.paper_broker import PaperBroker
        self.broker = PaperBroker(budget_cap_usd=37.40)

    def test_buy_sell_roundtrip(self):
        res = self.broker.place_order("QQQ", "BUY", 0.05, 200.0, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "FILLED")
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["shares"], 0.05, places=6)
        self.assertLess(db.get_ledger("PAPER")["cash_usd"], 37.40)
        sell = self.broker.place_order("QQQ", "SELL", 0.05, 220.0, dry_run=False)
        self.assertTrue(sell["ok"])
        self.assertEqual(db.get_positions("PAPER"), [])
        trades = db.get_trades(broker="PAPER")
        self.assertEqual(len(trades), 2)
        self.assertGreater(trades[0]["pnl"], 0)

    def test_insufficient_cash(self):
        with self.assertRaises(Exception):
            self.broker.place_order("SPY", "BUY", 1.0, 500.0, dry_run=False)

    def test_sell_without_holding(self):
        with self.assertRaises(Exception):
            self.broker.place_order("SPY", "SELL", 1.0, 500.0, dry_run=False)

    def test_dry_run_does_not_touch_db(self):
        res = self.broker.place_order("QQQ", "BUY", 0.05, 200.0, dry_run=True)
        self.assertEqual(res["status"], "DRY_RUN")
        self.assertEqual(db.get_positions("PAPER"), [])
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], 37.40, places=2)


# ---------------------------------------------------------------------------
class TestSafety(TempDBMixin, unittest.TestCase):
    # 2026-11-13은 금요일(미국 DST 종료 후 = EST), 2026-07-15는 수요일(EDT)
    OPEN_WINTER = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)   # NY 10:00 EST
    OPEN_SUMMER = datetime(2026, 7, 15, 15, 0, tzinfo=timezone.utc)    # NY 11:00 EDT
    CLOSED = datetime(2026, 11, 13, 23, 30, tzinfo=timezone.utc)        # NY 18:30 (마감 후)
    WEEKEND = datetime(2026, 11, 14, 17, 0, tzinfo=timezone.utc)        # 토요일

    def setUp(self):
        super().setUp()
        import safety
        self.safety = safety

    def test_market_hours_dst(self):
        self.assertTrue(self.safety.is_us_market_open(self.OPEN_WINTER))
        self.assertTrue(self.safety.is_us_market_open(self.OPEN_SUMMER))
        self.assertFalse(self.safety.is_us_market_open(self.CLOSED))
        self.assertFalse(self.safety.is_us_market_open(self.WEEKEND))
        winter = self.safety.market_status_text(self.OPEN_WINTER)
        summer = self.safety.market_status_text(self.OPEN_SUMMER)
        self.assertEqual(winter["dst"], "표준시(EST)")
        self.assertEqual(summer["dst"], "서머타임(EDT)")
        self.assertEqual(winter["kst_window"], "23:30~06:00")
        self.assertEqual(summer["kst_window"], "22:30~05:00")

    def test_fractional_window(self):
        ny_1559 = datetime(2026, 11, 13, 20, 59, tzinfo=timezone.utc)  # NY 15:59 (금)
        ny_1400 = datetime(2026, 11, 13, 19, 0, tzinfo=timezone.utc)   # NY 14:00 (금)
        self.assertFalse(self.safety.is_fractional_window(ny_1559))
        self.assertTrue(self.safety.is_fractional_window(ny_1400))

    def test_lock_blocks_external_allows_paper(self):
        res_paper = self.safety.check_order("PAPER", "AAPL", "BUY", 0.01, 200.0,
                                            now=self.OPEN_WINTER, ignore_market_hours=True)
        self.assertTrue(res_paper.allowed, res_paper.reasons)
        res_kis = self.safety.check_order("KIS", "AAPL", "BUY", 1, 20.0, now=self.OPEN_WINTER)
        self.assertFalse(res_kis.allowed)
        self.assertTrue(any("실전 잠금" in r for r in res_kis.reasons))
        self.safety.set_live_unlock(True, "KIS")
        res_kis2 = self.safety.check_order("KIS", "AAPL", "BUY", 1, 20.0, now=self.OPEN_WINTER)
        self.assertTrue(res_kis2.allowed, res_kis2.reasons)
        self.safety.set_live_unlock(False, "KIS")

    def test_budget_cap(self):
        res = self.safety.check_order("PAPER", "SPY", "BUY", 1, 100.0,
                                      now=self.OPEN_WINTER, ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("봇 예산 상한" in r or "1회 최대" in r for r in res.reasons))

    def test_max_order_limit(self):
        db.set_budget_cap("PAPER", 500.0)
        db.set_setting("bot_budget_usd", 500.0)
        res = self.safety.check_order("PAPER", "SPY", "BUY", 1, 60.0,
                                      now=self.OPEN_WINTER, ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("1회 최대 주문 한도(달러)" in r for r in res.reasons))

    def test_daily_loss_kill_switch(self):
        db.upsert_position("PAPER", "AAPL", 0.1, 300.0, 300.0)
        led = db.get_ledger("PAPER")
        # 당일 시작 자산을 현재보다 높게 고정 → -3% 초과 하락 상황
        db.set_day_start_equity("PAPER", led["cash_usd"] + 0.1 * 300.0 + 5.0)
        status = self.safety.daily_loss_status("PAPER", rate=1337.0)
        self.assertTrue(status["blocked"], status)
        res = self.safety.check_order("PAPER", "QQQ", "BUY", 0.01, 100.0,
                                      now=self.OPEN_WINTER, ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("일일 손실" in r for r in res.reasons))

    def test_bot_only_sell_guard(self):
        # 계좌(증권사)에는 AAPL 10주가 있지만 봇 매수 기록은 0주
        db.replace_broker_holdings("TOSS", [{"symbol": "AAPL", "qty": 10, "last_price": 200}])
        self.safety.set_live_unlock(True, "TOSS")
        res = self.safety.check_order("TOSS", "AAPL", "SELL", 1, 200.0, now=self.OPEN_WINTER)
        self.assertFalse(res.allowed)
        self.assertTrue(any("봇 보유분만 매도" in r for r in res.reasons))
        # 봇이 0.2주 샀다면 그 범위 안에서만 매도 가능
        db.upsert_position("TOSS", "AAPL", 0.2, 200.0, 200.0, source="BOT")
        ok = self.safety.check_order("TOSS", "AAPL", "SELL", 0.2, 200.0, now=self.OPEN_WINTER)
        self.assertTrue(ok.allowed, ok.reasons)
        over = self.safety.check_order("TOSS", "AAPL", "SELL", 0.3, 200.0, now=self.OPEN_WINTER)
        self.assertFalse(over.allowed)
        self.safety.set_live_unlock(False, "TOSS")

    def test_duplicate_order_guard(self):
        db.add_trade("PAPER", "QQQ", "BUY", 100.0, 0.01, reason="직전 체결")
        res = self.safety.check_order("PAPER", "QQQ", "BUY", 0.01, 100.0,
                                      now=datetime.now(), ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("중복 주문" in r for r in res.reasons))
        # 차단 기록은 중복 판정에서 제외돼야 한다
        db.add_trade("PAPER", "SPY", "BUY", 100.0, 0.01, reason="차단", status="BLOCKED")
        res2 = self.safety.check_order("PAPER", "SPY", "BUY", 0.01, 100.0,
                                       now=datetime.now(), ignore_market_hours=True)
        self.assertTrue(res2.allowed, res2.reasons)

    def test_fractional_window_gate_for_toss(self):
        self.safety.set_live_unlock(True, "TOSS")
        late = datetime(2026, 11, 13, 20, 30, tzinfo=timezone.utc)  # NY 15:30 (마감 1시간 전 이후)
        res = self.safety.check_order("TOSS", "AAPL", "BUY", 0.5, 200.0, now=late,
                                      fractional=True, ignore_market_hours=False)
        self.assertTrue(any("소수점 주문 시간대" in r for r in res.reasons), res.reasons)
        self.safety.set_live_unlock(False, "TOSS")


# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        if isinstance(self._payload, dict):
            return self._payload
        raise ValueError("no json")


class TestKISBroker(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from brokers.kis_broker import KISBroker
        db.set_settings({
            "kis_appkey": "APPKEY", "kis_appsecret": "SECRET",
            "kis_cano": "50123456", "kis_prdt_cd": "01", "kis_env": "paper",
        })
        self.broker = KISBroker()

    def test_token_and_price(self):
        posts, gets = [], []

        def fake_post(url, headers=None, data=None, timeout=None):
            posts.append((url, json.loads(data)))
            return FakeResponse(200, {"access_token": "TOKEN123456", "access_token_token_expired":
                                      (datetime.now() + timedelta(hours=23)).strftime("%Y-%m-%d %H:%M:%S")})

        def fake_get(url, headers=None, params=None, timeout=None):
            gets.append((url, headers, params))
            return FakeResponse(200, {"rt_cd": "0", "output": {"last": "185.70"}})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post), \
                mock.patch("brokers.kis_broker.requests.get", side_effect=fake_get):
            price = self.broker.get_price("AAPL")
        self.assertAlmostEqual(price, 185.70, places=2)
        self.assertIn("/oauth2/tokenP", posts[0][0])
        self.assertEqual(posts[0][1]["grant_type"], "client_credentials")
        # 시세는 모의/실전 공통 TR, EXCD=NAS
        url, headers, params = gets[-1]
        self.assertEqual(headers["tr_id"], "HHDFS00000300")
        self.assertEqual(params["EXCD"], "NAS")
        self.assertEqual(params["SYMB"], "AAPL")

    def test_order_body_integer_limit_price(self):
        body = self.broker.build_order_body("AAPL", "BUY", 2, 185.7, "NASD")
        self.assertEqual(body["ORD_QTY"], "2")
        self.assertEqual(body["ORD_DVSN"], "00")
        self.assertEqual(body["OVRS_EXCG_CD"], "NASD")
        self.assertEqual(body["OVRS_ORD_UNPR"], "185.70")
        self.assertEqual(body["CANO"], "50123456")

    def test_fractional_rejected(self):
        with self.assertRaises(Exception) as ctx:
            self.broker.validate_order("AAPL", "BUY", 1.5, 100.0)
        self.assertIn("정수", str(ctx.exception))

    def test_market_order_rejected(self):
        with self.assertRaises(Exception):
            self.broker.validate_order("AAPL", "BUY", 1, 100.0, order_type="MARKET")

    def test_dry_run_no_network(self):
        def boom(*a, **k):
            raise AssertionError("드라이런에서는 네트워크 호출이 없어야 합니다")

        with mock.patch("brokers.kis_broker.requests.post", side_effect=boom), \
                mock.patch("brokers.kis_broker.requests.get", side_effect=boom):
            res = self.broker.place_order("AAPL", "BUY", 1, 185.70, dry_run=True)
        self.assertEqual(res["status"], "DRY_RUN")
        self.assertFalse(res["dry_run"] is False)

    def test_paper_tr_id_mapping(self):
        from brokers.kis_broker import TR_IDS
        self.assertEqual(TR_IDS[("BUY", "paper")], "VTTT1002U")
        self.assertEqual(TR_IDS[("SELL", "paper")], "VTTT1001U")
        self.assertEqual(TR_IDS[("BUY", "real")], "TTTT1002U")
        self.assertEqual(TR_IDS[("SELL", "real")], "TTTT1006U")

    def test_sell_tr_fallback(self):
        calls = []

        def fake_post(url, headers=None, data=None, timeout=None):
            if url.endswith("/oauth2/tokenP"):
                return FakeResponse(200, {"access_token": "TOK",
                                          "access_token_token_expired":
                                          (datetime.now() + timedelta(hours=23)).strftime("%Y-%m-%d %H:%M:%S")})
            calls.append(headers["tr_id"])
            if len(calls) == 1:
                # KIS 주문 거부는 HTTP 200 + rt_cd!=0 으로 온다. HTTP 5xx 는 '결과 불명(UNKNOWN)'
                # 으로 처리되므로(v1.5) 여기서는 실제 응답 형태로 검증한다.
                return FakeResponse(200, {"rt_cd": "1", "msg_cd": "EGW00201",
                                          "msg1": "모의투자 TR이 아닙니다"})
            return FakeResponse(200, {"rt_cd": "0", "output": {"ODNO": "0000123456"}})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post), \
                mock.patch("brokers.kis_broker.requests.get",
                           side_effect=lambda *a, **k: FakeResponse(200, {"rt_cd": "0", "output": {"last": "10"}})):
            res = self.broker.place_order("AAPL", "SELL", 1, 185.7, dry_run=False)
        self.assertEqual(res["status"], "SENT")
        self.assertEqual(calls[0], "VTTT1001U")
        self.assertEqual(calls[1], "VTTT1006U")


# ---------------------------------------------------------------------------
class TestTossBroker(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from brokers.toss_broker import TossBroker
        db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec",
                         "toss_account_seq": ""})
        self.broker = TossBroker()

    def _mock(self, routes):
        """routes: {(method, path): payload 또는 callable(params, json)} 를 흉내내는 컨텍스트"""
        import contextlib
        calls = []

        def _respond(method, url, params=None, body=None):
            path = url.split("openapi.tossinvest.com")[-1]
            calls.append({"method": method, "path": path, "params": params, "json": body})
            key = (method, path)
            if key not in routes:
                return FakeResponse(404, {"error": {"code": "not-found", "message": path}})
            payload = routes[key]
            return FakeResponse(200, payload(params, body) if callable(payload) else payload)

        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            path = url.split("openapi.tossinvest.com")[-1]
            calls.append({"method": method, "path": path, "params": params, "json": json,
                          "headers": headers})
            key = (method, path)
            if key not in routes:
                return FakeResponse(404, {"error": {"code": "not-found", "message": path}})
            payload = routes[key]
            return FakeResponse(200, payload(params, json) if callable(payload) else payload)

        def fake_post(url, data=None, headers=None, timeout=None):
            return _respond("POST", url, params=data, body=None)

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("brokers.toss_broker.requests.request", side_effect=fake_request))
        stack.enter_context(mock.patch("brokers.toss_broker.requests.post", side_effect=fake_post))
        return stack, calls

    def test_fractional_buy_uses_order_amount_market(self):
        body = self.broker.build_order_body("AAPL", "BUY", 0.0123, 185.70, "LIMIT")
        self.assertEqual(body["orderType"], "MARKET")
        self.assertEqual(body["orderAmount"], "2.28")
        self.assertNotIn("quantity", body)
        self.assertNotIn("price", body)
        self.assertIn("clientOrderId", body)
        self.assertLessEqual(len(body["clientOrderId"]), 36)

    def test_fractional_sell_market_quantity(self):
        body = self.broker.build_order_body("AAPL", "SELL", 0.0123, 185.70, "MARKET")
        self.assertEqual(body["orderType"], "MARKET")
        self.assertEqual(body["quantity"], "0.0123")
        self.assertNotIn("orderAmount", body)

    def test_limit_integer_order(self):
        body = self.broker.build_order_body("QQQ", "BUY", 2, 400.5, "LIMIT")
        self.assertEqual(body["orderType"], "LIMIT")
        self.assertEqual(body["quantity"], "2")
        self.assertEqual(body["price"], "400.5")
        self.assertEqual(body["timeInForce"], "DAY")

    def test_fractional_buy_limit_rejected(self):
        with self.assertRaises(Exception) as ctx:
            self.broker.validate_order("AAPL", "BUY", 0.5, 185.7, "LIMIT")
        self.assertIn("시장가", str(ctx.exception))

    def test_fractional_sell_limit_rejected(self):
        with self.assertRaises(Exception):
            self.broker.validate_order("AAPL", "SELL", 0.5, 185.7, "LIMIT")

    def test_place_order_and_status(self):
        ctx, calls = self._mock({
            ("POST", "/oauth2/token"): {"access_token": "T" * 20, "expires_in": 86400},
            ("GET", "/api/v1/accounts"): {"result": [{"accountSeq": 3, "accountType": "BROKERAGE"}]},
            ("POST", "/api/v1/orders"): {"result": {"orderId": "OID1", "clientOrderId": "c1"}},
            ("GET", "/api/v1/orders/OID1"): {"result": {
                "orderId": "OID1", "symbol": "AAPL", "side": "BUY", "orderType": "MARKET",
                "status": "FILLED", "quantity": "0.05",
                "execution": {"filledQuantity": "0.05", "averageFilledPrice": "185.70"},
            }},
        })
        with ctx:
            res = self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=False)
            st = self.broker.get_order_status("OID1")
        self.assertEqual(res["status"], "SENT")
        self.assertEqual(res["order_id"], "OID1")
        order_call = [c for c in calls if c["path"] == "/api/v1/orders" and c["method"] == "POST"][0]
        self.assertEqual(order_call["json"]["orderAmount"], "9.29")
        self.assertEqual(order_call["json"]["orderType"], "MARKET")
        self.assertEqual(st["status"], "FILLED")
        self.assertAlmostEqual(st["filled_qty"], 0.05, places=6)

    def test_dry_run_no_network(self):
        with mock.patch("brokers.toss_broker.requests.request",
                        side_effect=AssertionError("드라이런에서 네트워크 호출 금지")), \
                mock.patch("brokers.toss_broker.requests.post",
                           side_effect=AssertionError("드라이런에서 네트워크 호출 금지")):
            res = self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=True)
        self.assertEqual(res["status"], "DRY_RUN")


# ---------------------------------------------------------------------------
class TestAIAgent(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        db.set_settings({"cloud_api_key": "", "use_local_ai": "false"})

    def test_word_boundary_no_false_positive(self):
        from ai_agent import rule_based_sentiment
        # "blossom" 안의 'loss', "second" 안의 'sec'은 악재로 잡히면 안 된다.
        res = rule_based_sentiment("TEST", [
            {"title": "Blossom Energy opens second factory in Ohio"},
        ])
        self.assertEqual(res["label"], "NEUTRAL", res)
        self.assertFalse(res["risk_flag"])
        self.assertEqual(res["neg_hits"], [], res["neg_hits"])

    def test_word_boundary_hits(self):
        from ai_agent import rule_based_sentiment
        res = rule_based_sentiment("TEST", [
            {"title": "Company reports losses after lawsuit filed"},
        ])
        self.assertIn("losses", res["neg_hits"])
        self.assertTrue(res["risk_flag"])

    def test_severe_keyword(self):
        from ai_agent import rule_based_sentiment
        res = rule_based_sentiment("TEST", [{"title": "SEC investigation opened into accounting"}])
        self.assertTrue(res["severe"])
        self.assertTrue(res["risk_flag"])

    def test_llm_json_parse(self):
        from ai_agent import _extract_json
        self.assertEqual(_extract_json('```json\n{"score": 0.5}\n```'), {"score": 0.5})
        self.assertEqual(_extract_json('설명... {"score": -0.2, "label": "NEGATIVE"} 끝'), 
                         {"score": -0.2, "label": "NEGATIVE"})
        self.assertIsNone(_extract_json("JSON 없음"))

    def test_llm_sentiment_used_when_configured(self):
        import ai_agent
        db.set_settings({"cloud_api_key": "sk-test", "cloud_model": "test-model"})
        fake = mock.Mock(return_value=(True, '{"score": -0.8, "label": "NEGATIVE", '
                                             '"risk_flag": true, "summary": "규제 조사 착수"}'))
        with mock.patch.object(ai_agent, "call_llm", fake):
            res = ai_agent.analyze_news_sentiment("AAPL", [{"title": "Apple faces EU probe"}])
        self.assertEqual(res["engine"].startswith("LLM"), True)
        self.assertTrue(res["risk_flag"])
        self.assertEqual(res["summary"], "규제 조사 착수")
        # Temperature 0.1 및 시스템 프롬프트 확인
        args, kwargs = fake.call_args
        self.assertEqual(kwargs.get("temperature"), 0.1)

    def test_llm_failure_falls_back_to_rule(self):
        import ai_agent
        db.set_settings({"cloud_api_key": "sk-test"})
        with mock.patch.object(ai_agent, "call_llm", return_value=(False, "timeout")):
            res = ai_agent.analyze_news_sentiment("AAPL", [{"title": "Apple beats estimates"}])
        self.assertEqual(res["engine"], "RULE")
        self.assertEqual(res["label"], "POSITIVE")

    def test_risk_filter_blocks_negative(self):
        import ai_agent
        with mock.patch.object(ai_agent, "analyze_news_sentiment", return_value={
                "ticker": "AAPL", "score": -0.9, "label": "NEGATIVE", "risk_flag": True,
                "summary": "악재", "engine": "RULE"}):
            out = ai_agent.risk_filter_before_buy("AAPL")
        self.assertFalse(out["allow"])


# ---------------------------------------------------------------------------
    def test_call_llm_key_override_uses_supplied_key(self):
        """저장 전 입력한 키로도 실제 모델 호출 테스트가 되어야 한다(예전엔 조용히 생략)."""
        import ai_agent
        seen = {}

        class Resp:
            status_code = 200
            text = "{}"

            def json(self):
                return {"choices": [{"message": {"content": "OK"}}]}

        def fake_post(url, headers=None, json=None, timeout=None):
            seen["url"] = url
            seen["auth"] = (headers or {}).get("Authorization")
            return Resp()

        db.set_setting("cloud_api_key", "saved-key")
        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            ok, msg = ai_agent.test_cloud_connection("brand-new-key",
                                                     base_url="https://openrouter.ai/api/v1")
        self.assertTrue(ok)
        self.assertEqual(seen["auth"], "Bearer brand-new-key")
        self.assertTrue(seen["url"].endswith("/chat/completions"))

class TestEngine(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "PAPER", "bot_budget_usd": 37.40})

    def _fake_market(self, bull=("QQQ",)):
        def fake_stock(ticker):
            price = {"QQQ": 400.0, "SPY": 600.0, "SCHD": 30.0, "SOXX": 250.0,
                     "AAPL": 185.0, "NVDA": 180.0, "MSFT": 500.0}.get(ticker, 100.0)
            return full_quote(ticker, price=price,
                              trend="BULL" if ticker in bull else "BEAR",
                              ema10=price * (0.99 if ticker in bull else 1.03),
                              ema30=price * (0.97 if ticker in bull else 1.01),
                              sma50=price * (0.96 if ticker in bull else 1.02))
        return fake_stock

    def test_cycle_buys_on_signal_and_respects_budget(self):
        import engine
        with mock.patch("market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]), \
                mock.patch("market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        self.assertEqual(res["broker"], "PAPER")
        self.assertGreaterEqual(len(res["trades"]), 1)
        bought = [t for t in res["trades"] if t["action"] == "BUY"]
        self.assertTrue(bought)
        summary = db.get_portfolio_summary("PAPER")
        self.assertLessEqual(summary["invested_cost_usd"], 37.40 + 1e-6)
        self.assertGreater(summary["position_count"], 0)

    def test_stop_loss_sells_only_bot_position(self):
        import engine
        # 봇 보유: 손실 상태 포지션 1개
        db.upsert_position("PAPER", "QQQ", 0.05, 500.0, 400.0)
        led = db.get_ledger("PAPER")
        db.update_cash("PAPER", led["cash_usd"])

        def fake_stock(ticker):
            price = {"QQQ": 400.0}.get(ticker, 100.0)
            return full_quote(ticker, price=price, trend="BEAR",
                              ema10=price * 1.03, ema30=price * 1.01, sma50=price * 1.02)

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake_stock), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        sells = [t for t in res["trades"] if t["action"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["ticker"], "QQQ")
        self.assertEqual(db.get_positions("PAPER"), [])

    def test_quick_check(self):
        import engine
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}):
            qc = engine.quick_check("PAPER")
        self.assertEqual(qc["broker"], "PAPER")
        self.assertIn("market", qc)
        self.assertTrue(any(c["ticker"] == "QQQ" for c in qc["candidates"]))


# ---------------------------------------------------------------------------
class TestEngineIsolation(TempDBMixin, unittest.TestCase):
    """토스 실계좌에 기존 보유주식이 있어도 봇이 절대 매도하지 않는지 (코드 레벨 이중 가드)."""

    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "TOSS", "live_unlock": "true",
                         "live_unlock_TOSS": "true", "live_unlock_KIS": "true", "bot_budget_usd": 37.40})
        db.set_budget_cap("TOSS", 37.40)
        db.ensure_ledger("TOSS", 37.40)
        # 사용자가 토스 앱에서 직접 보유 중인 10주 (봇 매수 기록 없음)
        db.replace_broker_holdings("TOSS", [
            {"symbol": "AAPL", "name": "Apple", "qty": 10, "avg_price": 200.0,
             "last_price": 150.0, "market_value": 1500.0, "currency": "USD"},
        ])

    def test_no_sell_for_manual_holdings(self):
        import engine
        from brokers.toss_broker import TossBroker

        def fake_stock(ticker):
            price = {"AAPL": 150.0}.get(ticker, 100.0)
            return full_quote(ticker, price=price, trend="BEAR",
                              ema10=price * 1.03, ema30=price * 1.01, sma50=price * 1.02)

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake_stock), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]), \
                mock.patch.object(TossBroker, "place_order",
                                  side_effect=AssertionError("실제 주문이 호출되면 안 됩니다")):
            res = engine.run_trading_cycle("TOSS")
        self.assertEqual([t for t in res["trades"] if t["action"] == "SELL"], [])
        self.assertEqual(db.get_broker_holdings("TOSS")[0]["qty"], 10)  # 계좌 보유분 그대로
        self.assertEqual(db.get_positions("TOSS"), [])

    def test_sell_limited_to_bot_qty(self):
        import engine
        from brokers.toss_broker import TossBroker
        db.upsert_position("TOSS", "AAPL", 0.2, 200.0, 200.0, source="BOT")
        broker = TossBroker()
        now = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)  # NY 10:00 (금) 정규장
        sent = []

        def fake_place(symbol, side, qty, price=None, order_type="LIMIT",
                       client_order_id=None, dry_run=True, apply_in_broker=True):
            sent.append({"qty": qty, "order_type": order_type, "dry_run": dry_run})
            return {"ok": True, "order_id": "OID9", "client_order_id": "c9", "status": "SENT",
                    "filled_qty": 0.0, "avg_fill_price": None, "message": "접수", "dry_run": dry_run,
                    "request": {}, "raw": {}}

        with mock.patch.object(TossBroker, "place_order", side_effect=fake_place):
            over = engine.execute_order("TOSS", broker, "AAPL", "SELL", 0.5, 200.0, "테스트 매도",
                                        rate=1337.0, order_type="MARKET", now=now)
            self.assertTrue(over["blocked"])
            self.assertIn("봇 보유분만 매도", over["message"])
            # 차단 시에는 드라이런 미리보기만 남고 실제 전송(dry_run=False)은 없어야 한다
            self.assertEqual([c for c in sent if not c["dry_run"]], [])
            ok = engine.execute_order("TOSS", broker, "AAPL", "SELL", 0.2, 200.0, "테스트 매도",
                                      rate=1337.0, order_type="MARKET", now=now)
        self.assertTrue(ok["ok"], ok)
        real_calls = [c for c in sent if not c["dry_run"]]
        self.assertEqual(len(real_calls), 1)
        self.assertEqual(real_calls[0]["qty"], 0.2)
        self.assertEqual(real_calls[0]["order_type"], "MARKET")
        orders = db.get_orders(limit=5, broker="TOSS")
        self.assertEqual(orders[0]["dry_run"], "N")
        self.assertEqual(orders[0]["status"], "SENT")

# ---------------------------------------------------------------------------
class TestReport(TempDBMixin, unittest.TestCase):
    def test_report_generates(self):
        import report
        db.upsert_position("PAPER", "AAPL", 0.026, 354.88, 356.27)
        with mock.patch("report.fetch_exchange_rate",
                        return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}):
            text = report.generate_daily_report()
        self.assertIn("미국주식 AI 퀀트 일일 리포트", text)
        self.assertIn("총 평가자산", text)
        self.assertIn("AAPL", text)



# ===========================================================================
# v1.2 회귀 테스트
# ===========================================================================
def full_quote(ticker, price=100.0, trend="BULL", rsi=55.0, gap=0.2, age=5.0, bar_age=0.1,
               atr=None, sma50=None, ema10=None, ema30=None):
    """신선도·지표 메타데이터까지 갖춘 시세 dict (엔진/안전장치 통과용).

    v1.3 진입 규칙(EMA10>EMA30, 현재가>EMA10, 현재가>SMA50)을 만족하도록
    기본값을 가격에서 유도한다. trend="BEAR" 면 이평을 역배열로 만든다.
    """
    bull = str(trend).upper() == "BULL"
    e10 = price * (0.99 if bull else 1.03) if ema10 is None else ema10
    e30 = price * (0.97 if bull else 1.01) if ema30 is None else ema30
    s50 = price * (0.96 if bull else 1.02) if sma50 is None else sma50
    return {
        "ticker": ticker, "current_price": price, "prev_close": price, "change_pct": 0.3,
        "ema5": price * 0.98, "ema20": price * 0.95, "sma5": price * 0.98, "sma20": price * 0.95,
        "ema10": round(e10, 2), "ema30": round(e30, 2), "sma50": round(s50, 2),
        "atr14": round(price * 0.02, 3) if atr is None else atr,
        "atr_pct": 2.0,
        "rsi14": rsi, "gap_pct": gap, "trend": trend,
        "trend_v13": "BULL" if float(e10) > float(e30) else "BEAR",
        "closes": [price] * 20, "bars": 60,
        "market_time": 1, "quote_time": "2026-11-14 14:00:00 UTC",
        "data_age_min": age, "last_bar_date": "2026-11-13", "bar_age_days": bar_age,
    }


class TestDatabaseV12(TempDBMixin, unittest.TestCase):
    def test_cash_keeps_four_decimals(self):
        """소액 계좌에서 2자리 반올림으로 잔액이 새지 않도록 4자리로 보관한다."""
        db.update_cash("PAPER", 18.812345)
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], 18.8123, places=4)

    def test_wal_and_busy_timeout(self):
        self.assertEqual(db.journal_mode(), "wal")
        self.assertEqual(db.integrity_check(), ["ok"])

    def test_new_schema_present(self):
        self.assertIn("peak_price", db.table_columns("positions"))
        self.assertIn("rsi14", db.table_columns("decision_logs"))
        self.assertIn("paused", db.table_columns("bot_risk_state"))
        versions = {v["version"] for v in db.get_strategy_versions()}
        self.assertIn("v1.2", versions)

    def test_legacy_positions_migration_preserves_data(self):
        import sqlite3
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        path = os.path.join(tmp2.name, "legacy.db")
        old_path, db.DB_PATH = db.DB_PATH, path
        self.addCleanup(lambda: setattr(db, "DB_PATH", old_path))
        conn = sqlite3.connect(path)
        conn.executescript("""
        CREATE TABLE portfolio (id INTEGER PRIMARY KEY, cash REAL NOT NULL,
            initial_capital REAL NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE positions (ticker TEXT PRIMARY KEY, shares REAL NOT NULL,
            avg_price REAL NOT NULL, current_price REAL NOT NULL,
            unrealized_pnl REAL NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            ticker TEXT NOT NULL, action TEXT NOT NULL, price REAL NOT NULL, qty REAL NOT NULL,
            fee REAL NOT NULL, pnl REAL DEFAULT 0.0, reason TEXT NOT NULL, market_condition TEXT);
        INSERT INTO portfolio (id, cash, initial_capital, updated_at)
            VALUES (1, 12.0, 37.40, '2026-11-13 10:00:00');
        INSERT INTO positions (ticker, shares, avg_price, current_price, unrealized_pnl, updated_at)
            VALUES ('AAPL', 0.026, 354.88, 356.27, 0.036, '2026-11-13 10:00:00');
        INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason)
            VALUES ('2026-11-13 09:00:00', 'AAPL', 'BUY', 354.88, 0.026, 0, 0, 'legacy');
        """)
        conn.commit()
        conn.close()

        db.init_db()
        pos = db.get_positions("PAPER")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["shares"], 0.026, places=6)
        self.assertEqual(pos[0]["source"], "BOT")
        self.assertAlmostEqual(pos[0]["peak_price"], 356.27, places=4)
        trades = db.get_trades(broker="PAPER")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["status"], "FILLED")
        self.assertEqual(trades[0]["broker"], "PAPER")
        self.assertAlmostEqual(db.get_portfolio("PAPER")["cash"], 12.0, places=2)

    def test_clean_float_removes_residual(self):
        self.assertEqual(db.clean_float(0.026 - 0.026), 0.0)
        self.assertEqual(db.clean_float(1e-12), 0.0)
        self.assertAlmostEqual(db.clean_float(0.30000000000000004, 6), 0.3, places=9)

    def test_concurrent_writes_threads(self):
        import threading
        errors = []

        def worker(n):
            try:
                for i in range(15):
                    db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.001, reason=f"w{n}-{i}")
                    db.add_decision_log("PAPER", "AAPL", "BUY", "SKIPPED", "동시성", price=100.0)
            except Exception as exc:  # pragma: no cover - 실패 시 보고
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(db.get_trades(limit=100, broker="PAPER")), 60)
        self.assertEqual(len(db.get_decision_logs(limit=100)), 60)

    def test_decision_log_roundtrip(self):
        db.add_decision_log("PAPER", "qqq", "BUY", "SKIPPED", "RSI 과열", price=400.12,
                            ema5=399.0, ema20=390.5, rsi14=81.3, gap_pct=1.2, trend="BULL")
        rows = db.get_decision_logs(limit=10, symbols=["QQQ"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], "QQQ")
        self.assertEqual(rows[0]["decision"], "SKIPPED")
        self.assertAlmostEqual(rows[0]["rsi14"], 81.3, places=2)
        self.assertEqual(db.get_decision_logs(decisions=["EXECUTED"]), [])

    def test_risk_state_daily_reset(self):
        db.register_trade_result("PAPER", -1.0, limit=3, date="2026-11-14")
        db.register_trade_result("PAPER", -2.0, limit=3, date="2026-11-14")
        state = db.get_risk_state("PAPER", "2026-11-14")
        self.assertEqual(state["consecutive_losses"], 2)
        self.assertEqual(state["paused"], 0)
        db.register_trade_result("PAPER", -0.5, limit=3, date="2026-11-14")
        self.assertEqual(db.get_risk_state("PAPER", "2026-11-14")["paused"], 1)
        # 날짜가 바뀌면 자동 리셋
        reset = db.get_risk_state("PAPER", "2026-11-15")
        self.assertEqual(reset["consecutive_losses"], 0)
        self.assertEqual(reset["paused"], 0)
        # 이익이 나면 연속 손실 카운트 리셋
        db.register_trade_result("PAPER", -1.0, limit=3, date="2026-11-15")
        db.register_trade_result("PAPER", 0.5, limit=3, date="2026-11-15")
        self.assertEqual(db.get_risk_state("PAPER", "2026-11-15")["consecutive_losses"], 0)


class TestSafetyV12(TempDBMixin, unittest.TestCase):
    OPEN = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)   # NY 10:00 EST (금)

    def setUp(self):
        super().setUp()
        import safety
        self.safety = safety

    def test_rejects_zero_or_negative(self):
        for qty, price in ((0, 100.0), (-1, 100.0), (1, 0), (1, -5)):
            res = self.safety.check_order("PAPER", "AAPL", "BUY", qty, price,
                                          now=self.OPEN, ignore_market_hours=True)
            self.assertFalse(res.allowed, (qty, price))
            self.assertTrue(any("주문 파라미터" in r for r in res.reasons))

    def test_stale_data_blocks_entry(self):
        ok, why, _ = self.safety.quote_freshness(full_quote("SPY", age=5), now=self.OPEN)
        self.assertTrue(ok, why)
        bad, why2, _ = self.safety.quote_freshness(full_quote("SPY", age=120), now=self.OPEN)
        self.assertFalse(bad)
        self.assertIn("지연", why2)
        old, why3, _ = self.safety.quote_freshness(full_quote("SPY", bar_age=9.0), now=self.OPEN)
        self.assertFalse(old)
        self.assertIn("정체", why3)
        empty, why4, _ = self.safety.quote_freshness(None, now=self.OPEN)
        self.assertFalse(empty)
        self.assertIn("시세 데이터 없음", why4)
        # 장 마감 후에는 지연을 이유로 막지 않는다
        closed = datetime(2026, 11, 13, 23, 30, tzinfo=timezone.utc)
        self.assertTrue(self.safety.quote_freshness(full_quote("SPY", age=300), now=closed)[0])

    def test_gap_and_rsi_guards(self):
        checks = dict((n, (ok, why)) for n, ok, why in self.safety.entry_guards(
            full_quote("QQQ", gap=6.2, rsi=81.0), now=self.OPEN))
        self.assertFalse(checks["시가 갭 가드"][0])
        self.assertFalse(checks["RSI 과열 가드"][0])
        checks2 = dict((n, ok) for n, ok, _ in self.safety.entry_guards(
            full_quote("QQQ", gap=1.0, rsi=60.0), now=self.OPEN))
        self.assertTrue(checks2["시가 갭 가드"])
        self.assertTrue(checks2["RSI 과열 가드"])
        db.set_settings({"gap_guard": "false", "rsi_guard": "false"})
        self.assertEqual(len(self.safety.entry_guards(full_quote("QQQ", gap=9, rsi=99),
                                                      now=self.OPEN)), 1)  # 신선도만

    def test_check_order_blocks_on_guard(self):
        res = self.safety.check_order("PAPER", "QQQ", "BUY", 0.01, 100.0, now=self.OPEN,
                                      ignore_market_hours=True, quote=full_quote("QQQ", rsi=90),
                                      entry=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("RSI" in r for r in res.reasons))

    def test_trailing_stop(self):
        pos = {"avg_price": 100.0, "current_price": 104.0, "peak_price": 106.5}
        status = self.safety.trailing_stop_status(pos)
        self.assertTrue(status["hit"])
        self.assertGreater(status["drop_pct"], 2.0)
        pos2 = {"avg_price": 100.0, "current_price": 105.5, "peak_price": 106.5}
        self.assertFalse(self.safety.trailing_stop_status(pos2)["hit"])
        # 고점 수익이 활성 기준(1.5%) 미만이면 작동하지 않는다
        pos3 = {"avg_price": 100.0, "current_price": 99.0, "peak_price": 100.5}
        self.assertFalse(self.safety.trailing_stop_status(pos3)["hit"])
        db.set_setting("trailing_stop", "false")
        self.assertIsNone(self.safety.trailing_stop_status(pos))

    def test_consecutive_loss_pauses_new_buys(self):
        for _ in range(3):
            db.register_trade_result("PAPER", -0.5, limit=3)
        paused, why = self.safety.buy_paused("PAPER")
        self.assertTrue(paused)
        self.assertIn("연속 손실", why)
        res = self.safety.check_order("PAPER", "SPY", "BUY", 0.01, 100.0, now=self.OPEN,
                                      ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("연속 손실" in r for r in res.reasons))
        # 매도는 허용
        db.upsert_position("PAPER", "SPY", 0.01, 100.0, 100.0)
        sell = self.safety.check_order("PAPER", "SPY", "SELL", 0.01, 100.0, now=self.OPEN,
                                       ignore_market_hours=True)
        self.assertTrue(sell.allowed, sell.reasons)

    def test_dst_uses_zoneinfo_offsets(self):
        summer = datetime(2026, 7, 15, 15, 0, tzinfo=timezone.utc)
        winter = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(self.safety.market_status_text(summer)["ny_offset"], "-0400")
        self.assertEqual(self.safety.market_status_text(winter)["ny_offset"], "-0500")


class TestEngineV12(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "PAPER", "bot_budget_usd": 37.40,
                         "take_profit_pct": 0.20, "stop_loss_pct": -0.10})

    def _patch(self, fake, rate=1337.0):
        return [
            mock.patch("engine.market_data.fetch_stock_data", side_effect=fake),
            mock.patch("engine.market_data.fetch_exchange_rate",
                       return_value={"rate": rate, "change": 0.0, "change_pct": 0.0}),
            mock.patch("engine.market_data.fetch_stock_news", return_value=[]),
        ]

    def test_entry_skip_logged_with_indicators(self):
        import engine

        def fake(ticker):
            if ticker == "QQQ":
                return full_quote(ticker, price=400.0, rsi=88.0)
            return full_quote(ticker, price=100.0, trend="BEAR", rsi=50.0)

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            engine.run_trading_cycle("PAPER")
        logs = db.get_decision_logs(limit=50)
        qqq = [r for r in logs if r["symbol"] == "QQQ" and r["action"] == "BUY"]
        self.assertTrue(qqq, logs)
        self.assertEqual(qqq[0]["decision"], "SKIPPED")
        self.assertIn("RSI", qqq[0]["reason"])
        self.assertAlmostEqual(qqq[0]["rsi14"], 88.0, places=2)
        self.assertIsNotNone(qqq[0]["ema5"])
        self.assertIsNotNone(qqq[0]["gap_pct"])

    def test_universe_setting_is_used(self):
        import engine
        db.set_setting("universe", "MSFT")

        def fake(ticker):
            return full_quote(ticker, price=100.0, trend="BULL" if ticker == "MSFT" else "BEAR")

        self.assertEqual(engine.get_universe(), ["MSFT"])
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        bought = [t for t in res["trades"] if t["action"] == "BUY"]
        self.assertTrue(bought)
        self.assertTrue(all(t["ticker"] == "MSFT" for t in bought))

    def test_v13_without_atr_falls_back_to_fixed_stop(self):
        """ATR 을 못 구하는 상황에서도 비상 손절선이 작동해야 한다(무방비 방지)."""
        import engine
        pos = {"avg_price": 100.0, "current_price": 96.0, "peak_price": 100.0, "stop_price": 0.0}
        params = engine.get_params()
        params["strategy_version"] = "v1.3"
        params["stop_loss_pct"] = -0.025
        should, why = engine._exit_reason(pos, {"trend_v13": "BULL"}, params, {})
        self.assertTrue(should)
        self.assertIn("비상 손절", why)
        # ATR 이 정상 산정된 경우엔 스탑가 기준으로만 판단한다
        pos2 = dict(pos, stop_price=90.0)
        should2, why2 = engine._exit_reason(pos2, {"trend_v13": "BULL"}, params, {})
        self.assertFalse(should2, why2)

    def test_atr_chandelier_exit_updates_stop(self):
        """v1.3: 고정 % 트레일링 대신 ATR 샹들리에 스탑으로 청산한다."""
        import engine
        db.upsert_position("PAPER", "QQQ", 0.05, 100.0, 106.0, stop_price=104.0)
        db.update_position_price("PAPER", "QQQ", 106.0, 0.3)
        db.update_position_peak("PAPER", "QQQ", 106.0)

        def fake(ticker):
            return full_quote(ticker, price=103.5 if ticker == "QQQ" else 100.0,
                              trend="BULL" if ticker == "QQQ" else "BEAR")

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        sells = [t for t in res["trades"] if t["action"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertIn("스탑", sells[0]["reason"])
        self.assertEqual(db.get_positions("PAPER"), [])

    def test_atr_stop_ratchets_up_with_peak(self):
        """고점이 오르면 스탑도 따라 올라가고, 내려가지는 않는다."""
        import engine
        params = engine.get_params()
        quote = full_quote("QQQ", price=110.0, atr=2.0)
        pos = {"avg_price": 100.0, "current_price": 110.0, "peak_price": 110.0, "stop_price": 0}
        stop1 = engine.v13_stop_value(pos, quote, params)     # 110 - 3*2 = 104
        self.assertAlmostEqual(stop1, 104.0, places=2)
        pos2 = {"avg_price": 100.0, "current_price": 108.0, "peak_price": 130.0, "stop_price": 104.0}
        stop2 = engine.v13_stop_value(pos2, quote, params)    # 130 - 6 = 124 (상향)
        self.assertAlmostEqual(stop2, 124.0, places=2)
        pos3 = {"avg_price": 100.0, "current_price": 105.0, "peak_price": 106.0, "stop_price": 104.0}
        stop3 = engine.v13_stop_value(pos3, quote, params)    # 106 - 6 = 100 → 기존 104 유지
        self.assertAlmostEqual(stop3, 104.0, places=2)

    def test_v12_mode_keeps_percent_trailing(self):
        """v1.2 모드를 선택하면 기존 고정 -2% 트레일링이 그대로 작동한다."""
        import engine
        db.set_setting("strategy_version", "v1.2")
        db.upsert_position("PAPER", "QQQ", 0.05, 100.0, 106.0)
        db.update_position_price("PAPER", "QQQ", 106.0, 0.3)
        db.update_position_peak("PAPER", "QQQ", 106.0)

        def fake(ticker):
            return full_quote(ticker, price=103.5 if ticker == "QQQ" else 100.0,
                              trend="BULL" if ticker == "QQQ" else "BEAR")

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        sells = [t for t in res["trades"] if t["action"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertIn("트레일링", sells[0]["reason"])
        self.assertEqual(db.get_positions("PAPER"), [])

    def test_daily_return_same_day_not_vs_initial(self):
        import engine
        # 초기 자본을 작게 두고, 같은 날 스냅샷이 이미 있는 상태에서 재실행
        db.save_snapshot("2099-01-01", 37.40, 37.40, 0.0, 0.0, 0.0, "현금", "seed", "PAPER")
        db.update_cash("PAPER", 37.40)
        db.set_day_start_equity("PAPER", 37.40)
        db.set_setting("initial_capital_usd", 1.0)

        def fake(ticker):
            return full_quote(ticker, price=100.0, trend="BEAR")

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        self.assertLess(abs(res["daily_return_pct"]), 1.0, res["daily_return_pct"])

    def test_consecutive_loss_blocks_buy_cycle(self):
        import engine
        for _ in range(3):
            db.register_trade_result("PAPER", -0.2, limit=3)
        with mock.patch("engine.market_data.fetch_stock_data",
                        side_effect=lambda t: full_quote(t, price=100.0)), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        self.assertEqual([t for t in res["trades"] if t["action"] == "BUY"], [])
        logs = db.get_decision_logs(limit=5)
        self.assertTrue(any("신규 매수 중지" in r["reason"] for r in logs))


class TestBrokerV12(TempDBMixin, unittest.TestCase):
    def _toss(self):
        from brokers.toss_broker import TossBroker
        return TossBroker(client_id="cid", client_secret="sec", account_seq=1)

    def test_toss_status_accepts_symbol_kwarg(self):
        broker = self._toss()
        with mock.patch.object(type(broker), "_request", return_value={"result": {
                "status": "FILLED", "execution": {"filledQuantity": "0.5",
                                                  "averageFilledPrice": "100.5"}}}):
            st = broker.get_order_status("o-1", symbol="AAPL")
        self.assertEqual(st["status"], "FILLED")
        self.assertAlmostEqual(st["filled_qty"], 0.5)

    def test_toss_idempotency_key_reused_on_retry(self):
        broker = self._toss()
        bodies = []

        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            bodies.append(json)
            resp = mock.Mock()
            if len(bodies) == 1:
                import requests as rq
                raise rq.RequestException("timeout")
            resp.status_code = 200
            resp.json.return_value = {"result": {"orderId": "oid-1", "clientOrderId": json["clientOrderId"]}}
            return resp

        with mock.patch("brokers.toss_broker.requests.request", side_effect=fake_request), \
                mock.patch.object(broker, "_check_config", return_value=True), \
                mock.patch.object(broker, "get_token", return_value="tok"), \
                mock.patch.object(broker, "_resolve_account_seq", return_value=1):
            res = broker.place_order("AAPL", "BUY", 1, 200.0, "LIMIT", dry_run=False)
        self.assertEqual(res["order_id"], "oid-1")
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["clientOrderId"], bodies[1]["clientOrderId"])
        self.assertTrue(bodies[0]["clientOrderId"].startswith("qb"))

    def test_toss_tick_price_rounding(self):
        from brokers.toss_broker import _tick_price
        self.assertEqual(_tick_price(123.456), "123.46")
        self.assertEqual(_tick_price(100.0), "100")
        self.assertEqual(_tick_price(0.123456), "0.1235")

    def test_toss_fractional_minimum_amount(self):
        from brokers.base import BrokerError
        broker = self._toss()
        with self.assertRaises(BrokerError):
            broker.validate_order("AAPL", "BUY", 0.001, 100.0, "MARKET")  # $0.10 < $1
        self.assertTrue(broker.validate_order("AAPL", "BUY", 0.05, 100.0, "MARKET"))

    def test_kis_reconcile_applies_pending_fill_once(self):
        import engine
        db.set_settings({"kis_appkey": "k", "kis_appsecret": "s", "kis_cano": "50123456"})
        db.add_trade("KIS", "AAPL", "BUY", 100.0, 1.0, fee=0.05, reason="접수", status="PENDING",
                     order_id="k-1", amount_usd=100.0)
        db.upsert_position("KIS", "AAPL", 1.0, 100.0, 100.0)
        db.log_order("KIS", "AAPL", "BUY", 1.0, 100.0, "LIMIT", status="PENDING",
                     order_id="k-1", dry_run="N")
        fake_status = {"status": "FILLED", "filled_qty": 1.0, "avg_fill_price": 100.0}
        with mock.patch("engine.get_broker") as gb:
            broker = mock.Mock()
            broker.is_external = True
            broker.get_order_status.return_value = fake_status
            gb.return_value = broker
            first = engine.reconcile_orders("KIS")
        self.assertEqual(len([r for r in first if r.get("filled")]), 1)
        with mock.patch("engine.get_broker") as gb:
            broker = mock.Mock()
            broker.is_external = True
            broker.get_order_status.return_value = fake_status
            gb.return_value = broker
            second = engine.reconcile_orders("KIS")
        self.assertEqual([r for r in second if r.get("filled")], [])

    def test_paper_rejects_bad_price(self):
        from brokers.base import BrokerError
        from brokers.paper_broker import PaperBroker
        b = PaperBroker()
        with self.assertRaises(BrokerError):
            b.validate_order("AAPL", "BUY", 1, 0)
        with self.assertRaises(BrokerError):
            b.validate_order("AAPL", "BUY", 0, 100)

    def test_paper_full_sell_leaves_no_residual(self):
        from brokers.paper_broker import PaperBroker
        b = PaperBroker()
        db.update_cash("PAPER", 100.0)
        b.place_order("AAPL", "BUY", 0.3, 100.0, apply_in_broker=True, dry_run=False)
        pos = db.get_positions("PAPER")[0]
        b.place_order("AAPL", "SELL", pos["shares"], 110.0, apply_in_broker=True, dry_run=False)
        self.assertEqual(db.get_positions("PAPER"), [])


class TestFailureIsolationV12(TempDBMixin, unittest.TestCase):
    """브로커 주문 실패·거부가 봇 원장/포지션을 절대 오염시키지 않는지."""

    OPEN = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)  # NY 10:00 EST

    def test_broker_error_leaves_ledger_clean(self):
        import engine
        from brokers.base import BrokerError
        db.set_settings({"broker_mode": "TOSS", "live_unlock": "true",
                         "live_unlock_TOSS": "true", "live_unlock_KIS": "true",
                         "toss_client_id": "cid", "toss_client_secret": "sec",
                         "toss_account_seq": "1"})
        cash_before = db.get_ledger("TOSS")["cash_usd"]
        broker = mock.Mock()
        broker.is_external = True
        broker.place_order.side_effect = BrokerError("주문 거부: 잔고 부족")
        res = engine.execute_order("TOSS", broker, "AAPL", "BUY", 1, 10.0, "테스트",
                                   rate=1337.0, now=self.OPEN)
        self.assertFalse(res["ok"])
        self.assertIn("주문 실패", res["message"])
        self.assertAlmostEqual(db.get_ledger("TOSS")["cash_usd"], cash_before, places=4)
        self.assertEqual(db.get_positions("TOSS"), [])
        statuses = [t["status"] for t in db.get_trades(limit=5, broker="TOSS")]
        # v1.5: 주문 거부는 REJECTED, 접수 여부 불명은 UNKNOWN 으로 구분해 기록한다.
        self.assertIn("REJECTED", statuses)

    def test_apply_fill_rejects_oversell_without_changing_cash(self):
        """v1.5: 브로커가 보유보다 많이 체결됐다고 보고해도 원장을 망가뜨리지 않는다.

        (이전에는 ValueError 로 사이클이 끊겨 브로커에는 팔렸는데 원장은 그대로였다.)
        보유분까지만 반영하고, 초과분은 회고(ai_reflections)에 남긴다."""
        import engine
        db.update_cash("PAPER", 20.0)
        db.upsert_position("PAPER", "AAPL", 0.1, 100.0, 100.0)
        cash_before = db.get_ledger("PAPER")["cash_usd"]
        engine.apply_fill("PAPER", "AAPL", "SELL", 1.0, 100.0, "과다 매도")
        # 0.1주만 반영되어 현금은 +$10 (수수료 0)
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], cash_before + 10.0, places=4)
        self.assertEqual(db.get_positions("PAPER"), [])
        trades = db.get_trades(limit=5, broker="PAPER")
        self.assertAlmostEqual(trades[0]["qty"], 0.1, places=6)

    def test_apply_fill_without_bot_position_still_raises(self):
        import engine
        with self.assertRaises(ValueError):
            engine.apply_fill("PAPER", "MSFT", "SELL", 0.1, 100.0, "보유 없음 매도")


class TestMarketDataV12(unittest.TestCase):
    def test_parse_chart_handles_none_and_computes_indicators(self):
        import market_data
        closes = [100 + i for i in range(30)]
        stamps = [1700000000 + i * 86400 for i in range(30)]
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": 130.5, "previousClose": 129.0,
                     "regularMarketTime": stamps[-1]},
            "timestamp": stamps,
            "indicators": {"quote": [{
                "open": [c - 0.5 for c in closes], "high": [c + 1 for c in closes],
                "low": [c - 1 for c in closes], "close": closes,
                "volume": [1000] * 28 + [None, None],
            }]},
        }]}}
        data = market_data._parse_chart(payload, "TEST")
        self.assertEqual(data["current_price"], 130.5)
        self.assertIsNotNone(data["rsi14"])
        self.assertGreaterEqual(data["rsi14"], 0)
        self.assertEqual(data["trend"], "BULL")
        self.assertIsNotNone(data["gap_pct"])
        self.assertIsNotNone(data["data_age_min"])
        self.assertEqual(data["bars"], 30)

    def test_parse_chart_empty_returns_none(self):
        import market_data
        self.assertIsNone(market_data._parse_chart({"chart": {"result": []}}, "X"))
        self.assertIsNone(market_data._parse_chart({}, "X"))
        self.assertIsNone(market_data._parse_chart({"chart": {"result": [None]}}, "X"))

    def test_rsi_edges(self):
        import market_data
        self.assertIsNone(market_data.rsi([100.0] * 5))
        self.assertEqual(market_data.rsi([100 + i for i in range(30)]), 100.0)
        falling = market_data.rsi([100 - i for i in range(30)])
        self.assertLess(falling, 1.0)

    def test_fetch_stock_data_none_on_network_failure(self):
        import market_data
        market_data.clear_cache()
        with mock.patch("market_data._get_json", return_value=None):
            self.assertIsNone(market_data.fetch_stock_data("AAPL", force=True))

    def test_cache_is_used(self):
        import market_data
        market_data.clear_cache()
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": 10.0, "previousClose": 9.5, "regularMarketTime": 1},
            "timestamp": [1700000000 + i * 86400 for i in range(25)],
            "indicators": {"quote": [{"open": [10] * 25, "high": [10] * 25, "low": [10] * 25,
                                      "close": [10.0] * 25, "volume": [1] * 25}]},
        }]}}
        with mock.patch("market_data._get_json", return_value=payload) as m:
            market_data.fetch_stock_data("ZZZ", force=True)
            market_data.fetch_stock_data("ZZZ")
        self.assertEqual(m.call_count, 1)


class TestBacktesterV12(unittest.TestCase):
    def _histories(self, days=260, trend=0.15):
        import math
        out = {}
        for idx, sym in enumerate(("SPY", "AAA", "BBB")):
            rows = []
            for i in range(days):
                base = 100 + idx * 10
                price = base * (1 + trend * i / days) + math.sin(i / 7) * 2
                rows.append({"date": f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}",
                             "o": price * 0.999, "h": price * 1.01, "l": price * 0.99,
                             "c": round(price, 2), "v": 1000})
            # 날짜 중복 제거
            seen, clean = set(), []
            for r in rows:
                if r["date"] in seen:
                    continue
                seen.add(r["date"])
                clean.append(r)
            out[sym] = clean
        return out

    def test_backtest_runs_with_split_and_metrics(self):
        import backtester
        hist = self._histories()
        res = backtester.run_backtest(universe=["SPY", "AAA", "BBB"], histories=hist,
                                      initial_cash=37.40)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn("in_sample", res["periods"])
        self.assertIn("out_of_sample", res["periods"])
        is_days = res["periods"]["in_sample"]["days"]
        oos_days = res["periods"]["out_of_sample"]["days"]
        self.assertGreater(is_days, oos_days)
        for period in ("in_sample", "out_of_sample"):
            for key in ("guarded", "alpha", "spy"):
                m = res["periods"][period][key]
                for field in ("total_return_pct", "sharpe", "mdd_pct", "profit_factor",
                              "win_rate_pct", "trades", "final_equity", "cagr_pct",
                              "avg_trade_pct", "start", "end"):
                    self.assertIn(field, m)
            self.assertEqual(len(res["series"][period]["dates"]),
                             len(res["series"][period]["guarded"]))

    def test_backtest_missing_benchmark(self):
        import backtester
        res = backtester.run_backtest(universe=["AAA"], histories={"AAA": self._histories()["AAA"]})
        self.assertFalse(res["ok"])
        self.assertIn("SPY", res.get("error", ""))


class TestDiagnosticsV12(TempDBMixin, unittest.TestCase):
    def test_self_check_runs_readonly(self):
        import diagnostics
        result = diagnostics.run_self_check(check_network=False)
        self.assertTrue(result["checks"])
        # v1.9.1: '증권사 보유 대조'처럼 데이터가 없어 판단할 수 없는 항목은 SKIP 으로 돌려준다.
        self.assertEqual(set(result["summary"]), {"PASS", "WARN", "FAIL", "SKIP"})
        self.assertTrue(any(c["name"] == "DB 무결성" for c in result["checks"]))
        self.assertTrue(any(c["name"] == "WAL 동시성 모드" for c in result["checks"]))
        self.assertTrue(any(c["name"] == "회계 항등식" for c in result["checks"]))


class TestDiagnosticsEdgeV12(unittest.TestCase):
    def test_uninitialized_db_reports_fail_not_crash(self):
        import diagnostics
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = db.DB_PATH
        db.DB_PATH = os.path.join(tmp.name, "blank.db")
        self.addCleanup(lambda: setattr(db, "DB_PATH", old))
        result = diagnostics.run_self_check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["summary"]["FAIL"], 1)
        self.assertIn("settings", result["checks"][0]["detail"])


class TestPackagingV12(unittest.TestCase):
    def test_bat_files_are_crlf(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        names = ["1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat", "3-자동매매_백그라운드_시작.bat"]
        found = 0
        for name in names:
            path = os.path.join(root, name)
            if not os.path.exists(path):
                # 메일 발송용 패키지는 .bat 을 .bat.txt 로 바꿔 담는다(첨부 차단 회피).
                alt = path + ".txt"
                if os.path.exists(alt):
                    path = alt
                else:
                    self.fail(name)
            with open(path, "rb") as f:
                data = f.read()
            self.assertIn(b"\r\n", data, name)
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), f"{name}: LF-only line 존재")
            self.assertIn(b"chcp 65001", data, name)
            self.assertIn(b"%~dp0", data, name)
            found += 1
        self.assertEqual(found, 3)

    def test_requirements_cover_third_party_imports(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "requirements.txt"), encoding="utf-8") as f:
            req = f.read().lower()
        modules = ["app.py", "engine.py", "database.py", "safety.py", "ai_agent.py",
                   "market_data.py", "backtester.py", "diagnostics.py", "bot_runner.py",
                   "report.py", "brokers/toss_broker.py", "brokers/kis_broker.py",
                   "brokers/paper_broker.py", "trading_loop.py"]
        import ast
        stdlib = set(sys.stdlib_module_names) | {"database", "engine", "safety", "market_data",
                                                 "ai_agent", "backtester", "diagnostics", "report",
                                                 "brokers", "app", "concentration",
                                                 "security", "live_status", "preflight",
                                                 "ui_html", "trading_loop",
                                                 "dca_metrics"}
        external = set()
        for rel in modules:
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        external.add(a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    external.add(node.module.split(".")[0])
        external -= stdlib
        mapping = {"PIL": "pillow", "plotly": "plotly", "pandas": "pandas",
                   "streamlit": "streamlit", "requests": "requests"}
        for mod in external:
            pkg = mapping.get(mod, mod).lower()
            self.assertIn(pkg, req, f"{mod} 가 requirements.txt 에 없습니다")

    def test_app_syntax(self):
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "app.py"), encoding="utf-8") as f:
            ast.parse(f.read())


# ---------------------------------------------------------------------------
# v1.3 회귀 테스트 — 이번 디버깅에서 고친 버그/새 전략에 대한 고정 테스트
# ---------------------------------------------------------------------------
class TestMarketCalendarV13(TempDBMixin, unittest.TestCase):
    """미국 휴장일·조기 폐장(하프데이)과 타임존 정규화."""

    def setUp(self):
        super().setUp()
        import safety
        self.safety = safety

    def test_holiday_is_closed(self):
        # 2026-11-26 추수감사절(목) — NY 11:00 인데도 휴장
        thanksgiving = datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)  # NY 11:00 EST
        self.assertFalse(self.safety.is_us_market_open(thanksgiving))
        status = self.safety.market_status_text(thanksgiving)
        self.assertIn("휴장", status["state"])
        self.assertEqual(status["holiday"], "추수감사절")
        # 크리스마스(2026-12-25)
        xmas = datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc)
        self.assertFalse(self.safety.is_us_market_open(xmas))

    def test_early_close_day(self):
        # 2026-11-27 추수감사절 다음 날 — 13:00 ET 조기 폐장
        open_before_noon = datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc)   # NY 11:00
        after_close = datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc)       # NY 13:30
        self.assertTrue(self.safety.is_us_market_open(open_before_noon))
        self.assertFalse(self.safety.is_us_market_open(after_close))
        self.assertFalse(self.safety.is_fractional_window(
            datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc)))  # NY 12:30 > 12:00 마감
        self.assertTrue(self.safety.is_fractional_window(
            datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)))   # NY 10:00
        status = self.safety.market_status_text(open_before_noon)
        self.assertTrue(status["early_close"])
        self.assertEqual(status["session_close_ny"], "13:00")

    def test_naive_datetime_is_read_as_local_kst(self):
        """naive datetime 을 UTC 로 읽으면 장 시간이 9시간 어긋나던 버그."""
        # 2026-11-13(금) 23:45 KST = NY 09:45 EST → 정규장 운영 중
        naive_open = datetime(2026, 11, 13, 23, 45)
        self.assertTrue(self.safety.is_us_market_open(naive_open))
        # 같은 시각을 UTC 로 해석하면 NY 18:45(마감) — 회귀 방지용 대조
        self.assertFalse(self.safety.is_us_market_open(
            naive_open.replace(tzinfo=timezone.utc)))
        # 2026-11-13(금) 18:00 KST = NY 04:00 EST → 장 마감
        self.assertFalse(self.safety.is_us_market_open(datetime(2026, 11, 13, 18, 0)))
        status = self.safety.market_status_text(naive_open)
        self.assertEqual(status["ny_time"], "2026-11-13 09:45")

    def test_aware_and_naive_agree_on_kst_window(self):
        naive = datetime(2026, 11, 13, 23, 45)
        aware = self.safety.as_aware(naive)
        self.assertEqual(aware.tzinfo is not None, True)
        self.assertEqual(self.safety.market_status_text(naive)["is_open"],
                         self.safety.market_status_text(aware)["is_open"])

    def test_check_order_blocks_on_holiday(self):
        self.safety.set_live_unlock(True, "TOSS")
        thanksgiving = datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)
        res = self.safety.check_order("TOSS", "AAPL", "BUY", 0.5, 100.0, now=thanksgiving)
        self.assertFalse(res.allowed)
        self.assertTrue(any("미국 정규장" in r for r in res.reasons), res.reasons)
        self.safety.set_live_unlock(False, "TOSS")


class TestKISExchangeV13(TempDBMixin, unittest.TestCase):
    """KIS 체결조회/잔고가 거래소(AMEX/NYSE)를 무시해 AMEX ETF 주문을 놓치던 버그."""

    def setUp(self):
        super().setUp()
        from brokers.kis_broker import KISBroker
        db.set_settings({
            "kis_appkey": "APPKEY", "kis_appsecret": "SECRET",
            "kis_cano": "50123456", "kis_prdt_cd": "01", "kis_env": "paper",
        })
        self.broker = KISBroker()

    def _token(self, url, headers=None, data=None, timeout=None):
        return FakeResponse(200, {"access_token": "TOK", "access_token_token_expired":
                                  (datetime.now() + timedelta(hours=23)).strftime("%Y-%m-%d %H:%M:%S")})

    def test_order_status_uses_symbol_exchange(self):
        calls = []

        def fake_get(url, headers=None, params=None, timeout=None):
            calls.append(dict(params))
            if params.get("OVRS_EXCG_CD") == "AMEX":
                return FakeResponse(200, {"rt_cd": "0", "output": [
                    {"odno": "1234", "ord_qty": "1", "tot_ccld_qty": "1",
                     "avg_prvs": "600.10", "rvse_cncl_qty": "0"}]})
            return FakeResponse(200, {"rt_cd": "0", "output": []})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=self._token), \
                mock.patch("brokers.kis_broker.requests.get", side_effect=fake_get):
            st = self.broker.get_order_status("1234", symbol="SPY")
        self.assertEqual(st["status"], "FILLED")
        self.assertAlmostEqual(st["avg_fill_price"], 600.10, places=2)
        # SPY 는 AMEX 로 매핑돼 있으므로 AMEX 를 먼저 조회해야 한다
        self.assertEqual(calls[0]["OVRS_EXCG_CD"], "AMEX")
        # 조회 기간은 당일이 아니라 7일
        self.assertNotEqual(calls[0]["ORD_STRT_DT"], calls[0]["ORD_END_DT"])

    def test_order_status_falls_back_to_other_exchanges(self):
        seen = []

        def fake_get(url, headers=None, params=None, timeout=None):
            seen.append(params.get("OVRS_EXCG_CD"))
            if params.get("OVRS_EXCG_CD") == "NASD":
                return FakeResponse(200, {"rt_cd": "0", "output": [
                    {"odno": "99", "ord_qty": "1", "tot_ccld_qty": "0.5",
                     "avg_prvs": "10.0", "rvse_cncl_qty": "0"}]})
            return FakeResponse(200, {"rt_cd": "0", "output": []})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=self._token), \
                mock.patch("brokers.kis_broker.requests.get", side_effect=fake_get):
            st = self.broker.get_order_status("99", symbol="AAPL")
        self.assertEqual(st["status"], "PARTIAL_FILLED")
        self.assertAlmostEqual(st["filled_qty"], 0.5)

    def test_positions_merge_all_exchanges(self):
        def fake_get(url, headers=None, params=None, timeout=None):
            if params.get("OVRS_EXCG_CD") == "AMEX":
                return FakeResponse(200, {"rt_cd": "0", "output1": [
                    {"ovrs_pdno": "SPY", "ovrs_cblc_qty": "1", "pchs_avg_pric": "600.0",
                     "now_pric2": "610.0", "ovrs_stck_evlu_amt": "610", "ovrs_excg_cd": "AMEX"}]})
            if params.get("OVRS_EXCG_CD") == "NASD":
                return FakeResponse(200, {"rt_cd": "0", "output1": [
                    {"ovrs_pdno": "AAPL", "ovrs_cblc_qty": "2", "pchs_avg_pric": "180.0",
                     "now_pric2": "190.0", "ovrs_stck_evlu_amt": "380", "ovrs_excg_cd": "NASD"}]})
            return FakeResponse(200, {"rt_cd": "0", "output1": []})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=self._token), \
                mock.patch("brokers.kis_broker.requests.get", side_effect=fake_get):
            rows = self.broker.get_positions()
        symbols = {r["symbol"] for r in rows}
        self.assertEqual(symbols, {"SPY", "AAPL"})


class TestEngineFeeAndCooldownV13(TempDBMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "PAPER", "bot_budget_usd": 37.40})

    def test_apply_fill_pnl_nets_sell_fee(self):
        """v1.9.1: 매도 손익은 **총액**으로 저장하고 수수료는 fee 로 따로 남긴다.

        (예전에는 pnl 에서 수수료를 뺀 뒤 현금에서도 빼서 회계 항등식이 매도마다
        수수료만큼 어긏났다. 승률·연속손실 판정용 순액은 pnl_net 으로 따로 받는다.)
        """
        import engine
        db.upsert_position("PAPER", "QQQ", 1.0, 100.0, 100.0)
        db.update_cash("PAPER", 100.0)
        out = engine.apply_fill("PAPER", "QQQ", "SELL", 1.0, 110.0, "테스트", fee=0.5)
        self.assertAlmostEqual(out["pnl"], 10.0, places=4)      # (110-100)*1 (총액)
        self.assertAlmostEqual(out["pnl_net"], 9.5, places=4)   # 총액 - 수수료 0.5
        trade = db.get_trades(broker="PAPER")[0]
        self.assertAlmostEqual(trade["pnl"], 10.0, places=4)
        self.assertAlmostEqual(trade["fee"], 0.5, places=4)

    def test_recent_exit_cooldown_ignores_aware_mismatch(self):
        import engine
        now = datetime(2026, 11, 14, 10, 0, tzinfo=timezone.utc)   # KST 19:00
        local_naive = now.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None)
        db.add_trade("PAPER", "QQQ", "SELL", 100.0, 1.0, reason="테스트",
                     timestamp=local_naive.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertIsNotNone(engine.recent_exit_within("PAPER", "QQQ", 30, now=now))
        self.assertIsNone(engine.recent_exit_within("PAPER", "QQQ", 30,
                                                    now=now + timedelta(hours=2)))

    def test_old_trades_beyond_50_still_block_reentry(self):
        import engine
        now = datetime(2026, 11, 14, 10, 0)
        db.add_trade("PAPER", "QQQ", "SELL", 100.0, 1.0, reason="청산",
                     timestamp=(now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"))
        for i in range(60):
            db.add_trade("PAPER", "SPY", "BUY", 100.0, 1.0, reason=f"잡음{i}",
                         timestamp=now.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertIsNotNone(engine.recent_exit_within("PAPER", "QQQ", 30, now=now))


class TestDatabaseStopPriceV13(TempDBMixin, unittest.TestCase):
    def test_stop_price_column_and_helpers(self):
        self.assertIn("stop_price", db.table_columns("positions"))
        db.upsert_position("PAPER", "QQQ", 1.0, 100.0, 100.0, stop_price=94.0)
        pos = db.get_positions("PAPER")[0]
        self.assertAlmostEqual(pos["stop_price"], 94.0, places=2)
        db.update_position_stop("PAPER", "QQQ", 90.0)       # 내려가지 않는다
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["stop_price"], 94.0, places=2)
        db.update_position_stop("PAPER", "QQQ", 99.0)
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["stop_price"], 99.0, places=2)
        # 매수로 수량이 늘어도 기존 스탑은 유지된다
        db.upsert_position("PAPER", "QQQ", 2.0, 101.0, 101.0)
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["stop_price"], 99.0, places=2)

    def test_legacy_positions_table_gets_stop_price(self):
        import sqlite3
        legacy = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.execute("""CREATE TABLE positions (
            ticker TEXT NOT NULL, broker TEXT NOT NULL DEFAULT 'PAPER',
            source TEXT NOT NULL DEFAULT 'BOT', shares REAL NOT NULL,
            avg_price REAL NOT NULL, current_price REAL NOT NULL,
            unrealized_pnl REAL NOT NULL, peak_price REAL NOT NULL DEFAULT 0.0,
            updated_at TEXT NOT NULL, PRIMARY KEY (ticker, broker))""")
        conn.execute("INSERT INTO positions VALUES ('AAPL','PAPER','BOT',0.5,100,110,5,110,'2026-11-14')")
        conn.commit()
        conn.close()
        old = db.DB_PATH
        try:
            db.DB_PATH = legacy
            db.init_db(initial_cash=37.40)
            self.assertIn("stop_price", db.table_columns("positions"))
            pos = db.get_positions("PAPER")
            self.assertEqual(len(pos), 1)
            self.assertAlmostEqual(pos[0]["shares"], 0.5, places=6)
            self.assertAlmostEqual(pos[0]["stop_price"], 0.0, places=6)
        finally:
            db.DB_PATH = old

    def test_v13_strategy_version_registered(self):
        versions = {v["version"] for v in db.get_strategy_versions()}
        self.assertIn("v1.3", versions)
        ordered = [v["version"] for v in db.get_strategy_versions()]
        # v2.5 이 추가되어 최신 버전은 v2.5 (이전 이력은 그대로 남아 있다)
        self.assertEqual(ordered[0], "v2.5")
        self.assertIn("v2.4", ordered)
        self.assertIn("v2.1", ordered)
        self.assertIn("v2.0", ordered)
        self.assertIn("v1.9.2", ordered)
        for old in ("v1.3", "v1.4", "v1.5", "v1.6", "v1.7", "v1.8", "v1.9"):
            self.assertIn(old, ordered)
        # 버전 문자열 정렬이 숫자 기준인지(v1.10 > v1.9)
        self.assertLess(ordered.index("v2.0"), ordered.index("v1.9.2"))
        self.assertLess(ordered.index("v1.9.2"), ordered.index("v1.9.1"))
        self.assertLess(ordered.index("v1.9.1"), ordered.index("v1.9"))


class TestBacktesterV13(unittest.TestCase):
    def _histories(self, days=420, trend=0.12):
        import math
        out = {}
        for idx, sym in enumerate(("SPY", "AAA", "BBB")):
            rows = []
            for i in range(days):
                base = 100 + idx * 10
                price = base * (1 + trend * i / days) + math.sin(i / 9) * 2.5
                rows.append({"date": f"{2024 + i // 336}-{1 + (i % 336) // 28:02d}-{1 + i % 28:02d}",
                             "o": price * 0.999, "h": price * 1.012, "l": price * 0.988,
                             "c": round(price, 2), "v": 1000})
            seen, clean = set(), []
            for r in rows:
                if r["date"] in seen:
                    continue
                seen.add(r["date"])
                clean.append(r)
            out[sym] = clean
        return out

    def test_v13_variant_and_new_metrics(self):
        import backtester
        hist = self._histories()
        v13 = dict(backtester.DEFAULT_PARAMS, ma_type="ema", fast=10, slow=30,
                   confirm_period=50, atr_stop_mult=3.0, atr_trail_mult=3.0,
                   take_profit_pct=None, trailing_stop_pct=0.0,
                   trend_exit_requires_loss=True)
        res = backtester.run_backtest(universe=["SPY", "AAA", "BBB"], histories=hist,
                                      v13_params=v13)
        self.assertTrue(res["ok"], res.get("error"))
        for period in ("in_sample", "out_of_sample"):
            block = res["periods"][period]
            self.assertIn("v13", block)
            for key in ("guarded", "alpha", "spy", "v13"):
                m = block[key]
                for field in ("sortino", "calmar", "costs_usd", "costs_pct",
                              "avg_hold_days", "avg_win_pct", "avg_loss_pct", "exit_reasons"):
                    self.assertIn(field, m)
            if period == "out_of_sample":
                self.assertGreater(block["warmup_bars"], 0)   # OOS 구간도 지표 예열을 쓴다
        self.assertEqual(len(res["series"]["out_of_sample"]["v13"]),
                         res["periods"]["out_of_sample"]["days"])

    def test_warmup_prevents_cold_start(self):
        """OOS 구간도 과거 봉으로 지표를 예열해 첫날부터 거래할 수 있어야 한다."""
        import backtester
        hist = self._histories()
        res = backtester.run_backtest(universe=["SPY", "AAA", "BBB"], histories=hist)
        oos = res["periods"]["out_of_sample"]
        self.assertGreater(oos["warmup_bars"], 0)
        self.assertGreater(oos["guarded"]["trades"], 0)
        self.assertEqual(oos["guarded"]["start"], res["periods"]["out_of_sample"]["start"])

    def test_atr_indicator(self):
        import backtester
        aligns = {"X": {"closes": [10, 11, 12, 11, 13, 14, 13, 15, 16, 15, 14, 16, 17, 18, 17, 19],
                        "opens": [10] * 16, "highs": [11 + i for i in range(16)],
                        "lows": [9 + i for i in range(16)]}}
        atr = backtester._atr(aligns, "X", 15, 14)
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0)
        self.assertIsNone(backtester._atr(aligns, "X", 3, 14))


class TestMarketDataV13(unittest.TestCase):
    def test_quote_has_v13_fields(self):
        import market_data
        closes = [100 + i * 0.5 for i in range(60)]
        stamps = [1700000000 + i * 86400 for i in range(60)]
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": closes[-1], "previousClose": closes[-2],
                     "regularMarketTime": stamps[-1]},
            "timestamp": stamps,
            "indicators": {"quote": [{
                "open": [c - 0.2 for c in closes], "high": [c + 1 for c in closes],
                "low": [c - 1 for c in closes], "close": closes, "volume": [1000] * 60,
            }]},
        }]}}
        data = market_data._parse_chart(payload, "TEST")
        for field in ("ema10", "ema30", "sma50", "atr14", "atr_pct", "trend_v13"):
            self.assertIn(field, data)
        self.assertIsNotNone(data["atr14"])
        self.assertGreater(data["atr14"], 0)
        self.assertEqual(data["trend_v13"], "BULL")

    def test_cache_pruning(self):
        import market_data
        market_data.clear_cache()
        market_data._cache[("quote", "OLD")] = (0.0, {"x": 1})
        market_data._prune_cache(now=10 ** 9)
        self.assertNotIn(("quote", "OLD"), market_data._cache)
        market_data.clear_cache()


class TestPaperStatusSignatureV13(TempDBMixin, unittest.TestCase):
    def test_paper_get_order_status_accepts_symbol(self):
        from brokers.paper_broker import PaperBroker
        b = PaperBroker()
        st = b.get_order_status("nonexistent", symbol="AAPL")
        self.assertEqual(st["status"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
