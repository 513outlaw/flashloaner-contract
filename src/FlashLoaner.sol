// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;

import {IERC20} from "./interfaces/IERC20.sol";
import {IUniswapV2Pair} from "./interfaces/IUniswapV2Pair.sol";
import {IUniswapV2Router02} from "./interfaces/IUniswapV2Router02.sol";
import {UniswapV2Library} from "./libraries/UniswapV2Library.sol";

contract FlashLoaner {
    error UnauthorizedPair(address caller);
    error InvalidAmounts();
    error InsufficientProceeds(uint256 received, uint256 required);
    error Unprofitable(uint256 profit, uint256 minProfit);

    event LoanExecuted(
        address indexed pair,
        address indexed initiator,
        address indexed borrowedToken,
        address repaymentToken,
        address sellRouter,
        uint256 amountBorrowed,
        uint256 amountRequired,
        uint256 profit
    );

    address public immutable factory;
    IUniswapV2Router02 public immutable router;

    constructor(address factory_, address router_) {
        if (factory_ == address(0) || router_ == address(0)) {
            revert("FlashLoaner: zero address");
        }
        factory = factory_;
        router = IUniswapV2Router02(router_);
    }

    /// @notice Uniswap V2 flash-swap callback. Borrows one side of the authorized pair, sells it
    /// on a (typically different) venue, and repays the pair with the proceeds.
    /// @param data abi-encoded (address sellRouter, uint256 minProfit). sellRouter == address(0)
    /// falls back to the router this contract was deployed with. Selling on a venue other than
    /// the one borrowed from is what makes the trade arbitrage rather than a guaranteed-losing
    /// round trip through the same pool (which pays the swap fee twice on one price curve).
    function uniswapV2Call(address sender, uint256 amount0, uint256 amount1, bytes calldata data)
        external
    {
        if (amount0 != 0 && amount1 != 0) revert InvalidAmounts();

        address token0 = IUniswapV2Pair(msg.sender).token0();
        address token1 = IUniswapV2Pair(msg.sender).token1();

        if (msg.sender != UniswapV2Library.pairFor(factory, token0, token1)) {
            revert UnauthorizedPair(msg.sender);
        }

        (address sellRouter, uint256 minProfit) = _decodeData(data);

        bool isBorrowingToken0 = amount0 != 0;
        uint256 amountBorrowed = isBorrowingToken0 ? amount0 : amount1;
        address borrowedToken = isBorrowingToken0 ? token0 : token1;
        address repaymentToken = isBorrowingToken0 ? token1 : token0;

        address[] memory path = new address[](2);
        path[0] = borrowedToken;
        path[1] = repaymentToken;

        IERC20(borrowedToken).approve(sellRouter, amountBorrowed);

        uint256 amountRequired = UniswapV2Library.getAmountsIn(factory, amountBorrowed, path)[0];
        uint256 amountReceived = IUniswapV2Router02(sellRouter)
            .swapExactTokensForTokens(
                amountBorrowed, amountRequired, path, address(this), block.timestamp + 1 hours
            )[1];

        if (amountReceived < amountRequired) {
            revert InsufficientProceeds(amountReceived, amountRequired);
        }

        uint256 profit = amountReceived - amountRequired;
        if (profit < minProfit) revert Unprofitable(profit, minProfit);

        IERC20(repaymentToken).transfer(msg.sender, amountRequired);

        if (profit > 0) IERC20(repaymentToken).transfer(sender, profit);

        emit LoanExecuted(
            msg.sender,
            sender,
            borrowedToken,
            repaymentToken,
            sellRouter,
            amountBorrowed,
            amountRequired,
            profit
        );
    }

    function _decodeData(bytes calldata data)
        private
        view
        returns (address sellRouter, uint256 minProfit)
    {
        if (data.length == 0) return (address(router), 0);
        (sellRouter, minProfit) = abi.decode(data, (address, uint256));
        if (sellRouter == address(0)) sellRouter = address(router);
    }
}
