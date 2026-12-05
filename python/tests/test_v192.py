"""
v1.9.2 회귀 테스트
=================
1) 토스·한투 브로커의 **실제 HTTP 계약**(요청 헤더·바디·멱등키·토큰 흐름)을 로컬 모의
   서버로 검증한다 — 401 재발급, 429 Retry-After, 5xx/타임아웃/비JSON/409(멱등키 중복),
   부분체결 직후 취소 경합.
2) 엔진 주문 생애주기(부분체결·취소 거절 재대조·알 수 없는 상태 보존).
3) 데몬 원자적 락·하트비트·죽은 PID 인수.
4) 실시간 작업 모니터(live_status.json).
5) 운용 성향 프리셋(risk_profile) — 사이징·트레일·VIX 실제 반영.
6) Streamlit AppTest — 6탭 렌더, 라이트↔다크 토글, 성향 전환·적용, 실시간 모니터.
7) 콜드 리부트(PC 재부팅) 영속성 — **별도 프로세스**로 1단계 쓰기 → 2단계 복원.
"""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from _support import BaseTest, ROOT

import database as db
import engine
import live_status
import safety
from brokers.base import BrokerError, OrderUncertain


# ---------------------------------------------------------------------------
# 로컬 모의 HTTP 서버
# ---------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):        # 테스트 출력 조용히
        pass

    def _send(self, code, payload, headers=None):
        if isinstance(payload, bytes):
            body = payload
        else:
            body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        parsed = urlsplit(self.path)
        record = {"method": method, "path": parsed.path, "query": parsed.query,
                  "headers": {k.lower(): v for k, v in self.headers.items()},
                  "body": body.decode("utf-8", "replace"), "at": time.time()}
        self.server.requests.append(record)
        try:
            code, payload, headers = self.server.responder(
                method, parsed.path, record, len(self.server.requests))
        except Exception as exc:          # 테스트 실패가 서버에서 조용히 사라지지 않게
            code, payload, headers = 500, {"error": {"message": f"responder 오류: {exc}"}}, {}
        self._send(code, payload, headers)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class MockServer:
    def __init__(self, responder):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.responder = responder
        self.httpd.requests = []
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def requests(self):
        return self.httpd.requests


def _body(record):
    try:
        return json.loads(record["body"] or "{}")
    except ValueError:
        return {}


class BrokerTestBase(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({
            "toss_client_id": "cid-123", "toss_client_secret": "csecret-456",
            "toss_account_seq": "7", "kis_appkey": "appkey-abc",
            "kis_appsecret": "appsecret-def", "kis_cano": "50123456",
            "kis_prdt_cd": "01", "kis_env": "paper",
        })


# ---------------------------------------------------------------------------
# 1. 토스증권 HTTP 계약
# ---------------------------------------------------------------------------
class TestTossHttpContract(BrokerTestBase):
    def _broker(self, url):
        from brokers import toss_broker
        # v2.4: 테스트 서버 주소는 인스턴스에만 준다. 모듈 전역을 바꾸면 뒤에 도는 다른 테스트의
        # 주문이 이 가짜 서버로 나가 버린다(테스트 순서 의존 버그).
        broker = toss_broker.TossBroker(client_id="cid-123", client_secret="csecret-456",
                                        account_seq=7, budget_cap_usd=37.4, base_url=url)
        return toss_broker, broker

    def test_token_is_issued_once_and_sent_as_bearer(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            if path == "/api/v1/prices":
                return 200, {"result": [{"symbol": "AAPL", "lastPrice": "190.55"}]}, {}
            return 404, {"error": {"message": "not found"}}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            self.assertAlmostEqual(broker.get_price("AAPL"), 190.55, places=4)
            self.assertEqual(broker.get_price("AAPL"), 190.55)
            tokens = [r for r in srv.requests if r["path"] == "/oauth2/token"]
            self.assertEqual(len(tokens), 1, "토큰은 한 번만 발급하고 재사용해야 한다")
            prices = [r for r in srv.requests if r["path"] == "/api/v1/prices"]
            self.assertEqual(prices[0]["headers"].get("authorization"), "Bearer tok-1")
            self.assertEqual(prices[0]["query"], "symbols=AAPL")

    def test_order_body_and_idempotency_key_reused_on_5xx_retry(self):
        state = {"n": 0}

        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            if path == "/api/v1/orders":
                state["n"] += 1
                if state["n"] == 1:
                    return 500, {"error": {"message": "boom"}}, {}
                return 200, {"result": {"orderId": "T-1", "clientOrderId": _body(rec)["clientOrderId"]}}, {}
            return 404, {}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            out = broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False,
                                     client_order_id="qb-fixed-1")
            self.assertEqual(out["order_id"], "T-1")
            posts = [r for r in srv.requests if r["path"] == "/api/v1/orders"]
            self.assertEqual(len(posts), 2, "5xx 는 1회 재시도한다")
            first, second = _body(posts[0]), _body(posts[1])
            self.assertEqual(first["clientOrderId"], "qb-fixed-1")
            self.assertEqual(second["clientOrderId"], "qb-fixed-1",
                             "재시도에도 멱등키가 같아야 중복 주문이 안 난다")
            self.assertEqual(first["price"], "190.55")
            self.assertEqual(first["quantity"], "1")
            self.assertEqual(first["orderType"], "LIMIT")
            self.assertEqual(posts[0]["headers"].get("x-tossinvest-account"), "7")

    def test_409_duplicate_idempotency_is_uncertain_not_rejected(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            return 409, {"error": {"code": "duplicate-order", "message": "이미 접수"}}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            with self.assertRaises(OrderUncertain):
                broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)

    def test_non_json_200_get_is_error_and_post_is_uncertain(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            return 200, b"<html>oops</html>", {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            with self.assertRaises(BrokerError) as ctx:
                broker.get_price("AAPL")
            self.assertNotIsInstance(ctx.exception, OrderUncertain)
            with self.assertRaises(OrderUncertain):
                broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)

    def test_429_respects_retry_after_header(self):
        state = {"n": 0}

        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            state["n"] += 1
            if state["n"] == 1:
                return 429, {"error": {"message": "slow down"}}, {"Retry-After": "1"}
            return 200, {"result": [{"symbol": "AAPL", "lastPrice": "191.00"}]}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            self.assertAlmostEqual(broker.get_price("AAPL"), 191.00, places=4)
            prices = [r for r in srv.requests if r["path"] == "/api/v1/prices"]
            self.assertEqual(len(prices), 2)
            gap = prices[1]["at"] - prices[0]["at"]
            self.assertGreaterEqual(gap, 0.9, f"Retry-After(1초) 를 지켜야 한다 (간격 {gap:.2f}s)")

    def test_401_refreshes_token_once_without_storm(self):
        state = {"prices": 0, "tokens": 0}

        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                state["tokens"] += 1
                return 200, {"access_token": f"tok-{state['tokens']}", "expires_in": 86400}, {}
            state["prices"] += 1
            if state["prices"] == 1:
                return 401, {"error": {"message": "expired"}}, {}
            return 200, {"result": [{"symbol": "AAPL", "lastPrice": "193.00"}]}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            self.assertAlmostEqual(broker.get_price("AAPL"), 193.00, places=4)
            self.assertEqual(state["tokens"], 2, "만료 1회당 재발급 1회")
            prices = [r for r in srv.requests if r["path"] == "/api/v1/prices"]
            self.assertEqual(len(prices), 2)
            self.assertEqual(prices[1]["headers"].get("authorization"), "Bearer tok-2")

    def test_short_expires_in_does_not_cause_token_storm(self):
        """expires_in 이 10분 미만이어도 호출마다 재발급하지 않는다(v1.9.2)."""
        state = {"tokens": 0}

        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                state["tokens"] += 1
                return 200, {"access_token": f"tok-{state['tokens']}", "expires_in": 300}, {}
            return 200, {"result": [{"symbol": "AAPL", "lastPrice": "194.00"}]}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            for _ in range(3):
                broker.get_price("AAPL")
            self.assertEqual(state["tokens"], 1, "짧은 TTL 에서도 토큰은 한 번만 발급")

    def test_timeout_on_order_is_uncertain(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                      # 아무도 듣지 않는 포트 → 연결 실패
        db.set_setting("toss_token", "tok-x")
        db.set_setting("toss_token_exp", "2099-01-01 00:00:00")
        toss, broker = self._broker(f"http://127.0.0.1:{port}")
        with self.assertRaises(OrderUncertain):
            broker.place_order("AAPL", "BUY", 1, 100.0, "LIMIT", dry_run=False)

    def test_fractional_buy_body_uses_amount_and_minimum_one_dollar(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            if path == "/api/v1/orders":
                return 200, {"result": {"orderId": "T-9", "clientOrderId": "x"}}, {}
            return 404, {}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            broker.place_order("AAPL", "BUY", 0.004, 250.0, "LIMIT", dry_run=False)
            body = _body([r for r in srv.requests if r["path"] == "/api/v1/orders"][0])
            self.assertEqual(body["orderType"], "MARKET")
            self.assertEqual(body["orderAmount"], "1.00", "잔돈 반올림으로 $1 미만이 되면 안 된다")
            self.assertNotIn("quantity", body)
            # 최소 $1 미만 요청은 브로커에 닿기 전에 거절된다
            with self.assertRaises(BrokerError):
                broker.place_order("AAPL", "BUY", 0.001, 250.0, "LIMIT", dry_run=False)

    def test_cancel_after_partial_fill_request_shape(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            if path.endswith("/cancel"):
                return 200, {"result": {"orderId": "C-1", "status": "CANCELED"}}, {}
            return 200, {"result": {"orderId": "T-1", "status": "PARTIALLY_FILLED",
                                    "execution": {"filledQuantity": "0.4",
                                                  "averageFilledPrice": "190.10"}}}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            st = broker.get_order_status("T-1")
            self.assertEqual(st["status"], "PARTIALLY_FILLED")
            self.assertAlmostEqual(st["filled_qty"], 0.4)
            res = broker.cancel_order("T-1", symbol="AAPL", qty=0.6)
            self.assertTrue(res["ok"])
            cancel_calls = [r for r in srv.requests if r["path"].endswith("/cancel")]
            self.assertEqual(len(cancel_calls), 1)
            self.assertEqual(cancel_calls[0]["method"], "POST")

    def test_cancel_already_filled_reports_not_cancelable(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            return 409, {"error": {"code": "order-not-cancelable", "message": "이미 체결"}}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            res = broker.cancel_order("T-1", symbol="AAPL", qty=1)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("already_done"))
            self.assertEqual(res["status"], "NOT_CANCELABLE")

    def test_nan_price_is_rejected_before_network(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/token":
                return 200, {"access_token": "tok-1", "expires_in": 86400}, {}
            return 200, {"result": [{"symbol": "AAPL", "lastPrice": "nan"}]}, {}

        with MockServer(responder) as srv:
            toss, broker = self._broker(srv.url)
            with self.assertRaises(BrokerError):
                broker.get_price("AAPL")


# ---------------------------------------------------------------------------
# 2. 한국투자증권 HTTP 계약
# ---------------------------------------------------------------------------
class TestKisHttpContract(BrokerTestBase):
    def _broker(self, url):
        from brokers import kis_broker
        # v2.4: 인스턴스 주소만 쓴다(모듈 전역 오염 금지).
        broker = kis_broker.KISBroker(appkey="appkey-abc", appsecret="appsecret-def",
                                      cano="50123456", prdt_cd="01", env="paper",
                                      budget_cap_usd=37.4, base_url=url)
        broker._exchange_cache["AAPL"] = "NASD"
        return kis_broker, broker

    def test_order_headers_and_body(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok", "access_token_token_expired":
                             "2099-01-01 00:00:00"}, {}
            if path.endswith("/order"):
                return 200, {"rt_cd": "0", "msg_cd": "OK", "output": {"ODNO": "K-1"}}, {}
            return 404, {}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            out = broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)
            self.assertEqual(out["order_id"], "K-1")
            orders = [r for r in srv.requests if r["path"].endswith("/order")]
            self.assertEqual(len(orders), 1)
            headers = orders[0]["headers"]
            self.assertEqual(headers.get("appkey"), "appkey-abc")
            self.assertEqual(headers.get("appsecret"), "appsecret-def")
            self.assertEqual(headers.get("tr_id"), "VTTT1002U")
            self.assertEqual(headers.get("authorization"), "Bearer kis-tok")
            body = _body(orders[0])
            self.assertEqual(body["PDNO"], "AAPL")
            self.assertEqual(body["ORD_QTY"], "1")
            self.assertEqual(body["OVRS_ORD_UNPR"], "190.55")
            self.assertEqual(body["OVRS_EXCG_CD"], "NASD")
            self.assertEqual(body["ORD_DVSN"], "00")

    def test_500_on_order_is_uncertain(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok",
                             "access_token_token_expired": "2099-01-01 00:00:00"}, {}
            return 500, {"msg_cd": "EGW00201", "msg1": "오류"}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            with self.assertRaises(OrderUncertain):
                broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)

    def test_409_on_order_is_uncertain(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok",
                             "access_token_token_expired": "2099-01-01 00:00:00"}, {}
            return 409, {"msg_cd": "APBK0952", "msg1": "처리 중"}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            with self.assertRaises(OrderUncertain):
                broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)

    def test_rejection_rt_cd_is_broker_error_not_uncertain(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok",
                             "access_token_token_expired": "2099-01-01 00:00:00"}, {}
            return 200, {"rt_cd": "1", "msg_cd": "APBK0400", "msg1": "잔고부족"}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            with self.assertRaises(BrokerError) as ctx:
                broker.place_order("AAPL", "BUY", 1, 190.55, "LIMIT", dry_run=False)
            self.assertNotIsInstance(ctx.exception, OrderUncertain)
            self.assertIn("잔고부족", str(ctx.exception))

    def test_non_json_200_is_broker_error(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok",
                             "access_token_token_expired": "2099-01-01 00:00:00"}, {}
            return 200, b"<html>maintenance</html>", {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            with self.assertRaises(BrokerError):
                broker.get_price("AAPL")

    def test_fractional_and_nan_orders_are_rejected_locally(self):
        def responder(method, path, rec, n):
            return 200, {"access_token": "kis-tok",
                         "access_token_token_expired": "2099-01-01 00:00:00"}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            with self.assertRaises(BrokerError):
                broker.validate_order("AAPL", "BUY", 0.5, 100.0)
            with self.assertRaises(BrokerError):
                broker.validate_order("AAPL", "BUY", 1, float("nan"))
            orders = [r for r in srv.requests if r["path"].endswith("/order")]
            self.assertEqual(orders, [], "검증 실패 주문은 네트워크로 나가지 않는다")

    def test_cancel_without_qty_uses_order_status(self):
        def responder(method, path, rec, n):
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok",
                             "access_token_token_expired": "2099-01-01 00:00:00"}, {}
            if path.endswith("/inquire-ccnl"):
                return 200, {"rt_cd": "0", "output": [{"odno": "K-1", "ord_qty": "3",
                                                       "tot_ccld_qty": "1", "avg_prvs": "190.0",
                                                       "rvse_cncl_qty": "0"}]}, {}
            if path.endswith("/order-rvsecncl"):
                return 200, {"rt_cd": "0", "output": {"ODNO": "K-2"}}, {}
            return 404, {}, {}

        with MockServer(responder) as srv:
            kis, broker = self._broker(srv.url)
            res = broker.cancel_order("K-1", symbol="AAPL")
            self.assertTrue(res["ok"])
            cancels = [r for r in srv.requests if r["path"].endswith("/order-rvsecncl")]
            self.assertEqual(_body(cancels[0])["ORD_QTY"], "2",
                             "0 을 보내지 말고 실제 잔량(3-1)을 취소해야 한다")


# ---------------------------------------------------------------------------
# 3. 엔진 주문 생애주기
# ---------------------------------------------------------------------------
class _FakeBroker:
    is_external = True
    supports_fractional = True
    name = "TOSS"
    label = "가짜"
    currency = "USD"
    enforce_budget_cap = True

    def __init__(self, statuses):
        self.statuses = statuses          # order_id -> 상태 dict
        self.cancel_calls = 0
        self.cancel_raises = False

    def get_order_status(self, order_id, symbol=None, exchange=None):
        return self.statuses.get(order_id, {"status": "PENDING", "filled_qty": 0.0,
                                            "avg_fill_price": None})

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        self.cancel_calls += 1
        if self.cancel_raises:
            raise BrokerError("이미 체결된 주문은 취소할 수 없습니다")
        return {"ok": False, "uncertain": False, "already_done": True,
                "status": "NOT_CANCELABLE", "canceled_qty": 0.0, "message": "이미 체결"}


class TestOrderLifecycle(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_budget_cap("TOSS", 37.4)
        db.update_cash("TOSS", 1000.0)

    def _open_order(self, qty=1.0, price=100.0, status="PARTIALLY_FILLED"):
        row = db.log_order("TOSS", "AAPL", "BUY", qty, price, "LIMIT", status="SENT",
                           order_id="O-1", client_order_id="qb-1", dry_run="N")
        return row

    def test_cancel_rejected_after_full_fill_closes_order_and_applies_fill(self):
        self._open_order(qty=1.0, price=100.0)
        broker = _FakeBroker({"O-1": {"status": "FILLED", "filled_qty": 1.0,
                                      "avg_fill_price": 100.0}})
        # 장 마감 0분 전 취소 조건을 강제로 켠다
        db.set_settings({"auto_cancel_unfilled": "true", "order_cancel_after_hours": 0.00001,
                         "cancel_before_close_min": 0})
        time.sleep(0.1)
        results = engine.cancel_stale_orders("TOSS", broker)
        self.assertTrue(results)
        self.assertEqual(results[0]["status"], "FILLED")
        pos = db.get_positions("TOSS")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["shares"], 1.0, places=6)
        self.assertEqual(db.get_unresolved_orders("TOSS"), [])

    def test_cancel_exception_resyncs_partial_fill(self):
        self._open_order(qty=1.0, price=100.0)
        broker = _FakeBroker({"O-1": {"status": "PARTIALLY_FILLED", "filled_qty": 0.4,
                                      "avg_fill_price": 100.0}})
        broker.cancel_raises = True
        db.set_settings({"auto_cancel_unfilled": "true", "order_cancel_after_hours": 0.00001,
                         "cancel_before_close_min": 0})
        time.sleep(0.1)
        results = engine.cancel_stale_orders("TOSS", broker)
        self.assertEqual(results[0]["status"], "ERROR")
        self.assertEqual(results[0]["resynced"], "PARTIAL_FILLED")
        pos = db.get_positions("TOSS")
        self.assertAlmostEqual(pos[0]["shares"], 0.4, places=6)

    def test_unknown_status_is_not_dropped_from_unresolved(self):
        self._open_order(qty=1.0, price=100.0, status="PENDING")
        broker = _FakeBroker({"O-1": {"status": "SOMETHING_NEW", "filled_qty": 0.0,
                                      "avg_fill_price": None}})
        with mock.patch.object(engine, "get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        rows = db.get_unresolved_orders("TOSS")
        self.assertEqual(len(rows), 1, "모르는 상태라도 미확정 목록에 남아야 한다")
        self.assertEqual(rows[0]["status"], "SENT", "이전 상태를 유지해야 한다")

    def test_reconcile_applies_only_the_delta(self):
        self._open_order(qty=1.0, price=100.0, status="PARTIALLY_FILLED")
        broker = _FakeBroker({"O-1": {"status": "PARTIALLY_FILLED", "filled_qty": 0.5,
                                      "avg_fill_price": 100.0}})
        with mock.patch.object(engine, "get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
            engine.reconcile_orders("TOSS")     # 같은 누적 체결을 두 번 통보
        pos = db.get_positions("TOSS")
        self.assertAlmostEqual(pos[0]["shares"], 0.5, places=6, msg="중복 반영 금지")


# ---------------------------------------------------------------------------
# 4. 데몬 락 · 실시간 상태
# ---------------------------------------------------------------------------
class TestDaemonLockV192(BaseTest):
    def setUp(self):
        super().setUp()
        import bot_runner
        self.br = bot_runner
        self._old = (bot_runner.DATA_DIR, bot_runner.LOCK_PATH, bot_runner.LOG_PATH,
                     getattr(bot_runner, "MIRROR_LOG_PATH", None))
        bot_runner.DATA_DIR = self._tmp.name
        bot_runner.LOCK_PATH = os.path.join(self._tmp.name, "bot_runner.lock")
        bot_runner.LOG_PATH = os.path.join(self._tmp.name, "bot_runner.log")
        bot_runner.MIRROR_LOG_PATH = os.path.join(self._tmp.name, "logs", "bot_runner.log")

    def tearDown(self):
        (self.br.DATA_DIR, self.br.LOCK_PATH, self.br.LOG_PATH, mirror) = self._old
        if mirror:
            self.br.MIRROR_LOG_PATH = mirror
        super().tearDown()

    def test_lock_written_as_json_with_pid_and_atomic_create(self):
        self.assertTrue(self.br.acquire_lock())
        with open(self.br.LOCK_PATH, encoding="utf-8") as f:
            info = json.load(f)
        self.assertEqual(info["pid"], os.getpid())
        self.assertIn("started", info)
        self.assertFalse(self.br.acquire_lock(), "같은 프로세스라도 두 번 잡을 수 없다")
        self.br.release_lock()
        self.assertFalse(os.path.exists(self.br.LOCK_PATH))

    def test_empty_lock_just_created_is_respected(self):
        with open(self.br.LOCK_PATH, "w", encoding="utf-8"):
            pass                    # 쓰는 중일 수 있는 순간
        self.assertFalse(self.br.acquire_lock())

    def test_stale_lock_from_rebooted_pid_is_taken_over(self):
        with open(self.br.LOCK_PATH, "w", encoding="utf-8") as f:
            json.dump({"pid": 1, "started": "2026-01-01 00:00:00", "host": "old"}, f)
        old = time.time() - 3600
        os.utime(self.br.LOCK_PATH, (old, old))     # 하트비트 1시간 전
        self.assertTrue(self.br.acquire_lock(), "재부팅 후 남은 락은 인수해야 한다")
        self.br.release_lock()

    def test_heartbeat_keeps_lock_fresh(self):
        self.assertTrue(self.br.acquire_lock())
        old = time.time() - 3600
        os.utime(self.br.LOCK_PATH, (old, old))
        self.assertTrue(self.br.touch_lock())
        self.assertLess(time.time() - os.path.getmtime(self.br.LOCK_PATH), 5)

    def test_mirror_log_written_and_masked(self):
        with mock.patch("builtins.print"):
            self.br.log("주문 실패: key=PSKEYabcdef123456 secret PSSECRETzzzz9999")
        self.assertTrue(os.path.exists(self.br.MIRROR_LOG_PATH))
        with open(self.br.MIRROR_LOG_PATH, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("주문 실패", text)
        self.assertNotIn("PSKEYabcdef123456", text)


class TestLiveStatus(BaseTest):
    def test_write_read_and_snapshot_alive(self):
        live_status.write(state="running_cycle", step="시세 수집 중", broker="PAPER", force=True)
        data = live_status.read()
        self.assertEqual(data["state"], "running_cycle")
        self.assertEqual(data["current_step"], "시세 수집 중")
        self.assertEqual(data["pid"], os.getpid())
        snap = live_status.snapshot()
        self.assertTrue(snap["alive"])
        self.assertIn("작업", snap["state_label"])

    def test_dead_pid_is_reported_as_stopped(self):
        payload = {"state": "running_cycle", "pid": 999999, "current_step": "시세 수집 중",
                   "updated_at": "2026-11-14 10:00:00", "started_at": "2026-11-14 09:00:00",
                   "next_run_at": "", "last_summary": "", "broker": "PAPER"}
        with open(live_status.status_path(), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        snap = live_status.snapshot()
        self.assertFalse(snap["alive"])
        self.assertEqual(snap["state"], "stopped")
        self.assertIn("중지", snap["state_label"])

    def test_corrupt_status_file_is_safe(self):
        with open(live_status.status_path(), "w", encoding="utf-8") as f:
            f.write("{깨진 json")
        snap = live_status.snapshot()
        self.assertFalse(snap["alive"])
        self.assertEqual(snap["state"], "stopped")

    def test_tail_log_masks_secrets_and_limits_lines(self):
        os.makedirs(os.path.dirname(live_status.log_path()), exist_ok=True)
        with open(live_status.log_path(), "w", encoding="utf-8") as f:
            for i in range(40):
                f.write(f"줄 {i}\n")
            f.write("토큰 Bearer abcdefgh12345678 끝\n")
        rows = live_status.tail_log(5)
        self.assertEqual(len(rows), 5)
        self.assertNotIn("abcdefgh12345678", "\n".join(rows))

    def test_write_creates_atomic_json(self):
        live_status.write(state="sleeping", step="다음 사이클 대기 중", next_run_at="10:30:00",
                          last_summary="체결 0건", force=True)
        self.assertEqual(os.path.exists(live_status.status_path() + ".tmp"), False)
        data = live_status.read()
        self.assertEqual(data["next_run_at"], "10:30:00")


# ---------------------------------------------------------------------------
# 5. 운용 성향 프리셋
# ---------------------------------------------------------------------------
class TestRiskProfiles(BaseTest):
    def test_default_is_balanced_without_touching_existing_values(self):
        self.assertEqual(safety.get_risk_profile(), "balanced")
        self.assertEqual(db.get_setting("risk_profile"), "balanced")
        # 프리셋을 '적용'하기 전에는 개별 수치를 덮어쓰지 않는다(기존 동작 유지)
        self.assertIsNone(db.get_setting(safety.RISK_PROFILE_APPLIED_KEY))
        self.assertIsNone(db.get_setting("v14_risk_per_trade_pct"))

    def test_apply_each_profile_writes_values(self):
        for name, spec in safety.RISK_PROFILES.items():
            out = safety.apply_risk_profile(name)
            self.assertEqual(out["profile"], name)
            self.assertEqual(safety.get_risk_profile(), name)
            limits = safety.get_limits()
            self.assertAlmostEqual(limits["daily_loss_pct"],
                                   spec["settings"]["daily_loss_pct"], places=4)
            self.assertEqual(limits["vix_filter"], spec["settings"]["vix_filter"])
            self.assertAlmostEqual(limits["regime_trail_mult"],
                                   spec["settings"]["regime_trail_mult"], places=4)
            params = engine.get_params()
            self.assertAlmostEqual(params["v14_risk_per_trade_pct"],
                                   spec["settings"]["v14_risk_per_trade_pct"], places=4)
            self.assertAlmostEqual(params["v14_heat_pct"], spec["settings"]["v14_heat_pct"], places=4)
            self.assertAlmostEqual(params["max_alloc_ratio"],
                                   spec["settings"]["max_alloc_ratio"], places=4)
            self.assertAlmostEqual(params["v13_atr_mult"], spec["settings"]["v13_atr_mult"], places=4)
            self.assertTrue(db.get_setting(safety.RISK_PROFILE_APPLIED_KEY))

    def test_conservative_sizes_smaller_than_aggressive(self):
        from _support import full_quote, regime_info
        db.update_cash("PAPER", 1000.0)
        db.set_budget_cap("PAPER", 1000.0)
        targets = {}
        for name in ("conservative", "aggressive"):
            safety.apply_risk_profile(name)
            params = engine.get_params()
            target, _why = engine.position_target_usd(
                "PAPER", 100.0, full_quote("AAPL", price=100.0), params, cash=1000.0,
                equity=1000.0, remaining_budget=1000.0, positions=[], regime=regime_info(),
                groups={}, vix={"hot": False, "mode": "block"}, symbol="AAPL")
            targets[name] = target
        self.assertLess(targets["conservative"], targets["aggressive"],
                        f"안정형이 더 작게 사야 한다 {targets}")

    def test_trailing_stop_multiplier_follows_profile(self):
        from _support import full_quote
        quote = full_quote("AAPL", price=100.0, atr=2.0)
        pos = {"ticker": "AAPL", "avg_price": 100.0, "current_price": 110.0,
               "peak_price": 110.0, "stop_price": 0.0}
        stops = {}
        for name in ("conservative", "aggressive"):
            safety.apply_risk_profile(name)
            stops[name] = engine.v13_stop_value(pos, quote, engine.get_params())
        self.assertGreater(stops["conservative"], stops["aggressive"],
                           f"안정형은 고점에 더 가깝게(빠르게) 청산한다 {stops}")

    def test_aggressive_reduces_instead_of_blocking_on_vix_spike(self):
        safety.apply_risk_profile("balanced")
        self.assertEqual(safety.get_limits()["vix_filter"], "block")
        safety.apply_risk_profile("aggressive")
        mode = safety.get_limits()["vix_filter"]
        self.assertEqual(mode, "throttle")
        self.assertEqual(safety.VIX_MODE_LABELS[mode], "비중 축소")

    def test_manual_override_is_detected_as_drift(self):
        safety.apply_risk_profile("balanced")
        db.set_setting("v14_risk_per_trade_pct", "4.0")     # 사용자가 손으로 바꿈
        drift = safety.risk_profile_drift()
        fields = {d["field"] for d in drift}
        self.assertIn("v14_risk_per_trade_pct", fields)
        # 성향을 다시 적용하면 프리셋 값으로 돌아온다
        safety.apply_risk_profile("balanced")
        self.assertEqual(safety.risk_profile_drift(), [])

    def test_unknown_profile_falls_back_to_balanced(self):
        db.set_setting("risk_profile", "yolo")
        self.assertEqual(safety.get_risk_profile(), "balanced")
        with self.assertRaises(ValueError):
            safety.apply_risk_profile("yolo")


# ---------------------------------------------------------------------------
# 6. 실전 잠금 브로커별 분리
# ---------------------------------------------------------------------------
class TestPerBrokerUnlock(BaseTest):
    def test_unlocking_toss_does_not_unlock_kis(self):
        safety.set_live_unlock(True, "TOSS")
        self.assertTrue(safety.is_live_unlocked("TOSS"))
        self.assertFalse(safety.is_live_unlocked("KIS"))
        safety.set_live_unlock(False, "TOSS")

    def test_legacy_global_unlock_is_migrated_to_current_mode_only(self):
        db.set_setting("broker_mode", "TOSS")
        db.set_setting("live_unlock", "true")
        db.set_setting("live_unlock_TOSS", "false")
        db.set_setting("live_unlock_KIS", "false")
        db.init_db()
        self.assertFalse(db.get_bool_setting("live_unlock", False))
        self.assertTrue(safety.is_live_unlocked("TOSS"))
        self.assertFalse(safety.is_live_unlocked("KIS"))

    def test_check_order_blocks_other_broker_when_only_toss_unlocked(self):
        safety.set_live_unlock(True, "TOSS")
        try:
            res = safety.check_order("KIS", "AAPL", "BUY", 1, 100.0,
                                     ignore_market_hours=True, fractional=False)
            reasons = " ".join(res.reasons)
            self.assertIn("실전 잠금", reasons)
        finally:
            safety.set_live_unlock(False, "TOSS")


# ---------------------------------------------------------------------------
# 7. DB 복원 안전장치
# ---------------------------------------------------------------------------
class TestRestoreSafety(BaseTest):
    def test_restore_refuses_while_daemon_running(self):
        lock = db.daemon_lock_path()
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid()}, f)          # 살아 있는 PID
        try:
            backup = db.backup_database(os.path.join(self._tmp.name, "b.db"))
            self.assertTrue(backup["ok"])
            res = db.restore_database(backup["path"])
            self.assertFalse(res["ok"])
            self.assertIn("데몬", res["message"])
        finally:
            os.remove(lock)

    def test_restore_keeps_wal_data_in_safety_copy(self):
        db.set_setting("wal_probe", "yes")             # WAL 에 방금 쓴 값
        backup = db.backup_database(os.path.join(self._tmp.name, "b2.db"))
        self.assertTrue(backup["ok"])
        res = db.restore_database(backup["path"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(db.get_setting("wal_probe"), "yes")
        self.assertTrue(os.path.exists(res["safety_copy"]))
        # 안전 사본도 무결성 OK (with sqlite3.connect 는 커넥션을 닫지 않는다 —
        # 윈도우에서는 열린 핸들이 남아 임시 폴더 정리가 WinError 32 로 실패한다)
        import sqlite3
        with closing(sqlite3.connect(res["safety_copy"])) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_restore_rejects_non_bot_db(self):
        import sqlite3
        bogus = os.path.join(self._tmp.name, "bogus.db")
        with closing(sqlite3.connect(bogus)) as conn:
            conn.execute("CREATE TABLE x (a)")
        res = db.restore_database(bogus)
        self.assertFalse(res["ok"])
        self.assertIn("봇 DB", res["message"])


# ---------------------------------------------------------------------------
# 8. Streamlit AppTest — 6탭·테마·성향·실시간 모니터
# ---------------------------------------------------------------------------
class TestAppV192(BaseTest):
    APP = os.path.join(ROOT, "app.py")

    def _patched(self):
        import market_data
        return [
            mock.patch.object(market_data, "fetch_exchange_rate",
                                       return_value={"rate": 1337.0, "change": 0.0,
                                                     "change_pct": 0.0, "source": "TEST"}),
            mock.patch.object(market_data, "fetch_stock_data", return_value=None),
            mock.patch.object(market_data, "fetch_history", return_value=[]),
            mock.patch.object(market_data, "vix_snapshot",
                                       return_value={"ok": False, "hot": False, "level": None,
                                                     "sma": None, "reason": "테스트"}),
        ]

    def _run_app(self):
        from streamlit.testing.v1 import AppTest
        at = AppTest.from_file(self.APP, default_timeout=120)
        at.run()
        return at

    def _assert_clean(self, at):
        self.assertEqual([str(e.value) for e in at.exception], [],
                         f"예외: {[str(e.value) for e in at.exception]}")
        self.assertEqual([e.value for e in at.error], [])

    def test_six_tabs_render_without_exception(self):
        db.set_setting("ui_theme", "light")
        for patch in self._patched():
            patch.start()
        try:
            at = self._run_app()
            self.assertGreaterEqual(len(at.tabs), 6)
            labels = [t.label for t in at.tabs]
            for expected in ("실시간 운용 대시보드", "의사결정 로그", "증권사 연동",
                             "백테스트", "자가진단", "시스템 설정"):
                self.assertTrue(any(expected in lb for lb in labels), labels)
            self._assert_clean(at)
            self.assertGreaterEqual(len(at.dataframe), 1)
        finally:
            mock.patch.stopall()

    def test_theme_toggle_switches_and_persists(self):
        db.set_setting("ui_theme", "light")
        for patch in self._patched():
            patch.start()
        try:
            at = self._run_app()
            self.assertEqual(db.get_setting("ui_theme"), "light")
            toggle = at.toggle(key="theme_toggle")
            toggle.set_value(True).run()
            self._assert_clean(at)
            self.assertEqual(db.get_setting("ui_theme"), "dark")
            self.assertEqual(at.session_state["ui_theme"], "dark")
            # 다시 켠 새 세션에서도 다크가 유지된다
            at2 = self._run_app()
            self.assertTrue(at2.toggle(key="theme_toggle").value)
            at2.toggle(key="theme_toggle").set_value(False).run()
            self._assert_clean(at2)
            self.assertEqual(db.get_setting("ui_theme"), "light")
        finally:
            mock.patch.stopall()

    def test_plotly_template_follows_theme(self):
        for patch in self._patched():
            patch.start()
        try:
            db.set_setting("ui_theme", "light")
            at = self._run_app()
            self.assertEqual(at.session_state["ui_theme"], "light")
            db.set_setting("ui_theme", "dark")
            at2 = self._run_app()
            self.assertEqual(at2.session_state["ui_theme"], "dark")
            self._assert_clean(at2)
        finally:
            mock.patch.stopall()

    def test_risk_profile_radio_apply(self):
        safety.apply_risk_profile("balanced")
        for patch in self._patched():
            patch.start()
        try:
            at = self._run_app()
            radio = at.radio(key="risk_profile_radio")
            radio.set_value("aggressive").run()
            self._assert_clean(at)
            at.button(key="apply_risk_profile").click().run()
            self._assert_clean(at)
            self.assertEqual(safety.get_risk_profile(), "aggressive")
            self.assertEqual(db.get_setting("vix_filter"), "throttle")
            self.assertAlmostEqual(engine.get_params()["v14_risk_per_trade_pct"], 3.5, places=3)
        finally:
            mock.patch.stopall()

    def test_live_monitor_shows_dead_pid_honestly(self):
        payload = {"state": "running_cycle", "pid": 999999, "current_step": "시세 수집 중",
                   "updated_at": "2026-11-14 10:00:00", "started_at": "2026-11-14 09:00:00",
                   "next_run_at": "10:30:00", "last_summary": "체결 2건", "broker": "PAPER"}
        with open(live_status.status_path(), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        for patch in self._patched():
            patch.start()
        try:
            at = self._run_app()
            self._assert_clean(at)
            texts = " ".join([w.value for w in at.warning] + [c.value for c in at.caption])
            self.assertIn("실행 중이 아닙니다", texts)
            state_metric = [m for m in at.metric if m.label == "데몬 상태"]
            self.assertTrue(state_metric)
            self.assertIn("중지", state_metric[0].value)
            self.assertTrue(at.toggle(key="live_auto_refresh"))
        finally:
            mock.patch.stopall()

    def test_live_monitor_with_no_status_file(self):
        path = live_status.status_path()
        if os.path.exists(path):
            os.remove(path)
        for patch in self._patched():
            patch.start()
        try:
            at = self._run_app()
            self._assert_clean(at)
            self.assertTrue(any("실행하지 않았" in c.value for c in at.caption))
        finally:
            mock.patch.stopall()


# ---------------------------------------------------------------------------
# 9. 콜드 리부트(PC 재부팅) 영속성 — 별도 프로세스
# ---------------------------------------------------------------------------
_REBOOT_PHASE1 = r"""
import json, os, sys
sys.path.insert(0, os.environ["QB_ROOT"])
import database as db, engine, safety, live_status

db.init_db(initial_cash=100.0)
db.set_budget_cap("PAPER", 100.0)
db.set_budget_cap("PAPER", 90.0)
db.set_settings({
    "broker_mode": "PAPER", "bot_budget_krw": 123000, "bot_budget_usd": 90.0,
    "ui_theme": "dark", "kill_switch": "false", "max_order_usd": 33.0,
    "universe": "SPY,AAPL,NVDA", "fractional_trading": "true",
    "cloud_api_key": "sk-test-cloud-key-123456", "cloud_model": "test/model",
    "toss_client_id": "reboot-client", "toss_client_secret": "reboot-secret-999",
    "kis_appkey": "reboot-appkey", "kis_appsecret": "reboot-appsecret",
})
safety.apply_risk_profile("aggressive")
safety.set_live_unlock(True, "TOSS")
# 체결 + 포지션(peak/stop) + 스냅샷 + 결정로그 + 리스크 상태
db.update_cash("PAPER", 60.0)
db.upsert_position("PAPER", "AAPL", 0.4, 100.0, 101.5)
db.update_position_peak("PAPER", "AAPL", 105.0)
db.update_position_stop("PAPER", "AAPL", 96.5)
db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.4, fee=0.02, pnl=0.0, reason="리부트 테스트",
             status="FILLED", order_id="R-1", amount_usd=40.0)
db.save_snapshot("2026-11-14", 100.6, 60.0, 40.6, 0.6, 0.6, "AAPL 0.4주", "리부트 테스트",
                 broker="PAPER")
db.add_decision_log("PAPER", "AAPL", "BUY", "EXECUTED", "리부트 테스트")
db.register_trade_result("PAPER", -1.0, limit=3)
db.log_order("PAPER", "MSFT", "BUY", 0.1, 300.0, "LIMIT", status="UNKNOWN",
             order_id=None, client_order_id="qb-lost-1", dry_run="N")
# .env 파일(복구 경로)과 stale 락 파일을 일부러 남긴다
with open(os.path.join(os.environ["QB_TMP"], ".env"), "w", encoding="utf-8") as f:
    f.write("NAVER_APP_PASSWORD=env-only-pass\n")
lock = db.daemon_lock_path()
with open(lock, "w", encoding="utf-8") as f:
    json.dump({"pid": 999999, "started": "2026-01-01 00:00:00", "host": "old"}, f)
os.utime(lock, (0, 0))

print(json.dumps({
    "theme": db.get_setting("ui_theme"),
    "profile": db.get_setting("risk_profile"),
    "risk": db.get_setting("v14_risk_per_trade_pct"),
    "unlock_toss": db.get_setting("live_unlock_TOSS"),
    "lock_exists": os.path.exists(lock),
}))
"""

_REBOOT_PHASE2 = r"""
import json, os, sys
sys.path.insert(0, os.environ["QB_ROOT"])
import database as db, engine, safety, live_status, bot_runner

db.ENV_FILE = os.path.join(os.environ["QB_TMP"], ".env")
db.seed_settings_from_env(force=True)
db.init_db()
summary = db.get_portfolio_summary("PAPER", 1337.0)
pos = db.get_positions(broker="PAPER", source="BOT")
risk = db.get_risk_state("PAPER")
orders = db.get_unresolved_orders("PAPER")
locked = bot_runner.acquire_lock()
lock_ok = bool(locked)
bot_runner.release_lock()
print(json.dumps({
    "theme": db.get_setting("ui_theme"),
    "profile": db.get_setting("risk_profile"),
    "risk_pct": engine.get_params()["v14_risk_per_trade_pct"],
    "heat": engine.get_params()["v14_heat_pct"],
    "vix": safety.get_limits()["vix_filter"],
    "daily_loss": safety.get_limits()["daily_loss_pct"],
    "unlock_toss": safety.is_live_unlocked("TOSS"),
    "unlock_kis": safety.is_live_unlocked("KIS"),
    "budget_krw": db.get_setting("bot_budget_krw"),
    "budget_cap": db.get_ledger("PAPER")["budget_cap_usd"],
    "universe": engine.get_universe(),
    "cloud_key": db.get_setting("cloud_api_key"),
    "toss_id": db.get_setting("toss_client_id"),
    "kis_key": db.get_setting("kis_appkey"),
    "env_seed": db.get_setting("naver_app_password"),
    "cash": summary["cash_usd"],
    "positions": [{"ticker": p["ticker"], "shares": p["shares"],
                    "peak": p["peak_price"], "stop": p["stop_price"]} for p in pos],
    "risk_state": {"losses": risk["consecutive_losses"], "paused": risk["paused"]},
    "snapshots": db.count_rows("daily_snapshots") + db.count_rows("broker_snapshots"),
    "decisions": db.count_rows("decision_logs"),
    "trades": db.count_rows("trades"),
    "unresolved": [(o["symbol"], o["status"]) for o in orders],
    "lock_acquired_after_reboot": lock_ok,
}))
"""


class TestColdRebootPersistence(BaseTest):
    def _run(self, code, tmp):
        env = dict(os.environ)
        env.update({"QB_ROOT": ROOT, "QB_TMP": tmp, "QUANTBOT_DB": db.DB_PATH,
                    "PYTHONPATH": ROOT})
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=env, timeout=180, cwd=ROOT)
        self.assertEqual(out.returncode, 0, f"서브프로세스 실패: {out.stderr[-2000:]}")
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_settings_and_ledger_survive_cold_restart(self):
        tmp = self._tmp.name
        phase1 = self._run(_REBOOT_PHASE1, tmp)
        self.assertEqual(phase1["theme"], "dark")
        self.assertEqual(phase1["profile"], "aggressive")
        self.assertTrue(phase1["lock_exists"])

        phase2 = self._run(_REBOOT_PHASE2, tmp)
        # 설정·테마·성향
        self.assertEqual(phase2["theme"], "dark")
        self.assertEqual(phase2["profile"], "aggressive")
        self.assertAlmostEqual(phase2["risk_pct"], 3.5, places=3)
        self.assertAlmostEqual(phase2["heat"], 7.5, places=3)
        self.assertEqual(phase2["vix"], "throttle")
        self.assertAlmostEqual(phase2["daily_loss"], 5.0, places=3)
        # 잠금은 브로커별로 유지되고 다른 브로커는 잠겨 있다
        self.assertTrue(phase2["unlock_toss"])
        self.assertFalse(phase2["unlock_kis"])
        # 예산·유니버스
        self.assertEqual(phase2["budget_krw"], "123000")
        self.assertAlmostEqual(phase2["budget_cap"], 90.0, places=2)
        self.assertEqual(phase2["universe"], ["SPY", "AAPL", "NVDA"])
        # API 키(DB)와 .env 복구 경로
        self.assertEqual(phase2["cloud_key"], "sk-test-cloud-key-123456")
        self.assertEqual(phase2["toss_id"], "reboot-client")
        self.assertEqual(phase2["kis_key"], "reboot-appkey")
        self.assertEqual(phase2["env_seed"], "env-only-pass")
        # 원장·포지션·리스크·로그
        self.assertAlmostEqual(phase2["cash"], 60.0, places=2)
        self.assertEqual(len(phase2["positions"]), 1)
        self.assertAlmostEqual(phase2["positions"][0]["shares"], 0.4, places=6)
        self.assertAlmostEqual(phase2["positions"][0]["peak"], 105.0, places=4)
        self.assertAlmostEqual(phase2["positions"][0]["stop"], 96.5, places=4)
        self.assertEqual(phase2["risk_state"]["losses"], 1)
        self.assertGreaterEqual(phase2["snapshots"], 1)
        self.assertGreaterEqual(phase2["decisions"], 1)
        self.assertGreaterEqual(phase2["trades"], 1)
        self.assertIn(["MSFT", "UNKNOWN"], phase2["unresolved"])
        # 재부팅 후에도 살아있는 PID 가 아니면 락을 인수해 데몬이 정상 기동한다
        self.assertTrue(phase2["lock_acquired_after_reboot"])


if __name__ == "__main__":
    unittest.main()
