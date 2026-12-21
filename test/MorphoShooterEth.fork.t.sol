// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

import "forge-std/Test.sol";
import {MorphoShooterMulti as MorphoShooter, MarketParams} from "../src/live/MorphoShooterMulti.sol";

interface IMorphoView {
    function idToMarketParams(bytes32 id) external view returns (address, address, address, address, uint256);
}

interface IFactoryV3 {
    function getPool(address, address, uint24) external view returns (address);
}

interface IOracle {
    function price() external view returns (uint256);
}

interface IBal {
    function balanceOf(address) external view returns (uint256);
}

/// TEST, not real money. Replays a REAL Morpho Blue liquidation on Ethereum through MorphoShooter.
/// Real tx 0xebb37183ef85dd4fa7ba964c44b51127bc96cf111f843376674f2aac54b1a585, block 26,631,538
/// market 0x7dea3baf843210ce0a4a9e6374cea47dcd55384fb36d2d701e69b221867b39e5 (USDC loan, ONDO collateral, LLTV 62.5%)
/// borrower 0xd70e3b0c5a8c6442317fa7cfc99181787ef5d3de: repaid 2,787.963785 USDC, seized 15,463.12 ONDO.
/// We fork the block BEFORE it and let MorphoShooter do the liquidation + sale on each Uniswap V3 fee tier.
/// Run: ETH_RPC=<free archive-capable node> forge test --match-contract MorphoShooterEthFork -vv
contract MorphoShooterEthForkTest is Test {
    bytes32 constant MARKET = 0x7dea3baf843210ce0a4a9e6374cea47dcd55384fb36d2d701e69b221867b39e5;
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant ONDO = 0xfAbA6f8e4a5E8Ab82F62fe7C39859FA577269BE3;
    address constant UNI_V3 = 0x1F98431c8aD98523631AE4a59f267346ea31F984;
    address constant BORROWER = 0xd70e3b0c5A8C6442317fa7cfc99181787Ef5d3dE;
    address constant TREASURY = 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF;
    uint256 constant BLOCK_LIQ = 26_631_538;

    function setUp() public {
        string memory rpc = vm.envString("ETH_RPC");
        // price the oracle had once the update earlier in the liquidation block landed
        vm.createSelectFork(rpc, BLOCK_LIQ);
        (,, address oracle,,) = IMorphoView(MORPHO).idToMarketParams(MARKET);
        uint256 px = IOracle(oracle).price();
        vm.createSelectFork(rpc, BLOCK_LIQ - 1);
        console2.log("TEST, not real money. oracle price before:", IOracle(oracle).price());
        console2.log("oracle price at liquidation block:", px);
        vm.mockCall(oracle, abi.encodeWithSelector(IOracle.price.selector), abi.encode(px));
    }

    function params() internal view returns (MarketParams memory p) {
        (p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv) = IMorphoView(MORPHO).idToMarketParams(MARKET);
    }

    function sale(address pool) internal pure returns (MorphoShooter.Step[] memory st) {
        st = new MorphoShooter.Step[](1);
        st[0] = MorphoShooter.Step({amountIn: 0, config: 0, dex: 0, minOut: 0, native: false, pool: pool, tokenIn: ONDO, tokenOut: USDC});
    }

    function job(address pool, uint256 minProfit) internal view returns (MorphoShooter.Job memory j) {
        address[] memory b = new address[](1);
        b[0] = BORROWER;
        j = MorphoShooter.Job({params: params(), borrowers: b, sale: sale(pool), minProfit: minProfit});
    }

    function test_replay_real_eth_liquidation() public {
        MarketParams memory p = params();
        assertEq(p.loanToken, USDC);
        assertEq(p.collateralToken, ONDO);
        uint256 snap = vm.snapshotState();
        uint24[4] memory fees = [uint24(100), 500, 3000, 10000];
        uint256 ok;
        uint256 best;
        address bestPool;
        for (uint256 i; i < 4; i++) {
            address pool = IFactoryV3(UNI_V3).getPool(ONDO, USDC, fees[i]);
            if (pool == address(0)) continue;
            MorphoShooter s = new MorphoShooter(TREASURY);
            uint256 t0 = IBal(USDC).balanceOf(TREASURY);
            try s.run(job(pool, 0), 3_500e6) returns (uint256 prof) {
                ok++;
                assertEq(IBal(USDC).balanceOf(TREASURY) - t0, prof, "profit went to treasury");
                console2.log("Uniswap V3 pool", pool);
                console2.log("   profit to treasury (USDC, 6 dp):", prof);
                if (prof > best) { best = prof; bestPool = pool; }
            } catch (bytes memory err) {
                console2.log("pool reverted", pool);
                console2.logBytes(err);
            }
            vm.revertToState(snap);
        }
        console2.log("BEST profit (USDC, 6 dp), TEST not real money:", best);
        assertGt(ok, 0, "liquidation + sale worked on no pool");
    }

    /// The bot finds the profit by calling run() with an impossible minProfit: the revert must carry it.
    function test_noprofit_revert_carries_profit_for_the_bot() public {
        address pool = address(0);
        uint24[4] memory fees = [uint24(3000), 10000, 500, 100];
        for (uint256 i; i < 4 && pool == address(0); i++) pool = IFactoryV3(UNI_V3).getPool(ONDO, USDC, fees[i]);
        MorphoShooter s = new MorphoShooter(TREASURY);
        try s.run(job(pool, type(uint200).max), 3_500e6) {
            revert("must not succeed");
        } catch (bytes memory err) {
            assertEq(bytes4(err), MorphoShooter.NoProfit.selector, "bot parses NoProfit(have,want)");
            console2.log("simulated profit the bot would read (USDC, 6 dp):");
            uint256 have;
            assembly { have := mload(add(err, 36)) }
            console2.log(have);
        }
    }

    function test_healthy_borrower_skipped() public {
        MorphoShooter s = new MorphoShooter(TREASURY);
        address[] memory b = new address[](1);
        b[0] = address(0xdead);
        MorphoShooter.Job memory j = MorphoShooter.Job({
            params: params(), borrowers: b, sale: sale(IFactoryV3(UNI_V3).getPool(ONDO, USDC, 3000)), minProfit: 1
        });
        vm.expectRevert(abi.encodeWithSelector(MorphoShooter.NoProfit.selector, 0, 1));
        s.run(j, 1000e6);
    }
}
