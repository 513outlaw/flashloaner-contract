//! liqshoot - Morpho Blue liquidation shooter for Base, firing Jason's MorphoShooter contract.
//!
//! Feed: morphofast's CSV (it watches every Chainlink price update and writes a `would_fire` row the
//! moment a loan drops under HF 1.00). For each such loan:
//!   1. read the market (loan token, collateral, oracle, irm, lltv) from Morpho
//!   2. find every pool that sells the collateral for the loan token (Uniswap V3, PancakeSwap V3,
//!      Aerodrome Slipstream, every fee tier)
//!   3. SIMULATE MorphoShooter.run() on each pool (eth_call): flash loan, liquidate, sell, repay
//!   4. keep the pool that returns the most; net = that profit - gas, in USD
//!   5. if net >= MIN_PROFIT_USD: DRY RUN logs "WOULD SHOOT"; LIVE signs and sends to the Base
//!      sequencer with minProfit = MIN_KEEP_PCT of the simulated profit, so the contract reverts
//!      (gas only) if someone else got there first.
//!
//! Live only when AUTO_EXECUTE=true and the owner key is typed at start (read -s, piped on stdin).
//! Profits go from the contract straight to the treasury set in MorphoShooter.
use k256::ecdsa::{RecoveryId, SigningKey};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, Read, Seek, SeekFrom};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use std::{env, fs, thread};
use tiny_keccak::{Hasher, Keccak};

const MORPHO: &str = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb";
const WETH: &str = "0x4200000000000000000000000000000000000006";
const USDC_WETH_005: &str = "0xd0b53d9277642d899df5c87a3966a349a798f224"; // Base: token0 WETH, token1 USDC
const STABLES: [&str; 3] = [
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", // USDC
    "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca", // USDbC
    "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2", // USDT
];
const UNI_V3: &str = "0x33128a8fc17869897dce68ed026d694621f6fdfd";
const PANCAKE_V3: &str = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865";
const SLIPSTREAM: &str = "0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a";
const AERO_V2: &str = "0x420dd381b31aef6683db6b902084cb0ffece40da";
const USDC: &str = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913";

fn now_s() -> String {
    let t = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
    format!("{:02}:{:02}:{:02}", t / 3600 % 24, t / 60 % 60, t % 60)
}
fn log(s: &str) {
    println!("{} {s}", now_s());
}
fn envs(k: &str, d: &str) -> String {
    env::var(k).ok().filter(|v| !v.is_empty()).unwrap_or_else(|| d.to_string())
}
fn envf(k: &str, d: f64) -> f64 {
    env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d)
}
fn keccak(b: &[u8]) -> [u8; 32] {
    let mut k = Keccak::v256();
    k.update(b);
    let mut o = [0u8; 32];
    k.finalize(&mut o);
    o
}
fn sel(sig: &str) -> String {
    hex::encode(&keccak(sig.as_bytes())[..4])
}
fn strip(h: &str) -> &str {
    h.strip_prefix("0x").unwrap_or(h)
}
fn wa(a: &str) -> String {
    format!("{:0>64}", strip(a).to_lowercase())
}
fn wu(n: u128) -> String {
    format!("{n:064x}")
}
fn wi(n: i64) -> String {
    if n >= 0 { format!("{n:064x}") } else { format!("{:f>64}", format!("{:x}", n as u64)) }
}
fn word(h: &str, i: usize) -> &str {
    let h = strip(h);
    if h.len() >= (i + 1) * 64 { &h[i * 64..(i + 1) * 64] } else { "" }
}
fn word_u(h: &str, i: usize) -> u128 {
    let w = word(h, i);
    if w.len() < 64 || w[..32].chars().any(|c| c != '0') { return if w.is_empty() { 0 } else { u128::MAX } }
    u128::from_str_radix(&w[32..], 16).unwrap_or(0)
}
fn word_addr(h: &str, i: usize) -> String {
    let w = word(h, i);
    if w.len() < 64 { String::new() } else { format!("0x{}", &w[24..]) }
}
fn hex_u(v: &Value) -> u128 {
    u128::from_str_radix(strip(v.as_str().unwrap_or("0x0")), 16).unwrap_or(0)
}

// ------------------------------------------------------------------ rpc
struct Rpc {
    url: String,
    agent: ureq::Agent,
}
impl Rpc {
    fn new(url: String) -> Self {
        Rpc { url, agent: ureq::AgentBuilder::new().timeout(Duration::from_secs(envf("RPC_TIMEOUT_S", 10.0) as u64)).build() }
    }
    fn hide(&self, e: impl std::fmt::Display) -> String {
        let host: String = self.url.split('/').take(3).collect::<Vec<_>>().join("/");
        e.to_string().replace(&self.url, &format!("{host}/<hidden>"))
    }
    fn batch_at(&self, url: &str, calls: &[(String, Value)]) -> Result<Vec<Value>, String> {
        if calls.is_empty() {
            return Ok(vec![]);
        }
        let body: Vec<Value> = calls.iter().enumerate().map(|(i, (m, p))| json!({"jsonrpc":"2.0","id":i,"method":m,"params":p})).collect();
        let r: Value = self.agent.post(url).send_json(Value::Array(body)).map_err(|e| self.hide(e))?.into_json().map_err(|e| self.hide(e))?;
        let mut out = vec![Value::Null; calls.len()];
        for x in r.as_array().cloned().unwrap_or_default() {
            if let Some(i) = x["id"].as_u64() {
                if (i as usize) < out.len() {
                    out[i as usize] = x;
                }
            }
        }
        Ok(out)
    }
    fn batch(&self, calls: &[(String, Value)]) -> Result<Vec<Value>, String> {
        self.batch_at(&self.url.clone(), calls)
    }
    fn call(&self, method: &str, params: Value) -> Result<Value, String> {
        let r = self.batch(&[(method.to_string(), params)])?;
        let x = &r[0];
        if !x["error"].is_null() {
            return Err(format!("{method}: {}", x["error"]));
        }
        Ok(x["result"].clone())
    }
}
fn ecall(to: &str, data: String) -> (String, Value) {
    ("eth_call".into(), json!([{"to": to, "data": data}, "latest"]))
}

// ------------------------------------------------------------------ signing (same as arbrun)
fn sign_hash(k: &SigningKey, h: &[u8; 32]) -> ([u8; 32], [u8; 32], u8) {
    let (mut sig, mut rid) = k.sign_prehash_recoverable(h).expect("sign");
    if let Some(n) = sig.normalize_s() {
        sig = n;
        rid = RecoveryId::new(!rid.is_y_odd(), rid.is_x_reduced());
    }
    let b = sig.to_bytes();
    let (mut r, mut s) = ([0u8; 32], [0u8; 32]);
    r.copy_from_slice(&b[..32]);
    s.copy_from_slice(&b[32..]);
    (r, s, rid.to_byte())
}
fn trim0(b: &[u8]) -> &[u8] {
    let i = b.iter().position(|&x| x != 0).unwrap_or(b.len());
    &b[i..]
}
fn rlp_len(n: usize, off: u8) -> Vec<u8> {
    if n < 56 {
        return vec![off + n as u8];
    }
    let be = n.to_be_bytes();
    let t = trim0(&be);
    let mut o = vec![off + 55 + t.len() as u8];
    o.extend_from_slice(t);
    o
}
fn rlp_bytes(b: &[u8]) -> Vec<u8> {
    if b.len() == 1 && b[0] < 0x80 {
        return b.to_vec();
    }
    let mut o = rlp_len(b.len(), 0x80);
    o.extend_from_slice(b);
    o
}
fn rlp_uint(n: u128) -> Vec<u8> {
    rlp_bytes(trim0(&n.to_be_bytes()))
}
fn rlp_list(items: &[Vec<u8>]) -> Vec<u8> {
    let body = items.concat();
    let mut o = rlp_len(body.len(), 0xc0);
    o.extend(body);
    o
}
fn sign_1559(k: &SigningKey, chain: u128, nonce: u128, prio: u128, max_fee: u128, gas: u128, to: &str, data: &str) -> String {
    let mut f = vec![
        rlp_uint(chain),
        rlp_uint(nonce),
        rlp_uint(prio),
        rlp_uint(max_fee),
        rlp_uint(gas),
        rlp_bytes(&hex::decode(strip(to)).unwrap()),
        rlp_uint(0),
        rlp_bytes(&hex::decode(strip(data)).unwrap()),
        rlp_list(&[]),
    ];
    let mut pre = vec![2u8];
    pre.extend(rlp_list(&f));
    let (r, s, v) = sign_hash(k, &keccak(&pre));
    f.push(rlp_uint(v as u128));
    f.push(rlp_bytes(trim0(&r)));
    f.push(rlp_bytes(trim0(&s)));
    let mut raw = vec![2u8];
    raw.extend(rlp_list(&f));
    format!("0x{}", hex::encode(raw))
}
fn addr_of(k: &SigningKey) -> String {
    let p = k.verifying_key().to_encoded_point(false);
    format!("0x{}", hex::encode(&keccak(&p.as_bytes()[1..])[12..]))
}

// ------------------------------------------------------------------ the shooter
struct Market {
    words: [String; 5], // loanToken, collateral, oracle, irm, lltv (64 hex each)
    loan: String,
    coll: String,
    loan_dec: u32,
    pools: Vec<(Vec<(u8, String)>, String)>, // (route of (kind, pool), name); kind 0 = V3-style, 1 = Aerodrome V2
}

/// MorphoShooter2.run(Job, flashAmount) calldata. Job = (MarketParams, address[] borrowers, (uint8,address)[] hops, minProfit)
fn run_data(sel_run: &str, m: &Market, borrowers: &[String], hops: &[(u8, String)], min_profit: u128, flash: u128) -> String {
    let mut d = format!("0x{sel_run}{}{}", wu(0x40), wu(flash));
    for w in &m.words {
        d.push_str(w);
    }
    d.push_str(&wu(8 * 32)); // borrowers offset inside the Job tuple
    d.push_str(&wu((9 + borrowers.len() as u128) * 32)); // hops offset
    d.push_str(&wu(min_profit));
    d.push_str(&wu(borrowers.len() as u128));
    for b in borrowers {
        d.push_str(&wa(b));
    }
    d.push_str(&wu(hops.len() as u128));
    for (k, p) in hops {
        d.push_str(&wu(*k as u128));
        d.push_str(&wa(p));
    }
    d
}

/// Every pool that swaps a for b: Uniswap V3 / PancakeSwap V3 / Slipstream (kind 0), Aerodrome V2 (kind 1)
fn pools_for(rpc: &Rpc, a: &str, b: &str) -> Result<Vec<(u8, String, String)>, String> {
    let mut calls = Vec::new();
    let mut meta = Vec::new();
    for (fac, name, fees) in [(UNI_V3, "Uni V3", [100i64, 500, 3000, 10000]), (PANCAKE_V3, "Pancake V3", [100, 500, 2500, 10000])] {
        for f in fees {
            calls.push(ecall(fac, format!("0x{}{}{}{}", sel("getPool(address,address,uint24)"), wa(a), wa(b), wu(f as u128))));
            meta.push((0u8, format!("{name} {}%", f as f64 / 10000.0)));
        }
    }
    for ts in [1i64, 50, 100, 200, 2000] {
        calls.push(ecall(SLIPSTREAM, format!("0x{}{}{}{}", sel("getPool(address,address,int24)"), wa(a), wa(b), wi(ts))));
        meta.push((0u8, format!("Slipstream ts{ts}")));
    }
    for st in [0u128, 1] {
        calls.push(ecall(AERO_V2, format!("0x{}{}{}{}", sel("getPool(address,address,bool)"), wa(a), wa(b), wu(st))));
        meta.push((1u8, format!("Aerodrome V2 {}", if st == 1 { "stable" } else { "volatile" })));
    }
    let rs = rpc.batch(&calls)?;
    let mut out = Vec::new();
    for (r, (k, name)) in rs.iter().zip(meta) {
        let p = word_addr(r["result"].as_str().unwrap_or(""), 0);
        if p.len() == 42 && p != format!("0x{}", "0".repeat(40)) {
            out.push((k, p, name));
        }
    }
    Ok(out)
}

fn load_market(rpc: &Rpc, id: &str) -> Result<Market, String> {
    let r = rpc.call("eth_call", json!([{"to": MORPHO, "data": format!("0x{}{}", sel("idToMarketParams(bytes32)"), wa(id))}, "latest"]))?;
    let h = r.as_str().unwrap_or("");
    let words: [String; 5] = std::array::from_fn(|i| word(h, i).to_string());
    if words.iter().any(|w| w.len() != 64) {
        return Err("market not found".into());
    }
    let (loan, coll) = (word_addr(h, 0), word_addr(h, 1));
    let dr = rpc.call("eth_call", json!([{"to": &loan, "data": format!("0x{}", sel("decimals()"))}, "latest"]))?;
    let loan_dec = word_u(dr.as_str().unwrap_or(""), 0) as u32;
    let mut pools = Vec::new();
    for (k, p, name) in pools_for(rpc, &coll, &loan)? {
        pools.push((vec![(k, p)], name));
    }
    // 2 hops through WETH or USDC, for collateral with no good direct pool
    let max2 = envf("MAX_2HOP_ROUTES", 24.0) as usize;
    for mid in [WETH, USDC] {
        if mid == coll || mid == loan {
            continue;
        }
        let a = pools_for(rpc, &coll, mid)?;
        if a.is_empty() {
            continue;
        }
        let b = pools_for(rpc, mid, &loan)?;
        let sym = if mid == WETH { "WETH" } else { "USDC" };
        for (k1, p1, n1) in &a {
            for (k2, p2, n2) in &b {
                if pools.len() >= max2 + 20 {
                    break;
                }
                pools.push((vec![(*k1, p1.clone()), (*k2, p2.clone())], format!("{n1} -> {sym} -> {n2}")));
            }
        }
    }
    Ok(Market { words, loan, coll, loan_dec, pools })
}

/// USD per whole loan token: stables = 1, WETH from the Uniswap WETH/USDC pool, others unknown (0)
fn usd_per_token(rpc: &Rpc, token: &str) -> f64 {
    if STABLES.contains(&token) {
        return 1.0;
    }
    if token == WETH {
        if let Ok(r) = rpc.call("eth_call", json!([{"to": USDC_WETH_005, "data": format!("0x{}", sel("slot0()"))}, "latest"])) {
            let w = word(r.as_str().unwrap_or(""), 0);
            let sp = u128::from_str_radix(&w[w.len().saturating_sub(32)..], 16).unwrap_or(0) as f64;
            return (sp / 2f64.powi(96)).powi(2) * 1e12; // USDC per WETH
        }
    }
    0.0
}

fn main() {
    let rpc = Rpc::new(envs("RPC_URL", "https://base-rpc.publicnode.com"));
    let send_url = envs("SEND_RPC_URL", "https://mainnet-sequencer.base.org");
    let shooter = envs("SHOOTER", "").to_lowercase();
    let feed = envs("FEED_CSV", "/root/morphofast/morphofast.csv");
    let min_usd = envf("MIN_PROFIT_USD", 5.0);
    let keep = envf("MIN_KEEP_PCT", 80.0);
    let prio = (envf("PRIO_GWEI", 0.1) * 1e9) as u128;
    let live = envs("AUTO_EXECUTE", "false").eq_ignore_ascii_case("true");
    let sel_run = sel("run(((address,address,address,address,uint256),address[],(uint8,address)[],uint256),uint256)");
    if shooter.len() != 42 {
        eprintln!("Set SHOOTER to your deployed MorphoShooter address.");
        std::process::exit(1);
    }
    println!("============ LIQSHOOT2 - Morpho liquidations on Base via MorphoShooter2 (multi-hop) {shooter} ============");

    // owner: the eth_call 'from' and, live, the signer
    let owner_r = rpc.call("eth_call", json!([{"to": &shooter, "data": format!("0x{}", sel("owner()"))}, "latest"]));
    let owner = owner_r.map(|r| word_addr(r.as_str().unwrap_or(""), 0)).unwrap_or_default();
    let key = if live {
        let mut line = String::new();
        std::io::stdin().lock().read_line(&mut line).ok();
        let k = SigningKey::from_slice(&hex::decode(strip(line.trim())).unwrap_or_default()).unwrap_or_else(|_| {
            eprintln!("bad key");
            std::process::exit(1)
        });
        if addr_of(&k) != owner {
            eprintln!("key is not the MorphoShooter owner ({owner})");
            std::process::exit(1);
        }
        Some(k)
    } else {
        None
    };
    log(&format!(
        "{} | owner {owner} | feed {feed} | shoot when net >= ${min_usd} after gas; keep >= {keep}% of simulated profit or revert",
        if live { "LIVE: sends to the Base sequencer" } else { "DRY RUN: simulates, sends nothing" }
    ));

    let mut markets: HashMap<String, Market> = HashMap::new();
    let mut shot: HashMap<String, Instant> = HashMap::new(); // user|market -> last attempt
    let mut offset = fs::metadata(&feed).map(|x| x.len()).unwrap_or(0);
    let mut pending: Option<(String, Instant)> = None;
    loop {
        thread::sleep(Duration::from_millis(envf("POLL_MS", 200.0) as u64));
        // receipt of our last shot
        if let Some((h, at)) = pending.clone() {
            if let Ok(rc) = rpc.call("eth_getTransactionReceipt", json!([h])) {
                if !rc.is_null() {
                    log(&format!("tx {h} {}", if rc["status"].as_str() == Some("0x1") { "MINED OK - profit sent to treasury" } else { "REVERTED (gas only)" }));
                    pending = None;
                } else if at.elapsed() > Duration::from_secs(60) {
                    log(&format!("tx {h} not mined after 60 s"));
                    pending = None;
                }
            }
        }
        let Ok(mut f) = fs::File::open(&feed) else { continue };
        let len = f.metadata().map(|x| x.len()).unwrap_or(0);
        if len < offset {
            offset = 0;
        }
        if len == offset {
            continue;
        }
        let _ = f.seek(SeekFrom::Start(offset));
        let mut buf = Vec::new();
        let _ = f.read_to_end(&mut buf);
        let complete = buf.iter().rposition(|&b| b == b'\n').map_or(0, |i| i + 1);
        offset += complete as u64;
        if envs("DEBUG", "") == "1" {
            log(&format!("feed: read {complete} bytes"));
        }
        // group this read's would_fire rows by market: one transaction liquidates all of them
        let mut by_market: HashMap<String, (Vec<String>, String)> = HashMap::new();
        for line in String::from_utf8_lossy(&buf[..complete]).lines() {
            let p: Vec<&str> = line.splitn(13, ',').collect();
            if p.len() < 12 || p[1] != "would_fire" {
                continue;
            }
            let (user, mkt) = (p[10].to_lowercase(), p[11].to_lowercase());
            let k = format!("{user}|{mkt}");
            if shot.get(&k).is_some_and(|t| t.elapsed() < Duration::from_secs(30)) {
                continue;
            }
            shot.insert(k, Instant::now());
            let e = by_market.entry(mkt).or_insert((Vec::new(), format!("{}/{}", p[5], p[6])));
            if !e.0.contains(&user) {
                e.0.push(user);
            }
        }
        for (mkt, (users, label)) in by_market {
            let t0 = Instant::now();
            if !markets.contains_key(&mkt) {
                match load_market(&rpc, &mkt) {
                    Ok(m) => {
                        markets.insert(mkt.clone(), m);
                    }
                    Err(e) => {
                        log(&format!("{label} {mkt}: {e}"));
                        continue;
                    }
                }
            }
            let m = &markets[&mkt];
            if envs("DEBUG", "") == "1" { log(&format!("market loaded: {} pools", m.pools.len())); }
            let usd = usd_per_token(&rpc, &m.loan);
            if usd <= 0.0 || m.pools.is_empty() {
                log(&format!("{label}: skipped ({})", if m.pools.is_empty() { "no route sells the collateral for the loan token" } else { "loan token has no USD price here" }));
                continue;
            }
            // flash loan: everything Morpho holds of the loan token (0% fee, any size)
            let bal = rpc.call("eth_call", json!([{"to": &m.loan, "data": format!("0x{}{}", sel("balanceOf(address)"), wa(MORPHO))}, "latest"]));
            let flash = bal.map(|r| word_u(r.as_str().unwrap_or(""), 0)).unwrap_or(0);
            if envs("DEBUG", "") == "1" { log(&format!("usd {usd} flash {flash}")); }
            let calls: Vec<(String, Value)> = m
                .pools
                .iter()
                .map(|(p, _)| ("eth_call".to_string(), json!([{"from": &owner, "to": &shooter, "data": run_data(&sel_run, m, &users, p, 0, flash)}, "latest"])))
                .collect();
            let rs = match rpc.batch(&calls) {
                Ok(r) => r,
                Err(e) => {
                    log(&format!("{label}: simulation failed: {e}"));
                    continue;
                }
            };
            let mut best: Option<(usize, u128)> = None;
            for (i, r) in rs.iter().enumerate() {
                let p = word_u(r["result"].as_str().unwrap_or(""), 0);
                if r["error"].is_null() && p > 0 && best.map_or(true, |b| p > b.1) {
                    best = Some((i, p));
                }
            }
            let Some((bi, profit)) = best else {
                log(&format!("{label} {} borrower(s): no pool profitable (healthy again, taken, or too thin) [{} ms]", users.len(), t0.elapsed().as_millis()));
                continue;
            };
            let (pool, pname) = &m.pools[bi];
            let profit_usd = profit as f64 / 10f64.powi(m.loan_dec as i32) * usd;
            let data = run_data(&sel_run, m, &users, pool, profit * keep as u128 / 100, flash);
            let hb = rpc.batch(&[
                ("eth_estimateGas".into(), json!([{"from": &owner, "to": &shooter, "data": &data}])),
                ("eth_getBlockByNumber".into(), json!(["latest", false])),
                ("eth_call".into(), json!([{"to": USDC_WETH_005, "data": format!("0x{}", sel("slot0()"))}, "latest"])),
            ]);
            let hb = match hb {
                Ok(h) => h,
                Err(e) => {
                    log(&format!("{label}: gas read failed: {e}"));
                    continue;
                }
            };
            let gas = hex_u(&hb[0]["result"]).max(300_000) * 13 / 10;
            let base = hex_u(&hb[1]["result"]["baseFeePerGas"]);
            let eth_usd = usd_per_token(&rpc, WETH);
            let gas_usd = (gas * (base + prio)) as f64 / 1e18 * eth_usd;
            let net = profit_usd - gas_usd;
            let what = format!(
                "{label} {} borrower(s) via {pname}: profit ${profit_usd:.2} - gas ${gas_usd:.2} = net ${net:.2} [{} ms]",
                users.len(),
                t0.elapsed().as_millis()
            );
            if net < min_usd {
                log(&format!("skip {what}"));
                continue;
            }
            let Some(k) = &key else {
                log(&format!("WOULD SHOOT {what}"));
                continue;
            };
            if pending.is_some() {
                log(&format!("hold (last shot not mined yet) {what}"));
                continue;
            }
            let nonce = rpc.call("eth_getTransactionCount", json!([&owner, "pending"])).map(|v| hex_u(&v)).unwrap_or(0);
            let raw = sign_1559(k, 8453, nonce, prio, base * 2 + prio, gas, &shooter, &data);
            match rpc.batch_at(&send_url, &[("eth_sendRawTransaction".into(), json!([raw]))]) {
                Ok(r) if r[0]["result"].is_string() => {
                    let h = r[0]["result"].as_str().unwrap().to_string();
                    log(&format!("SENT {h} {what}"));
                    pending = Some((h, Instant::now()));
                }
                Ok(r) => log(&format!("send refused: {} ({what})", r[0]["error"])),
                Err(e) => log(&format!("send failed: {e}")),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn run_selector_and_layout() {
        let s = sel("run(((address,address,address,address,uint256),address[],address,uint256),uint256)");
        assert_eq!(s.len(), 8);
        let m = Market { words: std::array::from_fn(|i| wu(i as u128 + 1)), loan: String::new(), coll: String::new(), loan_dec: 6, pools: vec![] };
        let d = run_data(&s, &m, &["0x00000000000000000000000000000000000000aa".into()], "0x00000000000000000000000000000000000000bb", 7, 9);
        let body = &d[10..];
        assert_eq!(word_u(body, 0), 0x40); // job offset
        assert_eq!(word_u(body, 1), 9); // flash amount
        assert_eq!(word_u(body, 2), 1); // loanToken word
        assert_eq!(word_u(body, 7), 0x100); // borrowers offset in Job
        assert_eq!(word_addr(body, 8), "0x00000000000000000000000000000000000000bb");
        assert_eq!(word_u(body, 9), 7); // minProfit
        assert_eq!(word_u(body, 10), 1); // borrowers length
        assert_eq!(word_addr(body, 11), "0x00000000000000000000000000000000000000aa");
        assert_eq!(wi(-1), "f".repeat(64));
    }
}
