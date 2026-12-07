# 用 SSH 通道做出口：可行性评估（修订版）

> 前提变更：中转机**不部署任何代码**，只靠本机 `ssh` 过去，用 SSH 自带转发当通道。

## 结论

可行，而且比在中转机上再跑一套转发程序收敛得多：

- 服务器侧**零部署**（只用 sshd 已有的端口转发能力）
- **不用开 443 入站**、不用证书、不用 SNI 嗅探
- 认证、加密、连接复用、保活都是现成的

代价是把问题从「服务器怎么接」换成了「**本机怎么把 Cursor 的流量引到这条通道上**」。这是唯一的接口点，也是全部风险所在。

---

## 一、架构

```
Cursor ──(http.proxy / PAC / env)──► 127.0.0.1:8788  现有 CONNECT 代理（白名单 + 选路）
                                        │
                                        ├─ 直连：按现有 HE 竞速拨 IP:443（兜底/对照）
                                        └─ 隧道：SOCKS5 127.0.0.1:18766（ssh -D 起的）
                                                     │  单条 SSH TCP 连接，多路复用
                                                     ▼
                                              中转机 sshd（无改动）
                                                     │  由 sshd 解析域名并拨号
                                                     ▼
                                            api2.cursor.sh:443（TLS 端到端）
```

关键点：`ssh -D` 的 SOCKS5 请求是「域名 + 端口」，由**对端 sshd 解析并连接**。也就是说「连哪个 IP」这件事天然落到了中转机上，本机一行 `ssh` 就能拿到一条有白名单、有认证的动态出口。

---

## 二、为什么这条路更合适

| 维度 | 中转机跑中转（nginx/sniproxy） | SSH 通道 |
|---|---|---|
| 服务器改动 | 装软件、配白名单、开 443 入站 | 无，只用 sshd |
| 暴露面 | 一个对公网的 443 中继（需防滥用） | 只暴露 SSH，密钥认证 |
| 白名单在哪 | 服务器配置 | 本机 + `permitopen` |
| 证书/SNI | 需要处理或明确直通 | 不需要 |
| 运维 | 进程守护、日志、升级 | 一条 ssh 命令 |

额外好处：SSH 自带的 `ControlMaster` 复用、`ServerAliveInterval` 保活、`ExitOnForwardFailure` 失败即退，都是现成的可靠性零件。

---

## 三、SSH 怎么接

两种粒度，建议以 `-D` 为主态：

| 形态 | 说明 | 代价 |
|---|---|---|
| `ssh -N -D 127.0.0.1:PORT` | 一个 SOCKS5 端口，所有连接复用一条 TCP | 全部通道共享一条 TCP，有队头阻塞 |
| `ssh -W host:443` | 每次连接一个进程（配 ControlMaster 后开销很小） | 连接多时进程/复用切换开销 |

推荐参数（注意端口别用 1080，和常见本机 socks 冲突；启动时探测空闲端口更稳）：

```bash
ssh -N -D 127.0.0.1:18766 \
  -o ControlMaster=auto -o ControlPath=~/.ssh/cm-%h-%p -o ControlPersist=600 \
  -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes -o TCPKeepAlive=yes \
  -i ~/.ssh/cursor_relay -o IdentitiesOnly=yes relay
```

这个子进程应由 Python 服务自己拥有（spawn → 健康检查 → 退避重启 → 日志落 `data/`），和现有 `ServiceSupervisor` 的分工一致，菜单栏 App 不用动。

密钥侧锁死（`authorized_keys`）：

```
command="" ,no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc,permitopen="api2.cursor.sh:443",permitopen="api3.cursor.sh:443",from="你的公网IP" ssh-ed25519 AAAA...
```

- 不要用裸 `restrict`：它会把端口转发也关掉，需要显式加回 `port-forwarding`
- `permitopen` 是**字面比较**，不做域名解析（见 `man sshd_config`）——所以它只能约束「按域名拨号」，约束不了 IP

---

## 四、一个必须先拍板的语义：按域名拨还是按 IP 拨

| | 按域名拨（`CONNECT api2.cursor.sh:443`） | 按 IP 拨（`CONNECT 52.21.130.202:443`） |
|---|---|---|
| 谁解析 | 中转机 | 本机（现有探测/HE 选路） |
| 能不能用 permitopen 锁死 | 能，安全性最好 | 不能（IP 会变），key 泄漏即通用出口 |
| 保留「剔坏 IP / HE 竞速」价值 | 丢 | 保留 |
| 适合 | `always` 全量走隧道 | `fallback` 只在直连全挂时用 |

建议：**换模式换语义**——`tunnel` 模式按域名（安全优先），`direct` 模式按 IP 跑现有 HE（性能优先）。这个选择同时决定了密钥限制能收多紧，需要明确。

---

## 五、唯一的接口点：Cursor 怎么被指到 8788

三种指法，从轻到重：

| 指法 | 覆盖范围 | 权限 |
|---|---|---|
| Cursor 设置 `http.proxy=http://127.0.0.1:8788` + `http.proxySupport=override` | VS Code 体系（扩展宿主/工作台请求）。Cursor 资源里确实有 `proxySupport` 配置项 | 不需要 root |
| PAC + 系统代理（`networksetup -setautoproxyurl`） | Electron/Chromium 网络栈，范围比 1 广 | sudo（项目已有此惯例） |
| `launchctl setenv HTTPS_PROXY=...` 后重开 Cursor | 读环境变量的 Node 侧（Node 24 才有 `NODE_USE_ENV_PROXY`，Cursor 的 Node 版本待查） | 不需要 root |

**15 分钟验证法**（这是整件事的闸门）：

```bash
# 1. 起隧道
ssh -N -D 127.0.0.1:18766 relay
# 2. 起现有代理（链路能通就行，先不接线）
cursor-net-accelerator run --no-web
# 3. 在 Cursor 里发一条消息，同时看有没有人连 8788
lsof -nP -iTCP:8788 -sTCP:ESTABLISHED
```

有 Cursor 进程连进来 → 接口成立，剩下是工程活；没有 → 说明 Agent 通道不吃 HTTP 代理，直接跳到计划 C。

### 计划 C（零客户端配置，最后手段）

DNS 白名单回一个本机回环地址（如 `127.0.0.53`），本机 `:443` 上跑一个特权守护进程：按回环 IP 或 SNI 分流，再经 `ssh -W` 转发。Cursor 完全无感。

代价：需要 sudo 安装 launchd 守护、占用 443、多一个特权组件，且与现有 `/etc/resolver` 生命周期耦合。**不建议先做**，只在计划 A/B 都不吃时启用。

---

## 六、性能与坑

- **队头阻塞**：单条 SSH TCP 上所有通道共享窗口，大流量（repo 索引、大文件上传）会互相拖；纯 AI 文本流没问题。缓解：按用途开 2~3 条 `-D`（不同 ControlPath）
- **不用 UDP**：QUIC/HTTP3 过不了隧道，客户端回落 TCP；Node gRPC 本来就是 TCP，影响有限
- **延迟**：≈ 本机→中转机 + 中转机→源站；SSH 加密/复用开销在 Apple Silicon 上可忽略
- **隧道挂了**：当次连接必须立刻回直连，不能等 DNS TTL 自愈
- **代理模式下 DNS 选路会退化**（客户端不再自己拨 IP）：选路引擎的价值转移到「直连 vs 隧道」的切换和观测，状态页要跟着改语义
- **别用系统级 SOCKS 代理设置**：那会把所有 App 的流量都送去中转机
- **密钥无密码**（否则每次重连要交互）→ 必须靠 `permitopen` + `from` + 专用用户 收紧权限

---

## 七、改动清单

| 文件 | 改动 |
|---|---|
| `config.py` / `user_config.py` | 新增 `upstream_type=socks5`、`upstream_host`、`upstream_port`、`upstream_mode=always\|fallback`、`dial_by=hostname\|ip` |
| `connect_proxy.py` | `_dial_he()` 增加「经 SOCKS5 拨号」分支；SOCKS5 客户端约 100 行（回环、无认证、支持域名/IP 两种地址类型） |
| `ssh_tunnel.py`（新） | ssh 子进程管理：空闲端口探测、启动、健康检查、退避重启、日志 |
| `probe.py` | 经隧道的端到端探测（TLS 握手 + RTT），判定隧道能否真通 |
| `service.py` | 接线 + `paths.tunnel` + 事件；隧道失败时的直连回退 |
| `server.py` | `/api/tunnel` 开关、`/api/tunnel-test` |
| `web/index.html` | 「出口」选择（直连/隧道）+ 隧道健康药丸 |
| `tests/` | SOCKS5 握手（含域名/IP 两类）、隧道失败回退、always/fallback 语义 |

工作量：MVP **1.5~2 天**（SOCKS5 客户端 + 子进程管理 + 接线 + 状态页 + 测试），不含计划 C。

---

## 八、验证清单

```bash
nc -z 127.0.0.1 18766                                   # 隧道端口
curl -x socks5h://127.0.0.1:18766 -I -m 8 https://api2.cursor.sh   # 隧道直用（socks5h = 远端解析）
curl -x http://127.0.0.1:8788    -I -m 8 https://api2.cursor.sh   # 整条链
lsof -nP -iTCP:8788 -sTCP:ESTABLISHED                   # 谁在用
kill $(pgrep -f 'ssh -N -D 127.0.0.1:18766')            # 杀隧道，观察是否回直连
```

---

## 九、待确认

1. **出口模式**：`always`（全量走隧道）还是 `fallback`（只在直连全挂时走）？
2. **拨号语义**：按域名（可用 permitopen 锁死）还是按 IP（保留 HE 选路）？
3. **Cursor 的 Agent 通道认不认 HTTP 代理**——第五节 15 分钟就能验，建议先验再写代码。
