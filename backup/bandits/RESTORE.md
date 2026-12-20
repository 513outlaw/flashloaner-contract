# Restore the bandits bots on a fresh server

Backup of `/root` on bandits (Dec 20 2026): source, scripts, pool lists and configs only.
No keys, node URLs, `.env` values, logs or build output. Each `*.env.example` lists the
setting names with blank values.

## 1. Tools (Ubuntu)
```
apt update && apt install -y git curl build-essential pkg-config libssl-dev python3 python3-venv rsync
curl https://sh.rustup.rs -sSf | sh -s -- -y
curl -L https://foundry.paradigm.xyz | bash && ~/.foundry/bin/foundryup
```

## 2. Copy the folders back
```
git clone -b backup/bandits-2026-12-20 https://github.com/513outlaw/flashloaner-contract /tmp/fc
cp -r /tmp/fc/backup/bandits/* /root/
install -m 755 /root/nodecheck.sh /usr/local/bin/nodecheck
```

## 3. Secrets (type them in, never commit them)
- `/root/.eth_rpc`: paid Chainstack Ethereum URL. `/root/.rpc`: paid Chainstack Base URL.
- For each bot, copy its example and fill it in, then `chmod 600`:
  `cp /root/pair_cbbtc/pair.env.example /root/pair_cbbtc/pair.env` (same for pair_wbtc, rustarb/arb.env, pr14live/arb.env).
- `/root/.dexpaprika_key`: DexPaprika key (one line starting `api_`).

## 4. Build
```
cd /root/rustarb && cargo build --release
cd /root/mtabase && forge build
cd /root/goliath_dry && python3 -m venv .venv && .venv/bin/pip install websocket-client eth-abi eth-account
```
Then copy the built `arbrun` into `pair_cbbtc/arbrun-pair`, `pair_wbtc/arbrun-pair` and `pr14live/arbrun`.

## 5. Start (each asks for the owner key, hidden; each checks its node first)
- cbBTC pair bot: `sudo -i /root/pair_cbbtc/run.sh` (LIVE=1 for live)
- WBTC/WETH pair bot: `sudo -i /root/pair_wbtc/run.sh`
- Goliath back-run: `sudo -i /root/goliath_dry/live.sh`
- PR 14 loops: `sudo -i /root/pr14live/run.sh`
- Base liquidations: `sudo -i /root/morphoshoot/live.sh`

## Deployed contracts (owner 0x6c24ca800ACB9A761887d2e6a17f261231793a2F, treasury 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF)
- Ethereum MultiTokenArb: 0x0e5660DCB9edc930b6fCF3F46e7c2c48541766E9
- Ethereum MultiTokenArb + Goliath leg: 0xA982d37E050d9910eB2733764eFdEC440de333Fa
- Base MorphoShooter: 0x3FdaC3f5a850f8CC2A168C2aDa3005e3041d584F
