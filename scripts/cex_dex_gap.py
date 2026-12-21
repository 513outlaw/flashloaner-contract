"""Exchange (CEX) vs DEX price-gap scanner. QUOTE ONLY: places no orders, sends no transactions.

For each pair it reads the live order book on Binance (or Binance.US), Coinbase, Kraken, OKX, Bybit, Gemini,
Bitstamp, Crypto.com, Bitfinex, KuCoin, Gate, MEXC, Bitget, HTX, Upbit, Backpack, BingX, Bitrue, BitMart,
BTC Markets, Foxbit, NDAX, Lambdaplex, Hyperliquid spot and Lighter spot (each
exchange's own bids/asks, walked to your trade size, so book slippage is included), and gets the exact
DEX output for the same size from every Ethereum pool scripts/alldex.py finds (Uniswap V2/V3/V4 all fee
tiers, Sushi V2/V3, Pancake V2/V3, Curve, Fluid, Ekubo, Balancer ids you list). DEX numbers come from
MultiTokenArb.quote() run with eth_call + state override, so nothing needs to be deployed, and the pool fee
and pool slippage are already inside the amount the pool returns.

Both directions, for every exchange x every pool x every size:
  A. BUY on the DEX pool, SELL on the exchange (hit its bids, pay its taker fee)
  B. BUY on the exchange (lift its asks, pay its taker fee), SELL on the DEX pool
  net = what you end with - what you started with - DEX gas.  Not included: deposit/withdraw fees and
  the time to move coins between the exchange and your wallet.

IMPORTANT: a flash loan cannot reach an exchange. To trade a gap you need your own coins already sitting
on BOTH sides (quote token in your wallet + base coin on the exchange, or the other way round).

Run (your own server, your own node; nothing secret is stored in the repo):
  put your free Ethereum node URLs in ~/.eth_free_rpcs, one per line (it switches to the next on 429/503),
  or export RPC_URL=https://your-node. The node must allow eth_call with state override.
  python3 scripts/cex_dex_gap.py

Settings (env):
  SIZES_USD      trade sizes in dollars              default 1000,10000,50000
  LOOP_SECONDS   repeat every N seconds, 0 = once    default 0
  EXCHANGES      which exchanges                     default: all of them (see EXCHANGES below)
                 (binance.com answers 451 in the US: it switches to Binance.US by itself; an exchange
                 that blocks your server with 403/451 is skipped after the first try)
  QUOTES_PER_CALL  DEX quotes packed into one eth_call   default 25 (lower it if your node complains)
  TAKER_FEES     your taker fee %, e.g. binance=0.075,okx=0.08   (defaults below = base tier, check yours)
Not added from Hummingbot's list: Dexalot (order book only over websocket), XRP Ledger (only IOU tokens, not
the ETH/BTC/USDC/USDT these pairs use), Derive (API gives top-of-book only), Aevo (no public spot book found),
and the perps-only venues (dYdX, GRVT, Pacifica, Evedex, Decibel, Architect, Kalshi).
  MIN_NET_PCT    rows above this % are marked GO     default 0 (any profit after all costs)
  SHOW           rows printed per pair and size      default 5
  POOLS_FILE     reuse a pools_found.json written by all_dex_watcher.py instead of discovering again
Each run also appends every row to cex_dex_gaps.csv.
"""
import csv, json, os, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Free node list: ~/.eth_free_rpcs, one URL per line (keys stay on your server). RPC_URL, if set, goes first.
RPC_FILE = os.path.expanduser(os.environ.get("RPC_FILE") or "~/.eth_free_rpcs")
RPCS = [os.environ["RPC_URL"]] if os.environ.get("RPC_URL") else []
if os.path.exists(RPC_FILE):
    for x in open(RPC_FILE):
        x = x.strip()
        if not x or x.startswith("#") or x in RPCS:
            continue
        if x.startswith(("http://", "https://")):
            RPCS.append(x)
        else:
            print(f"skipped a line in {RPC_FILE} that is not a node link (starts {x[:4]}...). "
                  "An Etherscan API key is not a node.", flush=True)
PUBLIC_NODE = "https://ethereum-rpc.publicnode.com"
if PUBLIC_NODE not in RPCS:
    RPCS.append(PUBLIC_NODE)  # free public Ethereum node, used last (or alone if the list is empty)
os.environ["RPC_URL"] = RPCS[0]
import morpho_watcher as mw  # noqa: E402  (RPC_URL, batch, revert_data, log)
import socket  # noqa: E402
socket.setdefaulttimeout(float(os.environ.get("HTTP_TIMEOUT") or 20))  # no request can hang forever
import alldex as ad  # noqa: E402
import price_sources as ps  # noqa: E402  (DexPaprika per pool + Uniswap Trading API)

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = "0x00000000000000000000000000000000c0ffee01"  # MultiTokenArb code is placed here for the eth_call only
FROM = "0x000000000000000000000000000000000000dEaD"
LENS = "0x00000000000000000000000000000000c0ffee02"  # QuoteLens: runs many quotes in one eth_call
with open(os.path.join(HERE, "MultiTokenArb.runtime.hex")) as f:
    RUNTIME = "0x" + f.read().strip()
with open(os.path.join(HERE, "QuoteLens.runtime.hex")) as f:
    LENS_CODE = "0x" + f.read().strip()
OVERRIDE = {FAKE: {"code": RUNTIME}, LENS: {"code": LENS_CODE}}
QUOTES_PER_CALL = int(os.environ.get("QUOTES_PER_CALL") or 10)
S_RUN = ad.keccak(text="run(address,bytes[])")[:4]

SIZES_USD = [float(x) for x in (os.environ.get("SIZES_USD") or "1000,10000,50000").split(",") if x.strip()]
LOOP = float(os.environ.get("LOOP_SECONDS") or 0)
MIN_NET_PCT = float(os.environ.get("MIN_NET_PCT") or 0)
SHOW = int(os.environ.get("SHOW") or 5)
ALL_EXCHANGES = ("binance,coinbase,kraken,okx,bybit,gemini,bitstamp,cryptocom,bitfinex,kucoin,gate,mexc,bitget,htx,upbit,"
                 "backpack,bingx,bitrue,bitmart,btcmarkets,foxbit,ndax,lambdaplex,hyperliquid,lighter")
EXCHANGES = [x.strip() for x in (os.environ.get("EXCHANGES") or ALL_EXCHANGES).split(",") if x.strip()]
# Base-tier spot taker fees in %, from each exchange's public fee page. Set yours with TAKER_FEES.
FEES = {"binance": 0.10, "binance.us": 0.60, "coinbase": 0.60, "kraken": 0.40, "okx": 0.10, "bybit": 0.10, "gemini": 0.40,
        "bitstamp": 0.40, "cryptocom": 0.50, "bitfinex": 0.20, "kucoin": 0.10, "gate": 0.10, "mexc": 0.05,
        "bitget": 0.10, "htx": 0.20, "upbit": 0.25,
        # Hummingbot list additions. Sources: Backpack/BingX fee pages (tier 1 / VIP0 0.10%), Bitrue 0.098% and
        # NDAX 0.20% (Hummingbot's defaults), BitMart 0.25%, Foxbit 0.15%, Lambdaplex 0.25% (Hummingbot default),
        # Hyperliquid spot 0.070% base tier, Lighter spot 0% (its own API reports taker_fee 0.0000),
        # BTC Markets 0.85% lowest tier (ETH-BTC is 0.20%, see FEE_SYM).
        "backpack": 0.10, "bingx": 0.10, "bitrue": 0.098, "bitmart": 0.25, "btcmarkets": 0.85, "foxbit": 0.15,
        "ndax": 0.20, "lambdaplex": 0.25, "hyperliquid": 0.070, "lighter": 0.0}
# Fees that differ by market on the same exchange.
FEE_SYM = {("btcmarkets", "ETH-BTC"): 0.20,  # BTC Markets: BTC-quoted markets are a flat 0.2% taker
           ("hyperliquid", "USDT0/USDC"): 0.014}  # Hyperliquid: stable/stable pairs pay 80% less
for item in (os.environ.get("TAKER_FEES") or "").split(","):
    if "=" in item:
        k, v = item.split("=")
        FEES[k.strip().lower()] = float(v)
STALE_SECONDS = 5.0
# Typical gas units of one swap on each pool type (plus 21k for the tx). Gas price is read live.
GAS_UNITS = {ad.DEX_UNI_V2: 110_000, ad.DEX_UNI_V3: 140_000, ad.DEX_UNI_V4: 150_000, ad.DEX_EKUBO: 120_000,
             ad.DEX_FLUID: 170_000, ad.DEX_CURVE: 190_000, ad.DEX_BAL: 160_000}

# Pairs from PR 9 that have an exchange order book. (base token, quote token, label, {exchange: (symbol, inverted)})
# inverted = the exchange lists it the other way round (e.g. Coinbase USDT-USDC); the book is flipped.
# WBTC and cbBTC are priced off the exchanges' BTC books (no exchange lists WBTC/cbBTC spot books);
# Coinbase and Gemini books are in USD, used for the USDC side.
# Not scanned (no order book on these exchanges): USDC/USDG, ETH/wstETH, ETH/weETH, WBTC/cbBTC (both BTC).
PAIRS = [
    (ad.WETH, ad.USDC, "ETH/USDC", {"binance": ("ETHUSDC", 0), "coinbase": ("ETH-USD", 0), "kraken": ("ETHUSDC", 0),
                                    "okx": ("ETH-USDC", 0), "bybit": ("ETHUSDC", 0), "gemini": ("ethusd", 0)}),
    (ad.WETH, ad.USDT, "ETH/USDT", {"binance": ("ETHUSDT", 0), "coinbase": ("ETH-USDT", 0), "kraken": ("ETHUSDT", 0),
                                    "okx": ("ETH-USDT", 0), "bybit": ("ETHUSDT", 0)}),
    (ad.WETH, ad.WBTC, "ETH/WBTC", {"binance": ("ETHBTC", 0), "coinbase": ("ETH-BTC", 0), "kraken": ("XETHXXBT", 0),
                                    "okx": ("ETH-BTC", 0), "bybit": ("ETHBTC", 0), "gemini": ("ethbtc", 0)}),
    (ad.WBTC, ad.USDT, "WBTC/USDT", {"binance": ("BTCUSDT", 0), "coinbase": ("BTC-USDT", 0), "kraken": ("XBTUSDT", 0),
                                     "okx": ("BTC-USDT", 0), "bybit": ("BTCUSDT", 0)}),
    (ad.USDC, ad.USDT, "USDC/USDT", {"binance": ("USDCUSDT", 0), "coinbase": ("USDT-USDC", 1), "kraken": ("USDCUSDT", 0),
                                     "okx": ("USDC-USDT", 0), "bybit": ("USDCUSDT", 0)}),
    (ad.CBBTC, ad.USDC, "cbBTC/USDC", {"binance": ("BTCUSDC", 0), "coinbase": ("BTC-USD", 0), "kraken": ("XBTUSDC", 0),
                                       "okx": ("BTC-USDC", 0), "bybit": ("BTCUSDC", 0), "gemini": ("btcusd", 0)}),
]
# The other exchanges: symbol built from the exchange's own coin codes (BTC stands in for WBTC/cbBTC).
# A market an exchange doesn't list just fails once and is dropped for the run.
CODES = ["ETH/USDC", "ETH/USDT", "ETH/BTC", "BTC/USDT", "USDC/USDT", "BTC/USDC"]  # same order as PAIRS
_BFX = {"USDT": "UST", "USDC": "UDC"}
SYMBOL = {
    "bitstamp": lambda b, q: (b + q).lower(),
    "cryptocom": lambda b, q: f"{b}_{q}",
    "bitfinex": lambda b, q: f"t{_BFX.get(b, b)}{_BFX.get(q, q)}",
    "kucoin": lambda b, q: f"{b}-{q}",
    "gate": lambda b, q: f"{b}_{q}",
    "mexc": lambda b, q: f"{b}{q}",
    "bitget": lambda b, q: f"{b}{q}",
    "htx": lambda b, q: (b + q).lower(),
    "upbit": lambda b, q: f"{q}-{b}" if q in ("USDT", "BTC") else None,  # Upbit quotes in KRW/USDT/BTC only
    "backpack": lambda b, q: f"{b}_{q}",
    "bingx": lambda b, q: f"{b}-{q}",
    "bitrue": lambda b, q: f"{b}{q}",
    "bitmart": lambda b, q: f"{b}_{q}",
    "btcmarkets": lambda b, q: f"{b}-{q}" if q in ("USDT", "BTC") else None,  # AUD/USDT/BTC quotes only
    "foxbit": lambda b, q: (b + q).lower(),
}
# These exchanges use their own market ids; they are looked up from the exchange at start (resolve_markets).
DYNAMIC = ("ndax", "lambdaplex", "hyperliquid", "lighter")
for (_, _, _, m), code in zip(PAIRS, CODES):
    b, q = code.split("/")
    for ex, fn in SYMBOL.items():
        sym = fn(b, q)
        if sym:
            m.setdefault(ex, (sym, 0))


def resolve_markets():
    """Ask NDAX, Lambdaplex, Hyperliquid and Lighter which markets they list, and add the ones that match.
    Hyperliquid spot lists ETH/BTC as UETH/UBTC (Unit-bridged) and USDT as USDT0; USDT0/USDC is flipped."""
    want = [e for e in DYNAMIC if e in EXCHANGES]
    for ex in want:
        try:
            found = {}
            if ex == "ndax":
                for x in _get("https://api.ndax.io:8443/AP/GetInstruments?OMSId=1"):
                    found[(x["Product1Symbol"].upper(), x["Product2Symbol"].upper())] = (str(x["InstrumentId"]), x["Symbol"])
            elif ex == "lambdaplex":
                for x in _get("https://api.lambdaplex.io/api/v1/exchangeInfo")["symbols"]:
                    found[(x["baseAsset"].upper(), x["quoteAsset"].upper())] = (x["symbol"], x["symbol"])
            elif ex == "hyperliquid":
                d = _post("https://api.hyperliquid.xyz/info", {"type": "spotMeta"})
                names = {t["index"]: t["name"] for t in d["tokens"]}
                alias = {"UETH": "ETH", "UBTC": "BTC", "USDT0": "USDT"}
                for u in d["universe"]:
                    b, q = (names.get(i, "") for i in u["tokens"])
                    found[(alias.get(b, b), alias.get(q, q))] = (u["name"], f"{b}/{q}")
            elif ex == "lighter":
                for x in _get("https://mainnet.zklighter.elliot.ai/api/v1/orderBooks")["order_books"]:
                    if x.get("market_type") == "spot" and x.get("status") == "active" and "/" in x["symbol"]:
                        b, q = x["symbol"].upper().split("/")
                        found[(b, q)] = (str(x["market_id"]), x["symbol"])
            n = 0
            for (_, _, _, m), code in zip(PAIRS, CODES):
                b, q = code.split("/")
                if (b, q) in found:
                    m[ex] = (found[(b, q)], 0)
                    n += 1
                elif (q, b) in found:
                    m[ex] = (found[(q, b)], 1)
                    n += 1
            log(f"{ex}: {n} of our pairs listed")
        except urllib.error.HTTPError as e:
            if e.code in (403, 451):
                BLOCKED[ex] = f"HTTP {e.code}"
                log(f"  {ex}: blocks this server (HTTP {e.code}), skipped")
            else:
                log(f"  {ex}: market list failed (HTTP {e.code}), skipped")
        except Exception as e:  # noqa: BLE001
            log(f"  {ex}: market list failed ({str(e)[:80]}), skipped")
STABLE_QUOTES = {ad.USDC, ad.USDT}
log = mw.log
GAS_PRICE = [0]  # wei, set each pass by pool_board.py


# ------------------------------------------------------------------ exchange order books
BLOCKED = {}  # exchange -> reason; an exchange that geo-blocks this server is skipped from then on
BINANCE_HOST = ["api.binance.com"]


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "cex-dex-gap", "Accept": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=8))


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"User-Agent": "cex-dex-gap", "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=8))


def next_node():
    """Move to the next free node in the list (after a 429/503/timeout)."""
    if len(RPCS) > 1:
        RPCS.append(RPCS.pop(0))
        mw.RPC_URL = RPCS[0]
        log(f"  node busy, switched to the next one ({len(RPCS)} in the list)")


BATCH_CHUNK = int(os.environ.get("BATCH_CHUNK") or 10)
BATCH_PAUSE = float(os.environ.get("BATCH_PAUSE") or 0.25)


def slow_batch(calls):
    """Like mw.batch, but small chunks, a pause between them, and wait-and-retry on 429/503 (free nodes)."""
    out = []
    for i in range(0, len(calls), BATCH_CHUNK):
        part = calls[i:i + BATCH_CHUNK]
        for k in range(4):
            try:
                out.extend(mw.batch(part, chunk=BATCH_CHUNK))
                break
            except urllib.error.HTTPError as e:
                if e.code not in (429, 503, 502, 504) or k == 3:
                    raise
                next_node()
                time.sleep(min(8, 2 ** (k + 1)))
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                if k == 3:
                    raise
                next_node()
                time.sleep(min(8, 2 ** (k + 1)))
        time.sleep(BATCH_PAUSE)
    return out


def rpc(method, params, tries=None):
    """JSON-RPC with retry/backoff and node rotation, so one 503 or rate limit does not kill the round."""
    tries = tries or max(4, 2 * len(RPCS))
    for k in range(tries):
        try:
            return mw.rpc(method, params)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if k == tries - 1:
                raise
            next_node()
            time.sleep(0.3 * 2 ** min(k, 3))
        except RuntimeError as e:  # JSON-RPC error object: return it so the caller can read revert data
            return {"error": e.args[0] if e.args else {}}


def _f(rows):
    return [(float(r[0]), float(r[1])) for r in rows]


def book(ex, sym):
    """(bids high->low, asks low->high) as [(price, base_size)], straight from the exchange."""
    if ex == "binance":
        try:
            d = _get(f"https://{BINANCE_HOST[0]}/api/v3/depth?symbol={sym}&limit=1000")
        except urllib.error.HTTPError as e:
            if e.code != 451 or BINANCE_HOST[0] == "api.binance.us":
                raise
            BINANCE_HOST[0] = "api.binance.us"  # US server: binance.com answers 451, use Binance.US
            log("  binance.com is blocked here (451); using Binance.US books and its fee instead")
            d = _get(f"https://api.binance.us/api/v3/depth?symbol={sym}&limit=1000")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "coinbase":
        d = _get(f"https://api.exchange.coinbase.com/products/{sym}/book?level=2")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "kraken":
        d = _get(f"https://api.kraken.com/0/public/Depth?pair={sym}&count=500")
        if d.get("error"):
            raise RuntimeError(d["error"])
        v = next(iter(d["result"].values()))
        return _f(v["bids"]), _f(v["asks"])
    if ex == "okx":
        d = _get(f"https://www.okx.com/api/v5/market/books?instId={sym}&sz=400")
        if d.get("code") not in ("0", 0):
            raise RuntimeError(d.get("msg"))
        return _f(d["data"][0]["bids"]), _f(d["data"][0]["asks"])
    if ex == "bybit":
        d = _get(f"https://api.bybit.com/v5/market/orderbook?category=spot&symbol={sym}&limit=200")
        if d.get("retCode") != 0:
            raise RuntimeError(d.get("retMsg"))
        return _f(d["result"]["b"]), _f(d["result"]["a"])
    if ex == "gemini":
        d = _get(f"https://api.gemini.com/v1/book/{sym}?limit_bids=500&limit_asks=500")
        return ([(float(r["price"]), float(r["amount"])) for r in d["bids"]],
                [(float(r["price"]), float(r["amount"])) for r in d["asks"]])
    if ex == "bitstamp":
        d = _get(f"https://www.bitstamp.net/api/v2/order_book/{sym}/")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "cryptocom":
        d = _get(f"https://api.crypto.com/exchange/v1/public/get-book?instrument_name={sym}&depth=50")
        x = d["result"]["data"][0]
        return _f(x["bids"]), _f(x["asks"])
    if ex == "bitfinex":
        d = _get(f"https://api-pub.bitfinex.com/v2/book/{sym}/P0?len=100")  # [price, count, amount]; amount<0 = ask
        if not isinstance(d, list) or (d and not isinstance(d[0], list)):
            raise RuntimeError(str(d)[:60])
        return ([(float(p), float(a)) for p, c, a in d if a > 0],
                [(float(p), -float(a)) for p, c, a in d if a < 0])
    if ex == "kucoin":
        d = _get(f"https://api.kucoin.com/api/v1/market/orderbook/level2_100?symbol={sym}")
        if d.get("code") != "200000" or not d.get("data"):
            raise RuntimeError(d.get("msg") or "no market")
        return _f(d["data"]["bids"] or []), _f(d["data"]["asks"] or [])
    if ex == "gate":
        d = _get(f"https://api.gateio.ws/api/v4/spot/order_book?currency_pair={sym}&limit=100")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "mexc":
        d = _get(f"https://api.mexc.com/api/v3/depth?symbol={sym}&limit=1000")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "bitget":
        d = _get(f"https://api.bitget.com/api/v2/spot/market/orderbook?symbol={sym}&type=step0&limit=150")
        if d.get("code") != "00000":
            raise RuntimeError(d.get("msg"))
        return _f(d["data"]["bids"]), _f(d["data"]["asks"])
    if ex == "htx":
        d = _get(f"https://api.huobi.pro/market/depth?symbol={sym}&type=step0")
        if d.get("status") != "ok":
            raise RuntimeError(d.get("err-msg"))
        return _f(d["tick"]["bids"]), _f(d["tick"]["asks"])
    if ex == "upbit":
        d = _get(f"https://api.upbit.com/v1/orderbook?markets={sym}")
        u = d[0]["orderbook_units"]
        return ([(float(x["bid_price"]), float(x["bid_size"])) for x in u],
                [(float(x["ask_price"]), float(x["ask_size"])) for x in u])
    if ex == "backpack":
        d = _get(f"https://api.backpack.exchange/api/v1/depth?symbol={sym}")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "bingx":
        d = _get(f"https://open-api.bingx.com/openApi/spot/v1/market/depth?symbol={sym}&limit=100")
        if d.get("code") != 0:
            raise RuntimeError(d.get("msg") or "no market")
        return _f(d["data"]["bids"]), _f(d["data"]["asks"])
    if ex == "bitrue":
        d = _get(f"https://openapi.bitrue.com/api/v1/depth?symbol={sym}&limit=100")
        if "bids" not in d:
            raise RuntimeError(d.get("msg") or "no market")
        return _f(r[:2] for r in d["bids"]), _f(r[:2] for r in d["asks"])
    if ex == "bitmart":
        d = _get(f"https://api-cloud.bitmart.com/spot/quotation/v3/books?symbol={sym}&limit=50")
        if d.get("code") != 1000:
            raise RuntimeError(d.get("message") or "no market")
        return _f(d["data"]["bids"]), _f(d["data"]["asks"])
    if ex == "btcmarkets":
        d = _get(f"https://api.btcmarkets.net/v3/markets/{sym}/orderbook?level=2")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "foxbit":
        d = _get(f"https://api.foxbit.com.br/rest/v3/markets/{sym}/orderbook?depth=100")
        return _f(d["bids"]), _f(d["asks"])
    mid_, name = sym  # dynamic markets: (exchange's id, readable name)
    if ex == "ndax":
        d = _get(f"https://api.ndax.io:8443/AP/GetL2Snapshot?OMSId=1&InstrumentId={mid_}&Depth=200")
        # each level: [..., 6 price, 7 pair, 8 quantity, 9 side (0 bid, 1 ask)]
        return ([(float(r[6]), float(r[8])) for r in d if r[9] == 0],
                [(float(r[6]), float(r[8])) for r in d if r[9] == 1])
    if ex == "lambdaplex":
        d = _get(f"https://api.lambdaplex.io/api/v1/depth?symbol={mid_}&limit=100")
        return _f(d["bids"]), _f(d["asks"])
    if ex == "hyperliquid":
        d = _post("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": mid_})
        return ([(float(x["px"]), float(x["sz"])) for x in d["levels"][0]],
                [(float(x["px"]), float(x["sz"])) for x in d["levels"][1]])
    if ex == "lighter":
        d = _get(f"https://mainnet.zklighter.elliot.ai/api/v1/orderBookOrders?market_id={mid_}&limit=250")
        return ([(float(x["price"]), float(x["remaining_base_amount"])) for x in d["bids"]],
                [(float(x["price"]), float(x["remaining_base_amount"])) for x in d["asks"]])
    raise ValueError(ex)


def sym_name(sym):
    return sym[1] if isinstance(sym, tuple) else sym


def flip(bids, asks):
    """Book of Q/B -> book of B/Q. A bid for Q at p (in B) is an ask for B at 1/p, size p*q."""
    return ([(1 / p, p * q) for p, q in asks], [(1 / p, p * q) for p, q in bids])


def sell_base(bids, base):
    """Sell `base` into the bids. Returns quote received (before fee) or None if the book is too thin."""
    got, left = 0.0, base
    for p, q in bids:
        take = min(q, left)
        got += take * p
        left -= take
        if left <= 1e-12:
            return got
    return None


def buy_with_quote(asks, quote):
    """Spend `quote` on the asks. Returns base received (before fee) or None if the book is too thin."""
    got, left = 0.0, quote
    for p, q in asks:
        cost = p * q
        if cost >= left:
            return got + left / p
        got += q
        left -= cost
    return None


FAILS, NO_MARKET = {}, set()


def fetch_books():
    jobs = [(i, ex, sym, inv) for i, (_, _, _, m) in enumerate(PAIRS) for ex, (sym, inv) in m.items()
            if ex in EXCHANGES and ex not in BLOCKED and (ex, sym) not in NO_MARKET]

    def one(j):
        i, ex, sym, inv = j
        try:
            b, a = book(ex, sym)
            # Some APIs list bids low->high (e.g. Backpack) or asks high->low: put every book in the same order.
            b = sorted((x for x in b if x[1] > 0), key=lambda x: -x[0])
            a = sorted((x for x in a if x[1] > 0), key=lambda x: x[0])
            if inv:
                b, a = flip(b, a)
            if not b or not a:
                raise RuntimeError("empty book")
            return i, ex, sym, (b, a, time.time()), None
        except urllib.error.HTTPError as e:
            if e.code in (403, 451) and not (ex == "binance" and BINANCE_HOST[0] != "api.binance.us"):
                BLOCKED[ex] = f"HTTP {e.code}"
            return i, ex, sym, None, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            return i, ex, sym, None, str(e)[:80]

    out = {}
    before = dict(BLOCKED)
    with ThreadPoolExecutor(max_workers=16) as pool:
        for i, ex, sym, bk, err in pool.map(one, jobs):
            if bk:
                FAILS.pop((ex, sym), None)
                out[(i, ex)] = (sym_name(sym),) + bk
            elif ex not in BLOCKED:
                FAILS[(ex, sym)] = FAILS.get((ex, sym), 0) + 1
                if FAILS[(ex, sym)] >= 3 or "HTTP 400" in err or "HTTP 404" in err:
                    NO_MARKET.add((ex, sym))
                    log(f"  {ex} {sym_name(sym)}: no book ({err}), dropped for this run")
                else:
                    log(f"  {ex} {sym_name(sym)}: no book ({err})")
    for ex in BLOCKED.keys() - before.keys():
        log(f"  {ex}: blocks this server ({BLOCKED[ex]}), skipped from now on")
    return out


def ex_name(ex):
    return "binance.us" if ex == "binance" and BINANCE_HOST[0] == "api.binance.us" else ex


def fee_of(ex, sym=None):
    k = (ex_name(ex), sym_name(sym) if sym is not None else None)
    return (FEE_SYM[k] if k in FEE_SYM else FEES.get(ex_name(ex), 0)) / 100


# ------------------------------------------------------------------ DEX quotes (eth_call + state override)
def dex_out(venue_amounts, tag):
    """venue_amounts = [(venue, token_in, token_out, amount_in)] -> list of amount_out (None if pool failed)."""
    datas = [bytes.fromhex(ad.quote_data(t_in, amt, [v.step(t_in, t_out)])[2:]) for v, t_in, t_out, amt in venue_amounts]
    revs = []
    for k in range(0, len(datas), QUOTES_PER_CALL):
        part = datas[k:k + QUOTES_PER_CALL]
        call = {"from": FROM, "to": LENS, "gas": hex(30_000_000),
                "data": "0x" + (S_RUN + ad.encode(["address", "bytes[]"], [FAKE, part])).hex()}
        try:
            r = rpc("eth_call", [call, tag, OVERRIDE])
        except Exception as e:  # noqa: BLE001
            r = {"error": {"message": str(e)}}
        if isinstance(r, str):
            revs.extend("0x" + x.hex() for x in ad.decode(["bytes[]"], bytes.fromhex(r[2:]))[0])
        else:
            log(f"  DEX quotes {k}-{k + len(part)} failed: {str(r.get('error'))[:120]}")
            revs.extend([None] * len(part))
    outs = []
    for (v, t_in, t_out, amt), d in zip(venue_amounts, revs):
        q = ad.decode_quote(d)
        outs.append(q[t_out] if q and q.get(t_out, 0) > 0 else None)
    return outs


def load_venues():
    pf = os.environ.get("POOLS_FILE")
    venues = {}
    if pf and os.path.exists(pf):
        for p in json.load(open(pf)):
            key = tuple(ad.lo(x) for x in p["pair"])
            venues.setdefault(frozenset(key), []).append(
                ad.Venue(p["exchange"], p["dex"], p["pool"], key[0], key[1], bytes.fromhex(p["config"][2:]), p["native"]))
    out = {}
    for i, (b, q, label, _) in enumerate(PAIRS):
        vs = venues.get(frozenset((b, q)))
        for k in range(max(3, len(RPCS))):
            if vs is not None:
                break
            try:
                vs = ad.discover(slow_batch, b, q, log=lambda *_: None)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                log(f"  pool search for {label} failed ({e}); trying again")
                next_node()
                time.sleep(1)
        vs = vs or []
        out[i] = vs
        log(f"{label}: {len(vs)} DEX pools")
    return out


def check_nodes():
    """Keep only nodes that answer and are Ethereum mainnet (chain id 1)."""
    good = []
    for u in list(RPCS):
        try:
            cid = int(mw.rpc("eth_chainId", [], url=u), 16)
        except Exception as e:  # noqa: BLE001
            log(f"node {u[:30]}... does not answer ({str(e)[:50]}), skipped")
            continue
        if cid != 1:
            log(f"node {u[:30]}... is chain {cid}, not Ethereum, skipped (Base is 8453)")
            continue
        good.append(u)
    if not good:
        sys.exit("No Ethereum node answered.")
    RPCS[:] = good
    mw.RPC_URL = RPCS[0]
    log(f"using {len(RPCS)} Ethereum node(s)")


def decimals(tokens):
    for k in range(max(3, len(RPCS))):
        try:
            res = mw.batch([("eth_call", [{"to": t, "data": "0x" + ad.SEL["decimals()"]}, "latest"]) for t in tokens])
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            next_node()
            time.sleep(1)
    else:
        sys.exit("No node answered. Check the URLs in " + RPC_FILE)
    return {t: int(r["result"], 16) for t, r in zip(tokens, res)}


# ------------------------------------------------------------------ one scan
def mid(bk):
    return (bk[1][0][0] + bk[2][0][0]) / 2


def usd_prices(books):
    """USD value of each token, from the exchanges' own books (median mid across exchanges). USDC/USDT = $1."""
    def med(i):
        xs = sorted(mid(v) for (k, _), v in books.items() if k == i)
        return xs[len(xs) // 2] if xs else None
    eth = med(1) or med(0)
    btc = med(3) or med(5)
    return {ad.USDC: 1.0, ad.USDT: 1.0, ad.WETH: eth, ad.WBTC: btc, ad.CBBTC: btc}


def scan(venues, dec, writer):
    bn = int(rpc("eth_blockNumber", []), 16)
    tag = hex(bn)
    gas_price = int(rpc("eth_gasPrice", []), 16)
    t0 = time.time()
    books = fetch_books()
    usd = usd_prices(books)
    if not usd[ad.WETH]:
        log("no ETH price from any exchange; skipping this round")
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    log(f"block {bn:,}  gas {gas_price / 1e9:.3f} gwei  ETH ${usd[ad.WETH]:,.2f}  BTC ${usd[ad.WBTC] or 0:,.2f} (exchange mids)")
    dp = ps.dexpaprika_prices({(b, q): venues[i] for i, (b, q, *_) in enumerate(PAIRS)})
    log(f"DexPaprika: price for {len(dp)} pools{'' if ps.DP_KEY else ' (no key found, used the free tier)'}; "
        f"Uniswap Trading API: {'on' if ps.UNI_KEY else 'off (no UNISWAP_API_KEY)'}")

    for i, (base, quote, label, _) in enumerate(PAIRS):
        vs = venues[i]
        exs = [(ex, books[(i, ex)]) for ex in EXCHANGES if (i, ex) in books]
        if not vs or not exs or not usd.get(quote) or not usd.get(base):
            continue
        db, dq = dec[base], dec[quote]
        # Direction A: buy base on every DEX pool with S of quote.  Direction B: base bought on each exchange -> sell on every pool.
        reqs, meta = [], []
        for s in SIZES_USD:
            q_amt = s / usd[quote]
            for v in vs:
                reqs.append((v, quote, base, int(q_amt * 10 ** dq)))
                meta.append(("A", s, None, v, q_amt, None))
            for ex, (sym, bids, asks, ts) in exs:
                got = buy_with_quote(asks, q_amt)
                if got is None:
                    continue
                base_amt = got * (1 - fee_of(ex, sym))
                for v in vs:
                    reqs.append((v, base, quote, int(base_amt * 10 ** db)))
                    meta.append(("B", s, ex, v, q_amt, base_amt))
        outs = dex_out([(v, a, b, amt) for v, a, b, amt in reqs], tag)
        # Uniswap Trading API: its own best route, for direction A at each size and direction B for the
        # 3 exchanges that give the most coin at each size.
        if ps.UNI_KEY:
            api_jobs, api_meta = [], []
            for s in SIZES_USD:
                q_amt = s / usd[quote]
                api_jobs.append((quote, base, int(q_amt * 10 ** dq)))
                api_meta.append(("A", s, None, ps.UNI_VENUE, q_amt, None))
                bs = sorted({(m[2], m[5]) for m in meta if m[0] == "B" and m[1] == s}, key=lambda x: -x[1])[:3]
                for ex, base_amt in bs:
                    api_jobs.append((base, quote, int(base_amt * 10 ** db)))
                    api_meta.append(("B", s, ex, ps.UNI_VENUE, q_amt, base_amt))
            api_res = ps.uniswap_many(api_jobs)
            meta += api_meta
            outs += [r[0] for r in api_res]
            api_gas = [r[1] if isinstance(r[1], float) else None for r in api_res]
        else:
            api_gas = []
        gas_override = [None] * (len(outs) - len(api_gas)) + api_gas

        rows = []
        for (d, s, ex_b, v, q_amt, base_amt), out, g_api in zip(meta, outs, gas_override):
            if out is None:
                continue
            gas_usd = g_api if g_api is not None else (21_000 + GAS_UNITS.get(v.dex, 150_000)) * gas_price / 1e18 * usd[ad.WETH]
            if d == "A":
                base_got = out / 10 ** db
                for ex, (sym, bids, asks, ts) in exs:
                    fee = fee_of(ex, sym)
                    proceeds = sell_base(bids, base_got)
                    if proceeds is None:
                        continue
                    end_q = proceeds * (1 - fee)
                    rows.append(dict(dir="A", size=s, ex=ex, sym=sym, ts=ts, v=v, start_q=q_amt, end_q=end_q,
                                     dex_px=q_amt / base_got, cex_px=proceeds / base_got,
                                     cex_fee=proceeds * fee * usd[quote], gas=gas_usd))
            else:
                sym, bids, asks, ts = dict(exs)[ex_b]
                end_q = out / 10 ** dq
                fee = fee_of(ex_b, sym)
                rows.append(dict(dir="B", size=s, ex=ex_b, sym=sym, ts=ts, v=v, start_q=q_amt, end_q=end_q,
                                 dex_px=end_q / base_amt, cex_px=q_amt / (base_amt / (1 - fee)),
                                 cex_fee=q_amt * fee * usd[quote], gas=gas_usd))
        for r in rows:
            r["net"] = (r["end_q"] - r["start_q"]) * usd[quote] - r["gas"]
            r["pct"] = 100 * r["net"] / r["size"]
            r["age"] = time.time() - r["ts"]
            r["src"] = "Uniswap Trading API quote" if r["v"] is ps.UNI_VENUE else f"on-chain quote, block {bn:,}"
            pid = ps.dp_pool_id(r["v"]) if r["v"] is not ps.UNI_VENUE else None
            r["dp"] = dp.get((pid, base, quote)) if pid else None

        ccy = "$" if quote in STABLE_QUOTES else ""
        unit = "" if quote in STABLE_QUOTES else (" BTC" if quote in (ad.WBTC, ad.CBBTC) else "")
        for s in SIZES_USD:
            rs = sorted((r for r in rows if r["size"] == s), key=lambda r: -r["net"])
            if not rs:
                continue
            log(f"--- {label}  ${s:,.0f}  ({len(rs)} exchange x pool x direction checked)")
            for r in rs[:SHOW]:
                go = "GO " if r["pct"] > MIN_NET_PCT else "   "
                stale = "  STALE BOOK" if r["age"] > STALE_SECONDS else ""
                dex_txt = f"{r['v'].where()} {ccy}{r['dex_px']:,.6g}{unit}"
                cex_txt = f"{ex_name(r['ex']).capitalize()} {r['sym']} {ccy}{r['cex_px']:,.6g}{unit}"
                if r["dir"] == "A":
                    route = f"BUY on {dex_txt}  ->  SELL on {cex_txt}"
                else:
                    route = f"BUY on {cex_txt}  ->  SELL on {dex_txt}"
                dp_txt = ""
                if r["dp"]:
                    px, age, _ = r["dp"]
                    dp_txt = f"  | DexPaprika price of this pool {ccy}{px:,.6g}{unit}" + (f" (last trade {age:.0f}s ago)" if age is not None else "")
                log(f"{go}net ${r['net']:+,.2f} ({r['pct']:+.3f}%)  {route}  "
                    f"[DEX price from {r['src']}; exchange price from {ex_name(r['ex'])} order book; "
                    f"{ex_name(r['ex'])} fee ${r['cex_fee']:.2f}, gas ${r['gas']:.2f}, DEX fee+slippage inside quote]{dp_txt}{stale}")
            for r in rs:
                writer.writerow([stamp, bn, label, s, r["dir"], ex_name(r["ex"]), r["sym"], r["v"].name, r["v"].pool,
                                 "0x" + r["v"].config.hex(), f"{r['dex_px']:.10g}", f"{r['cex_px']:.10g}",
                                 f"{r['cex_fee']:.4f}", f"{r['gas']:.4f}", f"{r['net']:.4f}", f"{r['pct']:.5f}",
                                 f"{r['age']:.2f}", r["src"], f"{r['dp'][0]:.10g}" if r["dp"] else "",
                                 f"{r['dp'][1]:.0f}" if r["dp"] and r["dp"][1] is not None else ""])
    log(f"round took {time.time() - t0:.1f}s")


def main():
    resolve_markets()
    tokens = sorted({t for b, q, *_ in PAIRS for t in (b, q)})
    check_nodes()
    dec = decimals(tokens)
    venues = load_venues()
    new = not os.path.exists("cex_dex_gaps.csv")
    with open("cex_dex_gaps.csv", "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "block", "pair", "size_usd", "direction(A=buy DEX sell CEX, B=buy CEX sell DEX)",
                        "exchange", "symbol", "dex", "pool", "pool_config_or_id", "dex_price", "cex_price",
                        "cex_fee_usd", "gas_usd", "net_usd", "net_pct", "book_age_s", "dex_price_source",
                        "dexpaprika_pool_price", "dexpaprika_last_trade_age_s"])
        while True:
            try:
                scan(venues, dec, w)
                f.flush()
            except Exception as e:  # noqa: BLE001
                log(f"round failed: {e}")
            if LOOP <= 0:
                break
            time.sleep(LOOP)


if __name__ == "__main__":
    main()
