// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;
interface IP { function token0() external view returns (address); function swap(address,bool,int256,uint160,bytes calldata) external returns (int256,int256); }
interface IE { function transfer(address,uint256) external returns (bool); function balanceOf(address) external view returns (uint256); }
interface IM { function flashLoan(address,uint256,bytes calldata) external; }
contract Tri {
    address constant M = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant WETH = 0x4200000000000000000000000000000000000006;
    address constant CB = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    error R(int256 profit, uint256 o1, uint256 o2, uint256 o3);
    address[3] pools; address[3] tin;
    function one(address[3] calldata p, address[3] calldata t, uint256 amt) external {
        pools = p; tin = t;
        IM(M).flashLoan(USDC, amt, abi.encode(amt));
    }
    function onMorphoFlashLoan(uint256 amt, bytes calldata) external {
        uint256 x = amt; uint256[3] memory o;
        for (uint256 i; i < 3; i++) {
            address p = pools[i]; bool z = IP(p).token0() == tin[i];
            (int256 a0, int256 a1) = IP(p).swap(address(this), z, int256(x), z ? 4295128740 : 1461446703485210103287273052203988822378723970341, "");
            x = uint256(-(z ? a1 : a0)); o[i] = x;
        }
        revert R(int256(x) - int256(amt), o[0], o[1], o[2]);
    }
    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata) external {
        address p = msg.sender; address t0 = IP(p).token0();
        if (a0 > 0) IE(t0).transfer(p, uint256(a0));
        if (a1 > 0) IE(_t1(p)).transfer(p, uint256(a1));
    }
    function _t1(address p) internal view returns (address) { (bool ok, bytes memory r) = p.staticcall(abi.encodeWithSignature("token1()")); require(ok); return abi.decode(r, (address)); }
    function run() external returns (int256[] memory pr) {
        address[3] memory W = [0xd0b53D9277642d899DF5C87A3966A349A798F224, 0x6c561B446416E1A00E8E93E221854d6eA4171372, 0xb2cc224c1c9feE385f8ad6a55b4d94E92359DC59];
        address[4] memory P = [0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1, 0x8c7080564B5A792A33Ef2FD473fbA6364d5495e5, 0x7C7420DD105E2779316423Ba3E973f434315EFA9, 0x4c1e404a013bF1917fAf2dBF5E5cEf3E9Bafb5aa];
        address[2] memory X = [0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef, 0xeC558e484cC9f2210714E345298fdc53B253c27D];
        pr = new int256[](48);
        uint256 k;
        for (uint256 a; a < 3; a++) for (uint256 b; b < 4; b++) for (uint256 c; c < 2; c++) for (uint256 d; d < 2; d++) {
            address[3] memory p; address[3] memory t;
            if (d == 0) { p = [W[a], P[b], X[c]]; t = [USDC, WETH, CB]; }
            else { p = [X[c], P[b], W[a]]; t = [USDC, CB, WETH]; }
            try this.one{gas: 2500000}(p, t, 1000e6) { pr[k] = type(int256).min; } catch (bytes memory r) {
                if (r.length == 132 && bytes4(r) == R.selector) {
                    bytes memory q = new bytes(128); for (uint256 i; i < 128; i++) q[i] = r[i + 4];
                    (pr[k],,,) = abi.decode(q, (int256, uint256, uint256, uint256));
                } else { pr[k] = type(int256).min; }
            }
            k++;
        }
    }
}
