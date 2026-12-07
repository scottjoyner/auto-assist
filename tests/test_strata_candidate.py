import pytest
from assistx.core_endpoint_harnesses import CORE_HARNESSES,match_core_harness
A="local/qwen4-35b-a3b-strata"
def test_strata_exact_identity():
    assert match_core_harness(A,"qwen4-35b-a3b-balanced","qwen") is CORE_HARNESSES[A]
def test_strata_not_lmstudio():
    with pytest.raises(ValueError):match_core_harness(A,"qwen/qwen4-35b-a3b","qwen")
def test_shared_gpu_host_fence():
    assert CORE_HARNESSES[A].resource_group==CORE_HARNESSES["local/inkling-2-mini"].resource_group
def test_no_alias_fallback():
    with pytest.raises(ValueError):match_core_harness("unknown","qwen4-35b-a3b-balanced","qwen")
