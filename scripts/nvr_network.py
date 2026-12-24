"""Read local Windows Ethernet and Wi-Fi settings without contacting the recorder."""

import json
import subprocess
import sys
from ipaddress import IPv4Address, IPv4Interface

from vwt_api.config import load_settings


_READ = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$rows = foreach ($nic in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
    if ($nic.NetworkInterfaceType -notin @('Ethernet', 'Wireless80211') -or $nic.OperationalStatus -eq 'Unknown') { continue }
    $addresses = @()
    $hasGateway = $false
    $leased = $false
    if ($nic.OperationalStatus -eq 'Up') {
        $properties = $nic.GetIPProperties()
        foreach ($gateway in $properties.GatewayAddresses) {
            if ($gateway.Address.AddressFamily -eq 'InterNetwork') { $hasGateway = $true }
        }
        foreach ($addr in $properties.UnicastAddresses) {
            if ($addr.Address.AddressFamily -eq 'InterNetwork' -and $addr.DuplicateAddressDetectionState -eq 'Preferred') {
                $addresses += $addr.Address.ToString() + '/' + $addr.IPv4Mask.ToString()
                if ($addr.PrefixOrigin -eq 'Dhcp') { $leased = $true }
            }
        }
    }
    @{name=$nic.Name; status=$nic.OperationalStatus.ToString(); speed=$nic.Speed; addresses=$addresses
      wifi=($nic.NetworkInterfaceType -eq 'Wireless80211'); gateway=$hasGateway; leased=$leased}
}
ConvertTo-Json -InputObject @($rows) -Compress
"""


def adapters():
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _READ],
        capture_output=True, check=True, timeout=load_settings().probe_timeout_seconds,
    )
    return json.loads(result.stdout.decode("utf-8-sig"))


def diagnose(row, target, others=()):
    if row["status"] != "Up":
        if row.get("wifi"):
            return "无线链路未就绪，请确认已连接实验室 Wi-Fi。"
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
        if any(target in IPv4Interface(addr).network for other in others
               if other["status"] == "Up" for addr in other["addresses"]):
            return "多张网卡的网段均覆盖录像机地址，请先核对系统路由。选择网卡不会绑定后续请求。"
        return "按本机掩码判断处于同一网段，尚未验证 VLAN、连通性或设备权限。"
    return "按本机掩码判断不在同一网段，请核对地址分配或路由。"


def check():
    if sys.platform != "win32":
        print("本机网络检查仅支持 Windows。")
        return 1
    while True:
        result = _check_once()
        if result is not None:
            return result


def _check_once() -> int | None:
    """None asks for a fresh list. Never reuse an index after a network change."""
    try:
        rows = adapters()
    except (OSError, subprocess.SubprocessError, ValueError):
        print("读取本机网络配置失败，请检查 PowerShell 和后端配置。")
        return 1
    if not rows:
        print("未找到可供检查的以太网或 Wi-Fi 接口。")
        return 1
    for index, row in enumerate(rows, 1):
        speed = f" {row['speed'] / 1_000_000:g} Mbps" if row["status"] == "Up" and row["speed"] > 0 else ""
        kind = "Wi-Fi" if row.get("wifi") else "以太网"
        print(f"{index}  {row['name']}  [{kind}]  {row['status']}{speed}")
    choice = input("选择实际接入的网卡序号，避开虚拟网卡。R 刷新，回车退出：").strip()
    if choice.upper() == "R":
        return None
    if not choice:
        return 0
    if choice not in {str(i) for i in range(1, len(rows) + 1)}:
        print("网卡序号无效。")
        return 1
    row = rows[int(choice) - 1]
    try:
        target = IPv4Address(input("录像机 IPv4 地址（只在本机比较）：").strip()) if row["addresses"] else None
        if target is not None and (target.is_unspecified or target.is_multicast or target.is_loopback
                                   or target.is_link_local or target.is_reserved):
            raise ValueError
        if row["status"] == "Up":
            print("DHCP 来源的 IPv4 地址", "有" if row.get("leased") else "未发现")
            print("IPv4 默认网关", "有" if row.get("gateway") else "未发现（同网段直连通常无需网关）")
        print(diagnose(row, target, (other for other in rows if other is not row)))
    except ValueError:
        print("请核对 IPv4 地址和子网掩码。")
        return 1
    if input("输入 R 重新读取网络状态，直接回车退出：").strip().upper() == "R":
        return None
    return 0
