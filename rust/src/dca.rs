//! DCA 지표 — "적립 원금"과 "전략이 벌어준 순수익"을 분리한다.
//!
//! 매주 5만 원을 넣으면 총자산은 늘지만 그건 번 돈이 아니다. 입금(외부 현금흐름)을
//! 걷어내고 전략 성과만 남긴다.
//! - 순수익 = 총자산 − 누적 원금
//! - TWR(시간가중): 구간 수익률을 곱으로 연결 — 입금 때문에 늘어난 자산이 성과에 섞이지 않는다
//! - MWR(금액가중, IRR): 입금 시점·금액을 가중한 "내 돈 기준" 수익률

use chrono::NaiveDate;

use crate::model::{Deposit, Snapshot};
use crate::util::{finite, parse_date, safe_num};

/// 그래프 한 점.
#[derive(Clone, Debug, PartialEq)]
pub struct DcaPoint {
    pub date: NaiveDate,
    pub principal_usd: f64,
    pub equity_usd: f64,
}

/// DCA 계산 결과.
#[derive(Clone, Debug, PartialEq)]
pub struct DcaMetrics {
    pub principal_usd: f64,
    pub principal_krw: f64,
    pub equity_usd: f64,
    pub profit_usd: f64,
    pub roi_pct: f64,
    pub twr_pct: f64,
    pub mwr_annual_pct: f64,
    pub weeks: f64,
    pub weekly_target_krw: f64,
    pub points: Vec<DcaPoint>,
    pub note: String,
}

impl DcaMetrics {
    pub fn profit_krw(&self, rate: f64) -> f64 {
        self.profit_usd * safe_num(rate, 1_337.0)
    }

    /// 목표 적립액 대비 실제 입금 비율(0~100%).
    pub fn progress_pct(&self, rate: f64) -> f64 {
        let target_total = self.weeks * self.weekly_target_krw;
        if target_total <= 0.0 {
            return 0.0;
        }
        let paid = self.principal_usd * safe_num(rate, 1_337.0);
        (paid / target_total * 100.0).clamp(0.0, 100.0)
    }
}

/// 입금 목록과 스냅샷으로 DCA 지표를 만든다.
pub fn compute(
    deposits: &[Deposit],
    snapshots: &[Snapshot],
    equity_now: f64,
    rate: f64,
    weekly_krw: f64,
) -> DcaMetrics {
    let rate = safe_num(rate, 1_337.0).max(1.0);
    let weekly_krw = safe_num(weekly_krw, 50_000.0).max(0.0);

    let mut flows: Vec<(NaiveDate, f64)> = deposits
        .iter()
        .filter_map(|d| {
            let date = parse_date(&d.timestamp)?;
            let mut usd = finite(d.amount_usd).unwrap_or(0.0);
            if usd.abs() < 1e-9 {
                let krw = finite(d.amount_krw).unwrap_or(0.0);
                let r = finite(d.exchange_rate).filter(|v| *v > 0.0).unwrap_or(rate);
                usd = krw / r;
            }
            Some((date, usd))
        })
        .filter(|(_, v)| v.abs() > 1e-9)
        .collect();
    flows.sort_by_key(|(d, _)| *d);

    let mut snaps: Vec<&Snapshot> = snapshots.iter().collect();
    snaps.sort_by_key(|s| s.date);

    let mut points: Vec<DcaPoint> = Vec::new();
    let mut cumulative = 0.0;
    let mut idx = 0usize;
    for s in &snaps {
        while idx < flows.len() && flows[idx].0 <= s.date {
            cumulative += flows[idx].1;
            idx += 1;
        }
        points.push(DcaPoint {
            date: s.date,
            principal_usd: cumulative,
            equity_usd: finite(s.total_equity).unwrap_or(0.0),
        });
    }
    while idx < flows.len() {
        cumulative += flows[idx].1;
        idx += 1;
    }
    let principal_usd = cumulative;
    let equity = finite(equity_now).unwrap_or(0.0).max(0.0);
    if let Some(last) = points.last_mut() {
        if last.date == crate::util::today_kst() {
            last.equity_usd = equity;
        } else {
            points.push(DcaPoint { date: crate::util::today_kst(), principal_usd, equity_usd: equity });
        }
    } else {
        points.push(DcaPoint { date: crate::util::today_kst(), principal_usd, equity_usd: equity });
    }

    let profit_usd = equity - principal_usd;
    let roi_pct = if principal_usd.abs() > 1e-9 {
        profit_usd / principal_usd * 100.0
    } else {
        0.0
    };
    let twr_pct = time_weighted_return(&flows, &points);
    let mwr_annual_pct = money_weighted_return(&flows, &points);

    let first_date = flows.first().map(|(d, _)| *d).or_else(|| points.first().map(|p| p.date));
    let weeks = match (first_date, points.last().map(|p| p.date)) {
        (Some(a), Some(b)) => ((b - a).num_days().max(1) as f64 / 7.0).max(1.0),
        _ => 1.0,
    };

    let note = if principal_usd.abs() < 1e-9 {
        "아직 입금 기록이 없습니다 — 원금을 넣으면 전략 순수익이 분리됩니다".to_string()
    } else if points.len() < 3 {
        "스냅샷이 3일 이상 쌓이면 TWR(시간가중) 수익률이 안정적으로 계산됩니다".to_string()
    } else {
        format!(
            "원금 ${:.2} 대비 순수익 ${:.2} ({:+.2}%) · TWR {:+.2}%",
            principal_usd, profit_usd, roi_pct, twr_pct
        )
    };

    DcaMetrics {
        principal_usd,
        principal_krw: principal_usd * rate,
        equity_usd: equity,
        profit_usd,
        roi_pct: safe_num(roi_pct, 0.0),
        twr_pct,
        mwr_annual_pct,
        weeks,
        weekly_target_krw: weekly_krw,
        points,
        note,
    }
}

/// TWR — 입금 구간을 걷어낸 순수 성과(누적 %).
pub fn time_weighted_return(flows: &[(NaiveDate, f64)], points: &[DcaPoint]) -> f64 {
    if points.len() < 2 {
        return 0.0;
    }
    let mut factor = 1.0;
    for w in points.windows(2) {
        let (prev, cur) = (&w[0], &w[1]);
        let base = prev.equity_usd;
        if base <= 1e-6 {
            continue;
        }
        let inflow: f64 = flows
            .iter()
            .filter(|(d, _)| *d > prev.date && *d <= cur.date)
            .map(|(_, v)| *v)
            .sum();
        let r = (cur.equity_usd - inflow) / base - 1.0;
        if r.is_finite() && r > -1.0 {
            factor *= 1.0 + r;
        }
    }
    safe_num((factor - 1.0) * 100.0, 0.0)
}

/// MWR(IRR) — 입금 시점을 가중한 내 돈 기준 연환산 수익률.
pub fn money_weighted_return(flows: &[(NaiveDate, f64)], points: &[DcaPoint]) -> f64 {
    let end = match points.last() {
        Some(p) => p,
        None => return 0.0,
    };
    if flows.is_empty() || end.equity_usd <= 0.0 {
        return 0.0;
    }
    let start = flows.first().map(|(d, _)| *d).unwrap_or(end.date);
    // 첫 입금 시점을 기준(t=0)으로 연 단위 시간을 잰다.
    let years = |d: NaiveDate| ((d - start).num_days().max(0) as f64) / 365.0;
    let end_years = years(end.date).max(1.0 / 365.0);

    let npv = |rate: f64| -> f64 {
        let base = 1.0 + rate;
        let mut total = 0.0;
        for (date, amount) in flows {
            if *amount <= 0.0 {
                continue;
            }
            total -= amount / base.powf(years(*date));
        }
        total + end.equity_usd / base.powf(end_years)
    };

    let mut lo = -0.999_9;
    let mut hi = 20.0;
    let mut f_lo = npv(lo);
    let f_hi = npv(hi);
    if !f_lo.is_finite() || !f_hi.is_finite() || f_lo * f_hi > 0.0 {
        return 0.0;
    }
    for _ in 0..200 {
        let mid = (lo + hi) / 2.0;
        let f_mid = npv(mid);
        if !f_mid.is_finite() {
            break;
        }
        if f_lo * f_mid <= 0.0 {
            hi = mid;
        } else {
            lo = mid;
            f_lo = f_mid;
        }
    }
    let rate = (lo + hi) / 2.0;
    safe_num(rate * 100.0, 0.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::Broker;

    fn dep(date: &str, usd: f64) -> Deposit {
        Deposit {
            id: 0,
            timestamp: format!("{date} 09:00:00"),
            amount_krw: usd * 1_300.0,
            amount_usd: usd,
            exchange_rate: 1_300.0,
            total_deposited_krw: 0.0,
            note: String::new(),
            broker: Broker::Paper,
        }
    }

    fn snap(date: &str, equity: f64) -> Snapshot {
        Snapshot {
            date: NaiveDate::parse_from_str(date, "%Y-%m-%d").unwrap(),
            total_equity: equity,
            cash: equity,
            stock_value: 0.0,
            daily_return_pct: 0.0,
            cumulative_return_pct: 0.0,
            holdings_summary: String::new(),
            notes: String::new(),
            broker: Broker::Paper,
        }
    }

    #[test]
    fn no_deposits_means_no_principal() {
        let m = compute(&[], &[], 500.0, 1_300.0, 50_000.0);
        assert_eq!(m.principal_usd, 0.0);
        assert_eq!(m.profit_usd, 500.0);
        assert!(m.note.contains("입금 기록"));
    }

    #[test]
    fn profit_is_equity_minus_principal() {
        let deposits = vec![dep("2026-11-01", 50.0), dep("2026-11-08", 50.0)];
        let snaps = vec![snap("2026-11-01", 50.0), snap("2026-11-08", 110.0)];
        let m = compute(&deposits, &snaps, 130.0, 1_300.0, 50_000.0);
        assert!((m.principal_usd - 100.0).abs() < 1e-9);
        assert!((m.equity_usd - 130.0).abs() < 1e-9);
        assert!((m.profit_usd - 30.0).abs() < 1e-9);
        assert!((m.roi_pct - 30.0).abs() < 1e-9);
        assert_eq!(m.principal_krw, 130_000.0);
    }

    #[test]
    fn twr_ignores_deposit_jump() {
        // 자산이 입금 때문에만 늘어난 경우 TWR 은 0%
        let deposits = vec![dep("2026-11-01", 100.0), dep("2026-11-08", 100.0)];
        let snaps = vec![
            snap("2026-11-01", 100.0),
            snap("2026-11-08", 200.0),
            snap("2026-11-15", 200.0),
        ];
        let m = compute(&deposits, &snaps, 200.0, 1_300.0, 50_000.0);
        assert!(m.twr_pct.abs() < 1e-6, "twr={}", m.twr_pct);
        assert!((m.profit_usd).abs() < 1e-9);
    }

    #[test]
    fn twr_captures_real_growth() {
        // 입금 없이 100 → 110 → 121 이면 TWR 은 21%
        let snaps = [
            snap("2026-11-01", 100.0),
            snap("2026-11-02", 110.0),
            snap("2026-11-03", 121.0),
        ];
        let twr = time_weighted_return(&[], &[
            DcaPoint { date: NaiveDate::from_ymd_opt(2026, 11, 1).unwrap(), principal_usd: 0.0, equity_usd: 100.0 },
            DcaPoint { date: NaiveDate::from_ymd_opt(2026, 11, 2).unwrap(), principal_usd: 0.0, equity_usd: 110.0 },
            DcaPoint { date: NaiveDate::from_ymd_opt(2026, 11, 3).unwrap(), principal_usd: 0.0, equity_usd: 121.0 },
        ]);
        assert!((twr - 21.0).abs() < 1e-6, "twr={twr}");
        assert_eq!(snaps.len(), 3);
    }

    #[test]
    fn mwr_is_positive_when_gaining() {
        let deposits = vec![dep("2026-01-01", 1_000.0)];
        let snaps = vec![snap("2026-01-01", 1_000.0), snap("2026-12-31", 1_100.0)];
        let m = compute(&deposits, &snaps, 1_100.0, 1_300.0, 50_000.0);
        assert!(m.mwr_annual_pct > 5.0 && m.mwr_annual_pct < 20.0, "mwr={}", m.mwr_annual_pct);
    }

    #[test]
    fn nan_equity_is_treated_as_zero() {
        let mut s = snap("2026-11-01", 100.0);
        s.total_equity = f64::NAN;
        let m = compute(&[], &[s], f64::INFINITY, 1_300.0, 50_000.0);
        assert!(m.equity_usd.is_finite());
        assert!(m.roi_pct.is_finite());
    }

    #[test]
    fn progress_reflects_weeks() {
        let deposits = vec![dep("2026-11-01", 38.46)]; // 약 5만 원
        let snaps = vec![snap("2026-11-01", 38.46), snap("2026-11-22", 40.0)];
        let m = compute(&deposits, &snaps, 40.0, 1_300.0, 50_000.0);
        let p = m.progress_pct(1_300.0);
        assert!(p > 0.0 && p <= 100.0, "progress={p}");
    }
}
