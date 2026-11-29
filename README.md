# 联合排货视图的底层授权和版本隔离

排货资料可用 `python3 sqlite_material.py /tmp/yard-ledger.sqlite3` 装入本地 SQLite。资料清册提供各字段、厂区和用途的权属，列举的术语按本地联调解释。

定义样例用只读 SQL，由 `table_policy` 列出的物理表及已登记视图构成。初期联调约定支持 SELECT、别名、内联视图、INNER/LEFT JOIN、WHERE、GROUP BY、聚合 COUNT 和 SUM、ORDER BY、LIMIT、以及非递归 WITH。未开放运算或不能解释的来源可以返回不可发布。

`columns` 为列级用途许可，`facilities` 给读取方的厂区范围，两者同时成立才允许访问基础资料。视图可以组成，但授权关系独立于其显示名。`history` 是以前已观测的物化及用户执行记录。

## 来源资料

资料中的人物、站点和业务记录均为合成。各来源目录的 `public.pem` 由演练工具生成，可以当作本次联调通过独立渠道取得的来源公钥。同一来源的记录使用这一把公钥。跨次导出会重新生成密钥。导出目录应放在工作目录之外。

每份记录的 `body_b64` 解码后是原始 UTF-8 JSON 字节，包含 `source`、`id` 和该记录的 `data`。在这段字节上验证以 Base64 保存的 Ed25519 签名 `signature_b64`。原文中的来源名只是待核对信息，受信公钥需从预先认可的来源取得。记录内容用于解释演练中的台账、回执和变更。

## 使用环境

使用 Python 3.11.2 标准库和 OpenSSL 3.0，无需安装第三方 Python 包。

```sh
python3 source_material.py /tmp/produce-view-authorization-sources
python3 -m unittest discover -s tests -v
```

这里的测试运行资料导出、独立验签和本项目可用的本地对端。

## 本地视图权限服务

`view_service` 包在合成资料之上提供持续的视图创建、预览、分享、运行与审计能力，所有判断只依赖 Python 标准库与本机 OpenSSL。

| 剧情 | 入口 | 安全要点 |
| --- | --- | --- |
| 创建 | `ViewService.create_view(login, name, sql)` | 用作者角色与厂区核对；受限 SQL 解析器无法核实的定义直接拒绝，覆盖不到的依赖只能保存为草稿 |
| 预览 | `ViewService.preview(login, name, revision)` | 逐登录身份给出可分享名单与 sql/column/facility/purpose/withdrawal 各层阻碍 |
| 分享 | `ViewService.share(...)`、`carry_grants(...)` | 授权按“视图名+版本”发放，读者用自身角色重新评估，绝不借用发布者权限；同名新版本来源不同则不自动取得旧受众 |
| 运行 | `ViewService.run(login, name, revision, purpose=...)` | 读者的角色、用途与当前厂区同时成立；物理表被重写为按有效厂区过滤的临时视图，联接/过滤/分组/排序里引用的未授权列同样拦截 |
| 物化与失效 | `materialize`、`affected_inventory`、`reprocess` | 缓存厂区集合必须与读者有效厂区严格相等；撤回或依赖版本替换只让确实受影响的定义和缓存失效，可独立证明安全的入口持续可用 |
| 审计 | `facility_report(login, facility)` | 厂区负责人只能看到本厂的依赖视图、实际使用方、未生效分享和待重处理输出，不含其他厂区明细 |
| 验签装载 | `ViewService.from_verified_export(export_dir, trusted_keys)` | 以独立渠道取得的 Ed25519 公钥核对来源字节与出处，篡改或来源冒充一律拒绝 |

关键实现位置：

* `view_service/tokenizer.py`、`sql_parser.py`：白名单式只读 SQL 子集（SELECT、别名、内联视图、CTE、INNER/LEFT JOIN、WHERE、GROUP BY、COUNT/SUM、ORDER BY、LIMIT），并提供确定性 AST 渲染；
* `view_service/lineage.py`：解析每条物理列依赖（含仅用于过滤、联接、分组、排序的列）、厂区等值约束与嵌套视图版本；
* `view_service/policy.py`：列、厂区、用途、撤回四层覆盖评估；
* `view_service/execution.py`：SQLite 只读连接上的来源重写与行级过滤；
* `view_service/service.py`：版本、分享、缓存、审计的生命周期编排。

命令行可直接操作（每次调用是独立进程，适合人工核查）：

```sh
python3 -m view_service.cli preview first_runs --as dispatcher-21
python3 -m view_service.cli run first_runs --as dispatcher-75
python3 -m view_service.cli audit west --as author-jin
```
