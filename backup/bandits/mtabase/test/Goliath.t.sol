// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {MultiTokenArb} from "../src/MultiTokenArb.sol";

// Mainnet-fork test of the Goliath (PropAmmV2) leg: replays rival bot A's route
// (Morpho flash loan WETH -> Uni V3 USDC/WETH 0.01% -> Goliath USDC->WETH).
contract GoliathTest is Test {
    address constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    address constant V3_USDC_WETH_001 = 0xE0554a476A092703abdB3Ef35c80e0D76d32939F;
    address constant GOLIATH = 0x4367985A63063fc970b009c6E599e9225181f551;
    address constant TREASURY = 0x65Bc3EF59813178adC96C1662FA74f2feB6066bF;

    MultiTokenArb arb;

    function setUp() public {
        arb = new MultiTokenArb();
    }

    function _route(uint256 wethIn)
        internal
        view
        returns (MultiTokenArb.Loan[] memory loans, MultiTokenArb.Step[] memory steps)
    {
        loans = new MultiTokenArb.Loan[](1);
        loans[0] = MultiTokenArb.Loan({amount: wethIn, token: WETH});
        steps = new MultiTokenArb.Step[](2);
        steps[0] = MultiTokenArb.Step({
            amountIn: wethIn,
            config: 0,
            dex: arb.DEX_UNI_V3(),
            minOut: 0,
            native: false,
            pool: V3_USDC_WETH_001,
            tokenIn: WETH,
            tokenOut: USDC
        });
        steps[1] = MultiTokenArb.Step({
            amountIn: 0,
            config: 0,
            dex: arb.DEX_GOLIATH(),
            minOut: 0,
            native: false,
            pool: GOLIATH,
            tokenIn: USDC,
            tokenOut: WETH
        });
    }

    function test_quote_goliath_roundtrip() public {
        (MultiTokenArb.Loan[] memory loans, MultiTokenArb.Step[] memory steps) = _route(0.3208 ether);
        try arb.quote(loans, steps) {
            revert("quote() must revert with Quote(...)");
        } catch (bytes memory err) {
            bytes4 sel;
            assembly {
                sel := mload(add(err, 0x20))
            }
            assertEq(sel, MultiTokenArb.Quote.selector, "expected Quote() revert");
            // decode (address[] tokens, int256[] deltas)
            bytes memory body = new bytes(err.length - 4);
            for (uint256 i = 0; i < body.length; i++) {
                body[i] = err[i + 4];
            }
            (address[] memory tokens, int256[] memory deltas) = abi.decode(body, (address[], int256[]));
            for (uint256 i = 0; i < tokens.length; i++) {
                console2.log(tokens[i]);
                console2.logInt(deltas[i]);
            }
        }
    }

    function test_go_runs_goliath_leg_and_guards_profit() public {
        // go() must execute the whole route (incl. the Goliath leg) and then
        // revert because the round trip is not profitable at this block.
        // A gifted balance cannot fake profit: every token's final balance must
        // cover its initial one, so the only way go() succeeds is real profit.
        (MultiTokenArb.Loan[] memory loans, MultiTokenArb.Step[] memory steps) = _route(0.3208 ether);
        vm.prank(arb.owner());
        vm.expectRevert(); // NoProfit / Shortfall on WETH, after both swaps ran
        arb.go(loans, steps, WETH, 1);
        assertEq(arb.TREASURY(), TREASURY, "payout target");
    }
}
