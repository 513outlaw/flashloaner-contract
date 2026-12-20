// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;
interface IERC20L { function balanceOf(address) external view returns (uint256); function transfer(address, uint256) external returns (bool); }
interface IMorphoL { function flashLoan(address token, uint256 assets, bytes calldata data) external; }
interface IV3L { function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256); }
interface IPropAMM { function swap(address, address, uint256, uint256, address, uint256) external returns (uint256); }
/// Same PropAMM leg (dex 8) and Uni V3 leg as MultiTokenArb. Morpho loan of WETH, then
/// propFirst=false: WETH -> USDC on V3, USDC -> WETH on PropAMM; true: the reverse. Returns WETH gained per size.
contract PropLeg {
    error R(int256 gained);
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
    address constant USDC = 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48;
    function run(address prop, address v3, uint256[] calldata sizes) external returns (int256[] memory out) {
        out = new int256[](sizes.length * 2);
        for (uint256 i; i < sizes.length * 2; ++i) {
            try this.one(prop, v3, sizes[i % sizes.length], i >= sizes.length) {} catch (bytes memory r) {
                if (r.length == 36 && bytes4(r) == R.selector) { int256 g; assembly { g := mload(add(r, 36)) } out[i] = g; }
                else out[i] = type(int256).min;
            }
        }
    }
    function one(address prop, address v3, uint256 amt, bool propFirst) external {
        IMorphoL(MORPHO).flashLoan(WETH, amt, abi.encode(prop, v3, propFirst));
    }
    function onMorphoFlashLoan(uint256 amt, bytes calldata d) external {
        (address prop, address v3, bool propFirst) = abi.decode(d, (address, address, bool));
        if (propFirst) { _prop(prop, WETH, USDC, amt); _v3(v3, USDC, WETH, IERC20L(USDC).balanceOf(address(this))); }
        else { _v3(v3, WETH, USDC, amt); _prop(prop, USDC, WETH, IERC20L(USDC).balanceOf(address(this))); }
        revert R(int256(IERC20L(WETH).balanceOf(address(this))) - int256(amt));
    }
    function _prop(address pool, address tIn, address tOut, uint256 amountIn) private {
        IERC20L(tIn).transfer(pool, amountIn);
        IPropAMM(pool).swap(tIn, tOut, amountIn, 0, address(this), block.timestamp);
    }
    function _v3(address pool, address tIn, address tOut, uint256 amountIn) private {
        bool z = tIn < tOut;
        assembly { tstore(0, pool) }
        IV3L(pool).swap(address(this), z, int256(amountIn), z ? 4295128740 : 1461446703485210103287273052203988822378723970341, "");
    }
    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external {
        address pool; assembly { pool := tload(0) }
        require(msg.sender == pool);
        if (d0 > 0) IERC20L(USDC).transfer(msg.sender, uint256(d0)); // token0 = USDC
        if (d1 > 0) IERC20L(WETH).transfer(msg.sender, uint256(d1));
    }
}
