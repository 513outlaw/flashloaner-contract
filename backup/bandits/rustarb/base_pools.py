"""Find every live pool for the Base pairs and write them in the Rust bot's pools.json format.

Exchanges: Uniswap V3 / V2 / V4 (no-hook pools), Aerodrome Slipstream (concentrated), PancakeSwap V3 / V2,
SushiSwap V3 / V2. A pool is kept only if it holds real money (MIN_HOLD per token below), so the bot does
not spend requests quoting dust. Reads only; uses Base's public RPC unless BASE_RPC is set.

    python3 base_pools.py            # writes base_pools.json
"""
import json, os, urllib.request
from eth_abi import encode
from eth_utils import keccak

RPC = os.environ.get("BASE_RPC", "https://mainnet.base.org")
OUT = os.environ.get("OUT", "base_pools.json")
ZERO = "0x" + "0" * 40
T = {
    "WETH": "0x4200000000000000000000000000000000000006",
    "USDC": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    "cbBTC": "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",
    "USDbC": "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca",
    "cbETH": "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",
    "wstETH": "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452",
    "weETH": "0x04c0599ae5a44757c0af6f9ec3b93da8976c150a",
    "AERO": "0x940181a94a35a4569e4529a3cdfb74e38fd98631",
    "USDT": "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2",
    "EURC": "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42",
}
DEC = {"WETH": 18, "USDC": 6, "cbBTC": 8, "USDbC": 6, "cbETH": 18, "wstETH": 18, "weETH": 18, "AERO": 18, "USDT": 6, "EURC": 6}
# smallest balance (whole tokens) that makes a pool worth quoting, either side
MIN_HOLD = {"WETH": 2, "USDC": 5000, "cbBTC": 0.05, "USDbC": 5000, "cbETH": 2, "wstETH": 2, "weETH": 2, "AERO": 5000, "USDT": 5000, "EURC": 5000}
PAIRS = [("WETH", "USDC"), ("WETH", "cbBTC"), ("cbBTC", "USDC"), ("WETH", "USDbC"), ("USDC", "USDbC"), ("WETH", "cbETH"),
         ("WETH", "wstETH"), ("WETH", "weETH"), ("WETH", "AERO"), ("USDC", "AERO"), ("USDC", "USDT"), ("WETH", "USDT"), ("USDC", "EURC")]
V3 = [("Uniswap V3", "0x33128a8fc17869897dce68ed026d694621f6fdfd", (100, 500, 3000, 10000)),
      ("PancakeSwap V3", "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865", (100, 500, 2500, 10000)),
      ("SushiSwap V3", "0xc35dadb65012ec5796536bd9864ed8773abc74c4", (100, 500, 3000, 10000))]
SLIPSTREAM = "0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a"
SLIP_TS = (1, 50, 100, 200, 2000)
V2 = [("Uniswap V2", "0x8909dc15e40173ff4699343b6eb8132c65e18ec6", 3000),
      ("SushiSwap V2", "0x71524b4f93c58fcbf659783284e38825f0622859", 3000),
      ("PancakeSwap V2", "0x02a84c1b3bbd7401a5f7fa98a384ebc70bb5749e", 2500)]
V4_STATEVIEW = "0xa3c0c9b65bad0b08107aa264b0f3db444b867a71"
V4_KEYS = [(100, 1), (500, 10), (3000, 60), (10000, 200), (50, 1), (5, 1), (10, 1)]


def sel(sig): return keccak(text=sig).hex()[:8]
def a32(a): return a[2:].lower().rjust(64, "0")
def u32(n): return hex(n & (2 ** 256 - 1))[2:].rjust(64, "0")


def batch(calls, size=40):
    out = []
    for i in range(0, len(calls), size):
        part = calls[i:i + size]
        body = json.dumps([{"jsonrpc": "2.0", "id": j, "method": "eth_call", "params": [{"to": to, "data": d}, "latest"]}
                           for j, (to, d) in enumerate(part)]).encode()
        req = urllib.request.Request(RPC, body, {"content-type": "application/json", "user-agent": "base_pools"})
        rs = sorted(json.load(urllib.request.urlopen(req, timeout=60)), key=lambda r: r["id"])
        out += [r.get("result") for r in rs]
    return out


def addr_of(x): return "0x" + x[-40:] if x and len(x) >= 66 and int(x, 16) else None


def main():
    found = []  # (a, b, name, dex, pool, config, native)
    for sa, sb in PAIRS:
        a, b = T[sa], T[sb]
        calls, meta = [], []
        for name, f, fees in V3:
            for fee in fees:
                calls.append((f, "0x" + sel("getPool(address,address,uint24)") + a32(a) + a32(b) + u32(fee)))
                meta.append((f"{name} {fee / 10000:g}%", 0, 0))
        for ts in SLIP_TS:
            calls.append((SLIPSTREAM, "0x" + sel("getPool(address,address,int24)") + a32(a) + a32(b) + u32(ts)))
            meta.append((f"Aerodrome Slipstream ts{ts}", 0, 0))
        for name, f, fee in V2:
            calls.append((f, "0x" + sel("getPair(address,address)") + a32(a) + a32(b)))
            meta.append((name, 3, fee))
        pools = [(addr_of(r), m) for r, m in zip(batch(calls), meta) if addr_of(r)]
        # what each pool holds of a and b
        bal = batch([(t, "0x" + sel("balanceOf(address)") + a32(p)) for p, _ in pools for t in (a, b)])
        for i, (p, (name, dex, fee)) in enumerate(pools):
            ha = int(bal[2 * i] or "0x0", 16) / 10 ** DEC[sa]
            hb = int(bal[2 * i + 1] or "0x0", 16) / 10 ** DEC[sb]
            if ha >= MIN_HOLD[sa] or hb >= MIN_HOLD[sb]:
                found.append((a, b, f"{name} ({sa}/{sb})", dex, p, u32(fee if dex == 3 else 0), False))
        # Uniswap V4, no hooks; native ETH pools too when one side is WETH
        sides = [(a, b, False)] + ([(ZERO, b if a == T["WETH"] else a, True)] if T["WETH"] in (a, b) else [])
        v4 = []
        for c0, c1, native in sides:
            c0, c1 = sorted([c0, c1])
            for fee, ts in V4_KEYS:
                pid = keccak(encode(["address", "address", "uint24", "int24", "address"], [c0, c1, fee, ts, ZERO])).hex()
                v4.append((pid, fee, ts, native))
        liq = batch([(V4_STATEVIEW, "0x" + sel("getLiquidity(bytes32)") + pid) for pid, *_ in v4])
        for (pid, fee, ts, native), r in zip(v4, liq):
            if r and int(r, 16) > 10 ** 15:
                found.append((a, b, f"Uniswap V4 {fee / 10000:g}% ts{ts}{' ETH' if native else ''} ({sa}/{sb})", 1, ZERO,
                               u32(fee | (ts << 24)), native))
        print(f"{sa}/{sb}: {sum(1 for f in found if f[0] == a and f[1] == b)} pools")
    out = [{"a": a, "b": b, "name": n, "dex": d, "pool": p, "config": "0x" + c, "native": nat} for a, b, n, d, p, c, nat in found]
    json.dump(out, open(OUT, "w"), indent=1)
    print(f"{len(out)} pools -> {OUT}")


if __name__ == "__main__":
    main()
