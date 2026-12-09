# Windows / macOS 刷机工具包

给不想自己装环境的用户：从 [Releases](https://github.com/lich-wang/tb710fu-hyperos/releases) 下载，解压后双击启动脚本，
在文字界面里按菜单一步步做。每个版本有三种包：

| 包 | 大小 | 内容 |
|---|---|---|
| `TB710FU-flashkit-<版本>-windows-x64.zip`（推荐） | 约 210 MB | 代码 + 运行时 + Cygwin 工具链 + JRE + apktool + Zadig，都已解压好 |
| `TB710FU-flashkit-<版本>-macos-arm64.zip`（推荐） | 约 120 MB | 代码 + 运行时 + 工具链 + JRE + apktool + 7-Zip，都已解压好 |
| `TB710FU-flashkit-<版本>.zip` | 约 2 MB | 只有代码，运行时和依赖在第一次运行 / 环境检查时下载 |

完整包里没有的只有 Google 的 platform-tools（adb）和 build-tools（zipalign、apksigner）：它们的许可不允许转发，
环境检查时从 Google 下载，连不上自动换腾讯云镜像。小米、联想的系统包也不在包里（小米包由工具自动下载）。

| 平台 | 启动 | 要求 |
|---|---|---|
| Windows | `flash-windows.cmd` | Windows 10 / 11，64 位 x86；放在 NTFS 盘，空出约 130 GB；路径里不能有 `!` |
| macOS | `flash-mac.command`（第一次如果被拦：右键 → 打开） | Apple 芯片；空出约 130 GB；路径里不能有 `!` |

两个平台是同一个界面、同一套流程：

1. **e 环境检查**：按 [`deps.json`](deps.json) 下载、核对全部依赖（第一次约 300 MB），之后检查构建环境里的工具。
2. **x 下载小米官方包**：仓库验证过的最新 yupei 全量包（约 10 GB，aria2c 多线程、断点续传，下完核对大小和 md5）。
3. **1 检查平板** 和 **b 完整备份**：平板进 9008（下面），都是只读。检查生成设备档案（启动链按它的回滚索引和公钥签），
   备份约 15 分钟、25 GB（构建要用平板自己的联想组件，写入也要求有这份备份）。
4. **m 构建刷机包**：`pull` → `import` → `vendor` → `framework`（带 / 不带查找设备）→ `bootchain` ×2 → `package`，
   macOS 约 5 分钟、Windows 约 30 分钟，不用连平板；开始前要有 80 GB 空闲（下载的小米包和备份之外）；
   中途失败可以从失败的那一步接着做。
5. **刷入**：按平板现状选（装着 Freedom 选 2 / 3 / 4；没装选 6 → 开机向导 → 7；以后升级选 5）。
   每项都先问 **d 演练**（检查全部做完、打印写入计划，不写）还是 **w 正式写入**（工具列出计划，要输入确认词才写）。

真正干活的都是本仓库的 [`tools/tb710fu.py`](../tools/tb710fu.py)，检查、计划、确认和读回全部照旧；
工具包只多做一件事：刷机包只核对型号（9008 里的 HWID 和联想 OEM 公钥哈希 = TB710FU），不绑定构建它的那台平板。
当前槽仍须和刷机包一致。

## 进 9008

- **自动**：平板开机进安卓，打开 USB 调试，插线，在平板上点“允许”。需要 9008 时工具先确认安卓报的型号是 TB710FU，
  发 `adb reboot edl`（和 ArmadaOS Freedom 安装器一样，不需要 root），等 9008 出现，并核对它和刚才的安卓是同一颗芯片。
- **手动**：平板关机（或拔线后长按电源 15–20 秒），按住音量+，插上 USB 线（只按音量+）。

进去后界面显示“平板已进入 9008 模式”。这时**屏幕是黑的，这是正常的**，不要拔线、不要按电源键。
Windows 第一次进 9008 时会提示用 Zadig 把驱动换成 WinUSB（每台电脑一次，环境检查已下载 Zadig）。

## 依赖从哪来（都不进仓库）

| 依赖 | 来源 |
|---|---|
| 运行时：Python 3.12 + edl（bkerler/edl 1cda1a6，依赖按 [`toolchain/requirements-edl.txt`](toolchain/requirements-edl.txt) 的哈希安装）；aria2c（macOS 自己编译、带 libusb；Windows 用 aria2 官方原生版） | 本仓库 Release（CI 用 [`toolchain/runtime-build.py`](toolchain/runtime-build.py) 构建），启动脚本第一次运行时用 curl 下载 |
| 构建工具：e2fsprogs 1.47.4、erofs-utils 1.9.4、lz4 1.10.0、zstd 1.5.7 | 本仓库 Release：macOS 原生（[`toolchain/macos-build.sh`](toolchain/macos-build.sh)），Windows 为 Cygwin 编译（[`toolchain/cygwin-build.sh`](toolchain/cygwin-build.sh)，连同 Cygwin 运行库、Cygwin Python、openssl、p7zip，见 [`toolchain/cygwin-package.sh`](toolchain/cygwin-package.sh)）；源码地址和 sha256 见 [`toolchain/sources.txt`](toolchain/sources.txt) |
| JRE（Temurin 21）、apktool 3.0.3、7-Zip（macOS）、Zadig 2.9（Windows） | 各自官方地址，固定版本和 sha256 见 [`deps.json`](deps.json)；完整包里已预先放好 |
| adb（Platform-Tools 37.0.1）、zipalign / apksigner（Build-Tools 36） | Google 官方地址，备用腾讯云镜像（[`deps.json`](deps.json) 的 `mirrors`）；许可不允许转发，只在环境检查时下载 |
| 小米 yupei 官方全量包 | 小米官方 OTA 地址（`tools/tb/doctor.py` 的 `XIAOMI`） |
| 联想组件 | 平板自己的完整备份（`pull`）；恢复联想原厂时用户自己提供联想官方包 |

Windows 上的构建步骤在 Cygwin 里跑（Cygwin 的 Python 运行 `tb710fu.py`，和 Cygwin 编译的 `fsck.erofs` / `mkfs.erofs`
用同一套文件系统语义：符号链接、文件名、长路径），不需要管理员权限；9008 和刷入仍是原生 Windows（WinUSB）。

## 代码结构

| 文件 | 作用 |
|---|---|
| [`platform_layer.py`](platform_layer.py) | 平台中间层：Windows / macOS 的全部差异（依赖位置、构建步骤怎么跑、终端与逐键读取、9008 驱动） |
| [`device.py`](device.py) | 平板状态（没连接 / 安卓 / 9008 / 900E）和自动进 9008 |
| [`tui.py`](tui.py) | 文字界面（ANSI 绘制，两个平台一样） |
| [`app.py`](app.py) | 流程：菜单、环境检查、下载、构建、刷入 |
| [`envcheck.py`](envcheck.py) | 按 `deps.json` 下载、核对、解压；所有下载都用运行时里的 aria2c（启动脚本第一次拉运行时用系统 curl） |
| [`buildcheck.py`](buildcheck.py) | 在构建环境里检查工具是否齐全 |
| [`superpatch.py`](superpatch.py) | 预构建刷机包里 super_nofind 的块补丁（只在随包附带刷机包时用） |
| [`toolchain/`](toolchain/) | 依赖的构建与发布脚本（[`../.github/workflows/kit-release.yml`](../.github/workflows/kit-release.yml) 调用） |

发布：推送语义化版本标签 `v<主>.<次>.<修订>`（例如 `v0.0.1`），`kit-release` 工作流在 macOS / Windows runner 上构建资产，组装工具包并创建 Release。
