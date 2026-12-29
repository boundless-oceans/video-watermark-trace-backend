# 后端文档导航

第一次运行先看[后端使用说明](../README.md)。联调时直接查[正式 OpenAPI](openapi.json)，其中包含导出、调阅、外发包、溯源和终端写盘审计接口。

| 要解决的问题 | 从这里开始 |
| --- | --- |
| Linux 服务器部署和麒麟适配如何安排？ | [Linux 部署与验收计划](design/Linux部署与验收计划.md) |
| 如何启动服务、运行独立工具或配置 CPU 缓存？ | [运行和配置](../README.md) |
| 请求字段、错误码和权限如何约定？ | [正式 HTTP 契约](openapi.json) |
| 为什么 API 和命令行共用水印引擎？ | [早期接口设计](API与命令行契约草案.md)和[引擎接入方案](design/水印引擎接入方案.md) |
| 如何判断水印是否达到验收要求？ | [标准依据与验收范围](design/标准依据与验收范围.md)中的[原型差距](design/标准依据与验收范围.md#现有原型与后续验证) |

## 文档放在哪里

- 根目录保留导航、正式契约和前后端共同引用的接口草案。接口变更同步更新 `openapi.json`。
- `design/` 保存长期设计和验收依据。已有主题优先更新对应章节，实验结果须注明适用范围。
- `archive/` 保存历史快照。[终端审计草案](archive/terminal-audit.openapi.json)仅供回溯，生成客户端时使用根目录契约。
- `private/` 保存本机设计记录和实测细节，Git 忽略该目录。本机从 `docs/private/README.md` 进入。视频、运行日志和测试产物留在各自的本地目录。
## 成品与原片的配对验证

在仓库根目录配置好 FFmpeg、FFprobe 和 VWT_VIDEOSEAL_MODEL 后，使用同一录像的带水印成品与未加水印原片。两者均须是本地 16:9 MP4，至少 720p，时间轴对齐。示例编号应替换为实际导出编号，报告放在已存在的私有目录下。

```shell
python -m scripts.robustness_check export.mp4 original.mp4 abcdef01 docs/private/check-10.json --offset 10
```

每次从指定秒数开始，依次验证 2 秒和 1 秒 H.264 CRF 18、2 秒 CRF 30、2 秒 720p CRF 30、2 秒中心裁剪 CRF 18、2 秒中心裁剪后缩放至 720p CRF 30。中心裁剪保留宽高各约 80%。每项用相同参数处理未加水印原片。片段在临时目录处理，报告不覆盖已有文件。

报告应有 12 条 checks。带水印样本只接受 correct，未加水印对照应为 no_candidate。inconclusive 表示无法确定，processing_failed 表示处理失败。退出码 0 仅表示流程执行完成。每次更换取样位置请另选报告文件。相同原片、相同位置和参数的重复对照不能重复计入样本量。

### 字幕、遮挡、帧率与变速

增加 `--suite edits` 可运行第二组配对验证。先将 `VWT_VISIBLE_WATERMARK_FONT` 设为含中文字形的本地字体路径，FFmpeg 需要支持 drawtext。输入在指定起点之后需至少保留 3 秒。输出均为 2 秒，1.5 倍速和 0.75 倍速分别使用约 3 秒和 1.5 秒的源内容。

```shell
python -m scripts.robustness_check export.mp4 original.mp4 abcdef01 docs/private/edits-10.json --offset 10 --suite edits
```

前五项分别为底部 20% 黑条、单行中文字幕、每秒 10 帧、1.5 倍速、0.75 倍速，使用 H.264 CRF 23。最后一项叠加黑条和字幕，缩放为 854×480，降至每秒 10 帧，以 CRF 32 编码。组合项无法单独归因于某一种变化。测试前应确认显性标识位于遮挡区域内。此套件没有经过真实社交平台，也不代表手机翻拍效果。
