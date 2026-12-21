// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// Jason's idea (Dec 21): one transaction that
///   1. flash-borrows BOTH coins of a Uniswap V3-style pair from Morpho (0 fee),
///   2. adds that money as liquidity to pool A and/or pool B, each in a narrow band around its price,
///   3. buys in pool A, sells in pool B,
///   4. pulls the liquidity (and the fees it earned) out of both pools,
///   5. squares up any coin it is short (exact-output swap in pool B),
///   6. repays both loans and keeps the profit, or reverts if profit < minProfit.
/// quote() runs the same steps and always reverts with Result(...) so it can be priced with eth_call.
/// TEST, not deployed. Deploying and sending need Jason's OK.

interface IERC20 {
    function transfer(address, uint256) external;   // no bool: USDT returns nothing; checked in _tok()
    function approve(address, uint256) external;
    function balanceOf(address) external view returns (uint256);
}

interface IMorpho {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface IV3Pool {
    function slot0() external view returns (uint160, int24, uint16, uint16, uint16, uint8, bool);
    function liquidity() external view returns (uint128);
    function tickSpacing() external view returns (int24);
    function token0() external view returns (address);
    function token1() external view returns (address);
    function mint(address, int24, int24, uint128, bytes calldata) external returns (uint256, uint256);
    function burn(int24, int24, uint128) external returns (uint256, uint256);
    function collect(address, int24, int24, uint128, uint128) external returns (uint128, uint128);
    function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256);
}

contract LiqAddArb {
    IMorpho public constant MORPHO = IMorpho(0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb);
    uint160 internal constant MIN_P = 4295128740;
    uint160 internal constant MAX_P = 1461446703485210103287273052203988822378723970341;

    address public immutable owner;
    address public treasury;

    struct P {
        address poolA;      // pool that gets the liquidity and the first swap
        address poolB;      // pool for the second swap (and the square-up)
        bool buy1;          // true: spend token0 in A to buy token1; false: the reverse
        uint256 amountIn;   // size of the first swap, in the coin spent
        uint256 liqPctA;    // liquidity added in A = liqPctA % of pool A's current in-range liquidity (0 = none)
        uint256 liqPctB;    // liquidity added in B = liqPctB % of pool B's current in-range liquidity (0 = none)
        int24 width;        // band = +-width tick spacings around the price
        uint256 borrow0;    // token0 flash-borrowed (must cover amountIn if buy1 and the mint)
        uint256 borrow1;    // token1 flash-borrowed
        bool profitIn1;     // count profit in token1 (else token0)
        uint256 minProfit;  // revert unless profit >= this (in the profit coin)
        bool back;          // also do the flop: after A->B, buy again in B and sell in A (2 buys, 4 swaps, same tx)
    }

    error Result(int256 profit, int256 d0, int256 d1, uint256 lp0, uint256 lp1);
    error NoProfit(int256 profit);
    error NotOwner();
    error BadCaller();

    // transient run state (one run at a time)
    address private t0;
    address private t1;
    address private activePool;
    bool private quoting;

    constructor(address treasury_) {
        owner = msg.sender;
        treasury = treasury_;
    }

    function setTreasury(address t) external {
        if (msg.sender != owner) revert NotOwner();
        treasury = t;
    }

    function go(P calldata p) external {
        if (msg.sender != owner) revert NotOwner();
        _start(p);
    }

    /// Always reverts with Result(...). Use with eth_call.
    function quote(P calldata p) external {
        quoting = true;
        _start(p);
    }

    function _start(P calldata p) internal {
        t0 = IV3Pool(p.poolA).token0();
        t1 = IV3Pool(p.poolA).token1();
        MORPHO.flashLoan(t0, p.borrow0, abi.encode(uint8(1), p));
    }

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO)) revert BadCaller();
        (uint8 stage, P memory p) = abi.decode(data, (uint8, P));
        if (stage == 1) {
            MORPHO.flashLoan(t1, p.borrow1, abi.encode(uint8(2), p));
            _tok(t0, abi.encodeCall(IERC20.approve, (address(MORPHO), assets))); // Morpho pulls token0 back after this returns
        } else {
            _trade(p);
            _tok(t1, abi.encodeCall(IERC20.approve, (address(MORPHO), assets)));
        }
    }

    function _trade(P memory p) internal {
        uint256 s0 = IERC20(t0).balanceOf(address(this));
        uint256 s1 = IERC20(t1).balanceOf(address(this));
        int24 lo;
        int24 hi;
        uint128 L;
        uint256 lp0;
        uint256 lp1;
        // 1. add liquidity in A and in B (each pool gets its own band around its own price)
        (lo, hi, L, lp0, lp1) = _add(p.poolA, p.width, p.liqPctA);
        (int24 loB, int24 hiB, uint128 LB, uint256 b0, uint256 b1) = _add(p.poolB, p.width, p.liqPctB);
        lp0 += b0;
        lp1 += b1;
        // 2. buy in A
        activePool = p.poolA;
        (int256 a0, int256 a1) = IV3Pool(p.poolA).swap(address(this), p.buy1, int256(p.amountIn), p.buy1 ? MIN_P : MAX_P, "");
        uint256 got = uint256(-(p.buy1 ? a1 : a0));
        // 3. sell in B
        activePool = p.poolB;
        (a0, a1) = IV3Pool(p.poolB).swap(address(this), !p.buy1, int256(got), p.buy1 ? MAX_P : MIN_P, "");
        if (p.back) {
            // 3b. flop: spend what came back from B to buy again in B, then sell that in A
            uint256 back_ = uint256(-(p.buy1 ? a0 : a1));
            (a0, a1) = IV3Pool(p.poolB).swap(address(this), p.buy1, int256(back_), p.buy1 ? MIN_P : MAX_P, "");
            got = uint256(-(p.buy1 ? a1 : a0));
            activePool = p.poolA;
            IV3Pool(p.poolA).swap(address(this), !p.buy1, int256(got), p.buy1 ? MAX_P : MIN_P, "");
        }
        // 4. pull our liquidity (plus the fees it earned) out of A and B
        _remove(p.poolA, lo, hi, L);
        _remove(p.poolB, loB, hiB, LB);
        // 5. square up in B: bring the NON-profit coin back to exactly zero, so all gain or loss
        //    lands in the profit coin (that is what is left after both loans are repaid)
        int256 d0 = int256(IERC20(t0).balanceOf(address(this))) - int256(s0);
        int256 d1 = int256(IERC20(t1).balanceOf(address(this))) - int256(s1);
        activePool = p.poolB;
        if (p.profitIn1) {
            if (d0 < 0) IV3Pool(p.poolB).swap(address(this), false, d0, MAX_P, "");       // buy exactly -d0 token0 with token1
            else if (d0 > 0) IV3Pool(p.poolB).swap(address(this), true, d0, MIN_P, "");   // sell the extra token0 for token1
        } else {
            if (d1 < 0) IV3Pool(p.poolB).swap(address(this), true, d1, MIN_P, "");        // buy exactly -d1 token1 with token0
            else if (d1 > 0) IV3Pool(p.poolB).swap(address(this), false, d1, MAX_P, "");  // sell the extra token1 for token0
        }
        d0 = int256(IERC20(t0).balanceOf(address(this))) - int256(s0);
        d1 = int256(IERC20(t1).balanceOf(address(this))) - int256(s1);
        int256 profit = p.profitIn1 ? d1 : d0;
        if (quoting) revert Result(profit, d0, d1, lp0, lp1);
        if (profit < int256(p.minProfit) || d0 < 0 || d1 < 0) revert NoProfit(profit);
        if (d0 > 0) _tok(t0, abi.encodeCall(IERC20.transfer, (treasury, uint256(d0))));
        if (d1 > 0) _tok(t1, abi.encodeCall(IERC20.transfer, (treasury, uint256(d1))));
        activePool = address(0);
    }

    function _add(address pool, int24 width, uint256 pct)
        internal
        returns (int24 lo, int24 hi, uint128 L, uint256 a0, uint256 a1)
    {
        if (pct == 0) return (0, 0, 0, 0, 0);
        (lo, hi) = _band(pool, width);
        L = uint128(uint256(IV3Pool(pool).liquidity()) * pct / 100);
        activePool = pool;
        (a0, a1) = IV3Pool(pool).mint(address(this), lo, hi, L, "");
    }

    function _remove(address pool, int24 lo, int24 hi, uint128 L) internal {
        if (L == 0) return;
        IV3Pool(pool).burn(lo, hi, L);
        IV3Pool(pool).collect(address(this), lo, hi, type(uint128).max, type(uint128).max);
    }

    function _band(address pool, int24 width) internal view returns (int24 lo, int24 hi) {
        (, int24 tick,,,,,) = IV3Pool(pool).slot0();
        int24 sp = IV3Pool(pool).tickSpacing();
        int24 base = tick / sp * sp;
        if (tick < 0 && tick % sp != 0) base -= sp;
        lo = base - width * sp;
        hi = base + (width + 1) * sp;
    }

    function uniswapV3MintCallback(uint256 a0, uint256 a1, bytes calldata) external {
        if (msg.sender != activePool) revert BadCaller();
        if (a0 > 0) _tok(t0, abi.encodeCall(IERC20.transfer, (msg.sender, a0)));
        if (a1 > 0) _tok(t1, abi.encodeCall(IERC20.transfer, (msg.sender, a1)));
    }

    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external {
        if (msg.sender != activePool) revert BadCaller();
        if (d0 > 0) _tok(t0, abi.encodeCall(IERC20.transfer, (msg.sender, uint256(d0))));
        if (d1 > 0) _tok(t1, abi.encodeCall(IERC20.transfer, (msg.sender, uint256(d1))));
    }

    /// token call that works for USDT-style tokens (no return value) and normal ones (return true)
    function _tok(address t, bytes memory data) internal {
        (bool ok, bytes memory r) = t.call(data);
        require(ok && (r.length == 0 || abi.decode(r, (bool))), "TOKEN");
    }
}
