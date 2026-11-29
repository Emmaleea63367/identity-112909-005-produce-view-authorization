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
