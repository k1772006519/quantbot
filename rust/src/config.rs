//! 설정 — 전략 파라미터(v2.0), 안전 한도(3중 격리), 성향 프리셋 3단계

use serde::{Deserialize, Serialize};

use crate::model::Broker;
use crate::util::finite;

/// 매매 전략 v2.0 파라미터 (IS + 워크포워드 채택값, quant-bot/engine.py 와 동일).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct StrategyParams {
    pub ema_fast: usize,
    pub ema_slow: usize,
    pub sma_confirm: usize,
    pub atr_period: usize,
    pub atr_mult: f64,
    pub regime_trail_mult: f64,
    pub min_hold_days: i64,
    pub risk_per_trade_pct: f64,
    pub heat_pct: f64,
    pub max_positions: usize,
    pub max_alloc_ratio: f64,
    pub fallback_stop_pct: f64,
    pub reentry_cooldown_min: f64,
    pub vix_symbol: String,
    pub vix_hot_level: f64,
    pub vix_throttle: f64,
    pub sector_cap_pct: f64,
    pub sector_max_positions: usize,
    pub corr_threshold: f64,
    pub corr_lookback: usize,
}

impl Default for StrategyParams {
    fn default() -> Self {
        StrategyParams {
            ema_fast: 10,
            ema_slow: 30,
            sma_confirm: 50,
            atr_period: 14,
            atr_mult: 3.0,
            regime_trail_mult: 1.75,
            min_hold_days: 5,
            risk_per_trade_pct: 3.0,
            heat_pct: 5.0,
            max_positions: 4,
            max_alloc_ratio: 0.25,
            fallback_stop_pct: -2.5,
            reentry_cooldown_min: 30.0,
            vix_symbol: "^VIX".to_string(),
            vix_hot_level: 28.0,
            vix_throttle: 0.5,
            sector_cap_pct: 40.0,
            sector_max_positions: 2,
            corr_threshold: 0.85,
            corr_lookback: 60,
        }
    }
}

impl StrategyParams {
    /// 저장된 값이 NaN/∞/비현실적이면 기본값으로 되돌린다(로드 시 방어).
    pub fn sanitized(mut self) -> Self {
        let d = StrategyParams::default();
        if !(2..=200).contains(&self.ema_fast) {
            self.ema_fast = d.ema_fast;
        }
        if !(3..=300).contains(&self.ema_slow) {
            self.ema_slow = d.ema_slow;
        }
        if !(5..=400).contains(&self.sma_confirm) {
            self.sma_confirm = d.sma_confirm;
        }
        if !(2..=100).contains(&self.atr_period) {
            self.atr_period = d.atr_period;
        }
        self.atr_mult = clamp_finite(self.atr_mult, 0.5, 8.0, d.atr_mult);
        self.regime_trail_mult = clamp_finite(self.regime_trail_mult, 0.5, 6.0, d.regime_trail_mult);
        self.min_hold_days = self.min_hold_days.clamp(0, 60);
        self.risk_per_trade_pct = clamp_finite(self.risk_per_trade_pct, 0.1, 20.0, d.risk_per_trade_pct);
        self.heat_pct = clamp_finite(self.heat_pct, 0.5, 50.0, d.heat_pct);
        self.max_positions = self.max_positions.clamp(1, 20);
        self.max_alloc_ratio = clamp_finite(self.max_alloc_ratio, 0.01, 1.0, d.max_alloc_ratio);
        self.fallback_stop_pct = clamp_finite(self.fallback_stop_pct, -50.0, -0.1, d.fallback_stop_pct);
        self.reentry_cooldown_min = clamp_finite(self.reentry_cooldown_min, 0.0, 1440.0, d.reentry_cooldown_min);
        if self.vix_symbol.trim().is_empty() {
            self.vix_symbol = d.vix_symbol;
        }
        self.vix_hot_level = clamp_finite(self.vix_hot_level, 10.0, 80.0, d.vix_hot_level);
        self.vix_throttle = clamp_finite(self.vix_throttle, 0.1, 1.0, d.vix_throttle);
        self.sector_cap_pct = clamp_finite(self.sector_cap_pct, 5.0, 100.0, d.sector_cap_pct);
        self.sector_max_positions = self.sector_max_positions.clamp(1, 10);
        self.corr_threshold = clamp_finite(self.corr_threshold, 0.3, 0.99, d.corr_threshold);
        self.corr_lookback = self.corr_lookback.clamp(20, 250);
        self
    }
}

fn clamp_finite(value: f64, lo: f64, hi: f64, fallback: f64) -> f64 {
    match finite(value) {
        Some(v) => v.clamp(lo, hi),
        None => fallback,
    }
}

/// 3중 안전 격리 한도. 실전(토스) 주문 전에 반드시 통과해야 하는 값들.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SafetyLimits {
    /// 봇이 쓸 수 있는 돈의 원화 상한(기본 5만 원).
    pub bot_budget_krw: f64,
    /// 1회 주문 최대(달러/원화).
    pub max_order_usd: f64,
    pub max_order_krw: f64,
    /// 당일 손실 킬스위치(%).
    pub daily_loss_pct: f64,
    /// 동일 종목 중복 주문 차단(분).
    pub duplicate_minutes: f64,
    /// 시세 신선도 허용(분).
    pub stale_max_age_min: f64,
    /// 시가 갭 추격 금지(%).
    pub max_gap_pct: f64,
    /// RSI 과매수 차단선.
    pub rsi_overbought: f64,
    /// 연속 손실 자동 휴식.
    pub consec_loss_limit: i32,
    /// 실전 잠금 해제(기본 false = 드라이런만).
    pub live_unlock: bool,
    /// 수동 킬스위치.
    pub kill_switch: bool,
    /// 토스 소수점 최소 주문 금액.
    pub min_order_usd: f64,
    /// 소수점 주문 접수 마감(폐장 전 분).
    pub fractional_cutoff_min: f64,
}

impl Default for SafetyLimits {
    fn default() -> Self {
        SafetyLimits {
            bot_budget_krw: 50_000.0,
            max_order_usd: 50.0,
            max_order_krw: 70_000.0,
            daily_loss_pct: 3.0,
            duplicate_minutes: 10.0,
            stale_max_age_min: 30.0,
            max_gap_pct: 4.5,
            rsi_overbought: 75.0,
            consec_loss_limit: 3,
            live_unlock: false,
            kill_switch: false,
            min_order_usd: 1.0,
            fractional_cutoff_min: 60.0,
        }
    }
}

impl SafetyLimits {
    pub fn sanitized(mut self) -> Self {
        let d = SafetyLimits::default();
        self.bot_budget_krw = clamp_finite(self.bot_budget_krw, 10_000.0, 1_000_000_000.0, d.bot_budget_krw);
        self.max_order_usd = clamp_finite(self.max_order_usd, 0.01, 1_000_000.0, d.max_order_usd);
        self.max_order_krw = clamp_finite(self.max_order_krw, 1.0, 2_000_000_000.0, d.max_order_krw);
        self.daily_loss_pct = clamp_finite(self.daily_loss_pct, 0.1, 50.0, d.daily_loss_pct);
        self.duplicate_minutes = clamp_finite(self.duplicate_minutes, 0.0, 1440.0, d.duplicate_minutes);
        self.stale_max_age_min = clamp_finite(self.stale_max_age_min, 1.0, 1440.0, d.stale_max_age_min);
        self.max_gap_pct = clamp_finite(self.max_gap_pct, 0.5, 50.0, d.max_gap_pct);
        self.rsi_overbought = clamp_finite(self.rsi_overbought, 50.0, 100.0, d.rsi_overbought);
        self.consec_loss_limit = self.consec_loss_limit.clamp(1, 20);
        self.min_order_usd = clamp_finite(self.min_order_usd, 0.01, 1_000.0, d.min_order_usd);
        self.fractional_cutoff_min = clamp_finite(self.fractional_cutoff_min, 0.0, 300.0, d.fractional_cutoff_min);
        self
    }

    /// 봇 예산 상한(달러 환산).
    pub fn budget_cap_usd(&self, rate: f64) -> f64 {
        let r = if rate.is_finite() && rate > 0.0 { rate } else { 1337.0 };
        self.bot_budget_krw / r
    }

    /// 수수료까지 고려한 실제 주문 단가(원화 한도 판정용, 여유 0.5%).
    pub fn effective_rate(&self, rate: f64) -> f64 {
        let r = if rate.is_finite() && rate > 0.0 { rate } else { 1337.0 };
        r * 1.005
    }
}

/// 성향 프리셋 3단계 — 같은 전략을 리스크 크기만 바꿔 운용한다.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum RiskProfile {
    Stable,
    #[default]
    Balanced,
    Aggressive,
}

impl RiskProfile {
    pub fn all() -> [RiskProfile; 3] {
        [RiskProfile::Stable, RiskProfile::Balanced, RiskProfile::Aggressive]
    }

    pub fn key(self) -> &'static str {
        match self {
            RiskProfile::Stable => "stable",
            RiskProfile::Balanced => "balanced",
            RiskProfile::Aggressive => "aggressive",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            RiskProfile::Stable => "안정형",
            RiskProfile::Balanced => "균형형",
            RiskProfile::Aggressive => "공격형",
        }
    }

    pub fn description(self) -> &'static str {
        match self {
            RiskProfile::Stable => "종목당 리스크 2.0% · 최대 3종목 · 변동성 큰 종목은 작게 산다",
            RiskProfile::Balanced => "종목당 리스크 3.0% · 최대 4종목 · 기본 v2.0 값",
            RiskProfile::Aggressive => "종목당 리스크 4.0% · 최대 6종목 · 추세를 더 오래 보유",
        }
    }

    pub fn from_key(key: &str) -> RiskProfile {
        match key.trim().to_lowercase().as_str() {
            "stable" | "안정" | "안정형" => RiskProfile::Stable,
            "aggressive" | "공격" | "공격형" => RiskProfile::Aggressive,
            _ => RiskProfile::Balanced,
        }
    }

    /// 프리셋을 전략 파라미터에 적용한다(나머지 값은 v2.0 기본 유지).
    pub fn apply(self, base: &StrategyParams) -> StrategyParams {
        let mut p = base.clone();
        match self {
            RiskProfile::Stable => {
                p.risk_per_trade_pct = 2.0;
                p.heat_pct = 3.5;
                p.max_positions = 3;
                p.max_alloc_ratio = 0.20;
                p.atr_mult = 2.5;
                p.min_hold_days = 5;
            }
            RiskProfile::Balanced => {
                p.risk_per_trade_pct = 3.0;
                p.heat_pct = 5.0;
                p.max_positions = 4;
                p.max_alloc_ratio = 0.25;
                p.atr_mult = 3.0;
                p.min_hold_days = 5;
            }
            RiskProfile::Aggressive => {
                p.risk_per_trade_pct = 4.0;
                p.heat_pct = 7.0;
                p.max_positions = 6;
                p.max_alloc_ratio = 0.30;
                p.atr_mult = 3.2;
                p.min_hold_days = 7;
            }
        }
        p
    }
}

/// AI 판단 제공자.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub enum AiProvider {
    /// 규칙 기반(외부 호출 없음) — 기본값.
    None,
    /// 로컬 Ollama.
    Ollama { url: String, model: String },
    /// OpenAI 호환 클라우드 API.
    Cloud { url: String, model: String },
}

impl AiProvider {
    pub fn label(&self) -> String {
        match self {
            AiProvider::None => "규칙 기반(기본)".to_string(),
            AiProvider::Ollama { model, .. } => format!("로컬 Ollama · {model}"),
            AiProvider::Cloud { model, .. } => format!("클라우드 AI · {model}"),
        }
    }

    pub fn is_enabled(&self) -> bool {
        !matches!(self, AiProvider::None)
    }
}

/// 브로커 접속 설정(토스증권 Open API).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize, Default)]
pub struct TossConfig {
    pub base_url: String,
    pub client_id: String,
    pub client_secret: String,
    pub account_seq: String,
}

impl TossConfig {
    pub fn base_url_or_default(&self) -> String {
        if self.base_url.trim().is_empty() {
            "https://openapi.tossinvest.com".to_string()
        } else {
            self.base_url.trim().trim_end_matches('/').to_string()
        }
    }

    pub fn is_configured(&self) -> bool {
        !self.client_id.trim().is_empty() && !self.client_secret.trim().is_empty()
    }
}

/// 앱 전체 설정(DB settings 테이블에 JSON 으로 저장).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AppConfig {
    pub mode: Broker,
    pub params: StrategyParams,
    pub limits: SafetyLimits,
    pub profile: RiskProfile,
    pub universe: Vec<String>,
    pub ai: AiProvider,
    pub ollama_url: String,
    pub cloud_url: String,
    pub theme_dark: bool,
    pub cycle_seconds: u64,
    pub dca_weekly_krw: f64,
    pub usd_krw_rate: f64,
    pub toss: TossConfig,
    pub initial_capital_usd: f64,
}

impl Default for AppConfig {
    fn default() -> Self {
        AppConfig {
            mode: Broker::Paper,
            params: StrategyParams::default(),
            limits: SafetyLimits::default(),
            profile: RiskProfile::Balanced,
            universe: default_universe(),
            ai: AiProvider::None,
            ollama_url: "http://127.0.0.1:11434".to_string(),
            cloud_url: "https://api.openai.com/v1/chat/completions".to_string(),
            theme_dark: true,
            cycle_seconds: 300,
            dca_weekly_krw: 50_000.0,
            usd_krw_rate: 1_337.0,
            toss: TossConfig::default(),
            initial_capital_usd: 1_000.0,
        }
    }
}

pub fn default_universe() -> Vec<String> {
    ["SPY", "QQQ", "SCHD", "SOXX", "AAPL", "NVDA", "MSFT"]
        .iter()
        .map(|s| s.to_string())
        .collect()
}

/// 종목 → 상관군(같은 그룹에 몰리지 않게 제한).
pub fn correlation_group(symbol: &str) -> &'static str {
    match symbol.trim().to_uppercase().as_str() {
        "SPY" | "VOO" | "IVV" | "DIA" => "미국 대형지수",
        "QQQ" | "QQQM" | "TQQQ" | "SOXX" | "SMH" | "NVDA" | "AMD" | "AVGO" | "MU" => "기술·반도체",
        "AAPL" | "MSFT" | "GOOGL" | "GOOG" | "AMZN" | "META" | "TSLA" => "빅테크",
        "SCHD" | "VYM" | "HDV" => "배당주",
        "TLT" | "IEF" | "SHY" | "BND" => "채권",
        "GLD" | "IAU" => "금",
        "XLE" | "XOM" | "CVX" => "에너지",
        "JPM" | "BAC" | "GS" | "MS" => "금융",
        "XLV" | "JNJ" | "PFE" | "UNH" => "헬스케어",
        _ => "기타",
    }
}

impl AppConfig {
    pub fn sanitized(mut self) -> Self {
        self.usd_krw_rate = clamp_finite(self.usd_krw_rate, 500.0, 3_000.0, 1_337.0);
        self.dca_weekly_krw = clamp_finite(self.dca_weekly_krw, 0.0, 10_000_000.0, 50_000.0);
        self.cycle_seconds = self.cycle_seconds.clamp(30, 3_600);
        self.initial_capital_usd = clamp_finite(self.initial_capital_usd, 1.0, 10_000_000.0, 1_000.0);
        self.params = self.params.clone().sanitized();
        self.limits = self.limits.clone().sanitized();
        let mut seen = Vec::new();
        for s in self.universe.drain(..) {
            let t = s.trim().to_uppercase();
            if !t.is_empty() && t.len() <= 8 && !seen.contains(&t) && seen.len() < 20 {
                seen.push(t);
            }
        }
        self.universe = if seen.is_empty() { default_universe() } else { seen };
        self
    }

    pub fn active_broker(&self) -> Broker {
        self.mode
    }

    /// 실전 주문이 실제로 전송될 수 있는 상태인지(잠금 해제 + 킬스위치 OFF).
    pub fn live_trading_enabled(&self) -> bool {
        self.mode == Broker::Toss && self.limits.live_unlock && !self.limits.kill_switch
    }

    /// 저장된 파라미터가 선택한 성향 프리셋과 다르면(사용자가 직접 만진 경우) 다른 항목 이름.
    /// 빈 목록이면 프리셋 그대로다. 화면에서 "프리셋과 다름" 안내에 쓴다.
    pub fn profile_drift(&self) -> Vec<&'static str> {
        let base = self.profile.apply(&StrategyParams::default());
        let mut drift = Vec::new();
        let pairs: [(&'static str, f64, f64); 5] = [
            ("종목당 리스크", self.params.risk_per_trade_pct, base.risk_per_trade_pct),
            ("ATR 배수", self.params.atr_mult, base.atr_mult),
            ("최소 보유일", self.params.min_hold_days as f64, base.min_hold_days as f64),
            ("heat 상한", self.params.heat_pct, base.heat_pct),
            ("최대 종목", self.params.max_positions as f64, base.max_positions as f64),
        ];
        for (name, now, base_v) in pairs {
            if !now.is_finite() || (now - base_v).abs() > 1e-9 {
                drift.push(name);
            }
        }
        drift
    }

    pub fn budget_cap_usd(&self) -> f64 {
        self.limits.budget_cap_usd(self.usd_krw_rate)
    }
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;

    #[test]
    fn default_limits_are_the_agreed_ones() {
        let l = SafetyLimits::default();
        assert_eq!(l.bot_budget_krw, 50_000.0);
        assert_eq!(l.max_order_usd, 50.0);
        assert!(!l.live_unlock, "실전 잠금은 기본 OFF(드라이런)");
        assert!(!l.kill_switch);
    }

    #[test]
    fn budget_cap_converts_krw_to_usd() {
        let l = SafetyLimits::default();
        let cap = l.budget_cap_usd(1_000.0);
        assert!((cap - 50.0).abs() < 1e-9, "50,000원 / 1,000 = $50");
    }

    #[test]
    fn sanitize_rejects_nan_inputs() {
        let mut p = StrategyParams::default();
        p.atr_mult = f64::NAN;
        p.risk_per_trade_pct = f64::INFINITY;
        let p = p.sanitized();
        assert_eq!(p.atr_mult, 3.0);
        assert_eq!(p.risk_per_trade_pct, 3.0);
    }

    #[test]
    fn profiles_scale_risk_up_and_down() {
        let base = StrategyParams::default();
        let stable = RiskProfile::Stable.apply(&base);
        let aggressive = RiskProfile::Aggressive.apply(&base);
        assert!(stable.risk_per_trade_pct < base.risk_per_trade_pct);
        assert!(aggressive.risk_per_trade_pct > base.risk_per_trade_pct);
        assert!(stable.max_positions < aggressive.max_positions);
    }

    #[test]
    fn live_trading_requires_unlock() {
        let mut cfg = AppConfig::default();
        cfg.mode = Broker::Toss;
        assert!(!cfg.live_trading_enabled());
        cfg.limits.live_unlock = true;
        assert!(cfg.live_trading_enabled());
        cfg.limits.kill_switch = true;
        assert!(!cfg.live_trading_enabled());
    }

    #[test]
    fn profile_drift_detects_manual_edits() {
        let mut cfg = AppConfig::default();
        assert!(cfg.profile_drift().is_empty(), "{:?}", cfg.profile_drift());
        cfg.params.atr_mult = 2.5;
        let drift = cfg.profile_drift();
        assert!(drift.contains(&"ATR 배수"));
        cfg.params.atr_mult = f64::NAN;
        assert!(cfg.profile_drift().contains(&"ATR 배수"));
        let mut aggressive = AppConfig::default();
        aggressive.profile = RiskProfile::Aggressive;
        aggressive.params = aggressive.profile.apply(&StrategyParams::default());
        assert!(aggressive.profile_drift().is_empty());
    }

    #[test]
    fn universe_is_cleaned() {
        let mut cfg = AppConfig::default();
        cfg.universe = vec![" spy ".into(), "SPY".into(), "".into(), "TOOLONGTICKER".into()];
        let cfg = cfg.sanitized();
        assert_eq!(cfg.universe, vec!["SPY".to_string()]);
    }
}
