//! Tiny unsigned 256-bit integer: only what the V2 pool maths needs for its intermediate products
//! (reserve * amount * 1000 does not fit in u128). Every operation is checked; nothing panics.

use anyhow::{anyhow, Result};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub struct U256 {
    hi: u128,
    lo: u128,
}

impl U256 {
    pub const fn from_u128(v: u128) -> Self {
        Self { hi: 0, lo: v }
    }

    /// Full 128x128 -> 256 product, never overflows.
    pub fn mul_u128_u128(a: u128, b: u128) -> Self {
        const MASK: u128 = u64::MAX as u128;
        let (a0, a1) = (a & MASK, a >> 64);
        let (b0, b1) = (b & MASK, b >> 64);
        let p00 = a0 * b0;
        let p01 = a0 * b1;
        let p10 = a1 * b0;
        let p11 = a1 * b1;
        // middle column: p01 + p10 + carry from p00's high half, may exceed 128 bits by at most 1 bit
        let mid = (p00 >> 64) + (p01 & MASK) + (p10 & MASK);
        let lo = (p00 & MASK) | (mid << 64);
        let hi = p11 + (p01 >> 64) + (p10 >> 64) + (mid >> 64);
        Self { hi, lo }
    }

    pub fn checked_mul_u128(self, m: u128) -> Result<Self> {
        let lo = Self::mul_u128_u128(self.lo, m);
        let hi = Self::mul_u128_u128(self.hi, m);
        if hi.hi != 0 {
            return Err(anyhow!("U256 overflow in mul"));
        }
        let hi_sum = hi
            .lo
            .checked_add(lo.hi)
            .ok_or_else(|| anyhow!("U256 overflow in mul"))?;
        Ok(Self {
            hi: hi_sum,
            lo: lo.lo,
        })
    }

    pub fn checked_add(self, o: Self) -> Result<Self> {
        let (lo, c) = self.lo.overflowing_add(o.lo);
        let hi = self
            .hi
            .checked_add(o.hi)
            .and_then(|h| h.checked_add(u128::from(c)))
            .ok_or_else(|| anyhow!("U256 overflow in add"))?;
        Ok(Self { hi, lo })
    }

    /// Floor division by a u128 (binary long division, 256 steps). Err on zero divisor.
    pub fn checked_div_u128(self, d: u128) -> Result<Self> {
        if d == 0 {
            return Err(anyhow!("division by zero"));
        }
        if self.hi == 0 {
            return Ok(Self::from_u128(self.lo / d));
        }
        let mut rem: u128 = 0;
        let mut q = Self { hi: 0, lo: 0 };
        for i in (0..256).rev() {
            let bit = if i >= 128 {
                (self.hi >> (i - 128)) & 1
            } else {
                (self.lo >> i) & 1
            };
            // rem < d <= u128::MAX, so rem << 1 fits in u128 only if rem < 2^127; handle the top bit explicitly
            let top = rem >> 127;
            rem = (rem << 1) | bit;
            if top == 1 || rem >= d {
                rem = rem.wrapping_sub(d);
                if i >= 128 {
                    q.hi |= 1u128 << (i - 128);
                } else {
                    q.lo |= 1u128 << i;
                }
            }
        }
        Ok(q)
    }

    pub fn to_u128(self) -> Result<u128> {
        if self.hi != 0 {
            return Err(anyhow!("value does not fit in u128"));
        }
        Ok(self.lo)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mul_div_roundtrip() {
        let a: u128 = 522_273_214_323_828_261_557_198_258;
        let b: u128 = 30_000_000_000_000_000_000_000_000;
        let p = U256::mul_u128_u128(a, b).checked_mul_u128(1000).unwrap();
        assert_eq!(p.checked_div_u128(b).unwrap().to_u128().unwrap(), a * 1000);
        assert_eq!(p.checked_div_u128(a).unwrap().to_u128().unwrap(), b * 1000);
    }

    #[test]
    fn max_times_max() {
        let p = U256::mul_u128_u128(u128::MAX, u128::MAX);
        assert_eq!(p.hi, u128::MAX - 1);
        assert_eq!(p.lo, 1);
        assert_eq!(
            p.checked_div_u128(u128::MAX).unwrap().to_u128().unwrap(),
            u128::MAX
        );
        assert!(p.checked_mul_u128(2).is_err());
        assert!(p.to_u128().is_err());
    }

    #[test]
    fn div_by_large_divisor() {
        // Python: (2**200 + 12345) // (2**127 + 7) == 9444732965739290427391
        let v = U256 {
            hi: 1u128 << 72,
            lo: 12345,
        };
        let q = v.checked_div_u128((1u128 << 127) + 7).unwrap();
        assert_eq!(q.to_u128().unwrap(), 9444732965739290427391);
        assert!(v.checked_div_u128(0).is_err());
    }
}
