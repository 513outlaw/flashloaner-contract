// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

/// @title InventoryExec
/// @notice Jason's own version of the rival CEX-DEX bot 0x51C72848c68a965f66FA7a88855F9f7784502a7F.
/// Like the rival, every trade is ONE swap paid from coins this contract already holds (no flash loan);
/// the other half of the trade is done on a centralized exchange by the off-chain bot.
/// Cut down from the rival's verified source: one owner instead of a role registry and multisig, no RFQ /
/// 0x / AirSwap signing, no Curve, no LP minting. Kept: operator wallets (so several txs can go out in one
/// block), pool allowlist, minOut + deadline checks, optional tip to the block builder, kill switch.
/// Fixed from the rival's code: token transfer results are checked, and the tip call is not given gas 0.
/// NOT DEPLOYED. Deploying it, funding it and sending any trade need Jason's OK first.
contract InventoryExec {
    uint160 internal constant MIN_SQRT_RATIO_PLUS_ONE = 4295128740;
    uint160 internal constant MAX_SQRT_RATIO_MINUS_ONE =
        1461446703485210103287273052203988822378723970341;

    address public immutable owner;
    bool public active = true;
    mapping(address => bool) public operators;
    mapping(address => bool) public v3Pools; // Uniswap V3 style: Uni V3, Sushi V3, Pancake V3, Slipstream
    mapping(address => bool) public v2Pairs; // Uniswap V2 style pairs

    event Swapped(address indexed pool, address tokenIn, uint256 amountIn, uint256 amountOut, uint256 tip);

    error NotOwner();
    error NotOperator();
    error Paused();
    error PoolNotAllowed();
    error Expired();
    error TooLittleOut(uint256 out, uint256 minOut);
    error TransferFailed();

    constructor(address _owner) {
        owner = _owner;
        operators[_owner] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    modifier trade(uint256 deadline) {
        if (!active) revert Paused();
        if (!operators[msg.sender]) revert NotOperator();
        if (block.timestamp > deadline) revert Expired();
        _;
    }

    receive() external payable {}

    // ---------------------------------------------------------------- admin (owner only)

    function setOperator(address who, bool on) external onlyOwner {
        operators[who] = on;
    }

    function setV3Pool(address pool, bool on) external onlyOwner {
        v3Pools[pool] = on;
    }

    function setV2Pair(address pair, bool on) external onlyOwner {
        v2Pairs[pair] = on;
    }

    function setActive(bool on) external onlyOwner {
        active = on;
    }

    /// @notice Operators (and the owner) can stop trading at once; only the owner can turn it back on.
    function kill() external {
        if (!operators[msg.sender] && msg.sender != owner) revert NotOperator();
        active = false;
    }

    /// @notice Coins only ever leave to the owner wallet.
    function withdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) {
            (bool ok,) = owner.call{value: amount}("");
            if (!ok) revert TransferFailed();
        } else {
            _transfer(token, owner, amount);
        }
    }

    // ---------------------------------------------------------------- trades (operators)

    /// @notice Sell exactly `amountIn` of one side of a V3-style pool. Reverts unless at least `minOut` comes back.
    function v3Swap(
        address pool,
        bool zeroForOne,
        uint256 amountIn,
        uint256 minOut,
        uint256 tip,
        uint256 deadline
    ) external trade(deadline) returns (uint256 amountOut) {
        if (!v3Pools[pool]) revert PoolNotAllowed();
        (int256 a0, int256 a1) = IV3Pool(pool).swap(
            address(this),
            zeroForOne,
            int256(amountIn),
            zeroForOne ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE,
            ""
        );
        amountOut = uint256(-(zeroForOne ? a1 : a0));
        if (amountOut < minOut) revert TooLittleOut(amountOut, minOut);
        _tip(tip);
        emit Swapped(pool, zeroForOne ? IV3Pool(pool).token0() : IV3Pool(pool).token1(), amountIn, amountOut, tip);
    }

    /// @notice V2-style swap. The bot works out `amountOut` from the reserves off-chain (as the rival does);
    /// the pair itself reverts if it asks for too much, and `minOut` guards the price.
    function v2Swap(
        address pair,
        address tokenIn,
        uint256 amountIn,
        uint256 amountOut,
        uint256 minOut,
        uint256 tip,
        uint256 deadline
    ) external trade(deadline) {
        if (!v2Pairs[pair]) revert PoolNotAllowed();
        if (amountOut < minOut) revert TooLittleOut(amountOut, minOut);
        _transfer(tokenIn, pair, amountIn);
        bool inIs0 = IV2Pair(pair).token0() == tokenIn;
        IV2Pair(pair).swap(inIs0 ? 0 : amountOut, inIs0 ? amountOut : 0, address(this), "");
        _tip(tip);
        emit Swapped(pair, tokenIn, amountIn, amountOut, tip);
    }

    /// @dev Uniswap V3, Sushi V3 and Aerodrome Slipstream all call this name.
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata) external {
        _payPool(amount0Delta, amount1Delta);
    }

    /// @dev PancakeSwap V3 uses its own callback name.
    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata) external {
        _payPool(amount0Delta, amount1Delta);
    }

    function _payPool(int256 amount0Delta, int256 amount1Delta) internal {
        if (!v3Pools[msg.sender]) revert PoolNotAllowed();
        if (amount0Delta > 0) _transfer(IV3Pool(msg.sender).token0(), msg.sender, uint256(amount0Delta));
        else _transfer(IV3Pool(msg.sender).token1(), msg.sender, uint256(amount1Delta));
    }

    function _tip(uint256 tip) internal {
        if (tip == 0) return;
        (bool ok,) = block.coinbase.call{value: tip}("");
        if (!ok) revert TransferFailed();
    }

    function _transfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory r) = token.call(abi.encodeWithSelector(0xa9059cbb, to, amount));
        if (!ok || (r.length != 0 && !abi.decode(r, (bool)))) revert TransferFailed();
    }
}

interface IV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data)
        external
        returns (int256 amount0, int256 amount1);
}

interface IV2Pair {
    function token0() external view returns (address);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}
