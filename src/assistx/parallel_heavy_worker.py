"""Bounded, admission-preserving parallel worker dispatch. No direct transport."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from .heavy_agent_capacity import select_profiles
from .lfm3_admitted_runner import AdmissionUnavailable

@dataclass(frozen=True)
class WorkItem:
    task_id: str
    task: str
    context: str
    prompt_tokens: int  # supplied by trusted runtime tokenizer, not the model
    output_tokens: int


def dispatch_batch(items, profiles, *, vram_bytes, reserve_bytes, complete, tokenize):
    """complete(profile, item) must acquire/release a broker lease and validate receipts.

    A profile is evidence, never authorization. Caller must supply current measured
    profiles, trusted tokenization, and a deadline-enforcing admitted broker.
    """
    items=tuple(items)
    if not 1 <= len(items) <= 8 or len({i.task_id for i in items}) != len(items):
        raise ValueError('invalid batch')
    for i in items:
        if (not i.task_id or not i.task.strip() or type(i.prompt_tokens) is not int
                or type(i.output_tokens) is not int or not 1 <= i.output_tokens <= 16384
                or i.prompt_tokens != tokenize(i.task, i.context)):
            raise ValueError('invalid token accounting')
    eligible=select_profiles(profiles,prompt_tokens=max(i.prompt_tokens for i in items),
        output_tokens=max(i.output_tokens for i in items),parallel_jobs=len(items),
        vram_bytes=vram_bytes,reserve_bytes=reserve_bytes)
    if not eligible:
        raise AdmissionUnavailable('no measured context/concurrency profile')
    profile=eligible[0]
    def run(i):
        try:
            result=complete(profile,i)
            if not isinstance(result,dict) or not isinstance(result.get('receipt'),str) or not result['receipt'] or not isinstance(result.get('answer'),str) or not result['answer'].strip():
                raise ValueError('invalid broker result')
            return {'task_id':i.task_id,'status':'completed','answer':result['answer'],'receipt':result['receipt']}
        except Exception:
            return {'task_id':i.task_id,'status':'unavailable'}
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        results=list(pool.map(run,items))
    return {'profile_id':profile.profile_id,'model':profile.model,
            'status':'completed' if all(r['status']=='completed' for r in results) else 'partial','results':results}
