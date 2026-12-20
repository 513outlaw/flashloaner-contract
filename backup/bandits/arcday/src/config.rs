//! Every constant arcdry.py / arcclose.py / arcwatch2.py hard-code. Addresses are kept in the exact spelling the
//! Python files use; the ABI encoder lower-cases them, which is what eth_abi does with checksummed input too.

pub const WETH: &str = "0x4200000000000000000000000000000000000006";
pub const VIRTUAL: &str = "0x0b3e328455c4059EEb9e3f84b5543F74E24e7E1b";
pub const REACTOR: &str = "0x5A4342f4268a731F4459cD0be22d4744A86d635D";
pub const ARC: &str = "0x431151F26c48B4d4Befc34048A0966bF960a0C50";
pub const REDEEM: &str = "0xa1Bc813C3323335407eE2C2330f6A0f3B7437cdb";
pub const ROUTER: &str = "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24";
pub const P_WV: &str = "0xE31c372a7Af875b3B5E0F3713B17ef51556da667";
pub const P_VR: &str = "0xb68f6d542BEe0e2a3A0Df0dE4A2d7D76fFFf924a";
pub const P_WA: &str = "0x2814a97Ec973e523e8207e48227BCDC07Ca10027";
pub const CHAINLINK_ETHUSD: &str = "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70";
pub const FAKE_OWNER: &str = "0x1111111111111111111111111111111111111111";
pub const FAKE_EXEC: &str = "0x2222222222222222222222222222222222222222";

/// arcdry: ARC_PER_100K (env default 2500) and REACTOR_TAX_BPS (env ARC_TAX_BPS default 100).
pub const ARC_PER_100K_DEFAULT: u128 = 2500;
pub const REACTOR_TAX_BPS_DEFAULT: u128 = 100;
/// arcdry: SLACK = 0.03, applied in FLOAT arithmetic (`int(w_in * (1 + SLACK))`).
pub const SLACK: f64 = 0.03;
pub const E18: u128 = 1_000_000_000_000_000_000;
/// arcdry: DEADLINE = 2 ** 40.
pub const DEADLINE: u128 = 1 << 40;
/// arcdry: 100_000 Reactor per burn.
pub const REACTOR_PER_BURN: u128 = 100_000;
/// arcdry simulate(): "gas": hex(30_000_000).
pub const SIM_GAS: u64 = 30_000_000;
/// arcdry eth_usd() fallback when Chainlink cannot be read.
pub const FALLBACK_ETH_PX: f64 = 2400.0;
pub const RPC_TIMEOUT_S: u64 = 60;
/// arcwatch2.KS, the sizes classify() tries in order.
pub const KS: [u64; 3] = [300, 100, 50];

// 4-byte selectors. Values checked against Web3.keccak(text=sig)[:4] by parity.py.
/// approve(address,uint256)
pub const SEL_APPROVE: [u8; 4] = [0x09, 0x5e, 0xa7, 0xb3];
/// swapTokensForExactTokens(uint256,uint256,address[],address,uint256)
pub const SEL_BUY: [u8; 4] = [0x88, 0x03, 0xdb, 0xee];
/// swapExactTokensForTokensSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)
pub const SEL_SELL: [u8; 4] = [0x5c, 0x11, 0xd7, 0x95];
/// run(address,uint256,uint256,(address,bytes)[])
pub const SEL_RUN: [u8; 4] = [0x28, 0x7c, 0x77, 0x3a];
/// The redeem contract's burn function (arcdry SEL_REDEEM = 454b0608).
pub const SEL_REDEEM: [u8; 4] = [0x45, 0x4b, 0x06, 0x08];
/// CallFailed(uint256,bytes)
pub const SEL_CALL_FAILED: [u8; 4] = [0x5c, 0x0d, 0xee, 0x5d];
/// NoProfit(uint256,uint256)
pub const SEL_NO_PROFIT: [u8; 4] = [0x31, 0x70, 0x8d, 0x59];
/// NotOwner()
pub const SEL_NOT_OWNER: [u8; 4] = [0x30, 0xcd, 0x74, 0x71];
/// BadCallback()
pub const SEL_BAD_CALLBACK: [u8; 4] = [0x6c, 0x25, 0xf7, 0xf8];
/// Error(string)
pub const SEL_ERROR_STRING: [u8; 4] = [0x08, 0xc3, 0x79, 0xa0];
/// getReserves()
pub const SEL_GET_RESERVES: [u8; 4] = [0x09, 0x02, 0xf1, 0xac];
/// balanceOf(address)
pub const SEL_BALANCE_OF: [u8; 4] = [0x70, 0xa0, 0x82, 0x31];
/// latestAnswer()
pub const SEL_LATEST_ANSWER: [u8; 4] = [0x50, 0xd2, 0x5b, 0xcd];

pub const DEFAULT_RPCS: [&str; 3] = [
    "https://mainnet.base.org",
    "https://base-rpc.publicnode.com",
    "https://base.drpc.org",
];
