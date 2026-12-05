"""
v2.3 — ECC(everything-claude-code) 엔지니어링 규칙 기반 감사 보강 테스트
=====================================================================
ECC `rules/common/security.md`·`rules/common/testing.md`·`rules/common/code-review.md` 를
우리 봇에 적용해 감사한 결과, 아래 5가지가 실제 개선점으로 확인됐다.
이 파일은 **구현보다 먼저** 작성한 실패(RED) 테스트다.

1) 비밀값 마스킹 누락 (HIGH)
   v1.8 마스킹 가드는 decision_logs·ai_reflections·CSV에만 걸려 있었고,
   주문(orders.message)·체결(trades.reason)·안전장치 이벤트(safety_events.detail)는
   브로커 오류 원문을 **평문 그대로 저장**했다. 대시보드 '최근 주문' 표와
   주문 CSV 는 그 값을 그대로 보여 준다 → API 키·토큰이 DB·화면에 남는다.

2) SQL 식별자 검증 누락 (MEDIUM, bandit B608)
   `count_rows(table)` 는 테이블 이름을 화이트리스트 없이 f-string 으로 붙였다.
   `update_order` 는 허용 컬럼만 골라 쓰지만, 오타 난 필드는 **조용히 무시**해
   체결 반영이 소리 없이 사라질 수 있었다(fail-fast 위반).

3) 목록 조회 limit 무검증 (MEDIUM, code-review: unbounded queries)
   SQLite 는 `LIMIT -1` 을 '무제한'으로 해석한다. limit=-1·None·문자열이 들어오면
   전 테이블을 읽거나 TypeError 로 화면이 죽었다.

4) 대시보드 HTML 이스케이프 누락 (MEDIUM, security.md: XSS prevention)
   `st.markdown(..., unsafe_allow_html=True)` 로 그리는 AI 상태 카드에
   공급자·오류 문구(외부 문자열)를 그대로 넣어, 응답 본문에 HTML 이 있으면 그대로 렌더됐다.

5) 브로커 재시도 실패 시 원인 예외 유실 (LOW, coding-style: handle errors explicitly)
   toss `_request` 는 last_exc 를 만들어 두고도 최종 예외에 연결하지 않아
   (raise ... from) 통신 실패 원인과 HTTP 상태가 사라졌다.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest  # noqa: E402

import database as db     # noqa: E402
import security           # noqa: E402


STYLE_SECRET = "sk-live-ABCDEF0123456789"     # sk- 모양 → 패턴 기반 마스킹 대상
DB_SECRET = "supersecretvalue123"             # settings 저장값 → 값 기반 마스킹 대상


# ---------------------------------------------------------------------------
# 1) 비밀값 마스킹 — 저장 경로(orders / trades / safety_events)
# ---------------------------------------------------------------------------
class TestSecretsNeverReachLedger(BaseTest):
    def setUp(self):
        super().setUp()
        security.clear_cache()
        db.set_setting("toss_client_secret", DB_SECRET)
        security.clear_cache()

    def tearDown(self):
        security.clear_cache()
        super().tearDown()

    def _order(self, order_id):
        return [o for o in db.get_orders(200) if o["id"] == order_id][0]

    def test_log_order_masks_pattern_secret_in_message(self):
        oid = db.log_order("TOSS", "AAPL", "BUY", 1, 100.0,
                           message=f"HTTP 401 Authorization: Bearer {STYLE_SECRET}")
        msg = self._order(oid)["message"]
        self.assertNotIn(STYLE_SECRET, msg)
        self.assertIn("***", msg)

    def test_log_order_masks_stored_setting_secret(self):
        oid = db.log_order("TOSS", "AAPL", "BUY", 1, 100.0,
                           message=f"token={DB_SECRET} 거부됨")
        msg = self._order(oid)["message"]
        self.assertNotIn(DB_SECRET, msg)
        self.assertIn("거부됨", msg)          # 진단에 필요한 나머지 문구는 남는다

    def test_update_order_masks_secret_in_message(self):
        oid = db.log_order("TOSS", "AAPL", "BUY", 1, 100.0, message="sent")
        db.update_order(oid, message=f"retry 실패 client_secret={DB_SECRET}")
        msg = self._order(oid)["message"]
        self.assertNotIn(DB_SECRET, msg)

    def test_add_trade_masks_secret_in_reason(self):
        db.add_trade("TOSS", "AAPL", "BUY", 100.0, 1,
                     reason=f"주문 실패 key={STYLE_SECRET}")
        reason = db.get_trades(5)[0]["reason"]
        self.assertNotIn(STYLE_SECRET, reason)

    def test_add_trade_masks_secret_in_market_condition(self):
        db.add_trade("TOSS", "AAPL", "BUY", 100.0, 1, reason="ok",
                     market_condition=f"quote error {DB_SECRET}")
        row = db.get_trades(5)[0]
        self.assertNotIn(DB_SECRET, row["market_condition"])

    def test_log_safety_event_masks_secret_in_detail(self):
        db.log_safety_event("ERROR", "주문 차단", f"브로커 오류: {DB_SECRET}")
        detail = db.get_safety_events(5)[0]["detail"]
        self.assertNotIn(DB_SECRET, detail)

    def test_plain_message_is_preserved(self):
        text = "체결 완료 1주 @ $100.00 (수수료 $0.01)"
        oid = db.log_order("PAPER", "AAPL", "BUY", 1, 100.0, message=text)
        self.assertEqual(self._order(oid)["message"], text)


# ---------------------------------------------------------------------------
# 2) SQL 식별자 화이트리스트 (count_rows) / update_order 계약
# ---------------------------------------------------------------------------
class TestIdentifierWhitelist(BaseTest):
    def setUp(self):
        super().setUp()
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 1)
        db.log_order("PAPER", "AAPL", "BUY", 1, 100.0)

    def test_count_rows_known_table(self):
        self.assertEqual(db.count_rows("trades"), 1)
        self.assertEqual(db.count_rows("orders"), 1)

    def test_count_rows_is_case_insensitive(self):
        self.assertEqual(db.count_rows("ORDERS"), 1)

    def test_count_rows_rejects_injected_identifier(self):
        self.assertEqual(db.count_rows("orders; DROP TABLE trades"), 0)
        self.assertEqual(db.count_rows("orders WHERE 1=1 --"), 0)
        self.assertEqual(db.count_rows("trades"), 1)          # 테이블 그대로

    def test_count_rows_rejects_internal_and_invalid_names(self):
        self.assertEqual(db.count_rows("sqlite_master"), 0)
        self.assertEqual(db.count_rows("v1"), 0)
        self.assertEqual(db.count_rows(None), 0)
        self.assertEqual(db.count_rows(123), 0)


class TestUpdateOrderContract(BaseTest):
    def setUp(self):
        super().setUp()
        self.oid = db.log_order("PAPER", "AAPL", "BUY", 1, 100.0, status="SENT")

    def _row(self):
        return [o for o in db.get_orders(10) if o["id"] == self.oid][0]

    def test_updates_allowed_fields(self):
        db.update_order(self.oid, status="FILLED", filled_qty=0.6, avg_fill_price=100.5)
        row = self._row()
        self.assertEqual(row["status"], "FILLED")
        self.assertAlmostEqual(row["filled_qty"], 0.6, places=6)
        self.assertAlmostEqual(row["avg_fill_price"], 100.5, places=4)
        self.assertTrue(row["updated_at"])

    def test_values_are_parameterized(self):
        evil = "x'; DROP TABLE orders; --"
        db.update_order(self.oid, message=evil)
        self.assertEqual(self._row()["message"], evil)
        self.assertEqual(db.count_rows("orders"), 1)

    def test_unknown_field_fails_fast(self):
        with self.assertRaises(ValueError):
            db.update_order(self.oid, statuss="FILLED")

    def test_unknown_field_does_not_block_known_field(self):
        with self.assertRaises(ValueError):
            db.update_order(self.oid, message="m", filled_qtyy=1.0)
        # 알려진 필드만 반영되는 '부분 저장'은 하지 않는다(원자성)

    def test_empty_fields_is_noop(self):
        self.assertIsNone(db.update_order(self.oid))
        self.assertEqual(self._row()["status"], "SENT")


# ---------------------------------------------------------------------------
# 3) 목록 조회 limit 검증
# ---------------------------------------------------------------------------
class TestListLimitGuards(BaseTest):
    def test_clamp_limit_rules(self):
        self.assertEqual(db._clamp_limit(-1, 50), 50)
        self.assertEqual(db._clamp_limit(0, 50), 50)
        self.assertEqual(db._clamp_limit(None, 50), 50)
        self.assertEqual(db._clamp_limit("abc", 50), 50)
        self.assertEqual(db._clamp_limit(7, 50), 7)
        self.assertEqual(db._clamp_limit(10 ** 9, 50), db.MAX_LIST_LIMIT)

    def test_get_orders_negative_limit_is_not_unbounded(self):
        for i in range(60):
            db.log_order("PAPER", "AAPL", "BUY", 1, 100.0, message=f"m{i}")
        self.assertEqual(len(db.get_orders(-1)), 50)          # 기본값으로 대체
        self.assertEqual(len(db.get_orders(1000)), 60)

    def test_get_orders_invalid_limit_does_not_crash(self):
        db.log_order("PAPER", "AAPL", "BUY", 1, 100.0)
        self.assertEqual(len(db.get_orders(None)), 1)
        self.assertEqual(len(db.get_orders("abc")), 1)

    def test_get_trades_and_safety_events_clamped(self):
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 1)
        self.assertEqual(len(db.get_trades(-3)), 1)
        self.assertEqual(len(db.get_safety_events(-3)), 0)

    def test_get_decision_logs_clamped(self):
        db.add_decision_log("PAPER", "AAPL", "BUY", "SKIPPED", "테스트")
        self.assertEqual(len(db.get_decision_logs(-1)), 1)


# ---------------------------------------------------------------------------
# 4) HTML 이스케이프 (XSS 방지)
# ---------------------------------------------------------------------------
class TestHtmlEscape(unittest.TestCase):
    def test_escape_html_neutralizes_markup(self):
        self.assertEqual(security.escape_html('<img src=x onerror="alert(1)">'),
                         "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;")
        self.assertEqual(security.escape_html("A & B"), "A &amp; B")
        self.assertEqual(security.escape_html("'quoted'"), "&#x27;quoted&#x27;")

    def test_escape_html_handles_non_strings(self):
        self.assertEqual(security.escape_html(None), "")
        self.assertEqual(security.escape_html(37.4), "37.4")

    def test_escape_html_keeps_plain_text(self):
        self.assertEqual(security.escape_html("토스 · 정상"), "토스 · 정상")


class TestAiCardEscaping(unittest.TestCase):
    def test_card_escapes_untrusted_provider_text(self):
        import ui_html

        html = ui_html.ai_card_html({
            "active_model": "<script>alert(1)</script>",
            "provider": "OpenRouter<img src=x onerror=alert(2)>",
            "latency": "0.4초",
            "status": "<b>정상</b>",
            "remaining_quota": "무료 · 한도 없음",
        })
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("0.4초", html)

    def test_card_keeps_layout_markup(self):
        import ui_html

        html = ui_html.ai_card_html({"active_model": "gpt", "provider": "openai",
                                     "latency": "1초", "status": "정상",
                                     "remaining_quota": "무료"})
        self.assertIn('class="card"', html)
        self.assertIn("gpt", html)


# ---------------------------------------------------------------------------
# 5) 브로커 재시도 — 원인 예외·HTTP 상태 보존
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text if text is not None else str(self._payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


class TestTossRetryContext(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec",
                         "toss_account_seq": "1", "bot_budget_usd": 37.40})
        db.set_budget_cap("TOSS", 37.40)
        db.ensure_ledger("TOSS", 37.40)
        from brokers.toss_broker import TossBroker
        self.broker = TossBroker()

    def _patch(self, outcome):
        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            if url.endswith("/oauth2/token"):
                return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})
            return outcome(method, url, params, json)

        def fake_post(url, data=None, headers=None, timeout=None):
            return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})

        return mock.patch.multiple(
            "brokers.toss_broker.requests",
            request=mock.Mock(side_effect=fake_request),
            post=mock.Mock(side_effect=fake_post),
            RequestException=__import__("requests").RequestException,
            ConnectionError=__import__("requests").ConnectionError,
        )

    def test_connection_error_is_chained_as_cause(self):
        import requests
        from brokers.base import BrokerError

        def outcome(method, url, params, body):
            raise requests.ConnectionError("network down")

        with self._patch(outcome), mock.patch("brokers.toss_broker.time.sleep"):
            with self.assertRaises(BrokerError) as ctx:
                self.broker.get_price("AAPL")
        self.assertIn("통신 실패", ctx.exception.message)
        self.assertIsInstance(ctx.exception.__cause__, requests.RequestException)

    def test_server_error_keeps_http_status_for_mutating_call(self):
        from brokers.base import OrderUncertain

        def outcome(method, url, params, body):
            return FakeResponse(503, {"error": {"code": "E503", "message": "unavailable"}},
                                text="unavailable")

        with self._patch(outcome), mock.patch("brokers.toss_broker.time.sleep"):
            with self.assertRaises(OrderUncertain) as ctx:
                self.broker._request("POST", "/api/v1/orders", json_body={"x": 1},
                                     mutating=True, retry=1)
        self.assertEqual((ctx.exception.raw or {}).get("http_status"), 503)


if __name__ == "__main__":
    unittest.main()
