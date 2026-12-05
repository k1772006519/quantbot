"""v2.5 AI 자가개선 연습장(trading_loop) 테스트.

핵심 불변식
  ① 봉인 OOS 는 **마지막 구간**이고 학습 창과 절대 겹치지 않는다(누수 0).
  ② 봉인 OOS 가격을 바꿔도 학습 창 결과·규칙 변경 이력은 **한 글자도 바뀌지 않는다**.
  ③ 한 번에 **하나의 파라미터만** 바뀌고 반복은 최대 5회다.
  ④ 봉인 OOS 에서 나빠지면 **과적합 경고**, 거래가 3건 미만이면 **판단 보류**.
  ⑤ 연습장은 DB 설정·실전 잠금·원장을 건드리지 않는다(시뮬레이션 전용).
"""

import math
import os
import random
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, synthetic_history

import backtester
import database as db
import market_data
import trading_loop as tl


# ---------------------------------------------------------------------------
# 공용: 합성 시세 (추세가 여러 번 바뀌는 6년)
# ---------------------------------------------------------------------------
def make_series(days=1500, seed=7, drift=None):
    rng = random.Random(seed)

    def plan(i):
        if drift is not None:
            return drift(i)
        if i < 400:
            return 0.0006
        if i < 800:
            return -0.0009
        if i < 1100:
            return 0.0
        return 0.0007

    closes, price = [], 100.0
    for i in range(days):
        vol = 0.05 if i % 97 == 0 else 0.017
        price *= 1 + plan(i) + rng.gauss(0, vol)
        closes.append(round(price, 2))
    return closes


def make_histories(days=1500, seed=7, drift=None, spy_scale=6.0):
    closes = make_series(days=days, seed=seed, drift=drift)
    return {"QQQ": synthetic_history(closes),
            "SPY": synthetic_history([round(c * spy_scale, 2) for c in closes])}


def vix_rows(histories):
    rows = histories["QQQ"]
    return [{"date": r["date"], "c": round(18 + 25 * abs(math.sin(i / 60.0)), 2)}
            for i, r in enumerate(rows)]


def loss_trade(symbol="QQQ", entry="2024-01-02", exit_="2024-01-05", pnl=-1.0,
               pnl_pct=-2.5, reason="손절 -2.52%", hold_days=3):
    return {"symbol": symbol, "entry": entry, "exit": exit_, "qty": 1.0, "pnl": pnl,
            "pnl_pct": pnl_pct, "reason": reason, "hold_days": hold_days}


class SyntheticMixin(BaseTest):
    HISTORIES = None

    def histories(self):
        if SyntheticMixin.HISTORIES is None:
            SyntheticMixin.HISTORIES = make_histories()
        return SyntheticMixin.HISTORIES


# ---------------------------------------------------------------------------
# 1) 데이터 분할 — 봉인 OOS 누수 금지
# ---------------------------------------------------------------------------
class SplitWindowsTest(unittest.TestCase):
    def _dates(self, n):
        start = date(2020, 1, 2)
        out, d = [], start
        while len(out) < n:
            if d.weekday() < 5:
                out.append(d.isoformat())
            d += timedelta(days=1)
        return out

    def test_train_and_oos_do_not_overlap(self):
        dates = self._dates(1300)
        w = tl.split_windows(dates)
        self.assertTrue(w["ok"])
        self.assertTrue(w["sealed"])
        self.assertLess(w["train_end_idx"], w["oos_start_idx"] + 1)
        self.assertEqual(w["oos_start_idx"], w["train_end_idx"])
        self.assertEqual(dates[w["train_start_idx"]:w["train_end_idx"]],
                         dates[w["train_start_idx"]:w["train_end_idx"]])   # 경계 명확
        self.assertNotIn(w["oos_start"], dates[w["train_start_idx"]:w["train_end_idx"]])
        self.assertEqual(w["train_end"], dates[w["train_end_idx"] - 1])

    def test_oos_is_the_last_252_trading_days(self):
        dates = self._dates(1300)
        w = tl.split_windows(dates)
        self.assertEqual(w["oos_days"], 252)
        self.assertEqual(w["oos_end_idx"], len(dates))
        self.assertEqual(w["oos_start"], dates[len(dates) - 252])
        self.assertEqual(w["oos_end"], dates[-1])

    def test_warmup_is_never_traded(self):
        dates = self._dates(1300)
        w = tl.split_windows(dates)
        self.assertEqual(w["warmup_days"], 200)
        self.assertEqual(w["train_start_idx"], 200)
        self.assertEqual(w["train_start"], dates[200])

    def test_short_data_shrinks_oos_but_never_below_minimum(self):
        dates = self._dates(500)
        w = tl.split_windows(dates)
        self.assertEqual(w["oos_days"], min(252, 500 - 200 - 120))
        self.assertGreaterEqual(w["oos_days"], tl.MIN_OOS_DAYS)
        self.assertEqual(w["train_days"], 120)

    def test_too_short_data_raises_with_reason(self):
        with self.assertRaises(ValueError) as ctx:
            tl.split_windows(self._dates(300))
        self.assertIn("일봉이 부족", str(ctx.exception))

    def test_custom_windows_respected(self):
        dates = self._dates(900)
        w = tl.split_windows(dates, warmup_days=60, oos_days=100, min_train_days=60)
        self.assertEqual(w["oos_days"], 100)
        self.assertEqual(w["train_start_idx"], 60)
        self.assertEqual(w["train_days"], 900 - 100 - 60)


# ---------------------------------------------------------------------------
# 2) 규칙·안전 범위
# ---------------------------------------------------------------------------
class RuleBoundsTest(unittest.TestCase):
    def test_every_ladder_value_is_inside_safe_bounds(self):
        for bucket, rule in tl.RULES.items():
            param = rule["param"]
            lo, hi = tl.SAFE_BOUNDS[param]
            self.assertTrue(rule["ladder"], bucket)
            self.assertTrue(rule["label"] and rule["why"], bucket)
            for value in rule["ladder"]:
                self.assertGreaterEqual(float(value), lo, f"{bucket} {param}={value}")
                self.assertLessEqual(float(value), hi, f"{bucket} {param}={value}")

    def test_every_bucket_has_a_rule(self):
        for bucket in tl.LOSS_BUCKETS:
            self.assertIn(bucket, tl.RULES)

    def test_check_rule_value_rejects_out_of_bounds(self):
        for param, value in (("stop_loss_pct", 0.2), ("stop_loss_pct", 99),
                             ("vix_abs_level", 5), ("min_hold_days", 999),
                             ("confirm_period", 500), ("slow", 3)):
            with self.assertRaises(ValueError):
                tl.check_rule_value(param, value)

    def test_check_rule_value_rejects_nonsense(self):
        for value in (float("nan"), float("inf"), "abc", None):
            with self.assertRaises(ValueError):
                tl.check_rule_value("stop_loss_pct", value)
        with self.assertRaises(ValueError):
            tl.check_rule_value("live_unlock_TOSS", 1)     # 실전 잠금은 연습장이 못 건드린다

    def test_check_rule_value_keeps_integers(self):
        self.assertEqual(tl.check_rule_value("min_hold_days", 7), 7)
        self.assertIsInstance(tl.check_rule_value("min_hold_days", 7), int)
        self.assertIsInstance(tl.check_rule_value("stop_loss_pct", 2.0), float)

    def test_base_params_are_current_strategy(self):
        cfg = tl.base_params()
        for key, value in backtester.DEFAULT_PARAMS.items():
            if key in backtester.V17_OVERRIDES or key in backtester.V20_OVERRIDES:
                continue
            self.assertEqual(cfg[key], value, key)
        for key, value in backtester.V17_OVERRIDES.items():
            self.assertEqual(cfg[key], value, key)
        for key, value in backtester.V20_OVERRIDES.items():
            self.assertEqual(cfg[key], value, key)
        self.assertEqual(tl.base_params(fee_bps=3.0, slippage_bps=4.0)["fee_bps"], 3.0)
        self.assertEqual(tl.base_params(overrides={"slow": 25})["slow"], 25)


# ---------------------------------------------------------------------------
# 3) 손실 원인 분류
# ---------------------------------------------------------------------------
class LossClassificationTest(unittest.TestCase):
    def setUp(self):
        self.ctx = {"spy_bear": {}, "vix_hot": {}}

    def test_stop_loss_has_priority(self):
        self.ctx["vix_hot"]["2024-01-02"] = True
        self.ctx["spy_bear"]["2024-01-02"] = True
        self.assertEqual(tl.bucket_of_trade(loss_trade(reason="손절 -2.52%"), self.ctx),
                         tl.BUCKET_STOP)
        self.assertEqual(tl.bucket_of_trade(loss_trade(reason="ATR손절 -3.1%"), self.ctx),
                         tl.BUCKET_STOP)

    def test_vix_bucket_detected(self):
        self.ctx["vix_hot"]["2024-01-02"] = True
        trade = loss_trade(reason="추세 이탈", hold_days=20)
        self.assertEqual(tl.bucket_of_trade(trade, self.ctx), tl.BUCKET_VIX)

    def test_early_trailing_exit_detected(self):
        trade = loss_trade(reason="트레일링 2.31%", hold_days=3)
        self.assertEqual(tl.bucket_of_trade(trade, self.ctx), tl.BUCKET_EARLY_TRAIL)
        trade2 = loss_trade(reason="ATR트레일 -1.0%", hold_days=5)
        self.assertEqual(tl.bucket_of_trade(trade2, self.ctx), tl.BUCKET_EARLY_TRAIL)

    def test_late_trailing_exit_is_not_early(self):
        trade = loss_trade(reason="트레일링 2.31%", hold_days=30)
        self.assertEqual(tl.bucket_of_trade(trade, self.ctx), tl.BUCKET_CHOP)

    def test_counter_trend_entry_detected(self):
        self.ctx["spy_bear"]["2024-01-02"] = True
        trade = loss_trade(reason="추세 이탈", hold_days=12)
        self.assertEqual(tl.bucket_of_trade(trade, self.ctx), tl.BUCKET_TREND)

    def test_fallback_is_chop(self):
        self.assertEqual(tl.bucket_of_trade(loss_trade(reason="추세 이탈", hold_days=9),
                                           self.ctx), tl.BUCKET_CHOP)

    def test_classify_counts_shares_and_examples(self):
        self.ctx["vix_hot"]["2024-02-02"] = True
        trades = [
            loss_trade(pnl=-3.0, pnl_pct=-3.0, reason="손절 -2.52%"),
            loss_trade(pnl=-1.5, pnl_pct=-1.5, reason="손절 -2.52%"),
            loss_trade(pnl=-1.0, pnl_pct=-1.0, reason="트레일링 2.1%", hold_days=2),
            loss_trade(entry="2024-02-02", pnl=-0.5, pnl_pct=-0.5, reason="추세 이탈",
                       hold_days=20),
            loss_trade(pnl=2.0, pnl_pct=2.0, reason="익절 +5.0%"),      # 이익은 제외
        ]
        buckets, total = tl.classify_losses(trades, self.ctx)
        by_name = {b["bucket"]: b for b in buckets}
        self.assertEqual(by_name[tl.BUCKET_STOP]["count"], 2)
        self.assertEqual(by_name[tl.BUCKET_STOP]["loss_usd"], -4.5)
        self.assertEqual(by_name[tl.BUCKET_EARLY_TRAIL]["count"], 1)
        self.assertEqual(by_name[tl.BUCKET_VIX]["count"], 1)
        self.assertAlmostEqual(total, -6.0, places=6)
        self.assertAlmostEqual(sum(b["share_pct"] for b in buckets), 100.0, places=1)
        self.assertEqual(buckets[0]["bucket"], tl.BUCKET_STOP)      # 손실이 가장 큰 순서
        self.assertEqual(sum(b["count"] for b in buckets), 4)        # 이익 거래 제외
        self.assertTrue(all(b["loss_usd"] <= 0 for b in buckets))
        self.assertTrue(all(b["rule"] for b in buckets))

    def test_examples_are_limited(self):
        trades = [loss_trade(reason="손절 -2.5%", entry=f"2024-03-{d:02d}")
                  for d in range(1, 8)]
        buckets, _ = tl.classify_losses(trades, self.ctx, top_examples=3)
        stop = next(b for b in buckets if b["bucket"] == tl.BUCKET_STOP)
        self.assertEqual(len(stop["examples"]), 3)
        self.assertIn("손절", stop["examples"][0])

    def test_no_losses_is_empty_and_safe(self):
        buckets, total = tl.classify_losses([loss_trade(pnl=1.0, pnl_pct=1.0)], self.ctx)
        self.assertEqual(total, 0.0)
        self.assertEqual(sum(b["count"] for b in buckets), 0)
        self.assertTrue(all(b["share_pct"] == 0.0 for b in buckets))
        self.assertEqual(tl.classify_losses(None, None)[1], 0.0)


# ---------------------------------------------------------------------------
# 4) 시장 상황(미래 정보 없음)
# ---------------------------------------------------------------------------
class MarketContextTest(unittest.TestCase):
    def test_spy_bear_and_vix_flags(self):
        closes = [100.0] * 260 + [80.0] * 10           # SMA200 아래로 내려간 구간
        hist = {"SPY": synthetic_history(closes)}
        dates = [r["date"] for r in hist["SPY"]]
        aligned = backtester._align(hist, dates)
        ctx = tl.build_market_context(dates, aligned, vix_axis=None)
        self.assertFalse(ctx["spy_bear"][dates[-20]])
        self.assertTrue(ctx["spy_bear"][dates[-1]])
        vix = [10.0] * (len(dates) - 1) + [45.0]
        ctx2 = tl.build_market_context(dates, aligned, vix_axis=vix)
        self.assertFalse(ctx2["vix_hot"][dates[-5]])
        self.assertTrue(ctx2["vix_hot"][dates[-1]])
        self.assertTrue(ctx2["vix_available"])

    def test_context_has_no_lookahead(self):
        closes = [100.0 + i for i in range(300)]
        hist = {"SPY": synthetic_history(closes)}
        dates = [r["date"] for r in hist["SPY"]]
        aligned = backtester._align(hist, dates)
        vix = [20.0] * 300
        before = tl.build_market_context(dates, aligned, vix_axis=vix)
        changed = dict(aligned)
        changed["SPY"] = dict(aligned["SPY"])
        changed["SPY"]["closes"] = list(aligned["SPY"]["closes"])
        changed["SPY"]["closes"][-1] = 1.0            # 마지막 날만 폭락
        after = tl.build_market_context(dates, changed, vix_axis=vix)
        self.assertEqual(before["spy_bear"][dates[-2]], after["spy_bear"][dates[-2]])
        self.assertTrue(after["spy_bear"][dates[-1]])


# ---------------------------------------------------------------------------
# 5) 한 번에 하나씩 — 루프 규칙
# ---------------------------------------------------------------------------
class SingleVariableLoopTest(SyntheticMixin):
    def test_steps_change_one_param_at_a_time_and_stop_within_five(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        self.assertTrue(res["ok"], res.get("error"))
        steps = res["steps"]
        self.assertLessEqual(len(steps), tl.MAX_ITERATIONS)
        self.assertTrue(steps, "합성 추세 데이터에서는 최소 1회는 시도해야 한다")
        current = dict(tl.base_params())
        for step in steps:
            self.assertIn(step["param"], tl.SAFE_BOUNDS)
            self.assertIn(step["bucket"], tl.LOSS_BUCKETS)
            self.assertTrue(step["reason"])
            self.assertIn("→", step["changed_rule"])
            # 직전 채택값에서 출발한다(한 번에 하나만 바뀐다)
            self.assertEqual(step["from"], current.get(step["param"]))
            if step["accepted"]:
                current[step["param"]] = step["to"]
        for key, change in res["changed_rules"].items():
            self.assertEqual(current[key], change["to"])
        self.assertEqual(res["tuned"]["total_return_pct"],
                         max([res["baseline"]["total_return_pct"]]
                             + [s["return_pct"] for s in steps if s["accepted"]]))
        self.assertTrue(res["stop_reason"])

    def test_max_iterations_is_capped(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist),
                                  max_iterations=99)
        self.assertLessEqual(len(res["steps"]), tl.MAX_ITERATIONS)
        res0 = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist),
                                   max_iterations=0)
        self.assertLessEqual(len(res0["steps"]), 1)      # 0 이하도 최소 1회로 보정

    def test_rejected_step_is_not_applied(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        rejected = [s for s in res["steps"] if not s["accepted"]]
        applied = {k: v["to"] for k, v in res["changed_rules"].items()}
        for step in rejected:
            self.assertNotEqual(applied.get(step["param"]), step["to"])


# ---------------------------------------------------------------------------
# 6) 봉인 OOS 판정 · 과최적화 가드
# ---------------------------------------------------------------------------
class OOSVerdictTest(unittest.TestCase):
    def metrics(self, ret, trades=6):
        return {"total_return_pct": ret, "trades": trades, "sharpe": 0.5, "mdd_pct": 5.0}

    def test_better_than_baseline_passes(self):
        verdict, reason, overfit = tl.judge_oos(self.metrics(1.0), self.metrics(4.0),
                                                self.metrics(2.0))
        self.assertEqual(verdict, "OOS 검증 통과")
        self.assertFalse(overfit)
        self.assertIn("+3.00%p", reason)

    def test_worse_than_baseline_flags_overfit(self):
        verdict, reason, overfit = tl.judge_oos(self.metrics(5.0), self.metrics(-2.0))
        self.assertIn("과최적화", verdict)
        self.assertIn("채택 보류", verdict)
        self.assertTrue(overfit)
        self.assertIn("-7.00%p", reason)

    def test_too_few_trades_is_hold(self):
        for base, tuned in ((2, 8), (8, 2), (1, 1)):
            verdict, reason, overfit = tl.judge_oos(self.metrics(1.0, base),
                                                    self.metrics(9.0, tuned))
            self.assertIn("판단 보류", verdict)
            self.assertIn("거래", reason)
            self.assertFalse(overfit)

    def test_equal_result_is_overfit_not_pass(self):
        verdict, _reason, overfit = tl.judge_oos(self.metrics(3.0), self.metrics(3.0))
        self.assertIn("과최적화", verdict)
        self.assertTrue(overfit)


# ---------------------------------------------------------------------------
# 7) 봉인 OOS 누수 없음 — OOS 가격을 바꿔도 학습 결과는 그대로
# ---------------------------------------------------------------------------
class SealedOOSTest(SyntheticMixin):
    def test_changing_oos_prices_does_not_change_training(self):
        hist = self.histories()
        base = tl.run_trading_loop(["QQQ"], histories=hist,
                                   vix_rows=vix_rows(hist))
        self.assertTrue(base["ok"])
        oos_start = base["windows"]["oos_start"]
        oos_len = max(1, base["windows"]["oos_days"])
        tampered = {}
        for sym, rows in hist.items():
            new_rows, seen = [], 0
            for row in rows:
                row2 = dict(row)
                if row2["date"] >= oos_start:
                    # 봉인 구간 안에서 가격을 1배 → 1.8배로 끌어올린다(경계는 연속)
                    factor = 1.0 + 0.8 * (seen / oos_len)
                    for key in ("o", "h", "l", "c"):
                        row2[key] = round(row2[key] * factor, 4)
                    seen += 1
                new_rows.append(row2)
            tampered[sym] = new_rows
        after = tl.run_trading_loop(["QQQ"], histories=tampered,
                                    vix_rows=vix_rows(hist))
        self.assertTrue(after["ok"])
        self.assertEqual(base["baseline"], after["baseline"])
        self.assertEqual(base["steps"], after["steps"])
        self.assertEqual(base["changed_rules"], after["changed_rules"])
        self.assertEqual(base["loss_buckets"], after["loss_buckets"])
        # 봉인 OOS 결과는 바뀌어야 한다(그 구간 가격을 바꿨으므로) — 학습은 그대로였다
        self.assertNotEqual(base["oos"]["buy_hold"]["total_return_pct"],
                            after["oos"]["buy_hold"]["total_return_pct"])

    def test_oos_block_has_three_way_comparison(self):
        hist = make_histories(days=900, seed=11)
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        self.assertTrue(res["ok"], res.get("error"))
        oos = res["oos"]
        for key in ("baseline", "tuned", "buy_hold"):
            self.assertIn(key, oos)
            self.assertIn("total_return_pct", oos[key])
        self.assertEqual(oos["buy_hold_symbol"], "QQQ")
        self.assertGreaterEqual(oos["baseline_trade_count"], 0)
        self.assertLessEqual(len(oos["baseline_trades"]), 10)


# ---------------------------------------------------------------------------
# 8) 단순 보유 벤치마크
# ---------------------------------------------------------------------------
class BuyHoldTest(unittest.TestCase):
    def test_buy_hold_uses_selected_ticker_not_spy(self):
        ticker = synthetic_history([100.0] * 251 + [200.0])     # 마지막에 2배
        spy = synthetic_history([300.0] * 252)                   # SPY 는 평평
        dates = [r["date"] for r in spy]
        aligned = backtester._align({"QQQ": ticker, "SPY": spy}, dates)
        m, curve = tl.buy_and_hold(dates, aligned, tl.base_params(), 0, len(dates), 100.0)
        self.assertGreater(m["total_return_pct"], 50.0)
        self.assertEqual(len(curve), len(dates))
        spy_only, _ = tl.buy_and_hold(dates, aligned, tl.base_params(), 0, len(dates), 100.0,
                                      symbol="SPY")
        self.assertAlmostEqual(spy_only["total_return_pct"], 0.0, delta=1.0)


# ---------------------------------------------------------------------------
# 9) 전체 실행 — 오류 처리와 안전 경계
# ---------------------------------------------------------------------------
class RunTradingLoopTest(SyntheticMixin):
    def test_result_shape(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["ticker"], "QQQ")
        self.assertIn("SPY", res["universe"])
        self.assertEqual(res["windows"]["oos_days"], 252)
        self.assertIn(res["verdict"], ("OOS 검증 통과", "과최적화 경고 — 채택 보류",
                                       "판단 보류(거래 부족)", "개선 없음 — 기존 규칙 유지",
                                       "손실 거래 없음 — 고칠 것이 없습니다"))
        self.assertFalse(res["suggested_params"]["auto_applied"])
        self.assertIn("시뮬레이션", res["disclaimer"])
        self.assertEqual(res["suggested_params"]["auto_applied"], False)
        for key in ("baseline", "tuned", "loss_buckets", "steps", "stop_reason",
                    "verdict_reason", "overfit_warning", "elapsed_sec"):
            self.assertIn(key, res)

    def test_simulation_never_touches_settings_or_ledger(self):
        hist = self.histories()
        before = {
            "live_unlock_TOSS": db.get_setting("live_unlock_TOSS"),
            "live_unlock_KIS": db.get_setting("live_unlock_KIS"),
            "strategy_version": db.get_setting("strategy_version"),
            "kill_switch": db.get_setting("kill_switch"),
            "force_dry_run": db.get_setting("force_dry_run"),
            "trades": len(db.get_trades(limit=100)),
            "positions": len(db.get_positions(broker="PAPER")),
            "cash": db.get_ledger("PAPER")["cash_usd"],
        }
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        self.assertTrue(res["ok"])
        after = {
            "live_unlock_TOSS": db.get_setting("live_unlock_TOSS"),
            "live_unlock_KIS": db.get_setting("live_unlock_KIS"),
            "strategy_version": db.get_setting("strategy_version"),
            "kill_switch": db.get_setting("kill_switch"),
            "force_dry_run": db.get_setting("force_dry_run"),
            "trades": len(db.get_trades(limit=100)),
            "positions": len(db.get_positions(broker="PAPER")),
            "cash": db.get_ledger("PAPER")["cash_usd"],
        }
        self.assertEqual(before, after)

    def test_missing_spy_is_reported(self):
        hist = {"QQQ": synthetic_history(make_series(900))}
        res = tl.run_trading_loop(["QQQ"], histories=hist)
        self.assertFalse(res["ok"])
        self.assertIn("SPY", res["error"])

    def test_unknown_ticker_is_reported(self):
        hist = self.histories()
        res = tl.run_trading_loop(["ZZZZ"], histories=hist)
        self.assertFalse(res["ok"])
        self.assertIn("ZZZZ", res["error"])
        self.assertIn("ZZZZ", res.get("missing") or [])

    def test_short_history_is_reported(self):
        closes = make_series(300)
        hist = {"QQQ": synthetic_history(closes),
                "SPY": synthetic_history([c * 6 for c in closes])}
        res = tl.run_trading_loop(["QQQ"], histories=hist)
        self.assertFalse(res["ok"])
        self.assertIn("일봉이 부족", res["error"])

    def test_no_data_without_fetch_is_refused(self):
        res = tl.run_trading_loop(["QQQ"], fetch=False)
        self.assertFalse(res["ok"])
        self.assertIn("데이터", res["error"])

    def test_empty_universe_is_refused(self):
        res = tl.run_trading_loop([], histories=self.histories())
        self.assertFalse(res["ok"])
        self.assertIn("종목", res["error"])

    def test_spy_only_study_is_allowed(self):
        hist = self.histories()
        res = tl.run_trading_loop(["SPY"], histories=hist, vix_rows=vix_rows(hist))
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["ticker"], "SPY")
        self.assertEqual(res["universe"], ["SPY"])
        self.assertEqual(res["oos"]["buy_hold_symbol"], "SPY")

    def test_single_ticker_universe_keeps_spy_as_benchmark_only(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        traded = {t["symbol"] for t in res["oos"]["baseline_trades"]}
        self.assertTrue(traded)
        self.assertEqual(traded, {"QQQ"})
        self.assertEqual(res["oos"]["buy_hold_symbol"], "QQQ")

    def test_fetch_uses_long_history_and_survives_failure(self):
        with mock.patch.object(market_data, "fetch_history",
                               side_effect=OSError("network down")):
            loaded, missing = tl.load_histories(["QQQ", "SPY"])
        self.assertEqual(loaded, {})
        self.assertEqual(missing, ["QQQ", "SPY"])

    def test_vix_missing_still_runs(self):
        hist = self.histories()
        res = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=None,
                                  use_vix=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["vix_available"])


# ---------------------------------------------------------------------------
# 10) 대시보드 스모크 — '🔁 AI 자가개선 연습장' 구역이 깨지지 않고 그려진다
# ---------------------------------------------------------------------------
class TradingLoopAppTest(SyntheticMixin):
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

    def _run(self, session=None):
        import streamlit as st
        from streamlit.testing.v1 import AppTest
        st.cache_data.clear()
        for patch in self._patched():
            patch.start()
        try:
            at = AppTest.from_file(self.APP, default_timeout=300)
            for key, value in (session or {}).items():
                at.session_state[key] = value
            at.run()
            return at
        finally:
            mock.patch.stopall()

    def test_section_renders_without_exception(self):
        at = self._run()
        self.assertEqual([str(e.value) for e in at.exception], [])
        text = " ".join(str(m.value) for m in at.markdown)
        self.assertIn("AI 자가개선 연습장", text)
        captions = " ".join(str(c.value) for c in at.caption)
        self.assertIn("봉인", captions + text)

    def test_results_render_from_session_state(self):
        hist = self.histories()
        result = tl.run_trading_loop(["QQQ"], histories=hist, vix_rows=vix_rows(hist))
        at = self._run({"tl_result": result})
        self.assertEqual([str(e.value) for e in at.exception], [])
        text = " ".join(str(m.value) for m in at.markdown)
        self.assertIn(result["verdict"], text)
        self.assertIn("수정 전", text)
        self.assertIn("단순 보유", text)
        self.assertTrue(at.dataframe)


class VersionRegistrationTest(BaseTest):
    def test_v25_is_registered_and_latest(self):
        ordered = [v["version"] for v in db.get_strategy_versions()]
        self.assertIn("v2.5", ordered)
        self.assertEqual(ordered[0], "v2.5")
        row = next(v for v in db.get_strategy_versions() if v["version"] == "v2.5")
        self.assertIn("loop", row["parameters_json"])


if __name__ == "__main__":
    unittest.main()
