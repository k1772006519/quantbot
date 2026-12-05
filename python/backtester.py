"""
정직한 백테스터 (v1.3)
---------------------
"수수료·슬리피지를 빼고, 표본을 나눠 보고, 방어 장치의 효과를 벤치마크와 비교한다."

- 수수료(기본 편도 0.1%)와 슬리피지(기본 편도 0.1%)를 매수·매도 양쪽에 실제로 차감한다.
- In-Sample(앞 70%) / Out-of-Sample(뒤 30%)로 나눠 각각 독립된 시드로 돌린다.
  (과거 구간에서 맞춘 규칙이 미래 구간에서도 통하는지 확인하는 최소한의 장치)
- **Alpha**: 진입 신호만 사용(손절·트레일링·RSI·갭 필터 없음)
  **Guarded**: 손절·익절·트레일링 스탑·RSI 과열·시가 갭 필터 전부 적용 — v1.2 기본값
  **v1.3**: 시장 레짐 필터 + ATR 기반 손절/트레일링 + 최소보유일 + 재진입 쿨다운
- SPY 단순 보유(buy & hold)를 같은 비용 조건으로 벤치마크로 함께 계산한다.
- Sortino / Calmar / 누적 비용 / 보유기간 / 청산 사유 분포까지 계산한다.

한계(정직하게 표시): 일봉 종가 체결 가정, 배당·세금·환율 미반영, 유동성·호가 공백 미반영,
생존 편향(현재 상장 종목만 사용), 과거 성과가 미래를 보장하지 않는다.
"""

import math
import random
from datetime import datetime

import concentration
import market_data

DEFAULT_UNIVERSE = ["SPY", "QQQ", "SCHD", "SOXX", "AAPL", "NVDA", "MSFT"]
BENCHMARK = "SPY"

# v1.2 기본값 — 이 값을 바꾸면 과거 보고 수치(IS -15.15% / OOS -2.75%)가 달라진다.
DEFAULT_PARAMS = {
    "fast": 5,                  # 단기 이평 (v1.2: 5)
    "slow": 20,                 # 장기 이평 (v1.2: 20)
    "ma_type": "sma",           # "sma"(v1.2) | "ema"(실운용 엔진과 동일)
    "max_positions": 4,
    "alloc_ratio": 0.25,
    "stop_loss_pct": 2.5,       # 손절 (양수 값 = 하락 허용 %)
    "take_profit_pct": 5.0,     # 익절 (None = 사용 안 함)
    "trailing_stop_pct": 2.0,   # 고점 대비 하락
    "trailing_activate_pct": 1.5,
    "rsi_period": 14,
    "rsi_overbought": 75.0,
    "max_gap_pct": 4.5,
    "fee_bps": 10.0,            # 편도 0.10%
    "slippage_bps": 10.0,       # 편도 0.10%
    "split_ratio": 0.7,
    # --- v1.3 확장 파라미터(기본값은 전부 "꺼짐" = v1.2 동작 유지) ---
    "confirm_period": 0,        # >0 이면 확인용 장기 이평(예: 50)보다 위일 때만 진입
    "slope_lookback": 0,        # >0 이면 장기 이평의 N일 기울기를 확인
    "slope_min_pct": 0.0,       # 장기 이평 기울기 최소값(%)
    "min_hold_days": 0,         # 최소 보유일(이 기간에는 손절/추세 청산 유예)
    "cooldown_days": 0,         # 청산 후 같은 종목 재진입 금지 기간
    "trend_exit_requires_loss": False,  # True 면 평가손실일 때만 추세 청산(실운용 엔진과 동일)
    "atr_period": 14,
    "atr_stop_mult": 0.0,       # >0 이면 ATR 배수 손절(고정 % 손절 대신)
    "atr_trail_mult": 0.0,      # >0 이면 ATR 배수 트레일링(고정 % 트레일링 대신)
    "regime_filter": "none",    # "none" | "spy_sma" | "spy_sma_slope"
    "regime_period": 200,
    "regime_exit": False,       # True 면 레짐 이탈 시 보유 청산
    # --- v1.4 ---
    # ATR 역비중 사이징: 종목 리스크(진입가−ATR×배수)를 자산의 risk_per_trade_pct 로 제한
    "risk_per_trade_pct": 0.0,  # 0 = 꺼짐(alloc_ratio 고정 비중)
    "min_trade_usd": 1.0,       # 소수점 최소 주문(Toss $1)
    "allow_min_bump": True,     # 리스크 목표가 $1 미만이면 $1까지 올려 주문(소액 시드 보호)
    "regime_defensive": False,  # True 면 약세장에서 ATR 트레일 배수를 regime_trail_mult 로 조인다
    "regime_trail_mult": 2.0,
    "regime_block_entries": True,   # 약세장 신규 매수 억제(False 면 방어 모드만 적용)
    "regime_entry_mult": 0.0,       # 약세장 신규 진입 리스크 배수(0=전면 억제, 0.5=절반)
    "regime_exit_loss_only": True,  # 레짐 청산은 평가손실 포지션만
    "portfolio_heat_pct": 0.0,      # >0 이면 모든 포지션의 총 손절리스크를 자산의 N% 로 제한
    # 자기 자산곡선 기준 낙폭 브레이크(미래 정보 없음) — 고점 대비 dd_brake_pct 이상
    # 빠지면 신규 진입 리스크를 dd_brake_mult 배로 줄인다.
    "dd_brake_pct": 0.0,        # 0 = 꺼짐
    "dd_brake_mult": 0.5,
    # --- v1.7 섹터·상관 집중 제한 (기본값 꺼짐 = v1.4 동작 유지) ---
    "sector_cap_pct": 0.0,      # >0 이면 같은 섹터/상관 군 합산 비중 상한(자산 대비 %)
    "sector_max_positions": 0,  # >0 이면 같은 군 최대 보유 종목 수
    "corr_cluster": False,      # True 면 상관 ≥ corr_threshold 종목을 같은 군으로 묶는다
    "corr_threshold": 0.85,
    "corr_lookback": 60,
    # --- v1.7 VIX 변동성 필터 (기본값 꺼짐) ---
    "vix_filter": "none",       # "none" | "block" | "throttle" | "trail"
    "vix_ma": 20,               # VIX 이동평균 기간
    "vix_spike_mult": 1.3,      # VIX > SMA(VIX)×배수 = 급등
    "vix_abs_level": 30.0,      # VIX > 절대수준 = 공포 구간
    "vix_throttle_mult": 0.5,   # throttle 모드에서 신규 진입 리스크 배수
    # --- v1.9.1 체결 시점 (가혹 조건 스트레스용) ---
    # "close" = 신호 당일 종가 체결(기존 기본), "next_open" = 다음 거래일 시가 체결
    "fill_mode": "close",
    # --- v2.0 확장 파라미터 (기본값 전부 "꺼짐" = v1.9 동작 유지) ---
    # 1) 상대모멘텀 상위 선별: 최근 momentum_lookback 일 수익률 상위 momentum_top_n 종목만 신규 진입
    "momentum_lookback": 0,
    "momentum_top_n": 0,
    "momentum_min_pct": None,   # 절대 모멘텀 하한(%). None = 사용 안 함
    # 2) 변동성 타겟팅: 실현 변동성(연율 %)이 vol_target_pct 를 넘으면 주문 금액을 비례 축소
    "vol_target_pct": 0.0,
    "vol_lookback": 20,
    # 3) 약세 레짐 총 노출 상한(자산 대비 %). 0 = 꺼짐
    "regime_exposure_pct": 0.0,
    # 4) 단기 과열 조기 감축: RSI 가 rsi_exit_overbought 를 넘고 평가이익이면 청산
    "rsi_exit_overbought": 0.0,
}

# v1.9 = v1.4 + v1.7 IS 검증에서 채택한 필터. IS(2021-01-04~2026-04-10)에서만 결정했고
# 봉인 OOS 는 최종 1회 검증 전까지 사용하지 않았다. 채택 근거는
# work/quantbot_v14_v19_최종보고.md 참고.
V17_OVERRIDES = {
    # 1) 섹터·상관 집중 제한 — 같은 상관 군(60일 상관 0.85 이상) 합산 비중 70%,
    #    같은 군 최대 3종목. IS에서 수익·Sharpe·MDD·Calmar·PF가 모두 개선됐고
    #    2023~24 상승장 수익도 거의 그대로 유지됐다(상세: 최종보고 §3).
    "sector_max_positions": 3,
    "sector_cap_pct": 70.0,
    "corr_cluster": True,
    "corr_threshold": 0.85,
    "corr_lookback": 60,
    # 2) VIX 변동성 필터 — 급등 구간 신규 매수만 차단(보유는 건드리지 않음).
    "vix_filter": "block",
    "vix_ma": 20,
    "vix_spike_mult": 1.3,
    "vix_abs_level": 30.0,
    "vix_throttle_mult": 0.5,
}

# v2.0 = v1.9 + IS·워크포워드에서만 고른 세 가지 (2026-11-14 동결).
#   IS(2021-01-04~2026-04-10) v1.9 → v2.0:
#     수익률 +97.92% → +111.24%, Sharpe 0.88 → 0.92, Calmar 0.62 → 0.70,
#     MDD 22.47% → 21.76%, PF 1.81 → 1.92 (거래 155 → 151)
#   워크포워드 6폴드(504/126 롤링): 평균 Sharpe 1.16 → 1.27, 최악 폴드 MDD 13.53% → 12.60%,
#     폴드 승 4 · 무승부 1 · 패 1 (샤프가 높고 MDD 가 1%p 이상 나쁘지 않으면 승으로 계산)
#   IS 에서 성과를 깨서 버린 후보: 상대모멘텀 상위 선별(63/126일 top2~5), 변동성 타겟팅(16~24%),
#   낙폭 브레이크(3~8%), RSI 과열 조기감축(78~82), VIX throttle/trail, 확인선 100일.
V20_OVERRIDES = {
    "min_hold_days": 5,             # 휩쇼 청산 유예 — 거래 수를 줄이고 승률·PF 개선
    "risk_per_trade_pct": 3.0,      # 포지션당 손절 리스크 2.5% → 3.0%
    "regime_trail_mult": 1.75,      # 약세장 방어 트레일 2.0 → 1.75×ATR
}


def _walk_forward_in_sample(seg_dates, aligned, symbols, cfg, initial_cash, vix_axis, all_dates):
    """IS 구간만으로 폴드 검증을 돌린다(적응형 창 크기)."""
    idx = {d: i for i, d in enumerate(all_dates)}
    lo, hi = idx[seg_dates[0]], idx[seg_dates[-1]] + 1
    sub = {s: {k: aligned[s][k][lo:hi] for k in ("closes", "opens", "highs", "lows")}
           for s in symbols}
    n = len(seg_dates)
    if n >= 900:
        train_days, test_days = 504, 126
    elif n >= 450:
        train_days, test_days = 252, 63
    else:
        return {"folds": [], "summary": {"folds": 0},
                "error": f"IS 구간이 {n}일로 짧아 워크포워드를 생략했습니다(450일 이상 권장)."}
    aux = {"vix": vix_axis[lo:hi]} if vix_axis else None
    grid = {"risk_per_trade_pct": [2.0, 2.5, 3.0], "regime_trail_mult": [1.75, 2.0, 2.25, 3.0]}
    return walk_forward(seg_dates, sub, cfg, initial_cash=initial_cash,
                        train_days=train_days, test_days=test_days, mode="rolling",
                        grid=grid, aux=aux, metric="sharpe")


DISCLAIMER = (
    "※ 일봉 종가 체결을 가정한 단순 시뮬레이션입니다. 배당·세금·환율 변동, 유동성 부족, "
    "호가 공백은 반영되지 않았고 현재 상장 종목만 쓰므로 생존 편향이 있습니다. "
    "In-Sample 결과에 맞춰 설정을 고르면 과적합이 되기 쉽습니다. "
    "Out-of-Sample 성과와 SPY 벤치마크를 함께 보세요. 과거 성과는 미래 수익을 보장하지 않습니다."
)


# ---------------------------------------------------------------------------
# 지표
# ---------------------------------------------------------------------------
def _sma(values, i, period):
    if i + 1 < period:
        return None
    window = values[i + 1 - period:i + 1]
    if any(v is None for v in window):
        return None
    return sum(window) / period


def _ema_series(values, period):
    """전 구간 EMA 시계열(결측은 직전 값 유지). 값이 부족하면 None."""
    out = [None] * len(values)
    k = 2.0 / (period + 1.0)
    prev = None
    for i, v in enumerate(values):
        if v is None:
            out[i] = prev
            continue
        prev = v if prev is None else v * k + prev * (1 - k)
        out[i] = prev
    return out


def _rsi(closes, i, period=14):
    if i < period:
        return None
    window = closes[i - period:i + 1]
    if any(v is None for v in window):
        return None
    gains = losses = 0.0
    for k in range(1, len(window)):
        diff = window[k] - window[k - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    if losses <= 1e-12:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def _align(histories, dates):
    """모든 종목을 공통 날짜 축에 맞춘다(결측일은 직전 값 유지)."""
    aligned = {}
    for sym, rows in histories.items():
        by_date = {r["date"]: r for r in rows}
        closes, opens, highs, lows = [], [], [], []
        last = None
        for d in dates:
            bar = by_date.get(d)
            if bar:
                last = bar
            closes.append(last["c"] if last else None)
            opens.append(last["o"] if last else None)
            highs.append(last.get("h") if last else None)
            lows.append(last.get("l") if last else None)
        aligned[sym] = {"closes": closes, "opens": opens, "highs": highs, "lows": lows}
    return aligned


def _true_range(highs, lows, closes, i):
    if i < 0 or i >= len(closes):
        return None
    h, l = highs[i], lows[i]
    if h is None or l is None:
        return None
    if i == 0 or closes[i - 1] is None:
        return h - l
    prev = closes[i - 1]
    return max(h - l, abs(h - prev), abs(l - prev))


def _atr(aligned, sym, i, period=14):
    """단순 ATR(최근 period 봉의 TR 평균)."""
    if i < period:
        return None
    highs = aligned[sym].get("highs") or []
    lows = aligned[sym].get("lows") or []
    closes = aligned[sym]["closes"]
    trs = []
    for k in range(i - period + 1, i + 1):
        tr = _true_range(highs, lows, closes, k)
        if tr is None:
            return None
        trs.append(tr)
    return sum(trs) / len(trs)


# ---------------------------------------------------------------------------
# 성과 지표
# ---------------------------------------------------------------------------
def compute_metrics(equity, trades, dates, initial_cash, costs=None):
    equity = [e for e in equity if e is not None]
    empty = {"total_return_pct": 0.0, "cagr_pct": 0.0, "sharpe": 0.0, "sortino": 0.0,
             "calmar": 0.0, "mdd_pct": 0.0, "profit_factor": 0.0, "win_rate_pct": 0.0,
             "trades": len(trades or []), "avg_trade_pct": 0.0, "avg_win_pct": 0.0,
             "avg_loss_pct": 0.0, "avg_hold_days": 0.0, "exposure_pct": 0.0,
             "costs_usd": 0.0, "costs_pct": 0.0, "exit_reasons": {}}
    if len(equity) < 2 or not initial_cash:
        return empty
    total_return = (equity[-1] - initial_cash) / initial_cash * 100
    days = max(len(equity) - 1, 1)
    years = days / 252.0
    cagr = ((equity[-1] / initial_cash) ** (1 / years) - 1) * 100 if years > 0 and equity[-1] > 0 else 0.0

    rets = []
    for i in range(1, len(equity)):
        if equity[i - 1]:
            rets.append(equity[i] / equity[i - 1] - 1)
    sharpe = sortino = 0.0
    if rets:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
        std = math.sqrt(var)
        sharpe = (mean / std) * math.sqrt(252) if std > 1e-12 else 0.0
        downside = [r for r in rets if r < 0]
        if downside:
            d_var = sum(r * r for r in downside) / len(downside)
            d_std = math.sqrt(d_var)
            sortino = (mean / d_std) * math.sqrt(252) if d_std > 1e-12 else 0.0

    peak = equity[0]
    mdd = 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            mdd = max(mdd, (peak - e) / peak * 100)
    calmar = (cagr / mdd) if mdd > 1e-9 else 0.0

    closed = [t for t in (trades or []) if t.get("pnl") is not None]
    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] < 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    profit_factor = (gross_win / gross_loss) if gross_loss > 1e-12 else (gross_win and 99.0 or 0.0)
    win_rate = (len(wins) / len(closed) * 100) if closed else 0.0
    avg_trade = (sum(t["pnl_pct"] for t in closed) / len(closed)) if closed else 0.0
    avg_win = (sum(t["pnl_pct"] for t in wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(t["pnl_pct"] for t in losses) / len(losses)) if losses else 0.0
    hold = [t["hold_days"] for t in closed if t.get("hold_days") is not None]
    avg_hold = (sum(hold) / len(hold)) if hold else 0.0
    reasons = {}
    for t in closed:
        key = (t.get("reason") or "").split(" ")[0] or "기타"
        slot = reasons.setdefault(key, {"n": 0, "pnl": 0.0, "win": 0, "loss": 0})
        slot["n"] += 1
        slot["pnl"] = round(slot["pnl"] + t["pnl"], 4)
        slot["win" if t["pnl"] > 0 else "loss"] += 1
    costs = costs or {"fee": 0.0, "slippage": 0.0}
    cost_total = costs.get("fee", 0.0) + costs.get("slippage", 0.0)
    return {
        "total_return_pct": round(total_return, 2),
        "final_equity": round(equity[-1], 2),
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "mdd_pct": round(mdd, 2),
        "profit_factor": round(profit_factor, 2),
        "win_rate_pct": round(win_rate, 1),
        "trades": len(closed),
        "avg_trade_pct": round(avg_trade, 2),
        "avg_win_pct": round(avg_win, 2),
        "avg_loss_pct": round(avg_loss, 2),
        "avg_hold_days": round(avg_hold, 1),
        "exposure_pct": 0.0,
        "costs_usd": round(cost_total, 2),
        "costs_pct": round(cost_total / initial_cash * 100, 2),
        "exit_reasons": reasons,
        "start": dates[0] if dates else None,
        "end": dates[-1] if dates else None,
        "days": len(equity),
    }


# ---------------------------------------------------------------------------
# 단일 구간 시뮬레이션
# ---------------------------------------------------------------------------
def _simulate(dates, aligned, params, guarded, initial_cash=37.40, start_idx=0, aux=None,
              trade_symbols=None):
    """v1.2/v1.3 공용 시뮬레이터.

    guarded=False → 진입 신호만 사용하는 Alpha(방어 장치 없음).
    guarded=True  → 손절·익절·트레일링·RSI·갭 + (설정 시) ATR 손절/트레일링·레짐 필터.
    start_idx>0 이면 그 앞 구간은 **지표 예열용**으로만 쓰고 거래·자산기록은 하지 않는다.
    (OOS 구간이 콜드 스타트로 이평선을 못 만들어 거래를 놓치는 문제 방지)

    aux={'vix': [...]}: dates 와 같은 길이의 VIX 종가 축(v1.7 변동성 필터용).
    aux={'groups': {sym: group}} 등으로 섹터·상관 군을 직접 주입할 수도 있다(폴드별 재계산).

    trade_symbols(v2.5): 실제로 사고팔 종목 집합. None 이면 aligned 의 모든 종목(기존 동작).
    벤치마크(SPY)는 레짐·지수 기준으로만 쓰고 매매하지 않을 때 지정한다(연습장 단일 종목 실험).
    """
    fee = params["fee_bps"] / 10000.0
    slip = params["slippage_bps"] / 10000.0
    # v1.9.1: 체결 지연 스트레스 — 신호를 낸 **다음 거래일 시가**로 체결한다.
    # (실전에서 종가 직후 주문이 곧바로 체결되지 않고 갭이 생기는 상황을 반영)
    next_open = str(params.get("fill_mode") or "close").lower() == "next_open"
    n_dates = len(dates)

    def execution_price(sym, i, fallback):
        """next_open 모드면 다음 봉의 시가, 아니면 현재 종가(신호일 체결).

        다음 봉이 없으면(마지막 날) None — 그 신호는 체결하지 못한다.
        """
        if not next_open:
            return fallback
        if i + 1 >= n_dates:
            return None
        nxt = aligned[sym]["opens"][i + 1]
        return nxt if nxt else fallback

    universe = [s for s in aligned if trade_symbols is None or s in trade_symbols]
    if not universe:
        universe = list(aligned)

    cash = float(initial_cash)
    eq_peak = float(initial_cash)   # 자기 자산곡선 고점(낙폭 브레이크용)
    positions = {}
    trades = []
    equity_curve = []
    costs = {"fee": 0.0, "slippage": 0.0}
    ma_type = params.get("ma_type", "sma")
    fast_p = int(params.get("fast", 5))
    slow_p = int(params.get("slow", 20))
    confirm_p = int(params.get("confirm_period", 0) or 0)
    warmup = max(slow_p, confirm_p, int(params.get("rsi_period", 14)) + 1, int(params.get("atr_period", 14)) + 1)

    ema_cache = {}
    if ma_type == "ema":
        for sym in aligned:
            ema_cache[(sym, fast_p)] = _ema_series(aligned[sym]["closes"], fast_p)
            ema_cache[(sym, slow_p)] = _ema_series(aligned[sym]["closes"], slow_p)
            if confirm_p:
                ema_cache[(sym, confirm_p)] = _ema_series(aligned[sym]["closes"], confirm_p)

    def ma(sym, i, period):
        if ma_type == "ema":
            series = ema_cache.get((sym, period))
            return series[i] if series else None
        return _sma(aligned[sym]["closes"], i, period)

    # 시장 레짐(SPY) 사전 계산
    regime = None
    if params.get("regime_filter", "none") != "none" and BENCHMARK in aligned:
        rp = int(params.get("regime_period", 100) or 100)
        rcloses = aligned[BENCHMARK]["closes"]
        regime = []
        for i in range(len(rcloses)):
            r_sma = _sma(rcloses, i, rp)
            if r_sma is None or rcloses[i] is None:
                regime.append(None)
            else:
                ok = rcloses[i] > r_sma
                if params["regime_filter"] == "spy_sma_slope":
                    prev_sma = _sma(rcloses, i - 5, rp)
                    ok = ok and prev_sma is not None and r_sma > prev_sma
                regime.append(ok)

    # v1.7 — VIX 변동성 필터 사전 계산(있을 때만)
    aux = aux or {}
    vix_filter = str(params.get("vix_filter") or "none").lower()
    vix_series = aux.get("vix")
    vix_hot = [False] * len(dates)
    if guarded and vix_filter != "none" and vix_series:
        vma_p = int(params.get("vix_ma") or 20)
        spike_mult = float(params.get("vix_spike_mult") or 1.3)
        abs_level = float(params.get("vix_abs_level") or 30.0)
        for i in range(len(dates)):
            v = vix_series[i] if i < len(vix_series) else None
            if not v:
                continue
            vma = _sma(vix_series, i, vma_p)
            spike = bool(vma and v > vma * spike_mult)
            vix_hot[i] = bool(spike or v > abs_level)

    # v2.0 — 상대모멘텀 순위 · 실현 변동성 · 약세 레짐 총 노출 상한 (모두 기본값으로는 꺼짐)
    mom_look = int(params.get("momentum_lookback", 0) or 0)
    mom_top = int(params.get("momentum_top_n", 0) or 0)
    mom_min = params.get("momentum_min_pct")
    vol_target = float(params.get("vol_target_pct") or 0.0)
    vol_look = max(2, int(params.get("vol_lookback", 20) or 20))
    regime_exp_cap = float(params.get("regime_exposure_pct") or 0.0)
    _mom_cache = {}

    def momentum_ret(sym, i):
        """최근 mom_look 일 수익률(%). i 시점 종가까지만 쓴다(미래 정보 없음)."""
        if mom_look <= 0 or i - mom_look < 0:
            return None
        past = aligned[sym]["closes"][i - mom_look]
        now = aligned[sym]["closes"][i]
        if not past or not now:
            return None
        return (now / past - 1.0) * 100.0

    def momentum_allowed(i):
        """그날 신규 진입 허용 종목 집합(상위 momentum_top_n). mom_top<=0 이면 None(제한 없음)."""
        if mom_top <= 0:
            return None
        if i in _mom_cache:
            return _mom_cache[i]
        vals = {}
        for s in universe:
            r = momentum_ret(s, i)
            if r is None:
                continue
            if mom_min is not None and r < float(mom_min):
                continue
            vals[s] = r
        out = set(sorted(vals, key=lambda s: vals[s], reverse=True)[:mom_top])
        _mom_cache[i] = out
        return out

    def realized_vol_pct(sym, i):
        """vol_look 일 일간수익률의 연율 표준편차(%). vol_target<=0 이면 None."""
        if vol_target <= 0:
            return None
        closes = aligned[sym]["closes"]
        lo_i = i - vol_look
        if lo_i < 1:
            return None
        rets = []
        for k in range(lo_i + 1, i + 1):
            a, b = closes[k - 1], closes[k]
            if a and b:
                rets.append(b / a - 1.0)
        if len(rets) < max(5, vol_look // 2):
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
        return (var ** 0.5) * (252 ** 0.5) * 100.0

    # v1.7 — 섹터·상관 집중 제한 군 매핑.
    # 주입된 groups 는 고정(테스트·재현용). corr_cluster=True 이고 주입이 없으면 매 21봉(≈1개월)
    # 마다 **그 시점까지의 60일 수익률**로 군을 다시 만든다 — 미래 봉을 쓰지 않는다.
    groups = aux.get("groups")
    dynamic_groups = bool(params.get("corr_cluster")) and groups is None
    if groups is None:
        groups = concentration.build_groups(
            universe, None, 0.0, int(params.get("corr_lookback", 60) or 60))
    sector_cap = float(params.get("sector_cap_pct") or 0.0)
    sector_max_pos = int(params.get("sector_max_positions") or 0)
    _corr_look = int(params.get("corr_lookback", 60) or 60)
    _corr_thr = float(params.get("corr_threshold", 0.85) or 0.85)
    _group_state = {"idx": -10 ** 9}

    def refresh_groups(i):
        """추세·상관 구조가 바뀌어도 과거 정보만으로 1개월마다 재분류한다."""
        if not dynamic_groups or i - _group_state["idx"] < 21:
            return groups
        lo_i = max(0, i - _corr_look)
        window = {s: aligned[s]["closes"][lo_i:i + 1] for s in universe}
        _group_state["idx"] = i
        return concentration.build_groups(universe, window, _corr_thr, _corr_look)

    last_exit_idx = {}
    held_days = 0

    def price_of(sym, i):
        return aligned[sym]["closes"][i]

    for i, date in enumerate(dates):
        if i < start_idx:
            continue          # 예열 구간 — 지표만 쌓고 거래는 하지 않는다        # 1) 청산 판정 (종가 기준)
        for sym in list(positions.keys()):
            pos = positions[sym]
            px = price_of(sym, i)
            if not px:
                continue
            pos["peak"] = max(pos["peak"], px)
            avg = pos["avg"]
            hold_i = i - pos["entry_idx"]
            pnl_pct = (px - avg) / avg * 100 if avg else 0.0
            exit_reason = None

            if guarded:
                hold_ok = hold_i >= params.get("min_hold_days", 0)
                atr_m = params.get("atr_stop_mult") or 0.0
                atr_trail = params.get("atr_trail_mult") or 0.0
                atr_trail_eff = atr_trail
                if (params.get("regime_defensive") and regime and regime[i] is False
                        and params.get("regime_trail_mult")):
                    # v1.4 방어 모드: 약세장에서는 트레일을 좁혀 이익 반납을 줄인다.
                    atr_trail_eff = min(atr_trail, params["regime_trail_mult"]) if atr_trail else params["regime_trail_mult"]
                if (vix_filter == "trail" and vix_hot[i]
                        and params.get("regime_trail_mult")):
                    # v1.7: VIX 급등 구간에서는 방어 트레일과 같은 폭으로 조인다.
                    atr_trail_eff = min(atr_trail_eff or params["regime_trail_mult"],
                                        params["regime_trail_mult"])
                if atr_m or atr_trail_eff:
                    atr_now = _atr(aligned, sym, i, int(params.get("atr_period", 14)))
                    if atr_now:
                        stop_px = float(pos.get("stop") or 0.0)
                        if atr_trail_eff:
                            chand = pos["peak"] - atr_trail_eff * atr_now
                            stop_px = max(stop_px, chand)
                        pos["stop"] = stop_px
                        if stop_px and px <= stop_px and hold_ok:
                            kind = "ATR트레일" if pnl_pct > 0 else "ATR손절"
                            exit_reason = f"{kind} {pnl_pct:+.2f}%"
                if (exit_reason is None and not (atr_m or atr_trail)
                        and params.get("stop_loss_pct") is not None):
                    if pnl_pct <= -params["stop_loss_pct"]:
                        exit_reason = f"손절 {pnl_pct:+.2f}%"
                if exit_reason is None and params.get("take_profit_pct") is not None:
                    if pnl_pct >= params["take_profit_pct"]:
                        exit_reason = f"익절 {pnl_pct:+.2f}%"
                if (exit_reason is None and params.get("regime_exit") and regime
                        and regime[i] is False and hold_ok):
                    if (not params.get("regime_exit_loss_only")) or pnl_pct < 0:
                        exit_reason = f"레짐방어청산 {pnl_pct:+.2f}%"
                if (exit_reason is None and float(params.get("rsi_exit_overbought") or 0) > 0
                        and pnl_pct > 0 and hold_ok):
                    # v2.0 단기 과열 조기 감축 — 과열권에서 이익 중인 포지션은 이익을 확정한다.
                    rsi_x = _rsi(aligned[sym]["closes"], i, int(params.get("rsi_period", 14)))
                    if rsi_x is not None and rsi_x >= float(params["rsi_exit_overbought"]):
                        exit_reason = f"과열감축 {pnl_pct:+.2f}%"
                if exit_reason is None and params.get("trailing_stop_pct") and hold_ok:
                    if (pos["peak"] - avg) / avg * 100 >= params["trailing_activate_pct"]:
                        drop = (pos["peak"] - px) / pos["peak"] * 100 if pos["peak"] else 0.0
                        if drop >= params["trailing_stop_pct"]:
                            exit_reason = f"트레일링 {drop:.2f}%"

            if not exit_reason:
                if hold_i >= params.get("min_hold_days", 0):
                    fast = ma(sym, i, fast_p)
                    slow = ma(sym, i, slow_p)
                    if fast is not None and slow is not None and fast < slow:
                        if (not params.get("trend_exit_requires_loss")) or pnl_pct < 0:
                            exit_reason = "추세 이탈"
            if not exit_reason:
                continue
            sell_base = execution_price(sym, i, px)
            if sell_base is None:
                continue            # 체결할 다음 봉이 없다(마지막 날) — 미청산으로 남긴다
            sell_px = sell_base * (1 - slip)
            gross = pos["qty"] * sell_px
            fee_paid = gross * fee
            cash += gross - fee_paid
            costs["fee"] += fee_paid
            costs["slippage"] += pos["qty"] * sell_base * slip
            cost_basis = pos["qty"] * pos["avg"]
            proceeds_net = gross - fee_paid
            pnl = proceeds_net - cost_basis
            pnl_pct = (pnl / cost_basis * 100) if cost_basis else 0.0
            trades.append({"symbol": sym, "entry": pos["entry_date"], "exit": date,
                           "qty": round(pos["qty"], 6), "pnl": round(pnl, 4),
                           "pnl_pct": round(pnl_pct, 2), "reason": exit_reason,
                           "hold_days": hold_i})
            last_exit_idx[sym] = i + 1 if next_open else i
            del positions[sym]

        # 2) 신규 진입
        equity_now = cash + sum(p["qty"] * (price_of(s, i) or p["avg"]) for s, p in positions.items())
        slots = params["max_positions"] - len(positions)
        regime_ok = True if not regime else bool(regime[i])
        if slots > 0 and i >= warmup:
            for sym in universe:
                if slots <= 0:
                    break
                if sym in positions:
                    continue
                cd = int(params.get("cooldown_days", 0) or 0)
                if cd and sym in last_exit_idx and (i - last_exit_idx[sym]) < cd:
                    continue
                closes = aligned[sym]["closes"]
                px = closes[i]
                if not px or cash < 1.0:
                    continue
                fast = ma(sym, i, fast_p)
                slow = ma(sym, i, slow_p)
                if fast is None or slow is None or not (fast > slow and px > fast):
                    continue
                if confirm_p:
                    conf = ma(sym, i, confirm_p)
                    if conf is None or px < conf:
                        continue
                look = int(params.get("slope_lookback", 0) or 0)
                if look:
                    prev_slow = ma(sym, i - look, slow_p)
                    if prev_slow is None or prev_slow <= 0:
                        continue
                    if (slow - prev_slow) / prev_slow * 100 < params.get("slope_min_pct", 0.0):
                        continue
                if guarded and not regime_ok and params.get("regime_block_entries", True):
                    continue
                # v2.0 상대모멘텀 상위 선별 — 약한 종목에는 신규 진입하지 않는다
                if guarded and mom_top > 0:
                    allowed_mom = momentum_allowed(i)
                    if allowed_mom is not None and sym not in allowed_mom:
                        continue
                # v2.0 약세 레짐 총 주식 노출 상한 — 이미 상한을 채웠으면 신규 매수 금지
                if guarded and regime_exp_cap > 0 and regime and regime[i] is False:
                    invested_now = sum(p2["qty"] * (price_of(s2, i) or p2["avg"])
                                       for s2, p2 in positions.items())
                    if invested_now >= equity_now * regime_exp_cap / 100.0 - 1e-9:
                        continue
                if guarded and vix_filter == "block" and vix_hot[i]:
                    continue      # v1.7: VIX 급등/공포 구간 신규 매수 금지
                sector_room_now = None
                if guarded and (sector_max_pos > 0 or sector_cap > 0):
                    live_groups = refresh_groups(i)
                    # 보유 포지션을 군 단위로 집계(v1.7). positions 는 {sym: dict} 형태다.
                    held_rows = [{"ticker": s2, "shares": p2["qty"],
                                  "current_price": price_of(s2, i) or p2["avg"]}
                                 for s2, p2 in positions.items()]
                    gkey = concentration.group_key(sym, live_groups)
                    if (sector_max_pos > 0
                            and concentration.group_count(held_rows, live_groups).get(gkey, 0) >= sector_max_pos):
                        continue   # v1.7: 같은 군 종목 수 상한
                    if sector_cap > 0:
                        sector_room_now = (equity_now * sector_cap / 100.0
                                           - concentration.group_exposure_usd(held_rows, live_groups).get(gkey, 0.0))
                        if sector_room_now <= 1e-9:
                            continue   # v1.7: 같은 군 합산 비중 상한 도달
                if guarded:
                    rsi_val = _rsi(closes, i, params["rsi_period"])
                    if rsi_val is not None and rsi_val > params["rsi_overbought"]:
                        continue
                    prev_close = closes[i - 1] if i > 0 else None
                    open_px = aligned[sym]["opens"][i]
                    if prev_close and open_px:
                        gap = (open_px - prev_close) / prev_close * 100
                        if abs(gap) >= params["max_gap_pct"]:
                            continue
                target = min(equity_now * params["alloc_ratio"], cash * 0.98)
                atr_entry = _atr(aligned, sym, i, int(params.get("atr_period", 14)))
                atr_m = params.get("atr_stop_mult") or 0.0
                min_trade = float(params.get("min_trade_usd") or 1.0)
                risk_pct = float(params.get("risk_per_trade_pct") or 0.0)
                if (guarded and risk_pct > 0 and atr_m > 0 and atr_entry
                        and atr_entry > 0):
                    # v1.4 ATR 역비중: 손절 거리(ATR×배수)에 걸리는 리스크가
                    # 자산의 risk_per_trade_pct 를 넘지 않도록 주문 금액을 정한다.
                    risk_usd = equity_now * risk_pct / 100.0
                    if regime and regime[i] is False:
                        # v1.4 약세 레짐에서는 신규 진입 리스크를 줄인다(0 = 전면 억제).
                        em = float(params.get("regime_entry_mult") or 0.0)
                        if not params.get("regime_block_entries", True) and em <= 0:
                            em = 1.0   # 억제 없음(방어 모드만)
                        risk_usd *= em
                    # 자기 자산곡선 낙폭 브레이크 — 고점 대비 큰 낙폭 구간에서는
                    # 신규 리스크를 줄여 회복 구간의 손실 확장을 막는다(미래 정보 없음).
                    dd = float(params.get("dd_brake_pct") or 0.0)
                    if dd > 0 and eq_peak > 0 and equity_now < eq_peak * (1 - dd / 100.0):
                        risk_usd *= float(params.get("dd_brake_mult") or 1.0)
                    if vix_filter == "throttle" and vix_hot[i]:
                        # v1.7: VIX 급등 구간 신규 진입 리스크 축소
                        risk_usd *= float(params.get("vix_throttle_mult") or 0.5)
                    risk_target = risk_usd * px / (atr_m * atr_entry)
                    if risk_target > 0:
                        target = min(target, risk_target)
                heat_pct = float(params.get("portfolio_heat_pct") or 0.0)
                if guarded and heat_pct > 0 and atr_m > 0 and atr_entry:
                    # 포트폴리오 총 손절리스크 상한(heat) — 새 포지션까지 더한 위험이
                    # 자산의 heat_pct 를 넘지 않도록 주문 금액을 제한한다.
                    open_risk = 0.0
                    for s2, p2 in positions.items():
                        st2 = float(p2.get("stop") or 0.0)
                        avg2 = float(p2.get("avg") or 0.0)
                        if st2 > 0 and avg2 > st2:
                            open_risk += p2["qty"] * (avg2 - st2)
                    room = equity_now * heat_pct / 100.0 - open_risk
                    risk_per_share = atr_m * atr_entry
                    if risk_per_share > 0:
                        heat_target = max(0.0, room) / risk_per_share * px
                        target = min(target, heat_target)
                sector_room = sector_room_now
                if guarded and vol_target > 0:
                    # v2.0 변동성 타겟팅 — 실현 변동성이 목표를 넘으면 주문을 비례 축소한다.
                    rv = realized_vol_pct(sym, i)
                    if rv and rv > vol_target:
                        target *= min(1.0, vol_target / rv)
                if guarded and sector_cap > 0 and sector_room is not None:
                    target = min(target, sector_room)
                if target < min_trade:
                    if sector_room is not None and sector_room < min_trade:
                        continue   # 군 비중 상한 때문에 최소주문도 못 넣는다(상향 금지)
                    # 소액 시드에서 리스크 목표가 $1 미만으로 내려가 사이징이 죽는 것을 막는다.
                    if params.get("allow_min_bump", True) and cash >= min_trade:
                        target = min(min_trade, cash * 0.98)
                    else:
                        continue
                if target < 1.0:
                    continue
                buy_base = execution_price(sym, i, px)
                if buy_base is None:
                    continue        # 체결할 다음 봉이 없다(마지막 날)
                buy_px = buy_base * (1 + slip)
                qty = int((target / buy_px) * 1000) / 1000.0
                if qty <= 0:
                    continue
                gross = qty * buy_px
                fee_paid = gross * fee
                if gross + fee_paid > cash:
                    qty = int(((cash / (1 + fee)) / buy_px) * 1000) / 1000.0
                    gross = qty * buy_px
                    fee_paid = gross * fee
                    if qty <= 0:
                        continue
                cash -= gross + fee_paid
                costs["fee"] += fee_paid
                costs["slippage"] += qty * buy_base * slip
                init_stop = (buy_px - atr_m * atr_entry) if (atr_m and atr_entry) else 0.0
                positions[sym] = {
                    "qty": qty, "avg": buy_px, "peak": buy_px,
                    "entry_date": dates[i + 1] if next_open else date,
                    "entry_idx": (i + 1) if next_open else i,
                    "stop": init_stop,
                }
                slots -= 1

        equity = cash + sum(p["qty"] * (price_of(s, i) or p["avg"]) for s, p in positions.items())
        eq_peak = max(eq_peak, equity)
        equity_curve.append(equity)
        held_days += 1 if positions else 0

    metrics = compute_metrics(equity_curve, trades, dates[start_idx:], initial_cash, costs=costs)
    metrics["open_positions"] = len(positions)
    metrics["final_equity"] = round(equity_curve[-1], 2) if equity_curve else round(initial_cash, 2)
    metrics["exposure_pct"] = round(held_days / max(len(equity_curve), 1) * 100, 1)
    return metrics, equity_curve, trades


# ---------------------------------------------------------------------------
# v1.7 워크포워드 검증 + 블록 부트스트랩
# ---------------------------------------------------------------------------
def _slice_axis(aligned, lo, hi):
    """모든 종목의 OHLC 를 [lo, hi) 구간으로 잘라낸다."""
    return {s: {k: aligned[s][k][lo:hi] for k in ("closes", "opens", "highs", "lows")}
            for s in aligned}


def _aux_slice(aux, lo, hi):
    out = {}
    for key, value in (aux or {}).items():
        if isinstance(value, list):
            out[key] = value[lo:hi]
        else:
            out[key] = value
    return out


def _grid_label(delta):
    if not delta:
        return "기준값"
    return ", ".join(f"{k}={v}" for k, v in sorted(delta.items()))


def walk_forward(dates, aligned, params, initial_cash=37.40, train_days=504, test_days=126,
                 mode="rolling", step_days=None, grid=None, compare_params=None, aux=None,
                 metric="sharpe"):
    """IS 구간만으로 폴드별(롤링/앵커드) 검증을 수행한다.

    각 폴드:
      1) 학습 구간에서 grid(파라미터 조합) 중 metric 이 가장 좋은 값을 고른다(선택 단계).
      2) 검증 구간(학습 구간 바로 뒤)에서 (a) 그 선택값 (b) 고정 기준 params
         (c) compare_params(있으면) 의 성과를 각각 측정한다.
      3) 검증 성과 / 학습 성과 = 워크포워드 효율(WFE) — 학습에서 좋았던 것이 검증에서도
         같은 폭으로 나오는지 보는 지표(100% 이상이면 그 이상).

    grid=None 이면 고정 규칙의 시간 안정성만 본다. grid 를 주면 "학습에서 고른 값이
    검증에서도 통하는가"(과적합 진단)를 함께 본다. 봉인 OOS 는 쓰지 않는다(IS 전용).
    """
    step_days = int(step_days or test_days)
    n = len(dates)
    if n < (int(train_days) + int(test_days)):
        return {"folds": [], "summary": {"folds": 0},
                "error": f"일봉이 부족합니다({n}일 < 학습 {train_days} + 검증 {test_days})"}

    combos = [{}]
    if grid:
        combos = [{}]
        for key, values in grid.items():
            combos = [dict(c, **{key: v}) for c in combos for v in values]

    base_cfg = dict(DEFAULT_PARAMS)
    base_cfg.update(params or {})
    pad = 300   # 지표 예열(EMA200 등)
    folds = []
    start = int(train_days)
    while start + int(test_days) <= n:
        test_lo, test_hi = start, start + int(test_days)
        train_lo = 0 if str(mode).lower() == "anchored" else max(0, start - int(train_days))
        lo = max(0, train_lo - pad)
        seg_dates = dates[lo:test_hi]
        seg_aligned = _slice_axis(aligned, lo, test_hi)
        seg_aux = _aux_slice(aux, lo, test_hi)
        test_start_idx = test_lo - lo      # seg_dates 안에서의 상대 위치
        test_end_idx = test_hi - lo
        train_start_idx = train_lo - lo

        def run(cfg, aux_map=None):
            m, curve, trades = _simulate(seg_dates, seg_aligned, cfg, True, initial_cash,
                                         test_start_idx, aux=(aux_map or seg_aux))
            return m

        def run_train(cfg):
            warm_lo = max(0, train_start_idx - pad)
            t_dates = seg_dates[warm_lo:test_start_idx]
            t_aligned = _slice_axis(seg_aligned, warm_lo, test_start_idx)
            t_aux = _aux_slice(seg_aux, warm_lo, test_start_idx)
            m, _c, _t = _simulate(t_dates, t_aligned, cfg, True, initial_cash,
                                  train_start_idx - warm_lo, aux=t_aux)
            return m

        fold = {"fold": len(folds) + 1, "mode": mode,
                "train": [seg_dates[train_start_idx], seg_dates[test_start_idx - 1]],
                "test": [seg_dates[test_start_idx], seg_dates[test_end_idx - 1]]}

        if grid:
            best = None
            grid_rows = []
            for delta in combos:
                cfg = dict(base_cfg)
                cfg.update(delta)
                m = run_train(cfg)
                grid_rows.append({"params": _grid_label(delta),
                                  metric: round(float(m.get(metric) or 0.0), 3),
                                  "return_pct": m.get("total_return_pct"),
                                  "mdd_pct": m.get("mdd_pct")})
                score = float(m.get(metric) or 0.0)
                if best is None or score > best[0]:
                    best = (score, delta)
            chosen = dict(base_cfg)
            chosen.update(best[1] if best else {})
            fold["chosen"] = _grid_label(best[1] if best else {})
            fold["train_chosen"] = run_train(chosen)
            fold["test_chosen"] = run(chosen)
            fold["grid"] = grid_rows

        fold["train_base"] = run_train(base_cfg)
        fold["test_base"] = run(base_cfg)
        if compare_params is not None:
            cmp_cfg = dict(base_cfg)
            cmp_cfg.update(compare_params)
            fold["train_compare"] = run_train(cmp_cfg)
            fold["test_compare"] = run(cmp_cfg)

        def wfe(train_m, test_m):
            tr = float(train_m.get("total_return_pct") or 0.0)
            te = float(test_m.get("total_return_pct") or 0.0)
            if abs(tr) < 1e-9:
                return None
            return round(te / tr * 100.0, 1)

        fold["wfe_base"] = wfe(fold["train_base"], fold["test_base"])
        if "test_chosen" in fold:
            fold["wfe_chosen"] = wfe(fold["train_chosen"], fold["test_chosen"])
        folds.append(fold)
        start += step_days

    def agg(key):
        vals = [f[key] for f in folds if f.get(key)]
        if not vals:
            return None
        return {
            "avg_return_pct": round(sum(v["total_return_pct"] for v in vals) / len(vals), 2),
            "avg_sharpe": round(sum(v["sharpe"] for v in vals) / len(vals), 2),
            "worst_mdd_pct": round(max(v["mdd_pct"] for v in vals), 2),
            "avg_trades": round(sum(v["trades"] for v in vals) / len(vals), 1),
            "avg_win_rate_pct": round(sum(v["win_rate_pct"] for v in vals) / len(vals), 1),
            "positive_folds": sum(1 for v in vals if v["total_return_pct"] > 0),
            "folds": len(vals),
        }

    summary = {"folds": len(folds), "mode": mode, "train_days": int(train_days),
               "test_days": int(test_days), "step_days": step_days, "metric": metric,
               "base": agg("test_base")}
    if grid:
        summary["chosen"] = agg("test_chosen")
        wfes = [f["wfe_chosen"] for f in folds if f.get("wfe_chosen") is not None]
        summary["avg_wfe_pct"] = round(sum(wfes) / len(wfes), 1) if wfes else None
    if compare_params is not None:
        summary["compare"] = agg("test_compare")
    return {"folds": folds, "summary": summary}


def block_bootstrap(equity, runs=1000, block=10, seed=42, confidence=(5, 25, 50, 75, 95)):
    """자산곡선의 일별 수익률을 블록(기본 10일) 단위로 재추출해 분포를 만든다.

    표본이 짧은 전략의 성과가 '우연'인지 보기 위한 장치. 블록 재추출은 일별 자기상관
    (추세 지속)을 어느 정도 보존한다. seed 고정으로 재현 가능하다.
    """
    rets = []
    for prev, cur in zip(equity[:-1], equity[1:]):
        if not prev or prev <= 0:
            continue
        rets.append(cur / prev - 1.0)
    block = max(2, int(block))
    if len(rets) < block * 2:
        return {"ok": False, "error": "부트스트랩에 필요한 일별 수익률이 부족합니다."}
    rng = random.Random(seed)
    n = len(rets)
    nb = int(math.ceil(n / block))
    stats = {"total_return_pct": [], "sharpe": [], "mdd_pct": []}
    for _ in range(int(runs)):
        path = []
        for _b in range(nb):
            s = rng.randint(0, n - block)
            path.extend(rets[s:s + block])
        path = path[:n]
        eq = 1.0
        peak = 1.0
        mdd = 0.0
        for r in path:
            eq *= (1 + r)
            peak = max(peak, eq)
            mdd = max(mdd, (peak - eq) / peak * 100 if peak else 0.0)
        mean = sum(path) / len(path)
        var = sum((r - mean) ** 2 for r in path) / max(len(path) - 1, 1)
        sd = var ** 0.5
        stats["total_return_pct"].append((eq - 1) * 100)
        stats["sharpe"].append((mean / sd * (252 ** 0.5)) if sd > 0 else 0.0)
        stats["mdd_pct"].append(mdd)

    def pct(values, q):
        vs = sorted(values)
        k = min(len(vs) - 1, max(0, int(round((q / 100.0) * (len(vs) - 1)))))
        return round(vs[k], 2)

    out = {"ok": True, "runs": int(runs), "block": block, "seed": seed,
           "observations": len(rets), "percentiles": {}}
    for key, values in stats.items():
        out["percentiles"][key] = {f"p{q}": pct(values, q) for q in confidence}
        out[key] = {"mean": round(sum(values) / len(values), 2),
                    "prob_negative_pct": round(
                        sum(1 for v in values if v < 0) / len(values) * 100, 1)}
    return out


def _benchmark(dates, aligned, params, initial_cash=37.40):
    """SPY 단순 보유 — 같은 수수료·슬리피지 조건."""
    sym = BENCHMARK if BENCHMARK in aligned else next(iter(aligned))
    closes = aligned[sym]["closes"]
    fee = params["fee_bps"] / 10000.0
    slip = params["slippage_bps"] / 10000.0
    start_i = next((i for i, c in enumerate(closes) if c), None)
    if start_i is None:
        return {"total_return_pct": 0.0}, [initial_cash] * len(dates)
    buy_px = closes[start_i] * (1 + slip)
    qty = (initial_cash / (1 + fee)) / buy_px
    cash = initial_cash - qty * buy_px * (1 + fee)
    curve = []
    for i, c in enumerate(closes):
        px = c if c else buy_px
        curve.append((cash + qty * px) if i >= start_i else initial_cash)
    metrics = compute_metrics(curve, [], dates, initial_cash,
                              costs={"fee": qty * buy_px * fee,
                                     "slippage": qty * closes[start_i] * slip})
    return metrics, curve


# ---------------------------------------------------------------------------
# 전체 실행
# ---------------------------------------------------------------------------
def run_backtest(universe=None, params=None, initial_cash=37.40, fetch=True, histories=None,
                 v13_params=None, v14_params=None, v17_params=None, vix_histories=None,
                 with_walk_forward=True, v20_params=None):
    """IS(70%) / OOS(30%) × Alpha/Guarded/(v1.3)/(v1.4)/(v1.9)/SPY 를 계산해 돌려준다.

    v1.9 = v1.4 + v1.7에서 IS 검증을 통과한 섹터·상관 집중 제한·VIX 필터(V17_OVERRIDES).
    with_walk_forward=True 면 IS 구간만으로 폴드별 검증 + 블록 부트스트랩을 함께 계산한다.
    """
    cfg = dict(DEFAULT_PARAMS)
    cfg.update(params or {})
    symbols = [s.strip().upper() for s in (universe or DEFAULT_UNIVERSE) if str(s).strip()]
    symbols = list(dict.fromkeys(symbols))
    if BENCHMARK not in symbols:
        symbols.append(BENCHMARK)
    if len(symbols) < 2:
        return {"ok": False, "error": "종목이 최소 2개 필요합니다."}

    if histories is None:
        if not fetch:
            return {"ok": False, "error": "데이터 없이 실행할 수 없습니다."}
        histories = {}
        for sym in symbols:
            rows = market_data.fetch_history(sym)
            if rows:
                histories[sym] = rows
    missing = [s for s in symbols if s not in histories or len(histories[s]) < 40]
    symbols = [s for s in symbols if s in histories and len(histories[s]) >= 40]
    if BENCHMARK not in symbols:
        return {"ok": False,
                "error": f"{BENCHMARK} 데이터를 가져오지 못해 벤치마크를 계산할 수 없습니다.",
                "missing": missing}
    if len(symbols) < 2:
        return {"ok": False, "error": "유효한 종목 데이터가 부족합니다.", "missing": missing}

    dates = sorted({r["date"] for r in histories[BENCHMARK]})
    # 모든 종목이 최소 한 번은 데이터를 가진 날짜만 사용
    available = set(dates)
    for sym in symbols:
        if sym != BENCHMARK and len(histories[sym]) < len(dates) * 0.5:
            available &= {r["date"] for r in histories[sym]}
    dates = [d for d in dates if d in available]

    aligned = _align({s: histories[s] for s in symbols}, dates)
    if len(dates) < 60:
        return {"ok": False, "error": f"일봉이 너무 적습니다({len(dates)}일). 더 긴 기간이 필요합니다."}

    split_at = int(len(dates) * float(cfg["split_ratio"]))
    split_at = max(40, min(split_at, len(dates) - 30))
    segments = {
        "in_sample": dates[:split_at],
        "out_of_sample": dates[split_at:],
    }

    v13_cfg = None
    if v13_params is not None:
        v13_cfg = dict(cfg)
        v13_cfg.update(v13_params)

    v14_cfg = None
    if v14_params is not None:
        v14_cfg = dict(v13_cfg or cfg)
        v14_cfg.update({"risk_per_trade_pct": 2.5, "portfolio_heat_pct": 5.0,
                        "regime_filter": "spy_sma", "regime_period": 200,
                        "regime_block_entries": False, "regime_defensive": True,
                        "regime_trail_mult": 2.0})
        v14_cfg.update(v14_params)

    # v1.9 = v1.4 + v1.7 IS 검증 채택분(섹터·상관 제한·VIX 필터)
    v17_cfg = None
    if v14_cfg is not None:
        v17_cfg = dict(v14_cfg)
        v17_cfg.update(V17_OVERRIDES)
        v17_cfg.update(v17_params or {})

    # v2.0 = v1.9 + IS·워크포워드 채택분(최소 보유일·리스크 3%·방어 트레일 1.75×ATR)
    v20_cfg = None
    if v17_cfg is not None:
        v20_cfg = dict(v17_cfg)
        v20_cfg.update(V20_OVERRIDES)
        v20_cfg.update(v20_params or {})

    # VIX 축(v1.7) — 필터가 꺼져 있으면 받지 않는다
    vix_axis = None
    vix_needed = any(str((c or {}).get("vix_filter", "none")) != "none"
                     for c in (cfg, v13_cfg, v14_cfg, v17_cfg, v20_cfg))
    if vix_needed:
        vix_rows = vix_histories
        if vix_rows is None and fetch:
            try:
                vix_rows = market_data.fetch_history("^VIX")
            except Exception:
                vix_rows = None
        if vix_rows:
            by_date = {r["date"]: r.get("c") for r in vix_rows}
            vix_axis = [by_date.get(d) for d in dates]

    result = {
        "ok": True,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "universe": symbols,
        "benchmark": BENCHMARK,
        "initial_cash": initial_cash,
        "params": cfg,
        "v13_params": v13_cfg,
        "v14_params": v14_cfg,
        "v19_params": v17_cfg,
        "v20_params": v20_cfg,
        "vix_available": bool(vix_axis),
        "missing": missing,
        "periods": {},
        "series": {},
        "disclaimer": DISCLAIMER,
    }
    for name, seg_dates in segments.items():
        needs = {"slow": cfg.get("slow"), "confirm_period": cfg.get("confirm_period"),
                 "regime_period": cfg.get("regime_period"), "rsi_period": cfg.get("rsi_period"),
                 "atr_period": cfg.get("atr_period"), "slope_lookback": cfg.get("slope_lookback")}
        if v13_cfg:
            for key in needs:
                needs[key] = max(float(needs.get(key) or 0), float(v13_cfg.get(key) or 0))
        if v14_cfg:
            for key in needs:
                needs[key] = max(float(needs.get(key) or 0), float(v14_cfg.get(key) or 0))
        if v17_cfg:
            for key in needs:
                needs[key] = max(float(needs.get(key) or 0), float(v17_cfg.get(key) or 0))
        if v20_cfg:
            for key in needs:
                needs[key] = max(float(needs.get(key) or 0), float(v20_cfg.get(key) or 0))
        lookback = int(max(needs.values() or [0]) + 10)
        start_pos = dates.index(seg_dates[0])
        pad = max(0, min(lookback, start_pos))
        lo = start_pos - pad
        seg_full = dates[lo:start_pos + len(seg_dates)]
        seg_aligned = {s: {k: [aligned[s][k][dates.index(d)] for d in seg_full]
                           for k in ("closes", "opens", "highs", "lows")}
                       for s in symbols}
        base_aligned = {s: {k: [aligned[s][k][i] for i in range(start_pos, start_pos + len(seg_dates))]
                            for k in ("closes", "opens", "highs", "lows")}
                        for s in symbols}
        seg_aux = {"vix": vix_axis[lo:start_pos + len(seg_dates)]} if vix_axis else None
        guarded, g_curve, g_trades = _simulate(seg_full, seg_aligned, cfg, True, initial_cash, pad,
                                              aux=seg_aux)
        alpha, a_curve, a_trades = _simulate(seg_full, seg_aligned, cfg, False, initial_cash, pad,
                                             aux=seg_aux)
        spy, s_curve = _benchmark(seg_dates, base_aligned, cfg, initial_cash)
        block = {
            "start": seg_dates[0], "end": seg_dates[-1], "days": len(seg_dates),
            "warmup_bars": pad,
            "guarded": guarded, "alpha": alpha, "spy": spy,
        }
        series = {
            "dates": seg_dates,
            "guarded": [round(v, 2) for v in g_curve],
            "alpha": [round(v, 2) for v in a_curve],
            "spy": [round(v, 2) for v in s_curve],
        }
        if v13_cfg is not None:
            v13m, v13_curve, _v13trades = _simulate(seg_full, seg_aligned, v13_cfg, True,
                                                    initial_cash, pad, aux=seg_aux)
            block["v13"] = v13m
            series["v13"] = [round(v, 2) for v in v13_curve]
        if v14_cfg is not None:
            v14m, v14_curve, _v14trades = _simulate(seg_full, seg_aligned, v14_cfg, True,
                                                    initial_cash, pad, aux=seg_aux)
            block["v14"] = v14m
            series["v14"] = [round(v, 2) for v in v14_curve]
        if v17_cfg is not None:
            v17m, v17_curve, _v17trades = _simulate(seg_full, seg_aligned, v17_cfg, True,
                                                     initial_cash, pad, aux=seg_aux)
            block["v19"] = v17m
            series["v19"] = [round(v, 2) for v in v17_curve]
        if v20_cfg is not None:
            v20m, v20_curve, _v20trades = _simulate(seg_full, seg_aligned, v20_cfg, True,
                                                     initial_cash, pad, aux=seg_aux)
            block["v20"] = v20m
            series["v20"] = [round(v, 2) for v in v20_curve]
        result["periods"][name] = block
        result["series"][name] = series
        if name == "in_sample":
            result["sample_trades"] = g_trades[-10:]
            result["in_sample_equity"] = g_curve

    if with_walk_forward:
        try:
            wf_cfg = v20_cfg or v17_cfg or cfg
            result["walk_forward"] = _walk_forward_in_sample(
                segments["in_sample"], aligned, symbols, wf_cfg, initial_cash, vix_axis, dates)
        except Exception as exc:  # 워크포워드 실패가 백테스트 전체를 막지 않는다
            result["walk_forward"] = {"folds": [], "summary": {"folds": 0},
                                      "error": f"워크포워드 실패: {exc}"}
        try:
            result["bootstrap"] = block_bootstrap(result.get("in_sample_equity") or [],
                                                  runs=1000, block=10)
        except Exception as exc:
            result["bootstrap"] = {"ok": False, "error": f"부트스트랩 실패: {exc}"}
        result.pop("in_sample_equity", None)
    return result


if __name__ == "__main__":
    import json

    out = run_backtest()
    print(json.dumps({k: v for k, v in out.items() if k != "series"}, ensure_ascii=False, indent=2))
