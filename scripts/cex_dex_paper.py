"""CEX-DEX paper bot: Jason's own version of rival bot 0x51C72848c68a965f66FA7a88855F9f7784502a7F.

PAPER ONLY. It places no exchange orders and sends no transactions. Every "trade" is written to
cex_dex_paper.csv with paper balances, so you can see what the bot WOULD have made before any money moves.

How the rival makes money (decoded Dec 20 2026, blocks 26,673,350-26,673,387):
  each tx is ONE swap paid from coins its contract already holds (no flash loan). The other half of the
  trade is done on a big exchange. When the exchange price moves first, it swaps the pool toward that price
  and hedges on the exchange. Edge per trade is a few hundredths of a percent, so it only pays at near-zero
  exchange fees.

Each round, for every exchange (all 25 from scripts/cex_dex_gap.py), every market below, every size, both ways:
  A. SELL the coin in the pool (exact pool quote) + BUY it back on the exchange (walk its asks, pay taker fee)
  B. BUY the coin in the pool + SELL it on the exchange (walk its bids, pay taker fee)
  net $ = what you end with - what you started with - gas - builder tip
  Pool numbers come from the pool itself: a tiny probe contract (test/sim/QuoteProbe.sol) is placed at a fake
  address with eth_call state override, runs the real swap and reverts with the pool's own amounts.
  Exchange books, symbols and base-tier taker fees come from scripts/cex_dex_gap.py (book(), FEES, FEE_SYM).

Each exchange gets its own paper account (PAPER_USD split evenly over USD, ETH and BTC, half in the contract and
half on that exchange). A paper trade counts only if it clears MIN_NET_PCT and both sides hold enough coins.
Limits (project rules, change with env): MIN_NET_PCT 0.3, MAX_POS_PCT 5 (of paper capital per trade),
DAILY_LOSS_USD 500 per exchange account (that account stops for the day when hit).

Some exchanges don't serve US residents (Binance.com, OKX, Bybit, Gate global, MEXC, Bitget, KuCoin, HTX and
others). The bot only reads their public prices; trading there from the US would break their terms.

Run on a free node (never the paid live node):
  RPC_URL=https://ethereum-rpc.publicnode.com python3 scripts/cex_dex_paper.py
Env:
  EXCHANGES       comma list                                default: all of cex_dex_gap.ALL_EXCHANGES
  TAKER_FEES      your real fees, e.g. gate=0.09,coinbase=0.40   (default: base tier in cex_dex_gap.FEES)
  PAPER_USD       paper capital per exchange account        default 10000
  SIZES_USD       trade sizes to try                        default 100,250,500
  GAS_UNITS       gas per swap tx                           default 150000 (rival: 134k-338k)
  TIP_USD         builder tip per trade                     default 0.25 (rival paid ~$0.23)
  LOOP_SECONDS    seconds between rounds, 0 = one round     default 12
"""
import csv, json, os, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
RPC = os.environ.get("RPC_URL", "https://ethereum-rpc.publicnode.com")
import cex_dex_gap as gap  # noqa: E402  (exchange books, symbols, fees for 25 exchanges)

PAPER_USD = float(os.environ.get("PAPER_USD", "10000"))
SIZES = [float(x) for x in os.environ.get("SIZES_USD", "100,250,500").split(",")]
GAS_UNITS = int(os.environ.get("GAS_UNITS", "150000"))
TIP_USD = float(os.environ.get("TIP_USD", "0.25"))
LOOP = float(os.environ.get("LOOP_SECONDS", "12"))
MIN_NET_PCT = float(os.environ.get("MIN_NET_PCT", "0.3"))
MAX_POS_PCT = float(os.environ.get("MAX_POS_PCT", "5"))
DAILY_LOSS = float(os.environ.get("DAILY_LOSS_USD", "500"))
CSV = os.environ.get("PAPER_CSV", "cex_dex_paper.csv")
EXCHANGES = gap.EXCHANGES

PROBE = "0x00000000000000000000000000000000000c0de2"
PROBE_CODE = open(os.path.join(HERE, "QuoteProbe.runtime.hex")).read().strip()

# The rival's own pools (seen in its txs Dec 20). base = the coin, quote = what it is priced in.
# gap_pair = index into cex_dex_gap.PAIRS for the exchange symbol; flip = that pair is listed the other way round.
MARKETS = [
    {"name": "ETH/USDC Uni V3 0.01%", "pool": "0xe0554a476a092703abdb3ef35c80e0d76d32939f",
     "base_is_t0": False, "bdec": 18, "qdec": 6, "b": "ETH", "q": "USD", "gap_pair": 0, "flip": False},
    {"name": "ETH/USDT Slipstream 0.0143%", "pool": "0xba9abfdfb7c28e232d853d85c619e4248971aa31",
     "base_is_t0": True, "bdec": 18, "qdec": 6, "b": "ETH", "q": "USD", "gap_pair": 1, "flip": False},
    {"name": "WBTC/WETH Slipstream 0.0121%", "pool": "0x4650ff4fe74407859219c8eb9ce5cffc91c7988d",
     "base_is_t0": True, "bdec": 8, "qdec": 18, "b": "BTC", "q": "ETH", "gap_pair": 2, "flip": True},
]


def http_json(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "paper-bot"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def rpc(method, params):
    return http_json(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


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


def safe_quote(pool, zero_for_one, amount_in):
    try:
        return pool_quote(pool, zero_for_one, amount_in)
    except Exception as e:  # node timeout / 429: skip this quote, try again next round
        print(f"  pool quote failed for {pool}: {e}", flush=True)
        return None


def ex_book(ex, m):
    """(bids, asks, fee) priced in quote per base for market m on exchange ex, or None if not listed / failed."""
    sym_entry = gap.PAIRS[m["gap_pair"]][3].get(ex)
    if not sym_entry or ex in gap.BLOCKED:
        return None
    sym, inv = sym_entry
    bids, asks = gap.book(ex, sym)
    if bool(inv) != m["flip"]:
        bids, asks = gap.flip(bids, asks)
    if not bids or not asks:
        return None
    return bids, asks, gap.fee_of(ex, sym)


def walk(levels, base):
    """Quote value of `base` walked through levels (before fee), or None if the book is too thin."""
    tot, left = 0.0, base
    for p, s in levels:
        t = min(left, s); tot += t * p; left -= t
        if left <= 1e-12:
            return tot
    return None


def log_row(row):
    new = not os.path.exists(CSV)
    with open(CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def main():
    gap.resolve_markets()
    max_trade = PAPER_USD * MAX_POS_PCT / 100
    sizes = [s for s in SIZES if s <= max_trade]
    if not sizes:
        raise SystemExit(f"every size in SIZES_USD is over the max trade ${max_trade:,.0f}")
    big = max(sizes)
    print(f"PAPER ONLY. {len(EXCHANGES)} exchanges, capital ${PAPER_USD:,.0f} per exchange account, "
          f"max per trade ${max_trade:,.0f}, min net {MIN_NET_PCT}%, node {RPC.split('/')[2]}", flush=True)
    acct = {}  # exchange -> {"inv": {...}, "pnl": $, "day": $, "date": d, "trades": n}
    while True:
        now = datetime.now(timezone.utc)
        try:
            blk = int(rpc("eth_blockNumber", [])["result"], 16)
            gas_price = int(rpc("eth_gasPrice", [])["result"], 16)
        except Exception as e:
            print(f"{now:%H:%M:%S} skipped round (node): {e}", flush=True); time.sleep(max(LOOP, 5)); continue

        # all exchange books in parallel
        def get(job):
            ex, i = job
            try:
                return job, ex_book(ex, MARKETS[i])
            except Exception:  # noqa: BLE001  (not listed, geo-blocked, timeout)
                return job, None
        with ThreadPoolExecutor(16) as tp:
            books = dict(tp.map(get, [(ex, i) for ex in EXCHANGES for i in range(len(MARKETS))]))

        # reference price per market = median top-of-book mid across exchanges (sets the coin amount per size)
        def ref_mid(i):
            ms = sorted((b[0][0][0] + b[1][0][0]) / 2 for (ex, j), b in books.items() if j == i and b)
            return ms[len(ms) // 2] if ms else None
        mids = [ref_mid(i) for i in range(len(MARKETS))]
        if not mids[0]:
            print(f"{now:%H:%M:%S} no ETH/USD book from any exchange; retrying", flush=True)
            time.sleep(max(LOOP, 5)); continue
        eth_usd = mids[0]
        cost_usd = gas_price * GAS_UNITS / 1e18 * eth_usd + TIP_USD

        # pool quotes once per market/size/direction (same pool for every exchange)
        q = {}
        for i, m in enumerate(MARKETS):
            if not mids[i]:
                continue
            usd_q = 1.0 if m["q"] == "USD" else eth_usd
            for size in sizes:
                base = size / usd_q / mids[i]
                q_in = base * mids[i]
                a = safe_quote(m["pool"], m["base_is_t0"], base * 10 ** m["bdec"])
                b = safe_quote(m["pool"], not m["base_is_t0"], q_in * 10 ** m["qdec"])
                q[(i, size)] = (base, q_in, usd_q, a and a / 10 ** m["qdec"], b and b / 10 ** m["bdec"])

        board = []
        for ex in EXCHANGES:
            a_ = acct.get(ex)
            if a_ is None:
                if not mids[2]:
                    continue
                each = PAPER_USD / 6
                a_ = acct[ex] = {"inv": {v: {"USD": each, "ETH": each / eth_usd, "BTC": each / eth_usd / mids[2]}
                                         for v in ("chain", "exch")}, "pnl": 0.0, "day": 0.0,
                                 "date": now.date(), "trades": 0}
            if a_["date"] != now.date():
                a_["day"], a_["date"] = 0.0, now.date()
            inv = a_["inv"]
            best = None
            for i, m in enumerate(MARKETS):
                bk = books.get((ex, i))
                if not bk:
                    continue
                bids, asks, fee = bk
                for size in sizes:
                    if (i, size) not in q:
                        continue
                    base, q_in, usd_q, out_q, got_b = q[(i, size)]
                    rows = []
                    if out_q:  # A: sell base in pool, buy it back on the exchange
                        back = walk(asks, base)
                        if back:
                            back *= 1 + fee
                            rows.append(("A sell in pool, buy on exchange", (out_q - back) * usd_q - cost_usd,
                                         (m["b"], base, m["q"], out_q), (m["q"], back, m["b"], base)))
                    if got_b:  # B: buy base in pool, sell it on the exchange
                        sold = walk(bids, got_b)
                        if sold:
                            sold *= 1 - fee
                            rows.append(("B buy in pool, sell on exchange", (sold - q_in) * usd_q - cost_usd,
                                         (m["q"], q_in, m["b"], got_b), (m["b"], got_b, m["q"], sold)))
                    for d, net, (c_out, c_amt, c_in, c_got), (e_out, e_amt, e_in, e_got) in rows:
                        pct = net / size * 100
                        if abs(pct) > 20:  # a quote this far off means a bad read, not a trade
                            continue
                        status = pct >= MIN_NET_PCT
                        if status and a_["day"] <= -DAILY_LOSS:
                            status = "daily loss cap"
                        elif status and (inv["chain"][c_out] < c_amt or inv["exch"][e_out] < e_amt):
                            status = "no inventory"
                        if status is True:
                            inv["chain"][c_out] -= c_amt; inv["chain"][c_in] += c_got
                            inv["exch"][e_out] -= e_amt; inv["exch"][e_in] += e_got
                            a_["pnl"] += net; a_["day"] += net; a_["trades"] += 1
                            print(f"{now:%H:%M:%S} PAPER TRADE {gap.ex_name(ex)} {m['name']} {d} ${size:.0f}: "
                                  f"net ${net:.2f}", flush=True)
                        log_row({"utc": now.isoformat(timespec="seconds"), "block": blk, "exchange": gap.ex_name(ex),
                                 "taker_pct": round(fee * 100, 3), "market": m["name"], "pool": m["pool"], "dir": d,
                                 "size_usd": size, "net_usd": round(net, 4), "net_pct": round(pct, 4),
                                 "gas_tip_usd": round(cost_usd, 4), "paper_trade": status})
                        if size == big and (best is None or net > best[0]):
                            best = (net, m["name"], d, fee)
            if best:
                board.append((best[0], gap.ex_name(ex), best[3] * 100, best[1], best[2], a_))
        board.sort(key=lambda x: -x[0])
        print(f"\n{now:%H:%M:%S} block {blk:,}  ETH ${eth_usd:,.2f}  gas+tip ${cost_usd:.2f}  "
              f"best paper trade per exchange at ${big:.0f} (TEST, not real money):", flush=True)
        for net, ex, fee, mk, d, a_ in board:
            print(f"  {ex:<12} fee {fee:5.3f}%  {net:+8.2f} $  {mk} | {d} | paper total ${a_['pnl']:+.2f} "
                  f"({a_['trades']} trades)", flush=True)
        if LOOP <= 0:
            break
        time.sleep(LOOP)


if __name__ == "__main__":
    main()
