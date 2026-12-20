#!/bin/bash
# Starts morphofast (watches every Chainlink update) + liqshoot (simulates and shoots through MorphoShooter).
# Default: DRY RUN on free Base nodes, sends nothing.
# LIVE=1: your paid Base node (/root/.rpc) for speed, sends to the Base sequencer, key typed hidden.
cd /root/morphoshoot || exit 1
S=$(cat shooter.txt 2>/dev/null)
[ -n "$S" ] || { echo "Deploy first: /root/morphoshoot/deploy_shooter.sh"; exit 1; }
pkill -x morphofast; pkill -x liqshoot; sleep 1
export SHOOTER=$S FEED_CSV=/root/morphoshoot/feed.csv MIN_PROFIT_USD=${MIN_PROFIT_USD:-1} MIN_KEEP_PCT=${MIN_KEEP_PCT:-80} PRIO_GWEI=${PRIO_GWEI:-0.1}
export SEND_RPC_URL=https://mainnet-sequencer.base.org
if [ "$LIVE" = 1 ]; then
  P=$(cat /root/.rpc); case "$P" in *chainstack*) ;; *) echo "REFUSED: no paid node"; exit 1;; esac; export RPC_URL=$P WS_URL=${P/https:/wss:} AUTO_EXECUTE=true
else
  export RPC_URL=https://base-rpc.publicnode.com WS_URL=wss://base-rpc.publicnode.com AUTO_EXECUTE=false
fi
(cd morphofast && RPC_URL=$RPC_URL WS_URL=$WS_URL setsid nohup ./target/release/morphofast config.txt > /root/morphoshoot/morphofast.log 2>&1 < /dev/null &)
if [ "$LIVE" = 1 ]; then
  nodecheck "$RPC_URL" "Base node (/root/.rpc)" || { pkill -x morphofast; exit 1; }
  read -r -s -p "LIVE. Owner key (hidden, Enter to cancel): " KEY; echo
  [ -n "$KEY" ] || { pkill -x morphofast; exit 1; }
  printf '%s\n' "$KEY" | setsid nohup /root/rustarb/target/release/liqshoot > /root/morphoshoot/liqshoot.log 2>&1 &
  unset KEY
else
  setsid nohup /root/rustarb/target/release/liqshoot > /root/morphoshoot/liqshoot.log 2>&1 < /dev/null &
fi
sleep 8; tail -3 /root/morphoshoot/morphofast.log; tail -3 /root/morphoshoot/liqshoot.log
echo "Logs: /root/morphoshoot/liqshoot.log (shots) and morphofast.log (feed)"
