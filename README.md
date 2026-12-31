# iOS Autopilot (`iap`)

面向 AI 编程助手的 iOS 自动化调试工具，是 [`android-autopilot`](https://github.com/Windysxy/android-autopilot)（`aap`）的 iOS 姊妹项目。

如果你之前让大模型调试过 iOS App，大概率遇到过同样的问题：每点一步都要截一张几百 KB 的高清图让视觉模型去猜坐标，不仅慢、费 Token，而且经常点偏。`ios-autopilot` 的思路很简单——**优先读取系统里的界面控件树（纯文本）和可选的 Debug 调试接口，只有遇到游戏画面、自绘图表等读不到控件的页面，才自动补一张带编号框的轻量截图**。

和 Android 不同，iOS 上**“手里没有源码、在真机上测现成 App”**和**“自己本地写代码、在 Mac 模拟器里跑 Debug 包”**这两种场景的最优工具链完全不同。`iap` 把两套路线统一成同一组命令行接口，按当前连接的设备自动选最快的路，并在环境不完整时自动降级兜底。

---

## 先看懂几个常见名词

如果你平时主要写 Android 或后端、很少碰 iOS 底层工具，先花 30 秒扫一眼下面这几个词：

| 名词 / 缩写 | 通俗解释 |
|---|---|
| **WDA** (`WebDriverAgent`) | 开源的 iOS 自动化测试服务，套在苹果官方 `XCUITest` 框架上。需要用 Apple ID 签名装到真机上（免费个人账号也能签，每 7 天重签一次），启动后在手机上开一个本地 HTTP 接口（默认 `8100` 端口）和一个连续画面流端口（`9100`，MJPEG 格式），可以读任意第三方 App 的界面控件树、点按、输入中文和实时取帧。 |
| **MAD 与 ROI** | **MAD**（平均绝对差）用来衡量两张 `48×48` 灰度缩略图每个像素亮度的平均变化（0 表示完全没动，255 表示全黑变全白）；**ROI**（Region of Interest，感兴趣区域）指只截取屏幕上某个局部框做对比，避免页面别处的视频播放或滚动字幕干扰判断。 |
| **TOCTOU 防误点检查** | Time-of-Check to Time-of-Use 的缩写，指“刚截完图打算点按钮，下一毫秒弹窗或页面跳转把按钮顶掉了”。开启 `--guard-ref` 后，点击前会在锁内快速核对前台 App 和点击点周围一小块画面，变了就直接中止点击并返回最新画面。 |
| **`AXe` 与 `axe serve`** | 面向 iOS 模拟器的开源轻量命令行工具（`cameroncooke/axe`），直接调 macOS 模拟器的无障碍和输入接口，完全不需要 Apple ID 和签名。`axe serve` 是它的常驻模式，避免每次命令都重新启动进程，实测快 5 倍以上。 |
| **`xcrun simctl`** | Xcode 自带的模拟器官方命令行工具，用来开关模拟器、装卸 App、截屏、一键授予相机/相册/定位权限（跳过弹窗）以及查看 App 沙盒目录。 |
| **`pymobiledevice3`** | 纯 Python 写的“iOS 版 `adb`”。支持 iOS 17+ 新的加密调试通道，可以做 USB 端口转发、安装 App、开启隐藏的开发者模式、挂载开发者镜像（DDI），甚至在没有签名装 WDA 时直接截屏和模拟坐标点击。 |
| **Debug 调试口（白盒）** | 如果 App 是你自己写的，可以在代码里加一段用 `#if DEBUG ... #endif` 包裹的 80 行 Swift 代码（直接用系统自带的 `Network.framework`，正式打包时编译器会自动删干净），监听本机 `127.0.0.1:18282`。这样 AI 可以 ~10ms 直接读出页面内部状态，或者一步跳到目标页面。 |
| **SoM（Set-of-Mark）** | 遇到读不到控件树的页面时，把截图压缩成几十 KB 的 JPEG，并在可点位置画上 `#1`、`#2` 编号框，让大模型直接说“点 `#3`”而不是猜像素坐标。 |

---

## 实测数据表现

我们在同一个 7000+ Star 的开源 SwiftUI 项目（[`CountriesSwiftUI`](https://github.com/nalexn/clean-architecture-swiftui)）上，分别在 **真机 iPhone XS Max (iOS 17.4.1)** 和 **本地模拟器 iPhone 18 Pro (iOS 27.2)** 上跑了 10 组完整端到端对比（任务：首页列表 → 搜索 `Japan` → 进入详情页 → 校验首都 `Tokyo` 和货币 `JPY`，每组连跑 3 遍取中位数，全部 3/3 通过）：

| 测试方式 | 环境 | 纯设备耗时（中位数） | 加上 AI 看图推理的端到端估算 | 发给 AI 的数据量 | 截屏次数 |
|---|---|---:|---:|---:|---:|
| 传统纯视觉（截 3 张图猜坐标） | 真机 / 模拟器 | 2.59s / 2.60s | ~8.6–11.6s | 564–614 KB | 3 |
| 黑盒默认 WDA（未调优） | 真机 | 8.97s | ~9.0s | 67.27 KB | 0 |
| **黑盒调优 WDA（`iap` 真机标准模式）** | 真机 | **3.39s**（快 2.65×） | **~3.4s** | **2.51 KB**（省 99.6%） | 0 |
| **真机 `#if DEBUG` 调试口 + 读树验收** | 真机 | **1.01s**（快 8.9×） | **~1.0s** | **2.06 KB** | 0 |
| 模拟器 `AXe` 单命令模式 | 模拟器 | 7.78s | ~7.8s | 3.99 KB | 0 |
| **模拟器 `AXe serve` 常驻（`iap daemon`）** | 模拟器 | **1.53s**（快 5.1×） | **~1.5s** | **4.43 KB**（省 99.2%） | 0 |
| **模拟器 `#if DEBUG` 调试口 + 轮询验收** | 模拟器 | **0.428s**（快 18.2×） | **~0.43s** | **1.58 KB**（省 99.7%） | 0 |
| **模拟器纯白盒接口直连** | 模拟器 | **0.097s**（快 80.2×） | **~0.10s** | **0.16 KB**（省 99.97%） | 0 |

完整 10 组数据、真机单项延迟拆解和踩坑记录请看 [完整调研与性能实测报告](docs/benchmark-report.md)。

---

## 分场景自动选择与降级策略

`iap` 根据你当前连接的是模拟器还是真机、环境里装了哪些工具，自动选择最优通道，并在条件不满足时给出明确提示和降级方案：

- **本地开发（iOS 模拟器）**
  - **S1（有源码）**：直连 App 内 `#if DEBUG` 本机调试口（`127.0.0.1:18282`，免端口转发） + `AXe serve` 常驻读树/点按 + `xcrun simctl`（一键授权/看沙盒）。
  - **S2（常规模拟器）**：常驻 `AXe serve` + `simctl`（完整控件树、点击、中英文输入、滑动）。
  - **S3（未装 `AXe` 时自动降级）**：退回 `xcrun simctl io screenshot` 截屏兜底，并提示一键安装 `AXe`。
- **真机调试（物理 iPhone / iPad）**
  - **L1（自研 Debug 包）**：通过 `pymobiledevice3 usbmux forward` 转发 `18282` 调试口 + 调优 WDA。
  - **L2（无源码第三方 App）**：调优 WDA（自动开启 `waitForIdleTimeout=0` + `/source?excluded_attributes=visible`，自动过滤 SwiftUI 跳转后残留的 `x < 0` 屏幕外残影节点；WDA 会话失效或长连接断开时自动重建并重放请求；遇到视频流或持续动画把 WDA 拖慢超时后，会进入短冷却期让截图直接走高速系统通道，避免继续卡死）。
  - **L3（没配证书或 7 天签名过期时自动降级）**：自动退回 `pymobiledevice3` 的 CoreDevice 通道，不需要苹果开发者签名即可截屏（~150ms）和坐标点击/拖拽（~61ms），同时提示恢复 WDA 的具体步骤。
  - **L4（游戏 / WebView / 自绘画面）**：`iap observe` 检测到控件树过少时自动补发一张带编号框的轻量 SoM 截图。

---

## 安装

需要 **macOS + Xcode**（真机或模拟器环境）和 Python 3.10+。

```bash
# 1. 从 PyPI 安装 ios-autopilot CLI（推荐用 uv）
uv tool install ios-autopilot

# 或者用 pip 安装（如果只需要真机辅助，可附加 [device] 自动装上 pymobiledevice3）
pip install ios-autopilot
# pip install "ios-autopilot[device]"

# 2. 模拟器加速依赖（强烈推荐，本地开发完全不需要苹果账号）
brew install cameroncooke/axe/axe

# 3. 真机调试依赖（用于 USB 端口转发、开启开发者模式和免签名降级）
uv tool install pymobiledevice3
```

安装完后先跑一遍环境体检：

```bash
iap doctor
```

---

## 1 分钟上手

### 场景 A：本地模拟器开发（免签名、免 Apple ID）

```bash
# 1. 启动一台可用的 iPhone 模拟器，并拉起本地常驻进程（复用 axe serve，速度提升 5 倍）
iap sim boot
iap daemon start

# 2. 打开系统设置，读取裁剪后的可交互控件树
iap open com.apple.Preferences
iap tree -i

# 3. 按文案或缓存编号点击、条件等待、滑动
iap click --label "General" --wait 5
iap wait "About" --timeout 10
iap scroll-to --label "VPN" --click

# 4. 也可以把多步操作合并在一次调用里跑完（支持 wait / wait-gone 简写，并自动汇总每步耗时和截图路径）
iap batch -c 'open com.apple.Preferences; wait "General" --timeout 5; click --label General; snap -o /tmp/general.jpg'

# 5. 用完随时停掉常驻进程（不手动停也会在空闲 30 分钟后自动退出）
iap daemon stop
```

### 场景 B：物理真机调试（第三方 App / 系统应用）

```bash
# 1. 如果真机还没开开发者模式或没挂载 DDI，先初始化
iap prep

# 2. 启动 WDA 后，用 usbmux 转发 8100 端口（不会和 Xcode 抢 RSD 隧道）
pymobiledevice3 usbmux forward 8100 8100

# 3. 像操作模拟器一样使用完全相同的命令（自动应用 WDA 提速参数与幽灵节点过滤）
iap daemon start
iap tree -i
iap click --label "蓝牙"
iap type "搜索关键词" --label "搜索" --clear
```

### 场景 C：自研项目接入 `#if DEBUG` 白盒调试口

按 [`skills/ios-ai-friendly/SKILL.md`](skills/ios-ai-friendly/SKILL.md) 里的模板在 App 里加上约 80 行 `#if DEBUG` 调试口后：

```bash
# 模拟器直接访问 localhost:18282（真机先跑 pymobiledevice3 usbmux forward 18282 18282）
iap bridge ping
iap bridge state
iap bridge route /detail -p id=JPN
iap bridge reset
```

---

## 配套的两套 AI Agent Skill

仓库里直接附带了可直接安装的 Skill 插件（同时兼容 Claude Code / Antigravity / Codex 等支持 Agent Skills 的工具）：

1. **`skills/ios-autopilot/SKILL.md`**：教 AI 优先读控件树、用 `iap daemon` / `iap batch`、用条件等待代替硬写 `sleep`，以及什么时候该切到 `iap bridge` 或 `iap snap --som`。
2. **`skills/ios-ai-friendly/SKILL.md`**：给自研 SwiftUI / UIKit 项目的工程改造指南，内置基于 `Network.framework` 的 `#if DEBUG` 调试口模板、`.accessibilityIdentifier` 规范、模拟器带 App Groups 时的 ad-hoc 签名命令，以及正式包用 `strings` 检查调试代码有没有彻底删干净的脚本。

---

## 常用命令速查

| 命令 | 说明 |
|---|---|
| `iap doctor` | 只读体检：检查 Xcode、AXe、pymobiledevice3、`DevToolsSecurity`、`tunneld`、模拟器、真机、WDA 和 Debug Bridge 状态 |
| `iap devices [--all]` | 列出当前活跃（或全部）模拟器和真机，并标注自动选中的 `(default)` 设备 |
| `iap apps [--filter ...]` | 列出模拟器或真机上已安装 App 的 Bundle ID、名称与版本（支持 `--user-only`） |
| `iap app-info <bundle_id> [--key ...]` | 1 秒内直读真机或模拟器已装 App 的版本号、可执行进程名、签名权限（`get-task-allow`、`AppIdentifierPrefix`）及指定 `Info.plist` 字段（如 `--key LSApplicationQueriesSchemes` 带 0 起始索引） |
| `iap prep` | 物理机显示开发者模式开关并挂载 DDI；模拟器自动开机 |
| `iap tree [-i] [--top-window] [--auto-recover]` | 拉取并裁剪当前页面控件树，过滤纯布局容器、隐藏/屏幕外节点和 SwiftUI 负坐标残影；`--top-window` 会自动跳过 FPS/调试悬浮窗；真机加 `--auto-recover` 可在 WDA 卡死（`wda_wedged`）时自动重启 WDA 并重试一次 |
| `iap observe [-i] [--preset standard\|fast\|agent]` | 拉取控件树；自定义 UIKit 列表若 `-i` 返回 0 个可交互控件则自动回退完整文本树，真正盲区才补轻量 SoM 截图（支持用 `--preset agent` 输出 `540px`/质量 `60` 的小图） |
| `iap click --index/--label/--id/--xy [--guard-ref <id\|path>] [--wait-stable]` | 全量树匹配（不受 120 显示上限截断），支持 `--top-window`、`--strict-top-window`、`--wait`、多命中提示与缓存过期告警；加 `--guard-ref` 可在点击前校验前台 App 与点击位置局部画面防误点（加 `--on-change-out` 保存变化后的画面）；加 `--wait-stable` 可在点击后等画面静止并保存最终帧 |
| `iap type "文字" [--clear]` | 输入英文或中文（模拟器非 ASCII 粘贴后自动校验是否生效，失败会明确告警而非静默成功） |
| `iap swipe up/down/left/right [--duration 350] [--wait-stable]` | 滑动屏幕，也支持 `--from X,Y --to X,Y`、`--duration-ms` / `--duration`（毫秒）以及 `--wait-stable [--roi x,y,w,h] [-o final.jpg]` |
| `iap scroll-to --label "..." [--click]` | 边滚动边全量查树（自动过滤屏幕外缓存行），到底自动停止；带 `--click` 若目标停在顶部状态栏或底部边缘，自动先居中微调再点 |
| `iap wait ["文案" \| --label "..." \| --id "..."] [--gone] \| [--wait-stable]` | 条件轮询等待元素出现或消失，或直接传 `--wait-stable [--roi ...] [--max-ms 850] [--mad-threshold 1.5] [-o final.jpg]` 等待连续两帧画面收敛静止（超时返回退出码 1 和结构化 JSON） |
| `iap snap [--som] [--preset standard\|fast\|agent] [-o/--out/--output path.jpg]` | 截一张轻量 JPEG 图（`agent` 预设为 `540px`/质量 `60`），加 `--som` 自动叠加 `#N` 编号框；若常驻进程已开启后台视频流，直接从内存最新帧取图，省去一次 WDA HTTP 截屏往返 |
| `iap record start/stop/status` / `iap record analyze <mp4>` | 录制设备屏幕（常驻流开启时通过 `ffmpeg` 分流录制并同步做本地异常分析，未开流时自动回退直连 MJPEG 或模拟器 `simctl recordVideo`）；`record analyze` 离线检测转场、单帧闪烁、纯黑帧和纯白帧（不消耗大模型图片 Token） |
| `iap open <bundle_id_or_url> [--cold] [--restart] [--env '<json>'] [--env-file env.json] [--arg ... \| --args-json '[...]']` | 启动指定 App（别名 `iap launch`）或打开 Deep Link；支持通过 `--env` / `--env-file` 注入启动环境变量（同时传入时 `--env` 覆盖文件里的同名项），支持可重复的 `--arg` 或 `--args-json` 传入启动参数；`--restart` 先强杀等待 1 秒再冷启，避开 `devicectl --terminate-existing` 偶发报错 |
| `iap terminate <bundle_id>` | 跨端统一强杀 App（模拟器走 `simctl`，真机走 WDA / `devicectl`） |
| `iap wda start/status [--check]/restart/stop [--mjpeg-port 9100]` | 托管真机 WDA 生命周期（`pkill` 失败自动回退 `devicectl` 清理残留进程 → 拉起 WDA → `usbmux` 同时转发 `8100` 接口端口和 `9100` MJPEG 画面流端口，并自动刷新常驻进程缓存）；`status --check` 在不可达时返回退出码 1 |
| `iap crash ls/latest [--process Name]` | 查看真机崩溃报告，自动区分真实 App Crash 与系统 Jetsam OOM |
| `iap state` / `iap syslog [--process Name \| --bundle-id com.example.app]` | 查看后端层级、前台 App、桥接状态和系统日志；`syslog --bundle-id` 会自动把 Bundle ID 解析成可执行进程名再过滤日志 |
| `iap bridge ping/state/route/reset/call` | 调用 App 内 `#if DEBUG` 本机 HTTP 调试口 |
| `iap sim boot/shutdown/terminate/privacy/container` | 模拟器生命周期、权限一键授权和沙盒路径查询 |
| `iap batch -c "..."` / `-f script.txt` | 单进程批量执行多条命令，支持分号、多行文本、JSON 数组和 `wait "文案"` / `wait-gone "加载中"` 简写；输出自带每步耗时和本次生成的全部截图路径汇总 |
| `iap daemon start [--stream]/status [--check]/restart/reset/stop` / `iap daemon stream start\|stop\|status` | 后台常驻 Unix Socket 进程，复用 `axe serve` 与 WDA 长连接；加 `--stream` 可在后台持续维护低开销内存帧槽供 `snap`、`--wait-stable`、`--guard-ref` 和 `record` 共用；退出时自动清理所有后台流与录制任务 |

---

## 开源协议

MIT License，见 [LICENSE](LICENSE)。
