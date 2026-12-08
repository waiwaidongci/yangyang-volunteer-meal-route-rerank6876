# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 可靠性排序与补录复核

`rerank-meal-routes` 的每条推荐现在包含 `reliability`（近 14 天迟到次数/分钟与
事件）与 `affected` 标记；事实状态可带 `late_records` 或 `late_count`。补录复核
动作族为 `record-late-record`、`review-late-correction`（及
`review-correction-handoffs` 等别名）、`resolve-handoff-impact`、
`inspect-correction-review`、`list-correction-reviews`，完整契约与幂等规则见
[RELIABILITY.md](RELIABILITY.md)。这些动作同样通过 `POST /v1/actions/{action}`
调用，错误码沿用 404 `correction_unknown` / `impact_unknown`、409
`correction_review_conflict` / `impact_resolved` 等结构化响应。
