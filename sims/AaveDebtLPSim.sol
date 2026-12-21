// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;
interface IERC20 { function approve(address,uint) external returns(bool); function balanceOf(address) external view returns(uint); function transfer(address,uint) external returns(bool);}
interface IWETH { function deposit() external payable; }
interface IAave {
  function supply(address,uint,address,uint16) external;
  function flashLoan(address,address[] calldata,uint[] calldata,uint[] calldata,address,bytes calldata,uint16) external;
  function getUserAccountData(address) external view returns(uint,uint,uint,uint,uint,uint);
}
interface IUniV3 { function mint(address,int24,int24,uint128,bytes calldata) external returns(uint,uint); }
contract D {
  address constant WETH=0x4200000000000000000000000000000000000006;
  address constant CB=0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
  address constant AAVE=0xA238Dd80C259a72e81d7e4664a9801593F98d1c5;
  address constant POOL=0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1;
  error R(uint coll, uint debt, uint avail, uint lt, uint ltv, uint hf, uint used0, uint used1, uint left0, uint left1);
  int24 lo; int24 hi; uint128 L; uint u0; uint u1;
  function run(uint own, uint bw, uint bc, int24 _lo, int24 _hi, uint128 _L) external payable {
    lo=_lo; hi=_hi; L=_L;
    if (own>0) { IWETH(WETH).deposit{value:own}(); IERC20(WETH).approve(AAVE,own); IAave(AAVE).supply(WETH,own,address(this),0); }
    address[] memory a=new address[](2); a[0]=WETH; a[1]=CB;
    uint[] memory m=new uint[](2); m[0]=bw; m[1]=bc;
    uint[] memory md=new uint[](2); md[0]=2; md[1]=2;
    IAave(AAVE).flashLoan(address(this),a,m,md,address(this),"",0);
    (uint c,uint d,uint av,uint lt,uint ltv,uint hf)=IAave(AAVE).getUserAccountData(address(this));
    revert R(c,d,av,lt,ltv,hf,u0,u1,IERC20(WETH).balanceOf(address(this)),IERC20(CB).balanceOf(address(this)));
  }
  function executeOperation(address[] calldata,uint[] calldata,uint[] calldata,address,bytes calldata) external returns(bool){
    require(msg.sender==AAVE);
    (u0,u1)=IUniV3(POOL).mint(address(this),lo,hi,L,"");
    return true;
  }
  function uniswapV3MintCallback(uint a0,uint a1,bytes calldata) external {
    require(msg.sender==POOL);
    if(a0>0) IERC20(WETH).transfer(POOL,a0);
    if(a1>0) IERC20(CB).transfer(POOL,a1);
  }
}
