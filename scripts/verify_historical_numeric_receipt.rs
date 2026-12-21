//! Offline Rust receipt receiver. Caller must pin exact receipt bytes using
//! independently qualified evidence; never grants production or source authority.
//! This is deliberately NOT a SensorGraph source adapter or a journal writer.
use magnitude_strata_knowledge::sensorgraph::SensorGraphSourceEvidenceV1;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::io::{self, Read};
use std::collections::BTreeMap;
use magnitude_strata_knowledge::{Backend, Dispatcher, Instruction, NodeValue, Plan, SourceValue};

const CAP: usize = 32768;
const HASHES: &[&str] = &["plan_sha256", "archival_receipt_sha256", "planned_request_sha256",
    "request_sha256", "evidence_sha256", "response_sha256", "graph_output_sha256",
    "provenance_sha256", "answer_sha256", "publication_id"];
const FIELDS: &[&str] = &["schema", "case", "provider_model", "status", "answer", "historical_only",
    "production_admission", "publication_authorized", "slot_release_authorized"];
fn sha(raw: &[u8]) -> String { format!("{:x}", Sha256::digest(raw)) }
fn hex64(s: &str) -> bool { s.len()==64 && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) }
fn canonical(v: &Value) -> Result<Vec<u8>, &'static str> {
    let mut b=serde_json::to_vec(v).map_err(|_| "serialization")?; b.push(b'\n'); Ok(b)
}
fn verify(raw: &[u8], expected: &str) -> Result<String, &'static str> {
    if raw.is_empty() || raw.len()>CAP || !raw.is_ascii() || !hex64(expected) || sha(raw)!=expected {return Err("receipt pin or bounds");}
    let mut value: Value=serde_json::from_slice(raw).map_err(|_| "receipt JSON")?;
    // Canonical byte equality also rejects duplicate keys, whitespace drift,
    // noncanonical escaping and noncanonical field order.
    if canonical(&value)?!=raw {return Err("receipt canonical form");}
    let obj=value.as_object_mut().ok_or("receipt object")?;
    if obj.len()!=FIELDS.len()+HASHES.len() || FIELDS.iter().chain(HASHES).any(|k|!obj.contains_key(*k)) {return Err("receipt fields");}
    if HASHES.iter().any(|k|!obj[*k].as_str().is_some_and(hex64)) {return Err("receipt digest fields");}
    if obj["schema"]!="eapr.historical_numeric_publication.v1" || obj["status"]!="HISTORICAL_NUMERIC_VALIDATED"
        || obj["historical_only"]!=Value::Bool(true) || ["production_admission","publication_authorized","slot_release_authorized"].iter().any(|k|obj[*k]!=Value::Bool(false)) {return Err("receipt scope");}
    let case=obj["case"].as_str().ok_or("case")?;
    if case.is_empty() || case.len()>80 || !case.bytes().all(|b| b.is_ascii_alphanumeric() || b==b'-' || b==b'_') {return Err("case identity");}
    let provider=obj["provider_model"].as_str().ok_or("provider")?;
    if provider.is_empty() || provider.len()>256 || !provider.bytes().all(|b| (33..=126).contains(&b)) {return Err("provider identity");}
    let answer=obj["answer"].as_str().ok_or("answer")?;
    if answer.is_empty() || answer.len()>4096 || sha(answer.as_bytes())!=obj["answer_sha256"].as_str().unwrap() {return Err("answer pin");}
    // Detect duplicate keys inside the original answer using a small typed
    // visitor rather than rewriting its original formatting.
    let counts: Value=serde_json::from_str(answer).map_err(|_| "answer JSON")?;
    let counts=counts.as_object().ok_or("answer object")?;
    if counts.is_empty() || counts.len()>64 || counts.iter().any(|(k,v)| k.is_empty() || k.len()>64 || !k.as_bytes()[0].is_ascii_alphabetic() || !k.bytes().all(|b| b.is_ascii_alphanumeric()||b==b'_') || v.as_i64().is_none()) {return Err("integer answer shape");}
    // The original validator has already rejected duplicate answer fields;
    // independently check here using the serde_json typed deserializer's
    // map visitor below, with the exact answer bytes unchanged.
    if !unique_integer_object(answer, counts.len()) {return Err("duplicate or invalid answer keys");}
    let id=obj.remove("publication_id").and_then(|v|v.as_str().map(str::to_owned)).ok_or("publication ID")?;
    let mut body=b"eapr-historical-numeric-publication-v1\0".to_vec(); body.extend(canonical(&value)?);
    if sha(&body)!=id {return Err("publication identity");}
    // Demonstrate separation from actual native source parser: do not relabel.
    if SensorGraphSourceEvidenceV1::parse_untrusted(raw).is_ok() {return Err("unexpected source-domain admission");}
    Ok(id)
}
// Strictly count top-level fields of an already parsed integer-only object.
// The parser below accepts JSON whitespace and escaped key spelling; since
// every value is an integer, commas inside quoted keys cannot count as fields.
fn unique_integer_object(text: &str, fields: usize) -> bool {
    let mut quoted=false; let mut escaped=false; let mut colons=0usize;
    for b in text.bytes() {
        if quoted { if escaped {escaped=false;} else if b==b'\\' {escaped=true;} else if b==b'"' {quoted=false;} }
        else if b==b'"' {quoted=true;} else if b==b':' {colons+=1;}
    }
    !quoted && !escaped && colons==fields
}
// The entire bundle (including the query plan) is pinned independently.
// Entries retain their own evidence identity, even if values happen to match.
// No automatic equivalence or disjointness inference is permitted.
fn engine_identity() -> Result<String, &'static str> {
    let path=std::env::current_exe().map_err(|_|"engine path")?;
    let file=std::fs::File::open(path).map_err(|_|"engine identity")?;
    let mut bytes=Vec::new();file.take(64*1024*1024+1).read_to_end(&mut bytes).map_err(|_|"engine read")?;
    if bytes.is_empty() || bytes.len()>64*1024*1024 {return Err("engine size");}
    Ok(sha(&bytes))
}
fn validate_checkpoint<'a>(previous: Option<&'a Value>, engine: &str) -> Result<BTreeMap<String,&'a Value>, &'static str> {
    let mut cache=BTreeMap::new();
    if let Some(p)=previous {
        if (p["schema"]!="eapr.historical_numeric_index_result.v1" && p["schema"]!="eapr.historical_numeric_merged_cache.v1") || p["engine_sha256"]!=engine
            || p["historical_only"]!=Value::Bool(true) || p["production_admission"]!=Value::Bool(false)
            || p["native_source_admission"]!=Value::Bool(false)
            || !p["bundle_sha256"].as_str().is_some_and(hex64) {return Err("checkpoint scope or engine mismatch");}
        let rows=p["results"].as_array().ok_or("checkpoint results")?;
        if rows.is_empty() || rows.len()>128 {return Err("checkpoint bounds");}
        for row in rows {
            let mut body=row.clone();let obj=body.as_object_mut().ok_or("checkpoint row")?;
            let hash=obj.remove("computation_sha256").and_then(|v|v.as_str().map(str::to_owned)).ok_or("checkpoint computation pin")?;
            if sha(&canonical(&body)?)!=hash || row["historical_only"]!=Value::Bool(true) || row["production_admission"]!=Value::Bool(false) {return Err("checkpoint computation mismatch");}
            let backends=row["native"].as_array().ok_or("checkpoint backends")?;
            if backends.len()!=4 {return Err("checkpoint backend count");}
            for (b,name) in backends.iter().zip(["scalar","fused_v1","fused_v2","dual_checked_v3"]) {
                if b["backend"]!=name || ["plan_id","input_sha256","output_sha256"].iter().any(|k|!b[*k].as_str().is_some_and(hex64))
                    || b["output_sha256"]!=backends[0]["output_sha256"] || b["input_sha256"]!=backends[0]["input_sha256"] || b["plan_id"]!=backends[0]["plan_id"] {return Err("checkpoint backend evidence");}
            }
            let id=row["id"].as_str().ok_or("checkpoint query identity")?;
            if cache.insert(id.to_owned(),row).is_some() {return Err("duplicate checkpoint query");}
        }
    }
    Ok(cache)
}
fn run_index(raw: &[u8], pin: &str, previous: Option<&Value>) -> Result<Value, &'static str> {
    if raw.is_empty() || raw.len()>512*1024 || !raw.is_ascii() || !hex64(pin) || sha(raw)!=pin {return Err("index bundle pin");}
    let bundle: Value=serde_json::from_slice(raw).map_err(|_|"index JSON")?;
    if canonical(&bundle)?!=raw {return Err("index canonical form");}
    let b=bundle.as_object().ok_or("index object")?;
    if b.len()!=4 || b.get("schema")!=Some(&Value::String("eapr.historical_numeric_index.v1".into())) || b.get("production_admission")!=Some(&Value::Bool(false)) {return Err("index scope");}
    let entries=b.get("entries").and_then(Value::as_array).ok_or("entries")?;
    let queries=b.get("queries").and_then(Value::as_array).ok_or("queries")?;
    if entries.is_empty() || entries.len()>128 || queries.is_empty() || queries.len()>128 {return Err("index bounds");}
    let mut index=BTreeMap::new();
    for e in entries {
        let e=e.as_object().ok_or("entry")?;
        if e.len()!=2 {return Err("entry fields");}
        let v=e.get("receipt").ok_or("entry receipt")?;
        let digest=e.get("receipt_sha256").and_then(Value::as_str).ok_or("entry pin")?;
        let id=verify(&canonical(v)?,digest)?;
        if index.insert(id,(v,digest)).is_some() {return Err("duplicate receipt");}
    }
    let engine=engine_identity()?;
    let cache=validate_checkpoint(previous,&engine)?;
    let mut reused=0;let mut native_dispatches=0;
    let dispatcher=Dispatcher::new(4).map_err(|_|"native dispatcher")?;
    let mut results=Vec::new();
    let mut derived:BTreeMap<String,(Value,usize)>=BTreeMap::new();
    let mut query_ids=std::collections::BTreeSet::new();
    for q in queries {
        let q=q.as_object().ok_or("query")?;
        if q.len()!=3 {return Err("query fields");}
        let id=q.get("id").and_then(Value::as_str).ok_or("query id")?;
        if id.is_empty() || id.len()>80 || !id.bytes().all(|b| b.is_ascii_alphanumeric()||b==b'-'||b==b'_') || !query_ids.insert(id) {return Err("query identity");}
        let op=q.get("operation").and_then(Value::as_str).ok_or("operation")?;
        let inputs=q.get("inputs").and_then(Value::as_array).ok_or("inputs")?;
        if !(2..=7).contains(&inputs.len()) || (op!="sum" && inputs.len()!=2) {return Err("input arity");}
        let mut bindings=BTreeMap::new(); let mut provenance=Vec::new(); let mut instructions=Vec::new();
        let mut seen=std::collections::BTreeSet::new();
        let mut reference=Vec::new();let mut depth=1usize;
        for (i,inp) in inputs.iter().enumerate() {
            let inp=inp.as_object().ok_or("input")?;
            let (n,origin)=if inp.len()==1 && inp.contains_key("derived_query") {
                let parent=inp["derived_query"].as_str().ok_or("derived query identity")?;
                if !seen.insert(("derived",parent,"value")) {return Err("duplicate input");}
                // Only preceding results in this pinned topological plan may
                // be used. Never resolve from an old cache by logical name.
                let (row,parent_depth)=derived.get(parent).ok_or("unresolved or forward derived dependency")?;
                depth=depth.max(parent_depth+1);
                if depth>32 {return Err("derived depth bounds");}
                let value=row["value"].as_i64().ok_or("derived integer required")?;
                (value,serde_json::json!({"derived_query":parent,"computation_sha256":row["computation_sha256"],"value":value}))
            } else {
                if inp.len()!=2 {return Err("input fields");}
                let rid=inp.get("publication_id").and_then(Value::as_str).ok_or("input receipt")?;
                let field=inp.get("field").and_then(Value::as_str).ok_or("input field")?;
                if !seen.insert(("receipt",rid,field)) {return Err("duplicate input");}
                let (r,receipt_sha)=index.get(rid).ok_or("unresolved receipt")?;
                let answer:Value=serde_json::from_str(r["answer"].as_str().ok_or("answer")?).map_err(|_|"answer")?;
                let n=answer.get(field).and_then(Value::as_i64).ok_or("unresolved field")?;
                (n,serde_json::json!({"publication_id":rid,"receipt_sha256":receipt_sha,"field":field,"value":n,"graph_output_sha256":r["graph_output_sha256"],"provenance_sha256":r["provenance_sha256"],"plan_sha256":r["plan_sha256"]}))
            };
            let source=(i+1) as u32;
            bindings.insert(source,SourceValue::Integer(n)); instructions.push(Instruction::Source{id:source});reference.push(n);provenance.push(origin);
        }
        let (instruction,expected)=match op {
            "sum" => (Instruction::Sum{dependencies:(0..inputs.len() as u16).collect()},NodeValue::Integer(reference.iter().try_fold(0i64,|a,&b|a.checked_add(b)).ok_or("integer overflow")?)),
            "difference" => (Instruction::Difference{left:0,right:1},NodeValue::Integer(reference[0].checked_sub(reference[1]).ok_or("integer overflow")?)),
            "equal" => (Instruction::Equal{left:0,right:1},NodeValue::Boolean(reference[0]==reference[1])),
            "greater" => (Instruction::Greater{left:0,right:1},NodeValue::Boolean(reference[0]>reference[1])),
            _=>return Err("unsupported operation"),
        };
        instructions.push(instruction);let output=(instructions.len()-1) as u16;let plan=Plan{instructions,outputs:vec![output]};
        let value=match expected {NodeValue::Integer(n)=>serde_json::json!(n),NodeValue::Boolean(n)=>serde_json::json!(n),_=>return Err("unresolved computation")};
        // Recheck the inexpensive independent arithmetic and exact ordered
        // provenance on every hit. Native execution evidence can be reused only
        // from an independently pinned checkpoint of this same binary.
        if let Some(old)=cache.get(id) {
            if old["operation"]==op && old["inputs"]==serde_json::json!(provenance) && old["value"]==value
                && old["native"][0]["plan_id"]==plan.id().to_hex() {
                derived.insert(id.to_owned(),((*old).clone(),depth));
                results.push((*old).clone());reused+=1;continue;
            }
        }
        let mut native=Vec::new();
        for backend in [Backend::Scalar,Backend::FusedV1,Backend::FusedV2,Backend::DualCheckedV3] {
            let r=dispatcher.dispatch(&plan,&[bindings.clone()],backend).map_err(|_|"native computation rejected")?;native_dispatches+=1;
            if r.results.len()!=1 || r.results[0].get(output as usize)!=Some(&expected) {return Err("native/reference mismatch");}
            native.push(serde_json::json!({"backend":backend.name(),"plan_id":r.plan_id.to_hex(),"input_sha256":r.input_sha256.iter().map(|b|format!("{b:02x}")).collect::<String>(),"output_sha256":r.output_sha256.iter().map(|b|format!("{b:02x}")).collect::<String>()}));
        }
        let body=serde_json::json!({"id":id,"operation":op,"inputs":provenance,"value":value,"native":native,"historical_only":true,"production_admission":false});
        let mut out=body.clone();out["computation_sha256"]=Value::String(sha(&canonical(&body)?));derived.insert(id.to_owned(),(out.clone(),depth));results.push(out);
    }
    Ok(serde_json::json!({"schema":"eapr.historical_numeric_index_result.v1","bundle_sha256":pin,"indexed_receipts":index.len(),"engine_sha256":engine,"reused_queries":reused,"native_dispatches":native_dispatches,"results":results,"historical_only":true,"production_admission":false,"native_source_admission":false}))
}
fn main() {
    let args: Vec<_>=std::env::args().collect();
    if args.len()==4 && args[1]=="--reuse" {
        // Caller supplies two independent content pins, never a pin inferred
        // from untrusted checkpoint bytes by the receiver.
        let mut raw=Vec::new();if io::stdin().take(2*1024*1024+1).read_to_end(&mut raw).is_err(){std::process::exit(2);}
        let result=(|| {if raw.len()>2*1024*1024 {return Err("reuse envelope bounds");}
            let envelope:Value=serde_json::from_slice(&raw).map_err(|_|"reuse envelope JSON")?;
            if canonical(&envelope)?!=raw || envelope.as_object().map(|o|o.len())!=Some(2){return Err("reuse envelope format");}
            let bundle=envelope.get("bundle").ok_or("missing bundle")?;
            let checkpoint=envelope.get("checkpoint").ok_or("missing checkpoint")?;
            if !hex64(&args[3]) || sha(&canonical(checkpoint)?)!=args[3] {return Err("checkpoint external pin");}
            run_index(&canonical(bundle)?,&args[2],Some(checkpoint))})();
        match result {Ok(v)=>println!("{}",v),Err(e)=>{eprintln!("DENIED: {e}");std::process::exit(1);}}return;
    }
    if args.len()==3 && args[1]=="--index" {
        let mut raw=Vec::new();if io::stdin().take((512*1024+1) as u64).read_to_end(&mut raw).is_err(){std::process::exit(2);}
        match run_index(&raw,&args[2],None) {Ok(v)=>println!("{}",v),Err(e)=>{eprintln!("DENIED: {e}");std::process::exit(1);}}return;
    }
    if args.len()!=2 {eprintln!("usage: verify_historical_numeric_receipt RECEIPT_SHA256 < receipt.json");std::process::exit(2);}
    let mut raw=Vec::new();
    if io::stdin().take((CAP+1) as u64).read_to_end(&mut raw).is_err() {std::process::exit(2);}
    match verify(&raw,&args[1]) { Ok(id)=>println!("HISTORICAL_ONLY {} native_source_admission=false production_admission=false",id), Err(e)=>{eprintln!("DENIED: {e}");std::process::exit(1);} }
}
