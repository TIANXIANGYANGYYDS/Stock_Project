# Live02 只读报价终端

Linux 上的 Wine 10 使用独立前缀和私有显示器 `:84`。只读采集只接受 `ECMarkets-Live02` 的实盘 `XAUUSD`、两位小数、M1 图表。终端必须已连接，账户交易权限和终端自动交易权限均须关闭。采集代码没有下单、网络请求或 DLL 导入功能。不要将终端前缀或登录资料复制给其他部署，也不要把它们纳入行情归档。

## 首次部署

在项目根目录运行。准备 Linux 软件包目录（含 `opt/wine10`、`etc/xdg`、`usr` 下的 TigerVNC、Openbox 和 noVNC 依赖）及官方 MT4 程序目录。脚本只从后者复制 `terminal.exe` 和 `metaeditor.exe`，已有前缀时会退出。系统需要 bubblewrap、xauth、xdpyinfo、mcookie 和用户级 systemd。浏览器网关使用 MyAgent 环境的 aiohttp。

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
deploy/ec_live02/prepare.sh "$RUNTIME_PACKAGE_DIR" "$MT4_PROGRAM_DIR"
systemctl --user link "$PWD"/deploy/ec_live02/ec02-{desktop,terminal,view}.service
systemctl --user daemon-reload
deploy/ec_live02/init.sh
systemctl --user start ec02-terminal.service
```

初始化脚本启动私有桌面，创建全新的 Wine 前缀，编译 EA 并检查 0 错误、0 警告。再次编译前需要停止该终端。启动文件使自动交易、DLL 导入及交易权限默认关闭。

## 一次性登录

在服务器上运行 `systemctl --user restart ec02-view.service`。网关只创建 0600 Unix 套接字，30 分钟后自动关闭。不要将它设置为开机启动。在自己的电脑上开启 SSH 本机回环转发，连接期间保持窗口打开。

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:17884:/home/txy/Agent_first/Stock_Project/.local/ec_live02/runtime/ws/view.sock txy@39.106.202.228
```

浏览器访问 [私有终端](http://127.0.0.1:17884/)。如需搜索服务器，在 MT4 内搜索 `ECMarkets`，选择 `ECMarkets-Live02` 并点击 Next。选择 Existing trade account，直接键入投资人只读登录，保持 AutoTrading 关闭。是否在此终端保存只读登录由账户本人决定。剪贴板已禁用，可点击页面的“启用键盘输入”按钮重新聚焦。

结束后在服务器执行 `systemctl --user stop ec02-view.service`，在电脑上关闭 SSH 转发。关闭浏览器不影响报价采集。账户本人选择保存只读登录并验证恢复后，可用 `systemctl --user enable ec02-desktop.service ec02-terminal.service` 开启自动启动。

## 核对采集

`desktop/prefix10/drive_c/Live02/MQL4/Files/EC02` 位于项目的 `.local/ec_live02` 下。只取 `B-*.csv` 和 `T-*.csv` 入库。最近 15 秒内的 `status.csv` 状态 2 表示只读门槛通过，仍须另查报价时效和 K 线同步。状态 0 表示无适用连接，1 表示待图表就绪，3 表示权限不满足。仅存在进程、EA 事件或已发现经纪商服务器均不能证明已采到报价。
