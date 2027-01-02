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
| **`xcrun simctl`** | Xcode 自带的模拟器官方命令行工具，用来开关模拟器、装卸 App、截屏、查看 App 沙盒目录，以及预先授予/重置模拟器支持的 10 项隐私权限（`location`、`location-always`、`photos`、`photos-add`、`microphone`、`contacts`、`calendar`、`reminders`、`motion`、`siri`；注：`camera` 和 `notifications` 在 Xcode 27.2 上实测会报 `Failed to create TCC authorization record`，且改权限可能杀掉运行中的 App，必须在 `iap open` 前执行）。 |
| **`pymobiledevice3`** | 纯 Python 写的“iOS 版 `adb`”。支持 iOS 17+ 新的加密调试通道（`tunneld`），可以做 USB 端口转发、安装 App、开启隐藏的开发者模式、挂载开发者镜像（DDI），在同 Python 环境安装后还能通过苹果底层 **`IndigoHID`** 通道给真机直接发原生触摸事件（~60ms，不需要来回切桌面），没装 WDA 时也能直接截屏和点按。 |
| **Debug 调试口（白盒）** | 如果 App 是你自己写的，可以在代码里加一段用 `#if DEBUG ... #endif` 包裹的 80 行 Swift 代码（直接用系统自带的 `Network.framework`，正式打包时编译器会自动删干净），监听本机 `127.0.0.1:18282`。这样 AI 可以 ~10ms 直接读出页面内部状态，或者一步跳到目标页面。 |
| **SoM（Set-of-Mark）** | 遇到读不到控件树的页面时，把截图压缩成几十 KB 的 JPEG，并在可点位置画上 `#1`、`#2` 编号框，让大模型直接说“点 `#3`”而不是猜像素坐标。 |
| **状态令牌（`--state st_...`）** | `tree` 和 `observe` 返回的页面版本号标记。点击或输入时带上它，工具会在按下前做两层检查，防止画面已经跳转或弹出新窗口导致误点。 |
| **`.ips` 崩溃日志** | iOS 真机和本地模拟器记录 App 闪退或内存超限（Jetsam OOM）的 JSON 格式报告文件（模拟器保存在 Mac 的 `~/Library/Logs/DiagnosticReports/`）。 |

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
  - **S1（有源码）**：直连 App 内 `#if DEBUG` 本机调试口（`127.0.0.1:18282`，免端口转发） + `AXe serve` 常驻读树/点按 + `xcrun simctl`（启动前预设支持的隐私权限/看沙盒）。
  - **S2（常规模拟器）**：常驻 `AXe serve` + `simctl`（完整控件树、点击、中英文输入、滑动）。
  - **S3（未装 `AXe` 时自动降级）**：退回 `xcrun simctl io screenshot` 截屏兜底，并提示一键安装 `AXe`。
- **真机调试（物理 iPhone / iPad）**
  - **L1（自研 Debug 包）**：`iap bridge` 自动托管 USB 端口转发直连 `18282` 调试口（如果本机 `18282` 已被模拟器占了，会自动分配 `18283..18299` 中的空闲端口，不用手动跑 `usbmux forward`）+ 调优 WDA。
  - **L2（无源码第三方 App）**：调优 WDA（自动开启 `waitForIdleTimeout=0` + `/source?excluded_attributes=visible`，自动过滤 SwiftUI 跳转后残留的 `x < 0` 屏幕外残影节点；WDA 会话失效或长连接断开时自动重建并重放请求；遇到视频流或持续动画把 WDA 拖慢超时后，会进入短冷却期让截图直接走高速系统通道，避免继续卡死）。如果同 Python 环境装了 `pymobiledevice3` 且 `tunneld` 在运行，真机坐标点按和滑动会自动走持久 `IndigoHID` 混合通道（~60ms），多台真机可用 `iap wda start --port auto` 自动分配互不冲突的本地端口。
  - **L3（没配证书或 7 天签名过期时自动降级）**：自动退回 `pymobiledevice3` 的 CoreDevice 通道，不需要苹果开发者签名即可截屏（~150ms）和坐标点击/拖拽（~61ms），同时提示恢复 WDA 的具体步骤。
  - **L4（游戏 / WebView / 自绘画面）**：`iap observe` 检测到控件树过少时自动补发一张带编号框的轻量 SoM 截图。

---

## 安装

需要 **macOS + Xcode**（真机或模拟器环境）和 Python 3.10+。

```bash
# 1. 从 PyPI 安装 ios-autopilot CLI（推荐用 uv）
uv tool install ios-autopilot

# 或者用 pip 安装（真机调试建议加上 [device]，把 pymobiledevice3 装在同一个 Python 环境里以启用真机 ~60ms IndigoHID 触摸）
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

# 2. 用托管命令拉起真机 WDA 并自动转发 8100 接口 + 9100 画面流端口（多台真机可加 --port auto）
iap wda start

# 3. 像操作模拟器一样使用完全相同的命令（自动应用 WDA 提速参数、IndigoHID 混合触摸与幽灵节点过滤）
iap daemon start --stream
iap tree -i
iap click --label "蓝牙"
iap type "搜索关键词" --label "搜索" --clear
```

### 场景 C：自研项目接入 `#if DEBUG` 白盒调试口

按 [`skills/ios-ai-friendly/SKILL.md`](skills/ios-ai-friendly/SKILL.md) 里的模板在 App 里加上约 80 行 `#if DEBUG` 调试口后：

```bash
# 模拟器直接访问 localhost:18282；物理真机无需手动跑 usbmux forward，iap bridge 会自动建立并复用 USB 转发（18282 被模拟器占用时自动选 18283..18299）
iap bridge ping
iap bridge state
iap bridge route /detail -p id=JPN
iap bridge reset
```

---

## v0.8 可靠性与安全能力

除了把单步操作做快，v0.8 重点解决了 AI 长时间无人值守操控手机时最容易踩的 8 类工程问题：

1. **多会话隔离、多线程常驻与断连保护（`protocol: 2`）**
   - 多个子 Agent 并行运行时，各自传 `-S <名称>`（或 `--session <名称>`）就能隔离常驻进程 Socket、控件缓存、参考帧元数据和录屏文件，同时按设备 UDID 保留硬件互斥锁，防止互相抢占。
   - 常驻服务改用多线程处理请求，并引入两阶段 `protocol: 2` 握手机制：执行写入动作（点按、输入、滑动等）前先回一条“已开始执行”确认；如果中途超时断连，客户端不再误判为“没执行”去盲目重试，而是明确返回 `uncertain_action_outcome`（退出码 `2`），避免重复提交订单或表单。
2. **三套坐标系显式声明（`--space`）**
   - AI 经常从 `540px` 压缩截图里读出像素坐标，直接当成 iOS 逻辑点（例如 `393×852 pt`）传给点击命令，导致次次点偏。
   - 现在 `snap` 和 `observe` 会在输出里同时标出图片像素尺寸和设备逻辑点尺寸；`click --xy`、`type --xy`、`swipe --from/--to` 均支持 `--space points`（默认逻辑点）、`--space capture`（压缩截图坐标，自动换算）和 `--space pixels`（设备原生物理像素）。
3. **两层页面状态校验（`--state <state_id>`）**
   - `tree` 和 `observe` 每次输出都会附带一个状态令牌 `[state=st_...]`。在 `click` / `type` / `swipe` 上带上 `--state st_...` 后，真正按下前会走两层检查：
     - **第一层（Tier-A，`<1ms`）**：直接比对后台内存帧的方向、帧编号和点击位置周围画面的变化，没动就直接放行，不额外拉控件树。
     - **第二层（Tier-B，按需拉树）**：发现画面变了才拉一次最新控件树——前台切走或弹出新弹窗就直接拦截（`stale_state_ref` / `blocked_by_new_window`）；如果只是目标控件轻微移动了一点，自动跟着新坐标点下去。
4. **真机混合触摸、自动端口分配与免手动 Bridge 转发**
   - 在同一个 Python 环境中安装 `pymobiledevice3` 并开启 `tunneld` 后，真机坐标点按和滑动自动走持久 `IndigoHID` 通道（~60ms），不再反复触发桌面切屏。
   - `iap wda start --port auto` 可自动挑空闲端口，方便同时连多台真机；`iap bridge` 在真机上自动拉起并复用 USB 转发，本机 `18282` 被模拟器占了会自动切到 `18283..18299`。
5. **录屏离线标注轨迹与拦截红框（`record start --annotate`）**
   - 录屏时加上 `--annotate`，直播推流链路不加额外锁，调用 `iap record stop` 后在离线阶段把每次点击/滑动轨迹、以及被安全策略或状态锁拦下的动作画成醒目的红色警示框烧录进 MP4，方便事后复盘。
6. **批量脚本结构化回退与安全硬中止（`batch`）**
   - JSON 格式的批量步骤支持写 `"fallbacks"` 备选命令数组，普通定位失败（例如找不到 `--id`）时自动改用备选方案（例如改按 `--label` 点击）。
   - 一旦命中安全护栏、权限策略、状态过期或断连存疑（如 `guard_*`、`stale_state_ref`、`blocked_by_*`、`uncertain_action_outcome`、`device_busy`、`wda_wedged`、`coordinate_out_of_bounds`），立刻硬中止整批任务，绝不执行 `fallbacks` 也不受 `--continue-on-error` 影响。
7. **模拟器 `.ips` 崩溃排查与四维完工回执（`iap verify`）**
   - `iap crash ls` / `latest` 现在同时支持物理真机和本地模拟器（读取 macOS `~/Library/Logs/DiagnosticReports/` 里的 `.ips` 报告）。
   - 跑完一条测试流程后，用 `iap verify --bundle-id <id> [--since-state st_...]`（或在批量执行时直接加 `iap batch --verify-app <id>`）一次拿到四维验收结果：当前界面与前台状态、App 进程 PID 是否存活、期间有没有新增 `.ips` 闪退或内存超限报告、以及画面是否出现异常黑屏/白屏。
8. **常驻进程不可篡改策略围栏（`--policy policy.json`）**
   - 启动常驻进程时传 `iap daemon start --stream --policy policy.json`，策略由宿主启动时一次性锁死，后续客户端命令行参数或 `IAP_POLICY*` 环境变量都改不动。
   - 支持配置 `allow_apps`（仅允许操作的 App 白名单）、`readonly_apps`（只准读界面不准点击/输入）和 `block_labels`（禁止触发高危按钮文案，如“删除”“确认支付”——就算 AI 绕开文案改传裸坐标 `--xy`，服务端也会先反查该坐标下的控件标签再决定放行还是拦截）。

---

## 配套的两套 AI Agent Skill

仓库里直接附带了可直接安装的 Skill 插件（同时兼容 Claude Code / Antigravity / Codex 等支持 Agent Skills 的工具）：

1. **`skills/ios-autopilot/SKILL.md`**：教 AI 优先读控件树、用 `iap daemon` / `iap batch`、用条件等待代替硬写 `sleep`，以及什么时候该切到 `iap bridge` 或 `iap snap --som`。
2. **`skills/ios-ai-friendly/SKILL.md`**：给自研 SwiftUI / UIKit 项目的工程改造指南，内置基于 `Network.framework` 的 `#if DEBUG` 调试口模板、`.accessibilityIdentifier` 规范、模拟器带 App Groups 时的 ad-hoc 签名命令，以及正式包用 `strings` 检查调试代码有没有彻底删干净的脚本。

---

## 常用命令速查

| 命令 | 说明 |
|---|---|
| `iap [-S/--session <name>] ...` | 全局会话隔离参数：把常驻进程 Socket、控件缓存、参考帧和录屏按会话名分开，方便多个子 Agent 并行，同时保留按 UDID 的设备互斥锁 |
| `iap doctor` | 只读体检：检查 Xcode、AXe、`pymobiledevice3`（含同环境 `IndigoHID` 可用性）、`DevToolsSecurity`、`tunneld`、模拟器、真机、WDA 和 Debug Bridge 状态 |
| `iap devices [--all]` | 列出当前活跃（或全部）模拟器和真机，并标注自动选中的 `(default)` 设备 |
| `iap apps [--filter ...]` | 列出模拟器或真机上已安装 App 的 Bundle ID、名称与版本（支持 `--user-only`） |
| `iap app-info <bundle_id> [--key ...]` | 1 秒内直读真机或模拟器已装 App 的版本号、可执行进程名、签名权限（`get-task-allow`、`AppIdentifierPrefix`）及指定 `Info.plist` 字段（如 `--key LSApplicationQueriesSchemes` 带 0 起始索引） |
| `iap prep` | 物理机显示开发者模式开关并挂载 DDI；模拟器自动开机 |
| `iap tree [-i] [--top-window] [--auto-recover]` | 拉取并裁剪当前页面控件树并输出 `[state=st_...]` 状态令牌，过滤纯布局容器、隐藏/屏幕外节点和 SwiftUI 负坐标残影；`--top-window` 会自动跳过 FPS/调试悬浮窗；真机加 `--auto-recover` 可在 WDA 卡死（`wda_wedged`）时自动重启 WDA 并重试一次 |
| `iap observe [-i] [--preset standard\|fast\|agent]` | 拉取控件树（带 `[state=st_...]`）；自定义 UIKit 列表若 `-i` 返回 0 个可交互控件则自动回退完整文本树，真正盲区才补轻量 SoM 截图（`--preset agent` 输出 `540px`/质量 `60` 小图，并附带图片像素与设备逻辑点双坐标提示） |
| `iap click --index/--label/--id/--xy [--space points\|capture\|pixels] [--state st_...] [--guard-ref <id\|path>] [--wait-stable]` | 全量树匹配（不受 120 显示上限截断），支持 `--top-window`、`--strict-top-window`、`--wait`、多命中提示与缓存过期告警；`--space capture` 可直接传截图里的像素坐标；`--state` 做两层页面状态校验；`--guard-ref` 在锁内校验前台 App 与局部画面防误点（配 `--on-change-out` 保存变化图）；`--wait-stable` 等待画面静止并保存最终帧 |
| `iap type "文字" [--clear] [--space ...] [--state st_...]` | 输入英文或中文（模拟器非 ASCII 粘贴后自动校验是否生效，失败会明确告警而非静默成功）；支持 `--space`、`--state` 和 `--guard-ref` |
| `iap swipe up/down/left/right [--from X,Y --to X,Y] [--space ...] [--state st_...] [--duration 350] [--wait-stable]` | 滑动屏幕，支持 `--space [points\|capture\|pixels]`、`--state` 状态校验、`--duration-ms` / `--duration`（毫秒）以及 `--wait-stable [--roi x,y,w,h] [-o final.jpg]` |
| `iap scroll-to --label "..." [--click]` | 边滚动边全量查树（自动过滤屏幕外缓存行），到底自动停止；带 `--click` 若目标停在顶部状态栏或底部边缘，自动先居中微调再点 |
| `iap wait ["文案" \| --label "..." \| --id "..."] [--gone] \| [--wait-stable]` | 条件轮询等待元素出现或消失，或直接传 `--wait-stable [--roi ...] [--max-ms 850] [--mad-threshold 1.5] [-o final.jpg]` 等待连续两帧画面收敛静止（超时返回退出码 1 和结构化 JSON） |
| `iap snap [--som] [--preset standard\|fast\|agent] [-o/--out/--output path.jpg]` | 截一张轻量 JPEG 图（`agent` 预设为 `540px`/质量 `60`，并打印图片像素与设备逻辑点双坐标提示），加 `--som` 自动叠加 `#N` 编号框；常驻进程已开后台视频流时直接从内存最新帧取图 |
| `iap record start [--annotate] / stop / status` / `iap record analyze <mp4>` | 录制设备屏幕（常驻流开启时通过 `ffmpeg` 分流录制，未开流时回退直连 MJPEG 或模拟器 `simctl recordVideo`）；加 `--annotate` 可在停止录屏后离线把操作轨迹和被拦下的动作红框画进 MP4；`record analyze` 离线检测转场、单帧闪烁、纯黑帧和纯白帧（不消耗大模型图片 Token） |
| `iap open <bundle_id_or_url> [--cold] [--restart] [--env '<json>'] [--env-file env.json] [--arg ... \| --args-json '[...]']` | 启动指定 App（别名 `iap launch`）或打开 Deep Link；支持 `--env` / `--env-file` 注入启动环境变量（同时传入时 `--env` 覆盖文件里的同名项），支持可重复的 `--arg` 或 `--args-json` 传入启动参数；`--restart` 先强杀等待 1 秒再冷启，避开 `devicectl --terminate-existing` 偶发报错 |
| `iap terminate <bundle_id>` | 跨端统一强杀 App（模拟器走 `simctl`，真机走 WDA / `devicectl`） |
| `iap wda start/status [--check]/restart/stop [--port auto\|8100] [--mjpeg-port 9100]` | 托管真机 WDA 生命周期（自动清理残留进程 → 拉起 WDA → `usbmux` 转发接口和 `9100` MJPEG 画面流端口，并刷新常驻进程缓存）；多台真机可传 `--port auto` 自动分配空闲端口；`status --check` 不可达时返回退出码 1 |
| `iap crash ls/latest [--process Name]` | 查看真机和本地模拟器（`~/Library/Logs/DiagnosticReports/*.ips`）的崩溃报告，自动区分真实 App Crash 与系统 Jetsam OOM |
| `iap verify --bundle-id <id> [--since-state st_...]` | 生成四维完工回执：检查界面与前台状态、App 进程 PID 是否存活、期间是否有新增 `.ips` 崩溃/Jetsam 报告，以及视觉画面健康度 |
| `iap state` / `iap syslog [--process Name \| --bundle-id com.example.app]` | 查看后端层级、前台 App、桥接状态和系统日志；`syslog --bundle-id` 会自动把 Bundle ID 解析成可执行进程名再过滤日志 |
| `iap bridge ping/state/route/reset/call` | 调用 App 内 `#if DEBUG` 本机 HTTP 调试口（真机自动托管 USB 转发，本机 `18282` 被占用时自动选 `18283..18299`） |
| `iap sim boot/shutdown/terminate/privacy/container` | 模拟器生命周期、沙盒路径查询和权限预设（`privacy` 支持 10 项服务：`location`、`location-always`、`photos`、`photos-add`、`microphone`、`contacts`、`calendar`、`reminders`、`motion`、`siri`，不含 `camera`/`notifications`，且须在 `iap open` 前执行） |
| `iap batch -c "..."` / `-f script.txt` `[--verify-app <bundle_id>]` | 单进程批量执行多条命令，支持分号、多行文本、JSON 步骤（含 `"fallbacks"` 备选回退）和 `wait` / `wait-gone` 简写；遇到安全护栏、策略拦截或断连存疑立即硬中止；传 `--verify-app` 在收尾自动执行四维校验 |
| `iap daemon start [--stream] [--policy policy.json] / status [--check] / restart / reset / stop` / `iap daemon stream start\|stop\|status` | 多线程常驻 Unix Socket 进程（支持 `protocol: 2` 断连保护，断连存疑返回 `uncertain_action_outcome` 与退出码 2），复用 `axe serve` 与 WDA 长连接；`--stream` 维护后台内存帧槽；`--policy` 在宿主端不可篡改地锁死 `allow_apps` / `readonly_apps` / `block_labels`（含 `--xy` 反查拦截） |

---

## 开源协议

MIT License，见 [LICENSE](LICENSE)。
