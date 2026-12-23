"""Read local Windows Ethernet settings without contacting the recorder."""

import json
import subprocess
import sys
from ipaddress import IPv4Address, IPv4Interface

from vwt_api.config import load_settings


_READ = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$rows = foreach ($nic in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
    if ($nic.NetworkInterfaceType -ne 'Ethernet' -or $nic.OperationalStatus -eq 'Unknown') { continue }
    $addresses = @()
    if ($nic.OperationalStatus -eq 'Up') {
        foreach ($addr in $nic.GetIPProperties().UnicastAddresses) {
            if ($addr.Address.AddressFamily -eq 'InterNetwork' -and $addr.DuplicateAddressDetectionState -eq 'Preferred') {
                $addresses += $addr.Address.ToString() + '/' + $addr.IPv4Mask.ToString()
            }
        }
    }
    @{name=$nic.Name; status=$nic.OperationalStatus.ToString(); speed=$nic.Speed; addresses=$addresses}
}
ConvertTo-Json -InputObject @($rows) -Compress
"""


def adapters():
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _READ],
        capture_output=True, check=True, timeout=load_settings().probe_timeout_seconds,
    )
    return json.loads(result.stdout.decode("utf-8-sig"))


def diagnose(row, target):
    if row["status"] != "Up":
        return "有线链路未就绪，请检查网线和网口。"
    addresses = [IPv4Interface(item) for item in row["addresses"]]
    if any(item.ip == target for item in addresses):
        return "本机地址与录像机地址相同，请核对地址分配。"
    if not addresses:
        return "当前网卡没有就绪的 IPv4 地址。"
    usable = [item for item in addresses if not item.ip.is_link_local]
    if not usable:
        return "仅有链路本地地址（169.254.x.x），请核对 DHCP 或已分配的静态地址。"
    if any(target in item.network for item in usable):
        return "按本机掩码判断处于同一网段，尚未验证 VLAN、连通性或设备权限。"
    return "按本机掩码判断不在同一网段，请核对地址分配或路由。"


def check():
    if sys.platform != "win32":
        print("本机网络检查仅支持 Windows。")
        return 1
    try:
        rows = adapters()
    except (OSError, subprocess.SubprocessError, ValueError):
        print("读取本机网络配置失败，请检查 PowerShell 和后端配置。")
        return 1
    if not rows:
        print("未找到可供检查的以太网接口。")
        return 1
    for index, row in enumerate(rows, 1):
        speed = f" {row['speed'] / 1_000_000:g} Mbps" if row["status"] == "Up" and row["speed"] > 0 else ""
        print(f"{index}  {row['name']}  {row['status']}{speed}")
    choice = input("选择接网线的实体网卡序号，避开虚拟网卡，回车退出：").strip()
    if not choice:
        return 0
    if choice not in {str(i) for i in range(1, len(rows) + 1)}:
        print("网卡序号无效。")
        return 1
    row = rows[int(choice) - 1]
    try:
        target = IPv4Address(input("录像机 IPv4 地址（只在本机比较）：").strip()) if row["addresses"] else None
        print(diagnose(row, target))
    except ValueError:
        print("请核对 IPv4 地址和子网掩码。")
        return 1
    return 0
