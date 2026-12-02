"""Deterministic checks for explicitly recognized arithmetic only.

Never certify unrestricted prose or mixed-purpose requests. Keep the original
candidate in evidence; the independently computed result is the displayed value.
"""
import re
from .lfm3_agent_verification import integer_range_task

_INTEGER=re.compile(r'-?(?:0|[1-9][0-9]{0,19}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,6})\Z')

def check_integer_sum(query,candidate):
    task=integer_range_task(query)
    if task is None:return None
    first,last,health,delegate=task
    if health or delegate:return None
    expected=(last-first+1)*(first+last)//2
    # A strictly numeric response can be compared. Do not infer a number from
    # arbitrary prose, a markdown fragment, or multiple conflicting assertions.
    value=candidate.strip() if isinstance(candidate,str) else ''
    parsed=int(value.replace(',','')) if _INTEGER.fullmatch(value) else None
    verdict='verified' if parsed==expected else 'unparseable' if parsed is None else 'corrected'
    return {'scope':'inclusive_integer_sum','first':first,'last':last,'expected':expected,'candidate_value':parsed,'verdict':verdict}

def apply_integer_sum_check(result,check):
    if check is None:return
    candidate=result['answer']
    result['observations'].append({'action':'__deterministic_arithmetic__','status':'ok','data':{**check,'original_candidate':candidate}})
    first,last,expected=check['first'],check['last'],check['expected']
    answer=f'The inclusive sum of integers from {first:,} to {last:,} is {expected:,}.'
    if check['verdict']=='verified':
        result['answer']=answer+'\n\nThe worker result agrees with the independent arithmetic calculation.'
    else:
        result['status']='partial';result['reason']='deterministic_arithmetic_'+check['verdict']
        result['answer']=answer+'\n\nThe independent arithmetic calculation is shown instead of the '+('incorrect' if check['verdict']=='corrected' else 'unparseable')+' worker candidate. The original candidate is retained in evidence.'
