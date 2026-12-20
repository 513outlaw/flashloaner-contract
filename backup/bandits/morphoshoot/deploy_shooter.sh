#!/bin/bash
# Deploy MorphoShooter on Base. Profits go straight to the treasury. Your key is typed hidden, never stored.
export PATH=$PATH:/root/.foundry/bin
cd /root/mtabase || exit 1
TREASURY=${TREASURY:-0x65Bc3EF59813178adC96C1662FA74f2feB6066bF}
RPC=$(cat /root/.rpc)
case "$RPC" in *chainstack*) ;; *) echo "REFUSED: /root/.rpc is not your paid Chainstack Base node. Nothing sent."; exit 1;; esac
nodecheck "$RPC" "Base node (/root/.rpc)" || exit 1
read -r -s -p "Owner private key (hidden): " KEY; echo
[ -n "$KEY" ] || exit 1
forge build -q || exit 1
OUT=$(forge create src/MorphoShooter.sol:MorphoShooter --rpc-url "$RPC" --private-key "$KEY" --broadcast --constructor-args "$TREASURY" 2>&1) || { echo "$OUT" | grep -vi private; exit 1; }
unset KEY
echo "$OUT" | grep -E "Deployer|Deployed to|Transaction hash"
A=$(echo "$OUT" | grep -oE "Deployed to: 0x[0-9a-fA-F]{40}" | awk '{print $3}')
echo "$A" > /root/morphoshoot/shooter.txt
echo "owner() = $(cast call $A 'owner()(address)' --rpc-url $RPC)   treasury() = $(cast call $A 'treasury()(address)' --rpc-url $RPC)"
echo "Saved to /root/morphoshoot/shooter.txt. Test run: /root/morphoshoot/run_liq.sh   Live: LIVE=1 /root/morphoshoot/run_liq.sh"
