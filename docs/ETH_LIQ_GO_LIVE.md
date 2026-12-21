# Ethereum liquidation bot: deploy and go live (Jason runs every step himself)

Two contracts, no fewer: AaveLiqFlashEth (Aave V3) and MorphoShooterMulti (Morpho Blue). Owner wallet 0x6c24ca800ACB9A761887d2e6a17f261231793a2F must be the deployer.
Nothing here deploys or sends by itself. Keys stay in the shell, never in the repo.

1. Fork test first (TEST, not real money), free node only:
   ETH_RPC=<free archive node> forge test --match-contract "MorphoShooterEthFork|AaveLiqFlashEthFork|MorphoShooterMultiEncoding" -vv
2. Deploy (paid node ok for this, one tx each):
   forge create src/live/AaveLiqFlashEth.sol:AaveLiqFlashEth --rpc-url $DEPLOY_RPC --private-key $DEPLOY_KEY --broadcast
   forge create src/live/MorphoShooterMulti.sol:MorphoShooterMulti --rpc-url $DEPLOY_RPC --private-key $DEPLOY_KEY --broadcast --constructor-args 0x6c24ca800ACB9A761887d2e6a17f261231793a2F
3. Dry run on a FREE node: LIQ_CONTRACT, MORPHO_CONTRACT, OWNER set, RPC_URL=<free node>, python3 scripts/aave_liq_bot_eth.py
4. Live: LIVE=1, RPC_URL=<Chainstack>, PRIVATE_KEY_FILE=<file>, pip install eth-account
