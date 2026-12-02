"""Server-owned adapter from the LFM3 delegate tool to a high-context worker.

The installer must provide an admitted broker, exact tokenizer, authorized context
provider and private durable result store. This does not create admission.
"""
import json
import re
from .lfm3_agent_canary import ToolUnavailable
from .heavy_worker_loop import run_heavy_worker

class HeavyDelegation:
    def __init__(self, *, resolve, complete, tokenize, context_provider, persist,
                 context_tokens, output_tokens=4096, seconds=240, enable_thinking=True):
        self.resolve=resolve;self.complete=complete;self.tokenize=tokenize
        self.context_provider=context_provider;self.persist=persist
        self.context_tokens=context_tokens;self.output_tokens=output_tokens
        self.seconds=seconds;self.enable_thinking=enable_thinking

    def __call__(self,target,task):
        if self.resolve(target.pin)!=target:raise ToolUnavailable('identity_mismatch')
        # Retrieval and capability authorization are determined outside the model.
        context, tools = self.context_provider(task)
        result=run_heavy_worker(task=task,context=context,target=target,resolve=self.resolve,
            complete=self.complete,tokenize=self.tokenize,tools=tools,context_tokens=self.context_tokens,
            output_tokens=self.output_tokens,seconds=self.seconds,enable_thinking=self.enable_thinking)
        if self.resolve(target.pin)!=target:raise ToolUnavailable('identity_mismatch')
        artifact=self.persist(target,task,result)
        if not isinstance(artifact,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',artifact):
            raise ToolUnavailable('invalid_response')
        if result['status']!='completed' or not result['receipts']:
            raise ToolUnavailable('incomplete')
        answer=result['answer']
        if not isinstance(answer,str) or not answer.strip():raise ToolUnavailable('invalid_response')
        # Keep the small controller's context bounded. Full output remains in custody.
        if len(answer.encode('utf-8'))>3500:
            answer=answer.encode('utf-8')[:3000].decode('utf-8',errors='ignore')+'\n[Excerpt; full result retained in artifact '+artifact+']'
        return {'answer':answer,'model':target.provider_model,'artifact_ref':artifact,
                'worker_receipt_count':len(result['receipts'])}


def render_delegated_result(observations):
    """Preserve heavy-worker result verbatim, not a claim of independent truth."""
    for observation in observations:
        if observation.get('action')!='delegate' or observation.get('status')!='ok':continue
        data=observation.get('data')
        if not isinstance(data,dict):raise ToolUnavailable('invalid_response')
        if 'task_id' in data:
            if set(data)!={'task_id','task_status'} or not isinstance(data['task_id'],str) or not re.fullmatch(r'[0-9a-f]{32}',data['task_id']) or data['task_status'] not in ('queued','running','completed','partial','blocked','hold','expired','cancelled'):
                raise ToolUnavailable('invalid_response')
            return f"Heavy task: {data['task_status']}. This is a durable task receipt, not an inference result.\n\nTask ID: `{data['task_id']}`\n\nCheck the result with `/task {data['task_id']}`."
        if 'artifact_ref' not in data:return None  # legacy arithmetic/non-heavy result
        if set(data)!={'answer','model','artifact_ref','worker_receipt_count'}:raise ToolUnavailable('invalid_response')
        answer=data['answer'];ref=data['artifact_ref'];model=data['model'];count=data['worker_receipt_count']
        if not isinstance(answer,str) or not answer.strip() or len(answer.encode())>3500 or not isinstance(ref,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',ref) or not isinstance(model,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}',model) or type(count) is not int or count<1:raise ToolUnavailable('invalid_response')
        return f"Heavy worker result ({model}; execution receipts: {count}; not independently verified):\n\n{answer}\n\nArtifact: {ref}"
    return None
