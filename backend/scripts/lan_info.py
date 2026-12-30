"""打印局域网连接信息，供「启动局域网服务.bat」调用。

为什么要单独写：这台机器上常有 VMware / VirtualBox / Hyper-V 的虚拟网卡
（192.168.x.1 之类），用 ipconfig 全列出来，用户根本不知道该填哪个。
这里用 UDP connect 拿「默认路由出口 IP」，它几乎总是手机能连上的那个真实地址。

输出只有 KEY=VALUE，纯 ASCII，避免 Windows 控制台代码页把中文搞乱。
用法：python scripts/lan_info.py
"""

from __future__ import annotations

import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def primary_ip() -> str:
    """默认路由出口 IP。UDP connect 不会真的发包，只让系统选路。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def other_ips() -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(str(info[4][0]))
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def read_token() -> str:
    env = ROOT / ".env"
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("API_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def main() -> None:
    main_ip = primary_ip()
    others = [ip for ip in other_ips() if ip != main_ip]
    print(f"IP={main_ip}")
    print(f"PORT=8000")
    print(f"TOKEN={read_token()}")
    if others:
        print(f"ALT={','.join(others)}")


if __name__ == "__main__":
    main()
