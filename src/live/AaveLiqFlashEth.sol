// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

// Ethereum Aave V3 liquidation with a flash loan.
// 1) flash-borrow the debt coin: Morpho Blue (0 fee) or Aave flashLoanSimple (0.05%) when Morpho is short
// 2) Pool.liquidationCall(coll, debt, user, amount, false) -> collateral + bonus
// 3) sell the collateral for the debt coin on one Uniswap V3 pool, or two pools (coll -> mid -> debt)
// 4) repay, revert if profit < minProfit, send profit to owner
// quote(...) always reverts with Result(...) so a bot can eth_call it for free.
// NOT DEPLOYED. Deploy only with Jason's OK.

interface IERC20 { function balanceOf(address) external view returns (uint256); }
interface IMorpho { function flashLoan(address token, uint256 assets, bytes calldata data) external; }
interface IAavePool {
    function liquidationCall(address collateralAsset, address debtAsset, address user, uint256 debtToCover, bool receiveAToken) external;
    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16 ref) external;
}
interface IUniV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256);
}

contract AaveLiqFlashEth {
    address public immutable owner;
    IMorpho public constant MORPHO = IMorpho(0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb);
    IAavePool public constant AAVE = IAavePool(0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2);
    uint160 constant MIN_P = 4295128740;
    uint160 constant MAX_P = 1461446703485210103287273052203988822378723970341;

    // source: 0 = Morpho (fee 0), 1 = Aave flashLoanSimple (fee 0.05%)
    // pool2 = address(0) for a single-pool sale; mid is the coin between pool1 and pool2
    struct Job {
        address coll; address debt; address user; uint256 amount;
        address pool1; address pool2; address mid;
        uint256 minProfit; uint8 source; bool quoteOnly;
    }

    error Result(int256 profit, uint256 collGot, uint256 debtOut);
    error NotOwner();
    error LowProfit(int256 profit);

    address private activePool;
    bytes32 private jobHash; // set only while a loan we started is in flight

    constructor() { owner = msg.sender; }

    function go(Job calldata j) external { if (msg.sender != owner) revert NotOwner(); _start(j, false); }
    function quote(Job calldata j) external { _start(j, true); }

    function _start(Job memory j, bool q) internal {
        j.quoteOnly = q;
        bytes memory d = abi.encode(j);
        jobHash = keccak256(d);
        if (j.source == 0) MORPHO.flashLoan(j.debt, j.amount, d);
        else AAVE.flashLoanSimple(address(this), j.debt, j.amount, d, 0);
        jobHash = 0;
    }

    function onMorphoFlashLoan(uint256 amount, bytes calldata data) external {
        require(msg.sender == address(MORPHO) && keccak256(data) == jobHash);
        Job memory j = abi.decode(data, (Job));
        _run(j, amount);
        _approve(j.debt, address(MORPHO), amount);
    }

    function executeOperation(address, uint256 amount, uint256 premium, address initiator, bytes calldata data) external returns (bool) {
        require(msg.sender == address(AAVE) && initiator == address(this) && keccak256(data) == jobHash);
        Job memory j = abi.decode(data, (Job));
        _run(j, amount + premium);
        _approve(j.debt, address(AAVE), amount + premium);
        return true;
    }

    function _run(Job memory j, uint256 owed) internal {
        uint256 debtBefore = IERC20(j.debt).balanceOf(address(this)) - j.amount;
        uint256 collBefore = IERC20(j.coll).balanceOf(address(this));
        _approve(j.debt, address(AAVE), j.amount);
        AAVE.liquidationCall(j.coll, j.debt, j.user, j.amount, false);
        uint256 collGot = IERC20(j.coll).balanceOf(address(this)) - collBefore;

        if (j.pool2 == address(0)) {
            _sell(j.pool1, j.coll, collGot);
        } else {
            uint256 m0 = IERC20(j.mid).balanceOf(address(this));
            _sell(j.pool1, j.coll, collGot);
            _sell(j.pool2, j.mid, IERC20(j.mid).balanceOf(address(this)) - m0);
        }
        uint256 debtNow = IERC20(j.debt).balanceOf(address(this));
        int256 profit = int256(debtNow) - int256(debtBefore) - int256(owed);
        if (j.quoteOnly) revert Result(profit, collGot, debtNow - debtBefore);
        if (profit < int256(j.minProfit) || profit < 0) revert LowProfit(profit);
        _send(j.debt, owner, uint256(profit)); // the rest (owed) is pulled by the lender
    }

    function _sell(address pool, address tokenIn, uint256 amt) internal {
        bool zeroForOne = IUniV3Pool(pool).token0() == tokenIn;
        activePool = pool;
        IUniV3Pool(pool).swap(address(this), zeroForOne, int256(amt), zeroForOne ? MIN_P : MAX_P, "");
        activePool = address(0);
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

    // low-level calls so USDT-style tokens (no bool return, approve needs 0 first) work
    function _send(address t, address to, uint256 v) internal {
        (bool ok, bytes memory r) = t.call(abi.encodeWithSelector(0xa9059cbb, to, v));
        require(ok && (r.length == 0 || abi.decode(r, (bool))));
    }
    function _approve(address t, address s, uint256 v) internal {
        t.call(abi.encodeWithSelector(0x095ea7b3, s, 0)); // USDT: reset first, ignore result
        (bool ok, bytes memory r) = t.call(abi.encodeWithSelector(0x095ea7b3, s, v));
        require(ok && (r.length == 0 || abi.decode(r, (bool))));
    }
}
