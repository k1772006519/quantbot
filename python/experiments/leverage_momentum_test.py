#!/usr/bin/env python3
"""TQQQ·SOXL 포함 고모멘텀 전략 모의 테스트 (독립 시뮬레이터)
================================================================
- 실운용 DB(quant-bot/data/trading.db)와 매일 08:00 실행 코드(engine.py, report.py)는
  건드리지 않는다. 이 파일은 읽기 전용 참고(시세 수집 market_data, 기준선 backtester)만 쓴다.
- 데이터: Yahoo 일봉(10년 요청, 워밍업 포함) → 거래 구간 2021-12-02 ~ 2026-12-01
- 비용: 편도 수수료 0.10% + 슬리피지 0.10% (backtester 기본값과 동일)
- 체결: 기본은 신호 당일 종가 체결(기존 백테스터와 같은 가정). next_open 민감도 별도.
- 초기 자금: $110.81 (2026-12-02 PAPER 계좌 실측 총자산)
- 분할: 앞 42개월(IS, 2021-12-02~2025-06-01) / 뒤 18개월(OOS, 2025-06-02~2026-12-01)

실행:  python3 experiments/leverage_momentum_test.py
출력:  experiments/leverage_momentum_result.json  (+ 콘솔 요약표)
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import market_data  # noqa: E402
import backtester  # noqa: E402

# --------------------------------------------------------------------------
# 설정
# --------------------------------------------------------------------------
WINDOW_START = "2021-12-02"
WINDOW_END = "2026-12-01"
WARMUP_START = "2020-06-01"      # SMA200·60일 모멘텀 워밍업
SPLIT_DATE = "2025-06-02"        # 5년 중 앞 42개월 / 뒤 18개월
INITIAL_CASH = 110.81
FEE_BPS = 10.0                   # 편도 0.10%
SLIP_BPS = 10.0                  # 편도 0.10%

BASE_UNIVERSE = ["SPY", "QQQ", "SCHD", "SOXX", "AAPL", "NVDA", "MSFT", "TLT", "GLD"]

# 안 A: 기존 유니버스 + TQQQ·SOXL
A_UNIVERSE = BASE_UNIVERSE + ["TQQQ", "SOXL"]
A_PARAMS = {
    "max_positions": 5,
    "per_position_cap": 0.25,
    "leverage_cap": 0.30,        # TQQQ+SOXL 합산 비중 상한
    "risk_per_trade": 0.03,
    "atr_mult": 2.0,             # 초기 손절 = 트레일링 = 2.0×ATR
    "atr_period": 14,
}

# 안 B: 듀얼 모멘텀 + 방어 스위칭
B_UNIVERSE = ["QQQ", "SOXX", "TQQQ", "SOXL", "GLD", "TLT"]
B_PARAMS = {
    "top_n": 2,
    "w20": 0.5,
    "w60": 0.5,
    "vix_level": 25.0,
    "defense_assets": ["GLD", "TLT"],
}

# 안 C: 공격적 고모멘텀 (레버리지 60% 상한)
C_UNIVERSE = ["TQQQ", "SOXL", "NVDA", "SOXX"]
C_PARAMS = {
    "max_positions": 2,
    "per_position_cap": 0.30,
    "leverage_cap": 0.60,
    "breakout_days": 20,
    "fixed_stop": 0.07,
    "atr_stop_mult": 1.5,
    "atr_trail_mult": 2.5,
    "atr_period": 14,
}

LEV_ETFS = {"TQQQ", "SOXL"}


# --------------------------------------------------------------------------
# 데이터
# --------------------------------------------------------------------------
def load_data(symbols):
    """심볼별 [{date,o,h,l,c,v}] → (dates, data) 정렬·정합.

    워밍업 구간(WARMUP_START~)부터 WINDOW_END까지. 결측은 직전 종가로 채우고
    결측 비율을 반환해 보고서에 남긴다.
    """
    raw = {}
    for sym in dict.fromkeys(symbols):
        # use_cache=False: market_data 의 디스크 캐시는 기간(range)을 키에 넣지 않아
        # 2y/5y 캐시가 10y 요청에 그대로 쓰일 수 있다. 워밍업 구간이 잘리지 않게 직접 받는다.
        rows = market_data.fetch_history(sym, range_="10y", use_cache=False)
        if not rows:
            raise SystemExit(f"{sym} 시세 수집 실패: {market_data.last_error('history:' + sym)}")
        raw[sym] = [r for r in rows if WARMUP_START <= r["date"] <= WINDOW_END]
        if not raw[sym]:
            raise SystemExit(f"{sym} 구간 데이터 없음")
    dates = sorted({r["date"] for r in raw["SPY"] if r["date"] >= WARMUP_START})
    data = {}
    gaps = {}
    for sym, rows in raw.items():
        by_date = {r["date"]: r for r in rows}
        closes, opens, highs, lows = [], [], [], []
        last_c = None
        missing = 0
        for d in dates:
            r = by_date.get(d)
            if r and r.get("c"):
                last_c = r["c"]
                closes.append(r["c"])
                opens.append(r.get("o") or r["c"])
                highs.append(r.get("h") or r["c"])
                lows.append(r.get("l") or r["c"])
            else:
                # 결측: 직전 종가로 채움(거래는 그날 하지 않음 — 아래 None 표시용 아님)
                missing += 1
                closes.append(last_c)
                opens.append(last_c)
                highs.append(last_c)
                lows.append(last_c)
        data[sym] = {"c": closes, "o": opens, "h": highs, "l": lows}
        gaps[sym] = missing
    return dates, data, gaps


# --------------------------------------------------------------------------
# 지표
# --------------------------------------------------------------------------
def sma_series(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v if v is not None else 0.0
        if i >= n:
            s -= vals[i - n] if vals[i - n] is not None else 0.0
        if i >= n - 1 and all(v is not None for v in vals[i - n + 1:i + 1]):
            out[i] = s / n
    return out


def ema_series(vals, n):
    out = [None] * len(vals)
    k = 2.0 / (n + 1)
    prev = None
    seed = []
    for i, v in enumerate(vals):
        if v is None:
            out[i] = prev
            continue
        if prev is None:
            seed.append(v)
            if len(seed) < n:
                out[i] = None
                continue
            prev = sum(seed) / len(seed)
            out[i] = prev
            continue
        prev = v * k + prev * (1 - k)
        out[i] = prev
    return out


def atr_series(highs, lows, closes, n=14):
    trs = [None] * len(closes)
    for i in range(len(closes)):
        if i == 0 or None in (highs[i], lows[i], closes[i - 1]):
            trs[i] = None
            continue
        trs[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                     abs(lows[i] - closes[i - 1]))
    out = [None] * len(closes)
    for i in range(len(closes)):
        w = trs[max(0, i - n + 1):i + 1]
        if len(w) == n and all(v is not None for v in w):
            out[i] = sum(w) / n
    return out


def ret_n(closes, i, n):
    if i - n < 0 or not closes[i] or not closes[i - n]:
        return None
    return closes[i] / closes[i - n] - 1.0


def highest_prior(highs, i, n):
    if i - n < 0:
        return None
    w = highs[i - n:i]
    if any(v is None for v in w):
        return None
    return max(w)


def build_indicators(data):
    ind = {}
    for sym, d in data.items():
        ind[sym] = {
            "sma50": sma_series(d["c"], 50),
            "sma200": sma_series(d["c"], 200),
            "ema10": ema_series(d["c"], 10),
            "ema30": ema_series(d["c"], 30),
            "atr14": atr_series(d["h"], d["l"], d["c"], 14),
        }
    return ind


# --------------------------------------------------------------------------
# 포트폴리오 장부
# --------------------------------------------------------------------------
class Book:
    """현금·포지션·거래기록. 체결가는 슬리피지 반영, 수수료는 편도 부과."""

    def __init__(self, dates, data, cash=INITIAL_CASH, fee_bps=FEE_BPS, slip_bps=SLIP_BPS,
                 fill_mode="close"):
        self.dates = dates
        self.data = data
        self.cash = float(cash)
        self.fee = fee_bps / 10000.0
        self.slip = slip_bps / 10000.0
        self.fill_mode = fill_mode
        self.pos = {}          # sym -> dict
        self.pending = []      # next_open 모드 대기 주문
        self.trades = []
        self.curve = []        # (date, equity)
        self.costs = {"fee": 0.0, "slippage": 0.0}
        self.held_days = 0

    # -- 가격 -------------------------------------------------------
    def close(self, sym, i):
        return self.data[sym]["c"][i]

    def equity(self, i):
        v = self.cash
        for s, p in self.pos.items():
            px = self.close(s, i) or p["avg"]
            v += p["qty"] * px
        return v

    def lev_value(self, i, symbols=LEV_ETFS):
        return sum(p["qty"] * (self.close(s, i) or p["avg"])
                   for s, p in self.pos.items() if s in symbols)

    # -- 체결 -------------------------------------------------------
    def _buy_at(self, sym, px, usd, date, i, reason):
        if not px or usd < 1.0 or sym in self.pos:
            return False
        eff = px * (1 + self.slip)
        notional = min(usd, self.cash / (1 + self.fee))
        qty = notional / eff
        if qty <= 0:
            return False
        fee = qty * eff * self.fee
        self.cash -= qty * eff + fee
        self.costs["fee"] += fee
        self.costs["slippage"] += qty * px * self.slip
        self.pos[sym] = {"qty": qty, "avg": eff, "cost": qty * eff + fee, "peak": px,
                         "stop": None, "entry_date": date, "entry_idx": i, "reason": reason}
        return True

    def _sell_at(self, sym, px, date, i, reason):
        p = self.pos.pop(sym, None)
        if p is None or not px:
            return False
        eff = px * (1 - self.slip)
        gross = p["qty"] * eff
        fee = gross * self.fee
        self.cash += gross - fee
        self.costs["fee"] += fee
        self.costs["slippage"] += p["qty"] * px * self.slip
        pnl = (gross - fee) - p["cost"]
        self.trades.append({
            "sym": sym, "entry_date": p["entry_date"], "exit_date": date,
            "entry_px": round(p["avg"], 4), "exit_px": round(eff, 4),
            "qty": round(p["qty"], 4), "pnl": round(pnl, 4),
            "pnl_pct": round(pnl / p["cost"] * 100, 2) if p["cost"] else 0.0,
            "hold_days": i - p["entry_idx"], "reason": reason,
        })
        return True

    def buy(self, sym, i, usd, reason="entry"):
        if self.fill_mode == "close":
            return self._buy_at(sym, self.close(sym, i), usd, self.dates[i], i, reason)
        self.pending.append(("buy", sym, usd, reason))
        return True

    def sell(self, sym, i, reason="exit"):
        if self.fill_mode == "close":
            return self._sell_at(sym, self.close(sym, i), self.dates[i], i, reason)
        self.pending.append(("sell", sym, None, reason))
        return True

    def flush(self, i):
        """전일 결정분을 오늘 시가에 체결(next_open 모드)."""
        if not self.pending:
            return
        acts, self.pending = self.pending, []
        for kind, sym, usd, reason in acts:
            px = self.data[sym]["o"][i] or self.close(sym, i)
            if kind == "buy":
                self._buy_at(sym, px, usd, self.dates[i], i, reason)
            else:
                self._sell_at(sym, px, self.dates[i], i, reason)

    def mark(self, i):
        self.curve.append((self.dates[i], self.equity(i)))
        if self.pos:
            self.held_days += 1


# --------------------------------------------------------------------------
# 안 A — 추세 추종 + 레버리지 30% 제한
# --------------------------------------------------------------------------
class StrategyA:
    def __init__(self, params=A_PARAMS):
        self.p = params
        self.name = "A"

    def step(self, book, i, ind):
        p = self.p
        spy_c = book.close("SPY", i)
        spy_sma = ind["SPY"]["sma200"][i]
        bull = bool(spy_c and spy_sma and spy_c > spy_sma)

        # 1) 트레일링/손절 (min_hold_days 동안은 유예 — v2.0식 휩쏘 억제)
        for sym in list(book.pos):
            row = ind[sym]
            px = book.close(sym, i)
            atr = row["atr14"][i]
            if not px:
                continue
            pos = book.pos[sym]
            pos["peak"] = max(pos["peak"], px)
            if atr:
                pos["stop"] = max(pos["stop"] or 0.0, pos["peak"] - p["atr_mult"] * atr)
            if i - pos["entry_idx"] < int(p.get("min_hold_days") or 0):
                continue
            if pos["stop"] and px <= pos["stop"]:
                book.sell(sym, i, "ATR트레일")
                continue
            # 약세장: 평가손실 포지션만 정리(추세 훼손 방어)
            if not bull and px < pos["avg"]:
                book.sell(sym, i, "레짐청산")

        if not bull:
            return

        eq = book.equity(i)
        slots = p["max_positions"] - len(book.pos)
        if slots <= 0:
            return

        cands = []
        for sym in A_UNIVERSE:
            if sym in book.pos:
                continue
            row = ind[sym]
            e10, e30, s50 = row["ema10"][i], row["ema30"][i], row["sma50"][i]
            px = book.close(sym, i)
            m20 = ret_n(book.data[sym]["c"], i, 20)
            if None in (e10, e30, s50, px) or m20 is None:
                continue
            if e10 > e30 and px > e10 and px > s50:
                cands.append((m20, sym))
        cands.sort(reverse=True)

        for _m20, sym in cands:
            if slots <= 0:
                break
            atr = ind[sym]["atr14"][i]
            px = book.close(sym, i)
            if not atr or not px:
                continue
            stop_dist = p["atr_mult"] * atr
            if stop_dist <= 0:
                continue
            usd = eq * p["risk_per_trade"] / (stop_dist / px)
            usd = min(usd, eq * p["per_position_cap"], book.cash * 0.995)
            if sym in LEV_ETFS:
                room = p["leverage_cap"] * eq - book.lev_value(i)
                usd = min(usd, room)
            if usd < 5.0:
                continue
            if book.buy(sym, i, usd, "추세진입"):
                slots -= 1


# --------------------------------------------------------------------------
# 안 B — 듀얼 모멘텀 + 방어 스위칭 (주 1회 리밸런스)
# --------------------------------------------------------------------------
class StrategyB:
    def __init__(self, params=B_PARAMS):
        self.p = params
        self.name = "B"
        self.last_week = None
        self.last_target = None

    def _target(self, book, i, ind):
        p = self.p
        spy_c = book.close("SPY", i)
        spy_sma = ind["SPY"]["sma200"][i]
        vix = book.data.get("^VIX", {}).get("c", [None] * len(book.dates))[i]
        bear = bool(spy_c and spy_sma and spy_c < spy_sma)
        fear = bool(vix and vix > p["vix_level"])
        if bear or fear:
            best, best_m = None, None
            for sym in p["defense_assets"]:
                m = ret_n(book.data[sym]["c"], i, 20)
                s50 = ind[sym]["sma50"][i]
                px = book.close(sym, i)
                if m is None or not s50 or not px or px <= s50:
                    continue
                if best_m is None or m > best_m:
                    best, best_m = sym, m
            return {best: 1.0} if best else {}
        scored = []
        for sym in B_UNIVERSE:
            r20 = ret_n(book.data[sym]["c"], i, 20)
            r60 = ret_n(book.data[sym]["c"], i, 60)
            if r20 is None or r60 is None or r20 <= 0 or r60 <= 0:
                continue
            scored.append((p["w20"] * r20 + p["w60"] * r60, sym))
        scored.sort(reverse=True)
        picks = [s for _sc, s in scored[:p["top_n"]]]
        if not picks:
            return {}
        w = 1.0 / len(picks)
        cap = p.get("lev_weight_cap")
        out = {}
        for s in picks:
            out[s] = min(w, cap) if (cap and s in LEV_ETFS) else w
        return out

    def step(self, book, i, ind):
        d = book.dates[i]
        week = datetime.strptime(d, "%Y-%m-%d").isocalendar()[:2]
        if week == self.last_week:
            return
        self.last_week = week
        target = self._target(book, i, ind)
        if target == self.last_target:
            return
        self.last_target = target
        eq = book.equity(i)
        # 보유 중인데 목표에 없으면 청산
        for sym in list(book.pos):
            if sym not in target:
                book.sell(sym, i, "로테이션")
        for sym, w in target.items():
            px = book.close(sym, i)
            if not px:
                continue
            cur = book.pos.get(sym)
            cur_val = cur["qty"] * px if cur else 0.0
            want = w * eq
            diff = want - cur_val
            if diff > max(5.0, eq * 0.05):
                book.buy(sym, i, min(diff, book.cash * 0.995), "모멘텀")
            elif diff < -max(5.0, eq * 0.05) and cur:
                book.sell(sym, i, "비중축소")


# --------------------------------------------------------------------------
# 안 C — 공격적 고모멘텀 (돌파 진입 + 빠른 손절, 레버리지 60%)
# --------------------------------------------------------------------------
class StrategyC:
    def __init__(self, params=C_PARAMS, regime_gate=False):
        self.p = params
        self.regime_gate = regime_gate
        self.name = "C" if not regime_gate else "C_regime"

    def step(self, book, i, ind):
        p = self.p
        # 1) 손절·트레일
        for sym in list(book.pos):
            px = book.close(sym, i)
            atr = ind[sym]["atr14"][i]
            if not px:
                continue
            pos = book.pos[sym]
            pos["peak"] = max(pos["peak"], px)
            if pos["stop"] and px <= pos["stop"]:
                book.sell(sym, i, "빠른손절" if pos["stop"] < pos["avg"] * 0.999 else "ATR트레일")
                continue
            if atr:
                trail = pos["peak"] - p["atr_trail_mult"] * atr
                pos["stop"] = max(pos["stop"] or 0.0, trail)

        if self.regime_gate:
            spy_c = book.close("SPY", i)
            spy_sma = ind["SPY"]["sma200"][i]
            if not (spy_c and spy_sma and spy_c > spy_sma):
                return

        eq = book.equity(i)
        slots = p["max_positions"] - len(book.pos)
        if slots <= 0:
            return
        cands = []
        for sym in C_UNIVERSE:
            if sym in book.pos:
                continue
            px = book.close(sym, i)
            hi = highest_prior(book.data[sym]["h"], i, p["breakout_days"])
            m20 = ret_n(book.data[sym]["c"], i, 20)
            atr = ind[sym]["atr14"][i]
            if None in (px, hi, m20) or not atr:
                continue
            if px > hi and m20 > 0:
                cands.append((m20, sym))
        cands.sort(reverse=True)
        for _m20, sym in cands:
            if slots <= 0:
                break
            px = book.close(sym, i)
            atr = ind[sym]["atr14"][i]
            if not px or not atr:
                continue
            usd = min(eq * p["per_position_cap"], book.cash * 0.995)
            if sym in LEV_ETFS:
                room = p["leverage_cap"] * eq - book.lev_value(i)
                usd = min(usd, room)
            if usd < 5.0:
                continue
            if book.buy(sym, i, usd, "돌파진입"):
                stop_dist = min(p["fixed_stop"] * px, p["atr_stop_mult"] * atr)
                book.pos[sym]["stop"] = px - stop_dist
                slots -= 1


# --------------------------------------------------------------------------
# 실행기
# --------------------------------------------------------------------------
def run(strategy, dates, data, ind, start_idx, fill_mode="close", cash=INITIAL_CASH):
    book = Book(dates, data, cash=cash, fill_mode=fill_mode)
    # 시작 시점 이후에만 매매한다.
    for i in range(start_idx, len(dates)):
        if fill_mode == "next_open":
            book.flush(i)
        elif book.pending:
            book.pending.clear()
        strategy.step(book, i, ind)
        book.mark(i)
    return book


# --------------------------------------------------------------------------
# 지표 계산
# --------------------------------------------------------------------------
def max_drawdown(curve):
    peak = curve[0] if curve else 0.0
    mdd = 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, (peak - v) / peak)
    return mdd * 100


def monthly_returns(curve_dates, curve):
    """월말 종가 기준 월 수익률."""
    out = []
    cur_month = curve_dates[0][:7]
    start_val = curve[0]
    last_val = curve[0]
    for d, v in zip(curve_dates[1:], curve[1:]):
        m = d[:7]
        if m != cur_month:
            out.append((cur_month, last_val / start_val - 1.0))
            cur_month = m
            start_val = last_val
        last_val = v
    out.append((cur_month, last_val / start_val - 1.0))
    return out


def metrics(dates, curve, trades, initial_cash):
    if len(curve) < 2:
        return {"days": len(curve)}
    total = (curve[-1] / initial_cash - 1.0) * 100
    years = (len(curve) - 1) / 252.0
    cagr = ((curve[-1] / initial_cash) ** (1 / years) - 1) * 100 if years > 0 and curve[-1] > 0 else 0.0
    rets = [curve[i] / curve[i - 1] - 1 for i in range(1, len(curve)) if curve[i - 1]]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    std = math.sqrt(var)
    sharpe = (mean / std) * math.sqrt(252) if std > 1e-12 else 0.0
    down = [r for r in rets if r < 0]
    dstd = math.sqrt(sum(r * r for r in down) / len(down)) if down else 0.0
    sortino = (mean / dstd) * math.sqrt(252) if dstd > 1e-12 else 0.0
    mdd = max_drawdown(curve)
    calmar = cagr / mdd if mdd > 1e-9 else 0.0
    months = monthly_returns(dates, curve)
    mrets = [r for _m, r in months]
    avg_month = sum(mrets) / len(mrets) * 100 if mrets else 0.0
    win_months = sum(1 for r in mrets if r > 0)
    closed = [t for t in trades if t.get("pnl") is not None]
    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] <= 0]
    gw = sum(t["pnl"] for t in wins)
    gl = -sum(t["pnl"] for t in losses)
    pf = (gw / gl) if gl > 1e-9 else (99.0 if gw > 0 else 0.0)
    return {
        "days": len(curve),
        "start": dates[0], "end": dates[-1],
        "total_return_pct": round(total, 2),
        "cagr_pct": round(cagr, 2),
        "avg_month_pct": round(avg_month, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "mdd_pct": round(mdd, 2),
        "profit_factor": round(pf, 2),
        "win_rate_pct": round(len(wins) / len(closed) * 100, 1) if closed else 0.0,
        "trades": len(closed),
        "best_month_pct": round(max(mrets) * 100, 2) if mrets else 0.0,
        "worst_month_pct": round(min(mrets) * 100, 2) if mrets else 0.0,
        "positive_months": f"{win_months}/{len(mrets)}",
        "avg_hold_days": round(sum(t["hold_days"] for t in closed) / len(closed), 1) if closed else 0.0,
        "final_equity": round(curve[-1], 2),
    }


def slice_curve(book_dates, book_curve, lo_date, hi_date):
    idx = [k for k, d in enumerate(book_dates) if lo_date <= d <= hi_date]
    if not idx:
        return [], []
    return [book_dates[k] for k in idx], [book_curve[k] for k in idx]


# --------------------------------------------------------------------------
# 기준선(v2.0 로직) — 기존 백테스터 재사용 (읽기 전용)
# --------------------------------------------------------------------------
def baseline_v20(dates, data, start_idx, cash=INITIAL_CASH, universe=None):
    """기존 backtester 코어로 v2.0(균형형) 로직을 같은 기간에 돌린다.

    파라미터는 work/qb_v14/iseval.py 의 V13_PARAMS + V14 + V17_OVERRIDES + V20_OVERRIDES
    (= 실운용 엔진 v2.0 확정값). 같은 설정으로 2021-01-04~2026-04-10 을 돌리면
    보고된 +111.24% / MDD 21.76% 와 ±8%p 안에서 재현된다(이 환경 데이터 기준 +119.3%).
    """
    v13 = {"fast": 10, "slow": 30, "ma_type": "ema", "confirm_period": 50,
           "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
           "trailing_stop_pct": 0.0, "stop_loss_pct": None,
           "trend_exit_requires_loss": True, "max_positions": 4, "alloc_ratio": 0.25,
           "rsi_period": 14, "rsi_overbought": 75.0, "max_gap_pct": 4.5,
           "fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS, "min_hold_days": 0, "cooldown_days": 0}
    cfg = dict(backtester.DEFAULT_PARAMS)
    cfg.update(v13)
    cfg.update({"risk_per_trade_pct": 2.5, "portfolio_heat_pct": 5.0,
                "regime_filter": "spy_sma", "regime_period": 200,
                "regime_block_entries": False, "regime_defensive": True,
                "regime_trail_mult": 2.0})
    cfg.update(backtester.V17_OVERRIDES)
    cfg.update(backtester.V20_OVERRIDES)
    symbols = list(universe or BASE_UNIVERSE)
    aligned = {s: {"closes": data[s]["c"], "opens": data[s]["o"],
                   "highs": data[s]["h"], "lows": data[s]["l"]} for s in symbols}
    aux = {"vix": data["^VIX"]["c"]} if "^VIX" in data else None
    return backtester._simulate(dates, aligned, cfg, True, cash, start_idx, aux=aux)


# --------------------------------------------------------------------------
# 메인
# --------------------------------------------------------------------------
def main():
    symbols = list(dict.fromkeys(A_UNIVERSE + B_UNIVERSE + C_UNIVERSE + ["^VIX"]))
    dates, data, gaps = load_data(symbols)
    ind = build_indicators(data)
    win_start = dates.index(WINDOW_START) if WINDOW_START in dates else next(
        k for k, d in enumerate(dates) if d >= WINDOW_START)
    win_end = max(k for k, d in enumerate(dates) if d <= WINDOW_END)
    dates = dates[:win_end + 1]
    data = {s: {k: v[:win_end + 1] for k, v in d.items()} for s, d in data.items()}
    ind = {s: {k: v[:win_end + 1] for k, v in d.items()} for s, d in ind.items()}
    split_idx = next(k for k, d in enumerate(dates) if d >= SPLIT_DATE)

    # 데이터 정합성: 분할/조정 이상치 점검(일간 ±40% 초과)
    anomalies = {}
    for s in symbols:
        c = data[s]["c"]
        bad = [(dates[k], round(c[k] / c[k - 1] - 1, 4)) for k in range(1, len(c))
               if c[k] and c[k - 1] and abs(c[k] / c[k - 1] - 1) > 0.40]
        if bad:
            anomalies[s] = bad[:5]

    results = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window": {"start": dates[win_start], "end": dates[-1], "bars": len(dates) - win_start,
                   "is": [dates[win_start], dates[split_idx - 1]],
                   "oos": [dates[split_idx], dates[-1]]},
        "data_gaps_filled": gaps,
        "anomalies_gt40pct": anomalies,
        "cost_model": {"fee_bps_oneway": FEE_BPS, "slippage_bps_oneway": SLIP_BPS,
                       "fill": "signal-day close (next_open sensitivity for A)"},
        "initial_cash": INITIAL_CASH,
        "strategies": {},
        "sensitivity": {},
        "benchmarks": {},
    }

    def record(key, book, note=""):
        cd = [d for d, _ in book.curve]
        cv = [v for _, v in book.curve]
        full = metrics(cd, cv, book.trades, INITIAL_CASH)
        is_d, is_v = slice_curve(cd, cv, cd[0], dates[split_idx - 1])
        oos_d, oos_v = slice_curve(cd, cv, dates[split_idx], cd[-1])
        is_m = metrics(is_d, is_v, [t for t in book.trades if t["exit_date"] <= dates[split_idx - 1]],
                       is_v[0] if is_v else INITIAL_CASH)
        oos_m = metrics(oos_d, oos_v, [t for t in book.trades if t["exit_date"] > dates[split_idx - 1]],
                        oos_v[0] if oos_v else INITIAL_CASH)
        # 2022년 방어력
        y22_d, y22_v = slice_curve(cd, cv, "2022-01-01", "2022-12-31")
        prev = [v for d, v in book.curve if d < "2022-01-01"]
        base = prev[-1] if prev else (y22_v[0] if y22_v else INITIAL_CASH)
        y22 = {
            "return_pct": round((y22_v[-1] / base - 1) * 100, 2) if y22_v else None,
            "mdd_pct": round(max_drawdown(y22_v), 2) if y22_v else None,
        }
        l12_d, l12_v = slice_curve(cd, cv, "2025-12-02", cd[-1])
        l12 = metrics(l12_d, l12_v,
                      [t for t in book.trades if t["exit_date"] >= "2025-12-02"],
                      l12_v[0]) if l12_v else {}
        results["strategies"][key] = {
            "note": note, "full": full, "is": is_m, "oos": oos_m, "last12m": l12,
            "y2022": y22,
            "monthly_pct": {m: round(v * 100, 2) for m, v in monthly_returns(cd, cv)},
            "costs_usd": round(book.costs["fee"] + book.costs["slippage"], 2),
            "trades": book.trades,
        }
        return results["strategies"][key]

    # --- 안 A
    bookA = run(StrategyA(), dates, data, ind, win_start)
    recA = record("A", bookA, "추세 추종 + TQQQ/SOXL 30% 상한 + ATR2.0 트레일")

    # --- 안 B
    bookB = run(StrategyB(), dates, data, ind, win_start)
    record("B", bookB, "듀얼 모멘텀 상위2 + SPY<SMA200·VIX>25 방어 스위칭")

    # --- 안 C
    bookC = run(StrategyC(), dates, data, ind, win_start)
    record("C", bookC, "돌파 진입 + 빠른 손절(-7%/1.5ATR), 레버리지 60% 상한")

    # --- 기준선 v2.0 (기존 유니버스, 기존 코드)
    try:
        m20, curve20, trades20 = baseline_v20(dates, data, win_start)
        cd = dates[win_start:]
        b_full = metrics(cd, curve20, trades20, INITIAL_CASH)
        is_d, is_v = slice_curve(cd, curve20, cd[0], dates[split_idx - 1])
        oos_d, oos_v = slice_curve(cd, curve20, dates[split_idx], dates[-1])
        prev = [v for d, v in zip(cd, curve20) if d < "2022-01-01"]
        y22_v = [v for d, v in zip(cd, curve20) if "2022-01-01" <= d <= "2022-12-31"]
        results["benchmarks"]["v20_baseline"] = {
            "note": "기존 backtester v2.0 로직(균형형 기준선, TQQQ/SOXL 미포함)",
            "full": b_full,
            "is": metrics(is_d, is_v,
                          [t for t in trades20 if str(t.get("exit", "")) <= dates[split_idx - 1]],
                          is_v[0]),
            "oos": metrics(oos_d, oos_v,
                           [t for t in trades20 if str(t.get("exit", "")) > dates[split_idx - 1]],
                           oos_v[0]),
            "y2022": {"return_pct": round((y22_v[-1] / prev[-1] - 1) * 100, 2) if y22_v and prev else None,
                      "mdd_pct": round(max_drawdown(y22_v), 2) if y22_v else None},
            "last12m": metrics(*slice_curve(cd, curve20, "2025-12-02", dates[-1]), [],
                              [v for d, v in zip(cd, curve20) if d >= "2025-12-02"][0]),
        }
        # 참고: v2.0 보고서와 같은 7종목 유니버스(TLT/GLD 제외)
        m7, c7, _t7 = baseline_v20(dates, data, win_start,
                                   universe=[s for s in BASE_UNIVERSE if s not in ("TLT", "GLD")])
        results["benchmarks"]["v20_baseline_7sym"] = {
            "note": "v2.0 보고서와 같은 7종목 유니버스 참고치",
            "full": metrics(cd, c7, [], INITIAL_CASH),
        }
    except Exception as exc:  # 기준선 계산 실패가 전체를 막지 않는다
        results["benchmarks"]["v20_baseline"] = {"error": f"{type(exc).__name__}: {exc}"}

    # --- 단순 보유 벤치마크
    for sym in ["SPY", "QQQ", "TQQQ", "SOXL"]:
        c = data[sym]["c"]
        px0 = c[win_start]
        eff0 = px0 * (1 + SLIP_BPS / 1e4)
        qty = (INITIAL_CASH / (1 + FEE_BPS / 1e4)) / eff0
        cash = INITIAL_CASH - qty * eff0 * (1 + FEE_BPS / 1e4)
        curve = [cash + qty * c[k] for k in range(win_start, len(c))]
        m = metrics(dates[win_start:], curve, [], INITIAL_CASH)
        y22 = [cash + qty * c[k] for k in range(win_start, len(c)) if "2022-01-01" <= dates[k] <= "2022-12-31"]
        prev = [cash + qty * c[k] for k in range(win_start, len(c)) if dates[k] < "2022-01-01"]
        m22 = {"return_pct": round((y22[-1] / prev[-1] - 1) * 100, 2) if y22 and prev else None,
               "mdd_pct": round(max_drawdown(y22), 2) if y22 else None}
        results["benchmarks"][sym + "_buyhold"] = {"full": m, "y2022": m22}

    # --- 민감도
    # 1) A 레버리지 상한 40%
    pA40 = dict(A_PARAMS, leverage_cap=0.40)
    results["sensitivity"]["A_levcap40"] = record(
        "A_levcap40", run(StrategyA(pA40), dates, data, ind, win_start), "A, 레버리지 상한 40%")["full"]
    # 2) A 다음날 시가 체결
    results["sensitivity"]["A_next_open"] = record(
        "A_next_open", run(StrategyA(), dates, data, ind, win_start, fill_mode="next_open"),
        "A, 다음 거래일 시가 체결")["full"]
    # 3) AATR 트레일 2.5배
    pA25 = dict(A_PARAMS, atr_mult=2.5)
    results["sensitivity"]["A_atr25"] = record(
        "A_atr25", run(StrategyA(pA25), dates, data, ind, win_start), "A, ATR 2.5배")["full"]
    # 4) C 시장 레짐 게이트
    results["sensitivity"]["C_regime"] = record(
        "C_regime", run(StrategyC(regime_gate=True), dates, data, ind, win_start),
        "C + SPY>SMA200 진입 게이트")["full"]
    # 5) A에 v2.0식 최소보유일 5일 추가
    results["sensitivity"]["A_minhold5"] = record(
        "A_minhold5", run(StrategyA(dict(A_PARAMS, min_hold_days=5)), dates, data, ind, win_start),
        "A + 진입 후 5일 동안 손절·트레일 유예")["full"]
    # 6) B 저레버리지: 레버리지 ETF 하나당 20% 상한(나머지는 현금)
    results["sensitivity"]["B_lev20"] = record(
        "B_lev20", run(StrategyB(dict(B_PARAMS, lev_weight_cap=0.20)), dates, data, ind, win_start),
        "B, TQQQ/SOXL 각 20% 상한(나머지 현금)")["full"]

    # --- 독립 OOS 재시작
    oos_restart = {}
    for name, strat in [("A", StrategyA()), ("B", StrategyB()), ("C", StrategyC())]:
        b = run(strat, dates, data, ind, split_idx)
        cd = [d for d, _ in b.curve]
        cv = [v for _, v in b.curve]
        oos_restart[name] = metrics(cd, cv, b.trades, INITIAL_CASH)
    results["oos_restart"] = oos_restart

    out = os.path.join(HERE, "leverage_momentum_result.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2, default=str)

    # --- 마지막 거래일(2026-12-01) 신호 — "지금 붙이면 어떻게 시작하나"
    li = len(dates) - 1
    spy_c = data["SPY"]["c"][li]
    spy_sma = ind["SPY"]["sma200"][li]
    mom = {}
    for s in B_UNIVERSE:
        mom[s] = {"ret20_pct": round((ret_n(data[s]["c"], li, 20) or 0) * 100, 2),
                  "ret60_pct": round((ret_n(data[s]["c"], li, 60) or 0) * 100, 2)}
    b_target = StrategyB()._target(Book(dates, data, INITIAL_CASH), li, ind)
    a_cands = [s for s in A_UNIVERSE
               if None not in (ind[s]["ema10"][li], ind[s]["ema30"][li], ind[s]["sma50"][li])
               and ind[s]["ema10"][li] > ind[s]["ema30"][li]
               and data[s]["c"][li] > ind[s]["ema10"][li]
               and data[s]["c"][li] > ind[s]["sma50"][li]]
    c_cands = [s for s in C_UNIVERSE
               if highest_prior(data[s]["h"], li, C_PARAMS["breakout_days"])
               and data[s]["c"][li] > highest_prior(data[s]["h"], li, C_PARAMS["breakout_days"])
               and (ret_n(data[s]["c"], li, 20) or 0) > 0]
    vix = data["^VIX"]["c"][li]
    results["signals_last_day"] = {
        "date": dates[li],
        "regime": "BULL" if spy_c > spy_sma else "BEAR",
        "spy_vs_sma200_pct": round((spy_c / spy_sma - 1) * 100, 2),
        "vix": vix,
        "B_target": b_target,
        "B_momentum": mom,
        "A_entry_candidates": a_cands,
        "C_breakout_candidates": c_cands,
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2, default=str)
    print("마지막 거래일 신호:", json.dumps(results["signals_last_day"], ensure_ascii=False))

    # 콘솔 요약
    def line(label, m):
        if not m or "total_return_pct" not in m:
            return f"{label:24s} (데이터 없음)"
        return (f"{label:24s} 수익 {m['total_return_pct']:>8.2f}%  CAGR {m['cagr_pct']:>6.2f}%  "
                f"월평균 {m['avg_month_pct']:>5.2f}%  MDD {m['mdd_pct']:>6.2f}%  "
                f"Sharpe {m['sharpe']:>5.2f}  승률 {m['win_rate_pct']:>5.1f}%  거래 {m['trades']:>3d}")

    print(f"구간 {dates[win_start]} ~ {dates[-1]} · 막대 {len(dates) - win_start}개 "
          f"· IS {dates[win_start]}~{dates[split_idx - 1]} / OOS {dates[split_idx]}~{dates[-1]}")
    for label, key in [("기준선 v2.0", "v20_baseline")]:
        b = results["benchmarks"].get(key, {})
        print(line(label + " FULL", b.get("full")))
        print(line(label + " IS", b.get("is")))
        print(line(label + " OOS", b.get("oos")))
    for key in ["A", "B", "C"]:
        s = results["strategies"][key]
        print(line(f"안 {key} FULL", s["full"]))
        print(line(f"안 {key} IS", s["is"]))
        print(line(f"안 {key} OOS", s["oos"]))
        print(f"{'':24s} 2022: {s['y2022']}")
    for label in ["SPY", "QQQ", "TQQQ", "SOXL"]:
        print(line(label + " 보유", results["benchmarks"][label + "_buyhold"]["full"]))
    for key, m in results["sensitivity"].items():
        print(line("민감도 " + key, m))
    print(f"\n저장: {out}")
    return results


if __name__ == "__main__":
    main()
