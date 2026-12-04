# 单网关改路由演练台（gateway-drill）

网管试换管理网段下一跳的演练平台：FastAPI 模拟单网关，内置 IPv4 路由表和两个
本地 UDP 回显端（`echo-a` / `echo-b`，各代表一个候选下一跳）。试改先生效到有效
路由表，再用真实 UDP 探测的回包在时限内确认；确认不了就自动撤回。

## 快速开始

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000/docs （Swagger UI，可直接填参演练）
```

本地无 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000   # 与容器 CMD 一致
```

内置路由表（正式表，可用 `POST /routes` 改）：

| 前缀 | 下一跳 |
|---|---|
| 0.0.0.0/0 | echo-a |
| 10.0.0.0/8 | echo-a |
| 10.1.0.0/16 | echo-a |
| 10.2.0.0/16 | echo-b |
| 192.168.0.0/16 | echo-b |

## 演练流程（/docs 或 curl）

```bash
# 1) 发起试改：每次只能一个、必须是已有前缀、必须设确认时限
curl -X POST :8000/trials -H 'Content-Type: application/json' \
  -d '{"prefix":"10.1.0.0/16","new_endpoint":"echo-b","confirm_seconds":30}'

# 2) 探测：按最长前缀匹配选端，实发 UDP，默认等回包 1s，
#    返回实发端/实收端(replied_from)和试改状态
curl -X POST :8000/probes -H 'Content-Type: application/json' -d '{"target":"10.1.0.9"}'

# 3a) 回包被暂扣模拟迟到：先 hold 再 release
curl -X POST :8000/endpoints/echo-b/hold
curl -X POST :8000/endpoints/echo-b/release

# 3b) 等待确认期间改其他前缀：不相交的照常生效，相交的 409 暂缓、可稍后重提
curl -X POST :8000/routes -H 'Content-Type: application/json' \
  -d '{"prefix":"192.168.0.0/16","endpoint":"echo-a"}'

# 4) 查看与收尾
curl :8000/routes            # 正式表 / 有效表（含在途试改）/ 试改状态
curl :8000/probes            # 探测记录（含作废原因）
curl :8000/trials/history    # 已结束试改
curl -X DELETE :8000/trials/current   # 手动撤回在途试改
curl -X POST :8000/admin/reset        # 复位演练台
```

## 已实现的规则

- **试改**：每次仅一个在途试改（并发第二个返回 409）；只能试改正式表已有前缀
  （404）；新下一跳须与现网不同（400）；确认时限 1–600s。试改立即叠加到有效表。
- **确认**：时限内，凭“经本次试改路由发出的探测”（匹配前缀＝试改前缀、实发端＝
  新下一跳、**且探测绑定的试改实例 id 就是当前在途试改**、且全程路由未变）的回包
  确认，确认后写入正式表。经其他路由的探测只确认探测本身；撤回后原样重开是新
  实例，旧探测不能确认新试改。
- **作废（粘性，“变过即作废”）**：探测发出到收到回包之间，只要最长前缀匹配的
  **前缀或下一跳曾经变化**（`POST /routes`、试改叠加/撤回/确认落表、到期撤回
  都会触发评估），即置 `route_dirty=true`、状态 `void / route_changed`；即使路由
  随后切回与发出时相同的签名也不翻案。`GET /probes` 读取时另有一次兜底重评。
- **收包记录不丢**：回包只按 token 认领，**不因探测已被提前作废而丢弃**；作废后
  （包括先查过列表）到达的回包照样写入 `replied_at` / `replied_from`（按回包源
  端口识别实收端），记录保持 `void` 并注明实收端，且不计入 `stray_replies`。
- **等待中的探测请求**：`POST /probes?wait=` 在原等待上限（≤5s）内等回包事件；
  回包到达即返回 `probe.status`（`confirmed`/`void`）与 `replied_from`。路由提前
  作废不会让请求丢下回包；上限到期仍无回包则返回当前记录（可能已被标记 void）。
  探测视图新增 `route_dirty`、`trial_id` 字段。
- **到期撤回**：后台定时器＋每次交互惰性检查，到期未确认自动撤回（
  `rolled_back / deadline_exceeded`），已生效的正式改动全部保留。
- **等待期间的正式改动**：与在途试改前缀相交的 409 暂缓（可稍后重提），不相交
  的照常立即生效。
- **回显端**：`hold` 暂扣回包、`release` 放行；按回包源端口识别实收端
  （`replied_from`）；计数器（received/replied/held）可查。
- **交付前自测脚本**：`scripts/verify_fix.py` 以真实 HTTP+UDP 跑四个关键顺序
  （查后放行、切走又切回、撤回重开、等待中改路查表后放行并记录原请求返回时刻），
  36 项断言；可自启服务或对 `BASE_URL`（Compose 的 :8000）运行。

## 修复记录：探测作废与收包记录（2026-12-04）

### 修复前复现的三个缺陷

1. **先查列表再放行，实收端丢失**：`hold` 暂扣 echo-b 回包 → 发探测 →
   `POST /routes` 改路 → `GET /probes` 把挂起探测惰性置 `void` → 再 `release`；
   回包回调因 `p.status != "pending"` 把回包计入 `stray_replies` 丢弃，
   `replied_from` 永远为 `null`（复现脚本实测：`after release+list: void
   replied_from=None stray=1`）。
2. **切走又切回，旧探测被判有效**：旧裁决只看“收包瞬间的当前匹配”。
   `10.2.0.0/16: echo-b → echo-a → echo-b` 后当前签名与发出时一致，旧回包
   到达即判 `confirmed / 路由未变`。
3. **撤回后原样重开，旧探测确认新试改**：探测不绑定试改实例；撤回 T1 后原样
   重开 T2（同前缀、同新下一跳），旧探测回包按“当前在途试改”匹配，竟把 T2
   确认（实测 history 中 T2=`confirmed/probe_reply_via_trial_route`，
   `confirmed_by` 为旧探测 token，T1=`rolled_back/manual_withdraw`）。

### 修复内容（`app/manager.py`、`app/main.py`）

- **粘性路由完整性**：`Probe` 新增 `route_dirty`。`DrillManager` 在每次有效表
  变动后调用 `_notify_routes_changed()`——覆盖 `POST /routes` 落表、`start_trial`
  叠加、`_finish_trial`（确认落表 / 手动撤回 / 到期撤回 / 复位）；对尚未收到
  回包的探测比对“发出时签名 `(matched_prefix, endpoint)`”与当前最长前缀匹配，
  一旦漂移即置 `route_dirty=True` 并标记 `void`，**之后即使切回原样也不翻案**。
  收包时 `_settle_probe` 再以“粘性标记＋当前签名”双重裁决。
- **作废不丢收包记录**：`on_reply` 只按 token 认领（不再要求 `status=="pending"`），
  首次回包一律写 `replied_at` / `replied_from` 并 `set` 每探测的 `reply_event`；
  已作废探测的回包正常结算为 `void`（detail 注明实收端），不再计入
  `stray_replies`；只有未知 token 或重复回包才计 stray。
- **试改实例代际隔离**：`Probe` 新增 `trial_id`（发出时在途试改 id，无则
  `null`）。确认试改的条件增加 `p.trial_id == t.id`，且探测未作废、前缀/下一跳
  匹配；撤回后原样重开是新 id，旧探测无法确认新试改。
- **等待中的 HTTP 请求**：`POST /probes` 改为在原 `wait` 上限内
  `await asyncio.wait_for(p.reply_event.wait(), timeout=wait)`（替换原来只轮询
  `status=="pending"` 的循环）。路由提前作废不会让请求退出；回包到达即一次性
  返回 `probe.status` 与 `replied_from`；超时则返回当前记录。
- 探测视图新增 `route_dirty`、`trial_id`；`/docs` 中 `POST /probes` 的说明与
  `GET /probes` 摘要同步更新。
- 测试与核对脚本：`tests/test_drill.py` 新增 4 个端到端回归用例并加固 2 个旧
  用例；新增 `scripts/verify_fix.py`（真实 HTTP+UDP，4 场景 36 项检查，输出
  毫秒级时刻与原请求返回耗时）。

### 实测结果（本机，2026-12-04 UTC）

环境：Debian 12、Python 3.11.2 虚拟环境（fastapi 0.165.1 / uvicorn 0.55.0 /
pytest 8.4.2 / httpx 0.29.0）；pytest 真实拉起 uvicorn 子进程与真实 UDP
（测试端口 18111/tcp、19101/19102/udp）。本沙箱**没有 docker /
docker-compose 二进制与 daemon（无 /var/run/docker.sock），镜像未实际构建、
compose 未实际 up**；`docker-compose.yml` 已通过 PyYAML 结构校验，并用与
Compose 完全相同的环境变量和容器 CMD 在宿主起服务验证：

```bash
ECHO_BIND_HOST=0.0.0.0 ECHO_DEST_HOST=127.0.0.1 \
ECHO_A_PORT=9001 ECHO_B_PORT=9002 \
.venv/bin/uvicorn app.main:app --app-dir /workspace --host 0.0.0.0 --port 8000
# GET /docs -> 200（Swagger UI）；/openapi.json 含更新后的 POST /probes 说明
```

- `pytest tests/ -v`：**12 passed**（原 8 个全部保持通过 + 新增 4 个）；
  连续重复 3 次均为 `12 passed`（约 7.7s/次），无 flaky。新增用例：
  `test_list_before_release_still_records_replied_from`（查后放行）、
  `test_route_flap_away_and_back_keeps_probe_void`（切走又切回）、
  `test_withdraw_and_reopen_identical_trial_old_probe_never_confirms`
  （撤回重开）、
  `test_waiting_post_returns_void_and_receiver_after_list_then_release`
  （等待中改路＋查表＋放行，带返回时刻计时断言）；两个旧作废用例补充了
  `replied_from=="echo-b"` 与 `stray_replies==0` 断言。
- `scripts/verify_fix.py` 两次运行均 **36/36 检查通过、退出码 0**：一次自启
  :18300（UDP 19301/19302），一次 `BASE_URL=http://127.0.0.1:8000` 对上述
  Compose 同款 :8000/9001/9002 服务。四个场景全部得到预期结果：
  - S1 改路→查表（`void, replied_from=null`）→放行→再查表：
    `void, replied_from=echo-b, stray=0`。
  - S2 切到 echo-a 再切回 echo-b 后放行：`void, route_dirty=true,
    replied_from=echo-b`（不再 confirmed）。
  - S3 T1 撤回 `rolled_back/manual_withdraw` → 原样重开 T2（新 id）→放行旧
    探测：旧探测 `void` 且 `trial_id` 仍是 T1；T2 保持 `pending,
    confirmed_by=null`；历史中无任何试改被旧 token 确认。
  - S4 原等待请求（`wait=5s`）的时刻记录（:8000 那次，UTC）：
    **发出 23:24:55.766Z → 放行 23:24:56.473Z → 原请求返回 23:24:56.476Z**；
    总耗时 **0.710s**，**放行后 0.002s 返回**（放行前 0.4s 断言请求仍未返回）；
    响应体 `probe.status=void、route_dirty=true、replied_from=echo-b`，与要求
    “收到回包就把实收端和作废状态一并返回”一致。自启服务那次为发出
    23:23:53.563Z、放行 23:23:54.274Z、返回 23:23:54.278Z（总 0.715s、
    放行后 0.004s）。

复现/核对命令：

```bash
docker compose up --build          # 有 Docker 的环境；然后打开 http://127.0.0.1:8000/docs
# 无 Docker 时（本次实测方式）：
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -v
.venv/bin/python scripts/verify_fix.py                                  # 自启 :18300 自测
BASE_URL=http://127.0.0.1:8000 .venv/bin/python scripts/verify_fix.py   # 对 Compose 服务
```

## 待补项

- 本沙箱无 Docker 运行时，镜像未实际 build、`docker compose up` 未实际执行；
  已用 compose 同款 env/CMD 在宿主完成等价验证。建议在有 Docker 的环境补
  `docker compose build` + `docker compose up`，再在宿主或容器内对映射端口跑
  `BASE_URL=http://127.0.0.1:8000 python scripts/verify_fix.py` 与
  `pytest tests/`（pytest 默认另起 18111 端口，不与 Compose 的 8000 冲突）。
- `POST /probes` 当前采用“在原 `wait` 上限内继续等回包、回包齐套返回”的策略
  （题目允许的二选一）；若希望路由一作废就立即返回让网管重测，可加
  `on_void=early|wait_reply` 参数与对应测试。
- 回显端目前与网关同进程（127.0.0.1）；可拆为独立容器/命名空间以更真实模拟
  下一跳，需要为回显端加控制面。
- 状态仅存内存，重启即丢；如需审计可持久化试改/探测历史。
- 无认证鉴权，/docs 直接可改路由；仅限隔离演练环境使用。
- 仅 IPv4 单网关；未模拟 ICMP 不可达、丢包率、RTT 与多跳拓扑。
- 试改历史只保留最近 20 条；暂缓的改动不落库，需调用方自行重提。
