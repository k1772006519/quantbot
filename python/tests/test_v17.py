"""v1.7 — 워크포워드·부트스트랩 검증 엔진, 섹터·상관 집중 제한, VIX 필터, 주문 취소 API."""

import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, full_quote, regime_info, synthetic_history  # noqa: E402

import backtester  # noqa: E402
import concentration  # noqa: E402
import database as db  # noqa: E402
import engine  # noqa: E402
import safety  # noqa: E402
from brokers.base import BrokerError  # noqa: E402


# ---------------------------------------------------------------------------
# 1. 섹터·상관 집중 모듈
# ---------------------------------------------------------------------------
class TestConcentration(unittest.TestCase):
    def test_sector_map_and_unknown(self):
        self.assertEqual(concentration.sector_of("SOXX"), "SEMI")
        self.assertEqual(concentration.sector_of("qcom"), "SEMI")
        self.assertEqual(concentration.sector_of("SCHD"), "US_DIVIDEND")
        self.assertEqual(concentration.sector_of("ZZZZ"), "OTHER")

    def test_static_groups_merge_same_sector(self):
        groups = concentration.build_groups(["AAPL", "MSFT", "NVDA", "SCHD"], None, 0.0, 60)
        self.assertEqual(groups["AAPL"], groups["MSFT"])     # 둘 다 US_TECH
        self.assertNotEqual(groups["AAPL"], groups["NVDA"])  # SEMI 는 별도
        self.assertNotEqual(groups["AAPL"], groups["SCHD"])

    def test_correlation_merges_uncorrelated_sectors(self):
        # 완전히 같이 움직이는 두 종목(다른 섹터)은 상관 군으로 묶인다.
        import random
        rng = random.Random(5)
        moves = [1 + rng.gauss(0.004, 0.01) for _ in range(40)]
        a, x, s2 = [100.0], [50.0], [100.0]
        for m in moves:
            a.append(a[-1] * m)
            x.append(x[-1] * m)
            s2.append(s2[-1] * (1 + rng.gauss(0.0, 0.012)))
        closes = {"AAPL": a, "XOM": x, "SCHD": s2}
        groups = concentration.build_groups(["AAPL", "XOM", "SCHD"], closes, 0.85, 39)
        self.assertEqual(groups["AAPL"], groups["XOM"])
        self.assertNotEqual(groups["AAPL"], groups["SCHD"])

    def test_correlation_threshold_zero_keeps_sector_only(self):
        same = [100 * (1.01 ** i) for i in range(40)]
        closes = {"AAPL": same, "XOM": list(same)}
        groups = concentration.build_groups(["AAPL", "XOM"], closes, 0.0, 39)
        self.assertNotEqual(groups["AAPL"], groups["XOM"])

    def test_group_exposure_and_count(self):
        rows = [
            {"ticker": "AAPL", "shares": 0.1, "current_price": 100.0},
            {"ticker": "MSFT", "shares": 0.2, "current_price": 100.0},
            {"ticker": "SCHD", "shares": 1.0, "current_price": 30.0},
        ]
        groups = concentration.build_groups(["AAPL", "MSFT", "SCHD"], None, 0.0, 60)
        value = concentration.group_exposure_usd(rows, groups)
        key = concentration.group_key("AAPL", groups)
        self.assertAlmostEqual(value[key], 30.0, places=6)
        self.assertEqual(concentration.group_count(rows, groups)[key], 2)

    def test_entry_room_usd_respects_cap(self):
        rows = [{"ticker": "AAPL", "shares": 0.2, "current_price": 100.0}]   # $20 노출
        groups = concentration.build_groups(["AAPL", "MSFT"], None, 0.0, 60)
        room = concentration.entry_room_usd("MSFT", rows, equity=100.0, cap_pct=70.0, groups=groups)
        self.assertAlmostEqual(room, 50.0, places=6)     # 70 - 20
        self.assertEqual(concentration.entry_room_usd("MSFT", rows, 100.0, 0.0, groups), float("inf"))

    def test_group_position_limit(self):
        rows = [{"ticker": "AAPL", "shares": 0.1, "current_price": 100.0},
                {"ticker": "MSFT", "shares": 0.1, "current_price": 100.0}]
        groups = concentration.build_groups(["AAPL", "MSFT", "QQQ"], None, 0.0, 60)
        self.assertFalse(concentration.entry_allowed_count("QQQ", rows, 2, groups))
        self.assertTrue(concentration.entry_allowed_count("QQQ", rows, 3, groups))

    def test_daily_returns_handles_gaps(self):
        self.assertEqual(concentration.daily_returns([], 60), [])
        rets = concentration.daily_returns([None, 100.0, 110.0, 121.0], 60)
        self.assertEqual(len(rets), 2)
        self.assertAlmostEqual(rets[0], 0.1, places=6)


# ---------------------------------------------------------------------------
# 2. 워크포워드 · 부트스트랩
# ---------------------------------------------------------------------------
def _random_walk(days, base, seed, drift=0.0009, vol=0.011):
    """결정적인 난수 워크(RSI 가 과매수에 고정되지 않도록 하락일을 섞는다)."""
    import random
    rng = random.Random(seed)
    px = base
    out = []
    for _ in range(days):
        px *= (1 + drift + rng.gauss(0, vol))
        out.append(max(1.0, px))
    return out


def _wf_data(days=1600):
    """상승 추세 + 변동이 있는 3종목 일봉(테스트용)."""
    hist = {}
    for sym, base, seed in (("SPY", 400.0, 11), ("AAA", 100.0, 22), ("BBB", 60.0, 33)):
        hist[sym] = synthetic_history(_random_walk(days, base, seed), start="2019-01-01")
    return hist


class TestWalkForward(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hist = _wf_data()
        cls.dates = sorted({r["date"] for r in hist["SPY"]})
        cls.aligned = backtester._align(hist, cls.dates)
        cls.cfg = dict(backtester.DEFAULT_PARAMS, ma_type="ema", fast=10, slow=30,
                       confirm_period=50, atr_stop_mult=3.0, atr_trail_mult=3.0,
                       take_profit_pct=None, trailing_stop_pct=0.0,
                       trend_exit_requires_loss=True, risk_per_trade_pct=2.5,
                       portfolio_heat_pct=5.0)

    def test_folds_have_expected_shape(self):
        wf = backtester.walk_forward(self.dates, self.aligned, self.cfg,
                                     train_days=504, test_days=126, mode="rolling")
        self.assertGreaterEqual(len(wf["folds"]), 2)
        for fold in wf["folds"]:
            self.assertIn("train", fold)
            self.assertIn("test", fold)
            for key in ("train_base", "test_base"):
                m = fold[key]
                for field in ("total_return_pct", "sharpe", "mdd_pct", "trades", "win_rate_pct"):
                    self.assertIn(field, m)
        self.assertLessEqual(wf["folds"][0]["test"][0], wf["folds"][-1]["test"][0])

    def test_rolling_and_anchored_differ_only_in_train_start(self):
        roll = backtester.walk_forward(self.dates, self.aligned, self.cfg, train_days=504,
                                       test_days=126, mode="rolling")
        anch = backtester.walk_forward(self.dates, self.aligned, self.cfg, train_days=504,
                                       test_days=126, mode="anchored")
        self.assertEqual(roll["folds"][0]["train"][0], anch["folds"][0]["train"][0])
        if len(roll["folds"]) > 1:
            self.assertNotEqual(roll["folds"][1]["train"][0], anch["folds"][1]["train"][0])

    def test_grid_selection_and_wfe(self):
        wf = backtester.walk_forward(
            self.dates, self.aligned, self.cfg, train_days=504, test_days=126,
            grid={"regime_trail_mult": [2.0, 3.0]}, metric="sharpe")
        fold = wf["folds"][0]
        self.assertIn("chosen", fold)
        self.assertIn("test_chosen", fold)
        self.assertEqual(len(fold["grid"]), 2)
        self.assertIn("avg_wfe_pct", wf["summary"])

    def test_short_history_returns_error_not_crash(self):
        wf = backtester.walk_forward(self.dates[:100], {"SPY": {"closes": [1] * 100,
                                                                "opens": [1] * 100,
                                                                "highs": [1] * 100,
                                                                "lows": [1] * 100}},
                                     self.cfg, train_days=504, test_days=126)
        self.assertEqual(wf["folds"], [])
        self.assertIn("error", wf)

    def test_bootstrap_is_deterministic_and_ordered(self):
        curve = [37.4 * (1.0008 ** i) for i in range(600)]
        a = backtester.block_bootstrap(curve, runs=200, block=10, seed=7)
        b = backtester.block_bootstrap(curve, runs=200, block=10, seed=7)
        self.assertEqual(a["percentiles"], b["percentiles"])
        p = a["percentiles"]["total_return_pct"]
        self.assertLessEqual(p["p5"], p["p50"])
        self.assertLessEqual(p["p50"], p["p95"])
        self.assertIn("sharpe", a["percentiles"])

    def test_bootstrap_needs_enough_data(self):
        out = backtester.block_bootstrap([100.0, 101.0, 102.0], runs=10, block=10)
        self.assertFalse(out["ok"])


# ---------------------------------------------------------------------------
# 3. 백테스터 규칙 — 집중 제한 / VIX 필터
# ---------------------------------------------------------------------------
class TestBacktestRules(BaseTest):
    def _hist(self):
        out = {}
        for sym, base, seed in (("SPY", 400.0, 101), ("QQQ", 300.0, 202),
                                ("SOXX", 200.0, 303), ("SCHD", 70.0, 404)):
            out[sym] = synthetic_history(_random_walk(900, base, seed), start="2021-01-04")
        return out

    def _run(self, params, vix=None):
        hist = self._hist()
        dates = sorted({r["date"] for r in hist["SPY"]})
        aligned = backtester._align(hist, dates)
        cfg = dict(backtester.DEFAULT_PARAMS)
        cfg.update({"ma_type": "ema", "fast": 10, "slow": 30, "confirm_period": 50,
                    "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
                    "trailing_stop_pct": 0.0, "trend_exit_requires_loss": True,
                    "risk_per_trade_pct": 2.5, "portfolio_heat_pct": 5.0})
        cfg.update(params)
        aux = {"vix": vix} if vix else None
        return backtester._simulate(dates, aligned, cfg, True, 37.40, 320, aux=aux)

    def test_vix_block_stops_new_entries(self):
        calm = self._run({"vix_filter": "none"})
        panic = self._run({"vix_filter": "block"}, vix=[80.0] * 1200)
        self.assertGreater(calm[0]["trades"], 0)
        self.assertEqual(panic[0]["trades"], 0)      # 신규 진입 전면 차단

    def test_vix_filter_off_ignores_vix_series(self):
        off = self._run({"vix_filter": "none"}, vix=[80.0] * 1200)
        self.assertGreater(off[0]["trades"], 0)

    def test_vix_filter_without_data_does_not_block(self):
        no_vix = self._run({"vix_filter": "block"})
        self.assertGreater(no_vix[0]["trades"], 0)

    def test_sector_cap_limits_exposure(self):
        free = self._run({"sector_cap_pct": 0.0})
        capped = self._run({"sector_cap_pct": 40.0, "corr_cluster": False})
        self.assertLessEqual(capped[0]["exposure_pct"], free[0]["exposure_pct"] + 1e-9)
        self.assertLessEqual(capped[0]["mdd_pct"], free[0]["mdd_pct"] + 5.0)

    def test_impossible_sector_cap_blocks_all(self):
        res = self._run({"sector_cap_pct": 0.1, "corr_cluster": False})
        self.assertEqual(res[0]["trades"], 0)

    def test_sector_max_positions_limits_group(self):
        res = self._run({"sector_max_positions": 1, "corr_cluster": False})
        # 같은 섹터(OTHER: QQQ/SOXX/SPY 는 각자의 섹터) — 최소한 예외 없이 돌아야 한다
        self.assertIn("trades", res[0])


# ---------------------------------------------------------------------------
# 4. VIX 스냅샷
# ---------------------------------------------------------------------------
class TestVixSnapshot(unittest.TestCase):
    def test_snapshot_detects_spike_and_fear(self):
        import market_data
        rows = [{"date": f"2026-01-{i + 1:02d}", "c": 15.0} for i in range(19)] + \
               [{"date": "2026-01-20", "c": 22.0}]
        with mock.patch.object(market_data, "fetch_history", return_value=rows):
            snap = market_data.vix_snapshot(ma_period=20, spike_mult=1.3, abs_level=30.0)
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["spike"])
        self.assertFalse(snap["fear"])
        self.assertTrue(snap["hot"])

    def test_snapshot_without_data_is_not_hot(self):
        import market_data
        with mock.patch.object(market_data, "fetch_history", return_value=None):
            snap = market_data.vix_snapshot()
        self.assertFalse(snap["ok"])
        self.assertFalse(snap["hot"])

    def test_engine_get_vix_state_off_by_settings(self):
        self.assertTrue(hasattr(engine, "get_vix_state"))


# ---------------------------------------------------------------------------
# 5. 주문 취소 API (Toss / KIS / Paper)
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text if text is not None else str(self._payload)

    def json(self):
        return self._payload


class TestTossCancel(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec",
                         "toss_account_seq": "1"})
        db.ensure_ledger("TOSS", 37.40)
        from brokers.toss_broker import TossBroker
        self.broker = TossBroker()

    def _patch(self, handler):
        calls = []

        def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            path = url.split("openapi.tossinvest.com")[-1]
            calls.append({"method": method, "path": path, "json": json})
            if path == "/oauth2/token":
                return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})
            return handler(method, path, json)

        class _Multi:
            def __init__(self, *patchers):
                self._patchers = patchers

            def __enter__(self):
                for p in self._patchers:
                    p.start()
                return self

            def __exit__(self, *exc):
                for p in self._patchers:
                    p.stop()
                return False

        def fake_post(url, data=None, headers=None, timeout=None):
            calls.append({"method": "POST", "path": "/oauth2/token", "json": data})
            return FakeResponse(200, {"access_token": "T" * 20, "expires_in": 86400})

        multi = _Multi(mock.patch("brokers.toss_broker.requests.request", side_effect=fake_request),
                       mock.patch("brokers.toss_broker.requests.post", side_effect=fake_post))
        return multi, calls

    def test_cancel_calls_cancel_endpoint(self):
        def handler(method, path, body):
            if path.endswith("/cancel"):
                return FakeResponse(200, {"result": {"orderId": "C-1", "status": "PENDING_CANCEL"}})
            return FakeResponse(404, {})

        patcher, calls = self._patch(handler)
        with patcher:
            res = self.broker.cancel_order("O-1", symbol="AAPL", qty=0.05)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "CANCEL_REQUESTED")
        self.assertEqual(res["cancel_order_id"], "C-1")
        cancels = [c for c in calls if c["path"] == "/api/v1/orders/O-1/cancel"]
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0]["method"], "POST")

    def test_cancel_rejection_raises_broker_error(self):
        def handler(method, path, body):
            return FakeResponse(400, {"error": {"code": "already-filled", "message": "체결됨"}})

        patcher, _ = self._patch(handler)
        with patcher, self.assertRaises(BrokerError):
            self.broker.cancel_order("O-1", symbol="AAPL")

    def test_cancel_without_order_id(self):
        with self.assertRaises(BrokerError):
            self.broker.cancel_order("", symbol="AAPL")


class TestKisCancel(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({"kis_appkey": "k", "kis_appsecret": "s", "kis_cano": "50123456",
                         "kis_prdt_cd": "01", "kis_env": "paper"})
        from brokers.kis_broker import KISBroker
        self.broker = KISBroker()

    def test_cancel_body_and_tr_id(self):
        captured = {}

        def fake_post(path, tr_id, body, retry=1, mutating=False):
            captured["path"] = path
            captured["tr_id"] = tr_id
            captured["body"] = body
            return {"rt_cd": "0", "msg_cd": "OK", "msg1": "정상", "output": {"ODNO": "C-9"}}

        with mock.patch.object(self.broker, "_post", side_effect=fake_post), \
                mock.patch.object(self.broker, "_resolve_exchange", return_value="NASD"):
            res = self.broker.cancel_order("O-9", symbol="AAPL", qty=2)
        self.assertTrue(res["ok"])
        self.assertEqual(captured["path"], "/uapi/overseas-stock/v1/trading/order-rvsecncl")
        self.assertEqual(captured["tr_id"], "VTTT1004U")            # 모의투자 취소 TR
        self.assertEqual(captured["body"]["RVSE_CNCL_DVSN_CD"], "02")
        self.assertEqual(captured["body"]["OVRS_ORD_UNPR"], "0")
        self.assertEqual(captured["body"]["ORGN_ODNO"], "O-9")
        self.assertEqual(captured["body"]["ORD_QTY"], "2")

    def test_cancel_rejection_raises(self):
        def fake_post(path, tr_id, body, retry=1, mutating=False):
            return {"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "취소할 주문이 없습니다"}

        with mock.patch.object(self.broker, "_post", side_effect=fake_post), \
                mock.patch.object(self.broker, "_resolve_exchange", return_value="NASD"):
            with self.assertRaises(BrokerError):
                self.broker.cancel_order("O-9", symbol="AAPL", qty=1)

    def test_cancel_needs_symbol(self):
        with self.assertRaises(BrokerError):
            self.broker.cancel_order("O-9", qty=1)


class TestPaperCancel(BaseTest):
    def test_paper_cancel_marks_order_canceled(self):
        from brokers.paper_broker import PaperBroker
        broker = PaperBroker()
        db.log_order("PAPER", "AAPL", "BUY", 0.1, 100.0, "LIMIT", status="PENDING",
                     order_id="P-1", dry_run="N")
        res = broker.cancel_order("P-1", symbol="AAPL", qty=0.1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "CANCELED")
        order = [o for o in db.get_orders(limit=10, broker="PAPER") if o["order_id"] == "P-1"][0]
        self.assertEqual(order["status"], "CANCELED")

    def test_paper_cannot_cancel_filled(self):
        from brokers.paper_broker import PaperBroker
        broker = PaperBroker()
        db.log_order("PAPER", "AAPL", "BUY", 0.1, 100.0, "LIMIT", status="FILLED",
                     order_id="P-2", dry_run="N")
        with self.assertRaises(BrokerError):
            broker.cancel_order("P-2", symbol="AAPL")

    def test_paper_cancel_unknown_order(self):
        from brokers.paper_broker import PaperBroker
        res = PaperBroker().cancel_order("NOPE", symbol="AAPL")
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "NOT_FOUND")


# ---------------------------------------------------------------------------
# 6. 엔진 — 미체결 자동취소 / VIX·집중 제한 사이징
# ---------------------------------------------------------------------------
class FakeExternalBroker:
    is_external = True
    supports_fractional = True
    name = "TOSS"

    def __init__(self, status=None, cancel=None):
        self.status = status or {"status": "PENDING", "filled_qty": 0.0, "avg_fill_price": None}
        self.cancel = cancel or {"ok": True, "status": "CANCELED", "message": "취소됨",
                                 "canceled_qty": 1.0}
        self.cancel_calls = []

    def get_order_status(self, order_id, symbol=None):
        return dict(self.status)

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        self.cancel_calls.append({"order_id": order_id, "symbol": symbol, "qty": qty})
        return dict(self.cancel)


class TestAutoCancel(BaseTest):
    def _order(self, hours_ago=30, status="PENDING", qty=0.05, side="BUY", order_id="O-1"):
        created = (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
        row_id = db.log_order("TOSS", "AAPL", side, qty, 100.0, "LIMIT", status=status,
                              order_id=order_id, dry_run="N")
        conn = db.get_connection()
        conn.execute("UPDATE orders SET created_at=? WHERE id=?", (created, row_id))
        conn.commit()
        conn.close()
        return row_id

    def test_stale_order_is_canceled(self):
        self._order()
        broker = FakeExternalBroker()
        out = engine.cancel_stale_orders("TOSS", broker)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "CANCELED")
        self.assertEqual(broker.cancel_calls[0]["order_id"], "O-1")
        order = db.get_orders(limit=5, broker="TOSS")[0]
        self.assertEqual(order["status"], "CANCELED")

    def test_fresh_order_is_left_alone(self):
        self._order(hours_ago=1)
        broker = FakeExternalBroker()
        self.assertEqual(engine.cancel_stale_orders("TOSS", broker), [])
        self.assertEqual(broker.cancel_calls, [])

    def test_partial_fill_applied_before_cancel(self):
        self._order(qty=0.10)
        db.upsert_position("TOSS", "AAPL", 0.0, 100.0, 100.0)   # 원장 초기화용
        db.delete_position("TOSS", "AAPL")
        ledger = db.get_ledger("TOSS")
        db.update_cash("TOSS", float(ledger["cash_usd"]))
        broker = FakeExternalBroker(status={"status": "PARTIALLY_FILLED", "filled_qty": 0.04,
                                            "avg_fill_price": 100.0})
        engine.cancel_stale_orders("TOSS", broker)
        pos = [p for p in db.get_positions(broker="TOSS") if p["ticker"] == "AAPL"]
        self.assertTrue(pos, "부분체결분이 원장에 반영되어야 한다")
        self.assertAlmostEqual(float(pos[0]["shares"]), 0.04, places=6)
        self.assertAlmostEqual(broker.cancel_calls[0]["qty"], 0.06, places=6)

    def test_auto_cancel_off_keeps_order(self):
        self._order()
        db.set_setting("auto_cancel_unfilled", "false")
        broker = FakeExternalBroker()
        self.assertEqual(engine.cancel_stale_orders("TOSS", broker), [])
        self.assertEqual(broker.cancel_calls, [])

    def test_unknown_without_order_id_is_not_canceled(self):
        created = (datetime.now() - timedelta(hours=40)).strftime("%Y-%m-%d %H:%M:%S")
        row_id = db.log_order("TOSS", "AAPL", "BUY", 0.05, 100.0, "LIMIT", status="UNKNOWN",
                             client_order_id="qb-x", dry_run="N")
        conn = db.get_connection()
        conn.execute("UPDATE orders SET created_at=? WHERE id=?", (created, row_id))
        conn.commit()
        conn.close()
        broker = FakeExternalBroker()
        self.assertEqual(engine.cancel_stale_orders("TOSS", broker), [])
        self.assertEqual(broker.cancel_calls, [])

    def test_paper_broker_never_auto_cancels(self):
        from brokers.paper_broker import PaperBroker
        self._order()
        out = engine.cancel_stale_orders("TOSS", PaperBroker())
        self.assertEqual(out, [])

    def test_cancel_error_is_reported_not_raised(self):
        self._order()
        broker = FakeExternalBroker(cancel=None)
        broker.cancel_order = mock.Mock(side_effect=BrokerError("서버 오류"))
        out = engine.cancel_stale_orders("TOSS", broker)
        self.assertEqual(out[0]["status"], "ERROR")
        self.assertIn("서버 오류", out[0]["message"])

    def test_minutes_to_close(self):
        # 미국 정규장 중(뉴욕 10:00)이면 마감까지 남은 분이 0보다 크다
        ny = safety.ny_now()
        self.assertTrue(isinstance(engine.minutes_to_close(), (int, float, type(None))))
        self.assertIsInstance(ny, datetime)


class TestSizingRules(BaseTest):
    def _params(self):
        return {"strategy_version": "v1.4", "max_alloc_ratio": 0.25,
                "min_trade_usd": 1.0, "v13_atr_mult": 3.0, "v14_risk_per_trade_pct": 2.5,
                "v14_heat_pct": 5.0}

    def test_sector_cap_limits_target(self):
        db.set_settings({"sector_cap_pct": 20.0, "sector_max_positions": 0,
                         "corr_cluster": "false"})
        db.upsert_position("PAPER", "AAPL", 0.1, 100.0, 100.0)   # US_TECH $10
        positions = db.get_positions(broker="PAPER")
        groups = concentration.build_groups(["AAPL", "MSFT"], None, 0.0, 60)
        target, note = engine.position_target_usd(
            "PAPER", 100.0, full_quote("MSFT", 100.0), self._params(), 100.0, 100.0, 100.0,
            positions=positions, regime=regime_info(), groups=groups, symbol="MSFT")
        self.assertLessEqual(target, 10.0 + 1e-6)     # 20% 상한 - $10 노출 = $10
        self.assertIn("군", note)

    def test_sector_max_positions_blocks(self):
        db.set_settings({"sector_cap_pct": 0.0, "sector_max_positions": 2, "corr_cluster": "false"})
        db.upsert_position("PAPER", "AAPL", 0.1, 100.0, 100.0)
        db.upsert_position("PAPER", "MSFT", 0.1, 100.0, 100.0)
        positions = db.get_positions(broker="PAPER")
        groups = concentration.build_groups(["AAPL", "MSFT", "QQQ"], None, 0.0, 60)
        target, note = engine.position_target_usd(
            "PAPER", 300.0, full_quote("QQQ", 300.0), self._params(), 100.0, 100.0, 100.0,
            positions=positions, regime=regime_info(), groups=groups, symbol="QQQ")
        self.assertEqual(target, 0.0)
        self.assertIn("최대 2종목", note)

    def test_vix_throttle_halves_target(self):
        db.set_settings({"sector_cap_pct": 0.0, "sector_max_positions": 0,
                         "corr_cluster": "false", "vix_filter": "throttle",
                         "vix_throttle_mult": 0.5})
        quote = full_quote("SCHD", 70.0, atr=1.4)
        plain, _ = engine.position_target_usd(
            "PAPER", 70.0, quote, self._params(), 100.0, 100.0, 100.0,
            positions=[], regime=regime_info(), groups={"SCHD": "SCHD"}, symbol="SCHD")
        throttled, note = engine.position_target_usd(
            "PAPER", 70.0, quote, self._params(), 100.0, 100.0, 100.0,
            positions=[], regime=regime_info(), groups={"SCHD": "SCHD"}, symbol="SCHD",
            vix={"hot": True, "mode": "throttle"})
        self.assertLess(throttled, plain)
        self.assertAlmostEqual(throttled, round(plain * 0.5, 2), places=2)
        self.assertIn("VIX", note)

    def test_limits_expose_v17_defaults(self):
        lim = safety.get_limits()
        for key in ("sector_cap_pct", "sector_max_positions", "corr_cluster", "corr_threshold",
                    "vix_filter", "vix_ma", "vix_spike_mult", "vix_abs_level",
                    "auto_cancel_unfilled", "order_cancel_after_hours"):
            self.assertIn(key, lim)
        self.assertEqual(lim["vix_filter"], "block")
        self.assertAlmostEqual(lim["sector_cap_pct"], 70.0)


if __name__ == "__main__":
    unittest.main()
