#!/usr/bin/env bash
# Watch the bots live. Ctrl+C to stop watching (the bots keep running).
#   ETH  = Ethereum bot (arb.log)    BASE = Base bot (arb_base.log)    COPY = route learner (learner.log)
cd /root/rustarb
G=$'\e[32m'; Y=$'\e[33m'; C=$'\e[36m'; R=$'\e[31m'; N=$'\e[0m'
echo "Running:"; ps -eo pid,etime,args | grep -E "release/arbrun|arbrun-base|learner.py" | grep -v grep | awk '{print "  pid "$1", up "$2": "$3" "$4}'
echo "Lines: OPPORTUNITY/SENT/SWEEP = a trade; 'no trade' = best route checked and its net after costs."
tail -n 5 -F arb.log arb_base.log learner.log 2>/dev/null | while IFS= read -r l; do
  case "$l" in
    "==> arb.log <==") tag="ETH ";; "==> arb_base.log <==") tag="BASE";; "==> learner.log <==") tag="COPY";;
    "") ;;
    *OPPORTUNITY*|*SENT*|*SWEEP*|*"MINED OK"*) echo "${G}${tag} $l${N}";;
    *REVERTED*|*error*|*Error*) echo "${R}${tag} $l${N}";;
    *NEW*|*learned*) echo "${C}${tag} $l${N}";;
    *) echo "${Y}${tag}${N} $l";;
  esac
done
