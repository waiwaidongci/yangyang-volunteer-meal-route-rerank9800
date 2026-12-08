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

## 增量路线修订：甲队东门 / 北门冲突

对新库运行 `python3 -m service --db state/revision-demo.sqlite3 demo --scenario fixtures/revision-demo.json`
（24 步，全部断言通过）。它复演同一份来源版本 v1 上的两笔带签字记录，以及整版发布、
幂等重试、撤下终态和新旧 release 不混读：

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1–2 | `stage-meal-shifts` / `publish-meal-route-network` | `accepted=3`、来源 `version=1`（甲队北门基线） |
| 3–4 | `submit-route-revision` | 东门踏勘笔 `rec-survey-east`（`shift-zhao`）与北门复核笔 `rec-desk-north`（`shift-qian`），均 `base_version=1` |
| 5–6 | `submit-route-revision` | 丙队撤下笔与随后的恢复尝试（仅暂存） |
| 7–8 | `publish-route-revision` / `current-route-network` | 东门发布为 `release_version=1`，采用记录 `rec-survey-east` |
| 9 | `rerank-meal-routes` | `route_release_version=1`；甲队首个停靠 `at=1796680640`，候选证据 `route_record.record_id=rec-survey-east` |
| 10–11 | 发布北门笔 / `crew-route-records` | `release_version=2`；`current_record_id=rec-desk-north`，东门笔 `adopted_release=1` |
| 12 | `rerank-meal-routes` | 甲队厨房到达回到 `1796680680`，证据指向 `rec-desk-north`；旧计划仍保留东门证据 |
| 13–14 | 发布丙队撤下 / 当前路网 | `release_version=3`，`withdrawn_crews=["bing-team"]`，推荐遗漏原因 `route_withdrawn` |
| 15 | 发布恢复丙队的修订 | HTTP 409 `route_withdrawn_terminal`，指针仍为 3 |
| 16–17 | 重试东门发布与提交 | 仍返回 `release_version=1`、`already_published=true` / `idempotent=true`，不新增版本 |
| 18–19 | `route-revision-history` / `crew-route-records` | `active_release_version=3`、`release_count=3`；丙队当前采用撤下记录 |
| 20–21 | 旧北门计划开审 / 审批 | 审批返回 409 `route_release_changed`，旧 release 计划不能按新路网通过 |
| 22–24 | 按 release 3 重出计划并开审、审批 | 新计划 `route_release_version=3`，审批 `state=approved`、`sequence=2` |

字段契约与动作别名见 [增量路线修订](ROUTE_REVISIONS.md)。
