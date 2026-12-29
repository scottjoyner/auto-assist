import base64, copy, hashlib, json, unittest
from assistx.exact_extraction_context import compact, check, literal, render_context, wire, sha, MODEL

SRC = b'    raise ValueError("usage total mismatch")'
REV = "a"*40
PATH = "src/assistx/hermes_local_usage.py"
Q = "In validate_snapshot, copy the exact string argument of the FINAL raise ValueError statement in this excerpt. Ignore any earlier raise statements."
def fixture(model=MODEL):
    j=dict(source_file=PATH,source_revision=REV,source=SRC.decode(),source_sha256=sha(SRC),question=Q,expected="usage total mismatch")
    j["id"]=sha(json.dumps(j,sort_keys=True).encode())
    usage={"prompt_tokens":20,"completion_tokens":4,"total_tokens":24}
    raw=wire({"model":model,"id":"response-1","choices":[{"finish_reason":"stop","message":{"content":j["expected"]}}],"usage":usage})
    r=dict(job_id=j["id"],source_sha256=j["source_sha256"],source_revision=REV,response_sha256=sha(raw),response_id="response-1",passed=True,production_claim=False,answer=j["expected"],finish="stop",usage=usage,peak_mC=76000)
    return {"job":j,"receipt":r,"response_b64":base64.b64encode(raw).decode()}
def lookup(rev,path):
    assert rev==REV and path==PATH
    return b"def f():\n"+SRC+b"\n"
class Tests(unittest.TestCase):
    def test_real_shape(self):
        f=check(fixture(),lookup);self.assertEqual(f["answer"],"usage total mismatch");self.assertEqual(f["offset"],9)
    def test_pack(self):
        p=compact([fixture()],lookup);v=render_context(p);self.assertEqual(v["facts"][0]["proof"],[0]);self.assertEqual(v["questions"][v["facts"][0]["q"]],p["facts"][0]["question"]);self.assertEqual(v["evidence_sha256"],sha(wire(p)));self.assertFalse(p["production_admission"])
    def test_duplicate(self):
        p=compact([fixture(),fixture()],lookup);self.assertEqual(len(p["facts"]),1);self.assertEqual(p["rejected"],{"duplicate identity":1})
    def test_hash(self):
        x=fixture();x["receipt"]["response_sha256"]="0"*64
        with self.assertRaises(ValueError):check(x,lookup)
    def test_source(self):
        with self.assertRaises(ValueError):check(fixture(),lambda *_: b"wrong source")
    def test_duplicate_excerpt(self):
        with self.assertRaises(ValueError):check(fixture(),lambda *_:SRC+b"\n"+SRC)
    def test_wrong_oracle(self):
        x=fixture();x["job"]["expected"]="wrong"
        with self.assertRaises(ValueError):check(x,lookup)
    def test_thermal(self):
        x=fixture();x["receipt"]["peak_mC"]=81000
        with self.assertRaises(ValueError):check(x,lookup)
    def test_production_flag(self):
        x=fixture();x["receipt"]["production_claim"]=True
        with self.assertRaises(ValueError):check(x,lookup)
    def test_unsupported_branch(self):
        self.assertIsNone(literal("Copy the exact ValueError message raised when values[7] is nonzero.",SRC.decode()))
    def test_single_raise(self):
        self.assertEqual(literal("In load_export, copy the exact string argument of the single raise ValueError statement shown.",SRC.decode())[0],"usage total mismatch")
    def test_ambiguous_raise(self):
        self.assertIsNone(literal("In load_export, copy the exact string argument of the single raise ValueError statement shown.",SRC.decode()+"\n"+SRC.decode()))
    def test_budget(self):
        with self.assertRaises(ValueError):compact([fixture()],lookup,1024)
    def test_explicit_new_profile(self):
        new="deathstar-lfm3-1.7b-q8-rx480"
        x=fixture(new)
        with self.assertRaises(ValueError):check(x,lookup)
        p=compact([x],lookup,expected_model=new)
        self.assertEqual(p["model"],new)
        self.assertEqual(len(p["facts"]),1)
    def test_unknown_model(self):
        with self.assertRaises(ValueError):compact([fixture()],lookup,expected_model="unknown")
    def test_invalid_usage(self):
        x=fixture();x["receipt"]["usage"]["total_tokens"]=0
        with self.assertRaises(ValueError):check(x,lookup)
if __name__=="__main__":unittest.main()
