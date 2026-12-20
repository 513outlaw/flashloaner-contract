//! arcdry.plan / arcdry.build_calls / arcclose.build_live as a pure function of (k, pool state, executor, minProfit).

use anyhow::{anyhow, Context, Result};
use serde_json::Value;

use crate::abi::{self, Call};
use crate::config::*;
use crate::u256::U256;

/// What arcdry.get_state() fetches: (reserve0, reserve1) of the three V2 pairs and the redeem contract's ARC balance.
/// `eth_usd` is the Chainlink price arcdry.eth_usd() reads (optional in the JSON, defaults to the Python fallback).
#[derive(Debug, Clone, PartialEq)]
pub struct State {
    pub wv: (u128, u128),
    pub vr: (u128, u128),
    pub wa: (u128, u128),
    pub arc_bal: u128,
    pub eth_usd: f64,
}

fn json_u128(v: &Value, what: &str) -> Result<u128> {
    match v {
        Value::Number(n) => n
            .to_string()
            .parse::<u128>()
            .with_context(|| format!("{what}: not a non-negative integer: {n}")),
        Value::String(s) => {
            let s = s.trim();
            if let Some(h) = s.strip_prefix("0x") {
                u128::from_str_radix(h, 16).with_context(|| format!("{what}: bad hex {s}"))
            } else {
                s.parse::<u128>()
                    .with_context(|| format!("{what}: bad integer {s}"))
            }
        }
        other => Err(anyhow!("{what}: expected a number, got {other}")),
    }
}

fn json_pair(v: &Value, what: &str) -> Result<(u128, u128)> {
    let arr = v
        .as_array()
        .ok_or_else(|| anyhow!("{what}: expected [reserve0, reserve1]"))?;
    if arr.len() != 2 {
        return Err(anyhow!(
            "{what}: expected exactly 2 reserves, got {}",
            arr.len()
        ));
    }
    Ok((json_u128(&arr[0], what)?, json_u128(&arr[1], what)?))
}

impl State {
    /// Parse `{"wv":[r0,r1],"vr":[r0,r1],"wa":[r0,r1],"arc_bal":n,"eth_usd":2400.0}` (eth_usd optional).
    pub fn from_json(s: &str) -> Result<Self> {
        let v: Value = serde_json::from_str(s).context("state JSON")?;
        let get = |k: &str| {
            v.get(k)
                .ok_or_else(|| anyhow!("state JSON is missing \"{k}\""))
        };
        let eth_usd = match v.get("eth_usd") {
            None | Some(Value::Null) => FALLBACK_ETH_PX,
            Some(Value::Number(n)) => n
                .to_string()
                .parse::<f64>()
                .context("eth_usd is not a number")?,
            Some(other) => return Err(anyhow!("eth_usd: expected a number, got {other}")),
        };
        Ok(Self {
            wv: json_pair(get("wv")?, "wv")?,
            vr: json_pair(get("vr")?, "vr")?,
            wa: json_pair(get("wa")?, "wa")?,
            arc_bal: json_u128(get("arc_bal")?, "arc_bal")?,
            eth_usd,
        })
    }

    pub fn to_json(&self) -> String {
        format!(
            "{{\"wv\": [{}, {}], \"vr\": [{}, {}], \"wa\": [{}, {}], \"arc_bal\": {}, \"eth_usd\": {}}}",
            self.wv.0, self.wv.1, self.vr.0, self.vr.1, self.wa.0, self.wa.1, self.arc_bal, self.eth_usd
        )
    }
}

/// Tunables arcdry reads from the environment (ARC_PER_100K, ARC_TAX_BPS).
#[derive(Debug, Clone, Copy)]
pub struct Params {
    pub arc_per_100k: u128,
    pub tax_bps: u128,
}

impl Default for Params {
    fn default() -> Self {
        Self {
            arc_per_100k: ARC_PER_100K_DEFAULT,
            tax_bps: REACTOR_TAX_BPS_DEFAULT,
        }
    }
}

/// arcdry.v2_out: a_in * 997 * r_out // (r_in * 1000 + a_in * 997)
pub fn v2_out(a_in: u128, r_in: u128, r_out: u128) -> Result<u128> {
    let num = U256::mul_u128_u128(a_in, r_out).checked_mul_u128(997)?;
    let den = U256::mul_u128_u128(r_in, 1000)
        .checked_add(U256::mul_u128_u128(a_in, 997))?
        .to_u128()
        .context("v2_out denominator exceeds u128")?;
    num.checked_div_u128(den)?
        .to_u128()
        .context("v2_out result exceeds u128")
}

/// arcdry.v2_in: None when a_out >= r_out, else r_in * a_out * 1000 // ((r_out - a_out) * 997) + 1
pub fn v2_in(a_out: u128, r_in: u128, r_out: u128) -> Result<Option<u128>> {
    if a_out >= r_out {
        return Ok(None);
    }
    let num = U256::mul_u128_u128(r_in, a_out).checked_mul_u128(1000)?;
    let den = (r_out - a_out)
        .checked_mul(997)
        .ok_or_else(|| anyhow!("v2_in denominator exceeds u128"))?;
    let q = num
        .checked_div_u128(den)?
        .to_u128()
        .context("v2_in result exceeds u128")?;
    Ok(Some(
        q.checked_add(1).ok_or_else(|| anyhow!("v2_in overflow"))?,
    ))
}

/// `-(-n * 10000 // (10000 - tax_bps))`: ceiling division in Python.
fn gross_reactor(n: u128, tax_bps: u128) -> Result<u128> {
    let den = 10_000u128
        .checked_sub(tax_bps)
        .filter(|d| *d > 0)
        .ok_or_else(|| anyhow!("tax bps {tax_bps} must be below 10000"))?;
    let num = n
        .checked_mul(10_000)
        .ok_or_else(|| anyhow!("gross overflow"))?;
    Ok(num.div_ceil(den))
}

/// arcdry.plan(k, res) -> (w_in, w_out), or None when a pool is too thin.
pub fn plan(k: u64, st: &State, p: &Params) -> Result<Option<(u128, u128)>> {
    let n = burn_units(k)?;
    let gross = gross_reactor(n, p.tax_bps)?;
    let Some(v_need) = v2_in(gross, st.vr.0, st.vr.1)? else {
        return Ok(None);
    };
    let Some(w_in) = v2_in(v_need, st.wv.1, st.wv.0)? else {
        return Ok(None);
    };
    let arc = arc_units(k, p)?;
    Ok(Some((w_in, v2_out(arc, st.wa.1, st.wa.0)?)))
}

fn burn_units(k: u64) -> Result<u128> {
    u128::from(k)
        .checked_mul(REACTOR_PER_BURN)
        .and_then(|x| x.checked_mul(E18))
        .ok_or_else(|| anyhow!("k too large"))
}

fn arc_units(k: u64, p: &Params) -> Result<u128> {
    u128::from(k)
        .checked_mul(p.arc_per_100k)
        .and_then(|x| x.checked_mul(E18))
        .ok_or_else(|| anyhow!("k too large"))
}

/// Python `int(x * f)` with x an int and f a float: x converts to the nearest double (ties to even, same as Rust's
/// `as f64`), the product is a double, int() truncates toward zero. Kept in float on purpose: byte parity with
/// arcdry needs the same rounding, so these two slippage bounds are the only non-integer amounts in the trade.
fn py_int_times_float(x: u128, f: f64) -> Result<u128> {
    let v = (x as f64) * f;
    if !v.is_finite() || v < 0.0 || v >= u128::MAX as f64 {
        return Err(anyhow!("slippage bound out of range"));
    }
    Ok(v as u128)
}

#[derive(Debug, Clone)]
pub struct Built {
    pub k: u64,
    /// max_in: the flash-loan amount arcdry uses
    pub loan: u128,
    pub w_in: u128,
    pub w_out: u128,
    pub labels: Vec<String>,
    pub calls: Vec<Call>,
    /// run(...) calldata with selector
    pub run_data: Vec<u8>,
}

/// arcdry.build_calls(k, res) with FAKE_EXEC replaced by `exec` and minProfit by `min_profit`
/// (arcclose.build_live). `amount` overrides the flash-loan amount (default max_in, as arcdry). `single` is
/// arcdry's one-call-for-everything variant.
pub fn build(
    k: u64,
    st: &State,
    p: &Params,
    exec: &[u8; 20],
    min_profit: u128,
    amount: Option<u128>,
    single: bool,
) -> Result<Option<Built>> {
    if k == 0 {
        return Err(anyhow!("k must be at least 1"));
    }
    let Some((w_in, w_out)) = plan(k, st, p)? else {
        return Ok(None);
    };
    let n = burn_units(k)?;
    let gross = gross_reactor(n, p.tax_bps)?;
    let max_in = py_int_times_float(w_in, 1.0 + SLACK)?;
    let min_out = py_int_times_float(w_out, 1.0 - SLACK)?;
    let arc = arc_units(k, p)?;
    let weth = abi::parse_address(WETH)?;
    let virt = abi::parse_address(VIRTUAL)?;
    let reactor = abi::parse_address(REACTOR)?;
    let arc_t = abi::parse_address(ARC)?;
    let redeem = abi::parse_address(REDEEM)?;
    let router = abi::parse_address(ROUTER)?;

    let mut labels: Vec<String> = Vec::new();
    let mut calls: Vec<Call> = Vec::new();
    let mut add = |label: String, target: [u8; 20], data: Vec<u8>| {
        labels.push(label);
        calls.push(Call { target, data });
    };
    add(
        "approve WETH to router".into(),
        weth,
        abi::approve(&SEL_APPROVE, &router, max_in),
    );
    add(
        "buy Reactor (WETH>VIRTUAL>Reactor)".into(),
        router,
        abi::swap(
            &SEL_BUY,
            gross,
            max_in,
            &[weth, virt, reactor],
            exec,
            DEADLINE,
        ),
    );
    add(
        "approve Reactor to redeem".into(),
        reactor,
        abi::approve(&SEL_APPROVE, &redeem, n),
    );
    if single {
        add(
            "redeem ONE call for the whole amount".into(),
            redeem,
            abi::one_uint(&SEL_REDEEM, n),
        );
    } else {
        for i in 0..k {
            add(
                format!("redeem burn #{} of {k}", i + 1),
                redeem,
                abi::one_uint(&SEL_REDEEM, REACTOR_PER_BURN * E18),
            );
        }
    }
    add(
        "approve ARC to router".into(),
        arc_t,
        abi::approve(&SEL_APPROVE, &router, arc),
    );
    add(
        "sell ARC for WETH".into(),
        router,
        abi::swap(&SEL_SELL, arc, min_out, &[arc_t, weth], exec, DEADLINE),
    );
    let loan = amount.unwrap_or(max_in);
    let run_data = abi::encode_run(&SEL_RUN, &weth, loan, min_profit, &calls);
    Ok(Some(Built {
        k,
        loan,
        w_in,
        w_out,
        labels,
        calls,
        run_data,
    }))
}

/// Labels for the calls of an already-built run() calldata (what arcdry's `labels` list would say), derived from
/// the call list itself: index 0..2 are the approve/buy/approve, then burns, then approve/sell.
pub fn labels_for(calls: &[Call]) -> Vec<String> {
    let burns = calls
        .iter()
        .filter(|c| c.data.len() >= 4 && c.data[..4] == SEL_REDEEM)
        .count();
    let mut out = Vec::with_capacity(calls.len());
    let mut burn_i = 0usize;
    for c in calls {
        let is_burn = c.data.len() >= 4 && c.data[..4] == SEL_REDEEM;
        let l = if is_burn {
            burn_i += 1;
            if burns == 1
                && burn_i == 1
                && c.data.len() == 36
                && abi::decode_uint(&c.data[4..]).ok() != Some(REACTOR_PER_BURN * E18)
            {
                "redeem ONE call for the whole amount".to_string()
            } else {
                format!("redeem burn #{burn_i} of {burns}")
            }
        } else {
            match out.len() {
                0 => "approve WETH to router".to_string(),
                1 => "buy Reactor (WETH>VIRTUAL>Reactor)".to_string(),
                2 => "approve Reactor to redeem".to_string(),
                _ if burn_i == burns && c.data.len() >= 4 && c.data[..4] == SEL_APPROVE => {
                    "approve ARC to router".to_string()
                }
                _ => "sell ARC for WETH".to_string(),
            }
        };
        out.push(l);
    }
    out
}

#[cfg(test)]
pub mod tests {
    use super::*;

    /// The replayed Oct 18 pool state arcdry.offline() / arcclose.selftest() use.
    pub fn oct18() -> State {
        State {
            wv: (987742377779558163307600, 269311745828234104021),
            vr: (11844173773980505642120, 522273214323828261557198258),
            wa: (
                2154583032033123345 + 70638100260983570,
                3926275931474054816680716 - 125000 * E18,
            ),
            arc_bal: 0,
            eth_usd: FALLBACK_ETH_PX,
        }
    }

    #[test]
    fn plan_matches_python() {
        let st = oct18();
        let p = Params::default();
        // values printed by arcdry.build_calls(k, res) for this state
        for (k, w_in, w_out, loan) in [
            (
                1u64,
                628460704465528u128,
                1458123377424873u128,
                647314525599493u128,
            ),
            (50, 31727386159354920, 70638100260983570, 32679207744135568),
            (
                300,
                200260452412391230,
                365772613024817285,
                206268265984762976,
            ),
        ] {
            let (a, b) = plan(k, &st, &p).unwrap().unwrap();
            assert_eq!((a, b), (w_in, w_out), "k={k}");
            let fake = abi::parse_address(FAKE_EXEC).unwrap();
            let built = build(k, &st, &p, &fake, 1, None, false).unwrap().unwrap();
            assert_eq!(built.loan, loan, "k={k}");
            assert_eq!(built.calls.len(), k as usize + 5);
            assert_eq!(labels_for(&built.calls), built.labels);
        }
        assert_eq!(
            build(
                300,
                &st,
                &p,
                &abi::parse_address(FAKE_EXEC).unwrap(),
                1,
                None,
                false
            )
            .unwrap()
            .unwrap()
            .run_data
            .len(),
            59300
        );
    }

    #[test]
    fn k1_calldata_matches_eth_abi() {
        // arcdry.build_calls(1, res)["run_data"].hex() for the Oct 18 state
        let want = include_str!("../tests/k1_fake.hex").trim();
        let st = oct18();
        let fake = abi::parse_address(FAKE_EXEC).unwrap();
        let b = build(1, &st, &Params::default(), &fake, 1, None, false)
            .unwrap()
            .unwrap();
        assert_eq!(hex::encode(&b.run_data), want);
        // arcclose.build_live(res, 1, 0x85d4..a835, 5e15)["live_data"].hex()
        let want_live = include_str!("../tests/k1_live.hex").trim();
        let real = abi::parse_address("0x85d479d327da915ca313dbf3aa4524be4794a835").unwrap();
        let b = build(
            1,
            &st,
            &Params::default(),
            &real,
            5_000_000_000_000_000,
            None,
            false,
        )
        .unwrap()
        .unwrap();
        assert_eq!(hex::encode(&b.run_data), want_live);
    }

    #[test]
    fn thin_pools_and_state_json() {
        let mut st = oct18();
        st.vr.1 = 1;
        assert!(plan(1, &st, &Params::default()).unwrap().is_none());
        let s = oct18();
        let back = State::from_json(&s.to_json()).unwrap();
        assert_eq!(back, s);
        let hexed = r#"{"wv":["0x10","32"],"vr":[1,2],"wa":[3,4],"arc_bal":"7"}"#;
        let st = State::from_json(hexed).unwrap();
        assert_eq!(st.wv, (16, 32));
        assert_eq!(st.eth_usd, FALLBACK_ETH_PX);
        assert!(State::from_json(r#"{"wv":[1,2]}"#).is_err());
        assert!(State::from_json(r#"{"wv":[1,2,3],"vr":[1,2],"wa":[3,4],"arc_bal":1}"#).is_err());
        assert!(build(0, &s, &Params::default(), &[0u8; 20], 0, None, false).is_err());
    }
}
