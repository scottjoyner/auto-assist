//! R006: native AssistX placement planner, isolated and advisory-only.
//! Mirrors the pinned Python allocation_engine.py + kv_cache.py contract.
//! It does not dispatch tasks, reserve resources, alter services, or access a DB.

use serde_json::{Value, json};
use std::cmp::Ordering;
use std::collections::BTreeSet;
use std::io::{self, BufRead, Read, Write};

const MAX_LINE: u64 = 8 * 1024 * 1024;
const MAX_ROWS: usize = 10_000;
const CACHE_ACTIVE: [&str; 2] = ["READY", "RESTORING"];
const PACKET_ACTIVE: [&str; 2] = ["READY", "ACTIVE"];
const PRIORITIES: [(&str, f64); 4] = [
    ("CRITICAL", 1.0),
    ("HIGH", 0.85),
    ("MEDIUM", 0.55),
    ("LOW", 0.25),
];

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64().is_some_and(|number| number != 0.0),
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
    }
}

fn py_string(value: &Value) -> String {
    match value {
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::String(value) => value.clone(),
        Value::Number(value) => value.to_string(),
        Value::Array(_) | Value::Object(_) => value.to_string(),
    }
}

fn py_float(value: &Value) -> f64 {
    match value {
        Value::Number(value) => value.as_f64().unwrap_or(0.0),
        Value::Bool(value) => {
            if *value {
                1.0
            } else {
                0.0
            }
        }
        Value::String(value) => value.parse::<f64>().unwrap_or(0.0),
        Value::Null | Value::Array(_) | Value::Object(_) => 0.0,
    }
}

fn py_int(value: &Value) -> i64 {
    match value {
        Value::Number(value) => value
            .as_i64()
            .or_else(|| value.as_u64().and_then(|number| i64::try_from(number).ok()))
            .or_else(|| value.as_f64().map(|number| number.trunc() as i64))
            .unwrap_or(0),
        Value::Bool(value) => i64::from(*value),
        Value::String(value) => value.parse::<i64>().unwrap_or(0),
        Value::Null | Value::Array(_) | Value::Object(_) => 0,
    }
}

fn py_round(value: f64, digits: i32) -> f64 {
    let scale = 10_f64.powi(digits);
    (value * scale).round_ties_even() / scale
}

fn truthy_field<'a>(object: &'a Value, key: &str) -> Option<&'a Value> {
    object.get(key).filter(|value| truthy(value))
}

fn py_or<'a>(first: Option<&'a Value>, second: Option<&'a Value>) -> Option<&'a Value> {
    first
        .filter(|value| truthy(value))
        .or_else(|| second.filter(|value| truthy(value)))
}

fn payload(task: &Value) -> Value {
    let raw = py_or(task.get("payload"), task.get("payload_json"));
    match raw {
        None => json!({}),
        Some(Value::String(encoded)) => serde_json::from_str(encoded).unwrap_or_else(|_| json!({})),
        Some(value) => value.clone(),
    }
}

fn node_id(node: &Value) -> Option<&Value> {
    py_or(node.get("hostname"), node.get("id"))
}

fn controlled(node: &Value) -> bool {
    truthy_field(node, "is_blocked").is_some()
        || matches!(
            node.get("control_mode").and_then(Value::as_str),
            Some("maintenance" | "quarantined")
        )
}

fn online(node: &Value) -> bool {
    truthy_field(node, "online").is_some() || truthy_field(node, "service_ok").is_some()
}

fn capacity(node: &Value) -> i64 {
    py_or(node.get("max_concurrent"), node.get("weight"))
        .map(py_int)
        .unwrap_or(1)
        .max(1)
}

fn required_capabilities(task: &Value) -> BTreeSet<String> {
    task.get("required_capabilities")
        .filter(|value| truthy(value))
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .map(py_string)
        .collect()
}

fn capabilities(node: &Value) -> BTreeSet<String> {
    node.get("capabilities")
        .filter(|value| truthy(value))
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .map(py_string)
        .collect()
}

fn metric_for<'a>(entries: &'a [Value], node: &Value, model: &Value) -> &'a Value {
    let node_text = py_string(node);
    let model_text = py_string(model);
    entries
        .iter()
        .find(|row| {
            row.get("node_id").map(py_string).as_deref() == Some(node_text.as_str())
                && (model.is_null()
                    || row.get("model_id").map(py_string).as_deref() == Some(model_text.as_str()))
        })
        .unwrap_or(&Value::Null)
}

fn cache_match(request: &Value, candidate: &Value, manifests: &[Value], now_ms: i64) -> Value {
    let prefix_id = truthy_field(request, "prefix_id")
        .map(py_string)
        .unwrap_or_default();
    if prefix_id.is_empty() {
        return json!({"mode": "miss", "reason": "no_prefix_identity"});
    }

    let model_id = truthy_field(candidate, "model_id")
        .map(py_string)
        .unwrap_or_default();
    let node = truthy_field(candidate, "node_id")
        .map(py_string)
        .unwrap_or_default();
    let expected_fingerprint = truthy_field(request, "compatibility_fingerprint")
        .map(py_string)
        .unwrap_or_default();
    let privacy_scope = truthy_field(request, "privacy_scope")
        .map(py_string)
        .unwrap_or_else(|| "private".to_owned());
    let scope_id = truthy_field(request, "scope_id")
        .map(py_string)
        .unwrap_or_default();

    let mut compatible = Vec::<&Value>::new();
    for item in manifests {
        if item.get("prefix_id").map(py_string).unwrap_or_default() != prefix_id
            || item.get("model_id").map(py_string).unwrap_or_default() != model_id
            || item
                .get("privacy_scope")
                .map(py_string)
                .unwrap_or_else(|| "private".to_owned())
                != privacy_scope
            || item.get("scope_id").map(py_string).unwrap_or_default() != scope_id
        {
            continue;
        }
        let status = item.get("status").and_then(Value::as_str).unwrap_or("");
        if !CACHE_ACTIVE.contains(&status) {
            continue;
        }
        let expires = item
            .get("expires_at_ts")
            .filter(|value| truthy(value))
            .map(py_int)
            .unwrap_or(0);
        if expires <= now_ms {
            continue;
        }
        if !expected_fingerprint.is_empty()
            && item
                .get("compatibility_fingerprint")
                .map(py_string)
                .unwrap_or_default()
                != expected_fingerprint
        {
            continue;
        }
        compatible.push(item);
    }

    if let Some(local) = compatible
        .iter()
        .find(|item| item.get("node_id").map(py_string).unwrap_or_default() == node)
    {
        return json!({"mode": "local", "manifest": **local});
    }

    if let Some(distributed) = compatible.iter().find(|item| {
        truthy_field(item, "portable").is_some()
            && item.get("storage_tier").and_then(Value::as_str) == Some("distributed")
            && item
                .get("capabilities")
                .and_then(|value| value.get("distributed_restore"))
                .is_some_and(truthy)
    }) {
        return json!({"mode": "restore", "manifest": **distributed});
    }

    let locations: BTreeSet<String> = compatible
        .iter()
        .map(|item| {
            item.get("node_id")
                .map(py_string)
                .unwrap_or_else(|| "None".to_owned())
        })
        .collect();
    json!({
        "mode": "miss",
        "reason": "compatible_cache_not_resident",
        "compatible_locations": locations
    })
}

fn cache_value(matched: &Value, tokens_per_second: f64, transfer_rate: f64) -> Value {
    let manifest = matched.get("manifest").unwrap_or(&Value::Null);
    let mode = matched
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("miss");
    let tokens = manifest
        .get("token_count")
        .filter(|value| truthy(value))
        .map(py_int)
        .unwrap_or(0)
        .max(0);
    let prefill_rate = tokens_per_second.max(1.0);
    let prefill_seconds = tokens as f64 / prefill_rate;
    let transfer_seconds = if mode == "restore" {
        manifest
            .get("bytes")
            .filter(|value| truthy(value))
            .map(py_int)
            .unwrap_or(0)
            .max(0) as f64
            / (1024.0 * 1024.0)
            / transfer_rate.max(1.0)
    } else {
        0.0
    };
    let saved_seconds = (prefill_seconds - transfer_seconds).max(0.0);
    let bonus = if mode == "miss" {
        0.0
    } else {
        (saved_seconds / 120.0 * 0.18).min(0.18)
    };
    json!({
        "mode": mode,
        "prefill_seconds": py_round(prefill_seconds, 3),
        "restore_seconds": py_round(transfer_seconds, 3),
        "seconds_saved": py_round(saved_seconds, 3),
        "score_bonus": py_round(bonus, 4),
        "cache_id": manifest.get("cache_id")
    })
}

fn context_packet_match(request: &Value, packets: &[Value], now_ms: i64) -> Value {
    let prefix = truthy_field(request, "prefix_id")
        .map(py_string)
        .unwrap_or_default()
        .trim()
        .to_owned();
    let query_hash = truthy_field(request, "query_hash")
        .map(py_string)
        .unwrap_or_default()
        .trim()
        .to_owned();
    let privacy = truthy_field(request, "privacy_scope")
        .map(py_string)
        .unwrap_or_else(|| "private".to_owned());
    let scope = truthy_field(request, "scope_id")
        .map(py_string)
        .unwrap_or_default();
    let wanted_model = truthy_field(request, "model_id")
        .map(py_string)
        .unwrap_or_default();

    let mut best: Option<&Value> = None;
    for packet in packets {
        let packet_prefix = truthy_field(packet, "prefix_id")
            .map(py_string)
            .unwrap_or_default()
            .trim()
            .to_owned();
        if !prefix.is_empty() {
            if !packet_prefix.is_empty() && packet_prefix != prefix {
                continue;
            }
        } else if query_hash.is_empty()
            || packet.get("query_hash").map(py_string).unwrap_or_default() != query_hash
        {
            continue;
        }

        if packet
            .get("privacy_scope")
            .map(py_string)
            .unwrap_or_else(|| "private".to_owned())
            != privacy
            || packet.get("scope_id").map(py_string).unwrap_or_default() != scope
        {
            continue;
        }
        let status = packet.get("status").and_then(Value::as_str).unwrap_or("");
        if !PACKET_ACTIVE.contains(&status) {
            continue;
        }
        if packet
            .get("expires_at_ts")
            .filter(|value| !value.is_null() && *value != "")
            .is_some_and(|expiry| py_float(expiry) <= now_ms as f64)
        {
            continue;
        }
        let model = packet.get("model_id").map(py_string).unwrap_or_default();
        if !model.is_empty() && !wanted_model.is_empty() && model != wanted_model {
            continue;
        }
        let tokens = packet
            .get("token_count")
            .filter(|value| truthy(value))
            .map(py_int)
            .unwrap_or(0);
        let prior_tokens = best
            .and_then(|row| row.get("token_count"))
            .filter(|value| truthy(value))
            .map(py_int)
            .unwrap_or(0);
        if best.is_none() || tokens > prior_tokens {
            best = Some(packet);
        }
    }

    match best {
        Some(packet) => json!({"mode": "context_packet", "packet": packet}),
        None => json!({"mode": "miss", "reason": "no_matching_context_packet"}),
    }
}

fn context_packet_bonus(matched: &Value, tokens_per_second: f64) -> Value {
    let mode = matched
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("miss");
    let packet = matched.get("packet").unwrap_or(&Value::Null);
    let tokens = packet
        .get("token_count")
        .filter(|value| truthy(value))
        .map(py_int)
        .unwrap_or(0)
        .max(0);
    let rate = tokens_per_second.max(1.0);
    let saved = if mode == "context_packet" {
        tokens as f64 / rate * 0.5
    } else {
        0.0
    };
    let bonus = if mode == "context_packet" {
        (saved / 120.0 * 0.06).min(0.06)
    } else {
        0.0
    };
    json!({
        "mode": mode,
        "seconds_saved": py_round(saved, 3),
        "score_bonus": py_round(bonus, 4),
        "context_packet_id": packet.get("id")
    })
}

fn priority_weight(task: &Value) -> f64 {
    let priority = truthy_field(task, "priority")
        .map(py_string)
        .unwrap_or_else(|| "MEDIUM".to_owned())
        .to_uppercase();
    PRIORITIES
        .iter()
        .find(|(name, _)| *name == priority)
        .map(|(_, value)| *value)
        .unwrap_or(0.55)
}

struct Catalogs<'a> {
    entries: &'a [Value],
    profiles: &'a [Value],
    caches: &'a [Value],
    packets: &'a [Value],
    now_ms: i64,
}

fn score_candidate(
    task: &Value,
    data: &Value,
    node: &Value,
    model: &Value,
    catalogs: &Catalogs<'_>,
) -> Value {
    let node_value = node_id(node).unwrap_or(&Value::Null);
    let candidate = json!({"node_id": node_value, "model_id": model});
    let metric = metric_for(catalogs.entries, node_value, model);

    let quality = truthy_field(metric, "quality_score")
        .map(py_float)
        .unwrap_or(0.5);
    let confidence = truthy_field(metric, "confidence")
        .map(py_float)
        .unwrap_or(0.25);
    let raw_tps = truthy_field(metric, "tokens_per_second")
        .map(py_float)
        .unwrap_or(0.0);
    let throughput = (raw_tps / 50.0).min(1.0);
    let urgency = priority_weight(task);
    let queue = truthy_field(data, "queue_class")
        .map(py_string)
        .unwrap_or_else(|| "interactive".to_owned());
    let max_concurrent = capacity(node) as f64;
    let inflight = truthy_field(node, "inflight_tasks")
        .map(py_float)
        .unwrap_or(0.0);
    let load = (inflight / max_concurrent).min(1.0);
    let displacement = load * if queue == "batch" { 0.35 } else { 0.2 };
    let family = truthy_field(task, "kind")
        .map(py_string)
        .unwrap_or_else(|| "task".to_owned());

    let profile = catalogs
        .profiles
        .iter()
        .find(|item| {
            item.get("model_id").map(py_string) == Some(py_string(model))
                && item.get("task_family").map(py_string).as_deref() == Some(family.as_str())
        })
        .unwrap_or(&Value::Null);
    let attempts = truthy_field(profile, "attempts").map(py_int).unwrap_or(0);
    let verified = truthy_field(profile, "verified_successes")
        .map(py_int)
        .unwrap_or(0);
    let has_contract = truthy_field(data, "execution_contract").is_some();
    let learned_reliability = if has_contract {
        (verified + 1) as f64 / (attempts + 2) as f64
    } else {
        0.5
    };

    let cache_request = data
        .get("kv_cache")
        .filter(|value| value.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let matched_cache = cache_match(&cache_request, &candidate, catalogs.caches, catalogs.now_ms);
    let prefill_rate = truthy_field(metric, "prefill_tokens_per_second")
        .or_else(|| truthy_field(metric, "tokens_per_second"))
        .map(py_float)
        .unwrap_or(1.0);
    let transfer_rate = truthy_field(node, "cache_transfer_mib_per_second")
        .map(py_float)
        .unwrap_or(100.0);
    let cache_economics = cache_value(&matched_cache, prefill_rate, transfer_rate);

    let matched_packet = if cache_economics["mode"] == "miss" {
        let mut request = cache_request.as_object().cloned().unwrap_or_default();
        request.insert("model_id".to_owned(), model.clone());
        context_packet_match(&Value::Object(request), catalogs.packets, catalogs.now_ms)
    } else {
        json!({"mode": "miss"})
    };
    let packet_bonus = context_packet_bonus(&matched_packet, prefill_rate);

    let affinity_node = truthy_field(&cache_request, "affinity_node_id")
        .map(py_string)
        .unwrap_or_default();
    let candidate_node = node_value.as_str().unwrap_or("");
    let affinity_bonus = if !affinity_node.is_empty() && affinity_node == candidate_node {
        0.04
    } else {
        0.0
    };

    let cache_bonus = cache_economics["score_bonus"].as_f64().unwrap_or(0.0);
    let packet_bonus_score = packet_bonus["score_bonus"].as_f64().unwrap_or(0.0);
    let score = urgency * 0.24
        + quality * 0.22
        + throughput * 0.16
        + confidence * 0.12
        + (1.0 - load) * 0.1
        + learned_reliability * 0.16
        + cache_bonus
        + packet_bonus_score
        + affinity_bonus
        - displacement;

    json!({
        "node_id": node_value,
        "model_id": model,
        "score": py_round(score, 4),
        "components": {
            "urgency": py_round(urgency, 3),
            "quality": py_round(quality, 3),
            "throughput": py_round(throughput, 3),
            "evidence_confidence": py_round(confidence, 3),
            "current_load": py_round(load, 3),
            "displacement_cost": py_round(displacement, 3),
            "verified_code_reliability": py_round(learned_reliability, 3),
            "verified_code_attempts": attempts,
            "cache_mode": cache_economics["mode"],
            "cache_id": cache_economics["cache_id"],
            "cache_prefill_seconds": cache_economics["prefill_seconds"],
            "cache_restore_seconds": cache_economics["restore_seconds"],
            "cache_seconds_saved": cache_economics["seconds_saved"],
            "cache_locality_bonus": cache_economics["score_bonus"],
            "context_packet_mode": packet_bonus["mode"],
            "context_packet_bonus": packet_bonus["score_bonus"],
            "session_affinity_bonus": affinity_bonus
        }
    })
}

pub fn build_allocation_plan(input: &Value, now_ms: i64) -> Result<Value, String> {
    if !input.is_object() {
        return Err("allocation request must be an object".to_owned());
    }
    let tasks = input
        .get("tasks")
        .and_then(Value::as_array)
        .ok_or("tasks must be an array")?;
    let nodes = input
        .get("nodes")
        .and_then(Value::as_array)
        .ok_or("nodes must be an array")?;
    let values = input
        .get("value_matrix")
        .filter(|value| truthy(value))
        .unwrap_or(&Value::Null);
    let entries = values
        .get("entries")
        .filter(|value| truthy(value))
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let profiles = input
        .get("skill_profiles")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let caches = input
        .get("cache_manifests")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let packets = input
        .get("context_packets")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);

    if tasks.len() > MAX_ROWS
        || nodes.len() > MAX_ROWS
        || entries.len() > MAX_ROWS
        || profiles.len() > MAX_ROWS
        || caches.len() > MAX_ROWS
        || packets.len() > MAX_ROWS
    {
        return Err("allocation input exceeds 10000-row limit".to_owned());
    }

    let ready: Vec<&Value> = tasks
        .iter()
        .filter(|task| task.get("status").and_then(Value::as_str) == Some("READY"))
        .collect();
    let catalogs = Catalogs {
        entries,
        profiles,
        caches,
        packets,
        now_ms,
    };
    let online_nodes: Vec<&Value> = nodes.iter().filter(|node| online(node)).collect();
    let mut recommendations = Vec::new();

    for task in &ready {
        let data = payload(task);
        let required = required_capabilities(task);
        let mut rejected = Vec::new();
        let mut candidates = Vec::new();

        for node in nodes {
            let id = node_id(node).cloned().unwrap_or(Value::Null);
            if controlled(node) {
                rejected.push(json!({"node_id": id, "reason": "operator_control"}));
            } else if !online(node) {
                rejected.push(json!({"node_id": id, "reason": "offline_or_stale"}));
            }
        }

        for node in &online_nodes {
            let id = node_id(node).cloned().unwrap_or(Value::Null);
            if controlled(node) {
                continue;
            }
            let available = capabilities(node);
            let missing: Vec<String> = required
                .difference(&available)
                .filter(|capability| capability.as_str() != "llm")
                .cloned()
                .collect();
            if !required.is_empty() && !missing.is_empty() {
                rejected.push(json!({
                    "node_id": id,
                    "reason": "capability_mismatch",
                    "missing_capabilities": missing
                }));
                continue;
            }

            let models: Vec<Value> = node
                .get("loaded_models")
                .filter(|value| truthy(value))
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_else(|| vec![Value::Null]);

            for model in models {
                candidates.push(score_candidate(task, &data, node, &model, &catalogs));
            }
        }

        candidates.sort_by(|left, right| {
            let a = left.get("score").and_then(Value::as_f64).unwrap_or(0.0);
            let b = right.get("score").and_then(Value::as_f64).unwrap_or(0.0);
            b.partial_cmp(&a).unwrap_or(Ordering::Equal)
        });

        let recommended = candidates.first().cloned();
        let opportunity_cost = if candidates.len() > 1 {
            recommended.as_ref().map(|best| {
                py_round(
                    best["score"].as_f64().unwrap_or(0.0)
                        - candidates[1]["score"].as_f64().unwrap_or(0.0),
                    4,
                )
            })
        } else {
            None
        };
        let decision_summary = if let Some(best) = recommended.as_ref() {
            if let Some(cost) = opportunity_cost {
                format!(
                    "{} leads by {:?}",
                    best["node_id"].as_str().unwrap_or("None"),
                    cost
                )
            } else {
                "only one eligible placement".to_owned()
            }
        } else {
            "no eligible placement".to_owned()
        };
        let blocked_reason = if recommended.is_none() {
            Value::String("no online capability-compatible placement".to_owned())
        } else {
            Value::Null
        };

        recommendations.push(json!({
            "task_id": task.get("id"),
            "title": task.get("title"),
            "queue_class": truthy_field(&data, "queue_class").unwrap_or(&Value::String("interactive".to_owned())),
            "recommended": recommended,
            "alternatives": candidates.iter().skip(1).take(3).cloned().collect::<Vec<_>>(),
            "rejected": rejected,
            "opportunity_cost": opportunity_cost,
            "decision_summary": decision_summary,
            "blocked_reason": blocked_reason,
            "executable": false
        }));
    }

    let placeable = recommendations
        .iter()
        .filter(|row| !row["recommended"].is_null())
        .count();
    let blocked = recommendations.len() - placeable;
    Ok(json!({
        "recommendations": recommendations,
        "summary": {"ready_tasks": ready.len(), "placeable": placeable, "blocked": blocked},
        "policy": {
            "objective": "urgency + quality + throughput + evidence + verified task reliability + cache locality + session affinity - load - displacement",
            "automatic_dispatch": false,
            "preserve_interactive_capacity": true
        }
    }))
}

fn rows<'a>(value: &'a Value, key: &str) -> Result<&'a [Value], String> {
    let array = value
        .get(key)
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{key} must be an array"))?;
    if array.len() > MAX_ROWS || array.iter().any(|row| !row.is_object()) {
        return Err(format!("{key} exceeds bounds or contains a non-object row"));
    }
    Ok(array)
}

fn validate_optional_string_field(row: &Value, key: &str, context: &str) -> Result<(), String> {
    if row
        .get(key)
        .is_some_and(|value| !value.is_null() && !value.is_string())
    {
        return Err(format!("{context}.{key} must be a string or null"));
    }
    Ok(())
}

fn validate_string_array_field(row: &Value, key: &str, context: &str) -> Result<(), String> {
    let Some(value) = row.get(key).filter(|value| !value.is_null()) else {
        return Ok(());
    };
    let values = value
        .as_array()
        .ok_or_else(|| format!("{context}.{key} must be an array of strings"))?;
    if values.iter().any(|item| !item.is_string()) {
        return Err(format!("{context}.{key} must contain only strings"));
    }
    Ok(())
}

/// Enforce the typed fleet wire contract before scoring.
///
/// The Python implementation was permissive about malformed JSON value types.
/// The native boundary deliberately rejects non-string identities, capability
/// names and loaded-model identifiers rather than guessing how to coerce them.
fn validate_request_contract(input: &Value) -> Result<(), String> {
    let tasks = rows(input, "tasks")?;
    let nodes = rows(input, "nodes")?;

    for (index, task) in tasks.iter().enumerate() {
        let context = format!("tasks[{index}]");
        validate_string_array_field(task, "required_capabilities", &context)?;
        let task_payload = payload(task);
        if let Some(cache) = task_payload
            .get("kv_cache")
            .filter(|value| value.is_object())
        {
            validate_optional_string_field(cache, "affinity_node_id", "task.payload.kv_cache")?;
        }
    }

    for (index, node) in nodes.iter().enumerate() {
        let context = format!("nodes[{index}]");
        validate_optional_string_field(node, "hostname", &context)?;
        validate_optional_string_field(node, "id", &context)?;
        validate_string_array_field(node, "capabilities", &context)?;
        validate_string_array_field(node, "loaded_models", &context)?;
    }

    if let Some(matrix) = input.get("value_matrix").filter(|value| !value.is_null()) {
        if !matrix.is_object() {
            return Err("value_matrix must be an object".to_owned());
        }
        if let Some(entries) = matrix.get("entries").filter(|value| !value.is_null()) {
            let entries = entries
                .as_array()
                .ok_or_else(|| "value_matrix.entries must be an array".to_owned())?;
            if entries.len() > MAX_ROWS || entries.iter().any(|row| !row.is_object()) {
                return Err(
                    "value_matrix.entries exceeds bounds or contains a non-object row".to_owned(),
                );
            }
            for (index, entry) in entries.iter().enumerate() {
                let context = format!("value_matrix.entries[{index}]");
                validate_optional_string_field(entry, "node_id", &context)?;
                validate_optional_string_field(entry, "model_id", &context)?;
            }
        }
    }
    Ok(())
}

fn run() -> Result<(), String> {
    let stdin = io::stdin();
    let mut input = stdin.lock();
    let stdout = io::stdout();
    let mut output = io::BufWriter::new(stdout.lock());

    loop {
        let mut line = Vec::new();
        let count = (&mut input)
            .take(MAX_LINE + 1)
            .read_until(b'\n', &mut line)
            .map_err(|error| error.to_string())?;
        if count == 0 {
            break;
        }
        if count as u64 > MAX_LINE {
            return Err("JSONL input line exceeds 8 MiB".to_owned());
        }
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        let value: Value = serde_json::from_slice(&line).map_err(|error| error.to_string())?;
        validate_request_contract(&value)?;
        let answer = build_allocation_plan(&value, 1_800_000_000_000)?;
        serde_json::to_writer(&mut output, &answer).map_err(|error| error.to_string())?;
        output.write_all(b"\n").map_err(|error| error.to_string())?;
        output.flush().map_err(|error| error.to_string())?;
    }
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        eprintln!("allocation research rejected input: {error}");
        std::process::exit(2);
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn free_node_beats_busy_fast_node_and_remains_advisory() {
        let input = json!({
            "tasks": [{"id": "task-1", "status": "READY", "priority": "HIGH"}],
            "nodes": [
                {"hostname":"fast-busy","online":true,"loaded_models":["m"],"max_concurrent":1,"inflight_tasks":1},
                {"hostname":"steady-free","online":true,"loaded_models":["m"],"max_concurrent":2,"inflight_tasks":0}
            ],
            "value_matrix": {"entries": [
                {"node_id":"fast-busy","model_id":"m","quality_score":0.9,"confidence":0.9,"tokens_per_second":50},
                {"node_id":"steady-free","model_id":"m","quality_score":0.8,"confidence":0.9,"tokens_per_second":40}
            ]}
        });
        let plan = build_allocation_plan(&input, 1_800_000_000_000).unwrap();
        assert_eq!(
            plan["recommendations"][0]["recommended"]["node_id"],
            "steady-free"
        );
        assert_eq!(plan["recommendations"][0]["executable"], false);
        assert_eq!(plan["policy"]["automatic_dispatch"], false);
        assert_eq!(plan["summary"]["placeable"], 1);
    }

    #[test]
    fn operator_controls_exclude_nodes() {
        let input = json!({
            "tasks": [{"id":"t","status":"READY"}],
            "nodes": [
                {"hostname":"maintenance","online":true,"control_mode":"maintenance","loaded_models":["m"]},
                {"hostname":"blocked","online":true,"is_blocked":true,"loaded_models":["m"]}
            ],
            "value_matrix": {}
        });
        let plan = build_allocation_plan(&input, 1_800_000_000_000).unwrap();
        assert!(plan["recommendations"][0]["recommended"].is_null());
        assert_eq!(plan["summary"]["blocked"], 1);
        assert_eq!(
            plan["recommendations"][0]["rejected"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }

    #[test]
    fn capability_mismatch_is_explained() {
        let input = json!({
            "tasks": [{"id":"t","status":"READY","required_capabilities":["gpu"]}],
            "nodes": [{"hostname":"cpu","online":true,"capabilities":["cpu"]}],
            "value_matrix": {}
        });
        let plan = build_allocation_plan(&input, 1_800_000_000_000).unwrap();
        assert!(plan["recommendations"][0]["recommended"].is_null());
        assert_eq!(
            plan["recommendations"][0]["rejected"][0]["missing_capabilities"][0],
            "gpu"
        );
    }

    #[test]
    fn local_cache_hit_receives_bounded_prefill_bonus() {
        let input = json!({
            "tasks": [{"id":"t","status":"READY","payload":{"kv_cache":{
                "prefix_id":"prefix-test",
                "compatibility_fingerprint":"f",
                "privacy_scope":"project",
                "scope_id":"auto-assist"
            }}}],
            "nodes": [{"hostname":"cached","online":true,"loaded_models":["m"]}],
            "value_matrix": {"entries":[{"node_id":"cached","model_id":"m",
                "quality_score":0.8,"confidence":0.8,"tokens_per_second":50,
                "prefill_tokens_per_second":50}]},
            "cache_manifests": [{
                "cache_id":"cache-test","prefix_id":"prefix-test",
                "compatibility_fingerprint":"f","privacy_scope":"project",
                "scope_id":"auto-assist","node_id":"cached","model_id":"m",
                "status":"READY","expires_at_ts":9999999999999_i64,
                "token_count":20000,"bytes":100
            }]
        });
        let plan = build_allocation_plan(&input, 1_800_000_000_000).unwrap();
        let components = &plan["recommendations"][0]["recommended"]["components"];
        assert_eq!(components["cache_mode"], "local");
        assert_eq!(components["cache_locality_bonus"], 0.18);
        assert_eq!(plan["recommendations"][0]["executable"], false);
    }

    #[test]
    fn context_packet_bonus_is_capped_below_kv_cache_bonus() {
        let input = json!({
            "tasks": [{"id":"t","status":"READY","payload":{"kv_cache":{
                "prefix_id":"prefix-test","compatibility_fingerprint":"f",
                "privacy_scope":"project","scope_id":"auto-assist"
            }}}],
            "nodes": [{"hostname":"n","online":true,"loaded_models":["m"]}],
            "value_matrix": {"entries":[{"node_id":"n","model_id":"m",
                "quality_score":0.8,"confidence":0.8,"tokens_per_second":50,
                "prefill_tokens_per_second":50}]},
            "context_packets": [{
                "id":"packet-test","prefix_id":"prefix-test","privacy_scope":"project",
                "scope_id":"auto-assist","status":"READY","expires_at_ts":9999999999999_i64,
                "model_id":"m","token_count":40000
            }]
        });
        let plan = build_allocation_plan(&input, 1_800_000_000_000).unwrap();
        let components = &plan["recommendations"][0]["recommended"]["components"];
        assert_eq!(components["context_packet_mode"], "context_packet");
        assert_eq!(components["context_packet_bonus"], 0.06);
        assert_eq!(components["cache_mode"], "miss");
    }

    #[test]
    fn native_input_contract_rejects_untyped_identity_and_collection_fields() {
        let bad_node_id = json!({
            "tasks": [],
            "nodes": [{"hostname": 42}],
            "value_matrix": {"entries": []}
        });
        let bad_capabilities = json!({
            "tasks": [{"id":"t","status":"READY","required_capabilities":[42]}],
            "nodes": [{"hostname":"n","capabilities":["gpu"],"loaded_models":["m"]}],
            "value_matrix": {"entries": []}
        });
        let bad_loaded_models = json!({
            "tasks": [],
            "nodes": [{"hostname":"n","loaded_models":"model"}],
            "value_matrix": {"entries": []}
        });
        let bad_model_identity = json!({
            "tasks": [],
            "nodes": [],
            "value_matrix": {"entries": [{"node_id":"n","model_id":42}]}
        });
        let bad_cache_affinity = json!({
            "tasks": [{
                "id":"t","status":"READY",
                "payload":{"kv_cache":{"affinity_node_id":42}}
            }],
            "nodes": [],
            "value_matrix": {"entries": []}
        });
        for input in [
            bad_node_id,
            bad_capabilities,
            bad_loaded_models,
            bad_model_identity,
            bad_cache_affinity,
        ] {
            assert!(validate_request_contract(&input).is_err());
        }
    }

    #[test]
    fn native_input_contract_accepts_typed_string_fleet_records() {
        let input = json!({
            "tasks": [{
                "id":"t","status":"READY","required_capabilities":["gpu"],
                "payload":{"kv_cache":{"affinity_node_id":"xwing"}}
            }],
            "nodes": [{
                "hostname":"xwing","capabilities":["gpu"],"loaded_models":["model-a"]
            }],
            "value_matrix": {"entries":[{"node_id":"xwing","model_id":"model-a"}]}
        });
        assert!(validate_request_contract(&input).is_ok());
    }
}
