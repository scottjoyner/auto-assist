//! Independent SDK-side client for offline graph evidence review.
//! No scheduler, settlement, lease, or execution authority.
use sensorgraft::{Database,dhwr_graph::review_bounded,dhwr_composite::{BoundedVerificationContext,CatalogPin,DigestHex,MAX_GENERATIONS,MAX_EVIDENCE_BYTES}};
use serde_json::Value;
use std::{fs::File,io::Read,path::Path};
fn read(path:&Path,cap:usize)->Result<Vec<u8>,String>{
    let mut b=Vec::new();
    File::open(path).map_err(|e|e.to_string())?.take((cap+1) as u64).read_to_end(&mut b).map_err(|e|e.to_string())?;
    if b.len()>cap{return Err("file capacity".into());}
    Ok(b)
}
fn pin(v:&Value,k:&str)->Result<DigestHex,String>{DigestHex::new(v[k].as_str().ok_or_else(||format!("missing pin {k}"))?)}
fn run()->Result<Value,String>{
    let args:Vec<_>=std::env::args_os().collect();
    if args.len()!=5{return Err("usage: dhwr-sdk-offline-review GRAPH EVIDENCE PINS EXPECTED_TIP".into());}
    let p:Value=serde_json::from_slice(&read(Path::new(&args[3]),16384)?).map_err(|e|e.to_string())?;
    let catalog=p["catalog"].as_array().ok_or("catalog absent")?;
    if !(1..=MAX_GENERATIONS).contains(&catalog.len()){return Err("catalog capacity".into());}
    let cap=usize::try_from(p["max_evidence_bytes"].as_u64().ok_or("missing capacity")?).map_err(|e|e.to_string())?;
    if !(1..=MAX_EVIDENCE_BYTES).contains(&cap){return Err("evidence capacity".into());}
    let ctx=BoundedVerificationContext{source:pin(&p,"source")?,authority:pin(&p,"authority")?,tip:pin(&p,"tip")?,catalog:catalog.iter().map(|v|Ok(CatalogPin{head:pin(v,"head")?,batch:pin(v,"batch")?})).collect::<Result<Vec<_>,String>>()?,max_evidence_bytes:cap};
    let expected_tip=DigestHex::new(args[4].to_str().ok_or("tip encoding")?)?;
    let raw=read(Path::new(&args[2]),cap)?;
    let db=Database::open(Path::new(&args[1])).map_err(|e|e.to_string())?;
    review_bounded(&db,&raw,&ctx,&expected_tip).map_err(|e|e.to_string())
}
fn main(){
    match run(){
        Ok(receipt)=>println!("{receipt}"),
        Err(e)=>{eprintln!("offline review refused: {e}");std::process::exit(1)}
    }
}
