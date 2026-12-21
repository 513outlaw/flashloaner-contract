#!/usr/bin/env python3
"""Dedicated wstETH/WETH arb bot. Watches 3 pools, tries every ordered pool pair (both ways) at several sizes
every block, and FIRES through MultiTokenArb.go() as a private bundle when net profit >= MIN_PROFIT_USD.
It FIRES by default (no dry run). DRY=1 is the only way to turn sending off.

Pools (all on Ethereum mainnet, wstETH/WETH):
  ekubo  V3 id 0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1 (core 0x00000000000014aA86C5d3c41765bb24e11bd701, fee 0.005%)
  unisw  V3 0.05%  0xD340B57AAcDD10F96FC1CF10e15921936F41E29c
  slip   CLPool (tick spacing 1) 0x1409cac1c462045a9b8439672e21f3e0c48170ad   (if MultiTokenArb cannot swap it, its routes show "revert")
Loan: Morpho 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb (0 fee), WETH. Contract: MultiTokenArb (default below).
Numbers: profit = MultiTokenArb.quote() run by eth_call on the node at the block (the pools' own maths), minus gas and builder tip.
ETH/USD: DexPaprika (key /root/.dexpaprika_key) first, Chainlink 0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419 if that fails; the log names which.
Env: RPC_URL (required), DRY=1 (off switch), MIN_PROFIT_USD=0.5, SIZES=0.1,0.5,1,2,5 (WETH), TIP_SHARE=0.5, CONTRACT, PRIVATE_KEY, LOG
"""
import getpass, json, os, sys, time, urllib.request
from urllib.parse import urlparse

RPC = os.environ.get("RPC_URL", "")
LIVE = os.environ.get("DRY") != "1"  # fires by default; DRY=1 only to quote and log
CONTRACT = os.environ.get("CONTRACT", "0xA982d37E050d9910eB2733764eFdEC440de333Fa")
MIN_USD = float(os.environ.get("MIN_PROFIT_USD", "0.5"))
SIZES = [float(x) for x in os.environ.get("SIZES", "0.1,0.5,1,2,5").split(",")]
TIP_SHARE = float(os.environ.get("TIP_SHARE", "0.5"))
LOG = os.environ.get("LOG", "/root/wsteth_bot/wsteth.log")
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
WST = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
ZERO = "0x" + "0" * 40
EKUBO_CFG = "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
POOLS = {  # name: (dex, pool, config, native)   dex 0 = Uni V3 style, 2 = Ekubo
    "ekubo": (2, ZERO, EKUBO_CFG, True),
    "unisw": (0, "0xD340B57AAcDD10F96FC1CF10e15921936F41E29c", "0x" + "0" * 64, False),
    "slip":  (0, "0x1409cac1c462045a9b8439672e21f3e0c48170ad", "0x" + "0" * 64, False),
}
SEL_GO, SEL_QUOTE, ERR_QUOTE = "0dbcfe6e", "8340a95f", "976745c8"
CHAINLINK = "0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419"
BUILDERS = {  # eth_sendBundle endpoints
    "flashbots": "https://relay.flashbots.net", "beaver": "https://rpc.beaverbuild.org",
    "titan": "https://rpc.titanbuilder.xyz", "rsync": "https://rsync-builder.xyz",
}
PUBLIC = ("publicnode", "llamarpc", "ankr.com", "cloudflare-eth", "1rpc.io", "drpc.org", "merkle.io", "flashbots.net", "infura.io/v3/public", "blastapi")
GAS_FALLBACK = 450_000

def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + "Z " + msg
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f: f.write(line + "\n")
    except OSError: pass

def http(url, body, headers=None, timeout=10):
    h = {"Content-Type": "application/json", "User-Agent": "wsteth-bot"}; h.update(headers or {})
    return json.load(urllib.request.urlopen(urllib.request.Request(url, body, h), timeout=timeout))

def rpc(method, params): 
    o = http(RPC, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
    if "error" in o: raise RuntimeError(o["error"])
    return o["result"]

def batch(calls):
    """calls: [(method, params)] -> [(ok, result_or_error)] in order, one HTTP round trip."""
    body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    out = {o["id"]: o for o in http(RPC, body)}
    return [("error" not in out[i], out[i].get("result", out[i].get("error"))) for i in range(len(calls))]

def w(n): return hex(n % (1 << 256))[2:].rjust(64, "0")
def a(x): return x.lower().replace("0x", "").rjust(64, "0")

def step(pool, tin, tout):
    dex, addr, cfg, native = POOLS[pool]
    return w(0) + cfg[2:] + w(dex) + w(0) + w(1 if native else 0) + a(addr) + a(tin) + a(tout)  # amountIn=0: whole balance

def calldata(sel, route, wei, tail=""):
    buy, sell = route
    steps = step(buy, WETH, WST) + step(sell, WST, WETH)
    loans = w(1) + w(wei) + a(WETH)
    off_steps = (4 if tail else 2) * 32 + len(loans) // 2
    head = w((4 if tail else 2) * 32) + w(off_steps) + tail
    return "0x" + sel + head + loans + w(2) + steps

def parse_quote(hexdata):
    """Quote(address[] tokens, int256[] deltas) -> WETH delta in wei, or None."""
    d = hexdata[2:]
    if not d.startswith(ERR_QUOTE): return None
    ws = [int(d[8 + i:8 + i + 64], 16) for i in range(0, len(d) - 8, 64)]
    o1, o2 = ws[0] // 32, ws[1] // 32
    toks = ["0x" + hex(ws[o1 + 1 + i])[2:].rjust(40, "0") for i in range(ws[o1])]
    for i, t in enumerate(toks):
        if t.lower() == WETH.lower():
            v = ws[o2 + 1 + i]
            return v - (1 << 256) if v >> 255 else v
    return None

def quotes(block, routes, sizes):
    jobs = [(r, s) for r in routes for s in sizes]
    res = batch([("eth_call", [{"to": CONTRACT, "data": calldata(SEL_QUOTE, r, int(s * 1e18))}, block]) for r, s in jobs])
    out = []
    for (r, s), (ok, v) in zip(jobs, res):
        data = v.get("data") if not ok and isinstance(v, dict) else None
        out.append((r, s, parse_quote(data) if data else None))
    return out

def eth_usd():
    try:
        k = open("/root/.dexpaprika_key").read().strip() if os.path.exists("/root/.dexpaprika_key") else None
        h = {"Accept": "application/json", **({"Authorization": k} if k else {})}
        req = urllib.request.Request(f"https://api.dexpaprika.com/networks/ethereum/tokens/{WETH}", headers={"User-Agent": "wsteth-bot", **h})
        d = json.load(urllib.request.urlopen(req, timeout=8))
        def find(x):
            if isinstance(x, dict):
                if "price_usd" in x: return float(x["price_usd"])
                for v in x.values():
                    r = find(v)
                    if r: return r
        p = find(d)
        if p: return p, "DexPaprika WETH token price_usd"
    except Exception as e: pass
    try:
        r = rpc("eth_call", [{"to": CHAINLINK, "data": "0xfeaf968c"}, "latest"])
        return int(r[2 + 64:2 + 128], 16) / 1e8, f"Chainlink {CHAINLINK} latestRoundData (DexPaprika failed)"
    except Exception: pass
    pool = "0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640"  # Uniswap V3 USDC/WETH 0.05%, token0 USDC, token1 WETH
    sq = int(rpc("eth_call", [{"to": pool, "data": "0x3850c7bd"}, "latest"])[2:66], 16)
    return (1 << 192) / (sq * sq) * 1e12, f"Uniswap V3 pool {pool} slot0 (DexPaprika and Chainlink failed)"

def load_key():
    if os.environ.get("PRIVATE_KEY"): return os.environ["PRIVATE_KEY"].strip()
    if os.path.exists("/root/pr14live/.key"): return open("/root/pr14live/.key").read().strip()
    return getpass.getpass("Owner private key (hidden): ").strip()

def send_bundle(acct, raw, block):
    from eth_account.messages import encode_defunct
    from eth_utils import keccak
    sent = {}
    for tgt in (block + 1, block + 2):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendBundle", "params": [{"txs": [raw], "blockNumber": hex(tgt)}]}).encode()
        sig = acct.sign_message(encode_defunct(text="0x" + keccak(body).hex())).signature.hex()
        for name, url in BUILDERS.items():
            try:
                o = http(url, body, {"X-Flashbots-Signature": f"{acct.address}:{sig}"}, 5)
                sent[f"{name}@{tgt}"] = "ok" if "error" not in o else str(o["error"])[:60]
            except Exception as e: sent[f"{name}@{tgt}"] = type(e).__name__
    return sent

def main():
    if not RPC: sys.exit("set RPC_URL (run.sh does it from /root/.rpc)")
    host = urlparse(RPC).netloc
    if LIVE and (any(p in RPC for p in PUBLIC) or "chainstack" not in host):
        sys.exit(f"REFUSED: LIVE on non-Chainstack node ({host}). Live bots never run on public nodes.")
    if int(rpc("eth_chainId", []), 16) != 1: sys.exit("REFUSED: node is not Ethereum mainnet (chain id != 1). Use the Ethereum node file /root/.eth_rpc, not the Base one.")
    acct = None
    if LIVE:
        from eth_account import Account
        acct = Account.from_key(load_key())
        log(f"LIVE as {acct.address} contract {CONTRACT} (owner must be this address)")
    log(f"start mode={'LIVE' if LIVE else 'DRY'} node={host} sizes={SIZES} min=${MIN_USD} pools={ {k: v[1] for k, v in POOLS.items()} }")
    routes = [(b, s) for b in POOLS for s in POOLS if b != s]  # buy wstETH on b, sell on s: every ordered pair = both ways
    px, src, last, dead = 0, "", 0, {}  # dead: route -> block it was skipped at; retried every 200 blocks
    while True:
        try:
            n = int(rpc("eth_blockNumber", []), 16)
            if n == last: time.sleep(0.15); continue
            last = n; blk = hex(n)
            if not px or n % 50 == 0: px, src = eth_usd()
            base = int(rpc("eth_getBlockByNumber", [blk, False])["baseFeePerGas"], 16)
            qs = quotes(blk, [r for r in routes if n - dead.get(r, -10**9) >= 200], SIZES)
            for r, s, d in qs:
                if d is None and all(x[2] is None for x in qs if x[0] == r): dead[r] = n; log(f"route {r[0]}->{r[1]} reverts at every size, skipped 200 blocks then retried (pool not supported by contract?)")
            ok = [(d, r, s) for r, s, d in qs if d is not None]
            if not ok: log(f"block {n} no quote returned"); continue
            d, r, s = max(ok)
            for f in (0.6, 0.8, 1.25, 1.5) if d > 0 else ():   # refine size around the best
                for r2, s2, d2 in quotes(blk, [r], [s * f]):
                    if d2 is not None and d2 > d: d, s = d2, s2
            gas = GAS_FALLBACK
            if d > 0 and acct:
                try: gas = int(int(rpc("eth_estimateGas", [{"from": acct.address, "to": CONTRACT, "data": calldata(SEL_GO, r, int(s * 1e18), w(int(WETH, 16)) + w(0))}, blk]), 16) * 1.2)
                except Exception: pass
            cost = gas * base
            tip_total = max(0, int((d - cost) * TIP_SHARE))
            net_eth = (d - cost - tip_total) / 1e18
            net_usd = net_eth * px
            tag = f"block {n} {r[0]}->{r[1]} (buy wstETH {r[0]}, sell {r[1]}) size {s:.4g} WETH gross {d/1e18:.6f} WETH gas {cost/1e18:.6f} net ${net_usd:.2f} [quote: eth_call MultiTokenArb.quote @ {n}; ETH/USD ${px:.2f} {src}]"
            if net_usd < MIN_USD:
                if d > 0 or n % 20 == 0: log("skip " + tag)
                continue
            log(("FIRE " if LIVE else "WOULD FIRE (dry) ") + tag)
            if not LIVE: continue
            tip_gwei_wei = tip_total // gas
            tx = {"chainId": 1, "to": CONTRACT, "value": 0, "gas": gas, "type": 2, "nonce": int(rpc("eth_getTransactionCount", [acct.address, "pending"]), 16),
                  "maxPriorityFeePerGas": tip_gwei_wei, "maxFeePerGas": base * 2 + tip_gwei_wei,
                  "data": calldata(SEL_GO, r, int(s * 1e18), a(WETH) + w(cost + tip_total + int(MIN_USD / px * 1e18)))}  # on-chain floor = fees + the minimum net profit
            signed = acct.sign_transaction(tx)
            raw = "0x" + signed.raw_transaction.hex().removeprefix("0x")
            log(f"tx {'0x' + signed.hash.hex().removeprefix('0x')} block {n} bundle {send_bundle(acct, raw, n)}")
        except KeyboardInterrupt: raise
        except Exception as e:
            import traceback
            log(f"error {type(e).__name__}: {str(e)[:120].replace(RPC, '<rpc>')} at line {traceback.extract_tb(e.__traceback__)[-1].lineno}"); time.sleep(1)

if __name__ == "__main__": main()
