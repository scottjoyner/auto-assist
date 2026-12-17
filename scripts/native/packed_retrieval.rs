//! Offline packed sign-bit candidate ranking and INT4 reranking witness.
use std::io::{self, Read};
use std::time::Instant;
const DIM: usize = 384;
const SIGN: usize = 48;
const Q4: usize = 196;
const MAX: usize = 128;
fn hamming(a: &[u8; SIGN], b: &[u8; SIGN]) -> u32 {
    a.chunks_exact(8)
        .zip(b.chunks_exact(8))
        .map(|(x, y)| {
            (u64::from_le_bytes(x.try_into().unwrap()) ^ u64::from_le_bytes(y.try_into().unwrap()))
                .count_ones()
        })
        .sum()
}
fn int4(raw: &[u8; Q4]) -> Result<[f32; DIM], &'static str> {
    let scale = f32::from_le_bytes(raw[..4].try_into().unwrap());
    if !scale.is_finite() || !(scale > 0.0 && scale <= 1.0) {
        return Err("scale");
    }
    let mut v = [0f32; DIM];
    for (i, &byte) in raw[4..].iter().enumerate() {
        for (j, n) in [byte & 15, byte >> 4].into_iter().enumerate() {
            if n == 8 {
                return Err("reserved_code");
            }
            v[i * 2 + j] = ((if n < 8 { n as i8 } else { n as i8 - 16 }) as f32) * scale;
        }
    }
    let norm = v.iter().map(|x| x * x).sum::<f32>().sqrt();
    if !norm.is_finite() || norm == 0.0 {
        return Err("norm");
    }
    for x in &mut v {
        *x /= norm;
    }
    Ok(v)
}
fn candidates(q: &[u8; SIGN], docs: &[[u8; SIGN]]) -> Vec<usize> {
    let mut order: Vec<_> = (0..docs.len()).collect();
    order.sort_by_key(|&i| (hamming(q, &docs[i]), i));
    order
}
fn rerank(q: &[f32; DIM], docs: &[[f32; DIM]], order: &[usize]) -> Vec<usize> {
    let score = |i: usize| {
        q.iter()
            .zip(docs[i].iter())
            .map(|(a, b)| a * b)
            .sum::<f32>()
    };
    let mut out = order.to_vec();
    out.sort_by(|&a, &b| score(b).total_cmp(&score(a)).then(a.cmp(&b)));
    out
}
fn run(raw: &[u8]) -> Result<(), &'static str> {
    if raw.len() < 4 {
        return Err("header");
    }
    let n = u16::from_le_bytes(raw[..2].try_into().unwrap()) as usize;
    let m = u16::from_le_bytes(raw[2..4].try_into().unwrap()) as usize;
    if !(1..=MAX).contains(&n)
        || !(1..=MAX).contains(&m)
        || raw.len() != 4 + n * (SIGN + Q4) + m * (SIGN + DIM * 4)
    {
        return Err("length");
    }
    let mut signs = Vec::new();
    let mut ints = Vec::new();
    let mut pos = 4;
    for _ in 0..n {
        let s: [u8; SIGN] = raw[pos..pos + SIGN].try_into().unwrap();
        pos += SIGN;
        let v = int4(raw[pos..pos + Q4].try_into().unwrap())?;
        pos += Q4;
        signs.push(s);
        ints.push(v);
    }
    for _ in 0..m {
        let s = raw[pos..pos + SIGN].try_into().unwrap();
        pos += SIGN;
        let mut q = [0f32; DIM];
        for x in &mut q {
            *x = f32::from_le_bytes(raw[pos..pos + 4].try_into().unwrap());
            pos += 4;
        }
        let norm = q.iter().map(|x| x * x).sum::<f32>();
        if !norm.is_finite() || (norm - 1.0).abs() > 0.001 {
            return Err("query_norm");
        }
        let order = candidates(&s, &signs);
        print!("candidate");
        for i in &order {
            print!("\t{i}");
        }
        println!();
        for k in [1usize, 3, 6, 12] {
            let k = k.min(n);
            print!("rerank\t{k}");
            for i in rerank(&q, &ints, &order[..k]) {
                print!("\t{i}");
            }
            println!();
        }
    }
    Ok(())
}
fn benchmark() {
    let mut seed = 42u64;
    let mut next = || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed
    };
    let mut docs = vec![[0u8; SIGN]; 100_000];
    for d in &mut docs {
        for c in d.chunks_exact_mut(8) {
            c.copy_from_slice(&next().to_le_bytes());
        }
    }
    let q = docs[0];
    let start = Instant::now();
    let mut checksum = 0u64;
    for _ in 0..20 {
        for d in &docs {
            checksum += hamming(std::hint::black_box(&q), std::hint::black_box(d)) as u64;
        }
    }
    let ns = start.elapsed().as_nanos();
    println!("benchmark\t2000000\t{ns}\t{checksum}");
}
fn main() -> Result<(), Box<dyn std::error::Error>> {
    if std::env::args().nth(1).as_deref() == Some("--benchmark") {
        benchmark();
        return Ok(());
    }
    let mut raw = Vec::new();
    io::stdin()
        .take((4 + MAX * (SIGN + Q4) + MAX * (SIGN + DIM * 4) + 1) as u64)
        .read_to_end(&mut raw)?;
    run(&raw).map_err(io::Error::other)?;
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bit_distance() {
        assert_eq!(hamming(&[0; SIGN], &[255; SIGN]), 384);
        assert_eq!(hamming(&[4; SIGN], &[4; SIGN]), 0);
        assert_eq!(hamming(&[1; SIGN], &[0; SIGN]), 48);
    }
    #[test]
    fn signed_nibbles() {
        let mut b = [0u8; Q4];
        b[..4].copy_from_slice(&0.1f32.to_le_bytes());
        b[4] = 0x7f;
        let q = int4(&b).unwrap();
        assert!(q[0] < 0.0 && q[1] > 0.0);
        assert!((q.iter().map(|x| x * x).sum::<f32>() - 1.0).abs() < 1e-6);
    }
    #[test]
    fn bad_scale() {
        assert!(int4(&[0; Q4]).is_err());
    }
    #[test]
    fn reserved() {
        let mut b = [0u8; Q4];
        b[..4].copy_from_slice(&0.1f32.to_le_bytes());
        b[4] = 8;
        assert!(int4(&b).is_err());
    }
    #[test]
    fn tie_order() {
        assert_eq!(
            candidates(&[0; SIGN], &[[1; SIGN], [0; SIGN], [0; SIGN]]),
            vec![1, 2, 0]
        );
    }
    #[test]
    fn invalid_frame() {
        assert!(run(&[]).is_err());
        assert!(run(&[1, 0, 1, 0]).is_err());
    }
}
