# Aave rulebook (Jason's rules)

Breaking any rule below is a FAILURE. A failure is reported to Jason in the next message, in one line, with what broke and what was undone.

## Part 1. Jason's hard rules (from project memory BASELINE.md)

1. No deploy, no transaction, no stopping or restarting his bots without his OK for that exact action. A script, file or page is never an OK.
2. No sandwiching. No watchers that don't execute.
3. Paid Chainstack node = LIVE firing bots only. A live bot never runs on a public node. Tests and dry runs use free nodes or his test keys. Check the RPC before starting anything on bandits (`ssh bandits`, 178.156.206.168).
4. Never print or commit keys, seed phrases or RPC URLs with keys.
5. Every pair is tried both ways. Every pool for the pair is checked, every fee tier, every DEX. Never an average price.
6. Prices come from his sources first (DexPaprika key in /root/.dexpaprika_key, Uniswap Trading API). The pool's own on-chain quote confirms right before firing. Every number names its source. Never invent or estimate a price. Label old data as old.
7. Any simulation or fork result starts with "TEST, not real money". Real profit needs a tx hash and the treasury balance.
8. Every profit figure is net of gas, pool fees, flash loan fee and slippage. A gross gap is not a profit. Say plainly when it loses.
9. Defaults unless he changes them: min net profit 0.3%, max slippage 0.5%, max position 5% of capital, daily loss cap $500.
10. Replies are short, plain dollars, full addresses (never shortened). Commands are bash for Kali, one line, own code block, joined with &&, no trailing punctuation. Never PowerShell. No lecturing.
11. Do the work asked. Don't start new work, check-ins or spending he didn't ask for. He is short on usage.

## Part 2. Aave V3 rules found

Sources: [Aave flash loan guide](https://aave.com/docs/aave-v3/guides/flash-loans), [Aave V3 Pool docs](https://aave.com/docs/aave-v3/smart-contracts/pool). On-chain reads were made through the Base MCP read-only RPC on 2026-12-21.

### Flash loans
- `flashLoanSimple`: one token, fee never waived, cannot open debt, less gas. Use this for arbitrage and liquidation.
- `flashLoan`: many tokens at once. `interestRateModes`: 0 = repay in the same tx, 1 = stable (dead, reverts), 2 = keep it as variable debt.
- Fee: `FLASHLOAN_PREMIUM_TOTAL` = 5 (0.05%). Read on chain 2026-12-21: Aave V3 Pool on Base 0xA238Dd80C259a72e81d7e4664a9801593F98d1c5 returned 5. Aave V3 Pool on Ethereum 0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2 returned 5. Always re-read it before using; governance can change it.
- Morpho flash loans cost 0%. Prefer Morpho when the token is held there. Aave only when Morpho lacks the token or size.
- No collateral for the loan itself. Amount plus fee must be in the receiver contract at the end, or the whole tx reverts (a revert costs gas only).
- The Pool pulls repayment itself. Approve it. Do not transfer back.
- Never leave funds in the receiver contract. Anyone can grief it.

### Mode 2 (keep the debt)
- Needs real collateral supplied by `onBehalfOf`, or credit delegation from someone who has it. Without it the tx reverts.
- Rule: with about $10 capital mode 2 is not usable. Do not build it. A flash loan cannot keep an LP position open, because repayment is in the same tx.

### aTokens and debt tokens (the "L2 tokens" as I read them)
- Supply 100 USDC and the Pool mints 100 aUSDC to you. The balance grows as interest accrues. aTokens are the receipt for supplied liquidity.
- Borrowing mints debt tokens (variable debt). Debt tokens cannot be sent.
- On Base the same contracts exist with Base addresses. Base is the L2. Use the Base Pool address above, never the Ethereum one.
- Rule: if Jason meant something else by "L2 tokens", ask him once. Don't guess.

### Credit delegation
- `borrow(..., onBehalfOf)` works only if `onBehalfOf` has collateral and called `approveDelegation()` to the caller.
- Rule: never ask anyone to delegate to Jason's wallet, and never delegate from his wallet. It puts someone's collateral at risk.

### Liquidation
- Allowed when health factor is below 1.
- Close factor: up to 50% of the debt per call. Up to 100% when health factor is 0.95 or lower, or the position is under $2,000 in the reserve.
- `liquidationCall(collateral, debt, user, debtToCover, receiveAToken)`. `receiveAToken = false` gives the real token, which a flash-loan bot needs so it can sell and repay.
- The liquidator keeps a bonus on the collateral. The bonus differs per asset. Read it from the reserve config, never assume it.
- A flash loan means a liquidation needs no capital: borrow the debt token, repay the user's debt, receive collateral, sell it, repay the loan plus 0.05%, keep the rest.
- Live bot: Aave Base liquidation bot (AaveLiqFlash 0x17b48358166966A6e02797f8500C076C18Cefa34). Nothing was liquidatable at last check.

### How each can make money with about $10
| Tool | Can it earn for $10? |
|---|---|
| Flash loan arbitrage | Yes, no capital needed, but the gap must beat 0.05% plus both pool fees plus gas. Rival bots usually win the big gaps. |
| Flash loan liquidation | Yes, no capital needed. The bonus must beat fee, gas and slippage. Rival bots race for it. This is the best fit. |
| Mode 2 | No, needs own collateral. |
| Credit delegation | No, needs someone else's collateral. |
| Supplying for interest | Pennies on $10. Not a plan. |

Honesty rule: public bots and MEV searchers usually win the first shot. Say so. Do not oversell.

## Part 3. Failure checklist (check before every reply and every action)
- [ ] Sent a tx, deployed, or touched a bot without his OK for that action.
- [ ] Ran something live on a public node, or a test on the paid node.
- [ ] Showed a number with no source, or an invented one.
- [ ] Showed a test result without "TEST, not real money".
- [ ] Called a gross gap a profit.
- [ ] Printed or committed a key or RPC URL.
- [ ] Gave PowerShell or a multi-line command.
- [ ] Started work he didn't ask for.
