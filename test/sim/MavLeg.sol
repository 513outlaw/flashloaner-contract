// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;
import {IMaverickV2Pool, IERC20} from "../../src/live/MultiTokenArb.sol";
interface IMorphoF { function flashLoan(address token, uint256 assets, bytes calldata data) external; }
// Same _maverickV2 + callback code as MultiTokenArb; runs A -> B -> A inside a Morpho loan, then reverts with results.
contract MavLeg {
    error R(uint256 lent, uint256 mid, uint256 back);
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    function run(address pool, address a, address b, uint256 amt) external {
        IMorphoF(MORPHO).flashLoan(a, amt, abi.encode(pool, a, b));
    }
    function onMorphoFlashLoan(uint256 amt, bytes calldata d) external {
        (address pool, address a, address b) = abi.decode(d, (address, address, address));
        _maverickV2(pool, a, amt);
        uint256 mid = IERC20(b).balanceOf(address(this));
        _maverickV2(pool, b, mid);
        revert R(amt, mid, IERC20(a).balanceOf(address(this)));
    }
    function _maverickV2(address pool, address tIn, uint256 amountIn) private {
        bool tokenAIn = IMaverickV2Pool(pool).tokenA() == tIn;
        assembly { tstore(0, pool) tstore(1, tIn) }
        IMaverickV2Pool(pool).swap(address(this), IMaverickV2Pool.SwapParams({amount: amountIn, tokenAIn: tokenAIn, exactOutput: false, tickLimit: tokenAIn ? type(int32).max : type(int32).min}), hex"01");
        assembly { tstore(0, 0) }
    }
    function maverickV2SwapCallback(address, uint256 amountIn, uint256, bytes calldata) external {
        address pool; address tIn;
        assembly { pool := tload(0) tIn := tload(1) }
        require(msg.sender == pool && pool != address(0), "caller");
        (bool ok,) = tIn.call(abi.encodeWithSelector(0xa9059cbb, pool, amountIn)); require(ok, "pay");
    }
}
