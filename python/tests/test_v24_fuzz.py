"""
v2.4 Round 2-2 — 무작위 퍼징(property-based) · 데몬 1회 점검 · DCA/보고서 경계값
==========================================================================

시드 고정 난수로 수십 회의 '사이클 + 주문 대조'를 돌려 **불변식**을 검사한다.
- 회계 항등식(현금+평가액 = 초기자본+입금+실현+미실현−수수료)이 1센트 안에서 유지된다
- 현금·보유가 음수가 되지 않는다
- 봇 원장(source=BOT)과 사용자 수동 보유(source=MANUAL)가 섞이지 않는다
- 부분체결·결과불명·거절이 섞여도 예외로 사이클이 죽지 않는다
"""

import os
import random
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, full_quote, regime_info  # noqa: E402

import database as db  # noqa: E402
import dca_metrics  # noqa: E402
import engine  # noqa: E402
import live_status  # noqa: E402
import market_data  # noqa: E402
import report  # noqa: E402
from brokers.base import BrokerError  # noqa: E402


class PaperLikeBroker:
    """모의 브로커 — 지정가 즉시 체결, 소수점 지원, 외부 주문 아님."""

    name = "PAPER"
    label = "퍼징 모의"
    currency = "USD"
    supports_fractional = True
    is_external = False
    enforce_budget_cap = False

    def __init__(self, price=100.0):
        self.price = price
        self.reject = False

    def get_price(self, symbol):
        if self.price is None:
            raise BrokerError("시세 없음")
        return self.price

    def get_positions(self):
        return []

    def get_balance(self):
        return {"cash_usd": 0.0, "buying_power_usd": 0.0, "raw": {}}

    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, apply_in_broker=True):
        if dry_run:
            return {"ok": True, "order_id": None, "status": "DRY_RUN", "filled_qty": 0.0,
                    "avg_fill_price": None, "message": "드라이런", "dry_run": True, "raw": {}}
        if self.reject:
            raise BrokerError("잔고 부족")
        px = float(price or self.price)
        return {"ok": True, "order_id": f"P-{random.randint(1000, 9999)}", "status": "FILLED",
                "filled_qty": float(qty), "avg_fill_price": px, "message": "체결",
                "dry_run": False, "raw": {}}

    def get_order_status(self, order_id, symbol=None, exchange=None):
        raise AssertionError("내부 모의 브로커는 체결조회를 하지 않는다")


class TestCycleFuzz(BaseTest):
    """무작위 시세·주문 결과로 사이클을 반복해 불변식을 검사한다."""

    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "PAPER", "strategy_version": "v2.0",
                         "fractional_trading": "true", "duplicate_minutes": 0,
                         "live_unlock_PAPER": "true", "reentry_cooldown_min": 0,
                         "consec_loss_pause": "false"})
        # 회계 항등식은 (초기자본 + 입금) 을 기준으로 검사한다 — PAPER 현금을 초기자본과 맞춘다.
        db.update_cash("PAPER", db.get_portfolio_summary("PAPER")["initial_capital_usd"])
        db.set_budget_cap("PAPER", 37.40)

    def _quotes(self, rng, tickers):
        out = {}
        for t in tickers:
            roll = rng.random()
            if roll < 0.15:
                out[t] = None                                   # 수집 실패
            elif roll < 0.25:
                q = full_quote(t, price=100.0)
                q.update({"current_price": 0.0, "atr14": 0.0, "atr_pct": 0.0,
                          "ema10": 0.0, "ema30": 0.0, "sma50": 0.0})
                out[t] = q                                      # 0원 시세
            elif roll < 0.3:
                q = full_quote(t, price=100.0)
                q.update({"current_price": float("nan"), "atr14": float("nan"),
                          "rsi14": float("nan"), "gap_pct": float("nan")})
                out[t] = q                                      # NaN
            else:
                out[t] = full_quote(t, price=round(rng.uniform(20, 200), 2),
                                    trend=rng.choice(["BULL", "BEAR"]), rsi=rng.uniform(30, 90))
        return out

    def test_random_cycles_keep_invariants(self):
        rng = random.Random(20261116)
        tickers = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]
        broker = PaperLikeBroker()
        for i in range(25):
            broker.price = round(rng.uniform(20, 200), 2) if rng.random() > 0.1 else None
            broker.reject = rng.random() < 0.1
            quotes = self._quotes(rng, tickers)
            now = datetime(2026, 11, 16, 12, 0)
            with mock.patch.object(engine, "get_broker", return_value=broker), \
                    mock.patch.object(market_data, "fetch_stock_data",
                                      side_effect=lambda t, **k: quotes.get(t)), \
                    mock.patch.object(engine, "get_universe", return_value=tickers), \
                    mock.patch.object(engine, "get_regime", return_value=regime_info()), \
                    mock.patch.object(engine, "get_vix_state",
                                      return_value={"mode": "none", "hot": False}), \
                    mock.patch.object(engine, "risk_filter_before_buy",
                                      return_value={"allow": True, "reason": "호재"}):
                result = engine.run_trading_cycle("PAPER", now=now)
            self.assertIsInstance(result, dict)
            check = db.accounting_check("PAPER")
            self.assertTrue(check["ok"], f"{i}회차 회계 불일치: {check}")
            ledger = db.get_ledger("PAPER")
            self.assertGreaterEqual(float(ledger["cash_usd"]), -1e-6,
                                    f"{i}회차 현금 음수: {ledger['cash_usd']}")
            for p in db.get_positions("PAPER"):
                self.assertGreater(p["shares"], 0)
                self.assertGreater(p["avg_price"], 0)
                self.assertTrue(all(map(lambda v: v == v, (p["shares"], p["avg_price"]))),
                                f"NaN 보유: {p}")
            summary = db.get_portfolio_summary("PAPER")
            self.assertLess(abs(summary["total_equity_usd"]), 1e6)
            self.assertGreaterEqual(summary["total_equity_usd"], -1e-6)

    def test_random_reconcile_keeps_ledger_consistent(self):
        rng = random.Random(7)
        db.set_settings({"broker_mode": "TOSS", "live_unlock_TOSS": "true",
                         "auto_cancel_unfilled": "false"})
        db.set_budget_cap("TOSS", 100.0)
        db.update_cash("TOSS", 100.0)

        class StatusBroker:
            is_external = True
            supports_fractional = True
            name = "TOSS"
            label = "가짜"
            currency = "USD"
            enforce_budget_cap = True

            def __init__(self):
                self.status = {}

            def get_order_status(self, order_id, symbol=None, exchange=None):
                return self.status.get(order_id, {"status": "PENDING", "filled_qty": 0.0,
                                                  "avg_fill_price": None})

            def cancel_order(self, *a, **k):
                return {"ok": True, "status": "CANCELED", "canceled_qty": 0.0, "message": "취소"}

        broker = StatusBroker()
        # 사이클마다 새 주문 1건 + 상태 무작위
        for i in range(20):
            oid = f"O-{i}"
            # 현금(100달러) 안에서만 주문을 만든다 — 실제 게이트가 허용하는 범위와 같게.
            db.log_order("TOSS", "AAPL", "BUY", 0.05, 100.0, "LIMIT", status="SENT",
                         order_id=oid, client_order_id=f"qb-{i}", dry_run="N")
            fills = rng.choice([0.0, 0.01, 0.025, 0.05])
            status = {0.0: "PENDING", 0.05: "FILLED"}.get(fills, "PARTIALLY_FILLED")
            broker.status[oid] = {"status": status, "filled_qty": fills,
                                  "avg_fill_price": 100.0 if fills else None}
            with mock.patch.object(engine, "get_broker", return_value=broker):
                engine.reconcile_orders("TOSS")
            check = db.accounting_check("TOSS")
            self.assertTrue(check["ok"], f"{i}회차 대조 후 회계 불일치: {check}")
            self.assertGreaterEqual(db.get_ledger("TOSS")["cash_usd"], -1e-6)
        # 반복 대조는 더 이상 아무것도 바꾸지 않아야 한다(멱등)
        before = list(db.get_positions("TOSS"))
        with mock.patch.object(engine, "get_broker", return_value=broker):
            engine.reconcile_orders("TOSS")
        after = list(db.get_positions("TOSS"))
        self.assertEqual([(p["ticker"], p["shares"]) for p in before],
                         [(p["ticker"], p["shares"]) for p in after])


class TestDaemonOnce(BaseTest):
    def setUp(self):
        super().setUp()
        import bot_runner
        self.br = bot_runner
        self.tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = (bot_runner.DATA_DIR, bot_runner.LOG_PATH, bot_runner.LOCK_PATH,
                     bot_runner.MIRROR_LOG_PATH)
        bot_runner.DATA_DIR = self.tmp.name
        bot_runner.LOG_PATH = os.path.join(self.tmp.name, "bot_runner.log")
        bot_runner.LOCK_PATH = os.path.join(self.tmp.name, "bot_runner.lock")
        bot_runner.MIRROR_LOG_PATH = os.path.join(self.tmp.name, "logs", "bot_runner.log")
        self.addCleanup(self._restore)

    def _restore(self):
        (self.br.DATA_DIR, self.br.LOG_PATH, self.br.LOCK_PATH,
         self.br.MIRROR_LOG_PATH) = self._old

    def test_kill_switch_skips_cycle(self):
        db.set_setting("kill_switch", "true")
        with mock.patch.object(engine, "run_trading_cycle") as cycle:
            self.assertIsNone(self.br.run_once("PAPER"))
        cycle.assert_not_called()
        self.assertIn("킬스위치", open(self.br.LOG_PATH, encoding="utf-8").read())

    def test_market_closed_skips_external_broker(self):
        db.set_settings({"force_dry_run": "false", "kill_switch": "false",
                         "live_unlock_TOSS": "true"})
        with mock.patch.object(engine, "run_trading_cycle") as cycle, \
                mock.patch.object(self.br, "market_status_text",
                                  return_value={"is_open": False, "state": "정규장 마감",
                                                "holiday": None, "dst": "표준시(EST)",
                                                "kst_window": "23:30~06:00"}):
            self.assertIsNone(self.br.run_once("TOSS"))
        cycle.assert_not_called()

    def test_cycle_exception_is_logged_and_raised(self):
        db.set_setting("kill_switch", "false")
        with mock.patch.object(engine, "run_trading_cycle", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.br.run_once("PAPER")
        self.assertIn("boom", open(self.br.LOG_PATH, encoding="utf-8").read())

    def test_live_status_is_written_on_skip(self):
        db.set_setting("kill_switch", "true")
        self.br.run_once("PAPER")
        status = live_status.read()
        self.assertEqual(status["state"], "sleeping")
        self.assertIn("킬스위치", status["current_step"] or status["last_summary"])


class TestDcaAndReportEdges(BaseTest):
    def test_dca_without_deposits(self):
        result = dca_metrics.from_db("PAPER")
        self.assertEqual(result["deposit_count"], 0)
        self.assertGreater(result["seed_usd"], 0.0)     # 원장 초기자본을 원금으로 포함
        self.assertAlmostEqual(result["roi_pct"], 0.0, places=6)
        self.assertTrue(result["warnings"])
        self.assertIsInstance(result["weekly"], dict)

    def test_dca_with_seed_only_and_zero_equity(self):
        db.update_cash("PAPER", 0.0)
        result = dca_metrics.from_db("PAPER", current_equity_usd=0.0)
        self.assertTrue(all(v == v for v in (result["principal_usd"], result["net_profit_usd"],
                                             result["total_assets_usd"])))
        self.assertFalse(any("nan" in str(w).lower() for w in result["warnings"]))

    def test_dca_negative_deposit_is_kept_as_withdrawal(self):
        # 출금(음수) 행은 구버전/수기 이력에 있을 수 있다 — 계산이 깨지지 않아야 한다.
        rows = [
            {"timestamp": "2026-11-14 09:00:00", "amount_krw": 50000, "amount_usd": 0,
             "exchange_rate": 1337.0, "note": "시드"},
            {"timestamp": "2026-11-15 09:00:00", "amount_krw": -20000, "amount_usd": 0,
             "exchange_rate": 1337.0, "note": "출금"},
        ]
        flows = dca_metrics.normalize_flows(rows, rate=1337.0)
        self.assertEqual(len(flows), 2)
        self.assertAlmostEqual(sum(f["amount_usd"] for f in flows), 30000 / 1337.0, places=4)

    def test_report_on_empty_db(self):
        text = report.generate_daily_report("PAPER")
        self.assertIn("총 자산", text)
        self.assertIn("회계 대조", text)
        self.assertNotIn("nan", text.lower())
        self.assertNotIn("None", text)

    def test_report_with_corrupt_positions(self):
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO positions (ticker, broker, source, shares, avg_price, current_price,
                                          unrealized_pnl, peak_price, stop_price, updated_at)
                   VALUES ('ZZZ','PAPER','BOT', 1e-12, 100.0, 100.0, 0.0, 100.0, 0.0, '2026-11-16')""")
            conn.commit()
        text = report.generate_daily_report("PAPER")
        self.assertIsInstance(text, str)
        self.assertTrue(db.accounting_check("PAPER")["ok"])


if __name__ == "__main__":
    unittest.main()
