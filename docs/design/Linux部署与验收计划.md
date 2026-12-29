# Linux 部署与验收计划

近期优先验证 Linux 服务器。首个测试环境选用 Ubuntu 22.04 x86_64、Python 3.10 和 CPU，学校服务器的发行版和硬件待确认。国产系统候选为麒麟，暂缓专项适配。等确认具体产品、版本、CPU 架构和加速卡后，再核对依赖包并复跑下列验收。

## 第一阶段　自动回归

在干净工作副本和独立 Python 环境中运行。媒体自检需要 PATH 中的 FFmpeg 和 FFprobe，FFmpeg 需支持 libx264。

~~~bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python -m scripts.mock_nvr --self-test
python -m scripts.mock_nvr --self-test --chunked
~~~

提交合并请求或推送到 main 时，CI 分别运行 Windows 和 Ubuntu 回归。Ubuntu 另用两种传输方式验证本机 HTTPS 模拟录像机。每轮生成六秒合成录像，检查查询、首次入库、重复导入复用同一编号以及接口权限。预期末尾为 api_check_complete，export_granted 为 false。跳过的测试单独统计。

## 第二阶段　Linux 水印全流程

1. 在目标机器记录系统版本、CPU、内存、Python、FFmpeg、PyTorch 和模型版本。先用 CPU 验证模型加载，检查中文字体、编码器、文件权限和临时目录容量。
2. 按后端说明配置 VideoSeal 模型及依赖，运行 python -m scripts.mock_nvr --self-test --watermark --visible。核对显性编号和时间可读、隐性水印回读一致、查档关联正确。记录耗时、峰值内存与成品大小。
3. 用普通服务账号分别启动 API 与 Worker，检查重启后任务和档案可恢复，验证未授权导出被拒、授权后可下载并重新上传溯源。验证日志和备份恢复。

## 第三阶段　学校网络联验

确认服务器可达录像机或安排机房采集端。先核验证书与录像索引，再用授权短片核对机位、画面时间、时长和解码。现场曾通过 RTSP 获取短片，正式导入使用的 ISAPI 文件接口在旧设备上仍有兼容问题。单独验收这两条路径，记录时钟偏差与实际下载量。

Windows 的 U 盘监听、ETW 和设备 SDK 探针保留在终端侧。Linux 服务负责录像管理、水印任务和审计查询。若后续要求 Linux 桌面也能监听写盘，再单独评估终端实现。

## 首轮验证记录

2026-12-25 在 WSL Ubuntu 22.04、Python 3.10.12 临时副本中运行 543 项，515 项通过，28 项跳过。另用临时 Linux 版 FFmpeg 和 FFprobe 执行上述两轮合成录像自检，均通过，未自动授予导出权限。Windows 上复测 ETW 写入和海康 SDK 探针相关 44 项均通过。尚待验证 GitHub 托管环境、Linux 真实模型及学校服务器。

## Linux CPU 双水印验证

已在 WSL Ubuntu 22.04 x86_64 临时副本中验证 Python 3.10、PyTorch 2.8.0+cpu、VideoSeal y_256b_img.jit、FFmpeg 和 FFprobe 6.0 静态版、Noto Sans CJK。使用六秒合成录像，验证的是模拟设备和真实水印引擎。运行前按 README 准备 Python 依赖、CPU 版 PyTorch 和模型。下面的示例假定已安装 fonts-noto-cjk，媒体工具位于 PATH。

~~~bash
export VWT_VIDEOSEAL_MODEL="$PWD/test-media/videoseal-smoke/y_256b_img.jit"
export VWT_VISIBLE_WATERMARK_FONT=/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
mkdir -p test-media/linux-demo
python -m scripts.mock_nvr --self-test --watermark --visible --demo-dir test-media/linux-demo
~~~

- 水印自检会先试处理一帧，再启动模拟设备。若提示预检失败，检查工具是否支持 -fps_mode 和 drawtext。旧版 4.1 在本次环境中无法完成导出，另一个 7.0.2 静态构建缺少 drawtext。仅通过普通导入自检无法确认水印能力。
- 历史录像按原始时间戳编码，FFmpeg 6 使用 -filter_script:v 读取时间轴文件，新版本沿用 -/filter:v。字体配置同时作用于 Worker 导出和调阅。改配置后重启 Worker。
- 以末行 watermark_verified 为准。模拟账号先获授权，再导出成品，调查账号上传成品、提取唯一编号并核对档案。打开保存的 MP4，人工检查左下角中文、编号及签发时间。签发时间与录像拍摄时间分开核对。
- 首轮双水印样片编号 8e694f8a，抽帧确认中文可读。加入预检后复测编号 5b1c5234，查档通过。每次运行会生成新编号。下一步仍需在学校服务器验证常驻服务、重启恢复、性能和真实设备导入。

## Linux 进程重启验收

沿用上节的模型、中文字体和线程环境变量。在后端根目录用同一个 Python 环境执行下面一条命令。

~~~bash
python -m scripts.linux_restart_check
~~~

脚本在 /tmp 创建独立目录，生成六秒合成视频、临时证书、账号和数据库。模拟 NVR 只监听本机回环地址，Uvicorn 使用临时 Unix 套接字，Worker 在单独进程运行。脚本只停止本轮启动的进程组，正常退出或检查失败后清理临时目录。现有服务与学校设备均不参与。

| 输出标记 | 验收动作 |
| --- | --- |
| queued_import_recovered | 入队后重启 API，再次提交同一时段仍返回原任务。启动 Worker 完成首次入库，未授权暂存返回 404。 |
| interrupted_export_recovered | 单独授权，提交双水印任务。任务进入 running 后停止 Worker，确认任务仍处于 running，再启动 Worker。原任务成功后重启 API，再查原任务。 |
| recording_and_grant_reused | 再次导入同一时段，新任务复用原录像编号，授权目录仅显示这一条。 |
| watermark_verified | 下载成品，切换调查账号上传提取并核对唯一编号、账号、机位和录像时段。 |

只有末行核验成功且进程退出码为 0 才算完成。中断后 Worker 重新处理原任务，耗时包含重启和复查。该测试覆盖进程级恢复，尚需在目标服务器单独验证开机自启、备份恢复和断电场景。

WSL Ubuntu 22.04 实测通过。第二轮 Worker 报告恢复 1 项，重复导入与授权复查通过，溯源编号 98fcca57。

## 使用 systemd 管理 API 和 Worker

模板位于 [deploy/linux](../../deploy/linux)。适用于使用 systemd 的 Linux CPU 服务器。API 默认仅监听本机 127.0.0.1 的 8000 端口。两个服务可独立重启，每个数据目录只启动一个 Worker。以下步骤在目标服务器执行。当前 WSL 使用 init，已用 systemd 249 替换临时副本的 Python 路径做静态校验，独立进程预检和恢复验收通过，编号 955c95ca。开机自启与异常自动拉起留待实际服务器验证。

### 首次安装

1. 将干净的后端副本放在 /opt/vwt，在该目录准备 .venv、Python 依赖及 models/y_256b_img.jit。按前文验证 CPU 版 PyTorch、FFmpeg、FFprobe 与中文字体。程序、虚拟环境和模型应允许服务账号读取并执行所需程序。
2. 若尚无 vwt 服务用户，可用下面的命令创建。首次安装配置，已有配置先保留。

~~~bash
cd /opt/vwt
sudo useradd --system --user-group --home-dir /var/lib/vwt --shell /usr/sbin/nologin vwt
sudo install -d -m 0750 -o root -g vwt /etc/vwt
sudo install -d -m 0700 -o vwt -g vwt /var/lib/vwt /var/lib/vwt/data /var/lib/vwt/recordings
sudo install -m 0640 -o root -g vwt deploy/linux/config.example.yml /etc/vwt/config.yml
~~~

3. 按实际安装位置编辑 /etc/vwt/config.yml。模板只允许写入 /var/lib/vwt 和服务私有临时目录，录像库与数据目录应保持分离。模型与字体放在 /home 之外。设备列表初始为空。接入时按后端说明填写设备与轨道，凭证仅存放在 /etc/vwt/secrets.env，每行一个环境变量赋值，由 root 管理，权限 0600。该文件只放凭证，避免覆盖 VWT_CONFIG、数据目录或模型路径。
4. 在 /opt/vwt 下运行预检。首次部署还需按 README 创建本地个人账号，使用同一个服务用户和配置。预检会短暂创建并清理空目录。Worker 预检流式核对 y_256b_img.jit 的 SHA-256，再用一帧合成视频测试中文叠字与编码。若模型校验失败，检查 videoseal_model 指向的文件版本与完整性。正式 Worker 启动时会再次校验并加载模型。API 预检无需读取模型。

~~~bash
sudo -u vwt env VWT_CONFIG=/etc/vwt/config.yml .venv/bin/python -m scripts.linux_preflight
~~~

默认依次检查 API 和 Worker。看到两行“预检通过”并确认退出码为 0 后再继续。单独排查时在命令末尾加 `api` 或 `worker`，systemd 仍按服务分别检查。

Worker 用正式编码器生成两份三帧临时 MP4。FFprobe 先核对不等间隔的 0、40、120 毫秒时间戳，再核对从 300 毫秒开始、帧间隔为 1001/30000 秒的等间隔样本及其缩短的末帧时长。若提示时间戳测试失败，请核对配置中的 FFmpeg 和 FFprobe 版本及路径，确认 FFmpeg 支持从文件读取滤镜和 setts。此预检不连接录像机，也不运行模型推理。

5. 创建账号并安装服务。

~~~bash
sudo -u vwt env VWT_CONFIG=/etc/vwt/config.yml .venv/bin/python -m vwt_api.account_cli
sudo install -m 0644 deploy/linux/vwt-{api,worker}.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/vwt-{api,worker}.service
sudo systemctl daemon-reload
sudo systemctl enable --now vwt-api vwt-worker
~~~

### 日常检查与停用

~~~bash
systemctl is-enabled vwt-api vwt-worker
systemctl is-active vwt-api vwt-worker
curl --fail http://127.0.0.1:8000/api/v1/health
sudo journalctl -u vwt-api -u vwt-worker -n 50 --no-pager
~~~

同时核对 API 健康响应和 Worker 的 ready 日志。两个服务异常退出时等待五秒重启，手动停止后保持停止。若预检持续失败，先停用有问题的服务、核对日志并修正配置。改配置后用 sudo systemctl restart vwt-api vwt-worker 重启，更新单元文件后先执行 sudo systemctl daemon-reload。计划停机前等待在途任务结束。撤销自启并停止可用 sudo systemctl disable --now vwt-api vwt-worker，数据与录像保留。
