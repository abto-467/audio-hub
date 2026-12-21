# Audio Hub — Windows 液态玻璃平板音频路由面板

一款专为 Windows 10/11 打造的轻量级 Android 平板音频无线转发与控制面板（基于 `scrcpy --no-video`），拥有实时光学折射液态玻璃界面、任务栏迷你嵌入模式与极低后台 CPU 占用。

## 核心特性

- **液态玻璃实时光学折射 UI**
  - 基于 Win32 `UpdateLayeredWindow` + `WDA_EXCLUDEFROMCAPTURE` + 像素级 SDF 凸透镜折射，支持透明光圈按钮、同色系高光不透明液态音量条、浅色/深色主题切换，以及透明度和磨砂度实时调节。
- **任务栏迷你胶囊嵌入 + 智能避让**
  - 点右上角 `−` 即可缩小并垂直居中嵌入 Windows 11/10 任务栏，内置无焦点 Z-Order 守护（点击任务栏不被遮挡）与全屏视频/游戏自动避让。
  - **三种位置调节方式**：左键拖动左侧 6 点手柄、右键按住胶囊任意处左右滑动、键盘 `←`/`→` 微调，或在设置抽屉里拖动 **「任务栏位置」** 滑条。
  - **智能避让其他任务栏组件**：自动避让系统托盘、左侧小组件、应用图标区与第三方任务栏插件，并支持读取 `%APPDATA%\TaskbarLyrics\settings.json`，即使 **TaskbarLyrics** 当前隐藏也会为其预留占位区。
- **极低 CPU 占用**
  - 交互/拖拽与动态背景自动满帧 **30 FPS**；桌面静止自动降频至 ~6 FPS；停靠在任务栏静止时降至 **4 FPS** 且每 2 秒零拷贝检测背景；收进系统托盘后完全停帧。
  - 持久化 COM `IMMDeviceEnumerator` 与已绑定音频会话快路径，避免周期性枚举系统进程；任务栏障碍物扫描采用 PID 名称缓存与 3 秒冷却。
- **平板音量实时同步**
  - 通过持久化 `adb shell` 管道监听 Android 媒体音量变化（`STREAM_MUSIC`），调节平板实体音量键或系统音量条可在 ~0.35s 内实时改变 Windows 串流音量并同步面板滑条（调至 0 自动静音），支持在设置中一键开关且不干扰电脑端独立微调。
- **稳定可靠的无线/USB 音频转发**
  - 首次插 USB 线自动执行 `adb tcpip 5555` 并记录平板局域网 IP，拔线即可无缝切入 Wi-Fi 转发；自动过滤代理/VPN 虚拟网段（Mihomo/Clash `198.18.*`、Tailscale `100.64.0.0/10`）；精准识别 `10061` 端口未开并给出清晰提示。
  - 内置缓冲延迟预设（200 / 350 / 600 / 800 ms）、平板双端同时出声开关、单实例互斥锁与一键重启。

## 快速使用

### 方式一：直接下载便携版（免安装 Python）
1. 前往本仓库 **Releases** 下载 `AudioHub-Windows-x64-Portable.zip` 并解压到任意英文/中文目录（已内置 `scrcpy`）。
2. 双击 `AudioHub.exe` 启动。
3. 首次连接无线音频：用 USB 线连一次平板（开启 USB 调试并允许授权），程序会自动开启无线 ADB `5555` 端口并记录 IP，随后即可拔线无线使用。

### 方式二：源码运行
1. 安装 Python 3.10+ 与依赖：
   ```bash
   pip install -r requirements.txt
   ```
2. 下载 [scrcpy](https://github.com/Genymobile/scrcpy/releases) Windows 64 位版本，解压至 `tools/scrcpy-win64-v5.0.1/`（确保内含 `adb.exe` 与 `scrcpy.exe`）。
3. 双击 `启动音频路由.bat`（或运行 `pythonw audio_hub.py`）。

### 自行打包 EXE
```bash
pip install pyinstaller
build_exe.bat
```
构建产物位于 `dist/AudioHub/AudioHub.exe`。

## 快捷键与托盘功能

| 操作 | 功能 |
|---|---|
| `M` | 静音 / 取消静音 |
| `↑` / `↓` 或滚轮 | 微调音量 |
| `←` / `→`（迷你态） | 任务栏内左右微调位置（自动跨障碍） |
| 右键按住拖动（迷你态） | 在任务栏内自由左右滑动 |
| `F12` | 开启/关闭「允许外部截图（冻结背景）」 |
| `Ctrl+S` | 一键截取面板图并复制到剪贴板（同时存为 `panel_screenshot.png`） |
| `Esc` | 隐藏到系统托盘 |

## 致谢
- 音频转发底层基于开源项目 [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy)。

## License

[MITNC-1.0](LICENSE) © Abto-467
