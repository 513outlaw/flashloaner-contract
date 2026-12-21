"""CEX-DEX paper bot: Jason's own version of rival bot 0x51C72848c68a965f66FA7a88855F9f7784502a7F.

PAPER ONLY. It places no exchange orders and sends no transactions. Every "trade" is written to
cex_dex_paper.csv with paper balances, so you can see what the bot WOULD have made before any money moves.

How the rival makes money (decoded Dec 20 2026, blocks 26,673,350-26,673,387):
  each tx is ONE swap paid from coins its contract already holds (no flash loan). The other half of the
  trade is done on a big exchange. When the exchange price moves first, it swaps the pool toward that price
  and hedges on the exchange. Edge per trade is a few hundredths of a percent, so it only pays at near-zero
  exchange fees.

What this bot does each round, for every market below and both directions:
  A. SELL the coin in the pool (exact pool quote) + BUY it back on the exchange (walk its asks, pay taker fee)
  B. BUY the coin in the pool + SELL it on the exchange (walk its bids, pay taker fee)
  net $ = what you end with - what you started with - gas - builder tip
  Pool numbers come from the pool itself: a tiny probe contract is placed at a fake address with eth_call
  state override, runs the real swap and reverts with the pool's own amounts. Nothing is deployed.

Limits (project rules, change with env): MIN_NET_PCT 0.3, MAX_POS_PCT 5 (of paper capital per trade),
DAILY_LOSS_USD 500 (paper stops for the day when hit).

Run on a free node (never the paid live node):
  RPC_URL=https://ethereum-rpc.publicnode.com python3 scripts/cex_dex_paper.py
Env:
  EXCHANGE        gemini | coinbase | kraken                default gemini
  TAKER_FEE_PCT   your real taker fee on that exchange      default 0.60 (Coinbase/Gemini starter tier)
  PAPER_USD       paper capital, split half on-chain / half on the exchange   default 10000
  SIZES_USD       trade sizes to try                        default 100,250,500
  GAS_UNITS       gas per swap tx                           default 150000 (rival: 134k-338k)
  TIP_USD         builder tip per trade                     default 0.25 (rival paid ~$0.23)
  LOOP_SECONDS    seconds between rounds, 0 = one round     default 12
"""
import csv, json, os, sys, time, urllib.request
from datetime import datetime, timezone

RPC = os.environ.get("RPC_URL", "https://ethereum-rpc.publicnode.com")
EXCHANGE = os.environ.get("EXCHANGE", "gemini").lower()
TAKER = float(os.environ.get("TAKER_FEE_PCT", "0.60")) / 100
PAPER_USD = float(os.environ.get("PAPER_USD", "10000"))
SIZES = [float(x) for x in os.environ.get("SIZES_USD", "100,250,500").split(",")]
GAS_UNITS = int(os.environ.get("GAS_UNITS", "150000"))
TIP_USD = float(os.environ.get("TIP_USD", "0.25"))
LOOP = float(os.environ.get("LOOP_SECONDS", "12"))
MIN_NET_PCT = float(os.environ.get("MIN_NET_PCT", "0.3"))
MAX_POS_PCT = float(os.environ.get("MAX_POS_PCT", "5"))
DAILY_LOSS = float(os.environ.get("DAILY_LOSS_USD", "500"))
CSV = os.environ.get("PAPER_CSV", "cex_dex_paper.csv")

# QuoteProbe runtime (source: test/sim/QuoteProbe.sol): quote(pool,zeroForOne,amountIn) reverts D(a0,a1)
PROBE = "0x00000000000000000000000000000000000c0de2"
PROBE_CODE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "QuoteProbe.runtime.hex")).read().strip()

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
# The rival's own pools (seen in its txs Dec 20). base = the coin, quote = what it is priced in.
# exch: symbol per exchange and whether its price must be inverted (exchange quotes base per quote).
MARKETS = [
    {"name": "ETH/USDC Uni V3 0.01%", "pool": "0xe0554a476a092703abdb3ef35c80e0d76d32939f",
     "base_is_t0": False, "bdec": 18, "qdec": 6, "usd_per_quote": "1", "b": "ETH", "q": "USD",
     "exch": {"gemini": ("ethusd", False), "coinbase": ("ETH-USD", False), "kraken": ("XETHZUSD", False)}},
    {"name": "ETH/USDT Slipstream 0.0143%", "pool": "0xba9abfdfb7c28e232d853d85c619e4248971aa31",
     "base_is_t0": True, "bdec": 18, "qdec": 6, "usd_per_quote": "1", "b": "ETH", "q": "USD",
     "exch": {"gemini": ("ethusd", False), "coinbase": ("ETH-USD", False), "kraken": ("XETHZUSD", False)}},
    {"name": "WBTC/WETH Slipstream 0.0121%", "pool": "0x4650ff4fe74407859219c8eb9ce5cffc91c7988d",
     "base_is_t0": True, "bdec": 8, "qdec": 18, "usd_per_quote": "eth", "b": "BTC", "q": "ETH",
     "exch": {"gemini": ("ethbtc", True), "coinbase": ("ETH-BTC", True), "kraken": ("XETHXXBT", True)}},
]


def http_json(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "paper-bot"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def rpc(method, params):
    r = http_json(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return r


def pool_quote(pool, zero_for_one, amount_in):
    """Exact amount out of the real pool for amount_in (raw units), via the probe. Returns raw out or None."""
    data = ("0x85e9c174" + pool[2:].rjust(64, "0") + ("1" if zero_for_one else "0").rjust(64, "0")
            + hex(int(amount_in))[2:].rjust(64, "0"))
    r = rpc("eth_call", [{"to": PROBE, "data": data, "gas": hex(3_000_000)}, "latest", {PROBE: {"code": PROBE_CODE}}])
    d = (r.get("error") or {}).get("data") or ""
    if not d.startswith("0xcfb89ed3"):
        return None
    a0 = int(d[10:74], 16); a1 = int(d[74:138], 16)
    a0 -= (1 << 256) if a0 >> 255 else 0
    a1 -= (1 << 256) if a1 >> 255 else 0
    out = -(a1 if zero_for_one else a0)
    return out if out > 0 else None


def book(symbol, invert):
    """(bids, asks) as [(price, size)] with price = quote per base, size in base."""
    if EXCHANGE == "gemini":
        d = http_json(f"https://api.gemini.com/v1/book/{symbol}?limit_bids=200&limit_asks=200")
        bids = [(float(x["price"]), float(x["amount"])) for x in d["bids"]]
        asks = [(float(x["price"]), float(x["amount"])) for x in d["asks"]]
    elif EXCHANGE == "coinbase":
        d = http_json(f"https://api.exchange.coinbase.com/products/{symbol}/book?level=2")
        bids = [(float(p), float(s)) for p, s, _ in d["bids"][:200]]
        asks = [(float(p), float(s)) for p, s, _ in d["asks"][:200]]
    elif EXCHANGE == "kraken":
        d = http_json(f"https://api.kraken.com/0/public/Depth?pair={symbol}&count=200")["result"]
        v = next(iter(d.values()))
        bids = [(float(p), float(s)) for p, s, _ in v["bids"]]
        asks = [(float(p), float(s)) for p, s, _ in v["asks"]]
    else:
        raise SystemExit(f"unknown EXCHANGE {EXCHANGE}")
    if invert:  # exchange quotes X per base the other way round (e.g. ETH-BTC for a BTC/ETH pool)
        bids, asks = ([(1 / p, s * p) for p, s in asks], [(1 / p, s * p) for p, s in bids])
    return bids, asks


def sell_base(bids, base):
    """Quote received for selling `base` into bids, after taker fee. None if the book is too thin."""
    got, left = 0.0, base
    for p, s in bids:
        t = min(left, s); got += t * p; left -= t
        if left <= 1e-12:
            return got * (1 - TAKER)
    return None


def buy_base(asks, base):
    """Quote paid to buy `base` from asks, after taker fee."""
    paid, left = 0.0, base
    for p, s in asks:
        t = min(left, s); paid += t * p; left -= t
        if left <= 1e-12:
            return paid * (1 + TAKER)
    return None


def log_row(row):
    new = not os.path.exists(CSV)
    with open(CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def safe_quote(pool, zero_for_one, amount_in):
    try:
        return pool_quote(pool, zero_for_one, amount_in)
    except Exception as e:  # node timeout / 429: skip this quote, try again next round
        print(f"  pool quote failed for {pool}: {e}", flush=True)
        return None


def main():
    day_pnl, day = 0.0, datetime.now(timezone.utc).date()
    paper_pnl = 0.0
    max_trade = PAPER_USD * MAX_POS_PCT / 100
    # Paper inventory per venue, in coins. Start: capital split evenly over ETH, USD, BTC on chain and on the
    # exchange (priced at the first round). A paper trade only counts if both venues hold enough to fund it.
    inv = None
    print(f"PAPER ONLY. exchange={EXCHANGE} taker={TAKER*100:.3f}% capital=${PAPER_USD:,.0f} "
          f"max per trade=${max_trade:,.0f} min net={MIN_NET_PCT}% node={RPC.split('/')[2]}", flush=True)
    while True:
        now = datetime.now(timezone.utc)
        if now.date() != day:
            day_pnl, day = 0.0, now.date()
        if day_pnl <= -DAILY_LOSS:
            print(f"{now:%H:%M:%S} daily paper loss cap ${DAILY_LOSS:.0f} hit; waiting for tomorrow", flush=True)
            time.sleep(60); continue
        try:
            blk = int(rpc("eth_blockNumber", [])["result"], 16)
            gas_price = int(rpc("eth_gasPrice", [])["result"], 16)
            ethusd_b, ethusd_a = book(*MARKETS[0]["exch"][EXCHANGE])
            eth_usd = (ethusd_b[0][0] + ethusd_a[0][0]) / 2
        except Exception as e:  # node or exchange hiccup: try again next round
            print(f"{now:%H:%M:%S} skipped round: {e}", flush=True); time.sleep(max(LOOP, 5)); continue
        if inv is None:
            try:
                bb, ba = book(*MARKETS[2]["exch"][EXCHANGE])
                btc_eth = (bb[0][0] + ba[0][0]) / 2
            except Exception as e:
                print(f"{now:%H:%M:%S} skipped round: {e}", flush=True); time.sleep(max(LOOP, 5)); continue
            each = PAPER_USD / 6
            inv = {v: {"USD": each, "ETH": each / eth_usd, "BTC": each / eth_usd / btc_eth} for v in ("chain", "exch")}
            print(f"paper inventory per venue: ${each:,.0f} each of USD, ETH, BTC", flush=True)
        cost_usd = gas_price * GAS_UNITS / 1e18 * eth_usd + TIP_USD
        best = None
        for m in MARKETS:
            try:
                bids, asks = book(*m["exch"][EXCHANGE])
            except Exception as e:
                print(f"  {m['name']}: exchange book failed: {e}", flush=True); continue
            usd_q = 1.0 if m["usd_per_quote"] == "1" else eth_usd
            mid_q = (bids[0][0] + asks[0][0]) / 2  # quote per base on the exchange
            for size in SIZES:
                if size > max_trade:
                    continue
                base = size / usd_q / mid_q
                # A: sell base in pool, buy it back on the exchange
                out_q = safe_quote(m["pool"], m["base_is_t0"], base * 10 ** m["bdec"])
                back = buy_base(asks, base)
                if out_q and back:
                    net = (out_q / 10 ** m["qdec"] - back) * usd_q - cost_usd
                    if best is None or net > best[0]:
                        best = (net, (m, size, "A sell pool, buy exch", net))
                    pct = net / size * 100
                    if abs(pct) > 20:  # a quote this far off means a bad read, not a trade
                        continue
                    row = {"utc": now.isoformat(timespec="seconds"), "block": blk, "market": m["name"],
                           "pool": m["pool"], "dir": "A sell in pool, buy on exchange", "size_usd": size,
                           "net_usd": round(net, 4), "net_pct": round(pct, 4), "gas_tip_usd": round(cost_usd, 4),
                           "exchange": EXCHANGE, "taker_pct": TAKER * 100, "paper_trade": pct >= MIN_NET_PCT}
                    if row["paper_trade"]:
                        oq = out_q / 10 ** m["qdec"]
                        if inv["chain"][m["b"]] < base or inv["exch"][m["q"]] < back:
                            row["paper_trade"] = "no inventory"
                        else:
                            inv["chain"][m["b"]] -= base; inv["chain"][m["q"]] += oq
                            inv["exch"][m["q"]] -= back; inv["exch"][m["b"]] += base
                    log_row(row)
                    if row["paper_trade"] is True:
                        paper_pnl += net; day_pnl += net
                        print(f"{now:%H:%M:%S} PAPER TRADE {m['name']} A ${size:.0f}: net ${net:.2f}", flush=True)
                # B: buy base in pool with quote, sell base on the exchange
                q_in = base * mid_q
                got_b = safe_quote(m["pool"], not m["base_is_t0"], q_in * 10 ** m["qdec"])
                if got_b:
                    sold = sell_base(bids, got_b / 10 ** m["bdec"])
                    if sold:
                        net = (sold - q_in) * usd_q - cost_usd
                        pct = net / size * 100
                        if abs(pct) > 20:
                            continue
                        row = {"utc": now.isoformat(timespec="seconds"), "block": blk, "market": m["name"],
                               "pool": m["pool"], "dir": "B buy in pool, sell on exchange", "size_usd": size,
                               "net_usd": round(net, 4), "net_pct": round(pct, 4),
                               "gas_tip_usd": round(cost_usd, 4), "exchange": EXCHANGE, "taker_pct": TAKER * 100,
                               "paper_trade": pct >= MIN_NET_PCT}
                        if row["paper_trade"]:
                            gb = got_b / 10 ** m["bdec"]
                            if inv["chain"][m["q"]] < q_in or inv["exch"][m["b"]] < gb:
                                row["paper_trade"] = "no inventory"
                            else:
                                inv["chain"][m["q"]] -= q_in; inv["chain"][m["b"]] += gb
                                inv["exch"][m["b"]] -= gb; inv["exch"][m["q"]] += sold
                        log_row(row)
                        if row["paper_trade"] is True:
                            paper_pnl += net; day_pnl += net
                            print(f"{now:%H:%M:%S} PAPER TRADE {m['name']} B ${size:.0f}: net ${net:.2f}", flush=True)
                        if best is None or net > best[0]:
                            best = (net, (m, size, "B buy pool, sell exch", net))
        if best and best[1]:
            m, size, d, net = best[1]
            print(f"{now:%H:%M:%S} block {blk:,} best: {m['name']} {d} ${size:.0f} -> ${net:+.2f} "
                  f"(gas+tip ${cost_usd:.2f}) | paper total ${paper_pnl:+.2f} today ${day_pnl:+.2f}", flush=True)
        if LOOP <= 0:
            break
        time.sleep(LOOP)


if __name__ == "__main__":
    main()
