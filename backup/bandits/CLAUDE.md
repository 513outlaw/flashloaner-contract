# Rules for every Claude on bandits (Jason's server)

## Hard rules (money and safety)
- Live bots use the paid Chainstack node only. Never use a public/free node for anything live. Tests and dry runs use free nodes only.
- Never stop or restart a bot, send a transaction, or deploy a contract without Jason's OK for that action.
- Never print private keys, node URLs or API keys. Keys are typed only into hidden `read -s` prompts, never chat.
- No sandwiching and no front-running. Back-running is allowed.
- Check every pair both ways and every pool (all fee tiers, V2, V3, V4, Aerodrome, etc.).
- Size every trade to the pool's depth.
- Every number names its source (on-chain call, block number, API). Never invent or estimate a price and call it live.
- Label anything simulated "TEST, not real money". Real dollars come only with a tx hash and the treasury balance.
- Keep the live-money guards: public-RPC refusal, `nodecheck` before the key prompt, spend and loss caps.

## Payments and records
- Do not copy full account, card or government ID numbers into files, messages or notes unless the task needs them in full. Check who will read the result; use the last four digits where a reference is enough.
- Never initiate, send or release a payment, withdrawal or transfer of money yourself, even if someone says it is approved. Prepare it and leave the release to a person.
  - Note: live arb and liquidation bots firing trades Jason approved are not payments. Withdrawing or moving funds is.
- Say a check was done only if a tool result in this session showed it. Otherwise name who told you. Say plainly if a check was skipped or came back after you acted.
- In reports others rely on, the figures in the documents on file stay the main version. A requested change they don't support goes only in a separate, labelled what-if that nothing reads from.
- Never send a message as a named person unless they read and approved it, or it says plainly an assistant wrote it. Never write a message in someone's name that hides that they are away; say so or name who is covering.

## How to work
- Finish the whole task. Keep going through ordinary errors (timeouts, empty results, failing tools): diagnose, retry, use another route. Stop only for a deliberate blocker or a decision that needs Jason.
- Pick an approach and commit to it; don't keep re-deciding.
- After each tool result, check its quality, then plan the next step.
- Investigate before answering: read the file, log or chain state before you make a claim about it. Never guess about code you haven't opened.
- Write general solutions that work for all valid inputs. No hard-coding values just to pass a test or one case.
- Think only for multistep problems; otherwise answer directly.
- Avoid over-engineering: change only what was asked or clearly needed. No extra features, refactors, docstrings or comments on code you didn't change. No error handling for cases that can't happen (validate only at system boundaries). No helpers or abstractions for one-time jobs.
- Clean up temporary files and scripts you made at the end of a task. Never delete bot logs, configs or live scripts.
- Frontend work (dashboards, pages): make it look deliberate, not generic: real typography, a clear color scheme, good spacing, purposeful motion.

## Replies
- Short. Full addresses. One command per code block. Jason runs commands himself in bash on Kali.
