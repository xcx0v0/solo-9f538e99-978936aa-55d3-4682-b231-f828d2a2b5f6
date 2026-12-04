"""演练核心：试改(trial)、探测(probe)、确认/撤回、正式改动(commit)。

规则：
- 每次只允许一个在途试改，且只能试改正式表中已有的前缀，必须设确认时限。
- 试改立即叠加到有效路由表上；时限内凭“经本次试改路由发出的探测”的回包确认，
  确认后写入正式表；到期未确认自动撤回，正式改动不受影响。
- 探测发出后若目标改走别的路由（匹配前缀或下一跳变化），旧回包作废。
- 等待确认期间可正式改动其他前缀：与在途试改不相交的照常生效，相交的暂缓
  （返回 409，可稍后重提）。
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .echo import EchoEndpoint, ProbeIO
from .routing import Route, RouteTable, canon

BUILTIN_ROUTES = {
    "0.0.0.0/0": "echo-a",
    "10.0.0.0/8": "echo-a",
    "10.1.0.0/16": "echo-a",
    "10.2.0.0/16": "echo-b",
    "192.168.0.0/16": "echo-b",
}

ENDPOINT_NAMES = ("echo-a", "echo-b")


class DrillError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Trial:
    id: str
    prefix: ipaddress.IPv4Network
    old_endpoint: str
    new_endpoint: str
    started_at: datetime
    deadline: datetime
    status: str = "pending"  # pending / confirmed / rolled_back
    reason: str = ""
    confirmed_by: str | None = None  # 确认它的探测 token
    finished_at: datetime | None = None


@dataclass
class Probe:
    token: str
    target: str
    matched_prefix: str
    endpoint: str  # 实发端
    sent_at: datetime
    status: str = "pending"  # pending / confirmed / void
    detail: str = ""
    replied_at: datetime | None = None
    replied_from: str | None = None  # 实收端（按回包源端口识别）


class DrillManager:
    def __init__(self):
        bind_host = os.environ.get("ECHO_BIND_HOST", "0.0.0.0")
        self.dest_host = os.environ.get("ECHO_DEST_HOST", "127.0.0.1")
        self.endpoints: dict[str, EchoEndpoint] = {
            "echo-a": EchoEndpoint("echo-a", bind_host, int(os.environ.get("ECHO_A_PORT", "9001"))),
            "echo-b": EchoEndpoint("echo-b", bind_host, int(os.environ.get("ECHO_B_PORT", "9002"))),
        }
        self._port_to_name = {ep.port: name for name, ep in self.endpoints.items()}
        self.probe_io = ProbeIO(bind_host)
        self.committed = RouteTable(BUILTIN_ROUTES)
        self.trial: Trial | None = None
        self.trial_history: list[Trial] = []
        self.probes: dict[str, Probe] = {}
        self.stray_replies = 0
        self._expiry_task: asyncio.Task | None = None

    async def start(self) -> None:
        for ep in self.endpoints.values():
            await ep.start()
        await self.probe_io.start(self.on_reply)

    async def stop(self) -> None:
        if self._expiry_task is not None:
            self._expiry_task.cancel()
        for ep in self.endpoints.values():
            await ep.stop()
        await self.probe_io.stop()

    # ---- 有效路由表（正式表 + 在途试改覆盖） ----
    def effective_table(self) -> RouteTable:
        t = self.committed.copy()
        if self.trial is not None and self.trial.status == "pending":
            t.set(self.trial.prefix, self.trial.new_endpoint)
        return t

    def match(self, target: ipaddress.IPv4Address) -> Route | None:
        return self.effective_table().match(target)

    # ---- 时限 ----
    def refresh(self) -> None:
        """惰性到期检查：每次外部交互前调用。"""
        self._expire_if_due()

    def _expire_if_due(self) -> None:
        t = self.trial
        if t is not None and t.status == "pending" and _now() >= t.deadline:
            self._finish_trial(t, "rolled_back", "deadline_exceeded")

    async def _expiry_watcher(self, trial: Trial) -> None:
        try:
            await asyncio.sleep(max(0.0, (trial.deadline - _now()).total_seconds()))
            self._expire_if_due()
        except asyncio.CancelledError:
            pass

    def _finish_trial(self, t: Trial, status: str, reason: str,
                      confirmed_by: str | None = None) -> None:
        t.status = status
        t.reason = reason
        t.finished_at = _now()
        t.confirmed_by = confirmed_by
        if status == "confirmed":
            # 确认：试改写入正式表
            self.committed.set(t.prefix, t.new_endpoint)
        task, self._expiry_task = self._expiry_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self.trial = None
        self.trial_history.append(t)
        del self.trial_history[:-20]

    # ---- 试改 ----
    def start_trial(self, prefix: str, new_endpoint: str, confirm_seconds: int) -> Trial:
        self._expire_if_due()
        if new_endpoint not in self.endpoints:
            raise DrillError(400, f"未知回显端 {new_endpoint!r}，可选：{sorted(self.endpoints)}")
        try:
            net = canon(prefix)
        except ValueError:
            raise DrillError(400, f"非法 IPv4 前缀 {prefix!r}") from None
        if self.trial is not None:
            raise DrillError(409, f"已有在途试改 {self.trial.prefix}，每次只能试改一个前缀")
        current = self.committed.endpoint_of(net)
        if current is None:
            raise DrillError(404, f"前缀 {net} 不在正式路由表中，只能试改已有前缀")
        if current == new_endpoint:
            raise DrillError(400, f"{net} 现网下一跳已是 {new_endpoint}，无需试改")
        t = Trial(
            id=uuid.uuid4().hex[:12],
            prefix=net,
            old_endpoint=current,
            new_endpoint=new_endpoint,
            started_at=_now(),
            deadline=_now() + timedelta(seconds=confirm_seconds),
        )
        self.trial = t
        self._expiry_task = asyncio.create_task(self._expiry_watcher(t))
        return t

    def withdraw_trial(self) -> Trial:
        self._expire_if_due()
        if self.trial is None:
            raise DrillError(404, "当前没有在途试改")
        t = self.trial
        self._finish_trial(t, "rolled_back", "manual_withdraw")
        return t

    # ---- 正式改动 ----
    def commit_route(self, prefix: str, endpoint: str) -> dict:
        self._expire_if_due()
        if endpoint not in self.endpoints:
            raise DrillError(400, f"未知回显端 {endpoint!r}，可选：{sorted(self.endpoints)}")
        try:
            net = canon(prefix)
        except ValueError:
            raise DrillError(400, f"非法 IPv4 前缀 {prefix!r}") from None
        if self.trial is not None and self.trial.prefix.overlaps(net):
            raise DrillError(
                409,
                f"{net} 与在途试改 {self.trial.prefix} 相交，本次改动已暂缓，可稍后重提",
            )
        old = self.committed.endpoint_of(net)
        self.committed.set(net, endpoint)
        return {"prefix": str(net), "old_endpoint": old, "endpoint": endpoint}

    # ---- 探测 ----
    def send_probe(self, target: str) -> Probe:
        self._expire_if_due()
        try:
            ip = ipaddress.ip_address(target)
        except ValueError:
            raise DrillError(400, f"非法探测目标 {target!r}") from None
        if not isinstance(ip, ipaddress.IPv4Address):
            raise DrillError(400, f"仅支持 IPv4 探测目标 {target!r}")
        route = self.match(ip)
        if route is None:
            raise DrillError(404, f"无路由可达 {ip}")
        p = Probe(
            token=uuid.uuid4().hex,
            target=str(ip),
            matched_prefix=route.prefix,
            endpoint=route.endpoint,
            sent_at=_now(),
        )
        self.probes[p.token] = p
        ep = self.endpoints[route.endpoint]
        self.probe_io.send(f"PROBE {p.token}".encode(), self.dest_host, ep.port)
        return p

    def on_reply(self, data: bytes, addr) -> None:
        """回包回调（事件循环内同步执行）。"""
        self._expire_if_due()  # 迟到回包：先让到期试改撤回
        parts = data.decode(errors="replace").split()
        if len(parts) != 3 or parts[0] != "ECHO" or parts[1] != "PROBE":
            self.stray_replies += 1
            return
        p = self.probes.get(parts[2])
        if p is None or p.status != "pending":
            self.stray_replies += 1
            return
        p.replied_at = _now()
        p.replied_from = self._port_to_name.get(addr[1], f"{addr[0]}:{addr[1]}")
        self._settle_probe(p)

    def _route_changed(self, p: Probe) -> bool:
        route = self.match(ipaddress.ip_address(p.target))
        return (
            route is None
            or route.prefix != p.matched_prefix
            or route.endpoint != p.endpoint
        )

    def _settle_probe(self, p: Probe) -> None:
        if self._route_changed(p):
            p.status = "void"
            p.detail = "route_changed: 目标已改走别的路由，回包作废"
            return
        p.status = "confirmed"
        p.detail = f"回包来自 {p.replied_from}，路由未变"
        t = self.trial
        if (
            t is not None
            and t.status == "pending"
            and p.matched_prefix == str(t.prefix)
            and p.endpoint == t.new_endpoint
        ):
            # 时限内、经本次试改路由发出的探测回包 → 确认试改
            self._finish_trial(t, "confirmed", "probe_reply_via_trial_route",
                               confirmed_by=p.token)

    # ---- 视图 ----
    def trial_view(self, t: Trial) -> dict:
        return {
            "id": t.id,
            "prefix": str(t.prefix),
            "old_endpoint": t.old_endpoint,
            "new_endpoint": t.new_endpoint,
            "status": t.status,
            "reason": t.reason,
            "started_at": t.started_at.isoformat(),
            "deadline": t.deadline.isoformat(),
            "remaining_seconds": (
                max(0.0, (t.deadline - _now()).total_seconds())
                if t.status == "pending" else 0.0
            ),
            "confirmed_by": t.confirmed_by,
            "finished_at": t.finished_at.isoformat() if t.finished_at else None,
        }

    def probe_view(self, p: Probe) -> dict:
        return {
            "token": p.token,
            "target": p.target,
            "matched_prefix": p.matched_prefix,
            "endpoint": p.endpoint,
            "status": p.status,
            "detail": p.detail,
            "sent_at": p.sent_at.isoformat(),
            "replied_at": p.replied_at.isoformat() if p.replied_at else None,
            "replied_from": p.replied_from,
        }

    def list_probes(self) -> list[Probe]:
        self._expire_if_due()
        for p in self.probes.values():
            if p.status == "pending" and self._route_changed(p):
                p.status = "void"
                p.detail = "route_changed: 目标已改走别的路由，旧回包作废"
        return sorted(self.probes.values(), key=lambda p: p.sent_at, reverse=True)

    def current_trial_view(self) -> dict | None:
        self._expire_if_due()
        return self.trial_view(self.trial) if self.trial else None

    def last_trial_view(self) -> dict | None:
        self._expire_if_due()
        if self.trial is not None:
            return self.trial_view(self.trial)
        if self.trial_history:
            return self.trial_view(self.trial_history[-1])
        return None

    # ---- 演练台复位 ----
    def reset(self) -> None:
        if self.trial is not None:
            self._finish_trial(self.trial, "rolled_back", "reset")
        self.committed = RouteTable(BUILTIN_ROUTES)
        self.probes.clear()
        self.trial_history.clear()
        self.stray_replies = 0
        for ep in self.endpoints.values():
            ep.flush()
            ep.set_hold(False)
            ep.received = 0
            ep.replied = 0
