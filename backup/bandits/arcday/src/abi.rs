//! Hand-rolled ABI encoding for exactly the calls arcdry.py builds, and decoding of run() calldata and the
//! revert payloads arcdry.explain_revert / arcwatch2 look at. Mirrors eth_abi's output byte for byte.

use anyhow::{anyhow, Result};

/// 20-byte address parsed from a 0x-prefixed hex string of any letter case.
pub fn parse_address(s: &str) -> Result<[u8; 20]> {
    let raw =
        hex::decode(s.trim_start_matches("0x")).map_err(|e| anyhow!("bad address {s}: {e}"))?;
    let arr: [u8; 20] = raw
        .as_slice()
        .try_into()
        .map_err(|_| anyhow!("address {s} is {} bytes, want 20", raw.len()))?;
    Ok(arr)
}

pub fn addr_hex(a: &[u8; 20]) -> String {
    format!("0x{}", hex::encode(a))
}

fn push_address(out: &mut Vec<u8>, a: &[u8; 20]) {
    out.extend_from_slice(&[0u8; 12]);
    out.extend_from_slice(a);
}

fn push_u128(out: &mut Vec<u8>, v: u128) {
    out.extend_from_slice(&[0u8; 16]);
    out.extend_from_slice(&v.to_be_bytes());
}

fn push_bytes(out: &mut Vec<u8>, b: &[u8]) {
    push_u128(out, b.len() as u128);
    out.extend_from_slice(b);
    let pad = (32 - b.len() % 32) % 32;
    out.extend(std::iter::repeat_n(0u8, pad));
}

/// approve(address spender, uint256 amount)
pub fn approve(sel: &[u8; 4], spender: &[u8; 20], amount: u128) -> Vec<u8> {
    let mut d = Vec::with_capacity(4 + 64);
    d.extend_from_slice(sel);
    push_address(&mut d, spender);
    push_u128(&mut d, amount);
    d
}

/// Any `f(uint256 a, uint256 b, address[] path, address to, uint256 deadline)` (both router swaps share this shape).
pub fn swap(
    sel: &[u8; 4],
    a: u128,
    b: u128,
    path: &[[u8; 20]],
    to: &[u8; 20],
    deadline: u128,
) -> Vec<u8> {
    let mut d = Vec::with_capacity(4 + 32 * (6 + path.len()));
    d.extend_from_slice(sel);
    push_u128(&mut d, a);
    push_u128(&mut d, b);
    push_u128(&mut d, 0xa0); // offset of the dynamic path array: 5 head words
    push_address(&mut d, to);
    push_u128(&mut d, deadline);
    push_u128(&mut d, path.len() as u128);
    for p in path {
        push_address(&mut d, p);
    }
    d
}

/// uint256 single argument (the redeem burn call).
pub fn one_uint(sel: &[u8; 4], v: u128) -> Vec<u8> {
    let mut d = Vec::with_capacity(36);
    d.extend_from_slice(sel);
    push_u128(&mut d, v);
    d
}

/// One ArcExec.Call { address target; bytes data; }.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Call {
    pub target: [u8; 20],
    pub data: Vec<u8>,
}

/// run(address token, uint256 amount, uint256 minProfit, Call[] calls), selector included.
pub fn encode_run(
    sel: &[u8; 4],
    token: &[u8; 20],
    amount: u128,
    min_profit: u128,
    calls: &[Call],
) -> Vec<u8> {
    let mut d = Vec::new();
    d.extend_from_slice(sel);
    push_address(&mut d, token);
    push_u128(&mut d, amount);
    push_u128(&mut d, min_profit);
    push_u128(&mut d, 0x80); // offset of calls: 4 head words
    push_u128(&mut d, calls.len() as u128);
    // each element is a dynamic tuple: offsets relative to the start of the element area, then the elements
    let mut tails: Vec<Vec<u8>> = Vec::with_capacity(calls.len());
    for c in calls {
        let mut t = Vec::with_capacity(64 + 32 + c.data.len() + 32);
        push_address(&mut t, &c.target);
        push_u128(&mut t, 0x40); // offset of `data` inside the tuple: 2 head words
        push_bytes(&mut t, &c.data);
        tails.push(t);
    }
    let mut off = 32 * calls.len();
    for t in &tails {
        push_u128(&mut d, off as u128);
        off += t.len();
    }
    for t in tails {
        d.extend_from_slice(&t);
    }
    d
}

/// Decoded run() calldata.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Run {
    pub token: [u8; 20],
    pub amount: u128,
    pub min_profit: u128,
    pub calls: Vec<Call>,
}

fn word(b: &[u8], at: usize) -> Result<&[u8]> {
    b.get(at..at + 32)
        .ok_or_else(|| anyhow!("calldata too short at offset {at}"))
}

fn word_u128(b: &[u8], at: usize) -> Result<u128> {
    let w = word(b, at)?;
    if w[..16].iter().any(|x| *x != 0) {
        return Err(anyhow!("word at {at} exceeds u128"));
    }
    let mut lo = [0u8; 16];
    lo.copy_from_slice(&w[16..]);
    Ok(u128::from_be_bytes(lo))
}

fn word_usize(b: &[u8], at: usize) -> Result<usize> {
    let v = word_u128(b, at)?;
    usize::try_from(v).map_err(|_| anyhow!("offset at {at} too large"))
}

fn word_address(b: &[u8], at: usize) -> Result<[u8; 20]> {
    let w = word(b, at)?;
    if w[..12].iter().any(|x| *x != 0) {
        return Err(anyhow!("address word at {at} has non-zero padding"));
    }
    let mut a = [0u8; 20];
    a.copy_from_slice(&w[12..]);
    Ok(a)
}

fn bytes_at(b: &[u8], at: usize) -> Result<Vec<u8>> {
    let len = word_usize(b, at)?;
    let start = at.checked_add(32).ok_or_else(|| anyhow!("overflow"))?;
    let end = start.checked_add(len).ok_or_else(|| anyhow!("overflow"))?;
    Ok(b.get(start..end)
        .ok_or_else(|| anyhow!("bytes at {at} run past the end"))?
        .to_vec())
}

/// Decode run(...) calldata (with selector). Mirrors `decode(["address","uint256","uint256","(address,bytes)[]"], data[4:])`.
pub fn decode_run(sel: &[u8; 4], data: &[u8]) -> Result<Run> {
    if data.len() < 4 || &data[..4] != sel {
        return Err(anyhow!("calldata does not start with the run() selector"));
    }
    let b = &data[4..];
    let token = word_address(b, 0)?;
    let amount = word_u128(b, 32)?;
    let min_profit = word_u128(b, 64)?;
    let arr = word_usize(b, 96)?;
    let n = word_usize(b, arr)?;
    let base = arr.checked_add(32).ok_or_else(|| anyhow!("overflow"))?;
    let mut calls = Vec::with_capacity(n.min(4096));
    for i in 0..n {
        let rel = word_usize(b, base + 32 * i)?;
        let el = base.checked_add(rel).ok_or_else(|| anyhow!("overflow"))?;
        let target = word_address(b, el)?;
        let doff = word_usize(b, el + 32)?;
        let data = bytes_at(b, el.checked_add(doff).ok_or_else(|| anyhow!("overflow"))?)?;
        calls.push(Call { target, data });
    }
    Ok(Run {
        token,
        amount,
        min_profit,
        calls,
    })
}

/// decode(["uint256","bytes"], payload) for CallFailed(index, reason).
pub fn decode_uint_bytes(b: &[u8]) -> Result<(u128, Vec<u8>)> {
    let idx = word_u128(b, 0)?;
    let off = word_usize(b, 32)?;
    Ok((idx, bytes_at(b, off)?))
}

/// decode(["uint256","uint256"], payload) for NoProfit(have, need).
pub fn decode_uint_uint(b: &[u8]) -> Result<(u128, u128)> {
    Ok((word_u128(b, 0)?, word_u128(b, 32)?))
}

/// decode(["string"], payload) for Error(string). Lossy on invalid UTF-8 (Python would raise and fall through).
pub fn decode_string(b: &[u8]) -> Result<String> {
    let off = word_usize(b, 0)?;
    let raw = bytes_at(b, off)?;
    String::from_utf8(raw).map_err(|e| anyhow!("revert string is not UTF-8: {e}"))
}

/// First 32-byte word of a result as u128 (`decode(["uint256"], r)[0]`).
pub fn decode_uint(b: &[u8]) -> Result<u128> {
    word_u128(b, 0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{SEL_APPROVE, SEL_RUN};

    #[test]
    fn approve_matches_eth_abi() {
        let d = approve(
            &SEL_APPROVE,
            &parse_address("0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24").unwrap(),
            0x24cbaa85b3705,
        );
        assert_eq!(
            hex::encode(d),
            "095ea7b30000000000000000000000004752ba5dbc23f44d87826276bf6fd6b1c372ad24\
00000000000000000000000000000000000000000000000000024cbaa85b3705"
        );
    }

    #[test]
    fn run_roundtrip() {
        let t = parse_address("0x2222222222222222222222222222222222222222").unwrap();
        let calls = vec![
            Call {
                target: t,
                data: vec![1, 2, 3],
            },
            Call {
                target: t,
                data: vec![0u8; 36],
            },
            Call {
                target: t,
                data: vec![],
            },
        ];
        let enc = encode_run(&SEL_RUN, &t, 5, 7, &calls);
        assert_eq!(enc.len() % 32, 4);
        let r = decode_run(&SEL_RUN, &enc).unwrap();
        assert_eq!(r.amount, 5);
        assert_eq!(r.min_profit, 7);
        assert_eq!(r.calls, calls);
        assert!(decode_run(&SEL_RUN, &enc[..enc.len() - 1]).is_err());
        assert!(decode_run(&SEL_APPROVE, &enc).is_err());
    }
}
