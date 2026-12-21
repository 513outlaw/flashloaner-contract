#!/usr/bin/env python3
"""Aave V3 Base liquidation bot (pairs with src/live/AaveLiqFlash.sol).

Each block:
  1. reads the health factor of every known Aave borrower (one Multicall3 call)
  2. for anyone below 1.00, picks the biggest collateral / debt pair that has a Uni V3 pool
  3. eth_call AaveLiqFlash.quote(...) -> exact profit after the Uniswap sale
  4. if profit >= MIN_PROFIT_USD and LIVE=1, sends go(...) with `cast send`

Default is DRY RUN: it prints what it would do and sends nothing.
No pip packages needed (plain urllib). Live mode needs Foundry's `cast`.

Env:
  RPC_URL        Base RPC (required; free node for dry runs, paid node only when LIVE=1)
  LIQ_CONTRACT   deployed AaveLiqFlash address (only needed for quote/live)
  LIVE=1         actually send txs (needs PRIVATE_KEY in env, never in a file in the repo)
  MIN_PROFIT_USD default 20
  LOOKBACK       blocks of Borrow logs to load at start (default 200000)
"""
import json, os, subprocess, sys, time, urllib.request

RPC = os.environ.get("RPC_URL") or sys.exit("set RPC_URL")
LIQ = os.environ.get("LIQ_CONTRACT", "").lower()
LIVE = os.environ.get("LIVE") == "1"
MIN_PROFIT = float(os.environ.get("MIN_PROFIT_USD", "20"))
LOOKBACK = int(os.environ.get("LOOKBACK", "200000"))

POOL = "0xa238dd80c259a72e81d7e4664a9801593f98d1c5"     # Aave V3 Base Pool
ORACLE = "0x2cc0fc26ed4563a5ce5e8bdcfe1a2878676ae156"   # Aave oracle (from PoolAddressesProvider)
MC3 = "0xca11bde05977b3631167028862be2a173976ca11"
BORROW_TOPIC = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0"

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
CBBTC = "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
CBETH = "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22"
# Uni V3 pool used to sell collateral -> debt (deepest pool per pair, Base)
UNI = {
    frozenset([WETH, CBBTC]): "0x7aea2e8a3843516afa07293a10ac8e49906dabd1",
    frozenset([WETH, USDC]): "0xd0b53d9277642d899df5c87a3966a349a798f224",
    frozenset([CBBTC, USDC]): "0xfbb6eed8e7aa03b138556eedaf5d271a5e1e43ef",
}
DEC = {WETH: 18, USDC: 6, CBBTC: 8, CBETH: 18}


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, body, {"Content-Type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=20))
    if "error" in r:
        raise RuntimeError(r["error"])
    return r["result"]


def call(to, data, block="latest"):
    return rpc("eth_call", [{"to": to, "data": data}, block])


def w(x):  # uint -> 32-byte hex word
    return format(x, "064x")


def a(addr):
    return addr.lower().replace("0x", "").rjust(64, "0")


def words(h):
    h = h[2:] if h.startswith("0x") else h
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def multicall(to, datas):
    """Multicall3.aggregate((address,bytes)[]) -> list of return hex."""
    elems = []
    for d in datas:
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
    n = W[2]
    res = []
    for k in range(n):
        start = (96 + W[3 + k]) * 2          # byte offset of element k -> hex index
        ln = int(out[start:start + 64], 16)
        res.append("0x" + out[start + 64:start + 64 + ln * 2])
    return res


def load_borrowers(head):
    return load_borrowers_range(max(0, head - LOOKBACK), head)


def load_borrowers_range(start, head):
    users = set()
    step = 5000
    for b in range(start, head, step):
        try:
            logs = rpc("eth_getLogs", [{"address": POOL, "topics": [BORROW_TOPIC],
                                        "fromBlock": hex(b), "toBlock": hex(min(head, b + step - 1))}])
        except Exception as e:
            print("logs err", b, e)
            continue
        for lg in logs:
            users.add("0x" + lg["topics"][2][-40:])
    return users


RESERVES = []


def reserves():
    global RESERVES
    if not RESERVES:
        W = words(call(POOL, "0xd1946dbc"))
        RESERVES = ["0x" + format(x, "040x") for x in W[2:2 + W[1]]]
    return RESERVES


def price(asset):
    return int(call(ORACLE, "0xb3596f07" + a(asset)), 16) / 1e8


def plan(user, total_debt_usd):
    """Pick collateral/debt pair that has a Uni pool. Returns (coll, debt, amount) or None."""
    cfg = int(call(POOL, "0x4417a583" + a(user)), 16)
    rs = reserves()
    colls = [rs[i] for i in range(len(rs)) if cfg >> (2 * i + 1) & 1]
    debts = [rs[i] for i in range(len(rs)) if cfg >> (2 * i) & 1]
    for d in debts:
        for c in colls:
            if c != d and frozenset([c, d]) in UNI and d in DEC:
                # 50% close factor on total debt, capped by contract via Aave itself
                usd = total_debt_usd * 0.5
                amt = int(usd / price(d) * 10 ** DEC[d])
                return c, d, amt
    return None


def job_data(sel, c, d, user, amt, minp):
    pool = UNI[frozenset([c, d])]
    return "0x" + sel + a(c) + a(d) + a(user) + w(amt) + a(pool) + w(minp) + w(0)


def quote(c, d, user, amt):
    try:
        call(LIQ, job_data("f6cf60e2", c, d, user, amt, 0))
    except RuntimeError as e:
        err = e.args[0]
        data = err.get("data", "") if isinstance(err, dict) else ""
        if data.startswith("0x88ab1001"):
            W = words(data[10:])
            p = W[0] - (1 << 256) if W[0] >= 1 << 255 else W[0]
            return p
        print("   quote revert", data[:10] or err)
    return None


def main():
    head = int(rpc("eth_blockNumber", []), 16)
    users = sorted(load_borrowers(head))
    print(f"{len(users)} Aave borrowers loaded (last {LOOKBACK} blocks). LIVE={LIVE}")
    last = 0
    while True:
        b = int(rpc("eth_blockNumber", []), 16)
        if b == last:
            time.sleep(0.5)
            continue
        last = b
        if b - head >= 300:  # pick up new borrowers every ~10 min
            try:
                new = load_borrowers_range(head, b)
                users = sorted(set(users) | new)
                head = b
            except Exception as e:
                print("refresh err", e)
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
                hf = W[5] / 1e18
                if hf >= 1.0:
                    continue
                debt_usd = W[1] / 1e8
                p = plan(u, debt_usd)
                print(f"block {b} LIQUIDATABLE {u} HF {hf:.4f} debt ${debt_usd:,.0f} plan {p}")
                if not p or not LIQ:
                    continue
                c, d, amt = p
                prof = quote(c, d, u, amt)
                if prof is None:
                    continue
                prof_usd = prof / 10 ** DEC[d] * price(d)
                print(f"   quote profit ${prof_usd:,.2f}")
                if prof_usd < MIN_PROFIT:
                    continue
                if not LIVE:
                    print("   DRY RUN: would send go()")
                    continue
                minp = int(prof * 0.8)
                cmd = ["cast", "send", LIQ, "--rpc-url", RPC, "--private-key", os.environ["PRIVATE_KEY"],
                       "go((address,address,address,uint256,address,uint256,bool))",
                       f"({c},{d},{u},{amt},{UNI[frozenset([c, d])]},{minp},false)"]
                r = subprocess.run(cmd, capture_output=True, text=True)
                print("   SENT", r.stdout.strip()[-200:], r.stderr.strip()[-200:])


if __name__ == "__main__":
    main()
