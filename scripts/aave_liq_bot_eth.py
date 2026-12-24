#!/usr/bin/env python3
"""Ethereum liquidation bot: Aave V3 AND Morpho Blue (pairs with src/live/AaveLiqFlashEth.sol
and src/live/MorphoShooterMulti.sol).

One line per block (stream it with tail -f):
  2026-12-21 12:00:01 block 26,700,000 | AAVE checked 4321 lowest HF 1.0123 0x<borrower> debt $1,234
  | MORPHO checked 812 in 19 markets lowest HF 1.0345 0x<borrower> debt $5,678 (loan USDC)
A line starting "!!" is a liquidatable borrower; the lines under it show the simulated route and net.

AAVE side, each block:
  1. reads the health factor of every known borrower (Multicall3)
  2. for anyone below 1.00 picks their biggest debt and biggest collateral
  3. tries every Uniswap V3 route (all fee tiers, direct and via WETH/USDC/USDT) and both flash
     sources (Morpho 0 fee, Aave 0.05%) with eth_call AaveLiqFlashEth.quote(...) -> exact profit
  4. net = profit - gas at the current base fee + tip. Fires only if net >= MIN_PROFIT_USD
  5. LIVE=1: sends go(...) as a PRIVATE bundle (Flashbots + builders), never the public mempool

MORPHO side, each block:
  1. loads every Morpho Blue Ethereum market that had a Borrow in the last MORPHO_LOOKBACK blocks and
     every borrower in it, reads each position + the market's oracle price (Multicall3)
  2. health factor = (collateral * oracle price * LLTV) / debt, exactly Morpho's own formula
  3. for anyone under 1.00 simulates MorphoShooterMulti.run() (eth_call) on every Uniswap V3 route (direct + via WETH) that sells
     the collateral for the loan token -> exact profit, net of gas + tip, in USD from the Aave oracle
  4. LIVE=1: sends run(...) as a private bundle with minProfit = 80% of the simulated profit

Default is DRY RUN: prints what it would do, sends nothing.
Dry run needs only the stdlib. LIVE needs `pip install eth-account`.

Env:
  RPC_URL         Ethereum RPC. Dry runs: a FREE public node. Paid Chainstack node only with LIVE=1.
  LIQ_CONTRACT    deployed AaveLiqFlashEth address (needed for Aave quote/live)
  MORPHO_CONTRACT deployed MorphoShooterMulti address (needed for Morpho quote/live)
  OWNER           operator wallet of MorphoShooterMulti, used as the eth_call sender (no key needed)
  VENUES          aave,morpho (default both)
  MORPHO_LOOKBACK blocks of Morpho Borrow logs to load at start (default 200000)
  LIVE=1          really send (needs PRIVATE_KEY in env or PRIVATE_KEY_FILE; never in the repo)
  MIN_PROFIT_USD  net profit after gas needed to fire (default 5)
  TIP_SHARE       share of gross profit paid to the builder as tip (default 0.5)
  MAX_PRIO_GWEI   cap on the tip per gas (default 200)
  BUILDER_URLS    comma list of bundle endpoints
  LOOKBACK        blocks of Borrow logs to load at start (default 200000)
  MIN_DEBT_USD    skip dust below this (default 50)
"""
import json, os, sys, time, urllib.request

RPC = os.environ.get("RPC_URL") or sys.exit("set RPC_URL")
LIQ = os.environ.get("LIQ_CONTRACT", "").lower()
LIVE = os.environ.get("LIVE") == "1"
MIN_PROFIT = float(os.environ.get("MIN_PROFIT_USD", "5"))
MIN_DEBT = float(os.environ.get("MIN_DEBT_USD", "50"))
TIP_SHARE = float(os.environ.get("TIP_SHARE", "0.5"))
MIN_PRIO = 10 ** 9
MAX_PRIO = max(MIN_PRIO, int(float(os.environ.get("MAX_PRIO_GWEI", "200")) * 1e9))
LOOKBACK = int(os.environ.get("LOOKBACK", "200000"))
BUILDERS = [s.strip() for s in os.environ.get(
    "BUILDER_URLS",
    "https://relay.flashbots.net,https://rpc.beaverbuild.org,https://rpc.titanbuilder.xyz,"
    "https://rsync-builder.xyz").split(",") if s.strip()]

POOL = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"      # Aave V3 Ethereum Pool
ORACLE = "0x54586be62e3c3580375ae3723c145253060ca0c2"    # from PoolAddressesProvider 0x2f39d218...4E9e
DATA = "0x0a16f2fcc0d44fae41cc54e079281d84a363becd"      # Aave PoolDataProvider
MC3 = "0xca11bde05977b3631167028862be2a173976ca11"
UNI_FACTORY = "0x1f98431c8ad98523631ae4a59f267346ea31f984"
BORROW_TOPIC = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0"
ZERO = "0x" + "0" * 40
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
IRM_RATE_SEL = "0x8c00bf6b"   # borrowRateView(MarketParams,Market)
M_BORROW_TOPIC = "0x570954540bed6b1304a87dfe815a5eda4a648f7097a16240dcd85c9b5fd42a43"
VENUES = [v.strip() for v in os.environ.get("VENUES", "aave,morpho").split(",")]
MORPHO_SHOOTER = os.environ.get("MORPHO_CONTRACT", "").lower()
MORPHO_LOOKBACK = int(os.environ.get("MORPHO_LOOKBACK", "200000"))
OWNER_ADDR = os.environ.get("OWNER", ZERO)
S_RUN, E_NOPROFIT = "9529c344", "31708d59"   # MorphoShooterMulti.run(((address,address,address,address,uint256),address[],(uint256,bytes32,uint8,uint256,bool,address,address,address)[],uint256),uint256), NoProfit(uint256,uint256)
HUGE = 1 << 200
MIDS = [WETH, USDC, USDT]
FEES = [100, 500, 3000, 10000]
GAS_GUESS = 900_000          # used if eth_estimateGas fails
SEL_QUOTE = None             # filled in main from the ABI signature below
JOB_SIG = "((address,address,address,uint256,address,address,address,uint256,uint8,bool))"


def rpc(method, params, url=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url or RPC, body, {"Content-Type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=20))
    if "error" in r:
        raise RuntimeError(r["error"])
    return r["result"]


def call(to, data, block="latest"):
    return rpc("eth_call", [{"to": to, "data": data}, block])


def w(x): return format(x, "064x")
def a(addr): return addr.lower().replace("0x", "").rjust(64, "0")


def words(h):
    h = h[2:] if h.startswith("0x") else h
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def multicall(to, datas):
    """Multicall3.aggregate((address,bytes)[]) on one target -> list of return hex."""
    return multicall_multi([(to, d) for d in datas])


def multicall_multi(calls):
    elems = []
    for to, d in calls:
        d = d[2:]
        pad = (64 - len(d) % 64) % 64
        elems.append(a(to) + w(64) + w(len(d) // 2) + d + "0" * pad)
    offs, cur = [], 32 * len(elems)
    for e in elems:
        offs.append(cur)
        cur += len(e) // 2
    data = "0x252dba42" + w(32) + w(len(elems)) + "".join(w(o) for o in offs) + "".join(elems)
    out = call(MC3, data)[2:]
    W = words(out)
    res = []
    for k in range(W[2]):
        start = (96 + W[3 + k]) * 2
        ln = int(out[start:start + 64], 16)
        res.append("0x" + out[start + 64:start + 64 + ln * 2])
    return res


def multicall_try(calls):
    """Multicall3.tryAggregate(false, calls): one failing call gives None instead of reverting the batch."""
    elems = []
    for to, d in calls:
        d = d[2:]
        pad = (64 - len(d) % 64) % 64
        elems.append(a(to) + w(64) + w(len(d) // 2) + d + "0" * pad)
    offs, cur = [], 32 * len(elems)
    for e in elems:
        offs.append(cur)
        cur += len(e) // 2
    data = ("0xbce38bd7" + w(0) + w(64) + w(len(elems)) + "".join(w(o) for o in offs) + "".join(elems))
    out = call(MC3, data)[2:]
    W = words(out)                        # [0x20, n, off_0..off_n-1 (relative to word 2), structs...]
    res = []
    for k in range(W[1]):
        st = 2 + W[2 + k] // 32           # struct (bool success, bytes returnData)
        ok = W[st]
        ro = st + W[st + 1] // 32         # returnData length word
        ln = W[ro]
        res.append(("0x" + out[(ro + 1) * 64:(ro + 1) * 64 + ln * 2]) if ok else None)
    return res


def get_logs(address, topic, start, end, label):
    """eth_getLogs over [start, end) in adaptive chunks: halve the range on an error (public nodes reject
    big ranges with 403/429), retry with backoff, skip a chunk that still fails. One summary line."""
    out, step, b, skipped, errs = [], 2000, start, 0, 0
    while b < end:
        hi = min(end, b + step) - 1
        for attempt in range(3):
            try:
                out += rpc("eth_getLogs", [{"address": address, "topics": [topic],
                                            "fromBlock": hex(b), "toBlock": hex(hi)}])
                b, step = hi + 1, min(step * 2, 2000)
                break
            except Exception:
                errs += 1
                if step > 250:
                    step //= 2                      # smaller range, try again at once
                    hi = min(end, b + step) - 1
                else:
                    time.sleep(0.5 * 2 ** attempt)  # smallest range: back off
        else:
            skipped += hi - b + 1                   # gave up on this chunk, move on
            b = hi + 1
    if errs or skipped:
        print(f"{label}: logs {start}-{end}: {errs} node errors, {skipped} blocks skipped, {len(out)} logs read")
    return out


def load_borrowers_range(start, head):
    users = set()
    for lg in get_logs(POOL, BORROW_TOPIC, start, head, "aave"):
        users.add("0x" + lg["topics"][2][-40:])
    return users


_res = []
def reserves():
    global _res
    if not _res:
        W = words(call(POOL, "0xd1946dbc"))
        _res = ["0x" + format(x, "040x") for x in W[2:2 + W[1]]]
    return _res


_dec, _px = {}, {}
def decimals(t):
    if t not in _dec:
        _dec[t] = int(call(t, "0x313ce567"), 16)
    return _dec[t]


def amt_str(x, t):
    """Human amount, or the raw integer when the token's decimals() cannot be read (never guessed)."""
    try:
        return f"{x / 10 ** decimals(t):,.4f}"
    except Exception:
        return f"{x} raw units"


def price(t):  # Aave oracle, 8 decimals USD
    return int(call(ORACLE, "0xb3596f07" + a(t)), 16) / 1e8


def uni_pool(x, y, fee):
    p = "0x" + call(UNI_FACTORY, "0x1698ee82" + a(x) + a(y) + w(fee))[-40:]
    return p if int(p, 16) else None


def pools_for(coll, debt):
    """All Uniswap V3 routes coll -> debt: direct, and one hop through WETH/USDC/USDT."""
    routes = []
    for f in FEES:
        p = uni_pool(coll, debt, f)
        if p: routes.append((p, ZERO, ZERO))
    for m in MIDS:
        if m in (coll, debt): continue
        for f1 in (500, 3000):
            p1 = uni_pool(coll, m, f1)
            if not p1: continue
            for f2 in (100, 500, 3000):
                p2 = uni_pool(m, debt, f2)
                if p2: routes.append((p1, p2, m))
    return routes


def job_hex(sel, c, d, u, amt, route, src, minp=0, q=False):
    p1, p2, mid = route
    return ("0x" + sel + a(c) + a(d) + a(u) + w(amt) + a(p1) + a(p2) + a(mid) + w(minp) + w(src) + w(1 if q else 0))


def selector(sig):  # keccak via the node-free path: eth_call isn't needed, we hardcode below
    return SELECTORS[sig]


# 4-byte selectors for go(Job) and quote(Job); checked against `cast sig` when the contract is built
SELECTORS = {}


def quote(sel, c, d, u, amt, route, src):
    try:
        call(LIQ, job_hex(sel, c, d, u, amt, route, src))
    except RuntimeError as e:
        err = e.args[0]
        data = err.get("data", "") if isinstance(err, dict) else ""
        if data.startswith("0x" + RESULT_SEL):
            W = words(data[10:])
            p = W[0] - (1 << 256) if W[0] >= 1 << 255 else W[0]
            return p, W[1], W[2]
    return None


RESULT_SEL = ""


def plan(user, hf):
    """Biggest debt and biggest collateral by USD for this user. Returns (coll, debt, amount) or None."""
    cfg = int(call(POOL, "0x4417a583" + a(user)), 16)
    rs = reserves()
    best_d = best_c = None
    for i, r in enumerate(rs):
        isdebt, iscoll = cfg >> (2 * i) & 1, cfg >> (2 * i + 1) & 1
        if not (isdebt or iscoll):
            continue
        W = words(call(DATA, "0x28dd2d01" + a(r) + a(user)))
        px = price(r)
        if isdebt:
            amt = W[2] + W[1]                      # variable + stable debt
            usd = amt / 10 ** decimals(r) * px
            if best_d is None or usd > best_d[1]: best_d = (r, usd, amt)
        if iscoll:
            usd = W[0] / 10 ** decimals(r) * px
            if best_c is None or usd > best_c[1]: best_c = (r, usd)
    if not best_d or not best_c or best_d[0] == best_c[0]:
        return None
    cf = 1.0 if hf < 0.95 else 0.5                 # Aave close factor
    amt = int(best_d[2] * cf)
    return best_c[0], best_d[0], amt, best_d[1]


def gas_prices():
    blk = rpc("eth_getBlockByNumber", ["latest", False])
    return int(blk["baseFeePerGas"], 16)


def send_private(raw_tx, block):
    from eth_account import Account
    from eth_account.messages import encode_defunct
    from eth_utils import keccak
    key = os.environ.get("PRIVATE_KEY") or open(os.environ["PRIVATE_KEY_FILE"]).read().strip()
    acct = Account.from_key(key)
    for tgt in (block + 1, block + 2):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendBundle",
                           "params": [{"txs": [raw_tx], "blockNumber": hex(tgt)}]})
        h = "0x" + keccak(text=body).hex().replace("0x", "")
        sig = acct.address + ":0x" + Account.sign_message(encode_defunct(text=h), key).signature.hex().replace("0x", "")
        for url in BUILDERS:
            try:
                req = urllib.request.Request(url, body.encode(), {
                    "Content-Type": "application/json", "X-Flashbots-Signature": sig})
                print("   bundle", url, tgt, urllib.request.urlopen(req, timeout=5).read()[:120])
            except Exception as e:
                print("   bundle err", url, str(e)[:80])


def build_raw(route_args, gas, base, prio, to=None):
    from eth_account import Account
    key = os.environ.get("PRIVATE_KEY") or open(os.environ["PRIVATE_KEY_FILE"]).read().strip()
    acct = Account.from_key(key)
    nonce = int(rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
    from eth_utils import to_checksum_address
    tx = {"type": 2, "chainId": 1, "to": to_checksum_address(to or LIQ_CS), "data": route_args, "gas": gas, "nonce": nonce,
          "value": 0, "maxPriorityFeePerGas": prio, "maxFeePerGas": base * 2 + prio}
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().replace("0x", "")


LIQ_CS = LIQ


def ts():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def aave_block(b, users):
    """Check every Aave borrower. Returns (checked, lowest) with lowest = (hf, user, debt_usd) or None."""
    checked, lowest = 0, None
    for i in range(0, len(users), 200):
        chunk = users[i:i + 200]
        try:
            outs = multicall(POOL, ["0xbf92857c" + a(u) for u in chunk])
        except Exception as e:
            print("multicall err", e)
            continue
        for u, o in zip(chunk, outs):
            W = words(o)
            if len(W) < 6 or W[1] == 0:
                continue
            debt = W[1] / 1e8
            if debt < MIN_DEBT:
                continue
            checked += 1
            hf = W[5] / 1e18
            if lowest is None or hf < lowest[0]:
                lowest = (hf, u, debt)
            if hf < 1.0:
                handle(u, hf, debt, b)
    return checked, lowest


# ------------------------------------------------------------------ Morpho Blue
_mkt = {}      # market id -> dict(params=(loan, coll, oracle, irm, lltv), users=set)
_px_cache = {}  # token -> (time, usd price or None)


def usd_price(t):
    """USD price from the Aave oracle (cached 60 s). None if Aave does not list the token: never guessed."""
    c = _px_cache.get(t)
    if c and time.time() - c[0] < 60:
        return c[1]
    try:
        p = price(t)
    except Exception:
        p = None
    _px_cache[t] = (time.time(), p)
    return p


def morpho_load(start, head):
    """Add every (market, borrower) from Borrow logs in [start, head). Returns number of new borrowers."""
    new = 0
    for lg in get_logs(MORPHO, M_BORROW_TOPIC, start, head, "morpho"):
        mid, user = lg["topics"][1], "0x" + lg["topics"][2][-40:]
        m = _mkt.get(mid)
        if m is None:
            W = words(call(MORPHO, "0x2c3c9157" + mid[2:]))
            m = _mkt[mid] = {"params": tuple("0x" + format(x, "040x") for x in W[:4]) + (W[4],), "users": set()}
        if user not in m["users"]:
            m["users"].add(user)
            new += 1
    return new


def morpho_block(b):
    """Check every Morpho borrower. Returns (checked, markets, lowest); lowest = (hf, user, debt_usd|None, loan, mid)."""
    ids = [i for i, m in _mkt.items() if m["users"]]
    if not ids:
        return 0, 0, None
    calls = [(MC3, "0x0f28c97d")]            # block timestamp, to accrue interest up to this block
    for i in ids:
        pr = _mkt[i]["params"]
        calls.append((MORPHO, "0x5c60e39a" + i[2:]))
        calls.append((pr[2], "0xa035b1fe"))
    try:
        res = multicall_try(calls)
    except Exception as e:
        print("morpho market read err", e)
        return 0, 0, None
    now = int(res[0], 16) if res[0] else int(time.time())
    # pass 2: borrow rate from each market's IRM (view), so debt includes interest accrued since lastUpdate
    rate_calls, rate_ids = [], []
    for k, i in enumerate(ids):
        m_raw, o_raw = res[1 + 2 * k], res[2 + 2 * k]
        if not m_raw or not o_raw:
            continue
        mw = words(m_raw)
        if len(mw) < 6 or not words(o_raw):
            continue
        pr = _mkt[i]["params"]
        rate_calls.append((pr[3], IRM_RATE_SEL + "".join(a(x) if j < 4 else w(x) for j, x in enumerate(pr))
                           + "".join(w(x) for x in mw[:6])))
        rate_ids.append(i)
    rates = {}
    try:
        for i, r in zip(rate_ids, multicall_try(rate_calls)):
            rw = words(r) if r else []
            if rw:
                rates[i] = rw[0]
            elif int(_mkt[i]["params"][3], 16) == 0:
                rates[i] = 0                  # Morpho allows a zero IRM: no interest accrues
    except Exception as e:
        print("morpho irm read err", e)
    state = {}
    bad = 0
    for k, i in enumerate(ids):
        m_raw, o_raw = res[1 + 2 * k], res[2 + 2 * k]
        mw = words(m_raw) if m_raw else []
        pw = words(o_raw) if o_raw else []
        if len(mw) < 6 or not pw:
            bad += 1                      # this market's oracle/state call failed: skip ONLY this market
            continue
        tba = mw[2]
        if i in rates and now > mw[4]:
            x = rates[i] * (now - mw[4])  # Morpho _accrueInterest: wTaylorCompounded(rate, elapsed)
            comp = x + x * x // (2 * 10 ** 18) + (x * x // (2 * 10 ** 18)) * x // (3 * 10 ** 18)
            tba += tba * comp // 10 ** 18
        state[i] = (tba, mw[3], pw[0])   # accrued totalBorrowAssets, totalBorrowShares, oracle price (1e36)
    if bad and b % 50 == 0:
        print(f"morpho: {bad} market(s) skipped this block (oracle or state read failed)")
    pairs = [(i, u) for i in state for u in sorted(_mkt[i]["users"])]
    checked, lowest, liq = 0, None, {}
    for c0 in range(0, len(pairs), 300):
        chunk = pairs[c0:c0 + 300]
        try:
            outs = multicall_multi([(MORPHO, "0x93c52062" + i[2:] + a(u)) for i, u in chunk])
        except Exception as e:
            print("morpho position read err", e)
            continue
        for (i, u), o in zip(chunk, outs):
            W = words(o)
            if len(W) < 3:
                continue
            shares, coll = W[1], W[2]
            if shares == 0:
                _mkt[i]["users"].discard(u)   # repaid; a new Borrow log brings them back
                continue
            tba, tbs, px = state[i]
            borrowed = -(-shares * (tba + 1) // (tbs + 10 ** 6))            # Morpho rounds debt up
            max_borrow = coll * px // 10 ** 36 * _mkt[i]["params"][4] // 10 ** 18
            hf = max_borrow / borrowed if borrowed else 9e9
            loan = _mkt[i]["params"][0]
            p = usd_price(loan)
            try:
                usd = borrowed / 10 ** decimals(loan) * p if p else None
            except Exception:
                usd = None                    # decimals unreadable: no USD value, still check HF
            if usd is not None and usd < MIN_DEBT:
                continue
            checked += 1
            if lowest is None or hf < lowest[0]:
                lowest = (hf, u, usd, loan, i)
            if hf < 1.0:
                liq.setdefault(i, []).append((u, hf, borrowed, usd))
    for i, items in liq.items():
        morpho_handle(i, items, b)
    return checked, len(state), lowest


def v3_step(pool, t_in, t_out):
    """MorphoShooterMulti.Step for a Uni V3 pool (dex 0), sell the whole balance of t_in."""
    return (0, 0, 0, 0, 0, pool, t_in, t_out)   # amountIn, config, dex, minOut, native, pool, tokenIn, tokenOut


def run_data(params, borrowers, steps, minp, flash):
    """Calldata for MorphoShooterMulti.run(Job, flash); Job = (params, borrowers, sale steps, minProfit)."""
    loan, coll, orc, irm, lltv = params
    bor = w(len(borrowers)) + "".join(a(x) for x in borrowers)
    sale = w(len(steps)) + "".join(
        w(s[0]) + w(s[1]) + w(s[2]) + w(s[3]) + w(s[4]) + a(s[5]) + a(s[6]) + a(s[7]) for s in steps)
    head_len = 8 * 32
    job = (a(loan) + a(coll) + a(orc) + a(irm) + w(lltv) + w(head_len) + w(head_len + len(bor) // 2)
           + w(minp) + bor + sale)
    return "0x" + S_RUN + w(64) + w(flash) + job


def sale_routes(coll, loan):
    """Every Uni V3 sale route coll -> loan: direct (all fee tiers) and one hop through WETH (all tier pairs)."""
    routes = []
    for f in FEES:
        p = uni_pool(coll, loan, f)
        if p:
            routes.append((f"V3 {f} {p}", [v3_step(p, coll, loan)]))
    if WETH not in (coll, loan):
        first = [(f, uni_pool(coll, WETH, f)) for f in FEES]
        second = [(f, uni_pool(WETH, loan, f)) for f in FEES]
        for f1, p1 in first:
            for f2, p2 in second:
                if p1 and p2:
                    routes.append((f"V3 {f1} {p1} -> V3 {f2} {p2} (via WETH)",
                                   [v3_step(p1, coll, WETH), v3_step(p2, WETH, loan)]))
    return routes


def morpho_sim(params, borrowers, pool, flash):  # `pool` here = list of steps
    """eth_call MorphoShooter.run() with an impossible minProfit: it reverts NoProfit(have, want), `have` = profit."""
    try:
        rpc("eth_call", [{"from": OWNER_ADDR, "to": MORPHO_SHOOTER,
                          "data": run_data(params, borrowers, pool, HUGE, flash)}, "latest"])
    except RuntimeError as e:
        err = e.args[0]
        data = err.get("data", "") if isinstance(err, dict) else ""
        if data.startswith("0x" + E_NOPROFIT):
            return words(data[10:])[0]
    return None


def morpho_handle(mid, items, b):
    params = _mkt[mid]["params"]
    loan, coll = params[0], params[1]
    for u, hf, borrowed, usd in items:
        print(f"!! block {b} MORPHO LIQUIDATABLE {u} HF {hf:.4f} debt {amt_str(borrowed, loan)} "
              f"of loan token {loan} ({'$%s' % format(usd, ',.0f') if usd else 'no USD price'}) "
              f"collateral {coll} market {mid}")
    if not MORPHO_SHOOTER:
        print("   (set MORPHO_CONTRACT and OWNER to simulate the trade)")
        return
    pxl, ethpx, base = usd_price(loan), price(WETH), gas_prices()
    if not pxl:
        print("   loan token has no Aave oracle price, cannot value the profit in USD: skipped")
        return
    flash = int(sum(x[2] for x in items) * 1.02) + 1000
    borrowers = [x[0] for x in items]
    best = None
    for name, steps in sale_routes(coll, loan):
        have = morpho_sim(params, borrowers, steps, flash)
        if have is None:
            continue
        gross = have / 10 ** decimals(loan) * pxl
        try:
            gas = int(int(rpc("eth_estimateGas", [{"from": OWNER_ADDR, "to": MORPHO_SHOOTER,
                      "data": run_data(params, borrowers, steps, 0, flash)}]), 16) * 1.2)
        except Exception:
            gas = 700_000 + 200_000 * len(borrowers)
        prio = max(MIN_PRIO, min(MAX_PRIO, int(max(gross, 0) / ethpx * 1e18 * TIP_SHARE / gas)))
        net = gross - gas * (base + prio) / 1e18 * ethpx
        print(f"   {name}: profit {have / 10 ** decimals(loan):,.4f} = ${gross:,.2f}, NET ${net:,.2f} after gas+tip")
        if best is None or net > best[0]:
            best = (net, have, steps, gas, prio)
    if not best:
        print("   no Uniswap V3 route for this collateral/loan quoted a profit")
        return
    net, have, steps, gas, prio = best
    if net < MIN_PROFIT:
        print(f"   best NET ${net:,.2f} < MIN_PROFIT_USD ${MIN_PROFIT:,.2f}: not firing")
        return
    if not LIVE:
        print(f"   DRY RUN: would send run() via {len(steps)}-step sale as a private bundle (NET ${net:,.2f})")
        return
    raw = build_raw(run_data(params, borrowers, steps, int(have * 0.8), flash), gas, base, prio, to=MORPHO_SHOOTER)
    send_private(raw, b)


def fmt_low(name, checked, extra, lowest):
    if lowest is None:
        return f"{name} checked {checked} {extra}lowest n/a"
    hf, u, usd = lowest[0], lowest[1], lowest[2]
    d = f"${usd:,.0f}" if usd is not None else "n/a USD"
    return f"{name} checked {checked} {extra}lowest HF {hf:.4f} {u} debt {d}"


def main():
    global LIQ_CS
    LIQ_CS = LIQ
    if LIVE and "publicnode" in RPC:
        sys.exit("refusing LIVE on a public node")
    head = int(rpc("eth_blockNumber", []), 16)
    users, mhead = [], head
    if "aave" in VENUES:
        users = sorted(load_borrowers_range(max(0, head - LOOKBACK), head))
        print(f"{len(users)} Aave ETH borrowers loaded (last {LOOKBACK} blocks).")
    if "morpho" in VENUES:
        n = morpho_load(max(0, head - MORPHO_LOOKBACK), head)
        print(f"{n} Morpho borrowers in {len(_mkt)} markets loaded (last {MORPHO_LOOKBACK} blocks).")
    print(f"LIVE={LIVE} venues={VENUES}")
    last = 0
    while True:
        b = int(rpc("eth_blockNumber", []), 16)
        if b == last:
            time.sleep(0.5)
            continue
        last = b
        if b - head >= 50:  # new borrowers every ~10 min
            try:
                if "aave" in VENUES:
                    users = sorted(set(users) | load_borrowers_range(head, b))
                if "morpho" in VENUES:
                    morpho_load(head, b)
                head = b
            except Exception as e:
                print("refresh err", e)
        parts = []
        if "aave" in VENUES:
            c, low = aave_block(b, users)
            parts.append(fmt_low("AAVE", c, "", low))
        if "morpho" in VENUES:
            c, nm, low = morpho_block(b)
            tail = f" (loan {low[3]} market {low[4]})" if low else ""
            parts.append(fmt_low("MORPHO", c, f"in {nm} markets ", low) + tail)
        print(f"{ts()} block {b:,} | " + " | ".join(parts), flush=True)


def handle(u, hf, debt_usd, b):
    p = plan(u, hf)
    print(f"block {b} LIQUIDATABLE {u} HF {hf:.4f} debt ${debt_usd:,.0f} plan {p}")
    if not p or not LIQ:
        return
    c, d, amt, _ = p
    pxd, ethpx, base = price(d), price(WETH), gas_prices()
    best = None
    gas0 = None
    for route in pools_for(c, d):
        for src in (0, 1):
            q = quote(SELECTORS["quote"], c, d, u, amt, route, src)
            if not q:
                continue
            gross = q[0] / 10 ** decimals(d) * pxd
            if gas0 is None:  # one real gas estimate, then add per-route extras
                try:
                    gas0 = int(int(rpc("eth_estimateGas", [{"from": os.environ.get("OWNER", ZERO), "to": LIQ,
                               "data": job_hex(SELECTORS["go"], c, d, u, amt, route, src)}]), 16) * 1.2)
                    gas0 -= (110_000 if route[1] != ZERO else 0) + (60_000 if src else 0)
                except Exception:
                    gas0 = GAS_GUESS
            gas = gas0 + (110_000 if route[1] != ZERO else 0) + (60_000 if src else 0)
            prio = max(MIN_PRIO, min(MAX_PRIO, int(max(gross, 0) / ethpx * 1e18 * TIP_SHARE / gas)))
            net = gross - gas * (base + prio) / 1e18 * ethpx
            if best is None or net > best[0]:
                best = (net, gross, q, route, src, gas, prio)
    if not best:
        print("   no route quoted")
        return
    net, gross, (prof, got, out), route, src, gas, prio = best
    print(f"   best route {route} source {'Aave' if src else 'Morpho'}: gross ${gross:,.2f} "
          f"NET ${net:,.2f} after gas+tip (collateral {got}, base {base/1e9:.2f} gwei, "
          f"tip {prio/1e9:.2f} gwei)")
    if net < MIN_PROFIT:
        return
    if not LIVE:
        print("   DRY RUN: would send go() as a private bundle")
        return
    minp = int(prof * 0.8)
    raw = build_raw(job_hex(SELECTORS["go"], c, d, u, amt, route, src, minp), gas, base, prio)
    send_private(raw, b)


if __name__ == "__main__":
    # selectors are filled by scripts/aave_liq_eth_selectors.json (written from `cast sig`)
    sel = json.load(open(os.path.join(os.path.dirname(__file__), "aave_liq_eth_selectors.json")))
    SELECTORS.update(sel)
    RESULT_SEL = sel["Result"]
    main()
