# Arch / AUR 控制台包

`mechrevo-console` 提供 Rust CLI、原生 GUI、OEM helper 和 `mechrevo-control`
桥接工具。控制台与 DKMS 包独立安装；内核驱动更新、已加载模块和控制台版本分别管理。

当前配方固定源码 `e002260cd07a680d1936c867b6f75926f76bcc5f`，版本为
`0.1.0.r1571.ge002260-1`。固定提交保证每次构建使用同一份源码，工作区改动不进入包。
[公开发布记录](https://github.com/LIghtJUNction/mechrevo-drivers/releases)与本机安装验收分别记录。

## 构建与安装

Arch Linux 需要 Git、Rust、pkgconf、desktop-file-utils 和 libxml2；最低 Rust
版本以固定提交的 `console/Cargo.toml` 为准。运行依赖包含 Python、systemd、polkit
和图形库，具体包名由 `PKGBUILD` 声明。中文显示可安装 `noto-fonts-cjk`。

在此目录构建，再用包管理器安装：

```sh
makepkg -s
pacman -Qlp ./mechrevo-console-0.1.0.r1571.ge002260-1-x86_64.pkg.tar.zst
sudo pacman -U ./mechrevo-console-0.1.0.r1571.ge002260-1-x86_64.pkg.tar.zst
mechrevo-console --version
mechrevo-console status --json
mechrevo-control touchpad status
```

使用已有本地仓库时，设置 `MECHREVO_CONSOLE_SOURCE=file:///absolute/path/to/mechrevo-drivers`。
`CARGO_TARGET_DIR` 可指定绝对缓存路径，同一目录应由一个 Cargo 构建使用。
`prepare()` 执行 `cargo fetch --locked` 准备依赖；构建使用
`--release --workspace --all-features --locked --offline`。缓存完整时可设置
`CARGO_NET_OFFLINE=true`，锁文件不随构建更新。

## 触摸板

触摸板控制使用 Linux input 的 `inhibited` 属性。udev 负责识别触摸板，helper
写入后核对每个设备的实际状态。命令和热键共用这一入口，不依赖特定桌面的命令或
设备名称。系统需要提供 udev、logind、polkit 和该内核属性。

```sh
mechrevo-control touchpad off
mechrevo-control touchpad on
mechrevo-control touchpad toggle
```

查询直接读取内核，不提权。变更由 `pkexec` 调用
`/usr/lib/mechrevo-control/touchpad-helper`：活动本地用户可控制自身唯一活动 seat
上的触摸板；远程或非活动会话不获得该权限。该独立策略只授权固定 helper，OEM
设置继续使用原有管理员认证。

状态保存在 root 管理的 `/var/lib/mechrevo-touchpad/`。设备到达时，由
`mechrevo-touchpad-restore@.service` 的独立实例恢复状态；休眠恢复时由
`/usr/lib/systemd/system-sleep/mechrevo-touchpad` 调用同一 helper。
锁保护状态变更，失败会尝试恢复已修改的设备并报告回滚错误。卸载前会重新启用本工具
保存为禁用的触摸板。旧共享目录里的 I2C 状态不自动导入。

`on` 恢复内核输入事件。桌面自己的触摸板禁用设置独立生效；若使用过旧桌面脚本，
需先把桌面的触摸板设置恢复为启用。设备缺失、缺少内核属性或写入回读失败都会返回
错误。旧工具若已解绑设备，应先用旧工具恢复或重启，再使用新命令。

触摸板双击和 Fn 热键在部分 Uniwill 机型上会发出 `KEY_F21`。XKB 可将其映射为
`XF86TouchpadToggle`。如果桌面与 `mechrevo-gaming-hotkey.service` 同时处理这个键，
一次按键会切换两次。任选一个处理入口：

- 由守护进程处理。在 Hyprland 的用户快捷键配置中，在加载默认绑定后取消 `F21` 和
  `XF86TouchpadToggle` 绑定，然后重载配置。
- 由桌面处理。用 `systemctl --user edit mechrevo-gaming-hotkey.service` 添加以下覆盖，
  把原来使用的其他参数一并保留，然后重启用户服务。CLI 的 `touchpad` 命令仍可使用。

  ```ini
  [Service]
  ExecStart=
  ExecStart=/usr/bin/mechrevo-control daemon --no-touchpad-hotkey
  ```

## 性能热键

选择一个性能键处理者，避免一次按键切换两次：

```sh
# TCC profile 与性能灯同步；需要 tccd 才能切换性能档位
systemctl --user enable --now mechrevo-gaming-hotkey.service

# 或使用 EC-only；只监听性能键，不处理触摸板键
systemctl --user disable --now mechrevo-gaming-hotkey.service
sudo systemctl enable --now mechrevo-ec-hotkey.service
```

用户服务在 tccd 不可用时仍可处理触摸板热键。安装包不自动启用这两个常驻服务。
受限性能灯同步助手随包安装，适用于已验证的 GM6PX0X 固件。活动本机会话可用
助手同步当前 tccd 档位，直接写入被拒绝时也能工作。
EC-only 控制仍限于受支持的设备接口，模式参数和硬件验证范围见
[性能档位说明](../../../docs/PERFORMANCE-PROFILES.md)。

安装保留 tccd 的现有配置。GM6PX0X 的 N.1.09MRO07 固件可用
`sudo mechrevo-control sync-profiles` 补齐缺失档位并重载运行中的 tccd。
五档 GUI 控制需要有效的 tccd 配置。OEM 应用由受限 helper 执行类型化计划；活动会话使用
`auth_admin_keep`，非活动会话使用 `auth_admin`，`allow_any=no`。授权拒绝或 helper
不可用会作为失败返回。GUI 本身以普通用户运行。

## 包内容与验证

主要入口为 `/usr/bin/mechrevo-console`、`/usr/bin/mechrevo-console-gui`、
`/usr/bin/mechrevo-control`。两个 helper 安装于各自固定的 `/usr/lib/` 目录，
归 root 所有、模式为 0755、无 setuid；polkit 策略为 0644。desktop ID 与 Wayland
app ID 均为 `best.lmm.mechrevo-console`。许可目录保留项目 GPL 和内嵌 Manrope 字体 OFL。

配方检查固定源码、文件类型、desktop 文件、策略的 action/路径/权限，并验证打包后
helper 和策略的字节、权限。安装后运行 `pacman -Qkk mechrevo-console`，再检查普通
用户 CLI、GUI 和实际硬件结果。以前的验证记录集中在
[verification](../../../docs/verification/)，其中每份记录只对应列出的提交和安装版本。

回滚可用保留的旧安装包执行 `sudo pacman -U /path/to/old-package.pkg.tar.zst`。
卸载使用 `sudo pacman -R mechrevo-console`，包管理器保留用户 GUI 偏好。

## 公开二进制发布

公开的 Arch x86_64 安装包应在干净的官方 Arch 环境构建。C/C++ 使用
`-march=x86-64 -mtune=generic`，Rust 使用 `-C target-cpu=x86-64`；检查三个 ELF
的最低 ISA 要求及链接环境。AUR 本机构建尊重用户的 makepkg 设置。

发布附件包含安装包、配方源包、`SHA256SUMS`、OpenPGP 分离签名和维护者公钥。
从可信渠道核对指纹后验签并检查摘要。源码标签、构建来源和二进制摘要随发布记录保存。
