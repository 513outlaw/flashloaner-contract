//! Streaming best bid / best ask from exchange websockets (public data, no keys).
//! Market index: 0 = ETH/USD(C), 1 = ETH/USDT, 2 = ETH/BTC (exchange-native, ETH priced in BTC).

use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tungstenite::{connect, Message};

#[derive(Clone, Copy, Debug)]
pub struct Top {
    pub bid: f64,
    pub bid_sz: f64,
    pub ask: f64,
    pub ask_sz: f64,
    pub at: Instant,
}

pub type Books = Arc<Mutex<HashMap<(String, usize), Top>>>;

pub const SUPPORTED: &[&str] = &["coinbase", "kraken", "gate", "okx", "bybit", "binanceus", "binance"];

/// Base-tier taker fees in % (same sources as scripts/cex_dex_gap.py FEES). Override with TAKER_FEES.
pub fn default_fee_pct(ex: &str) -> f64 {
    match ex {
        "coinbase" => 0.60,
        "kraken" => 0.40,
        "gate" => 0.10,
        "okx" => 0.10,
        "bybit" => 0.10,
        "binanceus" => 0.60,
        "binance" => 0.10,
        _ => 0.60,
    }
}

fn symbols(ex: &str) -> [&'static str; 3] {
    match ex {
        "coinbase" => ["ETH-USD", "ETH-USDT", "ETH-BTC"],
        "kraken" => ["ETH/USDC", "ETH/USDT", "ETH/BTC"],
        "gate" => ["ETH_USDC", "ETH_USDT", "ETH_BTC"],
        "okx" => ["ETH-USDC", "ETH-USDT", "ETH-BTC"],
        "bybit" => ["ETHUSDC", "ETHUSDT", "ETHBTC"],
        _ => ["ETHUSDC", "ETHUSDT", "ETHBTC"], // binance / binance.us
    }
}

fn f(v: &Value) -> f64 {
    match v {
        Value::String(s) => s.parse().unwrap_or(0.0),
        Value::Number(n) => n.as_f64().unwrap_or(0.0),
        _ => 0.0,
    }
}

/// Start one thread per exchange; it reconnects by itself.
pub fn start(exchanges: &[String], books: Books) {
    for ex in exchanges {
        let ex = ex.clone();
        let books = books.clone();
        std::thread::spawn(move || loop {
            if let Err(e) = run(&ex, &books) {
                eprintln!("  {ex} feed: {e} (reconnecting in 3s)");
            }
            std::thread::sleep(Duration::from_secs(3));
        });
    }
}

fn run(ex: &str, books: &Books) -> Result<(), String> {
    let syms = symbols(ex);
    let idx = |s: &str| syms.iter().position(|x| x.eq_ignore_ascii_case(s));
    let (url, sub): (String, Option<Value>) = match ex {
        "coinbase" => ("wss://ws-feed.exchange.coinbase.com".into(),
            Some(json!({"type": "subscribe", "product_ids": syms, "channels": ["ticker"]}))),
        "kraken" => ("wss://ws.kraken.com/v2".into(),
            Some(json!({"method": "subscribe", "params": {"channel": "ticker", "symbol": syms, "event_trigger": "bbo"}}))),
        "gate" => ("wss://api.gateio.ws/ws/v4/".into(),
            Some(json!({"time": 0, "channel": "spot.book_ticker", "event": "subscribe", "payload": syms}))),
        "okx" => ("wss://ws.okx.com:8443/ws/v5/public".into(),
            Some(json!({"op": "subscribe", "args": syms.iter().map(|s| json!({"channel": "bbo-tbt", "instId": s})).collect::<Vec<_>>()}))),
        "bybit" => ("wss://stream.bybit.com/v5/public/spot".into(),
            Some(json!({"op": "subscribe", "args": syms.iter().map(|s| format!("orderbook.1.{s}")).collect::<Vec<_>>()}))),
        "binanceus" | "binance" => {
            let host = if ex == "binance" { "stream.binance.com:9443" } else { "stream.binance.us:9443" };
            let streams: Vec<String> = syms.iter().map(|s| format!("{}@bookTicker", s.to_lowercase())).collect();
            (format!("wss://{host}/stream?streams={}", streams.join("/")), None)
        }
        _ => return Err(format!("unsupported exchange {ex}")),
    };
    let (mut ws, _) = connect(url.as_str()).map_err(|e| e.to_string())?;
    if let Some(s) = sub {
        ws.send(Message::Text(s.to_string())).map_err(|e| e.to_string())?;
    }
    eprintln!("  {ex} feed connected");
    let mut last_ping = Instant::now();
    loop {
        // OKX and Bybit drop quiet connections without an app-level ping
        if last_ping.elapsed() > Duration::from_secs(15) {
            let p = match ex { "okx" => Some("ping".to_string()), "bybit" => Some(r#"{"op":"ping"}"#.to_string()), _ => None };
            if let Some(p) = p { ws.send(Message::Text(p)).map_err(|e| e.to_string())?; }
            last_ping = Instant::now();
        }
        let msg = ws.read().map_err(|e| e.to_string())?;
        let txt = match msg {
            Message::Text(t) => t,
            Message::Close(_) => return Err("closed".into()),
            _ => continue,
        };
        let v: Value = match serde_json::from_str(&txt) { Ok(v) => v, Err(_) => continue };
        let put = |i: Option<usize>, bid: f64, bsz: f64, ask: f64, asz: f64| {
            if let Some(i) = i {
                let mut b = books.lock().unwrap();
                let e = b.entry((ex.to_string(), i)).or_insert(Top { bid: 0.0, bid_sz: 0.0, ask: 0.0, ask_sz: 0.0, at: Instant::now() });
                if bid > 0.0 { e.bid = bid; e.bid_sz = bsz; }
                if ask > 0.0 { e.ask = ask; e.ask_sz = asz; }
                e.at = Instant::now();
            }
        };
        match ex {
            "coinbase" => if v["type"] == "ticker" {
                put(idx(v["product_id"].as_str().unwrap_or("")), f(&v["best_bid"]), f(&v["best_bid_size"]),
                    f(&v["best_ask"]), f(&v["best_ask_size"]));
            },
            "kraken" => if v["channel"] == "ticker" {
                for d in v["data"].as_array().into_iter().flatten() {
                    put(idx(d["symbol"].as_str().unwrap_or("")), f(&d["bid"]), f(&d["bid_qty"]), f(&d["ask"]), f(&d["ask_qty"]));
                }
            },
            "gate" => if v["event"] == "update" {
                let r = &v["result"];
                put(idx(r["s"].as_str().unwrap_or("")), f(&r["b"]), f(&r["B"]), f(&r["a"]), f(&r["A"]));
            },
            "okx" => {
                let i = idx(v["arg"]["instId"].as_str().unwrap_or(""));
                for d in v["data"].as_array().into_iter().flatten() {
                    let (b, a) = (&d["bids"][0], &d["asks"][0]);
                    put(i, f(&b[0]), f(&b[1]), f(&a[0]), f(&a[1]));
                }
            }
            "bybit" => {
                let d = &v["data"];
                let (b, a) = (&d["b"][0], &d["a"][0]);
                put(idx(d["s"].as_str().unwrap_or("")), f(&b[0]), f(&b[1]), f(&a[0]), f(&a[1]));
            }
            _ => {
                let d = &v["data"];
                put(idx(d["s"].as_str().unwrap_or("")), f(&d["b"]), f(&d["B"]), f(&d["a"]), f(&d["A"]));
            }
        }
    }
}
