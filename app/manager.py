"""演练核心：试改(trial)、探测(probe)、确认/撤回、正式改动(commit)。

规则：
- 每次只允许一个在途试改，且只能试改正式表中已有的前缀，必须设确认时限。
- 试改立即叠加到有效路由表上；时限内凭“经本次试改路由发出的探测”的回包确认，
  确认后写入正式表；到期未确认自动撤回，正式改动不受影响。
- 探测在“发包→收包”之间，只要最长前缀匹配的前缀或下一跳**曾经**变化
  （含切走又切回），即粘性作废（route_dirty），始终未变的照常确认。
- 作废只影响裁决：作废后到达的回包仍按 token 认领并记录实收端
  （replied_from/replied_at），先查过列表也一样；回包不再计 stray。
- 探测绑定发出时所属的试改实例 id；作废探测（以及旧实例的探测）不能确认
  当前试改——撤回后原样重开得到新实例，旧探测同样不能确认它。
- 等待中的 POST /probes 在原 wait 上限内等回包事件，回包到达即把实收端
  与 void/confirmed 状态一并返回；超时则返回当前记录。
- 等待确认期间可正式改动其他前缀：与在途试改不相交的照常生效，相交的暂缓
  （返回 409，可稍后重提）。
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import uuid
from dataclasses import dataclass, field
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
    endpoint: str  # 实发端（发出时最长前缀匹配的下一跳）
    sent_at: datetime
    status: str = "pending"  # pending / confirmed / void
    detail: str = ""
    replied_at: datetime | None = None
    replied_from: str | None = None  # 实收端（按回包源端口识别）；作废后到包也照记
    # 该探测发出时在途的试改实例 id：旧探测只能确认它自己所属的那次试改，
    # 撤回后原样重开（新 id）不能被旧探测确认。
    trial_id: str | None = None
    # 粘性标记：发包→收包之间匹配前缀/下一跳是否“曾经”变过。
    # 切走又切回也保持 True，不会因当前匹配复原而翻回有效。
    route_dirty: bool = False
    # 回包到达事件：等待中的 HTTP 请求可在原 wait 上限内等齐“实收端 + 状态”。
    reply_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)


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
        # 试改叠加层撤除（撤回/到期）或确认落表都会改变有效路由，
        # 立即对在途探测做粘性作废评估。
        self._notify_routes_changed()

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
        # 试改叠加立即改变有效表：评估所有在途探测的路由完整性。
        self._notify_routes_changed()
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
        # 正式改动落表后立即评估在途探测：匹配前缀/下一跳漂移即粘性作废。
        self._notify_routes_changed()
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
        trial_id = self.trial.id if self.trial is not None and self.trial.status == "pending" else None
        p = Probe(
            token=uuid.uuid4().hex,
            target=str(ip),
            matched_prefix=route.prefix,
            endpoint=route.endpoint,
            sent_at=_now(),
            trial_id=trial_id,
        )
        self.probes[p.token] = p
        ep = self.endpoints[route.endpoint]
        self.probe_io.send(f"PROBE {p.token}".encode(), self.dest_host, ep.port)
        return p

    def on_reply(self, data: bytes, addr) -> None:
        """回包回调（事件循环内同步执行）。

        关键：回包只按 token 认领探测并记录实收端，**不因探测已被提前作废
        而丢弃**——先查列表/先判作废后到的回包，原记录仍要显示实收端。
        """
        self._expire_if_due()  # 迟到回包：先让到期试改撤回
        parts = data.decode(errors="replace").split()
        if len(parts) != 3 or parts[0] != "ECHO" or parts[1] != "PROBE":
            self.stray_replies += 1
            return
        p = self.probes.get(parts[2])
        if p is None:
            self.stray_replies += 1
            return
        if p.replied_at is not None:
            # 同一探测的重复回包：不重复结算，计为 stray。
            self.stray_replies += 1
            return
        p.replied_at = _now()
        p.replied_from = self._port_to_name.get(addr[1], f"{addr[0]}:{addr[1]}")
        p.reply_event.set()  # 唤醒正在 wait 上限内等回包的 POST /probes
        self._settle_probe(p)

    # ---- 路由完整性（粘性：变过即作废，切回也不翻案） ----
    def _route_signature(self, p: Probe) -> tuple[str, str] | None:
        """该探测目标“当前”的最长前缀匹配签名 (前缀, 下一跳)；无路由为 None。"""
        route = self.match(ipaddress.ip_address(p.target))
        return None if route is None else (route.prefix, route.endpoint)

    def _invalidate_if_drifted(self, p: Probe) -> bool:
        """若发出时的匹配签名与当前不一致，或此前已记录漂移，标记粘性作废。

        返回该探测当前是否应视为作废。已作废（route_dirty）的探测即使路由
        切回原样也保持作废。
        """
        if p.route_dirty:
            return True
        if self._route_signature(p) == (p.matched_prefix, p.endpoint):
            return False
        p.route_dirty = True
        if p.status == "pending":
            p.status = "void"
            p.detail = (
                "route_changed: 探测发出后匹配前缀或下一跳发生变化，探测作废；"
                "回包到达后仍记录实收端"
            )
        return True

    def _notify_routes_changed(self) -> None:
        """有效表每次变动后调用：对尚未收到回包的探测做漂移评估。

        变动发生在两次请求之间（改路/试改叠加/撤回/确认落表/到期撤回），
        都经此钩子留下“变过”的粘性记录，覆盖“切走又切回”的窗口。
        """
        for p in self.probes.values():
            if p.replied_at is None:
                self._invalidate_if_drifted(p)

    def _settle_probe(self, p: Probe) -> None:
        # 收包时刻做最终裁决：粘性漂移标记 + 当前签名双重判定。
        drifted = self._invalidate_if_drifted(p)
        if drifted:
            p.status = "void"
            p.detail = (
                f"route_changed: 发包至收包期间匹配前缀/下一跳曾变化"
                f"（实收端 {p.replied_from}），探测作废，不能确认试改"
            )
            return
        p.status = "confirmed"
        p.detail = f"回包来自 {p.replied_from}，发包至收包期间路由始终未变"
        t = self.trial
        if (
            t is not None
            and t.status == "pending"
            and p.trial_id == t.id  # 只认本探测发出时所属的那次试改
            and p.matched_prefix == str(t.prefix)
            and p.endpoint == t.new_endpoint
        ):
            # 时限内、经本次试改路由发出且全程路由未变的探测回包 → 确认试改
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
            "route_dirty": p.route_dirty,
            "trial_id": p.trial_id,
        }

    def list_probes(self) -> list[Probe]:
        self._expire_if_due()
        # 兜底重评（正常改路均已由变更钩子即时标记）：路由已漂移的挂起探测
        # 粘性作废；已提前作废的探测等回包到达时仍会记录实收端。
        self._notify_routes_changed()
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
