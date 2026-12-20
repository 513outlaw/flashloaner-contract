//! cexdex: Rust CEX-DEX paper bot, Jason's own version of rival 0x51C72848c68a965f66FA7a88855F9f7784502a7F.
//!
//! PAPER ONLY. No exchange orders, no transactions, no keys read. Every decision goes to cexdex_paper.csv.
//!
//! - Exchange prices stream in over public websockets (src/feeds.rs): best bid / ask and their sizes.
//! - Each new block it reads the rival's pools exactly: a probe contract (test/sim/QuoteProbe.sol) is put at a
//!   fake address with eth_call state override, runs the real swap and reverts with the pool's own amounts.
//!   All quotes go out in one batched JSON-RPC request.
//! - Every exchange x market x size x direction goes through the C++ trigger (cpp/trigger.cpp) over FFI,
//!   which says fire / no fire after exchange fee, pool fee and slippage, gas and builder tip, staleness,
//!   inventory and the daily loss cap.
//! - Each exchange has its own paper account: PAPER_USD split over USD, ETH and BTC, half in the contract and
//!   half on that exchange.
//!
//! Run on a FREE node only (never the paid live node):
//!   RPC_URL=https://ethereum-rpc.publicnode.com ./target/release/cexdex
//! Env: EXCHANGES (default coinbase,kraken,gate,okx,bybit,binanceus), TAKER_FEES (e.g. gate=0.09,coinbase=0.4),
//!      PAPER_USD 10000, SIZES_USD 100,250,500, MIN_NET_PCT 0.3, MAX_POS_PCT 5, DAILY_LOSS_USD 500,
//!      GAS_UNITS 150000, TIP_USD 0.25, MAX_AGE_MS 2000, PAPER_CSV cexdex_paper.csv

mod feeds;
mod trigger;

use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::Write;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const PROBE: &str = "0x00000000000000000000000000000000000c0de2";
const PROBE_CODE: &str = include_str!("../../scripts/QuoteProbe.runtime.hex");

struct Market {
    name: &'static str,
    pool: &'static str,
    base_is_t0: bool,
    bdec: i32,
    qdec: i32,
    b: usize, // coin index: 0 USD, 1 ETH, 2 BTC
    q: usize,
    feed: usize,  // feeds.rs market index
    invert: bool, // exchange lists it the other way round (ETH/BTC for a BTC/ETH pool)
}

// The rival's own pools, seen in its txs on Dec 20 2026.
const MARKETS: [Market; 3] = [
    Market { name: "ETH/USDC Uni V3 0.01%", pool: "0xe0554a476a092703abdb3ef35c80e0d76d32939f",
             base_is_t0: false, bdec: 18, qdec: 6, b: 1, q: 0, feed: 0, invert: false },
    Market { name: "ETH/USDT Slipstream 0.0143%", pool: "0xba9abfdfb7c28e232d853d85c619e4248971aa31",
             base_is_t0: true, bdec: 18, qdec: 6, b: 1, q: 0, feed: 1, invert: false },
    Market { name: "WBTC/WETH Slipstream 0.0121%", pool: "0x4650ff4fe74407859219c8eb9ce5cffc91c7988d",
             base_is_t0: true, bdec: 8, qdec: 18, b: 2, q: 1, feed: 2, invert: true },
];
const COIN: [&str; 3] = ["USD", "ETH", "BTC"];

fn env_f(k: &str, d: f64) -> f64 {
    std::env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d)
}

fn rpc(url: &str, body: &Value) -> Result<Value, String> {
    ureq::post(url).timeout(Duration::from_secs(10)).send_json(body.clone())
        .map_err(|e| e.to_string())?.into_json::<Value>().map_err(|e| e.to_string())
}

fn hex_u(v: &Value) -> u64 {
    u64::from_str_radix(v.as_str().unwrap_or("0x0").trim_start_matches("0x"), 16).unwrap_or(0)
}

/// Signed 256-bit word -> f64 (enough precision for amounts).
fn word_i(h: &str) -> f64 {
    let neg = h.as_bytes().first().map(|c| *c >= b'8').unwrap_or(false);
    let mut x = 0f64;
    for c in h.chars() {
        let d = c.to_digit(16).unwrap_or(0) as f64;
        x = x * 16.0 + if neg { 15.0 - d } else { d };
    }
    if neg { -(x + 1.0) } else { x }
}

fn probe_call(pool: &str, zero_for_one: bool, amount_raw: f64) -> String {
    format!("0x85e9c174{:0>64}{:0>64}{:0>64}", &pool[2..], if zero_for_one { "1" } else { "0" },
            format!("{:x}", amount_raw.max(0.0) as u128))
}

/// Exact coins out of each pool, all in one batched request. Returns one Option<f64> per job (raw units).
fn pool_quotes(url: &str, jobs: &[(usize, bool, f64)]) -> Result<Vec<Option<f64>>, String> {
    let code = PROBE_CODE.trim();
    let reqs: Vec<Value> = jobs.iter().enumerate().map(|(i, (m, zf, amt))| json!({
        "jsonrpc": "2.0", "id": i, "method": "eth_call",
        "params": [{"to": PROBE, "data": probe_call(MARKETS[*m].pool, *zf, *amt), "gas": "0x2dc6c0"},
                   "latest", {PROBE: {"code": code}}]})).collect();
    let r = rpc(url, &Value::Array(reqs))?;
    let mut out = vec![None; jobs.len()];
    for x in r.as_array().ok_or("node did not answer a batch")? {
        let i = x["id"].as_u64().unwrap_or(u64::MAX) as usize;
        let d = x["error"]["data"].as_str().unwrap_or("");
        if i < jobs.len() && d.starts_with("0xcfb89ed3") && d.len() >= 138 {
            let (a0, a1) = (word_i(&d[10..74]), word_i(&d[74..138]));
            let o = -(if jobs[i].1 { a1 } else { a0 });
            if o > 0.0 { out[i] = Some(o); }
        }
    }
    Ok(out)
}

struct Account {
    chain: [f64; 3],
    exch: [f64; 3],
    pnl: f64,
    day: f64,
    day_no: u64,
    trades: u64,
}

fn main() {
    let url = std::env::var("RPC_URL").unwrap_or_else(|_| "https://ethereum-rpc.publicnode.com".into());
    let exchanges: Vec<String> = std::env::var("EXCHANGES").unwrap_or_else(|_| "coinbase,kraken,gate,okx,bybit,binanceus".into())
        .split(',').map(|s| s.trim().to_lowercase()).filter(|s| feeds::SUPPORTED.contains(&s.as_str())).collect();
    let mut fee: HashMap<String, f64> = exchanges.iter().map(|e| (e.clone(), feeds::default_fee_pct(e))).collect();
    for kv in std::env::var("TAKER_FEES").unwrap_or_default().split(',') {
        if let Some((k, v)) = kv.split_once('=') {
            if let Ok(v) = v.trim().parse() { fee.insert(k.trim().to_lowercase(), v); }
        }
    }
    let paper = env_f("PAPER_USD", 10_000.0);
    let max_trade = paper * env_f("MAX_POS_PCT", 5.0) / 100.0;
    let sizes: Vec<f64> = std::env::var("SIZES_USD").unwrap_or_else(|_| "100,250,500".into()).split(',')
        .filter_map(|s| s.trim().parse().ok()).filter(|s| *s <= max_trade).collect();
    let big = sizes.iter().cloned().fold(0.0, f64::max);
    let (min_net, loss_cap) = (env_f("MIN_NET_PCT", 0.3), env_f("DAILY_LOSS_USD", 500.0));
    let (gas_units, tip, max_age) = (env_f("GAS_UNITS", 150_000.0), env_f("TIP_USD", 0.25), env_f("MAX_AGE_MS", 2000.0));
    let csv_path = std::env::var("PAPER_CSV").unwrap_or_else(|_| "cexdex_paper.csv".into());
    if sizes.is_empty() { eprintln!("every size is over the max trade ${max_trade:.0}"); return; }

    println!("PAPER ONLY. exchanges {:?}, ${paper:.0} per exchange account, max per trade ${max_trade:.0}, \
              min net {min_net}%, node {}", exchanges, url.split('/').nth(2).unwrap_or("?"));
    let books: feeds::Books = Arc::new(Mutex::new(HashMap::new()));
    feeds::start(&exchanges, books.clone());

    let new_file = !std::path::Path::new(&csv_path).exists();
    let mut csv = std::fs::OpenOptions::new().create(true).append(true).open(&csv_path).expect("open csv");
    if new_file {
        writeln!(csv, "utc,block,exchange,taker_pct,market,pool,dir,size_usd,net_usd,net_pct,gas_tip_usd,decision").ok();
    }
    let mut accts: HashMap<String, Account> = HashMap::new();
    let mut last_block = 0u64;
    loop {
        std::thread::sleep(Duration::from_millis(500));
        let blk = match rpc(&url, &json!({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})) {
            Ok(v) => hex_u(&v["result"]),
            Err(e) => { eprintln!("node: {e}"); std::thread::sleep(Duration::from_secs(3)); continue; }
        };
        if blk == 0 || blk == last_block { continue; }
        let t0 = Instant::now();
        let gas_price = rpc(&url, &json!({"jsonrpc": "2.0", "id": 1, "method": "eth_gasPrice", "params": []}))
            .map(|v| hex_u(&v["result"]) as f64).unwrap_or(0.0);

        // snapshot of exchange tops, converted to quote-per-base of each pool
        let snap: HashMap<(String, usize), feeds::Top> = books.lock().unwrap().clone();
        let top = |ex: &str, m: &Market| -> Option<feeds::Top> {
            let t = *snap.get(&(ex.to_string(), m.feed))?;
            if t.bid <= 0.0 || t.ask <= 0.0 { return None; }
            Some(if m.invert {
                feeds::Top { bid: 1.0 / t.ask, bid_sz: t.ask_sz * t.ask, ask: 1.0 / t.bid, ask_sz: t.bid_sz * t.bid, at: t.at }
            } else { t })
        };
        let mid = |m: &Market| -> Option<f64> {
            let mut v: Vec<f64> = exchanges.iter().filter_map(|e| top(e, m)).map(|t| (t.bid + t.ask) / 2.0).collect();
            v.sort_by(|a, b| a.partial_cmp(b).unwrap());
            v.get(v.len() / 2).cloned()
        };
        let mids: Vec<Option<f64>> = MARKETS.iter().map(|m| mid(m)).collect();
        let (eth_usd, btc_eth) = match (mids[0], mids[2]) {
            (Some(a), Some(b)) => (a, b),
            _ => { println!("block {blk}: waiting for exchange prices"); last_block = blk; continue; }
        };
        let cost = gas_price * gas_units / 1e18 * eth_usd + tip;

        // pool quotes: per market, per size, A (sell base) and B (buy base)
        let mut jobs = vec![];
        let mut keys = vec![];
        for (mi, m) in MARKETS.iter().enumerate() {
            let Some(px) = mids[mi] else { continue };
            let usd_q = if m.q == 0 { 1.0 } else { eth_usd };
            for &s in &sizes {
                let base = s / usd_q / px;
                let q_in = base * px;
                jobs.push((mi, m.base_is_t0, base * 10f64.powi(m.bdec)));
                jobs.push((mi, !m.base_is_t0, q_in * 10f64.powi(m.qdec)));
                keys.push((mi, s, base, q_in, usd_q));
            }
        }
        let quotes = match pool_quotes(&url, &jobs) {
            Ok(q) => q,
            Err(e) => { eprintln!("block {blk}: pool quotes failed: {e}"); continue; }
        };
        last_block = blk;
        let now_s = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let mut board = vec![];
        for ex in &exchanges {
            let tf = fee.get(ex).cloned().unwrap_or(0.6) / 100.0;
            let a = accts.entry(ex.clone()).or_insert_with(|| {
                let each = paper / 6.0;
                let c = [each, each / eth_usd, each / eth_usd / btc_eth];
                Account { chain: c, exch: c, pnl: 0.0, day: 0.0, day_no: now_s / 86400, trades: 0 }
            });
            if a.day_no != now_s / 86400 { a.day = 0.0; a.day_no = now_s / 86400; }
            let mut best: Option<(f64, &str, &str)> = None;
            for (k, (mi, s, base, q_in, usd_q)) in keys.iter().enumerate() {
                let m = &MARKETS[*mi];
                let Some(t) = top(ex, m) else { continue };
                for dir in 0..2 {
                    let Some(raw) = quotes[2 * k + dir] else { continue };
                    let pool_out = raw / 10f64.powi(if dir == 0 { m.qdec } else { m.bdec });
                    let (pay_chain, pay_exch) = if dir == 0 { (m.b, m.q) } else { (m.q, m.b) };
                    let o = trigger::Opp {
                        dir: dir as i32, size_usd: *s, base: *base, quote_in: *q_in, pool_out,
                        cex_bid: t.bid, cex_bid_size: t.bid_sz, cex_ask: t.ask, cex_ask_size: t.ask_sz,
                        cex_age_ms: t.at.elapsed().as_secs_f64() * 1000.0, taker_fee: tf, usd_per_quote: *usd_q,
                        cost_usd: cost, min_net_pct: min_net, max_age_ms: max_age,
                        chain_have: a.chain[pay_chain], exch_have: a.exch[pay_exch],
                        day_pnl_usd: a.day, day_loss_cap_usd: loss_cap,
                    };
                    let d = trigger::decide(&o);
                    if d.reason == 6 { continue; }
                    let dname = if dir == 0 { "A sell in pool, buy on exchange" } else { "B buy in pool, sell on exchange" };
                    if d.fire == 1 {
                        a.chain[pay_chain] -= d.chain_pay; a.chain[pay_exch] += d.chain_get;
                        a.exch[pay_exch] -= d.exch_pay; a.exch[pay_chain] += d.exch_get;
                        a.pnl += d.net_usd; a.day += d.net_usd; a.trades += 1;
                        println!("  PAPER TRADE {ex} {} {dname} ${s:.0}: net ${:.2} (pays {} in contract)", m.name, d.net_usd, COIN[pay_chain]);
                    }
                    writeln!(csv, "{now_s},{blk},{ex},{:.3},{},{},{dname},{s},{:.4},{:.4},{:.4},{}",
                             tf * 100.0, m.name, m.pool, d.net_usd, d.net_pct, cost, trigger::reason(d.reason)).ok();
                    if *s == big && best.map(|b| d.net_usd > b.0).unwrap_or(true) {
                        best = Some((d.net_usd, m.name, dname));
                    }
                }
            }
            if let Some((n, mk, dn)) = best { board.push((n, ex.clone(), tf * 100.0, mk, dn, a.pnl, a.trades)); }
        }
        board.sort_by(|x, y| y.0.partial_cmp(&x.0).unwrap());
        println!("\nblock {blk}  ETH ${eth_usd:.2}  gas+tip ${cost:.2}  {} ms  best paper trade per exchange at ${big:.0} \
                  (TEST, not real money):", t0.elapsed().as_millis());
        for (n, ex, f, mk, dn, pnl, tr) in board {
            println!("  {ex:<10} fee {f:.3}%  {n:+8.2} $  {mk} | {dn} | paper total ${pnl:+.2} ({tr} trades)");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decodes_real_probe_revert() {
        // Real eth_call answer, Dec 20 2026: probe on pool 0xe0554a476a092703abdb3ef35c80e0d76d32939f,
        // 1 WETH in (zeroForOne = false) -> 1,551.416809 USDC out.
        let d = "0xcfb89ed3ffffffffffffffffffffffffffffffffffffffffffffffffffffffffa38742170000000000000000000000000000000000000000000000000de0b6b3a7640000";
        let (a0, a1) = (word_i(&d[10..74]), word_i(&d[74..138]));
        assert_eq!(-a0, 1_551_416_809.0);
        assert_eq!(a1, 1e18);
        assert_eq!(probe_call(MARKETS[0].pool, false, 1e18),
            "0x85e9c174000000000000000000000000e0554a476a092703abdb3ef35c80e0d76d32939f00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000de0b6b3a7640000");
    }
}
