//! 토스증권 Open API 클라이언트 (REST)
//!
//! - 토큰: `POST /oauth2/token` (client_credentials)
//! - 시세: `GET /api/v1/prices?symbols=`
//! - 매수가능: `GET /api/v1/buying-power?currency=USD`
//! - 보유: `GET /api/v1/holdings` (읽기 전용 — 봇은 이 목록으로 매도하지 않는다)
//! - 주문: `POST /api/v1/orders` (clientOrderId 멱등키)
//!
//! 드라이런(`dry_run = true`)이면 어떤 요청도 보내지 않고 예상 내용만 돌려준다.

use std::collections::HashMap;
use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value};
use tokio::sync::Mutex;

use crate::config::TossConfig;
use crate::model::{Broker, BrokerHolding, Side};
use crate::safety::OrderRequest;
use crate::util::{finite, ts_now, valid_price};

const TOKEN_PATH: &str = "/oauth2/token";
const ACCOUNTS_PATH: &str = "/api/v1/accounts";
const HOLDINGS_PATH: &str = "/api/v1/holdings";
const PRICES_PATH: &str = "/api/v1/prices";
const BUYING_POWER_PATH: &str = "/api/v1/buying-power";
const ORDERS_PATH: &str = "/api/v1/orders";

#[derive(Clone, Debug)]
struct TokenState {
    token: String,
    expires_at: chrono::DateTime<chrono::Utc>,
}

/// 주문 결과(접수/드라이런).
#[derive(Clone, Debug, PartialEq)]
pub struct OrderOutcome {
    pub ok: bool,
    pub order_id: Option<String>,
    pub client_order_id: String,
    pub status: String,
    pub message: String,
    pub dry_run: bool,
    pub request_preview: String,
}

/// 토스증권 클라이언트.
pub struct TossClient {
    http: reqwest::Client,
    base_url: String,
    client_id: String,
    client_secret: String,
    account_seq: Option<String>,
    token: Mutex<Option<TokenState>>,
}

impl TossClient {
    pub fn new(cfg: &TossConfig) -> Result<TossClient> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(20))
            .user_agent("QuantBotRust/3.0")
            .build()
            .context("HTTP 클라이언트 생성 실패")?;
        Ok(TossClient {
            http,
            base_url: cfg.base_url_or_default(),
            client_id: cfg.client_id.trim().to_string(),
            client_secret: cfg.client_secret.trim().to_string(),
            account_seq: {
                let s = cfg.account_seq.trim().to_string();
                if s.is_empty() {
                    None
                } else {
                    Some(s)
                }
            },
            token: Mutex::new(None),
        })
    }

    pub fn is_configured(&self) -> bool {
        !self.client_id.is_empty() && !self.client_secret.is_empty()
    }

    async fn token(&self) -> Result<String> {
        if !self.is_configured() {
            return Err(anyhow!("토스증권 Client ID/Secret 이 설정되지 않았습니다"));
        }
        {
            let guard = self.token.lock().await;
            if let Some(t) = guard.as_ref() {
                if t.expires_at > chrono::Utc::now() + chrono::Duration::seconds(60) {
                    return Ok(t.token.clone());
                }
            }
        }
        let res = self
            .http
            .post(format!("{}{}", self.base_url, TOKEN_PATH))
            .form(&[
                ("grant_type", "client_credentials"),
                ("client_id", self.client_id.as_str()),
                ("client_secret", self.client_secret.as_str()),
            ])
            .send()
            .await
            .context("토스증권 토큰 발급 통신 실패")?;
        let status = res.status();
        let text = res.text().await.unwrap_or_default();
        if !status.is_success() {
            return Err(anyhow!(
                "토스증권 토큰 발급 실패 (HTTP {status}). Client ID/Secret 과 '허용 IP 등록'을 확인하세요. {}",
                text.chars().take(200).collect::<String>()
            ));
        }
        let body: Value = serde_json::from_str(&text).context("토큰 응답이 JSON 이 아닙니다")?;
        let token = body
            .get("access_token")
            .and_then(|v| v.as_str())
            .ok_or_else(|| anyhow!("토큰 응답에 access_token 이 없습니다"))?
            .to_string();
        let ttl = body.get("expires_in").and_then(|v| v.as_f64()).unwrap_or(86_400.0).max(30.0);
        let expires_at = chrono::Utc::now() + chrono::Duration::seconds(ttl as i64 - 30);
        let mut guard = self.token.lock().await;
        *guard = Some(TokenState { token: token.clone(), expires_at });
        Ok(token)
    }

    async fn account_seq(&self) -> Result<String> {
        if let Some(seq) = &self.account_seq {
            return Ok(seq.clone());
        }
        let body = self.request_raw("GET", ACCOUNTS_PATH, None, false).await?;
        let accounts = body.get("result").and_then(|r| r.as_array()).cloned().unwrap_or_default();
        let brokerage = accounts
            .iter()
            .find(|a| a.get("accountType").and_then(|t| t.as_str()) == Some("BROKERAGE"))
            .or_else(|| accounts.first())
            .ok_or_else(|| anyhow!("토스증권 계좌를 찾지 못했습니다"))?;
        brokerage
            .get("accountSeq")
            .map(|v| {
                if let Some(s) = v.as_str() {
                    s.to_string()
                } else if let Some(n) = v.as_i64() {
                    n.to_string()
                } else {
                    String::new()
                }
            })
            .filter(|s| !s.is_empty())
            .ok_or_else(|| anyhow!("계좌 응답에 accountSeq 가 없습니다"))
    }

    /// 계좌 헤더 없이 보내는 요청(계좌 조회 전용 — 재귀를 끊는다).
    async fn request_raw(&self, method: &str, path: &str, body: Option<Value>, _with_account: bool) -> Result<Value> {
        self.send(method, path, body, None).await
    }

    async fn request(&self, method: &str, path: &str, body: Option<Value>, with_account: bool) -> Result<Value> {
        let account = if with_account { Some(self.account_seq().await?) } else { None };
        self.send(method, path, body, account).await
    }

    async fn send(&self, method: &str, path: &str, body: Option<Value>, account: Option<String>) -> Result<Value> {
        let mut attempt = 0u32;
        loop {
            attempt += 1;
            let token = self.token().await?;
            let mut req = match method {
                "POST" => self.http.post(format!("{}{}", self.base_url, path)),
                _ => self.http.get(format!("{}{}", self.base_url, path)),
            };
            req = req
                .header("Authorization", format!("Bearer {token}"))
                .header("Accept", "application/json");
            if let Some(seq) = &account {
                req = req.header("X-Tossinvest-Account", seq);
            }
            if let Some(b) = &body {
                req = req.json(b);
            }
            let res = match req.send().await {
                Ok(r) => r,
                Err(e) => {
                    // 연결 자체가 실패한 경우 — GET 이면 재시도, POST 는 결과가 불명할 수 있어
                    // 재시도하지 않는다(호출자가 UNKNOWN 으로 기록한다).
                    if method != "POST" && attempt < 3 {
                        tokio::time::sleep(Duration::from_millis(400 * attempt as u64)).await;
                        continue;
                    }
                    return Err(anyhow!("{path} 요청 실패: {e}"));
                }
            };
            let status = res.status();
            let retry_after = res
                .headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.trim().parse::<f64>().ok())
                .map(|s| s.clamp(0.0, 5.0))
                .unwrap_or(0.0);
            let text = res.text().await.unwrap_or_default();
            if status.is_success() {
                if text.trim().is_empty() {
                    return Ok(Value::Null);
                }
                return serde_json::from_str(&text).context("응답이 JSON 이 아닙니다");
            }
            // 401: 토큰이 만료·폐기됨 → 한 번만 재발급 후 재시도(같은 멱등키로 다시 보낸다).
            if status.as_u16() == 401 && attempt < 2 {
                self.invalidate_token().await;
                continue;
            }
            // 429 / 5xx(GET 한정): 서버가 처리하지 못한 것이므로 재시도해도 안전하다.
            let retryable = status.as_u16() == 429 || (status.is_server_error() && method != "POST");
            if retryable && attempt < 3 {
                tokio::time::sleep(Duration::from_millis(if retry_after > 0.0 {
                    (retry_after * 1000.0) as u64
                } else {
                    500 * attempt as u64
                }))
                .await;
                continue;
            }
            return Err(anyhow!(
                "{path} 실패 (HTTP {status}): {}",
                text.chars().take(300).collect::<String>()
            ));
        }
    }

    async fn invalidate_token(&self) {
        let mut guard = self.token.lock().await;
        *guard = None;
    }

    /// 여러 종목 현재가.
    pub async fn prices(&self, symbols: &[String]) -> Result<HashMap<String, f64>> {
        if symbols.is_empty() {
            return Ok(HashMap::new());
        }
        let joined = symbols.iter().map(|s| s.to_uppercase()).collect::<Vec<_>>().join(",");
        let path = format!("{PRICES_PATH}?symbols={joined}");
        let body = self.request("GET", &path, None, false).await?;
        let mut out = HashMap::new();
        if let Some(items) = body.get("result").and_then(|r| r.as_array()) {
            for it in items {
                let sym = it.get("symbol").and_then(|v| v.as_str()).unwrap_or("").to_uppercase();
                if let Some(price) = it.get("lastPrice").and_then(|v| v.as_f64()).and_then(valid_price) {
                    out.insert(sym, price);
                }
            }
        }
        Ok(out)
    }

    /// 매수 가능 금액(USD).
    pub async fn buying_power(&self) -> Result<f64> {
        let body = self.request("GET", &format!("{BUYING_POWER_PATH}?currency=USD"), None, true).await?;
        let result = body.get("result").cloned().unwrap_or(Value::Null);
        result
            .get("cashBuyingPower")
            .and_then(|v| v.as_f64())
            .and_then(finite)
            .filter(|v| *v >= 0.0)
            .ok_or_else(|| anyhow!("매수 가능 금액을 찾지 못했습니다"))
    }

    /// 계좌 보유 현황(읽기 전용).
    pub async fn holdings(&self) -> Result<Vec<BrokerHolding>> {
        let body = self.request("GET", HOLDINGS_PATH, None, true).await?;
        let items = body
            .get("result")
            .and_then(|r| r.get("items"))
            .and_then(|i| i.as_array())
            .cloned()
            .unwrap_or_default();
        Ok(items
            .iter()
            .filter_map(|it| {
                let symbol = it.get("symbol").and_then(|v| v.as_str())?.to_uppercase();
                let qty = it.get("quantity").and_then(|v| v.as_f64()).unwrap_or(0.0);
                Some(BrokerHolding {
                    broker: Broker::Toss,
                    symbol,
                    name: it.get("name").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    qty,
                    avg_price: it.get("averagePrice").and_then(|v| v.as_f64()).and_then(finite),
                    last_price: it.get("lastPrice").and_then(|v| v.as_f64()).and_then(finite),
                    market_value: it.get("marketValue").and_then(|v| v.as_f64()).and_then(finite),
                    currency: it.get("currency").and_then(|v| v.as_str()).unwrap_or("USD").to_string(),
                    updated_at: ts_now(),
                })
            })
            .collect())
    }

    /// 주문 본문(파이썬 버전과 동일 규칙).
    pub fn build_order_body(req: &OrderRequest, client_order_id: &str) -> Value {
        let fractional = req.is_fractional();
        let mut body = json!({
            "clientOrderId": client_order_id,
            "symbol": req.symbol,
            "side": req.side.as_str(),
            "orderType": req.order_type.as_str(),
            "timeInForce": "DAY",
        });
        if req.side == Side::Buy && fractional {
            // 소수점 매수 = 금액 지정 시장가(최소 $1, 소수점 2자리)
            let amount = (req.qty * req.price * 100.0).round() / 100.0;
            let amount = if amount < 1.0 { 1.0 } else { amount };
            body["orderType"] = json!("MARKET");
            body["orderAmount"] = json!(format!("{amount:.2}"));
        } else if req.side == Side::Sell && fractional {
            // 소수점 매도는 시장가 + 소수점 수량만 지원한다(지정가는 거절됨).
            // 파이썬 v2.4 toss_broker 가 지정가를 시장가로 바꿔 보내던 규칙과 동일.
            body["orderType"] = json!("MARKET");
            body["quantity"] = json!(format_qty(req.qty));
        } else if req.order_type == crate::safety::OrderType::Market {
            body["quantity"] = json!(format_qty(req.qty));
        } else {
            body["quantity"] = json!(format_qty(req.qty));
            body["price"] = json!(format!("{:.2}", req.price));
        }
        body
    }

    /// 주문 전송. `dry_run = true` 면 전송하지 않는다.
    pub async fn place_order(&self, req: &OrderRequest, dry_run: bool) -> Result<OrderOutcome> {
        self.place_order_with_id(req, dry_run, new_client_order_id()).await
    }

    /// 멱등키를 밖에서 정해 주문을 전송한다(엔진이 전송 전 SENDING 행과 같은 키를 쓰기 위함).
    pub async fn place_order_with_id(
        &self,
        req: &OrderRequest,
        dry_run: bool,
        client_order_id: String,
    ) -> Result<OrderOutcome> {
        let body = Self::build_order_body(req, &client_order_id);
        let preview = format!(
            "{} {} {} {}주 (${:.2})",
            req.symbol,
            req.side.as_str(),
            req.wire_order_type().as_str(),
            req.qty,
            req.amount_usd()
        );
        if dry_run {
            return Ok(OrderOutcome {
                ok: true,
                order_id: None,
                client_order_id,
                status: "DRY_RUN".to_string(),
                message: format!("[드라이런] 토스증권 {preview} — 전송하지 않았습니다"),
                dry_run: true,
                request_preview: body.to_string(),
            });
        }
        let data = self.request("POST", ORDERS_PATH, Some(body.clone()), true).await?;
        let result = data.get("result").cloned().unwrap_or(Value::Null);
        let order_id = result
            .get("orderId")
            .map(|v| v.as_str().map(|s| s.to_string()).unwrap_or_else(|| v.to_string()));
        if order_id.is_none() {
            return Err(anyhow!("토스증권 주문 응답에 orderId 가 없습니다(접수 여부 불명)"));
        }
        Ok(OrderOutcome {
            ok: true,
            order_id,
            client_order_id: result
                .get("clientOrderId")
                .and_then(|v| v.as_str())
                .unwrap_or(&client_order_id)
                .to_string(),
            status: "SENT".to_string(),
            message: format!("토스증권 주문 접수 완료 — {preview}"),
            dry_run: false,
            request_preview: body.to_string(),
        })
    }

    /// 주문 상태 조회(체결 수량 포함).
    pub async fn order_status(&self, order_id: &str) -> Result<(String, f64, Option<f64>)> {
        let body = self.request("GET", &format!("{ORDERS_PATH}/{order_id}"), None, true).await?;
        let result = body.get("result").cloned().unwrap_or(Value::Null);
        let status = result.get("status").and_then(|v| v.as_str()).unwrap_or("UNKNOWN").to_string();
        let filled = result
            .get("execution")
            .and_then(|e| e.get("filledQuantity"))
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        let avg = result
            .get("execution")
            .and_then(|e| e.get("avgFillPrice"))
            .and_then(|v| v.as_f64())
            .and_then(finite);
        Ok((status, filled, avg))
    }

    /// 미체결 주문 취소.
    pub async fn cancel_order(&self, order_id: &str) -> Result<()> {
        self.request("POST", &format!("{ORDERS_PATH}/{order_id}/cancel"), Some(json!({})), true)
            .await
            .map(|_| ())
    }
}

fn format_qty(qty: f64) -> String {
    if (qty - qty.round()).abs() < 1e-9 {
        format!("{}", qty.round() as i64)
    } else {
        let s = format!("{qty:.4}");
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    }
}

/// 멱등키 — 10분 내 재사용되면 중복 주문으로 처리된다.
pub fn new_client_order_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let n = COUNTER.fetch_add(1, Ordering::Relaxed);
    let millis = chrono::Utc::now().timestamp_millis() as u64;
    format!("qb{:x}{:x}{:x}", millis, n, std::process::id())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::safety::OrderType;

    #[test]
    fn client_order_id_is_unique_and_prefixed() {
        let a = new_client_order_id();
        let b = new_client_order_id();
        assert_ne!(a, b);
        assert!(a.starts_with("qb"));
    }

    #[test]
    fn fractional_buy_becomes_market_amount_order() {
        let mut req = OrderRequest::new(Broker::Toss, "spy", Side::Buy, 0.25, 100.0);
        req.order_type = OrderType::Limit;
        let body = TossClient::build_order_body(&req, "qb1");
        assert_eq!(body["symbol"], "SPY");
        assert_eq!(body["orderType"], "MARKET");
        assert_eq!(body["orderAmount"], "25.00");
        assert_eq!(body["side"], "BUY");
        assert_eq!(body["timeInForce"], "DAY");
    }

    #[test]
    fn fractional_sell_becomes_market_quantity_order() {
        let mut req = OrderRequest::new(Broker::Toss, "spy", Side::Sell, 0.29, 712.34);
        req.order_type = OrderType::Limit;
        assert!(req.is_fractional());
        assert_eq!(req.wire_order_type(), OrderType::Market);
        let body = TossClient::build_order_body(&req, "qb-test-fs");
        assert_eq!(body["orderType"], "MARKET");
        assert_eq!(body["quantity"], "0.29");
        assert!(body.get("price").is_none(), "소수점 매도에는 가격을 붙이지 않는다");
        assert!(body.get("orderAmount").is_none(), "매도는 금액이 아니라 수량");
    }

    #[test]
    fn whole_share_limit_order_keeps_price() {
        let req = OrderRequest::new(Broker::Toss, "AAPL", Side::Buy, 2.0, 210.34);
        let body = TossClient::build_order_body(&req, "qb2");
        assert_eq!(body["orderType"], "LIMIT");
        assert_eq!(body["quantity"], "2");
        assert_eq!(body["price"], "210.34");
        assert!(body.get("orderAmount").is_none());
    }

    #[test]
    fn tiny_fractional_amount_is_raised_to_one_dollar() {
        let req = OrderRequest::new(Broker::Toss, "AAPL", Side::Buy, 0.001, 100.2);
        let body = TossClient::build_order_body(&req, "qb3");
        assert_eq!(body["orderAmount"], "1.00");
    }

    #[test]
    fn unconfigured_client_reports_clearly() {
        let c = TossClient::new(&TossConfig::default()).unwrap();
        assert!(!c.is_configured());
    }

    #[test]
    fn qty_formatting_trims_zeros() {
        assert_eq!(format_qty(1.0), "1");
        assert_eq!(format_qty(1.50), "1.5");
        assert_eq!(format_qty(0.1234), "0.1234");
    }
}
