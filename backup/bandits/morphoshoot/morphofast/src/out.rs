//! out.rs - timestamps (with the DATE, in UTC) and the CSV log.

use std::fs::OpenOptions;
use std::io::Write;
use std::time::{SystemTime, UNIX_EPOCH};

pub fn now_ms() -> u128 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0)
}

/// "2026-11-09 17:22:41.700" (UTC). Dates are included so old lines can never be mistaken for today.
pub fn ts() -> String {
    let ms = now_ms();
    let secs = (ms / 1000) as i64;
    let days = secs.div_euclid(86_400);
    let sod = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:03}",
        y,
        m,
        d,
        sod / 3600,
        (sod % 3600) / 60,
        sod % 60,
        ms % 1000
    )
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

pub const CSV_HEADER: &str =
    "time_utc,kind,block,feed_delay_ms,ms_ready,collateral,loan,hf,debt_usd,bonus_usd,user,market,note";

pub fn csv(path: &str, row: &[String]) {
    let new = !std::path::Path::new(path).exists();
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
        if new {
            let _ = writeln!(f, "{CSV_HEADER}");
        }
        let line: Vec<String> = row.iter().map(|c| c.replace(',', ";")).collect();
        let _ = writeln!(f, "{}", line.join(","));
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn dates() {
        assert_eq!(super::civil_from_days(0), (1970, 1, 1));
        assert_eq!(super::civil_from_days(20_401), (2025, 11, 9));
    }
}
