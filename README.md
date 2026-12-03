# 雪后路面服务交接台

本地台账服务供道路养护调度、材料制备与车组交接使用。样例中的道路、人员、规则和材料规格均为虚构。需要 Python 3.11 或更高版本，使用 SQLite 和 Python 标准库。

```sh
python3 -B -m winterroads --help
python3 -B -m winterroads work --help
python3 -B -m winterroads --db /tmp/雪后台账.sqlite init
python3 -B -m winterroads --db /tmp/雪后台账.sqlite demo
python3 -B -m winterroads --db /tmp/雪后台账.sqlite verify
python3 -B -m unittest
```

`init` 按 SQLite schema 版本事务化初始化，可重跑。`demo` 加载三份本地夹具并核验库存、道路决定和作业义务。对同一个库重跑返回原命令回执。`fixture 文件` 逐条提交命令，每条格式为 `{"op":"road observe","input":{…}}`，可附 `code` 校验成功业务码或 `error` 校验预期拒绝。夹具会记住已验证的预期拒绝，便于后续步骤完成后再次执行。每个场景也可以用单独的新库执行。

| 夹具 | 可观测结果 |
| --- | --- |
| `fixtures/refit.json` | 合格复检、材料禁用拒绝、不合格冻结、已撒区间复查、待撒路线换料恢复、隔离退料复验 |
| `fixtures/handover.json` | 连续路线、同一回执重送、余量争议拒绝、双签接续、原通行承诺截止 |
| `fixtures/late-ice.json` | 规则交界与重叠拒绝、迟到旧雪、验收异议封闭、局部复作恢复 |
| `fixtures/centerline.json` | 横移受限中心线签发与过渡线、相接净空拒签、错带回执整笔退回、承诺维持与撤回留痕、撤后明确再签 |

## 写入协议与单位

在操作后附 UTF-8 JSON 文件路径，省略路径时读取标准输入。每个 JSON 对象共有 `command_id`（唯一命令号）、`actor`（操作者）、`expected_version`（主实体期望版本，新建用 `0`）、`at`（业务时刻）。`received_at` 可提供显式台账收到时间，缺省取系统 UTC。`versions` 可加上 `{"kind/id":版本}` 检查关联实体版本。输出 `code`、`entity`、`version`、`basis` 和 `seq`。命令重送沿用原命令号和全部原字段。修改字段时改用新命令号，版本以 `show` 为准。

时刻用带偏移的 ISO 8601，入库统一为 UTC。时点区间和里程区间均包含起点。距离和区间端点为米，宽度、残雪厚度及磨耗为厘米，物料为克，浓度为万分数，班次和作业耗时为整数分钟。盐量用精确分数字符串表示。`sample_at` 默认为 `at`，显式指定可记录迟到证据。指定 `--known-seq` 可在多个事件具有相同收到时刻时精确定位提交边界。

可分别运行 `fixtures/roads-only.json`、`fixtures/materials-only.json`、`fixtures/work-only.json`，独立验收规则和证据、制备与放行、纯清雪作业。

### 道路命令输入

以下各行列出公共字段之外的最小字段。发布带配对或前向接续的多个新方向时，在顶层提供主 `direction`，并在 `directions` 中逐项提供完整规则。

| 命令 | 字段 |
| --- | --- |
| `road configure` | `direction, length, physical_width, single_width, normal_width, max_snow, evidence_minutes, allowed_materials, valid_from`。可选 `valid_until, retest_minutes, next, pair, group, service, priority, max_shift`。主实体为方向。 |
| `road observe` | `direction, start, end, width, snow, ice`。可选 `observation, sample_at, acceptance, supersedes, bands`。主实体为方向。 |
| `road assess` | `direction`。可选 `effective_at, until_at, shift`，分别指定核验时点、单向承诺请求截止、承诺责任班次。主实体为方向。 |
| `road inspect` | `review, evidence`。主实体为复查单。 |

证据按区间分段，优先比较采样时点。同一时点不同测量值阻断重叠部分，材料风险阻断至现场闭单。验收引用在原规则复测窗内生成异议与复作业。单向承诺截止由请求、规则和证据的最早失效点决定。

`max_shift` 为每前进一米允许横移的厘米数。配置该上限的方向进入共享路面单向裁决时，须存在一条中心线：每个证据分区内为一段直线，整段 `single_width` 车宽落在该分区同一条净空带内（可刚好贴边），相邻分区交界接到同一横向位置，且每段横移不超过该段长度允许的量；无可行线时该方向不参与单向排序。未配置的方向和旧库按原有规则办理。`bands` 为该方向横向坐标（路缘为零点、厘米计）的净空带列表，每条带贯通本段，端点不得超出实体路宽，重叠或相接的带合并后最宽连续带须与 `width` 相符。最新证据未给净空位置时不借用较早位置、不按标量宽度猜测；同刻位置相互矛盾时不拼成更宽的带。承诺复核时原线不能维持即撤回并留痕，不给原通知换线；重新放行须明确申请新承诺。

### 材料命令输入

| 命令 | 字段 |
| --- | --- |
| `material tank` | `tank, capacity`，可选 `isolated`。主实体为储位。 |
| `material receive` | `batch, category`（`salt` 或 `water`）、`grams, salt`。主实体为批次。 |
| `material mix` | `batch, tank, category, inputs`（每项 `batch, grams`）、`loss, min_concentration, max_concentration, tolerance`。主实体为新批次。 |
| `material qc` | `batch, concentration`，可选 `sample_at, qc`。主实体为批次。 |
| `material load` | `batch, tank, vehicle, grams, directions`。主实体为车辆。 |
| `material return` | `batch, vehicle, grams, tank, return_batch`。主实体为车辆。 |
| `material freeze` | `batch`。主实体为批次。 |
| `material thaw` | `batch, qc`。主实体为批次。 |

原料与产量通过投料、产出和损耗相连。成品状态为 `pending` → `released`，冻结后为 `frozen` → 新合格质检 → 显式解冻 → `released`。车罐预留影响可分配量，账面实物随装车、撒布及退料流动。退料形成独立批次，冻结退料进入隔离储位。

### 作业命令输入

| 命令 | 字段 |
| --- | --- |
| `work vehicle` | `vehicle, capacity`，主实体为车辆。 |
| `work blade` | `vehicle, blade, rated, wear_per_pass`，可选 `wear`。主实体为车辆。 |
| `work shift-open` | `shift, vehicle, crew, end_at, budget`，可选 `start_at`。主实体为班次。 |
| `work shift-close` | `shift`。主实体为班次。 |
| `work dispatch` | `order, vehicle, shift, items`。每项 `direction, start, end, minutes`。清雪加 `passes, target_width`，撒布加 `grams, batch`，可选 `item, rework`。主实体为派工。 |
| `work receipt` | `order, item, start, end, start_at, end_at, minutes`。清雪加 `clear, passes, width, snow, ice`，可附 `bands` 净空带，撒布加 `spread, grams, batch`。可选 `receipt, supersedes`。主实体为派工。 |
| `work reconcile` | `reconciliation, proof, confirmed_by, verified_before_use`。主实体为对账单。 |
| `work pause` | `order, field_clear`，确认值 `true`。主实体为派工。 |
| `work blade-change` | `vehicle, blade, field_clear`，确认值 `true`。主实体为车辆。 |
| `work resume` | `order, new_order`，可选 `replacements`，以旧作业项标识映射 `{batch, grams, minutes}` 中需调整的字段。主实体为旧派工。 |
| `work cancel` | `order`。主实体为派工。 |
| `work handover` | `vehicle, from_shift, to_shift, out_signature, in_signature, balances`，其中两签与两班车组匹配，余额为批次到克数的映射。主实体为车辆。 |

回执分别选择 `success`、`partial`、`failed` 或 `not_done`。`receipt` 缺省使用命令号。补正引用原凭证，追加物料冲回和重新记账流水。罐载对不上时，回执进入待对账状态，核实撒布前的实际库存后用 `reconcile` 补证。恢复重新计算剩余空间与种类，重验时间、磨耗、路材许可和实物。

```text
派工 active → paused / blocked → replaced → 新派工 active → completed
                    ↘ cancelled 或 released → 重验剩余义务
实际回执 → settled 或 pending → 确认库存证据 → settled
班次 ready → 双签和逐项重验 → open → closed
通行 closed ↔ single（有截止）↔ normal
```

## 查询与验收

```sh
python3 -B -m winterroads --db /tmp/雪后台账.sqlite show batch 工批
python3 -B -m winterroads --db /tmp/雪后台账.sqlite show order 桥新撒
python3 -B -m winterroads --db /tmp/雪后台账.sqlite show direction 冷路 \
  --effective-at 2026-01-08T08:05:00Z --known-at 2026-01-08T08:09:00Z
```

`show` 支持 `direction, batch, tank, vehicle, blade, shift, order, review, rework, handover, receipt, reconcile`。道路查询输出规则、采样覆盖、历史验收、复查和承诺。`verify` 从追加版本复算实体，从位置流水复算实物，从原回执和规则复算空间覆盖与通行决定，输出位置、克数、盐量、义务、待对账和差异。测试通过公开命令使用临时库，覆盖关闭重开、并发争抢、重放异文、对账和更正、故障回滚、规则切换及迟到证据。

记录封闭、质检不合格、隔离退料及待对账均属于已提交的业务结果，退出码 `0`。`verify` 出现差异时退出码 `1`。命令拒绝退出码 `2`。

| 结果码 | 含义 |
| --- | --- |
| `INVALID`, `CLI_USAGE`, `NOT_FOUND`, `INPUT_IO`, `SCHEMA_VERSION` | 字段、参数、实体、本地文件或库版本有误 |
| `COMMAND_CONFLICT`, `VERSION_CONFLICT`, `CONFLICT`, `STATE_CONFLICT` | 命令异文、版本落后、标识重复或状态冲突 |
| `RULE_OVERLAP`, `NO_RULE`, `DISCONNECTED`, `OCCUPIED`, `BLADE_LIMIT` | 规则交叠、规则缺失、路线断开、作业占用或刀具能力不足 |
| `SHIFT_WINDOW`, `TIME_BUDGET`, `SIGNATURE_REQUIRED`, `BALANCE_DISPUTED` | 班次窗口或预算不足、缺签、实物余量争议 |
| `STOCK_SHORT`, `CAPACITY`, `BATCH_ISOLATION`, `ISOLATION_REQUIRED`, `MATERIAL_FORBIDDEN`, `MATERIAL_UNAVAILABLE` | 库存、储位或材料许可冲突 |
| `RECEIPT_OVERLAP`, `RECONCILE_REQUIRED` | 相交回执须补正，或车辆先结清对账 |
| `DATABASE_BUSY`, `WRITE_FAILED` | 数据库忙或本次写入未提交，可重送原命令 |
