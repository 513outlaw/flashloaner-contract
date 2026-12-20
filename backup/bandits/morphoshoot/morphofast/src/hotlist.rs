//! hotlist.rs - background work: pull near-liquidation loans from the Morpho API, map each market's oracle to the
//! Chainlink feeds it is built from, and keep loan positions + exact oracle prices fresh. Never on the hot path.

use crate::abi::*;
use crate::out::ts;
use crate::rpc::Rpc;
use crate::state::*;
use crate::Cfg;
use primitive_types::U256;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const API: &str = "https://blue-api.morpho.org/graphql";
const QUERY: &str = r#"query($hfMax: Float!, $skip: Int!) {
  marketPositions(first: 1000, skip: $skip, orderBy: HealthFactor, orderDirection: Asc,
    where: {chainId_in: [8453], healthFactor_gte: 0.5, healthFactor_lte: $hfMax}) {
    items { healthFactor user { address }
            market { marketId lltv loanAsset { symbol } collateralAsset { symbol } }
            state { borrowAssetsUsd } }
  }
}"#;

pub fn fetch_api(cfg: &Cfg) -> Result<(Vec<Loan>, usize), String> {
    let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(30)).user_agent("morphofast/0.1").build();
    let mut out = Vec::new();
    let mut seen: HashSet<(B32, Addr)> = HashSet::new();
    let mut past_first_page = 0usize;
    for page in 0..10 {
        let body = json!({"query": QUERY, "variables": {"hfMax": cfg.api_hf_max, "skip": page * 1000}});
        let v: Value = agent
            .post(API)
            .send_json(body)
            .map_err(|e| format!("Morpho API: {e}"))?
            .into_json()
            .map_err(|e| format!("Morpho API json: {e}"))?;
        if let Some(e) = v.get("errors").and_then(|e| e.get(0)) {
            return Err(format!("Morpho API: {}", e.get("message").and_then(|m| m.as_str()).unwrap_or("error")));
        }
        let items = v["data"]["marketPositions"]["items"].as_array().cloned().unwrap_or_default();
        let n = items.len();
        for p in items {
            let hf = match p["healthFactor"].as_f64() {
                Some(h) => h,
                None => continue,
            };
            let m = &p["market"];
            let coll = m["collateralAsset"]["symbol"].as_str().unwrap_or("").to_string();
            let loan = m["loanAsset"]["symbol"].as_str().unwrap_or("").to_string();
            let debt = p["state"]["borrowAssetsUsd"].as_f64().unwrap_or(0.0);
            if hf >= cfg.hot_hf || coll.is_empty() || debt < cfg.min_debt_usd || m["lltv"].is_null() {
                continue;
            }
            if cfg.skip_tokens.contains(&coll) || cfg.skip_tokens.contains(&loan) {
                continue;
            }
            let (Some(market), Some(user)) = (
                m["marketId"].as_str().and_then(parse_b32),
                p["user"]["address"].as_str().and_then(parse_addr),
            ) else {
                continue;
            };
            if !seen.insert((market, user)) {
                continue; // the API can repeat a loan across pages
            }
            if page > 0 {
                past_first_page += 1;
            }
            out.push(Loan { market, user, coll, loan, debt_usd: debt, api_hf: hf });
        }
        if n < 1000 {
            break;
        }
    }
    Ok((out, past_first_page))
}

fn load_params(rpc: &Rpc, st: &Arc<Mutex<State>>, markets: &[B32]) -> Result<(), String> {
    let need: Vec<B32> = {
        let s = lock(st);
        markets.iter().filter(|m| !s.params.contains_key(*m)).cloned().collect()
    };
    if need.is_empty() {
        return Ok(());
    }
    let s_params = sel("idToMarketParams(bytes32)");
    let calls: Vec<(Addr, Vec<u8>)> = need
        .iter()
        .map(|m| {
            let mut d = s_params.to_vec();
            d.extend_from_slice(m);
            (MORPHO, d)
        })
        .collect();
    let res = rpc.multicall(&calls)?;
    let mut s = lock(st);
    for (m, (ok, d)) in need.iter().zip(res) {
        if !ok {
            continue;
        }
        if let (Some(oracle), Some(lltv)) = (rd_addr(&d, 64), rd_u256(&d, 128)) {
            s.params.insert(*m, Params { oracle, lltv });
        }
    }
    Ok(())
}

/// For each new oracle: which Chainlink feeds it multiplies (BASE) / divides by (QUOTE), and the aggregator
/// behind each proxy (that contract emits AnswerUpdated). SVR (DualAggregator) oracles never use local math.
fn map_oracles(rpc: &Rpc, st: &Arc<Mutex<State>>, oracles: &[Addr]) -> Result<(), String> {
    let new: Vec<Addr> = {
        let s = lock(st);
        oracles.iter().filter(|o| !s.oracles.contains_key(*o)).cloned().collect()
    };
    if new.is_empty() {
        return Ok(());
    }
    let slots: [(&str, i8); 4] =
        [("BASE_FEED_1()", 1), ("BASE_FEED_2()", 1), ("QUOTE_FEED_1()", -1), ("QUOTE_FEED_2()", -1)];
    let calls: Vec<(Addr, Vec<u8>)> =
        new.iter().flat_map(|o| slots.iter().map(move |(f, _)| (*o, sel(f).to_vec()))).collect();
    let res = rpc.multicall(&calls)?;
    let mut feeds_of: Vec<Vec<Feed>> = Vec::new();
    for (i, _) in new.iter().enumerate() {
        let mut feeds = Vec::new();
        for (j, (_, sign)) in slots.iter().enumerate() {
            let (ok, d) = &res[i * 4 + j];
            if *ok && d.len() >= 32 {
                if let Some(a) = rd_addr(d, 0) {
                    if a != [0u8; 20] {
                        feeds.push(Feed { proxy: a, agg: a, sign: *sign, answer: U256::zero() });
                    }
                }
            }
        }
        feeds_of.push(feeds);
    }
    let flat: Vec<Addr> = feeds_of.iter().flatten().map(|f| f.proxy).collect();
    let aggs = if flat.is_empty() {
        vec![]
    } else {
        rpc.multicall(&flat.iter().map(|p| (*p, sel("aggregator()").to_vec())).collect::<Vec<_>>())?
    };
    let mut k = 0;
    for fs in feeds_of.iter_mut() {
        for f in fs.iter_mut() {
            if let Some((true, d)) = aggs.get(k) {
                if let Some(a) = rd_addr(d, 0) {
                    if a != [0u8; 20] {
                        f.agg = a; // otherwise the feed is not behind a proxy and emits its own events
                    }
                }
            }
            k += 1;
        }
    }
    let agg_list: Vec<Addr> = feeds_of.iter().flatten().map(|f| f.agg).collect();
    let kinds = if agg_list.is_empty() {
        vec![]
    } else {
        rpc.multicall(&agg_list.iter().map(|a| (*a, sel("typeAndVersion()").to_vec())).collect::<Vec<_>>())?
    };
    let svr_aggs: HashSet<Addr> = agg_list
        .iter()
        .zip(kinds.iter())
        .filter(|(_, (ok, d))| *ok && d.windows(14).any(|w| w == b"DualAggregator"))
        .map(|(a, _)| *a)
        .collect();
    let mut s = lock(st);
    for (o, feeds) in new.iter().zip(feeds_of) {
        if feeds.iter().any(|f| svr_aggs.contains(&f.agg)) {
            s.oracles.insert(*o, Oracle { price: U256::zero(), feeds: vec![], svr: true });
            continue;
        }
        for f in &feeds {
            let e = s.agg_map.entry(f.agg).or_default();
            if !e.contains(o) {
                e.push(*o);
            }
        }
        s.oracles.insert(*o, Oracle { price: U256::zero(), feeds, svr: false });
    }
    Ok(())
}

pub fn refresh_hot(rpc: &Rpc, st: &Arc<Mutex<State>>, cfg: &Cfg) -> Result<(), String> {
    let (hot, past_first_page) = fetch_api(cfg)?;
    let markets: Vec<B32> = hot.iter().map(|l| l.market).collect::<HashSet<_>>().into_iter().collect();
    load_params(rpc, st, &markets)?;
    let oracles: Vec<Addr> = {
        let s = lock(st);
        markets.iter().filter_map(|m| s.params.get(m).map(|p| p.oracle)).collect::<HashSet<_>>().into_iter().collect()
    };
    map_oracles(rpc, st, &oracles)?;
    let mut s = lock(st);
    // "price-driven" = the oracle follows a Chainlink market feed (normal or SVR), so a market drop can push the
    // loan under 1.00. Other oracles (fixed / vault-rate, e.g. big stablecoin loops) barely move in a dump.
    let (mut bonus_price, mut bonus_other, mut n_price) = (0.0, 0.0, 0usize);
    let mut by_bonus: Vec<(f64, &Loan)> = Vec::new();
    for l in &hot {
        if let Some(p) = s.params.get(&l.market) {
            let lif = lif_wad(p.lltv).low_u128() as f64 / 1e18;
            let b = l.debt_usd * (lif - 1.0);
            let price_driven = s.oracles.get(&p.oracle).map(|o| o.svr || !o.feeds.is_empty()).unwrap_or(false);
            if price_driven {
                bonus_price += b;
                n_price += 1;
                by_bonus.push((b, l));
            } else {
                bonus_other += b;
            }
        }
    }
    by_bonus.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let biggest: Vec<String> = by_bonus
        .iter()
        .take(3)
        .map(|(b, l)| format!("{}/{} HF {:.4} debt ${:.0} bonus ${:.0}", l.coll, l.loan, l.api_hf, l.debt_usd, b))
        .collect();
    let mut closest = hot.clone();
    closest.sort_by(|a, b| a.api_hf.partial_cmp(&b.api_hf).unwrap_or(std::cmp::Ordering::Equal));
    let top: Vec<String> = closest
        .iter()
        .take(3)
        .map(|l| format!("{}/{} {:.4} ${:.0}", l.coll, l.loan, l.api_hf, l.debt_usd))
        .collect();
    println!(
        "[{}] hot list: {} loans under HF {} in {} markets ({} found past the API's first 1000 results) | \
         price-driven: {} loans, ready bonus ~${:.0} (other oracles ~${:.0}) | closest: {} | biggest price-driven: {}",
        ts(),
        hot.len(),
        cfg.hot_hf,
        markets.len(),
        past_first_page,
        n_price,
        bonus_price,
        bonus_other,
        top.join(", "),
        biggest.join(", ")
    );
    s.hot_users = hot.iter().map(|l| l.user).collect();
    s.hot = hot;
    Ok(())
}

/// Each hot loan's collateral and debt (they only change when that loan or its market is touched).
pub fn refresh_positions(rpc: &Rpc, st: &Arc<Mutex<State>>) -> Result<(), String> {
    let hot = lock(st).hot.clone();
    if hot.is_empty() {
        return Ok(());
    }
    let s_pos = sel("position(bytes32,address)");
    let s_mkt = sel("market(bytes32)");
    let mut calls = Vec::new();
    let mut idx = Vec::new();
    let mut mkt_i: HashMap<B32, usize> = HashMap::new();
    for l in &hot {
        let mut d = s_pos.to_vec();
        d.extend_from_slice(&l.market);
        d.extend_from_slice(&word_addr(&l.user));
        idx.push(calls.len());
        calls.push((MORPHO, d));
        if !mkt_i.contains_key(&l.market) {
            mkt_i.insert(l.market, calls.len());
            let mut d = s_mkt.to_vec();
            d.extend_from_slice(&l.market);
            calls.push((MORPHO, d));
        }
    }
    let res = rpc.multicall(&calls)?;
    let mut pos = HashMap::new();
    for (l, i) in hot.iter().zip(idx) {
        let (ok1, p) = &res[i];
        let (ok2, m) = &res[mkt_i[&l.market]];
        if !(*ok1 && *ok2) {
            continue;
        }
        let (Some(bshares), Some(coll), Some(tba), Some(tbs)) =
            (rd_u256(p, 32), rd_u256(p, 64), rd_u256(m, 64), rd_u256(m, 96))
        else {
            continue;
        };
        if bshares.is_zero() {
            continue;
        }
        // borrow assets, rounded up like Morpho: shares * (totalAssets + 1) / (totalShares + 1e6)
        let num = match bshares.checked_mul(tba + U256::one()) {
            Some(n) => n,
            None => continue,
        };
        let den = tbs + U256::exp10(6);
        let borrow = (num + den - U256::one()) / den;
        pos.insert((l.market, l.user), (coll, borrow));
    }
    lock(st).pos = pos;
    Ok(())
}

/// Exact oracle prices and the feed answers they were built from: the base the local math multiplies from.
pub fn refresh_prices(rpc: &Rpc, st: &Arc<Mutex<State>>) -> Result<(), String> {
    let items: Vec<(Addr, Vec<Addr>)> =
        lock(st).oracles.iter().map(|(o, i)| (*o, i.feeds.iter().map(|f| f.proxy).collect())).collect();
    if items.is_empty() {
        return Ok(());
    }
    let s_price = sel("price()").to_vec();
    let s_latest = sel("latestRoundData()").to_vec();
    let mut calls = Vec::new();
    for (o, proxies) in &items {
        calls.push((*o, s_price.clone()));
        for p in proxies {
            calls.push((*p, s_latest.clone()));
        }
    }
    let res = rpc.multicall(&calls)?;
    let mut s = lock(st);
    let mut i = 0;
    for (o, proxies) in &items {
        let price = match &res[i] {
            (true, d) => rd_u256(d, 0),
            _ => None,
        };
        i += 1;
        let answers: Vec<Option<U256>> = proxies
            .iter()
            .map(|_| {
                let a = match &res[i] {
                    (true, d) => positive_i256(d, 32),
                    _ => None,
                };
                i += 1;
                a
            })
            .collect();
        if let Some(info) = s.oracles.get_mut(o) {
            if let Some(p) = price {
                info.price = p;
            }
            for (f, a) in info.feeds.iter_mut().zip(answers) {
                if let Some(a) = a {
                    f.answer = a;
                }
            }
        }
    }
    Ok(())
}

pub fn background(rpc: Rpc, st: Arc<Mutex<State>>, cfg: Cfg) {
    let mut last_hot = Instant::now();
    loop {
        if last_hot.elapsed() >= Duration::from_secs(cfg.refresh_s) {
            last_hot = Instant::now();
            if let Err(e) = refresh_hot(&rpc, &st, &cfg) {
                println!("[{}] hot list refresh failed: {}", ts(), rpc.redact(&e));
            }
        }
        if let Err(e) = refresh_positions(&rpc, &st).and_then(|_| refresh_prices(&rpc, &st)) {
            println!("[{}] position/price refresh failed: {}", ts(), rpc.redact(&e));
        }
        std::thread::sleep(Duration::from_secs(2));
    }
}

pub fn lock(st: &Arc<Mutex<State>>) -> std::sync::MutexGuard<'_, State> {
    st.lock().unwrap_or_else(|e| e.into_inner())
}
