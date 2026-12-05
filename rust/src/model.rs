//! 도메인 모델 — DB 스키마(quant-bot/database.py)와 1:1로 맞춘 구조체

use chrono::{DateTime, NaiveDate, Utc};
use serde::{Deserialize, Serialize};

pub const EPS: f64 = 1e-9;

/// 브로커 구분. PAPER = 모의투자 원장, TOSS = 실전 계좌.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Broker {
    #[default]
    Paper,
    Toss,
}

impl Broker {
    pub fn as_str(self) -> &'static str {
        match self {
            Broker::Paper => "PAPER",
            Broker::Toss => "TOSS",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Broker::Paper => "모의투자",
            Broker::Toss => "토스증권",
        }
    }

    pub fn is_external(self) -> bool {
        matches!(self, Broker::Toss)
    }

    #[allow(clippy::should_implement_trait)]
    pub fn from_str(value: &str) -> Option<Broker> {
        match value.trim().to_uppercase().as_str() {
            "PAPER" | "모의" | "모의투자" => Some(Broker::Paper),
            "TOSS" | "토스" | "토스증권" => Some(Broker::Toss),
            _ => None,
        }
    }
}

/// 매매 방향.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Side {
    Buy,
    Sell,
}

impl Side {
    pub fn as_str(self) -> &'static str {
        match self {
            Side::Buy => "BUY",
            Side::Sell => "SELL",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Side::Buy => "매수",
            Side::Sell => "매도",
        }
    }
}

/// 포지션의 출처. 봇이 산 물량(BOT)만 매도할 수 있다.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PositionSource {
    Bot,
    Manual,
}

impl PositionSource {
    pub fn as_str(self) -> &'static str {
        match self {
            PositionSource::Bot => "BOT",
            PositionSource::Manual => "MANUAL",
        }
    }

    #[allow(clippy::should_implement_trait)]
    pub fn from_str(value: &str) -> PositionSource {
        if value.eq_ignore_ascii_case("BOT") {
            PositionSource::Bot
        } else {
            PositionSource::Manual
        }
    }
}

/// 실시간 시세 한 건.
#[derive(Clone, Debug, PartialEq)]
pub struct Quote {
    pub symbol: String,
    pub price: f64,
    pub prev_close: f64,
    pub as_of: DateTime<Utc>,
    pub source: String,
}

impl Quote {
    pub fn gap_pct(&self) -> Option<f64> {
        if self.prev_close > 0.0 && self.price > 0.0 && self.price.is_finite() {
            Some((self.price / self.prev_close - 1.0) * 100.0)
        } else {
            None
        }
    }

    pub fn age_minutes(&self, now: DateTime<Utc>) -> f64 {
        (now - self.as_of).num_seconds().max(0) as f64 / 60.0
    }
}

/// 일봉.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Bar {
    pub date: NaiveDate,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
}

/// 보유 포지션(봇 원장).
#[derive(Clone, Debug, PartialEq)]
pub struct Position {
    pub ticker: String,
    pub broker: Broker,
    pub source: PositionSource,
    pub shares: f64,
    pub avg_price: f64,
    pub current_price: f64,
    pub unrealized_pnl: f64,
    pub peak_price: f64,
    pub stop_price: f64,
    pub updated_at: String,
    /// 봇이 산 날짜(최소 보유일 계산용).
    pub opened_at: String,
}

impl Position {
    pub fn market_value(&self) -> f64 {
        self.shares * self.current_price
    }

    pub fn pnl_pct(&self) -> f64 {
        if self.avg_price > 0.0 {
            (self.current_price / self.avg_price - 1.0) * 100.0
        } else {
            0.0
        }
    }

    pub fn cost_usd(&self) -> f64 {
        self.shares * self.avg_price
    }
}

/// 체결 이력 한 건.
#[derive(Clone, Debug, PartialEq)]
pub struct Trade {
    pub id: i64,
    pub timestamp: String,
    pub ticker: String,
    pub action: Side,
    pub price: f64,
    pub qty: f64,
    pub fee: f64,
    pub pnl: f64,
    pub reason: String,
    pub market_condition: Option<String>,
    pub broker: Broker,
    pub source: PositionSource,
    pub order_id: Option<String>,
    pub status: String,
    pub amount_usd: f64,
}

impl Trade {
    pub fn amount(&self) -> f64 {
        if self.amount_usd > 0.0 {
            self.amount_usd
        } else {
            self.price * self.qty
        }
    }
}

/// 일일 자산 스냅샷.
#[derive(Clone, Debug, PartialEq)]
pub struct Snapshot {
    pub date: NaiveDate,
    pub total_equity: f64,
    pub cash: f64,
    pub stock_value: f64,
    pub daily_return_pct: f64,
    pub cumulative_return_pct: f64,
    pub holdings_summary: String,
    pub notes: String,
    pub broker: Broker,
}

/// 브로커별 봇 전용 원장(실계좌 자금과 분리).
#[derive(Clone, Debug, PartialEq)]
pub struct Ledger {
    pub broker: Broker,
    pub cash_usd: f64,
    pub initial_capital_usd: f64,
    pub budget_cap_usd: f64,
    pub day_start_equity_usd: f64,
    pub day_start_date: Option<NaiveDate>,
    pub updated_at: String,
}

impl Ledger {
    pub fn new_paper(initial_usd: f64) -> Ledger {
        Ledger {
            broker: Broker::Paper,
            cash_usd: initial_usd,
            initial_capital_usd: initial_usd,
            budget_cap_usd: initial_usd,
            day_start_equity_usd: initial_usd,
            day_start_date: None,
            updated_at: crate::util::ts_now(),
        }
    }

    pub fn new_toss(cap_usd: f64) -> Ledger {
        Ledger {
            broker: Broker::Toss,
            cash_usd: 0.0,
            initial_capital_usd: 0.0,
            budget_cap_usd: cap_usd,
            day_start_equity_usd: 0.0,
            day_start_date: None,
            updated_at: crate::util::ts_now(),
        }
    }
}

/// 입금/출금(DCA) 기록.
#[derive(Clone, Debug, PartialEq)]
pub struct Deposit {
    pub id: i64,
    pub timestamp: String,
    pub amount_krw: f64,
    pub amount_usd: f64,
    pub exchange_rate: f64,
    pub total_deposited_krw: f64,
    pub note: String,
    pub broker: Broker,
}

/// 주문 기록(실전 접수/체결 추적).
#[derive(Clone, Debug, PartialEq)]
pub struct OrderRecord {
    pub id: i64,
    pub broker: Broker,
    pub client_order_id: Option<String>,
    pub order_id: Option<String>,
    pub symbol: String,
    pub side: Side,
    pub qty: f64,
    pub price: Option<f64>,
    pub order_type: String,
    pub status: String,
    pub filled_qty: f64,
    pub avg_fill_price: Option<f64>,
    pub message: Option<String>,
    pub dry_run: bool,
    pub created_at: String,
    pub updated_at: String,
}

/// 안전장치 차단/해제 이력.
#[derive(Clone, Debug, PartialEq)]
pub struct SafetyEvent {
    pub id: i64,
    pub created_at: String,
    pub broker: Broker,
    pub level: String,
    pub rule: String,
    pub detail: String,
}

/// 의사결정 로그 — "왜 안 샀는지"까지 남긴다.
#[derive(Clone, Debug, PartialEq)]
pub struct DecisionLog {
    pub id: i64,
    pub created_at: String,
    pub broker: Broker,
    pub symbol: String,
    pub action: String,
    pub decision: String,
    pub reason: String,
    pub price: Option<f64>,
    pub ema_fast: Option<f64>,
    pub ema_slow: Option<f64>,
    pub rsi14: Option<f64>,
    pub gap_pct: Option<f64>,
    pub trend: String,
    pub quote_time: Option<String>,
    pub data_age_min: Option<f64>,
    pub extra_json: Option<String>,
}

/// 봇 위험 상태 — 연속 손실/당일 매수 일시정지.
#[derive(Clone, Debug, PartialEq)]
pub struct RiskState {
    pub broker: Broker,
    pub consecutive_losses: i32,
    pub last_reset_date: Option<NaiveDate>,
    pub paused: bool,
    pub pause_reason: String,
    pub updated_at: String,
}

impl RiskState {
    pub fn fresh(broker: Broker) -> RiskState {
        RiskState {
            broker,
            consecutive_losses: 0,
            last_reset_date: None,
            paused: false,
            pause_reason: String::new(),
            updated_at: crate::util::ts_now(),
        }
    }
}

/// 계좌(증권사) 보유현황 — 읽기 전용 사본.
#[derive(Clone, Debug, PartialEq)]
pub struct BrokerHolding {
    pub broker: Broker,
    pub symbol: String,
    pub name: String,
    pub qty: f64,
    pub avg_price: Option<f64>,
    pub last_price: Option<f64>,
    pub market_value: Option<f64>,
    pub currency: String,
    pub updated_at: String,
}

/// AI 한 줄 판단.
#[derive(Clone, Debug, PartialEq)]
pub struct AiView {
    pub symbol: String,
    pub text: String,
    pub source: String,
    pub created_at: String,
}

/// 봇 상태(UI 표시용).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BotStatus {
    Stopped,
    Running,
    Error,
}

impl BotStatus {
    pub fn label(self) -> &'static str {
        match self {
            BotStatus::Stopped => "정지",
            BotStatus::Running => "가동 중",
            BotStatus::Error => "오류",
        }
    }
}

/// 한 사이클 결과 요약.
#[derive(Clone, Debug, Default)]
pub struct CycleReport {
    pub started_at: String,
    pub finished_at: String,
    pub orders: usize,
    pub buys: usize,
    pub sells: usize,
    pub blocked: usize,
    pub notes: Vec<String>,
    pub error: Option<String>,
}

impl CycleReport {
    pub fn summary(&self) -> String {
        if let Some(err) = &self.error {
            return format!("사이클 오류: {err}");
        }
        if self.notes.is_empty() {
            format!("사이클 완료 — 매수 {} / 매도 {} / 차단 {}", self.buys, self.sells, self.blocked)
        } else {
            self.notes.join(" · ")
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pos(avg: f64, cur: f64, shares: f64) -> Position {
        Position {
            ticker: "AAPL".into(),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            shares,
            avg_price: avg,
            current_price: cur,
            unrealized_pnl: 0.0,
            peak_price: cur.max(avg),
            stop_price: 0.0,
            updated_at: crate::util::ts_now(),
            opened_at: crate::util::ts_now(),
        }
    }

    #[test]
    fn broker_labels_and_parse() {
        assert_eq!(Broker::from_str("toss"), Some(Broker::Toss));
        assert_eq!(Broker::from_str("PAPER"), Some(Broker::Paper));
        assert_eq!(Broker::from_str("KIS"), None);
        assert!(Broker::Toss.is_external());
        assert!(!Broker::Paper.is_external());
    }

    #[test]
    fn position_pnl_and_value() {
        let p = pos(100.0, 110.0, 2.0);
        assert!((p.pnl_pct() - 10.0).abs() < 1e-9);
        assert!((p.market_value() - 220.0).abs() < 1e-9);
        assert!((p.cost_usd() - 200.0).abs() < 1e-9);
    }

    #[test]
    fn gap_pct_guards_bad_prev_close() {
        let q = Quote {
            symbol: "SPY".into(),
            price: 105.0,
            prev_close: 0.0,
            as_of: Utc::now(),
            source: "test".into(),
        };
        assert!(q.gap_pct().is_none());
    }
}
