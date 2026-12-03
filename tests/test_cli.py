import concurrent.futures
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest


PYTHON = sys.executable or shutil.which('python3') or '/usr/local/bin/python3'
ROOT = Path(__file__).resolve().parent.parent


def at(m):
    return f'2026-01-08T{8+m//60:02d}:{m%60:02d}:00Z'


class CLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root/'test.sqlite'
        self.prefix = [PYTHON, '-B', '-m', 'winterroads', '--db', str(self.database)]
        self.call('init')
        self.counter = 0

    def call(self, *args, body=None, error=None):
        cp = subprocess.run(self.prefix+list(args), input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, cwd=ROOT)
        self.assertFalse(cp.stderr, cp.stderr)
        response = json.loads(cp.stdout)
        if error:
            self.assertEqual((cp.returncode,response['code']), (2,error), response)
        else:
            self.assertEqual(cp.returncode, 0, response)
        return response

    def entries(self, name):
        return json.loads((ROOT/'fixtures'/f'{name}.json').read_text(encoding='utf-8'))

    def load(self, name, count=None, start=0):
        path = self.root/'entries.json'
        path.write_text(json.dumps(self.entries(name)[start:count], ensure_ascii=False), encoding='utf-8')
        return self.call('fixture',str(path))['basis']

    def row(self, row, error=None):
        return self.call(*row['op'].split(), body=row['input'], error=error or row.get('error'))

    def change(self, op, minute, version, error=None, **data):
        self.counter += 1
        return self.call(*op.split(), body=dict(command_id=f'test-{self.counter}', actor='测试调度', at=at(minute),
                            received_at=at(minute), expected_version=version, **data), error=error)

    def direction(self, d, effective, known, seq=None):
        extra = [] if seq is None else ['--known-seq',str(seq)]
        data = self.call('show','direction',d,'--effective-at',at(effective),'--known-at',at(known),*extra)
        return next(r for r in data['decisions'] if r['direction']==d),data['history']

    def test_refit_freezes_two_distinct_paths_and_recovers(self):
        entries = self.entries('refit')
        cut = next(i+1 for i,r in enumerate(entries) if r.get('code')=='QC_FAILED')
        rows = self.load('refit',cut)
        self.assertEqual(rows[5]['salt'],'1800')
        state = self.call('show','batch','工批')
        self.assertEqual(state['data']['status'],'frozen')
        self.assertEqual(sum(r['available'] for r in state['stock']),0)
        self.assertEqual(next(r for r in state['stock'] if r['location']=='tank/工批罐')['grams'],7000)
        self.assertEqual(next(r for r in state['stock'] if r['location']=='vehicle/桥车')['grams'],1000)
        self.assertEqual([r['grams'] for r in state['receipts']],[600])
        blocked = self.call('show','order','桥撒')['data']
        self.assertEqual((blocked['status'],blocked['items'][0]['reserved']),('blocked',0))
        self.assertEqual(self.direction('盐桥',7,7)[0]['state'],'normal')
        self.assertEqual(self.direction('盐桥',8,8)[0]['reasons'],['REVIEW_OPEN'])
        self.load('refit',start=cut)
        self.assertEqual(self.direction('盐桥',15,16)[0]['state'],'normal')
        self.assertEqual(self.call('show','order','桥新撒')['data']['status'],'completed')
        ret = self.call('show','batch','桥退')
        self.assertEqual((ret['data']['parents'], ret['stock'][0]['available']),(['工批'],1000))
        self.assertEqual(self.call('verify')['errors'],[])

    def test_handover_fault_and_dispute_roll_back_then_exact_inheritance(self):
        entries = self.entries('handover')
        cut = next(i for i,row in enumerate(entries) if row['op']=='work handover')
        rows = self.load('handover',cut)
        self.assertEqual(rows[12],rows[13])
        self.row(entries[cut])
        with sqlite3.connect(self.database) as db:
            db.execute("""CREATE TRIGGER fail_after_transfer BEFORE INSERT ON revisions
                WHEN NEW.kind='handover' BEGIN SELECT RAISE(ABORT,'验证回滚'); END""")
        self.row(entries[cut+1], 'WRITE_FAILED')
        self.assertEqual(self.call('show','vehicle','交班车')['data']['shift'],'白班')
        self.assertEqual(self.call('show','shift','晚班')['data']['status'],'ready')
        self.assertEqual(self.direction('接班乙',15,15)[0]['state'],'closed')
        self.assertEqual(self.direction('接班甲',15,15)[0]['state'],'single')
        with sqlite3.connect(self.database) as db:
            db.execute('DROP TRIGGER fail_after_transfer')
        result = self.row(entries[cut+1])
        self.assertEqual(result['balances'],{'交班料':600})
        self.assertEqual([i['obligation'] for i in result['obligations']],['连续/2'])
        self.assertEqual(result['commitments'][0]['status'],'inherited')
        self.assertEqual(result,self.row(entries[cut+1]))
        self.row(entries[cut+2])
        self.assertEqual(self.direction('接班甲',30,30)[0]['state'],'closed')
        self.assertEqual(self.direction('接班乙',19,19)[0]['state'],'normal')
        self.assertEqual(self.call('show','shift','白班')['data']['consumed'],1)
        self.assertEqual(self.call('show','shift','晚班')['data']['consumed'],1)
        audit=self.call('verify')
        self.assertEqual(sum(i['clear']['confirmed_m'] for i in audit['services']),200)

    def test_late_ice_effective_and_known_at_boundaries(self):
        rows = self.load('late-ice')
        self.assertEqual(rows[2]['code'],'RULE_OVERLAP')
        original,history = self.direction('冷路',5,8)
        self.assertEqual(original['state'],'normal')
        self.assertEqual(len(history['rule']),2)
        self.assertEqual(self.direction('冷路',3,8)[0]['reasons'],['NARROW','SNOW'])
        disputed,_ = self.direction('冷路',5,9)
        self.assertEqual(disputed['state'],'closed')
        self.assertEqual([c['end'] for c in disputed['coverage'] if c['objections']],[20])
        self.assertEqual(self.direction('冷路',5,9,rows[9]['seq'])[0]['state'],'normal')
        self.assertEqual(self.direction('冷路',13,13)[0]['state'],'normal')
        self.assertEqual(self.call('show','rework','冰情异议')['data']['status'],'completed')
        self.assertEqual(self.direction('冷路',59,59)[0]['state'],'normal')
        self.assertEqual(self.direction('冷路',60,60)[0]['state'],'closed')
        self.assertNotEqual(self.direction('冷路',59,59)[0]['rule'],self.direction('冷路',60,60)[0]['rule'])
        self.assertEqual(self.call('verify')['errors'],[])

    def test_concurrent_claims_and_mismatched_replay(self):
        self.load('late-ice',6)
        self.change('work vehicle',0,0,vehicle='竞车',capacity=2000)
        self.change('work blade',0,1,vehicle='竞车',blade='竞刀',rated=350,wear_per_pass=20)
        self.change('work shift-open',0,0,vehicle='竞车',shift='竞班',crew='竞员',end_at=at(60),budget=60)
        row = self.entries('late-ice')[6]['input']
        rival = dict(row,command_id='rival',vehicle='竞车',shift='竞班',order='竞单')
        def attempt(p):
            cp = subprocess.run(self.prefix+['work','dispatch'],input=json.dumps(p),capture_output=True,text=True,cwd=ROOT)
            return json.loads(cp.stdout)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(attempt,[row,rival]))
        self.assertEqual({r['code'] for r in responses},{'DISPATCHED','OCCUPIED'})
        winner = row if responses[0]['code']=='DISPATCHED' else rival
        self.assertEqual(attempt(winner)['code'],'DISPATCHED')
        self.assertEqual(attempt(dict(winner,actor='别人'))['code'],'COMMAND_CONFLICT')
        self.assertEqual(self.call('verify')['errors'],[])

    def test_partial_reconciliation_and_correction_conserve_stock_time_and_coverage(self):
        rows = self.entries('handover')
        self.load('handover',12)
        fact = dict(rows[12]['input'], command_id='部分', end=50, spread='partial', grams=1100, minutes=2)
        first = self.call('work','receipt',body=fact)
        self.assertEqual(first['code'],'RECONCILE_PENDING')
        self.assertEqual(self.call('work','receipt',body=fact),first)
        self.assertEqual(self.call('show','vehicle','交班车')['stock'][0]['grams'],1000)
        self.change('work resume',9,2,order='连续',new_order='恢复',error='RECONCILE_REQUIRED')
        settle = self.change('work reconcile',9,1,reconciliation='部分',proof='补登调拨凭证',
                             confirmed_by='盘点员',verified_before_use=1350)
        self.assertEqual(settle['code'],'RECONCILED')
        self.assertEqual(self.call('show','vehicle','交班车')['stock'][0]['grams'],250)
        correction = dict(fact, command_id='更正', supersedes='部分', expected_version=3, grams=1050, minutes=1)
        self.assertEqual(self.call('work','receipt',body=correction)['code'],'RECEIPT_RECORDED')
        self.assertEqual(self.call('show','shift','白班')['data']['consumed'],1)
        self.assertEqual(self.call('show','vehicle','交班车')['stock'][0]['grams'],300)
        result = self.change('work resume',10,4,order='连续',new_order='恢复',replacements={'连续/1':{'grams':100}})
        self.assertEqual([(i['start'],i['end'],i['clear_needed'],i['spread_needed']) for i in result['items']],
                         [(0,50,False,True),(50,100,True,True),(0,100,True,False)])
        audit = self.call('verify')
        self.assertEqual(audit['errors'],[])
        self.assertEqual(audit['services'][0]['clear']['confirmed_m'],50)
        common = dict(order='恢复',start_at=at(11),end_at=at(12),minutes=1)
        self.change('work receipt',12,1,**common,item='恢复/1',start=0,end=50,
                    spread='success',batch='交班料',grams=50)
        self.change('work receipt',14,2,**dict(common,start_at=at(13),end_at=at(14)),item='恢复/2',start=50,end=100,
                    spread='success',batch='交班料',grams=50,clear='success',passes=1,width=240,snow=0,ice=False)
        self.change('work receipt',16,3,**dict(common,start_at=at(15),end_at=at(16)),item='恢复/3',start=0,end=100,
                    clear='success',passes=1,width=310,snow=0,ice=False)
        self.assertEqual(self.call('show','order','恢复')['data']['status'],'completed')
        self.assertEqual(self.call('show','vehicle','交班车')['stock'][0]['grams'],200)
        audit = self.call('verify')
        self.assertEqual(audit['errors'],[])
        self.assertEqual(sum(i['clear']['confirmed_m'] for i in audit['services']),200)


    def test_centerline_corridor_issue_review_withdrawal_and_reissue(self):
        rows = self.load('centerline')
        # 两段直接相接：逐段净宽达标但分界处无法横移，不能签发
        decision,_ = self.direction('甲向',5,5)
        self.assertEqual((decision['state'],decision['reasons']),('closed',['NO_CENTERLINE']))
        # 中间留 10 米连续净空：签发过渡中心线
        decision,_ = self.direction('乙向',9,9)
        self.assertEqual(decision['state'],'single')
        self.assertEqual(decision['line']['points'],[[0,150],[45,150],[55,650],[100,700]])
        self.assertEqual(decision['until'],'2026-01-08T09:00:00.000000+00:00')
        # 中间净空缩短到 5 米：横移超限，不能签发
        decision,_ = self.direction('丙向',13,13)
        self.assertEqual((decision['state'],decision['reasons']),('closed',['NO_CENTERLINE']))
        # 最新证据没给净空位置：不能借用较早位置，也不能用标量宽度猜
        decision,_ = self.direction('戊向',17,17)
        self.assertEqual(decision['state'],'closed')
        self.assertIn('NO_CENTERLINE',decision['reasons'])
        # 同刻净空位置相互矛盾：不能拼成更宽的带
        decision,_ = self.direction('戊向',21,21)
        self.assertEqual(decision['state'],'closed')
        self.assertIn('CONFLICTING_EVIDENCE',decision['reasons'])
        # 首发：贴近约定路缘的可行走廊中取有余量的线，横向 150 厘米直行
        issued,_ = self.direction('丁向',15,15)
        self.assertEqual(issued['state'],'single')
        self.assertEqual(issued['line']['points'],[[0,150],[100,150]])
        commitment = 'centerline-20/丁向'
        # 巡测只剩 [0,300]：原线仍可走，承诺照常维持
        maintained,_ = self.direction('丁向',17,17)
        self.assertEqual(maintained['state'],'single')
        self.assertEqual(maintained['commitment'],commitment)
        self.assertEqual(maintained['until'],'2026-01-08T09:00:00.000000+00:00')
        # 巡测只剩 [500,900]：即使仍有可行线，原 150 厘米承诺必须撤回并指出区间
        reviewed = next(d for d in rows[23]['decisions'] if d['direction']=='丁向')
        self.assertEqual(reviewed['state'],'closed')
        self.assertEqual(reviewed['withdrawal']['commitment'],commitment)
        self.assertEqual(reviewed['withdrawal']['line']['points'],[[0,150],[100,150]])
        self.assertEqual(reviewed['withdrawal']['spans'],[{'start':0,'end':100}])
        # 双带恢复但旧承诺已撤：不到原截止时间也必须明确申请新承诺
        quiet,_ = self.direction('丁向',21,21)
        self.assertEqual(quiet['state'],'closed')
        self.assertIn('NO_ACTIVE_COMMITMENT',quiet['reasons'])
        reissued,history = self.direction('丁向',22,22)
        self.assertEqual(reissued['state'],'single')
        self.assertEqual(reissued['line']['points'],[[0,150],[100,150]])
        # 撤回留痕：原承诺与复核记录都在，再签是全新承诺而非维持旧线
        records = {d['id']:d for d in history['decision']}
        self.assertEqual(records[commitment]['withdrawn_at'],'2026-01-08T08:19:00.000000+00:00')
        self.assertEqual(records[commitment]['withdrawn_by'],'centerline-24')
        self.assertEqual(records[commitment]['unmaintainable'],[{'start':0,'end':100}])
        self.assertEqual(records['centerline-24/丁向']['withdrawal']['commitment'],commitment)
        self.assertEqual(records['centerline-27/丁向']['state'],'single')
        self.assertIsNone(records['centerline-27/丁向']['commitment'])
        self.assertEqual(records['centerline-27/丁向']['until'],'2026-01-08T09:30:00.000000+00:00')
        # 按复核前的业务时点和知晓截止回看，仍是原线
        lookback,_ = self.direction('丁向',15,15)
        self.assertEqual(lookback['state'],'single')
        self.assertEqual(lookback['line']['points'],[[0,150],[100,150]])
        # 有效回执生成的道路证据带上净空位置
        _,history = self.direction('甲向',5,5)
        bands = {e['id']:e.get('bands') for e in history['evidence']}
        self.assertEqual(bands['centerline-6'],[[0,300]])
        self.assertEqual(bands['centerline-7'],[[500,900]])
        # 错带回执整笔退回：不扣班次分钟、不改刀耗、不留证据
        self.assertEqual(self.call('show','blade','除雪刀')['data']['wear'],30)
        self.assertEqual(self.call('show','shift','清雪班')['data']['consumed'],3)
        evidence = self.direction('丁向',22,22)[1]['evidence']
        self.assertEqual([e['source'] for e in evidence],['observation']*4)
        # 原命令重交拿回原回执
        self.assertEqual(rows[37],rows[19])
        self.assertEqual(self.row(self.entries('centerline')[19]),rows[19])
        # verify 复算新旧道路裁决
        audit = self.call('verify')
        self.assertEqual(audit['errors'],[])
        self.assertEqual(len(audit['decisions']),10)
        self.assertTrue(all(d['matches'] for d in audit['decisions']))

    def test_invalid_input_and_missing_evidence(self):
        self.call('road','configure',body={},error='INVALID')
        self.load('late-ice',2)
        direction,_ = self.direction('冷路',0,0)
        self.assertEqual(direction['reasons'],['INSUFFICIENT_EVIDENCE'])
        self.change('road observe',5,2,direction='冷路',start=0,end=101,width=300,snow=0,ice=False,error='INVALID')
        self.assertEqual(self.direction('冷路',5,5)[1]['evidence'],[])

    def test_mix_rollback_pending_and_frozen_late_receipt(self):
        self.load('refit',5)
        mix = self.entries('refit')[5]['input']
        wrong = dict(mix, inputs=[mix['inputs'][0],dict(batch='工批水',grams=8001)])
        self.call('material','mix',body=wrong,error='STOCK_SHORT')
        self.assertEqual(self.call('show','batch','工批盐')['stock'][0]['grams'],2000)
        first = self.call('material','mix',body=mix)
        self.assertEqual((first['grams'],first['salt']),(9000,'1800'))
        self.assertEqual(self.call('show','tank','工批罐')['stock'][0]['available'],0)
        self.load('refit',22,start=6)
        freeze = self.change('material freeze',5,2,batch='工批')
        self.assertEqual(freeze['basis'],[])
        fact = self.change('work receipt',7,2,order='盐撒',item='盐撒/1',start=0,end=100,
                           start_at=at(4),end_at=at(5),minutes=1,spread='success',batch='工批',grams=200)
        self.assertFalse(fact['violation'])
        self.assertEqual(len(fact['basis']),2)
        fact = self.change('work receipt',9,2,order='桥撒',item='桥撒/1',start=0,end=100,
                           start_at=at(7),end_at=at(8),minutes=1,spread='success',batch='工批',grams=150)
        self.assertTrue(fact['violation'])
        self.assertEqual(self.call('show','vehicle','桥车')['stock'][0]['grams'],850)
        self.assertEqual(len(self.call('show','batch','工批')['reviews']),2)
        self.assertEqual(self.call('verify')['errors'],[])

    def test_route_prediction_stock_and_blade_swap(self):
        self.load('handover',11)
        raw = self.entries('handover')[11]['input']
        original = raw['items']
        self.call('work','dispatch',body=dict(raw, items=list(reversed(original))),error='DISCONNECTED')
        self.call('work','dispatch',body=dict(raw, items=[original[0],dict(original[1],target_width=340)]),error='BLADE_LIMIT')
        self.call('work','dispatch',body=dict(raw, items=[dict(original[0],grams=1001),original[1]]),error='STOCK_SHORT')
        self.call('work','dispatch',body=raw)
        self.change('work blade',5,4,vehicle='交班车',blade='宽刀',rated=400,wear_per_pass=5)
        self.change('work blade-change',6,4,vehicle='交班车',blade='宽刀',field_clear=True,error='STATE_CONFLICT')
        self.change('work pause',6,1,order='连续',field_clear=True)
        changed = self.change('work blade-change',6,4,vehicle='交班车',blade='宽刀',field_clear=True)
        self.assertEqual(changed['checks'][0]['code'],'READY_TO_RESUME')
        self.change('work resume',7,2,order='连续',new_order='换刀后')
        fact = self.change('work receipt',10,1,order='换刀后',item='换刀后/1',start=0,end=100,
                           start_at=at(8),end_at=at(9),minutes=11,clear='success',passes=1,width=360,snow=0,ice=False)
        self.assertEqual(fact['reason'],'SHIFT_OVERUSE')
        self.assertEqual(self.call('show','blade','宽刀')['data']['wear'],5)
        self.assertEqual(self.call('show','order','换刀后')['data']['status'],'blocked')
        self.change('work cancel',11,2,order='换刀后')
        self.assertEqual(self.call('show','vehicle','交班车')['stock'][0]['reserved'],0)
        self.assertEqual(self.call('verify')['errors'],[])

    def test_observation_conflict_and_expiry(self):
        self.load('late-ice',2)
        span = dict(direction='冷路',start=0,end=100,width=350,snow=0,ice=False,sample_at=at(5))
        self.change('road observe',5,2,**span)
        adverse = self.change('road observe',6,2,**dict(span,start=50,ice=True))
        decision,_ = self.direction('冷路',6,6)
        self.assertEqual(decision['coverage'][0]['reasons'],[])
        self.assertIn('CONFLICTING_EVIDENCE',decision['coverage'][1]['reasons'])
        self.assertEqual(len(adverse['basis']),2)
        self.change('road observe',7,2,**dict(span,sample_at=at(7)))
        self.assertEqual(self.direction('冷路',7,7)[0]['state'],'normal')
        self.assertEqual(self.direction('冷路',127,127)[0]['reasons'],['EVIDENCE_EXPIRED'])

    def test_demo_from_empty_and_rerun(self):
        self.database.unlink()
        first = self.call('demo')
        self.assertEqual(first,self.call('demo'))
        self.assertEqual(first['audit']['code'],'VERIFIED')
        self.assertEqual(len(first['audit']['decisions']),5)

    def test_independent_domain_fixtures(self):
        road = self.load('roads-only')
        self.assertEqual((road[2]['code'],road[4]['decisions'][0]['state'],road[6]['decisions'][0]['state']),
                         ('RULE_OVERLAP','normal','closed'))
        material = self.load('materials-only')
        self.assertEqual([r['code'] for r in material[-4:]],['QC_FAILED','STATE_CONFLICT','QC_PASSED','THAWED'])
        self.assertEqual(self.call('show','batch','独立料')['stock'][0]['available'],9000)
        work = self.load('work-only')
        self.assertEqual(work[4]['code'],'BLADE_LIMIT')
        self.assertEqual(self.call('show','order','独立单')['data']['status'],'completed')
        self.assertEqual(self.call('verify')['errors'],[])

    def test_handover_budget_releases_work_and_preserves_evidenced_passage(self):
        rows = self.entries('handover')
        self.load('handover',10)
        short = dict(rows[10]['input'],budget=9)
        self.row(dict(rows[10],input=short))
        self.load('handover',15,start=11)
        valid = rows[16]
        self.row(dict(valid,input=dict(valid['input'],in_signature='')), 'SIGNATURE_REQUIRED')
        result = self.row(valid)
        self.assertEqual([(i['obligation'],i['reason']) for i in result['obligations']],[('连续/2','TIME_BUDGET')])
        self.assertEqual(result['commitments'][0]['status'],'inherited')
        self.assertEqual(self.call('show','order','连续')['data']['status'],'released')
        self.assertEqual(self.direction('接班甲',16,16)[0]['state'],'single')
        remaining = self.change('work resume',16,3,order='连续',new_order='补定剩余',replacements={'连续/2':{'minutes':9}})
        self.assertEqual([i['obligation'] for i in remaining['items']],['连续/2'])
        self.assertEqual(self.call('verify')['errors'],[])
