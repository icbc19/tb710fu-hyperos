# TB710FU 免解锁刷小米澎湃 OS 4

在 **不解锁 Bootloader** 的联想小新 Pad Pro GT（TB710FU，骁龙 8 Gen 3 / SM8650）上，
用官方来源构建并刷入 **小米澎湃 OS 4（HyperOS 4，Android 17，框架来自小米平板 8 yupei）**。

> 本项目的逆向分析、代码和文档主要由 AI 编程助手在作者的指导下完成；
> 作者负责设备操作、方案决策和每一步的实机验证。

> ⚠️ **风险提示**：本项目涉及 9008（EDL）线刷和启动镜像替换，操作失误可能导致设备无法开机、
> 数据丢失或失去保修。设备唯一数据分区（`persist`、`modemst1/2`、`fsg`、`fsc`、`devinfo`、`frp`、
> `keystore`、`ssd`、`secdata`、`uefivarstore`、`cdt`、`ddr`）**任何时候都不要写**，动手前先完整备份。
> 一切后果自负。

## 状态：多台平板真机跑通，欢迎继续测试

除了作者的参考平板，已经有多位测试者在自己的平板上两阶段刷入成功（BL 锁着、`verifiedbootstate=green`、dm-verity 开）：

| 原厂版本 | 报告 | 电脑 |
|---|---|---|
| ZUXOS 1.5.04.495 | 参考平板、#84、#127、#138、#142、#145 | macOS、Windows（原生 Python / 刷机工具包） |
| ZUXOS 1.5.04.470 | #117（另做过一次不清数据升级） | Linux（CachyOS） |
| ZUXOS 1.5.04.519 | #86 | Ubuntu 24.04 |
| ZUXOS 2.5.02.089（Android 17） | #128 的报告者（#130 之后） | Windows 刷机工具包 |

参考平板另外跑通了：`flash --stage upgrade` 不清数据升级；装了 ArmadaOS Freedom 后用 `flash --stage system` 升级，Freedom 不受影响；`restore-stock` 刷回联想原厂。
还没有完整真机记录的：`restore`（写回自己的备份）。已知问题和功能清单见 #11。
别的原厂版本、别的电脑还欢迎继续测，步骤见 **[docs/testing.md](docs/testing.md)**，
结果用 [刷机报告](https://github.com/lich-wang/tb710fu-hyperos/issues/new?template=flash-report.yml) 提交（成功、失败、只跑到 `check` 都有用）。

电脑：macOS、Linux；Windows 用下面的刷机工具包。

> **不想自己装环境**：用 Windows / macOS 刷机工具包（[Releases](https://github.com/lich-wang/tb710fu-hyperos/releases) 下载，说明见 [kit/README.md](kit/README.md)）。
> 解压后双击启动脚本，文字界面里按菜单：环境检查自动下载全部依赖 → 自动下载小米官方包 → 备份 → 本机构建 → 进 9008 刷入
> （安卓里打开 USB 调试即可自动进 9008）。真正干活的仍是本仓库的 `tools/tb710fu.py`，检查和确认步骤一样。

> **推荐用 AI Agent 来做**：让一个能执行命令的 AI 编程 Agent 先读 [`AGENT.md`](AGENT.md)。
> 它只用仓库里的脚本，遇到问题不刷机，整理好报告给你看过后用 `gh` 提 issue；进 9008、写入前的确认都由你来做。

已知限制（和小米平板 8 的硬件差异决定，无法解决）：
- 小米"查找设备"、超级小爱专家模式依赖小米专有 TEE/安全芯片。开机向导里**不要登录小米账号、不要打开查找设备**。
- 小米"手写笔"设置页只认小米笔；联想笔的按键映射已加进系统。

## 原理一览

```
ABL（未解锁，信任 AOSP testkey）
 ├─ boot / init_boot / dtbo / vendor_boot = 联想原厂组件（vendor_boot 的 fstab 补 EROFS 条目），按设备的回滚索引用 testkey 重签
 ├─ vbmeta / vbmeta_system = testkey 重新签名，链到各分区的 verity
 └─ super = 小米 yupei 官方 system / system_ext / product  +  联想原厂 vendor / odm / *_dlkm
```

- **为什么锁 BL 也能刷**：这台机器的 ABL 信任 AOSP 公开测试密钥（`testkey_rsa4096`）。`check` 会确认你的平板是不是这样。
  详见 [docs/boot-chain.md](docs/boot-chain.md)。
- **联想 vendor 跑小米框架需要补什么**：兼容性检查、差异清单、小米 HAL，见 [docs/porting.md](docs/porting.md)。
- **全用官方来源**：联想组件从你自己的平板备份读（或联想官方 9008 包），小米组件来自小米官方 OTA；
  刷机包在你自己的电脑上构建，只属于你这台平板（绑定芯片序列号、当前槽、回滚索引）。仓库不分发系统镜像（只带了两个联想的小文件：9008 加载器和原厂 495 平板要换用的 CN 279 abl，见 [tools/THIRD_PARTY.md](tools/THIRD_PARTY.md)）。

## 下载

本仓库只有脚本和少量必需的文件；系统镜像要你自己从官方下载。

| 要下载的 | 什么时候要 | 地址 | 大小 / 校验 |
|---|---|---|---|
| 小米平板 8（yupei）官方全量 OTA **OS4.0.12.0.XPZCNXM**（推荐） | 必需 | `https://bkt-sgp-miui-ota-update-alisgp.oss-ap-southeast-1.aliyuncs.com/OS4.0.12.0.XPZCNXM/yupei-ota_full-OS4.0.12.0.XPZCNXM-user-17.0-e8fb5f8e57.zip` | 10049353444 字节；md5 前 10 位 `e8fb5f8e57` |
| 小米 yupei 官方全量 OTA OS4.0.5.0.XPZCNXM | 可选（旧版本） | `https://bkt-sgp-miui-ota-update-alisgp.oss-ap-southeast-1.aliyuncs.com/OS4.0.5.0.XPZCNXM/yupei-ota_full-OS4.0.5.0.XPZCNXM-user-17.0-4fe489f542.zip` | 9922261403 字节；md5 前 10 位 `4fe489f542` |
| 联想官方原厂 ZUXOS 1.5.04.495 线刷包 | 只有 `restore-stock`（刷回联想原厂）要 | `https://zsk-cdn.lenovows.com/%E7%9F%A5%E8%AF%86%E5%BA%93/Flash_tool_image/TB710_ZUXOS_1.5.04.495_Tool.7z` | 10156610508 字节；sha256 `d225179fd0f40094085e15402b686d7b2203e9d3ef793c5e264417af7e4e27ae`；**有解压密码，本仓库不提供** |

- 大文件建议 `aria2c -c -x 16 -s 16 <地址>`（可断点续传）；小米包放到 `work/`，`doctor --verify-downloads` 会核对大小和 md5。
- 不用另外下载：9008 加载器、原厂 495 平板要换的 CN 279 abl、AOSP 工具和测试密钥都在仓库里（见 [tools/THIRD_PARTY.md](tools/THIRD_PARTY.md)）；
  联想原厂组件从你自己平板的备份读。平板已经刷过别的系统、备份里没有原厂组件时，才要联想国行官方 9008 包（地址见 [docs/boot-chain.md](docs/boot-chain.md)）。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/testing.md](docs/testing.md) | **真机测试指南**：准备、环境检查、构建、刷入、报告 |
| [AGENT.md](AGENT.md) | 给 AI Agent 的规程：只用仓库脚本、遇到问题不刷机、用 `gh` 提 issue |
| [docs/boot-chain.md](docs/boot-chain.md) | 锁 BL 启动原理、AVB/防回滚、备份、启动链、刷机包、刷入与写回、9008、900E |
| [docs/porting.md](docs/porting.md) | 联想原厂 vendor 跑小米框架：兼容性检查、差异清单、小米 HAL、lwky |
| [hyperos/README.md](hyperos/README.md) | 笔键映射、USB 网络共享（NCM）overlay |

## 仓库结构

```
tools/          tb710fu.py + tb/：doctor 环境检查、check 是否信任测试密钥、abl 原厂 495 替换用的 CN 279 abl、backup 9008 完整备份、pull 取联想组件、
                import 导入小米 OTA、vendor / framework 构建、bootchain 启动链与签名、package 刷机包、
                flash / restore 9008 写入与写回、restore-stock 恢复联想官方原厂（restore 用不了时；同样要完整备份）、report 刷机报告信息
                make_super.py、erofs_meta.py（构建用到）、lp_unpack.py、research/（研究脚本）、ci/、mac/displaymode.swift
kit/            Windows / macOS 刷机工具包（文字界面、环境检查与下载、构建、进 9008；toolchain/ 是依赖的构建和发布脚本）
hyperos/        笔按键映射、NCM overlay 源码
extras/         Mac 无线副屏色彩测量与描述文件
docs/           文档
AGENT.md        给 AI Agent 的规程
work/           （不入库）你自己设备的备份、底包、构建产物
```

## 相关项目

- 想在这台平板上跑 Linux / Steam：见 [ArmadaOS Freedom](https://github.com/ArmadaOS-Freedom/armadaos-freedom)。
- 本仓库前身 [tb710fu-hyperos-steamos](https://github.com/lich-wang/tb710fu-hyperos-steamos)（HyperOS 4 + SteamOS 双系统，已归档）。

## 许可

GPL-2.0，见 [LICENSE](LICENSE)。本仓库不含小米、联想或高通的系统镜像；只原样带了两个联想的二进制：9008 加载器 `firmware/lenovo-zuxos-495/xbl_s_devprg_ns.melf` 和 CN 17.0.04.279 的 `firmware/lenovo-cn-279/abl.elf`（不在 GPL 范围内，见 [tools/THIRD_PARTY.md](tools/THIRD_PARTY.md)）。
