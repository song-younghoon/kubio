"""Predeclared M16 schedules and numerical gates. Exclude calibration rows.

The controller separately checks functional parity, measurements, saturation,
process exit and the explanation of any resource growth before adoption.
"""
import m15_plan as base


RULES = {k: base.RULES[k] for k in ('valid', 'reference', 'guard', 'quality', 'follow')}
RULES.update(
    minimum='At 32 either CPU saving or RPS gain must exceed max(5%, its median AA), '
            'improve in at least 3 of 4 blocks and have favorable median changes against '
            'A1 and A2 separately. Apply both width guards independently.',
    challenge='At 32 target median CPU saving >=10% AND median RPS gain >=10%. '
              'Report separately from the minimum and regression gates.',
    resources='Flag increases in peak PSS or FDs in at least two blocks per condition. '
              'Review raw peaks, connections and shutdown before adoption.',
    isolation='Only on valid performance failure. Prioritize widths failing a guard. '
              'Then take the highest adverse median CPU or RPS change divided by its '
              'own guard, or the second largest p99 increase divided by 100%. '
              'Clamp improvements to zero, break ties at 32. ABC/CBA twice. '
              'C is the reduced candidate. Diagnostic only, no adoption.',
)


def plan(phase, case=None):
    if phase in ('primary', 'follow') and case is None:
        return base.plan(phase)
    if phase == 'isolate' and case in base.PRIMARY:
        return [dict(variant=v, case=case, block=i, group=phase, reverse=False)
                for i, order in enumerate(('ABC', 'CBA')*2, 1) for v in order]
    raise ValueError('invalid M16 phase or isolation width')


def _resource_review(cases):
    review = []
    for case, result in cases.items():
        for key in ('pss_kib', 'fds'):
            blocks = [i for i, change in enumerate(result['changes'], 1) if change[key] > 0]
            if len(blocks) >= 2:
                review.append(dict(case=case, metric=key, blocks=blocks,
                                   median_pct=result['median'][key]))
    return review


def _primary(cases):
    closed = cases['closed']
    gains = {}
    for key, sign in [('cpu', -1), ('rps', 1)]:
        threshold = max(5, closed['aa'][key]['median'])
        delta = sign*closed['median'][key]
        consistent = all(sign*closed['sensitivity'][a][key] > 0 for a in ('A1', 'A2'))
        gains[key] = dict(threshold=threshold, gain=delta, sensitivity_ok=consistent,
                          qualified=delta > threshold and closed['improved'][key] >= 3 and consistent)
    closed['gains'] = gains
    cpu, throughput = gains['cpu']['qualified'], gains['rps']['qualified']
    challenge = all(x['gain'] >= 10 for x in gains.values())
    reasons = [] if cpu or throughput else ['closed_minimum']
    for case, result in cases.items():
        guards = []
        ratios = {}
        for key, sign, suffix in [('cpu', 1, '_cpu_increase'), ('rps', -1, '_rps_loss')]:
            adverse = max(0, sign*result['median'][key])
            threshold = result['thresholds'][key]
            ratios[key] = adverse/threshold
            if adverse > threshold:
                guards.append(case+suffix)
        ratios['p99'] = max(0, sorted(x['p99'] for x in result['changes'])[-2])/100
        if len(result['spikes']) >= 2:
            guards.append(case+'_p99')
        if case == 'wide' and all(x['cpu'] > 0 for x in result['changes']):
            guards.append('wide_cpu_all')
        reasons.extend(guards)
        result.update(guards=guards, loss_ratios=ratios)

    def severity(case):
        c = cases[case]
        return bool(c['guards']), max(c['loss_ratios'].values())

    width = max(base.PRIMARY, key=severity) if reasons else None
    return reasons, cpu, throughput, challenge, width


def _isolation(rows, case):
    blocks = [{} for _ in range(4)]
    for row in rows:
        job = row['job']
        blocks[job['block']-1][job['variant']] = base._values(row)
    pairs = {}
    for trial, ref in (('B', 'A'), ('C', 'A'), ('C', 'B')):
        changes = [{k: base._ratio(b[trial][k]-b[ref][k], b[ref][k]) for k in base.METRICS}
                   for b in blocks]
        improved = {k: sum(b[trial][k] > b[ref][k] if k in ('rps', 'reuse')
                           else b[trial][k] < b[ref][k] for b in blocks) for k in base.METRICS}
        pairs[trial+'/'+ref] = dict(changes=changes, median=base._medians(changes), improved=improved)
    return {case: dict(blocks=blocks, pairs=pairs)}


def evaluate(rows, phase, case=None):
    """Return a JSON-safe verdict. Only a valid failed primary selects isolation."""
    try:
        if [r['job'] for r in rows] != plan(phase, case):
            raise ValueError('missing, duplicate or reordered windows')
        previous = 0
        for row in rows:
            sent, received = row['window_ns']['sent'], row['window_ns']['received']
            if type(sent) is not int or type(received) is not int or not previous < sent < received:
                raise ValueError('duplicate or overlapping windows')
            previous = received
        cpu = throughput = challenge = False
        width = None
        if phase == 'primary':
            cases = {c: base._case(rows, c) for c in base.PRIMARY}
            reasons, cpu, throughput, challenge, width = _primary(cases)
        elif phase == 'follow':
            cases = {c: base._case(rows, c) for c in base.FOLLOW}
            reasons = base._follow(cases, rows)
        else:
            cases = _isolation(rows, case)
            reasons = ['diagnostic_only']
        review = [] if phase == 'isolate' else _resource_review(cases)
        return base._json(dict(valid=True, passed=not reasons, reasons=reasons, cases=cases,
                               cpu_gain=cpu, throughput_gain=throughput, challenge=challenge,
                               isolate_case=width, resource_review=review))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return dict(valid=False, passed=False, reasons=['invalid_scores'], cases={}, error=str(exc),
                    cpu_gain=False, throughput_gain=False, challenge=False, isolate_case=None,
                    resource_review=[])
