//! rpc.rs - JSON-RPC over HTTPS (eth_call, Multicall3) with the node key kept out of every message.

use crate::abi::{decode_agg3, encode_agg3, Addr};
use serde_json::{json, Value};
use std::time::Duration;

pub const MULTICALL3: Addr = [
    0xca, 0x11, 0xbd, 0xe0, 0x59, 0x77, 0xb3, 0x63, 0x11, 0x67, 0x02, 0x88, 0x62, 0xbe, 0x2a, 0x17, 0x39, 0x76,
    0xca, 0x11,
];

pub struct Rpc {
    agent: ureq::Agent,
    url: String,
    secret: String,
}

impl Rpc {
    pub fn new(url: &str) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(20))
            .user_agent("morphofast/0.1")
            .build();
        Rpc { agent, url: url.to_string(), secret: url_secret(url) }
    }

    /// Hide the node key in any text that might reach the screen or a log.
    pub fn redact(&self, s: &str) -> String {
        redact_with(&self.secret, s)
    }

    pub fn call(&self, method: &str, params: Value) -> Result<Value, String> {
        let body = json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params});
        let resp = self.agent.post(&self.url).send_json(body).map_err(|e| self.redact(&e.to_string()))?;
        let v: Value = resp.into_json().map_err(|e| self.redact(&e.to_string()))?;
        if let Some(err) = v.get("error") {
            let msg = err.get("message").and_then(|m| m.as_str()).unwrap_or("rpc error");
            return Err(self.redact(msg));
        }
        v.get("result").cloned().ok_or_else(|| "no result".to_string())
    }

    pub fn eth_call(&self, to: &Addr, data: &[u8]) -> Result<Vec<u8>, String> {
        let r = self.call(
            "eth_call",
            json!([{"to": format!("0x{}", hex::encode(to)), "data": format!("0x{}", hex::encode(data))}, "latest"]),
        )?;
        let s = r.as_str().ok_or("eth_call: not a string")?;
        hex::decode(s.trim_start_matches("0x")).map_err(|e| e.to_string())
    }

    /// Many reads in one eth_call. Splits big batches so a single request stays small.
    pub fn multicall(&self, calls: &[(Addr, Vec<u8>)]) -> Result<Vec<(bool, Vec<u8>)>, String> {
        let mut out = Vec::with_capacity(calls.len());
        for chunk in calls.chunks(300) {
            let raw = self.eth_call(&MULTICALL3, &encode_agg3(chunk))?;
            let dec = decode_agg3(&raw).ok_or("multicall: bad response")?;
            if dec.len() != chunk.len() {
                return Err("multicall: wrong length".into());
            }
            out.extend(dec);
        }
        Ok(out)
    }

    pub fn chain_id(&self) -> Result<u64, String> {
        let r = self.call("eth_chainId", json!([]))?;
        let s = r.as_str().ok_or("chainId: not a string")?;
        u64::from_str_radix(s.trim_start_matches("0x"), 16).map_err(|e| e.to_string())
    }
}

/// The part of a node URL after the host is its key (Chainstack, Alchemy, etc.).
pub fn url_secret(url: &str) -> String {
    let rest = url.split("://").nth(1).unwrap_or(url);
    match rest.find('/') {
        Some(i) => rest[i + 1..].trim_matches('/').to_string(),
        None => String::new(),
    }
}

pub fn redact_with(secret: &str, s: &str) -> String {
    if secret.len() >= 6 {
        s.replace(secret, "***")
    } else {
        s.to_string()
    }
}
