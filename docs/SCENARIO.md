# 跨楼栋的热餐递送小组路线的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rerank-meal-routes` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-meal-shifts` | `accepted` |
| 2 | `publish-meal-route-network` | `version` |
| 3 | `record-runner-checkin` | `event` |
| 4 | `rerank-meal-routes` | `status`、`version` |
| 5 | `open-meal-handoff` | `state`、`sequence` |
| 6 | `record-runner-checkin` | `event` |
| 7 | `recheck-proposal` | `validity` |
| 8 | `review-meal-handoff` | HTTP 409 |
| 9 | `rerank-meal-routes` | `status` |
| 10 | `record-runner-checkin` | `event` |
| 11 | `rerank-meal-routes` | `status` |
| 12 | `open-meal-handoff` | `state` |
| 13 | `review-meal-handoff` | `state`、`sequence` |
| 14 | `review-meal-handoff` | `state`、`sequence` |
