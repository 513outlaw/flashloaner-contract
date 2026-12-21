#!/usr/bin/env python3
"""PAPER TEST ONLY: track a concentrated-liquidity position on a Uniswap-V3-style pool
block by block and re-centre it when the price leaves the band. Nothing is signed or sent.

Every number comes from the pool itself (slot0, liquidity, feeGrowthGlobal0/1) on a free RPC.
Fees are what your liquidity would have earned from other people's swaps, diluted by your own
share: fees = d(feeGrowthGlobal) / 2^128 * myL * L / (L + myL), only while the price is in band.
Re-centring is charged the pool fee on half the position plus a gas allowance.

  python3 scripts/lp_rebalance_paper.py
  POOL=0x7aea2e8a3843516afa07293a10ac8e49906dabd1 CAPITAL_USD=200000 HALF_WIDTH_TICKS=50 python3 scripts/lp_rebalance_paper.py

Env: RPC (default https://mainnet.base.org, free), POOL, USD_POOL (token0 or token1 of POOL vs USDC,
default Base Uni V3 WETH/USDC 0.05%), CAPITAL_USD, HALF_WIDTH_TICKS, GAS_USD (per rebalance),
POLL_SECONDS, LOG_EVERY (blocks), CSV (output file).
Debt mode (Aave interestRateModes=2 / Revert Lend style: part of the LP is borrowed and kept as debt):
DEBT_USD (how much of CAPITAL_USD is borrowed, default 0), DEBT_APR (variable borrow rate, e.g. 0.06;
read it live from the lender, default 0). Interest is charged per second and taken out of NET.
"""
import csv, json, math, os, sys, time, urllib.request
from datetime import datetime, timezone

RPC = os.environ.get("RPC", "https://mainnet.base.org")
POOL = os.environ.get("POOL", "0x7aea2e8a3843516afa07293a10ac8e49906dabd1").lower()
USD_POOL = os.environ.get("USD_POOL", "0xd0b53d9277642d899df5c87a3966a349a798f224").lower()
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
CAPITAL = float(os.environ.get("CAPITAL_USD", "200000"))
HALF = int(os.environ.get("HALF_WIDTH_TICKS", "50"))
GAS_USD = float(os.environ.get("GAS_USD", "0.02"))
POLL = float(os.environ.get("POLL_SECONDS", "2"))
LOG_EVERY = int(os.environ.get("LOG_EVERY", "30"))
DEBT = float(os.environ.get("DEBT_USD", "0"))
DEBT_APR = float(os.environ.get("DEBT_APR", "0"))
CSV_OUT = os.environ.get("CSV", "lp_paper.csv")
Q128 = 2 ** 128

SEL = {"slot0": "0x3850c7bd", "liquidity": "0x1a686502", "fg0": "0xf3058399", "fg1": "0x46141319",
       "token0": "0x0dfe1681", "token1": "0xd21220a7", "fee": "0xddca3f43", "tickSpacing": "0xd0c93a7c",
       "decimals": "0x313ce567"}


def rpc_batch(calls):
    body = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
    for attempt in range(5):
        try:
            req = urllib.request.Request(RPC, json.dumps(body).encode(), {"Content-Type": "application/json"})
            out = json.loads(urllib.request.urlopen(req, timeout=15).read())
            out = sorted(out, key=lambda r: r["id"])
            if any("error" in r for r in out):
                raise RuntimeError(str([r.get("error") for r in out if "error" in r])[:200])
            return [r["result"] for r in out]
        except Exception as e:  # free node: back off and retry
            if attempt == 4:
                raise
            time.sleep(1.5 * (attempt + 1))


def call(to, sel, block="latest"):
    return ("eth_call", [{"to": to, "data": sel}, block])


def word(h, i=0):
    return int(h[2 + 64 * i: 2 + 64 * (i + 1)], 16)


def sword24(v):
    v &= (1 << 256) - 1
    return v - (1 << 256) if v >> 255 else v


def amounts_for_L(L, sp, sa, sb):
    """token0/token1 raw amounts held by liquidity L in [sa, sb] at sqrt price sp (all sqrt as floats)."""
    s = min(max(sp, sa), sb)
    a0 = L * (sb - s) / (s * sb)
    a1 = L * (s - sa)
    return a0, a1


def sqrt_at(tick):
    return math.sqrt(1.0001 ** tick)


def main():
    t0, t1, dec_fee, ts, b = rpc_batch([call(POOL, SEL["token0"]), call(POOL, SEL["token1"]), call(POOL, SEL["fee"]),
                                        call(POOL, SEL["tickSpacing"]), ("eth_blockNumber", [])])
    t0 = "0x" + t0[-40:]; t1 = "0x" + t1[-40:]
    fee = word(dec_fee) / 1e6
    spacing = sword24(word(ts))
    d0, d1 = (word(x) for x in rpc_batch([call(t0, SEL["decimals"]), call(t1, SEL["decimals"])]))
    u0, u1 = rpc_batch([call(USD_POOL, SEL["token0"]), call(USD_POOL, SEL["token1"])])
    u0 = "0x" + u0[-40:]; u1 = "0x" + u1[-40:]
    usd_side = t0 if t0 in (u0, u1) else t1  # which POOL token the USD pool prices
    print(f"PAPER TEST, not real money. Pool {POOL} fee {fee*100:.4f}% spacing {spacing}; token0 {t0} ({d0}d) token1 {t1} ({d1}d)")
    print(f"USD from {USD_POOL} ({usd_side} vs USDC). Capital ${CAPITAL:,.0f}, band +/-{HALF} ticks, RPC {RPC}")

    def read(block="latest"):
        s0, L, g0, g1, us0 = rpc_batch([call(POOL, SEL["slot0"], block), call(POOL, SEL["liquidity"], block),
                                        call(POOL, SEL["fg0"], block), call(POOL, SEL["fg1"], block),
                                        call(USD_POOL, SEL["slot0"], block)])
        sp = word(s0, 0) / 2 ** 96
        tick = sword24(word(s0, 1))
        usp = (word(us0, 0) / 2 ** 96) ** 2  # USD pool: token1 per token0 (raw)
        # USD price of usd_side token
        if u0 == usd_side:   # usd_side is token0 of USD pool, USDC is token1 (6 dec)
            px = usp * 10 ** (int(d0 if usd_side == t0 else d1)) / 1e6
        else:                # usd_side is token1, USDC token0
            px = (1 / usp) * 10 ** (int(d0 if usd_side == t0 else d1)) / 1e6
        p_raw = sp * sp  # token1 raw per token0 raw
        if usd_side == t0:
            usd0 = px / 10 ** d0
            usd1 = px / 10 ** d0 / p_raw  # 1 raw token1 = 1/p_raw raw token0
        else:
            usd1 = px / 10 ** d1
            usd0 = px / 10 ** d1 * p_raw
        return dict(sp=sp, tick=tick, L=word(L), g0=word(g0), g1=word(g1), usd0=usd0, usd1=usd1)

    def open_pos(st, capital):
        base = st["tick"] // spacing * spacing
        lo, hi = base - HALF // spacing * spacing, base + (HALF // spacing + 1) * spacing
        sa, sb = sqrt_at(lo), sqrt_at(hi)
        a0, a1 = amounts_for_L(1.0, st["sp"], sa, sb)
        per_L = a0 * st["usd0"] + a1 * st["usd1"]
        myL = capital / per_L
        h0, h1 = amounts_for_L(myL, st["sp"], sa, sb)
        return dict(lo=lo, hi=hi, sa=sa, sb=sb, L=myL, hold0=h0, hold1=h1)

    st = read()
    pos = open_pos(st, CAPITAL)
    fees_usd = 0.0; costs = 0.0; rebal = 0; blocks = 0; inrange_blocks = 0
    last = st; last_block = int(rpc_batch([("eth_blockNumber", [])])[0], 16)
    start = time.time(); next_log = last_block
    with open(CSV_OUT, "a", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["utc", "block", "tick", "lo", "hi", "in_range", "fees_usd", "costs_usd", "lp_value_usd", "debt_interest_usd", "hodl_usd", "net_vs_hodl_usd", "rebalances"])
        while True:
            time.sleep(POLL)
            try:
                bn = int(rpc_batch([("eth_blockNumber", [])])[0], 16)
                if bn == last_block:
                    continue
                st = read(hex(bn))
            except Exception as e:
                print("rpc error:", str(e)[:120]); continue
            blocks += bn - last_block; last_block = bn
            inr = pos["lo"] <= st["tick"] < pos["hi"] and pos["lo"] <= last["tick"] < pos["hi"]
            if inr:
                inrange_blocks += 1
                dil = st["L"] / (st["L"] + pos["L"]) if st["L"] else 0
                f0 = (st["g0"] - last["g0"]) % (1 << 256) / Q128 * pos["L"] * dil
                f1 = (st["g1"] - last["g1"]) % (1 << 256) / Q128 * pos["L"] * dil
                fees_usd += f0 * st["usd0"] + f1 * st["usd1"]
            a0, a1 = amounts_for_L(pos["L"], st["sp"], pos["sa"], pos["sb"])
            lp_val = a0 * st["usd0"] + a1 * st["usd1"]
            hodl = pos["hold0"] * st["usd0"] + pos["hold1"] * st["usd1"]
            if not (pos["lo"] <= st["tick"] < pos["hi"]):
                # re-centre: pay pool fee on half the value + gas; IL vs the old band is already in lp_val
                c = lp_val / 2 * fee + GAS_USD
                costs += c; rebal += 1
                new_cap = lp_val
                old = pos
                pos = open_pos(st, new_cap)
                # keep hodl baseline = original coins
                pos["hold0"], pos["hold1"] = old["hold0"], old["hold1"]
                print(f"block {bn}: tick {st['tick']} left [{old['lo']},{old['hi']}) -> re-centre [{pos['lo']},{pos['hi']}) cost ${c:,.2f}")
                a0, a1 = amounts_for_L(pos["L"], st["sp"], pos["sa"], pos["sb"]); lp_val = a0 * st["usd0"] + a1 * st["usd1"]
            last = st
            hrs = (time.time() - start) / 3600
            interest = DEBT * DEBT_APR * hrs / 8760
            net = lp_val + fees_usd - costs - interest - hodl
            if bn >= next_log:
                next_log = bn + LOG_EVERY
                now = datetime.now(timezone.utc).strftime("%H:%M:%S")
                print(f"{now} block {bn} tick {st['tick']} band [{pos['lo']},{pos['hi']}) in-range {inrange_blocks}/{blocks} | fees ${fees_usd:,.2f} costs ${costs:,.2f} debt int ${interest:,.2f} | LP ${lp_val:,.0f} vs hold ${hodl:,.0f} | NET vs hold ${net:+,.2f} | rebal {rebal} | {hrs:.2f}h")
                w.writerow([now, bn, st["tick"], pos["lo"], pos["hi"], int(inr), round(fees_usd, 4), round(costs, 4), round(lp_val, 2), round(interest, 4), round(hodl, 2), round(net, 4), rebal])
                fh.flush()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
