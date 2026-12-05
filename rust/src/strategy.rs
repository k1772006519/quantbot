//! 매매 전략 v2.0 — 지표(EMA/SMA/ATR/RSI), 진입·청산 판정, ATR 역비중 사이징
//!
//! 진입: EMA10 > EMA30 + 현재가 > EMA10 + 현재가 > SMA50 + (갭·RSI·VIX·신선도 가드)
//! 청산: ATR(14)×3 샹들리에 스탑(고점 기준 상향) / 하락 추세 + 평가손실
//!       · 최소 보유 5일 동안은 스탑·추세 청산을 유예한다(휩쏘 방지, v2.0)
//!       · 고정 익절은 쓰지 않는다 — 추세를 끝까지 보유해 비용·휩쏘를 줄인다.

use crate::config::StrategyParams;
use crate::model::{Bar, Position, PositionSource};
use crate::util::{finite, valid_price};

/// 지표 묶음.
#[derive(Clone, Debug, PartialEq)]
pub struct Indicators {
    pub ema_fast: f64,
    pub ema_slow: f64,
    pub sma_confirm: f64,
    pub atr: Option<f64>,
    pub rsi: Option<f64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Trend {
    Bull,
    Bear,
    Unknown,
}

impl Trend {
    pub fn label(self) -> &'static str {
        match self {
            Trend::Bull => "상승",
            Trend::Bear => "하락",
            Trend::Unknown => "판단불가",
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Trend::Bull => "BULL",
            Trend::Bear => "BEAR",
            Trend::Unknown => "UNKNOWN",
        }
    }
}

/// 단순이동평균(마지막 값).
pub fn sma_last(values: &[f64], period: usize) -> Option<f64> {
    if period == 0 || values.len() < period {
        return None;
    }
    let slice = &values[values.len() - period..];
    if slice.iter().any(|v| !v.is_finite()) {
        return None;
    }
    let sum: f64 = slice.iter().sum();
    finite(sum / period as f64)
}

/// 지수이동평균(마지막 값). 첫 값은 앞 period 개의 단순평균으로 시드한다.
pub fn ema_last(values: &[f64], period: usize) -> Option<f64> {
    if period == 0 || values.len() < period {
        return None;
    }
    if values.iter().any(|v| !v.is_finite()) {
        return None;
    }
    let k = 2.0 / (period as f64 + 1.0);
    let mut ema = values[..period].iter().sum::<f64>() / period as f64;
    for v in &values[period..] {
        ema = v * k + ema * (1.0 - k);
    }
    finite(ema)
}

/// ATR(14) — Wilder 평활.
pub fn atr_last(bars: &[Bar], period: usize) -> Option<f64> {
    if period == 0 || bars.len() < period + 1 {
        return None;
    }
    let mut trs = Vec::with_capacity(bars.len() - 1);
    for i in 1..bars.len() {
        let prev_close = bars[i - 1].close;
        let b = &bars[i];
        if !(prev_close.is_finite() && b.high.is_finite() && b.low.is_finite() && b.close.is_finite()) {
            return None;
        }
        let tr = (b.high - b.low)
            .max((b.high - prev_close).abs())
            .max((b.low - prev_close).abs());
        if !tr.is_finite() {
            return None;
        }
        trs.push(tr);
    }
    if trs.len() < period {
        return None;
    }
    let mut atr = trs[..period].iter().sum::<f64>() / period as f64;
    for tr in &trs[period..] {
        atr = (atr * (period as f64 - 1.0) + tr) / period as f64;
    }
    finite(atr).filter(|v| *v >= 0.0)
}

/// RSI(14) — Wilder 평활. 값이 모두 같으면 50.
pub fn rsi_last(closes: &[f64], period: usize) -> Option<f64> {
    if period == 0 || closes.len() < period + 1 {
        return None;
    }
    let mut gains = 0.0;
    let mut losses = 0.0;
    for i in 1..closes.len() {
        let diff = closes[i] - closes[i - 1];
        if !diff.is_finite() {
            return None;
        }
        if i <= period {
            if diff > 0.0 {
                gains += diff;
            } else {
                losses -= diff;
            }
        }
    }
    let mut avg_gain = gains / period as f64;
    let mut avg_loss = losses / period as f64;
    for i in (period + 1)..closes.len() {
        let diff = closes[i] - closes[i - 1];
        let gain = if diff > 0.0 { diff } else { 0.0 };
        let loss = if diff < 0.0 { -diff } else { 0.0 };
        avg_gain = (avg_gain * (period as f64 - 1.0) + gain) / period as f64;
        avg_loss = (avg_loss * (period as f64 - 1.0) + loss) / period as f64;
    }
    if avg_loss <= 1e-12 {
        return Some(if avg_gain > 0.0 { 100.0 } else { 50.0 });
    }
    let rs = avg_gain / avg_loss;
    finite(100.0 - 100.0 / (1.0 + rs))
}

/// 스탑까지 여력(%) — 현재가가 스탑선에서 얼마나 위에 있는지.
///
/// 예: 현재 $100, 스탑 $94 → +6.38%. 0 이하면 이미 이탈.
pub fn stop_distance_pct(current: f64, stop: f64) -> Option<f64> {
    if !current.is_finite() || !stop.is_finite() || current <= 0.0 || stop <= 0.0 {
        return None;
    }
    let pct = (current / stop - 1.0) * 100.0;
    if pct.is_finite() { Some(pct) } else { None }
}

/// 스탑 상태 한 마디(초보자용).
pub fn stop_status(current: f64, stop: f64) -> &'static str {
    match stop_distance_pct(current, stop) {
        None => "스탑 없음",
        Some(p) if p <= 0.0 => "스탑 이탈 — 정리 대상",
        Some(p) if p <= 3.0 => "스탑 근접",
        _ => "여유",
    }
}

/// 봉에서 지표를 계산한다(봉이 부족하면 None).
pub fn compute_indicators(bars: &[Bar], params: &StrategyParams) -> Option<Indicators> {
    let closes: Vec<f64> = bars.iter().map(|b| b.close).collect();
    let ema_fast = ema_last(&closes, params.ema_fast)?;
    let ema_slow = ema_last(&closes, params.ema_slow)?;
    let sma_confirm = sma_last(&closes, params.sma_confirm)?;
    Some(Indicators {
        ema_fast,
        ema_slow,
        sma_confirm,
        atr: atr_last(bars, params.atr_period),
        rsi: rsi_last(&closes, 14),
    })
}

/// 추세 판정(v1.3 규칙).
pub fn trend_of(price: f64, ind: &Indicators) -> Trend {
    if !price.is_finite() {
        return Trend::Unknown;
    }
    if ind.ema_fast > ind.ema_slow && price > ind.ema_fast && price > ind.sma_confirm {
        Trend::Bull
    } else if ind.ema_fast < ind.ema_slow {
        Trend::Bear
    } else {
        Trend::Unknown
    }
}

/// 진입 판정 결과 — "왜 안 샀는지"까지 남긴다.
#[derive(Clone, Debug, PartialEq)]
pub struct EntryDecision {
    pub allowed: bool,
    pub reason: String,
    pub checks: Vec<(String, bool, String)>,
}

impl EntryDecision {
    fn new() -> Self {
        EntryDecision { allowed: true, reason: String::new(), checks: Vec::new() }
    }

    fn pass(&mut self, rule: &str, detail: String) {
        self.checks.push((rule.to_string(), true, detail));
    }

    fn fail(&mut self, rule: &str, detail: String) {
        if self.allowed {
            self.reason = format!("{rule} — {detail}");
            self.allowed = false;
        }
        self.checks.push((rule.to_string(), false, detail));
    }
}

/// 진입 가드 입력 묶음.
pub struct EntryInputs<'a> {
    pub quote_price: f64,
    pub prev_close: f64,
    pub quote_age_min: f64,
    pub ind: Option<&'a Indicators>,
    pub params: &'a StrategyParams,
    pub stale_max_age_min: f64,
    pub max_gap_pct: f64,
    pub rsi_overbought: f64,
    pub vix_hot: bool,
    pub regime_bear: bool,
}

/// v2.0 진입 판정: 추세 3단 확인 → 시세 신선도 → 시가 갭 → RSI → VIX.
pub fn evaluate_entry(input: &EntryInputs) -> EntryDecision {
    let mut d = EntryDecision::new();
    let price = input.quote_price;
    if valid_price(price).is_none() {
        d.fail("현재가", format!("현재가가 유효하지 않습니다({price})"));
        return d;
    }
    if input.quote_age_min > input.stale_max_age_min {
        d.fail(
            "시세 신선도",
            format!(
                "마지막 시세가 {:.0}분 전입니다(허용 {:.0}분)",
                input.quote_age_min, input.stale_max_age_min
            ),
        );
    } else {
        d.pass("시세 신선도", format!("{:.0}분 전 시세", input.quote_age_min));
    }

    match input.ind {
        None => {
            d.fail("이동평균", "봉이 부족해 EMA/SMA 를 계산할 수 없습니다".to_string());
            return d;
        }
        Some(ind) => {
            if ind.ema_fast <= ind.ema_slow {
                d.fail(
                    "추세(EMA)",
                    format!("EMA{} ${:.2} ≤ EMA{} ${:.2}", input.params.ema_fast, ind.ema_fast, input.params.ema_slow, ind.ema_slow),
                );
            } else if price <= ind.ema_fast {
                d.fail("가격 위치", format!("현재가 ${price:.2} ≤ EMA{} ${:.2}", input.params.ema_fast, ind.ema_fast));
            } else if price <= ind.sma_confirm {
                d.fail(
                    "확인 이평(SMA)",
                    format!("현재가 ${price:.2} ≤ SMA{} ${:.2}", input.params.sma_confirm, ind.sma_confirm),
                );
            } else {
                d.pass(
                    "추세(EMA)",
                    format!(
                        "EMA{} ${:.2} > EMA{} ${:.2} · 현재가 > SMA{}",
                        input.params.ema_fast, ind.ema_fast, input.params.ema_slow, ind.ema_slow, input.params.sma_confirm
                    ),
                );
            }
        }
    }

    if input.prev_close > 0.0 {
        let gap = (price / input.prev_close - 1.0) * 100.0;
        if gap.abs() > input.max_gap_pct {
            d.fail("시가 갭 과열", format!("전일 대비 {gap:+.2}% (허용 ±{:.1}%)", input.max_gap_pct));
        } else {
            d.pass("시가 갭", format!("{gap:+.2}%"));
        }
    }

    if let Some(rsi) = input.ind.and_then(|i| i.rsi) {
        if rsi > input.rsi_overbought {
            d.fail("RSI 과매수", format!("RSI14 {rsi:.1} > {:.0}", input.rsi_overbought));
        } else {
            d.pass("RSI", format!("{rsi:.1}"));
        }
    }

    if input.vix_hot {
        d.fail("VIX 필터", "변동성 급등 구간 — 신규 매수 중지".to_string());
    } else {
        d.pass("VIX", "정상".to_string());
    }

    if input.regime_bear {
        d.pass("시장 레짐", "약세장 — 트레일을 조여 운용".to_string());
    }
    if d.allowed {
        d.reason = "추세 돌파 — 매수 조건 충족".to_string();
    }
    d
}

/// 샹들리에 스탑: (진입가 − N×ATR) 과 (고점 − N×ATR) 중 높은 값.
pub fn chandelier_stop(entry_price: f64, peak_price: f64, atr: f64, mult: f64) -> f64 {
    if !(entry_price.is_finite() && peak_price.is_finite() && atr.is_finite() && mult.is_finite()) {
        return 0.0;
    }
    if atr <= 0.0 || mult <= 0.0 {
        return 0.0;
    }
    let peak = peak_price.max(entry_price);
    let from_entry = entry_price - mult * atr;
    let from_peak = peak - mult * atr;
    finite(from_entry.max(from_peak))
        .map(|v| if v > 0.0 { v } else { 0.0 })
        .unwrap_or(0.0)
}

/// 약세장이면 트레일 배수를 조인다(v2.0: 1.75×ATR).
pub fn trail_mult(params: &StrategyParams, bear: bool) -> f64 {
    if bear {
        params.atr_mult.min(params.regime_trail_mult)
    } else {
        params.atr_mult
    }
}

/// 청산 판정.
#[derive(Clone, Debug, PartialEq)]
pub struct ExitDecision {
    pub should_sell: bool,
    pub reason: String,
    pub kind: &'static str,
}

impl ExitDecision {
    fn hold() -> Self {
        ExitDecision { should_sell: false, reason: String::new(), kind: "" }
    }
    fn sell(kind: &'static str, reason: String) -> Self {
        ExitDecision { should_sell: true, reason, kind }
    }
}

/// v2.0 청산: 스탑 → (폴백 손절) → 추세 이탈. 최소 보유일 동안은 유예.
pub fn evaluate_exit(
    avg_price: f64,
    current_price: f64,
    stop_price: f64,
    ind: Option<&Indicators>,
    hold_days: Option<i64>,
    params: &StrategyParams,
) -> ExitDecision {
    if !valid_price(avg_price).is_some() || !valid_price(current_price).is_some() {
        return ExitDecision::hold();
    }
    let pnl_pct = (current_price / avg_price - 1.0) * 100.0;
    if !pnl_pct.is_finite() {
        return ExitDecision::hold();
    }
    let min_hold_ok = match hold_days {
        Some(d) if params.min_hold_days > 0 => d >= params.min_hold_days,
        _ => true,
    };
    let stop = if min_hold_ok && stop_price.is_finite() && stop_price > 0.0 { stop_price } else { 0.0 };

    if stop > 0.0 && current_price <= stop {
        let kind = if pnl_pct > 0.0 { "ATR 트레일링 스탑(이익 보전)" } else { "ATR 손절" };
        return ExitDecision::sell(
            kind,
            format!("{kind} 도달 (현재 ${current_price:.2} ≤ 스탑 ${stop:.2}, {pnl_pct:+.2}%)"),
        );
    }
    if stop <= 0.0 && min_hold_ok && pnl_pct <= params.fallback_stop_pct {
        return ExitDecision::sell(
            "비상손절",
            format!(
                "비상 손절선 도달 (ATR 미산정 폴백, {pnl_pct:+.2}% ≤ {:.1}%)",
                params.fallback_stop_pct
            ),
        );
    }
    if min_hold_ok {
        if let Some(ind) = ind {
            if ind.ema_fast < ind.ema_slow && pnl_pct < 0.0 {
                return ExitDecision::sell(
                    "추세이탈",
                    format!(
                        "하락 추세 전환 (EMA{} {:.2} < EMA{} {:.2}, {pnl_pct:+.2}%)",
                        params.ema_fast, ind.ema_fast, params.ema_slow, ind.ema_slow
                    ),
                );
            }
        }
    }
    ExitDecision::hold()
}

/// 포트폴리오 전체 손절 리스크(heat, 달러).
pub fn open_risk_usd(positions: &[Position]) -> f64 {
    let mut total = 0.0;
    for p in positions {
        if p.source != PositionSource::Bot {
            continue;
        }
        let stop = p.stop_price;
        let avg = p.avg_price;
        if stop > 0.0 && avg > stop && p.shares.is_finite() && avg.is_finite() {
            let risk = p.shares * (avg - stop);
            if risk.is_finite() && risk > 0.0 {
                total += risk;
            }
        }
    }
    finite(total).unwrap_or(0.0)
}

/// ATR 역비중 사이징 결과.
#[derive(Clone, Debug, PartialEq)]
pub struct Sizing {
    pub target_usd: f64,
    pub notes: Vec<String>,
    pub blocked_reason: String,
}

impl Sizing {
    pub fn allowed(&self) -> bool {
        self.target_usd > 0.0
    }
}

/// v1.4/v2.0 주문 금액: 종목 한도 × ATR 역비중 리스크 × 포트폴리오 heat × 상관군 × VIX.
#[allow(clippy::too_many_arguments)]
pub fn position_target_usd(
    price: f64,
    atr: Option<f64>,
    equity: f64,
    cash: f64,
    remaining_budget: f64,
    params: &StrategyParams,
    open_risk: f64,
    group_positions: usize,
    group_exposure_usd: f64,
    vix_throttle: bool,
    min_trade_usd: f64,
) -> Sizing {
    let mut notes = Vec::new();
    if !valid_price(price).is_some() || !equity.is_finite() || equity <= 0.0 {
        return Sizing {
            target_usd: 0.0,
            notes,
            blocked_reason: "자산/가격 정보가 유효하지 않습니다".to_string(),
        };
    }
    let cash = if cash.is_finite() { cash.max(0.0) } else { 0.0 };
    let remaining_budget = if remaining_budget.is_finite() { remaining_budget.max(0.0) } else { 0.0 };
    let mut target = (equity * params.max_alloc_ratio)
        .min((cash - 0.5).max(0.0))
        .min(remaining_budget);
    let mut heat_limited = false;
    let mut cap_limited = false;

    match atr.and_then(finite).filter(|v| *v > 0.0) {
        Some(atr) if params.atr_mult > 0.0 => {
            let risk_usd = equity * params.risk_per_trade_pct / 100.0;
            let risk_target = risk_usd * price / (params.atr_mult * atr);
            if risk_target.is_finite() {
                target = target.min(risk_target);
                notes.push(format!("리스크 {:.1}% → ${:.2}", params.risk_per_trade_pct, risk_target));
            }
            let room = equity * params.heat_pct / 100.0 - open_risk;
            if room <= 1e-9 {
                return Sizing {
                    target_usd: 0.0,
                    notes,
                    blocked_reason: format!(
                        "포트폴리오 열(heat) 상한 {:.1}% 도달 — 신규 진입 불가",
                        params.heat_pct
                    ),
                };
            }
            let heat_target = room / (params.atr_mult * atr) * price;
            if heat_target.is_finite() {
                target = target.min(heat_target);
                if heat_target < min_trade_usd {
                    heat_limited = true;
                }
                notes.push(format!("열 여유 ${room:.2} → ${heat_target:.2}"));
            }
        }
        _ => {
            notes.push("ATR 없음 — 고정 비중으로 대체".to_string());
        }
    }

    // 상관군(섹터) 제한
    if params.sector_max_positions > 0 && group_positions >= params.sector_max_positions {
        return Sizing {
            target_usd: 0.0,
            notes,
            blocked_reason: format!(
                "같은 섹터/상관 군 최대 {}종목 보유 중 — 추가 진입 금지",
                params.sector_max_positions
            ),
        };
    }
    if params.sector_cap_pct > 0.0 {
        let room = equity * params.sector_cap_pct / 100.0 - group_exposure_usd;
        if room <= 1e-9 {
            return Sizing {
                target_usd: 0.0,
                notes,
                blocked_reason: format!("같은 섹터/상관 군 비중 상한 {:.0}% 도달", params.sector_cap_pct),
            };
        }
        if room < target {
            target = room;
            notes.push(format!("군 여유 ${room:.2}"));
            cap_limited = room < min_trade_usd;
        }
    }

    if vix_throttle {
        target *= params.vix_throttle;
        notes.push(format!("VIX 급등 — 진입 리스크 ×{:.2}", params.vix_throttle));
    }

    target = target.min((cash - 0.5).max(0.0));
    if !target.is_finite() {
        return Sizing { target_usd: 0.0, notes, blocked_reason: "계산된 금액이 유효하지 않습니다".to_string() };
    }
    if target < min_trade_usd {
        if heat_limited || cap_limited {
            return Sizing {
                target_usd: 0.0,
                notes,
                blocked_reason: format!("여유 부족 (${target:.2} < 최소 ${min_trade_usd:.2})"),
            };
        }
        if cash >= min_trade_usd && remaining_budget >= min_trade_usd {
            target = min_trade_usd.min(if cash > min_trade_usd { cash - 0.5 } else { cash });
            notes.push(format!("최소 주문 ${min_trade_usd:.2}로 상향"));
        } else {
            return Sizing {
                target_usd: 0.0,
                notes,
                blocked_reason: format!("배정 예산 부족 (${target:.2} < 최소 ${min_trade_usd:.2})"),
            };
        }
    }
    Sizing { target_usd: (target * 100.0).round() / 100.0, notes, blocked_reason: String::new() }
}

/// 목표 금액 → 수량(소수점 4자리 내림, 최소 금액 미달이면 올림).
pub fn qty_for_target(price: f64, target: f64, min_trade_usd: f64, fractional: bool) -> f64 {
    let price = match valid_price(price) {
        Some(p) => p,
        None => return 0.0,
    };
    if !target.is_finite() || target <= 0.0 {
        return 0.0;
    }
    if !fractional {
        let qty = (target / price).floor();
        return if qty >= 1.0 { qty } else { 0.0 };
    }
    let mut qty = (target / price * 10_000.0).floor() / 10_000.0;
    if qty * price < min_trade_usd && target >= min_trade_usd {
        qty = (min_trade_usd / price * 10_000.0).ceil() / 10_000.0;
    }
    if qty.is_finite() && qty > 0.0 {
        qty
    } else {
        0.0
    }
}

/// 약세장 판정: 지수 종가가 SMA200 아래.
pub fn regime_bear(index_bars: &[Bar], period: usize) -> bool {
    let closes: Vec<f64> = index_bars.iter().map(|b| b.close).collect();
    match (sma_last(&closes, period), closes.last().copied()) {
        (Some(sma), Some(last)) => last < sma,
        _ => false,
    }
}

/// VIX 필터: VIX 가 기준선을 넘으면 신규 매수 중지.
pub fn vix_hot(vix_bars: &[Bar], level: f64) -> bool {
    match vix_bars.last().map(|b| b.close) {
        Some(v) if v.is_finite() => v >= level,
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::NaiveDate;

    fn bar(close: f64, high: f64, low: f64, i: i32) -> Bar {
        Bar {
            date: NaiveDate::from_ymd_opt(2026, 1, 1).unwrap() + chrono::Duration::days(i as i64),
            open: close,
            high,
            low,
            close,
            volume: 1_000.0,
        }
    }

    fn rising(n: usize, start: f64, step: f64) -> Vec<Bar> {
        (0..n)
            .map(|i| {
                let c = start + step * i as f64;
                bar(c, c * 1.01, c * 0.99, i as i32)
            })
            .collect()
    }

    #[test]
    fn sma_matches_manual_average() {
        let v = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        assert_eq!(sma_last(&v, 5), Some(3.0));
        assert_eq!(sma_last(&v, 2), Some(4.5));
        assert_eq!(sma_last(&v, 10), None);
    }

    #[test]
    fn ema_seeds_with_sma_then_smooths() {
        let v: Vec<f64> = (1..=10).map(|x| x as f64).collect();
        // period 3: seed = (1+2+3)/3 = 2, k = 0.5
        let mut ema = 2.0;
        for x in v.iter().skip(3) {
            ema = x * 0.5 + ema * 0.5;
        }
        assert!((ema_last(&v, 3).unwrap() - ema).abs() < 1e-9);
    }

    #[test]
    fn ema_reacts_faster_than_sma() {
        let mut v = vec![10.0; 40];
        v.extend(vec![20.0; 3]);
        let ema = ema_last(&v, 10).unwrap();
        let sma = sma_last(&v, 10).unwrap();
        assert!(ema > sma, "상승 전환에서 EMA({ema})가 SMA({sma})보다 빨라야 한다");
    }

    #[test]
    fn atr_handles_flat_and_volatile_series() {
        let flat: Vec<Bar> = (0..20).map(|i| bar(100.0, 101.0, 99.0, i)).collect();
        let atr_flat = atr_last(&flat, 14).unwrap();
        assert!((atr_flat - 2.0).abs() < 1e-6, "atr={atr_flat}");

        let wild: Vec<Bar> = (0..20).map(|i| bar(100.0, 110.0, 90.0, i)).collect();
        let atr_wild = atr_last(&wild, 14).unwrap();
        assert!(atr_wild > atr_flat);
    }

    #[test]
    fn rsi_bounds() {
        let up: Vec<f64> = (1..=40).map(|x| x as f64).collect();
        assert_eq!(rsi_last(&up, 14).unwrap(), 100.0);
        let flat = vec![50.0; 40];
        assert_eq!(rsi_last(&flat, 14).unwrap(), 50.0);
        let down: Vec<f64> = (1..=40).map(|x| 100.0 - x as f64).collect();
        assert!(rsi_last(&down, 14).unwrap() < 5.0);
    }

    #[test]
    fn indicators_need_enough_bars() {
        let params = StrategyParams::default();
        let few = rising(20, 100.0, 1.0);
        assert!(compute_indicators(&few, &params).is_none(), "SMA50 은 50봉 필요");
        let enough = rising(80, 100.0, 1.0);
        let ind = compute_indicators(&enough, &params).expect("indicators");
        assert!(ind.ema_fast > ind.ema_slow);
        assert!(ind.atr.unwrap() > 0.0);
    }

    #[test]
    fn trend_detection() {
        let ind = Indicators { ema_fast: 105.0, ema_slow: 100.0, sma_confirm: 101.0, atr: Some(2.0), rsi: Some(55.0) };
        assert_eq!(trend_of(106.0, &ind), Trend::Bull);
        assert_eq!(trend_of(104.0, &ind), Trend::Unknown);
        let bear = Indicators { ema_fast: 95.0, ..ind.clone() };
        assert_eq!(trend_of(94.0, &bear), Trend::Bear);
    }

    #[test]
    fn entry_blocks_overbought_and_stale() {
        let params = StrategyParams::default();
        let ind = Indicators { ema_fast: 105.0, ema_slow: 100.0, sma_confirm: 101.0, atr: Some(2.0), rsi: Some(80.0) };
        let input = EntryInputs {
            quote_price: 106.0,
            prev_close: 105.5,
            quote_age_min: 1.0,
            ind: Some(&ind),
            params: &params,
            stale_max_age_min: 30.0,
            max_gap_pct: 4.5,
            rsi_overbought: 75.0,
            vix_hot: false,
            regime_bear: false,
        };
        let d = evaluate_entry(&input);
        assert!(!d.allowed);
        assert!(d.reason.contains("RSI"));

        let stale = EntryInputs { quote_age_min: 120.0, ..input };
        let d2 = evaluate_entry(&stale);
        assert!(!d2.allowed);
        assert!(d2.reason.contains("신선도"));
    }

    #[test]
    fn entry_passes_clean_uptrend() {
        let params = StrategyParams::default();
        let ind = Indicators { ema_fast: 105.0, ema_slow: 100.0, sma_confirm: 101.0, atr: Some(2.0), rsi: Some(58.0) };
        let input = EntryInputs {
            quote_price: 106.5,
            prev_close: 105.0,
            quote_age_min: 2.0,
            ind: Some(&ind),
            params: &params,
            stale_max_age_min: 30.0,
            max_gap_pct: 4.5,
            rsi_overbought: 75.0,
            vix_hot: false,
            regime_bear: false,
        };
        let d = evaluate_entry(&input);
        assert!(d.allowed, "사유: {}", d.reason);
    }

    #[test]
    fn chandelier_uses_higher_of_entry_and_peak() {
        // 진입 100, ATR 2, 배수 3 → 진입 기준 94, 고점 110 기준 104 → 104
        assert!((chandelier_stop(100.0, 110.0, 2.0, 3.0) - 104.0).abs() < 1e-9);
        // 고점이 낮으면 진입 기준을 쓴다
        assert!((chandelier_stop(100.0, 96.0, 2.0, 3.0) - 94.0).abs() < 1e-9);
        // ATR 0/NaN 이면 0(스탑 미설정)
        assert_eq!(chandelier_stop(100.0, 110.0, 0.0, 3.0), 0.0);
        assert_eq!(chandelier_stop(100.0, 110.0, f64::NAN, 3.0), 0.0);
    }

    #[test]
    fn bear_regime_tightens_trail() {
        let params = StrategyParams::default();
        assert_eq!(trail_mult(&params, false), 3.0);
        assert_eq!(trail_mult(&params, true), 1.75);
    }

    #[test]
    fn exit_respects_min_hold_days() {
        let params = StrategyParams::default();
        let ind = Indicators { ema_fast: 95.0, ema_slow: 100.0, sma_confirm: 99.0, atr: Some(2.0), rsi: Some(40.0) };
        // 보유 2일 — 스탑/추세 청산 유예
        let early = evaluate_exit(100.0, 90.0, 95.0, Some(&ind), Some(2), &params);
        assert!(!early.should_sell, "최소 보유 5일 이전에는 유예: {}", early.reason);
        // 보유 6일 — 스탑 발동
        let later = evaluate_exit(100.0, 90.0, 95.0, Some(&ind), Some(6), &params);
        assert!(later.should_sell);
        assert!(later.reason.contains("ATR"));
    }

    #[test]
    fn exit_on_trend_break_only_when_losing() {
        let params = StrategyParams::default();
        let ind = Indicators { ema_fast: 95.0, ema_slow: 100.0, sma_confirm: 99.0, atr: Some(2.0), rsi: Some(40.0) };
        let losing = evaluate_exit(100.0, 99.0, 0.0, Some(&ind), Some(10), &params);
        assert!(losing.should_sell, "사유: {}", losing.reason);
        assert!(losing.reason.contains("하락 추세"));
        let winning = evaluate_exit(100.0, 105.0, 0.0, Some(&ind), Some(10), &params);
        assert!(!winning.should_sell, "이익 중이면 추세 이탈만으로 팔지 않는다");
    }

    #[test]
    fn exit_fallback_stop_when_atr_missing() {
        let params = StrategyParams::default();
        let d = evaluate_exit(100.0, 97.0, 0.0, None, Some(10), &params);
        assert!(d.should_sell);
        assert!(d.reason.contains("비상 손절"));
    }

    #[test]
    fn sizing_shrinks_with_volatility() {
        let params = StrategyParams::default();
        let calm = position_target_usd(100.0, Some(1.0), 1_000.0, 1_000.0, 1_000.0, &params, 0.0, 0, 0.0, false, 1.0);
        let wild = position_target_usd(100.0, Some(5.0), 1_000.0, 1_000.0, 1_000.0, &params, 0.0, 0, 0.0, false, 1.0);
        assert!(calm.target_usd > wild.target_usd, "변동성이 크면 더 작게 산다");
    }

    #[test]
    fn sizing_respects_heat_and_group_caps() {
        let params = StrategyParams::default();
        // 이미 열 상한(5% of 1000 = $50)을 다 쓴 상태
        let hot = position_target_usd(100.0, Some(2.0), 1_000.0, 1_000.0, 1_000.0, &params, 50.0, 0, 0.0, false, 1.0);
        assert_eq!(hot.target_usd, 0.0);
        assert!(hot.blocked_reason.contains("열"));

        let grouped = position_target_usd(100.0, Some(2.0), 1_000.0, 1_000.0, 1_000.0, &params, 0.0, 2, 0.0, false, 1.0);
        assert_eq!(grouped.target_usd, 0.0, "같은 상관군 2종목 보유 중");

        let capped = position_target_usd(100.0, Some(2.0), 1_000.0, 1_000.0, 1_000.0, &params, 0.0, 0, 400.0, false, 1.0);
        assert_eq!(capped.target_usd, 0.0, "군 비중 40% 도달");
    }

    #[test]
    fn sizing_blocks_on_nan_price() {
        let params = StrategyParams::default();
        let s = position_target_usd(f64::NAN, Some(2.0), 1_000.0, 1_000.0, 1_000.0, &params, 0.0, 0, 0.0, false, 1.0);
        assert_eq!(s.target_usd, 0.0);
        assert!(!s.blocked_reason.is_empty());
    }

    #[test]
    fn qty_rounding() {
        assert!((qty_for_target(100.0, 25.0, 1.0, true) - 0.25).abs() < 1e-9);
        assert_eq!(qty_for_target(100.0, 25.0, 1.0, false), 0.0);
        assert_eq!(qty_for_target(100.0, 250.0, 1.0, false), 2.0);
        assert_eq!(qty_for_target(f64::NAN, 25.0, 1.0, true), 0.0);
    }

    #[test]
    fn regime_and_vix_filters() {
        let long_rise = rising(220, 100.0, 1.0);
        assert!(!regime_bear(&long_rise, 200));
        let long_fall = rising(220, 400.0, -1.0);
        assert!(regime_bear(&long_fall, 200));
        let vix = vec![bar(20.0, 21.0, 19.0, 0)];
        assert!(!vix_hot(&vix, 28.0));
        let vix_spike = vec![bar(35.0, 36.0, 34.0, 0)];
        assert!(vix_hot(&vix_spike, 28.0));
    }

    #[test]
    fn stop_distance_is_human_readable_and_safe() {
        assert!((stop_distance_pct(100.0, 94.0).unwrap() - 6.3829).abs() < 1e-3);
        assert_eq!(stop_distance_pct(100.0, 0.0), None);
        assert_eq!(stop_distance_pct(f64::NAN, 94.0), None);
        assert_eq!(stop_distance_pct(100.0, f64::INFINITY), None);
        assert_eq!(stop_status(100.0, 0.0), "스탑 없음");
        assert_eq!(stop_status(100.0, 102.0), "스탑 이탈 — 정리 대상");
        assert_eq!(stop_status(100.0, 98.0), "스탑 근접");
        assert_eq!(stop_status(100.0, 90.0), "여유");
    }

    #[test]
    fn open_risk_only_counts_bot_positions() {
        let mut p = Position {
            ticker: "SPY".into(),
            broker: crate::model::Broker::Paper,
            source: PositionSource::Bot,
            shares: 2.0,
            avg_price: 100.0,
            current_price: 101.0,
            unrealized_pnl: 2.0,
            peak_price: 101.0,
            stop_price: 94.0,
            updated_at: String::new(),
            opened_at: String::new(),
        };
        assert!((open_risk_usd(&[p.clone()]) - 12.0).abs() < 1e-9);
        p.source = PositionSource::Manual;
        assert_eq!(open_risk_usd(&[p]), 0.0);
    }
}
