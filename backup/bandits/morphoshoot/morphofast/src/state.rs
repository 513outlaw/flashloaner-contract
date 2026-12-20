//! state.rs - everything the hot path needs, kept in memory and refreshed in the background.

use crate::abi::{Addr, B32};
use primitive_types::U256;
use std::collections::{HashMap, HashSet};
use std::time::Instant;

pub const MORPHO: Addr = [
    0xbb, 0xbb, 0xbb, 0xbb, 0xbb, 0x9c, 0xc5, 0xe9, 0x0e, 0x3b, 0x3a, 0xf6, 0x4b, 0xda, 0xf6, 0x2c, 0x37, 0xee,
    0xff, 0xcb,
];

pub fn wad() -> U256 {
    U256::exp10(18)
}

#[derive(Clone)]
pub struct Loan {
    pub market: B32,
    pub user: Addr,
    pub coll: String,
    pub loan: String,
    pub debt_usd: f64,
    pub api_hf: f64,
}

#[derive(Clone)]
pub struct Params {
    pub oracle: Addr,
    pub lltv: U256,
}

#[derive(Clone)]
pub struct Feed {
    pub proxy: Addr,
    pub agg: Addr,
    /// +1 = oracle multiplies by this feed (BASE), -1 = divides (QUOTE)
    pub sign: i8,
    pub answer: U256,
}

#[derive(Clone)]
pub struct Oracle {
    pub price: U256,
    pub feeds: Vec<Feed>,
    /// Chainlink SVR (auctioned) - public answer runs ahead of what Morpho reads, so never local math.
    pub svr: bool,
}

#[derive(Default)]
pub struct State {
    pub hot: Vec<Loan>,
    pub params: HashMap<B32, Params>,
    pub oracles: HashMap<Addr, Oracle>,
    /// Chainlink aggregator (the contract that emits AnswerUpdated) -> oracles built on it
    pub agg_map: HashMap<Addr, Vec<Addr>>,
    /// (market, user) -> (collateral, borrow assets)
    pub pos: HashMap<(B32, Addr), (U256, U256)>,
    pub fired: HashMap<(B32, Addr), Instant>,
    /// when we flagged a loan (for comparing with the competitor who took it)
    pub flagged: HashMap<(B32, Addr), u128>,
    pub hot_users: HashSet<Addr>,
}

/// Liquidation incentive factor, same as Morpho: min(1.15, 1 / (1 - 0.3 * (1 - lltv))).
pub fn lif_wad(lltv: U256) -> U256 {
    let w = wad();
    let cap = w * U256::from(115u64) / U256::from(100u64);
    let denom = w - (U256::from(3u64) * (w - lltv.min(w)) / U256::from(10u64));
    if denom.is_zero() {
        return cap;
    }
    (w * w / denom).min(cap)
}

/// Health factor x 1e6 (1_000_000 = 1.00). None on bad numbers or overflow.
pub fn hf_e6(collateral: U256, price: U256, lltv: U256, borrow: U256) -> Option<u64> {
    if borrow.is_zero() || price.is_zero() {
        return None;
    }
    let max_borrow = collateral.checked_mul(price)? / U256::exp10(36);
    let max_borrow = max_borrow.checked_mul(lltv)? / wad();
    let hf = max_borrow.checked_mul(U256::from(1_000_000u64))? / borrow;
    if hf > U256::from(u64::MAX) {
        return Some(u64::MAX);
    }
    Some(hf.low_u64())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn lif_matches_morpho() {
        // lltv 86% -> 1/(1-0.3*0.14) = 1.04384...
        let l = lif_wad(U256::exp10(16) * U256::from(86u64));
        assert_eq!(l / U256::exp10(13), U256::from(104384u64));
    }
    #[test]
    fn hf_basic() {
        // 1 unit collateral (1e18) at price 1e36 (=1 loan unit per coll unit, 18/18 dec), lltv 0.8, borrow 0.8e18 -> 1.0
        let h = hf_e6(U256::exp10(18), U256::exp10(36), U256::exp10(17) * U256::from(8u64), U256::exp10(17) * U256::from(8u64));
        assert_eq!(h, Some(1_000_000));
    }
}
