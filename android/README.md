# dotClaw Android

手机和电脑共用个人助理。Android 只在前台连接你配对的电脑。电脑休眠、关机、退出宿主或网络不通时，可以查看上次缓存的事务和起草消息。此版本没有外网中继、IM 或锁屏推送。

## 准备和安装

1. 在电脑上按[主项目说明](../README.md#快速开始)安装含 `gui` 的项目依赖并完成助理配置。推荐先在 `frontend/` 中执行 `npm ci` 和 `npm run build`，再从仓库根目录启动下方的 Web 宿主。只开一份宿主。
2. 手机需 Android 8.0（API 26）或更高版本。用 Android Studio 打开本目录，或者使用 JDK 17 或 21、Android SDK 36 和项目内的 Gradle Wrapper 构建。首次构建需要能取得公开构建依赖。PowerShell 示例从仓库根目录执行。

```powershell
# 单独的电脑宿主终端
.\.venv\Scripts\python.exe -c "from dotclaw.channel.web.app import main; main()"
```

```powershell
# 另一个构建终端，按实际安装位置设置 SDK
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
$env:ANDROID_HOME = Join-Path $env:LOCALAPPDATA 'Android\Sdk'
$env:ANDROID_USER_HOME = Join-Path (Get-Location) 'android\.android-user'
Set-Location android
.\gradlew.bat --no-daemon --max-workers=1 testDebugUnitTest assembleDebug
```

3. 在自己的 Android 设备上安装 `android/app/build/outputs/apk/debug/app-debug.apk`。这是本机构建的调试包。后续更新请使用同一签名，卸载重装会失去本机草稿和凭证，需要撤销旧绑定并重新配对。

## 第一次连接

- 电脑和手机连接同一受信局域网。电脑打开 `http://127.0.0.1:8765/`，进入 **设置 → 手机访问**，选择手机可达的电脑网卡地址，点 **开启访问 → 生成配对二维码**。例如选连接家庭 Wi-Fi 的网卡。不要选回环地址、VPN 或虚拟机网卡。若有防火墙限制，检查专用网络对 TCP 8766 的访问权限。不要向公网转发任何端口。
- 手机扫码，或在私密环境中粘贴一次性配对内容，核对地址后申请。邀请码有效 5 分钟，包含这台电脑的公钥指纹。不要分享二维码或配对内容。只在两端六位数字相同时，在电脑上允许绑定。电脑同时只接受一台手机。
- 配对相当于授权手机查看助理历史和个人事务、以你的身份使用现有助理工具。无需审批的工具可能直接执行。只有当前个人助理前台的批量事务提案可在手机逐项核对后批准或拒绝。连接器、浏览器和后台审批请回电脑处理。

## 使用和恢复

- **助理**。明确点发送才提交。回执丢失时先等待核对，确认仍需发送再点原样重试。优先查业务回执和当前详情。手机丢失且原请求已保存但准备失败时，回电脑助理页核对原文后点 **继续这次请求**。
- **事务**。点击事务可核对计划、提醒和关联委托，确认后可标记完成。其他变更从助理对话交代。版本变化时先读新状态。主机关闭调度时不会按时扫描。
- **动态**。在前台同步站内提醒、汇报和可见后台进展。点开汇报看原文和更正，选回复才会携带引用。对话中的“同意”不能代替审批。
- **设备**。停用手机访问会保留绑定。电脑网卡地址变化时，先检查同网、VPN 和主机监听，恢复原地址或在电脑撤销后重新配对。不要绕过证书或主机身份警告。换机前先核对待处理请求并保留需要的草稿。
- **遗失或撤销**。在电脑设置中撤销设备，新请求随即失效，电脑继续处理已接受的工作。手机离线时无法立即擦除本地资料，重新连上并确认撤销后会清除。只在手机清空本机数据不能撤销电脑端的授权。

详见[范围与验收记录](../docs/Development/channels/plan.md)和[接口规格](../docs/Development/channels/spec.md)。
