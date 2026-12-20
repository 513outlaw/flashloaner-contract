//! FFI to the C++ fire/no-fire decision in cpp/trigger.cpp.

#[repr(C)]
#[derive(Default, Clone, Copy)]
pub struct Opp {
    pub dir: i32,
    pub size_usd: f64,
    pub base: f64,
    pub quote_in: f64,
    pub pool_out: f64,
    pub cex_bid: f64,
    pub cex_bid_size: f64,
    pub cex_ask: f64,
    pub cex_ask_size: f64,
    pub cex_age_ms: f64,
    pub taker_fee: f64,
    pub usd_per_quote: f64,
    pub cost_usd: f64,
    pub min_net_pct: f64,
    pub max_age_ms: f64,
    pub chain_have: f64,
    pub exch_have: f64,
    pub day_pnl_usd: f64,
    pub day_loss_cap_usd: f64,
}

#[repr(C)]
#[derive(Default, Clone, Copy, Debug)]
pub struct Decision {
    pub fire: i32,
    pub reason: i32,
    pub net_usd: f64,
    pub net_pct: f64,
    pub chain_pay: f64,
    pub chain_get: f64,
    pub exch_pay: f64,
    pub exch_get: f64,
}

extern "C" {
    fn cexdex_decide(o: *const Opp, d: *mut Decision) -> i32;
}

pub fn decide(o: &Opp) -> Decision {
    let mut d = Decision::default();
    unsafe {
        cexdex_decide(o, &mut d);
    }
    d
}

pub fn reason(r: i32) -> &'static str {
    match r {
        0 => "PAPER TRADE",
        1 => "below min",
        2 => "book too thin",
        3 => "stale price",
        4 => "no inventory",
        5 => "daily loss cap",
        _ => "bad input",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base_opp() -> Opp {
        Opp {
            size_usd: 500.0, cex_bid: 1550.0, cex_bid_size: 10.0, cex_ask: 1552.0, cex_ask_size: 10.0,
            taker_fee: 0.001, usd_per_quote: 1.0, cost_usd: 0.27, min_net_pct: 0.3, max_age_ms: 2000.0,
            chain_have: 1e9, exch_have: 1e9, day_loss_cap_usd: 500.0, ..Default::default()
        }
    }

    #[test]
    fn a_direction_math() {
        // sell 0.32237 ETH in the pool for $500.00, buy back at 1552 + 0.1% fee
        let mut o = base_opp();
        o.dir = 0; o.base = 500.0 / 1551.0; o.pool_out = 500.0;
        let d = decide(&o);
        let back = o.base * 1552.0 * 1.001;
        assert!((d.net_usd - (500.0 - back - 0.27)).abs() < 1e-9);
        assert_eq!(d.fire, 0); assert_eq!(d.reason, 1);
    }

    #[test]
    fn b_direction_fires_when_gap_is_big() {
        // pool gives 0.33 ETH for $500 (=$1,515/ETH), exchange bid 1550: +2.3% before fee
        let mut o = base_opp();
        o.dir = 1; o.quote_in = 500.0; o.pool_out = 0.33;
        let d = decide(&o);
        assert_eq!(d.fire, 1, "{:?}", d);
        assert!((d.net_usd - (0.33 * 1550.0 * 0.999 - 500.0 - 0.27)).abs() < 1e-9);
    }

    #[test]
    fn guards() {
        let mut o = base_opp();
        o.dir = 1; o.quote_in = 500.0; o.pool_out = 0.33;
        o.cex_age_ms = 5000.0; assert_eq!(decide(&o).reason, 3);
        o.cex_age_ms = 0.0; o.exch_have = 0.1; assert_eq!(decide(&o).reason, 4);
        o.exch_have = 1e9; o.day_pnl_usd = -600.0; assert_eq!(decide(&o).reason, 5);
        o.day_pnl_usd = 0.0; o.cex_bid_size = 0.1; assert_eq!(decide(&o).reason, 2);
    }
}
