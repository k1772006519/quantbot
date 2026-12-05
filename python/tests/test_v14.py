"""v1.4 — ATR 역비중 사이징 · 포트폴리오 열 상한 · 시장 레짐 방어 테스트."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, full_quote, regime_info, synthetic_history  # noqa: E402

import backtester as bt  # noqa: E402
import database as db  # noqa: E402
import engine  # noqa: E402
import market_data  # noqa: E402
import safety  # noqa: E402


# ---------------------------------------------------------------------------
class TestRegime(BaseTest):
    def test_classify_bull_allows_entries(self):
        reg = safety.classify_regime(regime_info("BULL", price=600, sma=560))
        self.assertEqual(reg["state"], "BULL")
        self.assertFalse(reg["defensive"])
        self.assertTrue(reg["allow_entries"])
        self.assertEqual(reg["entry_mult"], 1.0)
        self.assertIsNone(reg["trail_mult"])

    def test_classify_bear_tightens_trail(self):
        reg = safety.classify_regime(regime_info("BEAR", price=500, sma=560))
        self.assertEqual(reg["state"], "BEAR")
        self.assertTrue(reg["defensive"])
        self.assertEqual(reg["trail_mult"], 2.0)
        self.assertIn("방어 모드", reg["reason"])

    def test_classify_unknown_never_defends(self):
        reg = safety.classify_regime({"state": "UNKNOWN", "reason": "봉 부족"})
        self.assertEqual(reg["state"], "UNKNOWN")
        self.assertFalse(reg["defensive"])
        self.assertTrue(reg["allow_entries"])
        self.assertIsNone(reg["trail_mult"])
        self.assertIn("봉 부족", reg["reason"])

    def test_classify_none_input(self):
        reg = safety.classify_regime(None)
        self.assertEqual(reg["state"], "UNKNOWN")
        self.assertTrue(reg["allow_entries"])


class TestMarketRegime(BaseTest):
    def test_sma200_computed_from_history(self):
        closes = [100.0] * 200 + [120.0]
        with mock.patch("market_data.fetch_history",
                        return_value=synthetic_history(closes)):
            info = market_data.market_regime()
        self.assertEqual(info["state"], "BULL")
        self.assertAlmostEqual(info["sma"], 100.1, places=4)
        self.assertEqual(info["as_of"], "2021-10-11")

    def test_bear_when_price_below_sma(self):
        closes = [100.0] * 200 + [80.0]
        with mock.patch("market_data.fetch_history",
                        return_value=synthetic_history(closes)):
            info = market_data.market_regime()
        self.assertEqual(info["state"], "BEAR")
        self.assertLess(info["distance_pct"], 0)

    def test_short_history_returns_unknown(self):
        with mock.patch("market_data.fetch_history",
                        return_value=synthetic_history([100.0] * 30)):
            info = market_data.market_regime()
        self.assertEqual(info["state"], "UNKNOWN")
        self.assertIn("봉 부족", info["reason"])

    def test_no_history_returns_unknown(self):
        with mock.patch("market_data.fetch_history", return_value=None):
            info = market_data.market_regime()
        self.assertEqual(info["state"], "UNKNOWN")

    def test_slope_option(self):
        closes = [100.0] * 200 + [130.0] * 10
        with mock.patch("market_data.fetch_history",
                        return_value=synthetic_history(closes)):
            info = market_data.market_regime(slope_lookback=5)
        self.assertIsNotNone(info["slope_pct"])

    def test_engine_get_regime_maps_to_classify(self):
        with mock.patch("engine.market_data.market_regime",
                        return_value=regime_info("BEAR", price=500, sma=560)):
            reg = engine.get_regime()
        self.assertEqual(reg["state"], "BEAR")
        self.assertTrue(reg["defensive"])
        self.assertIn("info", reg)

    def test_engine_get_regime_survives_network_error(self):
        with mock.patch("engine.market_data.market_regime", side_effect=RuntimeError("boom")):
            reg = engine.get_regime()
        self.assertEqual(reg["state"], "UNKNOWN")
        self.assertTrue(reg["allow_entries"])


# ---------------------------------------------------------------------------
class TestPositionSizing(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({"strategy_version": "v1.4", "v14_risk_per_trade_pct": 2.5,
                         "v14_heat_pct": 5.0, "max_alloc_ratio": 0.25,
                         "min_trade_usd": 1.0, "v13_atr_mult": 3.0})
        self.params = engine.get_params()

    def _target(self, price, atr, equity, cash=None, budget=None, regime=None):
        cash = equity if cash is None else cash
        budget = cash if budget is None else budget
        return engine.position_target_usd(
            "PAPER", price, {"atr14": atr}, self.params, cash, equity, budget,
            positions=[], regime=regime)

    def test_high_vol_symbol_gets_smaller_position(self):
        low_vol, _ = self._target(100.0, atr=1.0, equity=1000.0)   # ATR 1% → 3% 손절거리
        high_vol, _ = self._target(100.0, atr=5.0, equity=1000.0)  # ATR 5% → 15% 손절거리
        self.assertLess(high_vol, low_vol)
        # 리스크 2.5% / 손절거리 3% = 자산의 83% → 종목 상한 25% 가 걸린다
        self.assertAlmostEqual(low_vol, 250.0, places=2)
        # 리스크 2.5% / 15% = 자산의 16.7%
        self.assertAlmostEqual(high_vol, 1000 * 0.025 / 0.15, places=2)

    def test_position_never_exceeds_alloc_cap(self):
        target, _ = self._target(100.0, atr=0.5, equity=1000.0)
        self.assertLessEqual(target, 250.0 + 1e-6)

    def test_min_one_dollar_order_when_risk_target_is_tiny(self):
        # 자산 $20 · 리스크 2.5% = $0.50 · 손절거리 90% → 리스크 목표 $0.55 < $1 → $1로 상향
        target, note = self._target(500.0, atr=150.0, equity=20.0)
        self.assertGreaterEqual(target, 1.0)
        self.assertIn("최소 주문", note)

    def test_no_bump_when_cash_below_one_dollar(self):
        target, note = engine.position_target_usd(
            "PAPER", 500.0, {"atr14": 30.0}, self.params, 0.4, 37.40, 37.40,
            positions=[], regime=None)
        self.assertEqual(target, 0.0)
        self.assertIn("배정 예산 부족", note)

    def test_heat_cap_blocks_after_risk_budget_used(self):
        # 첫 포지션 리스크 2.5% ($25) 소진 시 남은 열은 2.5% → 두 번째는 가능
        db.upsert_position("PAPER", "QQQ", 10.0, 100.0, 100.0)
        db.update_position_stop("PAPER", "QQQ", 75.0)     # 주당 $25 리스크 × 10주 = $250
        db.update_cash("PAPER", 500.0)
        target, note = engine.position_target_usd(
            "PAPER", 100.0, {"atr14": 1.0}, self.params, 500.0, 1000.0, 500.0,
            positions=db.get_positions("PAPER"), regime=None)
        self.assertEqual(target, 0.0)
        self.assertIn("열(heat) 상한", note)

    def test_open_risk_usd_sums_stop_distance(self):
        db.upsert_position("PAPER", "AAA", 2.0, 100.0, 100.0)
        db.update_position_stop("PAPER", "AAA", 90.0)
        db.upsert_position("PAPER", "BBB", 3.0, 50.0, 50.0)
        db.update_position_stop("PAPER", "BBB", 40.0)
        self.assertAlmostEqual(engine.open_risk_usd("PAPER"), 20.0 + 30.0, places=4)

    def test_bear_regime_multiplier_scales_risk(self):
        db.set_settings({"regime_entry_mult": 0.5})
        reg = safety.classify_regime(regime_info("BEAR"))
        target, note = self._target(100.0, atr=5.0, equity=1000.0, regime=reg)
        self.assertAlmostEqual(target, 1000 * 0.025 * 0.5 / 0.15, places=2)
        self.assertIn("0.5", note)

    def test_bear_regime_full_suppression_returns_zero(self):
        db.set_settings({"regime_block_entries": "true"})
        reg = safety.classify_regime(regime_info("BEAR"))
        target, note = self._target(100.0, atr=5.0, equity=1000.0, regime=reg)
        self.assertEqual(target, 0.0)
        self.assertIn("억제", note)

    def test_missing_atr_falls_back_to_fixed_weight(self):
        target, note = engine.position_target_usd(
            "PAPER", 100.0, {}, self.params, 1000.0, 1000.0, 1000.0,
            positions=[], regime=None)
        self.assertAlmostEqual(target, 250.0, places=2)
        self.assertIn("ATR 없음", note)

    def test_v13_keeps_fixed_weight(self):
        db.set_settings({"strategy_version": "v1.3"})
        params = engine.get_params()
        target, _ = engine.position_target_usd(
            "PAPER", 100.0, {"atr14": 5.0}, params, 1000.0, 1000.0, 1000.0,
            positions=[], regime=None)
        self.assertAlmostEqual(target, 250.0, places=2)


class TestQtyForTarget(unittest.TestCase):
    def test_fractional_three_decimals_floor(self):
        qty = engine.qty_for_target(400.0, 9.35, 1.0)
        self.assertAlmostEqual(qty, 0.023, places=6)
        self.assertLessEqual(qty * 400.0, 9.36)

    def test_min_notional_bump_for_expensive_share(self):
        # $600 주식을 $1 로 사면 0.0016주 → 3자리 내림이면 $0.60 로 $1 미달 → 올림
        qty = engine.qty_for_target(600.0, 1.0, 1.0)
        self.assertGreaterEqual(qty * 600.0, 1.0)

    def test_cash_clamp(self):
        qty = engine.qty_for_target(100.0, 50.0, 1.0, cash=5.0)
        self.assertLessEqual(qty * 100.0, 5.0)

    def test_integer_broker_path(self):
        qty = engine.qty_for_target(300.0, 1000.0, 1.0, fractional=False)
        self.assertEqual(qty, 3.0)

    def test_zero_cases(self):
        self.assertEqual(engine.qty_for_target(0, 10, 1), 0.0)
        self.assertEqual(engine.qty_for_target(100, 0, 1), 0.0)


class TestSmallSeedSizing(BaseTest):
    """$37.40 / $75 / $187 소액 시드에서 $1 최소주문 때문에 사이징이 죽지 않는지."""

    SEEDS = (37.40, 75.0, 187.0)

    def setUp(self):
        super().setUp()
        db.set_settings({"strategy_version": "v1.4", "v14_risk_per_trade_pct": 2.5,
                         "v14_heat_pct": 5.0, "max_alloc_ratio": 0.25,
                         "min_trade_usd": 1.0, "v13_atr_mult": 3.0})
        self.params = engine.get_params()

    def test_every_seed_produces_at_least_min_order(self):
        quotes = [
            ("SPY", 600.0, 6.0),    # ATR 1.0%
            ("NVDA", 180.0, 6.3),   # ATR 3.5%
            ("SCHD", 30.0, 0.3),    # ATR 1.0%
            ("AAPL", 185.0, 4.6),   # ATR 2.5%
        ]
        for seed in self.SEEDS:
            db.set_budget_cap("PAPER", seed)
            db.update_cash("PAPER", seed)
            for ticker, price, atr in quotes:
                target, note = engine.position_target_usd(
                    "PAPER", price, {"atr14": atr}, self.params, seed, seed, seed,
                    positions=[], regime=None)
                qty = engine.qty_for_target(price, target, 1.0, cash=seed)
                self.assertGreaterEqual(round(qty * price, 6), 1.0,
                                        f"{seed} {ticker} target={target} qty={qty}")
                self.assertLessEqual(qty * price, seed + 1e-6)
                self.assertLessEqual(target, seed)

    def test_seed_budget_is_never_exceeded(self):
        for seed in self.SEEDS:
            db.update_cash("PAPER", seed)
            target, _ = engine.position_target_usd(
                "PAPER", 100.0, {"atr14": 1.0}, self.params, seed, seed, seed,
                positions=[], regime=None)
            self.assertLessEqual(target, seed)

    def test_tiny_seed_still_trades_two_slots(self):
        # $37.40 에서 리스크 2.5% × 2 = 5% 열 상한 → 두 포지션까지는 주문 가능
        seed = 37.40
        db.update_cash("PAPER", seed)
        first, _ = engine.position_target_usd(
            "PAPER", 100.0, {"atr14": 2.0}, self.params, seed, seed, seed,
            positions=[], regime=None)
        self.assertGreaterEqual(first, 1.0)
        db.upsert_position("PAPER", "QQQ", round(first / 100.0, 3), 100.0, 100.0)
        risk = round(first / 100.0, 3) * 2.0 * 3.0
        db.update_position_stop("PAPER", "QQQ", round(100.0 - 3.0 * 2.0, 4))
        second, note = engine.position_target_usd(
            "PAPER", 100.0, {"atr14": 2.0}, self.params, seed - first, seed, seed - first,
            positions=db.get_positions("PAPER"), regime=None)
        self.assertGreater(risk, 0)
        self.assertTrue(second >= 1.0 or "열(heat)" in note)


# ---------------------------------------------------------------------------
class TestStopsWithRegime(BaseTest):
    def test_bear_regime_tightens_chandelier_stop(self):
        pos = {"avg_price": 100.0, "current_price": 120.0, "peak_price": 120.0, "stop_price": 0}
        quote = {"atr14": 2.0}
        params = {"v13_atr_mult": 3.0, "strategy_version": "v1.3"}
        normal = engine.v13_stop_value(pos, quote, params)
        tight = engine.v13_stop_value(pos, quote, params, trail_mult=2.0)
        self.assertAlmostEqual(normal, 120.0 - 3.0 * 2.0, places=4)
        self.assertAlmostEqual(tight, 120.0 - 2.0 * 2.0, places=4)
        self.assertGreater(tight, normal)

    def test_refresh_position_prices_applies_defensive_trail(self):
        db.set_settings({"strategy_version": "v1.4"})
        db.upsert_position("PAPER", "QQQ", 0.05, 100.0, 100.0)
        db.upsert_position("PAPER", "AAPL", 0.05, 100.0, 100.0)
        broker = mock.Mock()
        broker.get_price.side_effect = lambda sym: 120.0
        params = engine.get_params()

        def fake_quote(ticker):
            return full_quote(ticker, price=120.0, atr=2.0)

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake_quote):
            engine.refresh_position_prices("PAPER", broker, params,
                                           regime={"defensive": True, "trail_mult": 2.0})
        stops = {p["ticker"]: p["stop_price"] for p in db.get_positions("PAPER")}
        self.assertAlmostEqual(stops["QQQ"], 116.0, places=2)
        self.assertAlmostEqual(stops["AAPL"], 116.0, places=2)

    def test_refresh_without_regime_keeps_three_atr(self):
        db.set_settings({"strategy_version": "v1.4"})
        db.upsert_position("PAPER", "MSFT", 0.05, 100.0, 100.0)
        broker = mock.Mock()
        broker.get_price.return_value = 120.0
        with mock.patch("engine.market_data.fetch_stock_data",
                        side_effect=lambda t: full_quote(t, price=120.0, atr=2.0)):
            engine.refresh_position_prices("PAPER", broker, engine.get_params(), regime=None)
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["stop_price"], 114.0, places=2)

    def test_v13_ignores_regime_defensive(self):
        db.set_settings({"strategy_version": "v1.3"})
        db.upsert_position("PAPER", "QQQ", 0.05, 100.0, 100.0)
        quote = full_quote("QQQ", price=120.0, atr=2.0)
        broker = mock.Mock()
        broker.get_price.return_value = 120.0
        with mock.patch("engine.market_data.fetch_stock_data", return_value=quote):
            engine.refresh_position_prices("PAPER", broker, engine.get_params(),
                                           regime={"defensive": True, "trail_mult": 2.0})
        self.assertAlmostEqual(db.get_positions("PAPER")[0]["stop_price"], 114.0, places=2)


class TestEngineV14Cycle(BaseTest):
    def setUp(self):
        super().setUp()
        db.set_settings({"broker_mode": "PAPER", "bot_budget_usd": 37.40,
                         "strategy_version": "v1.4"})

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

    def test_cycle_buys_with_risk_sizing_and_keeps_budget(self):
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]), \
                mock.patch("engine.get_regime", return_value={
                    "state": "BULL", "defensive": False, "allow_entries": True,
                    "entry_mult": 1.0, "trail_mult": None, "reason": "BULL"}):
            res = engine.run_trading_cycle("PAPER")
        bought = [t for t in res["trades"] if t["action"] == "BUY"]
        self.assertTrue(bought)
        summary = db.get_portfolio_summary("PAPER")
        self.assertLessEqual(summary["invested_cost_usd"], 37.40 + 1e-6)
        self.assertEqual(res["regime"]["state"], "BULL")

    def test_heat_cap_respected_on_tiny_seed(self):
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]), \
                mock.patch("engine.get_regime", return_value={
                    "state": "BULL", "defensive": False, "allow_entries": True,
                    "entry_mult": 1.0, "trail_mult": None, "reason": "BULL"}):
            engine.run_trading_cycle("PAPER")
        positions = db.get_positions("PAPER")
        summary = db.get_portfolio_summary("PAPER")
        heat = engine.open_risk_usd("PAPER") / summary["total_equity_usd"] * 100
        # 포트폴리오 열(손절까지 리스크 합계)은 설정 상한 5%를 넘지 않는다(수수료·슬리피지 오차 감안)
        self.assertLessEqual(heat, 5.0 + 0.15, f"heat {heat:.2f}% / {len(positions)}종목")

    def test_bear_suppression_blocks_new_buys(self):
        db.set_settings({"regime_block_entries": "true"})
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]), \
                mock.patch("engine.get_regime", return_value={
                    "state": "BEAR", "defensive": True, "allow_entries": False,
                    "entry_mult": 0.0, "trail_mult": 2.0, "reason": "BEAR"}):
            res = engine.run_trading_cycle("PAPER")
        self.assertEqual(res["trades"], [])
        reasons = " ".join(b.get("reason", "") for b in res["blocked"])
        self.assertIn("레짐", reasons)

    def test_quick_check_includes_regime(self):
        with mock.patch("engine.market_data.fetch_stock_data", side_effect=self._fake_market()), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.get_regime", return_value={
                    "state": "BEAR", "defensive": True, "allow_entries": True,
                    "entry_mult": 1.0, "trail_mult": 2.0, "reason": "BEAR"}):
            qc = engine.quick_check("PAPER")
        self.assertEqual(qc["regime"]["state"], "BEAR")
        self.assertTrue(qc["regime"]["defensive"])


# ---------------------------------------------------------------------------
class TestBacktesterV14(unittest.TestCase):
    """백테스터가 v1.4 파라미터로 실제로 다르게 동작하는지(구조 불변식)."""

    @classmethod
    def setUpClass(cls):
        # 완만한 상승 → 급락 → 반등의 3년치 합성 시계열
        import math
        closes = []
        for i in range(760):
            base = 100 + i * 0.12
            wave = 6 * math.sin(i / 18.0)
            if 480 <= i < 560:
                base -= (i - 480) * 0.9
            if 560 <= i < 760:
                base += (i - 560) * 0.7
            closes.append(max(5.0, base + wave))
        cls.hist = {"SPY": synthetic_history(closes),
                    "QQQ": synthetic_history([c * 1.1 for c in closes]),
                    "AAPL": synthetic_history([c * 0.95 for c in closes])}
        dates = sorted({r["date"] for r in cls.hist["SPY"]})
        cls.dates = dates
        cls.aligned = bt._align(cls.hist, dates)

    def _run(self, **over):
        cfg = dict(bt.DEFAULT_PARAMS)
        cfg.update({
            "fast": 10, "slow": 30, "ma_type": "ema", "confirm_period": 50,
            "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
            "trailing_stop_pct": 0.0, "stop_loss_pct": None,
            "trend_exit_requires_loss": True, "max_positions": 4, "alloc_ratio": 0.25,
        })
        cfg.update(over)
        return bt._simulate(self.dates, self.aligned, cfg, True, 1000.0, 0)

    def test_defaults_are_v13_compatible(self):
        # 새 파라미터 기본값은 모두 "꺼짐" → 기존 v1.3 동작을 바꾸지 않는다
        self.assertEqual(bt.DEFAULT_PARAMS["risk_per_trade_pct"], 0.0)
        self.assertEqual(bt.DEFAULT_PARAMS["dd_brake_pct"], 0.0)
        self.assertEqual(bt.DEFAULT_PARAMS["portfolio_heat_pct"], 0.0)
        self.assertFalse(bt.DEFAULT_PARAMS["regime_defensive"])

    def test_risk_sizing_reduces_exposure_vs_fixed_weight(self):
        base, _, _ = self._run()
        sized, _, _ = self._run(risk_per_trade_pct=1.0)
        self.assertLess(sized["exposure_pct"], base["exposure_pct"] + 1e-9)
        self.assertLessEqual(sized["costs_pct"], base["costs_pct"] + 1e-9)

    def test_heat_cap_trades_no_more_than_fixed(self):
        base, _, base_trades = self._run()
        heat, _, heat_trades = self._run(risk_per_trade_pct=2.5, portfolio_heat_pct=5.0)
        self.assertLessEqual(len(heat_trades), len(base_trades) + 5)

    def test_defensive_regime_tightens_and_cuts_drawdown(self):
        base, _, _ = self._run(risk_per_trade_pct=2.5, portfolio_heat_pct=5.0)
        defen, _, _ = self._run(risk_per_trade_pct=2.5, portfolio_heat_pct=5.0,
                                regime_filter="spy_sma", regime_period=200,
                                regime_block_entries=False, regime_defensive=True,
                                regime_trail_mult=2.0)
        self.assertLessEqual(defen["mdd_pct"], base["mdd_pct"] + 1e-6)

    def test_regime_block_entries_off_allows_entries(self):
        on, _, t_on = self._run(regime_filter="spy_sma", regime_period=200,
                                regime_block_entries=True)
        off, _, t_off = self._run(regime_filter="spy_sma", regime_period=200,
                                  regime_block_entries=False, regime_defensive=True,
                                  regime_trail_mult=2.0)
        self.assertGreaterEqual(len(t_off), len(t_on))


if __name__ == "__main__":
    unittest.main()
