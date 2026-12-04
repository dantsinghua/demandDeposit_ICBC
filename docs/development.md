# 开发指南

## 搭建开发环境

从仓库根目录运行下面的命令。服务入口使用 Linux 的文件锁，Windows 开发机可在 WSL 或 Linux 容器内运行服务，再从 Windows 浏览器访问。前端是随服务发布的 HTML、CSS 和原生 JavaScript，修改工作台页面无需额外的前端打包步骤。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONPATH="$PWD/app"
python -m icbc_review.deposit_server --help
python -m icbc_review.rate_workbench_baseline --help
```

Pillow 用于图像处理，xlrd 用于旧版 XLS。完整识别还需 Linux 版 Node、OCR 模型及原生包、PDFium、LibreOffice 和中文字体。根目录 Dockerfile 把这些依赖放到服务约定的位置。在空目录内生成隔离凭据、启动工作台及验证两个入口的命令见[部署手册](deployment.md)。

## 一笔请求经过哪些模块

以下路径相对仓库根目录。`app/icbc_review/` 为后端包，同一目录下既有旧版模块也有当前工作台模块。跟踪用户报错应先从当前界面的网络请求定位处理函数。

| 开发任务 | 先读的源码 | 跟踪方法 |
| --- | --- | --- |
| 登录、页面重定向、API 分流 | `app/icbc_review/deposit_server.py`、`deposit_auth.py` | 从 `DepositApp._handle` 查看 Cookie、Origin、CSRF，再到 `WorkbenchHttp.dispatch` |
| 调整收件、轮询或原文编辑 | `app/web/workbench/app.js`、`editor.js`、`session.js` | 从选文件、逐件提交和识别状态轮询跟踪 `rate_workbench_http.py` 与 `rate_workbench_store.py` |
| Word、PDF、图片识别及预览 | `rate_workbench_sources.py`、`rate_workbench_native.py`、`rate_workbench_doc.py`、`rate_workbench_pdf.py`、`rate_signatures.py` | 区分原生文字、图像区域、页面预览和签署方。Node 桥位于 `app/scripts/` |
| 修改有效期、交易采用、差异或成功登记 | `rate_workbench_compare.py`、`rate_workbench_copies.py`、`rate_workbench_ledger.py` | 按原件、账户、函段、交易行和生效日追踪，分别看导入回执、当前结果和登记事件 |
| 调整余额表、历史补录、季度导出 | `rate_balance_inputs.py`、`rate_balance_bank.py`、`rate_balance_compute.py`、`rate_balance_workbench.py`、`app/web/workbench/balance.js` | 先核输入源行和期间，再核日末比对、季末凭证选择、人工标注与导出 |
| 处理旧库迁移、兼容或恢复 | `rate_workbench_baseline.py`、`rate_workbench_store.py` | 查看工作区、应用 ID、格式版本及迁移输入验证。写库前用冻结副本预演 |

## 数据与写入约定

数据目录下的 `rate_review/rate.sqlite3`、`transactions.sqlite3`、`operations.sqlite3` 分别由原有识别、交易和运营模块管理。`workbench.sqlite3` 保存现行工作区的原件索引、函组、产品户、段、草稿版本、交易行、余额快照及工作台登记事件。认证会话单独保存在 `auth/auth.sqlite3`。对象之间靠来源标识、工作区和业务标识关联，文件名是展示属性。原始文件存放于持久数据目录。

1. 收件先落原件和来源记录，后台 worker 从待识别来源中取一件，更新识别结果。界面收件成功后可继续查询处理状态。
2. 写事务使用 SQLite 事务保护，同一数据目录由一个服务进程持锁。新建、导入等指定操作需要 `Idempotency-Key`；同一工作区、动作和键的重复请求按请求摘要匹配。客户端重试同一请求应复用原键，同键换内容触发冲突。
3. 更新或删除函、户及草稿户时携带当前对象版本的 `If-Match`。季度标注的版本在 JSON 正文中。发生冲突后重新读取对象，并让经办人核对本地草稿再提交。
4. 成功登记在业务写事务中冻结凭证事件，后台再投递到运营库。排查时同时核对事件、投递位置和最终台账，恢复后检查重试及去重。人工确认的范围、来源与状态应随审计保留。

## HTTP 接口如何联调

工作台 API 根地址为 `/deposit/api/v1`。登录为 `POST /deposit/api/login`，当前会话为 `GET /deposit/api/session`。保存会话 Cookie，写操作使用浏览器的同源 Origin 和会话的 `X-CSRF-Token`。普通字段提交 JSON，文件提交浏览器生成的 multipart 表单，每次一个 `file` 字段。页面在客户端编排多选批次。成功台账下载沿用 `/deposit/api/rate/ops/ledger/export.xlsx`。

| 检查目标 | HTTP 结果与处理 |
| --- | --- |
| 未登录读取受保护 API | 401，重新登录后再继续 |
| 请求来源或 CSRF 无效 | 403，核对外部 URL、代理和会话 |
| 版本过时或幂等冲突 | 缺 `If-Match` 为 428；已保存函的旧版本写入返回 412（`STALE_VERSION`）。季度标注版本冲突或相同幂等键改送不同内容返回 409 |
| 文件字段、利率、日期或筛选无效 | 读取 4xx 响应中的错误码、说明及明细，按原行修正。请求体过大可返回 413 |

接口逐项列出查询参数、请求体和响应，两个主页面的操作路径见[工作台 OpenAPI](workbench.openapi.yaml)和[交互说明](interaction.md)。

## 修改后的最小回归

在仓库根目录执行源文件和静态资源检查。随后用独立数据目录走浏览器业务链。单纯通过语法检查不能验证识别与核对结果。

```bash
python -m compileall -q app/icbc_review
for js in app/web/workbench/{app,balance,editor,session}.js app/scripts/*.cjs; do
  node --check "$js" || exit 1
done
```

先准备一个合成产品户、一段函率和一笔匹配交易。核对成功台账的户、日期及利率。随后分别试同文件重传、同账号不同函、冲突交易保留旧值、扫描草稿原样保存、同版本并发保存。余额改动另做零余额、余额利率空值、季度无凭证、历史补录晚到和季度人工标注后的页面与导出对照。最后重开同一隔离目录，验证数据、有效会话及事件重投。验收示例与期望结果见[需求规格](requirements.md)。
