//! 실전 안전장치(3중 격리) — 주문 전에 반드시 통과해야 하는 게이트
//!
//! 1) `source = "BOT"` 매수분만 매도 — 사용자가 직접 보유한 물량은 절대 팔지 않는다.
//! 2) `bot_budget_krw`(기본 5만 원) 상한 — 계좌에 돈이 더 있어도 이 한도까지만.
//! 3) `live_unlock`(기본 false) — 잠금이 풀리기 전에는 어떤 외부 주문도 전송하지 않는다(드라이런).
//!
//! 그 밖에 NaN/∞ 차단, 1회 주문 한도, 일일 손실 킬스위치, 장 시간, 중복 주문,
//! 시세 신선도·갭·RSI 진입 가드, 미확정 주문 차단, 현금 예약(pending commitment)을 함께 본다.

use chrono::{DateTime, Datelike, NaiveDate, Offset, Timelike, Utc};

use crate::config::SafetyLimits;
use crate::model::{Broker, Side};
use crate::strategy::EntryDecision;
use crate::util::{finite, valid_price};

/// 주문 유형.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OrderType {
    Limit,
    Market,
}

impl OrderType {
    pub fn as_str(self) -> &'static str {
        match self {
            OrderType::Limit => "LIMIT",
            OrderType::Market => "MARKET",
        }
    }
}

/// 검사할 주문.
#[derive(Clone, Debug, PartialEq)]
pub struct OrderRequest {
    pub broker: Broker,
    pub symbol: String,
    pub side: Side,
    pub qty: f64,
    pub price: f64,
    pub order_type: OrderType,
    /// 소수점(금액) 주문 여부. None 이면 수량으로 판단.
    pub fractional: Option<bool>,
}

impl OrderRequest {
    pub fn new(broker: Broker, symbol: &str, side: Side, qty: f64, price: f64) -> Self {
        OrderRequest {
            broker,
            symbol: symbol.trim().to_uppercase(),
            side,
            qty,
            price,
            order_type: OrderType::Limit,
            fractional: None,
        }
    }

    pub fn amount_usd(&self) -> f64 {
        let v = self.qty * self.price;
        if v.is_finite() {
            v
        } else {
            0.0
        }
    }

    pub fn is_fractional(&self) -> bool {
        match self.fractional {
            Some(v) => v,
            None => (self.qty - self.qty.round()).abs() > 1e-6,
        }
    }

    /// 브로커에 실제로 보낼 주문 유형.
    /// 토스 소수점은 매수(금액)·매도(수량) 모두 **시장가만** 허용하므로 여기서 통일한다.
    pub fn wire_order_type(&self) -> OrderType {
        if self.is_fractional() {
            OrderType::Market
        } else {
            self.order_type
        }
    }
}

/// 게이트 하나의 결과.
#[derive(Clone, Debug, PartialEq)]
pub struct Gate {
    pub rule: String,
    pub passed: bool,
    pub detail: String,
}

/// 주문 판정 결과.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SafetyResult {
    pub allowed: bool,
    pub gates: Vec<Gate>,
}

impl SafetyResult {
    fn new() -> Self {
        SafetyResult { allowed: true, gates: Vec::new() }
    }

    fn ok(&mut self, rule: &str, detail: impl Into<String>) {
        self.gates.push(Gate { rule: rule.to_string(), passed: true, detail: detail.into() });
    }

    fn block(&mut self, rule: &str, detail: impl Into<String>) {
        self.gates.push(Gate { rule: rule.to_string(), passed: false, detail: detail.into() });
        self.allowed = false;
    }

    pub fn first_block(&self) -> Option<&Gate> {
        self.gates.iter().find(|g| !g.passed)
    }

    pub fn blocked_reason(&self) -> String {
        self.first_block()
            .map(|g| format!("{} — {}", g.rule, g.detail))
            .unwrap_or_default()
    }

    pub fn failed_rules(&self) -> Vec<&str> {
        self.gates.iter().filter(|g| !g.passed).map(|g| g.rule.as_str()).collect()
    }
}

/// 미국 정규장 상태.
#[derive(Clone, Debug, PartialEq)]
pub struct MarketStatus {
    pub is_open: bool,
    pub state: String,
    pub kst_window: String,
    pub fractional_window: bool,
    pub dst: String,
    pub holiday: Option<String>,
}

/// NYSE/NASDAQ 휴장일(2025~2027).
pub fn holiday_name(day: NaiveDate) -> Option<&'static str> {
    match (day.year(), day.month(), day.day()) {
        (2025, 1, 1) => Some("신정"),
        (2025, 1, 20) => Some("마틴 루터 킹 데이"),
        (2025, 2, 17) => Some("워싱턴 생일"),
        (2025, 4, 18) => Some("성금요일"),
        (2025, 5, 26) => Some("메모리얼 데이"),
        (2025, 6, 19) => Some("준틴스"),
        (2025, 7, 4) => Some("독립기념일"),
        (2025, 9, 1) => Some("노동절"),
        (2025, 11, 27) => Some("추수감사절"),
        (2025, 12, 25) => Some("크리스마스"),
        (2026, 1, 1) => Some("신정"),
        (2026, 1, 19) => Some("마틴 루터 킹 데이"),
        (2026, 2, 16) => Some("워싱턴 생일"),
        (2026, 4, 3) => Some("성금요일"),
        (2026, 5, 25) => Some("메모리얼 데이"),
        (2026, 6, 19) => Some("준틴스"),
        (2026, 7, 3) => Some("독립기념일(대체휴장)"),
        (2026, 9, 7) => Some("노동절"),
        (2026, 11, 26) => Some("추수감사절"),
        (2026, 12, 25) => Some("크리스마스"),
        (2027, 1, 1) => Some("신정"),
        (2027, 1, 18) => Some("마틴 루터 킹 데이"),
        (2027, 2, 15) => Some("워싱턴 생일"),
        (2027, 3, 26) => Some("성금요일"),
        (2027, 5, 31) => Some("메모리얼 데이"),
        (2027, 6, 18) => Some("준틴스(대체휴장)"),
        (2027, 7, 5) => Some("독립기념일(대체휴장)"),
        (2027, 9, 6) => Some("노동절"),
        (2027, 11, 25) => Some("추수감사절"),
        (2027, 12, 24) => Some("크리스마스(대체휴장)"),
        _ => None,
    }
}

/// 조기 폐장일(13:00 ET).
pub fn early_close_name(day: NaiveDate) -> Option<&'static str> {
    match (day.year(), day.month(), day.day()) {
        (2025, 7, 3) => Some("독립기념일 전날"),
        (2025, 11, 28) => Some("추수감사절 다음 날"),
        (2025, 12, 24) => Some("크리스마스 이브"),
        (2026, 11, 27) => Some("추수감사절 다음 날"),
        (2026, 12, 24) => Some("크리스마스 이브"),
        (2027, 11, 26) => Some("추수감사절 다음 날"),
        _ => None,
    }
}

fn us_weekday_ok(d: NaiveDate) -> bool {
    !matches!(d.weekday().num_days_from_monday(), 5 | 6)
}

/// 미국 정규장 상태(서머타임 자동 반영).
pub fn market_status(now: DateTime<Utc>) -> MarketStatus {
    market_status_with_cutoff(now, 60.0)
}

pub fn market_status_with_cutoff(now: DateTime<Utc>, fractional_cutoff_min: f64) -> MarketStatus {
    let ny = now.with_timezone(&chrono_tz::America::New_York);
    let day = ny.date_naive();
    let minutes = ny.hour() * 60 + ny.minute();
    let open = 9 * 60 + 30;
    let close = if early_close_name(day).is_some() { 13 * 60 } else { 16 * 60 };
    // 서머타임 판정은 %Z 문자열이 아니라 UTC 오프셋으로 한다.
    // (로캘·플랫폼에 따라 약어가 달라지면 조용히 틀릴 수 있다.)
    let offset_hours = ny.offset().fix().local_minus_utc() as f64 / 3600.0;
    let is_dst = (offset_hours - (-4.0)).abs() < 0.01;
    let dst = if is_dst { "서머타임(EDT)".to_string() } else { "표준시(EST)".to_string() };

    // KST 환산 창(참고 표시용): 개장/마감 시각을 KST 로 바꾼다.
    let open_kst = ny
        .with_hour(9)
        .and_then(|v| v.with_minute(30))
        .map(|v| v.with_timezone(&chrono_tz::Asia::Seoul).format("%H:%M").to_string())
        .unwrap_or_else(|| "?".into());
    let close_kst = if close == 13 * 60 {
        ny.with_hour(13)
            .and_then(|v| v.with_minute(0))
            .map(|v| v.with_timezone(&chrono_tz::Asia::Seoul).format("%H:%M").to_string())
            .unwrap_or_else(|| "?".into())
    } else {
        ny.with_hour(16)
            .and_then(|v| v.with_minute(0))
            .map(|v| v.with_timezone(&chrono_tz::Asia::Seoul).format("%H:%M").to_string())
            .unwrap_or_else(|| "?".into())
    };
    let kst_window = format!("KST {open_kst}~{close_kst}");

    let holiday = holiday_name(day).map(|s| s.to_string());
    let weekend = !us_weekday_ok(day);
    let is_open = holiday.is_none() && !weekend && minutes >= open && minutes < close;
    let state = if let Some(h) = &holiday {
        format!("휴장({h})")
    } else if weekend {
        "주말 휴장".to_string()
    } else if !is_open && minutes < open {
        "개장 전".to_string()
    } else if is_open && close == 13 * 60 {
        "정규장(조기 폐장일)".to_string()
    } else if is_open {
        "정규장 운영 중".to_string()
    } else {
        "마감".to_string()
    };
    let fractional_window = is_open && (close as f64 - minutes as f64) >= fractional_cutoff_min;
    MarketStatus {
        is_open,
        state,
        kst_window,
        fractional_window,
        dst,
        holiday,
    }
}

/// 주문 판정에 필요한 세상 상태(엔진이 넘겨준다).
pub struct SafetyContext<'a> {
    pub limits: &'a SafetyLimits,
    pub rate: f64,
    pub fee_rate: f64,
    pub cash_usd: f64,
    pub budget_remaining_usd: f64,
    pub pending_buy_commitment_usd: f64,
    /// 이 종목에서 봇이 보유한 수량(매도 상한).
    pub bot_held_qty: f64,
    /// 같은 종목·같은 방향의 최근 체결 후 경과(분).
    pub last_same_side_minutes: Option<f64>,
    pub daily_loss_pct: f64,
    pub buy_pause_reason: Option<String>,
    pub unresolved_order: Option<String>,
    pub market: MarketStatus,
    pub entry: Option<&'a EntryDecision>,
    pub ignore_market_hours: bool,
    pub min_trade_usd: f64,
}

/// 3중 격리를 포함한 주문 종합 검사.
pub fn check_order(req: &OrderRequest, ctx: &SafetyContext) -> SafetyResult {
    let mut res = SafetyResult::new();
    let limits = ctx.limits;

    // 0) 파라미터 검증 — NaN/∞ 는 모든 비교를 통과하므로 가장 먼저 막는다.
    if finite(req.qty).is_none() || finite(req.price).is_none() {
        res.block(
            "주문 파라미터",
            format!("수량/가격이 유한한 숫자가 아닙니다(수량 {:?}, 가격 {:?})", req.qty, req.price),
        );
        return res;
    }
    if req.qty <= 0.0 {
        res.block("주문 파라미터", format!("수량 {}주는 주문할 수 없습니다", req.qty));
        return res;
    }
    if !valid_price(req.price).is_some() {
        res.block("주문 파라미터", format!("가격 ${}는 주문할 수 없습니다", req.price));
        return res;
    }
    let amount_usd = req.amount_usd();
    if amount_usd > 1e12 || !amount_usd.is_finite() {
        res.block("주문 파라미터", format!("주문 금액이 비현실적입니다(${amount_usd:.2})"));
        return res;
    }
    let rate = if finite(ctx.rate).map(|r| r > 0.0).unwrap_or(false) { ctx.rate } else { 1_337.0 };
    let rate_for_krw = limits.effective_rate(rate);
    let amount_krw = (amount_usd * rate_for_krw).round();

    // 1) 실전 잠금 스위치(3중 격리 ③) — 외부 주문은 잠금 해제 전까지 드라이런만.
    if req.broker.is_external() {
        if limits.kill_switch {
            res.block("수동 킬스위치", "사용자가 자동매매를 정지했습니다(실전 주문 불가)");
        } else if limits.live_unlock {
            res.ok("실전 잠금 스위치", "해제됨");
        } else {
            res.block("실전 잠금 스위치", "잠금 상태(OFF) — 외부 주문은 드라이런으로만 실행");
        }
    } else {
        res.ok("실전 잠금 스위치", "모의투자 — 잠금 대상 아님");
    }

    if limits.kill_switch {
        res.block("수동 킬스위치", "자동매매 정지 상태");
    }

    // 2) 봇 전용 예산 상한(3중 격리 ②)
    if req.side == Side::Buy {
        if amount_usd > ctx.budget_remaining_usd + 1e-6 {
            res.block(
                "봇 예산 상한",
                format!(
                    "이번 주문 ${amount_usd:.2} > 남은 봇 예산 ${:.2}(상한 {})",
                    ctx.budget_remaining_usd,
                    crate::util::fmt_krw(limits.bot_budget_krw)
                ),
            );
        } else {
            res.ok("봇 예산 상한", format!("남은 ${:.2}", ctx.budget_remaining_usd));
        }
        // 현금 + 수수료 + 미체결 예약
        let fee_est = amount_usd * ctx.fee_rate.max(0.0);
        let committed = ctx.pending_buy_commitment_usd.max(0.0);
        if amount_usd + fee_est + committed > ctx.cash_usd + 1e-6 {
            res.block(
                "봇 현금",
                format!(
                    "주문 ${amount_usd:.2} + 수수료 ${fee_est:.2} + 예약 ${committed:.2} > 봇 현금 ${:.2}",
                    ctx.cash_usd
                ),
            );
        } else {
            res.ok(
                "봇 현금",
                format!("주문 후 잔액 ${:.2}", ctx.cash_usd - amount_usd - fee_est - committed),
            );
        }
    } else {
        res.ok("봇 예산 상한", "매도는 예산과 무관");
    }

    // 3) 1회 최대 주문 한도
    if amount_usd > limits.max_order_usd + 1e-6 {
        res.block("1회 최대 주문 한도(달러)", format!("${amount_usd:.2} > ${:.2}", limits.max_order_usd));
    } else if amount_krw > limits.max_order_krw + 1.0 {
        res.block("1회 최대 주문 한도(원화)", format!("{}원 > {}원", amount_krw as i64, limits.max_order_krw as i64));
    } else {
        res.ok(
            "1회 최대 주문 한도",
            format!("${amount_usd:.2} / {}원", crate::util::group_int(amount_krw as i64)),
        );
    }

    // 3-1) 브로커 최소 주문 금액
    if req.broker == Broker::Toss && req.side == Side::Buy && req.is_fractional() && amount_usd < limits.min_order_usd - 1e-9 {
        res.block(
            "최소 주문금액(토스)",
            format!("소수점 매수는 ${:.2} 이상이어야 합니다(요청 ${amount_usd:.4})", limits.min_order_usd),
        );
    }

    // 3-2) 0원·최소 금액 미만 주문 — 수량×가격이 언더플로해 0 이 되거나 센트 단위로
    //      흔들리는 주문은 브로커도 거절하고, 회계에 흔적만 남긴다.
    if amount_usd <= 0.0 || !amount_usd.is_finite() {
        res.block(
            "최소 주문 금액",
            format!("주문 금액이 0입니다(수량 {:.12} × 가격 {:.12})", req.qty, req.price),
        );
    } else if req.side == Side::Buy && amount_usd + 1e-9 < ctx.min_trade_usd {
        res.block(
            "최소 주문 금액",
            format!("매수 ${:.4} < 최소 ${:.2}", amount_usd, ctx.min_trade_usd),
        );
    } else {
        res.ok("최소 주문 금액", format!("${:.2}", amount_usd));
    }

    // 4) 일일 손실 킬스위치 / 연속 손실 휴식(신규 매수만)
    if req.side == Side::Buy {
        if daily_loss_blocked(ctx.daily_loss_pct, limits.daily_loss_pct) {
            res.block(
                "일일 손실 킬스위치",
                format!("오늘 {:.2}% 손실(한도 -{:.1}%) — 신규 매수 중지", ctx.daily_loss_pct, limits.daily_loss_pct),
            );
        } else {
            res.ok("일일 손실 킬스위치", format!("오늘 {:.2}%", ctx.daily_loss_pct));
        }
        match &ctx.buy_pause_reason {
            Some(reason) if !reason.is_empty() => res.block("연속 손실 자동 휴식", reason.clone()),
            _ => res.ok("연속 손실 자동 휴식", "정상"),
        }
    } else {
        res.ok("일일 손실 킬스위치", "매도는 허용");
        res.ok("연속 손실 자동 휴식", "매도는 허용");
    }

    // 5) 미국 정규장 시간
    if ctx.ignore_market_hours {
        res.ok("미국 정규장 시간", format!("{} — 테스트용 강제 허용", ctx.market.state));
    } else if ctx.market.is_open {
        res.ok(
            "미국 정규장 시간",
            format!("운영 중 ({}, {})", ctx.market.dst, ctx.market.kst_window),
        );
    } else {
        res.block("미국 정규장 시간", format!("정규장 아님 ({}, {})", ctx.market.state, ctx.market.kst_window));
    }

    // 6) 봇 보유분만 매도(3중 격리 ①) — 이중 가드
    if req.side == Side::Sell {
        let held = ctx.bot_held_qty;
        if held <= 1e-9 {
            res.block(
                "봇 보유분만 매도",
                format!("{} 봇 매수 기록 0주 — 계좌에 보유 중이어도 봇은 매도할 수 없습니다", req.symbol),
            );
        } else if req.qty > held + 1e-6 {
            res.block("봇 보유분만 매도", format!("요청 {}주 > 봇 보유 {}주", req.qty, held));
        } else {
            res.ok("봇 보유분만 매도", format!("봇 보유 {}주 이내", held));
        }
    } else {
        res.ok("봇 보유분만 매도", "매수");
    }

    // 7) 동일 종목 중복 주문
    if let Some(mins) = ctx.last_same_side_minutes {
        if mins < limits.duplicate_minutes {
            res.block(
                "중복 주문 방지",
                format!("{:.0}분 전 같은 방향 주문이 있었습니다(허용 {}분)", mins, limits.duplicate_minutes),
            );
        } else {
            res.ok("중복 주문 방지", format!("{:.0}분 전 마지막 주문", mins));
        }
    } else {
        res.ok("중복 주문 방지", "최근 동일 주문 없음");
    }

    // 8) 소수점 주문 가능 시간대(토스)
    if req.is_fractional() {
        match req.broker {
            Broker::Paper => res.ok("소수점 주문 시간대", "모의 모드 — 시간 제약 없음"),
            Broker::Toss => {
                if ctx.market.fractional_window || ctx.ignore_market_hours {
                    res.ok("소수점 주문 시간대", "접수 가능(폐장 1시간 전까지)")
                } else {
                    res.block("소수점 주문 시간대", "토스 소수점/금액 주문은 정규장 개장~마감 1시간 전까지만 접수됩니다")
                }
            }
        }
    } else {
        res.ok("소수점 주문 시간대", "정수 주문");
    }

    // 9) 진입 가드(신선도·갭·RSI·VIX) — 매수에만 적용
    if req.side == Side::Buy {
        if let Some(entry) = ctx.entry {
            for (rule, passed, detail) in &entry.checks {
                if *passed {
                    res.ok(rule, detail.clone());
                } else {
                    res.block(rule, detail.clone());
                }
            }
        }
    }

    // 10) 미확정 주문 차단
    match &ctx.unresolved_order {
        Some(detail) if !detail.is_empty() => res.block("미확정 주문 차단", detail.clone()),
        _ => res.ok("미확정 주문 차단", "결과 불명 주문 없음"),
    }

    res
}

/// 오늘 손실 사용률(%) — 한도 대비. 손실이 없으면 0.
pub fn daily_loss_used_pct(day_return_pct: f64, limit_pct: f64) -> f64 {
    if !day_return_pct.is_finite() || !limit_pct.is_finite() || limit_pct <= 0.0 {
        return 0.0;
    }
    (-day_return_pct / limit_pct * 100.0).clamp(0.0, 999.0)
}

/// 일일 손실 킬스위치가 걸렸는가(당일 수익률 기준).
pub fn daily_loss_blocked(day_return_pct: f64, limit_pct: f64) -> bool {
    day_return_pct.is_finite() && limit_pct.is_finite() && limit_pct > 0.0 && day_return_pct <= -limit_pct
}

/// 현금 예약(pending commitment): 결과가 확정되지 않은 매수 주문의 잔여 금액 합계.
pub fn pending_buy_commitment(open_orders: &[crate::model::OrderRecord], symbol: Option<&str>) -> f64 {
    let mut total = 0.0;
    for o in open_orders {
        if o.side != Side::Buy {
            continue;
        }
        let status = o.status.to_uppercase();
        let open = matches!(status.as_str(), "SENT" | "PENDING" | "UNKNOWN" | "SENDING" | "PARTIAL");
        if !open {
            continue;
        }
        if let Some(sym) = symbol {
            if !o.symbol.eq_ignore_ascii_case(sym) {
                continue;
            }
        }
        let price = o.price.unwrap_or(0.0);
        let remaining = (o.qty - o.filled_qty).max(0.0);
        let amount = remaining * price;
        if amount.is_finite() && amount > 0.0 {
            total += amount;
        }
    }
    if total.is_finite() {
        total
    } else {
        0.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::strategy::EntryDecision;
    use chrono::TimeZone;

    fn limits() -> SafetyLimits {
        SafetyLimits::default()
    }

    fn market_open() -> MarketStatus {
        MarketStatus {
            is_open: true,
            state: "정규장 운영 중".into(),
            kst_window: "KST 23:30~06:00".into(),
            fractional_window: true,
            dst: "서머타임(EDT)".into(),
            holiday: None,
        }
    }

    fn ctx<'a>(l: &'a SafetyLimits, m: &'a MarketStatus) -> SafetyContext<'a> {
        SafetyContext {
            limits: l,
            rate: 1_000.0,
            fee_rate: 0.0005,
            cash_usd: 100.0,
            budget_remaining_usd: 50.0,
            pending_buy_commitment_usd: 0.0,
            bot_held_qty: 0.0,
            last_same_side_minutes: None,
            daily_loss_pct: 0.0,
            buy_pause_reason: None,
            unresolved_order: None,
            market: m.clone(),
            entry: None,
            ignore_market_hours: false,
            min_trade_usd: 1.0,
        }
    }

    #[test]
    fn normal_buy_passes_all_gates() {
        let l = limits();
        let m = market_open();
        let c = ctx(&l, &m);
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.25, 100.0);
        let r = check_order(&req, &c);
        assert!(r.allowed, "차단: {:?}", r.blocked_reason());
        assert!(r.gates.len() > 8);
    }

    #[test]
    fn nan_and_infinity_are_blocked() {
        let l = limits();
        let m = market_open();
        let c = ctx(&l, &m);
        for (qty, price) in [(f64::NAN, 100.0), (1.0, f64::NAN), (f64::INFINITY, 100.0), (1.0, f64::INFINITY)] {
            let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, qty, price);
            let r = check_order(&req, &c);
            assert!(!r.allowed, "NaN/∞ 주문이 통과했다: qty={qty} price={price}");
            assert!(r.blocked_reason().contains("주문 파라미터"));
        }
    }

    #[test]
    fn zero_or_negative_is_blocked() {
        let l = limits();
        let m = market_open();
        let c = ctx(&l, &m);
        for (qty, price) in [(0.0, 100.0), (-1.0, 100.0), (1.0, 0.0), (1.0, -5.0)] {
            let req = OrderRequest::new(Broker::Toss, "SPY", Side::Buy, qty, price);
            assert!(!check_order(&req, &c).allowed);
        }
    }

    #[test]
    fn live_lock_blocks_external_orders_only() {
        let l = limits();
        let m = market_open();
        let c = ctx(&l, &m);
        let paper = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0);
        assert!(check_order(&paper, &c).allowed);
        let live = OrderRequest::new(Broker::Toss, "SPY", Side::Buy, 0.2, 100.0);
        let r = check_order(&live, &c);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"실전 잠금 스위치"));
    }

    #[test]
    fn budget_cap_is_enforced() {
        let l = limits();
        let m = market_open();
        let mut c = ctx(&l, &m);
        c.budget_remaining_usd = 5.0;
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0); // $20
        let r = check_order(&req, &c);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"봇 예산 상한"));
    }

    #[test]
    fn pending_commitment_reduces_available_cash() {
        let l = limits();
        let m = market_open();
        let mut c = ctx(&l, &m);
        c.cash_usd = 30.0;
        c.pending_buy_commitment_usd = 10.0;
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.25, 100.0); // $25
        let r = check_order(&req, &c);
        assert!(!r.allowed, "$25 + 예약 $10 > 현금 $30");
        assert!(r.failed_rules().contains(&"봇 현금"));
    }

    #[test]
    fn only_bot_shares_can_be_sold() {
        let l = limits();
        let m = market_open();
        let mut c = ctx(&l, &m);
        c.bot_held_qty = 0.0;
        let req = OrderRequest::new(Broker::Toss, "AAPL", Side::Sell, 1.0, 100.0);
        let r = check_order(&req, &c);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"봇 보유분만 매도"));

        c.bot_held_qty = 0.5;
        let too_many = check_order(&req, &c);
        assert!(!too_many.allowed, "봇 보유 0.5주보다 많이 팔 수 없다");

        let ok_req = OrderRequest::new(Broker::Toss, "AAPL", Side::Sell, 0.5, 100.0);
        let ok = check_order(&ok_req, &c);
        assert!(ok.gates.iter().any(|g| g.rule == "봇 보유분만 매도" && g.passed));
    }

    #[test]
    fn max_order_limit_blocks_by_usd_and_krw() {
        let l = limits();
        let m = market_open();
        let c = ctx(&l, &m);
        let mut c = c;
        c.budget_remaining_usd = 1_000.0;
        c.cash_usd = 1_000.0;
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 1.0, 60.0); // $60 > $50
        let r = check_order(&req, &c);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"1회 최대 주문 한도(달러)"));
    }

    #[test]
    fn market_hours_gate() {
        let l = limits();
        let mut m = market_open();
        m.is_open = false;
        m.state = "마감".into();
        let c = ctx(&l, &m);
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0);
        assert!(!check_order(&req, &c).allowed);
        let mut forced = ctx(&l, &m);
        forced.ignore_market_hours = true;
        assert!(check_order(&req, &forced).allowed);
    }

    #[test]
    fn daily_loss_kill_switch_and_consecutive_pause() {
        let l = limits();
        let m = market_open();
        let mut c = ctx(&l, &m);
        c.daily_loss_pct = -3.5;
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0);
        assert!(!check_order(&req, &c).allowed);

        let mut c2 = ctx(&l, &m);
        c2.daily_loss_pct = 0.0;
        c2.buy_pause_reason = Some("연속 3회 손실 — 오늘 신규 매수 중지".into());
        let r = check_order(&req, &c2);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"연속 손실 자동 휴식"));
    }

    #[test]
    fn duplicate_and_fractional_window() {
        let l = limits();
        let m = market_open();
        let mut c = ctx(&l, &m);
        c.last_same_side_minutes = Some(3.0);
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0);
        assert!(!check_order(&req, &c).allowed);

        let mut no_frac_market = market_open();
        no_frac_market.fractional_window = false;
        let c2 = ctx(&l, &no_frac_market);
        let live = OrderRequest::new(Broker::Toss, "SPY", Side::Sell, 0.2, 100.0);
        let r = check_order(&live, &c2);
        assert!(r.failed_rules().contains(&"소수점 주문 시간대"));
    }

    #[test]
    fn entry_guards_propagate_to_result() {
        let l = limits();
        let m = market_open();
        let mut entry = EntryDecision { allowed: false, reason: "RSI 과매수 — RSI14 88.0".into(), checks: Vec::new() };
        entry.checks.push(("RSI 과매수".into(), false, "RSI14 88.0 > 75".into()));
        let mut c = ctx(&l, &m);
        c.entry = Some(&entry);
        let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0);
        let r = check_order(&req, &c);
        assert!(!r.allowed);
        assert!(r.failed_rules().contains(&"RSI 과매수"));
    }

    #[test]
    fn daily_loss_status_uses_the_configured_limit() {
        assert!(!daily_loss_blocked(-2.99, 3.0));
        assert!(daily_loss_blocked(-3.0, 3.0));
        assert!(!daily_loss_blocked(f64::NAN, 3.0));
        assert!(!daily_loss_blocked(-10.0, f64::INFINITY));
        assert!((daily_loss_used_pct(-1.5, 3.0) - 50.0).abs() < 1e-9);
        assert_eq!(daily_loss_used_pct(1.5, 3.0), 0.0);
        assert_eq!(daily_loss_used_pct(-1.0, 0.0), 0.0);
        assert!(daily_loss_used_pct(-1e9, 3.0).is_finite());
    }

    #[test]
    fn pending_commitment_sums_open_buys() {
        let mk = |sym: &str, side: Side, status: &str, qty: f64, filled: f64| crate::model::OrderRecord {
            id: 0,
            broker: Broker::Toss,
            client_order_id: None,
            order_id: None,
            symbol: sym.into(),
            side,
            qty,
            price: Some(100.0),
            order_type: "LIMIT".into(),
            status: status.into(),
            filled_qty: filled,
            avg_fill_price: None,
            message: None,
            dry_run: false,
            created_at: String::new(),
            updated_at: String::new(),
        };
        let orders = vec![
            mk("SPY", Side::Buy, "SENT", 1.0, 0.0),
            mk("QQQ", Side::Buy, "PENDING", 0.5, 0.0),
            mk("AAPL", Side::Buy, "FILLED", 1.0, 1.0),
            mk("MSFT", Side::Sell, "SENT", 1.0, 0.0),
        ];
        assert!((pending_buy_commitment(&orders, None) - 150.0).abs() < 1e-9);
        assert!((pending_buy_commitment(&orders, Some("SPY")) - 100.0).abs() < 1e-9);
    }

    #[test]
    fn market_status_handles_holiday_and_dst() {
        // 2026-11-26 추수감사절
        let holiday = Utc.with_ymd_and_hms(2026, 11, 26, 15, 0, 0).unwrap();
        let s = market_status(holiday);
        assert!(!s.is_open);
        assert!(s.holiday.as_deref() == Some("추수감사절"));

        // 2026-07-15 수요일 14:00 UTC = 10:00 EDT → 개장
        let open_day = Utc.with_ymd_and_hms(2026, 7, 15, 14, 0, 0).unwrap();
        let s2 = market_status(open_day);
        assert!(s2.is_open, "state={}", s2.state);
        assert!(s2.dst.contains("EDT"));
        assert!(s2.fractional_window);

        // 같은 시각을 겨울(표준시)로 보면 09:00 EST → 개장 전
        let winter = Utc.with_ymd_and_hms(2026, 1, 14, 14, 0, 0).unwrap();
        let s3 = market_status(winter);
        assert!(!s3.is_open);
        assert!(s3.dst.contains("EST"));
    }

    #[test]
    fn weekend_is_closed() {
        // 2026-11-21 토요일 17:00 UTC
        let sat = Utc.with_ymd_and_hms(2026, 11, 21, 17, 0, 0).unwrap();
        let s = market_status(sat);
        assert!(!s.is_open);
        assert!(s.state.contains("주말"));
    }
}
