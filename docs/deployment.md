# 部署与恢复手册

适用于同时提供「利率函核对」「余额表核对」的 Web 工作台。经办人在 Windows 浏览器访问。Linux 服务负责存储、离线识别和导出。最近可核对的正式切换记录为 2026-12-01 19:23。记录中的 77 个应用文件与冻结清单一致，清单 SHA-256 为 `79a5e7d4d5488a04e37a9004f1513e6a281805bd8d6f612bbb139e947b06f06d`。镜像另有独立的镜像 ID，部署时应分别记录。下文路径和域名均为示例。

## 一、选择启动方式

|现场条件|启动前要准备什么|适用参数|
|---|---|---|
|全新安装、空白试用|独立可写目录、单独的认证文件、核准镜像|首次加 `--initialize-workbench`，以后使用同一目录并移除此参数|
|旧服务仅有三个业务库|停写快照、原件、由同一快照验证通过的工作台影子库|先执行第三节的首次迁移，再按第四节常规启动|
|已运行工作台|实际使用的四个业务库及原件、会话库、原认证文件、原有基线挂载|沿用原工作区与路径，直接执行第四至六节|

历史 NAS 模板曾启动旧版利率函页面。现行工作台显式使用 `--workbench --workspace deposit`。已有服务升级时核对运行容器的实际挂载和启动参数，特别留意旧模板里的默认镜像、网络和数据目录。

## 二、镜像、凭据与持久化目录

容器内以 Linux UID/GID `1000:1000` 运行，监听 `18767`。正式构建使用 Ubuntu 24.04、Python 3 虚拟环境、Pillow、xlrd、LibreOffice Writer、中文字体、Node.js、离线 PP-OCR 及 PDFium。历史构建约定为 Node.js 22 和 `@arcships/light-ocr@0.5.5`，需带与 CPU 架构、Linux C 库相符的原生包和模型。加载中文 Word、PDF 和扫描件分别依赖字体/转换器、PDF 渲染器和 OCR 模型，单独安装 Python 依赖不足以验收这些功能。

有核准镜像时按镜像摘要取用。从源码构建时按仓库根目录的构建说明准备依赖，再在根目录运行 `docker build -t deposit-workbench:local .`。历史冻结用 Dockerfile 从构建上下文复制 `node` 与 `runtime/node_modules/`。构建输入应包含同版 `app/` 下的 Python 模块、机构字典、JS 辅助程序和两套页面静态资源。启动前记录应用清单及镜像 ID，保留上一版镜像。

|容器位置|模式|用途|
|---|---|---|
|`/opt/deposit/app`|只读|应用、前端、机构参考字典与识别辅助程序|
|`/data/rate_review/`|可读写|四个业务库 `rate.sqlite3`、`transactions.sqlite3`、`operations.sqlite3`、`workbench.sqlite3` 及 `files/` 下的原件|
|`/data/auth/auth.sqlite3`|可读写|会话及限流状态。整个 `/data` 应作为一组备份|
|`/run/secrets/admin.json`|只读单文件|认证校验文件。Linux 宿主文件须为普通文件、仅属主有权访问且容器运行用户可读|
|`/workbench-baseline`|只读|从旧系统首次转换时冻结的 `rate_review/`，含三个源库和对应原件。后续沿用同一份输入|
|`/tmp`|临时可写|文档转换及识别临时文件。镜像根文件系统可设为只读|

**只在全新环境创建凭据。** 以下命令在仓库根目录的 Linux 终端执行。示例假设部署操作用户就是宿主的 UID 1000，目录位于其私有、支持 POSIX 权限的文件系统。使用其他宿主布局时先为容器 UID 准备相应权限。程序从终端隐藏输入密码，创建文件采用排他写入。已有安装继续使用当前凭据挂载，发布期间重新生成会使现有会话失效。

```bash
umask 077
export DEPOSIT_STATE_DIR="$HOME/deposit-state"
mkdir -p "$DEPOSIT_STATE_DIR/data" "$DEPOSIT_STATE_DIR/secrets"
PYTHONPATH=app python3 -c 'import getpass,sys; from icbc_review.deposit_auth import write_credentials; write_credentials(sys.argv[1], getpass.getpass("New password: "))' "$DEPOSIT_STATE_DIR/secrets/admin.json"
```

## 三、已有三库首次迁入工作台

1. 在维护窗口停止写入，等识别与登记投递完成或登记仍待处理的项目。保全停写时点的原件、登录状态、认证挂载、镜像和部署配置。对三个 SQLite 库做一致性备份并逐库检查 `PRAGMA integrity_check`，以这种自包含的备份作为输入。备份目录含 `files/` 和三个数据库文件。转换器会检查 `-wal`、`-shm` 和 `-journal` 等边车。发现边车应重新取得一致快照，直接删除边车可能损坏数据。
2. 将同一份冻结备份只读挂载到例如 `/restore/rate_review`。在备份以外准备独立的可写目录 `/release`，输出文件名须尚未使用。从代码根目录执行下列三步。每步检查退出码再继续。

```bash
PYTHONPATH=app python3 -m icbc_review.rate_workbench_baseline preview --backup /restore/rate_review --workspace deposit
PYTHONPATH=app python3 -m icbc_review.rate_workbench_baseline apply --backup /restore/rate_review --workspace deposit --output /release/workbench.sqlite3
PYTHONPATH=app python3 -m icbc_review.rate_workbench_baseline verify --backup /restore/rate_review --workspace deposit --output /release/workbench.sqlite3
```

3. `preview` 计算预期结果，`apply` 只建立一个新库，`verify` 从输入重建并核验目标。退出码 0 表示校验干净，2 表示输入或产物受阻，3 表示存在已记录的转换例外。遇到例外应让经办人逐项核对影响并留存处置。核对三库、原件摘要、可追溯对象、行数和例外后，在独立业务副本上验证登录、历史读取和新旧程序的回退。
4. 在正式停写期间复核最终快照与试迁数据的关系，把已核验的影子库安装到实际数据卷的新路径 `rate_review/workbench.sqlite3`，属主应与其余数据库一致。启动时通过 `--workbench-baseline-dir /workbench-baseline` 挂载生成该影子库时使用的源输入。已接入且有新增写入的工作台继续使用现有库。重复安装影子库会丢失此后的业务变化。

## 四、运行和反向代理

下面是新建隔离实例的示例。镜像内的 Python、Node 和 OCR 路径采用冻结包布局。先配置 `DEPOSIT_IMAGE` 和 `DEPOSIT_STATE_DIR` 指向已准备的镜像与独立目录。回环端口 18767 需空闲。此例的 HTTP 入口只适用于本机验证。

```bash
export DEPOSIT_IMAGE=deposit-workbench:local
export DEPOSIT_PUBLIC_URL=http://127.0.0.1:18767/deposit
docker run --name deposit-lab --user 1000:1000 --read-only \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 128 \
  --memory 2g --cpus 2 --tmpfs /tmp:rw,nosuid,nodev,size=512m \
  -p 127.0.0.1:18767:18767 \
  --mount "type=bind,src=$DEPOSIT_STATE_DIR/data,dst=/data" \
  --mount "type=bind,src=$DEPOSIT_STATE_DIR/secrets/admin.json,dst=/run/secrets/admin.json,readonly" \
  --entrypoint /opt/venv/bin/python "$DEPOSIT_IMAGE" \
  -m icbc_review.deposit_server --host 0.0.0.0 --port 18767 \
  --data-dir /data --auth-file /run/secrets/admin.json \
  --node /usr/local/bin/node --ocr-module /opt/ocr/node_modules/@arcships/light-ocr \
  --public-url "$DEPOSIT_PUBLIC_URL" --workbench --workspace deposit --initialize-workbench
```

示例为前台进程。常规运行时，在 Compose 或服务编排中保留实际参数，去掉首次初始化开关。迁移及既有生产实例额外挂载原基线目录，加上 `--workbench-baseline-dir /workbench-baseline`。新旧服务各用自己的数据副本或停写切换。同一 `/data` 只能由一个写实例持锁。使用回环监听的宿主代理，或用私网代理直连容器，上游端口只对该链路可见。

对外访问使用受信任证书，将 `--public-url` 显式设置为浏览器实际访问的地址，例如 `https://rates.example.org/deposit`。非回环地址必须使用 HTTPS。地址路径固定为 `/deposit`。NGINX 若与已发布回环端口位于同一宿主，可在该 HTTPS 站点配置中加入以下规则，使用私网上游时替换 `proxy_pass` 地址。配置通过 `nginx -t` 后按现场流程加载。

```nginx
location = /deposit { return 308 /deposit/; }
location ^~ /deposit/ {
    client_max_body_size 24m;
    proxy_pass http://127.0.0.1:18767;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_next_upstream off;
}
```

上例的 `proxy_pass` 保留完整请求路径。浏览器的 Cookie 限定 `/deposit/`，HTTPS 环境带 `Secure`，使用 `HttpOnly`、`SameSite=Strict`，会话绝对有效期 24 小时。服务核对写请求的 `Origin` 和会话 CSRF 令牌。代理请求体上限为 24 MiB，应用接收的单个上传文件上限为 16 MiB。

## 五、切换与回退

1. **切换前。** 记录当前镜像 ID、应用清单、工作区、启动参数、三个持久化挂载及实际属主。在停写点保全四库、原件、会话、原认证和只读基线。记录原件摘要、业务表行数、账户人工值、交易/登记事件、审计和待处理队列。备份放入受控保存区。
2. **隔离演练。** 将一致副本挂到独立目录，用候选镜像启动。比较数据变化及可解释的升级审计，进行下一节的读写验收。在独立副本验证上一版读回和回退，既有人工维护值、待核草稿、登记和历史记录均应可追溯。
3. **正式切换。** 在停写窗口重新封存最终状态。使用已验镜像、相同工作区、原数据卷、原认证与原基线启动，按隔离演练的预期核对。安装完成后先做用户入口登录、账务只读对照和静态资源核验，再恢复业务写入。
4. **回退。** 尚未放开写入时，保留候选产生的证据，以已演练的旧镜像和与旧版匹配的封存数据恢复。若已经发生写入，先停写，保全新增原件、交易、人工更正、审计、回执及事件，再按切换边界核对并补偿新数据，确认后恢复旧服务。直接覆盖停写前备份会丢弃切换后的业务。

## 六、验收与故障定位

匿名检查使用真实浏览器入口的协议、域名、端口，并保留 `/deposit`。以下命令不需要凭据。

```bash
curl -sS -o /dev/null -w '%{http_code}\n' "$DEPOSIT_PUBLIC_URL/"
curl -fsS "$DEPOSIT_PUBLIC_URL/api/session"
curl -sS -o /dev/null -w '%{http_code}\n' "$DEPOSIT_PUBLIC_URL/api/v1/ledger"
```

依次期望首页返回 303 至登录页，会话接口返回 `{"authenticated": false}`，工作台账本接口返回 401。Windows 浏览器从同一入口登录，打开利率函页和余额页并导出成功台账。在隔离副本上上传一份合成函、关联交易及余额，检查原文预览、用户可见字段和导出。另用扫描件走一次实际 OCR。再次启动后应能读回历史与尚有效的会话。

|现象|先核查什么|
|---|---|
|登录页面出现，提交时报 403|浏览器地址与 `--public-url` 的协议、主机、端口、HTTPS 终止位置与前缀转发及登录后写操作的 CSRF 令牌|
|入口或静态资源 404|代理是否移除了 `/deposit/`，是否启用 `--workbench`，前后端静态文件是否与同版清单一致|
|提示凭据文件无效或启动权限错误|单文件挂载是否指向正确文件，属主与 0600 权限，容器 UID 对数据目录的写权限|
|工作区、数据库格式或冻结来源不匹配|核对实际卷、固定工作区、四库及冻结输入。先在副本调查。启用空库初始化掩盖不了已有业务的不匹配|
|提示数据目录锁被占用|核对旧实例与目标挂载。数据目录上的独占锁用于隔离两个写进程|
|识别一直无结果，或 Word/PDF 预览失败|登录后看 `/deposit/api/status` 和对应收件状态、脱敏错误阶段。检查 Node、原生库/模型、PDFium、LibreOffice、字体、临时空间和资源限制。OCR 显示 `configured` 只验证了配置，需用实际文件走完识别|
|应用恢复后历史为空或会话失效|比对现行挂载与停写清单、认证文件摘要、工作区标识及会话有效期，完成核对前暂停写入|

应用包中的 `app/icbc_review/deposit_server.py` 和 `app/icbc_review/deposit_auth.py` 定义启动与登录行为。`app/icbc_review/rate_workbench_store.py` 和 `app/icbc_review/rate_workbench_baseline.py` 定义存量校验与首次转换。如采用不同硬件、代理或依赖重新构建，应在目标环境重新验收转换、OCR、登录和业务读取。
