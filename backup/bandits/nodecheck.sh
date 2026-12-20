#!/bin/bash
# nodecheck URL LABEL: exit 0 if the node answers eth_blockNumber with HTTP 200, else print one line and exit 1.
U="$1"; L="${2:-node}"
[ -n "$U" ] || { echo "REFUSED: $L is empty. Nothing started."; exit 1; }
case "$U" in wss://*) U="https://${U#wss://}";; ws://*) U="http://${U#ws://}";; esac
C=$(curl -s -m 10 -o /tmp/.nc.$$ -w "%{http_code}" -H "content-type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' "$U")
B=$(grep -o '"result":"0x[0-9a-f]*"' /tmp/.nc.$$ 2>/dev/null); rm -f /tmp/.nc.$$
if [ "$C" = 200 ] && [ -n "$B" ]; then exit 0; fi
echo "REFUSED: $L did not answer (HTTP $C). Its key is probably old or rotated: put a new URL in the file. Nothing started."; exit 1
