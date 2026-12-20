#!/usr/bin/env python3
"""Build (and optionally eth_call-simulate) BaseLoopFlashArb.run() calldata.

DRY-RUN SAFE: this script NEVER signs or sends a transaction. It prints the
calldata for a flash-loan arb route, and with --simulate it runs a read-only
eth_call against a public RPC from the owner address to check the route would
not revert (Shortfall/BadRoute show up here without spending gas).

Contract: /root/flashloaner-contract/src/live/BaseLoopFlashArb.sol
  run(address token, uint256 amount, uint256 minProfit, Hop[] hops)
  Hop = (uint8 kind, address pool, address tokenIn, address tokenOut,
         uint24 fee, int24 tickSpacing, address hooks)
  kind 0 = V3-style pool (pool addr used), kind 1 = Uniswap V4 (fee/tickSpacing/hooks used)

Route file (JSON):
{
  "token":  "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
  "amount": "10000000000",
  "min_profit": "1000000",
  "hops": [
    {"kind":0, "pool":"0x6c561B446416E1A00E8E93E221854d6eA4171372",
     "token_in":"0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
     "token_out":"0x4200000000000000000000000000000000000006"},
    {"kind":1, "token_in":"0x4200000000000000000000000000000000000006",
     "token_out":"0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
     "fee":500, "tick_spacing":10, "hooks":"0x0000000000000000000000000000000000000000"}
  ]
}

Usage:
  python3 flash_exec.py route.json                      # print calldata only
  python3 flash_exec.py route.json --simulate \
      --contract 0x... --owner 0x... [--rpc URL]        # read-only eth_call

Sending the resulting calldata is a live transaction: that stays with Jason
(go_live.sh path), never with this script.
"""
import argparse
import json
import sys
import urllib.request

from eth_abi import encode

SELECTOR = None  # computed below

ZERO = "0x0000000000000000000000000000000000000000"
DEFAULT_RPC = "https://base-rpc.publicnode.com"
SIG = "run(address,uint256,uint256,(uint8,address,address,address,uint24,int24,address)[])"


def keccak_selector(sig: str) -> bytes:
    try:
        from Crypto.Hash import keccak  # pycryptodome

        k = keccak.new(digest_bits=256)
        k.update(sig.encode())
        return k.digest()[:4]
    except ImportError:
        pass
    try:
        from eth_hash.auto import keccak as ekeccak

        return ekeccak(sig.encode())[:4]
    except ImportError:
        sys.exit("need pycryptodome or eth-hash for keccak256")


def build_calldata(route: dict) -> str:
    hops = []
    for h in route["hops"]:
        hops.append(
            (
                int(h["kind"]),
                h.get("pool", ZERO),
                h["token_in"],
                h["token_out"],
                int(h.get("fee", 0)),
                int(h.get("tick_spacing", 0)),
                h.get("hooks", ZERO),
            )
        )
    args = encode(
        ["address", "uint256", "uint256", "(uint8,address,address,address,uint24,int24,address)[]"],
        [route["token"], int(route["amount"]), int(route.get("min_profit", 1)), hops],
    )
    return "0x" + keccak_selector(SIG).hex() + args.hex()


def eth_call(rpc: str, frm: str, to: str, data: str) -> dict:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"from": frm, "to": to, "data": data}, "latest"],
        }
    ).encode()
    req = urllib.request.Request(rpc, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("route", help="route JSON file")
    p.add_argument("--simulate", action="store_true", help="read-only eth_call against the RPC")
    p.add_argument("--contract", help="deployed BaseLoopFlashArb address (for --simulate)")
    p.add_argument("--owner", help="owner address to call from (for --simulate)")
    p.add_argument("--rpc", default=DEFAULT_RPC, help=f"public RPC (default {DEFAULT_RPC})")
    a = p.parse_args()

    route = json.load(open(a.route))
    data = build_calldata(route)
    print("calldata:", data)

    if a.simulate:
        if not (a.contract and a.owner):
            sys.exit("--simulate needs --contract and --owner")
        out = eth_call(a.rpc, a.owner, a.contract, data)
        if "error" in out:
            print("SIMULATION REVERTED:", out["error"].get("message", out["error"]))
            d = out["error"].get("data")
            if isinstance(d, str) and d.startswith("0xfe8048a4"):  # cast sig "Shortfall(uint256,uint256,uint256)"
                print("  -> Shortfall(borrowed, returned, minProfit): route loses money at this size")
            sys.exit(1)
        print("SIMULATION OK (would not revert at latest block)")


if __name__ == "__main__":
    main()
