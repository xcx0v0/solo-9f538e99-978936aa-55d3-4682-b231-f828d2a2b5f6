"""端到端演练测试：真实拉起 uvicorn 子进程，走真实 UDP 探测/回包。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18111
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="session")
def server():
    env = dict(os.environ)
    env.update({
        "ECHO_BIND_HOST": "127.0.0.1",
        "ECHO_A_PORT": "19101",
        "ECHO_B_PORT": "19102",
    })
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if httpx.get(f"{BASE}/routes", timeout=2).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"server did not start:\n{out}")
        yield BASE
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture()
def client(server):
    with httpx.Client(base_url=server, timeout=10) as c:
        assert c.post("/admin/reset").status_code == 200
        yield c


def committed_map(client) -> dict:
    return {r["prefix"]: r["endpoint"] for r in client.get("/routes").json()["committed"]}


def effective_map(client) -> dict:
    return {r["prefix"]: r["endpoint"] for r in client.get("/routes").json()["effective"]}


def wait_trial_finished(client, trial_id: str, timeout: float = 6.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in client.get("/trials/history").json():
            if t["id"] == trial_id:
                return t
        time.sleep(0.1)
    raise AssertionError(f"试改 {trial_id} 未在 {timeout}s 内结束")


def test_docs_available(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/probes" in spec["paths"]
    assert "/trials" in spec["paths"]


def test_longest_prefix_match(client):
    p = client.post("/probes", json={"target": "10.1.0.9"}).json()["probe"]
    assert p["matched_prefix"] == "10.1.0.0/16" and p["endpoint"] == "echo-a"
    p = client.post("/probes", json={"target": "10.9.9.9"}).json()["probe"]
    assert p["matched_prefix"] == "10.0.0.0/8"
    p = client.post("/probes", json={"target": "203.0.113.7"}).json()["probe"]
    assert p["matched_prefix"] == "0.0.0.0/0"


def test_trial_confirm_within_deadline(client):
    r = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b", "confirm_seconds": 15})
    assert r.status_code == 201, r.text
    trial = r.json()
    assert trial["status"] == "pending" and trial["old_endpoint"] == "echo-a"
    # 试改立即叠加到有效表，正式表未动
    assert effective_map(client)["10.1.0.0/16"] == "echo-b"
    assert committed_map(client)["10.1.0.0/16"] == "echo-a"
    # 探测经试改路由实发，回包在时限内到达 → 确认
    r = client.post("/probes", json={"target": "10.1.0.9"})
    assert r.status_code == 201, r.text
    body = r.json()
    probe, trial_after = body["probe"], body["trial"]
    assert probe["endpoint"] == "echo-b" and probe["matched_prefix"] == "10.1.0.0/16"
    assert probe["status"] == "confirmed" and probe["replied_from"] == "echo-b"
    assert trial_after["status"] == "confirmed"
    assert trial_after["reason"] == "probe_reply_via_trial_route"
    assert trial_after["confirmed_by"] == probe["token"]
    # 确认后写入正式表
    assert committed_map(client)["10.1.0.0/16"] == "echo-b"
    assert client.get("/trials/current").json() is None


def test_late_reply_after_deadline_void_and_rolled_back(client):
    client.post("/endpoints/echo-b/hold")
    trial = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 1}).json()
    r = client.post("/probes", json={"target": "10.1.0.9"}, params={"wait": 0.2})
    probe = r.json()["probe"]
    assert probe["status"] == "pending" and probe["endpoint"] == "echo-b"
    # 回包被暂扣，时限到 → 自动撤回
    done = wait_trial_finished(client, trial["id"])
    assert done["status"] == "rolled_back" and done["reason"] == "deadline_exceeded"
    assert committed_map(client)["10.1.0.0/16"] == "echo-a"
    # 放行迟到回包 → 作废，不确认任何试改
    released = client.post("/endpoints/echo-b/release").json()["released"]
    assert released == 1
    time.sleep(0.5)
    probes = client.get("/probes").json()
    assert probes["probes"][0]["token"] == probe["token"]
    assert probes["probes"][0]["status"] == "void"
    assert "route_changed" in probes["probes"][0]["detail"]
    # 作废后才到的回包仍要记录实收端（回包由 echo-b 暂扣后放行）
    assert probes["probes"][0]["replied_from"] == "echo-b"
    assert probes["stray_replies"] == 0
    assert committed_map(client)["10.1.0.0/16"] == "echo-a"
    assert client.get("/trials/current").json() is None


def test_expiry_rollback_keeps_committed_changes(client):
    r = client.post("/routes", json={"prefix": "192.168.0.0/16", "endpoint": "echo-a"})
    assert r.status_code == 200
    trial = client.post("/trials", json={
        "prefix": "10.2.0.0/16", "new_endpoint": "echo-a",
        "confirm_seconds": 1}).json()
    done = wait_trial_finished(client, trial["id"])
    assert done["status"] == "rolled_back" and done["reason"] == "deadline_exceeded"
    committed = committed_map(client)
    assert committed["10.2.0.0/16"] == "echo-b"      # 试改撤回
    assert committed["192.168.0.0/16"] == "echo-a"   # 已生效正式改动保留


def test_committed_changes_during_pending_trial(client):
    trial = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 15}).json()
    # 不相交的正式改动照常生效
    r = client.post("/routes", json={"prefix": "192.168.0.0/16", "endpoint": "echo-a"})
    assert r.status_code == 200
    assert committed_map(client)["192.168.0.0/16"] == "echo-a"
    # 相交的正式改动被暂缓（409），可稍后重提
    r = client.post("/routes", json={"prefix": "10.0.0.0/8", "endpoint": "echo-b"})
    assert r.status_code == 409 and "暂缓" in r.json()["detail"]
    r = client.post("/routes", json={"prefix": "10.1.0.0/16", "endpoint": "echo-b"})
    assert r.status_code == 409
    assert committed_map(client)["10.0.0.0/8"] == "echo-a"
    # 经非试改路由的探测：探测本身确认，但不确认试改
    body = client.post("/probes", json={"target": "192.168.0.9"}).json()
    assert body["probe"]["status"] == "confirmed"
    assert body["probe"]["endpoint"] == "echo-a"
    assert client.get("/trials/current").json()["status"] == "pending"
    # 经试改路由的探测 → 确认试改
    body = client.post("/probes", json={"target": "10.1.0.9"}).json()
    assert body["trial"]["status"] == "confirmed"
    assert body["trial"]["confirmed_by"] == body["probe"]["token"]
    committed = committed_map(client)
    assert committed["10.1.0.0/16"] == "echo-b"
    assert committed["192.168.0.0/16"] == "echo-a"
    # 试改结束后，之前暂缓的改动可重提并生效
    r = client.post("/routes", json={"prefix": "10.0.0.0/8", "endpoint": "echo-b"})
    assert r.status_code == 200
    assert committed_map(client)["10.0.0.0/8"] == "echo-b"


def test_route_change_voids_pending_probe(client):
    client.post("/endpoints/echo-b/hold")
    probe = client.post(
        "/probes", json={"target": "10.2.0.9"}, params={"wait": 0.2}).json()["probe"]
    assert probe["status"] == "pending" and probe["endpoint"] == "echo-b"
    # 探测发出后目标改走别的路由
    r = client.post("/routes", json={"prefix": "10.2.0.0/16", "endpoint": "echo-a"})
    assert r.status_code == 200
    # 旧回包到达 → 作废
    client.post("/endpoints/echo-b/release")
    time.sleep(0.5)
    listed = client.get("/probes").json()
    probes = listed["probes"]
    assert probes[0]["token"] == probe["token"]
    assert probes[0]["status"] == "void"
    assert "route_changed" in probes[0]["detail"]
    # 路由已切到 echo-a，但迟到回包物理上来自 echo-b，实收端不得丢
    assert probes[0]["replied_from"] == "echo-b"
    assert listed["stray_replies"] == 0


def test_trial_validation(client):
    # 每次只能试改一个前缀
    r = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b", "confirm_seconds": 10})
    assert r.status_code == 201
    r = client.post("/trials", json={
        "prefix": "10.2.0.0/16", "new_endpoint": "echo-a", "confirm_seconds": 10})
    assert r.status_code == 409
    # 手动撤回
    done = client.delete("/trials/current").json()
    assert done["status"] == "rolled_back" and done["reason"] == "manual_withdraw"
    assert effective_map(client)["10.1.0.0/16"] == "echo-a"
    # 只能试改已有前缀
    r = client.post("/trials", json={
        "prefix": "172.16.0.0/12", "new_endpoint": "echo-b", "confirm_seconds": 10})
    assert r.status_code == 404
    # 新下一跳与现网一致 → 拒绝
    r = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-a", "confirm_seconds": 10})
    assert r.status_code == 400
    # 非法前缀 / 非法目标
    r = client.post("/trials", json={
        "prefix": "10.1.0.0/33", "new_endpoint": "echo-b", "confirm_seconds": 10})
    assert r.status_code == 400
    r = client.post("/probes", json={"target": "not-an-ip"})
    assert r.status_code == 400


# ---- 作废与收包记录修复的回归场景（2026-12-04） ----

def _post_probe_in_thread(base: str, payload: dict, wait: float, box: dict) -> None:
    """后台线程发 POST /probes，记录原请求的发出/返回时刻与响应。"""
    box["mono_start"] = time.monotonic()
    box["wall_start"] = time.time()
    done = threading.Event()
    box["done"] = done
    try:
        with httpx.Client(base_url=base, timeout=15) as c:
            r = c.post("/probes", json=payload, params={"wait": wait})
        box["status_code"] = r.status_code
        box["body"] = r.json()
    except Exception as exc:  # noqa: BLE001 - 测试需要把异常带回主线程
        box["error"] = repr(exc)
    finally:
        box["mono_end"] = time.monotonic()
        box["wall_end"] = time.time()
        done.set()


def _find_probe(client, token: str) -> dict:
    return next(p for p in client.get("/probes").json()["probes"] if p["token"] == token)


def test_list_before_release_still_records_replied_from(client):
    """场景一（原缺陷 1）：改路 → 先查列表（已标记 void）→ 再放行暂扣回包，
    原探测记录必须仍显示实收端，回包不得计入 stray。"""
    client.post("/endpoints/echo-b/hold")
    r = client.post("/probes", json={"target": "10.2.0.9"}, params={"wait": 0.2})
    probe = r.json()["probe"]
    token = probe["token"]
    assert probe["status"] == "pending" and probe["replied_from"] is None

    assert client.post("/routes", json={
        "prefix": "10.2.0.0/16", "endpoint": "echo-a"}).status_code == 200

    listed = client.get("/probes").json()
    rec = next(p for p in listed["probes"] if p["token"] == token)
    assert rec["status"] == "void" and rec["route_dirty"] is True
    assert rec["replied_from"] is None  # 回包尚在暂扣，此刻确实未收

    assert client.post("/endpoints/echo-b/release").json()["released"] == 1
    time.sleep(0.6)

    listed = client.get("/probes").json()
    rec = next(p for p in listed["probes"] if p["token"] == token)
    assert rec["status"] == "void"
    assert rec["route_dirty"] is True
    assert "route_changed" in rec["detail"]
    assert rec["replied_from"] == "echo-b"  # 实收端不丢
    assert rec["replied_at"] is not None
    assert listed["stray_replies"] == 0    # 回包被正常认领，未当 stray
    assert committed_map(client)["10.2.0.0/16"] == "echo-a"


def test_route_flap_away_and_back_keeps_probe_void(client):
    """场景二（原缺陷 2）：不查列表，路由切走又切回后才放行，
    旧探测因“期间变过”必须粘性作废，不能判 confirmed。"""
    client.post("/endpoints/echo-b/hold")
    r = client.post("/probes", json={"target": "10.2.0.9"}, params={"wait": 0.2})
    token = r.json()["probe"]["token"]
    assert r.json()["probe"]["endpoint"] == "echo-b"

    assert client.post("/routes", json={
        "prefix": "10.2.0.0/16", "endpoint": "echo-a"}).status_code == 200
    # 切回原样：当前签名与发出时一致，但漂移已粘性记录
    assert client.post("/routes", json={
        "prefix": "10.2.0.0/16", "endpoint": "echo-b"}).status_code == 200

    client.post("/endpoints/echo-b/release")
    time.sleep(0.6)

    rec = _find_probe(client, token)
    assert rec["status"] == "void"
    assert rec["route_dirty"] is True
    assert "route_changed" in rec["detail"]
    assert rec["replied_from"] == "echo-b"


def test_withdraw_and_reopen_identical_trial_old_probe_never_confirms(client):
    """场景三（原缺陷 3）：经试改路由发出的探测被暂扣；撤回试改后原样重开，
    旧探测放行回包只能作废，不得确认新试改（实例 id 隔离 + 路由粘性作废）。"""
    client.post("/endpoints/echo-b/hold")
    t1 = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 60}).json()
    r = client.post("/probes", json={"target": "10.1.0.9"}, params={"wait": 0.2})
    probe = r.json()["probe"]
    token = probe["token"]
    assert probe["trial_id"] == t1["id"]
    assert probe["endpoint"] == "echo-b"

    withdrawn = client.delete("/trials/current").json()
    assert withdrawn["id"] == t1["id"]
    assert withdrawn["status"] == "rolled_back"
    assert withdrawn["reason"] == "manual_withdraw"
    assert effective_map(client)["10.1.0.0/16"] == "echo-a"

    t2 = client.post("/trials", json={
        "prefix": "10.1.0.0/16", "new_endpoint": "echo-b",
        "confirm_seconds": 60}).json()
    assert t2["id"] != t1["id"]
    assert effective_map(client)["10.1.0.0/16"] == "echo-b"

    assert client.post("/endpoints/echo-b/release").json()["released"] == 1
    time.sleep(0.6)

    rec = _find_probe(client, token)
    assert rec["status"] == "void"
    assert rec["route_dirty"] is True
    assert rec["replied_from"] == "echo-b"
    assert rec["trial_id"] == t1["id"]  # 仍绑定旧试改实例

    # 新试改必须仍在途、未被旧探测确认
    current = client.get("/trials/current").json()
    assert current is not None
    assert current["id"] == t2["id"]
    assert current["status"] == "pending"
    assert current["confirmed_by"] is None
    # 旧试改留在历史里且为手动撤回；没有任何试改被该旧 token 确认
    history = client.get("/trials/history").json()
    t1_view = next(t for t in history if t["id"] == t1["id"])
    assert t1_view["status"] == "rolled_back"
    assert t1_view["reason"] == "manual_withdraw"
    assert all(t["confirmed_by"] != token for t in history)


def test_waiting_post_returns_void_and_receiver_after_list_then_release(client):
    """场景四（等待中改路 + 查表后放行）：长等待的 POST /probes 不提前返回，
    放行回包后在原 wait 上限内返回，响应同时带实收端与 void 状态；
    并记录原请求的发出/返回时刻。"""
    client.post("/endpoints/echo-b/hold")
    box: dict = {}
    worker = threading.Thread(
        target=_post_probe_in_thread,
        args=(BASE, {"target": "10.2.0.9"}, 5.0, box),
        daemon=True,
    )
    worker.start()

    # 等探测真正发出并出现在列表中
    token = None
    deadline = time.time() + 5
    while time.time() < deadline:
        probes = client.get("/probes").json()["probes"]
        if probes:
            token = probes[0]["token"]
            break
        time.sleep(0.05)
    assert token is not None

    time.sleep(0.25)  # 让原 HTTP 请求稳定进入等待
    assert client.post("/routes", json={
        "prefix": "10.2.0.0/16", "endpoint": "echo-a"}).status_code == 200
    listed = client.get("/probes").json()  # 先查表
    rec = next(p for p in listed["probes"] if p["token"] == token)
    assert rec["status"] == "void" and rec["replied_from"] is None

    # 放行前，原请求必须仍在等待（未提前返回）
    time.sleep(0.4)
    assert not box["done"].is_set(), "原 POST /probes 在放行回包前不应返回"

    release_mono = time.monotonic()
    assert client.post("/endpoints/echo-b/release").json()["released"] == 1

    worker.join(10)
    assert not worker.is_alive(), "原 POST /probes 未在超时内返回"
    assert "error" not in box, box.get("error")
    assert box["status_code"] == 201, box.get("body")
    body_probe = box["body"]["probe"]
    assert body_probe["token"] == token
    assert body_probe["status"] == "void"
    assert body_probe["route_dirty"] is True
    assert body_probe["replied_from"] == "echo-b"  # 实收端与作废状态一并返回

    elapsed_total = box["mono_end"] - box["mono_start"]
    after_release = box["mono_end"] - release_mono
    assert 0.0 <= after_release < 2.0       # 放行后很快随回包返回
    assert elapsed_total < 5.0 + 2.0        # 未超出原 wait(5s) 上限太多
    print(
        f"\n[timing] 原 POST /probes: 发出 wall={time.strftime('%H:%M:%S', time.gmtime(box['wall_start']))}"
        f".{int(box['wall_start'] % 1 * 1000):03d}Z "
        f"返回 wall={time.strftime('%H:%M:%S', time.gmtime(box['wall_end']))}"
        f".{int(box['wall_end'] % 1 * 1000):03d}Z "
        f"总耗时={elapsed_total:.3f}s；放行后 {after_release:.3f}s 返回"
    )
