# iQuant → miniQMT：一份完整的协议逆向

> **一句话**：国信 iQuant 终端在登录后自己运行着一个完整的 miniQMT 服务端。
> 我们把它的共享内存协议、权限门控和官方 Python 客户端路径全部逆向了一遍，
> 让外部程序可以像调用 miniQMT 一样直接下单、撤单、查询，
> 延迟低至 **0.07 ms（p50，查询热路径）**。

---

## 为什么这件事值得做

多数量化实盘架构里，"下单通道"被锁死在厂商终端的 GUI 里：
脚本要下单，要么点按钮，要么走文件轮询，要么装第二个 miniQMT。
这些方案要么慢（100~200 ms 文件轮询）、要么脆弱（UI 变化就失效）、要么要装两套软件。

我们的目标只有一个：

> **装一个 iQuant，登录账号，外部程序直接调用所有下单与券商交互能力。**

不是"在终端里跑个策略再转发"，不是文件桥接，不是 GUI 自动化下单——
而是让外部进程成为终端自带交易服务的**一等客户端**。

---

## 📌 内核事实（全部来自反编译与实测）

### 1. 传输层：不是 TCP，是共享内存环形队列

```
<IQUANT_ROOT>\userdata\up_queue_xtquant      75,497,752 bytes
┌──────────────────────────────────────────────────────────┐
│ Header 280 B   magic='Head' / ring_slots=131072          │
│                ring_record=512 / cursor@0x90             │
├──────────────────────────────────────────────────────────┤
│ Ring   131072 × 512 B   信封 [seq u64][type u32][size u32]│
├──────────────────────────────────────────────────────────┤
│ Pool   131072 × 64 B    ConnectReq type=10001 size=0x100 │
│         payload: session:u64, session:u64, pid:u64       │
└──────────────────────────────────────────────────────────┘
```

### 2. 服务端是终端自己启动的

```
[orderservice] start quant server thread [<IQUANT_ROOT>\userdata]
```

`XtQuantServer_qmt.dll` 导出完整的交易处理器：
`handleOrderReq`、`handleCancelReq`、`handleQueryStockAssetReq`、
`handleQueryStockPositionsReq`、`handleQueryStockOrdersReq`、
`handleQueryStockTradesReq`、`handleSubscribeReq`……

### 3. 权限门：一个模块授权位

从 `Formula.dll` 反编译出的真实逻辑：

```c
bool CStrategyTradeManager::checkProcessID(long long pid) {
    if (LuaModuleCtrl::checkModule(
            {"mdl_auth_xtquant_no_pid_check", "mdl_auth"}, false))
        return true;                       // 放行任意外部 pid
    return <pid 是否在终端登记过的进程表里>;  // 否则只认自己启动的进程
}
```

授权位保存在 `config/modules.lua` 的 `g_modules.mdl_auth` 表里。
客户端首次连接会**动态发现厂商当前版本的字段名**（扫二进制里的
`mdl_auth_*no_pid_check*`），自动写入并备份，用户无需手工编辑配置。

### 4. 官方客户端就是最好的协议实现

我们没有伪造报文：用的是厂商随软件分发的 `xtquant`（cp36–cp311）。
厂商要封掉这条路，得先封掉自己官方 Python 客户端的下单能力——这是最硬的护城河。

### 5. 四个真实踩坑

| 坑 | 现象 | 解法 |
| --- | --- | --- |
| 查询前必须 `subscribe(account)` | 资产/委托查询静默阻塞 | `connect()` 后调用 `subscribe()` |
| 同步 `order_stock()` 阻塞 | 服务端用 async push 回执 | 用 `order_stock_async()` |
| 秒级 session id 冲突 | 两进程同秒启动抢 `down_queue_<session>`，服务端 accepted 但客户端 `connect()=-1` | session = 毫秒 + pid |
| 无成交推送 | `on_stock_order/trade` 不触发（meta_type 0/1/2/4/8 实测） | 10 ms 轮询 `wait()` |

委托对象是 C++ 包装器，`vars()` 为空；统一用 `dir()+getattr` 展平，
跨会话下本地 `order_id` 为 0，**撤单必须用 `order_sysid`**。

---

## 🏗 架构

```mermaid
flowchart LR
    AI["AI / 外部脚本"] -->|import 或 CLI| C["NativeMiniQmtClient"]
    C -->|"1 动态发现授权位"| CFG["config/modules.lua"]
    C -->|"2 connect / subscribe"| Q["up_queue_xtquant<br/>共享内存环形队列"]
    Q --> S["iQuant 终端<br/>XtQuantServer_qmt + OrderService"]
    S -->|"下单 / 撤单"| T["券商交易服务"]
    S -->|"响应 / 状态"| D["down_queue_&lt;session&gt;"]
    D --> C
    T -->|"账户 / 持仓 / 委托 / 成交 / 两融"| S
```

没有 GUI 点击下单、没有文件邮箱、没有终端内策略、没有二进制补丁。

---

## 🚀 30 秒上手

```bash
# 前提：已安装 iQuant 并登录账号（终端保持运行）

python scripts/install_native_api.py              # 环境自检 / 授权引导（通常自动完成）
python scripts/run_iquant_api.py status
python scripts/run_iquant_api.py account           # 资产查询
python scripts/run_iquant_api.py positions         # 持仓
python scripts/run_iquant_api.py orders            # 委托
python scripts/run_iquant_api.py deals             # 成交
python scripts/run_iquant_api.py credit --account "$QMT_CREDIT_ACCOUNT" --account-type 3
python scripts/run_iquant_api.py ipo               # 带超时保护的 IPO 查询

python scripts/run_iquant_api.py buy \
  --code 600519.SH --volume 100 --price 0.01 --wait 5
python scripts/run_iquant_api.py cancel \
  --sysid "<上一步返回的 order_sysid>" --code 600519.SH
```

库调用：

```python
from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient

c = NativeMiniQmtClient(account=os.environ["QMT_ACCOUNT"]).connect()
c.subscribe()
print(c.account_info())          # {'cash': ..., 'total_asset': ..., ...}
print(len(c.positions()))
print(c.orders())

seq = c.buy("600519.SH", 100, 0.01)     # 异步提交，毫秒级返回请求序号
# 从 c.orders() 找到新委托的 order_sysid
c.cancel(sysid, "600519.SH")
c.wait(sysid, status=54)                 # 10 ms 轮询到已撤
print(c.latency())                       # {'n': 20, 'p50': ..., ...}
```

两融账户用数字类型：`NativeMiniQmtClient(account=..., account_type=3)`。

---

## 🧰 CLI 能力表

| 命令 | 说明 |
| --- | --- |
| `status` | 队列、授权位、RPC 端口就绪状态 |
| `schema` | 机器可读能力表（AI 入口） |
| `account` / `positions` / `orders` / `deals` | 四类查询 |
| `credit` | 两融四接口（明细/担保/标的/可融券） |
| `ipo` | IPO 与新股额度（带超时保护） |
| `account-status` / `account-infos` | 券商账户状态与列表 |
| `buy` / `sell` | 异步下单，`--wait N` 等待委托可见 |
| `cancel` | 按柜台委托号撤单 |
| `--transport rpc\|agent` | 旧通道回退（非主力） |

---

## 🔗 直接接入 QuantStudio（与标准 miniQMT 体验完全对齐）

本仓库除提供原生 `NativeMiniQmtClient` 与统一 CLI 外，还内置了与 **QuantStudio** 标准 `miniQMT` / `QmtLink v1` 接口 100% 对齐的双接入模式：

- **方式一：本机原生 XtQuant 直连（推荐，零中间服务）**
  在 QuantStudio 桌面端「执行风控 → A 股 · miniQMT → 本机 XtQuant」或 CLI（`qs gateway qmt live prepare` / `qs gateway qmt observe`）中直接选择已开通合法外部接入权限的终端 `userdata` / `userdata_mini` 目录与资金账号，即可直接复用 `xtquant` 原生回报与本地账本。
- **方式二：标准 `QmtLink v1` 本地 HTTP 桥接（免装第二套终端）**
  运行仓库内置的仅限本机回环（`127.0.0.1`）桥接服务：
  ```bash
  python scripts/run_qmtlink_bridge.py \
    --account "<资金账号>" \
    --userdata "<miniQMT 或兼容终端的 userdata 目录>" \
    --api-key "<自定义本地密钥>"
  ```
  随后在 QuantStudio「执行风控 → 交易网关 → A 股 · miniQMT → QmtLink v1 兼容桥接」填入 `http://127.0.0.1:8000` 与同一 `API 密钥`，即可直接读取资金、可卖/冻结持仓、当日成交与行情快照。

---

## ✅ 能力矩阵（不吹牛版）

| 能力 | 状态 |
| --- | --- |
| 账户 / 持仓 / 委托 / 成交查询 | ✅ 实测可用 |
| 买入 / 卖出 / 撤单 | ✅ 实测：委托状态 50 → 54 |
| 两融四接口 | ✅ 实测有真实行 |
| IPO / 新股额度 | ⚠️ 盘后服务不可用，已 4–5 s 超时包裹 |
| 成交事件推送 | ⚠️ 该构建不向外部会话推送，10 ms 轮询等价替代 |
| 真实成交行 | ⚠️ 需交易时段；仓库只提供合成示例 |
| 登录自愈 | ✅ CLI 驱动设置对话框（程序化 Win32 消息） |
| 安装+登录零手工编辑 | ✅ 客户端自动发现并写入授权位；若券商 licence 已含该位则跳过 |

---

## 📁 目录结构

```
.
├── README.md
├── DISCLAIMER.md          # 免责与使用边界（务必先读）
├── SECURITY.md            # 负责任披露
├── LICENSE
├── docs/RESEARCH_NOTES.md # 逆向笔记（脱敏）
├── quant_runtime/infrastructure/qmt_transport/
│   ├── native_client.py        # 主力可 import 客户端
│   ├── native_xtquant.py       # 授权发现/字段展平/纯函数
│   ├── miniqmt_direct.py       # 队列协议与诊断
│   ├── iquant_external_api.py  # schema / RPC 回退
│   └── iquant_agent_strategy.py# 历史进程内代理（已退役）
├── scripts/                # 单一 CLI 入口 + 安装/登录/验证脚本
├── tests/                  # 91 个离线测试
└── examples/               # 合成证据样例（无真实账户数据）
```

## 🛡 高可用外围（自愈）

- `NativeMiniQmtClient.ensure_connected()`：断线/掉登录后带退避重连，并用真实查询做健康检查。
- CLI 自动自愈：原生连接失败时自动跑 `iquant_ensure_login.py`，再重连；`--no-self-heal` 可关闭。
- 幂等下单：`order_once(key=...)` 用 `order_remark` 携带幂等键，重复调用不会下第二笔；
  CLI `buy|sell --key <id>` 可显式指定。
- 看门狗：定期检查账户状态与终端进程；无活单时才动 UI；终端进程消失会自动拉起。

## 🧪 测试

```bash
python -m pytest tests -q
# 91 passed
```

全部离线（fake trader / fake 队列），不需要终端或券商连接。

---

## ⚠️ 免责声明摘要

本项目仅用于**协议研究与互操作学习**。它涉及券商交易接口，可能受软件许可协议、
券商规则与当地法律约束。**不要用于真实资金的自动化交易**，不要绕过任何你无权绕过的访问控制。
作者不提供任何担保，不对使用后果（包括资金损失、账号封禁、法律风险）负责。
详见 `DISCLAIMER.md`。

商标归各自所有者；本项目与厂商、券商无隶属或背书关系。
