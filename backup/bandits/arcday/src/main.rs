//! arcrs - Rust mirror of arcdry.py (trade builder + free eth_call simulation) and arcclose.build_live.
//! Sends nothing, needs no wallet, reads no .env.
//!
//!   arcrs build --k <burns> --state <json|@file> [--exec <addr>] [--min-profit-wei <n>] [--amount-wei <n>]
//!               [--single] [--arc-per-100k <n>] [--tax-bps <n>] [--labels]
//!       prints the run(...) calldata as 0x hex (identical to arcdry.build_calls / arcclose.build_live)
//!   arcrs sim --calldata <hex> --rpc <url[,url..]> [--block latest|pending] [--state <json|@file>]
//!             [--artifact ArcExec.json] [--eth-usd <px>]
//!       eth_call with ArcExec injected at 0x2222..2222 (owner 0x1111..1111), prints the arcdry line + class
//!   arcrs classify --rpc <url> [--state <json>] [--block ..]     arcwatch2.classify at the current state
//!   arcrs dump-state --rpc <url[,url..]>                          the --state JSON arcdry.get_state() would use
//!   arcrs decode --calldata <hex>                                 list the calls inside a run() calldata
//!
//! Default --exec is arcdry's FAKE_EXEC 0x2222..2222 and --min-profit-wei 1, like the dry run.

mod abi;
mod close;
mod config;
mod rpc;
mod sign;
mod sim;
mod trade;
mod u256;

use std::collections::HashMap;

use anyhow::{anyhow, Context, Result};

use crate::config::*;
use crate::rpc::Rpc;
use crate::trade::{Params, State};

struct Args {
    cmd: String,
    opts: HashMap<String, String>,
}

impl Args {
    fn parse(argv: &[String]) -> Result<Self> {
        let cmd = argv.get(1).cloned().unwrap_or_default();
        let mut opts = HashMap::new();
        let mut i = 2;
        while i < argv.len() {
            let a = &argv[i];
            let Some(key) = a.strip_prefix("--") else {
                return Err(anyhow!("unexpected argument {a}"));
            };
            if key == "single" || key == "labels" || key == "live" || key == "forever" {
                opts.insert(key.to_string(), "1".to_string());
                i += 1;
                continue;
            }
            let v = argv
                .get(i + 1)
                .ok_or_else(|| anyhow!("--{key} needs a value"))?;
            opts.insert(key.to_string(), v.clone());
            i += 2;
        }
        Ok(Self { cmd, opts })
    }

    fn get(&self, k: &str) -> Option<&str> {
        self.opts.get(k).map(String::as_str)
    }

    fn need(&self, k: &str) -> Result<&str> {
        self.get(k).ok_or_else(|| anyhow!("--{k} is required"))
    }

    fn u128_opt(&self, k: &str) -> Result<Option<u128>> {
        match self.get(k) {
            None => Ok(None),
            Some(s) => {
                let s = s.trim().replace('_', "");
                let v = if let Some(h) = s.strip_prefix("0x") {
                    u128::from_str_radix(h, 16)
                } else {
                    s.parse::<u128>()
                }
                .with_context(|| format!("--{k}: not an integer: {s}"))?;
                Ok(Some(v))
            }
        }
    }

    /// --state is inline JSON or @path.
    fn state(&self) -> Result<Option<State>> {
        match self.get("state") {
            None => Ok(None),
            Some(s) => {
                let text = match s.strip_prefix('@') {
                    Some(p) => std::fs::read_to_string(p).with_context(|| format!("read {p}"))?,
                    None => s.to_string(),
                };
                Ok(Some(State::from_json(&text)?))
            }
        }
    }

    fn params(&self) -> Result<Params> {
        let d = Params::default();
        Ok(Params {
            arc_per_100k: self.u128_opt("arc-per-100k")?.unwrap_or(d.arc_per_100k),
            tax_bps: self.u128_opt("tax-bps")?.unwrap_or(d.tax_bps),
        })
    }

    fn rpcs(&self) -> Vec<String> {
        match self.get("rpc") {
            Some(s) => s
                .split(',')
                .map(|x| x.trim().to_string())
                .filter(|x| !x.is_empty())
                .collect(),
            None => DEFAULT_RPCS.iter().map(|s| s.to_string()).collect(),
        }
    }

    fn calldata(&self) -> Result<Vec<u8>> {
        let s = self.need("calldata")?;
        let text = match s.strip_prefix('@') {
            Some(p) => std::fs::read_to_string(p).with_context(|| format!("read {p}"))?,
            None => s.to_string(),
        };
        hex::decode(text.trim().trim_start_matches("0x")).context("--calldata: bad hex")
    }

    fn code(&self) -> Result<String> {
        match self.get("artifact") {
            Some(p) => sim::deployed_bytecode(
                &std::fs::read_to_string(p).with_context(|| format!("read {p}"))?,
            ),
            None => sim::deployed_bytecode(sim::EMBEDDED_ARTIFACT),
        }
    }
}

fn cmd_build(a: &Args) -> Result<()> {
    let k: u64 = a.need("k")?.parse().context("--k: not an integer")?;
    let st = a.state()?.ok_or_else(|| {
        anyhow!("--state <json|@file> is required (use `arcrs dump-state` to fetch it)")
    })?;
    let exec = abi::parse_address(a.get("exec").unwrap_or(FAKE_EXEC))?;
    let min_profit = a.u128_opt("min-profit-wei")?.unwrap_or(1);
    let amount = a.u128_opt("amount-wei")?;
    let single = a.get("single").is_some();
    let Some(b) = trade::build(k, &st, &a.params()?, &exec, min_profit, amount, single)? else {
        return Err(anyhow!("{k} burns: pools too thin for this size"));
    };
    if a.get("labels").is_some() {
        for (i, l) in b.labels.iter().enumerate() {
            eprintln!("#{i} {l}");
        }
        eprintln!(
            "k {} calls {} loan {} wei ({:.4} WETH), model w_in {} w_out {}",
            b.k,
            b.calls.len(),
            b.loan,
            sim::wei_f(b.loan),
            b.w_in,
            b.w_out
        );
    }
    println!("0x{}", hex::encode(&b.run_data));
    Ok(())
}

fn cmd_decode(a: &Args) -> Result<()> {
    let run = abi::decode_run(&SEL_RUN, &a.calldata()?)?;
    let shape = sim::shape_of(&run)?;
    println!(
        "token {} amount {} minProfit {} calls {} (k={}, single={})",
        abi::addr_hex(&run.token),
        run.amount,
        run.min_profit,
        run.calls.len(),
        shape.k,
        shape.single
    );
    for (i, (c, l)) in run.calls.iter().zip(&shape.labels).enumerate() {
        println!(
            "#{i} {} {} bytes  {l}",
            abi::addr_hex(&c.target),
            c.data.len()
        );
    }
    Ok(())
}

async fn cmd_sim(a: &Args) -> Result<()> {
    let calldata = a.calldata()?;
    let rpc = Rpc::new(a.rpcs())?;
    let block = a.get("block").unwrap_or("latest");
    let code = a.code()?;
    let st = a.state()?;
    let px = match a.get("eth-usd") {
        Some(s) => s.parse::<f64>().context("--eth-usd")?,
        None => match &st {
            Some(s) => s.eth_usd,
            None => rpc.eth_usd().await,
        },
    };
    // model (w_in, w_out) is only known from the pool state; arcdry prints it from the same build
    let model = match &st {
        Some(s) => {
            let run = abi::decode_run(&SEL_RUN, &calldata)?;
            let k = sim::shape_of(&run)?.k;
            trade::plan(k, s, &a.params()?)?
        }
        None => None,
    };
    let r = sim::simulate(&rpc, &calldata, block, &code, px, model, true).await?;
    println!("{}", r.line);
    println!(
        "class {} | cause {} | {} burns allowed | {}",
        r.class.cls, r.class.cause, r.class.allowed, r.class.note
    );
    Ok(())
}

async fn cmd_classify(a: &Args) -> Result<()> {
    let rpc = Rpc::new(a.rpcs())?;
    let st = match a.state()? {
        Some(s) => s,
        None => rpc.state().await?,
    };
    let block = a.get("block").unwrap_or("latest");
    let c = sim::classify_state(&rpc, &st, &a.params()?, block, &a.code()?).await?;
    println!(
        "LIMIT {} | cause {} | {} burns allowed | {}",
        c.cls, c.cause, c.allowed, c.note
    );
    Ok(())
}

async fn cmd_dump_state(a: &Args) -> Result<()> {
    let rpc = Rpc::new(a.rpcs())?;
    let st = rpc.state().await?;
    println!("{}", st.to_json());
    Ok(())
}

#[tokio::main]
async fn main() {
    let argv: Vec<String> = std::env::args().collect();
    let r = match Args::parse(&argv) {
        Err(e) => Err(e),
        Ok(a) => match a.cmd.as_str() {
            "build" => cmd_build(&a),
            "decode" => cmd_decode(&a),
            "sim" => cmd_sim(&a).await,
            "classify" => cmd_classify(&a).await,
            "dump-state" => cmd_dump_state(&a).await,
            "close" => close::close_main(&a).await,
            "deploy" => close::deploy_main(&a).await,
            "" | "-h" | "--help" | "help" => {
                eprintln!("usage: arcrs build|sim|classify|dump-state|decode|close|deploy ... (see the top of main.rs)");
                Ok(())
            }
            other => Err(anyhow!("unknown command {other}")),
        },
    };
    if let Err(e) = r {
        eprintln!("arcrs: {e:#}");
        std::process::exit(1);
    }
}
