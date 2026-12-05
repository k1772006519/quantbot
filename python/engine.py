"""
매매 엔진 — v1.4 전략 / v1.6 엔진
------------------------------
선택된 브로커(PAPER / KIS / TOSS) + safety.py 게이트를 거쳐 한 사이클을 수행한다.

- 손절(-2.5%) / 익절(+5%) / 고점추적 트레일링 스탑 / 추세 이탈 시 청산
  — 단, **봇이 산 물량(source='BOT')만** 매도한다.
- 진입: EMA5 > EMA20 추세 + 현재가 > EMA5 + 시세 신선도·시가 갭·RSI 가드 통과
  + AI 뉴스 리스크 필터 통과 시 소수점/정수 매수.
- v1.4: **ATR 역비중 포지션 사이징**(종목 변동성에 반대로 비중) + **포트폴리오 열(heat) 상한**
  + **시장 레짐 방어**(SPY < SMA200 이면 ATR 트레일을 조여 이익 반납·낙폭을 줄인다).
- **의사결정 로그**: 사는/파는 결정뿐 아니라 "왜 진입을 건너뛰었는지"와 그 시점의
  EMA5/EMA20/RSI14/갭/가격을 decision_logs 에 남긴다(파이프라인 진단용).
- 실전 브로커는 주문 접수 → 체결 조회 → PENDING 재확인까지 이어진다.
"""

import json
import math
import uuid
from datetime import datetime, timedelta

import concentration as conc
import database as db
import live_status
import market_data
import safety
import security
from ai_agent import risk_filter_before_buy
from brokers import get_broker
from brokers.base import OrderUncertain
from safety import check_order, market_status_text

# v1.0 기본 유니버스 (지수·섹터 ETF + 대형 우량주 + v2.1 방어 ETF TLT/GLD)
UNIVERSE = ["SPY", "QQQ", "SCHD", "SOXX", "AAPL", "NVDA", "MSFT", "TLT", "GLD"]
MAX_POSITIONS = 5
MAX_ALLOC_RATIO = 0.25      # 종목당 최대 25%
STOP_LOSS_PCT = -0.025      # -2.5% 손절
TAKE_PROFIT_PCT = 0.05      # +5.0% 익절
MIN_TRADE_USD = 1.0         # 최소 주문 금액(Toss 소수점 최소 $1)
FEE_RATE = 0.0005
MAX_UNIVERSE = 20

# KIS 지정가 주문은 즉시 체결이 어려우므로 호가 여유를 둔다(설정으로 조정 가능)
DEFAULT_KIS_SLIPPAGE_PCT = 0.3
# 청산 직후 같은 종목을 곧바로 다시 사는 휩쏘 방지
DEFAULT_REENTRY_COOLDOWN_MIN = 30
# 결과 불명(UNKNOWN/SENDING) 주문을 자동 만료시키는 시간 — 그 전까지는 해당 종목 재주문 금지
DEFAULT_UNKNOWN_EXPIRE_HOURS = 24.0

# ---------------------------------------------------------------------------
# v1.3 전략 파라미터 (IS 백테스트에서 고른 값 — OOS 1회 검증 완료)
#   진입: EMA10 > EMA30 + 현재가 > EMA10 + 현재가 > SMA50(확인 이평)
#   청산: ATR(14)×3 샹들리에 스탑(고점 기준 상향) / EMA10<EMA30 이고 평가손실
#   익절: 고정 익절 없음(추세를 끝까지 보유) — 거래 횟수·비용·휩쏘를 줄이는 핵심
# ---------------------------------------------------------------------------
DEFAULT_STRATEGY_VERSION = "v2.1"
STRATEGY_VERSIONS = ("v1.2", "v1.3", "v1.4", "v2.0", "v2.1")
V13_EMA_FAST = 10
V13_EMA_SLOW = 30
V13_CONFIRM_MA = 50
V13_ATR_MULT = 3.0
V13_TAKE_PROFIT_PCT = 0.0      # 0 = 사용 안 함

# v1.4 — IS(2021-01~2026-04-10, 2022 하락장 포함) 다년도 평가로 정한 값
V14_RISK_PER_TRADE_PCT = 2.5   # 포지션당 초기 손절 리스크 = 자산의 2.5%
V14_HEAT_PCT = 5.0             # 모든 포지션 손절리스크 합계 상한 = 자산의 5%
V14_REGIME_PERIOD = 200        # SPY SMA200
V14_REGIME_TRAIL_MULT = 2.0    # 약세장 방어 트레일(3.0 → 2.0)
V14_REGIME_BLOCK_ENTRIES = False  # 약세장 신규 매수 전면 억제(IS에서 성과 악화 → 기본 꺼짐)
V14_REGIME_ENTRY_MULT = 1.0    # 약세장 신규 진입 리스크 배수(1.0 = 축소 없음)

# v2.0 — IS(2021-01-04~2026-04-10) + 워크포워드 폴드에서만 고른 값.
#   · 포지션당 초기 손절 리스크 2.5% → 3.0% (기대값 극대화)
#   · 약세장 방어 트레일 2.0 → 1.75×ATR (이익 반납 축소)
#   · 최소 보유 5일 (휩쏘 청산 억제 — 추세·스탑 청산을 5일까지 유예)
#   봉인 OOS 는 v2.0 확정 후 1회만 검증했다(work/quantbot_v20_최종보고.md).
V20_RISK_PER_TRADE_PCT = 3.0
V20_REGIME_TRAIL_MULT = 1.75
V20_MIN_HOLD_DAYS = 5

# v2.1 — 2026-11-26 사용자 승인: BEAR 하락장 저점 분할매수(과매도 소액) + 방어 ETF(TLT/GLD) 혼합
V21_OVERSOLD_RSI = 35.0
V21_DIP_SIZE_MULT = 0.4

# v1.7 — 섹터·상관 집중 제한과 VIX 필터 (IS 검증 채택값, safety.DEFAULT_* 와 동일)
V17_SECTOR_CAP_PCT = safety.DEFAULT_SECTOR_CAP_PCT
V17_SECTOR_MAX_POSITIONS = safety.DEFAULT_SECTOR_MAX_POSITIONS
V17_CORR_THRESHOLD = safety.DEFAULT_CORR_THRESHOLD
V17_CORR_LOOKBACK = safety.DEFAULT_CORR_LOOKBACK
VIX_SYMBOL = market_data.VIX_TICKER
DEFAULT_CANCEL_AFTER_HOURS = safety.DEFAULT_ORDER_CANCEL_AFTER_HOURS


def strategy_version():
    v = (db.get_setting("strategy_version", DEFAULT_STRATEGY_VERSION) or "").strip().lower()
    return v if v in STRATEGY_VERSIONS else DEFAULT_STRATEGY_VERSION


# ---------------------------------------------------------------------------
# 설정 읽기 (대시보드에서 바꾼 값을 엔진이 실제로 사용한다)
# ---------------------------------------------------------------------------
def get_universe():
    raw = (db.get_setting("universe", "") or "").strip()
    if not raw:
        return list(UNIVERSE)
    out = []
    for token in raw.replace(";", ",").split(","):
        t = token.strip().upper()
        if t and t not in out and len(t) <= 8:
            out.append(t)
    return out[:MAX_UNIVERSE] or list(UNIVERSE)


def get_params():
    return {
        "strategy_version": strategy_version(),
        "max_positions": int(db.get_float_setting("max_positions", MAX_POSITIONS)),
        "max_alloc_ratio": db.get_float_setting("max_alloc_ratio", MAX_ALLOC_RATIO),
        "stop_loss_pct": db.get_float_setting("stop_loss_pct", STOP_LOSS_PCT),
        "take_profit_pct": db.get_float_setting("take_profit_pct", TAKE_PROFIT_PCT),
        "min_trade_usd": db.get_float_setting("min_trade_usd", MIN_TRADE_USD),
        "fractional": db.get_bool_setting("fractional_trading", True),
        "fee_rate": db.get_float_setting("fee_rate", FEE_RATE),
        "reentry_cooldown_min": db.get_float_setting(
            "reentry_cooldown_min", DEFAULT_REENTRY_COOLDOWN_MIN),
        # v1.3
        "v13_ema_fast": int(db.get_float_setting("v13_ema_fast", V13_EMA_FAST)),
        "v13_ema_slow": int(db.get_float_setting("v13_ema_slow", V13_EMA_SLOW)),
        "v13_confirm_ma": int(db.get_float_setting("v13_confirm_ma", V13_CONFIRM_MA)),
        "v13_atr_mult": db.get_float_setting("v13_atr_mult", V13_ATR_MULT),
        "v13_take_profit_pct": db.get_float_setting("v13_take_profit_pct", V13_TAKE_PROFIT_PCT),
        # v1.4
        "v14_risk_per_trade_pct": db.get_float_setting(
            "v14_risk_per_trade_pct",
            V20_RISK_PER_TRADE_PCT if strategy_version() in ("v2.0", "v2.1") else V14_RISK_PER_TRADE_PCT),
        # v2.0 — 최소 보유일(휩쏘 억제). v2.0 미만 버전에서는 쓰지 않는다.
        "v20_min_hold_days": int(db.get_float_setting("v20_min_hold_days", V20_MIN_HOLD_DAYS)),
        "v14_heat_pct": db.get_float_setting("v14_heat_pct", V14_HEAT_PCT),
        "v21_oversold_rsi": db.get_float_setting("v21_oversold_rsi", V21_OVERSOLD_RSI),
        "v21_dip_size_mult": db.get_float_setting("v21_dip_size_mult", V21_DIP_SIZE_MULT),
    }


def current_rate():
    """USD/KRW 환율 — **정상 범위의 값만** 저장하고, 실패하면 마지막 정상값을 유지한다(v2.4).

    v2.4 결함:
      ① 통신 실패 시 폴백 기본값(1,337)을 그대로 저장해 마지막 정상 환율(예: 1,420)을
         덮어썼다 → 원화 한도·원화 표시가 조용히 어긋났다.
      ② 비현실적 환율(응답 오류로 1e6 등)도 검증 없이 저장해 총자산 원화가 1억 원으로 표시됐다.
    저장값이 이상 범위면 기본 환율로 계산하되, DB 값은 건드리지 않는다.
    """
    data = market_data.fetch_exchange_rate() or {}
    if not isinstance(data, dict):
        data = {}
    stored = db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE)
    if not (safety.RATE_SANITY_MIN <= stored <= safety.RATE_SANITY_MAX):
        stored = db.DEFAULT_EXCHANGE_RATE
    fetched = db.finite_or_none(data.get("rate"))
    if fetched is not None and safety.RATE_SANITY_MIN <= fetched <= safety.RATE_SANITY_MAX:
        rate = round(float(fetched), 2)
        try:
            db.set_setting("usd_krw_rate", rate)
        except Exception as exc:      # 저장 실패가 사이클을 막지 않게(계산은 위 값으로 계속)
            _log(f"환율 저장 실패: {exc}")
        return rate, data
    # 실패/이상값 → 마지막 정상값으로 계산하고, 화면이 '실시간 아님'을 알 수 있게 표시한다.
    info = dict(data)
    info["rate"] = stored
    info["stale"] = True
    if str(info.get("source") or "").upper() in ("", "YAHOO"):
        info["source"] = "CACHED"
    _log(f"환율 응답이 비정상({data.get('rate')!r}) — 저장값 {stored:,.2f}원으로 계산합니다")
    return stored, info


def _log(msg):
    # v1.8: 로그·콘솔에 비밀값이 남지 않도록 마스킹한다.
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {security.mask_text(msg)}")


# ---------------------------------------------------------------------------
# 시세
# ---------------------------------------------------------------------------
def get_price(broker, ticker):
    try:
        price = broker.get_price(ticker)
        if price and price > 0:
            return float(price)
    except Exception as exc:  # 브로커 시세 실패 → Yahoo 폴백
        _log(f"브로커 시세 실패({ticker}): {exc}")
    data = market_data.fetch_stock_data(ticker)
    if data and data.get("current_price"):
        return float(data["current_price"])
    return None


def refresh_position_prices(broker_name, broker, params=None, regime=None):
    """봇 보유 종목의 현재가/평가손익/고점(peak)/ATR 스탑 갱신. 반환: 갱신된 포지션 목록."""
    params = params or get_params()
    version = params.get("strategy_version")
    trail_mult = None
    if version == "v1.4" and regime and regime.get("defensive"):
        trail_mult = regime.get("trail_mult")
    elif version in ("v2.0", "v2.1") and regime and regime.get("defensive"):
        # v2.0/v2.1: 약세장 방어 트레일을 1.75×ATR 로 더 좁힌다(IS·워크포워드 채택값).
        base_mult = float(regime.get("trail_mult") or V20_REGIME_TRAIL_MULT)
        trail_mult = min(base_mult, V20_REGIME_TRAIL_MULT)
    updated = []
    for pos in db.get_positions(broker=broker_name, source="BOT"):
        quote = market_data.fetch_stock_data(pos["ticker"])
        price = get_price(broker, pos["ticker"])
        if price is None and quote and quote.get("current_price"):
            price = float(quote["current_price"])
        if price is None:
            updated.append(pos)
            continue
        pnl = (price - pos["avg_price"]) * pos["shares"]
        db.update_position_price(broker_name, pos["ticker"], price, pnl)
        db.update_position_peak(broker_name, pos["ticker"], price)
        pos = dict(pos)
        pos["current_price"] = price
        pos["peak_price"] = max(float(pos.get("peak_price") or 0), price, pos["avg_price"])
        pos["unrealized_pnl"] = pnl
        pos["pnl_pct"] = ((price - pos["avg_price"]) / pos["avg_price"] * 100) if pos["avg_price"] else 0.0
        pos["quote"] = quote
        if version in ("v1.3", "v1.4", "v2.0", "v2.1"):
            new_stop = v13_stop_value(pos, quote, params, trail_mult=trail_mult)
            if new_stop:
                db.update_position_stop(broker_name, pos["ticker"], new_stop)
                pos["stop_price"] = max(float(pos.get("stop_price") or 0), new_stop)
        updated.append(pos)
    return updated


def v13_stop_value(pos, quote, params, trail_mult=None):
    """v1.3/v1.4 ATR 샹들리에 스탑 — (진입가 − N×ATR)과 (고점 − N×ATR) 중 높은 값.

    스탑은 올라가기만 하고 내려가지 않는다(DB 의 update_position_stop 이 MAX 처리).
    trail_mult 를 주면 그 배수를 쓴다(v1.4 약세장 방어 모드: 3.0 → 2.0).
    """
    mult = float(trail_mult if trail_mult is not None else (params.get("v13_atr_mult") or 0))
    atr = db.finite_or_none((quote or {}).get("atr14"))
    if mult <= 0 or not atr or atr <= 0:
        return None
    atr = float(atr)
    avg = db.finite_or_none(pos.get("avg_price")) or 0.0
    cur = db.finite_or_none(pos.get("current_price")) or avg
    peak = max(db.finite_or_none(pos.get("peak_price")) or 0.0, cur, avg)
    stop = db.finite_or_none(pos.get("stop_price")) or 0.0
    if stop <= 0:
        stop = avg - mult * atr
    return round(max(stop, peak - mult * atr), 4)


# ---------------------------------------------------------------------------
# v1.4 — 시장 레짐 / ATR 역비중 사이징
# ---------------------------------------------------------------------------
def get_regime():
    """현재 시장 레짐(SPY vs SMA200) + 방어 모드 판단.

    네트워크 실패·봉 부족이면 state=UNKNOWN 으로 돌아오고 방어를 켜지 않는다.
    """
    limits = safety.get_limits()
    try:
        info = market_data.market_regime(period=limits["regime_period"])
    except Exception as exc:  # 네트워크 예외도 크래시 없이 UNKNOWN
        info = {"state": "UNKNOWN", "reason": f"레짐 조회 실패: {exc}"}
    reg = safety.classify_regime(info)
    reg["info"] = info
    return reg


# ---------------------------------------------------------------------------
# v1.7 — VIX 변동성 / 섹터·상관 집중
# ---------------------------------------------------------------------------
def get_vix_state(limits=None):
    """현재 VIX 상태 + 필터 판단. 데이터가 없으면 hot=False(매수를 막지 않는다)."""
    limits = limits or safety.get_limits()
    mode = str(limits.get("vix_filter") or "none").lower()
    if mode == "none":
        return {"mode": "none", "hot": False, "ok": False,
                "reason": "VIX 필터 꺼짐", "level": None, "sma": None}
    try:
        snap = market_data.vix_snapshot(
            ma_period=limits.get("vix_ma"), spike_mult=limits.get("vix_spike_mult"),
            abs_level=limits.get("vix_abs_level"))
    except Exception as exc:   # 네트워크 예외가 사이클을 막으면 안 된다
        snap = {"ok": False, "hot": False, "level": None, "sma": None,
                "reason": f"VIX 조회 실패: {exc}"}
    snap["mode"] = mode
    return snap


def get_concentration_groups(symbols, limits=None):
    """유니버스+보유 종목의 섹터·상관 군 매핑(v1.7).

    corr_cluster 가 꺼져 있으면 정적 섹터만 쓴다(네트워크 불필요).
    켜져 있으면 최근 60일 일봉(디스크 캐시 6시간)으로 상관을 계산한다.
    데이터를 못 받은 종목은 정적 섹터로 떨어져 안전하다.
    """
    limits = limits or safety.get_limits()
    symbols = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    if not symbols:
        return {}
    if not limits.get("corr_cluster"):
        return conc.build_groups(symbols, None, 0.0, 0)
    lookback = int(limits.get("corr_lookback") or V17_CORR_LOOKBACK)
    closes = {}
    for sym in symbols:
        try:
            rows = market_data.fetch_history(sym, range_="6mo")
        except Exception:
            rows = None
        closes[sym] = [r.get("c") for r in (rows or [])]
    return conc.build_groups(symbols, closes, float(limits.get("corr_threshold") or 0.85), lookback)


def group_exposure(broker_name, groups=None):
    """보유 포지션을 군별 평가금액·종목수로 묶어 돌려준다(대시보드·사이징 공용)."""
    positions = db.get_positions(broker=broker_name, source="BOT")
    rows = [{"ticker": p["ticker"], "shares": p["shares"],
             "current_price": p.get("current_price") or p.get("avg_price")} for p in positions]
    return {
        "groups": groups if groups is not None else {},
        "value": conc.group_exposure_usd(rows, groups),
        "count": conc.group_count(rows, groups),
    }


def open_risk_usd(broker_name, positions=None):
    """보유 포지션의 손절까지 총 리스크(달러) — 포트폴리오 열(heat) 계산용."""
    positions = positions if positions is not None else db.get_positions(
        broker=broker_name, source="BOT")
    total = 0.0
    for p in positions:
        stop = float(p.get("stop_price") or 0)
        avg = float(p.get("avg_price") or 0)
        if stop > 0 and avg > stop:
            total += float(p["shares"]) * (avg - stop)
    return round(total, 4)


def position_target_usd(broker_name, price, data, params, cash, equity,
                        remaining_budget, positions=None, regime=None,
                        groups=None, vix=None, symbol=None, dip_buy=False):
    """v1.4 주문 금액 상한 — ATR 역비중 리스크 + 포트폴리오 열 상한 + 현금/예산.

    v1.7: 같은 섹터·상관 군 합산 비중 상한(sector_cap_pct)·종목 수 상한(sector_max_positions)과
    VIX 급등 시 진입 리스크 축소(throttle)를 같은 단계에서 적용한다.
    반환: (target_usd, 설명). 0 이면 이 종목은 주문하지 않는다.
    """
    # 백테스터와 동일한 한도: 종목 최대 비중 × 현금(수수료 여유 0.5달러) × 남은 봇 예산
    alloc_cap = min(float(equity) * params["max_alloc_ratio"],
                    max(0.0, float(cash) - 0.5), float(remaining_budget))
    target = max(0.0, alloc_cap)
    min_trade = float(params.get("min_trade_usd") or 1.0)
    notes = []
    heat_limited = False
    cap_limited = False
    if params.get("strategy_version") in ("v1.4", "v2.0", "v2.1"):
        atr = db.finite_or_none((data or {}).get("atr14"))
        atr_mult = float(params.get("v13_atr_mult") or 0)
        risk_pct = float(params.get("v14_risk_per_trade_pct") or 0)
        entry_mult = 1.0
        if regime:
            entry_mult = float(regime.get("entry_mult", 1.0) or 0.0)
        if entry_mult <= 0:
            return 0.0, f"약세 레짐 — 신규 매수 억제({regime.get('reason', '')})"
        if risk_pct > 0 and atr and float(atr) > 0 and atr_mult > 0 and price > 0:
            risk_usd = float(equity) * risk_pct / 100.0 * entry_mult
            risk_target = risk_usd * float(price) / (atr_mult * float(atr))
            target = min(target, risk_target)
            notes.append(f"리스크 {risk_pct:g}%×{entry_mult:g} → ${risk_target:,.2f}")
            heat_pct = float(params.get("v14_heat_pct") or 0)
            if heat_pct > 0:
                room = float(equity) * heat_pct / 100.0 - open_risk_usd(broker_name, positions)
                if room <= 1e-9:
                    return 0.0, f"포트폴리오 열(heat) 상한 {heat_pct:g}% 도달 — 신규 진입 불가"
                heat_target = room / (atr_mult * float(atr)) * float(price)
                target = min(target, heat_target)
                if heat_target < min_trade:
                    heat_limited = True      # 열 상한이 $1 보다 작다 → 상향 금지
                notes.append(f"열 여유 ${room:,.2f} → ${heat_target:,.2f}")
        elif risk_pct > 0 and params.get("v14_heat_pct"):
            notes.append("ATR 없음 — 고정 비중으로 대체")

        # --- v1.7 집중 제한 + VIX 스로틀 ---
        limits = safety.get_limits()
        cap_pct = float(limits.get("sector_cap_pct") or 0.0)
        max_in_group = int(limits.get("sector_max_positions") or 0)
        if cap_pct > 0 or max_in_group > 0:
            rows = [{"ticker": p.get("ticker"), "shares": p.get("shares"),
                     "current_price": p.get("current_price") or p.get("avg_price")}
                    for p in (positions if positions is not None
                              else db.get_positions(broker=broker_name, source="BOT"))]
            gkey = conc.group_key(symbol, groups)
            if max_in_group > 0 and conc.group_count(rows, groups).get(gkey, 0) >= max_in_group:
                return 0.0, (f"같은 섹터/상관 군 최대 {max_in_group}종목 보유 중 "
                             f"(군 {gkey}) — 추가 진입 금지")
            if cap_pct > 0:
                exposure = conc.group_exposure_usd(rows, groups).get(gkey, 0.0)
                room = float(equity) * cap_pct / 100.0 - exposure
                if room <= 1e-9:
                    return 0.0, (f"같은 섹터/상관 군 비중 상한 {cap_pct:g}% 도달 "
                                 f"(군 {gkey} ${exposure:,.2f}) — 추가 진입 금지")
                if room < target:
                    target = room
                    notes.append(f"군 {gkey} 여유 ${room:,.2f}")
                cap_limited = room < min_trade
        if vix and vix.get("hot") and str(vix.get("mode")) == "throttle":
            mult = float(limits.get("vix_throttle_mult") or 0.5)
            target *= mult
            notes.append(f"VIX 급등 — 진입 리스크 ×{mult:g}")
    if dip_buy:
        dip_mult = float(params.get("v21_dip_size_mult") or V21_DIP_SIZE_MULT)
        target *= dip_mult
        notes.append(f"저점 분할매수 ×{dip_mult:g}")
    target = min(target, max(0.0, float(cash) - 0.5))
    if target < min_trade:
        if heat_limited:
            return 0.0, f"포트폴리오 열(heat) 여유 부족 (${target:,.2f} < 최소 ${min_trade:,.2f})"
        if cap_limited:
            return 0.0, f"군 비중 상한 여유 부족 (${target:,.2f} < 최소 ${min_trade:,.2f})"
        # 소액 시드에서 리스크 목표가 $1 미만으로 내려가 주문이 죽지 않도록 $1까지 올린다.
        if float(cash) >= min_trade and float(remaining_budget) >= min_trade:
            target = min(min_trade, float(cash) - 0.5 if float(cash) > min_trade else float(cash))
            notes.append(f"최소 주문 ${min_trade:,.2f}로 상향")
        else:
            return 0.0, f"배정 예산 부족 (${max(0.0, target):,.2f} < 최소 ${min_trade:,.2f})"
    return round(max(0.0, target), 2), " · ".join(notes)


def qty_for_target(price, target, min_trade, fractional=True, cash=None):
    """목표 금액을 수량으로 변환. 소수점 3자리(내림) 후 최소금액 미달이면 올림한다.

    v1.9.1: NaN/Infinity 가 들어오면 계산하지 않고 0주를 돌려준다(예전에는 round(nan) 이
    ValueError 를 내 사이클 전체가 죽었다).
    """
    price = db.finite_or_none(price)
    target = db.finite_or_none(target)
    cash = db.finite_or_none(cash) if cash is not None else None
    if price is None or target is None or price <= 0 or target <= 0:
        return 0.0
    if fractional:
        raw = (target / price) * 1000
        if not math.isfinite(raw):
            return 0.0        # 극단값(1e-12 가격 × 1e12 금액 등) — 주문하지 않는다
        qty = int(min(raw, 1e12)) / 1000.0
        if qty * price < float(min_trade) - 1e-9:
            raw_min = (float(min_trade) / price) * 1000
            qty = (math.ceil(min(raw_min, 1e12)) / 1000.0) if math.isfinite(raw_min) else 0.0
        if cash is not None and price > 0:
            raw_cash = ((float(cash) - 0.5) / price) * 1000
            if not math.isfinite(raw_cash):
                qty = 0.0
            elif qty * price > float(cash) - 0.5:
                qty = int(raw_cash) / 1000.0
    else:
        raw = target // price
        qty = float(int(min(raw, 1e12)))
        if cash is not None and qty * price > float(cash):
            raw_cash = float(cash) // price
            qty = float(int(min(raw_cash, 1e12)))
    return max(0.0, qty)


def add_reflection_once(created_at, issue_prefix, issue, lesson, rule, version="v1.4"):
    """같은 날 같은 이슈(접두어)의 회고는 한 번만 기록한다 — 표·리포트 잡음 방지."""
    day = str(created_at)[:10]
    try:
        for r in db.get_reflections(limit=80):
            if ((r.get("issue_identified") or "").startswith(issue_prefix)
                    and str(r.get("created_at") or "").startswith(day)):
                return False
    except Exception as exc:
        # 중복 회고 방지용 조회 실패 — 매매·기록 자체를 막지 않는다.
        _log(f"회고 중복 확인 실패: {exc}")
    db.add_reflection(created_at, issue, lesson, rule, version=version)
    return True


# ---------------------------------------------------------------------------
# 의사결정 로깅
# ---------------------------------------------------------------------------
def _snapshot(data, price=None):
    data = data or {}
    return {
        "price": price if price is not None else data.get("current_price"),
        "ema5": data.get("ema5"),
        "ema20": data.get("ema20"),
        "rsi14": data.get("rsi14"),
        "gap_pct": data.get("gap_pct"),
        "trend": data.get("trend"),
        "quote_time": data.get("quote_time"),
        "data_age_min": data.get("data_age_min"),
    }


def log_decision(broker, symbol, action, decision, reason, data=None, price=None,
                 created_at=None, extra=None):
    """decision: EXECUTED / SKIPPED / BLOCKED / HOLD"""
    snap = _snapshot(data, price)
    try:
        db.add_decision_log(
            broker, symbol, action, decision, reason,
            price=snap["price"], ema5=snap["ema5"], ema20=snap["ema20"],
            rsi14=snap["rsi14"], gap_pct=snap["gap_pct"], trend=snap["trend"],
            quote_time=snap["quote_time"], data_age_min=snap["data_age_min"],
            extra=extra, created_at=created_at,
        )
    except Exception as exc:  # 로깅 실패가 매매를 막으면 안 된다
        _log(f"의사결정 로그 기록 실패({symbol}): {exc}")


# ---------------------------------------------------------------------------
# 주문 실행 (안전장치 → 브로커)
# ---------------------------------------------------------------------------
def _limit_price(broker_name, side, price):
    if broker_name != "KIS":
        return round(price, 2)
    slip = db.get_float_setting("kis_limit_slippage_pct", DEFAULT_KIS_SLIPPAGE_PCT) / 100.0
    return round(price * (1 + slip) if side == "BUY" else price * (1 - slip), 2)


def new_client_order_id(broker_name):
    """주문 멱등키 — 브로커 전송 전에 만들어 DB에도 남긴다(재시도·재시작 중복 방지)."""
    return f"qb-{str(broker_name).lower()}-{uuid.uuid4().hex[:20]}"


def _applied_qty(broker_name, order_id):
    """그 주문으로 이미 원장에 반영된 체결 수량 합계(부분체결 잔량 계산용)."""
    if not order_id:
        return 0.0
    total = 0.0
    for t in db.get_fills_for_order(broker_name, order_id):
        total += float(t.get("qty") or 0.0)
    return round(total, 6)


KNOWN_ORDER_STATUSES = (
    "SENDING", "SENT", "PENDING", "PARTIALLY_FILLED", "FILLED", "CANCELED",
    "REJECTED", "ERROR", "BLOCKED", "UNKNOWN", "CANCEL_REQUESTED", "CANCEL_UNKNOWN",
    "NOT_CANCELABLE", "UNRESOLVED_EXPIRED", "RESOLVED_MANUAL", "REPLACED", "DRY_RUN",
)


def apply_order_fill(broker_name, symbol, side, cum_filled, avg_price, reason,
                     order_id=None, fee_rate=None):
    """누적 체결수량을 받아 **증분만** 원장에 반영한다(부분체결 재적용 방지).

    반환: 이번에 반영한 증분 수량.
    """
    cum_filled = db.finite_or_none(cum_filled)
    avg_price = db.finite_or_none(avg_price)
    if cum_filled is None or avg_price is None:
        _log(f"체결 정보가 유한한 숫자가 아님({symbol}): 수량 {cum_filled} / 가격 {avg_price}")
        return 0.0
    applied = _applied_qty(broker_name, order_id)
    delta = round(cum_filled - applied, 6)
    if delta <= 1e-9:
        if delta < -1e-6:
            # 브로커가 누적 체결을 더 적게 보고(취소·정정 직후)해도 이미 반영한 양은 되돌리지 않는다.
            _log(f"체결 누적 보고가 원장보다 작음({symbol} {order_id}): 원장 {applied:g}주 / 보고 {cum_filled:g}주")
        return 0.0
    price = float(avg_price)
    rate = db.finite_or_none(fee_rate)
    rate = FEE_RATE if rate is None or rate < 0 else rate
    fee = round(delta * price * rate, 4)
    apply_fill(broker_name, symbol, side, delta, price, reason, order_id=order_id, fee=fee)
    return delta


def execute_order(broker_name, broker, symbol, side, qty, price, reason,
                  rate=None, order_type="LIMIT", now=None, ignore_market_hours=False,
                  quote=None, entry=False, regime=None):
    """
    안전장치 검사를 통과하면 주문하고, 차단되면 드라이런 미리보기만 남긴다.

    주문 순서(v1.5): **DB 선기록(SENDING) → 브로커 전송 → 상태 동기화**.
    프로세스가 전송 도중 죽어도 재시작 시 미확정 주문이 남아 중복 매수를 막는다.
    반환: {'ok','blocked','dry_run','safety','order','qty','price','message','amount_usd','uncertain'}
    """
    rate = float(rate or db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE))
    order_type = order_type or "LIMIT"
    quote_price = float(price)
    send_price = _limit_price(broker_name, side, quote_price) if order_type == "LIMIT" else quote_price

    safety_res = check_order(
        broker_name, symbol, side, qty, send_price, order_type=order_type, rate=rate,
        now=now, ignore_market_hours=ignore_market_hours, quote=quote, entry=entry,
        regime=regime,
    )
    amount_usd = round(float(qty) * send_price, 2)

    if not safety_res.allowed:
        # 차단되어도 "무엇을 하려 했는지"는 드라이런으로 남긴다(새 주문 id 소비 없음).
        try:
            preview = broker.place_order(symbol, side, qty, send_price, order_type, dry_run=True)
            message = preview.get("message", "")
        except Exception as exc:
            message = f"드라이런 미리보기 실패: {exc}"
        db.log_order(
            broker_name, symbol, side, qty, send_price, order_type, status="BLOCKED",
            message=f"{safety_res.reason_text} | {message}", dry_run="Y",
        )
        db.add_trade(
            broker_name, symbol, side.upper(), send_price, qty, fee=0.0, pnl=0.0,
            reason=f"[차단/드라이런] {reason} — {safety_res.reason_text}", status="BLOCKED",
            amount_usd=amount_usd,
        )
        log_decision(broker_name, symbol, side, "BLOCKED", safety_res.reason_text,
                     data=quote, price=send_price, created_at=_now_str(now),
                     extra={"requested_price": quote_price})
        return {
            "ok": False, "blocked": True, "dry_run": True, "safety": safety_res,
            "order": None, "qty": qty, "price": send_price,
            "message": f"차단: {safety_res.reason_text}", "amount_usd": amount_usd,
            "uncertain": False,
        }

    # 1) 전송 전 선기록 — 여기서 죽어도 '무엇을 보내려 했는지'가 남는다.
    client_order_id = new_client_order_id(broker_name)
    order_row = db.log_order(
        broker_name, symbol, side, qty, send_price, order_type, status="SENDING",
        client_order_id=client_order_id, message="브로커 전송 전 선기록", dry_run="N",
    )

    # 2) 브로커 전송
    try:
        result = broker.place_order(symbol, side, qty, send_price, order_type, dry_run=False,
                                    client_order_id=client_order_id, apply_in_broker=False)
    except OrderUncertain as exc:
        # 주문이 접수됐을 수도 있다 → 재주문 금지, UNKNOWN 으로 남기고 체결 조회로만 확정.
        db.update_order(order_row, status="UNKNOWN", message=str(exc))
        db.add_trade(broker_name, symbol, side, send_price, qty, 0.0, 0.0,
                     f"주문 결과 불명: {reason} ({exc}) — 중복 주문 금지", status="UNKNOWN",
                     amount_usd=amount_usd)
        log_decision(broker_name, symbol, side, "UNKNOWN", f"주문 결과 불명: {exc}",
                     data=quote, price=send_price, created_at=_now_str(now))
        add_reflection_once(
            _now_str(now), f"{symbol} {side} 주문 결과 불명",
            f"{symbol} {side} 주문 결과 불명(UNKNOWN)",
            f"{exc}", "불명 상태에서는 절대 재주문하지 않고 체결 조회로만 확인",
            version="v1.5",
        )
        return {"ok": False, "blocked": False, "dry_run": False, "safety": safety_res,
                "order": {"order_id": None, "status": "UNKNOWN", "raw": {}},
                "qty": qty, "price": send_price,
                "message": f"주문 결과 불명: {exc}", "amount_usd": amount_usd, "uncertain": True}
    except Exception as exc:
        # 거절(4xx·잔고부족·장외 등) — 주문이 처리되지 않았으므로 원장은 그대로 둔다.
        db.update_order(order_row, status="REJECTED", message=str(exc))
        db.add_trade(broker_name, symbol, side, send_price, qty, 0.0, 0.0,
                     f"주문 실패: {reason} ({exc})", status="REJECTED", amount_usd=amount_usd)
        log_decision(broker_name, symbol, side, "BLOCKED", f"주문 실패: {exc}",
                     data=quote, price=send_price, created_at=_now_str(now))
        return {"ok": False, "blocked": False, "dry_run": False, "safety": safety_res,
                "order": None, "qty": qty, "price": send_price,
                "message": f"주문 실패: {exc}", "amount_usd": amount_usd, "uncertain": False}

    # 3) 상태 동기화
    order_id = result.get("order_id")
    status = result.get("status", "SENT")
    filled = float(result.get("filled_qty") or 0.0)
    fill_price = float(result.get("avg_fill_price") or send_price)
    db.update_order(order_row, order_id=order_id, status=status,
                    message=result.get("message", ""))

    if status == "FILLED" and filled > 0:
        try:
            apply_order_fill(broker_name, symbol, side, filled, fill_price, reason,
                             order_id=order_id or client_order_id)
        except Exception as exc:  # 체결 반영 오류가 사이클을 중단시키지 않게
            db.update_order(order_row, status="ERROR", message=f"체결 반영 실패: {exc}")
            _log(f"체결 반영 실패({symbol}): {exc}")
            # v2.4: 실제로는 체결됐는데 원장 반영만 실패한 경우 — 이력에 남기지 않으면
            # 사용자는 trades 표에서 그 매매를 영원히 볼 수 없다(현금·보유도 실제와 어긋난다).
            # status='ERROR' 행은 회계·손익 집계에서 제외되므로 이중 계산은 없다.
            try:
                db.add_trade(
                    broker_name, symbol, side, fill_price, filled, fee=0.0, pnl=0.0,
                    reason=f"체결 반영 실패(원장 미기록 — 증권사 앱에서 실제 체결 확인 필요): {reason} ({exc})",
                    status="ERROR", order_id=order_id, amount_usd=round(filled * fill_price, 4),
                )
                db.log_safety_event(
                    "ERROR", "체결 반영 실패",
                    f"{symbol} {side} {filled:g}주 @ ${fill_price:,.2f} — {exc}", broker_name,
                )
            except Exception as log_exc:
                _log(f"체결 반영 실패 이력 기록 실패({symbol}): {log_exc}")
            return {"ok": False, "blocked": False, "dry_run": False, "safety": safety_res,
                    "order": {"order_id": order_id, "status": "ERROR", "raw": result},
                    "qty": qty, "price": send_price,
                    "message": f"체결 반영 실패: {exc}", "amount_usd": amount_usd,
                    "uncertain": False}
        db.update_order(order_row, status="FILLED", filled_qty=filled, avg_fill_price=fill_price)
    elif broker.is_external and order_id:
        # 접수만 된 상태 → 즉시 한 번 체결 확인 (못 채워지면 PENDING/PARTIAL 로 남긴다)
        try:
            st = broker.get_order_status(order_id, symbol=symbol)
        except Exception as exc:
            db.update_order(order_row, message=f"{result.get('message', '')} / 체결조회 실패: {exc}")
        else:
            f_qty = float(st.get("filled_qty") or 0.0)
            f_price = float(st.get("avg_fill_price") or send_price)
            db.update_order(order_row, status=st.get("status", "PENDING"), filled_qty=f_qty,
                            avg_fill_price=f_price)
            if f_qty > 0 and f_price > 0:
                try:
                    apply_order_fill(broker_name, symbol, side, f_qty, f_price, reason,
                                     order_id=order_id)
                    status = st.get("status", "PARTIALLY_FILLED")
                    filled = f_qty
                except Exception as exc:
                    # v2.4: 체결은 있었는데 원장 반영이 실패 — '체결조회 실패'로 뭉개지 않고
                    # ERROR 로 구분해 이력에 남긴다(사용자가 앱에서 직접 확인해야 하는 상태).
                    db.update_order(order_row, status="ERROR",
                                    message=f"{result.get('message', '')} / 체결 반영 실패: {exc}")
                    try:
                        db.add_trade(
                            broker_name, symbol, side, f_price, f_qty, fee=0.0, pnl=0.0,
                            reason=(f"체결 반영 실패(원장 미기록 — 증권사 앱에서 실제 체결 확인 필요): "
                                    f"{reason} ({exc})"),
                            status="ERROR", order_id=order_id,
                            amount_usd=round(f_qty * f_price, 4),
                        )
                    except Exception as log_exc:
                        _log(f"체결 반영 실패 이력 기록 실패({symbol}): {log_exc}")
                    return {"ok": False, "blocked": False, "dry_run": False,
                            "safety": safety_res,
                            "order": {"order_id": order_id, "status": "ERROR", "raw": result},
                            "qty": qty, "price": send_price,
                            "message": f"체결 반영 실패: {exc}", "amount_usd": amount_usd,
                            "uncertain": False}
    elif status in ("PENDING", "SENT", "PARTIALLY_FILLED"):
        db.add_trade(broker_name, symbol, side, send_price, qty, 0.0, 0.0,
                     f"{reason} (접수 대기)", status=status, order_id=order_id,
                     amount_usd=amount_usd)

    return {
        "ok": True, "blocked": False, "dry_run": bool(result.get("dry_run")),
        "safety": safety_res, "order": {"order_id": order_id, "status": status, "raw": result},
        "qty": qty, "price": send_price,
        "message": result.get("message", ""), "amount_usd": amount_usd, "uncertain": False,
    }


def _local_naive(now=None):
    """aware/naive 를 모두 로컬(KST) 벽시계 naive 로 통일한다(DB 타임스탬프와 동일 기준)."""
    if now is None:
        return datetime.now()
    return safety.as_aware(now).astimezone(safety.LOCAL_TZ).replace(tzinfo=None)


def _now_str(now=None):
    return _local_naive(now).strftime("%Y-%m-%d %H:%M:%S")


def apply_fill(broker_name, symbol, side, qty, price, reason, order_id=None, fee=0.0):
    """체결분을 봇 포지션/현금/체결이력에 반영하고, 매도 손익으로 연속 손실을 갱신한다.

    v1.9.1 회계 정합:
    - 매도 `pnl` 은 **수수료 차감 전(총액)**으로 저장한다. 수수료는 trades.fee 에 따로 남고
      현금에서도 한 번만 빠지므로, `현금+평가액 = 초기자본+실현+미실현-누적수수료` 가
      정확히 맞는다(예전에는 매도마다 수수료가 두 번 빠져 1센트씩 어긋났다).
    - 연속 손실 판정은 수수료를 반영한 **순액**으로 한다(수수료 때문에 이익이 손실로
      뒤집히는 경우를 그대로 반영).
    - NaN/Infinity 수량·가격은 원장을 건드리지 않고 거부한다.
    """
    qty = db.finite_or_none(qty)
    price = db.finite_or_none(price)
    fee = db.finite_or_none(fee) or 0.0
    if qty is None or not math.isfinite(qty):
        raise ValueError(f"체결 수량이 숫자가 아닙니다({qty!r}).")
    if price is None or price <= 0:
        raise ValueError(f"체결 가격이 유효하지 않습니다({price!r}).")
    qty = db.clean_float(qty, 6)
    price = float(price)
    if qty <= 0:
        raise ValueError("체결 수량이 0 이하입니다.")
    amount = round(qty * price, 4)
    ledger = db.get_ledger(broker_name)
    cash = float(ledger["cash_usd"])
    positions = {p["ticker"]: p for p in db.get_positions(broker=broker_name, source="BOT")}
    pnl = 0.0
    pnl_net = 0.0

    if side == "BUY":
        prev = positions.get(symbol)
        if prev:
            new_shares = db.clean_float(prev["shares"] + qty, 6)
            new_avg = ((prev["shares"] * prev["avg_price"] + amount) / new_shares) if new_shares else price
        else:
            new_shares, new_avg = qty, price
        db.upsert_position(broker_name, symbol, new_shares, new_avg, price)
        db.update_cash(broker_name, cash - amount - fee)
        pnl = 0.0
    else:
        prev = positions.get(symbol)
        if not prev:
            # 사용자가 증권사 앱에서 전량 매도한 뒤 체결 통보가 늦게 오는 경우 등
            raise ValueError(f"{symbol} 봇 보유 기록이 없어 매도를 반영할 수 없습니다.")
        if qty > prev["shares"] + 1e-6:
            # 브로커가 봇 보유보다 많이 체결됐다고 보고하면(사용자 수동 매도와 중선 등)
            # 원장이 마이너스가 되지 않도록 보유분까지만 반영하고 사실을 남긴다.
            _log(f"매도 체결량이 봇 보유보다 큼({symbol}): 보유 {prev['shares']}주 / 체결 {qty}주 → 보유분만 반영")
            add_reflection_once(
                _now_str(), f"{symbol} 매도 체결량 초과", f"{symbol} 매도 체결량 초과",
                f"봇 보유 {prev['shares']:g}주 < 체결 {qty:g}주",
                "사용자 수동 매도 등으로 계좌와 봇 기록이 어긏날 때는 보유분까지만 반영하고 대시보드에서 대조한다",
            )
            qty = db.clean_float(prev["shares"], 6)
            amount = round(qty * price, 4)
            if qty <= 0:
                raise ValueError(f"{symbol} 반영할 매도 수량이 없습니다.")
        remaining = db.clean_float(prev["shares"] - qty, 6)
        if remaining <= 1e-6:
            db.delete_position(broker_name, symbol)
        else:
            db.upsert_position(broker_name, symbol, remaining, prev["avg_price"], price)
        db.update_cash(broker_name, cash + amount - fee)
        # 실현손익은 **총액**으로 저장한다(수수료는 fee 로 따로 기록 — 회계 항등식 유지).
        pnl = round((price - prev["avg_price"]) * qty, 4)
        pnl_net = round(pnl - float(fee or 0.0), 4)


    db.add_trade(
        broker_name, symbol, side, price, qty, fee=fee, pnl=pnl, reason=reason,
        status="FILLED", order_id=order_id, amount_usd=amount,
    )

    if side == "SELL":
        limits = safety.get_limits()
        limit = limits["consec_loss_limit"] if limits["consec_loss_pause"] else 0
        try:
            db.register_trade_result(broker_name, pnl_net, limit=limit)
        except Exception as exc:
            _log(f"연속 손실 상태 갱신 실패: {exc}")
    return {"pnl": pnl, "pnl_net": pnl_net, "amount": amount}


def reconcile_orders(broker_name=None):
    """미확정(PENDING/SENT/PARTIAL/UNKNOWN/SENDING) 주문을 대조해 원장에 반영한다.

    v1.5 수정:
    - 부분체결 재적용 방지: '이미 이 주문으로 반영된 수량'과의 **차이만** 반영한다
      (이전에는 order_id 가 한 번이라도 FILLED 로 집계되면 잔여 체결을 영원히 건너뛰었다).
    - UNKNOWN/SENDING 주문: order_id 가 있으면 조회하고, 끝내 불명이면 그대로 둔다
      (재주문 금지). 24시간이 지난 미확정 주문은 UNRESOLVED_EXPIRED 로 종료한다.
    """
    broker_name = (broker_name or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    broker = get_broker(broker_name)
    if not broker.is_external:
        return []
    results = []
    stale_hours = float(db.get_float_setting("unknown_expire_hours", DEFAULT_UNKNOWN_EXPIRE_HOURS))
    for o in db.get_unresolved_orders(broker_name, limit=200):
        status = (o["status"] or "").upper()
        if status in ("FILLED", "CANCELED", "REJECTED", "ERROR", "BLOCKED",
                      "UNRESOLVED_EXPIRED", "RESOLVED_MANUAL"):
            continue
        if not o["order_id"]:
            # 멱등키만 있고 주문번호를 못 받은 상태 → 시간이 지나면 만료 처리(수동 확인 필요)
            if status in ("SENDING", "UNKNOWN") and _older_than_hours(o.get("created_at"), stale_hours):
                db.update_order(o["id"], status="UNRESOLVED_EXPIRED",
                                message=(o.get("message") or "") + " / 24시간 경과 — 수동 확인 필요")
                results.append({"order": None, "client_order_id": o.get("client_order_id"),
                                "expired": True})
            continue
        try:
            st = broker.get_order_status(o["order_id"], symbol=o["symbol"])
        except Exception as exc:
            results.append({"order": o["order_id"], "error": str(exc)})
            continue
        f_qty = db.finite_or_none(st.get("filled_qty")) or 0.0
        f_price = db.finite_or_none(st.get("avg_fill_price")) or db.finite_or_none(o["price"]) or 0.0
        new_status = str(st.get("status") or o["status"] or "PENDING").upper()
        if new_status not in KNOWN_ORDER_STATUSES:
            # v1.9.2: 모르는 상태를 그대로 저장하면 '미확정 주문' 목록에서 빠져 중복 주문 차단이 풀린다.
            _log(f"알 수 없는 주문 상태({o['order_id']} {o['symbol']}): {new_status} — 이전 상태 유지")
            new_status = str(o["status"] or "PENDING").upper()
        db.update_order(o["id"], status=new_status, filled_qty=f_qty,
                        avg_fill_price=f_price or None)
        if f_price <= 0:
            results.append({"order": o["order_id"], "status": new_status,
                            "skipped": "체결가 미확인"})
            continue
        try:
            delta = apply_order_fill(broker_name, o["symbol"], o["side"], f_qty, f_price,
                                     f"{o['symbol']} 체결 확인(주문 {o['order_id']})",
                                     order_id=o["order_id"])
            if delta > 0:
                results.append({"order": o["order_id"], "filled": delta, "price": f_price,
                                "status": new_status})
        except Exception as exc:
            results.append({"order": o["order_id"], "error": f"체결 반영 실패: {exc}"})
    return results


def _older_than_hours(ts, hours):
    if not ts:
        return False
    try:
        created = datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return False
    return (datetime.now() - created) >= timedelta(hours=float(hours))


def minutes_to_close(now=None):
    """뉴욕 정규장 마감까지 남은 분(장외면 None)."""
    t = safety.ny_now(now)
    try:
        close_dt = datetime.combine(t.date(), safety.us_session_close(t.date())).replace(
            tzinfo=t.tzinfo)
    except Exception:
        return None
    mins = (close_dt - t).total_seconds() / 60.0
    return mins if mins >= 0 else None


def _resync_after_cancel_failure(broker, broker_name, order):
    """취소가 거절됐을 때 주문 상태를 다시 읽어 원장을 맞춘다(v1.9.2).

    부분체결 후 취소 경합: 취소 시점에 잔량이 이미 다 체결됐으면 취소는 거절되지만
    체결분은 엄연히 존재한다. 그대로 두면 미확정 주문이 24시간 남아 같은 종목 주문이
    막히고, 보유·현금이 실제 계좌와 어긋난다.
    반환: 'FILLED' | 'CANCELED' | 'PARTIAL_FILLED' | 'PENDING' | None(확인 실패)
    """
    try:
        st = broker.get_order_status(order["order_id"], symbol=order.get("symbol"))
    except Exception as exc:
        _log(f"취소 실패 후 상태 재확인 실패({order.get('symbol')}): {exc}")
        return None
    filled = db.finite_or_none(st.get("filled_qty")) or 0.0
    price = (db.finite_or_none(st.get("avg_fill_price"))
             or db.finite_or_none(order.get("price")) or 0.0)
    status = str(st.get("status") or "").upper()
    if filled > 0 and price > 0:
        try:
            apply_order_fill(broker_name, order["symbol"], order["side"], filled, price,
                             f"{order['symbol']} 체결 확인(취소 거절 후)",
                             order_id=order["order_id"])
        except Exception as exc:
            _log(f"취소 거절 후 체결 반영 실패({order.get('symbol')}): {exc}")
    if status == "FILLED" or (filled > 0 and filled >= float(order.get("qty") or 0) - 1e-6):
        db.update_order(order["id"], status="FILLED", filled_qty=filled,
                        avg_fill_price=price or None,
                        message=(order.get("message") or "") + " / 취소 거절 — 전량 체결로 확인")
        return "FILLED"
    if status == "CANCELED":
        db.update_order(order["id"], status="CANCELED", filled_qty=filled,
                        message=(order.get("message") or "") + " / 취소 거절 — 이미 취소된 주문")
        return "CANCELED"
    if filled > 0:
        db.update_order(order["id"], filled_qty=filled, avg_fill_price=price or None,
                        message=(order.get("message") or "") + " / 부분체결 반영")
        return "PARTIAL_FILLED"
    return status or None


def cancel_stale_orders(broker_name, broker, now=None):
    """오래된 미체결 주문을 자동 취소한다(v1.7).

    정책:
    - `auto_cancel_unfilled` 가 켜져 있고 **외부 브로커**일 때만 동작한다.
    - 대상: SENT/PENDING/PARTIALLY_FILLED (살아 있는 주문). SENDING/UNKNOWN(주문번호 없음)은
      취소할 수 없으므로 기존 24시간 만료 규칙에 맡긴다.
    - 조건: 생성 후 `order_cancel_after_hours` 경과 **또는** `cancel_before_close_min` 분 이내 마감.
    - 취소 전에 체결분을 먼저 반영한다(부분체결을 잎지 않는다).
    반환: [{'order_id','symbol','status','filled','canceled','message'}]
    """
    limits = safety.get_limits()
    if not broker.is_external or not limits.get("auto_cancel_unfilled"):
        return []
    hours = float(limits.get("order_cancel_after_hours") or 0.0)
    before_close = float(limits.get("cancel_before_close_min") or 0.0)
    now_dt = _local_naive(now)
    mins_left = minutes_to_close(now_dt)
    near_close = bool(before_close > 0 and mins_left is not None and mins_left <= before_close)
    results = []
    for o in db.get_unresolved_orders(broker_name, ("SENT", "PENDING", "PARTIALLY_FILLED"), limit=200):
        status = (o["status"] or "").upper()
        if status not in ("SENT", "PENDING", "PARTIALLY_FILLED") or not o.get("order_id"):
            continue
        aged = bool(hours > 0 and _older_than_hours(o.get("created_at"), hours))
        if not (aged or near_close):
            continue
        why = f"{hours:g}시간 경과" if aged else f"장 마감 {before_close:g}분 전"
        # 1) 취소 전 체결분 동기화
        filled = 0.0
        try:
            st = broker.get_order_status(o["order_id"], symbol=o["symbol"])
            f_qty = float(st.get("filled_qty") or 0.0)
            f_price = float(st.get("avg_fill_price") or o["price"] or 0.0)
            if f_qty > 0 and f_price > 0:
                filled = apply_order_fill(broker_name, o["symbol"], o["side"], f_qty, f_price,
                                          f"{o['symbol']} 체결 확인(자동취소 전)",
                                          order_id=o["order_id"])
        except Exception as exc:
            _log(f"자동취소 전 체결 확인 실패({o['symbol']}): {exc}")
        remaining = round(float(o.get("qty") or 0.0) - _applied_qty(broker_name, o["order_id"]), 6)
        if remaining <= 1e-6:
            db.update_order(o["id"], status="FILLED",
                            message=(o.get("message") or "") + " / 자동취소 전 전량 체결")
            results.append({"order_id": o["order_id"], "symbol": o["symbol"],
                            "status": "FILLED", "filled": filled, "canceled": 0.0,
                            "message": "전량 체결되어 취소할 잔량이 없습니다"})
            continue
        # 2) 잔량 취소
        try:
            res = broker.cancel_order(o["order_id"], symbol=o["symbol"], qty=remaining)
        except Exception as exc:
            # v1.9.2: 취소가 거절되면(이미 체결·잔량 부족) 그 주문을 그대로 두지 말고
            # 상태를 다시 확인해 체결분을 반영하고, 전량 체결이면 FILLED 로 닫는다.
            resynced = _resync_after_cancel_failure(broker, broker_name, o)
            results.append({"order_id": o["order_id"], "symbol": o["symbol"], "status": "ERROR",
                            "filled": filled, "canceled": 0.0, "resynced": resynced,
                            "message": f"취소 실패({why}): {exc}"})
            continue
        if not res.get("ok") and not res.get("uncertain"):
            # 이미 체결/취소됨(404/409) 등 — 상태를 재확인해 원장을 맞춘다.
            _resync_after_cancel_failure(broker, broker_name, o)
        new_status = "CANCELED" if res.get("ok") and res.get("status") == "CANCELED" else (
            "CANCEL_REQUESTED" if res.get("ok") else "CANCEL_UNKNOWN")
        db.update_order(o["id"], status=new_status,
                        message=f"{(o.get('message') or '')} / 자동취소({why}): {res.get('message', '')}")
        db.add_trade(broker_name, o["symbol"], o["side"], o["price"] or 0.0, remaining, 0.0, 0.0,
                     f"미체결 자동취소({why}) — 주문 {o['order_id']}", status=new_status,
                     order_id=o["order_id"])
        add_reflection_once(
            _now_str(now_dt), f"{o['symbol']} 미체결 자동취소",
            f"{o['symbol']} 미체결 주문 자동취소({why})",
            f"주문 {o['order_id']} 잔량 {remaining:g}주 — {res.get('message', '')}",
            "미체결은 다음 사이클에 자동 취소하고, 부분체결분은 취소 전에 반영한다",
        )
        results.append({"order_id": o["order_id"], "symbol": o["symbol"], "status": new_status,
                        "filled": filled, "canceled": remaining, "message": res.get("message", "")})
    return results


# ---------------------------------------------------------------------------
# 매매 사이클
# ---------------------------------------------------------------------------
def record_manual_fill(broker_name, symbol, side, qty, price, fee=None,
                       note="사용자 수동 확인", order_row_id=None):
    """증권사 앱에서 확인한 **실제 체결**을 봇 원장에 반영한다(v1.9.1).

    결과 불명(UNKNOWN)·만료된 미확정 주문은 자동으로는 절대 확정할 수 없다. 그대로 두면
    봇의 현금·보유 기록이 실제 계좌와 어깨지므로, 사용자가 앱에서 확인한 값으로만
    원장을 맞춘다. 주문 자체를 재전송하지는 않는다.
    """
    side = str(side or "").strip().upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("체결 구분은 BUY 또는 SELL 이어야 합니다.")
    qty = db.finite_or_none(qty)
    price = db.finite_or_none(price)
    if qty is None or qty <= 0:
        raise ValueError("체결 수량은 0보다 큰 숫자여야 합니다.")
    if price is None or price <= 0:
        raise ValueError("체결 가격은 0보다 큰 숫자여야 합니다.")
    fee = db.finite_or_none(fee)
    if fee is None or fee < 0:
        fee = round(qty * price * float(get_params().get("fee_rate") or FEE_RATE), 4)
    out = apply_fill(broker_name, str(symbol).upper(), side, qty, price,
                     f"수동 체결 확인: {note}", fee=fee)
    if order_row_id:
        db.update_order(order_row_id, status="RESOLVED_MANUAL", filled_qty=qty,
                        avg_fill_price=price,
                        message=f"사용자가 실제 체결을 확인해 원장에 반영({note})")
    db.log_safety_event("INFO", "수동 체결 반영",
                        f"{symbol} {side} {qty:g}주 @ ${price:,.2f} ({note})", broker_name)
    return out


def _exit_reason(pos, data, params, limits):
    """(매도여부, 사유) — 스탑 → 익절(설정 시) → 추세이탈 순으로 판정.

    v1.3: ATR 샹들리에 스탑(고정 -2.5% 손절·2% 트레일링 대신) + 고정 익절 없음.
    v1.2: 손절 -2.5% → 익절 +5% → 고정 트레일링 → 추세이탈.
    """
    avg = db.finite_or_none(pos.get("avg_price"))
    cur = db.finite_or_none(pos.get("current_price")) or avg
    if avg is None or avg <= 0 or cur is None or cur <= 0:
        return False, ""
    pnl_pct = (cur - avg) / avg
    version = params.get("strategy_version")
    # v2.0 — 최소 보유일: 진입 직후 휩쏘 청산(스탑·트레일·추세이탈)을 유예한다.
    min_hold_ok = True
    if version in ("v2.0", "v2.1"):
        need = int(params.get("v20_min_hold_days") or 0)
        if need > 0:
            held = hold_days(pos.get("broker"), pos.get("ticker"))
            if held is not None and held < need:
                min_hold_ok = False
    if version in ("v1.3", "v1.4", "v2.0", "v2.1"):
        stop = db.finite_or_none(pos.get("stop_price")) or 0.0
        if not min_hold_ok:
            # 최소 보유일(v2.0)에는 스탑·익절·추세 청산을 모두 유예한다 —
            # 백트스터(min_hold_days)와 같은 규칙이다(진입 직후 휩쏘 손실 방지).
            stop = 0.0
        if stop > 0 and cur <= stop:
            kind = "ATR 트레일링 스탑(이익 보전)" if pnl_pct > 0 else "ATR 손절"
            return True, (f"{kind} 도달 (현재 ${cur:,.2f} ≤ 스탑 ${stop:,.2f}, "
                          f"{pnl_pct*100:+.2f}%)")
        if stop <= 0 and min_hold_ok and params.get("stop_loss_pct") is not None:
            # ATR 스탑을 계산할 수 없을 때(봉 부족·시세 실패)를 대비한 비상 손절선
            if pnl_pct <= params["stop_loss_pct"]:
                return True, (f"비상 손절선 도달 (ATR 미산정 폴백, {pnl_pct*100:+.2f}% ≤ "
                              f"{params['stop_loss_pct']*100:.1f}%)")
        tp = float(params.get("v13_take_profit_pct") or 0)
        if tp > 0 and min_hold_ok and pnl_pct >= tp:
            return True, f"목표 익절 도달 ({pnl_pct*100:+.2f}% ≥ {tp*100:.1f}%)"
        if min_hold_ok and data and data.get("trend_v13") == "BEAR" and pnl_pct < 0:
            return True, "하락 추세 전환 (EMA10 < EMA30, 평가손실)"
        return False, ""
    if pnl_pct <= params["stop_loss_pct"]:
        return True, f"손절선 도달 ({pnl_pct*100:+.2f}% ≤ {params['stop_loss_pct']*100:.1f}%)"
    if pnl_pct >= params["take_profit_pct"]:
        return True, f"목표 익절 도달 ({pnl_pct*100:+.2f}% ≥ {params['take_profit_pct']*100:.1f}%)"
    trail = safety.trailing_stop_status({**pos, "current_price": cur}, limits)
    if trail and trail.get("hit"):
        return True, trail["reason"]
    if data and data.get("trend") == "BEAR" and pnl_pct < 0:
        return True, "하락 추세 전환 (EMA5 < EMA20, 평가손실)"
    return False, ""


def hold_days(broker_name, ticker, now=None):
    """가장 최근 매수 체결 시각 기준 보유 일수(v2.0 최소 보유일 판정용).

    체결 기록을 찾지 못하면 None — 호출부는 유예를 적용하지 않고 기존 규칙대로 판정한다.
    """
    if not broker_name or not ticker:
        return None
    now_dt = _local_naive(now)
    for t in db.get_trades(limit=500, broker=broker_name):
        if (t.get("ticker") or "").upper() != str(ticker).upper():
            continue
        if t.get("action") != "BUY":
            continue
        if (t.get("status") or "FILLED") in ("BLOCKED", "ERROR"):
            continue
        try:
            ts = datetime.strptime(t["timestamp"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, KeyError):
            return None
        return (now_dt - ts).total_seconds() / 86400.0
    return None


def recent_exit_within(broker_name, ticker, minutes, now=None):
    """최근 N분 안에 같은 종목을 청산했으면 그 시각을 돌려준다(재진입 쿨다운)."""
    if not minutes:
        return None
    now_dt = safety.as_aware(now)
    cutoff = (now_dt - timedelta(minutes=float(minutes))).astimezone(
        safety.LOCAL_TZ).replace(tzinfo=None)
    for t in db.get_trades(limit=500, broker=broker_name):
        if (t["ticker"] or "").upper() != str(ticker).upper() or t["action"] != "SELL":
            continue
        if (t.get("status") or "FILLED") in ("BLOCKED", "ERROR"):
            continue
        try:
            ts = datetime.strptime(t["timestamp"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        if ts >= cutoff:
            return t["timestamp"]
    return None


def _entry_skip_reason(data, price, params, limits):
    """진입을 건너뛰어야 하는 이유(첫 번째)와 지표 스냅샷을 돌려준다."""
    if not data or not price:
        return "시세 데이터 없음(수집 실패 또는 결측)"
    for rule, ok, why in safety.entry_guards(data, limits=limits):
        if not ok:
            return f"{rule}: {why}"
    if params.get("strategy_version") in ("v1.3", "v1.4", "v2.0", "v2.1"):
        ema_f = data.get("ema10")
        ema_s = data.get("ema30")
        conf = data.get("sma50")
        if ema_f is None or ema_s is None:
            return "이평 계산 불가(봉 부족) — EMA10/EMA30 없음"
        if not (float(ema_f) > float(ema_s)):
            return f"추세 약세 (EMA10 ${float(ema_f):,.2f} ≤ EMA30 ${float(ema_s):,.2f})"
        if price <= float(ema_f):
            return f"EMA10 미돌파 (현재가 ${price:,.2f} ≤ EMA10 ${float(ema_f):,.2f})"
        if conf is None:
            return "SMA50 확인 불가(봉 50개 미만)"
        if price <= float(conf):
            return (f"SMA50 하회 (현재가 ${price:,.2f} ≤ SMA50 ${float(conf):,.2f}) "
                    "— 중기 추세 역행 진입 금지")
        return ""
    if data.get("trend") != "BULL":
        return f"추세 약세 (EMA5 {data.get('ema5')} ≤ EMA20 {data.get('ema20')})"
    ema5 = data.get("ema5") or 0
    if price <= ema5:
        return f"EMA5 미돌파 (현재가 ${price:,.2f} ≤ EMA5 ${ema5:,.2f})"
    return ""


def _is_oversold_dip_entry(data, price, params, limits, regime=None):
    """v2.1: BEAR 하락장에서 안전 가드 통과 + 과매도(RSI14 ≤ 기준) 시 소액 저점 분할매수 허용."""
    if params.get("strategy_version") != "v2.1":
        return False, ""
    if not regime or regime.get("state") != "BEAR":
        return False, ""
    if not data or not price:
        return False, ""
    for rule, ok, why in safety.entry_guards(data, limits=limits):
        if not ok:
            return False, ""
    rsi = db.finite_or_none(data.get("rsi14"))
    thresh = float(params.get("v21_oversold_rsi") or V21_OVERSOLD_RSI)
    if rsi is not None and rsi <= thresh:
        return True, f"과매도 저점 분할매수 (BEAR, RSI14 {rsi:.1f} ≤ {thresh:g})"
    return False, ""


def run_trading_cycle(broker_name=None, now=None, force_market=False):
    db.init_db()
    broker_name = (broker_name or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    broker = get_broker(broker_name)
    params = get_params()
    limits = safety.get_limits()
    rate, rate_data = current_rate()
    now_dt = _local_naive(now)
    today = now_dt.strftime("%Y-%m-%d")
    # 모의 시뮬레이터는 일봉 종가 기준 검증이므로 장 시간 제약을 적용하지 않는다.
    ignore_hours = (broker_name == "PAPER") or force_market

    summary_before = db.get_portfolio_summary(broker_name, rate)
    # v1.9.2: 대시보드 실시간 모니터에 현재 단계를 남긴다(부가 정보 — 실패해도 매매는 계속).
    live_status.write(state="running_cycle", step="주문 체결 대조", broker=broker_name)
    # v1.5: 지난 주문의 미확정/부분체결을 먼저 정리한 뒤 판단한다(재시작 후 중복 매수 방지).
    reconciled = []
    canceled = []
    if broker.is_external:
        try:
            reconciled = reconcile_orders(broker_name)
        except Exception as exc:
            _log(f"주문 대조 실패: {exc}")
        try:
            canceled = cancel_stale_orders(broker_name, broker, now_dt)
        except Exception as exc:
            _log(f"미체결 자동취소 실패: {exc}")
    regime = get_regime()
    vix = get_vix_state(limits)
    held_symbols_now = [p["ticker"] for p in db.get_positions(broker=broker_name, source="BOT")]
    conc_groups = get_concentration_groups(list(dict.fromkeys(get_universe() + held_symbols_now)), limits)
    conc_state = group_exposure(broker_name, conc_groups)
    live_status.write(state="running_cycle", step="시세 수집 중", broker=broker_name)
    positions = refresh_position_prices(broker_name, broker, params, regime=regime)
    live_status.write(state="running_cycle", step="종목별 신호/뉴스 분석", broker=broker_name)
    trades_out = []
    blocked_out = []

    # 1) 청산 검사 — 봇이 산 물량만
    for pos in positions:
        ticker = pos["ticker"]
        cur = float(pos["current_price"] or pos["avg_price"])
        data = market_data.fetch_stock_data(ticker)
        should_sell, why = _exit_reason(pos, data, params, limits)
        if not should_sell:
            log_decision(broker_name, ticker, "HOLD", "HOLD",
                         f"보유 유지 ({pos.get('pnl_pct', 0.0):+.2f}%)",
                         data=data, price=cur, created_at=_now_str(now_dt),
                         extra={"shares": pos["shares"], "peak_price": pos.get("peak_price")})
            continue

        held = float(pos["shares"])
        order_type = "LIMIT"
        qty = db.clean_float(held, 6)
        if broker_name == "TOSS" and cur * held < params["min_trade_usd"]:
            # 소수점 매도 최소 $1 미만 잔돈은 주문이 거부되므로 시도하지 않고 남긴다.
            reason = (f"잔돈(dust) ${cur * held:,.2f} < 최소 ${params['min_trade_usd']:,.2f} "
                      "— 토스 소수점 매도 불가, 보유 유지")
            blocked_out.append({"ticker": ticker, "side": "SELL", "reason": reason})
            log_decision(broker_name, ticker, "SELL", "SKIPPED", reason,
                         data=data, price=cur, created_at=_now_str(now_dt),
                         extra={"shares": held, "dust_usd": round(cur * held, 4)})
            continue
        if broker_name == "KIS":
            qty = float(int(held))          # 1주 정수 단위만
            if qty < 1:
                reason = "KIS 1주 미만 소수점 잔량은 매도 불가"
                blocked_out.append({"ticker": ticker, "reason": reason})
                log_decision(broker_name, ticker, "SELL", "SKIPPED", reason,
                             data=data, price=cur, created_at=_now_str(now_dt))
                continue
        elif broker_name == "TOSS" and abs(held - round(held)) > db.EPS:
            order_type = "MARKET"           # 토스 소수점 매도는 시장가만
        res = execute_order(broker_name, broker, ticker, "SELL", qty, cur, why, rate=rate,
                            order_type=order_type, now=now_dt, ignore_market_hours=ignore_hours,
                            quote=data)
        if res["ok"]:
            trades_out.append({"action": "SELL", "ticker": ticker, "qty": qty,
                               "price": res["price"], "reason": why, "order": res["order"]})
            log_decision(broker_name, ticker, "SELL", "EXECUTED", why,
                         data=data, price=res["price"], created_at=_now_str(now_dt),
                         extra={"qty": qty, "amount_usd": res.get("amount_usd")})
        else:
            blocked_out.append({"ticker": ticker, "side": "SELL", "reason": res["message"]})

    # 2) 신규 매수
    positions = db.get_positions(broker=broker_name, source="BOT")
    held_symbols = {p["ticker"] for p in positions}
    budget = db.get_portfolio_summary(broker_name, rate)
    cash = float(budget["cash_usd"])
    remaining_budget = max(0.0, float(db.get_ledger(broker_name)["budget_cap_usd"])
                           - budget["invested_cost_usd"])
    slots = params["max_positions"] - len(positions)

    paused, pause_why = safety.buy_paused(broker_name, now_dt)
    if paused:
        log_decision(broker_name, "-", "BUY", "SKIPPED", f"신규 매수 중지: {pause_why}",
                     created_at=_now_str(now_dt))
        blocked_out.append({"ticker": "-", "side": "BUY", "reason": pause_why})
        slots = 0

    # v1.7 VIX 필터 — 급등/공포 구간에는 신규 매수만 막는다(보유 청산 로직은 그대로)
    if vix.get("hot") and str(vix.get("mode")) == "block":
        why = f"VIX 필터 — {vix.get('reason', '변동성 급등')} → 신규 매수 중지"
        log_decision(broker_name, "-", "BUY", "SKIPPED", why, created_at=_now_str(now_dt))
        blocked_out.append({"ticker": "-", "side": "BUY", "reason": why})
        slots = 0

    for ticker in get_universe():
        if slots <= 0:
            break
        if ticker in held_symbols:
            continue
        if cash < params["min_trade_usd"] or remaining_budget < params["min_trade_usd"]:
            break

        data = market_data.fetch_stock_data(ticker)
        price = float(data["current_price"]) if (data and data.get("current_price")) else None
        reason = _entry_skip_reason(data, price, params, limits)
        dip_buy = False
        dip_note = ""
        if reason:
            dip_buy, dip_note = _is_oversold_dip_entry(data, price, params, limits, regime=regime)
            if not dip_buy:
                blocked_out.append({"ticker": ticker, "side": "BUY", "reason": reason})
                log_decision(broker_name, ticker, "BUY", "SKIPPED", reason,
                             data=data, price=price, created_at=_now_str(now_dt))
                continue

        last_exit = recent_exit_within(broker_name, ticker, params["reentry_cooldown_min"], now_dt)
        if last_exit:
            reason = (f"청산 후 재진입 대기 ({last_exit} 매도, "
                      f"{params['reentry_cooldown_min']:g}분 쿨다운)")
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": reason})
            log_decision(broker_name, ticker, "BUY", "SKIPPED", reason,
                         data=data, price=price, created_at=_now_str(now_dt))
            continue

        risk = risk_filter_before_buy(ticker, data)
        if not risk["allow"]:
            add_reflection_once(
                _now_str(now_dt),
                f"{ticker} 매수 보류 (뉴스 리스크)",
                f"{ticker} 매수 보류 (뉴스 리스크)",
                risk["reason"],
                "매수 전 AI 뉴스 리스크 필터 차단",
                version=params.get("strategy_version", "v1.4"),
            )
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": risk["reason"]})
            log_decision(broker_name, ticker, "BUY", "SKIPPED", risk["reason"],
                         data=data, price=price, created_at=_now_str(now_dt))
            continue

        # 이번 사이클에서 이미 산 포지션까지 포함한 '현재' 총자산으로 사이징한다.
        # (이전에는 사이클 시작 스냅샷을 써서 두 번째 매수부터 자산이 과소평가됐다.)
        positions_now_for_size = db.get_positions(broker=broker_name, source="BOT")
        stock_value_now = sum(
            float(p["shares"]) * float(p["current_price"] or p["avg_price"])
            for p in positions_now_for_size)
        total_assets = cash + stock_value_now
        target, size_note = position_target_usd(
            broker_name, price, data, params, cash, total_assets, remaining_budget,
            positions=positions_now_for_size, regime=regime, groups=conc_groups, vix=vix,
            symbol=ticker, dip_buy=dip_buy)
        if target <= 0 or target < params["min_trade_usd"]:
            reason = size_note or (f"배정 예산 부족 (${max(0.0, target):,.2f} < "
                                   f"최소 ${params['min_trade_usd']:,.2f})")
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": reason})
            log_decision(broker_name, ticker, "BUY", "SKIPPED", reason,
                         data=data, price=price, created_at=_now_str(now_dt))
            continue

        fractional_ok = broker.supports_fractional and params["fractional"]
        qty = qty_for_target(price, target, params["min_trade_usd"],
                             fractional=fractional_ok, cash=cash)
        order_type = "LIMIT"
        if fractional_ok and broker_name == "TOSS":
            # 토스 소수점 매수는 시장가+금액(orderAmount) 방식 (최소 $1)
            order_type = "MARKET" if abs(qty - round(qty)) > db.EPS else "LIMIT"
        if (qty > 0 and fractional_ok
                and qty * price < params["min_trade_usd"] - 1e-9):
            reason = (f"최소 주문 ${params['min_trade_usd']:,.2f} 미달 "
                      f"(수량 {qty:g}주 × ${price:,.2f} = ${qty * price:,.2f}, 현금 ${cash:,.2f})")
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": reason})
            log_decision(broker_name, ticker, "BUY", "SKIPPED", reason,
                         data=data, price=price, created_at=_now_str(now_dt))
            continue
        if qty <= 0:
            reason = (f"1주 가격 ${price:,.2f} > 배정 예산 ${target:,.2f} — "
                      f"{broker_name}는 1주 정수 단위만 가능")
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": reason})
            log_decision(broker_name, ticker, "BUY", "SKIPPED", reason,
                         data=data, price=price, created_at=_now_str(now_dt))
            continue

        entry_label = dip_note if dip_buy else "EMA 돌파 매수"
        res = execute_order(broker_name, broker, ticker, "BUY", qty, price,
                            f"{entry_label} ({risk['reason']})", rate=rate,
                            order_type=order_type, now=now_dt, ignore_market_hours=ignore_hours,
                            quote=data, entry=True, regime=regime)
        if res["ok"]:
            trades_out.append({"action": "BUY", "ticker": ticker, "qty": qty,
                               "price": res["price"], "reason": f"{entry_label} ({risk['reason']})",
                               "order": res["order"]})
            if params.get("strategy_version") in ("v1.3", "v1.4", "v2.0", "v2.1"):
                init_stop = v13_stop_value(
                    {"avg_price": res["price"], "current_price": data.get("current_price"),
                     "peak_price": 0, "stop_price": 0}, data, params,
                    trail_mult=regime.get("trail_mult") if regime else None)
                if init_stop:
                    db.update_position_stop(broker_name, ticker, init_stop)
            log_decision(broker_name, ticker, "BUY", "EXECUTED", risk["reason"],
                         data=data, price=res["price"], created_at=_now_str(now_dt),
                         extra={"qty": qty, "amount_usd": res.get("amount_usd")})
            cash = float(db.get_ledger(broker_name)["cash_usd"])
            remaining_budget = max(0.0, float(db.get_ledger(broker_name)["budget_cap_usd"])
                                   - db.get_portfolio_summary(broker_name, rate)["invested_cost_usd"])
            slots -= 1
            held_symbols.add(ticker)
        else:
            blocked_out.append({"ticker": ticker, "side": "BUY", "reason": res["message"]})

    # 3) 스냅샷 — 같은 날 재실행 시에도 하루 수익률이 왜곡되지 않도록 계산
    summary = db.get_portfolio_summary(broker_name, rate)
    prev = db.get_latest_snapshot(broker_name)
    ledger = db.get_ledger(broker_name)
    day_start = float(ledger.get("day_start_equity_usd") or 0.0)
    # v1.9.3: 주간 시드 충전일 왜곡 방지 — 오늘 들어온 입금은 수익이 아니므로 빼고 계산한다.
    # (예전에는 11-27 +5만 원 입금일 일일 변동률이 +50.01%로 찍혔다.)
    inflow = db.deposits_usd_on(broker_name, today)
    prev_day = db.get_snapshot_before(broker_name, today)
    if prev_day:
        # 전일(마지막) 스냅샷 대비 — 같은 날 재실행해도 기준값이 흔들리지 않는다.
        base = float(prev_day["total_equity"])
        daily_return = (((summary["total_equity_usd"] - inflow) - base) / base * 100) if base else 0.0
    elif day_start > 0 and ledger.get("day_start_date") == today:
        daily_return = (((summary["total_equity_usd"] - inflow) - day_start) / day_start * 100)
    else:
        init = summary["initial_capital_usd"] or 1.0
        daily_return = ((summary["total_equity_usd"] - init) / init * 100)
    positions_now = db.get_positions(broker=broker_name, source="BOT")
    holdings_summary = ", ".join(f"{p['ticker']} {p['shares']:g}주" for p in positions_now) or "현금 100%"
    db.save_snapshot(
        today, summary["total_equity_usd"], summary["cash_usd"], summary["stock_value_usd"],
        daily_return, summary["cumulative_return_pct"], holdings_summary,
        f"{broker_name} · 체결 {len(trades_out)}건 / 차단 {len(blocked_out)}건 · "
        f"{params.get('strategy_version', 'v1.4')} · 레짐 {regime.get('state', 'UNKNOWN')}", broker_name,
    )

    market = market_status_text(now_dt)
    if trades_out:
        db.add_reflection(
            _now_str(now_dt),
            f"{broker_name} 사이클: 체결 {len(trades_out)}건",
            f"체결 {len(trades_out)}건(차단 {len(blocked_out)}건) · "
            f"총자산 ${summary['total_equity_usd']:,.2f} / 누적 {summary['cumulative_return_pct']:+.2f}% / "
            f"봇 예산 사용 {summary['budget_used_pct']:.1f}%",
            f"브로커 {broker_name} · {'실전잠금 해제' if safety.is_live_unlocked(broker_name) else '드라이런'} · "
            f"장 상태 {market['state']} · {params.get('strategy_version', 'v1.4')} · "
            f"레짐 {regime.get('state', 'UNKNOWN')}",
            version=params.get("strategy_version", "v1.4"),
        )

    return {
        "broker": broker_name,
        "date": today,
        "rate": rate,
        "market": market,
        "regime": {k: v for k, v in regime.items() if k != "info"},
        "vix": {k: v for k, v in vix.items() if k != "raw"},
        "concentration": {"groups": conc_groups, "value": conc_state["value"],
                          "count": conc_state["count"]},
        "reconciled": reconciled,
        "canceled": canceled,
        "summary_before": summary_before,
        "summary": summary,
        "positions": positions_now,
        "trades": trades_out,
        "blocked": blocked_out,
        "daily_return_pct": round(daily_return, 2),
        "cumulative_return_pct": summary["cumulative_return_pct"],
    }


def quick_check(broker_name=None, now=None):
    """주문 없이 '지금 무엇을 할지'만 계산한다(대시보드 1회 점검용)."""
    broker_name = (broker_name or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    broker = get_broker(broker_name)
    now_dt = _local_naive(now)
    params = get_params()
    limits = safety.get_limits()
    rate, _ = current_rate()
    summary = db.get_portfolio_summary(broker_name, rate)
    regime = get_regime()
    positions = refresh_position_prices(broker_name, broker, params, regime=regime)
    decisions = []
    for p in positions:
        avg, cur = float(p["avg_price"]), float(p["current_price"] or p["avg_price"])
        pnl_pct = ((cur - avg) / avg * 100) if avg else 0.0
        data = market_data.fetch_stock_data(p["ticker"])
        should_sell, why = _exit_reason({**p, "current_price": cur}, data, params, limits)
        if should_sell:
            action = "SELL"
        else:
            action = "HOLD"
            why = f"{pnl_pct:+.2f}%"
        decisions.append({"ticker": p["ticker"], "qty": p["shares"], "pnl_pct": round(pnl_pct, 2),
                          "action": action, "reason": why,
                          "rsi14": (data or {}).get("rsi14")})
    candidates, skipped = [], []
    for ticker in get_universe():
        if ticker in {p["ticker"] for p in positions}:
            continue
        data = market_data.fetch_stock_data(ticker)
        price = float(data["current_price"]) if (data and data.get("current_price")) else None
        reason = _entry_skip_reason(data, price, params, limits)
        if reason:
            skipped.append({"ticker": ticker, "reason": reason})
            continue
        candidates.append({"ticker": ticker, "price": price,
                           "rsi14": (data or {}).get("rsi14"),
                           "gap_pct": (data or {}).get("gap_pct"),
                           "signal": "추세 돌파 · 매수 후보"})
    paused, pause_why = safety.buy_paused(broker_name, now_dt)
    # v2.2: 후보가 있어도 돈이 없으면 주문은 나가지 않는다 — 화면이 그걸 먼저 알려 주게 한다.
    min_trade = float(params.get("min_trade_usd") or 0.0)
    remaining_budget = max(0.0, float(db.get_ledger(broker_name)["budget_cap_usd"])
                           - summary["invested_cost_usd"])
    can_buy, can_buy_reason = True, ""
    if paused:
        can_buy, can_buy_reason = False, pause_why
    elif float(summary["cash_usd"]) < min_trade:
        can_buy = False
        can_buy_reason = (f"예수금 ${float(summary['cash_usd']):,.2f} < 최소 주문 "
                          f"${min_trade:,.2f}")
    elif remaining_budget < min_trade:
        can_buy = False
        can_buy_reason = (f"남은 봇 예산 ${remaining_budget:,.2f} < 최소 주문 "
                          f"${min_trade:,.2f}")
    return {
        "broker": broker_name,
        "market": market_status_text(now_dt),
        "regime": {k: v for k, v in regime.items() if k != "info"},
        "summary": summary,
        "decisions": decisions,
        "candidates": candidates,
        "skipped": skipped,
        "paused": paused,
        "pause_reason": pause_why,
        "can_buy": can_buy,
        "can_buy_reason": can_buy_reason,
        "budget": {
            "cap_usd": float(db.get_ledger(broker_name)["budget_cap_usd"]),
            "remaining_usd": round(remaining_budget, 2),
        },
    }


if __name__ == "__main__":
    print(json.dumps(run_trading_cycle(), ensure_ascii=False, indent=2, default=str))
