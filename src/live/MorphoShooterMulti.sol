// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// MorphoShooterMulti: Morpho Blue liquidator that can SELL the seized collateral on ANY venue.
///
/// One transaction:
///   1. flash-borrow the loan token from Morpho (0 fee)
///   2. liquidate each borrower (repay all shares; if that seizes more than they hold, seize all they hold)
///   3. sell the seized collateral back to the loan token with a list of swap steps (multi-hop), each step
///      on any of: Uni V3 / Sushi V3 / Pancake V3 (0), Uni V4 (1), Ekubo (2), Uni V2 / Sushi V2 (3), Fluid (4),
///      Curve (5), Balancer V2 (6), Maverick V2 (7), PropAMM (8)
///   4. Morpho pulls the flash loan back
///   5. REVERT unless profit >= minProfit (a miss costs gas only); profit goes straight to the treasury
/// The swap engine is copied unchanged from MultiTokenArb.sol. Owner = deployer; operators may fire.
/// Ethereum (chain 1) and Base (8453). No keys here. Not audited. NOT deployed.

interface IMorphoFull {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
    function liquidate(MarketParams memory marketParams, address borrower, uint256 seizedAssets, uint256 repaidShares, bytes memory data)
        external
        returns (uint256, uint256);
    function position(bytes32 id, address user) external view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral);
    function accrueInterest(MarketParams memory marketParams) external;
}

struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function allowance(address, address) external view returns (uint256);
}

interface IWETH {
    function deposit() external payable;
    function withdraw(uint256) external;
}

interface IUniV3Pool {
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data)
        external
        returns (int256 amount0, int256 amount1);
}

interface IUniV2Pair {
    function getReserves() external view returns (uint112, uint112, uint32);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

interface IFluidDex {
    function swapIn(bool swap0to1, uint256 amountIn, uint256 amountOutMin, address to)
        external
        payable
        returns (uint256 amountOut);
}

struct SingleSwap {
    bytes32 poolId;
    uint8 kind;
    address assetIn;
    address assetOut;
    uint256 amount;
    bytes userData;
}

struct FundManagement {
    address sender;
    bool fromInternalBalance;
    address payable recipient;
    bool toInternalBalance;
}

struct PoolKey {
    address currency0;
    address currency1;
    uint24 fee;
    int24 tickSpacing;
    address hooks;
}

struct SwapParams {
    bool zeroForOne;
    int256 amountSpecified;
    uint160 sqrtPriceLimitX96;
}

interface IPoolManager {
    function unlock(bytes calldata data) external returns (bytes memory);
    function swap(PoolKey memory key, SwapParams memory params, bytes calldata hookData) external returns (int256);
    function sync(address currency) external;
    function settle() external payable returns (uint256);
    function take(address currency, address to, uint256 amount) external;
}

interface IMaverickV2Pool {
    struct SwapParams {
        uint256 amount;
        bool tokenAIn;
        bool exactOutput;
        int32 tickLimit;
    }

    function tokenA() external view returns (address);
    function swap(address recipient, SwapParams memory params, bytes calldata data)
        external
        returns (uint256 amountIn, uint256 amountOut);
}

/// Proprietary market-maker AMM (GoliathAMM and others on the PropAMM router standard). Push payment:
/// send tokenIn to the AMM first, then call swap. Only live in blocks where its maker posted a price.
interface IPropAMM {
    function swap(address tokenIn, address tokenOut, uint256 amountIn, uint256 minAmountOut, address recipient, uint256 deadline)
        external
        returns (uint256 amountOut);
}

contract MorphoShooterMulti {
    address public immutable WETH;
    address public constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address public immutable V4_POOL_MANAGER;
    address public constant EKUBO_CORE = 0x00000000000014aA86C5d3c41765bb24e11bd701;
    address constant FLUID_ETH = 0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE;
    uint160 constant MIN_SQRT_PRICE = 4295128739;
    uint160 constant MAX_SQRT_PRICE = 1461446703485210103287273052203988822378723970342;
    uint96 constant EKUBO_MIN_SQRT_RATIO = 4611797791050542631;
    uint96 constant EKUBO_MAX_SQRT_RATIO = 79227682466138141934206691491;
    uint8 public constant DEX_UNI_V3 = 0;
    uint8 public constant DEX_UNI_V4 = 1;
    uint8 public constant DEX_EKUBO = 2;
    uint8 public constant DEX_UNI_V2 = 3;
    uint8 public constant DEX_FLUID = 4;
    uint8 public constant DEX_CURVE = 5;
    uint8 public constant DEX_BALANCER_V2 = 6;
    uint8 public constant DEX_MAVERICK_V2 = 7;
    uint8 public constant DEX_PROP_AMM = 8;
    address public constant BALANCER_V2_VAULT = 0xBA12222222228d8Ba445958a75a0704d566BF2C8;

    /// One swap. (Fields in alphabetical order so the script can read them from JSON.)
    struct Step {
        uint256 amountIn; // exact amount to sell; 0 = sell the whole balance of tokenIn
        /// DEX settings:
        ///   Uni V4: fee | (tickSpacing << 24)   e.g. 0.05% ts 10 = 500 | (10 << 24)
        ///   Ekubo:  the pool's 32-byte config (fee, tick spacing, extension)
        ///   Uni V2: fee in millionths (0 = 3000 = 0.3%)
        ///   Uni V3, Fluid: unused (0)
        ///   Curve:  i | (j << 8) | (kind << 16); kind 0 = exchange(int128,int128,..) (stableswap),
        ///           kind 1 = exchange(uint256,uint256,..) (crypto pools). i/j = coin indexes in the pool.
        ///   Balancer V2: the 32-byte poolId
        bytes32 config;
        uint8 dex; // 0 Uni V3, 1 Uni V4, 2 Ekubo, 3 Uni V2/Sushi, 4 Fluid, 5 Curve, 6 Balancer V2, 7 Maverick V2, 8 PropAMM (pool = the AMM, e.g. GoliathAMM)
        uint256 minOut; // revert if this step gives less (0 = no limit; the final profit check still applies)
        bool native; // the pool holds native ETH instead of WETH (contract wraps/unwraps for you)
        address pool; // Uni V3 pool / V2 pair / Fluid pool address; Uni V4 hooks address; Ekubo: unused
        address tokenIn; // ERC20 sold (use WETH for ETH)
        address tokenOut; // ERC20 bought (use WETH for ETH)
    }

    /// One liquidation job. `sale` runs in order from collateral to loan token (amountIn 0 = whole balance).
    struct Job {
        MarketParams params;
        address[] borrowers;
        Step[] sale;
        uint256 minProfit; // loan-token units after repaying the flash loan
    }

    address public owner;
    address public treasury;
    mapping(address => bool) public operators;

    error NotOwner();
    error NotOperator();
    error BadCaller();
    error Reentry();
    error BadDex(uint8 dex);
    error StepShort(uint256 step, uint256 got, uint256 minOut);
    error NoProfit(uint256 have, uint256 want);
    error UnknownChain(uint256 chainId);

    uint256 private _lock = 1;
    bytes32 private _pendingHash;

    event Liquidated(address indexed borrower, uint256 repaidAssets, uint256 seizedAssets);
    event Skipped(address indexed borrower);
    event Done(uint256 profit);

    constructor(address treasury_) {
        owner = msg.sender;
        treasury = treasury_;
        operators[msg.sender] = true;
        if (block.chainid == 1) {
            WETH = 0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2;
            V4_POOL_MANAGER = 0x000000000004444c5dc75cB358380D2e3dE08A90;
        } else if (block.chainid == 8453) {
            WETH = 0x4200000000000000000000000000000000000006;
            V4_POOL_MANAGER = 0x498581fF718922c3f8e6A244956aF099B2652b2b;
        } else {
            revert UnknownChain(block.chainid);
        }
    }

    receive() external payable {}

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    function setOperator(address who, bool ok) external onlyOwner {
        operators[who] = ok;
    }

    function setTreasury(address t) external onlyOwner {
        treasury = t;
    }

    /// `flashAmount`: loan tokens to borrow, enough to repay all the debt being liquidated.
    function run(Job calldata job, uint256 flashAmount) external returns (uint256 profit) {
        if (!operators[msg.sender]) revert NotOperator();
        if (_lock != 1) revert Reentry();
        _lock = 2;
        bytes memory data = abi.encode(job);
        _pendingHash = keccak256(data);
        address loanTok = job.params.loanToken;
        if (address(this).balance > 0) IWETH(WETH).deposit{value: address(this).balance}();
        uint256 before = IERC20(loanTok).balanceOf(address(this));
        IMorphoFull(MORPHO).flashLoan(loanTok, flashAmount, data);
        uint256 after_ = IERC20(loanTok).balanceOf(address(this));
        profit = after_ > before ? after_ - before : 0;
        if (profit < job.minProfit) revert NoProfit(profit, job.minProfit);
        _pendingHash = bytes32(0);
        _lock = 1;
        if (profit > 0 && treasury != address(0)) _transfer(loanTok, treasury, profit);
        emit Done(profit);
    }

    function onMorphoFlashLoan(uint256, bytes calldata data) external {
        if (msg.sender != MORPHO || keccak256(data) != _pendingHash) revert BadCaller();
        Job memory job = abi.decode(data, (Job));
        _approveIfNeeded(job.params.loanToken, MORPHO, type(uint256).max);
        bytes32 id = keccak256(abi.encode(job.params));
        IMorphoFull(MORPHO).accrueInterest(job.params);

        for (uint256 i = 0; i < job.borrowers.length; i++) {
            (, uint128 shares, uint128 coll) = IMorphoFull(MORPHO).position(id, job.borrowers[i]);
            if (shares == 0 || coll == 0) {
                emit Skipped(job.borrowers[i]);
                continue;
            }
            try IMorphoFull(MORPHO).liquidate(job.params, job.borrowers[i], 0, shares, "") returns (uint256 seized, uint256 repaid) {
                emit Liquidated(job.borrowers[i], repaid, seized);
            } catch {
                try IMorphoFull(MORPHO).liquidate(job.params, job.borrowers[i], coll, 0, "") returns (uint256 seized, uint256 repaid) {
                    emit Liquidated(job.borrowers[i], repaid, seized);
                } catch {
                    emit Skipped(job.borrowers[i]);
                }
            }
        }
        for (uint256 i; i < job.sale.length; ++i) _swap(i, job.sale[i]);
    }

    function sweep(address token) external onlyOwner {
        if (token == address(0)) {
            (bool ok,) = owner.call{value: address(this).balance}("");
            require(ok);
        } else {
            _transfer(token, owner, IERC20(token).balanceOf(address(this)));
        }
    }

    // ------------------------------------------------------------------------------------ swaps (copied from MultiTokenArb)

    // ------------------------------------------------------------------------------------ swaps

    function _swap(uint256 idx, Step memory s) private {
        uint256 amountIn = s.amountIn == 0 ? IERC20(s.tokenIn).balanceOf(address(this)) : s.amountIn;
        if (amountIn == 0) return; // nothing to sell (all borrowers skipped): the profit check reports NoProfit(0, ..)
        uint256 before = IERC20(s.tokenOut).balanceOf(address(this));
        bool ethIn = s.native && s.tokenIn == WETH;
        bool ethOut = s.native && s.tokenOut == WETH;
        if (ethIn) IWETH(WETH).withdraw(amountIn);

        if (s.dex == DEX_UNI_V3) {
            _uniV3(s.pool, s.tokenIn, s.tokenOut, amountIn);
        } else if (s.dex == DEX_UNI_V4) {
            _uniV4(s, ethIn ? address(0) : s.tokenIn, ethOut ? address(0) : s.tokenOut, amountIn);
        } else if (s.dex == DEX_EKUBO) {
            _ekubo(ethIn ? address(0) : s.tokenIn, ethOut ? address(0) : s.tokenOut, s.config, amountIn);
        } else if (s.dex == DEX_UNI_V2) {
            _uniV2(s.pool, s.tokenIn, s.tokenOut, uint256(s.config), amountIn);
        } else if (s.dex == DEX_FLUID) {
            address fIn = ethIn ? FLUID_ETH : s.tokenIn;
            address fOut = ethOut ? FLUID_ETH : s.tokenOut;
            if (!ethIn) _approveIfNeeded(s.tokenIn, s.pool, amountIn);
            IFluidDex(s.pool).swapIn{value: ethIn ? amountIn : 0}(fIn < fOut, amountIn, 0, address(this));
        } else if (s.dex == DEX_CURVE) {
            _curve(s.pool, uint256(s.config), s.tokenIn, amountIn, ethIn);
        } else if (s.dex == DEX_BALANCER_V2) {
            _balancerV2(s.config, ethIn ? address(0) : s.tokenIn, ethOut ? address(0) : s.tokenOut, amountIn);
        } else if (s.dex == DEX_MAVERICK_V2) {
            _maverickV2(s.pool, s.tokenIn, amountIn);
        } else if (s.dex == DEX_PROP_AMM) {
            _transfer(s.tokenIn, s.pool, amountIn);
            IPropAMM(s.pool).swap(s.tokenIn, s.tokenOut, amountIn, 0, address(this), block.timestamp);
        } else {
            revert BadDex(s.dex);
        }

        // Any ETH (bought, or unspent) goes back to WETH.
        if (address(this).balance > 0) IWETH(WETH).deposit{value: address(this).balance}();
        uint256 got = IERC20(s.tokenOut).balanceOf(address(this)) - before;
        if (got < s.minOut) revert StepShort(idx, got, s.minOut);
    }

    // --- Uni V3 (also Sushi V3, Pancake V3)

    function _uniV3(address pool, address tIn, address tOut, uint256 amountIn) private {
        bool zeroForOne = tIn < tOut;
        assembly {
            tstore(0, pool)
            tstore(1, tIn)
        }
        IUniV3Pool(pool).swap(
            address(this), zeroForOne, int256(amountIn), zeroForOne ? MIN_SQRT_PRICE + 1 : MAX_SQRT_PRICE - 1, ""
        );
        assembly {
            tstore(0, 0)
        }
    }

    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external {
        _v3Pay(d0, d1);
    }

    function pancakeV3SwapCallback(int256 d0, int256 d1, bytes calldata) external {
        _v3Pay(d0, d1);
    }

    function _v3Pay(int256 d0, int256 d1) private {
        address pool;
        address tIn;
        assembly {
            pool := tload(0)
            tIn := tload(1)
        }
        if (msg.sender != pool || pool == address(0)) revert BadCaller();
        _transfer(tIn, pool, uint256(d0 > 0 ? d0 : d1));
    }

    // --- Maverick V2 (pool.swap pays out first, then calls maverickV2SwapCallback for tokenIn)

    function _maverickV2(address pool, address tIn, uint256 amountIn) private {
        bool tokenAIn = IMaverickV2Pool(pool).tokenA() == tIn;
        assembly {
            tstore(0, pool)
            tstore(1, tIn)
        }
        IMaverickV2Pool(pool).swap(
            address(this),
            IMaverickV2Pool.SwapParams({
                amount: amountIn,
                tokenAIn: tokenAIn,
                exactOutput: false,
                tickLimit: tokenAIn ? type(int32).max : type(int32).min
            }),
            hex"01"
        );
        assembly {
            tstore(0, 0)
        }
    }

    function maverickV2SwapCallback(address, uint256 amountIn, uint256, bytes calldata) external {
        address pool;
        address tIn;
        assembly {
            pool := tload(0)
            tIn := tload(1)
        }
        if (msg.sender != pool || pool == address(0)) revert BadCaller();
        _transfer(tIn, pool, amountIn);
    }

    // --- Curve (any pool). ETH pools: set native = true; the coin index of ETH is passed as is.

    function _curve(address pool, uint256 cfg, address tIn, uint256 amountIn, bool ethIn) private {
        uint256 i = cfg & 0xff;
        uint256 j = (cfg >> 8) & 0xff;
        uint256 kind = (cfg >> 16) & 0xff;
        if (!ethIn) _approveIfNeeded(tIn, pool, amountIn);
        bytes memory data = kind == 0
            ? abi.encodeWithSelector(0x3df02124, int128(int256(i)), int128(int256(j)), amountIn, uint256(0))
            : abi.encodeWithSelector(0x5b41b908, i, j, amountIn, uint256(0));
        (bool ok, bytes memory ret) = pool.call{value: ethIn ? amountIn : 0}(data);
        if (!ok) _bubble(ret);
    }

    // --- Balancer V2 (Vault 0xBA12222222228d8Ba445958a75a0704d566BF2C8), ETH = address(0)

    function _balancerV2(bytes32 poolId, address aIn, address aOut, uint256 amountIn) private {
        if (aIn != address(0)) _approveIfNeeded(aIn, BALANCER_V2_VAULT, amountIn);
        // swap(SingleSwap(poolId, GIVEN_IN, assetIn, assetOut, amount, ""), FundManagement(this, false, this, false), limit 0, deadline max)
        (bool ok, bytes memory ret) = BALANCER_V2_VAULT.call{value: aIn == address(0) ? amountIn : 0}(
            abi.encodeWithSelector(
                0x52bbbe29,
                SingleSwap(poolId, 0, aIn, aOut, amountIn, ""),
                FundManagement(address(this), false, payable(address(this)), false),
                uint256(0),
                type(uint256).max
            )
        );
        if (!ok) _bubble(ret);
    }



    // --- Uni V2 / SushiSwap V2

    function _uniV2(address pair, address tIn, address tOut, uint256 feePips, uint256 amountIn) private {
        if (feePips == 0) feePips = 3000;
        (uint112 r0, uint112 r1,) = IUniV2Pair(pair).getReserves();
        bool zeroIn = tIn < tOut;
        (uint256 rIn, uint256 rOut) = zeroIn ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
        uint256 inAfterFee = amountIn * (1e6 - feePips);
        uint256 out = inAfterFee * rOut / (rIn * 1e6 + inAfterFee);
        _transfer(tIn, pair, amountIn);
        IUniV2Pair(pair).swap(zeroIn ? 0 : out, zeroIn ? out : 0, address(this), "");
    }

    // --- Uni V4 (PoolManager 0x000000000004444c5dc75cB358380D2e3dE08A90)

    function _uniV4(Step memory s, address cIn, address cOut, uint256 amountIn) private {
        bool zeroForOne = cIn < cOut;
        uint256 cfg = uint256(s.config);
        PoolKey memory key = PoolKey(
            zeroForOne ? cIn : cOut,
            zeroForOne ? cOut : cIn,
            uint24(cfg),
            int24(uint24(cfg >> 24)),
            s.pool
        );
        IPoolManager(V4_POOL_MANAGER).unlock(abi.encode(key, zeroForOne, amountIn));
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        if (msg.sender != V4_POOL_MANAGER) revert BadCaller();
        (PoolKey memory key, bool zeroForOne, uint256 amountIn) = abi.decode(data, (PoolKey, bool, uint256));
        IPoolManager pm = IPoolManager(V4_POOL_MANAGER);

        int256 delta = pm.swap(
            key,
            SwapParams(zeroForOne, -int256(amountIn), zeroForOne ? MIN_SQRT_PRICE + 1 : MAX_SQRT_PRICE - 1),
            ""
        );
        int128 a0 = int128(delta >> 128);
        int128 a1 = int128(delta);
        (address cIn, address cOut) = zeroForOne ? (key.currency0, key.currency1) : (key.currency1, key.currency0);
        uint256 owed = uint256(uint128(-(zeroForOne ? a0 : a1)));
        uint256 got = uint256(uint128(zeroForOne ? a1 : a0));

        if (cIn == address(0)) {
            pm.settle{value: owed}();
        } else {
            pm.sync(cIn);
            _transfer(cIn, V4_POOL_MANAGER, owed);
            pm.settle();
        }
        pm.take(cOut, address(this), got);
        return "";
    }

    // --- Ekubo V3 (core 0x00000000000014aA86C5d3c41765bb24e11bd701), native ETH = address(0)

    function _ekubo(address pIn, address pOut, bytes32 config, uint256 amountIn) private {
        (bool ok, bytes memory ret) = EKUBO_CORE.call(
            abi.encodePacked(bytes4(0xf83d08ba), uint256(uint160(pIn)), uint256(uint160(pOut)), config, amountIn)
        ); // lock()
        if (!ok) _bubble(ret);
    }

    /// Ekubo lock callback (selector 0x00000000). Extra calldata after the id = (pIn, pOut, config, amount).
    function locked_6416899205(uint256) external {
        if (msg.sender != EKUBO_CORE) revert BadCaller();
        address pIn;
        address pOut;
        bytes32 config;
        uint256 amount;
        assembly {
            pIn := calldataload(36)
            pOut := calldataload(68)
            config := calldataload(100)
            amount := calldataload(132)
        }
        (uint128 paid, uint128 got) = _ekuboSwap(pIn, pOut, config, amount);
        _ekuboSettle(pIn, pOut, amount, paid, got);
    }

    /// Runs the swap inside the lock. Returns what we owe the pool and what we receive.
    function _ekuboSwap(address pIn, address pOut, bytes32 config, uint256 amount)
        private
        returns (uint128 paid, uint128 got)
    {
        bool inIsToken1 = pIn > pOut;
        // params: (sqrtRatioLimit << 160) | (amount << 32) | (isToken1 << 31) | skipAhead
        bytes32 params = inIsToken1
            ? bytes32((uint256(EKUBO_MAX_SQRT_RATIO) << 160) | (uint256(uint128(amount)) << 32) | (uint256(1) << 31))
            : bytes32((uint256(EKUBO_MIN_SQRT_RATIO) << 160) | (uint256(uint128(amount)) << 32));
        (address t0, address t1) = inIsToken1 ? (pOut, pIn) : (pIn, pOut);
        // swap_6269342730 (selector 0x00000000): poolKey (token0, token1, config) + params.
        (bool ok, bytes memory ret) = EKUBO_CORE.call{value: pIn == address(0) ? amount : 0}(
            abi.encodePacked(bytes4(0x00000000), uint256(uint160(t0)), uint256(uint160(t1)), config, params)
        );
        if (!ok) _bubble(ret);
        uint256 update = uint256(abi.decode(ret, (bytes32)));
        int128 delta0 = int128(int256(update >> 128)); // + into pool, - out of pool
        int128 delta1 = int128(int256(update));
        (int128 dIn, int128 dOut) = inIsToken1 ? (delta1, delta0) : (delta0, delta1);
        paid = uint128(dIn);
        got = uint128(-dOut);
    }

    /// Pays the pool and withdraws what we bought (plus unspent ETH when paying in ETH).
    function _ekuboSettle(address pIn, address pOut, uint256 amount, uint128 paid, uint128 got) private {
        bytes memory w = abi.encodePacked(bytes4(0x3ccfd60b), pOut, address(this), got); // withdraw()
        if (pIn == address(0)) {
            // ETH was sent as value; withdraw what the pool did not take.
            uint128 ethBack = uint128(amount) - paid;
            if (ethBack > 0) w = abi.encodePacked(w, address(0), address(this), ethBack);
        } else {
            // startPayments -> transfer -> completePayments
            (bool ok1, bytes memory r1) = EKUBO_CORE.call(abi.encodePacked(bytes4(0xf9b6a796), uint256(uint160(pIn))));
            if (!ok1) _bubble(r1);
            _transfer(pIn, EKUBO_CORE, paid);
            (ok1, r1) = EKUBO_CORE.call(abi.encodePacked(bytes4(0x12e103f1), uint256(uint160(pIn))));
            if (!ok1) _bubble(r1);
        }
        (bool ok, bytes memory ret) = EKUBO_CORE.call(w);
        if (!ok) _bubble(ret);
    }

    /// transfer that also works with USDT (no return value).
    function _transfer(address token, address to, uint256 amount) private {
        (bool ok, bytes memory ret) = token.call(abi.encodeWithSelector(0xa9059cbb, to, amount));
        if (!ok || (ret.length > 0 && !abi.decode(ret, (bool)))) _bubble(ret);
    }

    /// approve max once; resets to 0 first (USDT requires it).
    function _approveIfNeeded(address token, address spender, uint256 amount) private {
        if (IERC20(token).allowance(address(this), spender) >= amount) return;
        _approve(token, spender, 0);
        _approve(token, spender, type(uint256).max);
    }

    function _approve(address token, address spender, uint256 amount) private {
        (bool ok, bytes memory ret) = token.call(abi.encodeWithSelector(0x095ea7b3, spender, amount));
        if (!ok || (ret.length > 0 && !abi.decode(ret, (bool)))) _bubble(ret);
    }

    function _bubble(bytes memory ret) private pure {
        assembly {
            revert(add(ret, 32), mload(ret))
        }
    }
}
