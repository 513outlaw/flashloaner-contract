#!/usr/bin/env python3
"""Back-run PropAMM price updates (GoliathAMM and others), the way bot 0x5d6ed81032fe3df95109b8c782ec9c30ce4dcae7 does.

How these pools work: a PropAMM (e.g. GoliathAMM 0x4367985a63063fc970b009c6e599e9225181f551) only trades in a
block where its market maker posted a fresh price. The maker's update tx (Goliath: from
0x48165e588ec68e724315d3e0fe7b0f3b9b6c7a6d to 0x3bfd45d8b30948beea1610f8338a4076c88cba62, which writes the
oracle 0x5f16633c2a621e22ca7eb3e77458fa748b14fab4) lands, and the next txs in that block are the back-runners.
Seen on-chain: block 26,668,848, update at tx index 14, first back-run at index 15.

What this does, for every update tx seen in the mempool:
  1. Simulates [update tx, our quote()] with eth_simulateV1 for every PropAMM pair x every Uniswap / Sushi /
     Pancake V3 pool of that pair x both directions (start with token A and with token B) x every size.
     Route: Morpho flash loan -> pool X -> pool Y -> repay, via MultiTokenArb (PropAMM = dex 8).
  2. Prices the result in dollars after gas (gas from the simulation x base fee) and logs the best ones,
     with full pool addresses and the source of every price.
  3. LIVE only (AUTO_EXECUTE=true + PRIVATE_KEY): if the best clears MIN_PROFIT_PCT / MIN_PROFIT_USD after gas
     and builder tip, sends the bundle [their update tx, our go()] to the builders. Their tx always goes first.
On every new block it also checks whether a PropAMM pair went live without us seeing the update in the
mempool, and counts it. If updates never show in the public mempool, this can't win, and the log says so.

MultiTokenArb with dex 8 is NOT deployed yet. Dry run works anyway: it loads the new code
(scripts/mta_propamm_runtime.hex, owner 0x6c24ca800ACB9A761887d2e6a17f261231793a2F) over MTA_CONTRACT inside the
simulation only. Live refuses until MTA_CONTRACT is a real deployment that has DEX_PROP_AMM().

Run (dry run, free node with websocket + eth_simulateV1):
  export RPC_URL=https://...  WS_URL=wss://...
  python3 scripts/goliath_backrun.py
Env: MTA_CONTRACT (default 0x0e5660DCB9edc930b6fCF3F46e7c2c48541766E9), PROPAMMS (comma list), UPDATERS
(comma list of from>to), SIZES_USD (default 50,100,250,500,1000,2000,5000), MIN_PROFIT_PCT (0.3),
MIN_PROFIT_USD (0), TIP_SHARE (0.5), BUILDER_URLS, LOG_FILE (goliath_backrun.log), VERBOSE=1.
Live: AUTO_EXECUTE=true PRIVATE_KEY=0x... (env only; must be MultiTokenArb's owner). Refuses public RPCs.
"""
import json, os, sys, threading, time, urllib.request
from datetime import datetime, timezone

from eth_abi import decode, encode
from eth_utils import keccak

try:
    from websocket import create_connection
except ImportError:
    sys.exit("pip install websocket-client eth-abi eth-account")

RPC_URL = os.environ.get("RPC_URL") or sys.exit("set RPC_URL")
WS_URL = os.environ.get("WS_URL") or sys.exit("set WS_URL (websocket of the same node)")
MTA = (os.environ.get("MTA_CONTRACT") or "0x0e5660DCB9edc930b6fCF3F46e7c2c48541766E9").lower()
OWNER = (os.environ.get("OWNER") or "0x6c24ca800ACB9A761887d2e6a17f261231793a2F").lower()
PROPAMMS = [a.strip().lower() for a in (os.environ.get("PROPAMMS") or "0x4367985a63063fc970b009c6e599e9225181f551").split(",") if a.strip()]
UPDATERS = [tuple(p.strip().lower().split(">")) for p in (os.environ.get("UPDATERS") or
            "0x48165e588ec68e724315d3e0fe7b0f3b9b6c7a6d>0x3bfd45d8b30948beea1610f8338a4076c88cba62").split(",") if p.strip()]
SIZES_USD = [float(x) for x in (os.environ.get("SIZES_USD") or "50,100,250,500,1000,2000,5000").split(",")]
MIN_PROFIT_PCT = float(os.environ.get("MIN_PROFIT_PCT") or 0.3)
MIN_PROFIT_USD = float(os.environ.get("MIN_PROFIT_USD") or 0)
TIP_SHARE = float(os.environ.get("TIP_SHARE") or 0.5)
AUTO = (os.environ.get("AUTO_EXECUTE") or "").lower() == "true"
VERBOSE = os.environ.get("VERBOSE") == "1"
LOG_FILE = os.environ.get("LOG_FILE") or "goliath_backrun.log"
BUILDERS = [u.strip() for u in (os.environ.get("BUILDER_URLS") or
            "https://relay.flashbots.net,https://rpc.beaverbuild.org,https://rpc.titanbuilder.xyz,https://rsync-builder.xyz").split(",") if u.strip()]
PUBLIC_HINTS = ("publicnode", "llamarpc", "ankr", "cloudflare-eth", "1rpc", "drpc", "blastapi", "merkle", "eth.rpc")

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
WBTC = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
USDC_WETH_005 = "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640"  # Uni V3 USDC/WETH 0.05%, $ price source
WBTC_WETH_005 = "0x4585fe77225b41b697c938b018e2ac67ac5a20c0"  # Uni V3 WBTC/WETH 0.05%, BTC price source
V3_FACTORIES = [("UniV3", "0x1f98431c8ad98523631ae4a59f267346ea31f984", [100, 500, 3000, 10000]),
                ("SushiV3", "0xbaceb8ec6b9355dfc0269c18bac9d6e2bdc29c4f", [100, 500, 3000, 10000]),
                ("PancakeV3", "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865", [100, 500, 2500, 10000])]
DEX_V3, DEX_PROP = 0, 8
LOAN_T = "(uint256,address)[]"
STEP_T = "(uint256,bytes32,uint8,uint256,bool,address,address,address)[]"
SEL_QUOTE = keccak(text=f"quote({LOAN_T},{STEP_T})")[:4]
SEL_GO = keccak(text=f"go({LOAN_T},{STEP_T},address,uint256)")[:4]
SEL_QERR = keccak(text="Quote(address[],int256[])")[:4].hex()


def sel(sig):
    return "0x" + keccak(text=sig)[:4].hex()


def log(msg):
    line = f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def rpc(method, params):
    return batch([(method, params)])[0]


def batch(calls):
    body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    req = urllib.request.Request(RPC_URL, body, {"Content-Type": "application/json", "User-Agent": "goliath-backrun"})
    out = json.loads(urllib.request.urlopen(req, timeout=10).read())
    out = out if isinstance(out, list) else [out]
    by = {r.get("id"): r for r in out}
    return [by.get(i, {}) for i in range(len(calls))]


def call(to, data, tag="latest"):
    r = rpc("eth_call", [{"to": to, "data": data}, tag])
    return r.get("result")


def word(h, i=0):
    return int(h[2 + 64 * i: 2 + 64 * (i + 1)], 16)


def addr_word(h, i=0):
    return "0x" + h[2 + 64 * i + 24: 2 + 64 * (i + 1)]


# ------------------------------------------------------------------ startup: pairs, pools, decimals
def prop_pairs(p):
    h = call(p, sel("getPairs()"))
    n = word(h, 1)
    return [(addr_word(h, 2 + 2 * k), addr_word(h, 3 + 2 * k)) for k in range(n)]


def decimals(t):
    return word(call(t, sel("decimals()")))


def v3_pools(a, b):
    out = []
    for name, fac, fees in V3_FACTORIES:
        for fee in fees:
            h = call(fac, sel("getPool(address,address,uint24)") + encode(["address", "address", "uint24"], [a, b, fee]).hex())
            pool = addr_word(h) if h else "0x" + "0" * 40
            if int(pool, 16) == 0:
                continue
            liq = call(pool, sel("liquidity()"))
            if liq and int(liq, 16) > 0:
                out.append((f"{name} {fee / 10000:g}%", pool))
    return out


def sqrt_price(pool):
    return word(call(pool, sel("slot0()")))


def eth_prices():
    """ETH value of 1 smallest unit of each token, from on-chain slot0 of two Uni V3 pools."""
    s = sqrt_price(USDC_WETH_005)  # token0 USDC, token1 WETH: price = WETH-wei per USDC-unit
    usdc = (s / 2 ** 96) ** 2
    s2 = sqrt_price(WBTC_WETH_005)  # token0 WBTC, token1 WETH
    wbtc = (s2 / 2 ** 96) ** 2
    usd_per_eth = 1e18 / usdc / 1e6
    return {WETH: 1e-18, USDC: usdc / 1e18, "0xdac17f958d2ee523a2206206994597c13d831ec7": usdc / 1e18, WBTC: wbtc / 1e18}, usd_per_eth


# ------------------------------------------------------------------ jobs
def step(dex, pool, tin, tout, amount_in=0):
    return (amount_in, b"\x00" * 32, dex, 0, False, pool, tin, tout)


def jobs_for(pairs, px):
    """Every pair x every V3 pool x both loan tokens x both orders x every size."""
    jobs = []
    for prop, a, b, pools in pairs:
        for loan, other in ((a, b), (b, a)):
            unit = px.get(loan)
            if not unit:
                continue
            for vname, vpool in pools:
                for prop_first in (False, True):
                    legs = ([("PropAMM", prop, DEX_PROP, loan, other), (vname, vpool, DEX_V3, other, loan)] if prop_first else
                            [(vname, vpool, DEX_V3, loan, other), ("PropAMM", prop, DEX_PROP, other, loan)])
                    for usd in SIZES_USD:
                        amt = int(usd / USD_PER_ETH[0] / unit)
                        if amt <= 0:
                            continue
                        loans = [(amt, loan)]
                        steps = [step(d, p, ti, to) for (_, p, d, ti, to) in legs]
                        data = "0x" + (SEL_QUOTE + encode([LOAN_T, STEP_T], [loans, steps])).hex()
                        jobs.append({"loan": loan, "amt": amt, "usd": usd, "legs": legs, "loans": loans, "steps": steps, "data": data})
    return jobs


def decode_quote(d, loan):
    if not d or not d.startswith("0x" + SEL_QERR):
        return None
    toks, deltas = decode(["address[]", "int256[]"], bytes.fromhex(d[10:]))
    for t, v in zip(toks, deltas):
        if t.lower() == loan:
            return v
    return None


# ------------------------------------------------------------------ simulate + send
def tx_as_call(tx):
    c = {"from": tx["from"], "to": tx["to"], "input": tx.get("input") or tx.get("data"), "value": tx.get("value", "0x0"), "gas": tx.get("gas")}
    if tx.get("maxFeePerGas"):
        c["maxFeePerGas"] = tx["maxFeePerGas"]
        c["maxPriorityFeePerGas"] = tx.get("maxPriorityFeePerGas", "0x0")
    elif tx.get("gasPrice"):
        c["gasPrice"] = tx["gasPrice"]
    return c


def simulate(update_tx, jobs, override, chunk=300):
    out = []
    for i in range(0, len(jobs), chunk):
        part = jobs[i:i + chunk]
        bsc = {"calls": [tx_as_call(update_tx)] + [{"from": OWNER, "to": MTA, "input": j["data"], "gas": hex(3_000_000)} for j in part]}
        if override:
            bsc["stateOverrides"] = {MTA: {"code": override}}
        r = rpc("eth_simulateV1", [{"blockStateCalls": [bsc], "validation": False}, "latest"])
        try:
            res = r["result"][0]["calls"]
        except (KeyError, IndexError, TypeError):
            log(f"eth_simulateV1 failed: {str(r.get('error'))[:200]}")
            return None
        if res[0].get("status") != "0x1":
            log("update tx fails in simulation; skipped")
            return None
        for c in res[1:]:
            d = c.get("returnData")
            if (not d or d == "0x") and isinstance(c.get("error"), dict):
                d = c["error"].get("data")
            out.append((d, int(c.get("gasUsed", "0x0"), 16)))
    return out


def send_bundle(txs, block):
    from eth_account import Account
    from eth_account.messages import encode_defunct
    auth = AUTH[0]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendBundle", "params": [{"txs": txs, "blockNumber": hex(block)}]})
    sig = auth.sign_message(encode_defunct(text="0x" + keccak(text=body).hex())).signature.hex()
    sig = sig if sig.startswith("0x") else "0x" + sig
    res = {}

    def one(u):
        req = urllib.request.Request(u, body.encode(), {"Content-Type": "application/json", "X-Flashbots-Signature": f"{auth.address}:{sig}"})
        try:
            res[u] = urllib.request.urlopen(req, timeout=3).read().decode()[:160]
        except Exception as e:  # noqa: BLE001
            res[u] = f"error {e}"
    th = [threading.Thread(target=one, args=(u,)) for u in BUILDERS]
    [t.start() for t in th]
    [t.join() for t in th]
    return res


USD_PER_ETH = [0.0]
AUTH = [None]
STATS = {"updates_seen": 0, "blocks_live": 0, "live_unseen": 0, "best_usd": None}
SEEN_BLOCK = {}


def handle_update(tx, pairs, override, head):
    t0 = time.time()
    STATS["updates_seen"] += 1
    px, usd = eth_prices()
    USD_PER_ETH[0] = usd
    jobs = jobs_for(pairs, px)
    res = simulate(tx, jobs, override)
    if res is None:
        return
    base = head["base"]
    rows = []
    for j, (d, gas) in zip(jobs, res):
        delta = decode_quote(d, j["loan"])
        if delta is None:
            continue
        gross_eth = delta * px[j["loan"]]
        gas_eth = gas * base / 1e18
        net_eth = gross_eth - gas_eth
        rows.append((net_eth * usd, gross_eth * usd, gas_eth * usd, j, gas))
    rows.sort(key=lambda r: -r[0])
    log(f"update {tx['hash']} (pending for block {head['bn'] + 1}): {len(jobs)} routes, {len(rows)} quoted, {time.time() - t0:.2f}s. "
        f"Prices: on-chain slot0 of {USDC_WETH_005} (${usd:,.2f}/ETH) and {WBTC_WETH_005}; gas = simulated gas x base fee {base / 1e9:.3f} gwei")
    for net, gross, gasu, j, _ in rows[: (10 if VERBOSE else 3)]:
        path = " -> ".join(f"{n} {p}" for (n, p, _, _, _) in j["legs"])
        log(f"  ${j['usd']:,.0f} loan: {path}: gross ${gross:+.3f}, gas ${gasu:.3f}, net ${net:+.3f}")
    if rows:
        best = rows[0]
        STATS["best_usd"] = best[0] if STATS["best_usd"] is None else max(STATS["best_usd"], best[0])
        ok = best[0] > MIN_PROFIT_USD and best[0] >= MIN_PROFIT_PCT / 100 * best[3]["usd"]
        if ok and not AUTO:
            log(f"  OPPORTUNITY (dry run, nothing sent): net ${best[0]:+.3f} on ${best[3]['usd']:,.0f}")
        elif ok and AUTO:
            fire(tx, best, head)


def fire(tx, best, head):
    from eth_account import Account
    net_usd, _, _, j, gas = best
    key = Account.from_key(os.environ["PRIVATE_KEY"])
    raw_update = rpc("eth_getRawTransactionByHash", [tx["hash"]]).get("result")
    if not raw_update:
        log("  can't get their raw tx; not sending")
        return
    tip_wei = int(net_usd / USD_PER_ETH[0] * TIP_SHARE * 1e18 / max(gas, 1))
    min_profit = max(1, int(j["amt"] * MIN_PROFIT_PCT / 100))
    data = "0x" + (SEL_GO + encode([LOAN_T, STEP_T, "address", "uint256"], [j["loans"], j["steps"], j["loan"], min_profit])).hex()
    nonce = int(rpc("eth_getTransactionCount", [key.address, "pending"])["result"], 16)
    t = {"chainId": 1, "nonce": nonce, "to": __import__("eth_utils").to_checksum_address(MTA), "data": data, "value": 0, "gas": int(gas * 1.3) + 50_000,
         "maxPriorityFeePerGas": tip_wei, "maxFeePerGas": head["base"] * 2 + tip_wei, "type": 2}
    raw = key.sign_transaction(t).raw_transaction.hex()
    raw = raw if raw.startswith("0x") else "0x" + raw
    r = send_bundle([raw_update, raw], head["bn"] + 1)
    log(f"  SENT bundle [their update, our go()] for block {head['bn'] + 1}, tip {tip_wei / 1e9:.3f} gwei: {r}")


BLIND = os.environ.get("BLIND") == "1"
BLIND_SIZES = [float(x) for x in (os.environ.get("BLIND_SIZES_USD") or "250,1000,5000").split(",")]
BLIND_TIP_GWEI = float(os.environ.get("BLIND_TIP_GWEI") or 0.02)
BLIND_GAS = int(os.environ.get("BLIND_GAS") or 320_000)
BLIND_STATS = {"blocks": 0, "bundles": 0}


def blind_fire(head, pairs):
    """Blind mode: the maker's price update is private, so we can't see it coming. Every block, send our go()
    alone as a private bundle for the next block, for each pair, both loan tokens, both orders, a few sizes.
    minProfit = $MIN_PROFIT_USD + the gas it would pay, so go() reverts unless it really pays; builders drop
    bundles that revert, so a miss costs $0. Only one can land (they share a nonce)."""
    from eth_account import Account
    key = Account.from_key(os.environ["PRIVATE_KEY"])
    px, usd = eth_prices()
    USD_PER_ETH[0] = usd
    base = head["base"]
    tip = int(BLIND_TIP_GWEI * 1e9)
    gas_eth = BLIND_GAS * (base * 1.2 + tip) / 1e18
    nonce = int(rpc("eth_getTransactionCount", [key.address, "latest"])["result"], 16)
    raws = []
    for prop, a, b, pools in pairs:
        v3 = next(((n, q) for n, q in pools if "0.05%" in n), pools[0] if pools else None)
        if not v3:
            continue
        for loan, other in ((a, b), (b, a)):
            unit = px.get(loan)
            if not unit:
                continue
            for prop_first in (False, True):
                legs = ([("PropAMM", prop, DEX_PROP, loan, other), (v3[0], v3[1], DEX_V3, other, loan)] if prop_first else
                        [(v3[0], v3[1], DEX_V3, loan, other), ("PropAMM", prop, DEX_PROP, other, loan)])
                for size in BLIND_SIZES:
                    amt = int(size / usd / unit)
                    if amt <= 0:
                        continue
                    min_profit = max(1, int((MIN_PROFIT_USD / usd + gas_eth) / unit))
                    steps = [step(d, p, ti, to) for (_, p, d, ti, to) in legs]
                    data = "0x" + (SEL_GO + encode([LOAN_T, STEP_T, "address", "uint256"], [[(amt, loan)], steps, loan, min_profit])).hex()
                    t = {"chainId": 1, "nonce": nonce, "to": __import__("eth_utils").to_checksum_address(MTA), "data": data, "value": 0, "gas": BLIND_GAS,
                         "maxPriorityFeePerGas": tip, "maxFeePerGas": base * 2 + tip, "type": 2}
                    r = key.sign_transaction(t).raw_transaction.hex()
                    raws.append(r if r.startswith("0x") else "0x" + r)
    for r in raws:
        threading.Thread(target=send_bundle, args=([r], head["bn"] + 1), daemon=True).start()
    BLIND_STATS["blocks"] += 1
    BLIND_STATS["bundles"] += len(raws)
    if head["bn"] % 25 == 0:
        log(f"blind: {BLIND_STATS['bundles']} bundles over {BLIND_STATS['blocks']} blocks (each needs ${MIN_PROFIT_USD} + gas "
            f"${gas_eth * usd:.3f} or it reverts and is dropped, $0); wallet nonce {nonce}")


def check_block(bn, pairs):
    """Did any PropAMM pair go live this block? If we never saw its update pending, it was private."""
    calls = [("eth_call", [{"to": p, "data": sel("isActive(address,address)") + encode(["address", "address"], [a, b]).hex()}, hex(bn)])
             for p, a, b, _ in pairs]
    live = [r.get("result") and int(r["result"], 16) == 1 for r in batch(calls)]
    if any(live):
        STATS["blocks_live"] += 1
        if not SEEN_BLOCK.pop(bn, False):
            STATS["live_unseen"] += 1
            log(f"block {bn}: PropAMM went live but its update was NOT seen in our mempool (private or missed)")
    if bn % 50 == 0:
        log(f"stats: updates seen {STATS['updates_seen']}, blocks live {STATS['blocks_live']}, live but unseen {STATS['live_unseen']}, best net ${STATS['best_usd']}")


def main():
    if AUTO:
        if any(h in RPC_URL for h in PUBLIC_HINTS):
            sys.exit("LIVE refuses a public RPC. Use your own node.")
        if not os.environ.get("PRIVATE_KEY"):
            sys.exit("LIVE needs PRIVATE_KEY in the environment")
    has8 = call(MTA, sel("DEX_PROP_AMM()"))
    override = None
    if not has8 or has8 == "0x":
        if AUTO:
            sys.exit(f"{MTA} has no PropAMM leg (dex 8). Deploy the new MultiTokenArb first.")
        override = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mta_propamm_runtime.hex")).read().strip()
        log(f"dry run: {MTA} has no dex 8; simulating with the new code loaded over it")
    from eth_account import Account
    AUTH[0] = Account.from_key(os.environ["FLASHBOTS_AUTH_KEY"]) if os.environ.get("FLASHBOTS_AUTH_KEY") else Account.create()
    px, usd = eth_prices()
    USD_PER_ETH[0] = usd
    pairs = []
    for p in PROPAMMS:
        for a, b in prop_pairs(p):
            pools = v3_pools(a, b)
            pairs.append((p, a, b, pools))
            log(f"PropAMM {p} pair {a}/{b}: {len(pools)} V3 pools: " + ", ".join(f"{n} {q}" for n, q in pools))
    njobs = len(jobs_for(pairs, px))
    log(f"{'LIVE' if AUTO else 'DRY RUN'}: {len(pairs)} pairs, {njobs} routes per update (both ways, sizes {SIZES_USD}), "
        f"min {MIN_PROFIT_PCT}% and ${MIN_PROFIT_USD}, ETH ${usd:,.2f} (slot0 {USDC_WETH_005})")
    want = {(f, t) for f, t in UPDATERS}
    # any sender to these contracts counts as a price update (the maker uses several sender wallets)
    targets = {t for _, t in UPDATERS} | {x.strip().lower() for x in (os.environ.get("UPDATE_TARGETS") or
               "0x3bfd45d8b30948beea1610f8338a4076c88cba62,0xda7afeed021eafc1c1af9c362de477dad0396b81").split(",") if x.strip()}
    ws = create_connection(WS_URL, timeout=30)
    ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
    ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["newPendingTransactions", True]}))
    subs, head = {}, {"bn": int(rpc("eth_blockNumber", [])["result"], 16), "base": int(rpc("eth_gasPrice", [])["result"], 16)}
    while True:
        m = json.loads(ws.recv())
        if "id" in m:
            if m.get("error"):
                log(f"subscribe {m['id']} failed: {m['error']}")
            else:
                subs[m["result"]] = m["id"]
            continue
        prm = m.get("params") or {}
        kind, res = subs.get(prm.get("subscription")), prm.get("result")
        if kind == 1:
            head = {"bn": int(res["number"], 16), "base": int(res.get("baseFeePerGas", "0x0"), 16)}
            threading.Thread(target=check_block, args=(head["bn"], pairs), daemon=True).start()
            if BLIND and AUTO:
                threading.Thread(target=blind_fire, args=(dict(head), pairs), daemon=True).start()
        elif kind == 2:
            tx = res if isinstance(res, dict) else rpc("eth_getTransactionByHash", [res]).get("result")
            if not tx or not tx.get("to"):
                continue
            if (tx["from"].lower(), tx["to"].lower()) in want or tx["to"].lower() in targets:
                SEEN_BLOCK[head["bn"] + 1] = True
                threading.Thread(target=handle_update, args=(tx, pairs, override, dict(head)), daemon=True).start()


if __name__ == "__main__":
    main()
