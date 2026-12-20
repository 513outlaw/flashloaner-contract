// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import {InventoryExec} from "../../src/live/InventoryExec.sol";

interface IWETH {
    function deposit() external payable;
    function transfer(address, uint256) external returns (bool);
}

interface IPair {
    function getReserves() external view returns (uint112, uint112, uint32);
    function token0() external view returns (address);
}

/// eth_call-only check (no deploy): send this creation code with value = 3 ETH and no `to`.
/// It deploys InventoryExec in memory, funds it with WETH and ETH, runs one V3 swap, one Slipstream swap and
/// one V2 swap (each with a small builder tip) and reverts with the amounts received.
contract InventoryExecSim {
    error Out(uint256 usdcFromV3, uint256 wbtcFromSlipstream, uint256 mogFromV2, uint256 ethLeftAfterTips);

    address constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant UNI_USDC_WETH = 0xE0554a476A092703abdB3Ef35c80e0D76d32939F; // token0 USDC, token1 WETH
    address constant SLIP_WBTC_WETH = 0x4650FF4fE74407859219C8eB9Ce5cffC91C7988D; // token0 WBTC, token1 WETH
    address constant V2_MOG_WETH = 0xc2eaB7d33d3cB97692eCB231A5D0e4A649Cb539d;

    constructor() payable {
        InventoryExec ex = new InventoryExec(address(this));
        ex.setV3Pool(UNI_USDC_WETH, true);
        ex.setV3Pool(SLIP_WBTC_WETH, true);
        ex.setV2Pair(V2_MOG_WETH, true);
        IWETH(WETH).deposit{value: 2.97 ether}();
        IWETH(WETH).transfer(address(ex), 2.97 ether);
        (bool ok,) = address(ex).call{value: 0.03 ether}("");
        require(ok);
        uint256 dl = block.timestamp + 60;
        uint256 a = ex.v3Swap(UNI_USDC_WETH, false, 1 ether, 1, 0.01 ether, dl);
        uint256 b = ex.v3Swap(SLIP_WBTC_WETH, false, 1 ether, 1, 0.01 ether, dl);
        (uint112 r0, uint112 r1,) = IPair(V2_MOG_WETH).getReserves();
        bool wethIs0 = IPair(V2_MOG_WETH).token0() == WETH;
        (uint256 rin, uint256 rout) = wethIs0 ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
        uint256 inAmt = 0.97 ether;
        uint256 c = (inAmt * 997 * rout) / (rin * 1000 + inAmt * 997);
        ex.v2Swap(V2_MOG_WETH, WETH, inAmt, c, c, 0.01 ether, dl);
        revert Out(a, b, c, address(ex).balance);
    }
}
