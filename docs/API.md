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

## 增量路线修订动作

均通过 `POST /v1/actions/{action}` 调用，请求体为对应 JSON 对象；CLI 同名子命令
可用 `--json` 或 `--input`。

| 动作 | 必填关键字段 | 主要结果 |
| --- | --- | --- |
| `submit-route-revision` | `revision_id`、`base_version`、`submitted_by`、`reason`、`items[]` | 暂存修订包；同 `revision_id` 同载荷重试返回原包（`idempotent:true`），不同载荷 409 `revision_conflict`；来源版本或班组不存在分别为 404 `source_version_unknown`、422 `crew_unknown_in_source` |
| `publish-route-revision` | `revision_id`（可选 `expected_release`、`actor`、`at`） | 成功返回 `release_version` 与整版 `crews/adopted`；重复发布同一修订返回原版本且 `already_published:true`；指针失配 409 `release_moved`；恢复已撤班组 409 `route_withdrawn_terminal` |
| `route-revision-history` | 可选 `limit` | `active_release_version`、`release_count`、`revisions`、`releases` |
| `inspect-route-revision` | `revision_id` | 修订包、逐笔内容及每笔 `adopted`/`active_record_id` |
| `current-route-network` | 可选 `crew` | 当前 release 的完整有效路网、`route_crews`、`withdrawn_crews`、`adopted` 溯源 |
| `crew-route-records` | `crew` | 该班组全部签字记录、`adopted`、`adopted_release` 与 `current_record_id` |

修订发布与 `rerank-meal-routes` 共享同一数据库事务与整版快照：推荐结果中的
`route_release_version` 钉住所读 release，候选 `evidence.route_record` 给出实际采用的
修订记录；release 切换后旧计划在审批重算时得到 `route_release_changed`。动作别名
（`stage-route-revision`、`publish-route-changes`、`route-release-state` 等）与字段
别名、完整载荷示例见 [增量路线修订](ROUTE_REVISIONS.md)。
