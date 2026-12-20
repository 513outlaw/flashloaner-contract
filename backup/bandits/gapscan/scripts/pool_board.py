"""Every pool, one line each, then every pool against every other pool (both ways, sized per pool).
QUOTE ONLY: no transactions. Runs on your free node list (~/.eth_free_rpcs, same as cex_dex_gap.py).

For each pair the live bots trade (alldex.PAIRS: ETH/USDC, ETH/USDT, ETH/WBTC, USDT/WBTC, USDC/USDT,
USDC/USDG, ETH/wstETH, ETH/weETH, WBTC/cbBTC, USDC/cbBTC) it finds every pool on Uniswap V2/V3/V4
(all fee tiers), Sushi V2/V3, Pancake V2/V3, Curve, Fluid, Ekubo, Balancer ids you list, and prints:

  1. One line per pool: exchange + fee tier, full address (or V4/Ekubo id), and that pool's own price:
       on-chain quote at block N: "you pay X to buy 1 <coin>, you get Y to sell 1 <coin>" (small probe size)
       DexPaprika price of that pool, with how long ago it last traded
     plus one line with Uniswap Trading API's own best-route price.
  2. Every pool vs every other pool, both starting coins, at sizes from tiny to large (SIZES env,
     multiples of the probe size). Screening uses the real quote on each pool; the best routes per pair
     are then re-quoted as one exact flash-loan round trip (MultiTokenArb.quote, Morpho 0-fee loan),
     so the number shown is what the contract would get, minus gas.

  python3 scripts/pool_board.py                 # one pass
  LOOP_SECONDS=12 python3 scripts/pool_board.py # every block
  PAIRS_ONLY=ETH/USDC,WBTC/cbBTC                # just some pairs
Writes every pool line to pool_board_pools.csv and every route to pool_board_routes.csv.
"""
import csv, os, sys, time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cex_dex_gap as g  # noqa: E402  (free-node list, retries, QuoteLens + state override)
import alldex as ad  # noqa: E402
import price_sources as ps  # noqa: E402

mw, log = g.mw, g.log
SIZES = [float(x) for x in (os.environ.get("SIZES") or "1,5,20,100,400").split(",") if x.strip()]
TOP_EXACT = int(os.environ.get("TOP_EXACT") or 5)
SHOW = int(os.environ.get("SHOW") or 5)
MIN_NET_PCT = float(os.environ.get("MIN_NET_PCT") or 0.3)
LOOP = float(os.environ.get("LOOP_SECONDS") or 0)
# Sizes ramp up to MAX_DEPTH_PCT of the deepest pool in the pair (its DexPaprika liquidity_usd);
# a pair whose depth isn't known yet uses SIZES. Each size is 2.5x the last, from the probe size.
MAX_DEPTH_PCT = float(os.environ.get("MAX_DEPTH_PCT") or 5)


def sizes_for(vs, dp, a, b, probe_usd):
    liq = [d[3] for v in vs for d in [dp.get((ps.dp_pool_id(v), a, b))] if d and len(d) > 3 and d[3]]
    if not liq or not probe_usd:
        return SIZES
    cap = max(liq) * MAX_DEPTH_PCT / 100
    out, m = [], 1.0
    while m * probe_usd <= cap and len(out) < 14:
        out.append(m)
        m *= 2.5
    return out or [1.0]


GAS_UNITS = 21_000 + 2 * 150_000 + 60_000  # flash loan + two swaps, typical
SYM = {ad.WETH: "ETH", ad.USDC: "USDC", ad.USDT: "USDT", ad.WBTC: "WBTC", ad.CBBTC: "cbBTC", ad.USDG: "USDG",
       ad.WSTETH: "wstETH", ad.WEETH: "weETH"}
# Probe size per coin (whole coins): small enough for thin pools, big enough to be real.
PROBE = {ad.WETH: 0.05, ad.WSTETH: 0.05, ad.WEETH: 0.05, ad.WBTC: 0.002, ad.CBBTC: 0.002,
         ad.USDC: 100, ad.USDT: 100, ad.USDG: 100}


def lens(datas, tag):
    """Raw revert data of many MultiTokenArb.quote() calls, 25 per eth_call."""
    revs = []
    for k in range(0, len(datas), g.QUOTES_PER_CALL):
        part = datas[k:k + g.QUOTES_PER_CALL]
        call = {"from": g.FROM, "to": g.LENS, "gas": hex(30_000_000),
                "data": "0x" + (g.S_RUN + ad.encode(["address", "bytes[]"], [g.FAKE, part])).hex()}
        try:
            r = g.rpc("eth_call", [call, tag, g.OVERRIDE])
        except Exception as e:  # noqa: BLE001
            r = {"error": {"message": str(e)}}
        if isinstance(r, str):
            revs.extend("0x" + x.hex() for x in ad.decode(["bytes[]"], bytes.fromhex(r[2:]))[0])
        else:
            log(f"  quotes {k}-{k + len(part)} failed: {str(r.get('error'))[:100]}")
            revs.extend([None] * len(part))
        time.sleep(g.BATCH_PAUSE)
    return revs


def legs(jobs, tag):
    """jobs = [(venue, t_in, t_out, amount_raw)] -> amount_out_raw or None, each quoted on that one pool."""
    datas = [bytes.fromhex(ad.quote_data(ti, a, [v.step(ti, to)])[2:]) for v, ti, to, a in jobs]
    out = []
    for (v, ti, to, a), d in zip(jobs, lens(datas, tag)):
        q = ad.decode_quote(d)
        out.append(q[to] if q and q.get(to, 0) > 0 else None)
    return out


def round_trips(jobs, tag):
    """jobs = [(start, other, amount_raw, X, Y)] -> exact gain in start token (raw, can be < 0) or None."""
    datas = [bytes.fromhex(ad.quote_data(s, a, [x.step(s, o), y.step(o, s)])[2:]) for s, o, a, x, y in jobs]
    out = []
    for (s, o, a, x, y), d in zip(jobs, lens(datas, tag)):
        q = ad.decode_quote(d)
        out.append(q.get(s) if q and q.get(o, 0) >= 0 else None)
    return out


def where(v):
    return v.where() if hasattr(v, "where") else str(v)


def scan_pair(a, b, vs, dec, tag, bn, usd, dp, pools_w, routes_w, stamp):
    na, nb = SYM.get(a, a[:8]), SYM.get(b, b[:8])
    da, db = dec[a], dec[b]
    pa, pb = int(PROBE.get(a, 1) * 10 ** da), int(PROBE.get(b, 1) * 10 ** db)
    log(f"=== {na}/{nb}: {len(vs)} pools (block {bn:,}) quoting...")
    # 1. each pool's own price: sell probe of a -> b ("you get"), and buy: spend b -> a ("you pay")
    sell = legs([(v, a, b, pa) for v in vs], tag)
    buy = legs([(v, b, a, pb) for v in vs], tag)
    priced = []
    for v, s_out, b_out in zip(vs, sell, buy):
        get_px = (s_out / 10 ** db) / (pa / 10 ** da) if s_out else None   # b per 1 a, when you sell a
        pay_px = (pb / 10 ** db) / (b_out / 10 ** da) if b_out else None   # b per 1 a, when you buy a
        pid = ps.dp_pool_id(v)
        dpx = dp.get((pid, a, b)) if pid else None
        priced.append((v, pay_px, get_px, dpx))
    priced.sort(key=lambda r: -(r[2] or 0))
    for v, pay_px, get_px, dpx in priced:
        oc = (f"you pay {pay_px:,.8g} {nb} to buy 1 {na}, you get {get_px:,.8g} {nb} to sell 1 {na}"
              if pay_px and get_px else "no quote (empty or one-sided pool)")
        dtxt = (f" | DexPaprika {dpx[0]:,.8g} {nb}" + (f" (last trade {dpx[1]:.0f}s ago" if dpx[1] is not None else " (")
                + f", read {dpx[2]:.0f}s ago)"
                if dpx else " | DexPaprika: not read yet (paced to your key's limit)")
        log(f"  {where(v)}: {oc} [on-chain quote, block {bn:,}, {PROBE.get(a, 1):g} {na}]{dtxt}")
        pools_w.writerow([stamp, bn, f"{na}/{nb}", v.name, v.pool, "0x" + v.config.hex(),
                          f"{pay_px:.12g}" if pay_px else "", f"{get_px:.12g}" if get_px else "",
                          f"{dpx[0]:.12g}" if dpx else "", f"{dpx[1]:.0f}" if dpx and dpx[1] is not None else ""])
    if ps.UNI_KEY:
        (s_out, _), (b_out, _) = ps.uniswap_many([(a, b, pa), (b, a, pb)])
        if s_out and b_out:
            log(f"  Uniswap Trading API best route: you pay {(pb / 10 ** db) / (b_out / 10 ** da):,.8g} {nb} to buy 1 {na}, "
                f"you get {(s_out / 10 ** db) / (pa / 10 ** da):,.8g} {nb} to sell 1 {na} [Uniswap Trading API]")
    live = [v for v, pay_px, get_px, _ in priced if pay_px and get_px]
    if len(live) < 2:
        return
    # 2. every pool vs every other pool, both starting coins, every size
    cands = []
    for start, other, probe, ds, do in ((a, b, pa, da, db), (b, a, pb, db, da)):
        probe_usd = probe / 10 ** ds * usd[start] if usd.get(start) else None
        ladder = sizes_for(vs, dp, a, b, probe_usd)
        log(f"  sizes starting with {SYM.get(start, start[:8])}: ${probe_usd * ladder[0]:,.0f} to ${probe_usd * ladder[-1]:,.0f} "
            f"({len(ladder)} steps, up to {MAX_DEPTH_PCT:g}% of the deepest pool)" if probe_usd else "  sizes: default")
        for m in ladder:
            amt = int(probe * m)
            first = legs([(x, start, other, amt) for x in live], tag)
            got = [(x, o) for x, o in zip(live, first) if o]
            if not got:
                continue
            mid_amt = sorted(o for _, o in got)[len(got) // 2]
            back = legs([(y, other, start, mid_amt) for y in live], tag)
            back = {id(y): r for y, r in zip(live, back) if r}
            for x, o in got:
                for y in live:
                    if y is x or id(y) not in back:
                        continue
                    est = back[id(y)] * o / mid_amt - amt  # back leg scaled to this pool's own output
                    cands.append((est / amt, start, other, amt, x, y))
    cands.sort(key=lambda c: -c[0])
    pick, seen = [], set()
    for c in cands:
        k = (c[1], c[3], id(c[4]), id(c[5]))
        if k not in seen:
            seen.add(k)
            pick.append(c)
        if len(pick) >= TOP_EXACT * 2:
            break
    exact = round_trips([(s, o, amt, x, y) for _, s, o, amt, x, y in pick], tag)
    gas_eth = GAS_UNITS * g.GAS_PRICE[0] / 1e18
    rows = []
    for (_, s, o, amt, x, y), gain in zip(pick, exact):
        if gain is None:
            continue
        ds = dec[s]
        gain_coin = gain / 10 ** ds
        gross_usd = gain_coin * usd[s] if usd.get(s) else None
        gas_usd = gas_eth * usd[ad.WETH] if usd.get(ad.WETH) else None
        net_usd = gross_usd - gas_usd if gross_usd is not None and gas_usd is not None else None
        size_usd = amt / 10 ** ds * usd[s] if usd.get(s) else None
        pct = 100 * net_usd / size_usd if net_usd is not None and size_usd else None
        rows.append((net_usd if net_usd is not None else -1e18, s, o, amt, x, y, gain_coin, gas_usd, size_usd, pct))
    rows.sort(key=lambda r: -r[0])
    log(f"  best of {len(cands)} pool-vs-pool routes (exact flash-loan round trip, Morpho 0 fee):")
    for net, s, o, amt, x, y, gain_coin, gas_usd, size_usd, pct in rows[:SHOW]:
        ns, no = SYM.get(s, s[:8]), SYM.get(o, o[:8])
        go = "GO " if pct is not None and pct >= MIN_NET_PCT else "   "
        log(f"  {go}start {amt / 10 ** dec[s]:g} {ns} (${size_usd:,.0f}): BUY {no} on {where(x)} -> SELL {no} on {where(y)}: "
            f"back {gain_coin:+.8g} {ns}, gas ${gas_usd:.2f}, net ${net:+,.2f} ({pct:+.3f}%)")
    for net, s, o, amt, x, y, gain_coin, gas_usd, size_usd, pct in rows:
        routes_w.writerow([stamp, bn, f"{na}/{nb}", SYM.get(s, s), amt / 10 ** dec[s], x.name, x.pool, "0x" + x.config.hex(),
                           y.name, y.pool, "0x" + y.config.hex(), f"{gain_coin:.12g}", f"{gas_usd:.4f}",
                           f"{net:.4f}", f"{pct:.5f}" if pct is not None else ""])


def usd_from_pools(venues, dec, tag):
    """USD per coin from the deepest pools' own on-chain quotes (USDC and USDT count as $1)."""
    usd = {ad.USDC: 1.0, ad.USDT: 1.0, ad.USDG: 1.0}

    def best(a, b):
        vs = venues.get((a, b)) or []
        pa = int(PROBE[a] * 10 ** dec[a])
        outs = [o for o in legs([(v, a, b, pa) for v in vs], tag) if o]
        return max(outs) / 10 ** dec[b] / PROBE[a] if outs else None

    eth = best(ad.WETH, ad.USDC)
    usd[ad.WETH] = eth
    w = best(ad.WBTC, ad.USDT) if (ad.USDT, ad.WBTC) not in venues else None
    if w is None:
        vs = venues.get((ad.USDT, ad.WBTC)) or []
        outs = [o for o in legs([(v, ad.WBTC, ad.USDT, int(PROBE[ad.WBTC] * 10 ** 8)) for v in vs], tag) if o]
        w = max(outs) / 1e6 / PROBE[ad.WBTC] if outs else None
    usd[ad.WBTC] = w
    c = None
    vs = venues.get((ad.USDC, ad.CBBTC)) or []
    outs = [o for o in legs([(v, ad.CBBTC, ad.USDC, int(PROBE[ad.CBBTC] * 10 ** 8)) for v in vs], tag) if o]
    if outs:
        c = max(outs) / 1e6 / PROBE[ad.CBBTC]
    usd[ad.CBBTC] = c or w
    for lst in (ad.WSTETH, ad.WEETH):
        vs = venues.get((ad.WETH, lst)) or []
        outs = [o for o in legs([(v, lst, ad.WETH, int(PROBE[lst] * 1e18)) for v in vs], tag) if o]
        usd[lst] = max(outs) / 1e18 / PROBE[lst] * eth if outs and eth else None
    return usd


CACHE = os.path.expanduser(os.environ.get("POOL_CACHE") or "~/.pool_board_cache.json")
CACHE_HOURS = float(os.environ.get("CACHE_HOURS") or 24)


def load_cache(pairs):
    """Pools found on an earlier run (less than CACHE_HOURS old), so the slow pool search runs once a day."""
    import json
    if not os.path.exists(CACHE) or time.time() - os.path.getmtime(CACHE) > CACHE_HOURS * 3600:
        return {}
    out = {}
    for p in json.load(open(CACHE)):
        k = tuple(p["pair"])
        out.setdefault(k, []).append(ad.Venue(p["exchange"], p["dex"], p["pool"], k[0], k[1],
                                              bytes.fromhex(p["config"][2:]), p["native"]))
    out = {k: v for k, v in out.items() if k in pairs}
    if out:
        log(f"using pools saved in {CACHE} ({sum(len(v) for v in out.values())} pools)")
    return out


def save_cache(venues):
    import json
    rows = [{"pair": list(k), "exchange": v.name, "dex": v.dex, "pool": v.pool, "config": "0x" + v.config.hex(),
             "native": v.native} for k, vs in venues.items() for v in vs]
    with open(CACHE, "w") as f:
        json.dump(rows, f)


def main():
    g.check_nodes()
    pairs = [tuple(ad.lo(x) for x in p) for p in ad.PAIRS]
    only = [x.strip().upper() for x in (os.environ.get("PAIRS_ONLY") or "").split(",") if x.strip()]
    tokens = sorted({t for p in pairs for t in p})
    dec = g.decimals(tokens)
    log("finding every pool (first run takes a few minutes on a free node, then it is saved)")
    venues = load_cache(pairs)
    # pools the factory scan can't find (other factories): Aerodrome Slipstream (Uni V3-style swap)
    for (x, y, name, pool) in [(ad.WETH, ad.WBTC, "Aerodrome Slipstream", "0x4650ff4fe74407859219c8eb9ce5cffc91c7988d")]:
        for k in [(x, y), (y, x)]:
            if k in venues and not any((v.pool or "").lower() == pool for v in venues[k]):
                venues[k].append(ad.Venue(name, ad.DEX_UNI_V3, pool, k[0], k[1], 0))
    for k in list(venues):  # drop exact duplicates (same pool, same dex, same config)
        seen, keep = set(), []
        for v in venues[k]:
            key = (v.dex, (v.pool or "").lower(), bytes(v.config))
            if key not in seen:
                seen.add(key)
                keep.append(v)
        venues[k] = keep
    for a, b in pairs:
        if (a, b) in venues:
            continue
        vs = None
        log(f"searching every exchange for {SYM.get(a)}/{SYM.get(b)} pools...")
        for _ in range(4):
            try:
                vs = ad.discover(g.slow_batch, a, b, log=lambda *_: None)
                break
            except Exception as e:  # noqa: BLE001
                log(f"pool search {SYM.get(a)}/{SYM.get(b)} failed ({str(e)[:60]}), waiting and retrying")
                g.next_node()
                time.sleep(10)
        venues[(a, b)] = vs or []
        log(f"  {SYM.get(a)}/{SYM.get(b)}: {len(venues[(a, b)])} pools")
        save_cache(venues)
    log("pools found: " + ", ".join(f"{SYM.get(a)}/{SYM.get(b)} {len(v)}" for (a, b), v in venues.items()))
    newp, newr = not os.path.exists("pool_board_pools.csv"), not os.path.exists("pool_board_routes.csv")
    with open("pool_board_pools.csv", "a", newline="") as fp, open("pool_board_routes.csv", "a", newline="") as fr:
        pw, rw = csv.writer(fp), csv.writer(fr)
        if newp:
            pw.writerow(["time", "block", "pair", "exchange", "pool", "config_or_id", "pay_to_buy_1", "get_to_sell_1",
                         "dexpaprika_price", "dexpaprika_last_trade_age_s"])
        if newr:
            rw.writerow(["time", "block", "pair", "start_coin", "start_amount", "buy_on", "buy_pool", "buy_config",
                         "sell_on", "sell_pool", "sell_config", "gain_start_coin", "gas_usd", "net_usd", "net_pct"])
        while True:
            try:
                bn = int(g.rpc("eth_blockNumber", []), 16)
                tag = hex(bn)
                g.GAS_PRICE[0] = int(g.rpc("eth_gasPrice", []), 16)
                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                usd = usd_from_pools(venues, dec, tag)
                log(f"block {bn:,}  gas {g.GAS_PRICE[0] / 1e9:.3f} gwei  ETH ${usd.get(ad.WETH) or 0:,.2f} "
                    f"(best Ethereum ETH/USDC pool quote)")
                dp = ps.dexpaprika_prices(venues)
                st = ps.DP_STATS
                log(f"DexPaprika: price for {len(dp)} pools ({st['fetched']} asked now, {st['waiting']} wait for the next pass, "
                    f"{st['today']}/{ps.DP_DAILY} calls today)"
                    + (f" misses: {', '.join(f'{k} x{v}' for k, v in ps.DP_ERRORS.items())}" if ps.DP_ERRORS else ""))
                for (a, b), vs in venues.items():
                    if only and f"{SYM.get(a)}/{SYM.get(b)}".upper() not in only:
                        continue
                    scan_pair(a, b, vs, dec, tag, bn, usd, dp, pw, rw, stamp)
                fp.flush()
                fr.flush()
            except Exception as e:  # noqa: BLE001
                log(f"pass failed: {e}")
            if LOOP <= 0:
                break
            time.sleep(LOOP)


if __name__ == "__main__":
    main()
