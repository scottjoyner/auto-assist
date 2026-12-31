"""Read-only MC-FLEET-003T evidence validation; never grants execution."""
import hashlib
import json
import re
from decimal import Decimal, DecimalException
from fractions import Fraction


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def integer(value):
    require(type(value) is int and 0 <= value < 2**63, 'integer range')
    return value


def digest(value):
    require(type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value), 'digest')
    return value


def unique_object(items):
    result = {}
    for key, value in items:
        require(key not in result, 'duplicate JSON key')
        result[key] = value
    return result


def exact_median(values):
    """Return a JSON-compatible exact median or refuse an unrepresentable half."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    total = ordered[middle - 1] + ordered[middle]
    if total % 2 == 0:
        return total // 2
    exact = Fraction(total, 2)
    result = float(exact)
    require(result == exact, 'median not exactly representable')
    return result


def reject_constant(value):
    raise ValueError('non-finite JSON number')


def validate(raw, *, expected_sha256, retention_budget_bytes):
    """Validate exact pinned bytes and fixed four-source/two-repeat census."""
    require(type(raw) is bytes and len(raw) <= 65536, 'report size/type')
    require(hashlib.sha256(raw).hexdigest() == digest(expected_sha256), 'report pin')
    budget = integer(retention_budget_bytes)
    try:
        report = json.loads(raw, object_pairs_hook=unique_object,
                            parse_float=Decimal, parse_constant=reject_constant)
        require(report['schema'] == 'mc-native-render-paired-competition-v1', 'schema')
        require(report['fixture_only'] is True and report['publication'] == 'HOLD'
                and report['promotion_authorized'] is False
                and report['execution_authorized'] is False, 'admission')
        digest(report['source_archive_manifest_sha256'])
        cases = report['cases']
        require(type(cases) is list and len(cases) == 4, 'source census')
        seen = {k: set() for k in ('source_sha256', 'intent_sha256', 'artifact_sha256')}
        fresh, reuse, enrollment, retained = [], [], 0, 0
        for i, case in enumerate(cases):
            require(integer(case['source_index']) == i, 'source order')
            for key, values in seen.items():
                pin = digest(case[key])
                require(pin not in values, 'duplicate source identity')
                values.add(pin)
            for key in ('manifest_sha256', 'prior_db_sha256'):
                digest(case[key])
            enrollment += integer(case['enrollment_ns'])
            size = integer(case['retained_bytes'])
            require(size > 0, 'empty retained artifact')
            retained += size
            pairs = case['pairs']
            require(type(pairs) is list and len(pairs) == 2, 'pair census')
            identity = None
            for j, pair in enumerate(pairs):
                require(integer(pair['repetition']) == j, 'repetition order')
                order = ['fresh', 'reuse'] if (i+j)%2 == 0 else ['reuse', 'fresh']
                require(pair['order'] == order, 'strategy order')
                results = pair['results']
                require(set(results) == {'fresh', 'reuse'}, 'strategy census')
                for strategy, output, encodes in [('fresh', fresh, 1), ('reuse', reuse, 0)]:
                    row = results[strategy]
                    pin = digest(row['result_sha256'])
                    if identity is None:
                        identity = pin
                    require(pin == identity, 'result identity')
                    digest(row['database_sha256'])
                    total = integer(row['total_ns'])
                    require(total > 0 and total == sum(integer(row[k]) for k in
                            ('claim_ns', 'execution_ns', 'settlement_ns', 'recovery_ns')), 'duration sum')
                    require(integer(row['encoder_invocations']) == encodes, 'encoder census')
                    output.append(total)
        summary = dict(pairs=8, fresh_total_ns=sum(fresh), reuse_total_ns=sum(reuse),
                       fresh_median_ns=exact_median(fresh), reuse_median_ns=exact_median(reuse),
                       reuse_wins=sum(r < f for f, r in zip(fresh, reuse)),
                       enrollment_total_ns=enrollment, retained_bytes=retained,
                       fresh_encodes=8, reuse_encodes=0)
        require(set(report['summary']) == set(summary), 'summary keys')
        for key, value in summary.items():
            actual = report['summary'][key]
            if key in ('fresh_median_ns', 'reuse_median_ns'):
                require(type(actual) in (int, Decimal) and actual == Decimal(value),
                        'summary arithmetic')
            else:
                require(type(actual) is int and actual == value, 'summary arithmetic')
        lifecycle = integer(sum(reuse) + enrollment)
        integer(sum(fresh)); integer(retained)
        return dict(summary, reuse_with_enrollment_ns=lifecycle,
                    gross_saving_ns=sum(fresh)-sum(reuse),
                    lifecycle_saving_ns=sum(fresh)-lifecycle,
                    retention_budget_met=retained <= budget,
                    selected_strategy=None, execution_authorized=False,
                    promotion_authorized=False, publication='HOLD')
    except (KeyError, TypeError, AttributeError, OverflowError, RecursionError, DecimalException) as exc:
        raise ValueError('invalid report structure') from exc
