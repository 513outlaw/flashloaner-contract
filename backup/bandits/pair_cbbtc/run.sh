#!/bin/bash
# WBTC/cbBTC: Uniswap V3 0.01% vs PancakeSwap V3 0.01%, both ways, every block, sizes 0.02-25 ETH.
# Default: dry run on a free node. LIVE=1 ./run.sh: your paid node, fires through MultiTokenArb, key typed hidden.
cd /root/pair_cbbtc || exit 1
[ -f pid ] && kill $(cat pid) 2>/dev/null; sleep 1
set -a; . ./pair.env; set +a
if [ "$LIVE" = 1 ]; then
  [ -n "$LIVE_RPC_URL" ] || { echo "no paid node in pair.env"; exit 1; }
  AUTO_EXECUTE=true; RPC_URL=$LIVE_RPC_URL; [ -n "$LIVE_WS_URL" ] && WS_URL=$LIVE_WS_URL
  case "$RPC_URL$WS_URL" in *publicnode*|*drpc.org*|*llamarpc*|*ankr.com*|*mainnet.base.org*|*cloudflare-eth*) echo "REFUSED: public RPC for LIVE. Nothing started."; exit 1;; esac
  nodecheck "$RPC_URL" "live node (LIVE_RPC_URL in pair.env)" || exit 1
  read -r -s -p "LIVE. Owner key (hidden, Enter to cancel): " KEY; echo
  [ -n "$KEY" ] || exit 1
  printf '%s\n' "$KEY" | setsid nohup ./arbrun-pair > pair.log 2>&1 &
  echo $! > pid; unset KEY
else
  setsid nohup ./arbrun-pair > pair.log 2>&1 < /dev/null &
  echo $! > pid
fi
sleep 25; grep -E "no trade|WOULD|FIRE|SENT|error" pair.log | tail -3 | cut -c1-260
echo "log: /root/pair_cbbtc/pair.log"
