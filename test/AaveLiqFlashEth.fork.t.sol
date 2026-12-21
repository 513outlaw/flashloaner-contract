// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

import {Test, console} from "forge-std/Test.sol";
import {AaveLiqFlashEth} from "../src/live/AaveLiqFlashEth.sol";

// TEST, not real money. Replays a REAL past Ethereum Aave V3 liquidation:
// tx 0x15ebf7bd14263dca5c23d533f8a7c49756472cf5e731484f0e8c8e6ee0df0e32, block 26,641,944
// borrower 0x2bd72F8Fb377337C9cc16dA4dD2Dd274537FfB82, debt USDT, collateral WETH.
// We fork the block BEFORE it and run our contract instead.
// Run: ETH_RPC=<free public node> forge test --match-contract AaveLiqFlashEthFork -vv
contract AaveLiqFlashEthFork is Test {
    address constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant USDT = 0xdAC17F958D2ee523a2206206994597C13D831ec7;
    address constant USER = 0x2bd72F8Fb377337C9cc16dA4dD2Dd274537FfB82;
    address constant POOL_30 = 0x4e68Ccd3E89f51C3074ca5072bbAC773960dFa36; // WETH/USDT 0.3%
    address constant POOL_05 = 0x11b815efB8f581194ae79006d24E0d814B7697F6; // WETH/USDT 0.05%

    AaveLiqFlashEth c;

    function setUp() public {
        vm.createSelectFork(vm.envString("ETH_RPC"), 26641943);
        c = new AaveLiqFlashEth();
    }

    function _job(address pool, uint8 source, uint256 amt) internal pure returns (AaveLiqFlashEth.Job memory j) {
        j = AaveLiqFlashEth.Job(WETH, USDT, USER, amt, pool, address(0), address(0), 0, source, false);
    }

    function _quote(AaveLiqFlashEth.Job memory j) internal returns (int256 p, uint256 got, uint256 out) {
        try c.quote(j) { revert("no result"); }
        catch (bytes memory r) {
            require(bytes4(r) == AaveLiqFlashEth.Result.selector, "unexpected revert");
            assembly { p := mload(add(r, 36)) got := mload(add(r, 68)) out := mload(add(r, 100)) }
        }
    }

    function test_quote_real_liquidation() public {
        uint256 amt = 375_855_252_625; // 375,855.25 USDT, same as the real tx
        console.log("TEST, not real money. block 26,641,943 (fork), real liq tx in block 26,641,944");
        uint8[2] memory srcs = [0, 1];
        address[2] memory pools = [POOL_30, POOL_05];
        for (uint256 s; s < 2; s++) {
            for (uint256 k; k < 2; k++) {
                (int256 p, uint256 got, uint256 out) = _quote(_job(pools[k], srcs[s], amt));
                console.log(s == 0 ? "source Morpho" : "source Aave");
                console.log(pools[k]);
                console.log("collateral WETH wei", got);
                console.log("USDT back (6dp)", out);
                console.logInt(p); // profit in USDT (6dp), after the flash fee and swap fee
            }
        }
    }

    function test_go_pays_owner() public {
        uint256 amt = 375_855_252_625;
        (int256 p,,) = _quote(_job(POOL_05, 0, amt));
        if (p <= 0) { console.log("no profit on this pool at this block, skipping go()"); return; }
        AaveLiqFlashEth.Job memory j = _job(POOL_05, 0, amt);
        j.minProfit = uint256(p) * 9 / 10;
        uint256 before_ = _bal(USDT, address(this));
        c.go(j);
        uint256 gain = _bal(USDT, address(this)) - before_;
        console.log("TEST, not real money. USDT profit sent to owner (6dp):", gain);
        assertGe(gain, j.minProfit);
    }

    function _bal(address t, address a) internal view returns (uint256 r) {
        (, bytes memory d) = t.staticcall(abi.encodeWithSelector(0x70a08231, a));
        r = abi.decode(d, (uint256));
    }
}
