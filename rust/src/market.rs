//! 시세·환율 — Yahoo Finance (v8 chart API)
//!
//! 환율 조회가 실패하면 **이전 정상값을 유지하고 `stale` 로 표시**한다(0/NaN 으로 덮지 않는다).

use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use chrono::{DateTime, TimeZone, Utc};
use serde_json::Value;

use crate::model::{Bar, Quote};
use crate::util::{finite, valid_price};

pub const CHART_BASE: &str = "https://query1.finance.yahoo.com/v8/finance/chart";
pub const USDKRW_SYMBOL: &str = "KRW=X";
pub const VIX_SYMBOL: &str = "^VIX";
pub const SPY_SYMBOL: &str = "SPY";

/// USD/KRW 로 인정할 수 있는 범위 — 파이썬 v2.4 의 700~3,000 보다 조금 넓게 잡았다.
/// 이 밖의 값(1e6, 3.5 등)은 환율 서버 오류·다른 통화 응답으로 보고 버린다.
pub const FX_MIN: f64 = 500.0;
pub const FX_MAX: f64 = 3_000.0;

pub fn plausible_rate(rate: f64) -> bool {
    rate.is_finite() && (FX_MIN..=FX_MAX).contains(&rate)
}

/// 환율 캐시 — 실패 시 이전 값 유지 + stale 표시.
#[derive(Clone, Debug, Default)]
pub struct FxRate {
    pub rate: f64,
    pub as_of: Option<DateTime<Utc>>,
    pub stale: bool,
    pub source: String,
    pub error: Option<String>,
}

impl FxRate {
    pub fn fallback(rate: f64, reason: impl Into<String>) -> FxRate {
        FxRate {
            rate,
            as_of: None,
            stale: true,
            source: "기본값".to_string(),
            error: Some(reason.into()),
        }
    }

    /// 환율 신선도(분). 아직 조회 전이면 None.
    pub fn age_minutes(&self) -> Option<f64> {
        self.as_of
            .map(|t| (Utc::now() - t).num_seconds().max(0) as f64 / 60.0)
    }

    pub fn label(&self) -> String {
        if self.stale {
            format!("{:.2}원 (지연·이전값)", self.rate)
        } else {
            format!("{:.2}원", self.rate)
        }
    }

    /// 새 조회 결과를 반영한다 — 실패하면 기존 rate 를 그대로 두고 stale 만 켠다.
    pub fn update(&mut self, result: Result<f64>) {
        match result {
            Ok(v) => match finite(v).filter(|v| plausible_rate(*v)) {
                Some(v) => {
                    self.rate = v;
                    self.as_of = Some(Utc::now());
                    self.stale = false;
                    self.error = None;
                    self.source = "Yahoo".to_string();
                }
                None => {
                    // 비정상 값(NaN/∞/0)은 반영하지 않고 이전 정상값을 유지한다.
                    self.stale = true;
                    self.error = Some(format!("환율 값이 비정상입니다({v})"));
                }
            },
            Err(e) => {
                self.stale = true;
                self.error = Some(e.to_string());
            }
        }
    }
}

/// Yahoo 시세 클라이언트.
#[derive(Clone)]
pub struct MarketClient {
    http: reqwest::Client,
    base: String,
}

impl MarketClient {
    pub fn new() -> Result<MarketClient> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(15))
            .user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) QuantBotRust/3.0")
            .build()
            .context("HTTP 클라이언트 생성 실패")?;
        Ok(MarketClient { http, base: CHART_BASE.to_string() })
    }

    pub fn with_base(base: &str) -> Result<MarketClient> {
        let mut c = MarketClient::new()?;
        c.base = base.trim_end_matches('/').to_string();
        Ok(c)
    }

    fn url(&self, symbol: &str, range: &str, interval: &str) -> String {
        let encoded = symbol.replace('^', "%5E").replace('=', "%3D");
        format!("{}/{}?range={}&interval={}", self.base, encoded, range, interval)
    }

    async fn fetch_json(&self, symbol: &str, range: &str, interval: &str) -> Result<Value> {
        let url = self.url(symbol, range, interval);
        // Yahoo 는 짧은 시간에 여러 종목을 조회하면 429(Too Many Requests)를 준다.
        // 한 번 실패로 사이클 전체를 버리지 않도록 2회까지 재시도한다(지수 백오프).
        let mut last_err = None;
        for attempt in 0..2u32 {
            match self.fetch_once(&url).await {
                Ok(v) => return Ok(v),
                Err(e) => {
                    let transient = e.to_string().contains("429")
                        || e.to_string().contains("HTTP 5")
                        || e.to_string().contains("요청 실패");
                    last_err = Some(e);
                    if !transient || attempt == 1 {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(400 * (attempt as u64 + 1))).await;
                }
            }
        }
        Err(last_err.unwrap_or_else(|| anyhow!("{symbol} 시세 요청 실패")))
    }

    async fn fetch_once(&self, url: &str) -> Result<Value> {
        let res = self
            .http
            .get(url)
            .header("Accept", "application/json")
            .send()
            .await
            .with_context(|| format!("시세 요청 실패({url})"))?;
        if !res.status().is_success() {
            return Err(anyhow!("시세 HTTP {}", res.status()));
        }
        let body: Value = res.json().await.context("시세 응답이 JSON 이 아닙니다")?;
        if let Some(err) = body.get("chart").and_then(|c| c.get("error")).filter(|e| !e.is_null()) {
            return Err(anyhow!("시세 오류: {err}"));
        }
        Ok(body)
    }

    /// 일봉 시계열(오래된 → 최신 순).
    pub async fn bars(&self, symbol: &str, range: &str) -> Result<Vec<Bar>> {
        let body = self.fetch_json(symbol, range, "1d").await?;
        parse_bars(&body)
    }

    /// 현재가 + 전일 종가.
    pub async fn quote(&self, symbol: &str) -> Result<Quote> {
        let body = self.fetch_json(symbol, "5d", "1d").await?;
        parse_quote(symbol, &body)
    }

    /// 원/달러 환율.
    pub async fn fx_usdkrw(&self) -> Result<f64> {
        let body = self.fetch_json(USDKRW_SYMBOL, "5d", "1d").await?;
        let q = parse_quote(USDKRW_SYMBOL, &body)?;
        match valid_price(q.price) {
            Some(v) if plausible_rate(v) => Ok(v),
            Some(v) => Err(anyhow!("환율 값이 비현실적입니다({v:.2}원)")),
            None => Err(anyhow!("환율 값이 유효하지 않습니다")),
        }
    }

    /// VIX 지수(일봉).
    pub async fn vix_bars(&self) -> Result<Vec<Bar>> {
        self.bars(VIX_SYMBOL, "3mo").await
    }

    /// SPY 일봉(시장 레짐 판정용).
    pub async fn spy_bars(&self) -> Result<Vec<Bar>> {
        self.bars(SPY_SYMBOL, "1y").await
    }
}

/// chart 응답 → 봉 목록.
pub fn parse_bars(body: &Value) -> Result<Vec<Bar>> {
    let result = body
        .get("chart")
        .and_then(|c| c.get("result"))
        .and_then(|r| r.as_array())
        .and_then(|a| a.first())
        .ok_or_else(|| anyhow!("시세 응답에 result 가 없습니다"))?;
    let timestamps = result
        .get("timestamp")
        .and_then(|t| t.as_array())
        .ok_or_else(|| anyhow!("시세 응답에 timestamp 가 없습니다"))?;
    let quote = result
        .get("indicators")
        .and_then(|i| i.get("quote"))
        .and_then(|q| q.as_array())
        .and_then(|a| a.first())
        .ok_or_else(|| anyhow!("시세 응답에 quote 가 없습니다"))?;

    let get = |key: &str, idx: usize| -> Option<f64> {
        quote.get(key).and_then(|v| v.get(idx)).and_then(|v| v.as_f64())
    };

    let mut bars = Vec::new();
    for (idx, ts) in timestamps.iter().enumerate() {
        let ts = match ts.as_i64() {
            Some(v) => v,
            None => continue,
        };
        let close = match get("close", idx).and_then(finite).filter(|v| *v > 0.0) {
            Some(v) => v,
            None => continue, // 휴장·결측 봉
        };
        let open = get("open", idx).and_then(finite).unwrap_or(close);
        let high = get("high", idx).and_then(finite).unwrap_or(close);
        let low = get("low", idx).and_then(finite).unwrap_or(close);
        let volume = get("volume", idx).and_then(finite).unwrap_or(0.0);
        let date = Utc
            .timestamp_opt(ts, 0)
            .single()
            .map(|d| d.with_timezone(&chrono_tz::America::New_York).date_naive())
            .unwrap_or_else(crate::util::today_kst);
        bars.push(Bar { date, open, high, low, close, volume });
    }
    if bars.is_empty() {
        return Err(anyhow!("유효한 일봉이 없습니다"));
    }
    bars.sort_by_key(|b| b.date);
    bars.dedup_by_key(|b| b.date);
    Ok(bars)
}

/// chart 응답 → 현재가 Quote.
pub fn parse_quote(symbol: &str, body: &Value) -> Result<Quote> {
    let result = body
        .get("chart")
        .and_then(|c| c.get("result"))
        .and_then(|r| r.as_array())
        .and_then(|a| a.first())
        .ok_or_else(|| anyhow!("{symbol} 응답에 result 가 없습니다"))?;
    let meta = result.get("meta").cloned().unwrap_or(Value::Null);
    let price = meta
        .get("regularMarketPrice")
        .and_then(|v| v.as_f64())
        .and_then(finite)
        .or_else(|| {
            // meta 에 없으면 마지막 봉 종가
            result
                .get("indicators")
                .and_then(|i| i.get("quote"))
                .and_then(|q| q.as_array())
                .and_then(|a| a.first())
                .and_then(|q| q.get("close"))
                .and_then(|c| c.as_array())
                .and_then(|arr| arr.iter().rev().find_map(|v| v.as_f64()))
        })
        .ok_or_else(|| anyhow!("{symbol} 현재가가 없습니다"))?;
    let prev_close = meta
        .get("chartPreviousClose")
        .and_then(|v| v.as_f64())
        .or_else(|| meta.get("previousClose").and_then(|v| v.as_f64()))
        .and_then(finite)
        .unwrap_or(0.0);
    let as_of = meta
        .get("regularMarketTime")
        .and_then(|v| v.as_i64())
        .and_then(|ts| Utc.timestamp_opt(ts, 0).single())
        .unwrap_or_else(Utc::now);
    Ok(Quote {
        symbol: symbol.to_uppercase(),
        price,
        prev_close,
        as_of,
        source: "Yahoo".to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_chart_payload() {
        let body: Value = serde_json::from_str(
            r#"{"chart":{"result":[{"meta":{"symbol":"AAPL","regularMarketPrice":210.5,
            "chartPreviousClose":208.0,"regularMarketTime":1763700000,"currency":"USD"},
            "timestamp":[1763600000,1763700000],
            "indicators":{"quote":[{"open":[205.0,209.0],"high":[212.0,211.0],
            "low":[204.0,207.0],"close":[208.0,210.5],"volume":[1000,1200]}]}}],"error":null}}"#,
        )
        .unwrap();
        let bars = parse_bars(&body).unwrap();
        assert_eq!(bars.len(), 2);
        assert!((bars[1].close - 210.5).abs() < 1e-9);
        let q = parse_quote("AAPL", &body).unwrap();
        assert!((q.price - 210.5).abs() < 1e-9);
        assert!((q.prev_close - 208.0).abs() < 1e-9);
        assert!(q.gap_pct().unwrap() > 1.0);
    }

    #[test]
    fn skips_null_closes() {
        let raw = r#"{"chart":{"result":[{"meta":{"symbol":"X"},"timestamp":[1763600000,1763686400,1763772800],
            "indicators":{"quote":[{"open":[1,null,3],"high":[1,null,3],"low":[1,null,3],
            "close":[1,null,3],"volume":[1,null,3]}]}}],"error":null}}"#;
        let body: Value = serde_json::from_str(raw)
        .unwrap();
        let bars = parse_bars(&body).unwrap();
        assert_eq!(bars.len(), 2);
    }

    #[test]
    fn fx_keeps_previous_value_on_failure() {
        let mut fx = FxRate { rate: 1_335.0, as_of: None, stale: false, source: "Yahoo".into(), error: None };
        fx.update(Err(anyhow!("network down")));
        assert_eq!(fx.rate, 1_335.0, "실패해도 이전 정상값 유지");
        assert!(fx.stale);
        assert!(fx.label().contains("이전값"));

        fx.update(Ok(1_340.5));
        assert_eq!(fx.rate, 1_340.5);
        assert!(!fx.stale);
    }

    #[test]
    fn fx_ignores_invalid_values() {
        let mut fx = FxRate { rate: 1_300.0, as_of: None, stale: false, source: "Yahoo".into(), error: None };
        fx.update(Ok(f64::NAN));
        assert_eq!(fx.rate, 1_300.0);
        assert!(fx.stale);
    }

    #[test]
    fn fx_ignores_implausible_values() {
        // v2.4 파이썬에서 고친 결함: 1e6 같은 값이 정상 환율을 덮어쓰면 안 된다.
        for bad in [1e6, 3.5, 0.0, -1_300.0, 4_000.0] {
            let mut fx = FxRate { rate: 1_350.0, as_of: None, stale: false, source: "Yahoo".into(), error: None };
            fx.update(Ok(bad));
            assert_eq!(fx.rate, 1_350.0, "비현실 환율 {bad} 이 반영되면 안 된다");
            assert!(fx.stale);
        }
        assert!(plausible_rate(1_337.0));
        assert!(!plausible_rate(f64::INFINITY));
    }

    #[test]
    fn symbol_url_encodes_special_chars() {
        let c = MarketClient::new().unwrap();
        let url = c.url("^VIX", "3mo", "1d");
        assert!(url.contains("%5EVIX"));
        let fx = c.url("KRW=X", "5d", "1d");
        assert!(fx.contains("KRW%3DX"));
    }

    #[tokio::test]
    #[ignore]
    async fn live_yahoo_round_trip() {
        let client = MarketClient::new().expect("client");
        let quote = client.quote("SPY").await.expect("SPY 현재가");
        println!("SPY ${:.2} (전일 ${:.2})", quote.price, quote.prev_close);
        assert!(quote.price > 0.0);
        let bars = client.bars("SPY", "6mo").await.expect("SPY 일봉");
        println!("봉 {}개, 마지막 {}", bars.len(), bars.last().unwrap().date);
        assert!(bars.len() > 100);
        let fx = client.fx_usdkrw().await.expect("환율");
        println!("USD/KRW {fx:.2}");
        assert!(fx > 800.0 && fx < 2_000.0);
        let vix = client.vix_bars().await.expect("VIX");
        println!("VIX {:.2}", vix.last().unwrap().close);
        let ind = crate::strategy::compute_indicators(&bars, &crate::config::StrategyParams::default());
        assert!(ind.is_some(), "6개월 봉으로 지표가 계산되어야 한다");
    }
}
