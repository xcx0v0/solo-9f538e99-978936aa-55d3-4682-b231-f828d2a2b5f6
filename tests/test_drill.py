"""端到端演练测试：真实拉起 uvicorn 子进程，走真实 UDP 探测/回包。"""
from __future__ import annotations

import os
import subprocess
import sys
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
    probes = client.get("/probes").json()["probes"]
    assert probes[0]["token"] == probe["token"]
    assert probes[0]["status"] == "void"
    assert "route_changed" in probes[0]["detail"]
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
    probes = client.get("/probes").json()["probes"]
    assert probes[0]["token"] == probe["token"]
    assert probes[0]["status"] == "void"
    assert "route_changed" in probes[0]["detail"]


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
