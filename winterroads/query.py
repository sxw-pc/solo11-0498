import json
from collections import defaultdict
from fractions import Fraction

from . import material, road, work
from .store import require


def inventory(s, location=None, batch=None):
    rows = []
    for (loc, key), (grams, salt) in sorted(material.balances(s, location, batch).items()):
        b = s.get('batch', key)
        reserved = material.reserved(s, loc.split('/', 1)[1], key) if loc.startswith('vehicle/') else 0
        rows.append(dict(location=loc, batch=key, grams=grams, salt=str(salt), reserved=reserved,
                         available=max(0, grams-reserved) if b['status'] == 'released' else 0))
    return rows


def show(s, kind, key, at=None, known=None, cutoff=None):
    if kind == 'direction':
        latest = s.db.execute('SELECT MAX(happened) FROM commands WHERE received<=? AND seq<=?',
                             (known or '\uffff', cutoff if cutoff is not None else 2**63-1)).fetchone()[0]
        at = at or latest
        require(at, '没有可查询的业务时点', 'NOT_FOUND')
        decisions = road.evaluate(s, key, at, known, cutoff)
        entity = next(d for d in s.all(kind, known, cutoff) if d['id'] == key)
        history = {}
        history['rule'] = [r for r in s.all('rule', known, cutoff) if r['direction'] == key]
        history['decision'] = [r for r in s.all('decision', known, cutoff) if r['direction'] == key]
        for k in ('evidence', 'review', 'objection', 'rework'):
            history[k] = road.view_rows(s, key, k, known, cutoff)
        history['acceptance'] = [r for r in s.all('acceptance', known, cutoff)
                                 if r['evidence'] in {e['id'] for e in history['evidence']}]
        return dict(code='SHOWN', entity=key, version=entity['version'], effective_at=at, known_at=known, known_seq=cutoff,
                    data=entity, decisions=decisions, history=history,
                    basis=sorted({e for r in decisions for c in r['coverage'] for e in c['evidence']}))
    require(at is None and known is None and cutoff is None, '时态参数仅适用于道路查询')
    entity = s.get(kind, key)
    result = dict(code='SHOWN', entity=key, version=entity['version'], data=entity, basis=[])
    if kind == 'batch':
        result.update(stock=inventory(s, batch=key), descendants=sorted(material.descendants(s, key)-{key}),
                      qc=[q for q in s.all('qc') if q['batch'] == key], thaws=[r for r in s.all('thaw') if r['batch'] == key],
                      receipts=[r for r in s.all('receipt') if r['batch'] == key],
                      allocations=[r for r in s.all('allocation') if r['batch'] == key],
                      orders=[o for o in s.all('order') if any(i['batch'] == key for i in o['items'])],
                      reviews=[r for r in s.all('review') if r['id'].startswith('材料/'+key+'/')])
        result['basis'] = entity['parents']
    if kind in {'vehicle','tank'}:
        result['stock'] = inventory(s, location=f'{kind}/{key}')
    if kind in {'vehicle','shift'}:
        result['handovers'] = [h for h in s.all('handover') if key in (h['vehicle'],h['from_shift'],h['to_shift'])]
        result['orders'] = [o for o in s.all('order') if o[kind] == key]
        if kind == 'vehicle':
            result['blade_history'] = [r for r in s.all('blade_log') if r['vehicle'] == key]
            result['blade'] = s.get('blade', entity['blade']) if entity['blade'] else None
            result['reconciliations'] = work.pending(s, key)
            result['effective_blade_width'] = max(0, result['blade']['rated'] - result['blade']['wear']) if result['blade'] else 0
        else:
            result['remaining_minutes'] = work.available(s, entity, at or s.db.execute('SELECT MAX(happened) FROM commands').fetchone()[0])
            result['commitments'] = [r for r in s.all('decision') if r.get('responsibility') == key]
    if kind == 'order':
        items = entity['items']
        result['receipts'] = [r for r in s.all('receipt') if r['order'] == key]
        result['obligations'] = [dict(obligation=i['obligation'], item=i['item'],
                                  remaining_clear=work.gaps(s,i,'clear') if i['clear_needed'] else [],
                                  remaining_spread=work.gaps(s,i,'spread') if i['spread_needed'] else []) for i in items]
        result['basis'] = [i['rule'] for i in items]
    return result


def verify(s):
    errors = []
    event_projection = {}
    for revision in s.db.execute('SELECT * FROM revisions ORDER BY seq,version,kind,id'):
        key = revision['kind'], revision['id']
        old = event_projection.get(key)
        if revision['version'] != (old['version'] + 1 if old else 1):
            errors.append(dict(code='REVISION_GAP', entity=key))
        event_projection[key] = dict(revision)
    snapshot = {(r['kind'],r['id']):dict(r) for r in s.db.execute('SELECT * FROM entities')}
    if event_projection != snapshot:
        errors.append(dict(code='PROJECTION_MISMATCH'))
    totals = defaultdict(lambda: defaultdict(lambda: [0, Fraction()]))
    groups = defaultdict(lambda: [0, Fraction()])
    running = defaultdict(lambda: [0, Fraction()])
    receipt_postings = defaultdict(list)
    for m in s.db.execute('SELECT * FROM stock_moves ORDER BY seq,line'):
        salt = Fraction(m['salt'])
        position_key = m['location'], m['batch']
        current = running[position_key]
        current[0] += m['grams']
        current[1] += salt
        if not 0 <= current[1] <= current[0]:
            errors.append(dict(code='NEGATIVE_FLOW_BALANCE', seq=m['seq'], line=m['line']))
        pair = totals[position_key][m['reason']]
        pair[0] += m['grams']
        pair[1] += salt
        if m['reason'] in {'spread_use','receipt_reverse'}:
            receipt_postings[m['reference'],m['reason']].append((m['location'],m['batch'],m['grams'],salt))
        if m['reason'] in {'load_in','load_out','return_in','return_out','mix_input','mix_output'}:
            group = groups[m['seq'],m['reference']]
            group[0] += m['grams']
            group[1] += salt
    for (seq,key), (g,salt) in groups.items():
        b = s.get('batch', key, True)
        lost = (b['loss'],Fraction(b['loss_salt'])) if b and b['kind'] == 'mix' and (g or salt) else (0,Fraction())
        if (g+lost[0], salt+lost[1]) != (0,0):
            errors.append(dict(code='TRANSFER_IMBALANCE', seq=seq, reference=key))
    for r in s.all('receipt'):
        mass = r['grams'] if r['settled'] else 0
        salt = Fraction(r['salt_used'])
        location = 'vehicle/' + r['vehicle']
        expected_use = [(location,r['batch'],-mass,-salt)] if mass else []
        expected_reverse = [(location,r['batch'],mass,salt)] if mass and r.get('superseded_by') else []
        if (receipt_postings.pop((r['id'],'spread_use'), []) != expected_use or
                receipt_postings.pop((r['id'],'receipt_reverse'), []) != expected_reverse):
            errors.append(dict(code='RECEIPT_STOCK_MISMATCH', entity=r['id']))
    if receipt_postings:
        errors.append(dict(code='UNREFERENCED_RECEIPT_POSTINGS', entities=sorted(receipt_postings)))
    positions = inventory(s)
    for p in positions:
        grouped = totals[p['location'],p['batch']]
        p['flows'] = {k:dict(grams=g,salt=str(salt)) for k,(g,salt) in grouped.items()}
        if not 0 <= Fraction(p['salt']) <= p['grams'] or p['reserved'] > p['grams']:
            errors.append(dict(code='POSITION_IMBALANCE', position=p))
    for e in s.all('acceptance'):
        evidence, rule = s.get('evidence', e['evidence']), s.get('rule', e['rule'])
        if not road.compliant(evidence, rule) or not rule['valid_from'] <= evidence['sample_at'] or (
                rule['valid_until'] and evidence['sample_at'] >= rule['valid_until']):
            errors.append(dict(code='ACCEPTANCE_MISMATCH', entity=e['id']))
    decisions = []
    for row in s.db.execute("SELECT * FROM commands WHERE operation='road assess' ORDER BY seq"):
        payload = json.loads(row['payload'])
        original = json.loads(row['result'])['decisions']
        rebuilt = road.evaluate(s, payload['direction'], payload.get('effective_at', row['happened']),
                                row['received'], row['seq']-1, payload.get('until_at'))
        decisions.append(dict(seq=row['seq'], direction=payload['direction'], matches=original == rebuilt))
        if original != rebuilt:
            errors.append(dict(code='DECISION_MISMATCH', seq=row['seq']))
    services = []
    for i in s.all('obligation'):
        span = i['end'] - i['start']
        metrics = {'obligation':i['id']}
        for tag in ('clear','spread'):
            length = span if i[tag+'_needed'] else 0
            remaining = sum(g['end']-g['start'] for g in work.gaps(s, i, tag)) if length else 0
            metrics[tag] = dict(assigned_m=length, confirmed_m=length-remaining, remaining_m=remaining)
        services.append(metrics)
    direction_coverage = []
    roots = [d for d in s.all('direction') if not d.get('split_from')]
    for root_d in roots:
        members = [root_d['id']] + [d['id'] for d in s.all('direction') if d.get('split_from') == root_d['id']]
        spans = [r for r in s.all('receipt') if r['direction'] in members and
                 r['clear'] == 'success' and not r.get('superseded_by')]
        merged = []
        for r in sorted(spans, key=lambda r: (r['start'], r['end'])):
            if merged and r['start'] <= merged[-1]['end']:
                merged[-1]['end'] = max(merged[-1]['end'], r['end'])
            else:
                merged.append(dict(start=r['start'], end=r['end']))
        entry = dict(direction=root_d['id'], members=members, spans=merged,
                     confirmed_m=sum(r['end'] - r['start'] for r in merged))
        entry['by_direction'] = {}
        for member in members:
            mapped = road.view_rows(s, member, 'evidence')
            clear_ids = {r.get('evidence') for r in spans}
            local = [dict(start=e['start'], end=e['end']) for e in mapped if e['id'] in clear_ids]
            local_merged = []
            for span in sorted(local, key=lambda span: (span['start'], span['end'])):
                if local_merged and span['start'] <= local_merged[-1]['end']:
                    local_merged[-1]['end'] = max(local_merged[-1]['end'], span['end'])
                else:
                    local_merged.append(span)
            entry['by_direction'][member] = dict(spans=local_merged,
                                                 confirmed_m=sum(span['end'] - span['start'] for span in local_merged))
        direction_coverage.append(entry)
    for shift in s.all('shift'):
        actual = sum(r['minutes'] for r in s.all('receipt') if r['shift'] == shift['id'] and not r.get('superseded_by'))
        if actual != shift['consumed']:
            errors.append(dict(code='SHIFT_IMBALANCE', entity=shift['id']))
    return dict(code='VERIFIED' if not errors else 'AUDIT_FAILED', entity='ledger', version=1,
                basis=['revisions','stock_moves','receipt','rule'], positions=positions, services=services, decisions=decisions, direction_coverage=direction_coverage,
                pending=[r for r in s.all('reconcile') if r['status']=='pending'], errors=errors)
