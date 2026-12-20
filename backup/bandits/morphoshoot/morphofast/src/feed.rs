//! feed.rs - the hot path. One websocket to the node with two standard `logs` subscriptions:
//!   1) every Chainlink AnswerUpdated on Base -> re-price the hot loans locally -> WOULD FIRE if any is under 1.00
//!   2) every Morpho Liquidate -> log it if it was a loan we were watching (who won the race, and by how much)
//! Prints a feed heartbeat every minute and reconnects if the feed goes silent, so a dead feed can't hide again.

use crate::abi::*;
use crate::hotlist::lock;
use crate::out::{csv, now_ms, ts};
use crate::rpc::Rpc;
use crate::state::*;
use crate::Cfg;
use primitive_types::U256;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::ErrorKind;
use std::net::TcpStream;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{Message, WebSocket};

const SILENT_RECONNECT_S: u64 = 120;

struct Ev {
    sub: String,
    address: Addr,
    topics: Vec<String>,
    block: u64,
    delay_ms: Option<i64>,
    tx: String,
}

fn set_timeout(ws: &mut WebSocket<MaybeTlsStream<TcpStream>>, d: Duration) {
    match ws.get_mut() {
        MaybeTlsStream::Plain(s) => {
            let _ = s.set_read_timeout(Some(d));
        }
        MaybeTlsStream::Rustls(s) => {
            let _ = s.sock.set_read_timeout(Some(d));
        }
        _ => {}
    }
}

fn hexnum(v: &Value) -> Option<u64> {
    u64::from_str_radix(v.as_str()?.trim_start_matches("0x"), 16).ok()
}

fn parse_event(v: &Value, recv_ms: u128) -> Option<Ev> {
    let p = v.get("params")?;
    let r = p.get("result")?;
    if r.get("removed").and_then(|x| x.as_bool()) == Some(true) {
        return None;
    }
    let block_ms = hexnum(&r["blockTimestampMs"])
        .map(|x| x as i64)
        .or_else(|| hexnum(&r["blockTimestamp"]).map(|x| x as i64 * 1000));
    Some(Ev {
        sub: p.get("subscription")?.as_str()?.to_string(),
        address: parse_addr(r.get("address")?.as_str()?)?,
        topics: r.get("topics")?.as_array()?.iter().filter_map(|t| t.as_str().map(|s| s.to_lowercase())).collect(),
        block: hexnum(&r["blockNumber"]).unwrap_or(0),
        delay_ms: block_ms.map(|b| recv_ms as i64 - b),
        tx: r.get("transactionHash").and_then(|t| t.as_str()).unwrap_or("").to_string(),
    })
}

pub fn run(cfg: &Cfg, rpc: &Rpc, st: &Arc<Mutex<State>>) -> ! {
    let t_answer = topic("AnswerUpdated(int256,uint256,uint256)");
    let t_liq = topic("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)");
    loop {
        if let Err(e) = session(cfg, rpc, st, &t_answer, &t_liq) {
            println!("[{}] feed: {} - reconnecting in 3s", ts(), rpc.redact(&e));
        }
        std::thread::sleep(Duration::from_secs(3));
    }
}

fn session(cfg: &Cfg, rpc: &Rpc, st: &Arc<Mutex<State>>, t_answer: &str, t_liq: &str) -> Result<(), String> {
    let (mut ws, _) = tungstenite::connect(cfg.ws_url.as_str()).map_err(|e| format!("connect failed: {e}"))?;
    set_timeout(&mut ws, Duration::from_secs(20));
    let subs = [
        json!({"jsonrpc":"2.0","id":1,"method":"eth_subscribe","params":["logs",{"topics":[[t_answer]]}]}),
        json!({"jsonrpc":"2.0","id":2,"method":"eth_subscribe",
               "params":["logs",{"address": addr_hex(&MORPHO),"topics":[[t_liq]]}]}),
    ];
    for s in subs {
        ws.send(Message::Text(s.to_string())).map_err(|e| format!("subscribe send: {e}"))?;
    }
    let mut sub_price = String::new();
    let mut sub_liq = String::new();
    let start = Instant::now();
    while sub_price.is_empty() || sub_liq.is_empty() {
        if start.elapsed() > Duration::from_secs(20) {
            return Err("no subscription confirmation in 20s".into());
        }
        let m = ws.read().map_err(|e| format!("subscribe read: {e}"))?;
        if let Message::Text(t) = m {
            let v: Value = serde_json::from_str(&t).unwrap_or(Value::Null);
            if let Some(err) = v.get("error") {
                return Err(format!("subscribe refused: {err}"));
            }
            match (v["id"].as_u64(), v["result"].as_str()) {
                (Some(1), Some(r)) => sub_price = r.to_string(),
                (Some(2), Some(r)) => sub_liq = r.to_string(),
                _ => {}
            }
        }
    }
    println!("[{}] feed: listening (standard logs feed) for Chainlink price updates and Morpho liquidations", ts());
    set_timeout(&mut ws, Duration::from_secs(15));

    let mut last_event = Instant::now();
    let mut beat = Instant::now();
    let (mut n_price, mut n_local, mut n_net, mut delays): (u32, u32, u32, Vec<i64>) = (0, 0, 0, Vec::new());
    loop {
        if beat.elapsed() >= Duration::from_secs(60) {
            let avg = if delays.is_empty() { "n/a".to_string() } else {
                format!("{} ms", delays.iter().sum::<i64>() / delays.len() as i64)
            };
            println!(
                "[{}] feed alive: {} Chainlink updates in the last minute (loans re-checked: {} by local math, {} by network read) | avg delay after block {}",
                ts(), n_price, n_local, n_net, avg
            );
            n_price = 0;
            n_local = 0;
            n_net = 0;
            delays.clear();
            beat = Instant::now();
        }
        if last_event.elapsed() > Duration::from_secs(SILENT_RECONNECT_S) {
            return Err(format!("WARNING no price updates for {SILENT_RECONNECT_S}s - feed looks dead"));
        }
        let msg = match ws.read() {
            Ok(m) => m,
            Err(tungstenite::Error::Io(e)) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
                let _ = ws.send(Message::Ping(vec![]));
                continue;
            }
            Err(e) => return Err(format!("dropped: {e}")),
        };
        let t_recv = Instant::now();
        let recv_ms = now_ms();
        let text = match msg {
            Message::Text(t) => t,
            Message::Close(_) => return Err("node closed the connection".into()),
            _ => continue,
        };
        let v: Value = match serde_json::from_str(&text) {
            Ok(v) => v,
            Err(_) => continue,
        };
        let Some(ev) = parse_event(&v, recv_ms) else { continue };
        if ev.sub == sub_price && ev.topics.first().map(|t| t.as_str()) == Some(t_answer) {
            last_event = Instant::now();
            n_price += 1;
            if let Some(d) = ev.delay_ms {
                delays.push(d);
            }
            match on_price(cfg, rpc, st, &ev, t_recv) {
                1 => n_local += 1,
                2 => n_net += 1,
                _ => {}
            }
        } else if ev.sub == sub_liq {
            on_liquidation(st, &ev, cfg);
        }
    }
}

/// A Chainlink aggregator posted a new answer. Returns 1 = re-checked by local math, 2 = by network read, 0 = nothing to check.
fn on_price(cfg: &Cfg, rpc: &Rpc, st: &Arc<Mutex<State>>, ev: &Ev, t_recv: Instant) -> u8 {
    let answer = ev.topics.get(1).and_then(|t| hex::decode(t.trim_start_matches("0x")).ok()).and_then(|b| positive_i256(&b, 0));
    let mut changed: HashMap<Addr, U256> = HashMap::new();
    let known;
    {
        let mut s = lock(st);
        known = s.agg_map.contains_key(&ev.address);
        if let (true, Some(answer)) = (known, answer) {
            let oracles = s.agg_map.get(&ev.address).cloned().unwrap_or_default();
            for o in oracles {
                if let Some(info) = s.oracles.get_mut(&o) {
                    for f in info.feeds.iter_mut().filter(|f| f.agg == ev.address) {
                        if f.answer.is_zero() || info.price.is_zero() {
                            continue;
                        }
                        let np = if f.sign > 0 {
                            info.price.checked_mul(answer).map(|x| x / f.answer)
                        } else {
                            info.price.checked_mul(f.answer).map(|x| x / answer)
                        };
                        if let Some(np) = np {
                            info.price = np;
                            f.answer = answer;
                        }
                    }
                    changed.insert(o, info.price);
                }
            }
        }
    }
    if known {
        check(cfg, st, &changed, ev, t_recv, "local price math");
        return 1;
    }
    // A feed we couldn't map (SVR, vault or other oracles): read those oracles' prices over the network instead.
    let unmapped: Vec<Addr> = lock(st).oracles.iter().filter(|(_, i)| i.feeds.is_empty()).map(|(o, _)| *o).collect();
    if unmapped.is_empty() {
        return 0;
    }
    let calls: Vec<(Addr, Vec<u8>)> = unmapped.iter().map(|o| (*o, sel("price()").to_vec())).collect();
    match rpc.multicall(&calls) {
        Ok(res) => {
            let prices: HashMap<Addr, U256> = unmapped
                .iter()
                .zip(res)
                .filter_map(|(o, (ok, d))| if ok { rd_u256(&d, 0).map(|p| (*o, p)) } else { None })
                .collect();
            check(cfg, st, &prices, ev, t_recv, "network read");
            2
        }
        Err(e) => {
            println!("[{}] price read failed: {}", ts(), rpc.redact(&e));
            0
        }
    }
}

fn check(cfg: &Cfg, st: &Arc<Mutex<State>>, prices: &HashMap<Addr, U256>, ev: &Ev, t_recv: Instant, how: &str) {
    let mut hits = Vec::new();
    {
        let mut s = lock(st);
        let now = Instant::now();
        let mut flag = Vec::new();
        for l in &s.hot {
            let Some(p) = s.params.get(&l.market) else { continue };
            let Some(price) = prices.get(&p.oracle) else { continue };
            let Some((coll, borrow)) = s.pos.get(&(l.market, l.user)) else { continue };
            let Some(hf) = hf_e6(*coll, *price, p.lltv, *borrow) else { continue };
            if hf >= 1_000_000 {
                continue;
            }
            let key = (l.market, l.user);
            if s.fired.get(&key).map(|t| now.duration_since(*t) < Duration::from_secs(20)).unwrap_or(false) {
                continue;
            }
            let lif = lif_wad(p.lltv).low_u128() as f64 / 1e18;
            hits.push((l.clone(), hf, l.debt_usd * (lif - 1.0)));
            flag.push(key);
        }
        let ms = now_ms();
        for k in flag {
            s.fired.insert(k, now);
            s.flagged.insert(k, ms);
        }
    }
    let ms_ready = t_recv.elapsed().as_secs_f64() * 1000.0;
    for (l, hf, bonus) in hits {
        let delay = ev.delay_ms.map(|d| format!("{d} ms")).unwrap_or_else(|| "n/a".into());
        println!(
            "[{}] !!! {}/{} HF {:.5} debt ${:.0} (bonus up to ~${:.0}) | price update in block {} (feed delay {}) | \
             ready {:.2} ms after it ({}) -> WOULD FIRE (watch only, nothing sent)",
            ts(), l.coll, l.loan, hf as f64 / 1e6, l.debt_usd, bonus, ev.block, delay, ms_ready, how
        );
        csv(&cfg.csv_path, &[
            ts(), "would_fire".into(), ev.block.to_string(),
            ev.delay_ms.map(|d| d.to_string()).unwrap_or_default(), format!("{ms_ready:.2}"),
            l.coll.clone(), l.loan.clone(), format!("{:.6}", hf as f64 / 1e6), format!("{:.2}", l.debt_usd),
            format!("{bonus:.2}"), addr_hex(&l.user), format!("0x{}", hex::encode(l.market)), how.into(),
        ]);
    }
}

/// Someone liquidated a Morpho loan. If it was one of ours, log who and whether we had flagged it first.
fn on_liquidation(st: &Arc<Mutex<State>>, ev: &Ev, cfg: &Cfg) {
    if ev.topics.len() < 4 {
        return;
    }
    let (Some(market), Some(caller), Some(borrower)) = (
        parse_b32(&ev.topics[1]),
        parse_addr(&ev.topics[2][26..]),
        parse_addr(&ev.topics[3][26..]),
    ) else {
        return;
    };
    let s = lock(st);
    if !s.hot_users.contains(&borrower) {
        return;
    }
    let loan = s.hot.iter().find(|l| l.user == borrower && l.market == market).cloned();
    let ours = match s.flagged.get(&(market, borrower)) {
        Some(ms) => format!("we flagged it {} ms before this reached us", now_ms() as i64 - *ms as i64),
        None => "we had NOT flagged it".to_string(),
    };
    drop(s);
    let (coll, loanl, debt) = loan.map(|l| (l.coll, l.loan, l.debt_usd)).unwrap_or_default();
    println!(
        "[{}]    competitor {} liquidated {} ({}/{} ${:.0}) in block {} | {}",
        ts(), &addr_hex(&caller)[..10], &addr_hex(&borrower)[..10], coll, loanl, debt, ev.block, ours
    );
    csv(&cfg.csv_path, &[
        ts(), "competitor".into(), ev.block.to_string(),
        ev.delay_ms.map(|d| d.to_string()).unwrap_or_default(), String::new(), coll, loanl, String::new(),
        format!("{debt:.2}"), String::new(), addr_hex(&borrower), format!("0x{}", hex::encode(market)),
        format!("{} by {} tx {}", ours, addr_hex(&caller), ev.tx),
    ]);
}
