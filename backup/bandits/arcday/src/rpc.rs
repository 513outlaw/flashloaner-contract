//! JSON-RPC the way arcdry.rpc_raw does it: one request body, tried on each RPC in turn; a reply with "result" is
//! Ok, an error with code 3 or "revert" in its message is a Revert (not retried elsewhere), anything else moves on.

use std::time::Duration;

use anyhow::{anyhow, Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::abi::{self, parse_address};
use crate::config::*;
use crate::trade::State;

#[derive(Debug, Deserialize)]
struct RpcReply {
    result: Option<Value>,
    error: Option<Value>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Outcome {
    Ok(Value),
    Revert(Value),
}

pub struct Rpc {
    client: reqwest::Client,
    urls: Vec<String>,
}

impl Rpc {
    pub fn new(urls: Vec<String>) -> Result<Self> {
        if urls.is_empty() {
            return Err(anyhow!("no RPC url given"));
        }
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(RPC_TIMEOUT_S))
            .user_agent("arcrs")
            .tcp_keepalive(Duration::from_secs(30))
            .pool_idle_timeout(None)
            .build()?;
        Ok(Self { client, urls })
    }

    async fn post(&self, url: &str, body: &Value) -> Result<Value> {
        let resp = self.client.post(url).json(body).send().await?;
        let status = resp.status();
        if !status.is_success() {
            return Err(anyhow!("HTTP {status} from {url}"));
        }
        Ok(resp.json::<Value>().await?)
    }

    /// arcdry.rpc_raw(method, params).
    pub async fn raw(&self, method: &str, params: Value) -> Result<Outcome> {
        let body = json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params});
        let mut last = String::from("no RPC configured");
        for u in &self.urls {
            match self.post(u, &body).await {
                Ok(v) => match serde_json::from_value::<RpcReply>(v) {
                    Ok(RpcReply {
                        result: Some(r), ..
                    }) => return Ok(Outcome::Ok(r)),
                    Ok(RpcReply { error, .. }) => {
                        let err = error.unwrap_or(Value::Null);
                        let code = err.get("code").and_then(Value::as_i64);
                        let msg = err
                            .get("message")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_lowercase();
                        if code == Some(3) || msg.contains("revert") {
                            return Ok(Outcome::Revert(err));
                        }
                        last = truncate(&err.to_string(), 120).to_string();
                    }
                    Err(e) => last = truncate(&format!("{e:#}"), 120).to_string(),
                },
                Err(e) => last = truncate(&format!("{e:#}"), 120).to_string(),
            }
        }
        Err(anyhow!("{method}: no RPC accepted it ({last})"))
    }

    /// eth_call {to, data} at "latest" expecting a hex string result (arcdry.get_state's inner `call`).
    async fn call_hex(&self, to: &str, data: &str) -> Result<Vec<u8>> {
        match self
            .raw("eth_call", json!([{"to": to, "data": data}, "latest"]))
            .await?
        {
            Outcome::Ok(Value::String(s)) => hex::decode(s.trim_start_matches("0x"))
                .with_context(|| format!("eth_call {to}: bad hex result")),
            Outcome::Ok(other) => Err(anyhow!("eth_call {to}: non-string result {other}")),
            Outcome::Revert(e) => Err(anyhow!("eth_call {to} reverted: {e}")),
        }
    }

    /// arcdry.get_state(): reserves of the three pairs (first two words of getReserves) and the redeem
    /// contract's ARC balance. `eth_usd` is read first, like arcdry's main does, and falls back to 2400.
    pub async fn state(&self) -> Result<State> {
        let eth_usd = self.eth_usd().await;
        let mut res = [(0u128, 0u128); 3];
        for (i, p) in [P_WV, P_VR, P_WA].iter().enumerate() {
            let d = self
                .call_hex(p, &format!("0x{}", hex::encode(SEL_GET_RESERVES)))
                .await?;
            if d.len() < 64 {
                return Err(anyhow!("getReserves on {p}: result shorter than 64 bytes"));
            }
            res[i] = (abi::decode_uint(&d[..32])?, abi::decode_uint(&d[32..64])?);
        }
        // Python: "0x70a08231" + REDEEM[2:].lower().rjust(64, "0")
        let redeem = parse_address(REDEEM)?;
        let data = format!(
            "0x{}{:0>64}",
            hex::encode(SEL_BALANCE_OF),
            hex::encode(redeem)
        );
        let d = self.call_hex(ARC, &data).await?;
        if d.len() < 32 {
            return Err(anyhow!("balanceOf on {ARC}: result shorter than 32 bytes"));
        }
        Ok(State {
            wv: res[0],
            vr: res[1],
            wa: res[2],
            arc_bal: abi::decode_uint(&d[..32])?,
            eth_usd,
        })
    }

    /// arcdry.eth_usd(): Chainlink latestAnswer / 1e8, 2400.0 on any failure.
    pub async fn eth_usd(&self) -> f64 {
        let data = format!("0x{}", hex::encode(SEL_LATEST_ANSWER));
        match self
            .raw(
                "eth_call",
                json!([{"to": CHAINLINK_ETHUSD, "data": data}, "latest"]),
            )
            .await
        {
            Ok(Outcome::Ok(Value::String(s))) => {
                match u128::from_str_radix(s.trim_start_matches("0x"), 16) {
                    Ok(v) => v as f64 / 1e8,
                    Err(_) => FALLBACK_ETH_PX,
                }
            }
            _ => FALLBACK_ETH_PX,
        }
    }
}

pub fn truncate(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}
