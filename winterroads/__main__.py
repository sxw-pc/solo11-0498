import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import material, query, road, transfer, work
from .store import Rejected, Store, dump, require, timestamp


OPERATIONS = {}


def register(group, name, handler, kind, field, help_text):
    OPERATIONS[group + ' ' + name] = handler, kind, field, help_text


for group, entries in {
    'road': [
        ('configure',road.configure,'direction','direction','发布路面规则'),
        ('observe',road.observe,'direction','direction','录入现场观测'),
        ('assess',road.assess,'direction','direction','核验双方向通行'),
        ('split',road.split,'direction','direction','登记独立方向拆段'),
        ('inspect',road.inspect,'review','review','关闭或分段签收现场风险复查')],
    'material': [
        ('tank',material.tank,'tank','tank','登记储位'),
        ('receive',material.receive,'batch','batch','接收原料'),
        ('mix',material.mix,'batch','batch','混配并记录投料损耗'),
        ('qc',material.qc,'batch','batch','录入质检或复检'),
        ('load',material.load,'vehicle','vehicle','给车装料'),
        ('return',material.return_material,'vehicle','vehicle','退料并建立新批次'),
        ('freeze',material.freeze,'batch','batch','冻结并追查批次'),
        ('thaw',material.thaw,'batch','batch','凭质检显式解冻')],
    'work': [
        ('vehicle',work.vehicle,'vehicle','vehicle','登记车辆'),
        ('blade',work.blade,'vehicle','vehicle','登记刀具'),
        ('shift-open',work.shift_open,'shift','shift','登记并安排班次'),
        ('shift-close',work.shift_close,'shift','shift','关闭班次'),
        ('dispatch',work.dispatch,'order','order','派发有序路线'),
        ('receipt',work.receipt,'order','order','确认现场实际或补正'),
        ('reconcile',work.reconcile,'reconcile','reconciliation','凭库存证据对账'),
        ('pause',work.pause,'order','order','暂停派工'),
        ('resume',work.resume,'order','order','重新派发剩余义务'),
        ('blade-change',work.blade_change,'vehicle','vehicle','换刀并重验'),
        ('cancel',work.cancel,'order','order','撤单并释放预留'),
        ('handover',transfer.handover,'vehicle','vehicle','双签交接班次')]
}.items():
    for entry in entries:
        register(group, *entry)


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('add_help', False)
        super().__init__(*args, **kwargs)
        self.add_argument('-h', '--help', action='help', help='显示帮助')
        self._positionals.title = '位置参数'
        self._optionals.title = '选项'

    def error(self, message):
        raise Rejected('CLI_USAGE', '命令或参数无效，请使用 --help 查看用法')

    def format_help(self):
        return super().format_help().replace('usage:', '用法:', 1)


def parser():
    root = Parser(prog='python3 -B -m winterroads', description='雪后路面服务交接台')
    root.add_argument('--db', default='winterroads.sqlite', help='SQLite 本地数据库路径')
    commands = root.add_subparsers(dest='command', required=True, metavar='命令')
    commands.add_parser('init', help='初始化或迁移数据库')
    commands.add_parser('verify', help='复算账实和作业义务')
    commands.add_parser('demo', help='运行三组本地演示')
    fixture = commands.add_parser('fixture', help='执行 UTF-8 JSON 命令序列')
    fixture.add_argument('input', metavar='文件')
    show = commands.add_parser('show', help='查询实体、证据、实物与责任')
    show.add_argument('kind', choices=['direction','batch','tank','vehicle','blade','shift','order','review','rework','handover','receipt','reconcile','split'])
    show.add_argument('id', metavar='标识')
    show.add_argument('--effective-at', help='业务有效时点')
    show.add_argument('--known-at', help='已知证据截止')
    show.add_argument('--known-seq', type=int, help='已知提交顺序截止')
    for group, title in [('road','路面与通行'),('material','材料制备及补给'),('work','车辆与班次作业')]:
        sub = commands.add_parser(group, help=title).add_subparsers(dest='action', required=True, metavar='操作')
        for op, (_, _, _, text) in OPERATIONS.items():
            first, name = op.split()
            if first == group:
                node = sub.add_parser(name, help=text, description=text)
                node.add_argument('input', nargs='?', default='-', metavar='JSON文件', help='UTF-8 文件，省略或 - 表示标准输入')
    return root


def payload(path):
    return json.loads(sys.stdin.read() if path == '-' else Path(path).read_text(encoding='utf-8'))


def invoke(store, op, p):
    require(op in OPERATIONS and isinstance(p, dict), '操作名称或 JSON 对象无效')
    handler, kind, field, _ = OPERATIONS[op]
    return store.run(op, p, handler, lambda body: (kind, body[field]))


def run_fixture(store, path):
    rows = []
    for entry in payload(path):
        canonical = dump(entry)
        if 'error' in entry:
            cached = store.db.execute('SELECT result FROM fixture_rejections WHERE entry=?', (canonical,)).fetchone()
            if cached:
                rows.append(json.loads(cached['result']))
                continue
        try:
            result = invoke(store, entry['op'], entry['input'])
        except Rejected as exc:
            if entry.get('error') != exc.code:
                raise
            result = dict(code=exc.code, message=str(exc), command_id=entry['input']['command_id'])
            with store.transaction():
                store.db.execute('INSERT OR IGNORE INTO fixture_rejections VALUES(?,?)', (canonical, dump(result)))
        else:
            require('error' not in entry and entry.get('code', result['code']) == result['code'],
                    '夹具业务结果与预期不同', 'FIXTURE_MISMATCH')
        rows.append(result)
    return rows


def main():
    store = None
    try:
        a = parser().parse_args()
        store = Store(a.db)
        if a.command == 'init':
            result = store.init()
        elif a.command == 'demo':
            store.init()
            base = Path(__file__).resolve().parent.parent / 'fixtures'
            results = {name:run_fixture(store,str(base/(name+'.json'))) for name in ('refit','handover','late-ice')}
            with store.transaction(False):
                result = dict(code='DEMO', version=1, entity='demo', basis=list(results), scenarios=results, audit=query.verify(store))
        else:
            require(store.db.execute('PRAGMA user_version').fetchone()[0] == 1, '请先初始化数据库', 'SCHEMA_VERSION')
            if a.command == 'fixture':
                result = dict(code='FIXTURE_APPLIED', entity=a.input, version=1, basis=run_fixture(store, a.input))
            elif a.command in {'show','verify'}:
                with store.transaction(False):
                    result = query.verify(store) if a.command == 'verify' else query.show(
                        store, a.kind, a.id, timestamp(a.effective_at) if a.effective_at else None,
                        timestamp(a.known_at) if a.known_at else None, a.known_seq)
            else:
                result = invoke(store,a.command+' '+a.action,payload(a.input))
        print(dump(result))
        return int(result['code']=='AUDIT_FAILED' or result.get('audit',{}).get('code')=='AUDIT_FAILED')
    except Rejected as exc:
        print(dump(dict(code=exc.code,message=str(exc))))
    except KeyError as exc:
        print(dump(dict(code='INVALID',message=f'缺少字段 {exc}')))
    except (ValueError, TypeError, AttributeError, OverflowError):
        print(dump(dict(code='INVALID',message='JSON、时点或字段值无效')))
    except OSError:
        print(dump(dict(code='INPUT_IO',message='无法读取本地文件或数据库路径')))
    except sqlite3.Error as exc:
        busy = getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        print(dump(dict(code='DATABASE_BUSY' if busy else 'WRITE_FAILED', message='数据库忙，可重试' if busy else '数据库操作失败，事务未提交')))
    finally:
        if store:
            store.close()
    return 2


if __name__ == '__main__':
    sys.exit(main())
