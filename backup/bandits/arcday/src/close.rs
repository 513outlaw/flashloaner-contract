//! The live ARC reset-race closer — a faithful Rust port of arcclose.py's run()/live_setup/presend/resend/spray.
//!
//! SAFE BY DEFAULT: this sends NOTHING unless invoked with `close --live --confirm SEND_REAL`, and even then
//! setting the env var NO_FIRE makes it a full dry rehearsal (every read/build/sign runs, nothing is broadcast).
//! The trade carries ArcExec's on-chain minProfit, so a losing fire reverts for gas only (cents).

use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value};
use sha3::{Digest, Keccak256};

use crate::abi;
use crate::config::*;
use crate::rpc::{Outcome, Rpc};
use crate::sign::Signer;
use crate::sim;
use crate::trade::{self, Params, State};

const BLOCK_S: i64 = 2;
const CHAIN_ID: u64 = 8453;
const DAILY_SLOT_BASE: u64 = 8; // ARCBaseMigration: dailyMigrations mapping at storage slot 8 (checked on-chain)

// arcclose SEND_RPCS / QUOTE_RPCS.
fn send_rpcs() -> Vec<String> {
    vec![
        "https://mainnet-sequencer.base.org".to_string(),
        "https://mainnet.base.org".to_string(),
    ]
}
fn quote_rpcs() -> Vec<String> {
    let mut v = Vec::new();
    if let Some(u) = env_value("ARC_PROBE_RPC") {
        v.push(u);
    } else if let Some(p) = env_value("ARC_PROBE_RPC_FILE") {
        if let Ok(s) = std::fs::read_to_string(&p) {
            if let Some(line) = s.lines().next() {
                let line = line.trim();
                if !line.is_empty() {
                    v.push(line.to_string());
                }
            }
        }
    }
    v.push("https://mainnet-preconf.base.org".to_string());
    v.push("https://mainnet.base.org".to_string());
    v
}

pub struct CloseCfg {
    pub burns: u64,
    pub min_profit_usd: f64,
    pub tip_gwei: f64,
    pub gas_limit: u64,
    pub before_s: f64,
    pub after_s: f64,
    pub probe_every_s: f64,
    pub presend: bool,
    pub presend_at_s: f64,
    pub presend_blocks: u64,
    pub presend_tries: u32,
    pub resend: bool,
    pub resend_every_s: f64,
    pub resend_until_s: f64,
    pub spray: bool,
    pub spray_offsets: Vec<f64>,
    pub spray_tip_gwei: f64,
    pub max_fires: u32,
}

impl CloseCfg {
    pub fn from_env() -> Self {
        let f = |k: &str, d: f64| {
            std::env::var(k)
                .ok()
                .and_then(|s| s.trim().parse().ok())
                .unwrap_or(d)
        };
        let u = |k: &str, d: u64| {
            std::env::var(k)
                .ok()
                .and_then(|s| s.trim().parse().ok())
                .unwrap_or(d)
        };
        let b = |k: &str, d: bool| {
            std::env::var(k)
                .map(|s| s.trim() == "1")
                .unwrap_or(d)
        };
        let offsets: Vec<f64> = std::env::var("ARC_SPRAY_OFFSETS")
            .unwrap_or_else(|_| "-1.5,-0.7".to_string())
            .split(',')
            .filter_map(|x| x.trim().parse::<f64>().ok())
            .take(3)
            .collect();
        CloseCfg {
            burns: u("ARC_BURNS", 50),
            min_profit_usd: f("ARC_MIN_PROFIT_USD", 15.0),
            tip_gwei: f("ARC_TIP_GWEI", 2.0),
            gas_limit: u("ARC_GAS_LIMIT", 9_000_000),
            before_s: f("ARC_BEFORE_S", 3.0),
            after_s: f("ARC_AFTER_S", 90.0),
            probe_every_s: f("ARC_PROBE_EVERY_S", 0.25),
            presend: b("ARC_PRESEND", true),
            presend_at_s: f("ARC_PRESEND_AT_S", 25.0),
            presend_blocks: u("ARC_PRESEND_BLOCKS", 5),
            presend_tries: u("ARC_PRESEND_TRIES", 5) as u32,
            resend: b("ARC_RESEND", true),
            resend_every_s: f("ARC_RESEND_EVERY_S", 2.0),
            resend_until_s: f("ARC_RESEND_UNTIL_S", 300.0),
            spray: b("ARC_SPRAY", false),
            spray_offsets: offsets,
            spray_tip_gwei: f("ARC_SPRAY_TIP_GWEI", 0.5),
            max_fires: u("ARC_MAX_FIRES", 2) as u32,
        }
    }
}

// ---------- pure helpers (unit-tested against arcclose.selftest's on-chain-verified vectors) ----------

fn keccak(data: &[u8]) -> [u8; 32] {
    let out = Keccak256::digest(data);
    let mut r = [0u8; 32];
    r.copy_from_slice(&out);
    r
}

/// storage slot of dailyMigrations[day] (Solidity mapping at slot DAILY_SLOT_BASE).
pub fn daily_slot(day: u64) -> [u8; 32] {
    let mut buf = [0u8; 64];
    buf[24..32].copy_from_slice(&day.to_be_bytes()); // day as uint256 (fits in low 8 bytes)
    buf[56..64].copy_from_slice(&DAILY_SLOT_BASE.to_be_bytes());
    keccak(&buf)
}

/// 32 bytes -> minimal lowercase 0x-hex, like Python hex(int) (no leading zeros, at least "0x0").
pub fn slot_hex(b: &[u8; 32]) -> String {
    let full: String = b.iter().map(|x| format!("{x:02x}")).collect();
    let t = full.trim_start_matches('0');
    if t.is_empty() {
        "0x0".to_string()
    } else {
        format!("0x{t}")
    }
}

/// First block whose timestamp >= target_ts, from a known (number, timestamp) on Base's fixed 2 s clock.
pub fn first_block_at(n: u64, ts: i64, target: i64) -> (u64, i64) {
    let x = target - ts;
    let k = if x <= 0 { 0 } else { (x + BLOCK_S - 1) / BLOCK_S };
    ((n as i64 + k) as u64, ts + k * BLOCK_S)
}

/// Next 00:00:00 UTC as a unix timestamp (strictly in the future).
pub fn next_midnight() -> i64 {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    (now / 86400 + 1) * 86400
}

fn unused_pred(day: u64) -> Value {
    json!({"type":"storage","params":{"address":REDEEM.to_lowercase(),"slot":slot_hex(&daily_slot(day)),"op":"=","value":"0x0"}})
}

pub fn presend_preds(first: u64, upper: u64, day: Option<u64>) -> Value {
    let mut p = vec![
        json!({"type":"block_number","params":{"op":">=","value":format!("0x{first:x}")}}),
        json!({"type":"block_number","params":{"op":"<=","value":format!("0x{upper:x}")}}),
    ];
    if let Some(d) = day {
        p.push(unused_pred(d));
    }
    Value::Array(p)
}

pub fn resend_preds(upper: u64, day: u64) -> Value {
    Value::Array(vec![
        json!({"type":"block_number","params":{"op":"<=","value":format!("0x{upper:x}")}}),
        unused_pred(day),
    ])
}

/// Absolute send times for spray copies; only offsets inside the reset block's (-2 s, 0] window are kept.
pub fn spray_plan(first_ts: f64, offsets: &[f64]) -> Vec<f64> {
    offsets
        .iter()
        .filter(|&&o| -(BLOCK_S as f64) < o && o <= 0.0)
        .map(|&o| first_ts + o)
        .collect()
}

fn min_profit_wei(usd: f64, eth_usd: f64) -> u128 {
    (usd / eth_usd * 1e18) as u128
}

// ---------- small runtime helpers ----------

fn now_f() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}

fn hms(secs: i64) -> String {
    let s = secs.rem_euclid(86400);
    format!("{:02}:{:02}:{:02}", s / 3600, (s % 3600) / 60, s % 60)
}

fn log(msg: &str) {
    println!("[{} UTC] {}", hms(now_f() as i64), msg);
}

fn short(e: &anyhow::Error) -> String {
    let s = format!("{e:#}");
    s.chars().take(120).collect()
}

async fn call_str(rpc: &Rpc, method: &str, params: Value) -> Result<String> {
    match rpc.raw(method, params).await? {
        Outcome::Ok(Value::String(s)) => Ok(s),
        Outcome::Ok(v) => Err(anyhow!("{method}: non-string result {v}")),
        Outcome::Revert(e) => Err(anyhow!("{method} reverted: {e}")),
    }
}

fn hx_u64(s: &str) -> Result<u64> {
    u64::from_str_radix(s.trim_start_matches("0x"), 16).with_context(|| format!("bad hex u64 {s}"))
}
fn hx_u128(s: &str) -> Result<u128> {
    u128::from_str_radix(s.trim_start_matches("0x"), 16).with_context(|| format!("bad hex u128 {s}"))
}

async fn get_receipt(rpc: &Rpc, h: &str) -> Option<Value> {
    match rpc.raw("eth_getTransactionReceipt", json!([h])).await {
        Ok(Outcome::Ok(v)) if v.is_object() => Some(v),
        _ => None,
    }
}
async fn receipt_landed(rpc: &Rpc, h: &str) -> bool {
    get_receipt(rpc, h).await.is_some()
}
async fn receipt_won(rpc: &Rpc, h: &str) -> bool {
    get_receipt(rpc, h)
        .await
        .map(|r| r.get("status").and_then(Value::as_str) == Some("0x1"))
        .unwrap_or(false)
}
async fn receipt_full(rpc: &Rpc, h: &str) -> Option<(u64, u64, bool)> {
    let r = get_receipt(rpc, h).await?;
    let bn = hx_u64(r.get("blockNumber")?.as_str()?).ok()?;
    let idx = hx_u64(r.get("transactionIndex")?.as_str()?).ok()?;
    let ok = r.get("status").and_then(Value::as_str) == Some("0x1");
    Some((bn, idx, ok))
}

fn env_value(key: &str) -> Option<String> {
    if let Ok(v) = std::env::var(key) {
        let v = v.trim().to_string();
        if !v.is_empty() {
            return Some(v);
        }
    }
    for p in [".env", "arc/.env"] {
        if let Ok(txt) = std::fs::read_to_string(p) {
            for line in txt.lines() {
                let line = line.trim();
                if line.starts_with('#') {
                    continue;
                }
                if let Some((k, v)) = line.split_once('=') {
                    if k.trim() == key {
                        let v = v.trim().trim_matches('"');
                        if !v.is_empty() {
                            return Some(v.to_string());
                        }
                    }
                }
            }
        }
    }
    None
}

/// The signing key, from ARC_PRIVATE_KEY (env/.env) or ARC_KEY_FILE (a path to a key file). Never logged.
fn load_private_key() -> Option<String> {
    if let Some(k) = env_value("ARC_PRIVATE_KEY") {
        return Some(k);
    }
    let path = env_value("ARC_KEY_FILE")?;
    let s = std::fs::read_to_string(&path).ok()?;
    let s = s.trim().to_string();
    if s.is_empty() {
        None
    } else {
        Some(s)
    }
}

async fn live_setup(setup: &Rpc) -> Result<(Signer, [u8; 20])> {
    let key = load_private_key()
        .ok_or_else(|| anyhow!("live mode needs ARC_PRIVATE_KEY or ARC_KEY_FILE (env or .env). Nothing sent."))?;
    let exec_s = env_value("ARC_EXEC")
        .ok_or_else(|| anyhow!("live mode needs ARC_EXEC (env or .env). Nothing sent."))?;
    let signer = Signer::from_key(&key)?; // key is never logged
    let exec = abi::parse_address(&exec_s)?;
    let exec_hex = abi::addr_hex(&exec);

    let code = call_str(setup, "eth_getCode", json!([exec_hex, "latest"])).await?;
    if code.trim_start_matches("0x").len() < 100 {
        return Err(anyhow!("no contract code at ARC_EXEC {exec_hex}. Nothing sent."));
    }
    let slot0 = call_str(setup, "eth_getStorageAt", json!([exec_hex, "0x0", "latest"])).await?;
    let raw = slot0.trim_start_matches("0x");
    let owner = format!("0x{}", &raw[raw.len().saturating_sub(40)..]);
    if owner.to_lowercase() != signer.address_hex().to_lowercase() {
        return Err(anyhow!(
            "ArcExec owner {owner} is not this key's address {}. Nothing sent.",
            signer.address_hex()
        ));
    }
    Ok((signer, exec))
}

// ---------- the main loop ----------

pub async fn run_closer(target_ts: i64, live: bool, no_fire: bool, cfg: &CloseCfg) -> Result<()> {
    let quote = Rpc::new(quote_rpcs())?;
    let send = Rpc::new(send_rpcs())?; // plain eth_sendRawTransaction (tries both)
    let vsend = Rpc::new(vec![send_rpcs()[0].clone()])?; // base_sendRawTransactionValidity -> sequencer
    let setup_rpc = Rpc::new([quote_rpcs(), send_rpcs()].concat())?;
    let params = Params::default();
    let code = sim::deployed_bytecode(sim::EMBEDDED_ARTIFACT)?;

    let (signer, exec) = if live {
        let (s, e) = live_setup(&setup_rpc).await?;
        log(&format!(
            "live setup OK: executor {}, signer {} (key never printed)",
            abi::addr_hex(&e),
            s.address_hex()
        ));
        (Some(s), e)
    } else {
        (None, abi::parse_address(FAKE_EXEC)?)
    };

    let mode = if live && !no_fire {
        format!("LIVE (up to {} shots)", cfg.max_fires)
    } else {
        "SIM ONLY (sends nothing)".to_string()
    };
    log(&format!(
        "arcrs close | {} | target {} UTC | probe {}s from -{}s to +{}s | burns {} | spray {}",
        mode,
        hms(target_ts),
        cfg.probe_every_s,
        cfg.before_s,
        cfg.after_s,
        cfg.burns,
        if cfg.spray {
            format!("ON {:?} @{}gwei", cfg.spray_offsets, cfg.spray_tip_gwei)
        } else {
            "OFF".to_string()
        }
    ));

    let t0 = target_ts as f64;
    let day = (target_ts / 86400) as u64;

    let mut px = quote.eth_usd().await;
    let mut st: Option<State> = None;
    let mut last_state = 0.0f64;
    let mut base_fee: Option<u128> = None;
    let mut opened_at: Option<i64> = None;
    let mut fires: u32 = 0;
    let mut last_prep = 0.0f64;

    let mut pre_tried = false;
    let mut pre_tries: u32 = 0;
    let mut pre_last_try = 0.0f64;
    let mut pre: Option<(String, u64)> = None; // (hash, first_block)

    let mut rs_active = live && cfg.resend;
    let mut rs_hashes: Vec<String> = Vec::new();
    let mut rs_nonce: Option<u64> = None;
    let mut rs_last = 0.0f64;
    let mut rs_sent: u32 = 0;
    let mut rs_refused: u32 = 0;
    let mut rs_done = String::new();
    let spray_hashes: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));

    loop {
        let now = now_f();
        let dt = now - t0;
        if dt > cfg.after_s && (!rs_active || !rs_done.is_empty() || dt > cfg.resend_until_s + 5.0) {
            break;
        }

        // ---------------- PRESEND (once, retried up to presend_tries) ----------------
        if live
            && cfg.presend
            && !pre_tried
            && dt >= -cfg.presend_at_s
            && dt < -cfg.before_s
            && now - pre_last_try >= 1.0
        {
            pre_last_try = now;
            pre_tries += 1;
            let sg = signer.as_ref().unwrap();
            match do_presend(
                &quote,
                &vsend,
                sg,
                &exec,
                target_ts,
                day,
                cfg,
                no_fire,
                spray_hashes.clone(),
            )
            .await
            {
                Ok(out) => {
                    pre_tried = true;
                    px = out.px;
                    base_fee = Some(out.base_fee);
                    st = Some(out.st);
                    rs_nonce = out.nonce_for_resend;
                    for h in out.hashes {
                        if !rs_hashes.contains(&h) {
                            rs_hashes.push(h);
                        }
                    }
                    pre = out.pre;
                }
                Err(e) => {
                    if pre_tries < cfg.presend_tries {
                        log(&format!(
                            "PRESEND try {}/{} failed: {} -> retrying in 1 s",
                            pre_tries,
                            cfg.presend_tries,
                            short(&e)
                        ));
                    } else {
                        pre_tried = true;
                        log(&format!(
                            "PRESEND error: {} -> normal fire-on-open stays armed",
                            short(&e)
                        ));
                    }
                }
            }
        }

        // ---------------- RESEND (after reset, till prevented) ----------------
        if rs_active && rs_done.is_empty() && dt >= 0.0 && now - rs_last >= cfg.resend_every_s {
            rs_last = now;
            // pick up any spray-copy hashes
            if let Ok(mut sh) = spray_hashes.lock() {
                for h in sh.drain(..) {
                    if !rs_hashes.contains(&h) {
                        rs_hashes.push(h);
                    }
                }
            }
            if let Err(e) = resend_step(
                &quote,
                &vsend,
                &send,
                signer.as_ref().unwrap(),
                &exec,
                &params,
                day,
                px,
                base_fee,
                cfg,
                no_fire,
                dt,
                &mut st,
                &mut last_state,
                &mut rs_hashes,
                &mut rs_nonce,
                &mut rs_sent,
                &mut rs_refused,
                &mut rs_done,
            )
            .await
            {
                log(&format!("RESEND error: {}", short(&e)));
            }
            if !rs_done.is_empty() {
                log(&format!("RESEND LOOP DONE after {} sends: {}", rs_sent, rs_done));
            }
        }

        // ---------------- WAITING ----------------
        if dt < -cfg.before_s {
            if now - last_prep > 5.0 {
                last_prep = now;
                if let Ok(s2) = quote.state().await {
                    st = Some(s2);
                }
                px = quote.eth_usd().await;
                let left = (-dt) as i64;
                let arc = st.as_ref().map(|s| s.arc_bal / E18).unwrap_or(0);
                log(&format!(
                    "waiting: {}h{:02}m{:02}s to target | ETH ${:.0} | redeem holds {} ARC",
                    left / 3600,
                    (left % 3600) / 60,
                    left % 60,
                    px,
                    arc
                ));
            }
            tokio::time::sleep(Duration::from_secs_f64((-dt - cfg.before_s).clamp(0.05, 1.0))).await;
            continue;
        }

        // ---------------- PROBE / FIRE-ON-OPEN ----------------
        let t_probe = now_f();
        if st.is_none() || now_f() - last_state > 1.0 {
            if let Ok(s2) = quote.state().await {
                st = Some(s2);
                last_state = now_f();
            }
        }
        if let Some(s2) = st.clone() {
            match sim::classify_state(&quote, &s2, &params, "latest", &code).await {
                Ok(c) => {
                    let ms = ((now_f() - t0) * 1000.0) as i64;
                    if c.cls == "OPEN" && opened_at.is_none() {
                        opened_at = Some(ms);
                        log(&format!("OPEN at {ms} ms | {} burns allowed | {}", c.allowed, c.note));
                        // our own landed already? then stop firing
                        let mut ours_landed = false;
                        for h in rs_hashes.clone() {
                            let got = if cfg.spray {
                                receipt_won(&quote, &h).await
                            } else {
                                receipt_landed(&quote, &h).await
                            };
                            if got {
                                ours_landed = true;
                                break;
                            }
                        }
                        if ours_landed {
                            fires = cfg.max_fires;
                        }
                        if let Some((h, _)) = &pre {
                            if receipt_landed(&quote, h).await {
                                log("PRESEND already landed -> no fallback shot");
                                fires = cfg.max_fires;
                            }
                        }
                        if live && !no_fire && fires < cfg.max_fires && c.allowed > 0 {
                            let sg = signer.as_ref().unwrap();
                            let nonce = hx_u64(
                                &call_str(
                                    &quote,
                                    "eth_getTransactionCount",
                                    json!([sg.address_hex(), "latest"]),
                                )
                                .await?,
                            )?
                            .saturating_sub(fires as u64);
                            let k = c.allowed.min(cfg.burns);
                            let mp = min_profit_wei(cfg.min_profit_usd, px);
                            if let Some(b) = trade::build(k, &s2, &params, &exec, mp, None, false)? {
                                let bf = match base_fee {
                                    Some(v) => v,
                                    None => hx_u128(&call_str(&quote, "eth_gasPrice", json!([])).await?)?,
                                };
                                let raw = sg.sign(
                                    &exec,
                                    &b.run_data,
                                    nonce + fires as u64,
                                    bf,
                                    cfg.tip_gwei,
                                    cfg.gas_limit,
                                    CHAIN_ID,
                                )?;
                                match send.raw("eth_sendRawTransaction", json!([raw])).await {
                                    Ok(Outcome::Ok(Value::String(txh))) => {
                                        fires += 1;
                                        log(&format!("FIRED tx {txh} at {ms} ms, {k} burns"));
                                    }
                                    other => log(&format!("fire send not accepted: {other:?}")),
                                }
                            }
                        }
                    } else if c.cls == "CLOSED" && opened_at.is_some() {
                        log(&format!("closed again at {ms} ms (someone took it)"));
                        opened_at = None;
                    }
                }
                Err(e) => log(&format!("probe error: {}", short(&e))),
            }
        }
        let elapsed = now_f() - t_probe;
        tokio::time::sleep(Duration::from_secs_f64((cfg.probe_every_s - elapsed).max(0.0))).await;
    }

    if let Some((h, first)) = &pre {
        if let Some((bn, idx, ok)) = receipt_full(&quote, h).await {
            log(&format!(
                "PRESEND RESULT: landed in block {bn} ({} blocks after first), index {idx}, {}",
                bn.saturating_sub(*first),
                if ok { "SUCCESS" } else { "REVERTED (gas only)" }
            ));
        } else {
            log("PRESEND RESULT: not included (expired at $0)");
        }
    }
    let _ = rs_active; // (kept for symmetry with arcclose)
    rs_active = false;
    let _ = rs_active;
    log(&format!(
        "done{}",
        match opened_at {
            Some(ms) => format!("; opened at {ms} ms"),
            None => "; never opened in the window".to_string(),
        }
    ));
    Ok(())
}

struct PresendOut {
    px: f64,
    base_fee: u128,
    st: State,
    nonce_for_resend: Option<u64>,
    pre: Option<(String, u64)>,
    hashes: Vec<String>,
}

#[allow(clippy::too_many_arguments)]
async fn do_presend(
    quote: &Rpc,
    vsend: &Rpc,
    sg: &Signer,
    exec: &[u8; 20],
    target_ts: i64,
    day: u64,
    cfg: &CloseCfg,
    no_fire: bool,
    spray_hashes: Arc<Mutex<Vec<String>>>,
) -> Result<PresendOut> {
    let blk = match quote.raw("eth_getBlockByNumber", json!(["latest", false])).await? {
        Outcome::Ok(v) => v,
        Outcome::Revert(e) => return Err(anyhow!("eth_getBlockByNumber reverted: {e}")),
    };
    let n = hx_u64(blk.get("number").and_then(Value::as_str).ok_or_else(|| anyhow!("block has no number"))?)?;
    let ts = hx_u64(blk.get("timestamp").and_then(Value::as_str).ok_or_else(|| anyhow!("block has no timestamp"))?)? as i64;
    let (first, first_ts) = first_block_at(n, ts, target_ts);
    let mut upper = first + cfg.presend_blocks;
    let now2 = now_f();
    if (first_ts as f64) + (cfg.presend_blocks as f64) * (BLOCK_S as f64) - now2 > 55.0 {
        let span = ((55.0 - ((first_ts as f64) - now2)) / BLOCK_S as f64).floor().max(0.0) as u64;
        upper = first + span;
    }

    let st = quote.state().await?;
    let px = quote.eth_usd().await;
    let nonce = hx_u64(&call_str(quote, "eth_getTransactionCount", json!([sg.address_hex(), "pending"])).await?)?;
    let base_fee = hx_u128(&call_str(quote, "eth_gasPrice", json!([])).await?)?;
    let mp = min_profit_wei(cfg.min_profit_usd, px);
    let params = Params::default();

    let mut out = PresendOut {
        px,
        base_fee,
        st: st.clone(),
        nonce_for_resend: Some(nonce),
        pre: None,
        hashes: Vec::new(),
    };

    let Some(b) = trade::build(cfg.burns, &st, &params, exec, mp, None, false)? else {
        log("PRESEND skipped: could not build the trade");
        return Ok(out);
    };
    let raw = sg.sign(exec, &b.run_data, nonce, base_fee, cfg.tip_gwei, cfg.gas_limit, CHAIN_ID)?;

    // spray: pre-sign plain copies (nonce N+i, spray tip) and fire them into the reset block's window
    if cfg.spray {
        let times = spray_plan(first_ts as f64, &cfg.spray_offsets);
        let mut sraws = Vec::new();
        for i in 0..times.len() {
            sraws.push(sg.sign(exec, &b.run_data, nonce + i as u64, base_fee, cfg.spray_tip_gwei, cfg.gas_limit, CHAIN_ID)?);
        }
        let ncopies = times.len();
        let send_clone = Rpc::new(send_rpcs())?;
        let times2 = times.clone();
        let nf = no_fire;
        let t0c = target_ts as f64;
        let sh = spray_hashes.clone();
        tokio::spawn(async move {
            for (i, (rawc, at)) in sraws.into_iter().zip(times2.into_iter()).enumerate() {
                loop {
                    let left = at - now_f();
                    if left <= 0.0 {
                        break;
                    }
                    tokio::time::sleep(Duration::from_secs_f64(if left > 0.06 { left.min(0.05) } else { left.max(0.0) })).await;
                }
                let woke = now_f();
                let h = if nf {
                    None
                } else {
                    match send_clone.raw("eth_sendRawTransaction", json!([rawc])).await {
                        Ok(Outcome::Ok(Value::String(s))) => Some(s),
                        _ => None,
                    }
                };
                if let Some(hh) = &h {
                    if let Ok(mut g) = sh.lock() {
                        g.push(hh.clone());
                    }
                }
                log(&format!(
                    "SPRAY copy {}/{} {} at {} ms (planned {} ms)",
                    i + 1,
                    ncopies,
                    h.map(|x| format!("sent {x}")).unwrap_or_else(|| "not sent (NO_FIRE)".to_string()),
                    ((woke - t0c) * 1000.0) as i64,
                    ((at - t0c) * 1000.0) as i64
                ));
            }
        });
        log(&format!(
            "SPRAY armed{}: {} copies, nonces {}..{}, tip {} gwei (reset block ts {} UTC)",
            if no_fire { " (NO_FIRE, nothing sent)" } else { "" },
            ncopies,
            nonce,
            nonce + ncopies.saturating_sub(1) as u64,
            cfg.spray_tip_gwei,
            hms(first_ts)
        ));
    }

    if no_fire {
        log(&format!(
            "PRESEND (NO_FIRE, not sent): would send nonce {nonce} for blocks {first}..{upper} (first block ts {} UTC; now block {n})",
            hms(first_ts)
        ));
    } else {
        let preds = presend_preds(first, upper, if cfg.resend { Some(day) } else { None });
        match vsend
            .raw("base_sendRawTransactionValidity", json!([raw, {"validity": preds}]))
            .await
        {
            Ok(Outcome::Ok(Value::String(h))) => {
                log(&format!("PRESEND accepted {h} | eligible blocks {first}..{upper} | nonce {nonce}"));
                out.hashes.push(h.clone());
                out.pre = Some((h, first));
            }
            Ok(Outcome::Ok(other)) => log(&format!("PRESEND odd result {other} -> fire-on-open stays armed")),
            Ok(Outcome::Revert(e)) => log(&format!("PRESEND refused by sequencer: {e} -> fire-on-open stays armed")),
            Err(e) => log(&format!("PRESEND send error: {} -> fire-on-open stays armed", short(&e))),
        }
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
async fn resend_step(
    quote: &Rpc,
    vsend: &Rpc,
    send: &Rpc,
    sg: &Signer,
    exec: &[u8; 20],
    params: &Params,
    day: u64,
    px: f64,
    base_fee: Option<u128>,
    cfg: &CloseCfg,
    no_fire: bool,
    dt: f64,
    st: &mut Option<State>,
    last_state: &mut f64,
    rs_hashes: &mut Vec<String>,
    rs_nonce: &mut Option<u64>,
    rs_sent: &mut u32,
    rs_refused: &mut u32,
    rs_done: &mut String,
) -> Result<()> {
    // did one of ours land?
    for h in rs_hashes.clone() {
        if let Some((bn, _, ok)) = receipt_full(quote, &h).await {
            if ok {
                *rs_done = format!("OURS landed in block {bn} SUCCESS tx {h}");
                return Ok(());
            } else if !cfg.spray {
                *rs_done = format!("OURS landed in block {bn} REVERTED (gas only) tx {h}");
                return Ok(());
            }
        }
    }
    // has the allowance been taken?
    let used = hx_u128(
        &call_str(quote, "eth_getStorageAt", json!([REDEEM.to_lowercase(), slot_hex(&daily_slot(day)), "latest"])).await?,
    )?;
    if used > 0 {
        tokio::time::sleep(Duration::from_secs_f64(0.5)).await;
        let mut mine: Option<String> = None;
        for h in rs_hashes.clone() {
            if receipt_won(quote, &h).await {
                mine = Some(h);
                break;
            }
        }
        *rs_done = match mine {
            Some(h) => format!("OURS landed (tx {h})"),
            None => format!("PREVENTED: allowance taken by someone else ({} used) -> stop, cost $0", used / E18),
        };
        return Ok(());
    }
    if dt > cfg.resend_until_s {
        *rs_done = format!("gave up after {:.0} s (allowance still unused)", cfg.resend_until_s);
        return Ok(());
    }

    let head = hx_u64(&call_str(quote, "eth_blockNumber", json!([])).await?)?;
    if rs_nonce.is_none() || cfg.spray {
        *rs_nonce = Some(hx_u64(&call_str(quote, "eth_getTransactionCount", json!([sg.address_hex(), "latest"])).await?)?);
    }
    if st.is_none() || now_f() - *last_state > 1.0 {
        if let Ok(s2) = quote.state().await {
            *st = Some(s2);
            *last_state = now_f();
        }
    }
    let Some(s2) = st.clone() else { return Ok(()) };
    let mp = min_profit_wei(cfg.min_profit_usd, px);
    let Some(b) = trade::build(cfg.burns, &s2, params, exec, mp, None, false)? else {
        return Ok(());
    };
    let bf = match base_fee {
        Some(v) => v,
        None => hx_u128(&call_str(quote, "eth_gasPrice", json!([])).await?)?,
    };
    let raw = sg.sign(exec, &b.run_data, rs_nonce.unwrap(), bf, cfg.tip_gwei, cfg.gas_limit, CHAIN_ID)?;

    if no_fire {
        if *rs_sent % 5 == 0 {
            log(&format!("RESEND (NO_FIRE, not sent) #{}: blocks <= {}, slot unused", *rs_sent + 1, head + 3));
        }
        *rs_sent += 1;
        return Ok(());
    }

    match vsend
        .raw("base_sendRawTransactionValidity", json!([raw, {"validity": resend_preds(head + 3, day)}]))
        .await
    {
        Ok(Outcome::Ok(Value::String(h))) => {
            *rs_sent += 1;
            if !rs_hashes.contains(&h) {
                rs_hashes.push(h);
            }
            if *rs_sent <= 3 || *rs_sent % 10 == 0 {
                log(&format!("RESEND #{} at {} ms | blocks <= {} | nonce {}", *rs_sent, (dt * 1000.0) as i64, head + 3, rs_nonce.unwrap()));
            }
        }
        other => {
            *rs_sent += 1;
            *rs_refused += 1;
            log(&format!("RESEND refused: {other:?}"));
            if *rs_refused >= 3 {
                match send.raw("eth_sendRawTransaction", json!([raw])).await {
                    Ok(Outcome::Ok(Value::String(txh))) => {
                        rs_hashes.push(txh.clone());
                        log(&format!("FALLBACK plain send {txh} at {} ms", (dt * 1000.0) as i64));
                    }
                    e2 => log(&format!("FALLBACK plain send not accepted: {e2:?}")),
                }
                *rs_done = "validity sends refused 3x -> one plain shot sent".to_string();
            }
        }
    }
    Ok(())
}

// ---------- CLI entry ----------

pub async fn close_main(a: &crate::Args) -> Result<()> {
    let cfg = CloseCfg::from_env();
    let live = a.get("live").is_some();
    if live && a.get("confirm") != Some("SEND_REAL") {
        return Err(anyhow!("live mode needs:  close --live --confirm SEND_REAL   (nothing sent)"));
    }
    let no_fire = std::env::var("NO_FIRE").is_ok();

    if let Some(secs) = a.get("now") {
        let after: f64 = secs.parse().context("--now <secs>")?;
        let lead = (cfg.before_s + 1.0).max(
            std::env::var("ARC_NOW_LEAD_S")
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(0.0),
        );
        let target = (now_f() + lead) as i64;
        let mut cfg2 = cfg;
        cfg2.after_s = after;
        return run_closer(target, live, no_fire, &cfg2).await;
    }

    if a.get("allday").is_some() {
        return run_allday(live, no_fire, &cfg).await;
    }

    if a.get("forever").is_some() {
        loop {
            let target = next_midnight();
            if let Err(e) = run_closer(target, live, no_fire, &cfg).await {
                log(&format!("nightly run crashed: {} -> re-arming in 60 s", short(&e)));
            }
            tokio::time::sleep(Duration::from_secs(60)).await;
            log(&format!("nightly loop: re-armed for {} UTC", hms(next_midnight())));
        }
    }

    run_closer(next_midnight(), live, no_fire, &cfg).await
}

// ---------- ALL DAY: every few seconds find the most profitable burn count and fire when it pays ----------

/// Gas for k burns, from real runs: 1 burn ~618k, 50 burns ~1.8M.
fn gas_for(k: u64) -> u64 {
    600_000 + 24_000 * k
}

/// Burn counts tried each round (largest first). ARC_ALLDAY_KS overrides, comma separated.
fn allday_ks() -> Vec<u64> {
    std::env::var("ARC_ALLDAY_KS")
        .unwrap_or_else(|_| "50,40,30,25,20,15,10,7,5,3,2,1".into())
        .split(',')
        .filter_map(|x| x.trim().parse().ok())
        .filter(|k: &u64| *k >= 1 && *k <= 50)
        .collect()
}

pub async fn run_allday(live: bool, no_fire: bool, cfg: &CloseCfg) -> Result<()> {
    let quote = Rpc::new(quote_rpcs())?;
    let send = Rpc::new(send_rpcs())?;
    let setup_rpc = Rpc::new([quote_rpcs(), send_rpcs()].concat())?;
    let params = Params::default();
    let code = sim::deployed_bytecode(sim::EMBEDDED_ARTIFACT)?;
    let fake = abi::parse_address(FAKE_EXEC)?;
    let every = std::env::var("ARC_ALLDAY_EVERY_S").ok().and_then(|s| s.parse().ok()).unwrap_or(2.0f64);
    let ks = allday_ks();
    let (signer, exec) = if live {
        let (s, e) = live_setup(&setup_rpc).await?;
        log(&format!("live setup OK: executor {}, signer {} (key never printed)", abi::addr_hex(&e), s.address_hex()));
        (Some(s), e)
    } else {
        (None, fake)
    };
    log(&format!(
        "arcrs ALL DAY | {} | every {every}s | burn counts {:?} | fires when profit - gas >= ${} | tip {} gwei for 10 min after reset, ARC_DAY_TIP_GWEI (0.02) otherwise",
        if live && !no_fire { "LIVE" } else { "SIM ONLY (sends nothing)" },
        ks,
        cfg.min_profit_usd,
        cfg.tip_gwei
    ));
    let mut last_log = 0.0f64;
    let mut cooldown_until = 0.0f64;
    loop {
        let t = now_f();
        let st = match quote.state().await {
            Ok(s) => s,
            Err(e) => {
                log(&format!("state read failed: {}", short(&e)));
                tokio::time::sleep(Duration::from_secs(5)).await;
                continue;
            }
        };
        let px = st.eth_usd;
        let base_fee = match call_str(&quote, "eth_gasPrice", json!([])).await.and_then(|s| hx_u128(&s)) {
            Ok(v) => v,
            Err(_) => 10_000_000,
        };
        // race tip in the 10 minutes after the 00:00 UTC reset, cheap tip the rest of the day
        let sod = (t as i64).rem_euclid(86400);
        let tip_gwei = if sod < 600 { cfg.tip_gwei } else { std::env::var("ARC_DAY_TIP_GWEI").ok().and_then(|s| s.parse().ok()).unwrap_or(0.02) };
        let gas_price = base_fee as f64 + tip_gwei * 1e9;
        // best (net $, k, profit $) over all burn counts
        let mut best: Option<(f64, u64, f64)> = None;
        let mut why = String::new();
        for &k in &ks {
            let Some(b) = trade::build(k, &st, &params, &fake, 1, None, false)? else { continue };
            match sim::simulate(&quote, &b.run_data, "latest", &code, px, Some((b.w_in, b.w_out)), false).await {
                Ok(r) => match r.reading {
                    sim::Reading::Ok { profit_wei } => {
                        let p_usd = sim::wei_f(profit_wei) * px;
                        let gas_usd = gas_for(k) as f64 * gas_price / 1e18 * px;
                        let net = p_usd - gas_usd;
                        if best.map(|x| net > x.0).unwrap_or(true) {
                            best = Some((net, k, p_usd));
                        }
                    }
                    sim::Reading::CallFailed { text, .. } => {
                        if why.is_empty() {
                            why = format!("{k} burns: {text}");
                        }
                    }
                    sim::Reading::NoProfit { have, need } => {
                        if why.is_empty() {
                            why = format!("{k} burns: short {:.5} WETH", sim::wei_f(need.saturating_sub(have)));
                        }
                    }
                    #[allow(unreachable_patterns)]
                    _ => {}
                },
                Err(e) => {
                    if why.is_empty() {
                        why = format!("sim error {}", short(&e));
                    }
                }
            }
        }
        let fire = best.map(|(net, _, _)| net >= cfg.min_profit_usd).unwrap_or(false) && t >= cooldown_until;
        if fire || t - last_log >= 30.0 {
            last_log = t;
            match best {
                Some((net, k, p)) => log(&format!(
                    "best {k} burns: profit ${p:.2} - gas ${:.2} = net ${net:.2} | ETH ${px:.0} | redeem holds {} ARC{}",
                    p - net,
                    st.arc_bal / E18,
                    if fire { " -> FIRE" } else { "" }
                )),
                None => log(&format!("no burn count pays | {why} | ETH ${px:.0} | redeem holds {} ARC", st.arc_bal / E18)),
            }
        }
        if fire && live && !no_fire {
            let (net, k, _) = best.unwrap();
            let sg = signer.as_ref().unwrap();
            let nonce = hx_u64(&call_str(&quote, "eth_getTransactionCount", json!([sg.address_hex(), "pending"])).await?)?;
            // on-chain floor: keep at least 80% of the simulated net, never below the $ floor
            let mp = min_profit_wei((net * 0.8).max(cfg.min_profit_usd), px);
            if let Some(b) = trade::build(k, &st, &params, &exec, mp, None, false)? {
                let raw = sg.sign(&exec, &b.run_data, nonce, base_fee, tip_gwei, gas_for(k) * 13 / 10, CHAIN_ID)?;
                match send.raw("eth_sendRawTransaction", json!([raw])).await {
                    Ok(Outcome::Ok(Value::String(txh))) => {
                        log(&format!("FIRED tx {txh}, {k} burns, expected net ${net:.2}"));
                        for _ in 0..30 {
                            tokio::time::sleep(Duration::from_secs(1)).await;
                            if let Some((bn, idx, ok)) = receipt_full(&quote, &txh).await {
                                log(&format!("RESULT block {bn} index {idx}: {}", if ok { "SUCCESS" } else { "REVERTED (gas only)" }));
                                break;
                            }
                        }
                    }
                    other => log(&format!("fire send not accepted: {other:?}")),
                }
            }
            cooldown_until = now_f() + 20.0;
        }
        let el = now_f() - t;
        tokio::time::sleep(Duration::from_secs_f64((every - el).max(0.2))).await;
    }
}

// ---------- deploy a fresh ArcExec FROM the server wallet (svrbot2), auto-signed ----------

pub async fn deploy_main(a: &crate::Args) -> Result<()> {
    let quote = Rpc::new(quote_rpcs())?;
    let send = Rpc::new(send_rpcs())?;
    let key = load_private_key()
        .ok_or_else(|| anyhow!("deploy needs ARC_PRIVATE_KEY or ARC_KEY_FILE (env or .env). Nothing sent."))?;
    let signer = Signer::from_key(&key)?; // key never logged

    // creation bytecode: pull it byte-exact from an on-chain creation tx (--from-tx), or a local @file.
    let data: Vec<u8> = if let Some(txh) = a.get("from-tx") {
        let tx = match quote.raw("eth_getTransactionByHash", json!([txh])).await? {
            Outcome::Ok(v) if v.is_object() => v,
            other => return Err(anyhow!("--from-tx {txh}: not found ({other:?})")),
        };
        if !tx.get("to").map(|t| t.is_null()).unwrap_or(false) {
            return Err(anyhow!("--from-tx {txh} is not a contract-creation tx (it has a `to`)"));
        }
        let inp = tx
            .get("input")
            .and_then(Value::as_str)
            .ok_or_else(|| anyhow!("--from-tx has no input"))?;
        hex::decode(inp.trim_start_matches("0x")).context("--from-tx input hex")?
    } else if let Some(bc) = a.get("bytecode") {
        let hexs = std::fs::read_to_string(bc.trim_start_matches('@')).with_context(|| format!("read {bc}"))?;
        hex::decode(hexs.trim().trim_start_matches("0x")).context("--bytecode hex")?
    } else {
        return Err(anyhow!("deploy needs --from-tx <hash> or --bytecode <@file>"));
    };
    if data.len() < 100 {
        return Err(anyhow!("creation bytecode is only {} bytes — refusing", data.len()));
    }

    let gas: u64 = a.get("gas").and_then(|s| s.parse().ok()).unwrap_or(1_600_000);
    let tip: f64 = a.get("tip-gwei").and_then(|s| s.parse().ok()).unwrap_or(0.05);
    let confirm = a.get("confirm") == Some("SEND_REAL");

    let nonce = hx_u64(&call_str(&quote, "eth_getTransactionCount", json!([signer.address_hex(), "pending"])).await?)?;
    let base_fee = hx_u128(&call_str(&quote, "eth_gasPrice", json!([])).await?)?;
    let predicted = abi::addr_hex(&crate::sign::created_address(&signer.address, nonce));

    log(&format!(
        "deploy: from {} nonce {} -> predicted exec {} | {} bytes code | gas {} | tip {} gwei",
        signer.address_hex(),
        nonce,
        predicted,
        data.len(),
        gas,
        tip
    ));
    let raw = signer.sign_create(&data, nonce, base_fee, tip, gas, CHAIN_ID)?;
    if !confirm {
        log("DRY RUN (no --confirm SEND_REAL): signed, NOT broadcast. Add --confirm SEND_REAL to deploy for real.");
        return Ok(());
    }
    match send.raw("eth_sendRawTransaction", json!([raw])).await? {
        Outcome::Ok(Value::String(txh)) => {
            log(&format!("DEPLOY SENT tx {txh}"));
            log(&format!("new ArcExec (owner {}): {}", signer.address_hex(), predicted));
            println!("ARC_EXEC={predicted}");
        }
        Outcome::Ok(v) => log(&format!("deploy odd result: {v}")),
        Outcome::Revert(e) => return Err(anyhow!("deploy reverted: {e}")),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn daily_slot_matches_onchain_vectors() {
        // arcclose.selftest(): slots read on-chain Oct 20 (20746 taken=5M, 20747 unused=0)
        assert_eq!(
            slot_hex(&daily_slot(20746)),
            "0xd642260f83f61db0ac0c9ef90fbc7f73594f2d19b345b6119541cc472133ab68"
        );
        assert_eq!(
            slot_hex(&daily_slot(20747)),
            "0xab85c120bb1bba56d4fe81e2812851f9e136c1b61b634e4df5c5cf6ad39af9a0"
        );
    }

    #[test]
    fn first_block_at_vectors() {
        // block 52866697 @ 18:59:01 UTC Oct 20 -> first block of Oct 21 (ts 1792540800) = 52875727 @ +1
        assert_eq!(first_block_at(52866697, 1792522741, 1792540800), (52875727, 1792540801));
        let m = 1792540800i64;
        assert_eq!(first_block_at(100, m - 4, m), (102, m));
        assert_eq!(first_block_at(100, m, m), (100, m));
    }

    #[test]
    fn spray_window_and_preds() {
        assert_eq!(spray_plan(1000.0, &[-1.5, -0.7]), vec![998.5, 999.3]);
        assert_eq!(spray_plan(1000.0, &[-2.5, 0.4, -0.2]), vec![999.8]);
        // presend preds: 3 with a day, 2 without; resend: block cap + unused storage pred
        let pp = presend_preds(1, 2, Some(20747));
        assert_eq!(pp.as_array().unwrap().len(), 3);
        assert_eq!(presend_preds(1, 2, None).as_array().unwrap().len(), 2);
        let rp = resend_preds(100, 20747);
        let rp = rp.as_array().unwrap();
        assert_eq!(rp[1]["type"], "storage");
        assert_eq!(rp[1]["params"]["op"], "=");
        assert_eq!(rp[1]["params"]["value"], "0x0");
    }

    #[test]
    fn next_midnight_is_future_utc_00() {
        let t = next_midnight();
        assert_eq!(t % 86400, 0);
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() as i64;
        assert!(t > now && t - now <= 86400);
    }
}
