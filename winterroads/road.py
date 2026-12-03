from fractions import Fraction

from .store import covers, identity, integer, overlap, plus, require


def configure(s, p):
    entries = p.get('directions', [p])
    ids = {identity(e['direction']) for e in entries}
    require(len(ids) == len(entries) and p['direction'] in ids, '方向重复或缺少主方向')
    existing = {r['id']: r for r in s.all('direction')}
    for e in entries:
        key = e['direction']
        length = integer(e['length'], 1)
        width = integer(e['physical_width'], 1)
        links = e.get('next', [])
        pair = e.get('pair')
        require(isinstance(links, list) and all(k != key and k in ids | existing.keys() for k in links), '接续无效')
        require(pair is None or (pair != key and pair in ids | existing.keys()), '配对无效')
        require(0 < integer(e['single_width']) <= integer(e['normal_width']) <= width, '通行宽度阈值无效')
        start, end = e['valid_from'], e.get('valid_until')
        require(end is None or start < end, '规则生效期无效')
        for old in s.all('rule'):
            if old['direction'] == key:
                require(end is not None and end <= old['valid_from'] or
                        old['valid_until'] is not None and old['valid_until'] <= start,
                        '规则生效期重叠', 'RULE_OVERLAP')
        materials = e['allowed_materials']
        require(isinstance(materials, list) and all(isinstance(m, str) for m in materials), '材料许可格式无效')
        geometry = dict(length=length, physical_width=width, pair=pair, group=e.get('group'), next=links)
        if key in existing:
            require(all(existing[key][k] == v for k, v in geometry.items()), '已登记方向的几何和接续固定')
            if key != p['direction']:
                require(p.get('versions', {}).get('direction/' + key) == existing[key]['version'], '缺少关联方向版本', 'VERSION_CONFLICT')
        rule = dict(geometry, direction=key, valid_from=start, valid_until=end,
                    single_width=e['single_width'], normal_width=e['normal_width'], allowed_materials=materials,
                    max_shift=None if e.get('max_shift') is None else integer(e.get('max_shift')),
                    max_snow=integer(e['max_snow']), evidence_minutes=integer(e['evidence_minutes'], 1),
                    retest_minutes=integer(e.get('retest_minutes', 30), 1),
                    service=integer(e.get('service', 0)), priority=integer(e.get('priority', 0)))
        rule_id = f'{key}@{start}'
        s.create('rule', rule_id, rule)
        s.put('direction', key, dict(geometry, latest_rule=rule_id))
    for key in ids:
        direction = s.get('direction', key)
        if direction['pair']:
            pair = s.get('direction', direction['pair'])
            require(pair['pair'] == key and pair['group'] == direction['group'], '方向必须相互配对并使用同组')
        if direction['group']:
            require(direction['pair'], '共享路面必须配对')
    return {'code': 'RULE_PUBLISHED', 'basis': [s.get('direction', k)['latest_rule'] for k in sorted(ids)]}


def rule_at(s, direction, at, known=None, cutoff=None):
    return next((r for r in s.all('rule', known, cutoff) if r['direction'] == direction and
                 r['valid_from'] <= at and (r['valid_until'] is None or at < r['valid_until'])), None)


def segment(s, data):
    road = s.get('direction', data['direction'])
    start, end = integer(data['start']), integer(data['end'], 1)
    require(start < end <= road['length'], '里程区间超出路段')
    return road


def clearance_bands(raw, road, width):
    if raw is None:
        return None
    require(isinstance(raw, list) and raw, '净空带格式无效')
    bands = []
    for band in raw:
        require(isinstance(band, list) and len(band) == 2, '净空带格式无效')
        lo, hi = integer(band[0]), integer(band[1])
        require(lo < hi <= road['physical_width'], '净空带端点超出实体路宽')
        bands.append([lo, hi])
    bands.sort()
    merged = []
    for lo, hi in bands:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    require(max(hi - lo for lo, hi in merged) == integer(width), '最宽净空带与申报宽度不符')
    return merged


def measurements(p, road):
    require(integer(p['width']) <= road['physical_width'], '宽度超出路面')
    require(type(p['ice']) is bool, '冰情必须为布尔值')
    data = dict(width=p['width'], snow=integer(p['snow']), ice=p['ice'])
    bands = clearance_bands(p.get('bands'), road, p['width'])
    if bands is not None:
        data['bands'] = bands
    return data


def compliant(e, rule, threshold='normal_width'):
    return not e['ice'] and e['snow'] <= rule['max_snow'] and e['width'] >= rule[threshold]


def evidence(s, key, p, source, rule=None):
    road = segment(s, p)
    sample = p.get('sample_at', s.at)
    require(sample <= s.at, '采样晚于业务记录时点')
    return s.create('evidence', key, dict(measurements(p, road), direction=p['direction'], start=p['start'],
                    end=p['end'], sample_at=sample, recorded_at=s.at, received_at=s.received, source=source,
                    rule=rule['id'] if rule else None, supersedes=p.get('supersedes')))


def observe(s, p):
    key = p.get('observation', p['command_id'])
    rule = rule_at(s, p['direction'], p.get('sample_at', s.at))
    if p.get('supersedes'):
        old = s.get('evidence', p['supersedes'])
        require(old['source'] == 'observation' and old['direction'] == p['direction'] and
                old['start'] == p['start'] and old['end'] == p['end'] and
                old['sample_at'] == p.get('sample_at', s.at) and
                not any(e['supersedes'] == old['id'] for e in s.all('evidence')), '观测更正须对应同一采样和区间')
    e = evidence(s, key, p, 'observation', rule)
    dispositions = []
    for old in s.all('evidence'):
        if old['id'] in {key, p.get('supersedes')} or old['direction'] != e['direction'] or not overlap(old, e):
            continue
        if old['sample_at'] == e['sample_at'] and signature(old) != signature(e):
            review = f'冲突/{old["id"]}/{key}'
            create_review(s, review, e, 'conflict', key, e['sample_at'], old)
            dispositions.append(review)
    if p.get('acceptance'):
        acceptance = s.get('acceptance', p['acceptance'])
        accepted = s.get('evidence', acceptance['evidence'])
        original_rule = s.get('rule', acceptance['rule'])
        require(accepted['direction'] == e['direction'] and covers(accepted, e), '验收引用超出同方向验收区间')
        require(accepted['sample_at'] < e['sample_at'] < plus(accepted['sample_at'], original_rule['retest_minutes']), '采样超出验收复测窗')
        require(not compliant(e, original_rule), '证据未显示验收不达标')
        issue = dict(direction=e['direction'], start=e['start'], end=e['end'], evidence=key,
                     acceptance=acceptance['id'], opened_at=accepted['sample_at'], status='open', rule=original_rule['id'])
        s.create('objection', key, issue)
        s.create('rework', key, issue)
        dispositions.append(key)
    return {'code': 'OBSERVED', 'basis': [key, *dispositions]}


def signature(e):
    return e['width'], e['snow'], e['ice']


def create_review(s, key, span, reason, source, at, other=None, sample_after=None):
    return s.get('review', key, True) or s.create('review', key, dict(
        direction=span['direction'], start=max(span['start'], other['start']) if other else span['start'],
        end=min(span['end'], other['end']) if other else span['end'], reason=reason, source=source,
        opened_at=at, sample_after=sample_after or at, closed_at=None))


def inspect(s, p):
    review = s.get('review', p['review'])
    require(review['closed_at'] is None, '复查单已关闭', 'STATE_CONFLICT')
    e = s.get('evidence', p['evidence'])
    require(e['direction'] == review['direction'] and covers(e, review) and
            review['sample_after'] < e['sample_at'] <= s.at, '现场证据须晚于风险并覆盖全区间')
    s.put('review', review['id'], dict(review, closed_at=s.at, inspection=e['id']))
    return {'code': 'REVIEW_CLOSED', 'basis': [e['id']]}


def partitions(length, spans):
    points = sorted({0, length, *(p for span in spans for p in (span['start'], span['end']))})
    return [dict(start=a, end=b) for a, b in zip(points, points[1:])]


def commitment_live(d, at):
    return (d['state'] == 'single' and not d.get('commitment') and d['at'] <= at < d['until']
            and not (d.get('withdrawn_at') and d['withdrawn_at'] <= at))


def merged(intervals):
    out = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def centerline(coverage, width, max_shift):
    """贴近约定路缘的可行走廊中取有余量的中心线，不可行时返回 None。"""
    half = Fraction(width, 2)
    candidates = []
    for span in coverage:
        options = [(Fraction(lo) + half, Fraction(hi) - half)
                   for lo, hi in span.get('bands') or [] if hi - lo >= width]
        if not options:
            return None
        candidates.append(options)
    rate = Fraction(max_shift)
    lengths = [span['end'] - span['start'] for span in coverage]

    def step(reach, options, i):
        drift = rate * lengths[i]
        out = []
        for lo, hi in options:
            for a, b in reach:
                start, end = max(a, lo), min(b, hi)
                if start <= end:
                    out.append((max(lo, start - drift), min(hi, end + drift)))
        return merged(out)

    chosen = []
    reach = [(Fraction(0), Fraction(10**15))]
    for i, options in enumerate(candidates):
        pick = None
        for option in options:
            rest = step(reach, [option], i)
            for j in range(i + 1, len(candidates)):
                rest = step(rest, candidates[j], j) if rest else rest
                if not rest:
                    break
            if rest:
                pick = option
                break
        if pick is None:
            return None
        chosen.append(pick)
        reach = step(reach, [pick], i)

    bounds = [chosen[0]]
    for i in range(1, len(chosen)):
        bounds.append((max(chosen[i - 1][0], chosen[i][0]), min(chosen[i - 1][1], chosen[i][1])))
    bounds.append(chosen[-1])
    miles = [coverage[0]['start']] + [span['end'] for span in coverage]
    margin = min((rate * abs(miles[k] - miles[j]) + bounds[j][1] - bounds[k][0]) / 2
                 for j in range(len(bounds)) for k in range(len(bounds)))
    if margin < 0:
        return None
    shrunk = [(lo + margin, hi - margin) for lo, hi in bounds]
    forward = [shrunk[0]]
    for i, length in enumerate(lengths):
        drift = rate * length
        lo, hi = forward[-1]
        forward.append((max(shrunk[i + 1][0], lo - drift), min(shrunk[i + 1][1], hi + drift)))
    backward = [shrunk[-1]]
    for i in range(len(lengths) - 1, -1, -1):
        drift = rate * lengths[i]
        lo, hi = backward[-1]
        backward.append((max(shrunk[i][0], lo - drift), min(shrunk[i][1], hi + drift)))
    backward.reverse()
    feasible = [(max(f[0], b[0]), min(f[1], b[1])) for f, b in zip(forward, backward)]
    if any(lo > hi for lo, hi in feasible):
        return None
    points = [(feasible[-1][0] + feasible[-1][1]) / 2]
    for lo, hi in reversed(feasible[:-1]):
        points.append(min(max(points[-1], lo), hi))
    points.reverse()

    def centimeters(v):
        return int(v) if v.denominator == 1 else float(v)

    return {'points': [[miles[i], centimeters(p)] for i, p in enumerate(points)], 'width': width}


def line_check(line, coverage):
    """原承诺中心线在当前证据分区下不能维持的区间列表，空列表表示可以维持。"""
    pts = [(Fraction(m), Fraction(y)) for m, y in line['points']]
    half = Fraction(line['width'], 2)

    def at(mile):
        mile = Fraction(mile)
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if x0 <= mile <= x1:
                return y0 if x1 == x0 else y0 + (y1 - y0) * (mile - x0) / (x1 - x0)
        return None

    failing = []
    for span in coverage:
        bands = span.get('bands') or []
        miles = [span['start'], span['end']] + [m for m, _ in pts[1:-1] if span['start'] < m < span['end']]
        values = [at(m) for m in miles]
        low = min(values, default=None) if all(v is not None for v in values) else None
        high = max(values, default=None) if all(v is not None for v in values) else None
        if low is None or not any(Fraction(lo) <= low - half and high + half <= Fraction(hi) for lo, hi in bands):
            failing.append(dict(start=span['start'], end=span['end']))
    return failing


def conditions(s, direction, at, known=None, cutoff=None):
    rule = rule_at(s, direction['id'], at, known, cutoff)
    result = dict(direction=direction['id'], rule=rule['id'] if rule else None, coverage=[],
                  reasons=[], normal=False, single=False, expires_at=None)
    if not rule:
        result['reasons'].append('NO_RULE')
        return result
    shift_limit = rule.get('max_shift')
    def relevant(kind):
        return [v for v in s.all(kind, known, cutoff) if v['direction'] == direction['id']]
    all_evidence = {e['id']:e for e in relevant('evidence')}
    observations = [e for e in all_evidence.values() if e['sample_at'] <= at]
    replaced = {e['supersedes'] for e in observations if e['supersedes']}
    replaced.update(v['evidence'] for v in s.all('evidence_void', known, cutoff) if v['at'] <= at)
    observations = [e for e in observations if e['id'] not in replaced]
    reviews = [r for r in relevant('review') if r['opened_at'] <= at and (not r['closed_at'] or at < r['closed_at'])]
    objections = [r for r in relevant('objection') if r['opened_at'] <= at and r['acceptance'] not in replaced]
    expires = [rule['valid_until']] if rule['valid_until'] else []
    for span in partitions(rule['length'], observations + reviews + objections):
        candidates = [e for e in observations if covers(e, span)]
        reasons = []
        latest = max((e['sample_at'] for e in candidates), default=None)
        top = [e for e in candidates if e['sample_at'] == latest]
        if not top:
            reasons.append('INSUFFICIENT_EVIDENCE')
        else:
            values = [signature(e) for e in top]
            expiry = plus(latest, rule['evidence_minutes'])
            expires.append(expiry)
            span.update(width=min(v[0] for v in values), snow=max(v[1] for v in values), ice=any(v[2] for v in values))
            if shift_limit is not None:
                band_sets = [e.get('bands') for e in top]
                if all(b is not None for b in band_sets):
                    if len({tuple(map(tuple, b)) for b in band_sets}) == 1:
                        span['bands'] = band_sets[0]
                    else:
                        span['bands'] = None
                        reasons.append('CONFLICTING_EVIDENCE')
                else:
                    span['bands'] = None
            if at >= expiry:
                reasons.append('EVIDENCE_EXPIRED')
            if len(set(values)) > 1:
                reasons.append('CONFLICTING_EVIDENCE')
            if span['ice']:
                reasons.append('ICE')
            if span['snow'] > rule['max_snow']:
                reasons.append('SNOW')
            if span['width'] < rule['single_width']:
                reasons.append('NARROW')
        blocking = [r['id'] for r in reviews if overlap(r, span) and
                    (r['reason'] != 'conflict' or latest is None or latest <= r['opened_at'])]
        if blocking:
            reasons.append('REVIEW_OPEN')
        disputed = []
        for issue in objections:
            if overlap(issue, span):
                adverse = all_evidence[issue['evidence']]
                if not top or latest <= adverse['sample_at'] or not any(compliant(e, rule) for e in top):
                    disputed.append(issue['id'])
        if disputed:
            reasons.append('ACCEPTANCE_DISPUTED')
        result['coverage'].append(dict(span, evidence=[e['id'] for e in top], reviews=blocking,
                                       objections=disputed, reasons=reasons))
    result['reasons'] = sorted({r for span in result['coverage'] for r in span['reasons']})
    result['single'] = not result['reasons']
    result['normal'] = result['single'] and all(span['width'] >= rule['normal_width'] for span in result['coverage'])
    result['expires_at'] = min(expires, default=None)
    result['rank'] = [-rule['service'], -rule['priority'], direction['id']]
    if shift_limit is not None:
        line = centerline(result['coverage'], rule['single_width'], shift_limit) if result['single'] else None
        if result['single'] and line is None:
            result['reasons'] = sorted(result['reasons'] + ['NO_CENTERLINE'])
            result['single'] = False
        result['line'] = line
    return result


def evaluate(s, key, at, known=None, cutoff=None, until=None):
    directions = {e['id']: e for e in s.all('direction', known, cutoff)}
    require(key in directions, '找不到路段方向', 'NOT_FOUND')
    direction = directions[key]
    keys = sorted({key, direction['pair']} - {None})
    results = [conditions(s, directions[k], at, known, cutoff) for k in keys]
    commitments = [d for d in s.all('decision', known, cutoff) if d['direction'] in keys and commitment_live(d, at)]
    active = sorted(commitments, key=lambda d: (d['at'], d['seq'], d['id']), reverse=True)
    for result in results:
        result.update(state='normal' if result['normal'] else 'closed', until=None)
    if direction['group'] and not all(r['normal'] for r in results):
        by_direction = {r['direction']: r for r in results}
        for d in active:
            if d.get('line') and d['direction'] in by_direction and 'withdrawal' not in by_direction[d['direction']]:
                failing = line_check(d['line'], by_direction[d['direction']]['coverage'])
                if failing:
                    by_direction[d['direction']]['withdrawal'] = dict(commitment=d['id'], line=d['line'], spans=failing)
        withdrawn = {r['withdrawal']['commitment'] for r in results if 'withdrawal' in r}
        active = [d for d in active if d['id'] not in withdrawn]
        eligible = {r['direction']: r for r in results if r['single']}
        prior = next((d for d in active if d['direction'] in eligible), None)
        winner = eligible[prior['direction']] if prior else min(eligible.values(), key=lambda r: r['rank'], default=None)
        for result in results:
            result['state'] = 'closed'
            if result is not winner and result['single']:
                result['reasons'].append('SHARED_LANE_RESERVED')
        if winner and (until or prior):
            bounds = [winner['expires_at'], *(v for v in (until, prior['until'] if prior else None) if v)]
            winner.update(state='single', until=min(bounds), commitment=prior['id'] if prior else None)
        elif winner:
            winner['reasons'].append('NO_ACTIVE_COMMITMENT')
    for result in results:
        if result['state'] == 'closed' and not result['reasons']:
            result['reasons'].append('NORMAL_WIDTH')
    return results


def assess(s, p):
    at = p.get('effective_at', s.at)
    end = p.get('until_at')
    require(end is None or at < end, '承诺截止须晚于核验时点')
    if p.get('shift'):
        shift = s.get('shift', p['shift'])
        require(shift['status'] == 'open' and shift['start_at'] <= at < shift['end_at'],
                '承诺责任须由有效班次承担', 'SHIFT_WINDOW')
    results = evaluate(s, p['direction'], at, s.received, until=end)
    for result in results:
        withdrawal = result.get('withdrawal')
        if withdrawal:
            old = s.get('decision', withdrawal['commitment'])
            if old.get('withdrawn_at') is None:
                s.put('decision', old['id'], dict(old, withdrawn_at=at, withdrawn_by=p['command_id'],
                                                  unmaintainable=withdrawal['spans']))
    for result in results:
        key = f'{p["command_id"]}/{result["direction"]}'
        s.create('decision', key, dict(result, at=at, responsibility=p.get('shift')))
    direction = s.get('direction', p['direction'])
    s.put('direction', direction['id'], direction)
    return {'code': 'ASSESSED', 'decisions': results, 'basis': sorted({e for r in results for c in r['coverage'] for e in c['evidence']})}
