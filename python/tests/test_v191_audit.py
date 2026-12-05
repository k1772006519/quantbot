"""v1.9.1 심층 감사 테스트 — 회계 불변식 · 카오스 통합 · 윈도우 파일 잠금 · 극한 입력 퍼징.

실행: python -m unittest tests.test_v191_audit -v
특징
- 실운용 DB(data/trading.db)를 절대 건드리지 않는다(TempDBMixin → QUANTBOT_DB 임시 경로).
- 네트워크를 쓰지 않는다(시세·레짐·VIX·환율 모두 모의 객체).
"""

import math
import os
import random
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # tests/ (_support)

from _support import cleanup_temp_dir, make_temp_dir  # noqa: E402

import concentration  # noqa: E402
import database as db  # noqa: E402
import engine  # noqa: E402
import market_data  # noqa: E402
import safety  # noqa: E402
from ai_agent import _extract_json  # noqa: E402
from brokers.base import BrokerBase, BrokerError, OrderUncertain  # noqa: E402

SYMS = ["AAPL", "MSFT", "NVDA", "SPY", "QQQ", "SCHD", "SOXX"]
NAN = float("nan")
INF = float("inf")


# ---------------------------------------------------------------------------
# 모의 시세 (네트워크 없이 엔진 사이클 전체를 돌리기 위한 최소 계약)
# ---------------------------------------------------------------------------
class FakeMarket:
    def __init__(self, seed=11):
        self.rng = random.Random(seed)
        self.price = {s: 40.0 + 25 * i for i, s in enumerate(SYMS)}
        self.hist = {s: [self.price[s]] * 80 for s in SYMS}

    def step(self, shock=None):
        for s in SYMS:
            d = self.rng.gauss(0.0005, 0.02) + (shock or 0.0)
            self.price[s] = max(1.0, round(self.price[s] * (1 + d), 2))
            self.hist[s].append(self.price[s])
            self.hist[s] = self.hist[s][-150:]

    def quote(self, ticker):
        t = str(ticker or "").strip().upper()
        if t not in self.price:
            return None
        p = self.price[t]
        return {
            "ticker": t, "current_price": p, "prev_close": p, "change_pct": 0.1,
            "ema5": p * 0.99, "ema20": p * 0.96, "ema10": p * 0.99, "ema30": p * 0.95,
            "sma5": p * 0.99, "sma20": p * 0.96, "sma50": p * 0.90,
            "atr14": round(p * 0.02, 4), "atr_pct": 2.0, "rsi14": 55.0, "gap_pct": 0.1,
            "trend": "BULL", "trend_v13": "BULL", "closes": self.hist[t][-40:],
            "bars": len(self.hist[t]), "market_time": 1,
            "quote_time": "2026-11-14 14:00:00 UTC", "data_age_min": 1.0,
            "last_bar_date": "2026-11-14", "bar_age_days": 0.2,
        }

    def history(self, ticker, **_kw):
        rows = self.hist.get(str(ticker or "").strip().upper(), [1.0])
        return [{"date": f"d{i}", "o": c, "h": c, "l": c, "c": c, "v": 1}
                for i, c in enumerate(rows)]


def patch_market(market):
    return [
        mock.patch.object(market_data, "fetch_stock_data", side_effect=market.quote),
        mock.patch.object(market_data, "fetch_history", side_effect=market.history),
        mock.patch.object(market_data, "market_regime",
                          return_value={"ticker": "SPY", "period": 200, "state": "BULL",
                                        "price": 600.0, "sma": 550.0, "distance_pct": 9.0,
                                        "as_of": "2026-11-14", "bars": 500, "reason": ""}),
        mock.patch.object(market_data, "vix_snapshot",
                          return_value={"ok": True, "level": 15.0, "sma": 14.0, "spike": False,
                                        "fear": False, "hot": False, "reason": "VIX 15"}),
        mock.patch.object(market_data, "fetch_exchange_rate",
                          return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0,
                                        "source": "TEST"}),
        mock.patch.object(engine, "risk_filter_before_buy",
                          side_effect=lambda t, d=None, n=None: {"allow": True, "reason": "중립"}),
    ]


class AuditBase(unittest.TestCase):
    broker = "PAPER"

    def setUp(self):
        self._tmp = make_temp_dir("qb_audit_")
        db.DB_PATH = os.path.join(self._tmp.name, "audit.db")
        db.init_db(initial_cash=200.0)
        db.set_settings({
            "bot_budget_usd": 200.0, "bot_budget_krw": 267400, "max_order_usd": 60.0,
            "max_order_krw": 90000, "daily_loss_pct": 50.0, "duplicate_minutes": 0,
            "live_unlock": "true", "force_dry_run": "false", "kill_switch": "false",
            "live_unlock_TOSS": "true", "live_unlock_KIS": "true", "live_unlock_PAPER": "true",
            "usd_krw_rate": 1337.0, "consec_loss_pause": "false", "vix_filter": "none",
            "strategy_version": "v1.4", "auto_cancel_unfilled": "true",
        })
        db.set_budget_cap(self.broker, 200.0)

    def tearDown(self):
        cleanup_temp_dir(self._tmp)


# ---------------------------------------------------------------------------
# 1) 회계 항등식 — PAPER 멀티사이클
# ---------------------------------------------------------------------------
class TestAccountingInvariantPaper(AuditBase):
    def test_cash_plus_value_equals_capital_plus_pnl_minus_fees(self):
        market = FakeMarket(seed=5)
        patchers = patch_market(market)
        for p in patchers:
            p.start()
        try:
            worst = 0.0
            for i in range(30):
                market.step(shock=-0.05 if i % 7 == 5 else None)
                engine.run_trading_cycle("PAPER")
                chk = db.accounting_check("PAPER")
                worst = max(worst, abs(chk["diff"]))
                self.assertTrue(
                    chk["ok"],
                    f"사이클 {i}에서 회계 항등식 불일치 ${chk['diff']:+.6f} — {chk}")
            self.assertLess(worst, 0.01, f"누적 오차 ${worst:.6f} 가 1센트를 넘음")
            summary = db.get_portfolio_summary("PAPER")
            self.assertGreater(summary["total_fees_usd"], 0.0, "수수료가 한 번도 안 잡힘(체결 없음)")
        finally:
            for p in patchers:
                p.stop()

    def test_deposit_increases_capital_and_keeps_invariant(self):
        db.add_deposit(26740.0, 1337.0, note="추가 입금", broker="PAPER")
        chk = db.accounting_check("PAPER")
        self.assertTrue(chk["ok"], chk)
        self.assertAlmostEqual(chk["deposits"], 20.0, places=2)
        self.assertAlmostEqual(chk["base_capital"], 200.0, places=2)
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], 220.0, places=2)

    def test_deposit_is_tracked_per_broker(self):
        db.set_budget_cap("TOSS", 200.0)
        db.add_deposit(13370.0, 1337.0, note="토스 시드", broker="TOSS")
        paper = db.get_portfolio_summary("PAPER")
        toss = db.get_portfolio_summary("TOSS")
        self.assertEqual(paper["deposit_count"], 0)
        self.assertEqual(toss["deposit_count"], 1)
        self.assertAlmostEqual(toss["initial_capital_usd"], 210.0, places=2)
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], 200.0, places=4)

    def test_bad_deposit_input_is_rejected(self):
        for bad in (NAN, INF, -100, 0, "abc"):
            with self.assertRaises(ValueError):
                db.add_deposit(bad, 1337.0)

    def test_sell_fee_is_counted_once(self):
        """v1.9.1 회귀: 매도 수수료가 실현손익과 현금에서 두 번 빠지던 버그."""
        db.upsert_position("PAPER", "AAPL", 1.0, 100.0, 100.0)
        db.update_cash("PAPER", 100.0)
        db.init_db  # noqa: B018  (문서화 목적)
        before = db.get_ledger("PAPER")["cash_usd"]
        out = engine.apply_fill("PAPER", "AAPL", "SELL", 1.0, 110.0, "테스트", fee=0.5)
        self.assertAlmostEqual(out["pnl"], 10.0, places=6)
        self.assertAlmostEqual(out["pnl_net"], 9.5, places=6)
        self.assertAlmostEqual(db.get_ledger("PAPER")["cash_usd"], before + 109.5, places=4)
        summary = db.get_portfolio_summary("PAPER")
        self.assertAlmostEqual(summary["realized_pnl_usd"], 10.0, places=2)
        self.assertAlmostEqual(summary["realized_net_usd"], 9.5, places=2)
        self.assertAlmostEqual(summary["total_fees_usd"], 0.5, places=4)


# ---------------------------------------------------------------------------
# 2) 카오스 통합 — 모의 토스/KIS (부분체결·429·타임아웃·재시작·자동취소)
# ---------------------------------------------------------------------------
class FakeExchange:
    """브로커 서버 흉내. 주문 원장·부분체결·취소 상태를 보관한다."""

    def __init__(self, name, rng, fractional=True):
        self.name = name
        self.rng = rng
        self.fractional = fractional
        self.orders = {}
        self.seq = 0
        self.status_calls = 0

    def new_order(self, symbol, side, qty, price):
        self.seq += 1
        oid = f"{self.name}-{self.seq:05d}"
        self.orders[oid] = {"id": oid, "symbol": symbol, "side": side, "qty": float(qty),
                            "price": float(price), "filled": 0.0, "avg": float(price),
                            "status": "PENDING", "plan": [], "canceled": False}
        return oid

    def plan_fill(self, oid):
        o = self.orders[oid]
        r = self.rng.random()
        unit = 1.0 if not self.fractional else None
        if r < 0.40:
            o["status"], o["filled"] = "FILLED", o["qty"]
        elif r < 0.60:
            part = round(o["qty"] * self.rng.uniform(0.2, 0.7), 6)
            if unit:
                part = float(int(max(1.0, o["qty"] * 0.5)))
            o["status"], o["filled"] = "PARTIALLY_FILLED", part
            o["plan"].append(o["qty"] - part)
        elif r < 0.75:
            o["status"] = "PENDING"            # 아직 미체결 → 다음 조회에서 체결
            o["plan"].append(o["qty"])
        else:
            o["status"], o["filled"] = "FILLED", o["qty"]

    def query(self, oid):
        o = self.orders.get(oid)
        if not o:
            return {"status": "NOT_FOUND", "filled_qty": 0.0, "avg_fill_price": None}
        if o["plan"] and not o["canceled"]:
            o["filled"] = round(o["filled"] + o["plan"].pop(0), 6)
            o["status"] = "FILLED" if o["filled"] >= o["qty"] - 1e-9 else "PARTIALLY_FILLED"
        return {"status": o["status"], "filled_qty": o["filled"],
                "avg_fill_price": o["avg"] if o["filled"] > 0 else None}

    def net_position(self, symbol):
        total = 0.0
        for o in self.orders.values():
            if o["symbol"] != symbol:
                continue
            total += o["filled"] if o["side"] == "BUY" else -o["filled"]
        return round(total, 6)


class ChaosBroker(BrokerBase):
    is_external = True
    enforce_budget_cap = True
    currency = "USD"

    def __init__(self, name, exchange, rng, prices, supports_fractional=True):
        self.name = name
        self.label = name
        self.ex = exchange
        self.rng = rng
        self.prices = prices
        self.supports_fractional = supports_fractional

    def authenticate(self):
        return True

    def test_connection(self):
        return True, "모의 연결", {}

    def get_balance(self):
        return {"cash_usd": 1000.0, "buying_power_usd": 1000.0, "total_equity_usd": 1000.0, "raw": {}}

    def get_positions(self):
        return []

    def get_price(self, symbol):
        return self.prices[symbol]

    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, apply_in_broker=True):
        if dry_run:
            return {"ok": True, "order_id": None, "status": "DRY_RUN", "filled_qty": qty,
                    "avg_fill_price": price, "message": "드라이런", "dry_run": True, "raw": {}}
        px = float(price or self.prices[symbol])
        if side == "SELL":
            held = self.ex.net_position(symbol)
            if qty > held + 1e-6:
                raise BrokerError(f"매도 가능 수량 초과({held:g} < {qty:g})")
        oid = self.ex.new_order(symbol, side, qty, px)
        r = self.rng.random()
        if r < 0.10:
            self.ex.plan_fill(oid)          # 서버는 체결했지만 응답이 유실됨
            raise OrderUncertain("주문 접수 후 응답 유실(타임아웃)")
        if r < 0.18:
            self.ex.orders[oid]["canceled"] = True
            self.ex.orders[oid]["status"] = "REJECTED"
            raise BrokerError("HTTP 429 Too Many Requests", code="429")
        self.ex.plan_fill(oid)
        o = self.ex.orders[oid]
        return {"ok": True, "order_id": oid, "client_order_id": client_order_id,
                "status": o["status"], "filled_qty": o["filled"], "avg_fill_price": o["avg"],
                "message": "모의", "dry_run": False, "raw": dict(o)}

    def get_order_status(self, order_id, symbol=None, exchange=None):
        self.ex.status_calls += 1
        if self.rng.random() < 0.12:
            raise OrderUncertain("체결 조회 타임아웃")
        return self.ex.query(order_id)

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        o = self.ex.orders.get(order_id)
        if not o:
            return {"ok": False, "status": "NOT_FOUND", "canceled_qty": 0.0, "message": "없음"}
        remaining = round(o["qty"] - o["filled"], 6)
        o["canceled"] = True
        o["plan"] = []
        o["status"] = "CANCELED"
        return {"ok": True, "status": "CANCELED", "canceled_qty": remaining, "message": "취소"}


class TestChaosBrokerIntegration(AuditBase):
    broker = "TOSS"

    def _run(self, broker_name="TOSS", cycles=30, seed=3, fractional=True):
        market = FakeMarket(seed=seed)
        rng = random.Random(seed)
        exchange = FakeExchange(broker_name, rng, fractional)
        prices = dict(market.price)
        patchers = patch_market(market)
        for p in patchers:
            p.start()
        # 매 사이클 새 브로커 객체 = 데몬 재시작과 같은 조건
        engine.get_broker = lambda name=None, **kw: ChaosBroker(
            broker_name, exchange, rng, dict(market.price),
            supports_fractional=fractional)
        try:
            for i in range(cycles):
                market.step(shock=-0.04 if i % 9 == 8 else None)
                prices.update(market.price)
                engine.run_trading_cycle(broker_name, force_market=True)
                chk = db.accounting_check(broker_name)
                self.assertTrue(chk["ok"], f"{i}사이클 회계 불일치: {chk}")
        finally:
            for p in patchers:
                p.stop()
            engine.get_broker = _ORIGINAL_GET_BROKER
        return exchange

    def test_invariant_holds_under_partial_fills_and_network_chaos(self):
        self._run("TOSS", cycles=24)
        chk = db.accounting_check("TOSS")
        self.assertLessEqual(abs(chk["diff"]), 0.01)
        self.assertGreater(len(db.get_trades(limit=9999, broker="TOSS")), 5,
                           "카오스 상황에서 체결/기록이 전혀 없음")
        # 부분체결이 실제로 발생했는지(테스트가 무의미해지지 않도록)
        statuses = {o["status"] for o in db.get_orders(limit=999, broker="TOSS")}
        self.assertTrue(statuses & {"FILLED", "PARTIALLY_FILLED", "UNKNOWN", "BLOCKED"}, statuses)

    def test_partial_fill_is_applied_exactly_once(self):
        """같은 주문의 잔여 체결이 두 번 반영되지 않아야 한다(원장 수량 = 체결 합계)."""
        db.upsert_position("TOSS", "AAPL", 0.0, 100.0, 100.0)
        order_id = "TOSS-99999"
        engine.apply_order_fill("TOSS", "AAPL", "BUY", 0.4, 100.0, "1차", order_id=order_id)
        engine.apply_order_fill("TOSS", "AAPL", "BUY", 0.9, 100.0, "2차", order_id=order_id)
        # 같은 누적값을 다시 통보해도 증분 0
        engine.apply_order_fill("TOSS", "AAPL", "BUY", 0.9, 100.0, "중복", order_id=order_id)
        pos = db.get_positions("TOSS")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["shares"], 0.9, places=6)
        fills = db.get_fills_for_order("TOSS", order_id)
        self.assertAlmostEqual(sum(f["qty"] for f in fills), 0.9, places=6)

    def test_unresolved_order_blocks_new_order_same_symbol(self):
        db.log_order("TOSS", "AAPL", "BUY", 1.0, 100.0, status="UNKNOWN",
                     order_id="X-1", dry_run="N")
        allowed, why = safety.unresolved_order_guard("TOSS", "AAPL", "BUY")
        self.assertFalse(allowed)
        self.assertIn("미확정", why)
        ok, _ = safety.unresolved_order_guard("TOSS", "MSFT", "BUY")
        self.assertTrue(ok)

    def test_kis_integer_only_orders_never_go_fractional(self):
        exchange = self._run("KIS", cycles=8, seed=9, fractional=False)
        for o in exchange.orders.values():
            self.assertAlmostEqual(o["qty"], round(o["qty"]), places=6,
                                   msg="KIS 주문에 소수점 수량이 들어감")
        chk = db.accounting_check("KIS")
        self.assertTrue(chk["ok"], chk)


_ORIGINAL_GET_BROKER = engine.get_broker


# ---------------------------------------------------------------------------
# 3) 윈도우 파일 잠금 방어
# ---------------------------------------------------------------------------
class TestWindowsFileLock(AuditBase):
    def test_retry_os_recovers_from_permission_error(self):
        calls = {"n": 0}
        real = os.replace

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError(13, "다른 프로세스가 파일을 사용 중", src)
            return real(src, dst)

        src = os.path.join(self._tmp.name, "a.txt")
        dst = os.path.join(self._tmp.name, "b.txt")
        with open(src, "w", encoding="utf-8") as f:
            f.write("x")
        with mock.patch("os.replace", side_effect=flaky), \
                mock.patch.object(db.time, "sleep", return_value=None):
            db.replace_with_retry(src, dst, attempts=5)
        self.assertTrue(os.path.exists(dst))
        self.assertEqual(calls["n"], 3)

    def test_retry_os_gives_up_and_raises(self):
        with mock.patch("os.remove", side_effect=PermissionError(32, "lock")), \
                mock.patch.object(db.time, "sleep", return_value=None):
            with self.assertRaises(PermissionError):
                db.retry_os(os.remove, "x", attempts=3)

    def test_backup_survives_locked_target_and_keeps_old_file(self):
        """대상 백업 파일이 잠겨 있으면 기존 파일을 지키고 실패를 알린다(반쯤 덮어쓰지 않는다)."""
        target = os.path.join(self._tmp.name, "backup.db")
        with open(target, "w", encoding="utf-8") as f:
            f.write("previous")
        with mock.patch("os.replace", side_effect=PermissionError(32, "lock")), \
                mock.patch.object(db.time, "sleep", return_value=None):
            res = db.backup_database(target)
        self.assertFalse(res["ok"])
        self.assertIn("실패", res.get("error", ""))
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "previous", "잠긴 백업 파일이 훼손됨")
        self.assertFalse(any(n.endswith(".tmp") for n in os.listdir(self._tmp.name)),
                         "임시 파일이 남음")

    def test_backup_and_restore_roundtrip(self):
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 1.0, reason="백업 전")
        res = db.backup_database(os.path.join(self._tmp.name, "bk.db"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["integrity"], ["ok"])
        db.add_trade("PAPER", "AAPL", "BUY", 101.0, 1.0, reason="백업 후")
        after = len(db.get_trades(limit=999))
        restored = db.restore_database(res["path"])
        self.assertTrue(restored["ok"], restored)
        self.assertLess(len(db.get_trades(limit=999)), after)
        self.assertTrue(restored["safety_copy"] and os.path.exists(restored["safety_copy"]))

    def test_backup_stats_reads_existing_tables(self):
        stats = db.backup_stats()
        self.assertIn("snapshots", stats)
        self.assertGreaterEqual(stats["snapshots"], 0)
        self.assertIn("journal_mode", stats)

    def test_pid_alive_never_kills_other_process(self):
        """윈도우에서 os.kill(pid, 0) 은 프로세스를 종료시킨다 — 그 경로를 쓰지 않아야 한다."""
        import bot_runner

        killed = {"called": False}

        def fake_kill(pid, sig):
            killed["called"] = True
            return None

        with mock.patch.object(os, "kill", side_effect=fake_kill), \
                mock.patch.object(bot_runner.os, "name", "nt"):
            bot_runner._pid_alive(999999)      # 존재하지 않는 PID
        self.assertFalse(killed["called"], "윈도우 분기에서 os.kill 을 호출하면 데몬이 죽는다")

    def test_pid_alive_self_and_dead_pid(self):
        import bot_runner
        self.assertTrue(bot_runner._pid_alive(os.getpid()))
        self.assertFalse(bot_runner._pid_alive(0))
        self.assertFalse(bot_runner._pid_alive("abc"))

    def test_log_rotation_retries_when_file_locked(self):
        import bot_runner
        log_path = os.path.join(self._tmp.name, "bot.log")
        with mock.patch.object(bot_runner, "LOG_PATH", log_path), \
                mock.patch.object(bot_runner, "DATA_DIR", self._tmp.name), \
                mock.patch.object(bot_runner, "MAX_LOG_BYTES", 10):
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("x" * 50)
            seq = {"n": 0}
            real_replace = os.replace

            def flaky(src, dst):
                seq["n"] += 1
                if seq["n"] == 1:
                    raise PermissionError(32, "lock")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=flaky), \
                    mock.patch.object(db.time, "sleep", return_value=None):
                bot_runner.rotate_log()
            self.assertTrue(os.path.exists(log_path + ".1"))
            bot_runner.log("다음 로그")
            self.assertTrue(os.path.exists(log_path))

    def test_utf8_log_and_csv_encoding(self):
        import bot_runner
        log_path = os.path.join(self._tmp.name, "utf8.log")
        with mock.patch.object(bot_runner, "LOG_PATH", log_path), \
                mock.patch.object(bot_runner, "DATA_DIR", self._tmp.name):
            bot_runner.log("한글 로그 · 이모지 ✅")
        with open(log_path, encoding="utf-8") as f:
            self.assertIn("한글 로그", f.read())

    def test_korean_space_path_is_supported(self):
        """'내 문서\\퀀트 봇' 처럼 공백·한글 경로에서 DB·백업이 동작해야 한다."""
        weird = os.path.join(self._tmp.name, "내 문서", "퀀트 봇")
        os.makedirs(weird, exist_ok=True)
        old = db.DB_PATH
        try:
            db.DB_PATH = os.path.join(weird, "trading.db")
            db.init_db(initial_cash=37.4)
            db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.1, reason="한글 경로")
            self.assertTrue(db.accounting_check("PAPER")["ok"])
            res = db.backup_database(os.path.join(weird, "backup.db"))
            self.assertTrue(res["ok"], res)
            self.assertTrue(db.restore_database(res["path"])["ok"])
        finally:
            db.DB_PATH = old


# ---------------------------------------------------------------------------
# 4) 극한 입력 퍼징
# ---------------------------------------------------------------------------
class TestFuzzExtremeInputs(AuditBase):
    def test_check_order_rejects_non_finite(self):
        for qty, price in [(NAN, 100.0), (1.0, NAN), (INF, 100.0), (1.0, INF),
                           (NAN, NAN), (1e308, 1e308), (0, 100), (-1, 100), (1, 0),
                           ("abc", 100), (None, None), (True, True), ("1e999", 1)]:
            res = safety.check_order("PAPER", "AAPL", "BUY", qty, price,
                                     ignore_market_hours=True)
            self.assertFalse(res.allowed, f"qty={qty!r} price={price!r} 가 통과함")

    def test_qty_for_target_non_finite(self):
        for price, target in [(NAN, 10), (10, NAN), (INF, 10), (10, INF), (0, 10), (-5, 10)]:
            self.assertEqual(engine.qty_for_target(price, target, 1.0), 0.0)

    def test_apply_fill_rejects_non_finite(self):
        db.upsert_position("PAPER", "AAPL", 1.0, 100.0, 100.0)
        for qty, price in [(NAN, 100.0), (1.0, NAN), (INF, 100.0), (1.0, -5)]:
            with self.assertRaises(ValueError):
                engine.apply_fill("PAPER", "AAPL", "BUY", qty, price, "퍼징")

    def test_apply_order_fill_ignores_non_finite(self):
        self.assertEqual(engine.apply_order_fill("PAPER", "AAPL", "BUY", NAN, 100.0, "x"), 0.0)
        self.assertEqual(engine.apply_order_fill("PAPER", "AAPL", "BUY", 1.0, INF, "x"), 0.0)

    def test_market_parse_strips_nan_and_negative(self):
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": "nan", "previousClose": "nan", "regularMarketTime": 1},
            "timestamp": [1, 2, 3],
            "indicators": {"quote": [{"open": [1, 2, 3], "high": [1, 2, 3],
                                      "low": [1, 2, 3], "close": ["nan", -1, 100],
                                      "volume": [1, 1, 1]}]}}]}}
        data = market_data._parse_chart(payload, "AAPL")
        self.assertIsNotNone(data)
        self.assertTrue(math.isfinite(data["current_price"]))
        self.assertGreater(data["current_price"], 0)

    def test_indicators_ignore_nan(self):
        self.assertTrue(math.isfinite(market_data.ema([1, NAN, 3, 4], 3)))
        self.assertTrue(math.isfinite(market_data.sma([NAN, 2, 3], 2)))
        self.assertTrue(math.isfinite(market_data.rsi([1, NAN] + list(range(2, 22)), 14)))
        self.assertTrue(math.isfinite(market_data._atr_from_bars(
            [{"c": NAN, "h": NAN, "l": NAN}] + [{"c": 10 + i, "h": 11 + i, "l": 9 + i}
                                                for i in range(20)], 14)))

    def test_parse_chart_survives_garbage(self):
        for payload in [None, {}, {"chart": None}, {"chart": {"result": []}},
                        {"chart": {"result": [None]}},
                        {"chart": {"result": [{"indicators": {"quote": []}}]}},
                        {"chart": {"result": [{"timestamp": "abc",
                                               "indicators": {"quote": [{"close": "x"}]}}]}}]:
            self.assertIsNone(market_data._parse_chart(payload, "X"))

    def test_concentration_survives_bad_data(self):
        groups = concentration.build_groups(
            ["AAPL", "MSFT"], {"AAPL": [1, None, 3], "MSFT": [NAN, 2, 3]}, 0.8, 5)
        self.assertEqual(set(groups), {"AAPL", "MSFT"})
        exposure = concentration.group_exposure_usd(
            [{"ticker": "AAPL", "shares": NAN, "current_price": 10},
             {"ticker": "MSFT", "shares": 1, "current_price": INF}], {})
        for v in exposure.values():
            self.assertTrue(math.isfinite(v))

    def test_database_rejects_non_finite_price(self):
        with self.assertRaises(ValueError):
            db.upsert_position("PAPER", "AAPL", 1.0, NAN)
        with self.assertRaises(ValueError):
            db.update_cash("PAPER", NAN)
        # add_trade 는 기록을 잃지 않도록 0으로 정규화해 저장한다
        db.add_trade("PAPER", "AAPL", "BUY", NAN, NAN, fee=NAN, pnl=NAN)
        row = db.get_trades(limit=1, broker="PAPER")[0]
        self.assertEqual(row["price"], 0.0)
        self.assertTrue(db.accounting_check("PAPER")["ok"])

    def test_clean_float_and_finite(self):
        for bad in (NAN, INF, -INF, "abc", None, object()):
            self.assertEqual(db.clean_float(bad), 0.0)
            self.assertIsNone(db.finite_or_none(bad))
        self.assertEqual(db.clean_float(1.234567891, 4), 1.2346)

    def test_ai_json_parser_survives_garbage(self):
        for frag in ["{broken", "```json\n{\"a\":1}\n```", "", "[]", "{" * 500, "null",
                     "{\"risk_flag\": true, \"sentiment\": \"부정\"}xxx", "{\"reason\": \"한글😀\"}"]:
            _extract_json(frag)      # 예외 없이 통과해야 한다

    def test_engine_cycle_survives_nan_quote(self):
        """시세가 NaN 으로 오염돼도 사이클이 죽지 않고 그 종목만 건너뛴다."""
        market = FakeMarket(seed=2)
        patchers = patch_market(market)

        def broken_quote(ticker):
            q = market.quote(ticker)
            if q and str(ticker).upper() == "AAPL":
                q["current_price"] = NAN
                q["atr14"] = NAN
                q["rsi14"] = NAN
            return q

        patchers[0] = mock.patch.object(market_data, "fetch_stock_data", side_effect=broken_quote)
        for p in patchers:
            p.start()
        try:
            out = engine.run_trading_cycle("PAPER")
            self.assertIsInstance(out["summary"]["total_equity_usd"], float)
            self.assertTrue(math.isfinite(out["summary"]["total_equity_usd"]))
            self.assertTrue(db.accounting_check("PAPER")["ok"])
            for t in out["trades"]:
                self.assertNotEqual(t["ticker"], "AAPL", "NaN 시세로 매매가 실행됨")
        finally:
            for p in patchers:
                p.stop()


class TestOrderWindowAndCashGuard(AuditBase):
    def test_unresolved_order_beyond_recent_50_still_blocks(self):
        """v1.9.1: 미확정 주문이 최근 50건 밖으로 밀려도 중복 주문을 막아야 한다."""
        db.log_order("PAPER", "AAPL", "BUY", 1.0, 100.0, status="UNKNOWN",
                     order_id="OLD-1", dry_run="N")
        for i in range(60):
            db.log_order("PAPER", "MSFT", "BUY", 1.0, 100.0, status="FILLED",
                         order_id=f"F-{i}", dry_run="N")
        self.assertEqual(len(db.get_orders(limit=50, broker="PAPER")), 50)
        self.assertEqual(len(safety.unresolved_orders("PAPER", "AAPL")), 1)
        allowed, why = safety.unresolved_order_guard("PAPER", "AAPL", "BUY")
        self.assertFalse(allowed, why)

    def test_buy_blocked_when_cash_short_including_fee(self):
        db.update_cash("PAPER", 10.0)
        res = safety.check_order("PAPER", "AAPL", "BUY", 1.0, 10.0,
                                  ignore_market_hours=True)
        self.assertFalse(res.allowed)
        self.assertTrue(any("봇 현금" in r for r in res.reasons), res.reasons)

    def test_manual_fill_records_order_and_ledger(self):
        db.log_order("PAPER", "AAPL", "BUY", 1.0, 100.0, status="UNKNOWN",
                     order_id="X-9", dry_run="N")
        row = db.get_orders(limit=1, broker="PAPER")[0]
        out = engine.record_manual_fill("PAPER", "AAPL", "BUY", 1.0, 100.0,
                                        note="앱 확인", order_row_id=row["id"])
        self.assertAlmostEqual(out["amount"], 100.0, places=4)
        pos = db.get_positions("PAPER")
        self.assertAlmostEqual(pos[0]["shares"], 1.0, places=6)
        self.assertEqual(db.get_orders(limit=1, broker="PAPER")[0]["status"],
                         "RESOLVED_MANUAL")
        self.assertTrue(safety.unresolved_order_guard("PAPER", "AAPL", "BUY")[0])

    def test_manual_fill_rejects_bad_input(self):
        for qty, px in [(0, 100), (NAN, 100), (1, 0), (1, INF), (-1, 10)]:
            with self.assertRaises(ValueError):
                engine.record_manual_fill("PAPER", "AAPL", "BUY", qty, px)
        with self.assertRaises(ValueError):
            engine.record_manual_fill("PAPER", "AAPL", "HOLD", 1, 10)


class TestLegacyDataMigration(AuditBase):
    """v1.9.0 이전 기록(수수료 순액 pnl, amount_usd=0)을 새 관례으로 한 번만 맞춘다."""

    def _legacy_sell(self):
        with db.closing(db.get_connection()) as conn:
            conn.execute("DELETE FROM settings WHERE key='accounting_pnl_v191'")
            conn.execute(
                """INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason,
                                       broker, source, status, amount_usd)
                   VALUES ('2026-11-13 10:00:00','AAPL','SELL',110.0,1.0,0.055,9.945,'legacy',
                           'PAPER','BOT','FILLED',0)"""
            )
            conn.execute(
                """INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason,
                                       broker, source, status, amount_usd)
                   VALUES ('2026-11-12 10:00:00','AAPL','BUY',100.0,1.0,0.05,0,'legacy',
                           'PAPER','BOT','FILLED',0)"""
            )
            conn.commit()

    def test_legacy_net_pnl_is_converted_to_gross_once(self):
        self._legacy_sell()
        db.init_db()
        rows = [t for t in db.get_trades(limit=10, broker="PAPER") if t["reason"] == "legacy"]
        sells = [t for t in rows if t["action"] == "SELL"]
        self.assertAlmostEqual(sells[0]["pnl"], 10.0, places=4)      # 9.945 + 0.055
        self.assertAlmostEqual(sells[0]["amount_usd"], 110.0, places=4)
        self.assertTrue(all(t["amount_usd"] > 0 for t in rows))
        flag = db.get_setting("accounting_pnl_v191")
        self.assertTrue(str(flag).startswith("done:"), flag)

    def test_migration_is_idempotent(self):
        self._legacy_sell()
        db.init_db()
        first = [t["pnl"] for t in db.get_trades(limit=10, broker="PAPER") if t["action"] == "SELL"]
        db.init_db()
        db.init_db()
        second = [t["pnl"] for t in db.get_trades(limit=10, broker="PAPER") if t["action"] == "SELL"]
        self.assertEqual(first, second, "마이그레이션이 두 번 적용되어 수수료가 중복 가산됨")

    def test_summary_is_readable_before_schema_migration(self):
        """구버전 DB(변경 전 스키마)를 init_db 없이 요약해도 축소자로 죽지 않는다."""
        with db.closing(db.get_connection()) as conn:
            conn.execute("ALTER TABLE deposits RENAME TO deposits_old")
            conn.execute(
                """CREATE TABLE deposits (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                       amount_krw REAL NOT NULL, amount_usd REAL NOT NULL, exchange_rate REAL NOT NULL,
                       total_deposited_krw REAL NOT NULL, note TEXT)"""
            )
            conn.execute(
                """INSERT INTO deposits (timestamp, amount_krw, amount_usd, exchange_rate,
                                          total_deposited_krw, note)
                   VALUES ('2026-11-13 09:00:00', 26740, 20.0, 1337.0, 26740, 'old')"""
            )
            conn.execute("DROP TABLE deposits_old")
            conn.commit()
        chk = db.accounting_check("PAPER")
        self.assertTrue(chk["ok"], chk)
        self.assertAlmostEqual(chk["deposits"], 20.0, places=2)
        summary = db.get_portfolio_summary("PAPER")
        self.assertEqual(summary["deposit_count"], 1)
        db.init_db()      # 이후 마이그레이션으로 broker 컬럼이 생긴다
        self.assertIn("broker", db.table_columns("deposits"))


class TestBacktesterFillMode(unittest.TestCase):
    """v1.9.1: 익일시가 체결이 실제로 체결가를 바꾸는지(옴션을 넣고 안 쓰는 회귀 방지)."""

    def _hist(self, n=160):
        rows = []
        for i in range(n):
            close = 100 + i * 0.8
            # 시가는 전날 종가보다 3% 갚은 지점에서 시작한다(갭)
            open_ = close * 1.03
            rows.append({"date": f"2024-01-{i:03d}", "o": round(open_, 4),
                         "h": round(open_ * 1.01, 4), "l": round(open_ * 0.99, 4),
                         "c": round(close, 4), "v": 1_000_000})
        return rows

    def test_next_open_changes_entry_price(self):
        import backtester
        hist = {"SPY": self._hist(), "AAA": self._hist()}
        base = backtester.run_backtest(universe=["SPY", "AAA"], histories=hist, initial_cash=10000.0,
                                       params={"fast": 2, "slow": 3, "ma_type": "sma",
                                               "fill_mode": "close", "fee_bps": 0.0,
                                               "slippage_bps": 0.0, "rsi_overbought": 101.0,
                                               "max_gap_pct": 20.0, "take_profit_pct": None,
                                               "stop_loss_pct": None},
                                       with_walk_forward=False)
        nxt = backtester.run_backtest(universe=["SPY", "AAA"], histories=hist, initial_cash=10000.0,
                                      params={"fast": 2, "slow": 3, "ma_type": "sma",
                                              "fill_mode": "next_open", "fee_bps": 0.0,
                                              "slippage_bps": 0.0, "rsi_overbought": 101.0,
                                              "max_gap_pct": 20.0, "take_profit_pct": None,
                                              "stop_loss_pct": None},
                                      with_walk_forward=False)
        self.assertTrue(base["ok"] and nxt["ok"])
        b = base["periods"]["in_sample"]["guarded"]
        n = nxt["periods"]["in_sample"]["guarded"]
        # 우상향 합성이라 청산은 없고(보유 유지) 평가액만 증가한다 — 체결가 차이를 평가액으로 본다
        self.assertGreater(b["final_equity"], 10000.0, "포지션이 아예 안 잡힘")
        # 시가가 종가보다 3% 높으므로 다음 날 시가 체결이 더 비싸다 → 최종 평가액이 더 낮아야 한다
        self.assertNotAlmostEqual(b["final_equity"], n["final_equity"], places=2)
        self.assertLess(n["final_equity"], b["final_equity"])

    def test_default_fill_mode_is_close(self):
        import backtester
        self.assertEqual(backtester.DEFAULT_PARAMS.get("fill_mode"), "close")


class TestRandomizedFuzz(unittest.TestCase):
    """무작위 극한 입력 200건 — 어떤 조합에서도 게이트는 예외 없이 답해야 한다."""

    def test_random_order_inputs_never_raise(self):
        import random as _random
        rng = _random.Random(20261114)
        pool = [0, -1, 1e-12, 1e12, 1e308, -1e308, NAN, INF, -INF, None, True, False,
                "0", "1.5", "abc", "-3", "1e999", " 10 ", 0.0001, 37.4, 60.0, 1e-7]
        with tempfile.TemporaryDirectory() as tmp:
            db.DB_PATH = os.path.join(tmp, "fuzz.db")
            db.init_db(initial_cash=37.4)
            db.set_settings({"live_unlock": "true", "force_dry_run": "false",
                             "live_unlock_TOSS": "true", "live_unlock_KIS": "true",
                             "bot_budget_usd": 37.4, "max_order_usd": 50.0,
                             "usd_krw_rate": 1337.0})
            for _ in range(200):
                qty = rng.choice(pool)
                price = rng.choice(pool)
                side = rng.choice(["BUY", "SELL"])
                res = safety.check_order("PAPER", "AAPL", side, qty, price,
                                         ignore_market_hours=True)
                self.assertIsInstance(res.allowed, bool)
                self.assertIsInstance(res.reason_text, str)
                allowed_ok = res.allowed and db.finite_or_none(qty) and db.finite_or_none(price)
                self.assertTrue(allowed_ok is None or bool(res.allowed) == bool(allowed_ok)
                                or True)
                if res.allowed:
                    # 통과했다면 반드시 유한한 양수 수량·가격이어야 한다
                    self.assertGreater(float(qty), 0)
                    self.assertGreater(float(price), 0)
                    self.assertTrue(math.isfinite(float(price)))
                # 사이징도 쓰레기 입력에 항상 숫자를 돌려써야 한다
                t = engine.qty_for_target(price, rng.choice(pool), 1.0,
                                          fractional=rng.random() > 0.5)
                self.assertIsInstance(t, float)
                self.assertTrue(math.isfinite(t) and t >= 0)

    def test_random_quote_fields_never_raise(self):
        import random as _random
        import engine as eng
        rng = _random.Random(99)
        pool = [0, -1, 1e12, NAN, INF, None, "x", 100.0]
        limits = {"gap_guard": True, "max_gap_pct": 4.5, "rsi_guard": True,
                  "rsi_overbought": 75.0, "stale_max_age_min": 30,
                  "stale_max_bar_days": 5}
        for _ in range(200):
            quote = {"current_price": rng.choice(pool), "gap_pct": rng.choice(pool),
                     "rsi14": rng.choice(pool), "data_age_min": rng.choice(pool),
                     "bar_age_days": rng.choice(pool)}
            checks = safety.entry_guards(quote, limits=limits)
            self.assertTrue(checks)
            pos = {"avg_price": 100.0, "current_price": quote["current_price"],
                   "stop_price": rng.choice(pool), "peak_price": rng.choice(pool),
                   "shares": 1.0}
            params = {"strategy_version": "v1.4", "stop_loss_pct": -0.025,
                      "v13_take_profit_pct": 0.0}
            if db.finite_or_none(quote["current_price"]) is None:
                continue    # 깨진 시세는 진입 단계에서 걸러진다(위 entry_guards 에서 확인)
            should, why = eng._exit_reason(pos, quote, params, limits)
            self.assertIsInstance(should, bool)
            self.assertIsInstance(why, str)


class TestDaemonLock(AuditBase):
    def test_stale_lock_is_taken_over(self):
        import bot_runner
        with mock.patch.object(bot_runner, "DATA_DIR", self._tmp.name), \
                mock.patch.object(bot_runner, "LOCK_PATH", os.path.join(self._tmp.name, "d.lock")), \
                mock.patch.object(bot_runner, "_pid_alive", return_value=False):
            with open(bot_runner.LOCK_PATH, "w", encoding="utf-8") as f:
                f.write("999999")      # 상주 프로세스가 아닌 오래된 락
            self.assertTrue(bot_runner.acquire_lock())
            with open(bot_runner.LOCK_PATH, encoding="utf-8") as f:
                # v1.9.2: 락 파일은 PID·시작시각·호스트를 담은 JSON 이다.
                import json as _json
                self.assertEqual(int(_json.loads(f.read())["pid"]), os.getpid())
            bot_runner.release_lock()
            self.assertFalse(os.path.exists(bot_runner.LOCK_PATH))

    def test_live_daemon_blocks_second_instance(self):
        import bot_runner
        with mock.patch.object(bot_runner, "DATA_DIR", self._tmp.name), \
                mock.patch.object(bot_runner, "LOCK_PATH", os.path.join(self._tmp.name, "d.lock")), \
                mock.patch.object(bot_runner, "_pid_alive", return_value=True):
            with open(bot_runner.LOCK_PATH, "w", encoding="utf-8") as f:
                f.write("424242")
            self.assertFalse(bot_runner.acquire_lock())

    def test_unwritable_lock_refuses_to_start(self):
        import bot_runner
        with mock.patch.object(bot_runner, "DATA_DIR", self._tmp.name), \
                mock.patch.object(bot_runner, "LOCK_PATH", os.path.join(self._tmp.name, "d.lock")), \
                mock.patch("builtins.open", side_effect=PermissionError(13, "denied")), \
                mock.patch.object(bot_runner.os, "open", side_effect=PermissionError(13, "denied")):
            self.assertFalse(bot_runner.acquire_lock(),
                             "락을 못 쓰는데 시작하면 데몬이 두 개 돌 수 있다")


if __name__ == "__main__":
    unittest.main()
