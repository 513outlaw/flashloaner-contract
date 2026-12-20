#!/bin/bash
# Goliath back-run LIVE: private bundles only, new MultiTokenArb with the PropAMM leg, paid node.
cd /root/goliath_dry || exit 1
[ -f live.pid ] && kill $(cat live.pid) 2>/dev/null
RPC_URL="$(grep ^LIVE_RPC_URL= /root/pair_cbbtc/pair.env | cut -d= -f2-)"
WS_URL="$(grep ^LIVE_WS_URL= /root/pair_cbbtc/pair.env | cut -d= -f2-)"
case "$RPC_URL$WS_URL" in *publicnode*|*drpc.org*|*llamarpc*|*ankr.com*|*cloudflare-eth*|"") echo "REFUSED: no paid node. Nothing started."; exit 1;; esac
nodecheck "$RPC_URL" "live ETH node (LIVE_RPC_URL in /root/pair_cbbtc/pair.env)" || exit 1
nodecheck "$WS_URL" "live ETH websocket (LIVE_WS_URL in /root/pair_cbbtc/pair.env)" || exit 1
read -r -s -p "Owner key (hidden, Enter to cancel): " PRIVATE_KEY; echo
[ -n "$PRIVATE_KEY" ] || exit 1
export PRIVATE_KEY RPC_URL WS_URL AUTO_EXECUTE=true MIN_PROFIT_PCT=0 MIN_PROFIT_USD=1 BLIND=1 BUILDER_URLS=https://relay.flashbots.net,https://rpc.titanbuilder.xyz,https://rpc.beaverbuild.org,https://rpc.quasar.win,https://rpc.buildernet.org \
  MTA_CONTRACT=0xA982d37E050d9910eB2733764eFdEC440de333Fa LOG_FILE=/root/goliath_dry/live.log
setsid nohup .venv/bin/python scripts/goliath_backrun.py > live.out 2>&1 < /dev/null &
echo $! > live.pid; unset PRIVATE_KEY
sleep 20; tail -4 live.out | cut -c1-220
echo "log: /root/goliath_dry/live.out"
