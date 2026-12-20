#!/usr/bin/env python3
"""bandits_mcp: read-only MCP server for Jason's bots on the bandits server.

Lets any Claude Code session on bandits check the bots without SSH gymnastics:
  bandits_bot_status      which bot processes are running (pid, uptime, command)
  bandits_list_logs       every *.log under /root with size and last write time
  bandits_tail_log        last N lines of one log, optional text filter
  bandits_wallet_balance  ETH + WETH (+ USDC) balance of any address on Ethereum or Base
  bandits_pool_price      one pool's own price from DexPaprika (Jason's price source)

Safety: read-only. No keys are read or printed, nothing is signed or sent, nothing is stopped or started.
Log lines that look like they carry a secret (PRIVATE_KEY=, mnemonic, api key=) are blanked.
Only *.log files can be read; URLs in output are cut to the hostname. Balances use FREE public RPCs by default (paid Chainstack stays for live bots), override with
BANDITS_MCP_ETH_RPC / BANDITS_MCP_BASE_RPC.

Install on bandits (stdio, user scope):
  pip install "mcp>=2,<3" httpx
  claude mcp add bandits --scope user -- python3 /root/bandits_mcp.py
"""
import glob
import json
import os
import re
import subprocess
import time
from typing import Literal, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field
from mcp.server.mcpserver import MCPServer

ROOT = os.environ.get("BANDITS_MCP_ROOT", "/root")
RPC = {
    "ethereum": os.environ.get("BANDITS_MCP_ETH_RPC", "https://ethereum-rpc.publicnode.com"),
    "base": os.environ.get("BANDITS_MCP_BASE_RPC", "https://base-rpc.publicnode.com"),
}
TOKENS = {  # symbol -> (address, decimals) per chain
    "ethereum": {"WETH": ("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", 18),
                 "USDC": ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6)},
    "base": {"WETH": ("0x4200000000000000000000000000000000000006", 18),
             "USDC": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6)},
}
DEXPAPRIKA_NET = {"ethereum": "ethereum", "base": "base"}
SECRET_RE = re.compile(r"(private[_ ]?key|mnemonic|seed phrase|api[_-]?key|secret)\s*[=:]", re.I)
BOT_HINTS = ("python", "node", "arbrun", "liqshoot", "pair_", "trigger", "run.sh", "cargo", "target/release")
MAX_LINES = 500

mcp = MCPServer("bandits_mcp")
RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}


def _inside_root(path: str) -> str:
    real = os.path.realpath(path if path.startswith("/") else os.path.join(ROOT, path))
    if not (real == ROOT or real.startswith(ROOT.rstrip("/") + "/")):
        raise ValueError(f"Path must be under {ROOT}. Use bandits_list_logs to see the logs.")
    return real


URL_RE = re.compile(r"(https?|wss?)://([^/\s@]+@)?([^/\s:?#]+)[^\s'\"]*")
KEYFLAG_RE = re.compile(r"(--?(private[-_]?key|key|pk|secret|token)[= ]+)\S+", re.I)


def _host(url: str) -> str:
    """Hostname only, so an API key in a URL path, query or user info is never shown."""
    m = URL_RE.match(url)
    return m.group(3) if m else "(custom RPC)"


def _clean(line: str) -> str:
    if SECRET_RE.search(line):
        return "[line hidden: looks like it holds a secret]"
    line = KEYFLAG_RE.sub(lambda m: m.group(1) + "[hidden]", line)
    return URL_RE.sub(lambda m: f"{m.group(1)}://{m.group(3)}/[hidden]", line)


# ------------------------------------------------------------------ status
class StatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    contains: Optional[str] = Field(default=None, max_length=100,
                                    description="Only show processes whose command contains this text, e.g. 'pr14live' or 'liqshoot'.")


@mcp.tool(name="bandits_bot_status", annotations={"title": "Running bots", **RO, "openWorldHint": False})
async def bandits_bot_status(params: StatusInput) -> str:
    """List bot processes running on bandits: pid, time running, and command line (secrets hidden).

    Returns JSON {"count": n, "processes": [{"pid", "running_for", "command"}]}. Read-only: never stops anything.
    """
    out = subprocess.run(["ps", "-eo", "pid=,etime=,args="], capture_output=True, text=True, timeout=10).stdout
    rows = []
    for ln in out.splitlines():
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid, etime, args = parts
        if "bandits_mcp" in args or not any(h in args for h in BOT_HINTS):
            continue
        if params.contains and params.contains.lower() not in args.lower():
            continue
        rows.append({"pid": int(pid), "running_for": etime, "command": _clean(args)[:300]})
    return json.dumps({"count": len(rows), "processes": rows}, indent=1)


# ------------------------------------------------------------------ logs
class ListLogsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    contains: Optional[str] = Field(default=None, max_length=100, description="Only logs whose path contains this, e.g. 'arcday'.")


@mcp.tool(name="bandits_list_logs", annotations={"title": "List bot logs", **RO, "openWorldHint": False})
async def bandits_list_logs(params: ListLogsInput) -> str:
    """List every *.log file under /root (up to 3 folders deep), newest first, with size and minutes since last write.

    A log that stopped growing usually means that bot stopped. Returns JSON list of {path, kb, minutes_since_write}.
    """
    files = set()
    for pat in ("*.log", "*/*.log", "*/*/*.log", "*/*/*/*.log"):
        files.update(glob.glob(os.path.join(ROOT, pat)))
    now = time.time()
    rows = []
    for f in files:
        if params.contains and params.contains.lower() not in f.lower():
            continue
        try:
            st = os.stat(f)
        except OSError:
            continue
        rows.append({"path": f, "kb": round(st.st_size / 1024, 1), "minutes_since_write": round((now - st.st_mtime) / 60, 1)})
    rows.sort(key=lambda r: r["minutes_since_write"])
    return json.dumps(rows[:200], indent=1)


class TailInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    path: str = Field(..., min_length=1, max_length=300,
                      description="Log path under /root, e.g. '/root/pr14live/arb.log' or 'arcday/allday.log'.")
    lines: int = Field(default=50, ge=1, le=MAX_LINES, description="How many of the last lines to return (1-500).")
    grep: Optional[str] = Field(default=None, max_length=100,
                                description="Only lines containing this text (case-insensitive), e.g. 'FIRE', 'profit', 'error'.")


@mcp.tool(name="bandits_tail_log", annotations={"title": "Read end of a log", **RO, "openWorldHint": False})
async def bandits_tail_log(params: TailInput) -> str:
    """Return the last N lines of one bot log under /root, optionally only lines containing `grep`.

    Lines that look like they hold a secret are blanked. Use bandits_list_logs first if you don't know the path.
    """
    try:
        path = _inside_root(params.path)
    except ValueError as e:
        return f"Error: {e}"
    name = os.path.basename(path)
    if not name.endswith(".log") or name.startswith("."):
        return "Error: only *.log files can be read (key and config files are refused). Call bandits_list_logs."
    if not os.path.isfile(path):
        return f"Error: {path} not found. Call bandits_list_logs to see existing logs."
    size = os.path.getsize(path)
    with open(path, "rb") as fh:  # read only the tail of big logs
        fh.seek(max(0, size - 4_000_000))
        text = fh.read().decode("utf-8", "replace")
    lines = text.splitlines()
    if params.grep:
        g = params.grep.lower()
        lines = [ln for ln in lines if g in ln.lower()]
    picked = [_clean(ln)[:1000] for ln in lines[-params.lines:]]
    head = f"{path}  ({round(size / 1024, 1)} KB, last write {round((time.time() - os.path.getmtime(path)) / 60, 1)} min ago)"
    return head + "\n" + ("\n".join(picked) if picked else "(no matching lines)")


# ------------------------------------------------------------------ balances
class BalanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    address: str = Field(..., pattern=r"^0x[0-9a-fA-F]{40}$",
                         description="Wallet or contract, e.g. treasury 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF.")
    chain: Literal["ethereum", "base"] = Field(default="ethereum", description="'ethereum' or 'base'.")


async def _rpc(client, chain, method, params):
    r = await client.post(RPC[chain], json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"])
    return j["result"]


@mcp.tool(name="bandits_wallet_balance", annotations={"title": "Wallet balance", **RO, "openWorldHint": True})
async def bandits_wallet_balance(params: BalanceInput) -> str:
    """ETH, WETH and USDC balance of an address on Ethereum or Base, read on-chain at the latest block.

    Uses a free public RPC unless BANDITS_MCP_*_RPC is set. Returns JSON with the block number and the source RPC.
    """
    async with httpx.AsyncClient(timeout=15) as c:
        block = int(await _rpc(c, params.chain, "eth_blockNumber", []), 16)
        out = {"chain": params.chain, "address": params.address, "block": block, "source": _host(RPC[params.chain])}
        out["ETH"] = int(await _rpc(c, params.chain, "eth_getBalance", [params.address, hex(block)]), 16) / 1e18
        for sym, (tok, dec) in TOKENS[params.chain].items():
            data = "0x70a08231" + params.address[2:].lower().rjust(64, "0")
            out[sym] = int(await _rpc(c, params.chain, "eth_call", [{"to": tok, "data": data}, hex(block)]), 16) / 10 ** dec
    return json.dumps(out, indent=1)


# ------------------------------------------------------------------ DexPaprika pool price
class PoolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    pool: str = Field(..., pattern=r"^0x[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$",
                      description="Full pool address (or 32-byte V4/Ekubo pool id), e.g. 0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640.")
    chain: Literal["ethereum", "base"] = Field(default="ethereum", description="'ethereum' or 'base'.")


def _dexpaprika_key():
    try:
        return open(os.path.join(ROOT, ".dexpaprika_key")).read().strip()
    except OSError:
        return None


@mcp.tool(name="bandits_pool_price", annotations={"title": "Pool price (DexPaprika)", **RO, "openWorldHint": True})
async def bandits_pool_price(params: PoolInput) -> str:
    """One pool's own price from DexPaprika (api.dexpaprika.com), with its DEX, fee, tokens and last update time.

    DexPaprika prices come from the pool's last trade and can be stale; confirm a gap with an on-chain quote before acting.
    """
    url = f"https://api.dexpaprika.com/networks/{DEXPAPRIKA_NET[params.chain]}/pools/{params.pool.lower()}"
    headers = {"accept": "application/json"}
    key = _dexpaprika_key()
    if key:
        headers["Authorization"] = key
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(url, headers=headers)
    if r.status_code == 404:
        return f"Error: DexPaprika has no pool {params.pool} on {params.chain}. Check the address and chain."
    if r.status_code != 200:
        return f"Error: DexPaprika HTTP {r.status_code}: {r.text[:200]}"
    d = r.json()
    toks = [{"symbol": t.get("symbol"), "address": t.get("id")} for t in d.get("tokens", [])]
    out = {"source": url, "pool": params.pool, "dex": d.get("dex_name") or d.get("dex_id"), "fee": d.get("fee"),
           "tokens": toks, "price_usd": d.get("last_price_usd"), "price_token1_per_token0": d.get("last_price"),
           "last_trade": d.get("last_time_updated") or d.get("last_updated")}
    return json.dumps(out, indent=1)


if __name__ == "__main__":
    mcp.run()
