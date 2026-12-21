# Video Watermark Trace API 与命令行契约草案

> 本文保留早期设计。联调和生成类型请使用[正式 OpenAPI](openapi.json)，运行命令见[后端使用说明](../README.md)。

## 待前端确认的 U 盘命中查询（尚未开放 HTTP 路由）

拟新增 `GET /api/v1/traces/{trace_id}/export-observations`，保留原有 `terminal-events` 接口。查档页单独展示“U 盘成品命中”，两块内容独立加载、翻页和重试。使用具备 `trace:read` 的本地个人账号，编号为 8 位小写十六进制。每页默认 20 条，`limit` 取 1 至 100，下一页原样传回 `cursor`，切换编号时清空游标。

```json
{
  "items": [{
    "event_id": "11111111111111111111111111111111",
    "trace_id": "12345678",
    "terminal_id": "22222222222222222222222222222222",
    "observed_at": "2026-01-01T00:00:00Z",
    "fingerprint_prefix": "0123456789ab",
    "candidate_count": 2
  }],
  "next_cursor": null
}
```

按 UTC 命中时间倒序，同一时间按事件编号倒序。事件和终端编号均为 32 位小写十六进制。卷指纹仅显示前 12 位。候选数大于 1 时显示“同一文件匹配多个编号，需复核”。一次命中可出现在多个编号下，按事件编号识别同一记录。命中时间仅表示检测时间，不能据此确定复制人、违规行为或写盘结果。

已登记但无命中返回 200 和空列表，末页游标为空值。错误沿用查档约定，401 未认证、403 无权限或需个人账号、404 未登记、422 参数或游标无效、503 暂不可查。查询失败时保留已显示的登记和写盘回执。

## 早期设计

供前后端联调评审，首版 HTTP 路径使用 `/api/v1`。这份草案定义文件水印链路的接口、命令和返回约定，供两边独立开发和模拟联调。

## 仓库分工

| 仓库 | 内容 |
| --- | --- |
| `video-watermark-trace-frontend` | React、TypeScript 和 Vite。浏览器版与 Tauri 桌面版共用一套界面。Rust 负责桌面窗口和启动本机后端等交付工作。 |
| `video-watermark-trace-backend` | Python、FastAPI、视频处理任务、SQLite 审计和共享水印核心。两款独立命令行工具也在这里开发，复用同一套媒体和水印逻辑。 |

两个仓库可以放在同一个父目录下。HTTP 接口以[后端 OpenAPI 契约](openapi.json)为准，凭证发放、同源代理和上传限制见[联调说明](../README.md)。前端按指定版本生成类型或校验请求。实现后，用 FastAPI 导出的描述检查接口与契约是否一致。`v1` 优先通过新增可选字段和独立端点扩展，已约定字段的含义保持兼容。 [FastAPI OpenAPI 文档](https://fastapi.tiangolo.com/tutorial/first-steps/#check-the-openapijson)

## 首个可联调版本

首个联调版本覆盖授权录像导入、加水印导出、泄露样本提取和编号查记录。原片保持不变，交付副本统一输出为 MP4 容器及 H.264 视频，原片有音轨时保留可播放音轨。隐形水印始终添加，显性水印默认关闭并由用户开启。界面允许选择本机文件，但服务端只处理上传或已登记素材，不接受用户提供的任意服务器路径。

摄像头实时接入、按时间段回放、同机阻断和写盘审计仍是主系统需求。它们按现场条件单独扩充契约，不作为跑通文件水印链路的前提。

## HTTP API

| 方法和路径 | 输入 | 输出 |
| --- | --- | --- |
| `GET /api/v1/health` | 无，允许匿名访问。 | `200`，返回 `{"status":"ok"}`。表示 HTTP 服务可响应。 |
| `GET /api/v1/me` | 已认证会话。 | `200`，返回 `account_id` 和 `permissions`，供界面显示账号和可用操作。 |
| `POST /api/v1/assets` | `multipart/form-data`，字段 `file` 和 `purpose`。用途为 `source`（待分发的授权录像）或 `sample`（待查片段）。 | 文件接收成功后返回 `201`，含 `asset_id`、`purpose` 和 `expires_at`。 |
| `POST /api/v1/jobs` | `Idempotency-Key` 请求头。JSON 包含 `type`、`asset_id`，加水印任务可带 `visible_watermark`。 | `202`，返回 `job_id`、当前 `status`，并用 `Location` 指向任务查询地址。 |
| `GET /api/v1/jobs/{job_id}` | 任务编号。 | `200`，返回进度、成品引用、提取结果或失败原因。 |
| `GET /api/v1/artifacts/{artifact_id}` | 成品编号。 | `200`，返回 `video/mp4`，响应头提供建议下载文件名。 |
| `GET /api/v1/traces/{trace_id}` | 读出的候选溯源编号。 | `200`，返回可查询的正式水印记录，字段见下文。无对应记录时返回 `404`。 |

素材上传和任务参数分开，所以文件使用表单上传，后续创建任务使用 JSON。 [FastAPI 文件上传文档](https://fastapi.tiangolo.com/tutorial/request-files/)

### 认证与访问权限

首轮联调可用后端映射到固定测试账号的 Bearer 凭证，同时验证普通导出和调查两种权限。现场账号如何接入等部署方案确定后再定。`permissions` 首版可含 `watermark:embed`、`watermark:extract`、`trace:read`。客户端用它显示可用操作，后端根据当前认证账号和对应资源的授权逐次核验上传、任务提交、状态查询、成品下载和溯源查询。请求体中的账号、角色和权限字段校验失败。HTTP `401` 表示凭证缺失或无效，`403` 表示账号无该类操作权限，`404` 也用于隐藏超出访问范围的具体资源。`GET /api/v1/health` 仅用于启动探测。

2026-12-03 补充个人账号接入：服务端通过 `config.yml` 的 `auth_mode` 在启动时选择 `dev`（默认）或 `local`。`local` 接受本机命令签发的个人 Bearer 凭证，存在任一联调凭证环境变量即拒绝启动，认证失败不回退另一来源。账号和凭证管理仍为本机命令，不新增 HTTP 登录或管理端点；`/me`、权限及业务请求/响应结构保持兼容。停用、撤销、到期和角色变化影响后续请求，历史受理权限快照保持不变。

所有受保护接口补充 `503 / service_unavailable` 的认证存储故障语义，复用现有错误结构；无效凭证仍是 `401`。503 是暂不可用，不应被前端误判为凭证失效并自动清空身份；健康检查不依赖每次认证，仍可能返回 200。具体配置及命令见 README，真实浏览器联调另行记录。

### 任务提交、重试与文件保留

- `embed` 使用 `source`，`extract` 使用 `sample`。显性选项省略时取 `false`。服务端为正式 `embed` 任务签发并登记唯一溯源编号，记录请求者身份和当时的权限，按配置叠加显性水印，始终嵌入隐形水印。
- 前端每次发起单独处理时生成一个 `Idempotency-Key`，建议使用 UUID，超时重发沿用原键。完成认证和权限校验后，同账号、同键、同参数返回原任务的编号和当前状态，同键异参返回 `409`。创建任务和绑定键同时持久化，去重范围覆盖任务记录的保留期。用户主动再次处理时生成新键。`202` 表示已受理，前端轮询 `Location` 到终态。 [HTTP 202 语义](https://www.rfc-editor.org/rfc/rfc9110.html#name-202-accepted)
- `expires_at` 为暂存素材的到期时间，成品的到期时间由加水印结果中的 `artifact_expires_at` 提供。素材到期后提交新任务返回 `404`，已受理任务保留所需输入直到结束。成品到期后下载返回 `404`。暂存素材、成品和溯源记录分别设置保留策略，录像服务器原片由原平台管理。
- 文件应按大小限制流式接收，并在登记前探测媒体是否可识别。同步受理阶段的错误采用 `{"error":{"code":"...","message":"..."}}`，例如文件超过限制返回 `413` 和 `file_too_large`，参数非法或素材用途不符返回 `422` 和 `invalid_request`，重复键参数冲突返回 `409` 和 `idempotency_conflict`。受理后的媒体解码或处理错误通过任务的 `failed` 状态反馈。 [FastAPI 错误处理文档](https://fastapi.tiangolo.com/tutorial/handling-errors/)

### 请求和结果示例

同一个任务接口支持 `embed`（加水印）与 `extract`（读水印）。`extract` 只接收任务类型与待查样本编号。

```json
{
  "type": "embed",
  "asset_id": "asset_example",
  "visible_watermark": false
}
```

```json
{
  "type": "extract",
  "asset_id": "sample_example"
}
```

创建任务示例返回 `{"job_id":"job_example","status":"queued"}`，响应头 `Location` 为 `/api/v1/jobs/job_example`。

任务状态从 `queued` 进入 `running`，最后进入 `succeeded` 或 `failed`，出错也可从 `queued` 直接进入 `failed`。`progress` 为 0 到 100 的整数，无法估算时为 `null`。仅 `succeeded` 提供 `result`，仅 `failed` 提供 `error`，其余对应字段为 `null`。加水印任务在产物可交付且正式水印记录已登记后才标记成功。服务重启后按持久化状态恢复任务，无法安全恢复的任务进入 `failed`，供用户重新提交。

```json
{
  "job_id": "job_example",
  "type": "embed",
  "status": "succeeded",
  "progress": 100,
  "result": {
    "artifact_id": "artifact_example",
    "artifact_expires_at": "2026-12-02T06:00:00Z",
    "trace_id": "trace_example"
  },
  "error": null
}
```

```json
{
  "job_id": "job_read_example",
  "type": "extract",
  "status": "succeeded",
  "progress": 100,
  "result": {
    "decode_status": "candidate_found",
    "matches": [
      {"trace_id": "trace_example", "start_ms": 0, "end_ms": 3000}
    ]
  },
  "error": null
}
```

- `decode_status` 可为 `candidate_found`、`not_detected` 或 `inconclusive`。提取流程正常运行但未检出水印，任务仍是 `succeeded`。
- `matches` 可含多个候选编号。片段时间从待查文件开头计算，无法可靠定位时相应时间字段可为 `null`。空数组表示当前没有可用候选编号。
- 素材、任务、成品和溯源编号由调用者当作不透明字符串使用。HTTP 时间戳统一输出 UTC，使用带 `Z` 的 ISO 8601 时间格式。界面按本地时区显示。

### 正式水印记录

`GET /api/v1/traces/{trace_id}` 供调查人员使用，首版返回来自已生成成品的正式记录。

```json
{
  "trace_id": "trace_example",
  "asset_id": "asset_example",
  "issued_at": "2026-12-01T05:55:00Z",
  "artifact_ready_at": "2026-12-01T06:00:00Z",
  "requested_by": {
    "account_id": "account_example",
    "permissions_at_request": ["watermark:embed"]
  }
}
```

`issued_at` 表示编号签发时间，`artifact_ready_at` 表示成品就绪时间。实际写入 U 盘、文件外发、下载请求等事件各自记录事件时间与采集来源，等对应能力接入再提供事件查询。命中水印编号时可定位到对应分发副本和申请账号，调查人员结合片段内容、账号及设备记录核对实际发生的操作。独立读工具返回候选编号和本地校验结果，授权查档才显示身份信息。

## 为后续功能保留的边界

| 后续功能 | 现在定下的边界 |
| --- | --- |
| 录像服务器查询、历史回放和按时间段导出 | 服务端可将获准的录像片段登记为同类 `asset_id`，记录来源、摄像头编号和原始时段。水印任务仍接收 `asset_id`。现场厂商接口确认后再定义查录像、取片段和播放接口。 |
| 同机 USB、移动硬盘和网络外发管控 | Windows 终端组件独立执行策略，将受信事件关联到 `artifact_id` 或 `trace_id`。事件保留发生时间、采集来源及允许、阻断或失败的结果。应用中的下载成功和终端确认实际写盘分别记账。首版写盘上报和查询已加入[主 OpenAPI](openapi.json)。 |
| 更换开源水印模型、手机拍屏溯源 | 按水印格式和解码配置记录版本，保留已交付格式所需的解码能力。换模型、拍屏校验和抗转码效果用样本评估，前端继续使用统一的候选结果。水印载荷容量及校验设计由原型验证后再固定。 |
| 网上主动搜索和案件复核 | 经授权获取的样本仍走 `sample` 上传和 `extract` 任务。搜索来源、人工复核结论可作为之后的独立记录。 |

先用单文件上传和轮询跑通首个联调版本。任务取消、断点续传和服务端进度推送按真实文件大小、耗时及使用反馈再定。

## 独立命令行

提供两个独立入口 `vwt-embed` 和 `vwt-extract`，可各自打包与运行。两个入口在代码中共用水印核心，并直接处理本机文件。示例中的文件和编号需替换成实际值。

```powershell
vwt-embed "input.mp4" --output "export.mp4" --trace-id "<已分配的编号>"
vwt-embed "input.mp4" --output "visible.mp4" --trace-id "<另一个编号>" --visible-text "授权调阅"
vwt-extract "sample.mp4" --json
```

- `vwt-embed` 的必填参数是输入、输出和水印编号。省略 `--visible-text` 时只加隐形水印。输入原片不修改，已存在的输出文件默认不覆盖。独立测试可以使用工具认可的测试编号。需要关联正式导出记录时，使用受控系统签发并登记的编号。
- `vwt-extract` 只需要待查片段与本地工具自带的解码配置，无需原始录像或调用后端。结果字段与 API 中的提取 `result` 一致。正式身份与操作记录由具备权限的人员通过主系统查询。
- 加上 `--json` 时，标准输出提供一条 JSON 结果，日志进标准错误。退出码 `0` 表示命令按预期运行，包含未检出或无法确认，`1` 表示处理或文件错误，`2` 表示命令参数错误。自动化先看退出码，再读取 `decode_status`。

### FFmpeg 线程选项

两个命令还支持 `--ffmpeg-threads N` 和 `--ffmpeg-filter-threads N`，默认 `0` 表示沿用自动行为，正整数分别限制视频编解码和简单滤镜线程。负数或非整数返回参数退出码 2。参数仅作用于本次独立工具调用，不自动读取后端配置，也不改变 HTTP 契约。Worker 在 `config.yml` 使用对应的 `ffmpeg_threads` 和 `ffmpeg_filter_threads`。

### 64 位载荷实验入口

CLI 增加可选参数 `--experimental-payload64`，不改变 HTTP 契约、默认格式或默认 JSON 结构。嵌入时该选项要求 `--trace-id` 为 16 位十六进制，省略时仍要求 8 位；不匹配返回参数退出码 2。提取时开启该选项会检查旧、新两种载荷，返回所有校验通过的候选；新编号保留为完整 16 位小写字符串。开始、结束时间仍可为空。

```powershell
vwt-embed 'input.mp4' --output 'experimental64.mp4' --trace-id 0123456789abcdef --experimental-payload64 --json
vwt-extract 'sample.mp4' --experimental-payload64 --json
```

模型指定方式、显性水印叠加、已有输出不可覆盖和退出码沿用既有命令。当前实验入口只使用 CPU，不自动生成正式编号或业务查档记录；API/Worker 仍采用旧格式。无法确认的启发式提示沿用旧格式，64 位格式尚未独立标定。实验模式并非所有水印算法的自动识别，也不表示通过标准完整验收。

### CPU 缓存实验入口

仅 `vwt-embed` 新增 `--experimental-cpu-cache`，默认关闭。开启后用 CPU 每八帧首帧预测一次扰动，按最多四帧处理，逐帧叠加隐形水印。只支持当前已验证的官方 YUV/256/repeat/低分辨率感知掩码配置；不匹配的配置返回处理错误。可以与显性水印、FFmpeg 线程选项和 64 位实验载荷组合使用。

```powershell
vwt-embed 'input.mp4' --output 'cache.mp4' --trace-id 31f4e1bf --experimental-cpu-cache --json
vwt-extract 'cache.mp4' --json
```

提取不需要缓存开关；向 `vwt-extract` 传该参数返回退出码 2。64 位载荷读取仍需 `--experimental-payload64`。嵌入返回结构、输出保护和退出码不变。共用引擎每次导出和重试新建缓存，基础模型的传播间隔及提取配置不被改写。独立 CLI 不登记业务查档记录。服务端可用 `videoseal_experimental_cpu_cache: true` 配合 `videoseal_device: cpu` 为新嵌入任务选择旧载荷缓存版本，默认关闭；HTTP 字段不变。既有任务及同一幂等请求沿用已存版本，调查提取不随嵌入开关变化，Worker 按任务版本执行并回读、登记。启停和重启顺序见 README。此实验入口不承诺稳定性能改善或标准达标。

## 开工时的验证顺序

按约定先在后端仓库放可供前端读取的 OpenAPI 契约和模拟样例。水印原型用同一原片生成两个编号不同的成品，再分别从原样和裁剪压缩样本提取。前端按同一份契约覆盖导入、排队、失败、未检出和候选命中。联调再验证重复提交只产生一条任务、跨账号资源访问受限、成品到期后仍可按授权查询其溯源记录。
