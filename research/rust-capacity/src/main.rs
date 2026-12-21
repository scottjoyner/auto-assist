//! Research-only capacity forecast port. No scheduling or external effects.
use serde_json::{Value, json};
use std::{collections::BTreeMap, io::{self, BufRead, Read, Write}};
type Result<T> = std::result::Result<T, String>;
const MAX_LINE: u64 = 1_048_576;
const MAX_ROWS: usize = 10_000;

fn truth(v: &Value) -> bool {
    match v {
        Value::Null => false, Value::Bool(x) => *x,
        Value::Number(x) => x.as_f64().is_some_and(|n| n != 0.0),
        Value::String(x) => !x.is_empty(), Value::Array(x) => !x.is_empty(),
        Value::Object(x) => !x.is_empty(),
    }
}
fn first<'a>(a: &'a Value, b: &'a Value) -> &'a Value {
    if truth(a) { a } else { b }
}
fn string(v: &Value, default: &str) -> Result<String> {
    if !truth(v) { return Ok(default.to_owned()); }
    v.as_str().map(str::to_owned).ok_or_else(|| "expected string".into())
}
fn int(v: &Value, default: i64) -> Result<i64> {
    if !truth(v) { return Ok(default); }
    if let Some(x) = v.as_i64() { return Ok(x); }
    if let Some(x) = v.as_bool() { return Ok(i64::from(x)); }
    if let Some(x) = v.as_str() {
        return x.trim().parse::<i64>().map_err(|_| "invalid integer".into());
    }
    if let Some(x) = v.as_f64() {
        if x.is_finite() && x >= i64::MIN as f64 && x < -(i64::MIN as f64) {
            return Ok(x.trunc() as i64);
        }
    }
    Err("integer outside supported range".into())
}
fn number(v: &Value) -> Result<f64> {
    let x = if let Some(b) = v.as_bool() { if b {1.0} else {0.0} }
        else if let Some(x) = v.as_f64() { x }
        else if let Some(s) = v.as_str() { s.trim().parse().map_err(|_| "invalid number")? }
        else { return Err("invalid number".into()); };
    if x.is_finite() { Ok(x) } else { Err("nonfinite number".into()) }
}
fn rounded(x: f64, places: usize) -> Result<f64> {
    if !x.is_finite() { return Err("nonfinite arithmetic".into()); }
    format!("{x:.places$}").parse().map_err(|_| "rounding failed".into())
}
fn rows(v: &Value) -> Result<&[Value]> {
    if v.is_null() { return Ok(&[]); }
    let a = v.as_array().ok_or("expected array")?;
    if a.len() > MAX_ROWS || a.iter().any(|x| !x.is_object()) {
        return Err("row bound or row shape violation".into());
    }
    Ok(a)
}
fn payload(task: &Value) -> Result<Value> {
    let p = first(&task["payload"], &task["payload_json"]);
    if !truth(p) { return Ok(json!({})); }
    let decoded = match p.as_str() {
        Some(s) => serde_json::from_str(s).unwrap_or_else(|_| json!({})),
        None => p.clone(),
    };
    if decoded.is_object() { Ok(decoded) } else { Err("payload is not an object".into()) }
}
fn family(t: &Value) -> Result<String> {
    let p = payload(t)?;
    let v = string(first(&p["task_family"], &t["kind"]), "general")?.to_lowercase();
    for f in ["coding", "reasoning", "extraction", "summarization", "tool_use", "long_context"] {
        if v.contains(f) { return Ok(f.into()); }
    }
    Ok("general".into())
}
fn class(t: &Value) -> Result<String> {
    let p = payload(t)?;
    let v = string(first(&p["queue_class"], &t["queue_class"]), "interactive")?;
    Ok(if ["critical", "interactive", "batch"].contains(&v.as_str()) {v} else {"interactive".into()})
}

pub fn forecast(input: &Value) -> Result<Value> {
    if !input.is_object() || !input["tasks"].is_array() || !input["nodes"].is_array()
        || !input["value_matrix"].is_object() {
        return Err("expected forecast input object with task and node arrays and value matrix".into());
    }
    let tasks = rows(&input["tasks"])?;
    let nodes = rows(&input["nodes"])?;
    let entries = rows(&input["value_matrix"]["entries"])?;
    let target = if input["target_tokens"].is_null() {2048}
        else {int(&input["target_tokens"], 0)?};
    let ready: Vec<_> = tasks.iter().filter(|t| t["status"] == "READY").collect();
    let running: Vec<_> = tasks.iter().filter(|t| t["status"] == "CLAIMED" || t["status"] == "RUNNING").collect();
    let mut families = BTreeMap::<String, usize>::new();
    let mut classes = BTreeMap::<String, usize>::new();
    for t in &ready {
        *families.entry(family(t)?).or_default() += 1;
        *classes.entry(class(t)?).or_default() += 1;
    }
    let mut capacity = 0_i64;
    for n in nodes {
        if truth(&n["online"]) || truth(&n["service_ok"]) {
            capacity = capacity.checked_add(int(first(&n["max_concurrent"], &n["weight"]), 1)?.max(1))
                .ok_or("capacity overflow")?;
        }
    }
    let mut tps = 0.0;
    for e in entries {
        if truth(&e["loaded"]) && truth(&e["online"]) && truth(&e["tokens_per_second"]) {
            tps += number(&e["tokens_per_second"])?;
        }
    }
    let rate = tps * 3600.0 / target.max(1) as f64;
    let hours = if rate > 0.0 { Some(rounded(ready.len() as f64 / rate, 3)?) } else { None };
    let slots = (capacity - running.len() as i64).max(0);
    let interactive = *classes.get("interactive").unwrap_or(&0);
    let urgent = interactive + *classes.get("critical").unwrap_or(&0);
    let mut preemption = Vec::new();
    if urgent as i64 > slots {
        let mut candidates = Vec::new();
        for t in running.iter().copied() {
            if class(t)? == "batch" { candidates.push((int(&t["created_at_ts"], 0)?, t)); }
        }
        // Stable descending sort; equal timestamps preserve source order.
        candidates.sort_by(|a,b| b.0.cmp(&a.0));
        for (_, t) in candidates.into_iter().take((urgent as i64 - slots) as usize) {
            preemption.push(json!({"action":"cooperative_pause_candidate","task_id":t["id"],
                "node_id":first(&t["claimed_by"], &t["completed_by"]),
                "reason":"interactive or critical demand exceeds immediately available capacity",
                "executable":false}));
        }
    }
    let mut bottlenecks = Vec::new();
    if capacity == 0 { bottlenecks.push("no online execution capacity"); }
    if !ready.is_empty() && tps <= 0.0 { bottlenecks.push("no measured TPS for loaded online models"); }
    if interactive > 0 && slots == 0 { bottlenecks.push("interactive queue has no immediately available slot"); }
    Ok(json!({
        "summary":{"ready":ready.len(),"running":running.len(),"online_capacity":capacity,
            "available_slots":slots,"aggregate_loaded_tps":rounded(tps,2)?,
            "estimated_tasks_per_hour":rounded(rate,2)?,"estimated_queue_hours":hours},
        "ready_by_task_family":families,"ready_by_queue_class":classes,
        "bottlenecks":bottlenecks,"preemption_plan":preemption,
        "admission_policy":{"reserve_for_waiting_interactive":true,"force_kill":false,
            "batch_admission_allowed":!(urgent > 0 && slots <= urgent as i64)}
    }))
}

fn run() -> Result<()> {
    let mut input = io::stdin().lock();
    let mut output = io::BufWriter::new(io::stdout().lock());
    loop {
        let mut line = Vec::new();
        let n = (&mut input).take(MAX_LINE + 1).read_until(b'\n', &mut line)
            .map_err(|e| e.to_string())?;
        if n == 0 { break; }
        if n as u64 > MAX_LINE { return Err("input line exceeds bound".into()); }
        let value: Value = serde_json::from_slice(&line).map_err(|e| e.to_string())?;
        let answer = forecast(&value)?;
        serde_json::to_writer(&mut output, &answer).map_err(|e| e.to_string())?;
        output.write_all(b"\n").map_err(|e| e.to_string())?;
        output.flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
fn main() {
    if let Err(e) = run() { eprintln!("capacity forecast rejected: {e}"); std::process::exit(2); }
}
