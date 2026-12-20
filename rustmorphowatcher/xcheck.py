"""Price cross-check for arbrun trade candidates: every leg's price from three sources, side by side.

arbrun (the Rust bot) runs this in the background (never before or instead of firing) for each
OPPORTUNITY and for the closest trade it logs every 25 blocks. It sends one JSON object on stdin:

  {"block": 123, "label": "...", "legs": [{"name": "UniV3 0.05%", "pool": "0x..", "tin": "0x..",
    "tout": "0x..", "sym_in": "WETH", "sym_out": "USDC", "dec_in": 18, "dec_out": 6,
    "amount_in": "500000000000000000", "onchain_out": "770000000"}]}

and gets back one line per leg:

  xcheck #123 leg 1 WETH->USDC UniV3 0.05% 0x88e6...: on-chain 1540.12 (pool's own quote at #123) |
     DexPaprika 1539.80 (last trade 40 s ago) | Uniswap API 1540.05 (best route) USDC per WETH

Keys stay on the server: DexPaprika /root/.dexpaprika_key, Uniswap /root/.uniswap_api_key (see
scripts/price_sources.py). Read-only: no transactions.
"""
import json, os, sys

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("ALLDEX_DIR") or os.path.join(here, "..", "scripts"))
import price_sources as ps  # noqa: E402


class _V:
    def __init__(self, name, pool):
        self.name, self.pool = name, pool


def human(raw, dec):
    return int(raw) / 10 ** int(dec)


def lines(job):
    legs = job["legs"]
    dp = ps.dexpaprika_prices({(l["tin"].lower(), l["tout"].lower()): [_V(l["name"], l["pool"])] for l in legs})
    uni = ps.uniswap_many([(l["tin"], l["tout"], int(l["amount_in"])) for l in legs])
    out = []
    for i, (l, (u_out, u_why)) in enumerate(zip(legs, uni), 1):
        a_in = human(l["amount_in"], l["dec_in"])
        unit = f"{l['sym_out']} per {l['sym_in']}"
        on = f"{human(l['onchain_out'], l['dec_out']) / a_in:.6g} (pool's own quote at #{job['block']})" if int(l.get("onchain_out") or 0) > 0 else "no quote"
        pid = ps.dp_pool_id(_V(l["name"], l["pool"]))
        d = dp.get((pid, l["tin"].lower(), l["tout"].lower())) if pid else None
        dps = f"{d[0]:.6g} (last trade {d[1]:.0f} s ago, fetched {d[2]:.0f} s ago)" if d and d[1] is not None else (f"{d[0]:.6g}" if d else "no price")
        us = f"{human(u_out, l['dec_out']) / a_in:.6g} (best Uniswap route)" if u_out else f"none ({u_why})"
        out.append(f"xcheck #{job['block']} leg {i} {l['sym_in']}->{l['sym_out']} {l['name']} {l['pool']}: "
                   f"on-chain {on} | DexPaprika {dps} | Uniswap API {us} {unit}")
    if ps.DP_ERRORS:
        out.append(f"xcheck DexPaprika notes: {ps.DP_ERRORS}")
    return out


if __name__ == "__main__":
    job = json.load(sys.stdin)
    print(f"xcheck #{job['block']} {job.get('label', '')}", flush=True)
    for s in lines(job):
        print(s, flush=True)
