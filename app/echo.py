"""本地 UDP 回显端与网关侧探测收发。

两个回显端(echo-a / echo-b)代表两个候选下一跳；回显端可暂扣(hold)回包、
稍后放行(release)，用于演练“迟到回包”场景。回包格式为 ``ECHO <原负载>``。
"""
from __future__ import annotations

import asyncio


class _EchoProtocol(asyncio.DatagramProtocol):
    def __init__(self, endpoint: "EchoEndpoint"):
        self.endpoint = endpoint

    def datagram_received(self, data: bytes, addr):
        self.endpoint.on_datagram(data, addr)


class EchoEndpoint:
    def __init__(self, name: str, bind_host: str, port: int):
        self.name = name
        self.bind_host = bind_host
        self.port = port
        self.hold = False
        self.received = 0
        self.replied = 0
        self._held: list[tuple[bytes, tuple]] = []
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _EchoProtocol(self),
            local_addr=(self.bind_host, self.port),
        )
        self._transport = transport

    def on_datagram(self, data: bytes, addr) -> None:
        self.received += 1
        if self.hold:
            self._held.append((data, addr))
        else:
            self._send(data, addr)

    def _send(self, data: bytes, addr) -> None:
        if self._transport is not None:
            self._transport.sendto(b"ECHO " + data, addr)
            self.replied += 1

    def set_hold(self, on: bool) -> None:
        self.hold = on

    def release(self) -> int:
        """放行全部暂扣回包，返回放行数量。"""
        held, self._held = self._held, []
        for data, addr in held:
            self._send(data, addr)
        return len(held)

    def flush(self) -> int:
        """丢弃暂扣回包（不放行），返回丢弃数量。"""
        n = len(self._held)
        self._held = []
        return n

    def stats(self) -> dict:
        return {
            "name": self.name,
            "bind": f"{self.bind_host}:{self.port}/udp",
            "hold": self.hold,
            "held": len(self._held),
            "received": self.received,
            "replied": self.replied,
        }

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()


class _ProbeProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_reply):
        self._on_reply = on_reply

    def datagram_received(self, data: bytes, addr):
        self._on_reply(data, addr)


class ProbeIO:
    """网关侧探测套接字：实发 UDP 探测、接收回包。"""

    def __init__(self, bind_host: str):
        self.bind_host = bind_host
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self, on_reply) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _ProbeProtocol(on_reply),
            local_addr=(self.bind_host, 0),
        )
        self._transport = transport

    def send(self, payload: bytes, dest_host: str, dest_port: int) -> None:
        if self._transport is not None:
            self._transport.sendto(payload, (dest_host, dest_port))

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
