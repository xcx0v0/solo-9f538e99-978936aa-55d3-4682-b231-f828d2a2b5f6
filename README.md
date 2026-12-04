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
- **确认**：时限内，凭“经本次试改路由发出的探测”（匹配前缀＝试改前缀且实发端＝
  新下一跳）的回包确认，确认后写入正式表。经其他路由的探测只确认探测本身。
- **迟到/作废**：回包到达先做到期检查；探测发出后目标改走别的路由（匹配前缀或
  下一跳任一变化），旧回包作废（`void / route_changed`），挂起探测在读取时也
  按当前有效表惰性作废。
- **到期撤回**：后台定时器＋每次交互惰性检查，到期未确认自动撤回（
  `rolled_back / deadline_exceeded`），已生效的正式改动全部保留。
- **等待期间的正式改动**：与在途试改前缀相交的 409 暂缓（可稍后重提），不相交
  的照常立即生效。
- **回显端**：`hold` 暂扣回包、`release` 放行；按回包源端口识别实收端
  （`replied_from`）；计数器（received/replied/held）可查。

## 实测结果（本机，2026-12-04）

本机无 Docker（`docker`/`docker-compose` 不存在），**镜像未实际构建**；
compose 文件经 PyYAML 结构校验通过，容器启动命令与下列本地实测命令完全一致
（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）。

- `pytest tests/ -v`：**8 passed in 4.52s**（真实拉起 uvicorn 子进程、真实 UDP
  收发，覆盖：/docs 可用、最长前缀匹配、时限内确认、迟到回包作废＋撤回、到期
  撤回保留正式改动、等待期间相交/不相交改动、路由变更作废旧回包、参数校验）。
- 手工 curl 复测（默认端口 8000/9001/9002）：
  - 试改 `10.1.0.0/16 → echo-b`（20s），探测 `10.1.0.9` → `confirmed`，
    `replied_from=echo-b`，`confirmed_by` 等于探测 token，正式表落为 echo-b。
  - 暂扣 echo-b＋时限 2s：探测挂起 → 到期 `rolled_back/deadline_exceeded` →
    放行后迟到回包 `void/route_changed`，正式表保持 echo-a。
  - 时限 1s 不探测：到期撤回，`10.2.0.0/16` 回到 echo-b，期间对
    `192.168.0.0/16` 的正式改动保留为 echo-a。
  - 等待确认期间：改 `10.0.0.0/8`（相交）→ 409 暂缓；改 `192.168.0.0/16`
    （不相交）→ 200 生效。

## 待补项

- 镜像未在本机构建验证（无 Docker）；CI 中补 `docker compose build` + 冒烟。
- 回显端目前与网关同进程（127.0.0.1）；可拆为独立容器/命名空间以更真实模拟
  下一跳，需要为回显端加控制面。
- 状态仅存内存，重启即丢；如需审计可持久化试改/探测历史。
- 无认证鉴权，/docs 直接可改路由；仅限隔离演练环境使用。
- 仅 IPv4 单网关；未模拟 ICMP 不可达、丢包率、RTT 与多跳拓扑。
- 试改历史只保留最近 20 条；暂缓的改动不落库，需调用方自行重提。
