// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

// Aave V3 liquidation with a Morpho Blue flash loan (0 fee).
// 1) flash-borrow the debt coin from Morpho
// 2) Pool.liquidationCall(collateral, debt, borrower, amount, false) -> get collateral + bonus
// 3) sell the collateral for the debt coin on one Uniswap V3 pool
// 4) repay Morpho, revert if profit < minProfit, send profit to owner
// quote(...) always reverts with Result(...) so a bot can eth_call it for free.
// NOT DEPLOYED. Deploy only with Jason's OK.

interface IERC20 { function balanceOf(address) external view returns (uint256); function approve(address, uint256) external returns (bool); }
interface IMorpho { function flashLoan(address token, uint256 assets, bytes calldata data) external; }
interface IAavePool { function liquidationCall(address collateralAsset, address debtAsset, address user, uint256 debtToCover, bool receiveAToken) external; }
interface IUniV3Pool { function token0() external view returns (address); function token1() external view returns (address); function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256); }

contract AaveLiqFlash {
    address public immutable owner;
    IMorpho public constant MORPHO = IMorpho(0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb);
    IAavePool public immutable aave;
    uint160 constant MIN_P = 4295128740;
    uint160 constant MAX_P = 1461446703485210103287273052203988822378723970341;

    struct Job { address coll; address debt; address user; uint256 amount; address uniPool; uint256 minProfit; bool quoteOnly; }

    error Result(int256 profit, uint256 collGot, uint256 debtBack);
    error NotOwner();
    error LowProfit(int256 profit);

    address private activePool;

    constructor(address aavePool) { owner = msg.sender; aave = IAavePool(aavePool); }

    function go(Job calldata j) external {
        if (msg.sender != owner) revert NotOwner();
        MORPHO.flashLoan(j.debt, j.amount, abi.encode(j));
    }

    function quote(Job calldata j) external {
        Job memory q = j; q.quoteOnly = true;
        MORPHO.flashLoan(j.debt, j.amount, abi.encode(q));
    }

    function onMorphoFlashLoan(uint256 amount, bytes calldata data) external {
        require(msg.sender == address(MORPHO));
        Job memory j = abi.decode(data, (Job));
        uint256 debtBefore = IERC20(j.debt).balanceOf(address(this)) - amount;
        uint256 collBefore = IERC20(j.coll).balanceOf(address(this));

        _approve(j.debt, address(aave), amount);
        aave.liquidationCall(j.coll, j.debt, j.user, amount, false);
        uint256 collGot = IERC20(j.coll).balanceOf(address(this)) - collBefore;

        // sell all collateral received for the debt coin
        bool zeroForOne = IUniV3Pool(j.uniPool).token0() == j.coll;
        activePool = j.uniPool;
        IUniV3Pool(j.uniPool).swap(address(this), zeroForOne, int256(collGot), zeroForOne ? MIN_P : MAX_P, "");
        activePool = address(0);

        uint256 debtNow = IERC20(j.debt).balanceOf(address(this));
        int256 profit = int256(debtNow) - int256(debtBefore) - int256(amount);
        if (j.quoteOnly) revert Result(profit, collGot, debtNow - debtBefore);
        if (profit < int256(j.minProfit)) revert LowProfit(profit);

        _approve(j.debt, address(MORPHO), amount); // Morpho pulls repayment
        _send(j.debt, owner, uint256(profit));
    }

    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata) external {
        require(msg.sender == activePool);
        IUniV3Pool p = IUniV3Pool(msg.sender);
        if (a0 > 0) _send(p.token0(), msg.sender, uint256(a0));
        if (a1 > 0) _send(p.token1(), msg.sender, uint256(a1));
    }

    function sweep(address token) external {
        if (msg.sender != owner) revert NotOwner();
        _send(token, owner, IERC20(token).balanceOf(address(this)));
    }

    // low-level calls so USDT-style tokens (no bool return) work
    function _send(address t, address to, uint256 v) internal {
        (bool ok, bytes memory r) = t.call(abi.encodeWithSelector(0xa9059cbb, to, v));
        require(ok && (r.length == 0 || abi.decode(r, (bool))));
    }
    function _approve(address t, address s, uint256 v) internal {
        (bool ok, bytes memory r) = t.call(abi.encodeWithSelector(0x095ea7b3, s, v));
        require(ok && (r.length == 0 || abi.decode(r, (bool))));
    }
}
