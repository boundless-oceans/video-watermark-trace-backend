# 海康 NVR 首次现场接入

首轮目标是确认设备型号、获准的连接方式，以及能否查到一段已知录像。能查到完整时段即可结束首轮，无需导出学校视频。

## 出发前

在后端仓库打开 PowerShell，普通权限即可。

```powershell
conda activate vwt
python -m scripts.mock_nvr --self-test
```

正常输出依次为 `read_complete`、`search_complete`、两次 `import_complete` 和 `api_check_complete`。最后三次录像编号相同。`export_granted: false` 表示测试账号入库后仍需单独授权，符合预期。模拟账号和临时证书只在本机使用。

## 现场只能查看菜单

请管理员协助核对以下项目。具体菜单名称随型号变化。

- [ ] 设备信息页的完整型号、固件版本和构建日期。区分录像机本体和萤石云客户端。
- [ ] 设备当前日期、时间、时区，与手机时间相差多少。
- [ ] 本地回放中一个获准测试的通道，选一段确定有录像的短时段，记下起止时间。
- [ ] 管理员是否允许测试电脑接入录像机所在网络，以及允许使用的 HTTPS 根地址和端口。校园网接入和云端在线状态均不能单独证明电脑可直连。
- [ ] 是否允许 ISAPI 读取设备信息、查询历史录像。是否有专用账号、可信证书及独立下载授权。

如果未获准联网，记录以上可确认的项目即可。不要修改网络、端口、证书、账号权限或录像计划。

## 获准从电脑访问指定设备

仅使用管理员提供的地址和专用账号。命令中的账号和密码由终端交互输入。地址须为证书匹配的 HTTPS 根地址，含实际端口，不含登录路径和凭证。

```powershell
$nvr = Read-Host '管理员提供的 HTTPS 根地址'
$pem = Read-Host '可信 PEM 文件路径（使用系统信任时留空）'
$tlsArgs = @()
if ($pem) { $tlsArgs = @('--ca', $pem) }
python -m vwt_api.hikvision_isapi $nvr @tlsArgs
```

核对 `model`、`firmware` 和 `input_ids`。输入通道编号和录像轨道号可能不同，请向管理员确认实际轨道号。获准查询后，在同一个终端继续。

```powershell
$track = Read-Host '已确认的录像轨道号'
$start = Read-Host '现场日期和开始时间，格式示例 2026-01-01T08:00:00+08:00'
$end = Read-Host '现场日期和结束时间，格式示例 2026-01-01T08:01:00+08:00'
python -m vwt_api.hikvision_isapi $nvr @tlsArgs --track $track --start $start --end $end
```

这两条命令都不会下载视频。将结果中的 UTC 时间换算为录像机本地时间，核对是否与回放一致。设备返回的完整片段可能比查询窗口长。

| 现场结果 | 下一步 |
| --- | --- |
| `search_complete` 且有片段 | 记录片段数量和时段是否相符。 |
| `items: []` | 先核对时区、录像轨道号及该时段是否确有录像。 |
| `channels_unavailable` | 保留型号、固件和 `reason`，请管理员核对通道读取权限。 |
| `http_401`、`http_403` | 停止尝试，记录 `stage`，由管理员确认认证方式和权限。 |
| `connect_failed`、`timeout` | 请管理员核对测试网络与指定端口的可达性。 |
| `tls_failed`、`ca_unavailable` 或设备仅支持 HTTP | 核对证书、主机名和接入条件。当前工具要求 HTTPS，不跳过证书校验。 |

## 回来后反馈

只需提供型号、固件版本、允许的接入方式、查询是否成功、时间是否相符，以及失败时的 `stage`、`status` 和 `reason`。请勿发送账号密码、设备序列号、验证码、二维码、内网地址或监控画面。
