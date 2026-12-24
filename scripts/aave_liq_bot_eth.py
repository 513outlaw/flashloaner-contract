#!/usr/bin/env python3
"""Ethereum liquidation bot: Aave V3 AND Morpho Blue (pairs with src/live/AaveLiqFlashEth.sol
and src/live/MorphoShooter.sol).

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
  3. for anyone under 1.00 simulates MorphoShooter.run() (eth_call) on every Uniswap V3 pool that sells
     the collateral for the loan token -> exact profit, net of gas + tip, in USD from the Aave oracle
  4. LIVE=1: sends run(...) as a private bundle with minProfit = 80% of the simulated profit

Default is DRY RUN: prints what it would do, sends nothing.
Dry run needs only the stdlib. LIVE needs `pip install eth-account`.

Env:
  RPC_URL         Ethereum RPC. Dry runs: a FREE public node. Paid Chainstack node only with LIVE=1.
  LIQ_CONTRACT    deployed AaveLiqFlashEth address (needed for Aave quote/live)
  MORPHO_CONTRACT deployed MorphoShooter address (needed for Morpho quote/live)
  OWNER           operator wallet of MorphoShooter, used as the eth_call sender (no key needed)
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
M_BORROW_TOPIC = "0x570954540bed6b1304a87dfe815a5eda4a648f7097a16240dcd85c9b5fd42a43"
VENUES = [v.strip() for v in os.environ.get("VENUES", "aave,morpho").split(",")]
MORPHO_SHOOTER = os.environ.get("MORPHO_CONTRACT", "").lower()
MORPHO_LOOKBACK = int(os.environ.get("MORPHO_LOOKBACK", "200000"))
OWNER_ADDR = os.environ.get("OWNER", ZERO)
S_RUN, E_NOPROFIT = "00f62598", "31708d59"   # run(((address,address,address,address,uint256),address[],address,uint256),uint256), NoProfit(uint256,uint256)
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
    calls = []
    for i in ids:
        calls.append((MORPHO, "0x5c60e39a" + i[2:]))
        calls.append((_mkt[i]["params"][2], "0xa035b1fe"))
    try:
        res = multicall_multi(calls)
    except Exception as e:
        print("morpho market read err", e)
        return 0, 0, None
    state = {}
    for k, i in enumerate(ids):
        mw, pw = words(res[2 * k]), words(res[2 * k + 1])
        if len(mw) < 6 or not pw:
            continue                      # market with a broken oracle: cannot be priced, skip it
        state[i] = (mw[2], mw[3], pw[0])  # totalBorrowAssets, totalBorrowShares, oracle price (1e36 scale)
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
            usd = borrowed / 10 ** decimals(loan) * p if p else None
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


def run_data(params, borrowers, pool, minp, flash):
    loan, coll, orc, irm, lltv = params
    job = (a(loan) + a(coll) + a(orc) + a(irm) + w(lltv) + w(8 * 32) + a(pool) + w(minp)
           + w(len(borrowers)) + "".join(a(x) for x in borrowers))
    return "0x" + S_RUN + w(64) + w(flash) + job


def morpho_sim(params, borrowers, pool, flash):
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
        print(f"!! block {b} MORPHO LIQUIDATABLE {u} HF {hf:.4f} debt {borrowed / 10 ** decimals(loan):,.4f} "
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
    for fee in FEES:
        pool = uni_pool(coll, loan, fee)
        if not pool:
            continue
        have = morpho_sim(params, borrowers, pool, flash)
        if have is None:
            continue
        gross = have / 10 ** decimals(loan) * pxl
        try:
            gas = int(int(rpc("eth_estimateGas", [{"from": OWNER_ADDR, "to": MORPHO_SHOOTER,
                      "data": run_data(params, borrowers, pool, 0, flash)}]), 16) * 1.2)
        except Exception:
            gas = 600_000 + 150_000 * len(borrowers)
        prio = max(MIN_PRIO, min(MAX_PRIO, int(max(gross, 0) / ethpx * 1e18 * TIP_SHARE / gas)))
        net = gross - gas * (base + prio) / 1e18 * ethpx
        print(f"   Uni V3 fee {fee} pool {pool}: profit {have / 10 ** decimals(loan):,.4f} = ${gross:,.2f}, NET ${net:,.2f} after gas+tip")
        if best is None or net > best[0]:
            best = (net, have, pool, gas, prio)
    if not best:
        print("   no Uniswap V3 pool for this collateral/loan quoted a profit")
        return
    net, have, pool, gas, prio = best
    if net < MIN_PROFIT:
        print(f"   best NET ${net:,.2f} < MIN_PROFIT_USD ${MIN_PROFIT:,.2f}: not firing")
        return
    if not LIVE:
        print(f"   DRY RUN: would send run() via pool {pool} as a private bundle (NET ${net:,.2f})")
        return
    raw = build_raw(run_data(params, borrowers, pool, int(have * 0.8), flash), gas, base, prio, to=MORPHO_SHOOTER)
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
