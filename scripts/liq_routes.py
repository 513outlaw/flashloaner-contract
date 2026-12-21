#!/usr/bin/env python3
"""Find every pool that can sell a collateral token for the loan token (Ethereum), as MorphoShooterMulti steps.

Reads the real factories with eth_call (RPC_URL env, free node is fine; read-only). Covers:
  Uni V3 / Sushi V3 / Pancake V3 (every fee tier), Uni V2 / Sushi V2 pairs, direct and through WETH / USDC.
Pools on venues that need a config (Uni V4, Ekubo, Curve, Balancer, Fluid, Maverick) come from extra_pools.json:
  [{"dex":2,"pool":"0x0","config":"0x..","tokens":["0xA","0xB"],"native":false}, ...]
Output: JSON list of routes; each route is a list of Step dicts (fields as in MorphoShooterMulti.Step).
Usage: RPC_URL=... python3 scripts/liq_routes.py COLLATERAL LOANTOKEN [extra_pools.json]
"""
import json, os, sys, urllib.request

RPC = os.environ.get("RPC_URL", "https://ethereum-rpc.publicnode.com")
ZERO = "0x" + "0" * 40
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
V3 = {"univ3": "0x1f98431c8ad98523631ae4a59f267346ea31f984",
      "sushiv3": "0xbaceb8ec6b9355dfc0269c18bac9d6e2bdc29c4f",
      "pancakev3": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"}
V2 = {"univ2": ("0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f", 3000),
      "sushiv2": ("0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac", 3000)}
FEES = [100, 500, 2500, 3000, 10000]  # 2500 = Pancake 0.25%


def eth_call(to, data):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(RPC, body, {"Content-Type": "application/json"}), timeout=20))
    return r.get("result", "0x")


def word(x):
    return x.lower().replace("0x", "").rjust(64, "0")


def addr_of(res):
    return "0x" + res[-40:] if res and len(res) >= 66 else ZERO


def step(dex, pool, t_in, t_out, config=0):
    return {"amountIn": 0, "config": "0x" + format(config, "064x"), "dex": dex, "minOut": 0, "native": False,
            "pool": pool, "tokenIn": t_in, "tokenOut": t_out}


def pools_between(a, b):
    """Every V3-style and V2-style pool with both tokens, as single Steps a -> b."""
    out = []
    for name, f in V3.items():
        for fee in FEES:
            p = addr_of(eth_call(f, "0x1698ee82" + word(a) + word(b) + word(hex(fee))))
            if int(p, 16):
                out.append((name + f"@{fee}", step(0, p, a, b)))
    for name, (f, fee) in V2.items():
        p = addr_of(eth_call(f, "0xe6a43905" + word(a) + word(b)))
        if int(p, 16):
            out.append((name, step(3, p, a, b, fee)))
    return out


def extra(a, b, path):
    out = []
    if path and os.path.exists(path):
        for e in json.load(open(path)):
            t = [x.lower() for x in e["tokens"]]
            if a in t and b in t:
                s = step(e["dex"], e["pool"], a, b, int(e.get("config", "0x0"), 16))
                s["native"] = bool(e.get("native"))
                out.append(("extra:" + str(e["dex"]), s))
    return out


def routes(coll, loan, extra_path=None):
    coll, loan = coll.lower(), loan.lower()
    res = []
    for n, s in pools_between(coll, loan) + extra(coll, loan, extra_path):
        res.append({"name": n, "steps": [s]})
    for mid in (WETH, USDC):
        if mid in (coll, loan):
            continue
        first = pools_between(coll, mid) + extra(coll, mid, extra_path)
        second = pools_between(mid, loan) + extra(mid, loan, extra_path)
        for n1, s1 in first:
            for n2, s2 in second:
                res.append({"name": f"{n1} -> {n2}", "steps": [s1, s2]})
    return res


if __name__ == "__main__":
    print(json.dumps(routes(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None), indent=1))
