# Virtual Microphone

将任意应用程序的音频（如浏览器、Spotify）捕获后，与麦克风混音，再路由到虚拟音频设备（VB-Audio Cable A），使 TeamSpeak 等通话软件可以将其作为麦克风输入。

## 功能特性

- **进程级音频捕获**：使用 Windows WASAPI Process Loopback，仅捕获目标进程的音频，不影响其他程序（无回声）
- **麦克风混音**：可将真实麦克风与应用音频混合输出
- **独立增益控制**：分别调节音频来源和麦克风的音量（0%–200%）
- **图形界面**：基于 Tkinter 的简洁 GUI，无需命令行操作

## 系统要求

- Windows 10 20H1（Build 19041）或更高版本
- Python 3.10+
- [VB-Audio Virtual Cable A](https://vb-audio.com/Cable/)（免费）— 安装后需重启

## 安装

```bash
pip install -r requirements.txt
```

依赖项：

| 包 | 用途 |
|---|---|
| `pyaudiowpatch` | WASAPI 音频流输入/输出 |
| `pycaw` | 枚举系统音频会话 |
| `psutil` | 获取进程信息 |
| `numpy` | PCM 数据格式转换 |

## 使用方法

双击 `run.bat` 或在终端运行：

```bash
python virtual_mic.py
```

**操作步骤：**

1. 安装 VB-Audio Cable A 并重启电脑
2. 启动程序，点击「刷新」加载正在播放音频的应用（如浏览器、Spotify）
3. **音频来源应用** — 选择要捕获音频的进程
4. **输出设备** — 选择 `CABLE A Input`
5. **麦克风来源** — 选择真实麦克风（可选）
6. 调整增益后点击「开始路由」
7. 在 TeamSpeak 中将麦克风设置为 `CABLE A Output`

## 文件结构

```
virtual_mic.py        # 主程序，GUI 及音频路由逻辑
process_capture.py    # WASAPI 进程级音频捕获（纯 ctypes 实现）
requirements.txt      # Python 依赖列表
run.bat               # 一键启动脚本
```
