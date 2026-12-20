//! arcdry.simulate(): eth_call with ArcExec's bytecode injected at FAKE_EXEC (owner slot 0 = FAKE_OWNER), the
//! revert explanations of arcdry.explain_revert, and the OPEN/CLOSED reading arcwatch2.classify gives one probe.

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value};

use crate::abi::{self, Call};
use crate::config::*;
use crate::rpc::{truncate, Outcome, Rpc};
use crate::trade::{self, State};

/// ArcExec.json as compiled by compile.js (abi, bytecode, deployedBytecode). Embedded so the binary needs no file
/// next to it; `--artifact <path>` loads a different one.
pub const EMBEDDED_ARTIFACT: &str = include_str!("../ArcExec.json");

pub fn deployed_bytecode(artifact_json: &str) -> Result<String> {
    let v: Value = serde_json::from_str(artifact_json).context("ArcExec.json")?;
    let code = v
        .get("deployedBytecode")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("ArcExec.json has no deployedBytecode"))?;
    if code.len() < 100 || !code.starts_with("0x") {
        return Err(anyhow!(
            "deployedBytecode looks wrong ({} chars)",
            code.len()
        ));
    }
    Ok(code.to_string())
}

/// arcdry.override_obj(): {FAKE_EXEC: {"code": ..., "stateDiff": {0x00..00: 0x00..FAKE_OWNER}}}
pub fn override_obj(code: &str) -> Value {
    let slot0 = format!("0x{}", "00".repeat(32));
    let owner = format!("0x{:0>64}", FAKE_OWNER[2..].to_lowercase());
    json!({ FAKE_EXEC: { "code": code, "stateDiff": { slot0: owner } } })
}

/// arcdry.simulate()'s tx object: from FAKE_OWNER to FAKE_EXEC, data, gas 30M.
pub fn tx_obj(calldata: &[u8]) -> Value {
    json!({
        "from": FAKE_OWNER,
        "to": FAKE_EXEC,
        "data": format!("0x{}", hex::encode(calldata)),
        "gas": format!("0x{:x}", SIM_GAS),
    })
}

/// The exact eth_call params arcdry sends: [tx, block, override].
pub fn eth_call_params(calldata: &[u8], block: &str, code: &str) -> Value {
    json!([tx_obj(calldata), block, override_obj(code)])
}

#[derive(Debug, Clone, PartialEq)]
pub enum Reading {
    /// run() returned: profit in wei
    Ok {
        profit_wei: u128,
    },
    /// CallFailed(index, reason): index, label, decoded reason text (string or raw hex)
    CallFailed {
        idx: usize,
        label: String,
        text: String,
        is_string: bool,
    },
    NoProfit {
        have: u128,
        need: u128,
    },
    Guard,
    /// Error(string) straight from run()
    ErrorString(String),
    Other(String),
}

/// Decode a revert error object the way arcdry.explain_revert and arcwatch2.run_probe do.
pub fn read_revert(err: &Value, labels: &[String]) -> Reading {
    let data = err.get("data").and_then(Value::as_str).unwrap_or("");
    let Ok(b) = hex::decode(data.trim_start_matches("0x")) else {
        return Reading::Other(truncate(&err.to_string(), 200).to_string());
    };
    if b.len() >= 4 {
        let sel = &b[..4];
        if sel == SEL_CALL_FAILED {
            if let Ok((idx, reason)) = abi::decode_uint_bytes(&b[4..]) {
                let idx = usize::try_from(idx).unwrap_or(usize::MAX);
                let label = labels
                    .get(idx)
                    .cloned()
                    .unwrap_or_else(|| format!("call #{idx}"));
                let (text, is_string) = if reason.len() >= 4 && reason[..4] == SEL_ERROR_STRING {
                    match abi::decode_string(&reason[4..]) {
                        Ok(s) => (s, true),
                        Err(_) => (truncate(&hex::encode(&reason), 60).to_string(), false),
                    }
                } else {
                    (truncate(&hex::encode(&reason), 80).to_string(), false)
                };
                return Reading::CallFailed {
                    idx,
                    label,
                    text,
                    is_string,
                };
            }
        } else if sel == SEL_NO_PROFIT {
            if let Ok((have, need)) = abi::decode_uint_uint(&b[4..]) {
                return Reading::NoProfit { have, need };
            }
        } else if sel == SEL_NOT_OWNER || sel == SEL_BAD_CALLBACK {
            return Reading::Guard;
        } else if sel == SEL_ERROR_STRING {
            if let Ok(s) = abi::decode_string(&b[4..]) {
                return Reading::ErrorString(s);
            }
        }
    }
    Reading::Other(truncate(&err.to_string(), 200).to_string())
}

/// arcdry.explain_revert text for a non-ok reading.
pub fn explain(r: &Reading) -> String {
    match r {
        Reading::Ok { .. } => "ok".to_string(),
        Reading::CallFailed {
            idx,
            label,
            text,
            is_string,
        } => {
            let why = if *is_string {
                format!(" \"{text}\"")
            } else if text.is_empty() {
                String::new()
            } else {
                format!(" (raw {text})")
            };
            format!("call #{idx} FAILED = {label}{why}")
        }
        Reading::NoProfit { have, need } => format!(
            "ran all calls but ended with {:.5} WETH, needed {:.5} (loan + min profit)",
            wei_f(*have),
            wei_f(*need)
        ),
        Reading::Guard => {
            "contract guard tripped (test harness problem, not the trade)".to_string()
        }
        Reading::ErrorString(s) => format!("revert \"{s}\""),
        Reading::Other(s) => format!("revert: {s}"),
    }
}

/// arcwatch2.burn_no(label): the number after '#'.
pub fn burn_no(label: &str) -> Option<u64> {
    let after = label.split('#').nth(1)?;
    after.split_whitespace().next()?.parse().ok()
}

#[derive(Debug, Clone, PartialEq)]
pub struct Class {
    /// OPEN / CLOSED / OTHER as arcwatch2.classify, plus the short cause the brief asks for
    pub cls: &'static str,
    pub cause: String,
    pub allowed: u64,
    pub note: String,
}

/// What arcwatch2.classify concludes from ONE probe of size k (it does not re-probe here).
pub fn classify_one(r: &Reading, k: u64) -> Class {
    match r {
        Reading::Ok { .. } => Class {
            cls: "OPEN",
            cause: "all burns pass".into(),
            allowed: k,
            note: "all burns pass".into(),
        },
        Reading::CallFailed { label, text, .. } => {
            let m = burn_no(label);
            let low = text.to_lowercase();
            let cause = if low.contains("limit") {
                "Daily limit exceeded"
            } else if low.contains("maximum") {
                "Amount exceeds maximum"
            } else {
                "other"
            };
            match m {
                Some(1) if cause != "other" => Class {
                    cls: "CLOSED",
                    cause: cause.into(),
                    allowed: 0,
                    note: text.clone(),
                },
                Some(m) if cause != "other" => Class {
                    cls: "OPEN",
                    cause: cause.into(),
                    allowed: m - 1,
                    note: format!("burn #{m} says {text:?}"),
                },
                _ => Class {
                    cls: "OTHER",
                    cause: "other".into(),
                    allowed: 0,
                    note: format!("{label}: {text}"),
                },
            }
        }
        Reading::NoProfit { .. } => Class {
            cls: "OTHER",
            cause: "NoProfit".into(),
            allowed: 0,
            note: explain(r),
        },
        other => Class {
            cls: "OTHER",
            cause: "other".into(),
            allowed: 0,
            note: explain(other),
        },
    }
}

pub fn wei_f(w: u128) -> f64 {
    w as f64 / E18 as f64
}

/// Python's `{x:,.2f}`: fixed 2 decimals with thousands separators.
pub fn commas_2(x: f64) -> String {
    let s = format!("{:.2}", x.abs());
    let (int, frac) = s.split_once('.').unwrap_or((&s, "00"));
    let mut out = String::new();
    for (i, ch) in int.chars().enumerate() {
        if i > 0 && (int.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    format!("{}{out}.{frac}", if x < 0.0 { "-" } else { "" })
}

pub fn commas_u(x: u64) -> String {
    let s = x.to_string();
    let mut out = String::new();
    for (i, ch) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

/// Shape of a run() calldata as arcdry would describe it: burn count, single-call mode, labels.
pub struct Shape {
    pub k: u64,
    pub single: bool,
    pub labels: Vec<String>,
    pub loan: u128,
}

pub fn shape_of(run: &abi::Run) -> Result<Shape> {
    let burns: Vec<&Call> = run
        .calls
        .iter()
        .filter(|c| c.data.len() >= 4 && c.data[..4] == SEL_REDEEM)
        .collect();
    if burns.is_empty() {
        return Err(anyhow!("calldata holds no redeem burn call"));
    }
    let per = REACTOR_PER_BURN * E18;
    let (k, single) = if burns.len() == 1 {
        let amt = abi::decode_uint(burns[0].data.get(4..).unwrap_or(&[]))?;
        if amt == per {
            (1, false)
        } else {
            (
                u64::try_from(amt / per).map_err(|_| anyhow!("burn amount too large"))?,
                true,
            )
        }
    } else {
        (burns.len() as u64, false)
    };
    Ok(Shape {
        k,
        single,
        labels: trade::labels_for(&run.calls),
        loan: run.amount,
    })
}

pub struct SimResult {
    pub line: String,
    pub reading: Reading,
    pub class: Class,
}

/// arcdry.simulate() for a prebuilt calldata. `model` = (w_in, w_out) from the plan when the state is known.
pub async fn simulate(
    rpc: &Rpc,
    calldata: &[u8],
    block: &str,
    code: &str,
    px: f64,
    model: Option<(u128, u128)>,
    estimate_gas: bool,
) -> Result<SimResult> {
    let run = abi::decode_run(&SEL_RUN, calldata)?;
    let shape = shape_of(&run)?;
    let mode = if shape.single {
        "one call "
    } else {
        "per-100k "
    };
    let head = format!(
        "{:>4} burns ({}k Reactor, {mode}): loan {:.4} WETH",
        shape.k,
        shape.k * 100,
        wei_f(shape.loan)
    );
    let params = eth_call_params(calldata, block, code);
    let reading = match rpc.raw("eth_call", params.clone()).await? {
        Outcome::Ok(Value::String(s)) => {
            let b = hex::decode(s.trim_start_matches("0x")).context("eth_call result hex")?;
            Reading::Ok {
                profit_wei: abi::decode_uint(&b)?,
            }
        }
        Outcome::Ok(other) => Reading::Other(format!(
            "non-string result {}",
            truncate(&other.to_string(), 100)
        )),
        Outcome::Revert(e) => read_revert(&e, &shape.labels),
    };
    let class = classify_one(&reading, shape.k);
    let line = match &reading {
        Reading::Ok { profit_wei } => {
            let profit = wei_f(*profit_wei);
            let model_s = match model {
                Some((w_in, w_out)) => {
                    format!("{:.5}", (w_out as i128 - w_in as i128) as f64 / E18 as f64)
                }
                None => "n/a".to_string(),
            };
            // arcdry.simulate() follows a successful call with eth_estimateGas; arcwatch2.run_probe does not
            let gas = if estimate_gas {
                match rpc.raw("eth_estimateGas", params).await {
                    Ok(Outcome::Ok(Value::String(g))) => {
                        match u64::from_str_radix(g.trim_start_matches("0x"), 16) {
                            Ok(v) => format!(", gas {}", commas_u(v)),
                            Err(_) => String::new(),
                        }
                    }
                    _ => String::new(),
                }
            } else {
                String::new()
            };
            format!(
                "{head} -> OK, profit {profit:.5} WETH = ${} before gas (model said {model_s}){gas}",
                commas_2(profit * px)
            )
        }
        r => format!("{head} -> {}", explain(r)),
    };
    Ok(SimResult {
        line,
        reading,
        class,
    })
}

/// arcwatch2.classify(res): probe 300/100/50 until one is not "thin", then read the result; when burn #m
/// (m > 1) hit the limit, re-probe with m-1 burns for the profit.
pub async fn classify_state(
    rpc: &Rpc,
    st: &State,
    p: &trade::Params,
    block: &str,
    code: &str,
) -> Result<Class> {
    let fake = abi::parse_address(FAKE_EXEC)?;
    let mut first: Option<(SimResult, u64)> = None;
    for k in KS {
        if let Some(b) = trade::build(k, st, p, &fake, 1, None, false)? {
            let r = simulate(
                rpc,
                &b.run_data,
                block,
                code,
                st.eth_usd,
                Some((b.w_in, b.w_out)),
                false,
            )
            .await?;
            first = Some((r, k));
            break;
        }
    }
    let Some((r, _k)) = first else {
        return Ok(Class {
            cls: "OTHER",
            cause: "other".into(),
            allowed: 0,
            note: "pools too thin".into(),
        });
    };
    let mut c = r.class;
    if c.cls == "OPEN" && c.allowed > 0 && !matches!(r.reading, Reading::Ok { .. }) {
        if let Some(b) = trade::build(c.allowed, st, p, &fake, 1, None, false)? {
            let r2 = simulate(
                rpc,
                &b.run_data,
                block,
                code,
                st.eth_usd,
                Some((b.w_in, b.w_out)),
                false,
            )
            .await?;
            if let Reading::Ok { profit_wei } = r2.reading {
                c.note = format!("{} | profit {:.5} WETH", c.note, wei_f(profit_wei));
            }
        }
    }
    Ok(c)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call_failed(idx: u128, msg: &str) -> Value {
        // CallFailed(idx, Error(string)(msg)) as arcwatch2.selftest builds it
        let mut reason = SEL_ERROR_STRING.to_vec();
        reason.extend_from_slice(&[0u8; 31]);
        reason.push(0x20);
        reason.extend_from_slice(&[0u8; 16]);
        reason.extend_from_slice(&(msg.len() as u128).to_be_bytes());
        reason.extend_from_slice(msg.as_bytes());
        reason.extend(std::iter::repeat_n(0u8, (32 - msg.len() % 32) % 32));
        let mut b = SEL_CALL_FAILED.to_vec();
        b.extend_from_slice(&[0u8; 16]);
        b.extend_from_slice(&idx.to_be_bytes());
        b.extend_from_slice(&[0u8; 31]);
        b.push(0x40);
        b.extend_from_slice(&[0u8; 16]);
        b.extend_from_slice(&(reason.len() as u128).to_be_bytes());
        b.extend_from_slice(&reason);
        b.extend(std::iter::repeat_n(0u8, (32 - reason.len() % 32) % 32));
        json!({"code": 3, "message": "execution reverted", "data": format!("0x{}", hex::encode(b))})
    }

    #[test]
    fn classify_like_arcwatch2_selftest() {
        let labels: Vec<String> = (0..55)
            .map(|i| match i {
                0 => "approve WETH to router".to_string(),
                1 => "buy Reactor (WETH>VIRTUAL>Reactor)".to_string(),
                2 => "approve Reactor to redeem".to_string(),
                53 => "approve ARC to router".to_string(),
                54 => "sell ARC for WETH".to_string(),
                n => format!("redeem burn #{} of 50", n - 2),
            })
            .collect();
        let r = read_revert(&call_failed(3, "Daily limit exceeded"), &labels);
        assert_eq!(
            explain(&r),
            "call #3 FAILED = redeem burn #1 of 50 \"Daily limit exceeded\""
        );
        let c = classify_one(&r, 50);
        assert_eq!(
            (c.cls, c.allowed, c.cause.as_str()),
            ("CLOSED", 0, "Daily limit exceeded")
        );
        let r = read_revert(&call_failed(2 + 11, "Amount exceeds maximum"), &labels);
        let c = classify_one(&r, 50);
        assert_eq!(
            (c.cls, c.allowed, c.cause.as_str()),
            ("OPEN", 10, "Amount exceeds maximum")
        );
        assert_eq!(c.note, "burn #11 says \"Amount exceeds maximum\"");
        let r = read_revert(&call_failed(1, "SOMETHING ELSE"), &labels);
        let c = classify_one(&r, 50);
        assert_eq!((c.cls, c.allowed), ("OTHER", 0));
        assert_eq!(c.note, "buy Reactor (WETH>VIRTUAL>Reactor): SOMETHING ELSE");
        let c = classify_one(&Reading::Ok { profit_wei: 5 }, 300);
        assert_eq!((c.cls, c.allowed), ("OPEN", 300));
        // NoProfit(have, need)
        let mut b = SEL_NO_PROFIT.to_vec();
        b.extend_from_slice(&[0u8; 16]);
        b.extend_from_slice(&(E18 / 2).to_be_bytes());
        b.extend_from_slice(&[0u8; 16]);
        b.extend_from_slice(&E18.to_be_bytes());
        let r = read_revert(
            &json!({"code": 3, "data": format!("0x{}", hex::encode(b))}),
            &labels,
        );
        assert_eq!(
            explain(&r),
            "ran all calls but ended with 0.50000 WETH, needed 1.00000 (loan + min profit)"
        );
        assert_eq!(classify_one(&r, 50).cause, "NoProfit");
        let r = read_revert(
            &json!({"code": 3, "message": "execution reverted"}),
            &labels,
        );
        assert!(matches!(r, Reading::Other(_)));
    }

    #[test]
    fn python_number_formats() {
        assert_eq!(commas_2(1234567.891), "1,234,567.89");
        assert_eq!(commas_2(0.5), "0.50");
        assert_eq!(commas_2(999.999), "1,000.00");
        assert_eq!(commas_u(8_888_888), "8,888,888");
        assert_eq!(burn_no("redeem burn #7 of 50"), Some(7));
        assert_eq!(burn_no("sell ARC for WETH"), None);
    }

    #[test]
    fn override_and_tx_match_arcdry() {
        let ov = override_obj("0x6080");
        assert_eq!(
            ov[FAKE_EXEC]["stateDiff"][format!("0x{}", "00".repeat(32))],
            "0x0000000000000000000000001111111111111111111111111111111111111111"
        );
        let tx = tx_obj(&[1, 2]);
        assert_eq!(tx["gas"], "0x1c9c380");
        assert_eq!(tx["from"], FAKE_OWNER);
        assert_eq!(tx["to"], FAKE_EXEC);
        assert_eq!(tx["data"], "0x0102");
        let code = deployed_bytecode(EMBEDDED_ARTIFACT).unwrap();
        assert_eq!((code.len() - 2) / 2, 3225);
    }
}
