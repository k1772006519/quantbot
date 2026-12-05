//! 백테스트 — 같은 v2.0 규칙(추세 진입 + ATR 샹들리에 스탑 + 최소 보유일)을
//! 과거 일봉에 그대로 적용해 "이 전략이 그동안 어땠는지"를 보여준다.

use crate::config::StrategyParams;
use crate::model::Bar;
use crate::strategy::{chandelier_stop, compute_indicators, trail_mult, trend_of, Trend};
use crate::util::{fmt_pct, fmt_usd, safe_num};

/// 백테스트 체결 한 건.
#[derive(Clone, Debug, PartialEq)]
pub struct BacktestTrade {
    pub entry_date: String,
    pub exit_date: String,
    pub entry_price: f64,
    pub exit_price: f64,
    pub pnl_pct: f64,
    pub reason: String,
    pub hold_days: i64,
}

/// 백테스트 결과.
#[derive(Clone, Debug, PartialEq)]
pub struct BacktestResult {
    pub symbol: String,
    pub days: usize,
    pub start_equity: f64,
    pub end_equity: f64,
    pub total_return_pct: f64,
    pub buy_hold_pct: f64,
    pub max_drawdown_pct: f64,
    pub win_rate_pct: f64,
    pub trades: Vec<BacktestTrade>,
    pub equity_curve: Vec<(String, f64)>,
    pub note: String,
}

impl BacktestResult {
    pub fn summary(&self) -> String {
        format!(
            "{} · {}일 · 전략 {} vs 단순보유 {} · 최대낙폭 {:.1}% · {}번 매매(승률 {:.0}%)",
            self.symbol,
            self.days,
            fmt_pct(self.total_return_pct),
            fmt_pct(self.buy_hold_pct),
            self.max_drawdown_pct,
            self.trades.len(),
            self.win_rate_pct
        )
    }
}

/// 일봉으로 백테스트 실행(현금 100% 비중, 수수료 0.05%).
pub fn run(symbol: &str, bars: &[Bar], params: &StrategyParams, start_equity: f64) -> BacktestResult {
    let start_equity = if start_equity.is_finite() && start_equity > 0.0 { start_equity } else { 1_000.0 };
    let min_needed = params.sma_confirm.max(params.ema_slow) + params.atr_period + 2;
    if bars.len() < min_needed {
        return BacktestResult {
            symbol: symbol.to_string(),
            days: bars.len(),
            start_equity,
            end_equity: start_equity,
            total_return_pct: 0.0,
            buy_hold_pct: 0.0,
            max_drawdown_pct: 0.0,
            win_rate_pct: 0.0,
            trades: Vec::new(),
            equity_curve: Vec::new(),
            note: format!("봉이 부족합니다(최소 {min_needed}일 필요)"),
        };
    }

    let fee_rate = 0.0005;
    let mut equity = start_equity;
    let mut peak_equity = start_equity;
    let mut max_dd: f64 = 0.0;
    let mut trades: Vec<BacktestTrade> = Vec::new();
    let mut equity_curve: Vec<(String, f64)> = Vec::new();

    struct Open {
        entry_idx: usize,
        entry_price: f64,
        shares: f64,
        peak: f64,
        stop: f64,
    }
    let mut open: Option<Open> = None;

    for i in min_needed..bars.len() {
        let window = &bars[..=i];
        let price = bars[i].close;
        let ind = match compute_indicators(window, params) {
            Some(v) => v,
            None => continue,
        };

        if let Some(pos) = open.as_mut() {
            pos.peak = pos.peak.max(price);
            if let Some(atr) = ind.atr {
                let bear = trend_of(price, &ind) == Trend::Bear;
                let candidate = chandelier_stop(pos.entry_price, pos.peak, atr, trail_mult(params, bear));
                if candidate > pos.stop {
                    pos.stop = candidate;
                }
            }
            let hold_days = (bars[i].date - bars[pos.entry_idx].date).num_days();
            let min_hold_ok = hold_days >= params.min_hold_days;
            let stop_hit = min_hold_ok && pos.stop > 0.0 && price <= pos.stop;
            let trend_break = min_hold_ok
                && ind.ema_fast < ind.ema_slow
                && price < pos.entry_price;
            let fallback_stop = min_hold_ok
                && pos.stop <= 0.0
                && (price / pos.entry_price - 1.0) * 100.0 <= params.fallback_stop_pct;
            if stop_hit || trend_break || fallback_stop {
                let proceeds = pos.shares * price * (1.0 - fee_rate);
                equity += proceeds;
                let pnl_pct = (price / pos.entry_price - 1.0) * 100.0 - fee_rate * 100.0;
                let reason = if stop_hit {
                    "ATR 스탑"
                } else if fallback_stop {
                    "비상 손절"
                } else {
                    "추세 이탈"
                };
                trades.push(BacktestTrade {
                    entry_date: bars[pos.entry_idx].date.to_string(),
                    exit_date: bars[i].date.to_string(),
                    entry_price: pos.entry_price,
                    exit_price: price,
                    pnl_pct,
                    reason: reason.to_string(),
                    hold_days,
                });
                open = None;
            }
        }

        if open.is_none() {
            let trend = trend_of(price, &ind);
            let gap_ok = true; // 일봉 백테스트에서는 갭 가드를 적용하지 않는다(문서화된 한계)
            if trend == Trend::Bull && gap_ok {
                let alloc = equity * params.max_alloc_ratio;
                let shares = (alloc / price).max(0.0);
                if shares > 0.0 {
                    let cost = shares * price * (1.0 + fee_rate);
                    if cost <= equity + 1e-9 {
                        equity -= cost;
                        let stop = ind
                            .atr
                            .map(|atr| chandelier_stop(price, price, atr, trail_mult(params, false)))
                            .unwrap_or(0.0);
                        open = Some(Open {
                            entry_idx: i,
                            entry_price: price,
                            shares,
                            peak: price,
                            stop,
                        });
                    }
                }
            }
        }

        let mark = equity
            + open
                .as_ref()
                .map(|p| p.shares * bars[i].close)
                .unwrap_or(0.0);
        peak_equity = peak_equity.max(mark);
        if peak_equity > 0.0 {
            let dd = (mark / peak_equity - 1.0) * 100.0;
            max_dd = max_dd.min(dd);
        }
        equity_curve.push((bars[i].date.to_string(), mark));
    }

    let final_equity = equity_curve.last().map(|(_, v)| *v).unwrap_or(start_equity);
    let total_return_pct = safe_num((final_equity / start_equity - 1.0) * 100.0, 0.0);
    let buy_hold_pct = safe_num(
        (bars[bars.len() - 1].close / bars[min_needed - 1].close - 1.0) * 100.0,
        0.0,
    );
    let wins = trades.iter().filter(|t| t.pnl_pct > 0.0).count();
    let win_rate = if trades.is_empty() { 0.0 } else { wins as f64 / trades.len() as f64 * 100.0 };

    let note = if trades.is_empty() {
        "이 기간에는 매수 신호가 없었습니다(추세 조건 미충족).".to_string()
    } else {
        format!(
            "{} 기간 · 전략 {} / 단순보유 {} · 최대낙폭 {:.1}%",
            symbol,
            fmt_pct(total_return_pct),
            fmt_pct(buy_hold_pct),
            max_dd
        )
    };

    BacktestResult {
        symbol: symbol.to_string(),
        days: bars.len(),
        start_equity,
        end_equity: safe_num(final_equity, start_equity),
        total_return_pct,
        buy_hold_pct,
        max_drawdown_pct: safe_num(max_dd, 0.0),
        win_rate_pct: safe_num(win_rate, 0.0),
        trades,
        equity_curve,
        note,
    }
}

/// 표시용 짧은 요약(자산 금액 포함).
pub fn summary_line(r: &BacktestResult) -> String {
    format!(
        "{} → {} ({})",
        fmt_usd(r.start_equity),
        fmt_usd(r.end_equity),
        fmt_pct(r.total_return_pct)
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Duration, NaiveDate};

    fn series(prices: &[f64]) -> Vec<Bar> {
        prices
            .iter()
            .enumerate()
            .map(|(i, p)| Bar {
                date: NaiveDate::from_ymd_opt(2026, 1, 1).unwrap() + Duration::days(i as i64),
                open: *p,
                high: p * 1.01,
                low: p * 0.99,
                close: *p,
                volume: 1_000.0,
            })
            .collect()
    }

    #[test]
    fn uptrend_generates_a_trade() {
        let mut prices: Vec<f64> = (0..80).map(|i| 100.0 + i as f64 * 0.6).collect();
        prices.extend((0..20).map(|i| 148.0 - i as f64 * 1.5));
        let bars = series(&prices);
        let r = run("TEST", &bars, &StrategyParams::default(), 1_000.0);
        assert!(r.days == prices.len());
        assert!(!r.trades.is_empty(), "상승 추세에서 최소 1회 매매가 있어야 한다: {}", r.note);
        assert!(r.trades.iter().all(|t| t.exit_date >= t.entry_date));
    }

    #[test]
    fn downtrend_never_buys() {
        let prices: Vec<f64> = (0..120).map(|i| 300.0 - i as f64 * 1.5).collect();
        let r = run("DOWN", &series(&prices), &StrategyParams::default(), 1_000.0);
        assert!(r.trades.is_empty(), "하락 추세에서는 매수 신호가 없어야 한다");
        assert!((r.total_return_pct).abs() < 1e-9);
    }

    #[test]
    fn short_history_is_reported_not_panicking() {
        let r = run("SHORT", &series(&[100.0; 10]), &StrategyParams::default(), 1_000.0);
        assert!(r.note.contains("봉이 부족"));
        assert!(r.equity_curve.is_empty());
    }

    #[test]
    fn max_drawdown_is_not_positive() {
        let mut prices: Vec<f64> = (0..60).map(|i| 100.0 + i as f64).collect();
        prices.extend((0..60).map(|i| 160.0 - i as f64 * 2.0));
        let r = run("DD", &series(&prices), &StrategyParams::default(), 1_000.0);
        assert!(r.max_drawdown_pct <= 0.0);
        assert!(r.win_rate_pct >= 0.0 && r.win_rate_pct <= 100.0);
    }

    #[test]
    fn summary_contains_money_and_percent() {
        let mut prices: Vec<f64> = (0..100).map(|i| 100.0 + i as f64 * 0.5).collect();
        prices.extend((0..10).map(|_| 150.0));
        let r = run("SUM", &series(&prices), &StrategyParams::default(), 1_000.0);
        let line = summary_line(&r);
        assert!(line.contains('$'));
        assert!(line.contains('%'));
    }
}
