#!/usr/bin/env python3
"""
Virtual Microphone — per-process audio capture via WASAPI Process Loopback,
optional microphone mix, routed to a virtual audio device.

Requirements:
    pip install pyaudiowpatch pycaw psutil numpy

System dependency:
    VB-Audio Virtual Cable A (free) — https://vb-audio.com/Cable/
    Windows 10 20H1 (Build 19041+) required for per-process capture.
    After installing Cable A, reboot.

Echo-free design:
    WASAPI AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK captures ONLY the
    target process's audio stream at the OS audio graph level — completely
    independent of loopback devices.  TeamSpeak playback (a different PID)
    is never included.
"""

import threading
import tkinter as tk
from tkinter import ttk, messagebox

import numpy as np
import pyaudiowpatch as pyaudio
from pycaw.pycaw import AudioUtilities

from process_capture import ProcessLoopbackCapture

# Output format constants (fixed: the virtual cable expects these)
RATE     = 48000
CHANNELS = 2
CHUNK    = 1024   # frames per output write


def _to_float32(raw: bytes, is_float: bool, bits_per_sample: int) -> np.ndarray:
    """Convert raw PCM bytes from WASAPI capture to float32 [-1, 1]."""
    if is_float:
        return np.frombuffer(raw, dtype=np.float32).copy()
    if bits_per_sample == 16:
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if bits_per_sample == 32:
        return np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    # Fallback: treat as float32
    return np.frombuffer(raw, dtype=np.float32).copy()


def _to_stereo(arr: np.ndarray, src_channels: int) -> np.ndarray:
    """Ensure the array is stereo (2-channel interleaved)."""
    if src_channels == 2:
        return arr
    if src_channels == 1:
        return np.repeat(arr, 2)
    # > 2 channels: keep first two
    return arr.reshape(-1, src_channels)[:, :2].flatten().copy()


class VirtualMicApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Virtual Microphone")
        self.root.resizable(False, False)

        self.pa = pyaudio.PyAudio()
        self.running = False
        self.thread: threading.Thread | None = None
        self._audio_apps: dict[str, int] = {}   # display_name → pid
        self._outputs: dict[str, int] = {}       # name → device_index
        self._mic_inputs: dict[str, int] = {}    # name → device_index

        self._build_ui()
        self._load_audio_apps()
        self._load_outputs()
        self._load_mics()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        p = dict(padx=10, pady=5)
        f = tk.Frame(self.root, padx=18, pady=14)
        f.pack(fill=tk.BOTH, expand=True)

        tk.Label(f, text="Virtual Microphone", font=("Segoe UI", 13, "bold")).grid(
            row=0, column=0, columnspan=3, pady=(0, 10)
        )

        tk.Label(f, text="音频来源应用:").grid(row=1, column=0, sticky="w", **p)
        self._src_var = tk.StringVar()
        self._src_box = ttk.Combobox(f, textvariable=self._src_var, width=36, state="readonly")
        self._src_box.grid(row=1, column=1, **p)
        tk.Button(f, text="刷新", command=self._load_audio_apps, width=6).grid(row=1, column=2, **p)

        tk.Label(f, text="输出设备:").grid(row=2, column=0, sticky="w", **p)
        self._out_var = tk.StringVar()
        self._out_box = ttk.Combobox(f, textvariable=self._out_var, width=36, state="readonly")
        self._out_box.grid(row=2, column=1, **p)

        tk.Label(f, text="麦克风来源:").grid(row=3, column=0, sticky="w", **p)
        self._mic_var = tk.StringVar()
        self._mic_box = ttk.Combobox(f, textvariable=self._mic_var, width=36, state="readonly")
        self._mic_box.grid(row=3, column=1, **p)
        tk.Button(f, text="刷新", command=self._load_mics, width=6).grid(row=3, column=2, **p)

        tk.Label(f, text="音频增益:").grid(row=4, column=0, sticky="w", **p)
        self._vol = tk.DoubleVar(value=1.0)
        tk.Scale(
            f, variable=self._vol, from_=0.0, to=2.0, resolution=0.05,
            orient=tk.HORIZONTAL, length=200, showvalue=False,
        ).grid(row=4, column=1, sticky="w", **p)
        self._vol_lbl = tk.Label(f, text="100%", width=5)
        self._vol_lbl.grid(row=4, column=2)
        self._vol.trace_add("write", lambda *_: self._vol_lbl.config(
            text=f"{int(self._vol.get() * 100)}%"
        ))

        tk.Label(f, text="麦克风增益:").grid(row=5, column=0, sticky="w", **p)
        self._mic_vol = tk.DoubleVar(value=1.0)
        tk.Scale(
            f, variable=self._mic_vol, from_=0.0, to=2.0, resolution=0.05,
            orient=tk.HORIZONTAL, length=200, showvalue=False,
        ).grid(row=5, column=1, sticky="w", **p)
        self._mic_vol_lbl = tk.Label(f, text="100%", width=5)
        self._mic_vol_lbl.grid(row=5, column=2)
        self._mic_vol.trace_add("write", lambda *_: self._mic_vol_lbl.config(
            text=f"{int(self._mic_vol.get() * 100)}%"
        ))

        bf = tk.Frame(f)
        bf.grid(row=6, column=0, columnspan=3, pady=12)
        self._btn_start = tk.Button(
            bf, text="开始路由", command=self._start,
            bg="#43a047", fg="white", width=10, font=("Segoe UI", 10),
        )
        self._btn_start.pack(side=tk.LEFT, padx=6)
        self._btn_stop = tk.Button(
            bf, text="停止", command=self._stop,
            bg="#e53935", fg="white", width=10, font=("Segoe UI", 10),
            state=tk.DISABLED,
        )
        self._btn_stop.pack(side=tk.LEFT, padx=6)

        sf = tk.Frame(f)
        sf.grid(row=7, column=0, columnspan=3)
        self._dot = tk.Label(sf, text="●", fg="#9e9e9e", font=("Segoe UI", 14))
        self._dot.pack(side=tk.LEFT)
        self._status_lbl = tk.Label(sf, text="就绪", fg="#9e9e9e", font=("Segoe UI", 9))
        self._status_lbl.pack(side=tk.LEFT, padx=4)

        tk.Label(
            f,
            text=(
                "使用说明:\n"
                "1. 安装 VB-Audio Cable A 后重启 (无需 Cable B)\n"
                "2. 点击「刷新」，选择正在播放音频的应用 (如浏览器、Spotify)\n"
                "3. 输出选「CABLE A Input」\n"
                "4. TeamSpeak 麦克风设为「CABLE A Output」\n"
                "需要 Windows 10 20H1 (Build 19041) 或更高版本"
            ),
            justify=tk.LEFT, fg="#757575", font=("Segoe UI", 8),
        ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(8, 0))

    # ── Data loading ──────────────────────────────────────────────────────────

    def _load_audio_apps(self):
        self._audio_apps = {}
        try:
            seen_pids: set[int] = set()
            for session in AudioUtilities.GetAllSessions():
                if session.Process is not None:
                    pid = session.Process.pid
                    if pid not in seen_pids:
                        seen_pids.add(pid)
                        display = f"{session.Process.name()}  (PID {pid})"
                        self._audio_apps[display] = pid
        except Exception:
            pass

        self._src_box["values"] = list(self._audio_apps)
        if self._audio_apps:
            self._src_box.current(0)
        else:
            self._src_var.set("")

    def _load_outputs(self):
        self._outputs = {}
        preferred: str | None = None
        for i in range(self.pa.get_device_count()):
            info = self.pa.get_device_info_by_index(i)
            if info["maxOutputChannels"] > 0:
                name: str = info["name"]
                self._outputs[name] = i
                if "cable input" in name.lower() and "cable b" not in name.lower():
                    preferred = name
        self._out_box["values"] = list(self._outputs)
        if preferred:
            self._out_var.set(preferred)
        elif self._outputs:
            self._out_box.current(0)

    def _load_mics(self):
        self._mic_inputs = {}
        try:
            wasapi_idx = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
        except Exception:
            wasapi_idx = -1

        loopback_indices = {
            int(lb["index"]) for lb in self.pa.get_loopback_device_info_generator()
        }
        for i in range(self.pa.get_device_count()):
            info = self.pa.get_device_info_by_index(i)
            if info.get("hostApi") != wasapi_idx:
                continue
            if info["maxInputChannels"] == 0:
                continue
            if i in loopback_indices:
                continue
            self._mic_inputs[info["name"]] = i

        self._mic_box["values"] = ["无 (不混合麦克风)"] + list(self._mic_inputs)
        self._mic_box.current(0)

    # ── Controls ──────────────────────────────────────────────────────────────

    def _start(self):
        if not self._src_var.get():
            messagebox.showwarning("未选择来源", "请先选择音频来源应用。")
            return
        if not self._out_var.get():
            messagebox.showwarning(
                "未找到输出设备",
                "未找到 CABLE A Input。\n请先安装 VB-Audio Virtual Cable 并重启。",
            )
            return
        self.running = True
        self.thread = threading.Thread(target=self._audio_loop, daemon=True)
        self.thread.start()
        self._btn_start.config(state=tk.DISABLED)
        self._btn_stop.config(state=tk.NORMAL)
        self._set_status("运行中…", "#43a047")

    def _stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=5)
        self._btn_start.config(state=tk.NORMAL)
        self._btn_stop.config(state=tk.DISABLED)
        self._set_status("已停止", "#9e9e9e")

    def _set_status(self, text: str, color: str):
        self.root.after(0, lambda: (
            self._status_lbl.config(text=text, fg=color),
            self._dot.config(fg=color),
        ))

    # ── Audio thread ──────────────────────────────────────────────────────────

    def _audio_loop(self):
        pid = self._audio_apps.get(self._src_var.get())
        if pid is None:
            self._set_status("错误: 未找到目标应用", "#e53935")
            return

        out_idx = self._outputs.get(self._out_var.get())
        if out_idx is None:
            self._set_status("错误: 输出设备消失", "#e53935")
            return

        mic_idx = self._mic_inputs.get(self._mic_var.get())

        # ── Start WASAPI process loopback capture ─────────────────────────────
        self._set_status("正在连接进程音频…", "#fb8c00")
        capture = ProcessLoopbackCapture(pid)
        try:
            capture.start()
        except Exception as exc:
            msg = str(exc)
            self.root.after(0, lambda: messagebox.showerror("进程音频错误", msg))
            self._set_status("错误", "#e53935")
            return

        # Number of raw bytes per CHUNK frames in the capture format
        cap_chunk_bytes = CHUNK * capture.block_align
        silence = np.zeros(CHUNK * CHANNELS, dtype=np.float32)

        s_out = mic_stream = None
        mic_channels = 2

        try:
            s_out = self.pa.open(
                format=pyaudio.paFloat32,
                channels=CHANNELS,
                rate=RATE,
                output=True,
                output_device_index=out_idx,
                frames_per_buffer=CHUNK,
            )

            if mic_idx is not None:
                mic_info = self.pa.get_device_info_by_index(mic_idx)
                mic_channels = min(int(mic_info["maxInputChannels"]), 2)
                mic_stream = self.pa.open(
                    format=pyaudio.paInt16,
                    channels=mic_channels,
                    rate=RATE,
                    input=True,
                    input_device_index=mic_idx,
                    frames_per_buffer=CHUNK,
                )

            self._set_status("运行中…", "#43a047")

            # ── Main mix loop ─────────────────────────────────────────────────
            while self.running:
                if capture.error is not None:
                    raise capture.error

                raw = capture.read(cap_chunk_bytes)
                if raw is None:
                    app_arr = silence.copy()
                else:
                    app_arr = _to_float32(raw, capture.is_float, capture.bits_per_sample)
                    app_arr = _to_stereo(app_arr, capture.channels)
                    # Ensure exactly CHUNK * CHANNELS samples
                    target = CHUNK * CHANNELS
                    if len(app_arr) > target:
                        app_arr = app_arr[:target]
                    elif len(app_arr) < target:
                        app_arr = np.pad(app_arr, (0, target - len(app_arr)))

                app_arr = app_arr * self._vol.get()

                if mic_stream is not None:
                    mic_raw = mic_stream.read(CHUNK, exception_on_overflow=False)
                    mic_arr = (np.frombuffer(mic_raw, dtype=np.int16)
                               .astype(np.float32) / 32768.0)
                    if mic_channels == 1 and CHANNELS == 2:
                        mic_arr = np.repeat(mic_arr, 2)
                    elif mic_channels == 2 and CHANNELS == 1:
                        mic_arr = mic_arr.reshape(-1, 2).mean(axis=1)
                    mic_arr = mic_arr * self._mic_vol.get()
                    mixed = np.clip(app_arr + mic_arr, -1.0, 1.0)
                else:
                    mixed = np.clip(app_arr, -1.0, 1.0)

                s_out.write(mixed.astype(np.float32).tobytes())

        except Exception as exc:
            msg = str(exc)
            self.root.after(0, lambda: messagebox.showerror("音频错误", msg))
            self._set_status("错误", "#e53935")
        finally:
            capture.stop()
            for stream in (s_out, mic_stream):
                if stream:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass

    def on_close(self):
        self._stop()
        self.pa.terminate()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = VirtualMicApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()
