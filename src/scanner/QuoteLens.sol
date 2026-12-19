// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;
/// Runs many MultiTokenArb.quote() calls in one eth_call and returns each one's revert data.
contract QuoteLens {
    function run(address target, bytes[] calldata datas) external returns (bytes[] memory out) {
        out = new bytes[](datas.length);
        for (uint256 i; i < datas.length; ++i) {
            (, bytes memory r) = target.call(datas[i]);
            out[i] = r;
        }
    }
}
