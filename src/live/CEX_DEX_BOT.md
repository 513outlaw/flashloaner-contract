# CEX-DEX bot (copy of rival 0x51C72848c68a965f66FA7a88855F9f7784502a7F)

Status: **not deployed, no exchange orders, no money moved.** The paper bot is TEST, not real money.

## How the rival works (on-chain, Dec 20 2026, blocks 26,673,350-26,673,387)
- About 25 txs in 40 blocks from 20+ operator wallets. Each tx is ONE swap paid from coins the contract
  already holds. There is no flash loan and no buy-back leg. The other half happens on an exchange.
- Fills seen:
  - tx 0x79abd46042e80766d3f569b04a3f8344feeff7d0d74761964401304616534ce1: sold 0.5408 WETH for 835.12 USDC
    ($1,544.19 per ETH) in Uni V3 0.01% pool 0xe0554a476a092703abdb3ef35c80e0d76d32939f. Gas $0.02, tip 0.000152 ETH ($0.23).
  - tx 0x47e40af28fce70a028efe365ea84dba614be21b02da79af1b74510102da39b85: sold 4.9677 WETH for 7,668.76 USDT
    ($1,543.72) in Slipstream 0.0143% pool 0xba9abfdfb7c28e232d853d85c619e4248971aa31.
- Against Gemini ETHUSD 1-minute candles: at 18:21 UTC Gemini was $1,544.60, so the rival sold $0.41 (0.03%)
  *below* Gemini. By 18:34 UTC Gemini had fallen to $1,541.82. The rival sells just before exchange
  prices move (it watches faster venues), so it earns only a few hundredths of a percent per trade.
- The older bot 0x8712aa5033e65d3cACf45d18f9c7094039CB6256 made no transactions in the last 7 days (SQD Portal,
  blocks 26,623,271-26,673,523). It is retired.

## What it takes to run one
| Item | Need |
|---|---|
| Exchange (US) | Coinbase Advanced, Kraken Pro or Gemini. Binance.com is not open to US users. |
| Exchange fees (starter tier) | Coinbase Advanced: 0.60% taker / 0.40% maker under $10K a month, 0.25% / 0.15% at $50K-$100K. |
| Rival's edge per trade | Roughly 0.00-0.05%. It only works with fees near zero (very high monthly volume). |
| Capital | Coins on both sides at once: e.g. $5K of ETH + USDC in the contract and $5K on the exchange. With $10K and the 5% rule, one trade is at most $500. |
| Gas | About $0.02 per swap at 0.07 gwei, plus the builder tip ($0.23 on the rival's tx). |

Expected result at the starter tier, using the rival's own $835 fill: edge about 0.05% = $0.42, minus a 0.40-0.60%
exchange fee ($3.34-$5.01), minus about $0.25 gas and tip = **about -$3 to -$5 per trade**. The bot only turns
positive once the exchange fee is below the edge, which takes a very high-volume fee tier.

## Files
- `src/live/InventoryExec.sol`: the on-chain half. One owner, operator wallets, pool allowlist, `v3Swap`
  (Uni V3, Sushi V3, Slipstream, Pancake V3) and `v2Swap` with minOut, deadline, optional builder tip, kill switch,
  and withdraw to the owner only. Cut down from the rival's verified source, with its unchecked transfers fixed.
  - Tested with eth_call + state override at the latest block (no deploy, TEST, not real money):
    1 WETH -> 1,550.04 USDC (pool 0xe0554a476a092703abdb3ef35c80e0d76d32939f),
    1 WETH -> 0.03310249 WBTC (pool 0x4650ff4fe74407859219c8eb9ce5cffc91c7988d),
    0.97 WETH -> MOG (V2 pair 0xc2eab7d33d3cb97692ecb231a5d0e4a649cb539d), three 0.01 ETH tips paid.
    Harness: `test/sim/InventoryExecSim.sol`.
- `scripts/cex_dex_paper.py`: the off-chain half, PAPER ONLY. Each round it quotes the rival's pools exactly
  (`test/sim/QuoteProbe.sol`, placed with state override), walks the exchange order book both ways, takes off
  the taker fee, gas and tip, and logs every result to `cex_dex_paper.csv`. Rows at or above 0.3% net count as
  paper trades. Run it on a free node only:
  `RPC_URL=https://ethereum-rpc.publicnode.com TAKER_FEE_PCT=0.60 python3 scripts/cex_dex_paper.py`

Going live needs Jason's OK for each step: deploy InventoryExec, fund it, open/fund the exchange account and
API key, and add order placement (not written yet).

## Rust version with C++ trigger (`cexdex/`)
- `cexdex/src/feeds.rs`: live best bid/ask over public websockets from Coinbase, Kraken, Gate, OKX, Bybit and
  Binance.US (Binance.com too, but it blocks US servers).
- `cexdex/src/main.rs`: on each new block, reads all of the rival's pools exactly in one batched eth_call
  (QuoteProbe with a state override), then runs every exchange x market x size x direction through the trigger.
  Each exchange has its own paper account, and every decision is logged to `cexdex_paper.csv`.
- `cexdex/cpp/trigger.cpp`: the fire/no-fire decision in C++, called over FFI. It accounts for the exchange fee,
  pool fee and slippage, gas and tip, and enforces min net 0.3%, a stale-price limit, inventory on both sides and
  the $500 daily cap.
- Build and run (paper only, free node):
  `cd cexdex && cargo build --release && RPC_URL=https://ethereum-rpc.publicnode.com ./target/release/cexdex`
- Tests: `cargo test --release`. Covers the trigger math and guards, plus decoding a real probe answer
  (1 WETH -> 1,551.416809 USDC, pool 0xe0554a476a092703abdb3ef35c80e0d76d32939f).
- Prices are top of book only: if a trade is bigger than the best level's size, the trigger says "book too thin".
