# 联想原厂 vendor 跑小米框架：需要补什么（#5 研究结论）

> 2026-11-11。比较对象：
> - **联想原厂**：CN ZUI 17.5.04.414 官方 9008 包里的 vendor、odm、vendor_dlkm、system_dlkm，用 `tb710fu.py pull --package` 取出；
> - **移植包**：酷安 HyperOS 3.0.305 移植包的 vendor、odm、dlkm，也就是现在 HyperOS 4 方案里用的那份；
> - **yupei**：小米平板 8 `OS4.0.5.0.XPZCNXM` 官方包里的 system、system_ext、product、mi_ext、vendor、odm，用 `tb710fu.py import` 取出。
>
> 方法：在 Linux 上只读挂载，用 `tools/research/` 里的脚本比较（用法见各脚本开头）。下面凡是没在真机上验证过的，都标明了"推测"或"待真机"。

## 结论

1. **联想原厂 vendor 和小米 Android 17 框架在离线检查上是兼容的**：
   - VINTF：原厂 vendor 的 target-level 是 8，它的 29 个 `android.*` HAL 版本都在框架 FCM 8 的允许范围内；
   - SELinux：原厂 vendor 的策略和 yupei 框架的策略直接编译通过，**不需要** `hyperos/sepolicy_compat.cil`；
   - VNDK：vendor API 是 34，SELinux 版本 34.0；yupei 框架带有 `com.android.vndk.v34.apex` 和 `mapping/34.0.cil`；
   - 例外：小米 system 的 `media.settings.xml=/vendor/etc/media_profiles_vendor.xml` 指向的文件，联想原厂 vendor 里没有（只有 `media_profiles.xml` 等），zygote 会因此 abort，所以这一行仍然要注掉（#7）。
2. **移植包的 vendor 就是联想原厂 vendor**，底子是 1.5.04.428：
   - 3645 个文件里有 3566 个和 414 原厂逐字节相同，原厂的文件一个没少；
   - 改动只有几十个文件（见下面"差异清单"）。
3. 移植包里的小米 HAL 二进制**来源不明**：
   - 它们和 yupei 的不同，版本和接口倒是一样；
   - vendor 被改成了 `Xiaomi/mivendor_pad8650_cn … OS3.0.301.0.WOYCNXM`，odm 来自 piano（`OS3.0.305.0.WPWCNXM`）。
   - 按"只用官方来源"的原则，**不用它们**。
4. 如果需要小米 HAL，可以从 yupei 官方 vendor 取，依赖库都找得到。但其中 4 个服务用到了比 VNDK v34 更新的 libc++ 符号，要连同 yupei 的 `libc++.so` 一起改名带上（见"小米 HAL"一节）。**先做一个不带任何小米 HAL 的构建，上真机看缺了什么，再按需加**。

## 兼容性检查（离线）

| 检查 | 结果 | 怎么查 |
|---|---|---|
| vendor target-level | 8（`vendor/etc/vintf/manifest_pineapple.xml`，SM8650 的 SKU） | `vintf_check.py mnt len_ xm_ pineapple`，第 1 项 |
| 框架支持的 FCM | 7、8、202404、202504、202604 | 同一条命令，第 1 项（`xm_system/system/etc/vintf/compatibility_matrix.*.xml`） |
| 原厂 vendor 的 `android.*` HAL 版本是否被 FCM 8 接受 | 29/29 | 同一条命令，第 2 项 |
| 原厂 vendor 的设备兼容性矩阵要求的框架服务 | 缺 HIDL 的 `android.frameworks.sensorservice@1.0`、`android.hidl.memory`（Android 17 已去掉 HIDL 版本）；开机时 libvintf 也会做这项匹配，缺项不影响启动（参考平板真机开机正常） | 同一条命令，第 3 项（`len_vendor/etc/vintf/compatibility_matrix.xml` 对 yupei 的 system / system_ext / product manifest） |
| SELinux：原厂 vendor + yupei 框架 | **编译通过**（不加补丁） | `sepolicy_compile.sh len_` |
| SELinux：移植包 vendor + yupei 框架 | 不加补丁失败（`vendor_sepolicy.cil:18860`），加 `sepolicy_compat.cil` 才通过，和平板现状一致，可以作为对照 | `sepolicy_compile.sh port_ …` |
| VNDK v34 | yupei `system_ext/apex/com.android.vndk.v34.apex` | — |
| media_profiles | 原厂有 `media_profiles.xml`、`media_profiles_pineapple.xml` 等，但**没有** system 指定的 `media_profiles_vendor.xml` | — |

Ubuntu 的 secilc 3.9 不认识 Android 17 新加的 `(policycap functionfs_seclabel)`，编译前要先去掉这一行，脚本里已经处理了。

## 差异清单（移植包 vs 联想原厂）

`vendor_diff.py` 按内容逐个比对：

| | vendor | odm |
|---|---|---|
| 和原厂相同 | 3566 | 10 |
| 路径相同、内容不同 | 43 | 1（build.prop） |
| 只有移植包有 | 33 | 25 |
| 和 yupei 相同 | 3 | 11 |

"路径相同、内容不同"的 43 个文件里，相机库、IMS、firmware、`audio.primary` 这类多半是 428 和 414 的版本差，不是作者改的（推测）。确定是作者改的有：

| 文件 | 改动 | 处理 |
|---|---|---|
| `etc/fstab.qcom` | 每个逻辑分区加一条 erofs；system、vendor 等去掉了 `avb=` | **要做**：加 erofs 条目。`avb=` 保留，因为我们会用 testkey 给 vbmeta_system 和新镜像重签（#8），不需要关校验。vendor_boot 里的第一阶段 fstab 也要同样改（#8） |
| `build.prop` | vendor 身份改成 `Xiaomi/mivendor_pad8650_cn` | **不改**：vendor 保持联想身份，小米机型身份放在 product 的 build.prop（#7）。小米框架是否读 `ro.product.vendor.*` 待真机 |
| `etc/init/init.spdaemon.rc`、`bin/init.qcom.post_boot.sh` | `ro.product.device`、`ro.product.name` 改成读 `lwky.hyper.*` | **不要**。原厂系统上这两个属性的值就是 `TB710FU`：`post_boot.sh` 比较的是 msmnile/kona/msm8952 等别的平台名，`init.spdaemon.rc` 判断的是 `ro.product.device=pineapple`，原厂本来就都不匹配。换成小米的机型名，结果和原厂一样。作者的改动反而让 spdaemon 那段在原厂不执行的情况下执行了 |
| `etc/init/vendor.lenovo.hardware.keyboard.rc` | 多出一行 `eabled`（拼写错误，init 会报错跳过） | 不要 |
| `etc/selinux/*` | 合并了小米 mivendor 的整套策略（`vendor_sepolicy.cil` 里和小米相关的规则，原厂 54 行，移植包 1197 行） | **不要整套**。只给真正加进来的小米 HAL 写最小策略（类型、`service_contexts`、`file_contexts`、必要的 allow） |
| `etc/selinux/vendor_mac_permissions.xml` | 换成 yupei 的 | 不要（推测只和小米 vendor 应用的签名有关，待真机） |
| odm `etc/build.prop` | 加了小米的媒体、视频、显示属性（`debug.config.media.video.*`、`persist.vendor.audio.effectimplenter=dolby` 等） | 先不要；真机上相机、视频功能不对时再逐条加 |

## 小米 HAL

移植包加进来的，以及 yupei 里的对应版本：

| HAL | 移植包 | yupei | 作用 | 处理 |
|---|---|---|---|---|
| `vendor.xiaomi.hardware.displayfeature_aidl` V2（+ `bin/displayfeature`、`libdisplayfeature*`、`libtflite` 等） | 有 | V2 | 小米"色彩风格"、阅读模式等，`DisplayFeatureManagerService` 用它 | #101 已加（144 Hz）；色彩风格经 MI-SF 生效；色温由 miui-services 补丁走 AOSP 矩阵（#139） |
| `vendor.xiaomi.hardware.misys.core` V1、`misys.common` V3 | 有 | 有 | 小米系统服务的文件操作通道（推测：备份、主题等会用） | 先不加，待真机 |
| `vendor.xiaomi.hardware.micharge` V2 | 有（被 `init.lwky.rc` 的 `micharge-hal_lwky` 启动） | V2 | 电池、充电信息和小米"智能充电" | 先不加，待真机 |
| `xiaomi.system.hypsys`（`bin/hypsys_vendor`）+ `blackbox` | 有 | 有 | 系统诊断、日志 | 不要（推测非必需） |
| odm：`mlipay`、`mfidoca`、`vsimapp`、`aidl.tidaservice`、`aidl.mtdservice` | 有 | 有 | 小米支付、FIDO、虚拟 SIM、设备身份；都依赖小米 TEE 里的 TA，联想固件上没有 | **不要**：放进来也用不了。查找设备只需要有一个 `IMTService`：vendor 步骤加一个空服务（#89，见下面 #6） |
| odm：`mslgservice` + `assets/rootfs-25.09.04.tgz` + `start-rootfs.sh` 等 | 有 | 有（rootfs-26.04.02） | 小米 PC 引擎：chroot 跑的 Linux 用户空间，WPS Office PC、CAJ、CAD 的 Linux 版靠它（应用在 `mslg_app` 域，经远程桌面画到安卓窗口） | **#137 已加**：`tools/tb/mslg.py` 从 yupei odm 取 `mslgservice`、7 个脚本、rc、`mslgusrimg`、rootfs tgz（按 sha256 核对），装到 vendor（`/vendor/bin`、`/vendor/etc/mslg`，路径 `/odm/`→`/vendor/`）；`mslgservice` 的 libc++ 依赖改成 displayfeature 带的 `libcxx.so`（缺 `basic_filebuf`）；yupei vendor 策略里提到 mslg 的语句（`_202404`→本机版本，删 neverallow 和只给 neverallow 用的 `base_typeattr_*`）+ 同一段里 7 条不带 mslg 字样的（内核读 usr 镜像、init 往 rootfs 挂共享存储等）；文件上下文含 `/dev/shm`→`shmfs`、属性上下文 6 项、`ro.vendor.mslg.rootfs.version`。和 yupei 整套编译后的策略逐条比对过：`mslgd`/`mslg_app` 只差小米独有类型。不需要小米内核驱动（chroot、losetup、tar 用联想 toybox）。参考平板真机打开 WPS Office PC（首次打开要等它把 1.2 GB 的程序镜像拷进 `/data/vendor/rootfs`，期间是透明界面、点不动） |
| `lib_bt_lhdc.so`、`lib_misound_asc.so`、`libEseUtils.so`、`libesesbprovision.so` | 有 | — | 蓝牙 LHDC、小米音效、eSE | 不要（推测非必需） |

### 从 yupei 取 HAL 的可行性（`hal_deps.py`）

- **库依赖**：yupei 的 `displayfeature_aidl-service`、`displayfeature`、`micharge-service`、`misys.core-service`、`hypsys_vendor`，在"联想 vendor + VNDK v34 + LLNDK"下都能找到，缺的只是 yupei 自己的几个接口库（`vendor.xiaomi.hardware.*-ndk.so`、`libdisplayfeature*`、`libtflite`、`libmisight` 等），一起带上即可。
- **符号**：yupei 的 vendor 是按 API 202404（Android 15）编译的，比 VNDK v34 的 libc++ 新：
  - `bin/displayfeature`：0 个找不到的符号；
  - `displayfeature_aidl-service`、`misys.core-service` 缺 `std::__1::__libcpp_verbose_abort`；
  - `micharge-service`、`hypsys_vendor` 还缺 `basic_filebuf::open` 等 5–8 个符号。
  - 原样放进去，这几个服务会在动态链接时失败（推测，待真机）。
- **办法**：yupei 的 vendor 自带一份 `libc++.so`（有这些符号）。把它改名一起带上：用等长字符串改 SONAME，例如 `libc++.so` → `libcxx.so`，并改那几个二进制的 NEEDED。只改动态段里的库名，不动代码。改过的二进制在构建清单里标明原始 sha256 和改动。

## 移植作者的系统改动（lwky）

来自现在平板上的 system（`init.lwky.rc` + `system/lwky/`）：

| 内容 | 作用 | 处理 |
|---|---|---|
| `set_res.sh`（`cmd window size 2000x3198`） | 把分辨率改成 2000×3198 | **去掉**（已知原生 3200×2000 没问题） |
| `wmhp.sh` + `wmhp/*.xml` | 把窗口规则（平行视界、固定方向、自动 UI 列表）写进 `/data/system/cloudFeature_*` 并 `chattr +i` 锁住 | 先去掉；平板应用显示有问题时，再用自己的 overlay 或数据文件实现，不锁文件 |
| `lwky_smart_charge_hyper` | 按电量和屏幕状态写 `/sys/class/power_supply/battery/charge_control_limit` 和 `charging_enable` | **去掉**。这多半就是之前 Linux 下看到的"只充到 80%"（推测）。充电上限以后用小米的 micharge 或设置项来做 |
| `lwky_cover` | 静态链接的小程序，读 `hall_irq` 和 `persist.sys.device_case_enabled`，按皮套开合控制背光 | 待真机：先看联想 vendor 自己有没有处理皮套。需要的话自己写，不用来历不明的二进制 |
| `on property:*` 那几段 chmod/write（`/proc/gesture_control`、`/proc/support_pen`、`/proc/game_mode`，以及 `/sys/class/xm_power/*`） | 把小米设置项（双击唤醒、手写笔、高触控采样率）接到联想内核的节点上 | **去掉**：联想 vendor 策略不让 init 改 `/proc` 下的文件（`chown`/`chmod`/`write` 全被拒，#119），这段从来没生效过；双击唤醒改由 vendor 的 ITouchFeature 服务（见 #6）；`xm_power` 在联想内核上不存在 |
| `start micharge-hal_lwky` | 启动 micharge HAL | 跟着 micharge 的决定走 |
| `lwky.hyper.*` 属性 | 机型伪装，供 vendor 脚本读取 | 不要（vendor 那边改成写死，见上） |

product 侧的其他改动（`pagesize.max`、`lcd_density`、device_features、手写笔、电池属性、mi_ext 合并、查找设备、人脸）由 `tb710fu.py framework` 处理，见下面 #7。

## 下一步

- **#6（vendor/odm）✅**：`tb710fu.py vendor`。
  - vendor 修改 `etc/fstab.qcom`：每个逻辑分区加一条 erofs 条目，`avb=` 保留；
  - 刷新率（#97）：yupei 原版 ODM 启用 `ro.vendor.fps.switch.default=true`。构建时核对 TB710FU 的 `build.prop` 和联想显示属性映射，再补入开关并为该键添加 `vendor_display_prop` 的精确布尔映射。已有冲突配置或文件结构不匹配时保留原件，在终端和 `vendor.json` 记录原因。联想 495 + OS4.0.12.0.XPZCNXM 已在交互中验证 90/120 Hz；519 和交互时达到 144 Hz 仍待验证。
  - 144 Hz（#97）：装 yupei OS4.0.12.0.XPZCNXM 的 `displayfeature` AIDL HAL（`vendor.xiaomi.hardware.displayfeature_aidl-service`、
    它要的 odm 库，`libc++.so` 按 ELF 动态段改名为 `libcxx.so` 一起装，联想 vendor 里没有这两个库）。文件从导入的小米底包里取、逐个核对 sha256；
    给它独立的 SELinux 域 `tb_displayfeature`（参照 yupei 策略里它自己的 `vendor_hal_displayfeature_xiaomi_default`，只保留联想 vendor 和平台都有的类型：
    vndbinder / hwbinder、显示属性和数据目录、SurfaceFlinger / system_server / 设置的调用；借联想显示 HAL 的域时打不开 `/dev/vndbinder`，服务一启动就退出。
    平台类型按 vendor 的 `plat_sepolicy_vers.txt` 取版本，先在 `plat_pub_versioned.cil` 里核对存在；和 yupei 系统侧策略联编通过，neverallow 与不加时同为 84 处）和 7 个显示属性（`build.prop` 按键判断，已有不同的值时保留原值并在报告里列出）。
    任何一项对不上都整体跳过 HAL，原因记进 `vendor.json`；`vendor.json` 记下所用小米底包的目录。
    framework 只在同一个已验证版本上给 `device_features/yupei.xml` 的 `fpsList` 加 144；`package` 发现 framework 加了 144、
    但 vendor 没装 HAL 或用的不是同一个小米底包时拒绝打包（否则设置里有 144 Hz、选了不生效）。
  - 查找设备（#89）：小米的 `com.xiaomi.finddevice` 在类初始化里每秒找一次 `vendor.xiaomi.hardware.aidl.mtdservice.IMTService/default`
    （找不到再找 HIDL 版），找不到就一直等：碰到它的线程全部卡住（推测是 ANR 的来源），日志里每秒刷 SELinux 拒绝。小米的 `/odm/bin/mtd`
    依赖小米 TEE 里的 TA，联想固件上没有，搬过来也用不了。vendor 步骤加一个空的 IMTService（`tools/mtdstub/`，只链接 `libbinder_ndk`）：
    每个调用立即返回空字符串、-1、false、空数组或空结果，不保存任何东西、不编造设备身份。按反编译，查找设备拿到空 FID 后会判定没有 TEE 凭据，
    改用小米服务器发的软件凭据（它给没有 TEE 的设备准备的路径）；**这条路径还没有真机验证**，真机只验证了服务注册、mtdservice 拒绝消失、
    查找设备页面能正常进出、没有 ANR，在查找设备里真正开启还没试过。不能抛 service-specific 异常：查找设备只捕获 `RemoteException`，会崩溃。
    加进去的：`bin/hw/vendor.xiaomi.hardware.aidl.mtdservice-stub`（仓库里编好的二进制，sha256 见 `tools/mtdstub/mtdstub.sha256`，NDK 30.0.16248370 下
    `tools/mtdstub/build.sh` 用 NDK 重新编译应得到同一个文件）、`etc/init/…-stub.rc`（`class hal`，`user nobody`）、VINTF 片段（V1，
    vendor 进程注册 VINTF 服务必须声明）、`vendor_file_contexts`/`vendor_service_contexts` 各一行、`vendor_sepolicy.cil` 里自己的域
    `tb_mtdstub`（只有 init 启动、向 servicemanager 注册，以及 platform_app、system_app、system_server 查找和调用）。平台类型按
    `plat_sepolicy_vers.txt` 的版本取名（联想 495 是 34.0），构建时核对 `plat_pub_versioned.cil` 里有这些类型。
  - 双击亮屏（#119）：小米设置的「双击亮屏」由 `TouchWakeUpFeatureManager` 调触控 HAL `vendor.xiaomi.hw.touchfeature.ITouchFeature/default`
    的 `setModeValue(0, TOUCH_DOUBLETAP_MODE=14, 1/0)`，而且只在 `ro.vendor.touchfeature.type` 第 0 位为 1 时才调；联想 vendor 没有这个 HAL，
    联想触摸驱动的开关是 `/proc/gesture_control`（root 所有，init 改不了它的属主）。vendor 步骤加一个 ITouchFeature V1（`tools/touchstub/`，
    做法同上）：只实现双击这一项，写 `/proc/gesture_control` 的 `1`/`0` 并能读回；其它 setter 返回 -1，getter 返回 0、空串或 4 个 0
    （Java 端 `getModeValue` 按 4 个 int 读），回调只登记不调用。服务以 root 跑在自己的域 `tb_touchstub`，策略只多一条写 proc 文件；
    `ro.vendor.touchfeature.type=1` 标成 `vendor_public_vendor_default_prop`（QTI 公开的 vendor 属性，system_server 和设置能读）。
    两个服务共用 `vendor.py` 的 `apply_stub`：所有检查在第一次写入前做完，vendor 里已有同名服务、文件、类型或属性就原样保留并说明原因。
    AOD（息屏显示）不做：屏是 LCD，联想原厂 `ro.vendor.config.lgsi.aod.support=0`。
    离线：联想 495 vendor + 小米 OS4.0.12.0 的系统侧策略用 secilc 联编通过；完整 neverallow 检查和不加时一样（原有 84 处，开机现编时跳过），没有新增。
  - 自动亮度（#134）：小米 `miui-services.jar` 的 `RampRateController` 在自动模式（`auto_brightness_rate`）按尼特曲线算渐变速率，
    要用 `DisplayDeviceConfig.getNitsFromBacklight()` / `getBrightnessFromNit()` 在亮度和尼特之间换算，最后取 `MathUtils.max(速率, 1/4095)`。
    这块屏既没有带 `<screenBrightnessMap>` 的 `display_id_*.xml`，`config.xml` 的 `config_screenBrightnessNits` /
    `config_screenBrightnessBacklight` 也是空的，两个换算都返回 -1，速率成了 NaN；`MathUtils.max` 写的是 `a > b ? a : b`，
    和 NaN 比较为假，于是取下限 `1/4095`（`2.4420026E-4`）：背光每秒只变 1 级。手动亮度不走尼特曲线，所以正常。
    联想原厂把这两个数组放在 product 的静态 overlay（495 是 `LgsiFrameworksOverlay.apk`，背光 0–255 对应 0–800 nits，16 个点；
    2.5.02.089 有两个 overlay，取 `android:priority` 更高的 `TopazPrcFrameworksOverlay.apk`，priority=3000），
    换成小米 product 后就没了。另外 MIUI 的 `BrightnessSynchronizer` 把背光整数域映射为 `1..4095`（0 对应 -1.0、`MIUI_BRIGHTNESS_ON=4095`），
    直接沿用 0–255 会导致 `constrainNitsAndBacklightArrays()` 抛异常、无法开机。vendor 步骤从这台平板的联想 product（`pull` 取出的 `product.img`）
    里找出给 `android` 设这两个数组的最高优先级 overlay，将 0–255 线性缩放到 `1–4095`，生成静态 overlay `overlay/TB710FUBrightnessOverlay.apk`
    （apktool 打包、固定时间戳不压缩、zipalign、AOSP 测试密钥 v2/v3 签名（禁用 v1/v4），读回核对数组），放进 vendor，标签照 vendor 已有 overlay（`vendor_overlay_file`）。
    不按面板 ID 写死。写入前核对：首点背光不大于 1、末点是 255 或 4095、两数组等长严格递增（12-bit 下前两点不能同时为 0 和 1）；
    出现以下情况时会跳过并说明原因：vendor 机型不匹配、没有 `/overlay` 或已有同名文件；
    vendor 最高优先级 overlay 已针对 `android` 全部给出通过 MIUI `1–4095` 校验的亮度映射（或无法比较 `priority` 但所有命中映射均通过该校验）；
    vendor 或联想 product 中同时声明了这两个数组名称的 overlay 针对 `android` 在限定符目录（如 `res/values-night`）定义了亮度数组；
    vendor 存在不合格映射且 `priority` 无法比较，或最高优先级映射中存在不合格项但 `priority` 已达 9999 无法分配更高合法优先级；
    联想 product 里找不到，或联想 product 中多个不同值的 overlay 存在无法比较的 `priority` 或同最高优先级给了不同值
    （若 vendor 已有针对 `android` 的亮度映射，仅当其最高优先级中存在不满足 `1–4095` 校验的项且可分配更高合法优先级时，才会继续生成并以更高优先级覆盖）。
    已在 ZUXOS 2.5.02.089 真机验证（#136：`rate` 由 `2.4420026E-4` 恢复至 `0.13718079`）。
  - 做法是用 e2fsprogs 原地修改 ext4（先 `e2fsck -E unshare_blocks` 去掉 Android 的块去重，再用 debugfs 替换文件，保留权限、属主和 SELinux 标签，最后收缩）；
  - odm、vendor_dlkm、system_dlkm 原样；四个镜像都去掉了 AVB footer，由构建重签；
  - 用 CN 414 实测：3820 个条目里只有 fstab 不同，`e2fsck -fn` 干净，vendor 从 1.8 GB 变成 2.0 GB（拆开共用块后多出约 250 MB）；
  - 第一版不加小米 HAL。
- **#7（框架侧）✅**：`tb710fu.py framework [--no-finddevice] [--debug]`，用 erofs-utils 解包再重新打包（每个文件的 uid、gid、mode 和 SELinux 标签都取自小米原镜像，新加的文件指定从哪个文件取）。
  - **system**：
    - `build.prop` 注掉 `media.settings.xml`（联想 vendor 没有 `media_profiles_vendor.xml`，zygote 会 abort）；
    - 联想手写笔蓝牙 HID（#87）：框架侧逐项确认四项 MIPP 布尔配置均唯一后，关闭这四项并写入原生 SKU 解析器的配置位置。vendor 侧检查蓝牙 rc，仅在找到唯一的目标服务且没有已有 MIPP 配置时追加 init 动作，运行时限于 TB710FU + yupei。两侧分别在构建输出及各自的 JSON 中记录应用结果或跳过原因。联想 495 + OS4.0.12.0.XPZCNXM 上已验证单击返回、双击截图、三击回桌面和长按最近任务；其他组合仍需实机验证。
    - 加 Lenovo Tab Pen Plus 按键映射；
    - 加磁吸皮套按键映射 `hall_irq.kl`（#54）：霍尔传感器 `hall_irq` 合 / 开时发的是按键 252 / 253，不是 `SW_LID`，安卓的合盖休眠收不到；映射成 `SLEEP`（合上）/ `WAKEUP`（打开）。合 / 开对应哪个码按 `getevent` 抓到的顺序推断，真机核对；
    - 不加 lwky 的 `tb710fu.rc`：它的 `/proc` 写入都被 SELinux 拒绝（#119）；双击唤醒由 vendor 的 ITouchFeature 服务接管（见 #6）；
    - `product/pangu/system` 和 mi_ext 的系统权限文件移进来。小米 vendor 开机时会把它们叠上去，联想 vendor 不会；com.tms.* NFC jar 不带。
  - **system_ext**：`framework/miui-services.jar` 打护眼（#122）和色温（#139）补丁（`tools/tb/miuiservices.py`）后重新打包；两个补丁都跳过时原样复制镜像。
    HyperOS 的护眼/`displayfeature` 依赖小米的 `display.mistcservice`、面板 LUT 和内核节点，联想 vendor/kernel 没有；
    只换 STC 配置实测黑屏，所以保留 Settings 的小米护眼 UI（`screen_paper_mode` / `advanced_screen_paper_mode`），
    由 `DisplayFeatureManagerService` 把蓝光过滤（`screen_paper_texture_level` / `screen_paper_texture_level_classic`）
    经 `ColorDisplayManager.setNightDisplayActivated` / `setNightDisplayColorTemperature` 同步到 AOSP 夜间显示；
    纸质纹理 `screen_texture_eyecare_level` 不动。
    - 同步只在 `DisplayFeatureManagerService` 收到 `PHASE_BOOT_COMPLETED`（`mBootCompleted`）后执行，并在那里补一次同步
      （开机前就开着护眼的情况）：更早的 `PHASE_SYSTEM_SERVICES_READY` 收到 `MSG_UPDATE_USERCHANGE` 时第一个用户还没启动，
      `ColorDisplayService.mCurrentUser` 仍是 `USER_NULL`，写 `Settings.Secure` 抛
      `IllegalArgumentException: Call does not support special user #-10000`，`system_server` 崩溃、开机卡 logo 循环
      （#175，2026-12-13 真机 logcat 复现）；
    - 等级 50..255 线性映射到本机夜间显示的色温范围（运行时取 `ColorDisplayManager.getMaximum/MinimumColorTemperature`，
      即 `config_nightDisplayColorTemperatureMax/Min`；OS4.0.12.0 上是 4082K..2596K，AOSP 会把超出的值压到这个范围里）；
    - 和小米相机补丁一样只让 dex 过 apktool（不加新工具），jar 按原条目逐条重打包、只换打了补丁的 dex，再 zipalign；
      同一 apktool 版本构建结果逐字节一致，版本记在 framework.json 的 `miuiservices.tools`；
    - **色温（#139）**：色彩（生动 / 专业原色）不用补：小米 displayfeature HAL（#101）把它交给 MI-SF（display color setting 258 / 257），
      联想 HWC 照做（原生广色域 / 按内容选 sRGB、P3 的色彩管理），真机切换可见。色温要走小米的 `display.mistcservice` PCC，
      联想 vendor 没有，HAL 调用失败、屏幕不变。补丁在每次 `handleScreenSchemeChange` 之后（设置变化、开机、切换用户）
      按 `screen_color_level` 在 DisplayTransformManager 的独立层（0x7f）放对角矩阵：暖色 = 6000K、冷色 = 7000K 的普朗克白点
      相对 6500K（线性 sRGB，最大分量归一到 1），自然 = 去掉矩阵；和夜间显示（护眼）等其他层由 AOSP 相乘。
      “智能色温调节”要色温传感器（这台平板有没有、联想 vendor 是否提供未查），不处理。
    - 两个补丁各自检查锚点（护眼：`updatePaperMode(ZZ)V`、`setScreenEyeCare(ZZ)V` / `setScreenEyeCareV4(ZZ)V` 的调用点、
      `mBootCompleted` 字段及其赋值点；
      色温：`handleScreenSchemeChange(Z)V` 及其调用点、`mColorSchemeCTLevel` 字段），缺失或不唯一时
      只跳过那一个，另一个照打；都跳过时 jar 原样保留。构建继续，原因写进 framework.json（`miuiservices.skipped`）；
    - 去掉按旧 dex 编译的 `framework/oat/*/miui-services.{odex,vdex,art}` 和 `miui-services.jar.prof`（否则 ART 校验和不符、
      改为解释/JIT），以及这些文件和 jar 的 `.fsv_meta`（为旧文件生成的 fs-verity 元数据；没有 `.fsv_meta` 的文件是普通文件，
      product 里的文件都没有）；
    - 真机（2026-12-04，519，贡献者第一版）：蓝光过滤滑块生效、纸质纹理保持、开机无 `VerifyError`。
  - **system_ext**：`lib64/libmiinputflinger.so` 打侧滑返回补丁（#141，`tools/tb/miuiinput.py`）。
    手指在 GestureStubLeft/Right 上按下后移动时，小米输入分发 `MiInputDispatcherStubImpl::checkPenetrateStateLocked`
    按位移判断：dy > 2·dx 就把事件流交给下面的应用（返回手势收到 ACTION_CANCEL），dx ≥ 20 px 且 2·dx ≥ dy 才认作手势；竖直判定没有最小距离。
    联想触摸屏在右边缘把横向坐标卡在最大值（原始 31999 / 0..32000），从右边缘开始的滑动头几帧横向不变、手指沿边缘抖 1–5 px，
    于是 dx = 0、dy = 1 就判成竖直滑动，大部分右侧返回被取消；左边缘不卡、正常（参考平板抓的 55 次右侧滑动里 44 次第一帧就被交给应用）。
    补丁把竖直判定改成 dy > max(2·dx, 20)，和横向判定的 20 px 对称；小于 20 px 的移动保持未决、下一帧再判，和原来一样。
    做法：函数里的 `fadd s1, s2, s2; fcmp s0, s1; b.le <横向判定>` 改成跳到可执行段末尾（到下一页前的零填充）新加的 6 条指令，
    段的 p_filesz/p_memsz 相应加长；按动态符号找函数、按指令序列找位置，找不到或不唯一就跳过（原因写进 framework.json 的 `miuiinput`）。
  - **product**：
    - mi_ext/product 合并进来，原因同上；
    - `build.prop`：`pagesize.max=4096`（联想内核是 4K 页），去掉 `lcd_density`，并入 mi_ext 的属性（并入的行也按上面改，同名键后者生效）、手写笔、skiagl。不再给 `ro.build.version.incremental` 加 `.DEV`：OS4.0.12.0 起 mi_ext 里的同名键一直把它覆盖掉，实际从未生效，参考平板上小米账号照常登录；查找设备卡住的原因是缺 IMTService（#89、#102），不靠把系统标成开发版绕过（#116）；
    - 机型身份：联想 odm 会把机型报成 `TB710FU`（system 的属性顺序是 odm 优先），小米框架就找不到 `device_features/TB710FU.xml`。所以把 `ro.product.property_source_order` 改成 product 优先，并写入 yupei odm 的身份（Xiaomi / yupei / 25097RP43C）。联想 odm 的 `*_for_attestation` 不动，要和设备出厂写入的身份一致；
    - 两个 NCM overlay 在 `work/overlay/` 下有就带上；
    - 小米相机拍照（#88）：6.6.000820.0 在 TB710FU 上使用标准 JPEG 拍照和单摄人像。普通和人像模式均实拍保存 4160×3120，前置人像预览和前摄拍照保存均正常，实机查看成片时未再出现原报告中的偏色。
      升级底包后可查看构建输出或 `framework.json` 的 `miuicamera.lenovo_stills`。值为 `false` 时拍照补丁已跳过，`miuicamera.primary_dex_sha256` 记录该版 APK 的主 dex 摘要。
    - **小米相机前摄（#48）**：小米相机只按小米的 vendor tag `com.xiaomi.cameraid.role.cameraIds` / `.cameraId` 建“角色 → 摄像头”表，
      联想 CamX 不发布这两个 tag（配置层也加不了），表里只有角色 -1，前摄（角色 1）解析成摄像头 -1，切前摄就“无法连接到相机”。
      HAL 本身正常：摄像头 0 = 后摄主摄 txd_ov13b10，1 = 前摄 lce_gc13a2（选前摄时内核有 `CAM_START_DEV Success for lce_gc13a2`）。
      `framework` 把官方 `priv-app/MiuiCamera/MiuiCamera.apk` 的 dex 交给 apktool 改两处（`tools/tb/miuicamera.py`，按日志字符串 / 未混淆的类名定位，
      定位不到或不唯一就停下）：① 角色表建好时补上缺的“角色 1 → 摄像头 1”“角色 0 → 摄像头 0”（HAL 自己发布了就不动，访问器不改）；
      ② `MIVILutSaver.testPermission()` 往小米的 persist 目录写测试文件，联想 persist 结构不同必然失败并弹“权限受限，请联系研发”，
      persist 又不能写，所以这一处当作通过。只有 dex 经过 apktool：小米的 APK 里有 119 对只差大小写的资源名（`res/-KN.xml` 和 `res/-kn.xml` 等），
      在 macOS 不区分大小写的磁盘上整包解开会丢一半，相机一打开就崩（真机踩过）。所以结果是原 APK 逐条复制、只换打了补丁的 dex，
      再 `zipalign`、用 AOSP 测试密钥（`tools/apksign/`）签名，并核对条目和原 APK 一样；去掉按原 dex 编译的 `oat/`。
      MiuiCamera 没有 `sharedUserId`，重签后仍作为 priv-app 运行。真机（2026-11-24）：前摄正常；请求的 77 项权限里只有平台签名权限
      `CONTROL_DEVICE_STATE` 没给（小米原来的签名也拿不到），小米自己的图库、安全中心、省电、媒体资产等权限都在。
      代价：签名变了，应用商店推送的小米相机更新会因签名不符装不上——相机要随本项目的刷机包升级（#50）。
      思路来自旧移植包的 `tb710fu_camfix_v1` 模块（它改的是另一个版本的 APK，这里不带它）。
    - **去掉系统自带更新 `app/Updater`（#49）**：它把平板当成小米平板 8（yupei），会下载 yupei 的官方 OTA（带 SM8750 的底层固件和 vendor），
      在这台平板上要么校验失败，要么把不匹配的固件写进另一个槽。升级改走本项目。`system_ext/bin/miupdater`（只在
      `persist.sys.cota.partition` 被设置时，往 `opcust` / `opconfig` / `md1img_a` 写运营商定制包）没去掉：这几个分区 TB710FU 上都没有。
  - 不再需要 `sepolicy_compat.cil`，以及 lwky 的分辨率、窗口规则、智能充电、机型伪装。
  - OS4.0.12.0（2026-11-03，和 4.0.5.0 同一个 Android 基线 `CP2A.260605.016`，只换了小米自己的增量）：`framework` 不用改代码。
    小米相机的混淆类名变了（角色表 `r6.1/e` → `s6.1/d`，persist 自检 `E1/Y0` → `F1/R0`），按日志字符串 / 未混淆类名定位仍各找到唯一一处；
    `app/Updater` 位置没变。真机（装着 Freedom，`flash --stage system`）进桌面正常，`verifiedbootstate=green`。
  - OS4.0.5.0 实测（3 分 36 秒）：和小米原镜像逐项比对，system 只有 `build.prop` 内容变了、新增 10 个条目；product 只有 `etc/build.prop` 变了，删掉 pangu（24 个条目）、新增 mi_ext 的 139 个条目。所有共有路径的元数据都不变，新增条目都有指定的元数据。
  - **人脸解锁（#126）**：yupei 的人脸是 vendor/odm 的 `mifaced` + 小米 TEE 里的 TA，联想固件上跑不了。小米没有 TEE 人脸的平板用的是
    **软件人脸 `com.miui.face`**（系统应用，平台证书签名、system uid，自己做比对）。`framework` 把它放进 product 的 `app/Biometric`，
    并把 `device_features/yupei.xml` 的 `support_tee_face_unlock` 改成 `false`（小米框架 `MiuiFaceManager` 就走不需要 TEE 的路径；
    不加 `android.hardware.biometrics.face` feature，设置走小米自己的录入流程）。真机（2026-12-09）：录入、锁屏解锁正常。
    - 设置按 `hasSystemFeature("android.hardware.biometrics.face")` 选录入接口（`isUseNewFaceApi`）：有这个 feature 就走 AOSP `FaceManager`
      → 联想高通 face HAL（缺 TA），录入失败。联想 1.5.04.495 的 vendor 没有声明它；2.5.02.089 的 vendor 带
      `/etc/permissions/android.hardware.biometrics.face.xml`，`vendor` 构建时删掉（`vendor.json` 的 `face_feature`，#157）。
    - 来源：红米平板 Pro（dizi）官方整包 `OS3.0.308.0.WNSCNXM` 的 `/product/app/Biometric/Biometric.apk`（1.45.2，未改动）。
      `tools/tb/face.py` 只下载 payload 里装着这个文件的 32 个操作（约 45 MB，每段按官方清单的 sha256 核对），在稀疏镜像里还原后
      用 `dump.erofs --cat` 取出（要 erofs-utils 1.8+）；不行再从本项目 Release `face-1.45.2` 下载同一个文件。最后都按 APK 的 sha256 核对，
      缓存在 `work/face/`。签名证书还要和这个小米版本 `framework-res.apk` 的平台证书一致。
    - 都取不到、或 `framework --no-face` 时，照旧清空人脸地区列表、关掉人脸开关，设置里不出现会闪退的入口（#118）。
    - 查过、走不通的路：红米平板 2 Pro（flute）HyperOS 3/4、小米平板 6S Pro（sheng）已改用 TEE 的 `mifaced`；联想 vendor 自带的
      高通 Face3D HAL（`android.hardware.biometrics.face@1.0-service.face`）要 `seccamdemo2` / `face3d` 两个 TA（联想固件里都没有）
      和深度 + 红外相机，原厂也没启用。
    - 小米人脸 App 不是 directBootAware：重启后要先输一次锁屏密码，人脸才可用。
  - 待真机：`device_features/yupei.xml` 里的 144Hz 等参数和这块屏是否相符。
- **#8（启动链）✅**：`tb710fu.py bootchain [--no-verity]`，详见 [boot-chain.md](boot-chain.md#新流程的启动链bootchain)。
- **#11（真机）**：逐项确认色彩风格、充电、手写笔、皮套、相机/视频、小米账号等功能；缺哪个 HAL 再按上面的办法从 yupei 加，并给它写最小 SELinux 策略。
