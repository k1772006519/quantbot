//! AI 한 줄 판단 — 로컬 Ollama(기본) 또는 OpenAI 호환 클라우드 API
//!
//! 외부 AI 가 없거나 실패하면 **규칙 기반 한 줄**로 대신한다(앱이 멈추지 않는다).

use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value};

use crate::config::AiProvider;
use crate::util::{fmt_pct, fmt_usd};

const MAX_CHARS: usize = 140;

/// AI 응답(또는 규칙 기반 대체).
#[derive(Clone, Debug, PartialEq)]
pub struct AiText {
    pub text: String,
    pub source: String,
}

/// AI 클라이언트.
pub struct AiClient {
    http: reqwest::Client,
}

impl AiClient {
    pub fn new() -> Result<AiClient> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(45))
            .build()
            .context("AI HTTP 클라이언트 생성 실패")?;
        Ok(AiClient { http })
    }

    /// 보유 종목 한 줄 판단.
    #[allow(clippy::too_many_arguments)]
    pub async fn one_line(
        &self,
        provider: &AiProvider,
        api_key: Option<&str>,
        symbol: &str,
        price: f64,
        pnl_pct: f64,
        trend: &str,
        stop_price: f64,
    ) -> AiText {
        let fallback = rule_based_one_line(symbol, pnl_pct, trend, stop_price);
        if !provider.is_enabled() {
            return fallback;
        }
        let prompt = format!(
            "미국주식 {symbol}을(를) 봇이 보유 중이다. 현재가 {}, 평가손익 {}. 추세 {}. 스탑 ${:.2}. \
             초보자에게 20자 이내 한국어 한 문장으로 '지금 어떻게 볼지'만 말해라. 숫자·이모지·영어 금지.",
            fmt_usd(price),
            fmt_pct(pnl_pct),
            trend,
            stop_price
        );
        match self.call(provider, api_key, &prompt).await {
            Ok(text) => AiText { text: clean(&text), source: provider.label() },
            Err(e) => AiText {
                text: format!("{} (AI 실패: {})", fallback.text, short_err(&e)),
                source: fallback.source,
            },
        }
    }

    /// 매수 전 뉴스·리스크 필터. 문제가 없으면 None, 있으면 경고 문장.
    pub async fn risk_check(
        &self,
        provider: &AiProvider,
        api_key: Option<&str>,
        symbol: &str,
    ) -> Option<String> {
        if !provider.is_enabled() {
            return None;
        }
        let prompt = format!(
            "{symbol} 매수를 앞두고 있다. 지금 사면 위험한 명백한 악재(실적 쇼크·소송·거래정지)가 \
             최근에 있었으면 30자 이내로 경고해라. 없으면 '없음'이라고만 답해라."
        );
        match self.call(provider, api_key, &prompt).await {
            Ok(text) => {
                let t = clean(&text);
                if t.is_empty() || t.contains("없음") || t.contains("리스크 없") {
                    None
                } else {
                    Some(t)
                }
            }
            Err(_) => None, // AI 실패는 매수를 막지 않는다
        }
    }

    async fn call(&self, provider: &AiProvider, api_key: Option<&str>, prompt: &str) -> Result<String> {
        match provider {
            AiProvider::None => Err(anyhow!("AI 사용 안 함")),
            AiProvider::Ollama { url, model } => {
                let endpoint = format!("{}/api/generate", url.trim_end_matches('/'));
                let res = self
                    .http
                    .post(&endpoint)
                    .json(&json!({
                        "model": model,
                        "prompt": prompt,
                        "stream": false,
                        "options": { "temperature": 0.2, "num_predict": 80 }
                    }))
                    .send()
                    .await
                    .context("Ollama 연결 실패")?;
                if !res.status().is_success() {
                    return Err(anyhow!("Ollama HTTP {}", res.status()));
                }
                let body: Value = res.json().await.context("Ollama 응답 파싱 실패")?;
                body.get("response")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .ok_or_else(|| anyhow!("Ollama 응답에 response 가 없습니다"))
            }
            AiProvider::Cloud { url, model } => {
                let key = api_key.unwrap_or("").trim();
                if key.is_empty() {
                    return Err(anyhow!("클라우드 AI 키가 없습니다"));
                }
                let res = self
                    .http
                    .post(url)
                    .header("Authorization", format!("Bearer {key}"))
                    .json(&json!({
                        "model": model,
                        "messages": [
                            {"role": "system", "content": "너는 초보자에게 짧고 분명하게 말하는 투자 보조다."},
                            {"role": "user", "content": prompt}
                        ],
                        "max_tokens": 120,
                        "temperature": 0.2
                    }))
                    .send()
                    .await
                    .context("클라우드 AI 연결 실패")?;
                if !res.status().is_success() {
                    return Err(anyhow!("클라우드 AI HTTP {}", res.status()));
                }
                let body: Value = res.json().await.context("클라우드 AI 응답 파싱 실패")?;
                body.get("choices")
                    .and_then(|c| c.as_array())
                    .and_then(|a| a.first())
                    .and_then(|c| c.get("message"))
                    .and_then(|m| m.get("content"))
                    .and_then(|c| c.as_str())
                    .map(|s| s.to_string())
                    .ok_or_else(|| anyhow!("클라우드 AI 응답에 content 가 없습니다"))
            }
        }
    }
}

/// 규칙 기반 한 줄(항상 동작).
pub fn rule_based_one_line(symbol: &str, pnl_pct: f64, trend: &str, stop_price: f64) -> AiText {
    let pnl = if pnl_pct.is_finite() { pnl_pct } else { 0.0 };
    let text = if trend.eq_ignore_ascii_case("BEAR") && pnl < 0.0 {
        format!("{symbol}: 추세가 꺾였습니다 — 스탑 근처면 정리 구간")
    } else if pnl >= 3.0 {
        format!("{symbol}: {pnl:+.1}% 이익 — 스탑만 올려가며 보유")
    } else if pnl <= -2.0 {
        format!("{symbol}: {pnl:+.1}% 손실 — 스탑 ${stop_price:.2} 이탈 여부 확인")
    } else if trend.eq_ignore_ascii_case("BULL") {
        format!("{symbol}: 상승 추세 유지 — 그대로 보유")
    } else {
        format!("{symbol}: 방향성 약함 — 관망")
    };
    AiText { text, source: "규칙 기반".to_string() }
}

fn clean(text: &str) -> String {
    let one_line: String = text
        .split(['\n', '\r'])
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    let trimmed = one_line.trim_matches(|c: char| c == '"' || c == '\'' || c == '`').trim();
    if trimmed.chars().count() <= MAX_CHARS {
        trimmed.to_string()
    } else {
        let cut: String = trimmed.chars().take(MAX_CHARS).collect();
        format!("{cut}…")
    }
}

fn short_err(e: &anyhow::Error) -> String {
    let s = e.to_string();
    let s = s.split('\n').next().unwrap_or("").to_string();
    s.chars().take(40).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rule_based_view_reflects_state() {
        let up = rule_based_one_line("SPY", 5.0, "BULL", 90.0);
        assert!(up.text.contains("이익"));
        assert_eq!(up.source, "규칙 기반");

        let down = rule_based_one_line("QQQ", -3.0, "BULL", 88.5);
        assert!(down.text.contains("손실"));

        let bear = rule_based_one_line("AAPL", -0.5, "BEAR", 100.0);
        assert!(bear.text.contains("추세"));
    }

    #[test]
    fn rule_based_survives_nan() {
        let v = rule_based_one_line("X", f64::NAN, "UNKNOWN", 0.0);
        assert!(!v.text.is_empty());
    }

    #[test]
    fn cleaning_strips_and_truncates() {
        let long = "가".repeat(400);
        let out = clean(&long);
        assert!(out.chars().count() <= MAX_CHARS + 1);
        assert_eq!(clean("\n\n  짧은 문장 \n"), "짧은 문장");
    }

    #[test]
    fn disabled_provider_never_calls_network() {
        let client = AiClient::new().unwrap();
        let rt = tokio::runtime::Builder::new_current_thread().build().unwrap();
        let out = rt.block_on(client.one_line(&AiProvider::None, None, "SPY", 100.0, 1.0, "BULL", 95.0));
        assert_eq!(out.source, "규칙 기반");
    }
}
