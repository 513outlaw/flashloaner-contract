// Fire / no-fire decision for the CEX-DEX bot. Called from Rust over FFI (src/trigger.rs).
// Pure math, no I/O, no allocation: one call per (exchange, market, size, direction) per block.
// PAPER ONLY: "fire" here means "count a paper trade"; nothing in this crate places orders or sends txs.
#include <cmath>
#include <cstdint>

extern "C" {

// One possible trade. Amounts are in coins (not raw units).
struct CexDexOpp {
    int32_t dir;            // 0 = A: sell base in pool, buy back on exchange; 1 = B: buy base in pool, sell on exchange
    double size_usd;        // trade size in dollars
    double base;            // coin amount traded (A: sold in pool; B: unused, pool_out is the coins bought)
    double quote_in;        // B: quote paid into the pool
    double pool_out;        // A: quote received from the pool; B: base received from the pool (exact pool quote)
    double cex_bid, cex_bid_size;  // exchange best bid (quote per base) and its size in base
    double cex_ask, cex_ask_size;  // exchange best ask and its size
    double cex_age_ms;      // how old the exchange price is
    double taker_fee;       // exchange taker fee as a fraction (0.001 = 0.1%)
    double usd_per_quote;   // 1 for USD/USDC/USDT, ETH price for ETH-quoted markets
    double cost_usd;        // gas + builder tip for the on-chain swap
    double min_net_pct;     // fire only at or above this net % of size (project rule 0.3)
    double max_age_ms;      // exchange price older than this = no fire
    double chain_have;      // coins available in the contract for the side we pay
    double exch_have;       // coins available on the exchange for the side we pay
    double day_pnl_usd;     // today's paper P&L for this account
    double day_loss_cap_usd;// stop for the day at this loss (project rule $500)
};

struct CexDexDecision {
    int32_t fire;           // 1 = take it
    int32_t reason;         // 0 ok, 1 below min, 2 book too thin, 3 stale price, 4 no inventory, 5 daily cap, 6 bad input
    double net_usd;         // profit after exchange fee, pool fee/slippage (in pool_out), gas and tip
    double net_pct;
    double chain_pay;       // coins the contract pays (A: base, B: quote_in)
    double chain_get;       // coins the contract receives
    double exch_pay;        // coins paid on the exchange (A: quote incl. fee, B: base)
    double exch_get;        // coins received on the exchange
};

int32_t cexdex_decide(const CexDexOpp* o, CexDexDecision* d) {
    *d = CexDexDecision{0, 6, 0, 0, 0, 0, 0, 0};
    if (!o || o->size_usd <= 0 || o->pool_out <= 0 || o->cex_bid <= 0 || o->cex_ask <= 0 ||
        !std::isfinite(o->pool_out))
        return 0;
    if (o->dir == 0) {
        // A: contract sells `base` for pool_out quote; exchange buys `base` back at the ask (+ fee)
        if (o->base > o->cex_ask_size) { d->reason = 2; return 0; }
        double back = o->base * o->cex_ask * (1.0 + o->taker_fee);
        d->net_usd = (o->pool_out - back) * o->usd_per_quote - o->cost_usd;
        d->chain_pay = o->base;  d->chain_get = o->pool_out;
        d->exch_pay = back;      d->exch_get = o->base;
    } else {
        // B: contract pays quote_in for pool_out base; exchange sells that base at the bid (- fee)
        if (o->pool_out > o->cex_bid_size) { d->reason = 2; return 0; }
        double sold = o->pool_out * o->cex_bid * (1.0 - o->taker_fee);
        d->net_usd = (sold - o->quote_in) * o->usd_per_quote - o->cost_usd;
        d->chain_pay = o->quote_in; d->chain_get = o->pool_out;
        d->exch_pay = o->pool_out;  d->exch_get = sold;
    }
    d->net_pct = d->net_usd / o->size_usd * 100.0;
    if (std::fabs(d->net_pct) > 20.0) { d->reason = 6; return 0; }  // that far off = bad read, not a trade
    if (o->cex_age_ms > o->max_age_ms) { d->reason = 3; return 0; }
    if (d->net_pct < o->min_net_pct) { d->reason = 1; return 0; }
    if (o->day_pnl_usd <= -o->day_loss_cap_usd) { d->reason = 5; return 0; }
    if (o->chain_have < d->chain_pay || o->exch_have < d->exch_pay) { d->reason = 4; return 0; }
    d->fire = 1; d->reason = 0;
    return 1;
}

}  // extern "C"
