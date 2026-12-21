#!/usr/bin/env bash
# Run on bandits: /root/wsteth_bot/run.sh   (dry run)   or   LIVE=1 /root/wsteth_bot/run.sh   (fires; Chainstack node only)
set -e
cd "$(dirname "$0")"
export RPC_URL="$(sed 's/^[A-Za-z_]*=//' /root/.rpc | tr -d '[:space:]"')"
export MIN_PROFIT_USD="${MIN_PROFIT_USD:-0.5}"
exec python3 -u wsteth_bot.py
