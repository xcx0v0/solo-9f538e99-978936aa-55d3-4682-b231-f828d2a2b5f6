#!/usr/bin/env python3
"""交付前自测脚本：核对“探测作废与收包记录”修复。

覆盖任务要求的四个顺序场景（均走真实 HTTP + 真实 UDP）：
  S1 网管改路后先查探测列表，再放行暂扣回包 —— 实收端不得丢；
  S2 路由切走又切回，旧探测仍须粘性作废；
  S3 试改撤回后原样重开，旧探测不得确认新试改；
  S4 发探测的 HTTP 请求仍在等待时改路、查表，再放行 —— 记录原请求何时返回，
     响应同时携带实收端与 void 状态。

用法：
  # 自动用与 Docker Compose 相同的启动命令拉起本地 uvicorn（端口可经环境变量改）
  .venv/bin/python scripts/verify_fix.py
  # 或对 `docker compose up` 已暴露的服务运行：
  BASE_URL=http://127.0.0.1:8000 .venv/bin/python scripts/verify_fix.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_URL = os.environ.get("BASE_URL", f"http://127.0.0.1:{os.environ.get('VERIFY_PORT', '18300')}")
SPAWN = "BASE_URL" not in os.environ

_p0 = time.monotonic()
_failures: list[str] = []
_checks = 0


def ts() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}" + "Z"


def log(msg: str) -> None:
    print(f"[{ts()} +{time.monotonic() - _p0:6.3f}s] {msg}", flush=True)


def check(name: str, cond: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    if cond:
        log(f"  PASS  {name}")
    else:
        _failures.append(f"{name}: {detail}")
        log(f"  FAIL  {name}  {detail}")


def wait_up(client: httpx.Client) -> None:
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            if client.get("/routes", timeout=2).status_code == 200:
                return
        except httpx.TransportError:
            time.sleep(0.2)
    raise RuntimeError("server did not become ready")


def find_probe(client: httpx.Client, token: str) -> dict:
    for p in client.get("/probes").json()["probes"]:
        if p["token"] == token:
            return p
    raise KeyError(token)


def post_probe_async(base: str, payload: dict, wait: float, box: dict) -> None:
    box["mono_start"] = time.monotonic()
    box["wall_start"] = datetime.now(timezone.utc)
    done = threading.Event()
    box["done"] = done
    try:
        with httpx.Client(base_url=base, timeout=20) as c:
            r = c.post("/probes", json=payload, params={"wait": wait})
        box["status_code"] = r.status_code
        box["body"] = r.json()
    except Exception as exc:  # noqa: BLE001
        box["error"] = repr(exc)
    finally:
        box["mono_end"] = time.monotonic()
        box["wall_end"] = datetime.now(timezone.utc)
        done.set()


def scenario_s1(client: httpx.Client) -> None:
    log("S1 改路 → 查列表 → 放行暂扣回包（原缺陷：列表丢实收端）")
    client.post("/admin/reset")
    client.post("/endpoints/echo-b/hold")
    r = client.post("/probes", json={"target": "10.2.0.9"}, params={"wait": 0.2})
    token = r.json()["probe"]["token"]
    log(f"  探测已发 token={token[:12]} endpoint=echo-b status=pending")

    r = client.post("/routes", json={"prefix": "10.2.0.0/16", "endpoint": "echo-a"})
    check("改路 10.2/16 → echo-a 返回 200", r.status_code == 200, r.text)
    log("  已改路：10.2.0.0/16 -> echo-a")

    listed = client.get("/probes").json()
    rec = next(p for p in listed["probes"] if p["token"] == token)
    log(f"  查表（放行前）：status={rec['status']} route_dirty={rec['route_dirty']} "
        f"replied_from={rec['replied_from']}")
    check("查表时探测已标记 void", rec["status"] == "void", str(rec))
    check("查表时回包未到、实收端为空", rec["replied_from"] is None, str(rec))

    n = client.post("/endpoints/echo-b/release").json()["released"]
    log(f"  放行暂扣回包 released={n}")
    time.sleep(0.6)

    listed = client.get("/probes").json()
    rec = next(p for p in listed["probes"] if p["token"] == token)
    log(f"  放行后查表：status={rec['status']} replied_from={rec['replied_from']} "
        f"replied_at={rec['replied_at']} stray={listed['stray_replies']}")
    check("作废状态保持 void", rec["status"] == "void", str(rec))
    check("记录仍显示实收端 echo-b", rec["replied_from"] == "echo-b", str(rec))
    check("回包未被计为 stray", listed["stray_replies"] == 0, str(listed["stray_replies"]))
    check("正式表已为 echo-a",
          {r["prefix"]: r["endpoint"] for r in client.get("/routes").json()["committed"]}
          ["10.2.0.0/16"] == "echo-a")


def scenario_s2(client: httpx.Client) -> None:
    log("S2 路由切走又切回后放行（原缺陷：旧探测被判有效）")
    client.post("/admin/reset")
    client.post("/endpoints/echo-b/hold")
    token = client.post("/probes", json={"target": "10.2.0.9"},
                        params={"wait": 0.2}).json()["probe"]["token"]
    log(f"  探测已发 token={token[:12]} 签名=10.2.0.0/16+echo-b")

    r1 = client.post("/routes", json={"prefix": "10.2.0.0/16", "endpoint": "echo-a"})
    r2 = client.post("/routes", json={"prefix": "10.2.0.0/16", "endpoint": "echo-b"})
    check("切走/切回两次改路均 200", r1.status_code == 200 and r2.status_code == 200,
          f"{r1.status_code}/{r2.status_code}")
    log("  路由已切到 echo-a，又切回 echo-b（当前签名与发出时相同）")

    client.post("/endpoints/echo-b/release")
    time.sleep(0.6)
    rec = find_probe(client, token)
    log(f"  回包后记录：status={rec['status']} route_dirty={rec['route_dirty']} "
        f"replied_from={rec['replied_from']}")
    check("切回后旧探测仍为 void（粘性作废）", rec["status"] == "void", str(rec))
    check("route_dirty=True", rec["route_dirty"] is True, str(rec))
    check("detail 含 route_changed", "route_changed" in rec["detail"], rec["detail"])
    check("实收端 echo-b 已记录", rec["replied_from"] == "echo-b", str(rec))


def scenario_s3(client: httpx.Client) -> None:
    log("S3 撤回试改后原样重开（原缺陷：旧探测确认新试改）")
    client.post("/admin/reset")
    client.post("/endpoints/echo-b/hold")
    t1 = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 60}).json()
    probe = client.post("/probes", json={"target": "10.1.0.9"},
                       params={"wait": 0.2}).json()["probe"]
    token = probe["token"]
    log(f"  试改 T1={t1['id'][:8]}；探测 token={token[:12]} trial_id={probe['trial_id'][:8]}")
    check("探测绑定 T1 实例", probe["trial_id"] == t1["id"], str(probe.get("trial_id")))

    wd = client.delete("/trials/current").json()
    check("T1 手动撤回 rolled_back/manual_withdraw",
          wd["status"] == "rolled_back" and wd["reason"] == "manual_withdraw", str(wd))
    log(f"  T1 已撤回：{wd['status']}/{wd['reason']}，有效表 10.1/16 回到 echo-a")

    t2 = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 60}).json()
    check("原样重开得到新实例 id", t2["id"] != t1["id"], f"{t1['id']} vs {t2['id']}")
    log(f"  原样重开 T2={t2['id'][:8]}（与 T1 不同）")

    n = client.post("/endpoints/echo-b/release").json()["released"]
    check("放行 1 个暂扣回包", n == 1, str(n))
    time.sleep(0.6)

    rec = find_probe(client, token)
    log(f"  旧探测记录：status={rec['status']} route_dirty={rec['route_dirty']} "
        f"replied_from={rec['replied_from']} trial_id={rec['trial_id'][:8]}")
    check("旧探测作废", rec["status"] == "void", str(rec))
    check("旧探测实收端 echo-b", rec["replied_from"] == "echo-b", str(rec))
    check("旧探测仍绑定 T1", rec["trial_id"] == t1["id"], str(rec["trial_id"]))

    cur = client.get("/trials/current").json()
    log(f"  当前试改：{None if cur is None else (cur['id'][:8], cur['status'], cur['confirmed_by'])}")
    check("T2 仍在途 pending", cur is not None and cur["id"] == t2["id"]
          and cur["status"] == "pending", str(cur))
    check("T2 未被旧探测确认", cur is not None and cur["confirmed_by"] is None, str(cur))

    history = client.get("/trials/history").json()
    t1v = next((t for t in history if t["id"] == t1["id"]), None)
    check("T1 在历史中为 rolled_back", t1v is not None and t1v["status"] == "rolled_back",
          str([(t["id"][:8], t["status"]) for t in history]))
    check("没有任何试改被旧 token 确认",
          all(t["confirmed_by"] != token for t in history),
          str([(t["id"][:8], t["confirmed_by"]) for t in history]))


def scenario_s4(client: httpx.Client) -> None:
    log("S4 等待中改路 → 查表 → 放行；记录原 POST /probes 何时返回")
    client.post("/admin/reset")
    client.post("/endpoints/echo-b/hold")

    box: dict = {}
    worker = threading.Thread(
        target=post_probe_async, args=(BASE_URL, {"target": "10.2.0.9"}, 5.0, box),
        daemon=True)
    worker.start()
    log(f"  原 POST /probes 已在后台发出（wait=5s），发出时刻 {box['wall_start'].strftime('%H:%M:%S.')}"
        f"{box['wall_start'].microsecond // 1000:03d}Z")

    token = None
    deadline = time.time() + 5
    while time.time() < deadline:
        ps = client.get("/probes").json()["probes"]
        if ps:
            token = ps[0]["token"]
            break
        time.sleep(0.05)
    check("等待请求的探测已登记", token is not None)
    time.sleep(0.25)

    r = client.post("/routes", json={"prefix": "10.2.0.0/16", "endpoint": "echo-a"})
    check("等待期间改路 200", r.status_code == 200, r.text)
    log("  等待中已改路 10.2/16 -> echo-a")

    listed = client.get("/probes").json()
    rec = next(p for p in listed["probes"] if p["token"] == token)
    log(f"  查表：status={rec['status']} replied_from={rec['replied_from']}（随后才放行）")
    check("查表时已 void 且暂无实收端",
          rec["status"] == "void" and rec["replied_from"] is None, str(rec))

    time.sleep(0.4)
    check("放行前原请求仍在等待（未提前返回）", not box["done"].is_set(), "request returned early")

    release_mono = time.monotonic()
    release_wall = datetime.now(timezone.utc)
    n = client.post("/endpoints/echo-b/release").json()["released"]
    log(f"  放行时刻 {release_wall.strftime('%H:%M:%S.')}{release_wall.microsecond // 1000:03d}Z "
        f"released={n}")
    check("放行 1 个回包", n == 1, str(n))

    worker.join(10)
    check("原请求已返回（线程结束）", not worker.is_alive())
    if "error" in box:
        check("后台请求无异常", False, box["error"])
        return

    total = box["mono_end"] - box["mono_start"]
    after_release = box["mono_end"] - release_mono
    log("  ── 原请求返回时刻 ─────────────────────────────")
    log(f"  发出: {box['wall_start'].strftime('%Y-%m-%dT%H:%M:%S.')}"
        f"{box['wall_start'].microsecond // 1000:03d}Z")
    log(f"  放行: {release_wall.strftime('%Y-%m-%dT%H:%M:%S.')}"
        f"{release_wall.microsecond // 1000:03d}Z")
    log(f"  返回: {box['wall_end'].strftime('%Y-%m-%dT%H:%M:%S.')}"
        f"{box['wall_end'].microsecond // 1000:03d}Z")
    log(f"  原 POST /probes 总耗时={total:.3f}s；放行后 {after_release:.3f}s 返回"
        f"（wait 上限 5.0s）")

    check("原请求 HTTP 201", box.get("status_code") == 201, str(box.get("status_code")))
    p = box["body"]["probe"]
    check("返回的是同一探测 token", p["token"] == token, f"{p['token']} vs {token}")
    check("返回体携带 void 状态", p["status"] == "void" and p["route_dirty"] is True, str(p))
    check("返回体一并携带实收端 echo-b", p["replied_from"] == "echo-b", str(p))
    check("原请求在放行后才返回", after_release >= 0, f"{after_release:.3f}s")
    check("原请求在 wait 上限附近内返回（< 6s）", total < 6.0, f"{total:.3f}s")
    check("放行后 2s 内随回包返回", after_release < 2.0, f"{after_release:.3f}s")


def start_server() -> subprocess.Popen | None:
    if not SPAWN:
        return None
    port = os.environ.get("VERIFY_PORT", "18300")
    env = dict(os.environ)
    env.update({
        "ECHO_BIND_HOST": "127.0.0.1",
        "ECHO_DEST_HOST": "127.0.0.1",
        "ECHO_A_PORT": os.environ.get("VERIFY_ECHO_A_PORT", "19301"),
        "ECHO_B_PORT": os.environ.get("VERIFY_ECHO_B_PORT", "19302"),
    })
    log(f"未设置 BASE_URL，自动拉起本地 uvicorn（与容器 CMD 一致）：{BASE_URL}")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", port],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc


def main() -> int:
    proc = start_server()
    try:
        with httpx.Client(base_url=BASE_URL, timeout=10) as client:
            wait_up(client)
            log(f"服务就绪：{BASE_URL}（/docs 可演示）")
            for scen in (scenario_s1, scenario_s2, scenario_s3, scenario_s4):
                try:
                    scen(client)
                except Exception as exc:  # noqa: BLE001
                    _failures.append(f"{scen.__name__} 异常: {exc!r}")
                    log(f"  ERROR in {scen.__name__}: {exc!r}")
        log("=" * 64)
        log(f"核对完成：{_checks} 项检查，{_checks - len(_failures)} 通过，{len(_failures)} 失败")
        if _failures:
            for f in _failures:
                log(f"  FAILED: {f}")
            return 1
        log("全部场景通过 ✓")
        return 0
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
