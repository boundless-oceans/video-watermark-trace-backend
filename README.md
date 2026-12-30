# 录像水印后端

[文档导航](docs/README.md) · [正式接口](docs/openapi.json)

[`docs/openapi.json`](docs/openapi.json) 是 HTTP 契约，包含请求和响应示例。设计背景和独立工具命令见 [API 与命令行契约草案](docs/API与命令行契约草案.md)。后端支持历史录像选择、水印导出、成品下载、样本提取和授权查档。水印嵌入和提取也可通过独立命令运行。

## 在 Windows 上联调演示

将前后端仓库放在同一父目录。按下文准备后端 Conda 环境、FFmpeg、FFprobe 和 VideoSeal 权重，并按前端 README 安装前端依赖。前端仓库的启动脚本会使用同一份后端配置启动 API、Worker 和 Vite。在前端终端运行：

```powershell
conda activate vwt
node scripts/start-local-demo.mjs --check
node scripts/start-local-demo.mjs
```

先确认检查通过，再启动服务。若 API 和 Worker 使用不同的 Python，按前端 README 的 `.env.demo.local` 示例指定两者，或使用脚本的 `--python` 和 `--worker-python` 参数。检查会确认模型文件可读，实际启动还会加载模型。等终端显示「本地演示已就绪」后，从浏览器打开 `http://127.0.0.1:5173`，切到「真实模式」。

使用 `local` 模式时，先按下文创建导出和调查账号并签发个人凭证。管理命令须使用与启动脚本相同的 `VWT_CONFIG` 和 `VWT_DATA_DIR`。演示可用几秒钟的授权 H.264 MP4。用导出账号上传并下载成品，再切换调查账号，提取成品中的编号并查档，核对导出账号与成品记录。结束时在启动终端输入 `q` 并回车。

2026-12-03 在现有 Windows 环境验证了前端启动脚本的 `--check`、实际启动和 `q` 退出。通过 Vite 代理使用两个临时个人账号，完成 3 秒、640×384 合成视频的 CPU 水印导出、成品下载、提取和查档，核对了编号、导出账号和受理时的权限。提交任务至轮询成功分别约为导出 34 秒、提取 10 秒，包含排队和成品回读等环节。此耗时仅对应本机单次演示。换机时仍需按本节准备依赖并运行环境检查。

如果只启动后端或需要单独排查服务，在后端仓库按下面的步骤运行。

## 启动后端原型

首次在后端目录创建 Conda 环境。环境使用 Python 3.10，应用依赖统一从 `requirements.txt` 安装。 [Conda 环境文档](https://docs.conda.io/projects/conda/en/latest/user-guide/tasks/manage-environments.html)

```powershell
conda env create -f environment.yml
```

每次需要运行后端时，在当前终端手动激活环境。

```powershell
conda activate vwt
$vwtPython = 'python'
```

也可用 Python 3.10 或更高版本创建 `venv`。选用该方式时，运行以下命令设置本次 PowerShell 会话使用的 Python。

```powershell
python -m venv .venv
$vwtPython = '.\.venv\Scripts\python.exe'
& $vwtPython -m pip install -r requirements.txt
```

用选好的环境生成本次联调凭证并启动服务。

```powershell
$env:VWT_DEV_EXPORT_TOKEN = (& $vwtPython -c "import secrets; print(secrets.token_urlsafe(32))")
$env:VWT_DEV_INVESTIGATOR_TOKEN = (& $vwtPython -c "import secrets; print(secrets.token_urlsafe(32))")
& $vwtPython -m uvicorn vwt_api.app:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

两个凭证在进程启动时读取；未设置时只能使用匿名的健康检查。完整契约在 `docs/openapi.json`，运行中的 `/openapi.json` 反映当前已实现的接口。原型把结构化 HTTP 日志写到标准错误，每条包含请求 ID、路由、耗时和 HTTP 状态，不记录请求头或正文。

## 后端运行配置

启动时读取后端目录的 [`config.yml`](config.yml)。非默认配置文件可通过 `VWT_CONFIG` 指定。配置更新后重启服务。素材和成品的到期时间在各自登记时写入。

| 字段 | 默认值 | 用途 |
| --- | --- | --- |
| `data_dir` | `data` | 视频和 SQLite 存储目录。相对路径以服务启动目录为基准。 |
| `recordings_root` | `null` | 本机录像登记命令的原片根目录。建议使用与 `data_dir` 独立的绝对路径。 |
| `playback_session_ttl_minutes` | `30` | 调阅会话自申请起的有效分钟数，取值 1 至 1440。 |
| `ffmpeg` | `ffmpeg` | 执行器解码和导出视频用的工具，可写绝对路径或 PATH 上的命令名。 |
| `ffprobe` | `ffprobe` | 探测工具，可写绝对路径，也可使用 PATH 上的命令名。 |
| `visible_watermark_font` | `null` | 导出和调阅的显性水印字体文件，建议填写支持中文的绝对路径。可用 `VWT_VISIBLE_WATERMARK_FONT` 覆盖。留空沿用平台默认选择。详见 [Linux 验收](docs/design/Linux部署与验收计划.md)。 |
| `ffmpeg_threads` | `0` | 水印导出及提取使用的视频编解码线程数；`0` 沿用 FFmpeg 自动行为，正整数限制视频编解码线程。 |
| `ffmpeg_filter_threads` | `0` | 水印处理简单滤镜的线程数；`0` 沿用 FFmpeg 自动行为，正整数限制滤镜线程。 |
| `probe_timeout_seconds` | `30` | 单次探测的最长等待时间，单位为秒。 |
| `import_remux_timeout_seconds` | `60` | H.264 MPEG-PS 或服务端目录中 H.264/H.265 DAV 转封装为 MP4 的最长等待时间，单位为秒。 |
| `export_sample_min_seconds` | `30` | 导出成品启用分段抽检的最短视频时长，单位为秒。设为 `0` 时所有成品都用全片回读。 |
| `export_expand_inconclusive` | `false` | 实验选项。对满足抽检条件且至少 12 秒的视频，仅在某处结果不确定时将该处扩至 4 秒重读一次。 |
| `asset_retention_hours` | `24` | 素材登记时计算到期时间所用的小时数。 |
| `artifact_retention_hours` | `24` | 从成品登记开始计算的可下载时长。 |
| `auth_mode` | `dev` | `dev` 使用既有联调凭证；`local` 使用本机账号管理命令签发的个人凭证。启动时确定模式，修改后重启 API。 |
| `auth_token_ttl_hours` | `24` | 本机账号命令签发个人凭证时使用的有效期，单位为小时，必须是正整数。 |
| `videoseal_model` | `null` | 执行器加载的 `y_256b_img.jit` 文件。相对路径以执行器启动目录为基准。 |
| `videoseal_device` | `auto` | `auto` 在执行器能运行 NVIDIA CUDA 时用 GPU 嵌入水印，其余情况用 CPU。`cpu` 强制用 CPU。 |
| `videoseal_experimental_cpu_cache` | `false` | 为新嵌入任务选择 CPU 缓存实验版本；开启必须同时设置 `videoseal_device: cpu`。 |
| `visible_watermark_text` | `授权调阅` | 服务端显性水印首行显示这段文字和水印编号。第二行显示导出或调阅签发时间，取查档记录的 `issued_at`，按北京时间显示到秒。签发时间固定，不随录像进度变化。导出可关闭显性水印，调阅始终叠加。 |

`VWT_DATA_DIR`、`VWT_FFMPEG`、`VWT_FFPROBE` 和 `VWT_VIDEOSEAL_MODEL` 优先于配置文件中的对应字段。Bearer 联调凭证继续通过环境变量提供。

CPU 缓存实验可显式启用，保持隐形水印逐帧叠加：

```yaml
videoseal_device: cpu
videoseal_experimental_cpu_cache: true
```

开关只接受 YAML 布尔值，字符串 `"false"`、整数及 `true` 与 `auto` 的组合都会在启动时拒绝。API 和 Worker 各自在启动时读取配置；先部署支持双版本的 Worker，再重启使用新配置的 API，新嵌入任务才会记录缓存版本。两者使用相同数据目录、模型及兼容代码。只重启 Worker 不会改变现有 API 的提交策略，配置不热更新。

关闭实验时将开关改为 `false` 并重启 API；新嵌入任务恢复旧模式，已有缓存任务仍由双版本 Worker 完成。相同账号、相同幂等键和请求体的重试返回原任务，保留其版本；调查提取继续使用旧载荷解码配置。不要改写已排队任务的版本。若要回退至不支持缓存路由的旧代码，先排空缓存任务或暂停处理。默认开关保持关闭，实验性能与标准范围见 [验收记录](docs/design/标准依据与验收范围.md)。

CPU 测试机可先尝试下列组合，修改后重启 Worker。它来自本机短片对照，不保证在其他 CPU 或 CUDA 路径上更快。两个值是各编解码器、滤镜的限制，整条流水线及 PyTorch 会同时使用其他线程，不是整机线程总上限。PyTorch 的现有四线程上限保持原样；导入转封装及 FFprobe 探测沿用既有行为。

```yaml
ffmpeg_threads: 4
ffmpeg_filter_threads: 1
```

默认配置文件仍保留 `0/0`。Worker 启动日志 `ready` 输出所用数值；这些参数同时用于嵌入、成品抽检/全片回读和调查提取。负数、布尔值或小数在配置加载时拒绝。

## 本地加水印和提取

在后端仓库目录安装 `vwt-embed`、`vwt-extract` 与 PyTorch 依赖。已有旧版时重跑安装命令生成提取入口。两个命令直接处理本地视频，所用环境需能通过 `PATH` 找到 FFmpeg 和 `ffprobe`。导出需要 `libx264`，有显性文字时还需要 `drawtext` 滤镜。

```powershell
conda activate vwt
python -m pip install -e ".[watermark]"
```

下载官方 `y_256b_img.jit` 到本地，或者将下面的模型路径换成已有权重。工具在 CPU 上运行，加载前会校验权重文件。`test-media/` 已由 Git 忽略。 [VideoSeal 权重与用法](https://github.com/facebookresearch/videoseal/blob/main/docs/torchscript.md)

```powershell
New-Item -ItemType Directory -Force 'test-media/models' | Out-Null
Invoke-WebRequest 'https://dl.fbaipublicfiles.com/videoseal/y_256b_img.jit' -OutFile 'test-media/models/y_256b_img.jit'
$env:VWT_VIDEOSEAL_MODEL = (Resolve-Path 'test-media/models/y_256b_img.jit').Path

vwt-embed 'input.mp4' --output 'export.mp4' --trace-id 31f4e1bf --json
vwt-embed 'input.mp4' --output 'visible.mp4' --trace-id 3b83de6b --visible-text '授权调阅'
vwt-extract 'export.mp4' --json
```

- 也可以在单次调用中用 `--model` 指定权重路径。`--trace-id` 默认接受八位十六进制测试编号。通过 API 提交的导出任务由服务端预留编号，成品通过水印回读校验后才登记供查档。
- 每次导出都嵌入隐形水印。`--visible-text` 可再叠加一段文字。Windows 优先使用系统微软雅黑，也可以用 `--font-file` 指定包含所需字符的字体。
- 导出支持 MP4、MOV、MKV 中的 H.264/H.265 视频，输出固定帧率的 H.264 MP4。原 AAC 音轨直接复制，其他音轨转为 AAC。保留原片，输出路径的父目录须已存在，已有文件不可覆盖。加上 `--json` 时成功结果包含 `output` 和 `trace_id`。
- 提取只需待查文件和本地模型，支持 FFmpeg 可解码的 MP4、MOV、MKV 和 WebM。加上 `--json` 时返回 `decode_status` 和 `matches`。匹配项包含候选编号，当前片段起止字段返回 `null`。
- 提取每秒最多抽取约 8 帧，在约两秒一组的重叠窗口内合并四份重复载荷。校验通过返回 `candidate_found`。重复读数达到原型一致性阈值但校验未通过时返回 `inconclusive`。其余情况返回 `not_detected`。阈值来自小规模合成样本，检测效果仍需用实际视频验证。
- 两个命令正常完成都返回 `0`。参数错误退出码为 `2`，处理或文件错误为 `1`，错误信息写入标准错误。

独立工具通过 `--ffmpeg-threads`、`--ffmpeg-filter-threads` 设置相同限制，默认均为 `0`。它们不自动读取后端 `config.yml`，保持工具可独立运行；权重和工具路径仍按上文方式提供。可与显性水印或 64 位载荷实验选项一起使用。

```powershell
vwt-embed 'input.mp4' --output 'export.mp4' --trace-id 31f4e1bf --ffmpeg-threads 4 --ffmpeg-filter-threads 1 --json
vwt-extract 'export.mp4' --ffmpeg-threads 4 --ffmpeg-filter-threads 1 --json
```

## 独立工具的 64 位载荷实验选项

两个独立命令均可显式添加 `--experimental-payload64`。嵌入时必须提供 **16 位十六进制编号**，使用 64 位编号加 64 位校验、重复两份的实验载荷；提取时同时检查旧、新两种格式。省略该选项时仍使用旧格式及旧提取路径。沿用上文的权重环境变量或额外指定 `--model`。

```powershell
vwt-embed 'input.mp4' --output 'experimental64.mp4' --trace-id 0123456789abcdef --experimental-payload64 --json
vwt-extract 'experimental64.mp4' --experimental-payload64 --json
```

JSON 字段及退出码保持原样；新格式候选的 `trace_id` 为完整 16 位小写十六进制字符串，前导零保留。提取继续返回全部候选，不需要原片或预期编号。`inconclusive` 提示仍沿用旧格式的重复位启发式，尚未为 64 位格式独立标定。

此选项只用于独立实验，未开放给 HTTP API 或 Worker，也不会签发或登记正式导出记录。局部视频测试成功不代表完整标准达标或性能改善。正式业务默认仍为 `videoseal-repeat32-v1`。

## 独立工具的 CPU 缓存实验选项

默认 CPU 模式对已校验的 VideoSeal 模型保留四帧预测间隔。画面达到 1280×720 像素总量且本批仅有 1 到 4 帧时，复用单组计算逻辑以减少大画面复制，每批重新预测。更大的批次继续由原模型整批处理，避免拆分多个预测帧造成浮点舍入差异。可将环境变量 `VWT_TEST_CHECKPOINT` 设为本机模型路径，运行 `python -m unittest discover -s tests -p test_cached_repeat.py` 比对真实模型输出。

`vwt-embed` 可添加 `--experimental-cpu-cache`，使用八帧一组的扰动预测，并按最多四帧处理感知掩码和叠加。每帧仍叠加水印；这是传播与内存调度实验，耗时取决于设备和素材，尚不承诺稳定提速。省略该选项时沿用原路径。

```powershell
vwt-embed 'input.mp4' --output 'cache.mp4' --trace-id 31f4e1bf --experimental-cpu-cache --ffmpeg-threads 4 --ffmpeg-filter-threads 1 --json
vwt-extract 'cache.mp4' --json
```

只支持 CPU 及已验证的官方模型配置，可与 `--visible-text`、线程参数和 `--experimental-payload64` 同时使用。实验载荷仍要求 16 位编号，读取时仍带 `--experimental-payload64`；读取无需缓存参数，`vwt-extract` 不接受 `--experimental-cpu-cache`。JSON 与退出码不变，已有文件不可覆盖。

程序内复用引擎时，每次导出及重试自动创建新缓存，只复用基础模型；直接调用缓存适配器则必须自行保证每视频一个实例。两种实验配置分别为 `videoseal-repeat32-cpu-cache-experimental-v1` 与 `videoseal-repeat64-cpu-cache-experimental-v1`。Worker 按持久化版本执行旧载荷的缓存任务，业务新任务可由上述服务端配置选择缓存模式，默认关闭；HTTP 请求体不提供选择字段。64 位缓存仍限独立工具，标准符合性仍需完整验收。

## 启动水印任务执行器

先按上文安装水印依赖并取得模型，再用另一个 PowerShell 终端在后端仓库启动执行器。API 和执行器需使用同一个 `data_dir`。如果 API 终端设置了 `VWT_CONFIG` 或 `VWT_DATA_DIR`，在执行器终端也设置相同值。

```powershell
conda activate vwt
$env:VWT_VIDEOSEAL_MODEL = (Resolve-Path 'test-media/models/y_256b_img.jit').Path
python -m vwt_api.worker
```

也可以在 `config.yml` 的 `videoseal_model` 指定已下载的模型。执行器在启动时加载模型，按排队顺序处理 `embed` 和 `extract`。`python -m vwt_api.worker --once` 处理至多一条待办任务后退出，适合本机检查。每个数据目录运行一个执行器，重启后会重新领取中断的任务。处理状态与耗时以 JSON 日志输出到标准错误。

排查任务长期等待时，在后端主机上用服务的同一份配置运行：

```powershell
python -m vwt_api.queue_status --limit 10
```

命令只读输出导出、提取和调阅的待处理状态。JSON 中 `counts` 按类型统计全部排队和运行中的任务，`jobs` 列出最早提交的任务及编号，调阅任务同时提供会话编号。可据任务编号核对 Worker 日志。运行中表示数据库已有任务被领取；判断 Worker 是否还在处理，需要结合进程和日志。

导出任务（`type=embed`）的 `progress` 在嵌入时最高为 94%，回读校验时为 95%。登记成功后任务离开队列，网页查询任务可见 100%。本机队列中的 `embed_remaining_seconds` 只估算嵌入剩余秒数，未计入回读和登记。无法估算时为 `null`。抽样回读可能转为全片检查，进度会在 95% 停留。

本机操作员可从上面的队列中复制导出任务的 `job_id`，替换下方的“任务编号”后执行一次。

```powershell
python -m vwt_api.queue_status --cancel-export 任务编号
```

本机命令对排队任务立即返回 `cancelled`，对运行中的任务返回 `cancel_requested`。Worker 在后续处理批次或登记前检查请求，取消后不发布成品。若 Worker 中断，重启后会处理已记录的取消请求。已完成的导出不能撤销。若要重新导出，请新建任务并使用新的幂等键。

网页使用个人 Bearer 凭证调用 `POST /api/v1/jobs/{job_id}/cancel`，无需请求体。仅有 `watermark:embed` 权限的提交者能取消自己的导出。返回 200 时读取任务状态，若 `cancel_requested=true`，停用取消按钮并继续用 `GET /api/v1/jobs/{job_id}` 轮询。取消完成为 `failed` 且 `error.code=cancelled`，重复请求仍返回该结果。其他账号的任务和提取任务返回 404。若任务已成功或因其他原因失败，返回 409，需重新查询结果。旧服务可能没有 `cancel_requested` 和 `embed_remaining_seconds` 字段，此时隐藏取消入口与估时。

执行器与独立 CLI 通过 `vwt_watermark/engine.py` 共用 VideoSeal 引擎。执行器在任务之间复用已加载模型，成品回读和调查提取也经同一引擎调用；格式及算法仍沿用当前版本。

任务与成品在数据库中记录 `watermark_profile`，新任务默认仍为 `videoseal-repeat32-v1`，对应算法、载荷版本、模型摘要及嵌入强度的固定定义。API 或 Worker 初始化时自动为旧表增加该列，将既有记录归为旧格式；重复初始化保留已有版本。任务受理后重试、重启和成品登记均沿用记录的版本，Worker 不支持该版本时返回任务错误 `watermark_profile_unavailable`。调查任务记录的是本次使用的解码配置，不代表已识别待查视频的原始格式。该字段目前仅内部使用，尚未提供多算法选择，也未改变视频中的载荷。

Worker 同时识别旧版与 `videoseal-repeat32-cpu-cache-experimental-v1`。首次遇到缓存任务时，通过 `VideoSealEngine.cpu_cache_variant()` 构造共享 CPU 权重的执行器，之后按任务版本复用执行器，每次导出新建视频缓存；缓存始终使用 CPU。两种模式使用同一旧载荷提取模型。未知版本及 64 位实验版本均明确拒绝，不能通过改写数据库版本来转换已受理任务。

默认的 `auto` 在执行器所在机器检查 CUDA 版 PyTorch 和可用设备，并试跑一个小批次。启动日志 `ready` 的 `embedding_device` 显示默认执行器的设备；每次 `embedding_started` 记录本次实际设备及任务版本。旧模式 CUDA 嵌入中途失败时，执行器清理这次生成的临时输出，从原视频用 CPU 重试一次；后续旧模式任务也使用 CPU，直到重启执行器。缓存模式失败不切换为旧传播方式。成品水印校验、调查提取和本地独立命令均使用 CPU。

- 导出账号上传 `purpose=source` 的视频，再提交 `type=embed`。执行器生成 H.264 MP4 并从成品读回编号，校验通过后在同一个数据库事务里登记成品与查档记录，并标记任务为成功。用返回的 `artifact_id` 下载，成品对申请账号开放至 `artifact_expires_at`。
- 导出成品达到抽检时长时，执行器依次在片头、中间和片尾回读 2 秒，三个窗口至少需要 6 秒视频。三处都只读到本次编号才直接通过。任一已检查窗口读到其他编号，立即拒绝发布并清理成品，日志记录 `method=sample_conflict`。默认未读出编号或读取失败时停止抽检并回退全片。短片和时长未知的成品直接全片回读。全片回读必须读到本次编号且没有其他编号，否则拒绝发布并清理成品。调阅副本沿用同一规则，调查提取仍保留多个候选编号。
- 开启 `export_expand_inconclusive` 后，只有无候选且状态为 `inconclusive` 的窗口可扩至 4 秒。片头保持起点，片尾保持终点，中间保持中心。扩窗仍无候选、读取异常或首次为 `not_detected` 时回退全片。扩窗同样拒绝冲突，三处全部通过且用过扩窗时记录 `method=sampled_expanded`。此选项可以减少全片回读，但可能漏掉原本全片回读可发现的其他时段冲突。需要始终全片复核时将 `export_sample_min_seconds` 设为 `0`。
- 抽检可能漏掉其他时段的异常。即使设置 `export_sample_min_seconds: 0` 使用全片回读，也只能核对可解出的编号，无法证明每一帧均含水印。通过任务编号关联 Worker 日志，`embedding_finished` 的 `duration_ms` 记录嵌入和编码耗时，`export_watermark_readback` 记录回读方式与耗时。回退时回读耗时包含抽检尝试和整段回读。
- 调查账号上传 `purpose=sample` 的视频，再提交 `type=extract`。任务正常完成可返回候选命中、未检出或无法确认。拿候选编号查档，能查看申请账号、申请时的权限、编号预留时间和成品就绪时间。成品到期后仍可查档。旧版本受理的导出在查档时记录当时必需的 `watermark:embed` 权限。

## 本机账号管理命令

在后端仓库使用现有 Python 环境运行 `python -m vwt_api.account_cli`。该命令读取同一份 `config.yml`，支持既有 `VWT_CONFIG`、`VWT_DATA_DIR` 覆盖，凭证有效期由 `auth_token_ttl_hours` 控制。它不会启动 API 或 Worker，也不需要模型和 FFmpeg。

个人凭证可在 API 的 `local` 模式使用；默认仍为下节的 `dev` 联调模式。两种模式互不回退，列表中的 `active` 不代表 API 一定已经选择了 `local` 模式。个人凭证仍经原有 Bearer 输入入口传递，没有新增密码登录或账号管理网页。

先创建账号，命令会幂等初始化账号表。以下示例从创建结果取得账号编号，再签发凭证和查询状态：

```powershell
$vwtAccount = (& $vwtPython -m vwt_api.account_cli create --name '演示导出员' --roles exporter) | ConvertFrom-Json
& $vwtPython -m vwt_api.account_cli issue-token $vwtAccount.account_id
& $vwtPython -m vwt_api.account_cli list
& $vwtPython -m vwt_api.account_cli list-tokens $vwtAccount.account_id
```

所有成功操作向 stdout 输出单个 JSON；只有 `issue-token` 包含明文 `token`，且只在签发时显示一次，提醒写入 stderr。列表不返回明文或摘要，丢失则根据凭证编号撤销后重发。签发结果和凭证应留在本机，不写入仓库或运行日志。

| 子命令 | 参数 | 作用 |
| --- | --- | --- |
| `create` | `--name 名称 --roles exporter investigator` | 创建稳定账号；可选一个或两个角色，不能重复。 |
| `list` | 无 | 查询账号、角色、当前权限及启用状态。 |
| `set-roles` | `account_id --roles exporter` | 替换该账号的全部角色。 |
| `disable` / `enable` | `account_id` | 停用或重新启用账号。 |
| `issue-token` | `account_id` | 按配置有效期签发新的个人凭证。 |
| `list-tokens` | `account_id` | 仅查询该账号的凭证编号、时间及状态。 |
| `revoke-token` | `credential_id` | 永久撤销指定凭证，重复执行不重复记录状态变更。 |

`exporter` 具有 `watermark:embed`；`investigator` 具有 `watermark:extract`、`trace:read`。例如停用账号、替换角色和撤销凭证：

```powershell
& $vwtPython -m vwt_api.account_cli disable $vwtAccount.account_id
& $vwtPython -m vwt_api.account_cli enable $vwtAccount.account_id
& $vwtPython -m vwt_api.account_cli set-roles $vwtAccount.account_id --roles investigator
& $vwtPython -m vwt_api.account_cli revoke-token '<credential_id>'
```

将最后一行的 `<credential_id>` 替换为签发或列表结果里的编号。状态包括 `active`、`expired`、`revoked`、`account_disabled` 和 `not_yet_valid`；已撤销优先显示，随后判断到期、尚未生效及账号停用。重新启用账号可以恢复其未过期、未撤销的凭证；撤销的凭证不会恢复。

执行完成退出 `0`，参数语法错误退出 `2`，配置、目标或数据库等操作错误退出 `1`。`--help` 不读取配置，参数错误不回显误粘贴的凭证；对尚未初始化的目录执行列表等命令报错，不自动创建数据库。有效的 `create` 会先初始化表，创建参数或操作失败不会留下半条账号记录。成功变更和管理事件同事务写入，记录本机用户名及 `local_cli` 来源；本机用户名是采集信息，访问管理命令仍依赖操作系统对数据目录的权限。

如果数据库已经提交而终端输出失败，操作可能已生效；请查询账号/凭证列表确认，丢失的凭证按编号撤销后重发，不把重试视为同一次签发。数据库内部错误不直接输出，失败返回 stderr 提示；本阶段没有持久化失败管理事件，也不提供管理员远程管理接口。

## 海康 NVR 的 ISAPI 只读检查

### 本机模拟与现场准备

在后端仓库使用已安装 `requirements-dev.txt`、FFmpeg 和 FFprobe 的环境。运行 `python -m scripts.mock_nvr --self-test` 会生成 6 秒无声合成视频，在回环地址的临时端口启动 HTTPS 服务，执行设备读取、查询、下载入库和重复导入。两条 `import_complete` 应返回相同编号，`reused` 依次为 false、true。

随后自检使用临时个人账号，通过 FastAPI TestClient 查询轨道、搜索时段、提交任务、调用 Worker 的导入处理函数并读取结果。末行 `api_check_complete` 应携带相同录像编号和 `export_granted: false`。设备地址末尾的斜杠不影响复用，旧版无斜杠登记也可识别。测试退出后清理临时证书、数据库和视频，不使用正式录像库，不启动浏览器或独立 Worker，不加载水印模型。

如需继续验证授权导出和溯源，在已安装水印依赖、配置本地 `videoseal_model` 或 `VWT_VIDEOSEAL_MODEL` 的环境中运行：

```powershell
python -m scripts.mock_nvr --self-test --watermark
# 同时开启显性水印，验证叠加后仍可独立提取隐形编号
python -m scripts.mock_nvr --self-test --watermark --visible
```

在已配置本地模型、PyTorch 和 Tk 的 Windows 环境中，可运行 `python -m scripts.nvr_demo` 打开中文演示窗口。点击“开始演示”，核验通过后点击“播放成品”。窗口只连接本机模拟设备，使用水印自检的 `--demo-dir` 选项将合成 MP4 单独保留在 `test-media/nvr-demo/`。每次成功会新增一个文件，临时账号和查档库随自检退出清理。

完整自检先确认入库未自动授权，再给临时导出账号授权，使用 CPU 和真实 VideoSeal 模型嵌入隐形水印。下载成品后换用临时调查账号上传成品、独立提取并查档。只有唯一提取编号与导出编号相同，且导出账号、原录像编号、机位和录像起止时间均匹配时，末行才显示 `watermark_verified`。时间按 UTC 比较，`visible_requested` 记录显性水印开关，文字显示效果仍需人工检查。中途的 `api_check_complete` 仅表示导入检查通过。两次任务分别调用一次 Worker，`seconds` 含模型加载、任务执行和状态查询，不能直接当作常驻 Worker 的处理耗时。所有成品和登记仅在本轮临时目录中存在。

联调时用 `python -m scripts.mock_nvr` 持续运行，默认仅监听 `127.0.0.1:9443`，端口被占用时加 `--port 9444`。另开终端执行启动时打印的设备读取命令。模拟账号和密码均为 `demo`。轨道号 `101`，片段从北京时间 2026-01-01 08:00:00 到 08:00:06。按 Ctrl+C 停止。每次启动生成新的临时 PEM，仅在本次模拟中使用。

使用下文的轨道配置进行网页联调时，在独立测试配置中将 `origin` 和 `ca` 分别设为模拟服务打印的根地址和 PEM 路径，使用测试账号编号，给 API 和 Worker 设置对应模拟设备的环境变量。启动模拟服务后再启动 API 和 Worker。模拟器只提供固定样本的设备信息、通道、查询和下载，不能证明现场型号兼容。

现场请先查看 [NVR 现场接入清单](docs/design/NVR现场接入清单.md)。

### 服务端轨道查询授权

后端提供两个只读接口，使用个人导出账号的 Bearer 凭证。默认 `nvr_devices: []`。后面的管理员命令行仍单独输入设备凭证。

1. 调用 `GET /api/v1/nvr/tracks` 获取可查询的轨道。页面显示机位代号，用 `device_id` 和字符串 `track` 共同选择轨道。获取列表不连接录像机。
2. 调用 `POST /api/v1/nvr/search`，提交上述两个字段和带时区的整秒 `start`、`end`。返回的 `items` 包含相交录像的完整 UTC 时段，页面按本地时间显示。查询不会下载录像或创建本地录像编号。

仅在成功返回空数组时显示无结果。遇到 `nvr_search_limit` 请缩短时间范围，遇到 `nvr_unavailable` 请保留当前登录并检查设备连接和设备账号权限。请求与响应示例见 [OpenAPI](docs/openapi.json)。

在本机私有 YAML 配置中设置以下字段，通过 `VWT_CONFIG` 指定配置文件。保留已有的数据目录和其他运行参数。请勿提交现场设备地址、账号编号或凭证。

```yaml
auth_mode: local
nvr_devices:
  - device_id: LAB_A
    adapter: hikvision_isapi
    origin: https://nvr.example.test
    # ca: 'D:\certs\school-ca.pem'
    tracks:
      - track: "101"
        camera_id: LAB-01
        search_accounts: ["0123456789abcdef0123456789abcdef"]
        import_accounts: []
```

`adapter` 由后端为每台设备指定，目前仅支持 `hikvision_isapi`。旧配置省略时默认使用该适配器，原有排队任务仍可复用。未知适配器会在加载配置时被拒绝。前端仍只提交设备代号、轨道和时段。

将示例账号编号换成已启用的本地导出账号编号。每台设备的轨道号须唯一，未填写 `search_accounts` 的轨道默认不可见。查询前再次核对账号状态、角色和轨道授权。查询授权仅允许检索历史时段，调阅和导出仍需单独授权。

设备代号使用大写字母开头，后续可包含大写字母、数字和下划线，最多 32 个字符。服务进程从 `VWT_NVR_LAB_A_USERNAME` 和 `VWT_NVR_LAB_A_PASSWORD` 读取该设备的账号密码，其他设备替换变量名中的 `LAB_A`。缺少凭证时返回 `credentials_unavailable`，不会向设备发送请求。

### 海康旧设备按时间回放导入（试用）

默认继续通过 HTTPS 下载文件。若索引可查询，但文件接口只返回整段大文件，可以在受控局域网内为单台设备显式启用短片回放。保留原有 HTTPS 地址、证书校验、账号与轨道授权。设备 origin 需要使用私有 IPv4 地址，回环地址仅用于本机测试。在对应设备的 tracks 同级增加以下配置。

```yaml
rtsp_playback:
  clock: utc
  port: 554
```

- 时钟必须明确指定。先核对已知录像的画面时间。设备若将带 Z 后缀的时间数字解释为北京时间，选择 utc_plus_8。该选项只改变回放请求的时间数字，索引与登记始终采用申请时段。实际画面可能从较早的关键帧开始，时长通过不能证明画面时钟准确。
- 回放使用 Digest 认证和未加密的 RTSP/TCP 视频，限受控网络使用。仅获取单路 H.264 或 H.265 视频，无音频。首次试验建议使用 10 秒的空场景。当前限制为 1 至 60 整秒，须与 HTTPS 查询返回的单一完整片段一致。长片段或非精确时段会返回 exact_segment_required。
- 配置后重启 API 和 Worker。启用、停用、修改端口或时钟会使此前不同配置下的排队任务返回 source_changed。旧任务失败后重新查询并提交。回放失败不会自动改为整文件下载。移除 rtsp_playback 并重启即可恢复原模式。
- 本地验证运行 `python -m unittest discover -s tests -k hikvision_playback -v`，需 FFmpeg 与 FFprobe。已在 Windows 和 Ubuntu 上验证合成 H.264 入库、时长不符时清理及权限隔离。现场工具曾成功取片，正式 Worker 仍需在实机核对机位、画面时间、编号、导出授权以及水印查档。暂未验证 H.265 实机。

### NVR 后台导入任务

1. 检查轨道的 `can_import`，仅在值为 `true` 时启用导入。将查询结果中一条完整片段的 `start`、`end` 和原始 `device_id`、`track` 提交至 `POST /api/v1/nvr/imports`。返回 `202` 和 `job_id` 表示任务已受理。无需提交设备地址、账号或回放链接。
2. 用提交账号每秒查询一次 `GET /api/v1/nvr/imports/{job_id}`。页面刷新后可以用原编号恢复查询，切换账号时须隔离编号。任务不存在或属于其他账号时均返回 404。下载总量未知时显示等待，字节达到 100% 后仍须等待入库结果。
3. 任务进入 `succeeded` 或 `failed` 时停止轮询。成功后显示录像编号，`reused` 仅表示复用已有录像登记。导入完成后若需要水印成品，还须获得录像导出授权并另行提交水印任务。失败时查看 `error_code`。完整字段见 [OpenAPI](docs/openapi.json)。

- 每条轨道的 `import_accounts` 默认为空。允许导入时，将个人导出账号编号同时列入该轨道的 `search_accounts` 和 `import_accounts`。导入成功后，调阅和导出仍需单独授权。
- API 和 Worker 须使用相同的配置、数据库与录像库。查询进程和执行下载的 Worker 都需要对应设备的环境变量。调整配置文件后重启两个进程。Worker 开始处理前会重新检查账号状态、角色、轨道授权和来源配置。
- 同一账号重复提交相同来源和时段的排队中或执行中任务时，复用任务编号。任务从 `queued` 进入 `running`，下载进度由 `received_bytes` 和 `total_bytes` 表示。收到全部字节后还要校验和登记。仅 `succeeded` 返回可用的 `recording_id` 及是否复用已有登记的 `reused`。失败时查看 `error_code`。
- 同一个 Worker 串行处理导入、水印和调阅任务。下载期间其他任务等待。Worker 异常退出后，下次启动会将遗留的运行中任务重新排队，从头下载。主动取消的任务标为失败。

可运行 `python -m unittest discover -s tests -p test_nvr_jobs.py -v`，使用模拟设备和临时录像库验证任务处理。

### 管理员命令行检查

首次到现场可运行 `python -m scripts.nvr_check`。可选择读取设备及输入通道信息，或仅查询指定轨道的一分钟录像。向导按北京时间接收输入，显示匹配数量，不下载视频。需要指定其他时区或时间范围时使用下方命令。

在管理员授权的网络内，使用允许读取设备信息和通道配置的专用账号。此命令独立于 HCNetSDK，仅访问手动指定的一台设备。示例域名需替换为管理方提供、与设备证书匹配的 HTTPS 地址。

```powershell
python -m vwt_api.hikvision_isapi https://nvr.example.test
python -m vwt_api.hikvision_isapi https://nvr.example.test --ca 'D:\certs\school-ca.pem'
```

两条命令任选其一。第二条使用管理方确认的 PEM 信任证书。运行时交互输入设备账号和密码，不要将密码放入 URL。使用 Digest 认证，禁用环境代理及重定向，超时沿用 `probe_timeout_seconds`。设备仅提供 HTTP 时请先与管理员确认接入方案。

先读取 `GET /ISAPI/System/deviceInfo`，再读取 `GET /ISAPI/ContentMgmt/InputProxy/channels`。仅处理 UTF-8 XML。成功时 `read_complete` 返回型号、固件版本和已配置的数字输入编号，不包含摄像头地址或序列号。编号不代表在线状态或录像轨道号，读取成功也不能证明具有录像下载权。

- `tls_failed` 时核对证书信任和主机名。遇到 `http_401` 或 `http_403` 时停止尝试，向管理员确认认证方式和权限。
- `channels_unavailable` 表示已读取设备信息，但通道请求失败或格式不兼容。保留 `reason` 用于排查，不将它视为空列表。仅两次读取均成功时退出码为 0。

### 按录像轨道搜索历史时段

复用上面的 HTTPS 连接和交互式账号输入。请先由管理员确认录像轨道号，不能把设备检查返回的 `input_ids` 直接当成轨道号。以下 `101` 仅为示例。

```powershell
python -m vwt_api.hikvision_isapi https://nvr.example.test --track 101 --start "2026-12-19T10:00:00+08:00" --end "2026-12-19T10:05:00+08:00"
```

三个参数须同时提供。按[海康 NVR 查询示例](https://www.hikvisioneurope.com/eu/portal/portal/Technology%20Partner%20Program/03-How%20to/How%20to%20search%20and%20download%20the%20video%20file%20from%20NVR%20via%20ISAPI.pdf)向 `POST /ISAPI/ContentMgmt/search` 提交整秒 UTC 时间。仅查询，不下载或登记，输出不含回放地址。时间必须带时区，返回的 `Z` 表示 UTC。

`search_complete` 的 `items` 为相交时段列表，按起止时间去重排序。查询区间含起点、不含终点，保留设备返回的完整片段边界，因此结果可能超出查询区间。空列表表示本次未找到相交时段。每页请求最多 40 条，最多 25 页。遇到 `search_limit` 请缩短时段，遇到 `search_stalled` 请核对设备分页行为。分页、轨道号或时区校验失败时退出码为 1，不输出部分结果。

当前用模拟 HTTPS 设备验证，现场仍需将结果与录像机本地回放时间及通道逐项对照。

### 下载并登记单段录像

先配置受控录像目录 `recordings_root`，确认设备账号有下载权限。选取上一步 `items` 中的一条完整记录，将它的起止时间和轨道号填入命令。以下示例将设备轨道 `101` 登记为本地机位 `LAB-01`。

```powershell
python -m vwt_api.hikvision_isapi https://nvr.example.test --track 101 --start "2026-12-19T10:00:00+08:00" --end "2026-12-19T10:00:06+08:00" --import-as LAB-01
```

交互终端默认在同一行显示下载百分比、已下载量、总大小和本次传输的平均速度，例如 `下载  50%  1.00 / 2.00 MiB  平均 0.50 MiB/s`。传输期间最多每半秒刷新一次，开始和结束时立即显示。100% 表示已收齐下载数据，媒体校验、必要的转封装和登记完成后才会返回 `import_complete`。

账号提示和进度写入标准错误，标准输出保留给最终 JSON。使用 `--no-progress` 或将标准错误重定向到文件时，工具会关闭进度显示。

工具收到文件长度后、读取视频正文前会检查可用空间。设下载大小为 S，`config.yml` 中的 `nvr_disk_reserve_mib` 为每个卷额外保留的 MiB 数，默认 512，设为 0 时仍检查文件所需空间。

| 目录所在卷 | 最低可用空间估算 |
| --- | --- |
| `data_dir` 和 `recordings_root` 同卷 | 3 × S + 余量 |
| 分卷时的临时目录 `data_dir` | 2 × S + 余量 |
| 分卷时的录像库 `recordings_root` | S + 余量 |

估算包含原始下载、可能的转封装副本和入库副本。入库前按实际 MP4 大小加余量复查录像库。检查不会锁定磁盘空间。预检或复查发现空间不足时返回 `insufficient_disk_space`，`location` 标明共用卷（`shared`）、临时目录（`staging`）或录像库（`library`），`required_bytes` 和 `free_bytes` 分别为本次检查所需和可用的字节数。写入过程中系统直接报告磁盘已满时也会清理本次副本，此时可能没有容量数字。

只有指定 `--import-as` 才会下载。工具重新查询该时段，找不到完整匹配时返回 `exact_segment_required`，同一时段对应多个回放地址时返回 `ambiguous_recording`。工具核对回放地址的主机和轨道，将地址提交给同一台录像机的 HTTPS 下载接口，不直接连接 RTSP。

兼容 `/Streaming/tracks/{轨道号}` 和 `/ISAPI/Streaming/tracks/{轨道号}` 两种回放路径。校验通过后原样提交设备返回的回放地址，保留设备附带的文件定位参数。

支持 `Content-Length` 定长下载和 `Transfer-Encoding: chunked` 分块下载。定长下载核对实际字节数。分块下载按 512 MiB 上限预检磁盘空间，传输中显示已收大小和平均速度，收到结束块后才确定总量。可用 `python -m scripts.mock_nvr --self-test --chunked` 在本机验证。

若两种长度标记同时出现、均缺失或传输中断，停止导入。回放地址里的 `size` 不能替代响应长度。下载文件和入库 MP4 各自最多 512 MiB。下载后探测媒体格式，兼容的 MPEG-PS 录像先转封装。下载或校验失败时清理本次临时文件和未登记的副本。

成功时 `import_complete` 返回 `recording_id`。入库保留原始画面，调阅与导出须分别使用 `recording_cli grant-playback` 和 `recording_cli grant` 授权，生成成品时再嵌入水印。

### ISAPI 现场排查

失败时先看 `stage`，再看 `status`。例如 `{"status":"http_403","stage":"download"}` 表示查询已通过，录像机拒绝了下载请求。请向管理员核对该轨道的下载权限。

| stage | 建议检查 |
| --- | --- |
| `certificate` | `ca_unavailable` 时核对本机 CA 文件路径、读取权限和 PEM 格式。 |
| `device` / `channels` | 分别对应设备信息和输入通道。遇到 `channels_unavailable` 时查看 `reason`。 |
| `search` / `selection` | 检查录像查询权限、完整时段和回放地址对应的主机及轨道。 |
| `download` | `timeout`、`read_failed` 或 `incomplete_response` 时检查连接和设备响应。传输时按 Ctrl+C 取消会返回 `cancelled`。 |
| `media` | 检查 FFprobe、FFmpeg 及设备返回的容器与编码。 |
| `storage` | 检查录像库、数据目录、剩余空间和数据库可用性。 |

传输中断后重新执行会从头下载。ISAPI 导入成功时，`reused: false` 表示新登记，`reused: true` 表示已核验并复用原编号，原有授权保持不变。重复导入仍需下载和处理临时副本，以核对同一时段的录像内容是否发生变化。

仅当 HTTPS 根地址、轨道、机位代号、UTC 起止时间和入库 MP4 的 SHA-256 全部相同时才复用。请固定使用同一设备地址，域名与 IP 分开计算。旧版记录和手动登记的文件缺少来源索引，首次使用新版 ISAPI 导入时会单独登记。若原文件丢失、被替换或校验失败，返回 `previous_import_unavailable`，请核查录像库及原始登记，工具不会覆盖原文件或转移授权。

## 海康设备网络 SDK 离线预检

Windows 后端主机使用与 Python 位数一致的官方设备网络 SDK。完整解压到仓库外、普通用户不能随意替换文件的本地目录，保留依赖 DLL 和组件目录。只选择可信安装包，以下命令会执行其中的原生代码。无需录像机地址、设备密码或管理员权限。

```powershell
python -m vwt_api.hikvision_probe --sdk-dir 'D:\Hikvision\SDK\lib'
```

将示例路径换为直接包含 `HCNetSDK.dll` 的绝对目录。也可通过 `VWT_HCNET_SDK_DIR` 或 `config.yml` 的 `hcnet_sdk_dir` 指定，命令行优先。默认不配置，不会在 API 启动时加载 SDK。

[海康开放平台](https://open.hikvision.com/docs/docId?productId=5cda567cf47ae80dd41a54b3)说明该 SDK 已停止版本迭代。本项目优先使用 ISAPI，仅为旧设备保留 SDK 预检。使用可信官方包并保留配套依赖目录。

预检先读取同目录下 `HCNetSDK.dll` 和 `HCCore.dll` 的 PE 头，检查架构与 Python 是否一致。这一步无法验证文件来源或完整性。通过后在独立子进程内初始化 SDK、读取原始构建号、检查计划使用的设备接口是否导出，然后释放资源。仅 `sdk_ready` 返回退出码 0。所有结果的 `device_verified` 均为 `false`，还需用授权测试设备核对通道、权限和下载能力。

- `not_configured`、`invalid_directory`、`dll_not_found` 时检查路径和文件位置。
- `invalid_dll_header` 时核对 `library` 指出的文件是否完整解压。`architecture_mismatch` 时按 `python_platform` 选择对应架构的整套 SDK。
- `load_failed` 时按 `winerror` 核对 Python 位数、依赖库与运行环境。缺少接口时按 `symbol` 或 `missing` 核对 SDK 版本。
- `init_failed` 或 `cleanup_failed` 时核对厂商错误码 `sdk_error`。子进程超出 `probe_timeout_seconds` 时返回 `timeout`，异常退出时返回 `probe_failed`。

## 离线核对大华录像索引

下面的命令仅解析合成的主码流 DAV 索引页，不登录设备、不打开录像、不写数据库。生产配置仍仅支持海康 ISAPI。

```powershell
python -m scripts.dahua_replay tests/fixtures/dahua-synthetic.txt tests/fixtures/dahua-end.txt --track 1 --device-offset=+08:00 --start 2026-01-01T00:00:00Z --end 2026-01-01T00:00:08Z
```

预期返回 `source=dahua_offline` 和两个完整片段，UTC 起点分别为前一天 23:59:59 和当天 00:00:05。参考[大华 HTTP API 公开副本表 4-181](https://www.scribd.com/document/1054256174/Dahua-Http-API)，该格式中查询通道 1 对应响应 Channel 0。请按实际固件核对。设备偏移指录像时间的固定时区，无法修正设备走时误差或跨夏令时变化。

使用授权样本时，每页单独保存在被忽略的 `test-media/` 下，按顺序传入，最后一页需包含 `found=0`。每页最多 100 条、1 MiB，每次最多 25 页（含结束页）、1000 个不重复时段。缺页尾、重复整页或通道不符时不输出部分结果。文件路径和事件明细不进入结果。

## 用本地样本模拟 NVR

在后端主机执行，使用独立测试配置，先设置彼此分离的 `data_dir` 和 `recordings_root`，并创建后者。另在独立的 `test-media/mock-nvr` 目录放入已获授权的 6 秒 MP4 样本 `sample.mp4` 和 UTF-8 文件 `catalog.json`。该原型只读取本地文件，不连接录像机。

```json
[
  {"channel":"LAB-01","start":"2026-12-19T10:00:00+08:00","end":"2026-12-19T10:00:06+08:00","file":"sample.mp4"}
]
```

清单由操作者维护，文件路径相对清单所在目录。请填写实际录像起止时间，模拟器不解析画面时间或校验媒体时长。通道名会登记为机位代号，多台设备请使用不同前缀。

```powershell
$catalog = 'test-media/mock-nvr/catalog.json'
python -m vwt_api.nvr search $catalog --channel LAB-01 --start 2026-12-19T09:00:00+08:00 --end 2026-12-19T11:00:00+08:00
$entry = python -m vwt_api.nvr import $catalog --channel LAB-01 --start 2026-12-19T10:00:00+08:00 --end 2026-12-19T10:00:06+08:00 | ConvertFrom-Json
```

查询返回与指定时段相交的录像段，包含起点、不含终点。导入只接受与清单完全一致的单段时段，不自动扩展、剪辑或拼接。完整复制并核对字节数后才登记，每次成功导入都会创建新副本。拿到 `$entry.recording_id` 后，按下一节分别授权导出或调阅。水印由后续导出或调阅任务生成，导入时不改原片。

## 管理服务端录像目录

在后端配置中设置 `recordings_root`，例如 `D:/video-originals`。把已封存且获准使用的录像放在该目录内，从后端目录使用与账号管理相同的配置执行以下命令。录像时段须带时区，路径相对于原片目录。

```powershell
$vwtRecording = python -m vwt_api.recording_cli register 'samples/clip.mp4' --camera 'CAM-01' --start '2026-12-03T10:00:00+08:00' --end '2026-12-03T10:00:03+08:00' | ConvertFrom-Json
python -m vwt_api.recording_cli grant $vwtRecording.recording_id '<个人账号编号>'
python -m vwt_api.recording_cli revoke $vwtRecording.recording_id '<个人账号编号>'
```

登记成功会返回录像编号、机位和 UTC 时段。保存录像编号供授权使用。登记后的默认状态为无授权，获准账号还需处于启用状态并具备导出角色。撤销只移除该账号的录像授权。

获准的 `local` 个人导出账号可用 `GET /api/v1/recordings` 获取目录，然后向 `POST /api/v1/recordings/{recording_id}/assets` 发送无正文请求。拿到响应中的 `asset_id` 后，用既有任务接口生成带水印成品。暂存独立使用 150 秒客户端预算可覆盖默认探测和转封装预算并给文件复制留出时间。暂存超时可手动重试，已经成功返回素材编号时，重试任务提交应复用该素材编号和原幂等键。查档时仅对目录来源的成品返回 `recording_source`。

管理员可登记 FFprobe 识别为 `dhav` 且主视频为 H.264 或 H.265 的 DAV 文件。准备导出素材或调阅副本时，后端自动转为 MP4，直接复制视频流并将音轨转换为 AAC。原片按只读方式打开，来源记录保留原始 DAV 的 SHA-256 和登记时段。服务端的 FFmpeg 和 FFprobe 均需支持 `dhav`。已验证公开 H.264 样片和合成 H.265 样片，设备兼容性需用实际导出文件验收。浏览器手工上传 DAV 尚待接入。

历史录像的导出和调阅成品保留源视频逐帧显示时间戳及最后一帧的时长，以转封装后的素材为基准。Worker 在发布前核对帧数与时间戳，时间戳缺失、重复或在编码后发生变化时，任务按媒体处理失败结束。此路径需要 FFmpeg 支持从文件加载视频滤镜参数（`-/filter:v`）和 `setts` 位流滤镜，本地验证版本为 FFmpeg 9.1。

历史 MKV 的 AAC 音轨会先解码，再按原时间轴补齐起始静音并重新编码为 AAC。这样可以保留有效声音的开始位置，并应用源轨道的预填充和末尾裁剪信息。

### 终端写盘审计

使用本地账号模式。管理员在后端工作区用已有的导出账号登记终端并签发凭证：

```powershell
python -m vwt_api.terminal_cli register <account_id>
python -m vwt_api.terminal_cli issue-token <terminal_id>
python -m vwt_api.terminal_cli revoke-token <credential_id>
python -m vwt_api.terminal_cli disable <terminal_id>
```

登记和签发时使用命令返回的编号替换占位符。实际操作按需运行撤销或停用命令。联调模拟终端登记时加 `--source simulation`。凭证有效期沿用 `auth_token_ttl_hours`，签发时输出明文，交给终端组件保存。

调查员使用具备 `trace:read` 权限的本地个人凭证访问 `GET /api/v1/traces/{trace_id}/export-observations`，查询同一后端数据库中由 `--record-matches` 保存的命中。每页默认 20 条，使用 `limit` 和 `cursor` 翻页。已登记编号没有命中时返回空列表。命中时间仅表示发现文件的时间，多个候选编号可以共享同一事件编号。

终端通过 `POST /api/v1/terminal-events` 上报绑定账号的成品写入及回读结果。调查员用个人凭证查询 `GET /api/v1/traces/{trace_id}/terminal-events`。实际写盘和回读状态由登记终端报告，卷白名单拒绝由服务端记录，浏览器下载仍单独记为服务端行为。字段和分页以 [OpenAPI](docs/openapi.json) 为准。

#### Windows 受控写盘

测试副本已删除时，复查命令仍使用原目标路径，并追加 `--created-at '2026-12-19T20:13:58+08:00'`，替换为当时记录的目标文件创建时间和时区。此时不访问文件，仍只查询该时间前后各 30 秒。不要使用桌面源文件的创建时间。

**实验后只读复查**　若实验返回空列表，保留测试文件，在有安全日志读取权限的终端运行 `python -m vwt_api.audit_reader --diagnose 'F:\VWT-Test\sample.mp4'`，替换为实际测试路径。无需再次切换审计策略。以文件创建时间为中心，分别按盘符路径和当前设备路径查询前后各 30 秒内的 4663 事件，每种路径最多分析 64 条。输出仅含时间范围、事件数、写入候选数和截断状态。当前映射可能与历史映射不同，创建时间也可能偏离复制时间。两种计数均为零不能证明没有复制。

**可移动存储审计实验**　先运行 `python -m vwt_api.audit_experiment prepare`。默认只读，检查审计策略、日志查询权限和当前用户的待恢复记录。预检未通过时不要开始实验。

仅在获授权的隔离测试机上，确认没有其他管理员或组策略同时调整审计后，再用管理员终端执行 `python -m vwt_api.audit_experiment run --confirm-policy-change`。工具通过 [auditpol](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/auditpol-set) 临时启用**全机所有可移动存储**的成功审计，无法只限定某个盘符或文件夹。它不改失败审计或文件系统策略，不读取或清理事件记录。实验期间 Windows 可能记录其他可移动设备上的账号、路径等敏感信息。请断开无关设备，仅使用合成样本。

- 已开启时返回 `already_enabled_no_change`，退出且不修改配置。否则先独占保存原始状态，回读确认临时设置后输出 `active`。此时才开始测试，60 秒后或按 Ctrl+C 将尝试恢复，回读一致才输出 `original_policy_verified`。
- 强制结束进程、断电或权限变化可能导致未恢复。用同一电脑、同一管理员账号检查 `%LOCALAPPDATA%\video-watermark-trace\audit-pending.json` 的来源、时间和初始状态。确认仍为本次实验且期间无其他变更后，才可执行 `python -m vwt_api.audit_experiment restore --confirm-policy-change`。工具不能识别其他人对同一开关的同值修改。状态冲突时保留记录并由管理员核对，不要强制覆盖。
- 当前只完成模拟策略测试，真实切换与恢复尚待验证。恢复策略不会删除实验期间生成的 Windows 安全日志。

**可选的定向读取**　默认实验不读取日志。仅在另行授权读取测试记录后，才给 `run` 追加 `--read-target 'F:\VWT-Test\sample.mp4'`。盘符使用大写字母，文件名主体限 1 至 64 个英文字母、数字、下划线或连字符，扩展名固定为小写 .mp4。请使用本次实验专属的合成文件名。工具不会创建或复制文件。

只有实验正常结束且恢复校验通过，才使用 Windows 事件查询接口筛选 Security 日志中本次 60 秒内指定路径的 4663 事件。策略原已开启、实验中断或恢复失败时不查询。最多解析 64 条匹配原始事件，超限标记 truncated。摘要仅保留写入候选的记录号、时间、权限、进程编号和字段存在标志，不输出原始 XML、账号或路径。

query_failed 表示读取失败。query_complete 且候选为空只表示本次查询未匹配到写入线索，路径格式、大小写差异或日志延迟都可能造成漏检。查询范围限制不改变 Windows 对全机可移动存储的审计范围。可用 `python -m unittest discover -s tests -p 'test_audit_reader.py' -v` 离线验证过滤逻辑。

**Windows 进程账号自检**　在普通 Windows 终端运行 `python -m vwt_api.process_identity --self-test`。自检仅比较当前 Python 进程和自建子进程的主令牌账号，输出中不包含 SID、账号名、路径或 PID。程序只申请进程查询、等待和令牌查询权限，无需打开安全日志或修改策略。

预期 `same_account=true`、`live_check=consistent`、`after_exit=unavailable`。复查会比较 PID 和进程创建时间。创建时间变化时返回 `instance_changed`，账号变化时返回 `account_changed`，无法读取或进程已退出时返回 `unavailable`。主令牌不能证明某次写入使用的线程身份或实际操作人，因此 `attribution_verified` 始终为假。此实验尚未与资源管理器的实时文件事件关联。

**复制前后复查进程账号**　在有 Kernel-File 采集权限的 Windows 终端运行 `python -m vwt_api.etw_write_probe --child-copy-test test-media/vwt-test-423db43f.mp4`，样本可替换为不超过 16 MiB 的合成 MP4。程序仅针对自建复制子进程采集，在临时目录写入和回读，不需要 U 盘。采集启用失败时不会发出复制请求。

子进程刷盘并关闭目标文件后等待父进程复查。查看 `worker_identity` 判断两次采样时进程实例和账号是否一致。仅在复查一致且能读取父进程账号时，`same_account` 才给出父子进程账号是否相同，否则为 `null`。未完成复查可能显示 `not_checked`，读取失败为 `unavailable`。`capture_verified` 仍只反映文件事件覆盖和回读校验，`attribution_verified` 保持为假。此检查不适用于资源管理器或其他未受控进程。

**资源管理器复制与账号复查**　在管理员 PowerShell 中运行 `python -m vwt_api.etw_write_probe --explorer-test test-media/vwt-test-423db43f.mp4`。请使用合成短片，按提示回车开始后，按住 Ctrl 将 `sample.mp4` 从 `1-source` 拖到 `2-target`。两个目录在实验结束后保留。同盘直接拖动可能只发生移动。使用 `--usb-test` 时也会复查桌面外壳账号，需单独选择并确认测试盘。

`shell_identity=consistent` 表示两次采样的桌面外壳进程实例和主令牌账号一致。`same_account` 比较外壳和探针的运行账号，无法比较时为 `null`。外壳 PID 改变时返回 `shell_changed`，同一 PID 的进程创建时间改变时返回 `instance_changed`，两者均不通过采集校验。外壳可能将复制委托给其他进程。即便 `copy_verified=true`，若 `write_evidence=no_target_writes`，也只能确认文件副本存在。实验不确认实际操作人，不写入审计库。

资源管理器实验使用 `FILEIO` 关键字接收关闭事件，额外事件量可能增加。先看 `capture_clean` 判断采集是否完整。`shell_events.Close` 统计收到的外壳关闭事件，关闭后旧的文件对象标识失效，独立的文件名关联仍可用。采集完整时，`filtered_writes` 可分为关联到其他路径的 `shell_other_writes`、缺少路径关联的 `shell_unknown_writes` 和关联冲突的 `shell_ambiguous_writes`。这些计数不包含路径或文件内容。

采集完整时，`filtered_identifier_timing` 将被过滤的每条写入只计一次。按事件时间和序号核对同类标识，分别比较文件对象（FileObject）和文件键（FileKey）。

| 字段 | 写入与目标标识的关系 |
| --- | --- |
| `before_first_binding` | 写入早于该标识首次关联目标路径 |
| `after_retirement` | 写入出现在已观察到关闭或名称删除之后 |
| `other_overlap` | 与目标共享标识，但关联有冲突、发生复用或两种标识的时序不同 |
| `no_overlap` | 没有与目标相同的非零同类标识 |

四项之和应等于 `filtered_writes`。标识可被复用，时序重合仅供排查，不能据此增加目标写入数或确认操作者。若 `capture_clean=false`，请先检查采集失败或事件丢失情况。

**终端上报文件摘要**　在 `local` 模式下使用真实终端的 Bearer 凭证调用 `POST /api/v1/terminal-observations`，请求示例见 [OpenAPI](docs/openapi.json)。终端仅提供报告编号、带时区的观察时间、卷指纹前缀、文件大小和 SHA-256。服务端从凭证确定终端身份，记录接收时间，按大小和摘要查询所有相符的成品登记。摘要相符只能说明上报内容与登记一致，无法证明实际复制人。

首次接收、未命中和同内容重试均返回 `204` 空响应。调查员通过原有 `export-observations` 查询命中，浏览器无需终端凭证。服务端每次重新鉴权，回执和命中记录在同一事务内提交，未命中时只保存去重回执。换内容复用编号返回 `409 observation_conflict`。

**监听器远程模式**　在终端设置真实终端凭证环境变量 `VWT_TERMINAL_TOKEN`，确认目标服务器可信且测试目录获准上报摘要。在服务器使用 `local` 认证并启动 API 后，可用以下命令进行本机联调。

```powershell
python -m vwt_api.removable_watch F: --match-exports VWT-Test --report-to http://127.0.0.1:8000
```

跨机器时将地址换成可信的 HTTPS 服务根地址，不附加路径。仅回环地址允许 HTTP。远程模式与 `--record-matches` 互斥，不读取终端本地数据库。程序递归处理指定目录内新建、修改和改名的非空普通文件，包含非视频文件。程序会发送这些文件的大小和摘要等报告字段，不上传路径、文件名或文件内容。启动前已有的文件不会补扫。

看到 `watching` 后再复制测试文件。`observation_accepted` 表示服务端已接收报告，命中情况请由调查员查档。默认同步发送。网络异常或 HTTP 503 时，客户端等待 1 秒，用原始报告重试一次。仍失败时输出 `observation_failed` 并退出，`delivery_unconfirmed` 表示无法确认服务端是否已经入库。

**断网补发**　在固定磁盘上选择一个已有的私有目录，每个监听器独占一个目录。在后端仓库根目录可用以下命令启用。

```powershell
New-Item -ItemType Directory -Force -Path .\data\usb-outbox
python -m vwt_api.removable_watch F: --match-exports VWT-Test --report-to http://127.0.0.1:8000 --outbox .\data\usb-outbox
```

**补发联验**　安装开发依赖后，在后端仓库根目录运行下列命令。测试在回环地址使用临时端口和独立数据库，无需插盘或更改网络设置。

```powershell
python -m unittest discover -s tests -k http_outbox
```

测试让两份报告在服务不可达时入队，随后启动 API，模拟第一份报告已入库但客户端连续收到两次 503。此时本地待发两份，服务端查档应只有一条命中。重建队列时先验证其他终端的凭证被拒，再用原终端的新凭证补发。最终待发数为零，查档有两条不同观察时间的记录，第一条事件编号保持不变。

实盘核对时，先确认测试成品已在目标服务器登记，再等监听器输出 `watching` 后复制。用调查账号在「溯源查档」中输入成品编号，查看「U 盘成品命中记录」。`observation_accepted` 只表示报告已接收。普通复制命中不会生成受控工具的写盘回执。上面的自动测试从报告入队开始，未覆盖设备插拔和文件通知。

**检查积压**　在另一终端执行以下命令，目录与监听器的 `--outbox` 保持一致。监听器停止后也可查询，无需插盘或提供终端凭证。命令只读本地队列，不启动补发。

```powershell
python -m vwt_api.observation_outbox --status .\data\usb-outbox
```

`pending_count` 包括已发出但未确认的报告。`first_observed_at` 是队首报告的 UTC 观察时间，按入队顺序取值。队列为空时返回 `empty`、0 和 `null`，仅表示本机没有待发报告。服务端是否匹配成品请另查命中记录。数据库缺失、读取失败或队首报告无效时返回 `outbox_unavailable` 并以退出码 1 结束，不创建新库。

监听器先将报告写入终端本地的 `observations.sqlite3`，输出 `observation_queued`。后台按入队顺序发送，收到 204 后移除待发记录。网络或 503 错误在短重试后输出 `observation_deferred`，从 2 秒开始加倍等待，最长 60 秒。等待期间继续监听。程序重启时使用相同目录、服务器地址和凭证，即使尚未插盘也会补发。服务器已经入库但确认丢失时，原报告编号可避免重复登记。

队列含文件摘要、观察时间、卷指纹前缀、服务器地址和凭证编号，不保存令牌、视频或文件名。请限制目录访问并留意可用空间。认证被拒、报告冲突或队列故障时监听停止，已入队的未确认报告保留。尚未入队的通知无法在重启后恢复。

**积压期间换证**　先停止旧监听器。为原有 `terminal_id` 签发新凭证，更新 `VWT_TERMINAL_TOKEN` 后，以原服务器地址和原队列目录重新启动。监听器仅在有积压且凭证编号改变时调用 `POST /api/v1/terminal-observations/check-binding`。服务端用新凭证认证，按旧凭证编号核对终端登记。旧凭证可以过期或被撤销，但其登记记录必须保留。成功后队列切换凭证，按原报告编号补发。这里核对的是登记终端身份，未验证物理机器。

服务器地址变化或核对期间队列绑定变化时返回 `outbox_destination_changed`。不同终端即使绑定相同产品账号也会被拒绝。出现 `outbox_binding_denied` 时核对凭证和终端登记，出现 `outbox_binding_unavailable` 时检查网络及服务端版本后重启。核对失败时不会发出积压报告。

**队列容量与漏报提示**　终端在启动 `--outbox` 时读取 `config.yml`（可用 `VWT_CONFIG` 指定）。`outbox_max_reports` 默认为 10000，表示最多保存的待发报告条数，必须为正整数。降低上限后，已有积压仍按顺序发送。条数上限不等于磁盘字节配额，SQLite 文件可能保留已释放的空间供后续复用。

出现 `outbox_full` 时，后台继续补发，监听器暂停计算摘要。待发数量低于上限后，`outbox_resumed` 表示恢复处理。暂停期间内存最多保留 128 个待检查路径，超出时输出 `match_queue_full`。待检查文件在恢复前被覆盖、删除或设备断开，都可能造成漏报。请核对这段时间的操作记录。

**离线核对写入线索**　运行 `python -m unittest discover -s tests -p test_audit_match.py -v`。测试将合成 4663 记录与目录通知配对，Windows 上还会在临时目录生成真实文件通知。无需管理员权限，不访问安全日志或真实 U 盘。

每次从盘符根目录开始监听时创建独立的 `WatchSession`，将其 `key` 传给 `file_watch.watch` 的 `session_key`。用 `match` 核对同一主机、同一连续监听时段内的创建或修改通知和审计记录。换卷、通知丢失或重启后需重新建立会话。只有盘符和完整相对路径对应、时间相差不超过默认 2 秒的记录才列为候选。路径大小写按原样匹配，设备路径和其他别名可能漏配。时间窗口尚未用真实审计延迟校准。

监听一级子目录时用 `WatchSession("F:", started_at, folder="VWT-Test")`。安全日志路径必须包含完全相同的目录名，剥离该层目录后再与通知中的相对路径核对。默认仍从盘符根目录匹配。

单条候选为 `candidate`，多条不同记录为 `ambiguous`，无匹配为 `unmatched`，其他通知为 `ignored`。`summary()` 保留状态和事件记录号。`evidence()` 分别比较账号安全标识符（SID）和进程编号（PID）。至少两个不同的有效值返回 `multiple`，全部有效且相同返回 `single`，其余返回 `unknown`。即使只有一个 SID，也可能是共享账号或服务账号。结果不含账号名、SID 原文和路径，`attribution_verified` 始终为假。当前仅用于离线复核。

**离线解析单条 4663 事件**　在后端根目录用 PowerShell 验证合成样本，无需管理员权限或启动服务。

```powershell
Get-Content -Raw tests/fixtures/synthetic-4663.xml | python -m vwt_api.file_audit
```

命令只从标准输入接收一条 UTF-8 Windows 事件 XML（最多 64 KiB）。示例仅含 ASCII 字符，处理中文时请确保管道使用 UTF-8。输出 `write_candidate` 表示文件对象使用过写入或追加相关权限，`ignored` 表示不在筛选范围内，`invalid_event` 表示输入无效。合成样本中的操作进程编号为 4660，来自 `EventData/ProcessId`。账号、SID、文件和进程路径只在解析结果对象内保留，不在命令行摘要中显示。

目录创建文件或子目录也会用到这两种权限。解析器不验证 XML 来源，不判断目标是不是 U 盘，不确认复制完成或违规。命令不读取系统日志，不写入业务数据库。

**文件操作审计预检**　在准备运行监测程序的 Windows 身份下执行 `python -m vwt_api.audit_preflight`。命令分别查询可移动存储和文件系统的系统级审计策略，再尝试打开安全日志的 [4663 事件](https://learn.microsoft.com/en-us/windows/security/threat-protection/auditing/event-4663)查询。无需启动服务，不更改策略，不提取日志条目。

- `queried` 表示已读取策略，`success` 和 `failure` 分别表示是否配置成功和失败审计。4663 只记录已使用的访问权限。文件系统审计还要结合目标对象的审计设置判断。
- `access_denied` 表示当前进程权限不足，`unknown` 表示结果无法判定。两者都不能据此认定审计已关闭。
- `security_query.status=opened` 仅表示成功打开查询句柄。预检的 `attribution_verified` 始终为 `false`。后续需用授权合成样本核对事件中的 Windows 账号、进程、对象和访问权限，再与受控写盘回执比对。单条事件无法证明复制完成或业务账号归属。

**随插拔监听指定盘符**　在 Windows 后端终端运行 `python -m vwt_api.removable_watch F:`，将 F: 换成要测试的盘符。可以先启动再插盘。只要 Windows 将该盘符识别为可移动盘，程序就会监听其根目录及子目录，包括之后接管该盘符的其他可移动卷。只想观察单个目录时请使用下方的 `file_watch`。

看到 `monitoring` 表示等待设备，`watching` 才表示文件监听已启动。每两秒复核卷身份，发现移除、换卷或无法确认身份时关闭原监听。设备断开也可能先触发 `watch_failed`，程序会重试。切换、启动和重试期间可能漏报。按 Ctrl+C 停止并释放句柄，再安全弹出 U 盘。此命令只向终端输出事件，不读取文件内容，不判断写入权限，不拦截复制。

**随插拔匹配导出成品**　运行 `python -m vwt_api.removable_watch F: --match-exports VWT-Test`。请确保首次接入 F: 的是已授权的测试盘，根目录下已有普通文件夹 `VWT-Test`。参数只填一级目录名。看到 `watching` 后再向该目录或子目录复制新版后端登记的成品，命中时查看 `export_match` 的 `trace_ids`。匹配规则见下文。此模式只读取指定目录树内的候选文件，断开后可等待原卷重新接入同一盘符。若检测到不同卷，输出 `volume_changed` 并退出，需重新选择。缺少目录时会重试，索引不可用时退出。不会自动创建目录、补扫旧文件或拦截复制。

**本地保存命中记录**　在同一台后端主机上配置已登记真实终端的环境变量 `VWT_TERMINAL_TOKEN`，运行 `python -m vwt_api.removable_watch F: --match-exports VWT-Test --record-matches`。默认关闭保存。启动和每次保存均检查终端凭证及绑定账号，模拟终端不可用。此选项需要后端数据库写权限。

`export_match` 表示内容匹配，随后出现 `observation_saved` 才表示本地事务提交成功。`terminal_export_observations` 按事件编号关联本次全部候选编号，记录终端、UTC 命中时间和卷指纹前缀。命中可涉及其他账号导出的成品，无法据此确定复制人、写入结果或违规行为。使用同一数据库的 API 可供调查员在「溯源查档」页查询命中记录，页面将其与受控写盘回执分开展示。出现 `observation_failed` 时程序退出，请检查凭证或数据库后重启，失败的事件不会自动补录。

**目录变化验证**　在 Windows 上运行 `python -m vwt_api.file_watch "F:\VWT-Test"`，请将示例路径换成已有的本地测试子目录。看到 `watching` 后再复制、改名或删除合成样本，按 Ctrl+C 退出。默认仅监听该目录的直接变化，不扫描已有文件，不读取文件内容，不写入审计库。请勿将输出重定向到被监测的目录。

**匹配已登记的导出成品**　在后端环境运行 `python -m vwt_api.file_watch "F:\VWT-Test" --match-exports`。请指定已授权的测试子目录，并与 API 使用相同的数据目录。程序递归监听新增、改名和修改通知，先按大小查询成品索引，仅对大小符合的文件计算 SHA-256。监听期间新登记的成品可用于之后的匹配。输出 `export_match` 的 `trace_ids` 列出内容相同的全部候选编号，可交给调查员查档。文件名、路径及摘要不输出。匹配结果本身不能确定操作者或违规行为。

同一监听会话内，首次命中后 2 秒内，同一路径的修改通知仍会触发内容核对。若候选编号完全相同，只输出一次 `export_match`。新建、删除、改名或核对不匹配会重置该路径的去重状态。连续覆盖相同内容且只有修改通知时，短时间内可能合并为一次命中。

匹配器只读查询数据库。遇到 `export_index_unavailable` 时请核对数据目录、读取权限，并确认新版后端已初始化数据库。已登记摘要在成品过期后仍可匹配，升级前缺少摘要的旧记录跳过。启动前的文件不会主动扫描。大文件计算摘要期间可能延迟后续通知，出现 `notification_gap` 或 `match_queue_full` 时需复核。此选项与 `--match-sample` 互斥。

**识别改名副本**　只在授权的测试子目录中启用以下选项。将样本路径换成已有的合成短片，最大 16 MiB。

```powershell
python -m vwt_api.file_watch "F:\VWT-Test" --match-sample "test-media\vwt-test-423db43f.mp4"
```

看到 `watching` 后，复制短片到该目录或其子目录。此模式会读取参考样本，对创建、修改或改名后与样本同大小的普通文件计算 SHA-256，包括其他扩展名。相同名称的通知合并等待约半秒。输出 `sample_match` 表示核对时文件与样本逐字节匹配，不能证明复制来源、操作人或具体写入过程。剪辑和重新编码会改变摘要。启动前的文件、整个目录移入、短暂停留的文件和高频操作可能漏检。`match_queue_full` 表示待查队列已满，`match_unavailable` 表示重试后仍无法核验。按 Ctrl+C 停止。

Windows [目录变化通知](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-readdirectorychangesw)会产生 `created`、`modified`、`renamed_from`、`renamed_to`、`deleted`。同名条目在一次运行中共用 `name_id`，改名后代号会变，重启后无法关联。`mp4` 仅按扩展名判断。一次复制可能产生多条通知，无法据此确认写入完成、来源、操作人或是否违规。出现 `notification_gap` 表示记录可能缺失，须另行核对目录。出现 `watch_failed` 后检查设备和权限再启动。

用 `python -m vwt_api.volume_watch --once` 查看当前可移动卷，去掉 `--once` 后每隔两秒扫描一次，按 Ctrl+C 停止。首次输出快照，随后输出插入、移除、同盘符换卷、卷标识或登记状态变化。扫描失败会保留上一次快照。短于扫描间隔的插拔可能漏报，卷摘要只能标识本机识别的卷，不能证明物理设备身份。

在使用本地账号模式的后端主机上可加 `--terminal-id $terminalId`，只读查询该终端的卷白名单。输出仅显示摘要前 12 位。登记状态包括已登记 `registered`、未登记 `unregistered` 和已撤销 `revoked`。未指定终端为 `not_checked`，终端无效或查询失败为 `unknown`，无法识别卷为 `unavailable`。移除事件显示最后一次观测到的状态。监测结果仅供诊断，实际写盘仍须通过服务端两次预检。

在实际操作员的普通终端运行 `python -m vwt_api.windows_preflight`，可离线查看 Windows 版本、当前进程管理员权限、可移动盘符，以及计算机和当前用户的两项[可移动存储策略](https://learn.microsoft.com/en-us/windows/client-management/mdm/policy-csp-admx-removablestorage)。该命令不需要凭证，不写盘或修改策略。盘符只列出 Windows 识别为可移动的设备，部分 USB 硬盘会被识别为固定盘。

`deny_all` 表示所有可移动存储类拒绝访问，`deny_disk_write` 表示可移动磁盘禁写。`not_configured` 仅表示未找到对应值，`unknown` 表示无法可靠读取。计算机级限制可能同时影响服务账号。家庭版暂不承诺系统级禁写。

只读预检的 `isolation_verified` 始终为 `false`，不能作为写盘授权。后续需在隔离测试机用同一只测试盘验证普通用户直接复制被拒、独立服务身份经授权可写并回读、撤销后受控写入被拒。不要在日常电脑上为测试启用全局禁写。

先同步更新 API 和 CLI。写盘命令下载前、下载完成后各调用一次 `POST /api/v1/artifacts/{artifact_id}/write-check`，用个人 Bearer 凭证和 `X-VWT-Terminal-Token` 终端凭证核对权限。仅允许绑定同一导出账号的有效 `terminal` 终端操作本人当前可下载的成品。请勿在代理日志中记录凭证头。模拟终端仍可上报模拟事件。

**升级后需先登记目标卷。** 重启新版 API，更新终端 CLI。每个终端的白名单初始为空。管理员在实际写盘的 Windows 终端确认盘符并只读查询卷摘要，无需提供凭证。

```powershell
python -m vwt_api.terminal_write_client volume-id 'F:\'
```

在后端主机使用已有终端编号和上一步输出的完整摘要授权。请限制后端数据目录和管理命令的访问权限，普通写盘账号不应能直接修改授权数据库。

```powershell
$terminalId = '登记终端时返回的 terminal_id'
$fingerprint = '上一步输出的 64 位小写十六进制 fingerprint'
python -m vwt_api.terminal_cli allow-volume $terminalId $fingerprint
python -m vwt_api.terminal_cli list-volumes $terminalId
```

需要撤销时执行 `python -m vwt_api.terminal_cli revoke-volume $terminalId $fingerprint`。列表中 `revoked_at` 非空表示已撤销。再次授权会更新当前登记。两次预检均须收到 HTTP 204 且 `X-VWT-Volume-Fingerprint` 响应头与请求一致。卷未授权、旧版服务未确认摘要、检查超时、凭证撤销或成品过期时，命令退出 1，客户端不创建目标文件或回执，也不上报写盘结果。`retry` 只补报既有回执，无需重新下载成品。

服务端核实终端绑定和本人可下载成品后，若卷未登记或已撤销，每次拒绝预检都在对应溯源编号下记录一条 `blocked / policy_denied` 事件。设备标签只附卷摘要前 12 位。预检成功、身份不符或成品不可用时只记请求审计。预检拒绝仅说明服务端未授权，不能证明发生了实际写入或 Windows 系统级拦截。

可用 `python -m vwt_api.audit --event-type terminal_write_checked --resource-id $artifactId` 查询请求审计。核实服务端拒绝时，将事件的 `event_id` 去掉连字符后与 `request_id` 匹配，并核对账号、成品和 403 状态，避免仅凭终端可填写的设备标签判断来源。

摘要来自本机 Windows 卷 GUID 路径，盘符和手填标签不参与授权。更换终端或重新格式化后需重新核对。写盘事件的 `device_label` 附加摘要前 12 位，手填标签最多 49 个字符。该字段用于查档提示。服务端依赖受控客户端上报，无法据此验证物理硬件身份。预检不能阻止其他应用写盘，也无法撤回最终检查后已写出的数据。

终端组件通过环境变量 `VWT_EXPORT_TOKEN` 获取导出账号的个人凭证，通过 `VWT_TERMINAL_TOKEN` 获取与该账号绑定的终端凭证。选择 Windows 识别为可移动驱动器的目标，指定尚未存在的 MP4 文件名，并在本机磁盘上指定唯一的回执文件。以下示例使用已有导出成品的 `artifact_id`，将路径替换为实际位置。

```powershell
$artifactId = '此处替换为导出返回的 artifact_id'
python -m vwt_api.terminal_write_client --server http://127.0.0.1:8000 write $artifactId --destination 'F:\\study-export.mp4' --receipt '.\\write-receipt.json' --device-label 'USB-01'
```

回执目录同时用于暂存完整 MP4，必须是已存在的本地固定磁盘目录，且与目标 U 盘分属不同盘符和卷。CLI 在下载前和下载完成后核对目标目录、目标卷与回执卷。无法识别卷、换盘导致卷标识改变或目标目录变化时，停止本次操作，退出码为 1，不生成写盘事件。请重新确认设备后再执行。

复查通过后，CLI 独占创建目标文件，完成刷盘和 SHA-256 回读。输出包含 `event_id`、写入结果、回读结果及上报状态。退出码为 0 时，回读匹配且上报已接受。2 表示写入或回读有异常且审计已接受。3 表示后端尚未确认上报，使用同一份回执重试。1 表示准备或回执出错，应先检查目标是否已创建。发生写入中断时，目标上可能残留不完整文件，CLI 会保留该文件供现场核对。

```powershell
python -m vwt_api.terminal_write_client --server http://127.0.0.1:8000 retry --receipt '.\\write-receipt.json'
```

重试使用终端凭证及原事件编号。它只上报回执，断电或进程中止留下的不完整回执需人工核对。远程 API 地址使用 HTTPS。本工具的审计范围是通过该命令发起的写盘。

### 管理历史录像调阅授权

在后端主机上使用录像编号和个人账号编号管理调阅授权。调阅授权与导出授权分别设置。

```powershell
python -m vwt_api.recording_cli grant-playback $vwtRecording.recording_id '<个人账号编号>'
python -m vwt_api.recording_cli revoke-playback $vwtRecording.recording_id '<个人账号编号>'
```

调阅会话要求账号已启用。撤权会使已有会话失效，重新授权后需创建新会话。调阅授权发生变更时，`data_dir/assets.sqlite3` 的 `playback_access_events` 表在同一事务内记录 UTC 时间、本机操作系统用户名、操作、录像编号和目标账号编号。重复授予或撤销同一授权只返回当前结果。当前命令用于管理授权，浏览器播放入口仍待接入。

获准调阅的个人账号可以向 `POST /api/v1/recordings/{recording_id}/playback-sessions` 发送无正文请求，同步创建会话并将准备任务排队。每次申请创建新会话，客户端不应自动重试。用返回的 `session_id` 请求 `GET /api/v1/playback-sessions/{session_id}` 查看准备状态，查询时重新校验会话归属、授权和有效期。

用 `GET /api/v1/playback-recordings` 获取当前个人账号可调阅的录像。结果字段与导出目录一致，按起始时间倒序排列，同一时间按录像编号升序排列。没有调阅授权时返回空列表。申请会话时会重新检查所选录像的授权。

状态变为 `succeeded` 后，带个人 Bearer 凭证请求 `GET /api/v1/playback-sessions/{session_id}/media`。每次读取复核调阅权限并记录 `playback_media_requested` 审计。普通请求返回 MP4，单段 `Range` 返回 `206`，范围无效返回 `416`。会话过期或撤权后的新请求会被拒绝。客户端已经收到的视频字节仍可在本机缓冲中保留。浏览器接入时通过请求头传凭证，URL 中只放会话编号。

调查员用原有 `GET /api/v1/traces/{trace_id}` 查询导出或调阅水印。调阅登记带有 `record_type: playback`，含申请账号、会话编号、会话创建时间、水印签发时间、播放副本就绪时间和录像来源。撤权、会话到期或清理副本后仍可查档。要核对媒体请求时间，可按会话编号查 `playback_media_requested` 审计。

## 使用个人凭证访问 HTTP

在与 API 相同的数据目录创建账号并签发凭证，然后修改实际使用的 `config.yml`：

```yaml
auth_mode: local
auth_token_ttl_hours: 24
```

API 启动前，在其终端移除两项联调凭证环境变量。即使变量值为空，`local` 模式也会拒绝启动；不能同时启用两种来源。

```powershell
Remove-Item Env:VWT_DEV_EXPORT_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:VWT_DEV_INVESTIGATOR_TOKEN -ErrorAction SilentlyContinue
& $vwtPython -m uvicorn vwt_api.app:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

通过 `Authorization: Bearer <个人凭证>` 调用原有七个接口。`GET /api/v1/me` 仍只返回稳定的 `account_id` 和当前 `permissions`；账号名称和凭证内容不进入响应。账号角色变化、停用、凭证撤销和到期在后续请求认证时检查，不需要重启 API。已有进行中的请求和下载不被中断，已经受理的任务继续使用受理时的归属和权限快照。

凭证缺失或无效仍为 `401 / unauthorized`，缺权限为 `403 / forbidden`，越权访问他人的素材、任务和成品仍按资源返回 `404`。认证存储损坏或不可用返回 `503 / service_unavailable`，不回退联调身份，也不将内部错误或凭证写入响应和 HTTP 日志。`/health` 仍仅代表 HTTP 服务可响应，不能用其 `200` 推断账号存储和视频处理均正常。

恢复联调时设置 `auth_mode: dev`，按下一节配置联调凭证并重启 API；个人账号和凭证记录不会被删除，历史 `dev-exporter` 等归属也不会自动转为某个个人账号。认证模式不热更新，不能只改文件而不重启。

## 个人账号接入验收记录

2026-12-03，对后端 `7d5c417..dfc5f88` 和前端 `74483c6` 完成本机账号联调。API 与 Vite 仅绑定本机回环地址，使用独立临时数据库，通过实际账号命令创建两名导出账号及一名调查账号。没有修改日常运行数据。

- 实际 HTTP 请求验证三个账号的身份、停用/启用、角色变更和凭证撤销，不以 ASGI 内部请求代替本轮网络联调。
- 浏览器验证个人账号进入对应页面，重新验证后刷新权限菜单；旧调查页面在权限移除后仍被后端以 403 拒绝。菜单不会因管理员修改角色自动推送更新，需重新验证账号。
- 临时将凭证表移离原名以模拟存储故障，账号验证显示暂不可用并保留凭证，健康检查仍显示服务可达；恢复表后可以重新验证。随后撤销已登录凭证，业务请求返回 401，页面清除凭证和会话，提示重新验证。
- 全量 143 项 unittest 通过；干净受跟踪源码副本模拟不可导入 Torch 时，同样发现 143 项，133 项通过、10 项可选依赖测试跳过。该检查复用现有测试依赖，不等同于远端 GitHub Actions 或全新操作系统安装验收。
- 分支只读审查未发现重要正确性、安全或兼容性问题。结束后已停止本轮启动的服务并撤销全部测试凭证，HTTP 日志未包含测试凭证。

本轮验收范围是账号接入及前后端身份/错误处理，没有重跑真实视频导出、模型鲁棒性、终端阻断或便携打包验收，也未实现密码登录、统一身份或防篡改审计。

## 本机联调约定

Vite 开发页面使用 `http://127.0.0.1:5173`。配置 `server.proxy` 将 `/api/v1` 原样转发到 FastAPI 的 `http://127.0.0.1:8000`，保留 `Authorization` 和 `Idempotency-Key` 请求头，原样返回 `Location` 和 `Content-Disposition` 响应头。浏览器继续请求相对路径，例如 `/api/v1/me`。两个服务都绑定本机回环地址。 [Vite 开发代理](https://vite.dev/config/server-options.html#server-proxy)

后端开发者启动联调服务前，为下面两个环境变量各生成一份随机凭证，例如分别运行 `python -c "import secrets; print(secrets.token_urlsafe(32))"`。需要用哪种身份就向联调人员私下提供对应凭证，由联调人员在真实请求模式临时输入。前端将凭证保存在当前页面内存中，向受保护的接口发送 `Authorization: Bearer <token>`。凭证放在本地环境和联调会话中，避免进入仓库、构建产物和请求日志。

| 后端环境变量 | 测试账号 | 权限 |
| --- | --- | --- |
| `VWT_DEV_EXPORT_TOKEN` | `dev-exporter` | `watermark:embed` |
| `VWT_DEV_INVESTIGATOR_TOKEN` | `dev-investigator` | `watermark:extract`、`trace:read` |

`GET /api/v1/health` 可匿名访问。`GET /api/v1/me` 返回当前账号及权限。凭证缺失或无效时返回 `401 / unauthorized`。缺少操作权限时返回 `403 / forbidden`。对不存在、已失效或超出访问范围的资源统一按资源类型返回 `404`，错误码为 `asset_not_found`、`job_not_found`、`artifact_not_found` 或 `trace_not_found`。错误正文统一使用 `{"error":{"code":"...","message":"..."}}`。

## 上传和任务

`POST /api/v1/assets` 接收一份 `file` 和 `purpose`（`source` 或 `sample`）。上传通过后将视频和 SQLite 素材索引保存在配置的数据目录。返回的 `expires_at` 是登记时间加上配置的保留时长，使用 UTC。已受理的任务会保留所需素材，直到任务结束。

Conda 配置安装 FFmpeg 及 `ffprobe`。已有 `vwt` 环境时可运行 `conda env update -f environment.yml` 同步依赖。使用其他 Python 环境时，将 `ffprobe` 放入 `PATH`，或将 `VWT_FFPROBE` 设置为其可执行文件路径。

- 每次上传单个文件，文件本体上限为 **512 MiB（536870912 字节）**，不含 multipart 的表单开销。文件超过上限时返回 `413 / file_too_large`。
- 首轮支持 **MP4、MOV、MKV**，主视频流为 **H.264 或 H.265**。后端以实际媒体探测结果为准。已识别的视频不在支持范围时返回 `415 / unsupported_media`；文件无法识别或没有视频轨时返回 `422 / media_probe_failed`。探测服务自身不可用时返回 `503 / service_unavailable`。 [FFprobe 媒体探测](https://ffmpeg.org/ffprobe.html#Description)
- 兼容学校海康样本一类的录像导出文件。若探测为 MPEG-PS 容器且主视频流是 H.264，上传时由 API 调用 FFmpeg 转封装，保存为 MP4。视频流直接复制，可解码的音轨转为 AAC。原始设备文件由用户或设备保留。API 进程须能找到 FFmpeg，例如在启动前配置 `VWT_FFMPEG`。无法转换的录像返回 `422 / media_probe_failed`，工具不可用或处理超时返回 `503 / service_unavailable`。
- `POST /api/v1/jobs` 用当前账号的有效素材编号创建任务，成功返回 `202` 和 `Location`。同账号、同重试键和同参数返回原任务，键相同但参数不同时返回 `409 / idempotency_conflict`。即使素材后来过期，原请求在任务记录存在时仍可重试。
- `GET /api/v1/jobs/{job_id}` 查询当前账号自己的任务。执行器将任务从 `queued` 推进至 `running`，再到 `succeeded` 或 `failed`。前端当前保留会话内任务列表。
- `GET /api/v1/artifacts/{artifact_id}` 下载当前账号仍可用的成品，响应为 `video/mp4`。成品文件保存在 `data_dir/artifacts/`。
- `GET /api/v1/traces/{trace_id}` 由具备 `trace:read` 权限的账号查询已登记记录。记录时间分别对应水印编号预留和成品就绪，实际写入外接设备或网络外发需要终端侧事件核对。

## 受控外发包本机原型

使用经过水印回读校验的测试成品，在后端仓库运行以下命令。命令在终端隐藏口令输入，封装时需确认两遍。

```powershell
python -m pip install "cryptography>=44"
python -m vwt_api.export_package pack sample-marked.mp4 sample.vwtpkg
python -m vwt_api.export_package verify sample.vwtpkg
python -m vwt_api.export_package unpack sample.vwtpkg sample-restored.mp4
```

`pack` 分块加密 MP4 字节并写入包。它由操作者提供已核验的成品，可用独立水印工具复核水印。 `verify` 检查整个包和口令，通过时退出 0，不写视频文件。 `unpack` 只在全部分块通过验证后发布完整 MP4，目标须使用新文件名。解包期间会在目标目录为明文使用临时文件，正常失败会清理。异常断电或强制结束后，可检查目标目录下是否残留 `.vwt-package-*` 临时目录。

本机原型用于非敏感测试素材。使用 `local` 个人账号模式时，发放人也可以用自己的有效凭证在后端主机登记和封包。先用已完成回读校验的导出成品编号登记，再用输出的 `package_id` 封包。截止时间填写带时区的未来时间。

```powershell
python -m vwt_api.package_cli register '<成品编号>' --recipient '接收单位' --purpose '事件核验' --expires-at '<截止时间>'
python -m vwt_api.package_cli seal '<包编号>'
python -m vwt_api.package_cli copy '<包编号>' './delivery.vwtpkg'
python -m vwt_api.package_cli revoke '<包编号>'
```

命令在终端隐藏输入个人凭证，封包时另需输入并确认包密码。输出中的 `ready_at` 表示包已生成。发放人可以用 `copy` 在登记到期前复制加密包，目标文件名必须尚未使用。复制过程中保留加密，命令不会将文件发送给接收单位。目前的包可用密码离线解开，已复制出去的包不受服务端截止时间控制。接收方的查看授权和缓存清理属于后续流程。

`revoke` 停止新取包，也会阻止尚未发布的封包。重复撤销返回首次记录的 `revoked_at`。撤销保留发放记录和服务器加密文件，文件仍按登记的截止时间清理。此前已经开始的取包可以完成，已复制出去的包仍可用原密码打开。

在接收方使用个人账号的原型中，发放人可用 `bind-viewer` 为外发包绑定一个已启用的账号。接收方用自己的个人凭证运行 `check-view`。后端要求账号已绑定且仍启用，包已经就绪、尚未到期且未撤销。命令只返回资格和截止时间。

```powershell
python -m vwt_api.package_cli bind-viewer '<包编号>' '<接收账号编号>'
python -m vwt_api.package_cli check-view '<包编号>'
```

如需准备依赖服务端授权的包，先绑定接收账号，再在后端主机配置环境变量 `VWT_PACKAGE_SERVER_KEY`，值为安全生成的 32 字节随机密钥，以 64 位十六进制字符表示。运行 `python -m vwt_api.package_cli seal-online '<包编号>'` 生成 `server-v2` 格式。该格式用封包密码和服务端密钥共同派生加密密钥。服务端密钥须独立保存，丢失后既有在线包无法解密。原 `seal` 命令仍生成 `password-v1`，已有包按原方式使用。 [Argon2id 的密钥派生参数](https://cryptography.io/en/latest/hazmat/primitives/key-derivation-functions/#argon2id)

在线包的服务端内部入口 `open_package_for_view` 使用已认证的接收账号 ID。账号不匹配、已停用，或包尚未就绪、到期、撤销时，入口在解密前拒绝请求。通过检查后，入口将完整校验的视频暂存于服务端数据目录，并在交付读流前再次检查资格。临时文件在退出读取上下文时关闭并清理。

`stream_package_for_view` 在交付每个至多 64 KiB 的视频块前复查接收资格。浏览器播放接口同样在每块交付前复查，支持整段读取和单段 HTTP Range。若在响应开始后发现到期、撤销或接收账号停用，服务端中断传输。已缓冲的内容仍可能被播放。

#### 在线外发包浏览器播放联调

接收方使用现有个人凭证登录，输入 32 位小写十六进制包编号和封包密码。历史录像调阅继续使用现有接口。完整契约见 `docs/openapi.json`。

| 接口 | 请求与响应 |
| --- | --- |
| `GET /api/v1/export-packages/{package_id}/view-status` | 携带接收方 Bearer 凭证。当前具备在线播放资格时返回 `200` 和 `{"expires_at":"<带时区的 ISO 时间>"}`。播放期间可轮询该接口，无需重发包密码。 |
| `POST /api/v1/export-packages/{package_id}/media` | 携带接收方 Bearer 凭证及 JSON 请求体 `{"password":"<封包密码>"}`。成功返回 `200 video/mp4`。如提供单段 `Range`，返回 `206` 或 `416`。 |

两个接口都返回 `Cache-Control: private, no-store`。无效个人凭证返回 `401`，包括认证时发现账号已停用。有效的 dev 联调凭证返回 `403 local_account_required`。认证通过后，账号不匹配、包撤销、到期或包格式为离线版统一返回 `404 package_not_found`。密码错误或包完整性校验失败统一返回 `422 package_decryption_failed`。通过资格检查后，若后端缺少有效的 `VWT_PACKAGE_SERVER_KEY`，视频接口返回 `503 package_server_key_unavailable`。正文中的包密码只用于本次解密。

首版可复用历史录像的 `fetch`、Blob 和对象 URL 播放方式。建议播放期间每 5 秒查询资格，在到期或收到 `401`、`404` 时暂停并释放对象 URL，用户离开页面时也清理。整段 Blob 会等视频下载完成后再播放，联调建议使用 50 MiB 以内的 MP4，服务端目前没有为此设置固定大小上限。长视频的渐进播放与短期播放会话可另行对齐。

## 到期文件清理

在后端仓库使用同一套运行配置。默认命令预览待清理文件，`--apply` 在没有进行中的下载时运行。

```powershell
python -m vwt_api.cleanup
python -m vwt_api.cleanup --apply
```

清理范围包括 `data_dir` 下已登记且过期的素材、导出成品、播放副本和就绪外发包。排队中或正在处理的导出、提取任务引用的素材会保留。命令输出文件名单，其中 `playback` 列出到期播放副本，`packages` 列出已登记的到期加密包，`failed` 列出无法处理的文件，可在占用解除后重试。任务、查档、发放和审计记录继续保存在 SQLite 中。外发包清理只作用于服务端文件，接收方的副本和缓存由后续查看器流程处理。

## 日志和审计设计

- **运行日志用于排查故障。** API 和视频处理进程记录结构化日志，包含 UTC 时间、级别、组件、耗时、结果和错误码。API 请求以 `request_id` 关联，后台处理和重试以 `job_id` 串联。任务记录排队、开始和结束，媒体处理记录探测、转码和水印处理失败。服务日志按配置轮转，独立命令行的日志写入标准错误，便于从标准输出单独读取 JSON 结果。
- **业务审计用于追溯和人工复核。** SQLite 的 `export_records` 保留导出申请账号及当时权限、水印编号和成品就绪时间。`audit_events` 记录下载请求和查档的服务端访问结果，包含 UTC 时间、请求 ID、已认证账号、资源编号、HTTP 状态和错误码。未认证请求的账号字段为空。下载审计对应服务端作出响应的时点，受控写盘结果和回读状态见终端写盘回执，普通复制的内容匹配见 U 盘成品命中记录。仅凭下载审计无法确定文件是否写入或外发。

日志只记录排查和复核所需的字段，避免写入 Bearer 凭证、请求正文、视频内容和原始本地路径。审计入库失败时，同一条运行日志会标记 `audit_write_failed`。在有权读取本机数据库的后端主机上，可用服务的同一份配置查询。命令默认返回最新 20 条 JSON 事件，支持按资源编号和事件类型筛选，数据库以只读方式打开。

```powershell
python -m vwt_api.audit
python -m vwt_api.audit --event-type playback_requested --resource-id '1234567890abcdef1234567890abcdef' --limit 10
python -m vwt_api.audit --event-type playback_media_requested --resource-id '1234567890abcdef1234567890abcdef' --limit 10
```

`playback_requested` 按录像编号记录调阅申请及其 HTTP 结果。`playback_media_requested` 按会话编号记录播放副本读取请求。申请返回 202 表示后端已受理，副本就绪由调阅任务状态确认。

排查副本生成失败时，可用同一会话编号在 Worker 日志中定位 `job_started`、`playback_embedding_finished`、`playback_watermark_readback` 和 `job_finished`。中间两个事件分别记录嵌入和编码耗时、回读方式和耗时。开始和结束事件同时包含任务编号，便于与本机队列查询关联。

排查导出或调阅耗时波动时，先核对 Worker 的 `ready` 事件中 `torch_threads`（PyTorch 实际算子内线程数）、`ffmpeg_threads` 和 `ffmpeg_filter_threads`。嵌入和回读各自记录经过时间 `duration_ms` 和进程 CPU 用时 `process_cpu_ms`。后者包含同进程其他线程的 CPU 用时，不含 FFmpeg 子进程，可能大于经过时间。两者之差不能用作等待时间。对照时使用同一素材、相同水印配置和回读方式。

从调阅水印查到会话编号后，可用下列命令一起查看对应的申请和媒体读取请求。会话关联从本次升级后的新受理申请开始记录，旧申请仍可按录像编号查。

```powershell
python -m vwt_api.audit --playback-session-id '1234567890abcdef1234567890abcdef'
```

## 后端回归测试

在后端仓库用 Python 3.10 运行以下命令。测试使用临时 SQLite 和模拟文件，覆盖权限、访问审计、任务重试、旧表迁移、到期清理和水印编号载荷校验。

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

GitHub Actions 会在向 `main` 推送和发起或更新 PR 时运行同一组 Windows 测试。真实视频推理、转码和水印回读继续按本地加水印和提取的步骤验证。

## 导出耗时实验

候选算法的局部评测见 [标准依据与验收范围](docs/design/标准依据与验收范围.md)，后续内部封装与多算法接入草案见 [水印引擎接入方案](docs/design/水印引擎接入方案.md)。正式业务当前仍只使用 VideoSeal。

使用已安装的 PyTorch 和 FFmpeg，可从仓库根目录运行以下命令。将 `input.mp4` 换成一段有授权、时长已知的短视频。

```powershell
python scripts/benchmark_export.py --source 'input.mp4' --checkpoint 'test-media/models/y_256b_img.jit' --trace-id 31f4e1bf
```

脚本分别计量纯 FFmpeg 解码和编码、完整嵌入与编码、模型嵌入调用。各组件在流水线中会重叠运行，这些计时不能直接相加或相减。它会把短成品用流复制接成长文件，再对同一成品比较完整回读与片头、中段、片尾抽检，并用无水印成品做对照。默认在 `test-media/export-performance/` 下生成视频和 `results.json`。重复片段用于比较耗时，实际连续长录像的效果需另测。

## 离线汇总 CPU 缓存评测报告

`scripts/summarize_cache_matrix.py` 读取 S 轮这类多样本矩阵 JSON 报告，只需 Python 标准库，不加载 PyTorch、视频或模型。媒体执行入口仍是本地实验脚本，后续单独整理；真实报告和视频不纳入 Git。原 `benchmark_export.py` 的报告结构不同，不适用于此命令。

```powershell
python scripts/summarize_cache_matrix.py 'test-media/cache-matrix-0u5yiwch/results.json'
python scripts/summarize_cache_matrix.py 'test-media/cache-matrix-0u5yiwch/results.json' --output 'test-media/cache-summary.json'
```

默认向标准输出打印 JSON，`--output` 创建新文件；已有文件及原报告均受保护，写入失败或输入结构错误返回退出码 2。缺失输出目录不会自动创建。命令成功汇总时返回 0，报告中记录的测试失败仍原样展示；退出码 0 不代表水印或完整验收通过。

摘要按 `samples[].normalized` 与导出任务的 `spec.source` 精确分组，输出每模式的单次时间、均值、纳入次数、排除原因及摘要一致性。已完成且严格帧数和正数计时有效的导出才纳入均值；两种模式各至少两次有效测量才计算耗时变化，负值表示缓存更慢。缺少资源指标为 `null`，不冒充零占用。

`task_states` 和 `checks` 保留失败、超时、未执行及各类读取状态；`all_tasks_completed` 只描述已列出的任务，`all_recorded_checks_passed` 只描述报告里记录的检查，缺少读取证据或已有失败时为 `false`。它们不证明测试矩阵完整、媒体未被改动或标准达标。同模式摘要比较不足两份或缺少摘要时为 `null`。固定算例与异常输入验证见 `tests/test_benchmark_summary.py`。

回读无候选时，提取器的 `inconclusive`（不确定）会单独保留；正样本明确未检出为 `not_detected`，无水印对照明确无候选为 `no_candidate`。不确定结果无论来自正样本还是无水印对照，都不算通过；该启发式也不证明水印存在。任何阴性候选仍记为 `unexpected_candidate`。旧报告若把不确定空结果记成 `not_detected` 或 `no_candidate`，汇总器会依据同项原始 `reading.decode_status` 和空 `matches` 恢复为 `inconclusive`，不修改输入报告；缺少这份原始证据时不推断。

## 离线窗口分数分析

`scripts.score_analysis.analyze_window_scores(scores, expected_packet=None)` 是评测用纯 Python 函数，不运行模型、读取视频或产生候选编号。`scores` 接收非空 N×256 的列表/元组，元素必须为有限数字，不接受布尔值；后续可将捕获的 Torch 窗口转换成列表后分析。本函数不是命令行程序。

返回时间均值、四副本聚合分数、副本一致率和描述性分数幅度；不提供预期载荷时 `errors=null`。可用以下合成输入验证导入，不需要 Torch：

```python
from scripts.score_analysis import analyze_window_scores
result = analyze_window_scores([[-1.0] * 256])
print(result['sample_count'], result['repeat_agreement'])  # 1, 1.0
```

受控正样本可提供 32 字节、四份相同 64 位字组成的 `expected_packet`，仅用于读取结束后的计分。此时返回各副本及聚合后错误数、编号/校验位错误数、错误位置、受影响字节位置和连续错误段。位置从 0 开始，字节内高位在前；0–31 位为编号，32–63 位为校验，原始 256 位按四副本连续排列。错误段包含 `start/length`。这些统计针对窗口时间均值，不是逐帧误码率；预期码字不会参与聚合或修复，输入也不会被修改。该布局不适用于 64 位编号的两副本实验格式。

分析采用 Python 双精度重算，零值按 0 判位；接近零时可能与原 Torch float32 判位不同，返回的 `arithmetic` 明确标注这一点。原提取器独立捕获的候选与状态才是实际读取结果。分数幅度和副本一致率均不是校准概率，也不验证水印身份。本工具不校验预期码字的来源，不能用于阴性样本针对已知编号“找答案”。验证见 `tests/test_score_analysis.py`。

## 多窗口提取实验

调查员上传待查样本后，可向 `POST /api/v1/jobs` 提交以下请求，沿用原有鉴权和 `Idempotency-Key`。切换选项时需更换重试键。

```json
{"type":"extract","asset_id":"sample-01","experimental_review":true}
```

按响应的 `Location` 轮询。成功后先看常规 `result.decode_status` 和 `matches`，再看 `result.review.additional_trace_ids` 中的短窗口新增候选。即使常规未命中，也可能有候选。复核区间 `review_intervals` 覆盖两类编号，首末采样点以待查视频的相对毫秒表示。命中次数不能当作置信度，查档仍需 `trace:read` 和人工核对。

未启用时省略 `review`。启用后没有命中时两个数组均为空。采样时间不可用时任务失败，可换键另行提交普通提取。部署时同步更新 API 和 Worker，避免旧 Worker 忽略复核选项。

调查疑似拼接的视频时，可用独立命令检查常规窗口可能漏掉的短片段。

```powershell
vwt-extract 'sample.mp4' --model 'test-media/videoseal-smoke/y_256b_img.jit' --experimental-multi-window --json --ffmpeg-threads 2 --ffmpeg-filter-threads 1
```

命令和 HTTP 实验复核复用同一次模型推理的分数。当常规窗口大于 8 个采样帧时，同时检查 8 帧窗口（步长 4）和 4 帧窗口（步长 2）。4 帧窗口只检查完整窗口。两种窗口的命中都计入 `short_hits`，重叠窗口可能覆盖同一批采样点，次数不能视为独立证据。采样帧数不对应固定秒数。

命令行 JSON 中 `research_only` 为真，`original_result` 保留常规提取结果，`additional_trace_ids` 按首次发现顺序列出短窗口新增的去重编号。列表为空也不能排除拼接，尤其是强压缩的短片段。

新增编号只供人工核查，不能单独用于身份认定。该选项限 32 位编号，不能与 `--experimental-payload64` 或 `--experimental-soft-recovery` 同用。未启用复核的 HTTP 任务和发布回读均沿用常规提取。

在上述命令末尾追加 `--experimental-window-times` 可定位需要回看的片段。该选项需要 FFmpeg 支持 `-stats_mux_pre`，从解码输出记录采样帧的显示时间戳，时间戳缺失、乱序或与帧数不符时命令失败。未开启时沿用原有输出。

JSON 的 `window_hits` 按时间列出每个命中窗口的 `trace_id`、`window`（`regular` 或 `short`）、`first_sample_ms` 和 `last_sample_ms`。时间为待查视频播放时间，单位毫秒，首尾均指实际采样点。窗口可以重叠或跨越剪辑点，只用于定位复核范围，不能据此断定精确剪辑边界、原录像时刻或外发时间。

开启时间定位后，可先看 `review_intervals`，再用 `window_hits` 核对明细。相同编号的窗口重叠或共用端点时合并，存在时间间隔时分开，不同编号各自保留。每段按首个采样点排序，包含编号、首末采样毫秒值，以及常规窗口和短窗口的命中数 `regular_hits`、`short_hits`。没有命中时两个列表均为空。命中数不代表置信度，区间内也可能出现其他编号。

## 有限软判决研究原型

`vwt_watermark.recovery.recover_legacy_scores(scores)` 只接收 64 个有限聚合分数的列表/元组，不是 N×256 原始窗口，也不接收预期编号。核心函数已纳入安装包；源码目录中的 `scripts.soft_recovery` 保留同一函数的兼容导入。研究能力仅在独立提取 CLI 显式开启，不进入 API 或 Worker，也不会自动改变默认读取结果。

先按分数大于零判 1（零判 0），用现有 32 位编号加 32 位校验规则检查；成功时只返回原候选，`attempts=1`。失败后固定选绝对值最小的 16 位（相同幅度按位序），尝试其中一至三位的所有组合，含原检查共 697 次，不因首次搜索命中停止。结果标记 `research_only=true`，包含研究方法标识、实际次数、弱位位置和全部 `candidates`；每项含 `trace_id` 和 `flipped_positions`。位序从 0 开始、字节高位在前，翻位列表按选中弱位的顺序记录。

候选均仍需通过原校验；无候选、多候选和唯一候选必须由实验分别记录，不能只挑预期编号。弱位排序不是校准概率，32 位校验不是身份认证，增加尝试也增加误识别机会。16/3 根据现有开发样本提出，须用未参与选参的正样本及更多阴性验证；这里没有普适恢复率或标准达标结论。它只适用于旧 64 位字，不能用于 64 位编号实验格式。

若分数来自离线双精度重算，必须保留此数值来源及原读取器决定，不将研究结果冒充生产解码结果。超出三位或不在所选弱位范围的错误不承诺恢复。合成边界、候选保留及调用次数测试见 `tests/test_soft_recovery.py`。

共享引擎另提供显式研究方法 `VideoSealEngine.extract_research(...)`，只支持旧 32 位编号。它与默认 `extract(...)` 共用一次媒体检测流程，返回 `ResearchExtractResult`，保留 `original_result`，并单列 `recovered_matches`、各窗口来源及搜索次数；独立命令可显式启用，不用于 HTTP。没有原始候选且达到本次研究门槛的窗口参与搜索。低于门槛的窗口标为 `not_eligible`，原始命中窗口标为 `not_needed`。

每文件最多搜索前 32 个符合条件的窗口，恢复函数内校验合计不超过 22,304 次；其余符合条件窗口标为 `budget_skipped`，原解码继续。`budget_exhausted` 表示 32 次窗口调用额度已用完，不保证一定存在被跳过窗口。次数不包含原始解码已有的校验，预算不限制原有整片读取时间。候选保留窗口索引、翻位位置和恢复方法；多项结果不自动合并为唯一责任人。原始结果没有被研究候选改写，默认路径也不保存这些额外窗口记录。研究执行失败时抛出错误，不返回不完整成功结果。

安装或更新本仓库的独立工具后，可以显式调用：

```powershell
vwt-extract 'sample.mp4' --model 'test-media/videoseal-smoke/y_256b_img.jit' --experimental-soft-recovery --json --ffmpeg-threads 4 --ffmpeg-filter-threads 1
```

调查短片段时，在这条命令后追加 `--experimental-short-recovery`。此模式仅支持 80% 一致性门槛，不能与 `--experimental-multi-window` 合用。常规窗口大于 8 个采样帧时，额外检查 8 帧和 4 帧窗口。三类窗口复用同一次推理，共享每文件 32 个窗口的纠错额度。前段耗尽额度可能导致后段跳过纠错，直接提取会继续。长视频会产生更多窗口记录。

启用短窗口纠错后，JSON 的 `schema_version` 为 2。通过 `recovered_matches[].window_index` 查找 `windows` 中相应记录，`window_size` 为设计窗口长度，`sampled_frames` 为实际采样数，`first_sample_index` 从 0 开始，表示采样序列中的位置。它不等于原视频帧号或毫秒时间。各窗口直接读出的编号记录在 `original_trace_id`，`original_result` 只汇总常规直接命中。纠错候选可能与其他窗口的直接命中重复，需要人工核对。原有单独使用 `--experimental-soft-recovery` 的输出仍为版本 1。

研究提取默认要求重复码一致性至少达到 80%。人工复核时可显式追加 `--experimental-recovery-agreement 75`，让一致性在 75% 至 80% 之间的窗口也参与实验搜索。该参数仅能与 `--experimental-soft-recovery` 一起使用，可选值为 75 或 80。研究输出中的 `recovery_agreement_percent` 记录实际门槛，`original_result` 仍按常规提取规则计算。原有校验与搜索预算继续适用。

该选项默认关闭，且不能与 `--experimental-payload64` 组合，加水印命令也不接受它。实验提示只写 stderr；`--json` 的 stdout 为单个完整研究结果。文本模式明确区分 `original:` 与 `recovered:`，保留所有恢复候选和窗口/翻位信息，并显示预算状态。默认不加开关时输出原有 `decode_status/matches`，不会增加研究字段。JSON 中 `original_result` 可以仍为不确定，同时 `recovered_matches` 非空，这表示仅研究恢复产生候选。

命令退出 0 只表示执行完成，无候选或多候选也可能返回 0；不能据此认定身份或标准通过。参数错误返回 2、执行失败返回 1；执行失败时不向 stdout 写局部 JSON。研究能力仍未开放网页或 HTTP。

安装版烟测已验证实际生成的控制台命令：默认/实验读取保留相同原始结果，学校压缩片可以实验恢复，游戏的四位错误片保持未恢复，原始命中和明确阴性均不额外搜索；源码目录外再次验证一组命令结果相同。临时安装环境共享现有模型依赖，不代表无需 Python/PyTorch 或 U 盘免安装发布。完整误报率与标准验收尚未完成，公开测试范围见[标准依据与验收范围](docs/design/标准依据与验收范围.md)。

## 单短片 CPU 缓存对照

安装水印依赖并取得模型后，在仓库根目录运行以下命令。输入应为已获授权、尚未加水印、时长可探测且不超过 30 秒的短片；命令直接使用该文件，不自动裁剪或归一化。建议先从数秒低分辨率视频开始。

```powershell
python scripts/compare_cpu_cache.py --source 'short.mp4' --checkpoint 'test-media/models/y_256b_img.jit' --budget-seconds 600 --task-timeout 180
```

固定串行运行默认→缓存→缓存→默认四次导出，每个任务使用独立 CPU 子进程，最后再对无水印源做一次读取。两种模式均使用旧 32 位载荷、测试编号 `31f4e1bf`、CPU 模型最多四线程、FFmpeg 编解码/滤镜 4/1。读取使用至多两秒窗口；短片三个位置可能重叠，不能当作三个独立视频。加载、嵌入加编码和回读分别计时，输出严格解码并核对原片/成品帧数。冷进程测试不能直接外推长期运行的 Worker 性能。

`--ffmpeg`、`--ffprobe` 可指定工具路径，默认从 PATH 查找；本命令不读取后端 `config.yml`。`--work-dir` 默认为 `test-media/cpu-cache-comparison`，每轮新建独立 `run-*` 子目录，保留原始 `results.json`、可由离线汇总命令读取的 `summary.json`、子任务参数、日志和成品。原片保持不变。

任务超时会终止本次拥有的子进程树，保留失败状态并在剩余预算内继续其他任务；预算耗尽的后续任务保留为未执行。Ctrl+C 中断会清理当前子进程树并保存已有结果。预算覆盖准备、加载、导出及验证，进程终止与报告落盘可能有少量额外开销。

退出码 0 表示本轮全部计划任务执行且记录检查通过，1 表示失败/超时/预算不足、读取未通过或请求的画质计算失败，2 表示输入或配置错误，已捕获的中断返回 130。默认五个任务，进程树峰值采样默认关闭。原 `scripts/benchmark_export.py` 保留原行为。

先核对汇总中的 `all_recorded_checks_passed` 和各模式的 `checks`，再比较速度。即使所有任务都完成，短窗口也可能出现 `inconclusive`。各模式的 `export_range_seconds` 是有效导出中最长与最短耗时之差，少于两次时为空。原始报告的 `export_process_cpu_seconds` 和各窗口的 `read_process_cpu_seconds` 累计 Python 进程各线程的 CPU 秒数，不含 FFmpeg 子进程。多线程累计值可超过实际耗时，两者之差不能用作等待时长。模型调用细分时间、完整攻击矩阵、长片及标准验收尚未接入。

排查短片时，在上述命令末尾加 `--short-windows`。它在同一次模型回读中额外检查四帧和八帧采样窗口，并对无水印原片使用与成品相同的时间位置。查看 `results.json` 中每项检查的 `regular_status` 和 `additional_trace_ids`。短窗口单独找到预期编号仍保留常规回读的失败或不确定状态。成品出现额外错误编号或原片出现任何编号均判失败。此开关仅用于离线评测，叠加 `--test-transforms` 时转码测试仍按原规则执行。

如需采集资源，先在运行评测的 Python 环境手动安装轻量可选依赖，再加开关：

```powershell
python -m pip install -e ".[benchmark]"
python scripts/compare_cpu_cache.py --source 'short.mp4' --checkpoint 'test-media/models/y_256b_img.jit' --sample-resources
```

采样开关默认关闭，禁用时不导入 psutil；启用但缺依赖时，在探测素材或加载模型前明确报错，不自动安装。采样只覆盖嵌入加编码，加载和回读单独计时；加载后的模型仍驻留内存，因此阶段 RSS 包含模型占用。每 0.2 秒对本进程与递归子进程采样，RSS 求和可能重复计共享页，并会遗漏短峰值；CPU 按单核 100% 计，允许大于 100%，不能当作整机百分比。

原始报告记录 `peak_tree_rss_mib`、`peak_cpu_one_core_100`、`rss_samples`、`cpu_samples`、`sampling_errors` 与 psutil 版本。CPU 首次调用只建立基线；阶段太短时 CPU 可能仍为 null。有任意采样错误时，正式资源字段置 null，`observed_peak_*` 仅保留此前完整采样的观测值供排查，不代表整段测量完整。禁用及无水印读取任务不伪造资源数值。离线汇总沿用非空正式字段，错误及采样次数详原始 JSON；水印检查通过不等于资源测量有效。

画质计算同样默认关闭，可在命令末尾增加 `--measure-quality`，也可与资源采样组合：

```powershell
python scripts/compare_cpu_cache.py --source 'short.mp4' --checkpoint 'test-media/models/y_256b_img.jit' --measure-quality
```

每份成品通过严格帧数核对后，FFmpeg 分别计算 PSNR 和 SSIM；两输入统一为 8 位 YUV420P、按帧序号对齐，不额外缩放，也不重复最后一帧。它衡量包含水印和编码损失在内的像素差异，不评价播放时序、HDR 或完整色彩管理。指标没有内置合格阈值，不能替代人工画质及标准验收。

原始报告各任务的 `result.quality` 保存 `status`、`psnr_db`、`psnr_identical`、`ssim` 和独立计时 `seconds`。PSNR 正无穷表示本次对齐后的 YUV420P 数据没有差异，记录为 `psnr_db: null`、`psnr_identical: true`；不代表原始文件字节相同。SSIM 为有限值，可能低于零。默认状态是 `not_requested`，无水印对照为 `not_applicable`，不会自比较后虚构完美指标。

两个画质调用共用至多 30 秒，并受任务剩余预算及父进程超时约束；耗时不计入导出或资源采样。画质失败会保存错误并追加失败检查，随后在预算内继续水印读取，最终退出码为 1；因此可以分别看到画质故障和编号是否恢复。离线汇总目前不平均画质数值，详情以原始报告为准。

加入剪辑、压缩和缩放后的回读时，增加默认关闭的开关：

```powershell
python scripts/compare_cpu_cache.py --source 'short.mp4' --checkpoint 'test-media/models/y_256b_img.jit' --test-transforms
```

开启后共八个任务，在原五项之后追加默认首份成品、缓存首份成品、无水印原片三组处理；只使用已成功导出的成品，失败任务留下的文件不会参与。每组各生成 `clip1.mp4`（至多一秒）、`crf30.mp4`（至多两秒）、`scale720.mp4`（至多两秒、不超过 1280×720，保持比例并取偶数尺寸、不放大）。三项都重新编码为 H.264 CRF 30，因此剪辑和缩放项也包含编码损失。起点优先取 1.52 秒，短片向前调整，不足请求时长则用实际可用时长。

输出禁止覆盖，经过严格解码、计帧、探测后，读取器只拿处理后文件和至多两秒窗口。预期编号只在提取后比对。每项保存命令、截取位置、实际尺寸/帧数、读取原始结果、处理及读取时间；任务目录的 `transforms.json` 先列出三项计划再逐项更新，完整任务结果进入总报告。处理失败、没有检出、错误或多候选、未执行分别保留；阴性对照只要出现任意候选就判异常。

转换和读取与其他任务共用总预算和子进程超时，不计入原片导出耗时或资源采样；增大测试范围时需自行留足预算。总报告预先保留每组的三项计划；子进程超时、失败或中断时，恢复 `transforms.json` 中已落盘的检查，任务自身仍标记失败或超时，未完成检查不冒充通过。同源派生片不能算作多个独立阴性样本；低分辨率输入可能根本不发生缩小。这是固定小范围回归检查，未覆盖裁剪、旋转、去水印工具或完整标准攻击矩阵，也没有宣称标准达标。
