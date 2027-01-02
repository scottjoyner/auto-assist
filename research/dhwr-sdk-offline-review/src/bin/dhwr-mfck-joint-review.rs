//! Independent SDK consumer of native joint DHWR/MFCK review.
//! Pins and expected pairing are external. No write or execution authority.
use sensorgraft::{Database,dhwr_mfck::{self,PairPins},dhwr_composite::{BoundedVerificationContext,CatalogPin,DigestHex,MAX_GENERATIONS,MAX_EVIDENCE_BYTES}};
use serde_json::Value;
use std::{fs::File,io::Read,path::Path};
fn read(path:&Path,cap:usize)->Result<Vec<u8>,String>{
    let mut b=Vec::new();
    File::open(path).map_err(|e|e.to_string())?.take((cap+1) as u64).read_to_end(&mut b).map_err(|e|e.to_string())?;
    if b.len()>cap{return Err("file capacity".into());}
    Ok(b)
}
fn pin(v:&Value,k:&str)->Result<DigestHex,String>{
    DigestHex::new(v[k].as_str().ok_or_else(||format!("missing pin {k}"))?)
}
fn run()->Result<Value,String>{
    let args:Vec<_>=std::env::args_os().collect();
    if args.len()!=5{return Err("usage: dhwr-mfck-joint-review GRAPH EVIDENCE DHWR_PINS PAIR_PINS".into());}
    let p:Value=serde_json::from_slice(&read(Path::new(&args[3]),16384)?).map_err(|e|e.to_string())?;
    let pair:Value=serde_json::from_slice(&read(Path::new(&args[4]),2048)?).map_err(|e|e.to_string())?;
    if !pair.as_object().is_some_and(|m|m.len()==4){return Err("pair pin schema".into());}
    let catalog=p["catalog"].as_array().ok_or("catalog absent")?;
    if !(1..=MAX_GENERATIONS).contains(&catalog.len()){return Err("catalog capacity".into());}
    let cap=usize::try_from(p["max_evidence_bytes"].as_u64().ok_or("missing capacity")?).map_err(|e|e.to_string())?;
    if !(1..=MAX_EVIDENCE_BYTES).contains(&cap){return Err("evidence capacity".into());}
    let ctx=BoundedVerificationContext{source:pin(&p,"source")?,authority:pin(&p,"authority")?,tip:pin(&p,"tip")?,catalog:catalog.iter().map(|v|Ok(CatalogPin{head:pin(v,"head")?,batch:pin(v,"batch")?})).collect::<Result<Vec<_>,String>>()?,max_evidence_bytes:cap};
    let pins=PairPins{composite_tip:pin(&pair,"composite_tip")?,portfolio_receipt:pin(&pair,"portfolio_receipt")?,portfolio_context:pin(&pair,"portfolio_context")?,pair:pin(&pair,"pair")?};
    let raw=read(Path::new(&args[2]),cap)?;
    let db=Database::open(Path::new(&args[1])).map_err(|e|e.to_string())?;
    dhwr_mfck::review(&db,&raw,&ctx,&pins).map_err(|e|e.to_string())
}
fn main(){
    match run(){
        Ok(receipt)=>println!("{receipt}"),
        Err(e)=>{eprintln!("joint offline review refused: {e}");std::process::exit(1)}
    }
}
