# MCP Relay Manager

把桌面工具只监听本机回环的 MCP 端点（Reqable、Yakit 等）安全地开放给局域网里的另一台机器，例如装在虚拟机里的 AI Agent 控制台。

带图形界面，可同时运行多路中继，支持端口占用与目标可达性检测、系统托盘常驻。

只用 Python 标准库（界面用 Tkinter，托盘用 ctypes 调 Win32），无第三方依赖。

---

## 它解决什么问题

桌面工具的 MCP 端点几乎都只监听本机回环。两个典型例子：

| 工具 | MCP 地址 | 备注 |
| --- | --- | --- |
| Reqable 3.3.0+ | `http://127.0.0.1:9000/mcp` | 与抓包代理同端口，需要访问令牌 |
| Yakit | `http://127.0.0.1:11432/mcp` | Yakit 运行时的内置 MCP，同样支持 `/sse` |

这类端点有两个限制，导致别的机器直接用不了：

1. **只接受回环连接**。你在虚拟机或另一台电脑上访问 `127.0.0.1:<port>`，指的是那台机器自己。
2. **会校验 `Host` 头**。就算用 `netsh interface portproxy` 把端口转发出去，连接虽然通了，但转发会保留客户端的 `Host`，服务端会**一个字节都不回就断开**。

还有一个隐蔽的坑：

3. **响应没有结尾**。Reqable 用 `text/event-stream` 回复，发完事件后既不关闭连接、也不写分块终止符。`curl` 能容忍，但 Node / Bun 的 `fetch` 会一直等到超时——这正是很多 Agent 报「连接超时」的原因。

这个中继做了三件事：

- 在局域网地址上监听，把请求转发到 `127.0.0.1:<端口>`，让最后一跳天然是回环；
- 转发前把 `Host` 改写成回环目标，服务端就会当成本机请求处理；
- 先把上游响应完整读出来，再带明确的 `Content-Length` 返回，任何客户端都能立刻拿到结尾。

```
┌──────────────┐   http://<Windows IP>:9020/mcp   ┌─────────────────────────┐
│  AI Agent    │ ───────────────────────────────► │  mcp_relay.py           │
│ (另一台机器) │   Authorization: <工具要求时>     │  监听 0.0.0.0:9020      │
└──────────────┘                                  └───────────┬─────────────┘
                                                              │ Host: 127.0.0.1:11432
                                                              ▼
                                                  ┌─────────────────────────┐
                                                  │ 目标 MCP 127.0.0.1:11432│
                                                  │  /mcp（仅回环）          │
                                                  └─────────────────────────┘
```

---

## 前置条件

| 项目 | 要求 |
| --- | --- |
| MCP 提供方 | Reqable 3.3.0+（需在 **设置 → 安全 & 隐私 → API 服务** 开启），或 Yakit（运行时自带） |
| 访问令牌 | 仅当该工具要求时填写，如 Reqable 的「管理访问令牌」，形如 `rePWrq...` |
| Python | 3.9 及以上，`python --version` 可查 |
| 网络 | 客户端机器能访问运行中继那台机器的监听端口 |

> Reqable 侧的「**本机监听**」管的是**代理端口**（决定 MuMu 这类外部设备能否用它的代理抓包），和 API/MCP 端点无关。API 端点无论该开关如何都只接受回环连接，所以中继始终是必要的。

---

## 快速开始

### Windows

```powershell
# 1. 在 Reqable 里确认 API 服务已开启，并新建一个访问令牌

# 2. 直接前台运行，先看它能不能起来
python mcp_relay.py --listen-port 9019 --target-port 9000 --allow 192.168.1.50
```

`--allow` 填客户端机器的 IP（不知道就用 `ipconfig` 在客户端上看）。启动成功会看到：

```
2026-01-01T10:00:00 INFO allowed callers: 192.168.1.50/32
2026-01-01T10:00:00 INFO listening on 0.0.0.0:9019 -> 127.0.0.1:9000 (Host rewritten)
```

要长期运行并开机自启，用管理员 PowerShell 跑一次安装脚本：

```powershell
.\setup-windows.ps1 -Allow 192.168.1.50
```

它会：写好 `run-relay.cmd`、添加**只放行指定来源**的防火墙规则、注册登录时启动的计划任务（`MCP Relay Manager`）。立即启动而不注销：

```powershell
Start-Process -WindowStyle Hidden "$PWD\run-relay.cmd"
```

### Linux / macOS

```bash
python3 mcp_relay.py --listen-port 9019 --allow 192.168.1.50
```

常驻可以交给 systemd 或 supervisor，参考：

```ini
[Unit]
Description=MCP Relay Manager
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/reqable-mcp-relay/mcp_relay.py --listen-port 9019 --allow 192.168.1.50
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

---

## 图形化管理（同时启用多个）

如果你同时用 Reqable 和 Yakit（或更多桌面工具），一个个开命令行很麻烦。`mcp_relay_gui.py` 提供一个窗口，把每条中继当成一行来管。

**启动方式（推荐双击）**：双击目录里的 `启动 MCP 中继管理.vbs`，界面直接出来，**不会弹 CMD 窗口**。

也可以命令行启动（这种方式会带一个控制台）：

```bash
python mcp_relay_gui.py
```

`mcp_relay_gui.pyw` 是备选入口：Windows 用 `pythonw.exe` 打开 `.pyw`，同样没有控制台，前提是系统里 `.pyw` 关联正常。`.vbs` 不依赖文件关联，所以更稳。

如果启动失败（比如没装 Python 或没加入 PATH），`.vbs` 会弹窗提示，`.pyw` 会把堆栈写进同目录的 `startup-error.log`，不会静默退出。

| 启动方式 | 说明 |
| --- | --- |
| `启动 MCP 中继管理.vbs` | 双击打开界面，中继需要你在窗口里点「启动」 |
| `启动并自动开启中继.vbs` | 双击打开界面，**并自动把 relays.json 里的中继全部拉起**（开机自启就用这个） |

两个启动器都不走 CMD，直接 `pythonw.exe` 启动，无控制台闪现。

### 系统托盘

Windows 下管理器会自动放一个图标到**系统托盘**（Tkinter 没有原生托盘，这里用 ctypes 直接调 `Shell_NotifyIcon`，不引入第三方库）。

| 操作 | 结果 |
| --- | --- |
| 点窗口的关闭按钮 | 窗口隐藏到托盘，**中继继续运行**（不会断开） |
| 双击托盘图标 | 重新显示窗口 |
| 右键托盘图标 | 菜单：显示主窗口 / 启动全部中继 / 停止全部中继 / 退出 |
| 托盘菜单里选「退出」 | 真正退出并停止全部中继 |

如果托盘图标没直接显示在任务栏右下角，点一下那里的「∧」（显示隐藏的图标）就能看到，也可以把它拖到常显区域。

只有从托盘菜单退出（或任务管理器结束进程）才会切断中继——这正是原来「关窗口就断」的痛点。

托盘不可用时（非 Windows、或系统拒绝添加图标）程序会自动退回普通窗口模式：关窗口时改用询问框（最小化到任务栏 / 退出 / 取消）。

### 关闭窗口会怎样

中继是跑在管理器进程里的线程，**关掉窗口就等于关掉中继**。所以有中继在运行时点关闭，会先问你：

| 选择 | 结果 |
| --- | --- |
| 是 | 最小化到任务栏，**中继继续运行**（推荐） |
| 否 | 退出程序并停止全部中继 |
| 取消 | 什么都不做 |

没有中继在跑时直接退出，不会打扰你。

需要「关了窗口也不断」的常驻方式，有两种：一是把窗口最小化（上面的「是」）；二是别用界面托管，改用命令行进程自己跑，例如 `python mcp_relay.py --listen-port 9020 --target-port 11432 --allow <IP>`，或用 `setup-windows.ps1` 注册成登录自启的计划任务——那种方式与界面无关，关界面不影响。

| 功能 | 说明 |
| --- | --- |
| 添加 / 编辑 / 删除 | 名称、监听地址、监听端口、目标地址、目标端口、允许来源都能改 |
| 启动 / 停止 | 单条操作，互不影响 |
| 全部启动 / 全部停止 | 一次拉起或收掉所有中继 |
| 测试连通 | 真正发一次 MCP `initialize`，显示对方服务名（如 `Yaklang MCP Server 0.0.2`） |
| **检查端口/目标** | 检测监听端口是否被占用、目标地址端口是否可达，并给出占用进程名 |
| **开放防火墙** | 检查监听端口有没有入站放行规则，缺了可一键创建（会请求一次管理员权限） |
| 运行日志 | 实时显示每个请求的结果、拒绝原因、上游故障 |

### 端口与目标检测

列表里有两列常驻状态，启动时会自动检查一次，点「检查端口/目标」可随时重测：

| 列 | 可能的取值 | 含义 |
| --- | --- | --- |
| 本地端口 | `空闲` / `占用：yak.exe (PID 50144)` / `本程序占用（运行中）` | 监听端口能不能用，被谁占了 |
| 目标状态 | `可达` / `拒绝连接` / `超时` / `域名解析失败` / `不可达（…）` | 目标 MCP 服务是否在监听 |

检测会同时探测 `127.0.0.1`，所以**只绑回环的进程**（Reqable、Yakit 都是这样）也能被准确识别为占用，不会误报空闲。点「启动」时如果端口被占，会直接弹窗告诉你是哪个进程占的，而不是笼统地启动失败。

两类问题也会写进日志，例如：

```
[12:54:43] Reqable: 目标 127.0.0.1:9000 不可达：拒绝连接
```

说明 Reqable 没开，端口自然是空的——这正是「端口空闲 + 目标不可达」的组合含义。

> 允许来源**默认为空 = 允许任何地址访问**，方便开箱即用。若要收紧，填逗号分隔的 IP 或网段即可（如 `192.168.1.0/24`）；空着时只限制远程调用方，**本机回环（127.0.0.1）始终放行**，否则管理器自带的握手探测会被自己的白名单挡住。

### 防火墙检查

换一台机器后最常见的坑不是程序问题，而是**系统防火墙没放行**：中继监听成功、本机 `curl` 也通，但别的电脑连不上。

所以启动时会先看防火墙状态，再决定要不要检查：

| 防火墙状态 | 行为 |
| --- | --- |
| 三个配置文件都关闭 | 直接跳过，日志只写一句「系统防火墙已关闭，无需端口放行检查」 |
| 任一配置文件开启 | 扫入站规则（`netsh`，约 0.3 秒），缺放行就写进日志 |
| 读不到 | 写一句「读不到防火墙规则，跳过检查（不影响中继本身）」 |

缺规则时的日志：

```
[防火墙] 这些端口没有入站放行规则：9019、9020；本机测试正常但别人可能连不上，可点「开放防火墙」
```

点工具栏的 **开放防火墙**，会为缺失的端口创建名为 `MCP Relay Manager <端口>` 的入站允许规则（来源 Any、协议 TCP、全部配置文件），过程中弹一次 UAC 确认；创建完 5 秒后自动重新检查。防火墙本身关闭时会直接提示「不需要放行规则」。

完全不想让它查，也可以用 `python mcp_relay_gui.py --no-firewall-check` 启动。

规则解析同时认中英文标签（`Enabled/LocalPort/Action` 与 `已启用/本地端口/操作`），因为同一个 netsh 在控制台和图形进程里可能输出不同语言。

启动中继时会自动做一次握手探测，日志里能直接看到「握手成功：Yaklang MCP Server 0.0.2」这类结果。配置保存在同目录的 `relays.json`，日志追加到 `relays.log`，两个文件都不进版本库。

首次运行会预置两条（端口按需改）：

| 名称 | 监听 | 目标 | 说明 |
| --- | --- | --- | --- |
| Reqable | `0.0.0.0:9019` | `127.0.0.1:9000` | Reqable 的 MCP 与代理同端口 |
| Yakit | `0.0.0.0:9020` | `127.0.0.1:11432` | Yakit 运行时自带的 MCP 服务 |

对话中加一个项目：点「添加」，填完确定即可；端口重复或 IP 格式不对会直接拦下来。

> 注意：Yakit 的 11432 是 Yakit 进程自己拉起的，Yakit 关掉后该中继会返回 502；Reqable 同理，关闭它就没有 9000 的监听。

---

## 接入客户端

以「哨兵 / 全链哨兵」这类支持 HTTP MCP 的控制台为例，在 **设置 → MCP → 添加** 里填：

| 字段 | 值 |
| --- | --- |
| 名称 | `reqable` |
| 传输方式 | **HTTP（远程 streamable HTTP）** |
| URL | `http://192.168.1.10:9019/mcp`（换成运行中继那台机器的地址） |
| 请求头 | `Authorization: Bearer <你的访问令牌>` |
| 暴露方式 | `codemode`（按需检索工具）或 `direct`（直接进工具列表） |

Claude Desktop、Cursor、Cline 等使用 `mcpServers` 配置的客户端：

```json
{
  "mcpServers": {
    "reqable": {
      "type": "http",
      "url": "http://192.168.1.10:9019/mcp",
      "headers": {
        "Authorization": "Bearer 你的访问令牌"
      }
    }
  }
}
```

保存后建议**新建或重建一次会话**，让工具列表重新加载。

---

## 验证

不接客户端也能先确认链路通不通。把地址和令牌替换掉：

```bash
curl -s -D - -o /dev/null \
     -X POST http://192.168.1.10:9019/mcp \
     -H "Authorization: Bearer <令牌>" \
     -H "Content-Type: application/json" \
     -H "Accept: application/json, text/event-stream" \
     -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
```

期望结果：`HTTP/1.1 200`，响应头里有 `mcp-session-id`，响应体是一段 SSE：

```
event: message
data: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"reqable-mcp",...
```

再确认工具能真正调用（把上一步拿到的 session id 填进去）：

```bash
curl -s -X POST http://192.168.1.10:9019/mcp \
  -H "Authorization: Bearer <令牌>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "mcp-session-id: <上一步的 session id>" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"tab_list","arguments":{}}}'
```

期望看到类似 `{"tabs":[{"id":"live","type":"captureLive","name":"调试列表"}]}` 的真实数据。

---

## 参数

| 参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--listen-host` | `RELAY_LISTEN_HOST` | `0.0.0.0` | 监听地址 |
| `--listen-port` | `RELAY_LISTEN_PORT` | `9019` | 监听端口 |
| `--target-host` | `RELAY_TARGET_HOST` | `127.0.0.1` | Reqable 所在地址，保持回环 |
| `--target-port` | `RELAY_TARGET_PORT` | `9000` | Reqable 的代理端口（MCP 与代理同端口） |
| `--allow` | `RELAY_ALLOW` | 空（任何人） | 允许的来源 IP/CIDR，可重复或逗号分隔 |
| `--log-level` | `RELAY_LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

`--target-port` 要和 Reqable 的代理端口一致（设置 → 抓包 → 代理端口，默认 9000）。它**不会像旧版 REST API 那样每次重启换端口**，所以填一次即可。

---

## 常见问题

**连接超时**

先分清是哪一段：

1. 客户端 → 中继：在客户端上 `curl -v http://<IP>:9019/mcp`，看是否 `Connected`。连不上就是防火墙或 `--allow` 的问题（中继对不在白名单的来源返回 403）。
2. 中继 → Reqable：中继日志里出现 `cannot reach 127.0.0.1:9000` 或 `reqable upstream unavailable`，说明 Reqable 没开、或端口不对。
3. Reqable 收到了但不回：见下面「Reqable 卡死」。

**Reqable 卡死（最典型的坑）**

Reqable 的 MCP 端点同时只维持**一个**会话。如果某个客户端握手到一半就断开（例如把超时调得很短、或者手工 `curl` 后直接 Ctrl+C），它会卡住：端口还在监听、TCP 也能连上，但**任何请求都不再回应**，卡久了还可能崩溃。

恢复办法：在 Reqable 里把「API 服务」开关关一下再打开，或重启 Reqable。

所以：测试时请让客户端正常走完会话（MCP 客户端会自动发 `DELETE` 结束）。用 `curl` 手工探测后，最好也发一次 `DELETE`，或者干脆重启一次 Reqable 再正式接入。

**403 forbidden: caller not allowed**

来源 IP 不在 `--allow` 里。注意有些环境下连接会经由宿主代理转发，到达中继时的源地址可能是宿主机自己（例如 `192.168.1.10`），把它一起加进去：

```
--allow 192.168.192.50,192.168.1.10
```

**Route not found**

说明连到的是老版本的 REST 接口（`/tab/list` 之类），不是 `/mcp`。确保 URL 以 `/mcp` 结尾。

**上游突然全部超时，之前是好的**

先看 Reqable 是否还在运行、9000 是否有监听。它崩溃或退出后，中继会返回 502 并写明原因。

---

## 安全建议

- **默认允许所有地址访问**，这是为了方便局域网内直接可用。如果这台机器处在不受信任的网络（公司大网、公共 WiFi、带公网 IP 的服务器），请把「允许来源」改成具体网段，例如 `192.168.1.0/24`，否则同网段任何人都能通过它操作你的 Reqable / Yakit（读取全部抓包、下发断点与重写规则）。
- 系统防火墙也要同步限制：本项目不自动改防火墙，`setup-windows.ps1` 会按你传入的 `-Allow` 建立仅放行指定来源的规则。
- 防火墙规则也应按来源限制；`setup-windows.ps1` 会自动这么做。
- 访问令牌等于 Reqable 的钥匙：不要提交到版本库、不要贴在聊天里。本项目不保存令牌，令牌由客户端提供。
- 中继只应在可信网段使用。要跨公网，请套 TLS 反向代理并加认证，而不是直接把端口暴露出去。

---

## 文件说明

| 文件 | 用途 |
| --- | --- |
| `启动 MCP 中继管理.vbs` | **双击启动图形界面，无控制台窗口**（不依赖文件关联） |
| `启动并自动开启中继.vbs` | 同上，并且启动后自动拉起 `relays.json` 里的全部中继 |
| `mcp_relay_gui.py` | 图形化管理器：多个中继同时启停、端口与目标检测、测试连通、查看日志 |
| `tray.py` | 系统托盘实现（ctypes 调 Win32，无需第三方库） |
| `mcp_relay_gui.pyw` | 备选的无控制台入口（依赖 `.pyw` 文件关联） |
| `mcp_relay.py` | 中继本体，单文件，仅用标准库，命令行方式 |
| `start-relay.cmd` | Windows 前台启动器（打开即可改端口和允许来源） |
| `setup-windows.ps1` | Windows 一键部署：防火墙规则 + 登录自启计划任务 |
| `relays.json` | 图形化管理器的配置（自动生成，已忽略） |
| `relays.log` | 图形化管理器的运行日志（自动生成，已忽略） |

---

## 实现要点

- **Host 改写**：转发前强制把 `Host` 设为 `127.0.0.1:<target-port>`，这是让 Reqable 放行的关键。
- **逐跳头剔除**：`Connection`、`Transfer-Encoding`、`TE` 等不转发，`X-Forwarded-*` 不向上游泄露。
- **请求体**：支持 `Content-Length` 与 `chunked` 两种。
- **响应体**：按分帧读取——`chunked` 以终止块结束，缺失终止块时以 2 秒静默收尾；`Content-Length` 按长度读；两者都没有则读到 EOF 或静默。
- **统一回包**：重新计算 `Content-Length` 并显式 `Connection: close`，让任何客户端都能确定响应结束。
- **并发**：`ThreadingHTTPServer`，每个连接独立处理，单个客户端异常不影响整体。

---

## 许可

[MIT](LICENSE)
