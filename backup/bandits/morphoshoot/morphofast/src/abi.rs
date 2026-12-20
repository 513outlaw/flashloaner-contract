//! abi.rs - tiny ABI helpers: selectors/topics, 32-byte words, Multicall3 aggregate3 encode/decode.

use primitive_types::U256;
use sha3::{Digest, Keccak256};

pub type Addr = [u8; 20];
pub type B32 = [u8; 32];

pub fn keccak(s: &str) -> B32 {
    let mut out = [0u8; 32];
    out.copy_from_slice(&Keccak256::digest(s.as_bytes()));
    out
}

pub fn sel(sig: &str) -> [u8; 4] {
    let k = keccak(sig);
    [k[0], k[1], k[2], k[3]]
}

pub fn topic(sig: &str) -> String {
    format!("0x{}", hex::encode(keccak(sig)))
}

pub fn word_usize(x: usize) -> [u8; 32] {
    let mut w = [0u8; 32];
    w[24..].copy_from_slice(&(x as u64).to_be_bytes());
    w
}

pub fn word_addr(a: &Addr) -> [u8; 32] {
    let mut w = [0u8; 32];
    w[12..].copy_from_slice(a);
    w
}

/// Read a 32-byte word at `off` as a small usize (offsets / lengths). None if out of range or huge.
pub fn rd_usize(b: &[u8], off: usize) -> Option<usize> {
    let w = b.get(off..off.checked_add(32)?)?;
    if w[..24].iter().any(|&x| x != 0) {
        return None;
    }
    let mut a = [0u8; 8];
    a.copy_from_slice(&w[24..32]);
    Some(u64::from_be_bytes(a) as usize)
}

pub fn rd_u256(b: &[u8], off: usize) -> Option<U256> {
    Some(U256::from_big_endian(b.get(off..off.checked_add(32)?)?))
}

pub fn rd_addr(b: &[u8], off: usize) -> Option<Addr> {
    let w = b.get(off..off.checked_add(32)?)?;
    let mut a = [0u8; 20];
    a.copy_from_slice(&w[12..32]);
    Some(a)
}

/// Signed int256 -> Some(positive value) or None if zero/negative.
pub fn positive_i256(b: &[u8], off: usize) -> Option<U256> {
    let w = b.get(off..off.checked_add(32)?)?;
    if w[0] & 0x80 != 0 {
        return None;
    }
    let v = U256::from_big_endian(w);
    if v.is_zero() {
        None
    } else {
        Some(v)
    }
}

pub fn parse_addr(s: &str) -> Option<Addr> {
    let h = s.trim().trim_start_matches("0x");
    let v = hex::decode(h).ok()?;
    if v.len() != 20 {
        return None;
    }
    let mut a = [0u8; 20];
    a.copy_from_slice(&v);
    Some(a)
}

pub fn parse_b32(s: &str) -> Option<B32> {
    let h = s.trim().trim_start_matches("0x");
    let v = hex::decode(h).ok()?;
    if v.len() != 32 {
        return None;
    }
    let mut a = [0u8; 32];
    a.copy_from_slice(&v);
    Some(a)
}

pub fn addr_hex(a: &Addr) -> String {
    format!("0x{}", hex::encode(a))
}

/// aggregate3((address target, bool allowFailure, bytes callData)[]) with allowFailure = true.
pub fn encode_agg3(calls: &[(Addr, Vec<u8>)]) -> Vec<u8> {
    let n = calls.len();
    let tuples: Vec<Vec<u8>> = calls
        .iter()
        .map(|(t, d)| {
            let mut v = Vec::with_capacity(128 + d.len() + 32);
            v.extend_from_slice(&word_addr(t));
            v.extend_from_slice(&word_usize(1));
            v.extend_from_slice(&word_usize(96));
            v.extend_from_slice(&word_usize(d.len()));
            v.extend_from_slice(d);
            let pad = (32 - d.len() % 32) % 32;
            v.extend(std::iter::repeat(0u8).take(pad));
            v
        })
        .collect();
    let mut out = sel("aggregate3((address,bool,bytes)[])").to_vec();
    out.extend_from_slice(&word_usize(32));
    out.extend_from_slice(&word_usize(n));
    let mut off = 32 * n;
    for t in &tuples {
        out.extend_from_slice(&word_usize(off));
        off += t.len();
    }
    for t in tuples {
        out.extend_from_slice(&t);
    }
    out
}

/// Returns (success, returnData)[] from aggregate3's output.
pub fn decode_agg3(b: &[u8]) -> Option<Vec<(bool, Vec<u8>)>> {
    let arr = rd_usize(b, 0)?;
    let n = rd_usize(b, arr)?;
    let base = arr.checked_add(32)?;
    let mut v = Vec::with_capacity(n);
    for i in 0..n {
        let t = base.checked_add(rd_usize(b, base.checked_add(32 * i)?)?)?;
        let ok = rd_usize(b, t)? != 0;
        let boff = t.checked_add(rd_usize(b, t + 32)?)?;
        let len = rd_usize(b, boff)?;
        let start = boff.checked_add(32)?;
        let data = b.get(start..start.checked_add(len)?)?.to_vec();
        v.push((ok, data));
    }
    Some(v)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn known_selectors() {
        assert_eq!(hex::encode(sel("aggregate3((address,bool,bytes)[])")), "82ad56cb");
        assert_eq!(hex::encode(sel("price()")), "a035b1fe");
        assert_eq!(
            topic("AnswerUpdated(int256,uint256,uint256)"),
            "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
        );
    }
    #[test]
    fn agg3_roundtrip_shape() {
        let e = encode_agg3(&[([1u8; 20], vec![0xa0, 0x35, 0xb1, 0xfe])]);
        assert_eq!(e.len(), 4 + 32 * 2 + 32 + 32 * 4 + 32);
    }
}
