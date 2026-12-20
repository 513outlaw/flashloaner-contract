#!/usr/bin/env bash
# Deploys MultiTokenArb (with Goliath leg + treasury payout) on ETHEREUM mainnet
# from YOUR wallet. You type the key; it is never saved or shown.
# Cost at ~0.05 gwei base fee: roughly 0.0002-0.0005 ETH (a few dollars). The
# deployer wallet (0x6c24... has ~0.0169 ETH on Ethereum) must cover it.
set -euo pipefail
cd "$(dirname "$0")"
export PATH="/root/.foundry/bin:$PATH"
RPC="${ETH_RPC:-$(grep ^RPC_URL= /root/.eth_rpc | cut -d= -f2-)}"
forge build -q
read -r -s -p "Owner private key (hidden): " KEY; echo
FROM=$(cast wallet address --private-key "$KEY")
BAL=$(cast balance "$FROM" --rpc-url "$RPC" --ether)
echo "Deploying from $FROM (Ethereum balance $BAL ETH)"
OUT=$(forge create src/MultiTokenArb.sol:MultiTokenArb --rpc-url "$RPC" --private-key "$KEY" --broadcast 2>&1) || { echo "$OUT" | grep -v -i "private"; exit 1; }
unset KEY
echo "$OUT" | grep -E "Deployer|Deployed to|Transaction hash"
ADDR=$(echo "$OUT" | awk '/Deployed to/{print $3}')
echo "$ADDR" > eth_contract.txt
echo "owner() = $(cast call "$ADDR" 'owner()(address)' --rpc-url "$RPC")"
echo "TREASURY() = $(cast call "$ADDR" 'TREASURY()(address)' --rpc-url "$RPC")"
echo "DEX_GOLIATH() = $(cast call "$ADDR" 'DEX_GOLIATH()(uint8)' --rpc-url "$RPC")"
echo
echo "Next: tell Claude the new address so the bots switch from 0x0e5660... to it."
