//! R005: policy-corrected capacity observation normalization.
//! Standalone advisory-only CLI: JSONL input -> JSONL normalized capacity evidence.
//! It does not dispatch tasks or authorize execution.
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, BufRead, Read, Write};

fn active(node: &Value) -> bool {
    node["online"].as_bool() == Some(true)
        && node["service_ok"].as_bool() == Some(true)
        && node["is_blocked"].as_bool() != Some(true)
        && node["control_mode"].as_str().unwrap_or("normal") == "normal"
}
fn positive_int(v: &Value, max: i64) -> Option<i64> {
    let n = v.as_i64()?;
    (n > 0 && n <= max).then_some(n)
}
fn valid_tps(v: &Value) -> Option<f64> {
    let n = v.as_f64()?;
    (n.is_finite() && n > 0.0 && n <= 1_000_000.0).then_some(n)
}
fn rows<'a>(v: &'a Value) -> Result<&'a [Value], String> {
    let a = v.as_array().ok_or("expected array")?;
    if a.len() > 10_000 || a.iter().any(|x| !x.is_object()) {
        return Err("invalid rows or row bound".into());
    }
    Ok(a)
}
fn required_id(v: &Value, key: &str) -> Option<String> {
    let s = v[key].as_str()?;
    (s.len() <= 128 && !s.is_empty()).then(|| s.to_owned())
}
pub fn normalize(v: &Value) -> Result<Value, String> {
    let nodes = rows(&v["nodes"])?;
    let entries = rows(&v["value_matrix"]["entries"])?;
    let now = v["observed_at_unix_ms"].as_i64().ok_or("missing observation clock")?;
    if now < 0 { return Err("negative observation clock".into()); }
    let max_age = positive_int(&v["max_age_ms"], 86_400_000).ok_or("invalid max_age_ms")?;
    let mut accepted_nodes = BTreeMap::<String, i64>::new();
    let mut rejected_nodes = 0_usize;
    let mut duplicate_nodes = 0_usize;
    let mut seen_nodes = BTreeSet::new();
    for node in nodes {
        let Some(id) = required_id(node, "id") else { rejected_nodes += 1; continue };
        if !seen_nodes.insert(id.clone()) {
            duplicate_nodes += 1;
            // Fail closed on conflicting or duplicate node observations.
            accepted_nodes.remove(&id);
            continue;
        }
        let ts = node["observed_at_unix_ms"].as_i64();
        let fresh = ts.is_some_and(|t| t <= now && now.checked_sub(t).is_some_and(|age| age <= max_age));
        if active(node) && fresh {
            if let Some(slots) = positive_int(&node["max_concurrent"], 4096) {
                accepted_nodes.insert(id, slots);
                continue;
            }
        }
        rejected_nodes += 1;
    }
    let mut accepted_models = BTreeMap::<(String, String), f64>::new();
    let mut rejected_models = 0_usize;
    let mut duplicate_models = 0_usize;
    let mut seen_models = BTreeSet::new();
    for entry in entries {
        let key = match (required_id(entry, "node_id"), required_id(entry, "model_id")) {
            (Some(n), Some(m)) => (n, m),
            _ => { rejected_models += 1; continue }
        };
        if !seen_models.insert(key.clone()) {
            duplicate_models += 1;
            accepted_models.remove(&key);
            continue;
        }
        let ts = entry["observed_at_unix_ms"].as_i64();
        let fresh = ts.is_some_and(|t| t <= now && now.checked_sub(t).is_some_and(|age| age <= max_age));
        if fresh && entry["loaded"].as_bool() == Some(true)
            && entry["online"].as_bool() == Some(true)
            && accepted_nodes.contains_key(&key.0) {
            if let Some(tps) = valid_tps(&entry["tokens_per_second"]) {
                accepted_models.insert(key, tps);
                continue;
            }
        }
        rejected_models += 1;
    }
    let slots = accepted_nodes.values().try_fold(0_i64, |acc, n|
        acc.checked_add(*n).ok_or("capacity overflow"))?;
    let tps: f64 = accepted_models.values().sum();
    if !tps.is_finite() { return Err("throughput overflow".into()); }
    Ok(json!({
        "eligible_slots": slots,
        "verified_loaded_tps": tps,
        "eligible_node_count": accepted_nodes.len(),
        "eligible_model_count": accepted_models.len(),
        "rejected_node_observations": rejected_nodes,
        "duplicate_node_observations": duplicate_nodes,
        "rejected_model_observations": rejected_models,
        "duplicate_model_observations": duplicate_models,
        "advisory_only": true,
        "admission_authorized": false,
        "force_kill": false
    }))
}
fn main() {
    let stdin = io::stdin();
    let mut stdout = io::BufWriter::new(io::stdout().lock());
    let mut input = stdin.lock();
    loop {
        let mut line = Vec::new();
        let n = match (&mut input).take(1_048_577).read_until(b'\n', &mut line) {
            Ok(n) if n <= 1_048_576 => n, _ => std::process::exit(2)
        };
        if n == 0 { break; }
        let v: Value = match serde_json::from_slice(&line) { Ok(x) => x, Err(_) => std::process::exit(2) };
        let result = match normalize(&v) { Ok(x) => x, Err(_) => std::process::exit(2) };
        if writeln!(stdout, "{result}").is_err() { std::process::exit(2); }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn sample() -> Value {
        json!({"observed_at_unix_ms":1000,"max_age_ms":200,
          "nodes":[{"id":"a","online":true,"service_ok":true,"max_concurrent":4,"observed_at_unix_ms":900}],
          "value_matrix":{"entries":[{"node_id":"a","model_id":"m","loaded":true,"online":true,"tokens_per_second":25.0,"observed_at_unix_ms":900}]}})
    }
    #[test] fn healthy() { let r=normalize(&sample()).unwrap(); assert_eq!(r["eligible_slots"],4); assert_eq!(r["verified_loaded_tps"],25.0); assert_eq!(r["admission_authorized"],false); }
    #[test] fn blocked() { let mut v=sample(); v["nodes"][0]["is_blocked"]=json!(true); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn maintenance() { let mut v=sample(); v["nodes"][0]["control_mode"]=json!("maintenance"); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn stale() { let mut v=sample(); v["nodes"][0]["observed_at_unix_ms"]=json!(799); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn future() { let mut v=sample(); v["nodes"][0]["observed_at_unix_ms"]=json!(1001); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn duplicate_model() { let mut v=sample(); let copy=v["value_matrix"]["entries"][0].clone(); v["value_matrix"]["entries"].as_array_mut().unwrap().push(copy); assert_eq!(normalize(&v).unwrap()["verified_loaded_tps"],0.0); }
    #[test] fn duplicate_node() { let mut v=sample(); let copy=v["nodes"][0].clone(); v["nodes"].as_array_mut().unwrap().push(copy); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn negative_tps() { let mut v=sample(); v["value_matrix"]["entries"][0]["tokens_per_second"]=json!(-2.0); assert_eq!(normalize(&v).unwrap()["verified_loaded_tps"],0.0); }
    #[test] fn zero_tps() { let mut v=sample(); v["value_matrix"]["entries"][0]["tokens_per_second"]=json!(0); assert_eq!(normalize(&v).unwrap()["verified_loaded_tps"],0.0); }
    #[test] fn unknown_identity() { let mut v=sample(); v["nodes"][0].as_object_mut().unwrap().remove("id"); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn unknown_model_node() { let mut v=sample(); v["value_matrix"]["entries"][0]["node_id"]=json!("b"); assert_eq!(normalize(&v).unwrap()["verified_loaded_tps"],0.0); }
    #[test] fn missing_clock() { let mut v=sample(); v.as_object_mut().unwrap().remove("observed_at_unix_ms"); assert!(normalize(&v).is_err()); }
    #[test] fn invalid_age() { let mut v=sample(); v["max_age_ms"]=json!(0); assert!(normalize(&v).is_err()); }
    #[test] fn extreme_negative_timestamp() { let mut v=sample(); v["nodes"][0]["observed_at_unix_ms"]=json!(i64::MIN); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn triple_duplicate_node() { let mut v=sample(); let n=v["nodes"][0].clone(); v["nodes"].as_array_mut().unwrap().extend([n.clone(),n]); assert_eq!(normalize(&v).unwrap()["eligible_slots"],0); }
    #[test] fn triple_duplicate_model() { let mut v=sample(); let n=v["value_matrix"]["entries"][0].clone(); v["value_matrix"]["entries"].as_array_mut().unwrap().extend([n.clone(),n]); assert_eq!(normalize(&v).unwrap()["verified_loaded_tps"],0.0); }
    #[test] fn idempotent() { let v=sample(); assert_eq!(normalize(&v).unwrap(),normalize(&v).unwrap()); }
}
