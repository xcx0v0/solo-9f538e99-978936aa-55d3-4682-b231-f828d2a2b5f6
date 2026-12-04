"""内置 IPv4 路由表：正式(committed)路由与最长前缀匹配。"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    prefix: str
    endpoint: str


def canon(prefix: str) -> ipaddress.IPv4Network:
    """解析并规范化前缀；仅接受 IPv4，非法输入抛 ValueError。"""
    net = ipaddress.ip_network(prefix, strict=False)
    if not isinstance(net, ipaddress.IPv4Network):
        raise ValueError(f"仅支持 IPv4 前缀: {prefix!r}")
    return net


class RouteTable:
    def __init__(self, initial: dict[str, str] | None = None):
        self._routes: dict[ipaddress.IPv4Network, str] = {}
        for p, e in (initial or {}).items():
            self._routes[canon(p)] = e

    def set(self, prefix: ipaddress.IPv4Network, endpoint: str) -> None:
        self._routes[prefix] = endpoint

    def endpoint_of(self, prefix: ipaddress.IPv4Network) -> str | None:
        return self._routes.get(prefix)

    def match(self, target: ipaddress.IPv4Address) -> Route | None:
        """最长前缀匹配。"""
        best: ipaddress.IPv4Network | None = None
        for net in self._routes:
            if target in net and (best is None or net.prefixlen > best.prefixlen):
                best = net
        if best is None:
            return None
        return Route(prefix=str(best), endpoint=self._routes[best])

    def routes(self) -> list[Route]:
        return [
            Route(prefix=str(net), endpoint=ep)
            for net, ep in sorted(
                self._routes.items(),
                key=lambda kv: (-kv[0].prefixlen, int(kv[0].network_address)),
            )
        ]

    def copy(self) -> "RouteTable":
        t = RouteTable()
        t._routes = dict(self._routes)
        return t
