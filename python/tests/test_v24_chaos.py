"""
v2.4 Round 2-1 — 퍼징: 토스 HTTP 카오스 · 주문 생애주기 · 보유 격리 · 시세/환율 결측
=============================================================================

브리프의 퍼징 목록 중 1부:
- 토스 409(멱등키 중복)·429(재시도)·5xx·타임아웃·비JSON 응답·비정규장 거절
- '주문번호 없음(SENDING)' 복구와 같은 종목 재주문 차단
- 봇 매수분(source='BOT') 외 수동 보유분 절대 매도 금지
- 시세 결측/NaN/0/음수, 환율 장애
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, full_quote, regime_info  # noqa: E402

import database as db  # noqa: E402
import engine  # noqa: E402
import market_data  # noqa: E402
import safety  # noqa: E402
from brokers.base import BrokerError, OrderUncertain  # noqa: E402

TOSS = "brokers.toss_broker"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text if text is not None else str(self._payload)
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, Exception):
            raise ValueError("no json")
        return self._payload


def toss_setup(budget=37.40, cash=37.40):
    db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec",
                     "toss_account_seq": "1", "bot_budget_usd": budget,
                     "usd_krw_rate": 1337.0, "live_unlock_TOSS": "true",
                     "max_order_usd": 500.0, "max_order_krw": 700000.0,
                     "daily_loss_pct": 9.0, "duplicate_minutes": 10})
    db.set_budget_cap("TOSS", budget)
    db.update_cash("TOSS", cash)


class TossHarness(BaseTest):
    """requests 를 가짜로 바꿔 실제 어댑터 코드 경로를 그대로 태운다."""

    def setUp(self):
        super().setUp()
        toss_setup()
        from brokers.toss_broker import TossBroker
        self.broker = TossBroker()
        db.set_settings({"toss_token": "", "toss_token_exp": ""})

    def patch_http(self, handler, token_payload=None):
        calls = []

        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            path = url.split("openapi.tossinvest.com")[-1]
            calls.append({"method": method, "path": path, "json": json,
                          "headers": headers, "params": params})
            return handler(method, path, json, headers)

        def fake_post(url, data=None, headers=None, timeout=None):
            calls.append({"method": "POST", "path": "/oauth2/token", "json": data})
            payload = token_payload if token_payload is not None else {
                "access_token": "T" * 20, "expires_in": 86400}
            return FakeResponse(200, payload)

        class Ctx:
            def __enter__(self_inner):
                self_inner.a = mock.patch(f"{TOSS}.requests.request", side_effect=fake_request)
                self_inner.b = mock.patch(f"{TOSS}.requests.post", side_effect=fake_post)
                self_inner.a.start()
                self_inner.b.start()
                return self_inner

            def __exit__(self_inner, *exc):
                self_inner.b.stop()
                return self_inner.a.stop()

        return Ctx(), calls


# ---------------------------------------------------------------------------
# 1) 토스 HTTP 카오스
# ---------------------------------------------------------------------------
class TestTossHttpChaos(TossHarness):
    def test_429_then_success_reuses_idempotency_key(self):
        state = {"n": 0}

        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                state["n"] += 1
                if state["n"] == 1:
                    return FakeResponse(429, {"error": {"code": "rate", "message": "한도"}},
                                        headers={"Retry-After": "1"})
                return FakeResponse(200, {"result": {"orderId": "O-429", "clientOrderId":
                                                     body.get("clientOrderId"), "status": "PENDING"}})
            return FakeResponse(404, {})

        ctx, calls = self.patch_http(handler)
        with ctx, mock.patch(f"{TOSS}.time.sleep") as sleeper:
            res = self.broker.place_order("AAPL", "BUY", 1, 100.0, client_order_id="qb-fixed",
                                          dry_run=False)
        self.assertEqual(res["order_id"], "O-429")
        keys = {c["json"]["clientOrderId"] for c in calls if c["path"] == "/api/v1/orders"}
        self.assertEqual(keys, {"qb-fixed"}, "재시도마다 멱등키가 바뀌면 중복 주문이 난다")
        self.assertTrue(sleeper.called)

    def test_retry_after_is_capped(self):
        slept = []

        def handler(method, path, body, headers):
            if path == "/api/v1/orders":
                return FakeResponse(429, {"error": {"code": "rate"}},
                                    headers={"Retry-After": "9999"})
            return FakeResponse(404, {})

        ctx, _calls = self.patch_http(handler)
        with ctx, mock.patch(f"{TOSS}.time.sleep", side_effect=lambda s: slept.append(s)):
            with self.assertRaises(BrokerError):
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)
        self.assertTrue(slept)
        self.assertLessEqual(max(slept), 5.0, f"Retry-After 상한을 넘겼다: {slept}")

    def test_retry_after_http_date_does_not_crash(self):
        from brokers.toss_broker import _retry_after_seconds
        past = "Wed, 21 Oct 2015 07:28:00 GMT"
        res = FakeResponse(429, {}, headers={"Retry-After": past})
        self.assertGreaterEqual(_retry_after_seconds(res, 0.5), 0.0)
        future = (datetime.now(timezone.utc) + timedelta(seconds=100)).strftime(
            "%a, %d %b %Y %H:%M:%S GMT")
        self.assertLessEqual(_retry_after_seconds(
            FakeResponse(429, {}, headers={"Retry-After": future}), 0.5), 5.0)
        self.assertEqual(_retry_after_seconds(
            FakeResponse(429, {}, headers={"Retry-After": "garbage"}), 0.5), 0.5)

    def test_5xx_is_uncertain_with_http_status(self):
        def handler(method, path, body, headers):
            return FakeResponse(503, {"error": {"code": "srv", "message": "점검"}})

        ctx, _calls = self.patch_http(handler)
        with ctx, mock.patch(f"{TOSS}.time.sleep"):
            with self.assertRaises(OrderUncertain) as raised:
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)
        self.assertEqual((raised.exception.raw or {}).get("http_status"), 503)
        self.assertIsNotNone(raised.exception.__cause__)

    def test_409_duplicate_key_is_uncertain_not_rejected(self):
        def handler(method, path, body, headers):
            return FakeResponse(409, {"error": {"code": "duplicate", "message": "중복"}})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            with self.assertRaises(OrderUncertain) as raised:
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)
        self.assertEqual((raised.exception.raw or {}).get("http_status"), 409)

    def test_timeout_is_uncertain_with_cause(self):
        import requests

        def handler(method, path, body, headers):
            raise requests.Timeout("응답 없음")

        ctx, _calls = self.patch_http(handler)
        with ctx, mock.patch(f"{TOSS}.time.sleep"):
            with self.assertRaises(OrderUncertain) as raised:
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)
        self.assertIsInstance(raised.exception.__cause__, requests.Timeout)

    def test_non_json_200_is_uncertain(self):
        def handler(method, path, body, headers):
            return FakeResponse(200, payload=ValueError("html"), text="<html>점검</html>")

        ctx, _calls = self.patch_http(handler)
        with ctx:
            with self.assertRaises(OrderUncertain):
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)

    def test_missing_order_id_is_uncertain(self):
        def handler(method, path, body, headers):
            return FakeResponse(200, {"result": {"clientOrderId": "x"}})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            with self.assertRaises(OrderUncertain):
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)

    def test_market_closed_rejection_is_broker_error(self):
        def handler(method, path, body, headers):
            return FakeResponse(400, {"error": {"code": "MARKET_CLOSED",
                                                "message": "정규장이 아닙니다"}})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            with self.assertRaises(BrokerError) as raised:
                self.broker.place_order("AAPL", "BUY", 1, 100.0, dry_run=False)
        self.assertNotIsInstance(raised.exception, OrderUncertain)
        self.assertIn("MARKET_CLOSED", str(raised.exception))

    def test_401_without_retry_has_readable_message(self):
        """401 + retry=0 이면 예전에는 메시지가 '실패: ' 로 비어 있었다."""
        def handler(method, path, body, headers):
            return FakeResponse(401, {"error": {"code": "unauthorized"}})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            with self.assertRaises(BrokerError) as raised:
                self.broker._request("GET", "/api/v1/holdings", retry=0)
        self.assertTrue(str(raised.exception.message).strip().endswith("인증 오류(401)")
                        or "401" in str(raised.exception.message),
                        f"원인을 알 수 없는 빈 메시지: {raised.exception.message!r}")

    def test_cancel_409_marks_not_cancelable(self):
        def handler(method, path, body, headers):
            if path.endswith("/cancel"):
                return FakeResponse(409, {"error": {"code": "ALREADY_FILLED",
                                                    "message": "이미 체결"}})
            return FakeResponse(404, {})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            res = self.broker.cancel_order("O-1", symbol="AAPL", qty=1)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("already_done"))
        self.assertEqual(res["status"], "NOT_CANCELABLE")

    def test_partial_fill_status_parsed(self):
        def handler(method, path, body, headers):
            return FakeResponse(200, {"result": {
                "orderId": "O-2", "status": "PARTIALLY_FILLED",
                "execution": {"filledQuantity": "0.35", "averageFilledPrice": "101.25"}}})

        ctx, _calls = self.patch_http(handler)
        with ctx:
            st = self.broker.get_order_status("O-2")
        self.assertEqual(st["status"], "PARTIALLY_FILLED")
        self.assertAlmostEqual(st["filled_qty"], 0.35)
        self.assertAlmostEqual(st["avg_fill_price"], 101.25)

    def test_order_body_shapes(self):
        from brokers.toss_broker import _qty_str, _tick_price
        body = self.broker.build_order_body("aapl", "BUY", 0.1234, 185.7, "LIMIT", "qb1")
        self.assertEqual(body["orderType"], "MARKET")
        self.assertEqual(body["orderAmount"], "22.92")
        self.assertEqual(body["symbol"], "AAPL")
        body2 = self.broker.build_order_body("AAPL", "BUY", 2, 185.7, "LIMIT", "qb2")
        self.assertEqual(body2["orderType"], "LIMIT")
        self.assertEqual(body2["quantity"], "2")
        self.assertEqual(body2["price"], "185.7")
        body3 = self.broker.build_order_body("AAPL", "SELL", 0.5, 185.7, "MARKET", "qb3")
        self.assertEqual(body3["quantity"], "0.5")
        self.assertEqual(_qty_str(1.0000001), "1")
        self.assertEqual(_qty_str(0.000001), "0.000001")
        self.assertEqual(_tick_price(0.123456), "0.1235")
        self.assertEqual(_tick_price(350.10), "350.1")

    def test_validate_order_rejects_garbage(self):
        for qty, price in ((0, 1.0), (-1, 1.0), (float("nan"), 1.0), (1, 0), (1, float("inf"))):
            with self.assertRaises(BrokerError):
                self.broker.validate_order("AAPL", "BUY", qty, price)

    def test_preflight_base_url_does_not_pollute_global(self):
        """프리플라이트가 테스트 서버를 쓰더라도, 이후 실주문은 공식 주소로 가야 한다."""
        import preflight
        from brokers import toss_broker
        official = toss_broker.BASE_URL
        preflight.build_broker("TOSS", {"client_id": "c", "client_secret": "s"},
                               base_url="http://127.0.0.1:9/")
        self.assertEqual(toss_broker.BASE_URL, official, "모듈 전역 주소가 바뀌였다")
        fresh = toss_broker.TossBroker(client_id="c", client_secret="s", account_seq=1)
        self.assertEqual(fresh.base_url, official)
        self.assertEqual(self.broker.base_url, official)

    def test_kis_base_url_is_per_instance(self):
        from brokers import kis_broker
        official = kis_broker.PAPER_BASE
        broker = kis_broker.KISBroker(appkey="a", appsecret="b", cano="1", env="paper",
                                     base_url="http://127.0.0.1:9")
        self.assertEqual(broker.base_url, "http://127.0.0.1:9")
        self.assertEqual(kis_broker.PAPER_BASE, official)
        other = kis_broker.KISBroker(appkey="a", appsecret="b", cano="1", env="paper")
        self.assertEqual(other.base_url, official)


# ---------------------------------------------------------------------------
# 2) 주문 생애주기 · 멱등키 복구
# ---------------------------------------------------------------------------
class TestOrderLifecycleRecovery(BaseTest):
    def setUp(self):
        super().setUp()
        toss_setup()

    def test_sending_without_order_id_blocks_same_symbol(self):
        db.log_order("TOSS", "AAPL", "BUY", 0.05, 100.0, "LIMIT", status="SENDING",
                     client_order_id="qb-x", dry_run="N")
        res = safety.check_order("TOSS", "AAPL", "BUY", 1, 5.0,
                                 ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertIn("미확정", res.reason_text)
        # 다른 종목은 막지 않는다
        ok = safety.check_order("TOSS", "MSFT", "BUY", 1, 5.0, ignore_market_hours=True)
        self.assertTrue(ok.allowed, ok.reason_text)

    def test_unknown_order_never_reordered(self):
        db.log_order("TOSS", "AAPL", "BUY", 1, 100.0, "LIMIT", status="UNKNOWN",
                     order_id="O-U", client_order_id="qb-u", dry_run="N")
        res = safety.check_order("TOSS", "AAPL", "BUY", 1, 5.0, ignore_market_hours=True)
        self.assertFalse(res.allowed)

    def test_place_order_uncertain_leaves_order_and_no_cash_change(self):
        class Broker:
            is_external = True
            supports_fractional = True
            name = "TOSS"
            label = "가짜"
            currency = "USD"
            enforce_budget_cap = True

            def place_order(self, *a, **k):
                raise OrderUncertain("응답 유실")

        before = db.get_ledger("TOSS")["cash_usd"]
        res = engine.execute_order("TOSS", Broker(), "AAPL", "BUY", 1, 37.0, "t",
                                   ignore_market_hours=True)
        self.assertTrue(res["uncertain"])
        self.assertAlmostEqual(db.get_ledger("TOSS")["cash_usd"], before, places=6)
        order = db.get_orders(1, broker="TOSS")[0]
        self.assertEqual(order["status"], "UNKNOWN")
        self.assertTrue(order["client_order_id"], "멱등키가 남지 않으면 재시작 후 중복을 막을 수 없다")
        self.assertEqual(db.get_positions("TOSS"), [])

    def test_pending_buys_reserve_cash(self):
        """미체결 매수 두 건이 동시에 체결되면 현금이 마이너스가 되던 구멍(v2.4)."""
        db.set_budget_cap("TOSS", 40.0)
        db.update_cash("TOSS", 40.0)
        db.set_settings({"live_unlock_TOSS": "true", "max_order_usd": 500.0,
                         "max_order_krw": 700000.0})
        # 다른 종목 매수 $30 이 아직 체결 대기 중
        db.log_order("TOSS", "MSFT", "BUY", 0.3, 100.0, "LIMIT", status="PENDING",
                     order_id="O-PEND", dry_run="N")
        res = safety.check_order("TOSS", "AAPL", "BUY", 0.2, 100.0,  # $20 추가 매수
                                 ignore_market_hours=True, fractional=True)
        self.assertFalse(res.allowed, "대기 주문 $30 + 신규 $20 > 현금 $40 인데 통과했다")
        self.assertIn("미체결", res.reason_text)
        # 대기 주문을 뺀($10) 범위의 주문은 통과
        ok = safety.check_order("TOSS", "AAPL", "BUY", 0.05, 100.0,
                                ignore_market_hours=True, fractional=True)
        self.assertTrue(ok.allowed, ok.reason_text)

    def test_paper_duplicate_order_blocked(self):
        db.set_setting("duplicate_minutes", 10)
        broker = __import__("brokers.paper_broker", fromlist=["PaperBroker"]).PaperBroker()
        first = engine.execute_order("PAPER", broker, "AAPL", "BUY", 0.1, 100.0, "t",
                                     ignore_market_hours=True)
        self.assertTrue(first["ok"], first["message"])
        second = engine.execute_order("PAPER", broker, "AAPL", "BUY", 0.1, 100.0, "t2",
                                      ignore_market_hours=True)
        self.assertFalse(second["ok"])
        self.assertIn("중복", second["message"])


# ---------------------------------------------------------------------------
# 3) 수동 보유분 격리
# ---------------------------------------------------------------------------
class TestManualHoldingsIsolation(BaseTest):
    def setUp(self):
        super().setUp()
        toss_setup(cash=500.0)
        db.set_setting("live_unlock_TOSS", "true")

    def test_bot_qty_override_zero_blocks_sell(self):
        db.upsert_position("TOSS", "AAPL", 10.0, 90.0, 100.0, source="MANUAL")
        res = safety.check_order("TOSS", "AAPL", "SELL", 1, 100.0,
                                 ignore_market_hours=True, bot_qty=0.0)
        self.assertFalse(res.allowed)
        self.assertIn("봇 보유분만 매도", res.reason_text)
        # 수동 보유 행은 그대로 남아 있어야 한다
        rows = db.get_positions("TOSS", source="MANUAL")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "MANUAL")
        self.assertAlmostEqual(rows[0]["shares"], 10.0)

    def test_apply_fill_never_touches_manual_position(self):
        db.upsert_position("TOSS", "AAPL", 10.0, 90.0, 100.0, source="MANUAL")
        with self.assertRaises(ValueError):
            engine.apply_fill("TOSS", "AAPL", "SELL", 1.0, 100.0, "수동분 매도 시도")
        rows = db.get_positions("TOSS", source="MANUAL")
        self.assertAlmostEqual(rows[0]["shares"], 10.0)
        self.assertGreaterEqual(db.get_ledger("TOSS")["cash_usd"], 0.0)

    def test_source_mismatch_is_refused_not_silently_overwritten(self):
        """한 (종목,브로커)에는 한 행만 — 봇 기록이 사용자 기록을 덮어쓰면 격리가 깨진다."""
        db.upsert_position("TOSS", "AAPL", 10.0, 90.0, 100.0, source="MANUAL")
        with self.assertRaises(ValueError):
            db.upsert_position("TOSS", "AAPL", 0.5, 100.0, 100.0, source="BOT")
        rows = db.get_positions("TOSS", source="MANUAL")
        self.assertAlmostEqual(rows[0]["shares"], 10.0, msg="수동 보유 수량이 덮어썼다")
        self.assertEqual(db.get_positions("TOSS", source="BOT"), [])

    def test_cycle_only_sells_bot_positions(self):
        db.upsert_position("TOSS", "AAPL", 10.0, 50.0, 100.0, source="MANUAL")
        db.upsert_position("TOSS", "MSFT", 1.0, 100.0, 100.0, source="BOT")
        db.update_position_stop("TOSS", "MSFT", 500.0)     # 스탑 위 → 즉시 청산 신호

        quotes = {"MSFT": full_quote("MSFT", price=100.0), "AAPL": full_quote("AAPL", 100.0)}

        class Broker:
            is_external = False
            supports_fractional = True
            name = "PAPER"
            label = "모의"
            currency = "USD"
            enforce_budget_cap = False

            def get_price(self, symbol):
                return 100.0

        with mock.patch.object(engine, "get_broker", return_value=Broker()), \
                mock.patch.object(market_data, "fetch_stock_data",
                                  side_effect=lambda t, **k: quotes.get(t)), \
                mock.patch.object(engine, "get_universe", return_value=["AAPL"]), \
                mock.patch.object(engine, "get_regime", return_value=regime_info()), \
                mock.patch.object(engine, "get_vix_state",
                                  return_value={"mode": "none", "hot": False}), \
                mock.patch.object(engine, "risk_filter_before_buy",
                                  return_value={"allow": False, "reason": "테스트"}):
            engine.run_trading_cycle("TOSS", now=datetime(2026, 11, 14, 0, 30))
        manual = db.get_positions("TOSS", source="MANUAL")
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0]["source"], "MANUAL")
        self.assertAlmostEqual(manual[0]["shares"], 10.0)
        sells = [t for t in db.get_trades(limit=50, broker="TOSS") if t["action"] == "SELL"]
        self.assertTrue(all(t["ticker"] != "AAPL" for t in sells), sells)


# ---------------------------------------------------------------------------
# 4) 시세 결측 / NaN / 0 / 음수
# ---------------------------------------------------------------------------
class TestQuoteChaos(BaseTest):
    def _payload(self, price, prev=None, close=None):
        return {"chart": {"result": [{
            "meta": {"symbol": "AAPL", "regularMarketPrice": price,
                     "previousClose": prev if prev is not None else price,
                     "regularMarketTime": 1_760_000_000},
            "timestamp": [1_760_000_000],
            "indicators": {"quote": [{"open": [price], "high": [price], "low": [price],
                                      "close": [close if close is not None else price],
                                      "volume": [1000]}]},
        }], "error": None}}

    def test_bad_prices_do_not_crash(self):
        for bad in (None, "abc", float("nan"), float("inf"), 0, -5):
            market_data.clear_cache()
            with mock.patch.object(market_data, "_get_json",
                                   return_value=self._payload(bad)):
                data = market_data.fetch_stock_data("AAPL", use_cache=False)
            self.assertTrue(data is None or
                            (data.get("current_price") or 0) > 0,
                            f"가격 {bad!r} 가 그대로 노출됐다: {data}")

    def test_refresh_position_prices_survives_missing_quote(self):
        db.set_budget_cap("TOSS", 40.0)
        db.update_cash("TOSS", 0.0)
        db.upsert_position("TOSS", "AAPL", 1.0, 100.0, 100.0)
        db.update_position_stop("TOSS", "AAPL", 95.0)

        class Broker:
            def get_price(self, symbol):
                raise RuntimeError("시세 서버 장애")

        with mock.patch.object(market_data, "fetch_stock_data", return_value=None):
            out = engine.refresh_position_prices("TOSS", Broker())
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0]["current_price"], 100.0)
        self.assertAlmostEqual(db.get_positions("TOSS")[0]["stop_price"], 95.0)

    def test_exit_reason_ignores_nan(self):
        params = engine.get_params()
        limits = safety.get_limits()
        for avg, cur, stop in ((float("nan"), 100.0, 95.0), (100.0, float("nan"), 95.0),
                               (100.0, 100.0, float("nan")), (0, 100.0, 95.0)):
            sell, _why = engine._exit_reason(
                {"ticker": "AAPL", "broker": "TOSS", "avg_price": avg,
                 "current_price": cur, "stop_price": stop}, None, params, limits)
            if (avg, cur) in ((float("nan"), 100.0), (100.0, float("nan")), (0, 100.0)):
                self.assertFalse(sell, f"평가가 깨졌는데 청산 판정: avg={avg} cur={cur}")
        # 스탑 NaN ∧ 현재가가 비상 손절선 아래 → 비상 손절은 동작해야 한다
        sell, why = engine._exit_reason(
            {"ticker": "AAPL", "broker": "TOSS", "avg_price": 100.0,
             "current_price": 90.0, "stop_price": float("nan")}, None, params, limits)
        self.assertTrue(sell, "ATR 스탑이 NaN 이면 비상 손절선이 동작해야 한다")

    def test_stop_value_without_atr(self):
        params = engine.get_params()
        self.assertFalse(engine.v13_stop_value(
            {"avg_price": 100.0, "current_price": 100.0, "peak_price": 100.0,
             "stop_price": 0}, {"atr14": None}, params))
        self.assertFalse(engine.v13_stop_value(
            {"avg_price": 100.0, "current_price": 100.0, "peak_price": 100.0,
             "stop_price": 0}, {}, params))

    def test_quote_freshness_missing_metadata_passes_with_note(self):
        ok, why, age = safety.quote_freshness({"current_price": 100.0})
        self.assertTrue(ok)
        self.assertIn("시각 정보", why)
        self.assertIsNone(age)

    def test_quote_freshness_nan_metadata_passes(self):
        ok, _why, _age = safety.quote_freshness(
            {"current_price": 100.0, "data_age_min": float("nan"),
             "bar_age_days": float("nan")})
        self.assertTrue(ok)


# ---------------------------------------------------------------------------
# 5) 환율 장애
# ---------------------------------------------------------------------------
class TestExchangeRateChaos(BaseTest):
    def test_junk_payloads_fall_back(self):
        for payload in (None, {}, {"chart": None}, {"chart": {"result": []}},
                        {"chart": {"result": [{"meta": {"regularMarketPrice": "abc"}}]}},
                        {"chart": {"result": [{"meta": {"regularMarketPrice": -10}}]}}):
            market_data.clear_cache()
            with mock.patch.object(market_data, "_get_json", return_value=payload):
                data = market_data.fetch_exchange_rate(use_cache=False)
            self.assertAlmostEqual(data["rate"], 1337.0, places=2)
            self.assertTrue(data.get("stale"))

    def test_current_rate_handles_none_payload(self):
        db.set_setting("usd_krw_rate", 1400.0)
        with mock.patch.object(market_data, "fetch_exchange_rate", return_value=None):
            rate, info = engine.current_rate()
        self.assertAlmostEqual(rate, 1400.0, places=2)
        self.assertIsInstance(info, dict)


# ---------------------------------------------------------------------------
# 6) 장 시간 · 자정 경계 (KST/EST, 서머타임, 조기 폐장)
# ---------------------------------------------------------------------------
class TestMarketClockEdges(unittest.TestCase):
    def test_open_boundary_standard_time(self):
        # EST: NY 09:30 = KST 23:30
        self.assertTrue(safety.is_us_market_open(datetime(2026, 11, 16, 23, 30)))
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 16, 23, 29)))

    def test_open_boundary_daylight_time(self):
        # EDT: NY 09:30 = KST 22:30
        self.assertTrue(safety.is_us_market_open(datetime(2026, 6, 1, 22, 30)))
        self.assertFalse(safety.is_us_market_open(datetime(2026, 6, 1, 22, 29)))

    def test_close_boundary_and_after_midnight_kst(self):
        # EST 16:00 = 다음 날 KST 06:00 — KST 날짜가 바뀌는 경계
        self.assertTrue(safety.is_us_market_open(datetime(2027, 1, 5, 5, 59)))
        self.assertFalse(safety.is_us_market_open(datetime(2027, 1, 5, 6, 0)))

    def test_dst_switch_days(self):
        # 2026-03-08 서머타임 시작, 2026-11-01 종료 — 그 주에도 개장/마감이 맞아야 한다
        self.assertTrue(safety.is_us_market_open(datetime(2026, 3, 9, 22, 30)))
        self.assertFalse(safety.is_us_market_open(datetime(2026, 3, 9, 22, 29)))
        self.assertTrue(safety.is_us_market_open(datetime(2026, 11, 2, 23, 30)))
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 2, 23, 29)))

    def test_early_close_day(self):
        day = datetime(2026, 11, 28, 2, 0)      # KST → NY 11-27 12:00 (조기 폐장 13:00)
        status = safety.market_status_text(day)
        self.assertTrue(status["early_close"])
        self.assertTrue(status["is_open"])
        self.assertEqual(status["session_close_ny"], "13:00")
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 28, 3, 0)))   # NY 13:00
        self.assertFalse(safety.is_fractional_window(datetime(2026, 11, 28, 2, 0)))  # NY 12:00

    def test_fractional_window_cutoff_one_hour_before_close(self):
        # EST 정규장: 09:30~16:00 → 소수점은 09:30~15:00 (KST 23:30~05:00)
        self.assertTrue(safety.is_fractional_window(datetime(2026, 11, 17, 4, 59)))
        self.assertFalse(safety.is_fractional_window(datetime(2026, 11, 17, 5, 0)))
        self.assertTrue(safety.is_us_market_open(datetime(2026, 11, 17, 5, 0)))

    def test_holiday_and_observed_holiday(self):
        thanksgiving = safety.market_status_text(datetime(2026, 11, 26, 23, 30))
        self.assertIn("휴장", thanksgiving["state"])
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 26, 23, 30)))
        self.assertFalse(safety.is_us_market_open(datetime(2026, 7, 3, 22, 30)))

    def test_weekend(self):
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 21, 23, 30)))  # 토
        self.assertFalse(safety.is_us_market_open(datetime(2026, 11, 22, 23, 30)))  # 일


class TestDayBoundary(BaseTest):
    def _set_trade_time(self, trade_id, ts):
        with db.get_connection() as conn:
            conn.execute("UPDATE trades SET timestamp=? WHERE id=?", (ts, trade_id))
            conn.commit()

    def test_hold_days_across_kst_midnight(self):
        db.set_budget_cap("TOSS", 40.0)
        db.update_cash("TOSS", 40.0)
        tid = db.add_trade("TOSS", "AAPL", "BUY", 100.0, 0.1, reason="t")
        self._set_trade_time(tid, "2026-11-13 23:59:30")
        days = engine.hold_days("TOSS", "AAPL", now=datetime(2026, 11, 14, 0, 0, 30))
        self.assertIsNotNone(days)
        self.assertLess(days, 0.01)          # 자정을 넘겨도 같은 순간으로 계산
        days2 = engine.hold_days("TOSS", "AAPL", now=datetime(2026, 11, 18, 23, 59, 30))
        self.assertAlmostEqual(days2, 5.0, places=2)

    def test_recent_exit_window_across_midnight(self):
        tid = db.add_trade("TOSS", "MSFT", "SELL", 100.0, 0.1, reason="exit")
        self._set_trade_time(tid, "2026-11-13 23:50:00")
        hit = engine.recent_exit_within("TOSS", "MSFT", 30,
                                        now=datetime(2026, 11, 14, 0, 10, 0))
        self.assertEqual(hit, "2026-11-13 23:50:00")
        miss = engine.recent_exit_within("TOSS", "MSFT", 10,
                                         now=datetime(2026, 11, 14, 0, 10, 0))
        self.assertIsNone(miss)

    def test_duplicate_window_across_midnight(self):
        toss_setup()
        db.set_setting("duplicate_minutes", 10)
        db.set_setting("live_unlock_TOSS", "true")
        tid = db.add_trade("TOSS", "AAPL", "BUY", 100.0, 0.1, reason="t")
        self._set_trade_time(tid, "2026-11-13 23:55:00")
        res = safety.check_order("TOSS", "AAPL", "BUY", 1, 1.0,
                                 now=datetime(2026, 11, 14, 0, 2, 0),
                                 ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertIn("중복", res.reason_text)

    def test_risk_state_pauses_then_resets_next_day(self):
        db.set_settings({"consec_loss_pause": "true", "consec_loss_limit": 2})
        for _ in range(2):
            db.register_trade_result("TOSS", -1.0, limit=2, date="2026-11-13")
        self.assertTrue(db.get_risk_state("TOSS", "2026-11-13")["paused"])
        self.assertFalse(db.get_risk_state("TOSS", "2026-11-14")["paused"])


# ---------------------------------------------------------------------------
# 7) 데몬 락 경합
# ---------------------------------------------------------------------------
class TestDaemonLock(unittest.TestCase):
    def setUp(self):
        import bot_runner
        self.br = bot_runner
        self.tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = (bot_runner.DATA_DIR, bot_runner.LOCK_PATH,
                     bot_runner.LOG_PATH, bot_runner.MIRROR_LOG_PATH)
        bot_runner.DATA_DIR = self.tmp.name
        bot_runner.LOCK_PATH = os.path.join(self.tmp.name, "bot_runner.lock")
        bot_runner.LOG_PATH = os.path.join(self.tmp.name, "bot_runner.log")
        bot_runner.MIRROR_LOG_PATH = os.path.join(self.tmp.name, "logs", "bot_runner.log")
        self.addCleanup(self._restore)

    def _restore(self):
        (self.br.DATA_DIR, self.br.LOCK_PATH, self.br.LOG_PATH,
         self.br.MIRROR_LOG_PATH) = self._old

    def test_second_acquire_is_refused(self):
        self.assertTrue(self.br.acquire_lock())
        self.assertFalse(self.br.acquire_lock())
        self.br.release_lock()
        self.assertTrue(self.br.acquire_lock())
        self.br.release_lock()

    def test_threads_race_only_one_wins(self):
        import threading
        results = []

        def grab():
            results.append(self.br.acquire_lock())

        threads = [threading.Thread(target=grab) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertGreaterEqual(results.count(True), 1)
        self.assertLessEqual(results.count(True), 1, f"락이 중복 획득됐다: {results}")
        self.br.release_lock()

    def test_dead_pid_lock_is_taken_over(self):
        import json
        with open(self.br.LOCK_PATH, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "started": "2026-01-01 00:00:00", "host": "x"}, f)
        self.assertTrue(self.br.acquire_lock())
        self.br.release_lock()

    def test_corrupt_lock_is_respected_when_fresh(self):
        with open(self.br.LOCK_PATH, "w", encoding="utf-8") as f:
            f.write("{broken json")
        self.assertFalse(self.br.acquire_lock(), "쓰는 중인 락을 빼앗으면 중복 실행된다")

    def test_corrupt_lock_old_enough_is_taken_over(self):
        import time
        with open(self.br.LOCK_PATH, "w", encoding="utf-8") as f:
            f.write("{broken json")
        old = time.time() - 120
        os.utime(self.br.LOCK_PATH, (old, old))
        self.assertTrue(self.br.acquire_lock())
        self.br.release_lock()

    def test_unicode_host_payload(self):
        self.assertTrue(self.br.acquire_lock())
        info = self.br._lock_info()
        self.assertEqual(info["pid"], os.getpid())
        payload = open(self.br.LOCK_PATH, encoding="utf-8").read()
        self.assertIn("pid", payload)
        self.br.release_lock()


# ---------------------------------------------------------------------------
# 8) 윈도우 파일 잠금 · 한글 경로
# ---------------------------------------------------------------------------
class TestWindowsAndKoreanPaths(unittest.TestCase):
    def test_rotate_log_survives_windows_lock(self):
        import bot_runner
        tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = (bot_runner.LOG_PATH, bot_runner.MIRROR_LOG_PATH, bot_runner.MAX_LOG_BYTES)
        bot_runner.LOG_PATH = os.path.join(tmp.name, "bot_runner.log")
        bot_runner.MIRROR_LOG_PATH = os.path.join(tmp.name, "logs", "bot_runner.log")
        bot_runner.MAX_LOG_BYTES = 1
        self.addCleanup(lambda: setattr(bot_runner, "LOG_PATH", old[0]))
        self.addCleanup(lambda: setattr(bot_runner, "MIRROR_LOG_PATH", old[1]))
        self.addCleanup(lambda: setattr(bot_runner, "MAX_LOG_BYTES", old[2]))
        with open(bot_runner.LOG_PATH, "w", encoding="utf-8") as f:
            f.write("x" * 10)
        with mock.patch.object(db, "replace_with_retry",
                               side_effect=PermissionError(32, "in use")):
            bot_runner.rotate_log()          # 예외가 빠져나오면 안 된다
        with open(bot_runner.LOG_PATH, encoding="utf-8") as f:
            self.assertIn("x", f.read())
        bot_runner.log("한글 로그 ✓")
        self.assertIn("한글 로그", open(bot_runner.LOG_PATH, encoding="utf-8").read())

    def test_replace_with_retry_beats_transient_lock(self):
        import tempfile

        d = tempfile.mkdtemp()
        src, dst = os.path.join(d, "a"), os.path.join(d, "b")
        open(src, "w").close()
        real = os.replace
        calls = {"n": 0}

        def flaky(a, b):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError(32, "다른 프로세스가 사용 중")
            return real(a, b)

        with mock.patch("os.replace", side_effect=flaky), mock.patch("time.sleep"):
            db.replace_with_retry(src, dst)
        self.assertTrue(os.path.exists(dst))

    def test_korean_directory_path_everywhere(self):
        import tempfile
        import live_status
        root = tempfile.mkdtemp(prefix="qb_한글_")
        folder = os.path.join(root, "user", "바탕화면", "quant-bot 한글 폴더")
        os.makedirs(folder, exist_ok=True)
        old_db = db.DB_PATH
        db.DB_PATH = os.path.join(folder, "trading.db")
        try:
            db.init_db(initial_cash=37.40)
            db.set_setting("note", "한글 값 ✓")
            self.assertEqual(db.get_setting("note"), "한글 값 ✓")
            db.update_cash("PAPER", 30.0)
            self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], 30.0)
            live_status.write(state="running_cycle", step="한글 경로 점검", broker="PAPER",
                              force=True)
            path = live_status.status_path()
            self.assertTrue(path.startswith(folder))
            status = live_status.read()
            self.assertEqual(status["current_step"], "한글 경로 점검")
            summary = db.get_portfolio_summary("PAPER")
            self.assertGreaterEqual(summary["total_equity_usd"], 30.0)
        finally:
            db.DB_PATH = old_db

    def test_bat_files_quote_korean_paths(self):
        """한글 경로(C:\\Users\\user\\Desktop\\quant-bot)에서도 cd/실행 줄이 따옴표로 감싸져야 한다."""
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat",
                     "3-자동매매_백그라운드_시작.bat"):
            text = open(os.path.join(root, name), encoding="utf-8", newline="").read()
            for line in text.splitlines():
                stripped = line.strip().lower()
                if stripped.startswith(("rem", "::", "echo")) or not stripped:
                    continue
                if "%~dp0" in line or "%cd%" in line:
                    self.assertIn('"', line,
                                  f"{name}: 경로를 따옴표 없이 썼다(한글·공백 경로에서 깨짐): {line}")
                if re.match(r"^python\b", stripped) or '\\python.exe"' in stripped:
                    self.assertIn('"', line, f"{name}: 실행 줄 따옴표 누락: {line}")


# ---------------------------------------------------------------------------
# 9) 대시보드 AppTest — 손상 DB 복구 · 라이트/다크 · 실주문 잠금
# ---------------------------------------------------------------------------
class TestAppScenarios(BaseTest):
    APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")

    def _patched(self):
        return [
            mock.patch.object(market_data, "fetch_exchange_rate",
                              return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0,
                                            "source": "TEST", "stale": False}),
            mock.patch.object(market_data, "fetch_stock_data", return_value=None),
            mock.patch.object(market_data, "fetch_history", return_value=[]),
            mock.patch.object(market_data, "vix_snapshot",
                              return_value={"ok": False, "hot": False, "level": None,
                                            "sma": None, "reason": "테스트"}),
        ]

    def _run(self, theme="light"):
        from streamlit.testing.v1 import AppTest
        import streamlit as st
        st.cache_data.clear()
        for patch in self._patched():
            patch.start()
        try:
            try:
                db.set_setting("ui_theme", theme)
            except Exception:
                pass          # 손상 DB 시나리오에서는 앱이 init_db 로 복구한다
            at = AppTest.from_file(self.APP, default_timeout=300)
            at.run()
            return at
        finally:
            mock.patch.stopall()

    def test_light_and_dark_render_without_exception(self):
        for theme in ("light", "dark"):
            at = self._run(theme)
            self.assertEqual([str(e.value) for e in at.exception], [], theme)
            self.assertEqual(db.get_setting("ui_theme"), theme)

    def test_corrupt_db_shows_recovery_notice(self):
        db.LAST_RECOVERY = None
        with open(db.DB_PATH, "wb") as f:
            f.write(b"not a database" * 200)
        at = self._run("light")
        self.assertEqual([str(e.value) for e in at.exception], [])
        warnings = " ".join(str(w.value) for w in at.warning)
        self.assertIn("복구", warnings, warnings[:400])
        self.assertTrue(any(".corrupt-" in n for n in os.listdir(os.path.dirname(db.DB_PATH))),
                        "손상 원본이 보존되지 않았다")

    def test_empty_db_boots(self):
        at = self._run("light")
        self.assertEqual([str(e.value) for e in at.exception], [])
        text = " ".join(str(m.value) for m in at.markdown) + " ".join(
            str(c.value) for c in at.caption)
        self.assertTrue("현금" in text or "보유" in text, text[:300])

    def test_preset_apply_writes_settings(self):
        db.set_setting("risk_profile", "balanced")
        at = self._run("light")
        self.assertEqual([str(e.value) for e in at.exception], [])
        radios = [r for r in at.radio if r.key == "risk_profile_radio"]
        self.assertTrue(radios, [r.key for r in at.radio])
        radios[0].set_value("aggressive")
        at.run()
        self.assertEqual([str(e.value) for e in at.exception], [])
        buttons = [b for b in at.button if b.key == "apply_risk_profile"]
        self.assertTrue(buttons, [b.key for b in at.button])
        buttons[0].click()
        at.run()
        self.assertEqual([str(e.value) for e in at.exception], [])
        self.assertEqual(db.get_setting("risk_profile"), "aggressive")
        self.assertAlmostEqual(db.get_float_setting("v14_risk_per_trade_pct", 0.0), 3.5, places=3)

    def test_live_lock_is_shown_as_dry_run(self):
        db.set_settings({"broker_mode": "TOSS", "live_unlock_TOSS": "false"})
        at = self._run("light")
        self.assertEqual([str(e.value) for e in at.exception], [])
        text = " ".join(str(m.value) for m in at.markdown) + " ".join(
            str(c.value) for c in at.caption)
        self.assertTrue("드라이런" in text or "잠금" in text, text[:300])


if __name__ == "__main__":
    unittest.main()
