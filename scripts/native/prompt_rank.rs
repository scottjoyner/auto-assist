//! Standalone arithmetic parity witness. Input must come from a validated receipt.
//! This is not a native Magnitude crate integration or an admission authority.
use std::io::{self, Read};
#[derive(Debug, Default, PartialEq, Eq)]
struct Stats {
    trials: u64,
    exact: u64,
    tokens: u64,
    elapsed_ms: u64,
}
fn rank(input: &str) -> Result<([Stats; 2], usize), &'static str> {
    if input.len() > 4096 {
        return Err("input_limit");
    }
    let expected = [
        ("OK", "baseline"),
        ("OK", "literal"),
        ("YES", "literal"),
        ("YES", "baseline"),
        ("NO", "baseline"),
        ("NO", "literal"),
    ];
    let mut totals = [Stats::default(), Stats::default()];
    let mut lines = input.lines();
    for (target, profile) in expected {
        let row: Vec<_> = lines.next().ok_or("missing_row")?.split('\t').collect();
        if row.len() != 6 || row[0] != target || row[1] != profile {
            return Err("case_identity");
        }
        let bit = |v: &str| match v {
            "0" => Ok(0u64),
            "1" => Ok(1u64),
            _ => Err("invalid_bit"),
        };
        let exact = bit(row[2])?;
        let stop = bit(row[3])?;
        let tokens = row[4].parse::<u64>().map_err(|_| "tokens")?;
        let elapsed = row[5].parse::<u64>().map_err(|_| "elapsed")?;
        if !(1..=16).contains(&tokens) || elapsed > 60_000 {
            return Err("measurement_range");
        }
        let s = &mut totals[usize::from(profile == "literal")];
        s.trials += 1;
        s.exact += exact * stop;
        s.tokens += tokens;
        s.elapsed_ms += elapsed;
    }
    if lines.next().is_some() {
        return Err("extra_row");
    }
    let key = |s: &Stats| (std::cmp::Reverse(s.exact), s.tokens, s.elapsed_ms);
    let winner = usize::from(key(&totals[1]) < key(&totals[0]));
    Ok((totals, winner))
}
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut input = String::new();
    io::stdin().take(4097).read_to_string(&mut input)?;
    let (s, w) = rank(&input).map_err(io::Error::other)?;
    for (i, name) in ["baseline", "literal"].iter().enumerate() {
        println!(
            "{}\t{}\t{}\t{}\t{}",
            name, s[i].trials, s[i].exact, s[i].tokens, s[i].elapsed_ms
        );
    }
    println!("observed_winner\t{}", ["baseline", "literal"][w]);
    println!("promotion_authorized\tfalse\nadmission\tHOLD");
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    const GOOD:&str="OK\tbaseline\t0\t1\t3\t1033\nOK\tliteral\t1\t1\t2\t894\nYES\tliteral\t1\t1\t3\t2438\nYES\tbaseline\t1\t1\t3\t2357\nNO\tbaseline\t1\t1\t2\t2226\nNO\tliteral\t1\t1\t2\t2315\n";
    #[test]
    fn parity() {
        let (s, w) = rank(GOOD).unwrap();
        assert_eq!(
            s[0],
            Stats {
                trials: 3,
                exact: 2,
                tokens: 8,
                elapsed_ms: 5616
            }
        );
        assert_eq!(
            s[1],
            Stats {
                trials: 3,
                exact: 3,
                tokens: 7,
                elapsed_ms: 5647
            }
        );
        assert_eq!(w, 1);
    }
    #[test]
    fn missing() {
        assert!(rank("").is_err());
    }
    #[test]
    fn wrong_case() {
        assert!(rank(&GOOD.replacen("OK", "NO", 1)).is_err());
    }
    #[test]
    fn extra() {
        assert!(rank(&format!("{GOOD}{GOOD}")).is_err());
    }
    #[test]
    fn budget() {
        assert!(rank(&GOOD.replacen("\t3\t1033", "\t17\t1033", 1)).is_err());
    }
    #[test]
    fn invalid_flag() {
        assert!(rank(&GOOD.replacen("\t0\t1\t", "\t2\t1\t", 1)).is_err());
    }
    #[test]
    fn stop_gate() {
        let (s, _) = rank(&GOOD.replacen("\t1\t1\t2\t894", "\t1\t0\t2\t894", 1)).unwrap();
        assert_eq!(s[1].exact, 2);
    }
    #[test]
    fn elapsed_cap() {
        assert!(rank(&GOOD.replacen("1033", "60001", 1)).is_err());
    }
    #[test]
    fn input_cap() {
        assert!(rank(&"x".repeat(4097)).is_err());
    }
}
