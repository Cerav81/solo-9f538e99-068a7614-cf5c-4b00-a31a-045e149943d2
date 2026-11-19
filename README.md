# 本地服务发现目录（svcdir）

一个运行在 Flask + SQLite 上的小型服务发现目录：运维人员可以在网页上修改
「服务名 → 目标地址」的映射、创建命名备份、并从一个备份恢复。另有 `/resolve`
查询 API 供客户端使用。还提供 **Compose 客户端入网规划**：上传
`docker compose config --format json` 的输出，自动计算新增网络最少的入网方案，
并下载可与原配置合并的 Compose 覆盖文件。

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build
```

- 网页：<http://localhost:8000/>
- API：`GET http://localhost:8000/resolve?name=orders-api`
- 健康检查：`GET /healthz`
- SQLite 数据与备份都位于命名卷 `svcdir-data` 的 `/data/directory.sqlite3`
  （备份是同一数据库里的版本快照，所以备份与恢复天然原子）。

### 本地运行

```bash
python3 -m pip install -r requirements.txt
SVCDIR_DB=./data/directory.sqlite3 python3 -m svcdir   # 开发用内置服务器
# 或： gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 svcdir.__main__:app
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SVCDIR_DB` | `data/directory.sqlite3` | SQLite 文件路径 |
| `SVCDIR_RESTORE_LEASE_SECONDS` | `30` | 恢复租约时长（进程异常死亡后的兜底回收上限） |
| `PORT` | `8000` | 仅用于 `python -m svcdir` |

## 页面与 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页：目录、修改表单、备份列表、恢复按钮 |
| GET | `/resolve?name=<服务名>` | 返回单个服务的地址 |
| GET | `/resolve` | 返回整个当前目录 |
| GET | `/api/state` | 当前版本、完整目录、恢复状态、备份列表 |
| GET | `/api/backups` | 备份列表 |
| POST | `/api/services` | `{"service": ..., "address": ..., "note": ...}` 新增/修改 |
| DELETE | `/api/services/<名>` | 删除 |
| POST | `/api/backups` | `{"name": ...}` 创建命名备份 |
| GET | `/api/backups/<名>/validate` | 校验备份（不修改目录） |
| POST | `/api/backups/<名>/restore` | 从备份恢复 |

浏览器表单走 `POST /services`、`/backups`、`/backups/<名>/restore`，
成功后 303 跳回页面并显示结果或错误。

## Compose 客户端入网规划

页面入口：首页卡片「Compose 客户端入网规划」→ `/compose`。

操作流程：

1. 在 Compose 项目目录执行 `docker compose config --format json > compose.json`，
   上传该文件（也可直接把 JSON 作为 API 请求体的 `config` 字段）。
2. 选择一个**客户端** Compose 服务、它要访问的**目录服务**（按当前已提交目录
   版本的 `host:port`），以及禁止与客户端共网的**隔离 Compose 服务**。
3. 服务端在一次读事务里固定同一目录版本，计算并展示：目录版本、新增网络、
   每个地址（主机名 + TCP 端口）唯一指向的 Compose 服务及经由的网络。无解时
   页面只展示原因，不生成覆盖文件。
4. 点击「下载 Compose 覆盖文件」。下载时会**重新核对**规划用到的每个目录项：
   地址变化或服务已删除则返回 `409 plan_stale`，提示重新计算。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/compose/parse` | 解析上传配置，返回服务/网络选择器数据 |
| POST | `/api/compose/plans` | 计算并持久化一个入网方案（201，无解 422） |
| GET | `/api/compose/plans/<id>` | 查看已存储方案（不含覆盖文件正文） |
| GET | `/api/compose/plans/<id>/download` | 下载覆盖文件；目录漂移时 409 |

规划规则（对应需求逐条）：

- **同一目录版本读取。** 规划在一个 `read_view()` 读事务快照内读取全部
  `host:port`，方案固定 `directory_version` 与每个被引用条目的原始地址。
- **候选网络上限 12。** 候选 = 客户端未被禁止加入的 bridge 网络（已加入的
  网络也在候选全集中，用于「零新增」方案，但不会出现在新增子集里）；
  `host`/`none`/非 bridge 驱动、以及驱动未知的 external 网络都不是候选。
- **新增网络最少。** 按子集大小从 0 开始枚举（候选按网络名排序，保证并列时
  结果确定），第一个可行解即新增网络最少的方案。
- **主机名按服务名与别名匹配，且必须唯一。** 在客户端加入的每个网络上，主机名
  命中所有把该名称作为服务名或网络别名发布的服务。命中多个不同服务即**同名冲突**
  （即使其中一方未声明目标端口也报冲突）；唯一命中还要求该服务声明了对应的
  **TCP 容器端口**（同时识别 `ports`/`expose` 的短语法、长语法与协议后缀，
  纯 UDP 端口不算）。
- **隔离约束。** 禁止共网服务所在的网络全部进入隔离集合，既不会被新增，也会在
  客户端已与其共网时直接判无解；客户端永远不会与所选隔离服务共网。
- **覆盖文件只能新增。** 覆盖文件只包含客户端服务和**新增**网络，原有网络
  （含隐式 `default`）因不出现在文件中而被 Compose 深合并原样保留，其他服务与
  任何其他字段都不会出现。无需新增网络时，`networks` 为空映射，合并不是任何变更。
- **下载重核。** 下载时在最新目录版本上逐条比对方案快照：任一被引用服务被删除
  或地址改变即拒绝（409）；条目未变、仅版本号增长则允许下载。

覆盖文件示例（新增 `n1`、`n2`，原 `default`/`oldnet` 保留）：

```yaml
# svcdir 自动生成的 Compose 覆盖文件（格式 svcdir-compose-overlay-v1）
"services":
  "client":
    "networks":
      "n1": null
      "n2": null
```

下载后与原配置合并使用：

```bash
docker compose -f compose.yml -f svcdir-overlay-client.yml up -d
```


查询响应示例：

```json
{"ok": true, "version": 6, "restore_in_progress": false,
 "name": "orders-api", "address": "10.0.0.12:8080"}
```

## 一致性与恢复语义

实现要点（对应需求逐条）：

- **备份是同一提交点的完整目录。** 目录从不原地修改：每次修改都写入一个
  *完整的新版本*（先复制当前版本的全部行，再改一行），最后一条
  `UPDATE meta SET value=<新版本>` 才是发布。备份行只固定「版本号」，因此
  创建备份期间持续写入不会让备份变成半个目录。
- **恢复前校验。** 恢复分为三步：①在一个写事务里登记「恢复中」租约；②只读
  事务里校验备份（条目数、每行服务名/地址合法性、重复服务名、SHA-256 摘要与
  备份记录比对）；③一个原子写事务创建完整的新版本并切换 `current_version`。
  校验失败 → 直接返回 422，目录一个字节都不动。
- **恢复期间查询仍返回当前完整目录。** `current_version` 只在最后一步切换，
  查询永远读它；整个查询在读事务快照里完成，因此不会读到混排的数据。
- **新修改明确拒绝，已受理的修改先结算。** 登记恢复意图需要写锁，所有已受理
  的修改必然先提交完成；之后到达的修改看到有效租约，返回 `409
  restore_in_progress`（网页也会明确提示）。
- **恢复后新查询只见备份地址；先前受理的查询不混用两版。** 切换后新查询用新
  版本；一个在切换前开始的查询持有自己的读快照（`store.read_view()`），
  即使内部重复读取也仍是同一版本。
- **切换中断后重启只呈现原版或完整备份版。** 新版本与版本号切换在同一事务内
  提交；崩在提交前 → 仍是原版，崩在提交后 → 是完整备份版，旧版本的行永不删除。
  恢复者用租约 + 操作系统文件锁（`<db>.restore.lock`）标记存活：进程死亡时
  内核释放锁，重启后立即回收被遗弃的「恢复中」标记，不必等租约到期。
- **并发恢复。** 文件锁 + 数据库内的 `restore_state` 双重互斥，第二个恢复请求
  得到 409。

## 测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

关键交错场景覆盖在 `tests/test_svcdir.py`：

- `test_writes_rejected_while_restore_in_progress_and_settled_before`
- `test_query_accepted_before_switch_keeps_one_version`
- `test_concurrent_writers_during_restore_never_mix`
- `test_cross_process_readers_and_writer_during_restore`（独立进程 + WAL 快照）
- `test_corrupt_backup_is_rejected_and_directory_unchanged`
- `test_backup_with_missing_rows_is_rejected`
- `test_interrupted_switch_presents_original_or_complete_backup`
- `test_killed_restorer_leaves_original_and_restart_can_retry`（SIGKILL 恢复进程）
- `test_expired_restore_lease_is_reclaimed_after_restart`
- `test_dead_restorer_is_reclaimed_immediately_on_restart`
- `test_restore_can_run_after_prior_abandoned_marker`
- `test_live_restore_lease_survives_sibling_process_initialization`
- `test_backup_row_pins_one_version_during_continuous_writes`
- `test_http_rejects_writes_and_serves_reads_during_restore`
- `test_api_flow` / `test_html_page_and_forms` / `test_html_escapes_hostile_names`
- `test_api_validation_errors_are_json` / `test_edge_case_inputs_are_rejected_cleanly`

入网规划场景覆盖在 `tests/test_planner.py`：

- `test_plan_with_zero_new_networks_when_client_already_connected`（零新增）
- `test_plan_picks_minimum_new_networks` / `test_plan_prefers_one_network_covering_multiple_hostnames`
- `test_same_hostname_pointing_to_two_services_conflicts_even_without_port`（同名冲突，含未声明端口方）
- `test_conflict_can_be_avoided_by_network_choice` / `test_udp_only_port_does_not_satisfy_tcp_requirement`
- `test_missing_port_declaration_is_no_solution_with_reason` / `test_unresolvable_hostname_is_no_solution`
- `test_client_already_sharing_network_with_forbidden_service_is_no_solution`
- `test_forbidden_networks_are_never_added` / `test_candidate_networks_capped_at_twelve`
- `test_overlay_only_adds_client_networks_and_keeps_default`（覆盖文件只能新增）
- `test_verify_rejects_changed_address` / `test_verify_rejects_deleted_service`（下载重核）
- `test_full_plan_and_download_flow_with_recheck` / `test_download_refused_after_*`（HTTP 端到端）
- `test_multipart_upload_workflow` / `test_oversized_upload_is_rejected`
- `test_plans_survive_store_reopen`（旧库增量迁移出 `compose_plans` 表）

## 布局

```
svcdir/errors.py     错误类型 → HTTP 状态码
svcdir/store.py      目录版本、命名备份、校验、恢复、入网方案持久化（核心逻辑）
svcdir/planner.py    Compose 配置解析、入网规划纯逻辑、覆盖文件生成与下载重核
svcdir/yaml_lite.py  无第三方依赖的安全 YAML 输出（覆盖文件）
svcdir/web.py        Flask 路由：网页 + API
svcdir/templates/    页面模板（index.html、compose.html）
svcdir/static/       前端脚本与样式（app.js、compose.js）
tests/test_svcdir.py 目录/备份/恢复自测（含并发交错）
tests/test_planner.py 入网规划自测
Dockerfile / docker-compose.yml
```

## 已知限制与未完成项

- **未在 Docker 中实际构建/运行。** 本环境没有 Docker（`docker` 命令不存在），
  因此 Dockerfile 与 compose 文件只做了静态检查。应用本身已用
  `python -m svcdir` 与 gunicorn 在真实 HTTP 上跑通。
- 单容器部署，恢复互斥依赖同一文件系统上的 `flock`；若把数据目录放到不支持
  `flock` 的网络文件系统，会退化为「租约到期才算失效」。
- 备份保存在同一 SQLite 数据库中，可防止误改目录，但不能防磁盘/文件损坏；
  需要异地容灾应另行导出备份文件。
- 未做用户认证与 HTTPS——按需求这是本地运维工具，请只在内网使用。
- 恢复的「已受理查询」保证依赖单个查询请求只在一个读事务里读完（当前实现如此）；
  没有为客户端提供跨多个独立 HTTP 请求的版本固定参数。
