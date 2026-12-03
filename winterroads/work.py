from datetime import datetime

from . import material, road
from .store import Rejected, covers, identity, integer, overlap, require

LIVE = {'active', 'paused', 'blocked'}


def vehicle(s, p):
    s.create('vehicle', p['vehicle'], dict(capacity=integer(p['capacity'], 1), blade=None, shift=None))
    return {'code': 'VEHICLE_REGISTERED'}


def blade(s, p):
    v = s.get('vehicle', p['vehicle'])
    rated = integer(p['rated'], 1)
    wear = integer(p.get('wear', 0))
    require(wear < rated, '初始刀具磨耗超出额定宽度')
    s.create('blade', p['blade'], dict(vehicle=v['id'], rated=rated, wear=wear, wear_per_pass=integer(p['wear_per_pass'])))
    if not v['blade']:
        s.put('vehicle', v['id'], dict(v, blade=p['blade']))
        s.create('blade_log', p['command_id'], dict(vehicle=v['id'], installed=p['blade'], removed=None, at=s.at))
    return {'code': 'BLADE_REGISTERED'}


def shift_open(s, p):
    start, end = p.get('start_at', s.at), p['end_at']
    require(start < end, '班次窗口无效')
    budget = integer(p['budget'], 1)
    require((datetime.fromisoformat(end)-datetime.fromisoformat(start)).total_seconds() >= budget*60, '预算超过班次窗口')
    v = s.get('vehicle', p['vehicle'])
    s.create('shift', p['shift'], dict(vehicle=v['id'], crew=identity(p['crew']), start_at=start, end_at=end,
                                      budget=budget, consumed=0, status='ready' if v['shift'] else 'open'))
    if not v['shift']:
        s.put('vehicle', v['id'], dict(v, shift=p['shift']))
    return {'code': 'SHIFT_REGISTERED'}


def pending(s, v):
    return [r for r in s.all('reconcile') if r['vehicle'] == v and r['status'] == 'pending']


def orders(s, vehicle=None):
    return [o for o in s.all('order') if o['status'] in LIVE and (vehicle is None or vehicle == o['vehicle'])]


def shift_close(s, p):
    shift = s.get('shift', p['shift'])
    require(shift['status'] in {'open', 'ready'}, '班次已关闭', 'STATE_CONFLICT')
    v = s.get('vehicle', shift['vehicle'])
    require(not any(o['shift'] == shift['id'] for o in orders(s, v['id'])) and not pending(s, v['id']), '仍有未交接事项', 'STATE_CONFLICT')
    require(not any(d.get('responsibility') == shift['id'] and d['state'] == 'single' and not d.get('commitment') and d['at'] <= s.at < d['until']
                    for d in s.all('decision')), '仍有有效通行承诺', 'STATE_CONFLICT')
    s.put('shift', shift['id'], dict(shift, status='closed', closed_at=s.at))
    if v['shift'] == shift['id']:
        s.put('vehicle', v['id'], dict(v, shift=None))
    return {'code': 'SHIFT_CLOSED'}


def available(s, shift, at, exclude=None):
    remaining_window = int((datetime.fromisoformat(shift['end_at'])-datetime.fromisoformat(at)).total_seconds() // 60)
    commitments = sum(i['remaining_minutes'] for o in orders(s) if o['shift'] == shift['id'] and o['id'] != exclude
                      for i in o['items'])
    return max(0, min(remaining_window, shift['budget']-shift['consumed']-commitments))


def kinds(i):
    return ({'clear'} if i.get('clear_remaining', i['clear_needed']) else set()) | ({'spread'} if i.get('spread_remaining', i['spread_needed']) else set())


def width(blade, passes, wear, physical):
    return min(physical, max(0, blade['rated']-wear)*passes)


def plan(s, v, shift, items, exclude=None):
    require(shift['vehicle'] == v['id'], '班次与车辆不匹配', 'STATE_CONFLICT')
    require(shift['start_at'] <= s.at < shift['end_at'], '当前时点不在班次窗口', 'SHIFT_WINDOW')
    require(not pending(s, v['id']), '存在待对账事实', 'RECONCILE_REQUIRED')
    require(items, '路线不能为空')
    require(sum(i['remaining_minutes'] for i in items) <= available(s, shift, s.at, exclude), '班次剩余分钟不足', 'TIME_BUDGET')
    others = [o for o in orders(s) if o['id'] != exclude]
    require(not any(o['vehicle'] == v['id'] for o in others), '车辆已有未关闭派工', 'OCCUPIED')
    blade = s.get('blade', v['blade']) if v['blade'] else None
    predicted = blade['wear'] if blade else 0
    earlier = None
    allocations = {}
    verified = []
    for item in items:
        direction = road.segment(s, item)
        rule = road.rule_at(s, item['direction'], s.at)
        require(rule, '作业方向没有有效规则', 'NO_RULE')
        if earlier:
            same_span = earlier['start'] == item['start'] and earlier['end'] == item['end']
            same_direction = earlier['direction'] == item['direction'] and (
                earlier['end'] <= item['start'] or (same_span and not kinds(earlier) & kinds(item)))
            connected = same_direction or item['direction'] in s.get('direction', earlier['direction'])['next']
            require(connected, '路线方向未接续', 'DISCONNECTED')
        for other in [i for o in others for i in o['items']] + verified:
            if road.origin(s, other['direction'])[0] == road.origin(s, item['direction'])[0]:
                actual_other = road.to_origin(s, other)
                actual_item = road.to_origin(s, item)
                require(not overlap(actual_other, actual_item) or not kinds(other) & kinds(item),
                        '区间同类作业已承诺', 'OCCUPIED')
        if item['passes']:
            require(blade and blade['vehicle'] == v['id'] and predicted < blade['rated'] and
                    item['target_width'] <= width(blade, item['passes'], predicted, direction['physical_width']),
                    '预计刀具磨耗下宽度不足', 'BLADE_LIMIT')
            predicted += blade['wear_per_pass'] * item['passes']
        grams = item['remaining_grams']
        if grams:
            b = s.get('batch', item['batch'])
            require(b['status'] == 'released', '撒布材料未放行', 'MATERIAL_UNAVAILABLE')
            material.permitted(s, b, item['direction'], s.at)
            allocations[b['id']] = allocations.get(b['id'], 0) + grams
            require(allocations[b['id']] <= material.balance(s, 'vehicle/' + v['id'], b['id'])[0], '车罐余量不足', 'STOCK_SHORT')
        verified.append(dict(item, reserved=grams, rule=rule['id']))
        earlier = item
    return verified


def new_items(key, items):
    result = []
    for index, raw in enumerate(items, 1):
        item_id = identity(raw.get('item', f'{key}/{index}'))
        passes = integer(raw.get('passes', 0))
        grams = integer(raw.get('grams', 0))
        require(passes or grams, '作业项至少包含一种作业')
        minutes = integer(raw['minutes'], 1)
        result.append(dict(item=item_id, obligation=item_id, direction=raw['direction'], start=raw['start'], end=raw['end'],
                           remaining_minutes=minutes, minutes=minutes, passes=passes,
                           target_width=integer(raw.get('target_width', 0), 1 if passes else 0),
                           remaining_grams=grams, grams=grams, batch=raw['batch'] if grams else None,
                           clear_needed=bool(passes), spread_needed=bool(grams)))
    require(len({i['item'] for i in result}) == len(result), '作业项标识重复')
    return result


def dispatch(s, p):
    v = s.get('vehicle', p['vehicle'])
    shift = s.get('shift', p['shift'])
    require(v['shift'] == shift['id'] and shift['status'] == 'open', '班次未持有车辆', 'STATE_CONFLICT')
    key = p['order']
    items = new_items(key, p['items'])
    for item, source in zip(items, p['items']):
        if original := source.get('rework'):
            issue = s.get('rework', original)
            require(issue['status'] == 'open' and issue['direction'] == item['direction'] and covers(item, issue), '复作业义务区间无效')
            item['rework'] = original
        s.create('obligation', item['obligation'], item)
    items = plan(s, v, shift, items)
    s.create('order', key, dict(vehicle=v['id'], shift=shift['id'], status='active', reason=None, items=items,
                               dispatched_at=s.at, blade=v['blade']))
    return {'code': 'DISPATCHED', 'items': items, 'basis': [i['rule'] for i in items]}


def facts(s, obligation, kind):
    return [r for r in s.all('receipt') if r['obligation'] == obligation and not r.get('superseded_by')
            and r[kind] == 'success' and (kind != 'spread' or (r['settled'] and not r['violation']))]


def gaps(s, item, kind):
    spans = facts(s, item['obligation'], kind)
    points = sorted({item['start'], item['end'], *(x for r in spans if overlap(r, item)
                    for x in (max(r['start'], item['start']), min(r['end'], item['end'])))})
    return [dict(start=a, end=b) for a,b in zip(points, points[1:]) if not any(r['start'] <= a and b <= r['end'] for r in spans)]


def refresh(s, order):
    updated = []
    for i in order['items']:
        rows = [r for r in s.all('receipt') if r['order'] == order['id'] and r['item'] == i['item'] and not r.get('superseded_by')]
        remaining_clear = bool(i['clear_needed'] and gaps(s, i, 'clear'))
        remaining_spread = bool(i['spread_needed'] and gaps(s, i, 'spread'))
        grams = max(0, i['grams'] - sum(r['grams'] for r in rows if not r['violation'])) if remaining_spread else 0
        reserved = min(i['reserved'], grams)
        minutes = max(0, i['minutes'] - sum(r['minutes'] for r in rows)) if remaining_clear or remaining_spread else 0
        updated.append(dict(i, clear_remaining=remaining_clear, spread_remaining=remaining_spread,
                            remaining_grams=grams, remaining_minutes=minutes, reserved=reserved))
    done = all(not i['clear_remaining'] and not i['spread_remaining'] for i in updated)
    status, reason = order['status'], order['reason']
    if done and status in LIVE and not pending(s, order['vehicle']):
        status = 'completed'
    elif not done and status == 'completed':
        status, reason = 'released', 'CORRECTION_REOPENED'
    return s.put('order', order['id'], dict(order, items=updated, status=status, reason=reason))


def receipt(s, p):
    order = s.get('order', p['order'])
    v = s.get('vehicle', order['vehicle'])
    shift = s.get('shift', order['shift'])
    item = next((i for i in order['items'] if i['item'] == p['item']), None)
    require(item, '派工中没有该作业项', 'NOT_FOUND')
    key = p.get('receipt', p['command_id'])
    span = dict(direction=item['direction'], start=p['start'], end=p['end'])
    geometry = road.segment(s, span)
    require(covers(item, span), '回执超出作业范围')
    start, end = p['start_at'], p['end_at']
    require(order['dispatched_at'] <= start < end <= s.at and shift['start_at'] <= start < shift['end_at'], '实际时段无效')
    minutes, passes, grams = integer(p['minutes'], 1), integer(p.get('passes', 0)), integer(p.get('grams', 0))
    clear, spread = p.get('clear', 'not_done'), p.get('spread', 'not_done')
    outcomes = {'success','partial','failed','not_done'}
    require(clear in outcomes and spread in outcomes, '作业结果无效')
    require((clear == 'not_done' or item['clear_needed']) and (spread == 'not_done' or item['spread_needed']), '回执包含未计划的种类')
    require((not passes or item['clear_needed'] and clear != 'not_done') and
            (not grams or item['spread_needed'] and spread != 'not_done'), '实耗与作业种类不符')
    require(clear not in {'success','partial'} or passes > 0, '清雪成果需要实际遍数')
    require(spread not in {'success','partial'} or grams > 0, '撒布成果需要实耗')
    old = s.get('receipt', p['supersedes']) if p.get('supersedes') else None
    if old:
        require(old['order'] == order['id'] and old['item'] == item['item'] and
                old['start'] == span['start'] and old['end'] == span['end'] and old['start_at'] == start and old['end_at'] == end and
                not old.get('superseded_by') and old['settled'], '更正须引用同项同区间已结算原凭证')
    for r in s.all('receipt'):
        if r['obligation'] == item['obligation'] and overlap(r, span) and not r.get('superseded_by') and (not old or old['id'] != r['id']):
            same_action = r['order'] == order['id'] or start < r['end_at']
            conflicting = any(
                outcome in {'success','partial'} and r[k] in {'success','partial'} and
                (same_action or (r[k] == 'success' and (k != 'spread' or not r['violation'])))
                for k,outcome in [('clear',clear),('spread',spread)])
            require(not conflicting, '成果相交，须引用原凭证', 'RECEIPT_OVERLAP')
    blade_key = old['blade'] if old else order['blade']
    blade = s.get('blade', blade_key) if blade_key else None
    wear_before = old['wear_before'] if old else blade['wear'] if blade else 0
    if clear in {'success', 'partial'}:
        require(blade and p['width'] <= width(blade, passes, wear_before, geometry['physical_width']), '验证宽度超出实际刀具能力', 'BLADE_LIMIT')
    if blade and (passes or old and old['passes']):
        wear = blade['wear'] + (passes-(old['passes'] if old else 0))*blade['wear_per_pass']
        require(wear >= 0, '刀具补正导致负磨耗')
        s.put('blade', blade['id'], dict(blade, wear=wear))
    batch = p['batch'] if grams else None
    location = 'vehicle/' + v['id']
    if batch:
        b = s.get('batch', batch)
        require(b['kind'] != 'raw', '撒布须记录成品批次')
    if old and old['grams']:
        material.capacity(s, location, old['batch'], old['grams'] - (grams if batch == old['batch'] else 0), v['capacity'])
        material.move(s, location, old['batch'], old['grams'], old['salt_used'], 'receipt_reverse', old['id'])
    settled = not grams or material.balance(s, location, batch)[0] >= grams
    used_salt = material.withdraw(s, location, batch, grams, 'spread_use', key) if grams and settled else 0
    receipt_rule = road.rule_at(s, item['direction'], end)
    freeze_events = [r for r in s.all('batch_freeze') if r['batch'] == batch]
    thaw_events = [r for r in s.all('thaw') if r['batch'] == batch and r['at'] <= start]
    freeze_before = max(((r['at'],r['seq']) for r in freeze_events if r['at'] <= start), default=('',0))
    thaw_before = max(((r['at'],r['seq']) for r in thaw_events), default=('',0))
    frozen_then = freeze_before > thaw_before or any(start < r['at'] < end for r in freeze_events)
    violation = bool(batch and (frozen_then or batch != item['batch'] or not receipt_rule or b['category'] not in receipt_rule['allowed_materials']))
    entry = s.create('receipt', key, dict(span, vehicle=v['id'], order=order['id'], shift=shift['id'], item=item['item'], obligation=item['obligation'],
                     start_at=start, end_at=end, minutes=minutes, passes=passes, clear=clear, spread=spread,
                     batch=batch, grams=grams, salt_used=str(used_salt), settled=settled, violation=violation,
                     blade=blade_key, wear_before=wear_before, supersedes=old['id'] if old else None))
    if old:
        s.put('receipt', old['id'], dict(old, superseded_by=key))
        if old.get('evidence') and clear not in {'success','partial'}:
            s.create('evidence_void', key, dict(evidence=old['evidence'], at=end))
    basis = [key]
    if clear in {'success','partial'}:
        e = road.evidence(s, key, dict(span, width=p['width'], snow=p['snow'], ice=p['ice'], sample_at=end,
                                     supersedes=old.get('evidence') if old else None), 'work', receipt_rule)
        entry = s.put('receipt', key, dict(entry, evidence=e['id']))
        if clear == 'success' and receipt_rule and road.compliant(e, receipt_rule):
            s.create('acceptance', key, dict(evidence=e['id'], rule=receipt_rule['id'], receipt=key))
            for issue in s.all('rework'):
                if issue['status'] != 'open' or issue['direction'] != e['direction'] or not overlap(e, issue):
                    continue
                adverse = s.get('evidence', issue['evidence'])
                proof = [x for x in s.all('evidence') if x['direction'] == e['direction'] and x['source'] == 'work'
                         and x['sample_at'] > adverse['sample_at'] and road.compliant(x, receipt_rule) and overlap(x, issue)]
                points = sorted({issue['start'], issue['end'], *(q for x in proof for q in
                                (max(x['start'], issue['start']), min(x['end'], issue['end'])))})
                if all(any(x['start'] <= a and b <= x['end'] for x in proof) for a,b in zip(points, points[1:])):
                    s.put('rework', issue['id'], dict(issue, status='completed', proof=[x['id'] for x in proof]))
    later_freeze = batch and any(r['at'] >= start for r in freeze_events)
    if batch and (later_freeze or violation):
        basis.append(material.risk(s, entry, batch, key))
    if not settled:
        s.create('reconcile', key, dict(vehicle=v['id'], batch=batch, receipt=key, grams=grams, status='pending'))
    consumed = shift['consumed'] + minutes - (old['minutes'] if old else 0)
    used_by_item = {}
    for fact in s.all('receipt'):
        if fact['shift'] == shift['id'] and not fact.get('superseded_by'):
            scope = fact['order'], fact['item']
            used_by_item[scope] = used_by_item.get(scope, 0) + fact['minutes']
    planned = {(o['id'], i['item']): i['minutes'] for o in s.all('order') for i in o['items']}
    overrun = sum(max(0, total-planned[scope]) for scope,total in used_by_item.items())
    s.put('shift', shift['id'], dict(shift, consumed=consumed, overuse=max(0, consumed-shift['budget']), plan_overrun=overrun))
    used_minutes = used_by_item[order['id'],item['item']]
    reason = ('RECONCILE_REQUIRED' if not settled else 'SHIFT_OVERUSE' if consumed > shift['budget'] or used_minutes > item['minutes'] else
              'MATERIAL_VIOLATION' if violation else 'PARTIAL_WORK' if any(outcome in {'failed','partial'} for outcome in (clear,spread)) else None)
    if reason and order['status'] in LIVE:
        order = dict(order, status='blocked', reason=reason)
    updated = refresh(s, order)
    if batch and updated['status'] in LIVE and material.reserved(s, v['id'], batch) > material.balance(s, location, batch)[0]:
        updated = s.put('order', updated['id'], dict(updated, status='blocked', reason='STOCK_SHORT',
                        items=[dict(i, reserved=0) if i['batch'] == batch else i for i in updated['items']]))
    for other in orders(s, v['id']):
        if other['id'] != updated['id'] and (not settled or violation or grams or passes or consumed > shift['budget']):
            s.put('order', other['id'], dict(other, status='blocked', reason='LATE_FACT_REVALIDATE',
                                            items=[dict(i, reserved=0) for i in other['items']]))
    code = 'RECONCILE_PENDING' if not settled else 'RECEIPT_RECORDED'
    return {'code': code, 'basis': basis, 'violation': violation, 'reason': reason, 'status': updated['status']}


def reconcile(s, p):
    record = s.get('reconcile', p['reconciliation'])
    require(record['status'] == 'pending', '对账已完成', 'STATE_CONFLICT')
    proof = identity(p['proof'])
    require(identity(p['confirmed_by']) != p['actor'], '库存证据需要独立确认人')
    v = s.get('vehicle', record['vehicle'])
    b = s.get('batch', record['batch'])
    location = 'vehicle/' + v['id']
    actual = integer(p['verified_before_use'])
    previous = material.balance(s, location, b['id'])[0]
    require(actual >= max(previous, record['grams']), '核实实物仍不足', 'STOCK_SHORT')
    added = actual - previous
    material.capacity(s, location, b['id'], added, v['capacity'])
    if added:
        from fractions import Fraction
        salt = Fraction(b['salt']) * added / b['grams']
        material.move(s, location, b['id'], added, salt, 'verified_adjustment', proof)
    receipt = s.get('receipt', record['receipt'])
    salt = material.withdraw(s, location, b['id'], record['grams'], 'spread_use', receipt['id'])
    s.put('receipt', receipt['id'], dict(receipt, settled=True, salt_used=str(salt)))
    s.put('reconcile', record['id'], dict(record, status='settled', proof=proof, confirmed_by=p['confirmed_by'],
                                        verified_before_use=actual, adjustment=added))
    order = s.get('order', receipt['order'])
    refresh(s, order)
    return {'code': 'RECONCILED', 'basis': [proof, receipt['id']]}


def remaining(s, order, key, replacements):
    result = []
    for i in order['items']:
        clears = gaps(s, i, 'clear') if i['clear_needed'] else []
        spreads = gaps(s, i, 'spread') if i['spread_needed'] else []
        points = sorted({q for span in clears + spreads for q in (span['start'], span['end'])})
        pieces = []
        for start, end in zip(points, points[1:]):
            span = dict(start=start, end=end)
            c = any(covers(a, span) for a in clears)
            sp = any(covers(a, span) for a in spreads)
            if c or sp:
                pieces.append((span, c, sp))
        change = replacements.get(i['item'], {})
        grams = integer(change.get('grams', i['remaining_grams'])) if spreads else 0
        minutes = integer(change.get('minutes', max(i['remaining_minutes'], len(pieces))))
        require(not pieces or minutes >= len(pieces), '剩余计划分钟不足')
        require(not spreads or grams >= sum(sp for _, _, sp in pieces), '剩余撒布需要补充计划量', 'STOCK_SHORT')
        spread_length = sum(a['end']-a['start'] for a, _, sp in pieces if sp)
        spread_count = sum(sp for _, _, sp in pieces)
        cursor = 0
        for index, (span, c, sp) in enumerate(pieces):
            quantity = 0
            if sp:
                distributable = grams-spread_count
                end = cursor + span['end']-span['start']
                quantity = 1 + distributable*end//spread_length - distributable*cursor//spread_length
                cursor = end
            minutes_for_piece = minutes*(index+1)//len(pieces) - minutes*index//len(pieces)
            result.append(dict(i, **span, item=f'{key}/{len(result)+1}', passes=i['passes'] if c else 0,
                               clear_needed=c, spread_needed=sp, clear_remaining=c, spread_remaining=sp,
                               grams=quantity, remaining_grams=quantity, reserved=0,
                               batch=change.get('batch', i['batch']) if sp else None,
                               minutes=minutes_for_piece, remaining_minutes=minutes_for_piece))
    return result


def resume(s, p):
    old = s.get('order', p['order'])
    require(old['status'] in {'blocked', 'paused', 'released', 'cancelled'}, '派工不可恢复', 'STATE_CONFLICT')
    v = s.get('vehicle', old['vehicle'])
    shift = s.get('shift', v['shift'])
    require(shift['status'] == 'open', '需要已开班次', 'STATE_CONFLICT')
    require(not pending(s, v['id']), '存在待对账事实', 'RECONCILE_REQUIRED')
    key = p['new_order']
    items = plan(s, v, shift, remaining(s, old, key, p.get('replacements', {})), old['id'])
    s.put('order', old['id'], dict(old, status='replaced', successor=key,
                                   items=[dict(i,reserved=0) for i in old['items']]))
    s.create('order', key, dict(old, status='active', reason=None, predecessor=old['id'], items=items,
                               shift=shift['id'], dispatched_at=s.at, blade=v['blade']))
    return {'code': 'RESUMED', 'new_order': key, 'items': items, 'basis': [i['obligation'] for i in items]}


def pause(s, p):
    o = s.get('order', p['order'])
    require(o['status'] == 'active', '只有运行中派工可暂停', 'STATE_CONFLICT')
    require(p.get('field_clear') is True, '须确认没有待确认现场动作')
    s.put('order', o['id'], dict(o, status='paused', paused_at=s.at))
    return {'code': 'PAUSED'}


def blade_change(s, p):
    v = s.get('vehicle', p['vehicle'])
    b = s.get('blade', p['blade'])
    require(b['vehicle'] == v['id'] and b['id'] != v['blade'] and b['wear'] < b['rated'], '替换刀具无效')
    require(not pending(s, v['id']) and p.get('field_clear') is True, '仍有待确认现场动作', 'STATE_CONFLICT')
    outstanding = orders(s, v['id'])
    require(all(o['status'] != 'active' for o in outstanding), '换刀前须暂停派工', 'STATE_CONFLICT')
    changed = s.put('vehicle', v['id'], dict(v, blade=b['id']))
    s.create('blade_log', p['command_id'], dict(vehicle=v['id'], installed=b['id'], removed=v['blade'], at=s.at,
                                                installed_wear=b['wear'], removed_wear=s.get('blade', v['blade'])['wear'] if v['blade'] else None))
    checks = []
    for o in outstanding:
        try:
            plan(s, changed, s.get('shift', o['shift']), remaining(s, o, o['id'], {}), o['id'])
            checks.append(dict(order=o['id'], code='READY_TO_RESUME'))
        except Rejected as exc:
            s.put('order', o['id'], dict(o, status='blocked', reason=exc.code))
            checks.append(dict(order=o['id'], code=exc.code))
    return {'code': 'BLADE_CHANGED', 'basis': [p['command_id']], 'checks': checks}


def cancel(s, p):
    o = s.get('order', p['order'])
    require(o['status'] in LIVE, '派工状态不允许撤单', 'STATE_CONFLICT')
    s.put('order', o['id'], dict(o, status='cancelled', items=[dict(i, reserved=0) for i in o['items']]))
    return {'code': 'CANCELLED', 'basis': [i['obligation'] for i in o['items']]}
