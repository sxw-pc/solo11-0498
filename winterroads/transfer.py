from . import material, road, work
from .store import Rejected, integer, require


def handover(s, p):
    v = s.get('vehicle', p['vehicle'])
    outgoing, incoming = (s.get('shift', p[key]) for key in ('from_shift','to_shift'))
    require(v['shift'] == outgoing['id'] and outgoing['status'] == 'open' and
            incoming['status'] == 'ready' and incoming['vehicle'] == v['id'] and
            incoming['start_at'] <= s.at < incoming['end_at'], '交接班次状态或窗口不符', 'STATE_CONFLICT')
    require(outgoing['crew'] != incoming['crew'] and p.get('out_signature') == outgoing['crew'] and
            p.get('in_signature') == incoming['crew'], '交接须有双方签认', 'SIGNATURE_REQUIRED')
    require(not work.pending(s, v['id']), '有待核对的实际消耗', 'RECONCILE_REQUIRED')
    given = {k: integer(q, 1) for k,q in p['balances'].items()}
    actual = {b:g for (_,b),(g,_) in material.balances(s, 'vehicle/'+v['id']).items() if g}
    require(given == actual, '签认余量与位置台账不一致', 'BALANCE_DISPUTED')
    s.put('vehicle', v['id'], dict(v, shift=incoming['id']))
    s.put('shift', outgoing['id'], dict(outgoing, status='closed', closed_at=s.at))
    s.put('shift', incoming['id'], dict(incoming, status='open'))
    responsibilities = []
    for o in work.orders(s, v['id']):
        if o['shift'] != outgoing['id']:
            continue
        key = f'{p["command_id"]}/{o["id"]}'
        adopted = []
        released = []
        for i in o['items']:
            try:
                subset = work.remaining(s, dict(o, items=[i]), key, {})
                if not subset:
                    continue
                subset = [dict(part, item=f'{key}/{len(adopted)+n}') for n,part in enumerate(subset,1)]
                adopted = work.plan(s, v, incoming, adopted + subset, o['id'])
            except Rejected as exc:
                released.append(dict(i, reserved=0))
                responsibilities.append(dict(obligation=i['obligation'], order=o['id'], status='released', reason=exc.code))
        old_items = [dict(i,reserved=0) for i in o['items']]
        if not adopted:
            s.put('order', o['id'], dict(o, status='released', reason='HANDOVER_UNAVAILABLE', items=old_items))
            continue
        s.put('order', o['id'], dict(o, status='replaced', successor=key, items=old_items))
        s.create('order', key, dict(o, predecessor=o['id'], shift=incoming['id'], items=adopted,
                                   status='active', reason=None, dispatched_at=s.at, blade=v['blade']))
        responsibilities.extend(dict(obligation=i['obligation'], item=i['item'], order=key, status='inherited') for i in adopted)
        if released:
            detached = key + '/released'
            s.create('order', detached, dict(o, predecessor=o['id'], shift=incoming['id'], items=released,
                                            status='released', reason='HANDOVER_UNAVAILABLE'))
            released_ids = {i['obligation'] for i in released}
            for detail in responsibilities:
                if detail['status'] == 'released' and detail['obligation'] in released_ids:
                    detail['order'] = detached
    promises = []
    for d in s.all('decision'):
        if d.get('responsibility') != outgoing['id'] or not road.commitment_live(d, s.at):
            continue
        current = next(r for r in road.evaluate(s, d['direction'], s.at) if r['direction'] == d['direction'])
        supported = current['state'] == 'single' and current.get('commitment') == d['id']
        can_hold = supported and d['until'] <= incoming['end_at']
        next_owner = incoming['id'] if can_hold else None
        detail = dict(commitment=d['id'], until=d['until'], status='inherited' if can_hold else 'released',
                      reason=None if can_hold else 'SHIFT_WINDOW' if supported else 'EVIDENCE_CHANGED', decision=current)
        promises.append(detail)
        s.put('decision', d['id'], dict(d, responsibility=next_owner))
    result = dict(vehicle=v['id'], from_shift=outgoing['id'], to_shift=incoming['id'], balances=actual,
                  signatures=[p['out_signature'],p['in_signature']], obligations=responsibilities, commitments=promises, at=s.at)
    s.create('handover', p['command_id'], result)
    return dict(result, code='HANDED_OVER', basis=[p['command_id']])
