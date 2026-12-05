"""
AI 자가개선 연습장 (Trading Loop) — v2.5
========================================
"돈을 잃은 거래만 모아 왜 잃었는지 찾고, 규칙을 **한 번에 하나씩** 바꿔 다시 시험한다."

이 모듈은 **실전 주문과 완전히 무관한 시뮬레이션**이다. 실전 잠금(`live_unlock_*`)·브로커·
원장(현금·포지션)을 읽지도 쓰지도 않는다. 오직 과거 일봉만으로 계산한다.

동작 순서
---------
1. **데이터 분할** — 전체 일봉에서
   · 맨 앞 `WARMUP_DAYS`(200일)는 지표 예열용으로만 쓰고 **거래하지 않는다**.
   · 가운데 구간 = **학습 창(Training Window)** — 규칙을 고치는 곳.
   · 맨 뒤 최근 `OOS_DAYS`(약 252거래일 = 1년) = **봉인 OOS 창** — 고치는 동안 절대 쓰지 않고
     마지막에 **딱 1회**만 돌린다.
2. **기준선 + 손실 분석** — 현재 전략(v2.0 규칙)을 학습 창에서 돌려 **손실로 끝난 거래만** 모아
   원인별 묶음(버킷)으로 분류한다.
3. **한 번에 하나만 고치는 최적화(최대 5회)** — 손실이 가장 큰 묶음을 고르고, 그 묶음에 직접
   해당하는 규칙 **하나만** 안전 범위 안에서 바꿔 학습 창을 다시 돌린다. 학습 수익률이 좋아지면
   채택, 아니면 버리고(개선 2회 연속 없으면 중단) 다음 후보로 넘어간다.
4. **봉인 OOS 검증 + 과최적화 가드** — 최종 규칙을 봉인 창에서 한 번만 돌려
   `수정 전(Baseline) vs 수정 후(Tuned) vs 단순 보유(Buy & Hold)` 를 비교한다.
   · 수정 후가 수정 전보다 **나쁘면** → `과최적화(오버피팅) 경고 · 채택 보류`
   · 어느 한쪽 거래가 `MIN_OOS_TRADES`(3건) 미만 → `판단 보류(거래 부족)`
   · 그 외 → `OOS 검증 통과`

정직한 한계(화면에도 그대로 표시)
--------------------------------
· 일봉 종가 체결 가정, 배당·세금·환율 미반영, 생존 편향(현재 상장 종목만).
· 손실 원인 분류는 규칙 기반 휴리스틱이다(AI가 원인을 '추론'하는 것이 아니다).
· 학습 창에서 좋아진 값이 봉인 OOS에서도 좋다는 보장은 없다. 그래서 마지막 1년을 남겨 둔다.
· 제안된 파라미터는 **연습장 제안값**이며 실전 엔진 설정에 자동 반영되지 않는다(사용자가 직접 검토).
"""

import math
import re
from datetime import datetime

import backtester
import market_data

TICKER_RE = re.compile(r"[A-Z0-9.\-=^]{1,8}")

OHLC_KEYS = ("closes", "opens", "highs", "lows")

# --- 데이터 분할 기본값 -----------------------------------------------------
WARMUP_DAYS = 200        # 지표 예열(거래 없음)
OOS_DAYS = 252           # 봉인 OOS(최근 약 1년)
MIN_TRAIN_DAYS = 120     # 학습 창 최소 길이
MIN_OOS_DAYS = 60        # 봉인 OOS 최소 길이(이보다 짧으면 실행 거부)
LONG_HISTORY_DAYS = 900  # 연습장이 목표하는 일봉 길이(약 3.6년) — 짧으면 5·10년치를 다시 받는다

# --- 최적화 규칙 -----------------------------------------------------------
MAX_ITERATIONS = 5       # 한 번에 하나씩, 최대 5회
MIN_OOS_TRADES = 3       # 봉인 OOS 판정에 필요한 최소 거래 수
EARLY_TRAIL_HOLD_DAYS = 5   # 이 보유일 이내 트레일링 청산 = '조기 이탈'
REJECT_LIMIT = 2         # 개선이 연속 2회 없으면 조기 종료

# --- 손실 원인 묶음(버킷) ---------------------------------------------------
BUCKET_STOP = "최대 손실 한도 도달"
BUCKET_VIX = "고변동(VIX) 구간 진입 손실"
BUCKET_EARLY_TRAIL = "단기 변동성으로 인한 조기 트레일링 이탈"
BUCKET_TREND = "하락 추세 중 역매수"
BUCKET_CHOP = "추세 둔화·모멘텀 부족 횡보 손실"
LOSS_BUCKETS = (BUCKET_STOP, BUCKET_VIX, BUCKET_EARLY_TRAIL, BUCKET_TREND, BUCKET_CHOP)

# 버킷 → '딱 하나' 바꿀 규칙 + 안전 범위 안의 후보값(사다리).
#   사다리는 위에서 아래로 시도하며, 값이 커질수록 규칙이 더 강해진다.
RULES = {
    BUCKET_STOP: {
        "param": "stop_loss_pct",
        "label": "최대 손실 한도(손절선) 좁히기",
        "ladder": (2.0, 1.75),
        "why": "손절선에 닿은 거래가 계좌에서 잃는 폭 자체를 줄인다",
    },
    BUCKET_VIX: {
        "param": "vix_abs_level",
        "label": "VIX 진입 상한 낮추기",
        "ladder": (25.0, 22.0),
        "why": "공포 구간(VIX)에서 새로 사지 않도록 진입 상한을 낮춘다",
    },
    BUCKET_EARLY_TRAIL: {
        "param": "min_hold_days",
        "label": "최소 보유일 늘리기",
        "ladder": (7, 10),
        "why": "진입 직후 흔들림에 트레일링으로 털리지 않게 청산을 며칠 유예한다",
    },
    BUCKET_TREND: {
        "param": "confirm_period",
        "label": "추세 확인 이평 추가",
        "ladder": (50, 100),
        "why": "시장이 장기선 아래일 때의 역매수를 걸러 내는 확인선을 둔다",
    },
    BUCKET_CHOP: {
        "param": "slow",
        "label": "장기 이평 늘리기",
        "ladder": (25, 30),
        "why": "횡보에서 잦은 교차를 줄이도록 장기 이평을 늘린다",
    },
}

# 값이 이 범위를 벗어나면 실행을 거부한다(터무니없는 값으로 '성과 만들기' 방지).
SAFE_BOUNDS = {
    "stop_loss_pct": (1.5, 6.0),
    "atr_trail_mult": (1.5, 5.0),
    "min_hold_days": (0, 15),
    "confirm_period": (0, 150),
    "slow": (10, 40),
    "vix_abs_level": (20.0, 40.0),
}

DISCLAIMER = (
    "※ 연습장은 과거 일봉으로 '그때 이렇게 했다면'을 계산하는 시뮬레이션입니다. 실제 주문은 나가지 않으며 "
    "실전 잠금·원장과 무관합니다. 배당·세금·환율·호가 공백은 반영되지 않았고 현재 상장 종목만 쓰므로 "
    "생존 편향이 있습니다. 손실 원인 분류는 규칙 기반 추정입니다. 학습 창에서 좋아진 규칙이 봉인 OOS "
    "1년에서도 좋다는 보장은 없으며, 그래서 마지막 1년을 고칠 때 쓰지 않고 남겨 둡니다."
)


# ---------------------------------------------------------------------------
# 파라미터
# ---------------------------------------------------------------------------
def base_params(fee_bps=10.0, slippage_bps=10.0, overrides=None):
    """현재 전략(v2.0) 파라미터 — 백테스터 기본값 + v1.7 집중 제한 + v2.0 채택값."""
    cfg = dict(backtester.DEFAULT_PARAMS)
    cfg.update(backtester.V17_OVERRIDES)
    cfg.update(backtester.V20_OVERRIDES)
    cfg["fee_bps"] = float(fee_bps)
    cfg["slippage_bps"] = float(slippage_bps)
    cfg.update(overrides or {})
    return cfg


def check_rule_value(param, value):
    """바꾸려는 값이 안전 범위 안인지 확인한다. 범위 밖이면 ValueError."""
    if param not in SAFE_BOUNDS:
        raise ValueError(f"연습장이 바꿀 수 없는 파라미터입니다: {param}")
    lo, hi = SAFE_BOUNDS[param]
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{param} 값이 숫자가 아닙니다: {value!r}") from exc
    if not math.isfinite(v) or not (lo <= v <= hi):
        raise ValueError(f"{param} 값 {value!r} 은(는) 안전 범위 {lo}~{hi} 밖입니다")
    return int(v) if isinstance(value, int) and not isinstance(value, bool) else v


# ---------------------------------------------------------------------------
# 데이터 분할 — 학습 창과 봉인 OOS 창
# ---------------------------------------------------------------------------
def split_windows(dates, warmup_days=WARMUP_DAYS, oos_days=OOS_DAYS,
                  min_train_days=MIN_TRAIN_DAYS, min_oos_days=MIN_OOS_DAYS):
    """날짜 축을 [예열 | 학습 | 봉인 OOS] 로 나눈다.

    봉인 OOS 는 **항상 마지막 구간**이고 학습 창은 그 앞이다. 두 구간은 겹치지 않는다.
    데이터가 짧으면 OOS 를 줄이되 `min_oos_days` 밑으로는 내리지 않고, 그래도 안 되면
    한국어 사유와 함께 ValueError 를 낸다(조용히 겹치게 만들지 않는다).
    """
    dates = list(dates or [])
    n = len(dates)
    warmup = max(0, int(warmup_days))
    min_train = max(1, int(min_train_days))
    min_oos = max(1, int(min_oos_days))
    if n < warmup + min_train + min_oos:
        raise ValueError(
            f"일봉이 부족합니다(전체 {n}일). 예열 {warmup}일 + 학습 최소 {min_train}일 + "
            f"봉인 OOS 최소 {min_oos}일 = {warmup + min_train + min_oos}일 이상 필요합니다."
        )
    oos = min(int(oos_days), n - warmup - min_train)
    oos_start = n - oos
    train_start = warmup
    return {
        "ok": True,
        "total_days": n,
        "warmup_days": warmup,
        "train_start_idx": train_start,
        "train_end_idx": oos_start,
        "oos_start_idx": oos_start,
        "oos_end_idx": n,
        "train_days": oos_start - train_start,
        "oos_days": oos,
        "train_start": dates[train_start],
        "train_end": dates[oos_start - 1],
        "oos_start": dates[oos_start],
        "oos_end": dates[-1],
        "sealed": True,
    }


# ---------------------------------------------------------------------------
# 시장 상황(손실 원인 분류용)
# ---------------------------------------------------------------------------
def _sma_skip_none(values, i, period):
    """결측(None)을 건너뛴 단순이평. 유효값이 80% 미만이면 None(미래 정보 없음)."""
    if period <= 0 or i + 1 < period:
        return None
    window = [v for v in values[i + 1 - period:i + 1] if v is not None]
    if len(window) < max(2, int(period * 0.8)):
        return None
    return sum(window) / len(window)


def build_market_context(dates, aligned, vix_axis=None, vix_ma=20, vix_spike_mult=1.3,
                         vix_abs_level=30.0, regime_period=200):
    """날짜별 '약세장(SPY < SMA200)'·'VIX 급등/공포' 여부.

    각 날짜는 그날까지의 값만 쓴다(미래 정보 없음). 손실 거래를 원인별로 나눌 때 쓴다.
    """
    spy_closes = ((aligned or {}).get(backtester.BENCHMARK) or {}).get("closes") or []
    spy_bear = {}
    for i, d in enumerate(dates):
        close = spy_closes[i] if i < len(spy_closes) else None
        sma = _sma_skip_none(spy_closes, i, int(regime_period))
        spy_bear[d] = bool(close is not None and sma is not None and close < sma)
    series = list(vix_axis or [])
    vix_hot = {}
    for i, d in enumerate(dates):
        level = series[i] if i < len(series) else None
        hot = False
        if level:
            vma = _sma_skip_none(series, i, int(vix_ma))
            spike = bool(vma and level > vma * float(vix_spike_mult))
            hot = bool(spike or level > float(vix_abs_level))
        vix_hot[d] = hot
    return {"spy_bear": spy_bear, "vix_hot": vix_hot, "vix_available": bool(series)}


# ---------------------------------------------------------------------------
# 손실 분류
# ---------------------------------------------------------------------------
def bucket_of_trade(trade, context):
    """손실 거래 1건을 원인 버킷 하나로 분류한다(우선순위 고정)."""
    reason = str(trade.get("reason") or "")
    entry = trade.get("entry")
    ctx = context or {}
    if reason.startswith(("손절", "ATR손절")):
        return BUCKET_STOP
    if (ctx.get("vix_hot") or {}).get(entry):
        return BUCKET_VIX
    hold = int(trade.get("hold_days") or 0)
    if ("트레일링" in reason or "ATR트레일" in reason) and hold <= EARLY_TRAIL_HOLD_DAYS:
        return BUCKET_EARLY_TRAIL
    if (ctx.get("spy_bear") or {}).get(entry):
        return BUCKET_TREND
    return BUCKET_CHOP


def classify_losses(trades, context, top_examples=3):
    """손실(pnl<0)로 끝난 거래만 골라 원인 버킷별로 묶는다.

    반환: (buckets, total_loss_usd)
      buckets — 손실 금액이 큰 순서로 정렬된 리스트. 각 항목:
        bucket / count / loss_usd(음수 합계) / loss_abs_usd / share_pct /
        avg_pnl_pct / examples / rule(그 버킷에 대응하는 규칙)
    """
    buckets = {name: {"bucket": name, "count": 0, "loss_usd": 0.0, "pnl_pct_sum": 0.0,
                      "examples": [], "rule": dict(RULES.get(name) or {})}
               for name in LOSS_BUCKETS}
    total_loss = 0.0
    for trade in trades or []:
        pnl = trade.get("pnl")
        if pnl is None or float(pnl) >= 0:
            continue
        name = bucket_of_trade(trade, context)
        slot = buckets[name]
        slot["count"] += 1
        slot["loss_usd"] += float(pnl)
        slot["pnl_pct_sum"] += float(trade.get("pnl_pct") or 0.0)
        total_loss += float(pnl)
        if len(slot["examples"]) < top_examples:
            slot["examples"].append(
                f"{trade.get('symbol') or '?'} {trade.get('entry')}→{trade.get('exit')} "
                f"{float(trade.get('pnl_pct') or 0.0):+.2f}% ({trade.get('reason') or '사유 미기록'})"
            )
    total_abs = abs(total_loss)
    out = []
    for name in LOSS_BUCKETS:
        slot = buckets[name]
        slot["loss_usd"] = round(slot["loss_usd"], 2)
        slot["loss_abs_usd"] = round(abs(slot["loss_usd"]), 2)
        slot["share_pct"] = round(abs(slot["loss_usd"]) / total_abs * 100, 1) if total_abs else 0.0
        slot["avg_pnl_pct"] = (round(slot["pnl_pct_sum"] / slot["count"], 2)
                               if slot["count"] else 0.0)
        slot.pop("pnl_pct_sum", None)
        out.append(slot)
    out.sort(key=lambda b: b["loss_abs_usd"], reverse=True)
    return out, round(total_loss, 2)


# ---------------------------------------------------------------------------
# 구간 시뮬레이션
# ---------------------------------------------------------------------------
def _slice(aligned, dates, aux, lo, hi, warmup):
    start = max(0, int(lo) - max(0, int(warmup)))
    seg_dates = dates[start:hi]
    seg_aligned = {s: {k: aligned[s][k][start:hi] for k in OHLC_KEYS} for s in aligned}
    seg_aux = None
    if aux and aux.get("vix"):
        seg_aux = {"vix": list(aux["vix"])[start:hi]}
    return seg_dates, seg_aligned, seg_aux, int(lo) - start


def simulate_window(dates, aligned, params, lo, hi, initial_cash, aux=None,
                    warmup=WARMUP_DAYS, trade_symbols=None):
    """[lo, hi) 구간만 매매하되 지표는 lo 직전 `warmup` 봉으로 예열한다.

    예열 구간은 **거래·자산기록을 하지 않는다**(backtester._simulate 의 start_idx 규칙).
    `trade_symbols` 를 주면 그 종목만 매매하고, 벤치마크(SPY)는 레짐 기준으로만 쓴다.
    """
    seg_dates, seg_aligned, seg_aux, start_idx = _slice(aligned, dates, aux, lo, hi, warmup)
    if start_idx >= len(seg_dates) - 1:
        raise ValueError("시뮬레이션 구간이 너무 짧습니다(거래할 봉이 없습니다).")
    metrics, curve, trades = backtester._simulate(
        seg_dates, seg_aligned, dict(params), True, initial_cash, start_idx, aux=seg_aux,
        trade_symbols=trade_symbols)
    return metrics, curve, trades


def buy_and_hold(dates, aligned, params, lo, hi, initial_cash, symbol=None):
    """같은 구간 '그 종목을 사서 들고만 있기'(수수료·슬리피지 동일 조건).

    symbol 이 없으면 고른 종목(aligned 의 첫 키)을 쓴다 — backtester._benchmark 는 SPY 를
    우선하므로, 종목 1개만 담은 aligned 를 넘겨 같은 함수로 계산한다.
    """
    sym = symbol or next(iter(aligned))
    seg_dates = dates[lo:hi]
    seg_aligned = {sym: {k: aligned[sym][k][lo:hi] for k in OHLC_KEYS}}
    metrics, curve = backtester._benchmark(seg_dates, seg_aligned, dict(params), initial_cash)
    return metrics, curve


def _numbers(metrics):
    """화면·보고에 쓰는 핵심 수치만 추린다."""
    keys = ("total_return_pct", "cagr_pct", "sharpe", "sortino", "calmar", "mdd_pct",
            "profit_factor", "win_rate_pct", "trades", "avg_trade_pct", "avg_win_pct",
            "avg_loss_pct", "avg_hold_days", "exposure_pct", "costs_pct", "final_equity")
    return {k: (metrics or {}).get(k) for k in keys}


# ---------------------------------------------------------------------------
# 데이터 준비
# ---------------------------------------------------------------------------
def _normalize_universe(universe):
    symbols = []
    for raw in universe or []:
        sym = str(raw or "").strip().upper()
        if not sym:
            continue
        if not TICKER_RE.fullmatch(sym):
            raise ValueError(f"티커 형식이 아닙니다: {sym[:20]!r} (영문·숫자·. - = ^ 조합 8자 이내)")
        if sym not in symbols:
            symbols.append(sym)
    if not symbols:
        raise ValueError("연습장을 돌릴 종목이 없습니다(예: QQQ · AAPL).")
    if backtester.BENCHMARK not in symbols:
        symbols.append(backtester.BENCHMARK)
    return symbols


def _fetch_history(symbol, need):
    """5년치를 먼저 받고, 부족하면 캐시 없이 5년/10년치를 다시 받는다.

    market_data 의 디스크 캐시는 기간(range)을 키로 쓰지 않아 2년치가 남아 있을 수 있다.
    연습장은 학습+봉인 구간이 길어야 의미가 있으므로, 짧은 캐시는 **네트워크로 다시 받아** 덮어쓴다.
    """
    target = max(int(need), int(LONG_HISTORY_DAYS))
    rows = market_data.fetch_history(symbol, range_="5y") or []
    if len(rows) < target:
        for span in ("5y", "10y"):
            longer = market_data.fetch_history(symbol, range_=span, use_cache=False) or []
            if len(longer) > len(rows):
                rows = longer
            if len(rows) >= target:
                break
    return rows


def load_histories(symbols, fetch=True, histories=None):
    """종목별 일봉. 반환: ({sym: rows}, missing)."""
    if histories is not None:
        loaded = {s: list(rows) for s, rows in histories.items() if rows}
        missing = [s for s in symbols if s not in loaded]
        return loaded, missing
    if not fetch:
        raise ValueError("데이터 없이 실행할 수 없습니다(네트워크 사용에 동의가 필요합니다).")
    need = WARMUP_DAYS + MIN_TRAIN_DAYS + MIN_OOS_DAYS
    loaded, missing = {}, []
    for sym in symbols:
        try:
            rows = _fetch_history(sym, need)
        except Exception as exc:      # noqa: BLE001 — 한 종목 실패가 전체를 막지 않게(사유는 남긴다)
            market_data._last_errors[f"trading_loop:{sym}"] = str(exc)
            rows = []
        if rows:
            loaded[sym] = rows
        else:
            missing.append(sym)
    return loaded, missing


def _align_dates(histories, symbols):
    """공통 날짜 축 + 종목별 정렬(OHLC). SPY 날짜를 기준으로 한다."""
    bench_rows = histories[backtester.BENCHMARK]
    dates = sorted({r["date"] for r in bench_rows})
    aligned = backtester._align({s: histories[s] for s in symbols}, dates)
    return dates, aligned


def _vix_axis(dates, vix_rows):
    if not vix_rows:
        return None
    by_date = {r.get("date"): r.get("c") for r in vix_rows}
    return [by_date.get(d) for d in dates]


# ---------------------------------------------------------------------------
# 최적화 루프
# ---------------------------------------------------------------------------
def limit_hint(value):
    """사용자에게 보여 줄 반복 상한(1~MAX_ITERATIONS). 0·None·글자는 안전하게 보정한다."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return MAX_ITERATIONS
    return max(1, min(n, MAX_ITERATIONS))


def _next_target(buckets, attempts):
    """손실이 가장 큰 버킷부터, 아직 시도하지 않은 후보값이 남은 규칙을 고른다."""
    for slot in buckets:
        if not slot["count"]:
            continue
        rule = RULES.get(slot["bucket"])
        if not rule:
            continue
        param = rule["param"]
        for value in rule["ladder"]:
            try:
                value = check_rule_value(param, value)
            except ValueError:
                continue
            if (slot["bucket"], param, float(value)) in attempts:
                continue
            return slot, rule, value
    return None, None, None


def _step_row(iteration, slot, rule, old, new, metrics, accepted, baseline_return):
    return {
        "iteration": iteration,
        "bucket": slot["bucket"],
        "param": rule["param"],
        "label": rule["label"],
        "from": old,
        "to": new,
        "changed_rule": f"{rule['label']} ({rule['param']} {old:g} → {new:g})",
        "reason": (f"{slot['bucket']} 손실 {abs(slot['loss_usd']):,.2f}달러"
                   f"(전체 손실의 {slot['share_pct']:.0f}%)가 가장 커서 — {rule['why']}"),
        "return_pct": metrics.get("total_return_pct"),
        "sharpe": metrics.get("sharpe"),
        "mdd_pct": metrics.get("mdd_pct"),
        "trade_count": metrics.get("trades"),
        "accepted": bool(accepted),
        "delta_return_pct": round(float(metrics.get("total_return_pct") or 0.0)
                                  - float(baseline_return or 0.0), 2),
    }


def optimize_on_training(dates, aligned, params, window, initial_cash, context, aux=None,
                         max_iterations=MAX_ITERATIONS, warmup=WARMUP_DAYS,
                         trade_symbols=None):
    """학습 창에서 '손실이 가장 큰 원인 → 규칙 하나' 를 최대 5회 반복한다.

    반환: dict(baseline, tuned, loss_buckets, steps, changed, stop_reason, trades)
    """
    lo, hi = window["train_start_idx"], window["train_end_idx"]
    base = dict(params)
    base_metrics, _curve, base_trades = simulate_window(
        dates, aligned, base, lo, hi, initial_cash, aux=aux, warmup=warmup,
        trade_symbols=trade_symbols)
    buckets, total_loss = classify_losses(base_trades, context)
    best_params = dict(base)
    best_metrics = base_metrics
    best_trades = base_trades
    best_buckets = buckets
    changed = {}
    steps = []
    attempts = set()
    tried_buckets = set()
    rejects = 0
    stop_reason = f"최대 반복({limit_hint(max_iterations)}회)에 도달"
    limit = limit_hint(max_iterations)
    loss_causes = max(1, sum(1 for b in buckets if b["count"]))
    for iteration in range(1, limit + 1):
        slot, rule, value = _next_target(best_buckets, attempts)
        if slot is None:
            stop_reason = "바꿀 수 있는 규칙 후보를 모두 시도함"
            break
        param = rule["param"]
        old = best_params.get(param)
        attempts.add((slot["bucket"], param, float(value)))
        tried_buckets.add(slot["bucket"])
        candidate = dict(best_params)
        candidate[param] = value
        try:
            metrics, _c, trades = simulate_window(
                dates, aligned, candidate, lo, hi, initial_cash, aux=aux, warmup=warmup,
                trade_symbols=trade_symbols)
        except ValueError as exc:
            steps.append({"iteration": iteration, "bucket": slot["bucket"], "param": param,
                          "label": rule["label"], "from": old, "to": value,
                          "changed_rule": f"{rule['label']} ({param} {old:g} → {value:g})",
                          "reason": f"시뮬레이션 실패: {exc}", "return_pct": None,
                          "sharpe": None, "mdd_pct": None, "trade_count": 0,
                          "accepted": False, "delta_return_pct": None})
            rejects += 1
            if rejects >= REJECT_LIMIT and len(tried_buckets) >= loss_causes:
                stop_reason = "모든 손실 원인을 한 번씩 시도했지만 개선이 없어 중단"
                break
            continue
        improved = (float(metrics.get("total_return_pct") or 0.0)
                    > float(best_metrics.get("total_return_pct") or 0.0) + 1e-9)
        steps.append(_step_row(iteration, slot, rule, old, value, metrics, improved,
                               base_metrics.get("total_return_pct")))
        if improved:
            changed[param] = {"from": old, "to": value, "bucket": slot["bucket"],
                              "label": rule["label"]}
            best_params = candidate
            best_metrics = metrics
            best_trades = trades
            best_buckets, total_loss = classify_losses(best_trades, context)
            rejects = 0
        else:
            rejects += 1
            if rejects >= REJECT_LIMIT and len(tried_buckets) >= loss_causes:
                stop_reason = "모든 손실 원인을 한 번씩 시도했지만 개선이 없어 중단"
                break
    return {
        "baseline": _numbers(base_metrics),
        "baseline_params": base,
        "tuned": _numbers(best_metrics),
        "tuned_params": best_params,
        "loss_buckets": buckets,
        "final_loss_buckets": best_buckets,
        "total_loss_usd": total_loss,
        "loss_trades": sum(1 for t in base_trades if float(t.get("pnl") or 0) < 0),
        "steps": steps,
        "changed": changed,
        "stop_reason": stop_reason,
    }


# ---------------------------------------------------------------------------
# 봉인 OOS 판정
# ---------------------------------------------------------------------------
def judge_oos(baseline, tuned, buy_hold=None, min_trades=MIN_OOS_TRADES):
    """봉인 OOS 결과로 채택 여부를 정한다. 반환: (verdict, reason, overfit_warning)"""
    base_return = float((baseline or {}).get("total_return_pct") or 0.0)
    tuned_return = float((tuned or {}).get("total_return_pct") or 0.0)
    base_trades = int((baseline or {}).get("trades") or 0)
    tuned_trades = int((tuned or {}).get("trades") or 0)
    if tuned_trades < int(min_trades) or base_trades < int(min_trades):
        why = (f"봉인 OOS 거래가 수정 전 {base_trades}건 · 수정 후 {tuned_trades}건으로 최소 {min_trades}건에 못 미칩니다 "
               "— 이 1년만으로는 통했다/안 통했다를 말할 수 없습니다.")
        return "판단 보류(거래 부족)", why, False
    diff = round(tuned_return - base_return, 2)
    bh_text = ""
    if buy_hold is not None:
        bh_text = f" (같은 구간 단순 보유 {float(buy_hold.get('total_return_pct') or 0.0):+.2f}%)"
    if diff > 0:
        why = (f"봉인 OOS 1년에서 수정 후 {tuned_return:+.2f}% 로 수정 전 {base_return:+.2f}% 보다 {diff:+.2f}%p 좋았습니다{bh_text}. "
               "다만 1년 단일 구간 결과는 통계적 결론이 아닙니다.")
        return "OOS 검증 통과", why, False
    why = (f"봉인 OOS 1년에서 수정 후 {tuned_return:+.2f}% 로 수정 전 {base_return:+.2f}% 보다 {diff:+.2f}%p 나빴습니다{bh_text}. "
           "학습 창에만 맞춘 규칙일 수 있으니 채택하지 마세요.")
    return "과최적화 경고 — 채택 보류", why, True


# ---------------------------------------------------------------------------
# 전체 실행
# ---------------------------------------------------------------------------
def run_trading_loop(universe=None, initial_cash=37.40, fetch=True, histories=None,
                     vix_rows=None, max_iterations=MAX_ITERATIONS, params=None,
                     fee_bps=10.0, slippage_bps=10.0, warmup_days=WARMUP_DAYS,
                     oos_days=OOS_DAYS, min_train_days=MIN_TRAIN_DAYS,
                     min_oos_trades=MIN_OOS_TRADES, use_vix=True):
    """연습장 1회 실행. 실패해도 예외 대신 {'ok': False, 'error': ...} 를 돌려준다."""
    started = datetime.now()
    try:
        symbols = _normalize_universe(universe)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    ticker = next((s for s in symbols if s != backtester.BENCHMARK), backtester.BENCHMARK)
    try:
        loaded, missing = load_histories(symbols, fetch=fetch, histories=histories)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if backtester.BENCHMARK not in loaded:
        return {"ok": False, "missing": missing,
                "error": f"{backtester.BENCHMARK}(벤치마크) 일봉을 받지 못했습니다 — "
                         "네트워크를 확인하고 다시 실행해 주세요."}
    if ticker not in loaded:
        return {"ok": False, "missing": missing,
                "error": f"{ticker} 일봉을 받지 못했습니다 — 티커를 확인해 주세요."}
    symbols = [s for s in symbols if s in loaded]
    if not symbols:
        return {"ok": False, "missing": missing,
                "error": f"{ticker} 일봉을 받지 못했습니다 — 티커를 확인해 주세요."}

    dates, aligned = _align_dates(loaded, symbols)
    try:
        window = split_windows(dates, warmup_days=warmup_days, oos_days=oos_days,
                               min_train_days=min_train_days)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "total_days": len(dates)}

    cfg = base_params(fee_bps=fee_bps, slippage_bps=slippage_bps, overrides=params)
    vix_axis = _vix_axis(dates, vix_rows) if use_vix else None
    if use_vix and vix_axis is None:
        try:
            vix_axis = _vix_axis(dates, market_data.fetch_history("^VIX", range_="5y"))
        except Exception:           # noqa: BLE001 — VIX 없이도 연습장은 돌아가야 한다
            vix_axis = None
    aux = {"vix": vix_axis} if vix_axis else None
    context = build_market_context(dates, aligned, vix_axis,
                                   vix_ma=int(cfg.get("vix_ma") or 20),
                                   vix_spike_mult=float(cfg.get("vix_spike_mult") or 1.3),
                                   vix_abs_level=float(cfg.get("vix_abs_level") or 30.0))

    loop = optimize_on_training(
        dates, aligned, cfg, window, float(initial_cash), context, aux=aux,
        max_iterations=max_iterations, warmup=int(warmup_days),
        trade_symbols={ticker})

    # --- 봉인 OOS: 고칠 때 쓰지 않은 마지막 구간에서 딱 1회 ---
    oos_lo, oos_hi = window["oos_start_idx"], window["oos_end_idx"]
    oos_base_m, _c1, oos_base_t = simulate_window(
        dates, aligned, loop["baseline_params"], oos_lo, oos_hi, float(initial_cash),
        aux=aux, warmup=int(warmup_days), trade_symbols={ticker})
    oos_tuned_m, _c2, oos_tuned_t = simulate_window(
        dates, aligned, loop["tuned_params"], oos_lo, oos_hi, float(initial_cash),
        aux=aux, warmup=int(warmup_days), trade_symbols={ticker})
    oos_bh_m, _c3 = buy_and_hold(dates, aligned, cfg, oos_lo, oos_hi, float(initial_cash),
                                 symbol=ticker)

    if not loop["changed"]:
        if loop["loss_trades"] == 0:
            verdict = "손실 거래 없음 — 고칠 것이 없습니다"
            reason = "학습 창에서 손실로 끝난 거래가 없어 규칙을 바꾸지 않았습니다."
            overfit = False
        else:
            verdict = "개선 없음 — 기존 규칙 유지"
            reason = (f"{loop['stop_reason']}. 바꿔 본 규칙이 학습 창 수익률을 좋게 만들지 못해 "
                      "기존 규칙을 그대로 둡니다(아래 봉인 OOS 수정 전·후는 같은 값입니다).")
            overfit = False
    else:
        verdict, reason, overfit = judge_oos(oos_base_m, oos_tuned_m, oos_bh_m,
                                             min_trades=min_oos_trades)

    changed = loop["changed"]
    suggested = {k: v["to"] for k, v in changed.items()}
    elapsed = (datetime.now() - started).total_seconds()
    return {
        "ok": True,
        "generated_at": started.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(elapsed, 1),
        "ticker": ticker,
        "universe": symbols,
        "missing": missing,
        "initial_cash": float(initial_cash),
        "windows": window,
        "params_used": {k: cfg.get(k) for k in
                        ("fast", "slow", "ma_type", "stop_loss_pct", "take_profit_pct",
                         "trailing_stop_pct", "atr_trail_mult", "min_hold_days",
                         "confirm_period", "vix_filter", "vix_abs_level",
                         "sector_cap_pct", "sector_max_positions")},
        "baseline": loop["baseline"],
        "tuned": loop["tuned"],
        "loss_buckets": loop["loss_buckets"],
        "final_loss_buckets": loop["final_loss_buckets"],
        "loss_trades": loop["loss_trades"],
        "total_loss_usd": loop["total_loss_usd"],
        "steps": loop["steps"],
        "changed_rules": changed,
        "stop_reason": loop["stop_reason"],
        "oos": {
            "baseline": _numbers(oos_base_m),
            "tuned": _numbers(oos_tuned_m),
            "buy_hold": _numbers(oos_bh_m),
            "buy_hold_symbol": ticker,
            "baseline_trade_count": len(oos_base_t),
            "tuned_trade_count": len(oos_tuned_t),
            "baseline_trades": oos_base_t[-10:],
            "tuned_trades": oos_tuned_t[-10:],
        },
        "verdict": verdict,
        "verdict_reason": reason,
        "overfit_warning": bool(overfit),
        "suggested_params": {
            "changed": suggested,
            "full": {k: loop["tuned_params"].get(k) for k in
                     ("fast", "slow", "ma_type", "stop_loss_pct", "take_profit_pct",
                      "trailing_stop_pct", "trailing_activate_pct", "atr_stop_mult",
                      "atr_trail_mult", "min_hold_days", "confirm_period", "slow",
                      "vix_filter", "vix_abs_level", "vix_spike_mult",
                      "risk_per_trade_pct", "sector_cap_pct", "sector_max_positions")},
            "auto_applied": False,
            "note": "연습장 제안값입니다. 실전 엔진 설정·실전 잠금에는 자동 반영되지 않습니다.",
        },
        "vix_available": bool(vix_axis),
        "disclaimer": DISCLAIMER,
    }


if __name__ == "__main__":
    import json

    out = run_trading_loop(["QQQ"])
    print(json.dumps({k: v for k, v in out.items() if k not in ("disclaimer",)},
                     ensure_ascii=False, indent=2))
