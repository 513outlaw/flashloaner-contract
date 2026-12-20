#!/bin/bash
# ARC all day: every 2 s finds the best burn count (1-50) and fires through ArcExec 0x7a13..8f08 only when
# profit after gas >= ARC_MIN_PROFIT_USD. Default DRY RUN on a free node.
# LIVE=1 ./run.sh : your paid Base node (/root/.rpc), sends to the Base sequencer, key typed hidden, never saved.
cd /root/arcday || exit 1
[ -f pid ] && kill -- -$(cat pid) 2>/dev/null; kill $(cat pid) 2>/dev/null; sleep 1
export ARC_EXEC=0x7a1331cf4a719ccdbdeb9fb6475cd9899df78f08
export ARC_MIN_PROFIT_USD=${ARC_MIN_PROFIT_USD:-0.25} ARC_TIP_GWEI=${ARC_TIP_GWEI:-1.9}
if [ "$LIVE" = 1 ]; then
  export ARC_PROBE_RPC=$(head -1 /root/.rpc)
  read -r -s -p "LIVE ARC. Key for wallet 0x9b10...6AE8 (hidden, Enter to cancel): " ARC_PRIVATE_KEY; echo
  [ -n "$ARC_PRIVATE_KEY" ] || exit 1
  export ARC_PRIVATE_KEY
  setsid nohup bash -c "while true; do ./target/release/arcrs close --allday 1 --live --confirm SEND_REAL; echo [$(date -u +%T)] exited, restarting in 5 s; sleep 5; done" >> allday.log 2>&1 < /dev/null &
  echo $! > pid; unset ARC_PRIVATE_KEY
else
  export ARC_PROBE_RPC=https://base-rpc.publicnode.com
  setsid nohup bash -c "while true; do ./target/release/arcrs close --allday 1; echo [$(date -u +%T)] exited, restarting in 5 s; sleep 5; done" >> allday.log 2>&1 < /dev/null &
  echo $! > pid
fi
sleep 8; tail -3 allday.log | cut -c1-250; echo "log: /root/arcday/allday.log"
