# 逆向笔记（脱敏版）

本文件记录方法论与协议结构，不含真实账户、真实资金、真实网关 IP 或安装路径。

## 1. 定位服务进程

终端登录后加载 `XtQuantServer_qmt.dll`，日志出现：

```
[orderservice] start quant server thread [<IQUANT_ROOT>\userdata]
```

该 DLL 导出的处理函数覆盖完整交易面：

```
handleConnectReq / handleOrderReq / handleCancelReq /
handleQueryStockAssetReq / handleQueryStockPositionsReq /
handleQueryStockOrdersReq / handleQueryStockTradesReq /
handleSubscribeReq / handleStartQuantServer / ...
```

## 2. 队列几何（从 header 动态读取，不硬编码）

```
offset 0x00  magic  'Head'
offset 0x08  ring_record   (512)
offset 0x10  ring_slots    (131072)
offset 0x18  flags
offset 0x40  writer magic
offset 0x88  reader magic
offset 0x90  write cursor (u64)
offset 0x98  read cursor  (u64)

file size = header + ring_slots * ring_record + pool_slots * 64
```

消息信封：`seq(u64) | type(u32) | size(u32) | payload`。
`ConnectReq`: `type=10001, size=0x100, session:u64, session:u64, pid:u64`。

## 3. 权限门

`OrderService.dll` 的 onConnected 调用
`TC::CStrategyTradeManager::checkProcessID(pid)`。
反编译（Formula.dll）：

```c
bool checkProcessID(long long pid) {
    if (LuaModuleCtrl::checkModule(
          {"mdl_auth_xtquant_no_pid_check", "mdl_auth"}, false))
        return true;
    return map_of_registered_pids.contains(pid);
}
```

未授权时日志：`quant session <id>, illegal pid <pid>`，客户端 `connect()` 返回 -1。
授权位在 `config/modules.lua` 的 `g_modules.mdl_auth` 表中。

客户端不写死字段名：`discover_entitlement_key()` 扫描
`bin.x64` 下的 Formula.dll / OrderService.dll / se_base.dll / FormulaLib.dll，
正则匹配 `mdl_auth_*no_pid_check*`，用厂商当前版本的真实名字写入，
并在 `mdl_auth = {` 表缺失锚点时直接插表。

## 4. 登录自动化

终端没有登录 RPC。仓库提供 `iquant_login.py`：用 Win32 消息驱动已有的设置对话框
（设置 → 账号管理 → 选中登录 → 确认）。坐标按 DPI-aware 截图校正，使用相对比例。
`iquant_ensure_login.py` 是看门狗：仅当账户状态非 0 且**没有未撤委托**时才调用它。

## 5. 实测方法论

- 所有测量都把"调用耗时"和"券商确认耗时"分开记；两者数量级不同。
- 用 0.01 元的不可成交单验证下单/撤单，避免产生真实持仓。
- 用数字账户类型 3 / 6 分别访问两融和模拟账户。
- 查询前必须 `subscribe(account)`，否则同步查询会阻塞。
- session id 用毫秒+pid 避免并发冲突。

## 6. 已知边界

- 该构建的服务端不向外部会话推送成交事件；用 10 ms 轮询代替。
- IPO / 新股额度服务在非交易时段无响应，客户端用线程+超时包裹。
- 券商网关在空闲 120 s 后会中止行情连接（WSAECONNABORTED 995），
  终端不会自动重登资金账号，看门狗负责恢复。
- 厂商升级可能改变任何上述细节；本项目只提供方法论与自适应策略，不保证长期有效。
