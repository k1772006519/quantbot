"""v1.5 — 실전 브로커(Toss/KIS) 카오스 테스트 · 주문 무결성 · 원장 격리."""

import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest  # noqa: E402

import database as db  # noqa: E402
import engine  # noqa: E402
import safety  # noqa: E402
from brokers.base import BrokerError, OrderUncertain  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text if text is not None else str(self._payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise ValueError("no json")
        return self._payload


def _cfg_toss():
    db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec",
                     "toss_account_seq": "1", "bot_budget_usd": 37.40})
    db.set_budget_cap("TOSS", 37.40)
    db.ensure_ledger("TOSS", 37.40)
    db.update_cash("TOSS", 37.40)


# ---------------------------------------------------------------------------
class TestTossChaos(BaseTest):
    def setUp(self):
        super().setUp()
        _cfg_toss()
        from brokers.toss_broker import TossBroker
        self.broker = TossBroker()

    def _patch(self, handler):
        """requests.request 를 handler(method, path, body, headers) 로 대체한다."""
        calls = []

        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            path = url.split("openapi.tossinvest.com")[-1]
            calls.append({"method": method, "path": path, "json": json,
                          "headers": headers, "params": params})
            if path == "/oauth2/token":
                return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})
            return handler(method, path, json, headers)

        def fake_token_post(url, data=None, headers=None, timeout=None):
            calls.append({"method": "POST", "path": "/oauth2/token", "json": data,
                          "headers": headers, "params": None})
            return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})

        patch = mock.patch("brokers.toss_broker.requests.request", side_effect=fake_request)
        token_patch = mock.patch("brokers.toss_broker.requests.post", side_effect=fake_token_post)

        class _Ctx:
            def __enter__(self):
                self._a = patch.__enter__()
                self._b = token_patch.__enter__()
                return self

            def __exit__(self, *exc):
                token_patch.__exit__(*exc)
                return patch.__exit__(*exc)

        return _Ctx(), calls

    def test_401_reissues_token_and_keeps_client_order_id(self):
        state = {"n": 0}

        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                state["n"] += 1
                if state["n"] == 1:
                    return FakeResponse(401, {"error": {"code": "expired", "message": "expired"}})
                return FakeResponse(200, {"result": {"orderId": "OID9",
                                                     "clientOrderId": body["clientOrderId"]}})
            return FakeResponse(404, {"error": {"code": "nf", "message": path}})

        patcher, calls = self._patch(handler)
        with patcher:
            res = self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=False)
        orders = [c for c in calls if c["path"] == "/api/v1/orders"]
        self.assertEqual(len(orders), 2)
        # 멱등키는 재시도에도 동일해야 한다(중복 주문 방지의 핵심)
        self.assertEqual(orders[0]["json"]["clientOrderId"], orders[1]["json"]["clientOrderId"])
        self.assertEqual(res["order_id"], "OID9")

    def test_500_raises_order_uncertain(self):
        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                return FakeResponse(500, {"error": {"code": "boom", "message": "서버 오류"}})
            return FakeResponse(404, {})

        patcher, calls = self._patch(handler)
        with patcher, self.assertRaises(OrderUncertain):
            self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=False)
        orders = [c for c in calls if c["path"] == "/api/v1/orders"]
        ids = {c["json"]["clientOrderId"] for c in orders}
        self.assertEqual(len(ids), 1)

    def test_timeout_raises_order_uncertain(self):
        import requests

        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                raise requests.Timeout("read timed out")
            return FakeResponse(404, {})

        patcher, _ = self._patch(handler)
        with patcher, self.assertRaises(OrderUncertain):
            self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=False)

    def test_429_is_rejection_not_uncertain(self):
        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                return FakeResponse(429, {"error": {"code": "rate", "message": "한도"}})
            return FakeResponse(404, {})

        patcher, calls = self._patch(handler)
        with patcher, self.assertRaises(BrokerError) as ctx:
            self.broker.place_order("AAPL", "BUY", 0.05, 185.70, dry_run=False)
        self.assertNotIsInstance(ctx.exception, OrderUncertain)
        orders = [c for c in calls if c["path"] == "/api/v1/orders"]
        self.assertGreaterEqual(len(orders), 2)   # 429 는 재시도해도 안전(미접수)

    def test_token_reissue_skipped_when_another_thread_refreshed(self):
        db.set_settings({"toss_token": "OLD", "toss_token_exp":
                         (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")})
        issued = []

        def fake_post(url, data=None, headers=None, timeout=None):
            issued.append(url)
            return FakeResponse(200, {"access_token": "NEWTOKEN", "expires_in": 86400})

        with mock.patch("brokers.toss_broker.requests.post", side_effect=fake_post):
            # 다른 스레드가 이미 NEWTOKEN 을 받아 둔 상황을 흉내낸다
            db.set_setting("toss_token", "NEWTOKEN")
            tok = self.broker.get_token(force=True, stale_token="OLD")
        self.assertEqual(tok, "NEWTOKEN")
        self.assertEqual(issued, [])          # 재발급하지 않았다(연쇄 무효화 방지)

    def test_concurrent_token_issue_only_once(self):
        db.set_setting("toss_token_exp", "2000-01-01 00:00:00")  # 만료 상태
        issued = []

        def fake_post(url, data=None, headers=None, timeout=None):
            issued.append(1)
            return FakeResponse(200, {"access_token": f"T{len(issued)}", "expires_in": 86400})

        results = []
        with mock.patch("brokers.toss_broker.requests.post", side_effect=fake_post):
            threads = [threading.Thread(target=lambda: results.append(self.broker.get_token()))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(issued), 1)
        self.assertEqual(len(set(results)), 1)


# ---------------------------------------------------------------------------
class TestOrderIntegrity(BaseTest):
    """DB 선기록 → 브로커 전송 → 상태 동기화 및 UNKNOWN/부분체결 처리."""

    OPEN = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)   # NY 10:00 EST

    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "TOSS", "live_unlock": "true", "bot_budget_usd": 37.40,
                         "live_unlock_TOSS": "true", "live_unlock_KIS": "true"})
        _cfg_toss()
        db.update_cash("TOSS", 37.40)

    def _broker(self):
        b = mock.Mock()
        b.is_external = True
        b.supports_fractional = True
        return b

    def test_uncertain_order_recorded_as_unknown_and_blocks_reorder(self):
        broker = self._broker()
        broker.place_order.side_effect = OrderUncertain("응답 유실")
        res = engine.execute_order("TOSS", broker, "AAPL", "BUY", 0.05, 185.0, "테스트",
                                   rate=1337.0, now=self.OPEN)
        self.assertFalse(res["ok"])
        self.assertTrue(res["uncertain"])
        orders = db.get_orders(limit=5, broker="TOSS")
        self.assertEqual(orders[0]["status"], "UNKNOWN")
        self.assertTrue(orders[0]["client_order_id"])
        # 현금/포지션은 그대로 (체결된 적이 없으므로)
        self.assertAlmostEqual(db.get_ledger("TOSS")["cash_usd"], 37.40, places=4)
        self.assertEqual(db.get_positions("TOSS"), [])
        # 같은 종목 재주문은 안전장치가 막는다
        ok, why = safety.unresolved_order_guard("TOSS", "AAPL", "BUY")
        self.assertFalse(ok)
        self.assertIn("미확정", why)

    def test_recent_sending_order_blocks_new_order(self):
        """프로세스가 전송 직후 죽어 SENDING 만 남은 경우 — 재시작 후 중복 매수를 막는다."""
        db.log_order("TOSS", "AAPL", "BUY", 0.05, 185.0, "MARKET", status="SENDING",
                     client_order_id="qb-crash", dry_run="N")
        res = safety.check_order("TOSS", "AAPL", "BUY", 0.05, 185.0, order_type="MARKET",
                                 rate=1337.0, now=self.OPEN, ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertIn("미확정 주문 차단", res.reason_text)

    def test_pending_limit_order_blocks_reorder(self):
        db.log_order("TOSS", "AAPL", "BUY", 0.05, 185.0, "LIMIT", status="PENDING",
                     order_id="OIDP", client_order_id="qb-p", dry_run="N")
        ok, why = safety.unresolved_order_guard("TOSS", "AAPL", "BUY")
        self.assertFalse(ok)
        self.assertIn("PENDING", why)

    def test_unresolved_order_blocks_check_order(self):
        db.log_order("TOSS", "AAPL", "BUY", 0.05, 185.0, "MARKET", status="UNKNOWN",
                     client_order_id="qb-x", dry_run="N")
        res = safety.check_order("TOSS", "AAPL", "BUY", 0.05, 185.0, order_type="MARKET",
                                 rate=1337.0, now=self.OPEN, ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertIn("미확정 주문 차단", res.reason_text)

    def test_pre_recorded_before_send(self):
        broker = self._broker()
        seen = {}

        def place(*args, **kwargs):
            # 브로커 호출 시점에 이미 SENDING 주문이 DB에 있어야 한다
            rows = [o for o in db.get_orders(limit=5, broker="TOSS")
                    if o["status"] == "SENDING"]
            seen["rows"] = rows
            seen["client_order_id"] = kwargs.get("client_order_id")
            return {"ok": True, "order_id": "OID1", "client_order_id": kwargs.get("client_order_id"),
                    "status": "FILLED", "filled_qty": 0.05, "avg_fill_price": 185.0,
                    "message": "", "dry_run": False, "request": {}, "raw": {}}

        broker.place_order.side_effect = place
        res = engine.execute_order("TOSS", broker, "AAPL", "BUY", 0.05, 185.0, "테스트",
                                   rate=1337.0, now=self.OPEN)
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen["rows"]), 1)
        self.assertEqual(seen["rows"][0]["client_order_id"], seen["client_order_id"])
        row = db.get_orders(limit=5, broker="TOSS")[0]
        self.assertEqual(row["status"], "FILLED")
        self.assertEqual(row["order_id"], "OID1")

    def test_partial_fill_applies_only_delta(self):
        broker = self._broker()
        broker.place_order.return_value = {
            "ok": True, "order_id": "OID2", "client_order_id": "c", "status": "SENT",
            "filled_qty": 0.0, "avg_fill_price": None, "message": "", "dry_run": False,
            "request": {}, "raw": {},
        }
        broker.get_order_status.return_value = {"status": "PARTIALLY_FILLED",
                                                "filled_qty": 0.02, "avg_fill_price": 185.0,
                                                "raw": {}}
        engine.execute_order("TOSS", broker, "AAPL", "BUY", 0.05, 185.0, "부분체결",
                             rate=1337.0, now=self.OPEN)
        pos = db.get_positions("TOSS")[0]
        self.assertAlmostEqual(pos["shares"], 0.02, places=6)

        # 다음 사이클에서 잔여 0.03 이 추가 체결 → 증분만 반영
        broker.get_order_status.return_value = {"status": "FILLED", "filled_qty": 0.05,
                                                "avg_fill_price": 185.0, "raw": {}}
        with mock.patch("engine.get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        pos = db.get_positions("TOSS")[0]
        self.assertAlmostEqual(pos["shares"], 0.05, places=6)
        # 세 번째 대조에서 중복 반영이 없어야 한다
        with mock.patch("engine.get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        self.assertAlmostEqual(db.get_positions("TOSS")[0]["shares"], 0.05, places=6)

    def test_sell_partial_fill_keeps_remainder(self):
        db.upsert_position("TOSS", "AAPL", 0.10, 100.0, 120.0)
        broker = self._broker()
        broker.place_order.return_value = {
            "ok": True, "order_id": "OID3", "client_order_id": "c", "status": "SENT",
            "filled_qty": 0.0, "avg_fill_price": None, "message": "", "dry_run": False,
            "request": {}, "raw": {},
        }
        broker.get_order_status.return_value = {"status": "PARTIALLY_FILLED",
                                                "filled_qty": 0.04, "avg_fill_price": 120.0,
                                                "raw": {}}
        engine.execute_order("TOSS", broker, "AAPL", "SELL", 0.10, 120.0, "부분 매도",
                             rate=1337.0, now=self.OPEN)
        pos = db.get_positions("TOSS")[0]
        self.assertAlmostEqual(pos["shares"], 0.06, places=6)
        broker.get_order_status.return_value = {"status": "FILLED", "filled_qty": 0.10,
                                                "avg_fill_price": 120.0, "raw": {}}
        with mock.patch("engine.get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        self.assertEqual(db.get_positions("TOSS"), [])

    def test_stale_unknown_order_expires_after_24h(self):
        row = db.log_order("TOSS", "AAPL", "BUY", 0.05, 185.0, "MARKET", status="UNKNOWN",
                           client_order_id="qb-old", dry_run="N")
        old = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        conn = db.get_connection()
        conn.execute("UPDATE orders SET created_at=? WHERE id=?", (old, row))
        conn.commit()
        conn.close()
        broker = self._broker()
        with mock.patch("engine.get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        self.assertEqual(db.get_orders(limit=5, broker="TOSS")[0]["status"], "UNRESOLVED_EXPIRED")
        ok, _ = safety.unresolved_order_guard("TOSS", "AAPL", "BUY")
        self.assertTrue(ok)

    def test_fractional_residue_is_cleaned_on_full_sell(self):
        db.upsert_position("TOSS", "AAPL", 0.3, 100.0, 100.0)
        engine.apply_fill("TOSS", "AAPL", "SELL", 0.30000000000000004, 100.0, "전량 매도")
        self.assertEqual(db.get_positions("TOSS"), [])

    def test_manual_user_holding_is_never_sold(self):
        db.save_broker_holdings = getattr(db, "save_broker_holdings", None)
        db.replace_broker_holdings("TOSS", [
            {"symbol": "AAPL", "name": "AAPL", "qty": 5.0, "avg_price": 100.0,
             "last_price": 120.0, "market_value": 600.0, "currency": "USD"},
        ])
        db.upsert_position("TOSS", "AAPL", 0.05, 100.0, 120.0)
        self.assertAlmostEqual(safety.bot_managed_qty("TOSS", "AAPL"), 0.05, places=6)
        engine.apply_fill("TOSS", "AAPL", "SELL", 0.05, 120.0, "봇 물량만 매도")
        self.assertEqual(db.get_positions("TOSS"), [])
        holdings = db.get_broker_holdings("TOSS")
        self.assertTrue(holdings)

    def test_unknown_order_reflection_recorded(self):
        broker = self._broker()
        broker.place_order.side_effect = OrderUncertain("타임아웃")
        engine.execute_order("TOSS", broker, "MSFT", "BUY", 0.02, 500.0, "테스트",
                             rate=1337.0, now=self.OPEN)
        issues = [r["issue_identified"] for r in db.get_reflections(limit=5)]
        self.assertTrue(any("UNKNOWN" in i for i in issues))


# ---------------------------------------------------------------------------
class TestKISChaos(BaseTest):
    OPEN = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        db.set_settings({"kis_appkey": "AK", "kis_appsecret": "AS", "kis_cano": "50123456",
                         "kis_prdt_cd": "01", "kis_env": "paper",
                         "kis_token_paper": "TOK", "kis_token_exp_paper":
                             (datetime.now() + timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S")})
        from brokers.kis_broker import KISBroker
        self.broker = KISBroker()

    def test_order_timeout_is_uncertain_and_not_retried(self):
        import requests
        calls = []

        def fake_post(url, headers=None, data=None, timeout=None):
            calls.append(url)
            if url.endswith("/oauth2/tokenP"):
                return FakeResponse(200, {"access_token": "TOK"})
            raise requests.Timeout("read timed out")

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post):
            with self.assertRaises(OrderUncertain):
                self.broker.place_order("AAPL", "BUY", 1, 185.0, dry_run=False)
        order_calls = [c for c in calls if c.endswith("/order")]
        self.assertEqual(len(order_calls), 1)     # 불명 상태에서 재주문 금지

    def test_order_500_is_uncertain(self):
        def fake_post(url, headers=None, data=None, timeout=None):
            if url.endswith("/oauth2/tokenP"):
                return FakeResponse(200, {"access_token": "TOK"})
            return FakeResponse(500, {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "오류"})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post):
            with self.assertRaises(OrderUncertain):
                self.broker.place_order("AAPL", "BUY", 1, 185.0, dry_run=False)

    def test_business_rejection_is_broker_error(self):
        def fake_post(url, headers=None, data=None, timeout=None):
            if url.endswith("/oauth2/tokenP"):
                return FakeResponse(200, {"access_token": "TOK"})
            return FakeResponse(200, {"rt_cd": "1", "msg_cd": "APBK0952",
                                      "msg1": "주문가능금액을 초과하였습니다."})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post):
            with self.assertRaises(BrokerError) as ctx:
                self.broker.place_order("AAPL", "BUY", 1, 185.0, dry_run=False)
        self.assertNotIsInstance(ctx.exception, OrderUncertain)
        self.assertIn("APBK0952", ctx.exception.message)

    def test_token_rate_limit_returns_clear_error(self):
        db.set_setting("kis_token_exp_paper", "2000-01-01 00:00:00")

        def fake_post(url, headers=None, data=None, timeout=None):
            return FakeResponse(403, {"msg_cd": "EGW00133", "msg1": "1분당 1회만 발급"})

        with mock.patch("brokers.kis_broker.requests.post", side_effect=fake_post):
            with self.assertRaises(BrokerError) as ctx:
                self.broker.get_token(force=True)
        self.assertIn("한도", ctx.exception.message)

    def test_token_reuse_when_other_thread_refreshed(self):
        db.set_setting("kis_token_paper", "NEWTOK")
        db.set_setting("kis_token_exp_paper",
                       (datetime.now() + timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S"))
        with mock.patch("brokers.kis_broker.requests.post",
                        side_effect=AssertionError("재발급하면 안 된다")):
            tok = self.broker.get_token(force=True, stale_token="OLDTOK")
        self.assertEqual(tok, "NEWTOK")

    def test_tr_ids_follow_env(self):
        from brokers.kis_broker import TR_IDS
        self.assertEqual(TR_IDS[("BUY", "paper")], "VTTT1002U")
        self.assertEqual(TR_IDS[("SELL", "paper")], "VTTT1001U")
        self.assertEqual(TR_IDS[("BUY", "real")], "TTTT1002U")
        self.assertEqual(TR_IDS[("SELL", "real")], "TTTT1006U")

    def test_integer_qty_and_limit_only(self):
        with self.assertRaises(BrokerError):
            self.broker.validate_order("AAPL", "BUY", 0.5, 185.0, "LIMIT")
        with self.assertRaises(BrokerError):
            self.broker.validate_order("AAPL", "BUY", 1, 185.0, "MARKET")
        self.assertTrue(self.broker.validate_order("AAPL", "BUY", 1, 185.0, "LIMIT"))


# ---------------------------------------------------------------------------
class TestRateDefense(BaseTest):
    def test_rate_surge_blocks_krw_limit(self):
        db.set_settings({"usd_krw_rate": 1337.0, "max_order_krw": 70000,
                         "max_order_usd": 100.0, "live_unlock": "true",
                         "live_unlock_TOSS": "true", "live_unlock_KIS": "true"})
        db.set_budget_cap("PAPER", 100.0)
        db.update_cash("PAPER", 100.0)
        res_ok = safety.check_order("PAPER", "AAPL", "BUY", 0.2703, 185.0, rate=1337.0,
                                    ignore_market_hours=True)
        self.assertTrue(res_ok.allowed, res_ok.reason_text)
        # 원화가 급변(1,337 → 1,500)해도 현재 환율만 쓰지 않고 보수적으로 막는다
        res_block = safety.check_order("PAPER", "AAPL", "BUY", 0.2703, 185.0, rate=1500.0,
                                       ignore_market_hours=True)
        self.assertFalse(res_block.allowed)
        self.assertIn("원화", res_block.reason_text)

    def test_absurd_rate_falls_back_to_stored(self):
        db.set_settings({"usd_krw_rate": 1337.0})
        self.assertEqual(safety.effective_order_rate(0.5), 1337.0)
        self.assertEqual(safety.effective_order_rate(99_999), 1337.0)
        self.assertGreaterEqual(safety.effective_order_rate(1500.0), 1500.0)


# ---------------------------------------------------------------------------
class TestDustHandling(BaseTest):
    def test_toss_dust_position_is_not_sold(self):
        db.set_settings({"broker_mode": "TOSS", "live_unlock": "true", "bot_budget_usd": 37.40,
                         "live_unlock_TOSS": "true", "live_unlock_KIS": "true",
                         "strategy_version": "v1.3"})
        _cfg_toss()
        db.update_cash("TOSS", 20.0)
        db.upsert_position("TOSS", "AAPL", 0.001, 100.0, 50.0)   # 평가 $0.05 < $1
        broker = mock.Mock()
        broker.is_external = True
        broker.supports_fractional = True
        broker.get_price.return_value = 50.0
        quote = {
            "ticker": "AAPL", "current_price": 50.0, "ema10": 60.0, "ema30": 55.0,
            "sma50": 52.0, "atr14": 1.0, "rsi14": 30.0, "gap_pct": 0.0,
            "trend": "BEAR", "trend_v13": "BEAR", "data_age_min": 1.0,
            "bar_age_days": 0.1, "quote_time": "x",
        }
        with mock.patch("engine.market_data.fetch_stock_data", return_value=quote), \
                mock.patch("engine.get_regime", return_value={
                    "state": "BULL", "defensive": False, "allow_entries": True,
                    "entry_mult": 1.0, "trail_mult": None, "reason": "BULL"}), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.get_broker", return_value=broker):
            res = engine.run_trading_cycle("TOSS")
        self.assertEqual([t for t in res["trades"] if t["action"] == "SELL"], [])
        reasons = " ".join(b.get("reason", "") for b in res["blocked"])
        self.assertIn("잔돈", reasons)
        self.assertEqual(len(db.get_positions("TOSS")), 1)


if __name__ == "__main__":
    unittest.main()
