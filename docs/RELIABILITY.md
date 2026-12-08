# 补录迟到记录后的可靠性排序与交接复核

早上已按当时推荐为风险班组（如甲组）打开交接后，现场补录的迟到记录说明该班组
近两周多次迟到。整单重排会把可靠性更好的班组（如乙组）排到前面，但**不会覆盖或
删除已保存的原推荐与已开交接**。本模块在现有推荐服务上增加两件事：

1. `rerank-meal-routes` 的排序加入可靠性维度，每条推荐带 `reliability` 与
   `affected` 标记；
2. 以补录标识为业务键的 `review-late-correction` 复核，为每个受影响交接给出
   **唯一处理结果**，并用 `resolve-handoff-impact` 记录已承诺/已出发交接的业务
   依据。

所有动作与既有动作一样走同一 SQLite 事务、审计与 JSON 编解码；CLI 与 HTTP 共用。

## 迟到证据的两个入口

| 入口 | 动作 | 说明 |
| --- | --- | --- |
| 现场事实（推荐） | `record-runner-checkin` | `state` 在 `on_duty`、`capacity` 之外可带 `late_records: [{at, minutes}]`，或窗口标量 `late_count` / `late_minutes`；沿用 `fact_id` 幂等与 `expected_event` 乐观并发 |
| 独立补录批次 | `record-late-record`（别名 `record-late`、`submit-late-record`、`record-late-correction`、`record-lateness`） | 以 `record_id` 为键保存一批迟到事件，同标识同内容重试只返回原记录，不同内容返回 `late_record_conflict` |

可靠性窗口默认 14 天（`reliability_window_seconds` / `window_seconds`，
允许 3600–7776000 秒），以计划的 `known_at` 为决策时点统计窗口内事件次数与累计
迟到分钟。标量 `late_count` 视为已按窗口汇总的补录陈述。

## 排序与标记

`rerank-meal-routes` 仍先按既有路线质量排序：优先级总量、覆盖餐数、楼栋数、
完成时点、路线与标识。可靠性作为同等路线质量之后的决定性次序键
`(late_count, late_minutes)`：迟到次数少、累计分钟少的班组靠前；确定性的
`id` 兜底保证结果稳定。每条 option 新增：

```json
{
  "id": "yi",
  "reliability": {"window_seconds": 1209600, "late_count": 0, "late_minutes": 0, "events": []},
  "affected": false,
  "impacted": false,
  "affected_reasons": [],
  "crew_name": "乙组"
}
```

补录直接绑定的复核清单传 `correction_id` 时，被补录班组的 option 为
`affected: true`、`affected_reasons: ["correction:<补录标识>"]`；普通重排中
凡可靠性视图含迟到记录的班组也标 `affected: true`、原因 `["late_records"]`。
班组来源行可选 `name`（如“甲组”），回显为 `crew_name`；新发布来源里的新班组
与老班组一样进入候选（复核清单固定取全部候选、`limit=100`）。

## 补录复核动作

`POST /v1/actions/review-late-correction`（CLI 同名子命令；别名
`review-correction-handoffs`、`review-correction`、`review-backfill`、
`review-backfill-handoffs`、`review-after-backfill`、
`review-handoffs-after-correction`、`review-reliability-correction`、
`review-late-records`、`reliability-review`）。

输入需要补录标识 `correction_id`（或 `backfill_id`）以及与重排相同的路线请求；
也可以只给 `source_plan_id` / `base_plan_id`（或一个已存在的 `plan_id`）复用
原计划保存的请求。可选 `review_id`、`actor`、`at`、`window_seconds`、
`handoffs`（限定复核范围）、`auto_reassign`（默认 `true`）与内联 `decisions`。

一次调用在同一事务内完成：

1. 解析补录证据（runner fact 或独立迟到批次），不存在返回 404 `correction_unknown`；
2. 编译一份新的不可变可靠性清单（普通 `business_plans` 行，plan_id 默认由补录
   标识派生 `rel-<sha256:16>`），原计划与原交接编号不变、内容不被覆盖；
3. 找到同服务窗口内该补录班组的全部交接，逐单分类并给出唯一结果：

| 交接状态/阶段 | 唯一处理结果 | 系统行为 |
| --- | --- | --- |
| `review`（未批准、未出发）且 `auto_reassign=true` | `withdraw_and_reassign` | 以复核人身份写 `cancel` 迁移（原交接保留完整轨迹、状态转 `cancelled`），并为新名单首位非风险班组开一个确定性的替换交接 `reassign-<sha256(原交接id)[:20]>`（状态 `review`，仍需另一操作人审批） |
| `review` 且 `auto_reassign=false` | `decision_required`，可选 `withdraw_and_reassign` / `keep_commitment` | 不动交接，等待 `resolve-handoff-impact` |
| `approved`（已承诺、已锁资源区间；按 `at` 相对窗口起点分为批准未出发/在途/窗口后） | `decision_required`，可选 `keep_commitment` / `withdraw`，并给 `policy_hint` 与业务依据 | 不自动改状态、不释放占位；由复核员决定 |
| `completed` / `declined` / `cancelled` | `retain_terminal` | 保留原状态与轨迹 |

未受影响的交接只读取、列入响应 `unaffected_handoffs`（`affected:false`），
状态与序号不变。响应顶层同时包含清单字段（`options` 等，等价一次 rerank 结果）
与 `dispositions`（别名 `resolutions` / `handoffs` / `handoff_reviews` /
`impact_reviews`）及 `summary`。

### 已批准/已出发交接的决定

`resolve-handoff-impact`（别名 `decide-handoff-impact`、
`resolve-correction-handoff`、`record-handoff-resolution`）输入
`handoff`、`decision`、`actor`、`at`、`note`（必填，1–200 字业务依据）、
可选 `reason_code` 与 `reassign`：

- `keep_commitment`：交接保持 `approved`，资源占位保留，仅把依据写入
  `handoff_impacts`；适用于已承诺/已在途、撤回会损害楼栋兑现的情形。
- `withdraw`：经既有交接状态机写 `cancel`，`approved` 占用的资源区间随即释放
  （`occupied` 只统计 `approved`/`completed`）；`reassign:true` 时再为复核清单
  的接替班组开替换交接。
- `withdraw_and_reassign`：用于 `auto_reassign=false` 的未批准复核单，
  一步撤回并改派。

每个交接在 `handoff_impacts` 中只有一行、只有一个最终决定；相同决定的重试
返回同一结果，不同决定返回 409 `impact_resolved`。缺少业务依据（空 `note`）
返回 422。

### 查询与幂等

- `inspect-correction-review`（别名 `inspect-handoff-impact`、`correction-review`）
  按 `correction_id` 或 `review_id` 回看复核单及其当前 impact 行；
- `list-correction-reviews`（别名 `list-handoff-impacts`）列出最近复核单。
- 同一补录（同一 `correction_id`）以相同输入重试 `review-late-correction`
  直接返回首次保存的完整响应：不会重复生成清单（`reliability_reviews` /
  `business_plans` 各一行）、交接（原交接的 cancel 迁移与替换交接均只一次）
  或占位（`work_claims` 只在审批时写入，撤回即释放）。不同输入复用同一补录键
  返回 409 `correction_review_conflict`。并发重试由 SQLite `BEGIN IMMEDIATE`
  与事务内先查后写串行化。

## 性能

40 个班组同时候选时，可靠性排序与整份复核清单（含路由搜索、证据汇编与交接
评估）在本机实测为十毫秒量级，要求上限 1 秒；回归测试
`tests/test_reliability_review.py::test_forty_crews_list_compiles_within_one_second_and_retry_has_no_duplicates`
以 `time.perf_counter()` 断言 rerank 与 review 均小于 1 秒。

## 端到端示例（时间戳沿用演示窗口）

```sh
# 1. 甲组/乙组同一网络，早上甲组排序在前并开交接
python3 -m service --db state/reliability.sqlite3 stage-meal-shifts --input feed.json
python3 -m service --db state/reliability.sqlite3 publish-meal-route-network --json '{"feed":"teams","expected_version":0,"reason":"早班目录"}'
python3 -m service --db state/reliability.sqlite3 record-runner-checkin --input jia-checkin.json
python3 -m service --db state/reliability.sqlite3 rerank-meal-routes --input route.json --request-id morning-plan
python3 -m service --db state/reliability.sqlite3 open-meal-handoff --json '{"plan_id":"morning-plan","option_id":"jia","handoff":"jia-h","actor":"op-lin","at":1796680008}'
# 2. 补录：甲组近两周两次迟到
python3 -m service --db state/reliability.sqlite3 record-runner-checkin --input late-jia.json
# 3. 复核：自动撤回 jia-h 并为乙组开替换交接；重试结果不变
python3 -m service --db state/reliability.sqlite3 review-late-correction --input review.json
# 4. 已批准场景由复核员记录保留/撤回依据
python3 -m service --db state/reliability.sqlite3 resolve-handoff-impact --input decision.json
```
