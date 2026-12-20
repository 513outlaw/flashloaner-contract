#!/usr/bin/env python3
"""Decode an arb tx's swap route from its receipt logs. Usage: decode_tx.py <txhash> [rpc]"""
import json, sys, urllib.request
RPC = sys.argv[2] if len(sys.argv) > 2 else [l.split('=',1)[1].strip() for l in open('/root/.eth_rpc') if l.startswith('RPC_URL=')][0]
def rpc(method, params):
    req = urllib.request.Request(RPC, json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params}).encode(), {"Content-Type":"application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=20).read())["result"]
NAMES={'0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2':'WETH','0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48':'USDC','0xdac17f958d2ee523a2206206994597c13d831ec7':'USDT','0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf':'cbBTC','0x2260fac5e5542a773aa44fbcfedf7c193bc2c599':'WBTC','0x514910771af9ca656af840dff83e8264ecf986ca':'LINK','0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9':'AAVE','0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb':'Morpho','0x000000000004444c5dc75cb358380d2e3de08a90':'UniV4PM','0xba12222222228d8ba445958a75a0704d566bf2c8':'BalancerVault','0x00000000000014aa86c5d3c41765bb24e11bd701':'EkuboCore','0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640':'UniV3 USDC/WETH 0.05%','0x7a250d5630b4cf539739df2c5dacb4c659f2488d':'UniV2Router','0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f':'UniV2Factory','0x7eb6e6c4bc22b3c0f66bb6b5c5bd9bddd7a2aaad':'?'}
EV={'0xddf252ad':'Transfer','0xc42079f9':'UniV3.Swap','0x40e9cecb':'UniV4.Swap','0xd78ad95f':'UniV2.Swap','0x2170c741':'BalV2.Swap','0xcad09799':'Fluid.Swap?','0x97348197':'Fluid.Log?','0x8b3e96f2':'Curve.TokenExchange','0xb3e2773e':'Curve.TokenExchange2','0x1eeaa4ac':'?','0x7fcf532c':'WETH.Withdrawal','0xe1fffcc4':'WETH.Deposit','0x49435801':'Fluid.Oracle?'}
tx = rpc("eth_getTransactionByHash",[sys.argv[1]])
r = rpc("eth_getTransactionReceipt",[sys.argv[1]])
bot = tx['to'].lower()
NAMES[bot]='BOT'
gas = int(r['gasUsed'],16)*int(r['effectiveGasPrice'],16)/1e18
print(f"tx {sys.argv[1][:18]}.. block {int(r['blockNumber'],16)} to {tx['to']} status {r['status']} gasETH {gas:.6f} prio {int(tx.get('maxPriorityFeePerGas','0x0'),16)/1e9:.3f} gwei")
print(f"input selector {tx['input'][:10]} len {len(tx['input'])//2-1}")
net={}
for l in r['logs']:
    a=l['address'].lower(); ts=l['topics']
    an=NAMES.get(a,a)
    if ts and ts[0].startswith('0xddf252ad') and len(ts)>=3:
        f='0x'+ts[1][-40:]; t='0x'+ts[2][-40:]; v=int(l['data'][:66],16)
        fn=NAMES.get(f,f); tn=NAMES.get(t,t)
        print(f"  XFER {an:24} {v:>24} {fn} -> {tn}")
        if f==bot: net[a]=net.get(a,0)-v
        if t==bot: net[a]=net.get(a,0)+v
    else:
        sig=ts[0][:10] if ts else 'anon'
        print(f"  LOG  {an:24} {EV.get(sig,sig)}")
print("NET for bot:", {NAMES.get(k,k): v for k,v in net.items()})
