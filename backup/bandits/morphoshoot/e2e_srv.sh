export PATH=$PATH:/root/.foundry/bin
mkdir -p /root/morphoshoot/e2e && cd /root/morphoshoot/e2e
A=http://127.0.0.1:8547
pkill -f "anvil --fork-url https://base.drpc.org" ; sleep 1
anvil --fork-url https://base.drpc.org --fork-block-number 72675332 --port 8547 --compute-units-per-second 30 --fork-retry-backoff 5000 --retries 40 > anvil.log 2>&1 &
sleep 15
K=0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80
S=$(cd /root/mtabase && forge create src/MorphoShooter.sol:MorphoShooter --rpc-url $A --private-key $K --broadcast --constructor-args 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF 2>&1 | grep -oE "Deployed to: 0x[0-9a-fA-F]{40}" | awk '{print $3}')
echo "shooter on fork: $S"
O=0xB03855Ad5AFD6B8db8091DD5551CAC4ed621d9E6
for i in 1 2 3 4 5; do PX=$(cast call $O "price()(uint256)" --rpc-url $A 2>/dev/null | awk '{print $1}'); [ -n "$PX" ] && break; sleep 5; done
NEW=$(python3 -c "print(format(int('$PX')*97//100,'064x'))")
curl -s -H 'content-type: application/json' --data "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"anvil_setCode\",\"params\":[\"$O\",\"0x7f${NEW}60005260206000f3\"]}" $A >/dev/null
echo "cbETH oracle $PX -> 97%"
T0=$(cast call 0x4200000000000000000000000000000000000006 "balanceOf(address)(uint256)" 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF --rpc-url $A | awk '{print $1}')
printf 'time_utc,kind\n' > feed.csv
ROW="2026-12-20 00:30:00.000,would_fire,0,0,0,cbETH,WETH,0.99,225367,5000,0x0e2852b070fbF866acecb93DeC04b91F02804cFE,0x84662b4f95b85d6b082b68d32cf71bb565b3f22f216a65509cc2ede7dccdfe8c,test"
export RPC_URL=$A SEND_RPC_URL=$A SHOOTER=$S FEED_CSV=$PWD/feed.csv MIN_PROFIT_USD=5 RPC_TIMEOUT_S=3000
echo "=== DRY RUN"
/root/rustarb/target/release/liqshoot > dry.log 2>&1 &
sleep 3; echo "$ROW" >> feed.csv
for i in $(seq 1 300); do sleep 10; grep -qE "SHOOT|skip |no pool|failed" dry.log && break; done
pkill -x liqshoot; cat dry.log | tail -2
echo "=== LIVE on the local fork (Anvil test account, nothing real)"
printf 'time_utc,kind\n' > feed.csv
echo $K | AUTO_EXECUTE=true /root/rustarb/target/release/liqshoot > live.log 2>&1 &
sleep 3; echo "$ROW" >> feed.csv
for i in $(seq 1 300); do sleep 10; grep -qE "MINED|REVERTED|refused|failed|skip |no pool" live.log && break; done
sleep 2; pkill -x liqshoot; tail -3 live.log
T1=$(cast call 0x4200000000000000000000000000000000000006 "balanceOf(address)(uint256)" 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF --rpc-url $A | awk '{print $1}')
echo "treasury WETH on fork: before $T0 after $T1"
pkill -f "anvil --fork-url https://base.drpc.org"
