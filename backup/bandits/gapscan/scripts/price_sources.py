"""Jason's own price APIs for the gap scanner: DexPaprika (price of each single pool) and the
Uniswap Trading API (Uniswap's own best-route quote). Keys are read from files/env on the server only.

  DexPaprika key:  DEXPAPRIKA_KEY env, or /root/.dexpaprika_key, or ~/.dexpaprika_key
  Uniswap key:     UNISWAP_API_KEY env, or /root/.uniswap_api_key, or ~/.uniswap_api_key
"""
import json, os, re, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


def _key(env, names):
    if os.environ.get(env):
        return os.environ[env].strip()
    for n in names:
        p = os.path.expanduser(n)
        if os.path.exists(p):
            try:
                # The file may hold notes (URLs etc.) besides the key: use the last line
                # that looks like a bare token, never a URL or a line with spaces.
                lines = [l.strip() for l in open(p).read().splitlines()]
                keys = [l for l in lines if l and " " not in l and not l.lower().startswith("http")]
                if keys:
                    return keys[-1]
            except OSError:
                pass
    return None


DP_KEY = _key("DEXPAPRIKA_KEY", ["/root/.dexpaprika_key", "~/.dexpaprika_key"])
UNI_KEY = _key("UNISWAP_API_KEY", ["/root/.uniswap_api_key", "~/.uniswap_api_key"])
UNI_URL = "https://trade-api.gateway.uniswap.org/v1/quote"
SWAPPER = "0x000000000000000000000000000000000000dEaD"


# ------------------------------------------------------------------ DexPaprika: one pool at a time
DP_ERRORS = {}
_DP_NOKEY = [False]  # set when DexPaprika refuses the key: then the free (keyless) API is used


def _dp_pool(pool_id):
    """One pool from DexPaprika. Sends the key if it has one; if the key is refused, uses the free API."""
    url = f"https://api.dexpaprika.com/networks/ethereum/pools/{pool_id.lower()}"
    for k in range(4):
        h = {"User-Agent": "cex-dex-gap", "Accept": "application/json"}
        if DP_KEY and not _DP_NOKEY[0]:
            h["Authorization"] = DP_KEY
        try:
            body = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=10).read()
            try:
                return json.loads(body)
            except ValueError:
                # Not JSON (e.g. a plain-text reply to the key): drop the key and use the free API.
                if "Authorization" in h:
                    _DP_NOKEY[0] = True
                    DP_ERRORS["key gave non-JSON reply, used free API"] = DP_ERRORS.get("key gave non-JSON reply, used free API", 0) + 1
                    continue
                raise ValueError(f"DexPaprika non-JSON reply: {body[:60]!r}")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and "Authorization" in h:
                _DP_NOKEY[0] = True  # key refused on this host: retry without it
                DP_ERRORS["key refused, used free API"] = DP_ERRORS.get("key refused, used free API", 0) + 1
                continue
            if e.code == 429 and k < 3:
                time.sleep(1.5 * (k + 1))
                continue
            raise


WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"


def _eth(t):
    t = (t or "").lower()
    return WETH if t in ("0x0000000000000000000000000000000000000000", "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee") else t


def dp_pool_id(venue):
    """DexPaprika id of a venue: the pool address, or the V4 pool id. None if it has neither."""
    if venue.pool and int(venue.pool, 16):
        return venue.pool
    m = re.search(r"id (0x[0-9a-fA-F]{64})", venue.name)
    return m.group(1).lower() if m else None


DP_TTL = float(os.environ.get("DEXPAPRIKA_TTL") or 3600)          # seconds a pool's DexPaprika price is reused
DP_PER_PASS = int(os.environ.get("DEXPAPRIKA_PER_PASS") or 40)     # most new DexPaprika calls in one pass
DP_DAILY = int(os.environ.get("DEXPAPRIKA_DAILY") or 3000)         # 100K credits / 30 days with a free key
DP_CACHE = os.path.expanduser(os.environ.get("DEXPAPRIKA_CACHE") or "~/.dexpaprika_cache.json")
DP_STATS = {"fetched": 0, "cached": 0, "waiting": 0, "today": 0}


def _load_dp():
    try:
        return json.load(open(DP_CACHE))
    except Exception:  # noqa: BLE001
        return {"pools": {}, "day": "", "used": 0}


def _save_dp(c):
    try:
        with open(DP_CACHE, "w") as f:
            json.dump(c, f)
    except OSError:
        pass


def dexpaprika_prices(venues_by_pair):
    """{(pool_id, base, quote): (price of base in quote, seconds since that pool's last trade, seconds since we asked)}.
    Paced to DexPaprika's limits (free key: 30 requests/min, 100K credits/30 days): one call every ~2.1 s
    (4.1 s with no key), each pool reused for DEXPAPRIKA_TTL seconds, at most DEXPAPRIKA_DAILY calls a day.
    Saved in ~/.dexpaprika_cache.json so restarts don't spend credits again."""
    c = _load_dp()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if c.get("day") != today:
        c["day"], c["used"] = today, 0
    jobs = []
    for (b, q), vs in venues_by_pair.items():
        for v in vs:
            pid = dp_pool_id(v)
            if pid:
                jobs.append((pid, b, q))
    now = time.time()
    stale = [j for j in jobs if now - c["pools"].get(j[0], {}).get("fetched", 0) > DP_TTL]
    stale.sort(key=lambda j: c["pools"].get(j[0], {}).get("fetched", 0))  # oldest first
    room = max(0, min(DP_PER_PASS, DP_DAILY - c["used"]))
    pause = 2.1 if DP_KEY and not _DP_NOKEY[0] else 4.1
    DP_ERRORS.clear()
    DP_STATS.update(fetched=0, waiting=max(0, len(stale) - room))
    for k, (pid, b, q) in enumerate(stale[:room]):
        if k:
            time.sleep(pause)
        try:
            d = _dp_pool(pid)
            c["pools"][pid] = {"base": _eth(d.get("base_token_id")), "quote": _eth(d.get("quote_token_id")),
                               "last_price": d.get("last_price"), "price_time": d.get("price_time"),
                               "liquidity_usd": d.get("liquidity_usd"), "fetched": time.time()}
            DP_STATS["fetched"] += 1
        except Exception as e:  # noqa: BLE001
            why = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            DP_ERRORS[why] = DP_ERRORS.get(why, 0) + 1
            if why == "HTTP 429":
                time.sleep(10)
        c["used"] += 1
    _save_dp(c)
    DP_STATS["today"] = c["used"]
    out, cached = {}, 0
    now = time.time()
    for pid, b, q in jobs:
        e = c["pools"].get(pid)
        if not e or e.get("last_price") in (None, 0):
            continue
        px = float(e["last_price"])
        if (e["base"], e["quote"]) == (q, b):
            px = 1 / px
        elif (e["base"], e["quote"]) != (b, q):
            DP_ERRORS["pool has other tokens"] = DP_ERRORS.get("pool has other tokens", 0) + 1
            continue
        t = e.get("price_time")
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(t.replace("Z", "+00:00"))).total_seconds() if t else None
        out[(pid, b, q)] = (px, age, now - e["fetched"], e.get("liquidity_usd"))
        cached += 1
    DP_STATS["cached"] = cached
    return out


# ------------------------------------------------------------------ Uniswap Trading API
class ApiVenue:
    """Stand-in for a pool: Uniswap's own best route (may split across several Uniswap pools)."""
    name = "Uniswap Trading API best route"
    dex = -1
    pool = ""
    config = b""

    def where(self):
        return self.name


UNI_VENUE = ApiVenue()


def uniswap_quote(t_in, t_out, amount_raw):
    """(amount_out_raw, gas_usd or None) from the Uniswap Trading API, or (None, reason)."""
    if not UNI_KEY:
        return None, "no UNISWAP_API_KEY"
    body = {"type": "EXACT_INPUT", "amount": str(int(amount_raw)), "tokenInChainId": 1, "tokenOutChainId": 1,
            "tokenIn": t_in, "tokenOut": t_out, "swapper": SWAPPER, "routingPreference": "BEST_PRICE",
            "protocols": ["V2", "V3", "V4"]}
    req = urllib.request.Request(UNI_URL, json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "Accept": "application/json", "x-api-key": UNI_KEY})
    for k in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                q = json.load(r).get("quote", {})
            out = (q.get("output") or {}).get("amount") or q.get("amountOut")
            gas = q.get("gasFeeUSD")
            return (int(out) if out is not None else None), (float(gas) if gas is not None else None)
        except urllib.error.HTTPError as e:
            if e.code == 429 and k < 2:
                time.sleep(1 + k)
                continue
            return None, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            return None, str(e)[:60]
    return None, "rate limited"


def uniswap_many(jobs):
    """jobs = [(t_in, t_out, amount_raw)] -> list of (amount_out_raw or None, gas_usd or reason)."""
    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(lambda j: uniswap_quote(*j), jobs))
