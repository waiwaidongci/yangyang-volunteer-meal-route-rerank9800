# 增量路线修订（Route Revisions）

现场踏勘与断网期间的复核台可能对同一班组给出互相矛盾的改线记录（例如甲队一笔记为
改走东门，另一笔仍记北门）。两笔记录可以同基于一个已发布的来源版本、且都带当班签字。
本模块在既有“来源快照 → 来源版本整版发布”之上增加一层**增量修订**：调度只提交发生
改线或撤下的班组，系统把签字记录、所依据的来源版本与最终采用情况全部留痕。

## 版本模型

```text
source_feeds / feed_publications(version=N)   来源路网的不可变整版（既有）
        │  base_version 引用
route_revisions(revision_id) + items          调度提交的增量笔（可暂存、可重试）
        │  publish-route-revision（同一事务）
route_releases(version=K) + route_release_rows  发布后物化的完整有效路网快照
route_release_pointer(id=1 → version=K)        唯一在线指针，整版一次性切换
```

- 一次提交是一个 `revision_id` 标识的修订包，包内 `items` 只包含**改线**或**撤下**的
  班组，不重传全部班组。
- 每个修订包必须声明 `base_version`：它依据的 `feed_publications.version`。该版本必须已
  发布，且每个被点名的班组必须存在于该来源版本中。
- 发布时以当前在线 release 的完整快照为底（首个 release 以修订声明的来源版本为底），
  依次套用包内增量，重新校验改线路网，然后把**全部班组**的当前路线写入新的
  `route_release_rows`，最后在同一事务内移动 `route_release_pointer`。
- 推荐服务 `rerank-meal-routes` 只读取当前指针指向的那一份物化快照；没有任何修订发布时
  退回当前在线来源版本。一次推荐内不会跨 release 拼接新旧路网。
- 计划同时钉住 `version`（其来源版本）与 `route_release_version`（其修订整版）；审批
  重算时若在线 release 已变化，`recheck-proposal` / `review-meal-handoff` 返回
  `route_release_changed`，要求按新版重出计划。

## 不变量

1. **一班一组一条当前路线**：`route_release_rows` 以 `(release_version, crew)` 为主键；
   同一修订包内班组不得重复；当前视图对每个班组只有 `route` 或 `withdrawn` 一种状态。
2. **同一修订重试不新增版本**：`revision_id` 相同且载荷摘要一致时，提交返回原修订；
   已发布的修订再次发布返回原 `release_version`（响应 `already_published: true`），
   不插入新的 release。`revision_id` 复用但载荷不同返回 409 `revision_conflict`。
3. **撤下不可恢复**：班组一旦在某个已发布 release 中成为 `withdrawn` 墓碑，之后任何
   修订再点名该班组（无论改线还是再次撤下）发布时都返回 409
   `route_withdrawn_terminal`，指针与快照不变；被拒修订保持 `staged`。
4. **整版一次性切换**：release 行、指针更新、修订状态在 `Application` 的
   `BEGIN IMMEDIATE` 事务内一起提交；失败整体回滚。并发发布由写事务串行化，并用
   `expected_release` 做乐观比较，失配返回 409 `release_moved`。
5. **可说明最终采用了哪份记录**：当前路网每个班组携带 `record` 溯源
   （`record_id`、`revision_id`、`signed_by`、`origin`、`route_label`）；推荐候选的
   `evidence.route_record` 钉住其实际使用的修订笔；`crew-route-records` 列出该班组
   全部记录、各自首次被采用的 release 与当前是否采用。旧计划保存的证据不会被后续发布
   覆盖。

## 动作

所有动作与既有动作一样，既可通过 `python3 -m service <action> --json/--input` 调用，
也可 `POST /v1/actions/<action>`（CLI/HTTP 共享同一 SQLite 与事务）。

| 动作 | 办理人 | 作用 |
| --- | --- | --- |
| `submit-route-revision` | 调度员 | 暂存增量修订包；同 `revision_id` 同载荷可重复提交 |
| `publish-route-revision` | 运营主管 | 校验并整版发布修订，物化新 release、原子切换指针 |
| `route-revision-history` | 任意操作员 | 修订包与 release 历史、当前指针版本 |
| `inspect-route-revision` | 任意操作员 | 单个修订包、逐笔内容及其在当前 release 的采用标记 |
| `current-route-network` | 任意操作员 | 当前整版有效路网与每班组采用记录（可按 `crew` 过滤） |
| `crew-route-records` | 任意操作员 | 某班组的全部签字记录与最终采用情况 |

兼容别名：`stage-route-revision`、`submit-route-changes`、`record-route-revision`
等价于提交；`activate-route-revision`、`publish-route-changes` 等价于发布；
`list-route-revisions`、`route-revision-detail`、`route-release-state`、
`route-record-history` 分别等价于对应查询。

## 提交载荷

```json
{
  "revision_id": "rev-survey-jia",
  "base_version": 1,
  "submitted_by": "disp-lin",
  "reason": "踏勘记下甲队改走东门，提交改线增量",
  "submitted_at": 1796680100,
  "items": [
    {
      "record_id": "rec-survey-east",
      "crew": "jia-team",
      "change": "reroute",
      "route_label": "东门",
      "origin": "field-survey",
      "signed_by": "shift-zhao",
      "signed_at": 1796680090,
      "note": "东门路口通行已确认",
      "route": {
        "base": "depot",
        "capacity": 2,
        "edges": [
          {"from": "depot", "to": "east-gate", "seconds": 15},
          {"from": "east-gate", "to": "kitchen", "seconds": 25},
          {"from": "kitchen", "to": "hall", "seconds": 40},
          {"from": "hall", "to": "tower", "seconds": 50},
          {"from": "kitchen", "to": "tower", "seconds": 160}
        ],
        "from_at": 1796680500,
        "until_at": 1796683600
      }
    },
    {
      "record_id": "rec-withdraw-bing",
      "crew": "bing-team",
      "change": "withdraw",
      "signed_by": "shift-sun",
      "note": "车辆故障当日无法出车"
    }
  ]
}
```

字段约定：

- `change` 取值 `reroute`（改线）或 `withdraw`（撤下）；也接受 `kind/type/op/action`
  别名以及 `改线/撤下` 等中文写法。
- 改线笔的 `route.edges` 是该班组替换后的完整有向路网（1–80 条边，约束与来源行一致：
  边权 10–12000 秒、无自环、无重复边、`base` 必须出现在某条边的起点）。`base`、
  `capacity`、`from_at`、`until_at` 可省略，发布合并时沿用当前快照/来源行的值。
- `record_id` 可省略，缺省为 `<revision_id>:<crew>`，用于标识“哪一笔记录”。
- `route_label` 是人类可读的走法标签（如 `东门`/`北门`，允许中文）；节点稳定标识仍使用
  ASCII token（如 `east-gate`），与既有路网约束一致。
- `signed_by` 记录当班签字；`origin` 记录来源渠道（如 `field-survey`、
  `review-desk`）。二者均可省略但会原样透传到采用溯源。

## 发布与溯源响应要点

发布成功返回：

```json
{
  "release_version": 1,
  "revision_id": "rev-survey-jia",
  "base_version": 1,
  "switch": "whole_version",
  "already_published": false,
  "crew_count": 3,
  "route_crews": ["jia-team", "yi-team"],
  "withdrawn_crews": ["bing-team"],
  "adopted": {
    "jia-team": {"record_id": "rec-survey-east", "revision_id": "rev-survey-jia",
                 "signed_by": "shift-zhao", "origin": "field-survey", "route_label": "东门",
                 "state": "route"},
    "bing-team": {"record_id": "rec-withdraw-bing", "revision_id": "rev-withdraw-bing",
                  "signed_by": "shift-sun", "origin": null, "route_label": null,
                  "state": "withdrawn"}
  },
  "crews": [{"crew": "jia-team", "state": "route", "route": {"id": "jia-team", "...": "..."},
             "record": {"...": "..."}}]
}
```

`crew-route-records` 对甲队的冲突两笔会给出类似：

```json
{
  "crew": "jia-team",
  "active_release_version": 2,
  "current_record_id": "rec-desk-north",
  "records": [
    {"record_id": "rec-survey-east", "revision_id": "rev-survey-jia", "change": "reroute",
     "route_label": "东门", "signed_by": "shift-zhao", "adopted": false, "adopted_release": 1},
    {"record_id": "rec-desk-north", "revision_id": "rev-desk-jia", "change": "reroute",
     "route_label": "北门", "signed_by": "shift-qian", "adopted": true, "adopted_release": 2}
  ]
}
```

即：两笔签字记录都在案，系统明确回答当前最终采用的是复核台北门记录（release 2），
踏勘东门记录曾在 release 1 采用、现已被整版替换；任何时刻推荐只使用当前 release 的
路网。

## 复演

```sh
python3 -m service --db state/revision-demo.sqlite3 demo \
  --scenario fixtures/revision-demo.json
```

该场景共 24 步，复演：来源北门基线 v1 → 东门踏勘笔与北门复核笔（同 base_version=1、
均签字）分别提交 → 发布东门 release 1 并出推荐（甲队厨房到达 1796680640，证据指向
`rec-survey-east`）→ 发布北门 release 2（厨房到达回到 1796680680，采用
`rec-desk-north`）→ 发布撤下丙队 release 3 → 试图恢复丙队被 409
`route_withdrawn_terminal` 拒绝 → 重试东门发布仍为 release 1 → 旧计划审批被
`route_release_changed` 拦截、按 release 3 重出计划后审批通过。

回归测试见 `tests/test_route_revisions.py`（含领域不变量、HTTP 与 CLI 契约）。
