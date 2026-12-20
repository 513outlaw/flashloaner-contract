//! morphofast - FAST Morpho Blue liquidation trigger for Base. WATCH ONLY: this program has no wallet, no key and
//! no code that sends a transaction.
//!
//! Settings come from config.txt next to the program (KEY=VALUE lines). Any of them can be overridden by an
//! environment variable with the same name (handy for test runs, e.g. HOT_HF=1.03).

mod abi;
mod feed;
mod hotlist;
mod out;
mod rpc;
mod state;

use std::collections::HashSet;
use std::sync::{Arc, Mutex};

#[derive(Clone)]
pub struct Cfg {
    pub rpc_url: String,
    pub ws_url: String,
    pub hot_hf: f64,
    pub api_hf_max: f64,
    pub min_debt_usd: f64,
    pub refresh_s: u64,
    pub skip_tokens: HashSet<String>,
    pub csv_path: String,
}

fn load_cfg(path: &str) -> Result<Cfg, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("can't read {path}: {e}"))?;
    let mut kv = std::collections::HashMap::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            kv.insert(k.trim().to_string(), v.trim().trim_matches('"').to_string());
        }
    }
    let get = |k: &str, d: &str| -> String {
        std::env::var(k).ok().filter(|v| !v.is_empty()).or_else(|| kv.get(k).cloned()).unwrap_or_else(|| d.to_string())
    };
    let rpc_url = get("RPC_URL", "");
    if !rpc_url.starts_with("https://") {
        return Err("config.txt needs RPC_URL=https://... (your node)".into());
    }
    let mut ws_url = get("WS_URL", "");
    if ws_url.is_empty() {
        ws_url = rpc_url.replacen("https://", "wss://", 1);
    }
    let num = |k: &str, d: &str| -> Result<f64, String> { get(k, d).parse::<f64>().map_err(|_| format!("{k} must be a number")) };
    Ok(Cfg {
        rpc_url,
        ws_url,
        hot_hf: num("HOT_HF", "1.05")?,
        api_hf_max: num("API_HF_MAX", "1.20")?,
        min_debt_usd: num("MIN_DEBT_USD", "50")?,
        refresh_s: num("REFRESH_S", "30")? as u64,
        skip_tokens: get("SKIP_TOKENS", "wbCOIN,WXRWA1,LCAP").split(',').map(|s| s.trim().to_string()).collect(),
        csv_path: get("CSV_PATH", "morphofast.csv"),
    })
}

fn main() {
    let path = std::env::args().nth(1).unwrap_or_else(|| "config.txt".to_string());
    let cfg = match load_cfg(&path) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("{e}");
            std::process::exit(1);
        }
    };
    let rpc = rpc::Rpc::new(&cfg.rpc_url);
    match rpc.chain_id() {
        Ok(8453) => {}
        Ok(id) => {
            eprintln!("RPC_URL is chain {id}, not Base mainnet (8453) - stopping");
            std::process::exit(1);
        }
        Err(e) => {
            eprintln!("can't reach the node: {}", rpc.redact(&e));
            std::process::exit(1);
        }
    }
    println!(
        "Morpho FAST liquidation trigger (Rust) | WATCH ONLY - sends nothing | hot list: HF < {}, debt >= ${}, refreshed every {}s",
        cfg.hot_hf, cfg.min_debt_usd, cfg.refresh_s
    );
    let st = Arc::new(Mutex::new(state::State::default()));
    if let Err(e) = hotlist::refresh_hot(&rpc, &st, &cfg)
        .and_then(|_| hotlist::refresh_positions(&rpc, &st))
        .and_then(|_| hotlist::refresh_prices(&rpc, &st))
    {
        println!("[{}] first load failed: {} (will keep retrying in the background)", out::ts(), rpc.redact(&e));
    }
    {
        let s = hotlist::lock(&st);
        let mapped = s.oracles.values().filter(|o| !o.feeds.is_empty()).count();
        let svr = s.oracles.values().filter(|o| o.svr).count();
        println!(
            "[{}] price math: {}/{} oracles use instant local math ({} Chainlink aggregators); {} are Chainlink SVR (auctioned, network read); {} other (network read) | {} loan positions loaded",
            out::ts(), mapped, s.oracles.len(), s.agg_map.len(), svr, s.oracles.len() - mapped - svr, s.pos.len()
        );
    }
    {
        let (r, s, c) = (rpc::Rpc::new(&cfg.rpc_url), st.clone(), cfg.clone());
        std::thread::spawn(move || hotlist::background(r, s, c));
    }
    feed::run(&cfg, &rpc, &st);
}
