// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;
// Placed at a fake address with eth_call state override. quote() runs the real pool swap and the callback
// reverts with the pool's own deltas, so nothing is paid and nothing is deployed.
interface IP { function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256); }
contract QuoteProbe {
    error D(int256 a0, int256 a1);
    function quote(address pool, bool zeroForOne, int256 amountIn) external returns (int256, int256) {
        try IP(pool).swap(address(this), zeroForOne, amountIn,
            zeroForOne ? 4295128740 : 1461446703485210103287273052203988822378723970341, "") {} catch (bytes memory r) {
            assembly { revert(add(r, 32), mload(r)) }
        }
        return (0, 0);
    }
    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata) external pure { revert D(a0, a1); }
    function pancakeV3SwapCallback(int256 a0, int256 a1, bytes calldata) external pure { revert D(a0, a1); }
}
