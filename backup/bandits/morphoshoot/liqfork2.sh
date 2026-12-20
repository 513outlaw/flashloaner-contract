#!/bin/bash
# Fork Base at the state right before a real past liquidation tx, then run MorphoShooter on the same borrower.
export PATH=$PATH:/root/.foundry/bin
T=0x9a5111c4fc752d6e063a4af3784a01118691640bfdea766793c2fa895b1e568d
R=https://mainnet.base.org; A=http://127.0.0.1:8549
K=0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80
TRE=0x65Bc3EF59813178adC96C1662FA74f2feB6066bF; USDC=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913
mkdir -p /root/morphoshoot/fork && cd /root/morphoshoot/fork
anvil --fork-url $R --fork-block-number 53268036 --port 8549 --retries 40 --fork-retry-backoff 3000 --compute-units-per-second 25 > anvil.log 2>&1 &
AP=$!; for i in $(seq 1 60); do cast block-number -r $A >/dev/null 2>&1 && break; sleep 3; done
echo "fork at block $(cast block-number -r $A), = state at the end of the block before the real liquidation"
for p in 0xE9e25E35aa99A2A60155010802b81A25C45bA185 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef 0xeC558e484cC9f2210714E345298fdc53B253c27D; do echo "pool $p usdc $(cast call $USDC 'balanceOf(address)(uint256)' $p -r $A | awk '{print $1/1e6}')"; done
cast rpc evm_setNextBlockTimestamp 1793325420 -r $A >/dev/null; S=$(cd /root/mtabase && forge create src/MorphoShooter2.sol:MorphoShooter2 --rpc-url $A --private-key $K --broadcast --constructor-args $TRE 2>&1 | grep -oE "Deployed to: 0x[0-9a-fA-F]{40}" | awk '{print $3}')
echo "shooter $S"
B0=$(cast call $USDC 'balanceOf(address)(uint256)' $TRE -r $A | awk '{print $1}')
NEWPX=766169400000000000000000000000000000000; NEW=$(python3 -c "print(format($NEWPX,'064x'))"); cast rpc anvil_setCode 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9 0x7f${NEW}60005260206000f3 -r $A > /dev/null; echo "oracle set to the real price the update pushed at block 53268037: $NEWPX"
HOPS=${HOPS:-[(0,0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef)]}
JOB="((0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913,0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf,0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9,0x46415998764C29aB2a25CbeA6254146D50D22687,860000000000000000),[$(cat borrowers.txt)],$HOPS,0)"
SIG="run(((address,address,address,address,uint256),address[],(uint8,address)[],uint256),uint256)"
cast rpc evm_setNextBlockTimestamp 1793325421 -r $A >/dev/null; cast send $S "$SIG" "$JOB" ${FLASH:-20000000000} --private-key $K -r $A --gas-limit 3000000 --json > tx2.json 2>&1
python3 -c "import json;r=json.load(open('tx2.json'));print('status',r['status'],'gasUsed',int(r['gasUsed'],16),'effGasPrice',int(r['effectiveGasPrice'],16))" 2>/dev/null || tail -3 tx2.json
B1=$(cast call $USDC 'balanceOf(address)(uint256)' $TRE -r $A | awk '{print $1}')
echo "treasury USDC profit: $(python3 -c "print(($B1-$B0)/1e6)")"
kill $AP
