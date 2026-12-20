#!/bin/bash
# PR 14 bot LIVE: 3-pool loops, peg pairs, per-pool sizing, on MultiTokenArb 0x0e56...66E9.
# Paid node only, private bundles only (a bundle that would revert is dropped: a miss costs $0),
# fires at net >= $1 after gas and tip, total loss cap $5.78. Key typed hidden, piped once, never stored.
cd /root/pr14live || exit 1
[ -f pid ] && kill $(cat pid) 2>/dev/null; sleep 1
set -a; . ./arb.env; set +a
RPC_URL="$(grep ^LIVE_RPC_URL= /root/pair_cbbtc/pair.env | cut -d= -f2-)"
WS_URL="$(grep ^LIVE_WS_URL= /root/pair_cbbtc/pair.env | cut -d= -f2-)"
case "$RPC_URL$WS_URL" in *publicnode*|*drpc.org*|*llamarpc*|*ankr.com*|*cloudflare-eth*|*1rpc.io*|"") echo "REFUSED: no paid node. Nothing started."; exit 1;; esac
export RPC_URL WS_URL AUTO_EXECUTE=true
python3 trigger.py > /dev/null || { echo "trigger.py has an error"; exit 1; }
nodecheck "$RPC_URL" "live ETH node (LIVE_RPC_URL in /root/pair_cbbtc/pair.env)" || exit 1
nodecheck "$WS_URL" "live ETH websocket (LIVE_WS_URL in /root/pair_cbbtc/pair.env)" || exit 1
read -r -s -p "LIVE. Owner key (hidden, Enter to cancel): " KEY; echo
[ -n "$KEY" ] || exit 1
printf '%s\n' "$KEY" | setsid nohup ./arbrun > arb.log 2>&1 &
echo $! > pid; unset KEY
sleep 40; grep -E "no trade|OPPORT|SENT|loop|peg|REFUSED|rror" arb.log | tail -4 | cut -c1-240
echo "log: /root/pr14live/arb.log"
