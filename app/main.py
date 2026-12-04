"""单网关改路由演练台 — FastAPI 入口。/docs 可直接填参演练。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, RedirectResponse

from .manager import DrillError, DrillManager
from .models import EndpointName, ProbeRequest, RouteChange, TrialStart

manager = DrillManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.start()
    yield
    await manager.stop()


app = FastAPI(
    title="单网关改路由演练台",
    version="1.0.0",
    description=(
        "内置 IPv4 路由表与两个可暂扣/放行回包的本地 UDP 回显端（echo-a/echo-b）。"
        "每次只能试改一个已有前缀并设确认时限；探测按最长前缀匹配实发 UDP，"
        "时限内凭经试改路由发出的探测回包确认，到期未确认自动撤回。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(DrillError)
async def drill_error_handler(_, exc: DrillError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/", include_in_schema=False)
async def index():
    return RedirectResponse("/docs")


# ---- 路由表 ----
@app.get("/routes", tags=["routes"], summary="查看正式表、有效表（含在途试改）与试改状态")
async def get_routes():
    manager.refresh()
    return {
        "committed": [r.__dict__ for r in manager.committed.routes()],
        "effective": [r.__dict__ for r in manager.effective_table().routes()],
        "trial": manager.current_trial_view(),
    }


@app.post("/routes", tags=["routes"], summary="正式改动一个前缀（与在途试改相交则暂缓）")
async def change_route(body: RouteChange):
    change = manager.commit_route(body.prefix, body.endpoint)
    return {"committed": change, "trial": manager.current_trial_view()}


# ---- 试改 ----
@app.post("/trials", status_code=201, tags=["trials"],
          summary="发起试改（每次一个已有前缀，设确认时限）")
async def start_trial(body: TrialStart):
    t = manager.start_trial(body.prefix, body.new_endpoint, body.confirm_seconds)
    return manager.trial_view(t)


@app.get("/trials/current", tags=["trials"], summary="查看在途试改（无则返回 null）")
async def current_trial():
    return manager.current_trial_view()


@app.get("/trials/history", tags=["trials"], summary="最近结束的试改")
async def trial_history():
    manager.refresh()
    return [manager.trial_view(t) for t in reversed(manager.trial_history)]


@app.delete("/trials/current", tags=["trials"], summary="手动撤回在途试改")
async def withdraw_trial():
    return manager.trial_view(manager.withdraw_trial())


# ---- 探测 ----
@app.post("/probes", status_code=201, tags=["probes"],
          summary="按最长前缀匹配实发 UDP 探测，返回实收端与作废/试改状态",
          description=(
              "按最长前缀匹配实发 UDP，默认在 `wait` 秒内等待回包。等待期间若"
              "匹配前缀或下一跳曾发生变化，探测会被粘性作废（路由切走又切回也"
              "仍然作废）；作废后到达的回包照样记录 `replied_from`。本请求会在"
              "原 `wait` 上限内继续等回包：回包一到就把实收端与 `void` 状态一并"
              "返回；上限到期仍无回包则返回当前记录（可能已被改路标记作废）。"
          ))
async def send_probe(
    body: ProbeRequest,
    wait: float = Query(1.0, ge=0.0, le=5.0,
                        description="等待回包的秒数（本地回显通常立即返回；最大 5s）"),
):
    p = manager.send_probe(body.target)
    if wait > 0:
        # 等回包事件而非仅等 status 翻页：路由提前作废不会让请求丢下回包记录；
        # 放行暂扣回包后，本请求随回包结算一并返回 replied_from + void。
        try:
            await asyncio.wait_for(p.reply_event.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
    manager.refresh()
    return {"probe": manager.probe_view(p), "trial": manager.last_trial_view()}


@app.get("/probes", tags=["probes"],
         summary="探测记录（路由曾变的探测标记作废；作废探测的回包仍显示实收端）")
async def list_probes():
    return {
        "probes": [manager.probe_view(p) for p in manager.list_probes()],
        "stray_replies": manager.stray_replies,
    }


# ---- 回显端 ----
@app.get("/endpoints", tags=["endpoints"], summary="回显端状态（暂扣/计数）")
async def list_endpoints():
    manager.refresh()
    return {"endpoints": [ep.stats() for ep in manager.endpoints.values()]}


@app.post("/endpoints/{name}/hold", tags=["endpoints"], summary="暂扣该端回包")
async def hold_endpoint(name: EndpointName):
    ep = manager.endpoints[name]
    ep.set_hold(True)
    return ep.stats()


@app.post("/endpoints/{name}/release", tags=["endpoints"], summary="放行暂扣的回包")
async def release_endpoint(name: EndpointName):
    ep = manager.endpoints[name]
    released = ep.release()
    ep.set_hold(False)
    return {"released": released, "endpoint": ep.stats()}


# ---- 演练台 ----
@app.post("/admin/reset", tags=["admin"], summary="复位：恢复内置路由表、清空试改与探测")
async def reset():
    manager.reset()
    return {"ok": True, "committed": [r.__dict__ for r in manager.committed.routes()]}
