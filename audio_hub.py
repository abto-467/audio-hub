# -*- coding: utf-8 -*-
"""平板音频路由中枢：OPPO 平板无线/USB 音频转发 + 悬浮音量控制面板。

功能概览：
    1. 自动发现并连接平板（优先 USB，其次 Wi-Fi ADB + MAC 自动重定位）
    2. 采集 scrcpy 实时日志与抖动遥测，支持动态缓冲、静音与音频峰值显示
    3. 高 DPI 超采样悬浮面板（展开 / 迷你胶囊 / 托盘驻留）

音量曲线说明：
    Windows 的音量是线性的，而人耳是对数的。感知映射 act = pos ** 2.6
    把常用的低音量区行程放大，面板仍显示与系统音量合成器一致的真实百分比。
"""

import collections
import concurrent.futures
import ctypes
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes

import tkinter as tk
from PIL import (
    Image,
    ImageChops,
    ImageDraw,
    ImageEnhance,
    ImageFilter,
    ImageFont,
    ImageTk,
)
from pycaw.pycaw import AudioUtilities

try:
    import numpy as np
except Exception:
    np = None

try:
    import psutil
except Exception:
    psutil = None

# 快速会话枚举：直接走 IMMDevice.Activate，绕开 pycaw 的慢包装层。
try:
    import comtypes
    from comtypes import CLSCTX_ALL as _CLS_ALL, CLSCTX_INPROC_SERVER as _CLS_INPROC
    from pycaw.pycaw import (
        AudioSession,
        IAudioMeterInformation,
        IAudioSessionControl2,
        IAudioSessionManager2,
    )
    from pycaw.api.mmdeviceapi import IMMDeviceEnumerator, PROPERTYKEY
    from pycaw.constants import CLSID_MMDeviceEnumerator, EDataFlow, ERole, STGM
    _FAST_ENUM = True
except Exception:
    _FAST_ENUM = False

# ------------------------------------------------------------------ 路径与日志
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(BASE, "audio_hub.json")
FLAG = os.path.join(BASE, ".audio_hub_show")
LOG_PATH = os.path.join(BASE, "audio_hub.log")
LOG_BAK = os.path.join(BASE, "audio_hub.log.1")
LOG_MAX_BYTES = 256 * 1024

TOOLS = os.path.join(BASE, "tools", "scrcpy-win64-v5.0.1")
ADB = os.path.join(TOOLS, "adb.exe")
SCRCPY = os.path.join(TOOLS, "scrcpy.exe")
EXE_NAME = "scrcpy.exe"

_NO_WIN = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_IS_PYTHONW = bool(getattr(sys, "frozen", False)) or sys.executable.lower().endswith("pythonw.exe")
_LOG_LOCK = threading.Lock()


def log(msg, level="INFO"):
    """写入滚动日志文件；诊断模式下同步输出到控制台。"""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = "%s [%s] %s" % (ts, level, msg)
    with _LOG_LOCK:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= LOG_MAX_BYTES:
                if os.path.exists(LOG_BAK):
                    os.remove(LOG_BAK)
                os.replace(LOG_PATH, LOG_BAK)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if not _IS_PYTHONW and sys.stdout is not None:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except Exception:
                pass


def adb_run(args, timeout=12, text=False):
    """调用 adb 且绝不弹出控制台窗口。"""
    kw = dict(
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=_NO_WIN,
    )
    if text:
        kw.update(encoding="utf-8", errors="replace")
    return subprocess.run([ADB] + list(args), **kw)


# ------------------------------------------------------------------ 常量与配置
CURVE = 2.6
TICK_MS = 1000      # 后台状态轮询周期（1s，降低空闲唤醒；事件与重连均实时触发）
FRAME_MS = 33       # 活跃态 30 FPS 流畅液态渲染（空闲/任务栏态自动降频，托盘隐藏完全停帧）
FRAME_IDLE_MS = 160 # 桌面静态可见态省电采样周期 (~6 FPS，检测到背景变化立即升回 30 FPS)
FRAME_MINI_MS = 250 # 任务栏迷你态静止省电周期 (4 FPS，悬停/拖动立即升回 30 FPS)
BUFFER_PRESETS = (200, 350, 600, 800)

DEFAULTS = {
    "vol": 0.4475,
    "muted": False,
    "mini": False,
    "theme": "light",
    "glass_clear": 0.84,   # 透明度（0=偏实，1=极高透明）
    "glass_blur": 0.32,    # 磨砂度（0=纯净透明镜片，1=强磨砂）
    "pos": None,
    "pos_mini": None,
    "mini_tb_x": None,
    "mini_tb_avoid": True,
    "tablet_net": "",
    "tablet_mac": "",
    "buffer": 600,
    "bitrate": "128K",
    "audio_dup": False,
    "sync_tablet_vol": True,
    "tray_hinted": False,
}


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def act_of(pos):
    """滑块位置 -> 实际线性音量（0~1）"""
    return clamp(pos) ** CURVE


def pos_of(act):
    """实际线性音量 -> 滑块感知位置（0~1）"""
    return clamp(act) ** (1.0 / CURVE)


def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        with open(CONF, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return cfg
        for k, v in data.items():
            if k == "vol":
                # 兼容旧版 {"tablet": 0.44, "phone": 0.4} 格式
                if isinstance(v, dict):
                    cfg["vol"] = clamp(float(v.get("tablet", DEFAULTS["vol"])))
                else:
                    cfg["vol"] = clamp(float(v))
            elif k in ("phone_ip", "link"):
                continue
            else:
                cfg[k] = v
    except Exception as e:
        log("读取配置失败，使用默认值: %r" % (e,), "WARN")
    return cfg


def save_cfg(cfg):
    try:
        tmp = CONF + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONF)
    except Exception as e:
        log("保存配置失败: %r" % (e,), "WARN")


# -------------------------------------------------------------- 网络与设备发现
def tcp_probe_detail(ip, port, timeout=1.0):
    """快速探测 TCP 端口状态：open / refused(设备在线但端口未开) / unreachable。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((ip, int(port)))
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except OSError as e:
        if getattr(e, "winerror", 0) == 10061:
            return "refused"
        return "unreachable"
    except Exception:
        return "unreachable"
    finally:
        try:
            s.close()
        except Exception:
            pass


def tcp_probe(ip, port, timeout=1.0):
    """快速探测 TCP 端口连通性，避免 adb connect 在失联 IP 上干等 12 秒。"""
    return tcp_probe_detail(ip, port, timeout=timeout) == "open"


def local_ipv4_prefixes(fallback_ip=""):
    """收集本机活跃 IPv4 /24 网段前缀（兼容多网卡、热点切换，过滤代理/隧道虚拟网卡）。"""
    prefixes = []

    def add_ip(ip):
        if not ip or ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
            return
        parts = ip.split(".")
        if len(parts) != 4:
            return
        try:
            o1, o2 = int(parts[0]), int(parts[1])
        except ValueError:
            return
        # 跳过 Tailscale / CGNAT (100.64.0.0/10) 等虚拟隧道网段
        if o1 == 100 and 64 <= o2 <= 127:
            return
        p = ".".join(parts[:3])
        if p not in prefixes:
            prefixes.append(p)

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            add_ip(s.getsockname()[0])
        except Exception:
            pass
        finally:
            s.close()
    except Exception:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add_ip(info[4][0])
    except Exception:
        pass

    if fallback_ip and "." in fallback_ip:
        add_ip(fallback_ip)
    if not prefixes:
        prefixes.append("192.168.1")
    return prefixes


def arp_lookup(mac):
    """在 Windows ARP 表里按 MAC 查出当前有效 IP。"""
    want = (mac or "").strip().lower().replace(":", "-")
    if not want:
        return []
    try:
        r = subprocess.run(
            ["arp", "-a"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8,
            creationflags=_NO_WIN,
        )
        txt = (r.stdout or b"").decode("gbk", errors="replace")
    except Exception:
        return []
    hits = []
    for line in txt.splitlines():
        if want not in line.lower().replace(":", "-"):
            continue
        m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
        if not m:
            continue
        ip = m.group(1)
        if ip.startswith("169.254.") or ip.endswith(".0") or ip.endswith(".255"):
            continue
        if ip not in hits:
            hits.append(ip)
    return hits


def scan_subnet(prefix, per_timeout=350, workers=64, settle=1.0):
    """并发 ping 一个 /24，将存活设备刷入 ARP 表。"""
    if not prefix:
        return 0.0

    def one(octet):
        ip = "%s.%d" % (prefix, octet)
        try:
            subprocess.run(
                ["ping", "-n", "1", "-w", str(per_timeout), ip],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=per_timeout / 1000.0 + 1.5,
                creationflags=_NO_WIN,
            )
        except Exception:
            pass

    t0 = time.time()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(one, range(1, 255)))
    except Exception:
        pass
    time.sleep(settle)
    return time.time() - t0


# -------------------------------------------------------------- Windows 音频会话
class AudioTracker:
    """高效查询 scrcpy 音频会话、静音状态、实时峰值与当前默认输出设备（COM 实例与会话持久化缓存）。"""

    def __init__(self):
        self._ep_names = {}
        self._last_ep_id = None
        self._enumerator = None
        self._cached_sess = None
        self._cached_pid = None
        self._last_ep_check = 0.0
        self._meter_pid = None
        self._meter_iface = None
        if _FAST_ENUM:
            self._pk_name = PROPERTYKEY()
            self._pk_name.fmtid = comtypes.GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}")
            self._pk_name.pid = 14
        else:
            self._pk_name = None

    def _get_enumerator(self):
        if self._enumerator is None and _FAST_ENUM:
            self._enumerator = comtypes.CoCreateInstance(
                CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, _CLS_INPROC
            )
        return self._enumerator

    def _endpoint_info(self, enumerator):
        dev = enumerator.GetDefaultAudioEndpoint(
            EDataFlow.eRender.value, ERole.eMultimedia.value
        )
        ep_id = dev.GetId()
        name = self._ep_names.get(ep_id)
        if name is None:
            try:
                ps = dev.OpenPropertyStore(STGM.STGM_READ.value)
                name = str(ps.GetValue(self._pk_name).GetValue() or "默认输出设备")
            except Exception:
                name = "默认输出设备"
            self._ep_names[ep_id] = name
        return dev, ep_id, name

    def _reset_cached_session(self):
        self._cached_sess = None
        self._cached_pid = None
        self._meter_pid = None
        self._meter_iface = None

    def query(self, exe_name=EXE_NAME, target_pid=None):
        """优先走已缓存会话快路径（<0.1ms，零进程枚举），仅在 PID/端点变更时重扫。"""
        now = time.monotonic()
        ep_id = self._last_ep_id
        ep_name = self._ep_names.get(ep_id, "默认输出设备") if ep_id else "默认输出设备"
        ep_changed = False

        # 周期检查默认输出设备是否切换（每 2.5s 检查一次，或在首次/未命中时检查）
        if _FAST_ENUM and (ep_id is None or now - self._last_ep_check >= 2.5):
            self._last_ep_check = now
            try:
                enumerator = self._get_enumerator()
                _dev, new_ep_id, new_ep_name = self._endpoint_info(enumerator)
                if new_ep_id and ep_id and new_ep_id != ep_id:
                    old_name = self._ep_names.get(ep_id, ep_id)
                    log("默认输出设备已切换: %s -> %s" % (old_name, new_ep_name))
                    ep_changed = True
                    self._reset_cached_session()
                if new_ep_id:
                    self._last_ep_id = ep_id = new_ep_id
                    ep_name = self._ep_names.get(new_ep_id, new_ep_name)
            except Exception:
                self._enumerator = None

        # 已知 scrcpy 未运行：无需枚举任何会话，直接零开销返回
        if target_pid is not None and target_pid <= 0:
            self._reset_cached_session()
            return {
                "session": None,
                "pid": None,
                "endpoint_id": ep_id,
                "endpoint_name": ep_name,
                "muted": False,
                "peak": 0.0,
            }

        # 快路径：已缓存的 scrcpy 会话与当前 PID 一致且输出设备未切换
        if (
            not ep_changed
            and self._cached_sess is not None
            and self._cached_pid is not None
            and (target_pid is None or self._cached_pid == target_pid)
        ):
            try:
                st = self._cached_sess.State
                if st != 2:  # 未 Expired
                    muted = bool(self._cached_sess.SimpleAudioVolume.GetMute())
                    return {
                        "session": self._cached_sess,
                        "pid": self._cached_pid,
                        "endpoint_id": ep_id,
                        "endpoint_name": ep_name,
                        "muted": muted,
                        "peak": 0.0,
                    }
            except Exception:
                pass
            self._reset_cached_session()

        sessions = []
        if _FAST_ENUM:
            try:
                enumerator = self._get_enumerator()
                dev, ep_id, ep_name = self._endpoint_info(enumerator)
                self._last_ep_check = now
                if ep_id:
                    self._last_ep_id = ep_id
                iface = dev.Activate(IAudioSessionManager2._iid_, _CLS_ALL, None)
                mgr = iface.QueryInterface(IAudioSessionManager2)
                se = mgr.GetSessionEnumerator()
                for i in range(se.GetCount()):
                    ctl = se.GetSession(i)
                    if ctl is None:
                        continue
                    ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                    if ctl2 is not None:
                        sessions.append(AudioSession(ctl2))
            except Exception:
                self._enumerator = None
                sessions = self._fallback_sessions()
        else:
            sessions = self._fallback_sessions()

        best_sess, best_pid = None, None
        want = exe_name.lower()
        for s in sessions:
            try:
                if target_pid is not None:
                    # 直接通过 COM GetProcessId 匹配，绕开昂贵的 psutil.Process 构造
                    spid = int(s._ctl.GetProcessId()) if hasattr(s, "_ctl") else None
                    if spid != target_pid:
                        continue
                    if not s.SimpleAudioVolume or s.State == 2:
                        continue
                    best_sess, best_pid = s, spid
                    if s.State == 1:
                        break
                    continue
                p = s.Process
                if not p or (p.name() or "").lower() != want:
                    continue
                if not s.SimpleAudioVolume:
                    continue
                if s.State == 2:   # Expired
                    continue
                if s.State == 1:   # Active
                    best_sess, best_pid = s, p.pid
                    break
                if best_sess is None:
                    best_sess, best_pid = s, p.pid
            except Exception:
                continue

        self._cached_sess = best_sess
        self._cached_pid = best_pid
        muted = False
        peak = 0.0
        if best_sess is not None:
            try:
                muted = bool(best_sess.SimpleAudioVolume.GetMute())
            except Exception:
                pass
            if _FAST_ENUM:
                if best_pid != self._meter_pid:
                    try:
                        self._meter_iface = best_sess._ctl.QueryInterface(IAudioMeterInformation)
                        self._meter_pid = best_pid
                    except Exception:
                        self._meter_iface = None
                        self._meter_pid = None
                if self._meter_iface is not None:
                    try:
                        peak = clamp(float(self._meter_iface.GetPeakValue()))
                    except Exception:
                        self._meter_iface = None
                        self._meter_pid = None
        else:
            self._meter_pid = None
            self._meter_iface = None

        return {
            "session": best_sess,
            "pid": best_pid,
            "endpoint_id": ep_id,
            "endpoint_name": ep_name,
            "muted": muted,
            "peak": peak,
        }

    def read_peak(self):
        """仅读已缓存会话的音频峰值（< 0.1 ms），供可见态动画使用。"""
        if self._meter_iface is None:
            return 0.0
        try:
            return clamp(float(self._meter_iface.GetPeakValue()))
        except Exception:
            self._meter_iface = None
            self._meter_pid = None
            return 0.0

    @staticmethod
    def _fallback_sessions():
        try:
            return AudioUtilities.GetAllSessions()
        except Exception:
            return []


def write_volume(sess, value):
    if sess is not None and sess.SimpleAudioVolume:
        try:
            sess.SimpleAudioVolume.SetMasterVolume(clamp(value), None)
            return True
        except Exception:
            pass
    return False


def write_mute(sess, muted):
    if sess is not None and sess.SimpleAudioVolume:
        try:
            sess.SimpleAudioVolume.SetMute(1 if muted else 0, None)
            return True
        except Exception:
            pass
    return False


# ------------------------------------------------------------------ 进程辅助
def hide_process_windows(pid, tries=5, interval=0.25):
    """兜底隐藏子进程意外弹出的顶层窗口。"""
    user32 = ctypes.windll.user32
    hits = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        buf = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(buf))
        if buf.value == pid:
            user32.ShowWindow(hwnd, 0)
            hits.append(hwnd)
        return True

    for _ in range(tries):
        hits.clear()
        user32.EnumWindows(_cb, 0)
        if hits:
            return len(hits)
        time.sleep(interval)
    return 0


# ------------------------------------------------------------------ 音频中枢内核
class Hub:
    """平板音频转发进程生命周期管理、智能重连与流健康遥测。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.proc = None
        self.enabled = True
        self.busy = False
        self.tries = 0
        self.next_try = 0.0
        self.err = ""
        self.started = 0.0
        self.shutting = False
        self.conn_mode = ""        # "USB" / "Wi-Fi" / ""
        self.active_serial = ""
        self._last_scan = 0.0
        self._last_refused_log = 0.0
        self._usb_tcpip_serial = ""
        self._jitter_ts = collections.deque(maxlen=64)
        self._log_tail = collections.deque(maxlen=40)
        self._last_err_hint = ""
        self._resume_pending = False
        self._lock = threading.Lock()
        self._vol_proc = None
        self._vol_gen = 0
        self._tablet_vol = None   # (cur, vmin, vmax, seq)
        self._tablet_vol_seq = 0
        self.on_tablet_vol = None

    # ---------- 状态查询
    def alive(self):
        p = self.proc
        try:
            return p is not None and p.poll() is None
        except Exception:
            return False

    def jitter_count(self, window_sec=20.0):
        now = time.time()
        with self._lock:
            return sum(1 for t in self._jitter_ts if now - t <= window_sec)

    def health_text(self):
        if not self.alive():
            return "未传输"
        n = self.jitter_count(20.0)
        if n >= 3:
            return "网络抖动"
        if n >= 1:
            return "轻微波动"
        return "稳定"

    def status_text(self):
        if not self.enabled:
            return "已关闭"
        if self.alive():
            if self.jitter_count(15.0) >= 3:
                return "网络抖动"
            return "运行中"
        if self.busy:
            return "连接中…"
        if self.err:
            return self.err
        if self.tries >= 4:
            return "等待重连"
        return "等待连接"

    # ---------- 控制
    def retry(self):
        """清零退避并立即尝试连接。"""
        log("触发立即重连")
        self.enabled = True
        self.tries = 0
        self.next_try = 0.0
        self.err = ""
        self._last_err_hint = ""
        if not self.busy and not self.alive():
            self._kick(time.time())

    def toggle(self):
        self.enabled = not self.enabled
        if self.enabled:
            log("用户开启音频转发")
            self.tries = 0
            self.next_try = 0.0
            self.err = ""
            self._last_err_hint = ""
        else:
            log("用户关闭音频转发")
            self._kill()

    def restart(self):
        """参数变更后平滑重启转发进程。"""
        log("重启 scrcpy 以应用新参数 (buffer=%s, audio_dup=%s)" % (
            self.cfg.get("buffer"), self.cfg.get("audio_dup")))
        self._kill()
        if self.enabled:
            self.tries = 0
            self.next_try = 0.0
            self.err = ""
            if not self.busy:
                self._kick(time.time())

    def on_system_resume(self):
        """系统从睡眠唤醒后标记立即重连（由主线程 tick 消费）。"""
        self._resume_pending = True

    def _kill(self):
        self._stop_vol_watcher()
        p = self.proc
        self.proc = None
        self.conn_mode = ""
        self.active_serial = ""
        with self._lock:
            self._jitter_ts.clear()
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3.5)
                except subprocess.TimeoutExpired:
                    p.kill()
        except Exception:
            pass

    def stop_all(self):
        self.shutting = True
        self._kill()

    def quick_stop(self, grace=0.55):
        """关机前抢先结束 scrcpy，让平板端释放 Remote Submix 恢复扬声器。"""
        log("收到系统关机通知，执行快速收尾", "WARN")
        self.shutting = True
        self.enabled = False
        self._stop_vol_watcher()
        p = self.proc
        self.proc = None
        if p is not None:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        time.sleep(grace)

    def tick(self):
        if self._resume_pending:
            self._resume_pending = False
            log("检测到系统休眠唤醒，重置重连退避")
            if self.enabled and not self.alive():
                self.tries = 0
                self.next_try = 0.0
                self.err = ""

        now = time.time()
        if not self.enabled or self.shutting:
            return
        if self.alive():
            if now - self.started > 10:
                self.tries = 0
            return
        # 刚退出时检查日志里是否捕获到明确错误原因
        if self._last_err_hint and not self.err:
            self.err = self._last_err_hint
        if self.busy or now < self.next_try:
            return
        if self.tries >= 4:
            self.next_try = now + 20
            self._kick(now, count=False)
            return
        self._kick(now)

    def _kick(self, now, count=True):
        self.busy = True
        if count:
            self.tries += 1
            self.next_try = now + 5

        def work():
            try:
                ok, err = self._start_tablet()
                if not ok:
                    self.err = err
                    self.conn_mode = ""
                    self.active_serial = ""
            except Exception as e:
                self.err = "启动异常"
                log("启动线程异常: %r" % (e,), "ERROR")
            finally:
                self.busy = False

        threading.Thread(target=work, name="hub-connect", daemon=True).start()

    # ---------- 设备连接与启动
    def _cleanup_orphan_scrcpy(self):
        """清理异常退出遗留的纯音频 scrcpy 进程，避免双倍叠音。"""
        if psutil is None:
            return
        cur_pid = self.proc.pid if self.proc is not None else -1
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if (p.info.get("name") or "").lower() != EXE_NAME:
                    continue
                if p.info["pid"] == cur_pid:
                    continue
                cmd = " ".join(p.info.get("cmdline") or [])
                if "--no-video" in cmd and "--audio-source=" in cmd:
                    log("清理残留音频 scrcpy 进程 PID=%d" % p.info["pid"], "WARN")
                    p.terminate()
                    p.wait(timeout=2)
            except Exception:
                continue

    def _devices(self):
        try:
            out = adb_run(["devices"], timeout=8, text=True)
            if out.returncode != 0:
                adb_run(["start-server"], timeout=10)
                out = adb_run(["devices"], timeout=8, text=True)
        except Exception as e:
            log("adb devices 失败: %r" % (e,), "WARN")
            return []
        res = []
        for line in (out.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                res.append((parts[0], parts[1]))
        return res

    def _pick_tablet(self):
        devs = self._devices()
        # 清理处于 offline 状态的无线连接，避免 adb connect 返回 already connected 却卡死
        cleaned = False
        for serial, state in devs:
            if state == "offline" and ":" in serial:
                log("清理 offline 无线设备: %s" % serial, "WARN")
                try:
                    adb_run(["disconnect", serial], timeout=5)
                    cleaned = True
                except Exception:
                    pass
        if cleaned:
            devs = self._devices()

        online = [s for s, st in devs if st == "device"]
        refused_ip = None
        if not online:
            net = (self.cfg.get("tablet_net") or "").strip()
            if net:
                ip, _, port = net.partition(":")
                port = int(port) if port.isdigit() else 5555
                st_probe = tcp_probe_detail(ip, port, timeout=1.2)
                if st_probe == "open":
                    try:
                        r = adb_run(["connect", net], timeout=8, text=True)
                        log("adb connect %s -> %s" % (net, (r.stdout or "").strip()))
                    except Exception as e:
                        log("adb connect 异常: %r" % (e,), "WARN")
                    devs = self._devices()
                    online = [s for s, st in devs if st == "device"]
                elif st_probe == "refused":
                    mac = (self.cfg.get("tablet_mac") or "").strip()
                    arp_hits = arp_lookup(mac) if mac else []
                    if not mac or not arp_hits or ip in arp_hits:
                        refused_ip = ip
                        now = time.time()
                        if now - self._last_refused_log >= 120:
                            self._last_refused_log = now
                            log(
                                "平板在线(%s)但端口 %d 被拒绝(10061)，可能已重启；请插 USB 线一次自动重新开启无线 ADB"
                                % (ip, port),
                                "WARN",
                            )
                else:
                    log("端口探测不可达: %s" % net)

        if not online and not refused_ip:
            found_net, found_refused = self._rediscover_tablet()
            if found_net:
                devs = self._devices()
                online = [s for s, st in devs if st == "device"]
            elif found_refused:
                refused_ip = found_refused

        if not online:
            if any(st == "unauthorized" for _, st in devs):
                return None, "", "请在平板授权"
            if any(st == "offline" for _, st in devs):
                return None, "", "设备离线"
            if refused_ip:
                return None, "", "5555未开·请插线"
            return None, "", "设备未连接"

        usb = [s for s in online if ":" not in s]
        if usb:
            self._ensure_wifi_adb(usb[0])
            return usb[0], "USB", ""
        return online[0], "Wi-Fi", ""

    def _ensure_wifi_adb(self, usb_serial):
        """检测到 USB 连接且无线 5555 未开时，自动执行 adb tcpip 5555 并记录局域网 IP 以便拔线后续用 Wi-Fi。"""
        if not usb_serial or usb_serial == self._usb_tcpip_serial:
            return
        net = (self.cfg.get("tablet_net") or "").strip()
        ip = net.split(":")[0] if net else ""
        if not ip:
            try:
                rr = adb_run(["-s", usb_serial, "shell", "ip", "route"], timeout=5, text=True)
                m = re.search(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})\b", rr.stdout or "")
                if m and not m.group(1).startswith("127."):
                    ip = m.group(1)
                    self.cfg["tablet_net"] = "%s:5555" % ip
                    save_cfg(self.cfg)
                    log("通过 USB 自动记录平板 Wi-Fi 地址: %s:5555" % ip)
            except Exception:
                pass
        if ip and tcp_probe(ip, 5555, timeout=0.6):
            self._usb_tcpip_serial = usb_serial
            return
        try:
            log("检测到 USB 连接(%s)，自动开启无线 ADB (tcpip 5555)" % usb_serial)
            r = adb_run(["-s", usb_serial, "tcpip", "5555"], timeout=8, text=True)
            out = (r.stdout or "").strip()
            if out:
                log("adb tcpip 5555 -> %s" % out)
            self._usb_tcpip_serial = usb_serial
            time.sleep(1.2)
            adb_run(["-s", usb_serial, "wait-for-device"], timeout=6)
        except Exception as e:
            log("自动开启无线 ADB 失败: %r" % (e,), "WARN")

    def _rediscover_tablet(self):
        """按 MAC 自动找回漂移 IP（支持跨子网/热点切换）。返回 (found_net, refused_ip)。"""
        mac = (self.cfg.get("tablet_mac") or "").strip()
        if not mac:
            return None, None
        old = (self.cfg.get("tablet_net") or "").strip()
        old_ip = old.split(":")[0] if old else ""
        prefixes = local_ipv4_prefixes(old_ip)

        def try_ip(ip):
            st_probe = tcp_probe_detail(ip, 5555, timeout=1.0)
            if st_probe != "open":
                return st_probe
            net = "%s:5555" % ip
            try:
                adb_run(["connect", net], timeout=8)
            except Exception:
                return "unreachable"
            if not any(s == net and st == "device" for s, st in self._devices()):
                return "unreachable"
            if net != old:
                log("MAC 自动发现更新平板地址: %s -> %s" % (old or "空", net))
                self.cfg["tablet_net"] = net
                save_cfg(self.cfg)
            self.err = ""
            return "open"

        def attempt():
            hits = arp_lookup(mac)
            # 优先匹配当前活跃网段，再试其他 ARP 记录
            ordered = sorted(
                hits,
                key=lambda ip: 0 if any(ip.startswith(p + ".") for p in prefixes) else 1,
            )
            refused = None
            for ip in ordered:
                res = try_ip(ip)
                if res == "open":
                    return "open", self.cfg.get("tablet_net")
                if res == "refused":
                    refused = ip
                    if ip != old_ip:
                        net = "%s:5555" % ip
                        log("MAC 发现平板新 IP(%s) 但 5555 未开，更新配置地址" % net)
                        self.cfg["tablet_net"] = net
                        save_cfg(self.cfg)
            if refused:
                now = time.time()
                if now - self._last_refused_log >= 120:
                    self._last_refused_log = now
                    log(
                        "ARP 命中平板(%s)但 5555 端口被拒绝(10061)，可能已重启；请插 USB 线一次重新开启无线 ADB"
                        % refused,
                        "WARN",
                    )
                return "refused", refused
            return "miss", None

        st, val = attempt()
        if st == "open":
            return val, None
        if st == "refused":
            return None, val

        now = time.time()
        if now - self._last_scan < 120:
            return None, None
        self._last_scan = now
        log("ARP 未命中 MAC=%s，开始扫描网段: %s" % (mac, ", ".join(prefixes)))
        for prefix in prefixes[:2]:
            scan_subnet(prefix)
            st, val = attempt()
            if st == "open":
                return val, None
            if st == "refused":
                return None, val
        return None, None

    def _start_tablet(self):
        if self.shutting:
            return False, ""
        if not (os.path.isfile(ADB) and os.path.isfile(SCRCPY)):
            return False, "缺少 scrcpy"

        serial, mode, err_msg = self._pick_tablet()
        if not serial:
            return False, err_msg

        self._cleanup_orphan_scrcpy()
        if self.shutting:
            return False, ""

        buf_ms = max(50, min(2000, int(self.cfg.get("buffer", 600))))
        bitrate = str(self.cfg.get("bitrate", "128K") or "128K")
        cmd = [
            SCRCPY,
            "-s", serial,
            "--no-video",
            "--no-control",
            "--require-audio",
            "--audio-source=playback",
            "--audio-buffer=%d" % buf_ms,
            "--audio-bit-rate=%s" % bitrate,
        ]
        if self.cfg.get("audio_dup"):
            cmd.append("--audio-dup")

        env = os.environ.copy()
        env["SDL_VIDEODRIVER"] = "dummy"
        return self._spawn(cmd, env, serial, mode)

    def _spawn(self, cmd, env, serial, mode):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        self._last_err_hint = ""
        with self._lock:
            self._jitter_ts.clear()
        try:
            p = subprocess.Popen(
                cmd,
                cwd=TOOLS,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_NO_WIN,
                startupinfo=si,
            )
        except Exception as e:
            log("拉起 scrcpy 失败: %r" % (e,), "ERROR")
            return False, "启动失败"

        self.proc = p
        self.started = time.time()
        self.conn_mode = mode
        self.active_serial = serial
        self.err = ""
        log("已启动 scrcpy (%s: %s, buffer=%s, dup=%s, PID=%d)" % (
            mode, serial, self.cfg.get("buffer"), self.cfg.get("audio_dup"), p.pid))

        threading.Thread(
            target=self._drain_output, args=(p,), name="scrcpy-log", daemon=True
        ).start()
        threading.Thread(
            target=hide_process_windows, args=(p.pid,), name="hide-win", daemon=True
        ).start()
        if self.cfg.get("sync_tablet_vol", True):
            self._start_vol_watcher(serial)
        return True, ""

    # ---------- 平板媒体音量实时同步（持久 adb shell 管道，零轮询进程开销）
    def get_tablet_vol(self):
        with self._lock:
            return self._tablet_vol

    def set_vol_sync(self, enabled):
        self.cfg["sync_tablet_vol"] = bool(enabled)
        if enabled:
            if self.alive() and self.active_serial:
                self._start_vol_watcher(self.active_serial)
        else:
            self._stop_vol_watcher()

    def _stop_vol_watcher(self):
        with self._lock:
            self._vol_gen += 1
            vp = self._vol_proc
            self._vol_proc = None
        if vp is not None:
            try:
                if vp.poll() is None:
                    vp.terminate()
                    try:
                        vp.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        vp.kill()
            except Exception:
                pass
            for stream in (getattr(vp, "stdin", None), getattr(vp, "stdout", None)):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

    def _start_vol_watcher(self, serial):
        if not serial or not os.path.isfile(ADB) or self.shutting:
            return
        self._stop_vol_watcher()
        with self._lock:
            gen = self._vol_gen
        shell_cmd = (
            'p=""; while true; do '
            'v=$(cmd media_session volume --stream 3 --get 2>/dev/null '
            '|| media volume --stream 3 --get 2>/dev/null); '
            'v=$(printf "%s\\n" "$v" | grep "volume is "); '
            'if [ -n "$v" ] && [ "$v" != "$p" ]; then p="$v"; echo "$v"; fi; '
            'sleep 0.35; done'
        )

        def watch():
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            vp = None
            try:
                vp = subprocess.Popen(
                    [ADB, "-s", serial, "shell", shell_cmd],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=1,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_NO_WIN,
                    startupinfo=si,
                )
            except Exception as e:
                log("启动平板音量监听失败: %r" % (e,), "WARN")
                return
            with self._lock:
                if gen != self._vol_gen or self.shutting:
                    try:
                        vp.terminate()
                    except Exception:
                        pass
                    return
                self._vol_proc = vp
            pat = re.compile(r"volume\s+is\s+(\d+)\s+in\s+range\s+\[(\d+)\.\.(\d+)\]")
            log("已启动平板音量实时同步 (%s)" % serial)
            try:
                for raw in vp.stdout:
                    with self._lock:
                        if gen != self._vol_gen or self.shutting:
                            break
                    m = pat.search(raw)
                    if not m:
                        continue
                    cur, vmin, vmax = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    if vmax <= vmin:
                        continue
                    with self._lock:
                        if gen != self._vol_gen:
                            break
                        self._tablet_vol_seq += 1
                        self._tablet_vol = (cur, vmin, vmax, self._tablet_vol_seq)
                        cb = self.on_tablet_vol
                    if cb is not None:
                        try:
                            cb()
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                try:
                    if vp.stdout is not None:
                        vp.stdout.close()
                except Exception:
                    pass
                with self._lock:
                    if self._vol_proc is vp:
                        self._vol_proc = None

        threading.Thread(target=watch, name="tablet-vol", daemon=True).start()

    def _drain_output(self, proc):
        """持续读取 scrcpy 输出，提取错误原因与音频抖动事件。"""
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                if "Could not set window icon" in line:
                    continue
                with self._lock:
                    self._log_tail.append(line)
                low = line.lower()
                if "buffering threshold exceeded" in low or "discontinuity" in low or "underflow" in low:
                    now = time.time()
                    with self._lock:
                        self._jitter_ts.append(now)
                    log("scrcpy 音频波动: %s" % line, "WARN")
                elif "error:" in low or "disconnected" in low or "server" in low or "warn:" in low:
                    log("scrcpy: %s" % line, "WARN" if "warn:" in low else "ERROR")
                    if "device disconnected" in low or "disconnected" in low:
                        self._last_err_hint = "设备已断开"
                    elif "audio" in low and ("fail" in low or "error" in low or "disabled" in low):
                        self._last_err_hint = "音频采集失败"
                    elif "offline" in low:
                        self._last_err_hint = "设备离线"
                    elif "unauthorized" in low:
                        self._last_err_hint = "请在平板授权"
                    elif "could not find" in low:
                        self._last_err_hint = "未找到设备"
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            rc = proc.poll()
            if self.proc is proc:
                self._stop_vol_watcher()
            if rc is not None and not self.shutting and self.enabled:
                log("scrcpy 退出 (code=%s, hint=%s)" % (rc, self._last_err_hint or "无"), "WARN")


# ------------------------------------------------------------------ 绘图与玻璃渲染底座
SCALE = 1.0
PAD = 16            # 展开态逻辑留白，用于绘制柔和的多层高斯悬浮阴影
MINI_PAD = 3        # 任务栏迷你胶囊留白，贴合任务栏高度不溢出底边
MAGIC = "#f8f7f9"   # 降级路径（非分层窗口）时使用的色键
_SHELL_CACHE = {}
_SHADOW_CACHE = {}
_REFRACT_CACHE = {}
_GLASS_FRAME_CACHE = {}
_GLASS_UI_CACHE = {}
_LENS_LUT_CACHE = {}
_LENS_COORD_CACHE = {}
_LENS_BG_CACHE = {}
_FCACHE = {}
_FONTS = (
    ("C:/Windows/Fonts/msyhl.ttc", "C:/Windows/Fonts/msyh.ttc"),
    ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyh.ttc"),
    ("C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/seguisb.ttf"),
)

THEMES = {
    "light": {
        "tint_top": (255, 255, 255, 92),
        "tint_bot": (242, 248, 255, 72),
        "border": (255, 255, 255, 66),
        "border_outer": (15, 23, 42, 22),
        "rim_top": (255, 255, 255, 96),
        "rim_bot": (255, 255, 255, 42),
        "caustic": (255, 255, 255, 56),
        "shadow1": (15, 23, 42, 40),
        "shadow2": (15, 23, 42, 14),
        "text": (10, 16, 28, 255),
        "text_sub": (38, 50, 68, 255),
        "text_dim": (82, 96, 116, 255),
        "divider": (15, 23, 42, 22),
        "surface": (255, 255, 255, 84),
        "surface_hov": (255, 255, 255, 142),
        "surface_border": (15, 23, 42, 20),
        "track": (15, 23, 42, 22),
        "track_border": (15, 23, 42, 22),
        "badge_bg": (215, 236, 255, 118),
        "badge_off": (255, 255, 255, 74),
        "accent": (0, 112, 243, 255),
        "accent_l": (72, 174, 255, 178),
        "accent_r": (0, 108, 245, 202),
        "accent_soft": (0, 112, 243, 38),
        "accent_peak": (96, 186, 255, 42),
        "green": (16, 185, 129, 255),
        "green_text": (4, 108, 76, 255),
        "amber": (245, 158, 11, 255),
        "amber_text": (150, 64, 6, 255),
        "red": (239, 68, 68, 255),
        "red_soft": (239, 68, 68, 42),
        "seg_active": (255, 255, 255, 195),
        "seg_text_act": (10, 16, 28, 255),
        "switch_off": (175, 192, 214, 145),
        "knob": (255, 255, 255, 248),
        "icon_btn": (38, 50, 68, 255),
        "icon_btn_hov": (10, 16, 28, 255),
        "btn_hov_bg": (255, 255, 255, 120),
        "fill_off": (155, 172, 194, 145),
    },
    "dark": {
        "tint_top": (32, 42, 60, 104),
        "tint_bot": (14, 18, 28, 122),
        "border": (255, 255, 255, 44),
        "border_outer": (0, 0, 0, 88),
        "rim_top": (255, 255, 255, 86),
        "rim_bot": (150, 205, 255, 42),
        "caustic": (220, 238, 255, 34),
        "shadow1": (0, 0, 0, 122),
        "shadow2": (0, 0, 0, 74),
        "text": (248, 251, 255, 255),
        "text_sub": (198, 212, 230, 255),
        "text_dim": (138, 152, 174, 255),
        "divider": (255, 255, 255, 28),
        "surface": (255, 255, 255, 30),
        "surface_hov": (255, 255, 255, 56),
        "surface_border": (255, 255, 255, 28),
        "track": (255, 255, 255, 24),
        "track_border": (255, 255, 255, 28),
        "badge_bg": (59, 130, 246, 58),
        "badge_off": (255, 255, 255, 26),
        "accent": (96, 184, 255, 255),
        "accent_l": (108, 182, 255, 184),
        "accent_r": (37, 108, 245, 208),
        "accent_soft": (78, 158, 255, 62),
        "accent_peak": (110, 178, 255, 58),
        "green": (52, 211, 153, 255),
        "green_text": (52, 211, 153, 255),
        "amber": (251, 191, 36, 255),
        "amber_text": (251, 191, 36, 255),
        "red": (248, 113, 113, 255),
        "red_soft": (248, 113, 113, 52),
        "seg_active": (78, 158, 255, 208),
        "seg_text_act": (255, 255, 255, 255),
        "switch_off": (255, 255, 255, 52),
        "knob": (255, 255, 255, 250),
        "icon_btn": (198, 212, 230, 255),
        "icon_btn_hov": (255, 255, 255, 255),
        "btn_hov_bg": (255, 255, 255, 46),
        "fill_off": (255, 255, 255, 54),
    },
}


def font(size, bold=False):
    key = (size, bold)
    if key in _FCACHE:
        return _FCACHE[key]
    f = None
    for pair in _FONTS:
        path = pair[1] if bold else pair[0]
        try:
            f = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if f is None:
        f = ImageFont.load_default()
    _FCACHE[key] = f
    return f


def _rgba(col):
    if isinstance(col, tuple):
        return col if len(col) == 4 else (col[0], col[1], col[2], 255)
    h = col.lstrip("#")
    if len(h) == 8:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16))
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class LayeredSurface:
    """Win32 UpdateLayeredWindow 32 位逐像素 Alpha 渲染器（持久化 DIB + C 预乘，~1.5ms）。"""

    def __init__(self):
        self.u32 = ctypes.windll.user32
        self.g32 = ctypes.windll.gdi32
        self.g32.CreateCompatibleDC.restype = wintypes.HDC
        self.g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.g32.CreateDIBSection.restype = wintypes.HBITMAP
        self.g32.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        self.g32.SelectObject.restype = wintypes.HGDIOBJ
        self.g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.g32.DeleteDC.argtypes = [wintypes.HDC]
        self.u32.GetDC.restype = wintypes.HDC
        self.u32.GetDC.argtypes = [wintypes.HWND]
        self.u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.u32.GetAncestor.restype = wintypes.HWND
        self.u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.u32.UpdateLayeredWindow.restype = wintypes.BOOL
        self.u32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, ctypes.POINTER(_POINT),
            ctypes.POINTER(_SIZE), wintypes.HDC, ctypes.POINTER(_POINT),
            wintypes.COLORREF, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
        ]
        self._hdc_s = None
        self._hdc_m = None
        self._hbmp = None
        self._old = None
        self._bits = ctypes.c_void_p()
        self._size_key = None
        self._bf = _BLENDFUNCTION(0, 0, 255, 1)
        self._pt_src = _POINT(0, 0)

    def _ensure_dib(self, w, h):
        if self._size_key == (w, h) and self._hbmp and self._bits:
            return True
        self._release_dib()
        self._hdc_s = self.u32.GetDC(None)
        if not self._hdc_s:
            return False
        self._hdc_m = self.g32.CreateCompatibleDC(self._hdc_s)
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        self._bits = ctypes.c_void_p()
        self._hbmp = self.g32.CreateDIBSection(
            self._hdc_m, ctypes.byref(bmi), 0, ctypes.byref(self._bits), None, 0
        )
        if not self._hbmp or not self._bits:
            self._release_dib()
            return False
        self._old = self.g32.SelectObject(self._hdc_m, self._hbmp)
        self._size_key = (w, h)
        return True

    def _release_dib(self):
        if self._hdc_m and self._old:
            self.g32.SelectObject(self._hdc_m, self._old)
        if self._hbmp:
            self.g32.DeleteObject(self._hbmp)
        if self._hdc_m:
            self.g32.DeleteDC(self._hdc_m)
        if self._hdc_s:
            self.u32.ReleaseDC(None, self._hdc_s)
        self._hdc_s = self._hdc_m = self._hbmp = self._old = None
        self._bits = ctypes.c_void_p()
        self._size_key = None

    def get_hwnd(self, tk_win):
        wid = tk_win.winfo_id()
        return self.u32.GetAncestor(wid, 2) or wid

    def enable(self, hwnd):
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TOOLWINDOW = 0x00000080
        style = self.u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        want = style | WS_EX_LAYERED | WS_EX_TOOLWINDOW
        if want != style:
            self.u32.SetWindowLongW(hwnd, GWL_EXSTYLE, want)

    def push(self, hwnd, img, dst=None):
        w, h = img.size
        try:
            bgra = img.convert("RGBa").tobytes("raw", "BGRa")
        except Exception:
            r, g, b, a = img.split()
            r = ImageChops.multiply(r, a)
            g = ImageChops.multiply(g, a)
            b = ImageChops.multiply(b, a)
            bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()

        if not self._ensure_dib(w, h):
            return False
        ctypes.memmove(self._bits, bgra, len(bgra))
        sz = _SIZE(w, h)
        pt_dst = ctypes.byref(_POINT(int(dst[0]), int(dst[1]))) if dst is not None else None
        ok = self.u32.UpdateLayeredWindow(
            hwnd, self._hdc_s, pt_dst, ctypes.byref(sz),
            self._hdc_m, ctypes.byref(self._pt_src), 0, ctypes.byref(self._bf), 2,
        )
        return bool(ok)


class ScreenSampler:
    """用 WDA_EXCLUDEFROMCAPTURE + 持久化 BitBlt 实时抓取面板正后方画面（~6ms）。"""

    def __init__(self):
        self.u32 = ctypes.windll.user32
        self.g32 = ctypes.windll.gdi32
        self.u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        self.u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.u32.GetDC.restype = wintypes.HDC
        self.u32.GetDC.argtypes = [wintypes.HWND]
        self.u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.g32.CreateCompatibleDC.restype = wintypes.HDC
        self.g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.g32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        self.g32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        self.g32.SelectObject.restype = wintypes.HGDIOBJ
        self.g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.g32.BitBlt.restype = wintypes.BOOL
        self.g32.BitBlt.argtypes = [
            wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
        ]
        self.g32.GetDIBits.restype = ctypes.c_int
        self.g32.GetDIBits.argtypes = [
            wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
        ]
        self.g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.g32.DeleteDC.argtypes = [wintypes.HDC]
        self._excluded = set()
        self._hdc_s = None
        self._hdc_m = None
        self._hbmp = None
        self._old = None
        self._buf = None
        self._bmi = None
        self._size_key = None

    def _ensure_buf(self, w, h):
        if self._size_key == (w, h) and self._hbmp and self._buf is not None:
            return True
        self._release_buf()
        self._hdc_s = self.u32.GetDC(None)
        if not self._hdc_s:
            return False
        self._hdc_m = self.g32.CreateCompatibleDC(self._hdc_s)
        self._hbmp = self.g32.CreateCompatibleBitmap(self._hdc_s, w, h)
        if not self._hdc_m or not self._hbmp:
            self._release_buf()
            return False
        self._old = self.g32.SelectObject(self._hdc_m, self._hbmp)
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        self._bmi = bmi
        self._buf = (ctypes.c_ubyte * (w * h * 4))()
        self._size_key = (w, h)
        return True

    def _release_buf(self):
        if self._hdc_m and self._old:
            self.g32.SelectObject(self._hdc_m, self._old)
        if self._hbmp:
            self.g32.DeleteObject(self._hbmp)
        if self._hdc_m:
            self.g32.DeleteDC(self._hdc_m)
        if self._hdc_s:
            self.u32.ReleaseDC(None, self._hdc_s)
        self._hdc_s = self._hdc_m = self._hbmp = self._old = self._buf = self._bmi = None
        self._size_key = None

    def exclude_hwnd(self, hwnd):
        if hwnd and hwnd not in self._excluded:
            if self.u32.SetWindowDisplayAffinity(hwnd, 0x11):  # WDA_EXCLUDEFROMCAPTURE
                self._excluded.add(hwnd)
                return True
        return hwnd in self._excluded

    def include_hwnd(self, hwnd):
        """恢复窗口对系统截图/录屏工具可见（WDA_NONE）。"""
        if not hwnd:
            return False
        ok = bool(self.u32.SetWindowDisplayAffinity(hwnd, 0x00))
        self._excluded.discard(hwnd)
        return ok

    def capture(self, x, y, w, h):
        if w <= 2 or h <= 2 or not self._ensure_buf(w, h):
            return None
        ok = self.g32.BitBlt(self._hdc_m, 0, 0, w, h, self._hdc_s, int(x), int(y), 0x00CC0020)
        if not ok:
            return None
        lines = self.g32.GetDIBits(
            self._hdc_m, self._hbmp, 0, h, self._buf, ctypes.byref(self._bmi), 0
        )
        if not lines:
            return None
        return Image.frombuffer("RGB", (w, h), self._buf, "raw", "BGRX", 0, 1).copy()

    def capture_if_changed(self, x, y, w, h, prev_thumb):
        """零拷贝比对缩略指纹：背景未变时不创建 PIL 图像也不拷贝像素（<0.05ms）。"""
        if w <= 2 or h <= 2 or not self._ensure_buf(w, h):
            return None, prev_thumb
        ok = self.g32.BitBlt(self._hdc_m, 0, 0, w, h, self._hdc_s, int(x), int(y), 0x00CC0020)
        if not ok:
            return None, prev_thumb
        lines = self.g32.GetDIBits(
            self._hdc_m, self._hbmp, 0, h, self._buf, ctypes.byref(self._bmi), 0
        )
        if not lines:
            return None, prev_thumb
        if np is not None:
            arr = np.frombuffer(self._buf, dtype=np.uint8).reshape((h, w, 4))
            sy = max(1, h // 12)
            sx = max(1, w // 12)
            thumb = (w, h, arr[::sy, ::sx, :3].tobytes())
            if thumb == prev_thumb:
                return None, prev_thumb
            return Image.frombuffer("RGB", (w, h), self._buf, "raw", "BGRX", 0, 1).copy(), thumb
        img = Image.frombuffer("RGB", (w, h), self._buf, "raw", "BGRX", 0, 1).copy()
        thumb = (w, h, img.resize((12, 12), Image.BILINEAR).tobytes())
        if thumb == prev_thumb:
            return None, prev_thumb
        return img, thumb


class TaskbarDock:
    """Windows 10/11 任务栏区域检测、智能避让（含隐藏的 TaskbarLyrics）、Z-Order 置顶与全屏避让。"""

    _WIDGET_KEYS = (
        "taskbarlyrics", "lyric", "trafficmonitor", "netspeed",
        "tbwidget", "taskbarwidget", "lively", "translucenttb",
    )

    def __init__(self):
        self.u32 = ctypes.windll.user32
        self.u32.FindWindowW.restype = wintypes.HWND
        self.u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        self.u32.FindWindowExW.restype = wintypes.HWND
        self.u32.FindWindowExW.argtypes = [
            wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        ]
        self.u32.GetWindowRect.restype = wintypes.BOOL
        self.u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.u32.GetForegroundWindow.restype = wintypes.HWND
        self.u32.GetClassNameW.restype = ctypes.c_int
        self.u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.u32.GetWindowTextW.restype = ctypes.c_int
        self.u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.u32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
        ]
        self.u32.GetWindow.restype = wintypes.HWND
        self.u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.u32.SetWindowPos.restype = wintypes.BOOL
        self.u32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        self.u32.IsWindowVisible.restype = wintypes.BOOL
        self.u32.IsWindowVisible.argtypes = [wintypes.HWND]
        self._last_rect = None
        self._remembered_widgets = {}  # key -> (x0, x1) 记住曾出现的任务栏组件，隐藏后仍避让
        self._lyrics_cfg_cache = None  # (mtime, dict)
        self._obs_cache = None         # (ts, self_hwnd, obstacles)
        self._pid_names = {}           # pid -> exe_name 缓存，避免 EnumWindows 反复 OpenProcess
        self._reg_cache = None         # (ts, align, widgets)

    def get_geometry(self):
        """返回 (tb_hwnd, (left, top, right, bottom), tray_left)。"""
        sw = self.u32.GetSystemMetrics(0)
        sh = self.u32.GetSystemMetrics(1)
        tb_hwnd = self.u32.FindWindowW("Shell_TrayWnd", None)
        rect = None
        tray_left = None
        if tb_hwnd:
            rc = wintypes.RECT()
            if self.u32.GetWindowRect(tb_hwnd, ctypes.byref(rc)):
                w, h = rc.right - rc.left, rc.bottom - rc.top
                if w > 100 and 24 <= h <= int(sh * 0.25):
                    rect = (rc.left, rc.top, rc.right, rc.bottom)
            tn = self.u32.FindWindowExW(tb_hwnd, 0, "TrayNotifyWnd", None)
            if tn:
                trc = wintypes.RECT()
                if self.u32.GetWindowRect(tn, ctypes.byref(trc)) and trc.right > trc.left:
                    tray_left = trc.left

        if rect is None:
            wa = wintypes.RECT()
            if self.u32.SystemParametersInfoW(48, 0, ctypes.byref(wa), 0):
                if sh - wa.bottom >= 24:
                    rect = (0, wa.bottom, sw, sh)
                elif wa.top >= 24:
                    rect = (0, 0, sw, wa.top)
        if rect is None:
            fallback_h = max(40, int(round(48 * SCALE)))
            rect = (0, max(0, sh - fallback_h), sw, sh)

        self._last_rect = rect
        return tb_hwnd, rect, tray_left

    def _read_reg_dword(self, subkey, name, default):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                val, _ = winreg.QueryValueEx(k, name)
                return int(val)
        except Exception:
            return default

    def _read_taskbar_lyrics_cfg(self):
        """读取 %APPDATA%\\TaskbarLyrics\\settings.json（按 mtime 缓存），即使隐藏也能算出占位。"""
        appdata = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
        cfg_path = os.path.join(appdata, "TaskbarLyrics", "settings.json")
        try:
            st = os.stat(cfg_path)
        except Exception:
            return None
        if self._lyrics_cfg_cache is not None and self._lyrics_cfg_cache[0] == st.st_mtime:
            return self._lyrics_cfg_cache[1]
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._lyrics_cfg_cache = (st.st_mtime, data)
            return data
        except Exception:
            return None

    def _win_tag(self, hwnd):
        """读取窗口类名、标题与进程名（PID 级缓存），用于识别 TaskbarLyrics 等任务栏插件。"""
        cb = ctypes.create_unicode_buffer(96)
        tb = ctypes.create_unicode_buffer(96)
        self.u32.GetClassNameW(hwnd, cb, 96)
        self.u32.GetWindowTextW(hwnd, tb, 96)
        pname = ""
        if psutil is not None:
            pid = wintypes.DWORD()
            self.u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pv = int(pid.value)
            if pv:
                pname = self._pid_names.get(pv)
                if pname is None:
                    try:
                        pname = psutil.Process(pv).name() or ""
                    except Exception:
                        pname = ""
                    if len(self._pid_names) > 512:
                        self._pid_names.clear()
                    self._pid_names[pv] = pname
        return cb.value, tb.value, pname

    def collect_obstacles(self, self_hwnd=None, force=False):
        """收集任务栏内已占用的水平区间 [(x0, x1), ...]：系统托盘、小组件、应用图标、任务栏插件及隐藏的 TaskbarLyrics。"""
        now = time.monotonic()
        if (
            not force
            and self._obs_cache is not None
            and self._obs_cache[1] == self_hwnd
            and now - self._obs_cache[0] < 3.0
        ):
            return self._obs_cache[2]

        tb_hwnd, (tb_l, tb_t, tb_r, tb_b), tray_left = self.get_geometry()
        tb_w = max(1, tb_r - tb_l)
        tb_h = max(24, tb_b - tb_t)
        s = max(0.75, SCALE)
        raw = []

        # 1. 右侧系统托盘 + 时间（TrayNotifyWnd）
        tray_x = tray_left if (tray_left is not None and tray_left > tb_l + tb_w * 0.45) else (tb_r - int(round(230 * s)))
        raw.append((max(tb_l, tray_x - int(round(8 * s))), tb_r))

        # 2. Windows 11 左侧小组件（Widgets）与应用图标区（注册表缓存 15s）
        if self._reg_cache is not None and now - self._reg_cache[0] < 15.0:
            tb_align, tb_widgets = self._reg_cache[1], self._reg_cache[2]
        else:
            adv = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
            tb_align = self._read_reg_dword(adv, "TaskbarAl", 1)
            tb_widgets = self._read_reg_dword(adv, "TaskbarDa", 1)
            self._reg_cache = (now, tb_align, tb_widgets)
        widgets_end = tb_l
        if tb_align == 1 and tb_widgets != 0:
            widgets_end = tb_l + int(round(176 * s))
            raw.append((tb_l, widgets_end))

        # 检查传统任务栏子窗口（Win10 / ExplorerPatcher 下 MSTaskSwWClass 给出精确图标宽度）
        exact_apps_found = False
        live_widget_seen = set()
        if tb_hwnd:
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            child_hits = []

            def _cb_child(h, _lp):
                if h == self_hwnd:
                    return True
                rc = wintypes.RECT()
                if not self.u32.GetWindowRect(h, ctypes.byref(rc)):
                    return True
                w, ht = rc.right - rc.left, rc.bottom - rc.top
                if w < 16 or ht < 12 or w > tb_w * 0.72:
                    return True
                vis = bool(self.u32.IsWindowVisible(h))
                cls, title, pname = self._win_tag(h)
                low = (cls + " " + title + " " + pname).lower()
                is_known = any(k in low for k in self._WIDGET_KEYS)
                if cls in ("MSTaskListWClass", "MSTaskSwWClass", "Start") and vis:
                    child_hits.append(("sys", cls, rc.left, rc.right))
                elif is_known:
                    child_hits.append(("widget", low, rc.left, rc.right))
                elif vis and cls not in (
                    "TrayNotifyWnd", "ReBarWindow32",
                    "Windows.UI.Composition.DesktopWindowContentBridge",
                    "Windows.UI.Input.InputSite.WindowClass",
                    "WorkerW", "TrayShowDesktopButtonWClass",
                ):
                    child_hits.append(("other", cls, rc.left, rc.right))
                return True

            try:
                self.u32.EnumChildWindows(tb_hwnd, WNDENUMPROC(_cb_child), 0)
            except Exception:
                pass

            for kind, tag, x0, x1 in child_hits:
                if kind == "sys":
                    if tag in ("MSTaskListWClass", "MSTaskSwWClass") and (x1 - x0) < tb_w * 0.65:
                        exact_apps_found = True
                    raw.append((x0, x1))
                elif kind == "widget":
                    if x1 > tb_l and x0 < tb_r:
                        raw.append((x0, x1))
                        live_widget_seen.add("taskbarlyrics" if "lyric" in tag else tag)
                        self._remembered_widgets[tag] = (x0, x1)
                else:
                    if x1 > tb_l and x0 < tb_r:
                        raw.append((x0, x1))

        # 3. 顶层悬浮在任务栏里的第三方组件（含隐藏的 TaskbarLyrics / TrafficMonitor）
        visible_apps = 0
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb_top(h, _lp):
            nonlocal visible_apps
            if h == self_hwnd or h == tb_hwnd:
                return True
            vis = bool(self.u32.IsWindowVisible(h))
            rc = wintypes.RECT()
            if not self.u32.GetWindowRect(h, ctypes.byref(rc)):
                return True
            w, ht = rc.right - rc.left, rc.bottom - rc.top
            in_tb_y = (rc.top >= tb_t - int(round(14 * s)) and rc.bottom <= tb_b + int(round(14 * s)) and ht <= tb_h + int(round(20 * s)))
            in_tb_x = (w >= 20 and w <= tb_w * 0.65 and rc.right > tb_l and rc.left < tb_r)
            if vis and w > 120 and ht > 80 and not in_tb_y:
                visible_apps += 1
            if not in_tb_x or not in_tb_y:
                return True
            cls, title, pname = self._win_tag(h)
            low = (cls + " " + title + " " + pname).lower()
            if cls in (
                "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW",
                "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland",
            ):
                return True
            is_known = any(k in low for k in self._WIDGET_KEYS)
            if (vis and in_tb_y) or (is_known and (in_tb_y or (rc.left >= tb_l and rc.right <= tb_r))):
                raw.append((rc.left, rc.right))
                key = "taskbarlyrics" if "lyric" in low else (pname or cls)
                live_widget_seen.add(key)
                self._remembered_widgets[key] = (rc.left, rc.right)
            return True

        try:
            self.u32.EnumWindows(WNDENUMPROC(_cb_top), 0)
        except Exception:
            pass

        # 记忆中曾出现、当前暂时隐藏的第三方任务栏组件
        for key, (rx0, rx1) in list(self._remembered_widgets.items()):
            if key not in live_widget_seen:
                raw.append((rx0, rx1))

        # 4. 读取 TaskbarLyrics 配置（即使当前完全隐藏/暂停播放，也精准预留其占位区间！）
        if "taskbarlyrics" not in live_widget_seen:
            tl = self._read_taskbar_lyrics_cfg()
            if tl and not tl.get("UseFloatingWindow", False):
                lw = int(round(float(tl.get("WindowWidth", 360)) * s))
                x_off = int(round(float(tl.get("XOffset", 0)) * s))
                anchor = int(tl.get("HorizontalAnchor", 0))  # 0=左, 1=中, 2=右
                avoid_tb = bool(tl.get("TaskbarAvoidanceEnabled", True))
                if anchor == 0:
                    lx0 = (widgets_end if avoid_tb else tb_l) + x_off
                    lx1 = lx0 + lw
                elif anchor == 2:
                    lx1 = tray_x + x_off
                    lx0 = lx1 - lw
                else:
                    mid = (tb_l + tb_r) // 2 + x_off
                    lx0, lx1 = mid - lw // 2, mid + lw // 2
                if lx1 > lx0:
                    raw.append((max(tb_l, lx0), min(tb_r, lx1)))

        # 5. Windows 11 居中/左对齐任务栏应用图标集群估算（防盖住开始菜单与运行中图标）
        if not exact_apps_found:
            est_icons = max(7, min(18, visible_apps + 5))
            icon_strip = int(round((est_icons * 44 + 72) * s))
            if tb_align == 1:
                mid = (tb_l + tb_r) // 2
                half = min(icon_strip // 2, int(tb_w * 0.24))
                raw.append((mid - half, mid + half))
            else:
                raw.append((tb_l, min(tray_x - int(round(20 * s)), tb_l + icon_strip)))

        # 合并重叠区间，并各加 6px 呼吸间距
        pad_g = int(round(6 * s))
        clipped = []
        for x0, x1 in raw:
            a = max(tb_l, int(x0) - pad_g)
            b = min(tb_r, int(x1) + pad_g)
            if b > a:
                clipped.append((a, b))
        clipped.sort()
        merged = []
        for a, b in clipped:
            if not merged or a > merged[-1][1]:
                merged.append([a, b])
            else:
                merged[-1][1] = max(merged[-1][1], b)
        res = [(a, b) for a, b in merged]
        self._obs_cache = (now, self_hwnd, res)
        return res

    def resolve_x(self, desired_x, win_w, tb_rect, obstacles, avoid=True):
        """将期望水平坐标 desired_x 解析为任务栏内不遮挡任何组件的最优位置。"""
        tb_l, _tb_t, tb_r, _tb_b = tb_rect
        edge = int(round(6 * max(0.75, SCALE)))
        min_x = tb_l + edge
        max_x = max(min_x, tb_r - win_w - edge)
        x = max(min_x, min(int(desired_x), max_x))
        if not avoid or not obstacles:
            return x

        # 计算所有可容纳 win_w 的空闲缝隙
        gaps = []
        cur = min_x
        for ox0, ox1 in obstacles:
            if ox0 > cur and (ox0 - cur) >= win_w:
                gaps.append((cur, ox0))
            cur = max(cur, ox1)
        if tb_r - edge > cur and (tb_r - edge - cur) >= win_w:
            gaps.append((cur, tb_r - edge))

        if not gaps:
            return x

        # 若期望位置已经完全落在某个空闲缝隙中，直接采用（100% 尊重用户手动调节）
        for g0, g1 in gaps:
            if g0 <= x and x + win_w <= g1:
                return x

        # 否则磁吸到距离用户目标最近的有效无碰撞位置
        best_x = x
        best_dist = 10**9
        for g0, g1 in gaps:
            cand = max(g0, min(x, g1 - win_w))
            dist = abs(cand - x)
            if dist < best_dist:
                best_dist = dist
                best_x = cand
        return int(best_x)

    def is_fullscreen_covering(self, self_hwnd, tb_hwnd):
        """检测是否有全屏视频/游戏覆盖整个主屏，若是则临时隐藏任务栏胶囊。"""
        try:
            fg = self.u32.GetForegroundWindow()
            if not fg or fg == self_hwnd or fg == tb_hwnd:
                return False
            buf = ctypes.create_unicode_buffer(64)
            self.u32.GetClassNameW(fg, buf, 64)
            if buf.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                return False
            rc = wintypes.RECT()
            if not self.u32.GetWindowRect(fg, ctypes.byref(rc)):
                return False
            sw = self.u32.GetSystemMetrics(0)
            sh = self.u32.GetSystemMetrics(1)
            return rc.left <= 0 and rc.top <= 0 and rc.right >= sw and rc.bottom >= sh
        except Exception:
            return False

    def keep_above_taskbar(self, self_hwnd, tb_hwnd):
        """当用户点击任务栏导致 Shell_TrayWnd 升到顶部时，无焦点抬升自身回到任务栏上方。"""
        if not self_hwnd:
            return
        try:
            need_raise = False
            if tb_hwnd:
                # GW_HWNDPREV = 3：向上遍历，如果发现 Shell_TrayWnd 在我们上面就抬升
                cur = self.u32.GetWindow(self_hwnd, 3)
                for _ in range(28):
                    if not cur:
                        break
                    if cur == tb_hwnd:
                        need_raise = True
                        break
                    cur = self.u32.GetWindow(cur, 3)
            else:
                need_raise = True
            if need_raise:
                HWND_TOPMOST = ctypes.c_void_p(-1)
                # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_NOSENDCHANGING = 0x0413
                self.u32.SetWindowPos(self_hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x0413)
        except Exception:
            pass


def _prep_bilinear(bx, by, pw, ph):
    bx = np.clip(bx, 0.0, pw - 1.001)
    by = np.clip(by, 0.0, ph - 1.001)
    x0 = bx.astype(np.int32)
    y0 = by.astype(np.int32)
    fx = (bx - x0).astype(np.float32)
    fy = (by - y0).astype(np.float32)
    x1 = np.minimum(x0 + 1, pw - 1)
    y1 = np.minimum(y0 + 1, ph - 1)
    w00 = (1.0 - fx) * (1.0 - fy)
    w10 = fx * (1.0 - fy)
    w01 = (1.0 - fx) * fy
    w11 = fx * fy
    return (x0, y0, x1, y1, w00, w10, w01, w11)


def _sample_channel(ch, coords):
    x0, y0, x1, y1, w00, w10, w01, w11 = coords
    return (
        ch[y0, x0] * w00 + ch[y0, x1] * w10 + ch[y1, x0] * w01 + ch[y1, x1] * w11
    )


def _build_refract_lut(pw, ph, pr, scale):
    """生成 iOS 26/27 平滑双线性边缘光学折射 + 轻微色散查找表（无折痕，按尺寸缓存）。"""
    if np is None:
        return None
    key = (pw, ph, round(pr, 2), round(scale, 3))
    cached = _REFRACT_CACHE.get(key)
    if cached is not None:
        return cached

    yy, xx = np.mgrid[0:ph, 0:pw].astype(np.float32)
    cx, cy = pw * 0.5 - 0.5, ph * 0.5 - 0.5
    hx, hy = max(1.0, pw * 0.5 - pr), max(1.0, ph * 0.5 - pr)
    qx = np.abs(xx - cx) - hx
    qy = np.abs(yy - cy) - hy
    sdf = (
        np.sqrt(np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2)
        + np.minimum(np.maximum(qx, qy), 0.0)
        - pr
    )
    dist_in = np.maximum(0.0, -sdf)
    bevel = max(5.0, 14.0 * scale)
    t = np.clip(1.0 - dist_in / bevel, 0.0, 1.0)
    # 平滑三次曲线（smoothstep），边缘折射平滑过渡无折线感
    smooth_edge = t * t * (3.0 - 2.0 * t)

    gy, gx = np.gradient(sdf)
    norm = np.sqrt(gx ** 2 + gy ** 2) + 1e-6
    nx, ny = gx / norm, gy / norm

    disp = 9.0 * scale * (smooth_edge ** 1.25)
    zoom = 0.032
    bx = xx - (xx - cx) * zoom - nx * disp
    by = yy - (yy - cy) * zoom - ny * disp

    disp_c = 0.45 * scale * smooth_edge
    lut = (
        _prep_bilinear(bx - nx * disp_c, by - ny * disp_c, pw, ph),
        _prep_bilinear(bx, by, pw, ph),
        _prep_bilinear(bx + nx * disp_c, by + ny * disp_c, pw, ph),
    )
    if len(_REFRACT_CACHE) > 12:
        _REFRACT_CACHE.clear()
    _REFRACT_CACHE[key] = lut
    return lut


def _build_overlay_shell(pw, ph, pr, theme_name, scale, glass_clear=0.84):
    """构建并缓存 2x 超采样液态玻璃表层（可调透明度 + 顶部反光 + 对角菲涅耳折射高光环）。"""
    gc = clamp(float(glass_clear))
    key = (pw, ph, round(pr, 2), theme_name, round(scale, 3), round(gc, 2))
    cached = _SHELL_CACHE.get(key)
    if cached is not None:
        return cached

    pal = THEMES[theme_name]
    ss = 2
    bw, bh = pw * ss, ph * ss
    # 透明度映射到染色底 alpha：gc=1.0 时仅留 ~6% 微染色，gc=0.0 时约 ~72% 浓雾
    if theme_name == "light":
        a_top = int(round(16 + (1.0 - gc) * 188))
        a_bot = int(round(10 + (1.0 - gc) * 172))
    else:
        a_top = int(round(24 + (1.0 - gc) * 184))
        a_bot = int(round(32 + (1.0 - gc) * 194))
    top_c = (pal["tint_top"][0], pal["tint_top"][1], pal["tint_top"][2], a_top)
    bot_c = (pal["tint_bot"][0], pal["tint_bot"][1], pal["tint_bot"][2], a_bot)
    grad = Image.new("RGBA", (bw, bh))
    gd = ImageDraw.Draw(grad)
    for y in range(bh):
        t = y / float(bh - 1) if bh > 1 else 0.0
        gd.line(
            [(0, y), (bw, y)],
            fill=tuple(int(top_c[c] + (bot_c[c] - top_c[c]) * t) for c in range(4)),
        )

    caustic = pal["caustic"]
    ch = max(4, int(bh * 0.36))
    sheen = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sheen)
    for y in range(ch):
        t = 1.0 - y / float(ch)
        a = int(caustic[3] * (t ** 2.1))
        if a > 0:
            sd.line([(0, y), (bw, y)], fill=(caustic[0], caustic[1], caustic[2], a))
    grad = Image.alpha_composite(grad, sheen)

    mask = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, bw - 1, bh - 1], radius=pr * ss, fill=255
    )
    body = grad.copy()
    body.putalpha(ImageChops.multiply(grad.split()[3], mask))

    # 对角微光菲涅耳折射边（仅在左上与右下拐角轻柔掠过，不留生硬白圈）
    rim = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim, "RGBA")
    rim_w = max(1, int(round(1.0 * scale * ss)))
    rd.rounded_rectangle(
        [ss // 2, ss // 2, bw - 1 - ss // 2, bh - 1 - ss // 2],
        radius=max(2, pr * ss - ss // 2),
        outline=pal["rim_top"],
        width=rim_w,
    )
    rt_a, rb_a = pal["rim_top"][3], pal["rim_bot"][3]
    if np is not None:
        yy, xx = np.mgrid[0:bh, 0:bw].astype(np.float32)
        u = xx / float(max(1, bw - 1))
        v = yy / float(max(1, bh - 1))
        tl = np.clip(1.0 - (u * 0.55 + v * 0.85), 0.0, 1.0) ** 1.7
        br = (np.clip(u * 0.55 + v * 0.85 - 0.62, 0.0, 1.0) / 0.38) ** 1.7
        mod = np.clip(tl * 0.92 + br * (rb_a / float(max(1, rt_a))) * 0.85, 0.0, 1.0)
        rim_alpha = np.asarray(rim.split()[3], dtype=np.float32) * mod
        rim.putalpha(Image.fromarray(np.clip(rim_alpha, 0, 255).astype(np.uint8), "L"))

    body = Image.alpha_composite(body, rim)

    bd = ImageDraw.Draw(body, "RGBA")
    bd.rounded_rectangle(
        [ss // 2, ss // 2, bw - 1 - ss // 2, bh - 1 - ss // 2],
        radius=max(2, pr * ss - ss // 2),
        outline=pal["border"],
        width=max(1, int(round(0.65 * scale * ss))),
    )

    out_mask = mask.resize((pw, ph), Image.LANCZOS)
    out_overlay = body.resize((pw, ph), Image.LANCZOS)
    res = (out_overlay, out_mask)
    if len(_SHELL_CACHE) > 24:
        _SHELL_CACHE.clear()
    _SHELL_CACHE[key] = res
    return res


def _build_shadow(w, h, r, pad, theme_name, scale):
    """构建并缓存纯悬浮投影底图。"""
    key = (w, h, r, pad, theme_name, round(scale, 3))
    cached = _SHADOW_CACHE.get(key)
    if cached is not None:
        return cached
    pal = THEMES[theme_name]
    tw = int(round((w + 2 * pad) * scale))
    th = int(round((h + 2 * pad) * scale))
    px = int(round(pad * scale))
    pw = int(round(w * scale))
    ph = int(round(h * scale))
    pr = r * scale
    base = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    if pad > 0:
        if pad <= 5:
            # 任务栏迷你胶囊：轻盈微贴合阴影，绝不在窄留白边界裁切
            s1 = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            dy1 = max(1, int(round(1.0 * scale)))
            sh_c = (pal["shadow1"][0], pal["shadow1"][1], pal["shadow1"][2], int(pal["shadow1"][3] * 0.65))
            ImageDraw.Draw(s1).rounded_rectangle(
                [px, px + dy1, px + pw, px + ph + dy1],
                radius=pr, fill=sh_c,
            )
            s1 = s1.filter(ImageFilter.GaussianBlur(radius=max(1, round(1.8 * scale))))
            base = Image.alpha_composite(base, s1)
        else:
            s1 = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            dy1 = int(round(5.0 * scale))
            ImageDraw.Draw(s1).rounded_rectangle(
                [px + 1, px + dy1, px + pw - 1, px + ph + dy1],
                radius=pr, fill=pal["shadow1"],
            )
            s1 = s1.filter(ImageFilter.GaussianBlur(radius=max(2, round(8.5 * scale))))
            base = Image.alpha_composite(base, s1)

            s2 = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            dy2 = int(round(2.0 * scale))
            ImageDraw.Draw(s2).rounded_rectangle(
                [px + 1, px + dy2, px + pw - 1, px + ph + dy2],
                radius=pr, fill=pal["shadow2"],
            )
            s2 = s2.filter(ImageFilter.GaussianBlur(radius=max(2, round(4.2 * scale))))
            base = Image.alpha_composite(base, s2)
    if len(_SHADOW_CACHE) > 16:
        _SHADOW_CACHE.clear()
    _SHADOW_CACHE[key] = base
    return base


def _build_shell(w, h, r, pad, theme_name, scale, bg_img=None, bg_gen=0,
                 glass_clear=0.84, glass_blur=0.32):
    """合成悬浮阴影 + 缓存光学折射玻璃底壳（背景未变时 0.1ms 命中缓存，支撑 30fps）。"""
    gc = clamp(float(glass_clear))
    gb = clamp(float(glass_blur))
    ckey = (
        w, h, round(r, 2), pad, theme_name, round(scale, 3),
        bg_gen if bg_img is not None else -1, round(gc, 2), round(gb, 2),
    )
    cached = _GLASS_FRAME_CACHE.get(ckey)
    if cached is not None:
        return cached.copy()

    px = int(round(pad * scale))
    pw = int(round(w * scale))
    ph = int(round(h * scale))
    pr = r * scale

    base = _build_shadow(w, h, r, pad, theme_name, scale).copy()
    overlay, glass_mask = _build_overlay_shell(pw, ph, pr, theme_name, scale, gc)

    if bg_img is not None:
        # 在半分辨率完成磨砂、色彩提亮与光学边缘折射，速度提升 3 倍 (~5ms)
        hw, hh = max(2, pw // 2), max(2, ph // 2)
        small_bg = bg_img.resize((hw, hh), Image.BILINEAR) if bg_img.size != (hw, hh) else bg_img
        if gb >= 0.03:
            rad = max(0.6, (gb ** 1.15) * 9.0 * scale)
            small_bg = small_bg.filter(ImageFilter.GaussianBlur(radius=rad))
        small_bg = ImageEnhance.Color(small_bg).enhance(1.16)

        lut = _build_refract_lut(hw, hh, pr * 0.5, scale * 0.5)
        if lut is not None and np is not None:
            c_r, c_g, c_b = lut
            arr = np.asarray(small_bg, dtype=np.float32)
            ref = np.empty((hh, hw, 3), dtype=np.uint8)
            ref[:, :, 0] = np.clip(_sample_channel(arr[:, :, 0], c_r), 0, 255).astype(np.uint8)
            ref[:, :, 1] = np.clip(_sample_channel(arr[:, :, 1], c_g), 0, 255).astype(np.uint8)
            ref[:, :, 2] = np.clip(_sample_channel(arr[:, :, 2], c_b), 0, 255).astype(np.uint8)
            glass_bg = Image.fromarray(ref, "RGB").resize((pw, ph), Image.BILINEAR).convert("RGBA")
        else:
            glass_bg = small_bg.resize((pw, ph), Image.BILINEAR).convert("RGBA")

        glass_clipped = glass_bg.copy()
        glass_clipped.putalpha(glass_mask)
        base.alpha_composite(glass_clipped, (px, px))

    base.alpha_composite(overlay, (px, px))
    if len(_GLASS_FRAME_CACHE) > 4:
        _GLASS_FRAME_CACHE.clear()
    _GLASS_FRAME_CACHE[ckey] = base
    return base.copy()


def _rrect_sdf_and_normal(w, h, r):
    """计算圆角矩形的精确内部距离场 dist_in（内部>0）与平滑外法向 (nx, ny)。"""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cx, cy = (w - 1) * 0.5, (h - 1) * 0.5
    dx = xx - cx
    dy = yy - cy
    hx = max(0.25, w * 0.5 - r)
    hy = max(0.25, h * 0.5 - r)
    ax = np.abs(dx)
    ay = np.abs(dy)
    qx = np.maximum(ax - hx, 0.0)
    qy = np.maximum(ay - hy, 0.0)
    qlen = np.hypot(qx, qy)
    in_corner = (ax > hx) & (ay > hy)
    edge_x = w * 0.5 - ax
    edge_y = h * 0.5 - ay
    dist_in = np.where(in_corner, r - qlen, np.minimum(edge_x, edge_y))

    # 解析外法向（拐角径向、直边垂直，避免有限差分锯齿）
    sx = np.where(dx >= 0.0, 1.0, -1.0).astype(np.float32)
    sy = np.where(dy >= 0.0, 1.0, -1.0).astype(np.float32)
    inv_q = np.where(qlen > 1e-4, 1.0 / np.maximum(qlen, 1e-4), 0.0)
    nx_c = sx * qx * inv_q
    ny_c = sy * qy * inv_q
    use_x = edge_x < edge_y
    nx_s = np.where(use_x, sx, 0.0).astype(np.float32)
    ny_s = np.where(use_x, 0.0, sy).astype(np.float32)
    nx_dir = np.where(in_corner, nx_c, nx_s)
    ny_dir = np.where(in_corner, ny_c, ny_s)
    return xx, yy, dx, dy, dist_in, nx_dir, ny_dir


def _get_pill_lens_lut(bw, bh, br, scale, theme_name, style, hover, raised):
    """构建并缓存透明悬浮液态玻璃透镜的折射位移场 + 外投影 + 2x超采样透明光圈。"""
    key = ("pill", bw, bh, round(br, 2), round(scale, 3), theme_name, style, bool(hover), bool(raised))
    ent = _LENS_LUT_CACHE.get(key)
    if ent is not None:
        return ent

    light = theme_name == "light"
    xx, yy, dx, dy, dist_in, nx_dir, ny_dir = _rrect_sdf_and_normal(bw, bh, br)
    cov = np.clip(dist_in + 0.5, 0.0, 1.0).astype(np.float32)

    if raised:
        # 纯净无色散光学凸透镜折射 + 柔和弯曲边缘（保留清晰液态折弯，不把背后文字拉成尖刺）
        bevel_w = min(min(bw, bh) * 0.42, 9.0 * scale)
        u = np.clip(1.0 - dist_in / max(1.0, bevel_w), 0.0, 1.0)
        rim_mag = (u ** 1.45) * ((7.2 if hover else 5.8) * scale)
        dx_rim = -nx_dir * rim_mag
        dy_rim = -ny_dir * rim_mag
        mag_k = 0.095 if hover else 0.075
        dx_mag = -dx * mag_k
        dy_mag = -dy * mag_k
        dx_g = dx_rim + dx_mag
        dy_g = dy_rim + dy_mag
        dx_r = dx_b = dx_g
        dy_r = dy_b = dy_g
    else:
        # 凹陷透明玻璃槽：纯净无色散微折弯
        bevel_w = min(min(bw, bh) * 0.36, 5.5 * scale)
        u = np.clip(1.0 - dist_in / max(1.0, bevel_w), 0.0, 1.0)
        rim_mag = (u ** 1.45) * (3.2 * scale)
        dx_g = nx_dir * rim_mag
        dy_g = ny_dir * rim_mag
        dx_r = dx_b = dx_g
        dy_r = dy_b = dy_g

    # 1. 外缘悬浮阴影（严格挖空按钮内部，始终纯净中性柔影，绝不加蓝圈阴影）
    pad_sh = int(round((6.5 if raised else 1.0) * scale))
    outer_sh = None
    if raised:
        sw, sh = bw + pad_sh * 2, bh + pad_sh * 2
        sh_img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        dy_s = int(round((3.2 if hover else 2.5) * scale))
        sh_a = (56 if hover else 42) if light else (136 if hover else 110)
        sh_col = (12, 22, 44, sh_a) if light else (0, 0, 0, sh_a)
        ImageDraw.Draw(sh_img).rounded_rectangle(
            [pad_sh, pad_sh + dy_s, pad_sh + bw - 1, pad_sh + bh - 1 + dy_s],
            radius=br, fill=sh_col,
        )
        sh_img = sh_img.filter(ImageFilter.GaussianBlur(max(1.0, (2.6 if hover else 2.1) * scale)))
        # 挖空内部，保证透明玻璃中心零灰影！
        sh_arr = np.asarray(sh_img, dtype=np.float32).copy()
        sh_arr[pad_sh:pad_sh + bh, pad_sh:pad_sh + bw, 3] *= (1.0 - cov)
        outer_sh = np.clip(sh_arr, 0.0, 255.0)

    # 2. 2x 超采样纯透明光圈叠加层（中心 100% 全透明，无蓝圈、无黑线）
    ss = 2
    hw, hh, hr = bw * ss, bh * ss, br * ss
    ks = scale * ss
    _, _, _, _, d2, _, _ = _rrect_sdf_and_normal(hw, hh, hr)
    c2 = np.clip(d2 + 0.5, 0.0, 1.0)
    ny2 = np.clip(np.arange(hh, dtype=np.float32)[:, None] / max(1.0, float(hh - 1)), 0.0, 1.0)
    nx2 = np.clip(np.arange(hw, dtype=np.float32)[None, :] / max(1.0, float(hw - 1)), 0.0, 1.0)
    dome_x2 = np.clip(1.0 - 0.36 * ((nx2 - 0.5) * 2.0) ** 2, 0.55, 1.0)

    ring_arr = np.zeros((hh, hw, 4), dtype=np.float32)
    if raised:
        # 锐利透明无色光圈：上左受光弧最亮 + 下右折射反光弧 + 两侧通透玻璃环
        ring_band = np.exp(-((d2 - 0.85 * ks) / max(0.60, 0.64 * ks)) ** 2) * c2
        tl_w = np.clip(1.18 - (nx2 * 0.38 + ny2 * 1.12), 0.0, 1.0) ** 1.15
        br_w = np.clip((nx2 * 0.35 + ny2 * 0.95) - 0.52, 0.0, 1.0) ** 1.25
        base_ring = 0.34 if hover else 0.26
        ring_peak = (238.0 if hover else 218.0) if light else (222.0 if hover else 192.0)
        w_alpha = ring_band * np.clip(
            ring_peak * (tl_w * 0.96 + br_w * 0.66 + base_ring), 0.0, 245.0
        )

        # 紧贴内缘的极柔和折射光晕（迅速衰减到 0，绝不糊进中心）
        inner_glow = np.exp(-((d2 - 1.85 * ks) / max(1.0, 1.65 * ks)) ** 2) * c2
        top_crescent = np.clip(1.0 - ny2 / 0.24, 0.0, 1.0) ** 2.2 * dome_x2 * np.clip((d2 - 0.6 * ks) / max(1.0, 1.5 * ks), 0.0, 1.0) * c2

        ring_arr[:, :, 0] = 255.0
        ring_arr[:, :, 1] = 255.0
        ring_arr[:, :, 2] = 255.0
        ring_arr[:, :, 3] = np.clip(
            w_alpha + inner_glow * (52.0 if hover else 38.0) + top_crescent * (64.0 if light else 48.0),
            0.0, 248.0,
        )
        halo_hi = Image.fromarray(ring_arr.astype(np.uint8), "RGBA")
    else:
        # 凹陷玻璃槽边界：同色系柔和微光唇，不留刺眼白圈
        rim_b = np.exp(-((d2 - 0.85 * ks) / max(0.55, 0.62 * ks)) ** 2) * c2
        low_lip = np.clip((ny2 - 0.42) / 0.58, 0.0, 1.0)
        up_lip = np.clip(1.0 - ny2 / 0.56, 0.0, 1.0)
        halo_hi = Image.new("RGBA", (hw, hh), (0, 0, 0, 0))
        la = np.zeros((hh, hw, 4), dtype=np.uint8)
        if style == "switch_on":
            la[:, :, :3] = (112, 198, 255)
            la_peak = 165.0
        else:
            la[:, :, :3] = (214, 222, 234) if light else (136, 152, 178)
            la_peak = 98.0 if light else 62.0
        la[:, :, 3] = np.clip(rim_b * (0.28 + low_lip * 0.72) * la_peak, 0, 255).astype(np.uint8)
        halo_hi = Image.alpha_composite(halo_hi, Image.fromarray(la, "RGBA"))
        ua = np.zeros((hh, hw, 4), dtype=np.uint8)
        ua[:, :, :3] = (0, 72, 192) if style == "switch_on" else ((15, 28, 56) if light else (0, 0, 0))
        ua[:, :, 3] = np.clip(rim_b * up_lip * (68.0 if style == "switch_on" else (26.0 if light else 68.0)), 0, 255).astype(np.uint8)
        halo_hi = Image.alpha_composite(halo_hi, Image.fromarray(ua, "RGBA"))

    halo_1x = np.asarray(halo_hi.resize((bw, bh), Image.LANCZOS), dtype=np.float32)
    ent = (cov, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b, outer_sh, pad_sh, halo_1x)
    if len(_LENS_LUT_CACHE) > 256:
        _LENS_LUT_CACHE.clear()
    _LENS_LUT_CACHE[key] = ent
    return ent


def _get_knob_lens_lut(R_px, scale, theme_name, active, blue):
    """构建并缓存 3D 球面折射放大透明水晶液滴滑块珠 LUT。"""
    key = ("knob", R_px, round(scale, 3), theme_name, bool(active), bool(blue))
    ent = _LENS_LUT_CACHE.get(key)
    if ent is not None:
        return ent

    light = theme_name == "light"
    d = R_px * 2 + 1
    yy, xx = np.mgrid[0:d, 0:d].astype(np.float32)
    dx = xx - R_px
    dy = yy - R_px
    r_px = np.hypot(dx, dy)
    rn = r_px / max(1.0, float(R_px))
    cov = np.clip((1.0 - rn) * R_px + 0.5, 0.0, 1.0).astype(np.float32)

    # 球面鱼眼液滴强折射（中心放大 + 边缘强折弯 + RGB 色散）
    inv_r = np.where(r_px > 1e-4, 1.0 / np.maximum(r_px, 1e-4), 0.0)
    nx_d = dx * inv_r
    ny_d = dy * inv_r
    u = np.clip(rn, 0.0, 1.0)
    rim_pull = (u ** 1.7) * (R_px * (0.72 if active else 0.58))
    mag_pull = 0.24
    dx_g = -nx_d * rim_pull - dx * mag_pull
    dy_g = -ny_d * rim_pull - dy * mag_pull
    dx_r = -nx_d * rim_pull * 1.24 - dx * mag_pull
    dy_r = -ny_d * rim_pull * 1.24 - dy * mag_pull
    dx_b = -nx_d * rim_pull * 0.76 - dx * mag_pull
    dy_b = -ny_d * rim_pull * 0.76 - dy * mag_pull

    # 仅外侧投影（纯中性柔和投影，无蓝圈）
    pad_sh = int(round(5.0 * scale))
    sz = d + pad_sh * 2
    sh_img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    dy_s = int(round((2.0 if active else 1.5) * scale))
    sh_a = (74 if active else 56) if light else (138 if active else 110)
    sh_col = (12, 24, 48, sh_a) if light else (0, 0, 0, sh_a)
    ImageDraw.Draw(sh_img).ellipse(
        [pad_sh, pad_sh + dy_s, pad_sh + d - 1, pad_sh + d - 1 + dy_s], fill=sh_col
    )
    sh_img = sh_img.filter(ImageFilter.GaussianBlur(max(1.0, (2.0 if active else 1.6) * scale)))
    sh_arr = np.asarray(sh_img, dtype=np.float32).copy()
    sh_arr[pad_sh:pad_sh + d, pad_sh:pad_sh + d, 3] *= (1.0 - cov)
    outer_sh = np.clip(sh_arr, 0.0, 255.0)

    # 2x 超采样饱满实色水晶白珠（带球面受光与柔和折光，不发空不带蓝圈）
    ss = 2
    d2 = d * ss
    R2 = (d2 - 1) * 0.5
    y2, x2 = np.mgrid[0:d2, 0:d2].astype(np.float32)
    rx = (x2 - R2) / max(1.0, R2)
    ry = (y2 - R2) / max(1.0, R2)
    rad2 = np.hypot(rx, ry)
    c2 = np.clip((1.0 - rad2) * R2 + 0.5, 0.0, 1.0)
    dist2 = (1.0 - rad2) * R2
    ks = scale * ss

    ty = np.clip((ry + 1.0) * 0.5, 0.0, 1.0)
    body = np.zeros((d2, d2, 4), dtype=np.float32)
    body[:, :, 0] = 255.0 - 16.0 * ty
    body[:, :, 1] = 255.0 - 10.0 * ty
    body[:, :, 2] = 255.0
    body[:, :, 3] = 252.0 * c2

    ring = np.exp(-((dist2 - 0.80 * ks) / max(0.55, 0.62 * ks)) ** 2) * c2
    spec = np.exp(-(((rx + 0.28) ** 2 + (ry + 0.32) ** 2) / 0.14)) * c2
    caust = np.exp(-(((rx * 0.78) ** 2 + (ry - 0.56) ** 2 * 2.4) / 0.24)) * c2

    halo_hi = Image.fromarray(np.clip(body, 0, 255).astype(np.uint8), "RGBA")
    gl = np.zeros((d2, d2, 4), dtype=np.uint8)
    gl[:, :, :3] = 255
    gl[:, :, 3] = np.clip(ring * 195.0 + spec * 220.0 + caust * 110.0, 0, 255).astype(np.uint8)
    halo_hi = Image.alpha_composite(halo_hi, Image.fromarray(gl, "RGBA"))

    halo_1x = np.asarray(halo_hi.resize((d, d), Image.LANCZOS), dtype=np.float32)
    ent = (cov, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b, outer_sh, pad_sh, halo_1x)
    if len(_LENS_LUT_CACHE) > 256:
        _LENS_LUT_CACHE.clear()
    _LENS_LUT_CACHE[key] = ent
    return ent


def _blend_slice_u8(dst_u8, src_rgba, y0, x0):
    """在 uint8 RGBA 画布局部切片上就地执行 Porter-Duff Over（仅切片转 float32，零整图拷贝）。"""
    sh, sw = src_rgba.shape[:2]
    H, W = dst_u8.shape[:2]
    dy0, dx0 = max(0, y0), max(0, x0)
    dy1, dx1 = min(H, y0 + sh), min(W, x0 + sw)
    if dy0 >= dy1 or dx0 >= dx1:
        return
    sy0, sx0 = dy0 - y0, dx0 - x0
    sy1, sx1 = sy0 + (dy1 - dy0), sx0 + (dx1 - dx0)
    s = src_rgba[sy0:sy1, sx0:sx1]
    sa = s[:, :, 3:4] * (1.0 / 255.0)
    inv_sa = 1.0 - sa
    d = dst_u8[dy0:dy1, dx0:dx1].astype(np.float32)
    da = d[:, :, 3:4] * (1.0 / 255.0)
    out_a = sa + da * inv_sa
    denom = np.maximum(out_a, 1e-5)
    d[:, :, :3] = (s[:, :, :3] * sa + d[:, :, :3] * (da * inv_sa)) / denom
    d[:, :, 3:4] = out_a * 255.0
    dst_u8[dy0:dy1, dx0:dx1] = np.clip(d, 0.0, 255.0).astype(np.uint8)


def _sample_rgb_coords(src_rgb, cr, cg, cb):
    """用预计算双线性坐标采样 RGB 折射图像（无色散时走单次向量化采样，提速 3 倍）。"""
    if cr is cg and cb is cg:
        x0, y0, x1, y1, w00, w10, w01, w11 = cg
        return (
            src_rgb[y0, x0] * w00[:, :, None]
            + src_rgb[y0, x1] * w10[:, :, None]
            + src_rgb[y1, x0] * w01[:, :, None]
            + src_rgb[y1, x1] * w11[:, :, None]
        )
    out = np.empty(cr[0].shape + (3,), dtype=np.float32)
    out[:, :, 0] = _sample_channel(src_rgb[:, :, 0], cr)
    out[:, :, 1] = _sample_channel(src_rgb[:, :, 1], cg)
    out[:, :, 2] = _sample_channel(src_rgb[:, :, 2], cb)
    return out


def _get_cached_coords(ckey, x0, y0, bw, bh, W, H, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b):
    ent = _LENS_COORD_CACHE.get(ckey)
    if ent is not None:
        return ent
    gy, gx = np.mgrid[y0:y0 + bh, x0:x0 + bw].astype(np.float32)
    cg = _prep_bilinear(gx + dx_g, gy + dy_g, W, H)
    if dx_r is dx_g and dy_r is dy_g and dx_b is dx_g and dy_b is dy_g:
        ent = (cg, cg, cg)
    else:
        ent = (
            _prep_bilinear(gx + dx_r, gy + dy_r, W, H),
            cg,
            _prep_bilinear(gx + dx_b, gy + dy_b, W, H),
        )
    if len(_LENS_COORD_CACHE) > 256:
        _LENS_COORD_CACHE.clear()
    _LENS_COORD_CACHE[ckey] = ent
    return ent


def _apply_glass_lenses(out_img, lenses, px, scale, theme_name, bg_img=None, bg_gen=0):
    """在真实桌面底壳上实时执行所有悬浮按钮/凹槽/液态条/水晶珠的像素级光学折射与透明光圈合成。"""
    if np is None or not lenses:
        return out_img

    W, H = out_img.size
    res_u8 = np.array(out_img, dtype=np.uint8, copy=True)
    # 准备锐利折射源：直接混入原始真实桌面像素（零额外模糊耗时，折射边缘最锋利逼真！）
    if bg_img is not None:
        bkey = (bg_gen, W, H, px, round(scale, 3), theme_name)
        src_rgb = _LENS_BG_CACHE.get(bkey)
        if src_rgb is None:
            pw, ph = W - 2 * px, H - 2 * px
            crisp = bg_img.resize((pw, ph), Image.BILINEAR) if bg_img.size != (pw, ph) else bg_img
            c_arr = np.asarray(crisp, dtype=np.float32)
            mix = res_u8[:, :, :3].astype(np.float32)
            # 38% 清晰桌面 + 62% 面板磨砂玻璃：既保留自然光学折弯，又避免背后黑字刺眼干扰图标
            mix[px:px + ph, px:px + pw] = c_arr * 0.38 + mix[px:px + ph, px:px + pw] * 0.62
            if len(_LENS_BG_CACHE) > 4:
                _LENS_BG_CACHE.clear()
            _LENS_BG_CACHE[bkey] = mix
            src_rgb = mix
    else:
        src_rgb = res_u8[:, :, :3].astype(np.float32)

    light = theme_name == "light"

    for item in lenses:
        kind = item[0]
        if kind == "pill":
            _, box, r, style, hover, raised = item
            x0 = px + int(round(box[0] * scale))
            y0 = px + int(round(box[1] * scale))
            x1 = px + int(round(box[2] * scale))
            y1 = px + int(round(box[3] * scale))
            bw, bh = max(4, x1 - x0), max(4, y1 - y0)
            br = min(min(bw, bh) * 0.5, max(1.0, r * scale))
            if x0 < 0 or y0 < 0 or x0 + bw > W or y0 + bh > H:
                continue
            cov, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b, outer_sh, pad_sh, halo_1x = _get_pill_lens_lut(
                bw, bh, br, scale, theme_name, style, hover, raised
            )
            if outer_sh is not None:
                _blend_slice_u8(res_u8, outer_sh, y0 - pad_sh, x0 - pad_sh)

            ckey = ("p", x0, y0, bw, bh, round(br, 1), W, H, bool(hover), bool(raised))
            cr, cg, cb = _get_cached_coords(ckey, x0, y0, bw, bh, W, H, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b)
            ref = _sample_rgb_coords(src_rgb, cr, cg, cb)
            if raised:
                gain = (1.07 if hover else 1.04) if light else (1.14 if hover else 1.08)
                bias = (7.0 if hover else 4.0) if light else (8.0 if hover else 4.0)
                ref = np.clip(ref * gain + bias, 0.0, 255.0)
            else:
                if style == "switch_on":
                    ref = np.empty((bh, bw, 3), dtype=np.float32)
                    ref[:, :, 0] = 28.0 if light else 46.0
                    ref[:, :, 1] = 136.0 if light else 148.0
                    ref[:, :, 2] = 252.0
                else:
                    # 洁净浅凹槽：白底壁纸上也清晰柔和
                    ref = np.clip(ref * (0.93 if light else 0.86) - (4.0 if light else 0.0), 0.0, 255.0)

            patch = np.empty((bh, bw, 4), dtype=np.float32)
            patch[:, :, :3] = ref
            patch[:, :, 3] = cov * 255.0
            _blend_slice_u8(res_u8, patch, y0, x0)
            _blend_slice_u8(res_u8, halo_1x, y0, x0)

        elif kind == "capsule":
            _, box, r, frac, inset, active_blue = item
            if frac <= 0.002:
                continue
            x0 = px + int(round((box[0] + inset) * scale))
            y0 = px + int(round((box[1] + inset) * scale))
            x1 = px + int(round((box[2] - inset) * scale))
            y1 = px + int(round((box[3] - inset) * scale))
            icw, ich = max(4, x1 - x0), max(4, y1 - y0)
            raw_fw = int(round(icw * frac))
            fw = max(min(icw, ich), min(icw, raw_fw)) if frac > 0.04 else max(4, raw_fw)
            fw = min(icw, max(4, fw))
            if x0 < 0 or y0 < 0 or x0 + fw > W or y0 + ich > H:
                continue
            cap_r = ich * 0.5
            xx, yy, dx, dy, dist_in, nx_dir, ny_dir = _rrect_sdf_and_normal(fw, ich, cap_r)
            cov = np.clip(dist_in + 0.5, 0.0, 1.0).astype(np.float32)

            # 凹槽内柔和托底微影（仅落在胶囊下缘外侧）
            sh_dy = max(1, int(round(1.4 * scale)))
            sh_a = (46.0 if active_blue else 34.0) * cov * (1.0 - np.roll(cov, sh_dy, axis=0))
            sh_p = np.zeros((ich, fw, 4), dtype=np.float32)
            sh_p[:, :, :3] = (12.0, 26.0, 56.0)
            sh_p[:, :, 3] = sh_a
            _blend_slice_u8(res_u8, sh_p, y0 + sh_dy, x0)

            # 饱满不透明液态玻璃胶囊：全程使用与拖条本体同色系的高光与折光边（绝不泛白边）
            tx = np.linspace(0.0, 1.0, fw, dtype=np.float32)[None, :, None]
            if active_blue:
                c_l = np.array([46.0, 152.0, 255.0], dtype=np.float32)
                c_r = np.array([0.0, 100.0, 242.0], dtype=np.float32)
                hi_dome = np.array([108.0, 194.0, 255.0], dtype=np.float32)
                hi_rim = np.array([118.0, 200.0, 255.0], dtype=np.float32)
                hi_caust = np.array([82.0, 182.0, 255.0], dtype=np.float32)
            elif light:
                c_l = np.array([186.0, 195.0, 209.0], dtype=np.float32)
                c_r = np.array([162.0, 173.0, 189.0], dtype=np.float32)
                hi_dome = np.array([208.0, 216.0, 228.0], dtype=np.float32)
                hi_rim = np.array([212.0, 220.0, 232.0], dtype=np.float32)
                hi_caust = np.array([196.0, 206.0, 220.0], dtype=np.float32)
            else:
                c_l = np.array([96.0, 108.0, 126.0], dtype=np.float32)
                c_r = np.array([76.0, 86.0, 104.0], dtype=np.float32)
                hi_dome = np.array([126.0, 138.0, 158.0], dtype=np.float32)
                hi_rim = np.array([134.0, 146.0, 168.0], dtype=np.float32)
                hi_caust = np.array([112.0, 124.0, 144.0], dtype=np.float32)
            ref = np.broadcast_to(c_l + (c_r - c_l) * tx, (ich, fw, 3)).copy()

            ny = np.clip(yy / max(1.0, float(ich - 1)), 0.0, 1.0)
            # 立体纵深 + 同色系顶部液面高光 + 同色系底部折光 + 同色系柔和外缘高光
            ref *= (1.02 - 0.12 * ny)[:, :, None]
            top_g = (np.clip(1.0 - ny / 0.45, 0.0, 1.0) ** 1.9)[:, :, None] * 0.42
            bot_c = (np.clip((ny - 0.62) / 0.38, 0.0, 1.0) ** 1.75)[:, :, None] * 0.36
            rim = np.exp(-((dist_in - 0.80 * scale) / max(0.55, 0.62 * scale)) ** 2)
            top_r = np.clip(1.14 - ny * 1.45, 0.0, 1.0)
            bot_r = np.clip((ny - 0.54) / 0.46, 0.0, 1.0)
            rim_w = np.clip(rim * (top_r * 0.66 + bot_r * 0.44 + 0.18), 0.0, 0.82)[:, :, None]

            ref = ref * (1.0 - top_g) + hi_dome * top_g
            ref = ref * (1.0 - bot_c) + hi_caust * bot_c
            ref = ref * (1.0 - rim_w) + hi_rim * rim_w
            ref = np.clip(ref, 0.0, 255.0)

            patch = np.empty((ich, fw, 4), dtype=np.float32)
            patch[:, :, :3] = ref
            patch[:, :, 3] = cov * 255.0
            _blend_slice_u8(res_u8, patch, y0, x0)

        elif kind == "knob":
            _, c, r, active, blue = item
            R_px = max(3, int(round(r * scale)))
            cx_p = px + int(round(c[0] * scale))
            cy_p = px + int(round(c[1] * scale))
            x0, y0 = cx_p - R_px, cy_p - R_px
            d = R_px * 2 + 1
            if x0 < 0 or y0 < 0 or x0 + d > W or y0 + d > H:
                continue
            cov, dx_r, dy_r, dx_g, dy_g, dx_b, dy_b, outer_sh, pad_sh, halo_1x = _get_knob_lens_lut(
                R_px, scale, theme_name, active, False
            )
            _blend_slice_u8(res_u8, outer_sh, y0 - pad_sh, x0 - pad_sh)
            _blend_slice_u8(res_u8, halo_1x, y0, x0)

    return Image.fromarray(res_u8, "RGBA")


class Cv:
    """RGBA 高 DPI 超采样画布：支持背景底壳、实时透镜折射队列与前景矢量/文字解耦缓存。"""

    def __init__(self, w, h, radius, theme_name, pad=PAD, bg_img=None, bg_gen=0,
                 glass_clear=0.84, glass_blur=0.32, build_shell=True):
        self.w, self.h = w, h
        self.pad = pad
        self.s = SCALE
        self.k = self.s * 2.0
        self.theme_name = theme_name
        self.bg_img = bg_img
        self.bg_gen = bg_gen
        self.shell = (
            _build_shell(
                w, h, radius, pad, theme_name, self.s,
                bg_img=bg_img, bg_gen=bg_gen,
                glass_clear=glass_clear, glass_blur=glass_blur,
            )
            if build_shell
            else None
        )
        self.fg = Image.new(
            "RGBA",
            (int(round(w * self.k)), int(round(h * self.k))),
            (0, 0, 0, 0),
        )
        self.d = ImageDraw.Draw(self.fg, "RGBA")
        self.texts = []
        self.lenses = []

    def _b(self, box):
        return [float(v) * self.k for v in box]

    def rr(self, box, r, fill=None, outline=None, w=1):
        self.d.rounded_rectangle(
            self._b(box),
            radius=r * self.k,
            fill=_rgba(fill) if fill is not None else None,
            outline=_rgba(outline) if outline is not None else None,
            width=max(1, int(round(w * self.k))),
        )

    def circle(self, c, r, fill=None, outline=None, w=1):
        box = (c[0] - r, c[1] - r, c[0] + r, c[1] + r)
        self.d.ellipse(
            self._b(box),
            fill=_rgba(fill) if fill is not None else None,
            outline=_rgba(outline) if outline is not None else None,
            width=max(1, int(round(w * self.k))),
        )

    def polygon(self, pts, fill=None, outline=None):
        self.d.polygon(
            [(p[0] * self.k, p[1] * self.k) for p in pts],
            fill=_rgba(fill) if fill is not None else None,
            outline=_rgba(outline) if outline is not None else None,
        )

    def line(self, *args):
        nums, col, w = [], (255, 255, 255, 255), 1
        for a in args:
            if isinstance(a, (str, tuple)) and (
                isinstance(a, str) or (len(a) in (3, 4) and len(nums) >= 4)
            ):
                col = a
            elif isinstance(a, (tuple, list)):
                nums.extend(a)
            else:
                w = a
        if len(nums) < 4:
            return
        self.d.line(
            [v * self.k for v in nums[:4]],
            fill=_rgba(col),
            width=max(1, int(round(w * self.k))),
        )

    def arc(self, box, a0, a1, fill, w=1):
        self.d.arc(
            self._b(box),
            a0,
            a1,
            fill=_rgba(fill),
            width=max(1, int(round(w * self.k))),
        )

    def glass_pill(self, box, r, style="neutral", hover=False, raised=True):
        """注册透明悬浮 3D 液态玻璃透镜（实时像素级折射 + 透明光圈，无灰底）。"""
        self.lenses.append(("pill", tuple(box), float(r), str(style), bool(hover), bool(raised)))

    def glass_capsule(self, box, r, frac, inset=0.0, active_blue=True):
        """注册实时背景折射的液态玻璃进度胶囊。"""
        if frac > 0.002:
            self.lenses.append(("capsule", tuple(box), float(r), float(frac), float(inset), bool(active_blue)))

    def glass_knob(self, c, r, active=False, blue=False):
        """注册 3D 球面折射放大透明水晶液滴滑块珠/开关球。"""
        self.lenses.append(("knob", (float(c[0]), float(c[1])), float(r), bool(active), bool(blue)))

    def capsule_fill(self, box, r, frac, c_left, c_right, solid_col=None, fade_tail=0, inset=0.0):
        """在圆角胶囊内绘制两端全圆润、带悬浮投影与曲面折射光的液态玻璃进度胶囊。"""
        if frac <= 0.002:
            return
        x0, y0, x1, y1 = [int(round(v * self.k)) for v in box]
        cw, ch = max(1, x1 - x0), max(1, y1 - y0)
        ins = int(round(inset * self.k))
        ix0, iy0 = ins, ins
        icw, ich = max(2, cw - 2 * ins), max(2, ch - 2 * ins)
        ir = max(1.0, (r - inset) * self.k) if ins > 0 else ich / 2.0

        # 进度右端位置（按胶囊中心对齐，最小保留一个圆端确保永不出现直角）
        raw_fw = int(round(icw * frac))
        fw = max(min(icw, ich), min(icw, raw_fw)) if frac > 0.04 else max(2, raw_fw)

        outer = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(outer).rounded_rectangle(
            [ix0, iy0, ix0 + icw - 1, iy0 + ich - 1], radius=ir, fill=255
        )
        # 凹槽完整边界（给液态胶囊投影用，避免投影溢出滑轨）
        trough_mask = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(trough_mask).rounded_rectangle(
            [0, 0, cw - 1, ch - 1], radius=max(1.0, r * self.k), fill=255
        )

        # 全圆角胶囊裁剪遮罩（左右两端均圆润，无任何直角）
        pill_mask = Image.new("L", (cw, ch), 0)
        cap_r = ich / 2.0
        if fw >= ich:
            ImageDraw.Draw(pill_mask).rounded_rectangle(
                [ix0, iy0, ix0 + fw - 1, iy0 + ich - 1], radius=cap_r, fill=255
            )
        else:
            # 极小进度时用向左偏移的圆形液滴与外框交集，形成柔和月牙/水滴
            ImageDraw.Draw(pill_mask).rounded_rectangle(
                [ix0 + fw - ich, iy0, ix0 + fw - 1, iy0 + ich - 1], radius=cap_r, fill=255
            )

        tail = int(round(fade_tail * self.k))
        if tail > 2 and fw > 4:
            fade = Image.new("L", (cw, ch), 0)
            fd = ImageDraw.Draw(fade)
            solid_end = ix0 + max(0, fw - tail)
            if solid_end > ix0:
                fd.rectangle([ix0, 0, solid_end, ch], fill=255)
            span = max(1, ix0 + fw - solid_end)
            for i in range(solid_end, ix0 + fw):
                t = 1.0 - (i - solid_end) / float(span)
                fd.line([(i, 0), (i, ch)], fill=int(255 * (t ** 1.5)))
            pill_mask = ImageChops.darker(pill_mask, fade)

        mask = ImageChops.darker(outer, pill_mask)
        layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))

        # 液态胶囊下方的悬浮投射影（让进度条真正在凹槽里“浮起来”）
        if solid_col is None and fade_tail == 0 and fw >= 6:
            sh_dy = max(1, int(round(1.6 * self.k)))
            sh_col = (0, 72, 198, 74) if self.theme_name == "light" else (0, 0, 0, 120)
            sh = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            rx1_s = ix0 + fw - 1
            rx0_s = ix0 if fw >= ich else ix0 + fw - ich
            ImageDraw.Draw(sh).rounded_rectangle(
                [rx0_s, iy0 + sh_dy, rx1_s, iy0 + ich - 1 + sh_dy],
                radius=cap_r, fill=sh_col,
            )
            sh = sh.filter(ImageFilter.GaussianBlur(max(1.0, 1.9 * self.k)))
            sh.putalpha(ImageChops.multiply(sh.split()[3], trough_mask))
            layer = Image.alpha_composite(layer, sh)

        if solid_col is not None:
            fill_img = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            fill_img.paste(_rgba(solid_col), (0, 0, cw, ch))
        elif np is not None:
            a, b = _rgba(c_left), _rgba(c_right)
            arr_g = np.zeros((ch, cw, 4), dtype=np.uint8)
            t_arr = np.linspace(0.0, (fw - 1) / float(max(1, icw - 1)), fw, dtype=np.float32)
            for c in range(4):
                arr_g[iy0:iy0 + ich, ix0:ix0 + fw, c] = np.clip(
                    a[c] + (b[c] - a[c]) * t_arr, 0, 255
                ).astype(np.uint8)
            fill_img = Image.fromarray(arr_g, "RGBA")

            # 顶部曲面液态高光带 + 底部内部折射汇聚光
            gloss_arr = np.zeros((ch, cw, 4), dtype=np.uint8)
            gloss_h = max(3, int(ich * 0.48))
            gt = 1.0 - np.arange(gloss_h, dtype=np.float32) / float(gloss_h)
            ga = np.clip(124.0 * (gt ** 1.75), 0, 255).astype(np.uint8)
            gloss_arr[iy0:iy0 + gloss_h, ix0:ix0 + fw, :3] = 255
            gloss_arr[iy0:iy0 + gloss_h, ix0:ix0 + fw, 3] = ga[:, None]

            caust_h = max(2, int(ich * 0.30))
            ct = np.arange(caust_h, dtype=np.float32) / float(max(1, caust_h - 1))
            ca = np.clip(84.0 * (ct ** 1.8), 0, 255).astype(np.uint8)
            y_c0 = iy0 + ich - caust_h
            gloss_arr[y_c0:iy0 + ich, ix0:ix0 + fw, 0] = 205
            gloss_arr[y_c0:iy0 + ich, ix0:ix0 + fw, 1] = 236
            gloss_arr[y_c0:iy0 + ich, ix0:ix0 + fw, 2] = 255
            gloss_arr[y_c0:iy0 + ich, ix0:ix0 + fw, 3] = np.maximum(
                gloss_arr[y_c0:iy0 + ich, ix0:ix0 + fw, 3], ca[:, None]
            )

            gloss = Image.fromarray(gloss_arr, "RGBA")
            gd = ImageDraw.Draw(gloss, "RGBA")
            rx1 = ix0 + fw - 1
            rx0 = ix0 if fw >= ich else ix0 + fw - ich
            rim_w = max(1, int(round(1.05 * self.k)))
            gd.rounded_rectangle(
                [rx0 + 1, iy0 + 1, rx1 - 1, iy0 + ich - 2],
                radius=max(1.0, cap_r - 1),
                outline=(255, 255, 255, 138),
                width=rim_w,
            )
            fill_img = Image.alpha_composite(fill_img, gloss)
        else:
            fill_img = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            a, b = _rgba(c_left), _rgba(c_right)
            fd = ImageDraw.Draw(fill_img)
            for i in range(ix0, ix0 + fw):
                t = (i - ix0) / float(max(1, icw - 1))
                fd.line(
                    [(i, 0), (i, ch)],
                    fill=tuple(int(a[c] + (b[c] - a[c]) * t) for c in range(4)),
                )
            gloss = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            gd = ImageDraw.Draw(gloss, "RGBA")
            rx1 = ix0 + fw - 1
            rx0 = ix0 if fw >= ich else ix0 + fw - ich
            gd.rounded_rectangle(
                [rx0 + 1, iy0 + 1, rx1 - 1, iy0 + ich - 2],
                radius=max(1.0, cap_r - 1),
                outline=(255, 255, 255, 148),
                width=max(2, int(round(1.4 * self.k))),
            )
            fill_img = Image.alpha_composite(fill_img, gloss)

        pill_rgba = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        pill_rgba.paste(fill_img, (0, 0), mask)
        layer = Image.alpha_composite(layer, pill_rgba)
        self.fg.alpha_composite(layer, (x0, y0))
        self.d = ImageDraw.Draw(self.fg, "RGBA")

    def crescent(self, c, r, fill):
        """用圆形差集绘出锐利干净的月牙图标。"""
        R = int(round(r * self.k))
        pad = 4
        sz = R * 2 + pad * 2
        cx = cy = R + pad
        m1 = Image.new("L", (sz, sz), 0)
        ImageDraw.Draw(m1).ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
        ox = int(round(R * 0.44))
        oy = -int(round(R * 0.24))
        r2 = int(round(R * 0.88))
        ImageDraw.Draw(m1).ellipse(
            [cx + ox - r2, cy + oy - r2, cx + ox + r2, cy + oy + r2], fill=0
        )
        col = _rgba(fill)
        layer = Image.new("RGBA", (sz, sz), (col[0], col[1], col[2], 0))
        layer.putalpha(ImageChops.multiply(m1, Image.new("L", (sz, sz), col[3])))
        self.fg.alpha_composite(
            layer,
            (int(round(c[0] * self.k)) - cx, int(round(c[1] * self.k)) - cy),
        )
        self.d = ImageDraw.Draw(self.fg, "RGBA")

    def glow(self, c, r, color, strength=0.25):
        R = int(round(r * self.k))
        if R < 3:
            return
        size = R * 2
        rgb_c = _rgba(color)[:3]
        gl = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        gd = ImageDraw.Draw(gl, "RGBA")
        steps = 10
        for i in range(steps):
            t = i / float(steps - 1)
            rad = R * (1.0 - t)
            alpha = int(255 * strength * (t ** 1.6))
            if rad < 0.5 or alpha <= 0:
                continue
            gd.ellipse(
                [R - rad, R - rad, R + rad, R + rad],
                fill=(rgb_c[0], rgb_c[1], rgb_c[2], alpha),
            )
        self.fg.alpha_composite(
            gl,
            (int(round(c[0] * self.k)) - R, int(round(c[1] * self.k)) - R),
        )
        self.d = ImageDraw.Draw(self.fg, "RGBA")

    def tw(self, s, size, bold=False):
        f = font(max(6, int(round(size * self.s))), bold)
        try:
            return f.getlength(s) / float(self.s)
        except Exception:
            return len(s) * size * 0.62

    def fit_text(self, s, max_w, size, bold=False):
        if self.tw(s, size, bold) <= max_w:
            return s
        ell = "…"
        lo, hi = 0, len(s)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.tw(s[:mid] + ell, size, bold) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return s[:lo] + ell if lo > 0 else ell

    def text(self, xy, s, size, fill, bold=False, anchor="lm"):
        self.texts.append((xy, s, size, _rgba(fill), bold, anchor))

    def build_fg_layer(self):
        """生成仅含前景矢量与文字的透明图层（浅色锐利无脏影，深色带轻柔微影）。"""
        pw = int(round(self.w * self.s))
        ph = int(round(self.h * self.s))
        fg_1x = self.fg.resize((pw, ph), Image.BILINEAR)

        if self.theme_name == "light":
            out = fg_1x.copy()
        else:
            sh_a = fg_1x.split()[3].point(lambda v: int(v * 0.45))
            sh_layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
            sh_layer.putalpha(sh_a)
            out = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
            out.alpha_composite(sh_layer, (0, max(1, int(round(0.9 * self.s)))))
            out.alpha_composite(fg_1x, (0, 0))

        d = ImageDraw.Draw(out, "RGBA")
        halo_col = (255, 255, 255, 58) if self.theme_name == "light" else (0, 0, 0, 110)
        for xy, s, size, fill, bold, anchor in self.texts:
            fs = max(6, int(round(size * self.s)))
            f = font(fs, bold)
            tx, ty = xy[0] * self.s, xy[1] * self.s
            d.text((tx, ty + 0.8), s, font=f, fill=halo_col, anchor=anchor)
            d.text((tx, ty), s, font=f, fill=fill, anchor=anchor)
        return out

    def finish(self):
        px = int(round(self.pad * self.s))
        fg_layer = self.build_fg_layer()
        out = self.shell
        if self.lenses:
            out = _apply_glass_lenses(
                out, self.lenses, px, self.s, self.theme_name,
                bg_img=self.bg_img, bg_gen=self.bg_gen,
            )
        out.alpha_composite(fg_layer, (px, px))
        return out


# ------------------------------------------------------------------ 系统托盘
def tray_image():
    S = 8
    N = 32 * S
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    grad = Image.new("RGB", (N, N))
    gd = ImageDraw.Draw(grad)
    top, bot = (59, 158, 255), (0, 102, 245)
    for i in range(N):
        t = i / (N - 1.0)
        gd.line(
            [(0, i), (N, i)],
            fill=tuple(int(top[k] + (bot[k] - top[k]) * t) for k in range(3)),
        )
    mask = Image.new("L", (N, N), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, N - 1, N - 1], radius=int(N * 0.28), fill=255
    )
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    for i, h in enumerate((0.30, 0.58, 0.42)):
        x = N * (0.315 + i * 0.185)
        bw = N * 0.048
        d.rounded_rectangle(
            [x - bw, N / 2.0 - N * h / 2.0, x + bw, N / 2.0 + N * h / 2.0],
            radius=bw,
            fill=(255, 255, 255, 255),
        )
    return img.resize((64, 64), Image.LANCZOS)


def _copy_image_to_clipboard(pil_img, hwnd=None):
    """将 PIL RGB 图像写入 Windows 剪贴板 (CF_DIB)，方便直接 Ctrl+V 粘贴。"""
    import io

    buf = io.BytesIO()
    pil_img.convert("RGB").save(buf, "BMP")
    dib = buf.getvalue()[14:]  # 去掉 14 字节 BITMAPFILEHEADER 即标准 CF_DIB

    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.EmptyClipboard.restype = wintypes.BOOL
    u32.CloseClipboard.restype = wintypes.BOOL
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]

    hmem = k32.GlobalAlloc(0x0042, len(dib))  # GHND = GMEM_MOVEABLE | GMEM_ZEROINIT
    if not hmem:
        return False
    ptr = k32.GlobalLock(hmem)
    if not ptr:
        k32.GlobalFree(hmem)
        return False
    ctypes.memmove(ptr, dib, len(dib))
    k32.GlobalUnlock(hmem)

    opened = False
    owner = hwnd or 0
    for _ in range(4):
        if u32.OpenClipboard(owner) or (owner and u32.OpenClipboard(0)):
            opened = True
            break
        time.sleep(0.03)
    if not opened:
        k32.GlobalFree(hmem)
        return False
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(8, hmem):  # CF_DIB = 8
            k32.GlobalFree(hmem)
            return False
        return True
    finally:
        u32.CloseClipboard()


class Tray:
    """系统托盘图标：子线程消息通过队列回到 Tk 主线程执行。"""

    def __init__(self, app):
        import pystray

        self.app = app
        self.q = queue.Queue()
        self._title = None
        self.icon = pystray.Icon(
            "audio_hub",
            tray_image(),
            "音频路由",
            pystray.Menu(
                pystray.MenuItem("显示 / 隐藏面板", self._ask("toggle"), default=True),
                pystray.MenuItem("缩小到任务栏 / 展开面板", self._ask("toggle_mini")),
                pystray.MenuItem("静音 / 取消静音", self._ask("mute")),
                pystray.MenuItem("切换浅色 / 深色外观", self._ask("theme")),
                pystray.MenuItem(
                    "允许外部截图（冻结背景）",
                    self._ask("capture_mode"),
                    checked=lambda _item: bool(getattr(app, "capture_mode", False)),
                ),
                pystray.MenuItem("一键复制面板截图", self._ask("snapshot")),
                pystray.MenuItem("重新连接平板", self._ask("retry")),
                pystray.MenuItem("重启程序", self._ask("restart")),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("打开日志", self._ask("log")),
                pystray.MenuItem("退出", self._ask("quit")),
            ),
        )
        self.icon.run_detached()

    def _ask(self, act):
        def _cb(*_a):
            self.q.put(act)
        return _cb

    def set_title(self, text):
        if text == self._title:
            return
        self._title = text
        try:
            self.icon.title = text
        except Exception:
            pass

    def notify(self, text):
        try:
            self.icon.notify(text, "音频路由")
        except Exception:
            pass

    def drain(self, app):
        while True:
            try:
                act = self.q.get_nowait()
            except queue.Empty:
                return False
            if act == "toggle":
                if app.hidden:
                    app.show_panel()
                else:
                    app.hide_panel()
            elif act == "toggle_mini":
                if app.hidden:
                    app.show_panel()
                app._toggle_mini()
            elif act == "mute":
                app.toggle_mute()
            elif act == "theme":
                app.toggle_theme()
            elif act == "capture_mode":
                app.toggle_capture_mode()
            elif act == "snapshot":
                app.save_panel_snapshot()
            elif act == "retry":
                app.hub.retry()
                app.render(force=True)
            elif act == "restart":
                app.restart_app()
                return False
            elif act == "log":
                app.open_log()
            elif act == "quit":
                return True

    def stop(self):
        try:
            self.icon.stop()
        except Exception:
            pass


# ------------------------------------------------------------------ 悬浮面板 UI
CW, CH_BASE, CH_SET = 328, 148, 432
MW, MH = 248, 38

FADER_X0, FADER_X1 = 64, 266
MINI_FADER_X0, MINI_FADER_X1 = 48, 150
SET_SLIDER_X0, SET_SLIDER_X1 = 110, 268


class Panel(tk.Tk):
    def __init__(self, cfg, hub):
        super().__init__()
        self.cfg = cfg
        self.hub = hub
        self.audio = AudioTracker()
        self.mini = bool(cfg.get("mini", False))
        self.show_settings = False
        self.theme = cfg.get("theme") if cfg.get("theme") in THEMES else "light"
        self.glass_clear = clamp(float(cfg.get("glass_clear", 0.84)))
        self.glass_blur = clamp(float(cfg.get("glass_blur", 0.32)))

        self.vol = clamp(float(cfg.get("vol", 0.4475)))
        self.anim_vol = self.vol
        self.muted = bool(cfg.get("muted", False))
        self.smooth_peak = 0.0
        self.endpoint_name = "默认输出设备"

        self.sess = None
        self.last_pid = None
        self._last_tablet_vol_seq = 0
        self._pending_tablet_vol = None
        self.hub.on_tablet_vol = self._on_tablet_vol_event
        self.hits = []
        self.hover = None
        self.drag_mode = None
        self._drag_win = None
        self._photo = None
        self._img_id = None
        self._last_px = None
        self._sig = None
        self._save_job = None
        self._frame_job = None
        self.hidden = False
        self._fs_hidden = False
        self.tray = None
        self.spx = (FADER_X0, FADER_X1)

        self._layered = None
        self._hwnd = None
        self._sampler = ScreenSampler()
        self._dock = TaskbarDock()
        self._bg_img = None
        self._bg_thumb = None
        self._bg_gen = 0
        self._fg_cache = None     # (fg_sig, fg_layer, hits, lenses)
        self._win_xy = [0, 0]
        self._pending_drag = None
        self._drag_job = None
        self._last_drag_ts = 0.0
        self._frame_count = 0
        self._active_until = 0.0
        self._last_bg_ts = 0.0
        self._last_peak_ts = 0.0
        self._last_z_ts = 0.0
        self._pad = MINI_PAD if self.mini else PAD
        self.capture_mode = False

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=MAGIC)

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=MAGIC)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-3>", self._press_drag)
        self.canvas.bind("<B3-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-3>", self._release)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", self._leave)
        self.canvas.bind("<MouseWheel>", self._wheel)

        self.bind("<Escape>", lambda _e: self.hide_panel() if self.tray else None)
        self.bind("<KeyPress-m>", lambda _e: self.toggle_mute())
        self.bind("<KeyPress-M>", lambda _e: self.toggle_mute())
        self.bind("<Up>", lambda _e: self._nudge_vol(0.02))
        self.bind("<Down>", lambda _e: self._nudge_vol(-0.02))
        self.bind("<Left>", lambda _e: self._nudge_mini_x(-16))
        self.bind("<Right>", lambda _e: self._nudge_mini_x(16))
        self.bind("<F12>", lambda _e: self.toggle_capture_mode())
        self.bind("<Control-s>", lambda _e: self.save_panel_snapshot())
        self.bind("<Control-S>", lambda _e: self.save_panel_snapshot())

        self._init_layered()
        self._place_window()
        self.render(force=True)
        self._init_tray()
        self.tick()
        self._start_frames()

    def _init_layered(self):
        try:
            self.update_idletasks()
            ls = LayeredSurface()
            hwnd = ls.get_hwnd(self)
            ls.enable(hwnd)
            self._sampler.exclude_hwnd(hwnd)
            self._layered = ls
            self._hwnd = hwnd
            self._pad = MINI_PAD if self.mini else PAD
        except Exception as e:
            log("分层窗口初始化失败，回退色键透明: %r" % (e,), "WARN")
            self._layered = None
            self._hwnd = None
            self._pad = 0
            try:
                self.attributes("-transparentcolor", MAGIC)
            except Exception:
                pass

    def _capture_bg(self, win_x=None, win_y=None):
        if self._layered is None or not self._hwnd or self.hidden or self.capture_mode:
            return False
        if not self._sampler.exclude_hwnd(self._hwnd):
            return False
        w, h = self._size()
        pad_px = int(round(self._pad * SCALE))
        wx = self._win_xy[0] if win_x is None else int(win_x)
        wy = self._win_xy[1] if win_y is None else int(win_y)
        gx = wx + pad_px
        gy = wy + pad_px
        gw = max(4, int(round(w * SCALE)))
        gh = max(4, int(round(h * SCALE)))
        img, thumb = self._sampler.capture_if_changed(gx, gy, gw, gh, self._bg_thumb)
        if img is not None:
            self._bg_thumb = thumb
            self._bg_img = img
            self._bg_gen += 1
            return True
        return False

    # ---------- 托盘
    def _init_tray(self):
        try:
            self.tray = Tray(self)
            self.after(250, self._poll_tray)
        except Exception as e:
            self.tray = None
            log("托盘初始化失败: %r" % (e,), "WARN")

    def _poll_tray(self):
        if self.tray is None:
            return
        if self.tray.drain(self):
            self._quit()
            return
        self.after(250, self._poll_tray)

    def hide_panel(self):
        self._save()
        self.hidden = True
        self._stop_frames()
        self.withdraw()
        if self.tray is not None and not self.cfg.get("tray_hinted"):
            self.tray.notify("已最小化到托盘，点图标可重新打开")
            self.cfg["tray_hinted"] = True
            save_cfg(self.cfg)

    def show_panel(self):
        self.hidden = False
        self._fs_hidden = False
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        if self._layered is not None:
            try:
                self.update_idletasks()
                self._hwnd = self._layered.get_hwnd(self)
                self._layered.enable(self._hwnd)
                if self.capture_mode:
                    self._sampler.include_hwnd(self._hwnd)
                else:
                    self._sampler.exclude_hwnd(self._hwnd)
                if self.mini:
                    tb_hwnd, _, _ = self._dock.get_geometry()
                    self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)
            except Exception:
                pass
        self._capture_bg()
        self._sig = None
        self.render(force=True)
        self._start_frames()

    def toggle_capture_mode(self):
        """切换外部截图兼容模式：关闭 WDA_EXCLUDEFROMCAPTURE 并冻结当前折射背景。"""
        if not self.capture_mode:
            if self._layered is not None and self._hwnd:
                self._capture_bg()
                self.capture_mode = True
                self._sampler.include_hwnd(self._hwnd)
            else:
                self.capture_mode = True
            log("已开启外部截图模式（WDA_NONE，冻结背景刷新）")
            if self.tray is not None:
                self.tray.notify("已允许外部截图（微信/QQ/Win+Shift+S 可直接截取）；再按 F12 恢复实时折射")
        else:
            self.capture_mode = False
            if self._layered is not None and self._hwnd:
                self._sampler.exclude_hwnd(self._hwnd)
                self._capture_bg()
            self._sig = None
            self.render(force=True)
            log("已恢复实时液态玻璃采样（WDA_EXCLUDEFROMCAPTURE）")
            if self.tray is not None:
                self.tray.notify("已恢复实时液态玻璃背景折射")

    def save_panel_snapshot(self):
        """把当前面板与真实桌面背景合成为 PNG，写入剪贴板并保存到目录。"""
        try:
            if self.hidden:
                self.show_panel()
            w_px, h_px = self._win_px()
            margin = max(16, int(round(20 * SCALE)))
            wx, wy = int(self._win_xy[0]), int(self._win_xy[1])
            panel_img = self._compose()
            snap_bg = None
            if self._layered is not None and self._hwnd and not self.capture_mode:
                if self._sampler.exclude_hwnd(self._hwnd):
                    snap_bg = self._sampler.capture(wx - margin, wy - margin, w_px + 2 * margin, h_px + 2 * margin)
            if snap_bg is not None:
                out = snap_bg.convert("RGBA")
                out.alpha_composite(panel_img, (margin, margin))
                final = out.convert("RGB")
            else:
                bg_c = (240, 244, 250) if self.theme == "light" else (18, 22, 32)
                out = Image.new("RGBA", (w_px + 2 * margin, h_px + 2 * margin), bg_c + (255,))
                out.alpha_composite(panel_img, (margin, margin))
                final = out.convert("RGB")
            out_path = os.path.join(BASE, "panel_screenshot.png")
            final.save(out_path)
            copied = _copy_image_to_clipboard(final, hwnd=self._hwnd)
            log("已保存面板截图: %s (剪贴板=%s)" % (out_path, copied))
            if self.tray is not None:
                msg = "面板截图已复制到剪贴板，可直接 Ctrl+V 粘贴" if copied else "面板截图已保存到 panel_screenshot.png"
                self.tray.notify(msg)
        except Exception as e:
            log("面板截图失败: %r" % (e,), "WARN")

    # ---------- 尺寸与任务栏停靠定位
    def _mini_height(self):
        """按当前 Windows 任务栏高度自适应迷你胶囊逻辑高度，确保垂直居中嵌在任务栏内。"""
        try:
            dock = getattr(self, "_dock", None)
            if dock is not None:
                _, (tb_l, tb_t, tb_r, tb_b), _ = dock.get_geometry()
                tb_h = tb_b - tb_t
                if tb_h >= 24:
                    pad = MINI_PAD if self._layered is not None else 0
                    avail = int(tb_h / max(0.5, SCALE)) - 2 * pad - 4
                    return min(38, max(24, avail))
        except Exception:
            pass
        return MH

    def _size(self):
        if self.mini:
            return (MW, self._mini_height())
        return (CW, CH_SET if self.show_settings else CH_BASE)

    def _win_px(self):
        w, h = self._size()
        return (
            int(round((w + 2 * self._pad) * SCALE)),
            int(round((h + 2 * self._pad) * SCALE)),
        )

    def _taskbar_slot(self, w, h, x_override=None, force_scan=False):
        """计算迷你胶囊嵌入任务栏内的物理坐标 (x, y)：纵向居中，横向尊重用户调节并智能避让任务栏组件（含隐藏的 TaskbarLyrics）。"""
        _, tb_rect, tray_left = self._dock.get_geometry()
        tb_l, tb_t, tb_r, tb_b = tb_rect
        tb_h = max(h, tb_b - tb_t)
        y = tb_t + (tb_h - h) // 2
        if x_override is not None:
            desired_x = int(x_override)
        elif self.cfg.get("mini_tb_x") is not None:
            desired_x = int(self.cfg["mini_tb_x"])
        elif tray_left is not None and tray_left > tb_l + w + 16:
            desired_x = tray_left - w - int(round(12 * SCALE))
        else:
            desired_x = tb_r - w - int(round(240 * SCALE))
        avoid = bool(self.cfg.get("mini_tb_avoid", True))
        obstacles = self._dock.collect_obstacles(self._hwnd, force=force_scan) if avoid else []
        x = self._dock.resolve_x(desired_x, w, tb_rect, obstacles, avoid=avoid)
        return x, y

    def _tb_pos_ratio(self):
        """当前迷你胶囊期望位置在任务栏水平范围内的归一化比例 (0=最左, 1=最右)。"""
        _, (tb_l, _tb_t, tb_r, _tb_b), tray_left = self._dock.get_geometry()
        mw_px = int(round((MW + 2 * MINI_PAD) * SCALE))
        edge = int(round(6 * max(0.75, SCALE)))
        min_x = tb_l + edge
        max_x = max(min_x + 1, tb_r - mw_px - edge)
        cur_x = self.cfg.get("mini_tb_x")
        if cur_x is None:
            cur_x = (tray_left - mw_px - int(round(12 * SCALE))) if tray_left else (tb_r - mw_px - int(round(240 * SCALE)))
        return clamp((float(cur_x) - min_x) / float(max_x - min_x))

    def _clamp_pos(self, x, y, w, h):
        if self.mini:
            return self._taskbar_slot(w, h, x_override=x)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        pad_px = int(round(self._pad * SCALE))
        cx = max(-pad_px + 4, min(int(x), max(4, sw - w + pad_px - 4)))
        cy = max(-pad_px + 4, min(int(y), max(4, sh - h + pad_px - 4)))
        return cx, cy

    def _place_window(self):
        w, h = self._win_px()
        if self.mini:
            x, y = self._taskbar_slot(w, h)
        else:
            pos = self.cfg.get("pos")
            if not pos:
                pos = [
                    self.winfo_screenwidth() - w - 20,
                    self.winfo_screenheight() - h - 84,
                ]
            x, y = self._clamp_pos(pos[0], pos[1], w, h)
        self._win_xy = [x, y]
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self._last_px = (w, h)
        if self.mini and self._hwnd:
            tb_hwnd, _, _ = self._dock.get_geometry()
            self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)
        self._capture_bg(x, y)

    def _remember_pos(self):
        if self.mini:
            self.cfg["mini_tb_x"] = int(self._win_xy[0])
        else:
            self.cfg["pos"] = [int(self._win_xy[0]), int(self._win_xy[1])]

    # ---------- 渲染管线
    def _fg_sig(self):
        return (
            self.mini,
            self.show_settings,
            self.theme,
            self.hover,
            self.drag_mode,
            round(self.anim_vol, 3),
            round(self.vol, 3),
            self.muted,
            round(self.smooth_peak, 1),
            self.hub.alive(),
            self.hub.enabled,
            self.hub.busy,
            self.hub.status_text(),
            self.hub.conn_mode,
            self.hub.health_text(),
            self.endpoint_name,
            int(self.cfg.get("buffer", 600)),
            bool(self.cfg.get("audio_dup", False)),
            bool(self.cfg.get("sync_tablet_vol", True)),
            bool(self.cfg.get("mini_tb_avoid", True)),
            self.cfg.get("mini_tb_x"),
            self.cfg.get("tablet_net", ""),
        )

    def render(self, force=False, dst=None):
        if self.hidden:
            return
        fg_sig = self._fg_sig()
        sig = (fg_sig, round(self.glass_clear, 3), round(self.glass_blur, 3), self._bg_gen)
        if not force and sig == self._sig:
            return
        self._sig = sig

        w, h = self._win_px()
        img = self._compose(fg_sig)
        if self._last_px != (w, h):
            self._last_px = (w, h)
            self.geometry("%dx%d" % (w, h))
            self.canvas.config(width=w, height=h)

        if self._layered is not None and self._hwnd:
            ok = self._layered.push(self._hwnd, img, dst=dst)
            if ok:
                return
            # 异常时降级到色键渲染
            log("UpdateLayeredWindow 返回失败，回退色键渲染", "WARN")
            self._layered = None
            self._pad = 0
            try:
                self.attributes("-transparentcolor", MAGIC)
            except Exception:
                pass
            img = self._compose(fg_sig)

        # 色键降级路径
        bg = Image.new("RGB", img.size, tuple(int(MAGIC[i:i + 2], 16) for i in (1, 3, 5)))
        bg.paste(img, (0, 0), img.split()[3])
        self._photo = ImageTk.PhotoImage(bg)
        if self._img_id is None:
            self.canvas.config(width=img.size[0], height=img.size[1])
            self._img_id = self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        else:
            self.canvas.itemconfig(self._img_id, image=self._photo)

    def _compose(self, fg_sig=None):
        w, h = self._size()
        radius = h / 2.0 if self.mini else 22
        if fg_sig is None:
            fg_sig = self._fg_sig()

        if self._fg_cache is not None and self._fg_cache[0] == fg_sig:
            fg_layer, hits, lenses = self._fg_cache[1], self._fg_cache[2], self._fg_cache[3]
            self.hits = hits
        else:
            cv = Cv(w, h, radius, self.theme, pad=self._pad, build_shell=False)
            self.hits = []
            if self.mini:
                self._draw_mini(cv)
            else:
                self._draw_full(cv)
            fg_layer = cv.build_fg_layer()
            lenses = list(cv.lenses)
            self._fg_cache = (fg_sig, fg_layer, list(self.hits), lenses)

        out = _build_shell(
            w, h, radius, self._pad, self.theme, SCALE,
            bg_img=self._bg_img, bg_gen=self._bg_gen,
            glass_clear=self.glass_clear, glass_blur=self.glass_blur,
        )
        px = int(round(self._pad * SCALE))
        if lenses:
            out = _apply_glass_lenses(
                out, lenses, px, SCALE, self.theme,
                bg_img=self._bg_img, bg_gen=self._bg_gen,
            )
        out.alpha_composite(fg_layer, (px, px))
        return out

    # ---- 矢量组件
    def _icon_btn(self, cv, pal, box, glyph, hovered=False, enabled=False, danger=False, radius=9.5):
        x0, y0, x1, y1 = box
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        # 全程纯净无色透明玻璃光圈（不加蓝圈），仅中间图案变蓝表示启用/连接
        cv.glass_pill(box, radius, style="neutral", hover=hovered, raised=True)
        default_col = (20, 26, 38, 255) if self.theme == "light" else (240, 246, 255, 255)
        if danger:
            col = pal["red"]
        elif enabled or hovered:
            col = pal["accent"]
        else:
            col = default_col

        if glyph == "minus":
            cv.line((cx - 4.4, cy, cx + 4.4, cy), col, 1.5)
        elif glyph == "close":
            cv.line((cx - 3.7, cy - 3.7, cx + 3.7, cy + 3.7), col, 1.5)
            cv.line((cx - 3.7, cy + 3.7, cx + 3.7, cy - 3.7), col, 1.5)
        elif glyph == "expand":
            cv.line((cx - 3.8, cy + 1.5, cx, cy - 2.6), col, 1.5)
            cv.line((cx + 3.8, cy + 1.5, cx, cy - 2.6), col, 1.5)
        elif glyph == "power":
            ar = 4.5
            cv.arc((cx - ar, cy - ar, cx + ar, cy + ar), 302, 238, col, 1.55)
            cv.line((cx, cy - ar - 1.4, cx, cy - 0.8), col, 1.55)
        elif glyph == "sliders":
            # 现代三条微调滑杆图标，比齿轮更极简
            for dy, kx in ((-3.5, 2.0), (0.0, -2.1), (3.5, 1.2)):
                cv.line((cx - 5.0, cy + dy, cx + 5.0, cy + dy), col, 1.3)
                cv.circle((cx + kx, cy + dy), 1.55, fill=col)
        elif glyph == "theme":
            if self.theme == "light":
                cv.crescent((cx, cy), 4.9, col)
            else:
                cv.circle((cx, cy), 2.8, fill=col)
                for i in range(8):
                    a = math.radians(i * 45.0)
                    cv.line(
                        (cx + math.cos(a) * 4.2, cy + math.sin(a) * 4.2),
                        (cx + math.cos(a) * 5.7, cy + math.sin(a) * 5.7),
                        col,
                        1.25,
                    )

    def _device_badge(self, cv, pal, x, y, on):
        """左上 36×36 透明折射液态玻璃设备徽章：纯透明光圈，未连接黑色图案、已连接变蓝色。"""
        cv.glass_pill((x, y, x + 36, y + 36), 11.5, style="neutral", raised=True)
        cx, cy = x + 18, y + 18
        default_col = (20, 26, 38, 255) if self.theme == "light" else (240, 246, 255, 255)
        col = pal["accent"] if on else default_col
        cv.rr((cx - 9.2, cy - 6.6, cx + 9.2, cy + 6.6), 2.3, outline=col, w=1.45)
        # 屏幕内嵌微声波
        lv = self.smooth_peak if (on and not self.muted) else 0.0
        for i, base_h in enumerate((2.2, 4.4, 3.0)):
            h = min(7.6, base_h + lv * (4.2 if i == 1 else 3.0))
            bx = cx + (i - 1) * 3.4
            cv.line((bx, cy - h / 2.0, bx, cy + h / 2.0), col, 1.5)

    def _speaker_icon(self, cv, cx, cy, muted, col):
        cv.polygon(
            [
                (cx - 5.4, cy - 2.3),
                (cx - 2.5, cy - 2.3),
                (cx + 1.3, cy - 5.2),
                (cx + 1.3, cy + 5.2),
                (cx - 2.5, cy + 2.3),
                (cx - 5.4, cy + 2.3),
            ],
            fill=col,
        )
        if muted:
            cv.line((cx + 3.2, cy - 2.9, cx + 7.2, cy + 2.9), col, 1.7)
            cv.line((cx + 3.2, cy + 2.9, cx + 7.2, cy - 2.9), col, 1.7)
        else:
            cv.arc((cx - 0.8, cy - 3.6, cx + 5.0, cy + 3.6), -50, 50, col, 1.4)
            if self.vol > 0.25:
                cv.arc((cx - 0.5, cy - 5.8, cx + 7.6, cy + 5.8), -50, 50, col, 1.4)

    def _headphone_icon(self, cv, cx, cy, col):
        cv.arc((cx - 4.5, cy - 4.2, cx + 4.5, cy + 4.2), 180, 360, col, 1.3)
        cv.rr((cx - 5.2, cy - 0.2, cx - 3.0, cy + 3.8), 1.0, fill=col)
        cv.rr((cx + 3.0, cy - 0.2, cx + 5.2, cy + 3.8), 1.0, fill=col)

    def _tactile_fader(self, cv, pal, box, radius, on, compact=False):
        """iOS 27 风格全圆角透明折射凹槽 + 实时折射液态玻璃胶囊音量条 + 放大水晶液滴珠。"""
        x0, y0, x1, y1 = box
        h = y1 - y0
        cy = (y0 + y1) / 2.0
        w = x1 - x0
        pill_r = h / 2.0
        v = self.anim_vol
        active = self.drag_mode == "slider" or self.hover == ("slider", None)
        is_blue = on and not self.muted

        # 透明凹陷折射玻璃槽（无灰底）
        cv.glass_pill(box, pill_r, style="sunken", raised=False)

        # 实时音频峰值羽化呼吸层（同样两端圆润）
        if is_blue and self.smooth_peak > 0.015:
            pk = clamp(self.smooth_peak * 1.45)
            cv.capsule_fill(
                box, pill_r, pk, pal["accent_peak"], pal["accent_peak"],
                solid_col=pal["accent_peak"], fade_tail=20 if compact else 28,
                inset=2.0 if compact else 2.5,
            )

        # 实时背景折射液态玻璃胶囊（启用=通透蓝液态玻璃，静音/未连=清透折射水玻璃）
        inset = 2.0 if compact else 2.5
        cv.glass_capsule(box, pill_r, v, inset=inset, active_blue=is_blue)

        # 右端 3D 球面折射放大透明水晶液滴珠
        inner_h = h - 2 * inset
        inner_w = w - 2 * inset
        fill_w = max(inner_h, inner_w * v) if v > 0.04 else inner_w * v
        cap_cx = x0 + inset + min(inner_w - inner_h / 2.0, max(inner_h / 2.0, fill_w - inner_h / 2.0))
        if v <= 0.02:
            cap_cx = x0 + inset + inner_h / 2.0
        bead_r = (5.0 if active else 4.2) if compact else (7.0 if active else 6.0)
        cv.glass_knob((cap_cx, cy), bead_r, active=active, blue=is_blue)

    # ---- 展开态
    def _draw_full(self, cv):
        pal = THEMES[self.theme]
        self.spx = (FADER_X0, FADER_X1)
        on = self.hub.alive() and self.hub.enabled

        # —— 顶栏：一体式设备头 (y=16..52)
        self._device_badge(cv, pal, 18, 16, on)

        cv.text((64, 26), "OPPO 平板", 13.5, pal["text"], True, "lm")
        if self.hub.conn_mode and on:
            mc = self.hub.conn_mode
            mw = cv.tw(mc, 8.2, True) + 13
            tx = 64 + cv.tw("OPPO 平板", 13.5, True) + 7
            cv.glass_pill((tx, 18.0, tx + mw, 34.0), 8.0, style="neutral", raised=True)
            cv.text((tx + mw / 2.0, 26.2), mc, 8.2, pal["accent"], True, "mm")

        st = self.hub.status_text()
        buf_ms = int(self.cfg.get("buffer", 600))
        if st == "运行中":
            dot_c, sub_c = pal["green"], pal["green_text"]
            sub_txt = "运行中 · %dms" % buf_ms
            glow = True
        elif st == "网络抖动":
            dot_c, sub_c = pal["amber"], pal["amber_text"]
            sub_txt = "网络抖动 · %dms" % buf_ms
            glow = True
        elif self.hub.busy:
            dot_c, sub_c = pal["amber"], pal["amber_text"]
            sub_txt = "正在连接…"
            glow = False
        elif not self.hub.enabled:
            dot_c, sub_c = pal["text_dim"], pal["text_sub"]
            sub_txt = "已关闭"
            glow = False
        else:
            dot_c, sub_c = pal["red"], pal["red"]
            sub_txt = st
            glow = False

        if glow:
            cv.glow((67, 43.5), 5.5, dot_c, 0.28)
        cv.circle((67, 43.5), 2.6, fill=dot_c)
        cv.text((74, 43.8), sub_txt, 9.5, sub_c, False, "lm")

        # 右上悬浮透明折射液态玻璃功能键（默认白图案，连接/启用变蓝）
        self._icon_btn(cv, pal, (195, 20, 221, 46), "power",
                       hovered=self.hover == ("power", None), enabled=on, radius=9.5)
        self._icon_btn(cv, pal, (225, 20, 251, 46), "sliders",
                       hovered=self.hover == ("gear", None), enabled=self.show_settings, radius=9.5)
        self._icon_btn(cv, pal, (255, 20, 281, 46), "minus",
                       hovered=self.hover == ("minus", None), enabled=False, radius=9.5)
        close_hov = self.hover == ("close", None)
        self._icon_btn(cv, pal, (285, 20, 311, 46), "close",
                       hovered=close_hov, enabled=False, danger=close_hov, radius=9.5)
        self.hits.append(("power", (193, 18, 223, 48), None))
        self.hits.append(("gear", (223, 18, 253, 48), None))
        self.hits.append(("minus", (253, 18, 283, 48), None))
        self.hits.append(("close", (283, 18, 313, 48), None))

        # —— 主体：透明折射静音方钮 + 不透明液态玻璃音量条 (y=66..104)
        mute_hov = self.hover == ("mute", None)
        spk_active = on and not self.muted
        default_col = (20, 26, 38, 255) if self.theme == "light" else (240, 246, 255, 255)
        cv.glass_pill((18, 66, 56, 104), 12.5, style="neutral", hover=mute_hov, raised=True)
        m_col = pal["accent"] if spk_active else default_col
        self._speaker_icon(cv, 37, 85, self.muted, m_col)
        self.hits.append(("mute", (16, 64, 58, 106), None))

        self._tactile_fader(cv, pal, (FADER_X0, 66, FADER_X1, 104), 19, on)
        self.hits.append(("slider", (FADER_X0 - 4, 62, FADER_X1 + 4, 108), None))

        pct_txt = "静音" if self.muted else "%d%%" % int(round(act_of(self.vol) * 100))
        pct_col = pal["red"] if self.muted else (pal["text"] if on else pal["text_sub"])
        cv.text((310, 85.5), pct_txt, 14.0, pct_col, True, "rm")

        # —— 底部信息条 (y=114..140)
        fy = 126
        self._headphone_icon(cv, 24, fy, pal["text_sub"])
        ep_txt = cv.fit_text(self.endpoint_name, 224, 9.2)
        cv.text((34, fy + 0.5), ep_txt, 9.2, pal["text_sub"], False, "lm")

        # 右下：透明折射圆形浅色/深色外观切换按钮
        self._icon_btn(cv, pal, (285, 113, 311, 139), "theme",
                       hovered=self.hover == ("theme", None), enabled=False, radius=13.0)
        self.hits.append(("theme", (283, 111, 313, 141), None))

        # —— 内联设置抽屉 (y=148..280)
        if self.show_settings:
            self._draw_settings(cv, pal)

    def _mini_glass_slider(self, cv, pal, kind, box, val):
        x0, y0, x1, y1 = box
        h = y1 - y0
        r = h / 2.0
        cy = (y0 + y1) / 2.0
        active = self.drag_mode == kind or self.hover == (kind, None)
        cv.glass_pill(box, r, style="sunken", raised=False)
        if val > 0.02:
            cv.glass_capsule(box, r, val, inset=2.0, active_blue=True)
        ih = h - 4.0
        iw = (x1 - x0) - 4.0
        fw = max(ih, iw * val) if val > 0.04 else iw * val
        cx = x0 + 2.0 + min(iw - ih / 2.0, max(ih / 2.0, fw - ih / 2.0))
        br = 5.4 if active else 4.6
        cv.glass_knob((cx, cy), br, active=active, blue=True)
        self.hits.append((kind, (x0 - 4, y0 - 4, x1 + 4, y1 + 4), None))

    def _draw_settings(self, cv, pal):
        cv.line((18, 148.5, 310, 148.5), pal["divider"], 1)

        # Row 1: 缓冲延迟分段选择器（透明凹槽 + 纯透明折射选中片，选中蓝字 / 默认黑字）
        r1 = 170
        default_txt = (20, 26, 38, 255) if self.theme == "light" else (240, 246, 255, 255)
        cv.text((18, r1 + 0.5), "缓冲延迟", 10, pal["text"], True, "lm")
        seg_box = (110, r1 - 13.0, 310, r1 + 13.0)
        cv.glass_pill(seg_box, 10.5, style="sunken", raised=False)
        cur_buf = int(self.cfg.get("buffer", 600))
        sw = 194.0 / len(BUFFER_PRESETS)
        for idx, ms in enumerate(BUFFER_PRESETS):
            x0 = 113 + idx * sw
            x1 = x0 + sw - 2
            sel = cur_buf == ms
            hov = self.hover == ("buf", ms)
            item_box = (x0, r1 - 10.0, x1, r1 + 10.0)
            if sel:
                cv.glass_pill(item_box, 8.0, style="neutral", hover=hov, raised=True)
                fg = pal["accent"]
            else:
                if hov:
                    cv.glass_pill(item_box, 8.0, style="neutral", hover=True, raised=True)
                fg = pal["accent"] if hov else default_txt
            cv.text(((x0 + x1) / 2.0, r1 + 0.5), "%d" % ms, 9.2, fg, sel, "mm")
            self.hits.append(("buf", item_box, ms))

        # Row 2: 平板同时出声开关（透明凹槽 + 折射水晶球，开启呈蓝色光圈）
        r2 = 204
        cv.text((18, r2 + 0.5), "平板同时出声", 10, pal["text"], True, "lm")
        cv.text((104, r2 + 0.5), "双端播放", 9, pal["text_dim"], False, "lm")
        dup = bool(self.cfg.get("audio_dup", False))
        dup_hov = self.hover == ("dup", None)
        cv.glass_pill((268, r2 - 10.5, 310, r2 + 10.5), 10.5,
                      style="switch_on" if dup else "sunken", raised=False)
        knob_x = 299 if dup else 279
        cv.glass_knob((knob_x, r2), 8.4 if dup_hov else 8.0, active=dup or dup_hov, blue=dup)
        self.hits.append(("dup", (264, r2 - 14, 314, r2 + 14), None))

        # Row 3: 同步平板音量开关（调整平板音量实时改变串流音量与面板滑条）
        r_sync = 238
        cv.text((18, r_sync + 0.5), "同步平板音量", 10, pal["text"], True, "lm")
        cv.text((104, r_sync + 0.5), "跟随平板调节", 9, pal["text_dim"], False, "lm")
        vsync = bool(self.cfg.get("sync_tablet_vol", True))
        vs_hov = self.hover == ("vol_sync", None)
        cv.glass_pill((268, r_sync - 10.5, 310, r_sync + 10.5), 10.5,
                      style="switch_on" if vsync else "sunken", raised=False)
        vs_x = 299 if vsync else 279
        cv.glass_knob((vs_x, r_sync), 8.4 if vs_hov else 8.0, active=vsync or vs_hov, blue=vsync)
        self.hits.append(("vol_sync", (264, r_sync - 14, 314, r_sync + 14), None))

        # Row 4: 玻璃透明度调节
        r3 = 272
        cv.text((18, r3 + 0.5), "透明度", 10, pal["text"], True, "lm")
        self._mini_glass_slider(
            cv, pal, "clear", (SET_SLIDER_X0, r3 - 10, SET_SLIDER_X1, r3 + 10), self.glass_clear
        )
        cv.text((310, r3 + 0.5), "%d%%" % int(round(self.glass_clear * 100)),
                9.5, pal["text_sub"], True, "rm")

        # Row 5: 背景磨砂度调节
        r4 = 304
        cv.text((18, r4 + 0.5), "磨砂度", 10, pal["text"], True, "lm")
        self._mini_glass_slider(
            cv, pal, "blur", (SET_SLIDER_X0, r4 - 10, SET_SLIDER_X1, r4 + 10), self.glass_blur
        )
        cv.text((310, r4 + 0.5), "%d%%" % int(round(self.glass_blur * 100)),
                9.5, pal["text_sub"], True, "rm")

        # Row 6: 任务栏横向位置微调滑条（展开态也可随时精确设定缩小后的停靠位置）
        r5 = 336
        cv.text((18, r5 + 0.5), "任务栏位置", 10, pal["text"], True, "lm")
        tb_ratio = self._tb_pos_ratio()
        self._mini_glass_slider(
            cv, pal, "tb_pos", (SET_SLIDER_X0, r5 - 10, SET_SLIDER_X1, r5 + 10), tb_ratio
        )
        pos_lbl = "左" if tb_ratio < 0.30 else ("右" if tb_ratio > 0.70 else "中")
        cv.text((310, r5 + 0.5), "%s %d%%" % (pos_lbl, int(round(tb_ratio * 100))),
                9.0, pal["text_sub"], True, "rm")

        # Row 7: 自动避让任务栏组件（TaskbarLyrics 隐藏时亦预留位置）
        r6 = 370
        cv.text((18, r6 + 0.5), "任务栏避让", 10, pal["text"], True, "lm")
        cv.text((94, r6 + 0.5), "避让歌词/图标", 9, pal["text_dim"], False, "lm")
        avoid = bool(self.cfg.get("mini_tb_avoid", True))
        av_hov = self.hover == ("tb_avoid", None)
        cv.glass_pill((268, r6 - 10.5, 310, r6 + 10.5), 10.5,
                      style="switch_on" if avoid else "sunken", raised=False)
        av_x = 299 if avoid else 279
        cv.glass_knob((av_x, r6), 8.4 if av_hov else 8.0, active=avoid or av_hov, blue=avoid)
        self.hits.append(("tb_avoid", (264, r6 - 14, 314, r6 + 14), None))

        # Row 8: 连接目标 + 透明底折射“重连 / 重启 / 日志”按钮
        r7 = 406
        addr = self.hub.active_serial or self.cfg.get("tablet_net", "未配置")
        cv.text((18, r7 + 0.5), cv.fit_text(addr, 126, 9.0), 9.0,
                pal["text_sub"], False, "lm")

        for kind, label, x0, x1 in (
            ("retry", "重连", 154, 202),
            ("restart", "重启", 208, 256),
            ("log", "日志", 262, 310),
        ):
            hov = self.hover == (kind, None)
            box = (x0, r7 - 12.0, x1, r7 + 12.0)
            cv.glass_pill(box, 9.5, style="neutral", hover=hov, raised=True)
            txt_col = pal["accent"] if hov else default_txt
            cv.text(((x0 + x1) / 2.0, r7 + 0.5), label, 9.2, txt_col, True, "mm")
            self.hits.append((kind, box, None))

    # ---- 任务栏迷你胶囊态（紧凑贴合 Win11 任务栏高度，左侧带拖动手柄，右键也可随时拖动）
    def _draw_mini(self, cv):
        pal = THEMES[self.theme]
        self.spx = (MINI_FADER_X0, MINI_FADER_X1)
        on = self.hub.alive() and self.hub.enabled
        mh = self._mini_height()
        cy = mh / 2.0
        btn = min(24.0, mh - 10.0)
        b_half = btn / 2.0

        # 左侧微弱 6 点拖动手柄（悬停变亮，方便直接拖动调整任务栏位置）
        grip_hov = self.hover == ("grip", None)
        grip_col = pal["accent"] if grip_hov else (
            (92, 106, 128, 165) if self.theme == "light" else (188, 204, 226, 165)
        )
        for gx in (10.5, 14.0):
            for gy in (cy - 4.2, cy, cy + 4.2):
                cv.circle((gx, gy), 1.05, fill=grip_col)
        self.hits.append(("grip", (2, 2, 17, mh - 2), None))

        mute_hov = self.hover == ("mute", None)
        spk_active = on and not self.muted
        default_col = (20, 26, 38, 255) if self.theme == "light" else (240, 246, 255, 255)
        mx0, mx1 = 18.0, 18.0 + btn
        cv.glass_pill((mx0, cy - b_half, mx1, cy + b_half), b_half, style="neutral", hover=mute_hov, raised=True)
        m_col = pal["accent"] if spk_active else default_col
        self._speaker_icon(cv, (mx0 + mx1) / 2.0, cy, self.muted, m_col)
        self.hits.append(("mute", (17, 3, mx1 + 3, mh - 3), None))

        # 紧凑全圆角不透明液态玻璃音量滑块
        fh = min(20.0, mh - 12.0)
        f_half = fh / 2.0
        self._tactile_fader(cv, pal, (MINI_FADER_X0, cy - f_half, MINI_FADER_X1, cy + f_half),
                            f_half, on, compact=True)
        self.hits.append(("slider", (MINI_FADER_X0 - 3, 3, MINI_FADER_X1 + 3, mh - 3), None))

        pct_txt = "静音" if self.muted else "%d%%" % int(round(act_of(self.vol) * 100))
        pct_col = pal["red"] if self.muted else (pal["text"] if on else pal["text_sub"])
        cv.text((186, cy + 0.5), pct_txt, 10.0, pct_col, True, "rm")

        exp_hov = self.hover == ("expand", None)
        cls_hov = self.hover == ("close", None)
        ex0, ex1 = 191.0, 191.0 + btn
        cx0, cx1 = ex1 + 4.0, ex1 + 4.0 + btn
        self._icon_btn(cv, pal, (ex0, cy - b_half, ex1, cy + b_half), "expand",
                       hovered=exp_hov, enabled=False, radius=b_half)
        self._icon_btn(cv, pal, (cx0, cy - b_half, cx1, cy + b_half), "close",
                       hovered=cls_hov, enabled=False, danger=cls_hov, radius=b_half)
        self.hits.append(("expand", (ex0 - 2, 3, ex1 + 2, mh - 3), None))
        self.hits.append(("close", (cx0 - 2, 3, cx1 + 2, mh - 3), None))

    # ---------- 交互事件
    def _loc(self, e):
        return e.x / SCALE - self._pad, e.y / SCALE - self._pad

    def _hit(self, x, y):
        for kind, box, key in reversed(self.hits):
            if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                return kind, key
        return None, None

    def _poke_active(self, sec=0.8):
        """交互或动态画面变化时短时切回 30 FPS 满帧，静止后自动降频省电。"""
        self._active_until = max(self._active_until, time.monotonic() + sec)
        if not self.hidden and not self._fs_hidden:
            if self._frame_job is not None:
                try:
                    self.after_cancel(self._frame_job)
                except Exception:
                    pass
                self._frame_job = None
            self._frame_job = self.after(FRAME_MS, self._frame_tick)

    def _press_drag(self, e):
        """右键按住任意处直接拖动窗口/任务栏胶囊位置。"""
        self._poke_active(1.0)
        self.drag_mode = "win"
        self._drag_win = (e.x_root - self._win_xy[0], e.y_root - self._win_xy[1])

    def _press(self, e):
        self._poke_active(1.0)
        x, y = self._loc(e)
        kind, key = self._hit(x, y)
        if kind == "slider":
            self.drag_mode = "slider"
            self._set_slider(x)
        elif kind in ("clear", "blur"):
            self.drag_mode = kind
            self._set_glass_param(kind, x)
        elif kind == "tb_pos":
            self.drag_mode = "tb_pos"
            self._set_tb_pos_slider(x)
        elif kind == "tb_avoid":
            self._toggle_tb_avoid()
        elif kind == "mute":
            self.toggle_mute()
        elif kind == "theme":
            self.toggle_theme()
        elif kind == "power":
            if self.hub.enabled and not self.hub.alive():
                self.hub.retry()
            else:
                self.hub.toggle()
            self.render(force=True)
        elif kind == "gear":
            self._toggle_settings()
        elif kind in ("minus", "expand"):
            self._toggle_mini()
        elif kind == "close":
            if self.tray is not None:
                self.hide_panel()
            else:
                self._quit()
        elif kind == "buf":
            self._set_buffer(key)
        elif kind == "dup":
            self._toggle_dup()
        elif kind == "vol_sync":
            self._toggle_vol_sync()
        elif kind == "retry":
            self.hub.retry()
            self.render(force=True)
        elif kind == "restart":
            self.restart_app()
        elif kind == "log":
            self.open_log()
        else:
            # 含左侧 "grip" 拖动手柄及任意空白区
            self.drag_mode = "win"
            self._drag_win = (e.x_root - self._win_xy[0], e.y_root - self._win_xy[1])

    def _flush_drag(self):
        self._drag_job = None
        if self._pending_drag is None or self.drag_mode != "win":
            return
        nx, ny = self._pending_drag
        self._pending_drag = None
        self._win_xy = [nx, ny]
        self._last_drag_ts = time.perf_counter()
        if self._layered is not None and self._hwnd:
            self._capture_bg(nx, ny)
            self.render(force=True, dst=(nx, ny))
        else:
            self.geometry("+%d+%d" % (nx, ny))

    def _motion(self, e):
        x, _y = self._loc(e)
        if self.drag_mode == "slider":
            self._set_slider(x)
        elif self.drag_mode in ("clear", "blur"):
            self._set_glass_param(self.drag_mode, x)
        elif self.drag_mode == "tb_pos":
            self._set_tb_pos_slider(x)
        elif self.drag_mode == "win" and self._drag_win:
            dx, dy = self._drag_win
            nx, ny = e.x_root - dx, e.y_root - dy
            if self.mini:
                w, h = self._win_px()
                nx, ny = self._taskbar_slot(w, h, x_override=nx)
            self._pending_drag = (nx, ny)
            now = time.perf_counter()
            if now - self._last_drag_ts >= 0.016:
                if self._drag_job is not None:
                    try:
                        self.after_cancel(self._drag_job)
                    except Exception:
                        pass
                    self._drag_job = None
                self._flush_drag()
            elif self._drag_job is None:
                self._drag_job = self.after(16, self._flush_drag)

    def _release(self, _e):
        if self._drag_job is not None:
            try:
                self.after_cancel(self._drag_job)
            except Exception:
                pass
            self._drag_job = None
        if self.drag_mode == "win":
            if self._pending_drag is not None:
                self._win_xy = [self._pending_drag[0], self._pending_drag[1]]
                self._pending_drag = None
            w, h = self._win_px()
            cx, cy = self._clamp_pos(self._win_xy[0], self._win_xy[1], w, h)
            self._win_xy = [cx, cy]
            self.geometry("+%d+%d" % (cx, cy))
            self._capture_bg(cx, cy)
            self._remember_pos()
            self._save()
        elif self.drag_mode in ("slider", "clear", "blur", "tb_pos"):
            self._save()
        self.drag_mode = None
        self._drag_win = None
        self.render(force=True)

    def _hover(self, e):
        kind, key = self._hit(*self._loc(e))
        h = (kind, key) if kind is not None else None
        if h != self.hover:
            self.hover = h
            cur = "sb_h_double_arrow" if kind == "grip" else ("hand2" if h is not None else "")
            self.canvas.config(cursor=cur)
            self._poke_active(0.6)
            self.render()

    def _leave(self, _e):
        if self.hover is not None:
            self.hover = None
            self.canvas.config(cursor="")
            self.render()

    def _wheel(self, e):
        kind, _ = self._hit(*self._loc(e))
        if kind != "slider":
            return
        self._poke_active(0.8)
        self._nudge_vol(0.02 if e.delta > 0 else -0.02)

    def _ack_tablet_vol(self):
        self._pending_tablet_vol = None
        tv = self.hub.get_tablet_vol()
        if tv is not None:
            self._last_tablet_vol_seq = tv[3]

    def _on_tablet_vol_event(self):
        try:
            self.after(0, self._apply_tablet_vol)
        except Exception:
            pass

    def _apply_tablet_vol(self):
        if not bool(self.cfg.get("sync_tablet_vol", True)) or self.drag_mode == "slider":
            return
        tv = self.hub.get_tablet_vol()
        if tv is None:
            return
        cur, vmin, vmax, seq = tv
        if seq == self._last_tablet_vol_seq:
            return
        self._last_tablet_vol_seq = seq
        ratio = clamp((cur - vmin) / float(max(1, vmax - vmin)))
        is_muted = (cur <= vmin)
        self.vol = pos_of(ratio)
        self.muted = is_muted
        if self.sess is not None and write_volume(self.sess, ratio):
            write_mute(self.sess, is_muted)
            self._pending_tablet_vol = None
        else:
            self._pending_tablet_vol = (ratio, is_muted)
        self._poke_active(0.8)
        self._schedule_save()
        self.render(force=True)

    def _nudge_vol(self, delta):
        self._ack_tablet_vol()
        self.vol = clamp(self.vol + delta)
        if self.muted and delta > 0:
            self.muted = False
            write_mute(self.sess, False)
        write_volume(self.sess, act_of(self.vol))
        self._schedule_save()
        self.render(force=True)

    def _set_slider(self, x):
        self._ack_tablet_vol()
        x0, x1 = self.spx
        self.vol = clamp((x - x0) / float(x1 - x0))
        self.anim_vol = self.vol
        if self.muted:
            self.muted = False
            write_mute(self.sess, False)
        write_volume(self.sess, act_of(self.vol))
        self.render(force=True)

    def _set_glass_param(self, kind, x):
        v = round(clamp((x - SET_SLIDER_X0) / float(SET_SLIDER_X1 - SET_SLIDER_X0)), 2)
        if kind == "clear":
            self.glass_clear = v
        else:
            self.glass_blur = v
        self.render(force=True)

    def _set_tb_pos_slider(self, x):
        ratio = clamp((x - SET_SLIDER_X0) / float(SET_SLIDER_X1 - SET_SLIDER_X0))
        _, (tb_l, _tb_t, tb_r, _tb_b), _ = self._dock.get_geometry()
        mw_px = int(round((MW + 2 * MINI_PAD) * SCALE))
        edge = int(round(6 * max(0.75, SCALE)))
        min_x = tb_l + edge
        max_x = max(min_x, tb_r - mw_px - edge)
        self.cfg["mini_tb_x"] = int(round(min_x + ratio * (max_x - min_x)))
        self.render(force=True)

    def _toggle_tb_avoid(self):
        self.cfg["mini_tb_avoid"] = not bool(self.cfg.get("mini_tb_avoid", True))
        save_cfg(self.cfg)
        self._dock._obs_cache = None
        if self.mini:
            w, h = self._win_px()
            nx, ny = self._taskbar_slot(w, h, force_scan=True)
            self._win_xy = [nx, ny]
            self.geometry("+%d+%d" % (nx, ny))
            self._capture_bg(nx, ny)
        self.render(force=True)

    def _nudge_mini_x(self, delta_px):
        """迷你态下用键盘左右方向键微调任务栏水平位置（自动避让障碍物）。"""
        if not self.mini or self.hidden:
            return
        w, h = self._win_px()
        raw_x = int(self._win_xy[0]) + int(delta_px)
        nx, ny = self._taskbar_slot(w, h, x_override=raw_x, force_scan=True)
        # 若恰好撞到障碍物导致原地不动，自动跨越障碍继续前进
        if nx == self._win_xy[0] and bool(self.cfg.get("mini_tb_avoid", True)):
            obs = self._dock.collect_obstacles(self._hwnd)
            for ox0, ox1 in obs:
                if delta_px > 0 and ox0 <= raw_x + w and ox1 > raw_x:
                    nx, ny = self._taskbar_slot(w, h, x_override=ox1 + 4)
                    break
                if delta_px < 0 and ox1 >= raw_x and ox0 < raw_x + w:
                    nx, ny = self._taskbar_slot(w, h, x_override=ox0 - w - 4)
                    break
        self._win_xy = [nx, ny]
        self.cfg["mini_tb_x"] = int(nx)
        self.geometry("+%d+%d" % (nx, ny))
        self._capture_bg(nx, ny)
        self._schedule_save()
        self.render(force=True)

    def toggle_mute(self):
        self._ack_tablet_vol()
        self.muted = not self.muted
        write_mute(self.sess, self.muted)
        self._save()
        self.render(force=True)

    def toggle_theme(self):
        self.theme = "dark" if self.theme == "light" else "light"
        self.cfg["theme"] = self.theme
        save_cfg(self.cfg)
        self._sig = None
        self.render(force=True)

    def _set_buffer(self, ms):
        if int(self.cfg.get("buffer", 600)) == ms:
            return
        self.cfg["buffer"] = int(ms)
        save_cfg(self.cfg)
        self.hub.restart()
        self.render(force=True)

    def _toggle_dup(self):
        self.cfg["audio_dup"] = not bool(self.cfg.get("audio_dup", False))
        save_cfg(self.cfg)
        self.hub.restart()
        self.render(force=True)

    def _toggle_vol_sync(self):
        enabled = not bool(self.cfg.get("sync_tablet_vol", True))
        self.cfg["sync_tablet_vol"] = enabled
        save_cfg(self.cfg)
        self.hub.set_vol_sync(enabled)
        if not enabled:
            self._pending_tablet_vol = None
        self.render(force=True)

    def open_log(self):
        try:
            if not os.path.exists(LOG_PATH):
                log("初始化日志文件")
            os.startfile(LOG_PATH)
        except Exception as e:
            log("打开日志失败: %r" % (e,), "WARN")

    def _toggle_settings(self):
        self.show_settings = not self.show_settings
        self._sig = None
        w, h = self._win_px()
        x, y = self._clamp_pos(self._win_xy[0], self._win_xy[1], w, h)
        self._win_xy = [x, y]
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self._last_px = (w, h)
        self.canvas.config(width=w, height=h)
        self._capture_bg(x, y)
        self.render(force=True)

    def _toggle_mini(self):
        self._remember_pos()
        self.mini = not self.mini
        self._pad = (MINI_PAD if self.mini else PAD) if self._layered is not None else 0
        self._fg_cache = None
        self._bg_img = None
        self._bg_thumb = None
        self._sig = None
        w, h = self._win_px()
        if self.mini:
            x, y = self._taskbar_slot(w, h)
        else:
            pos = self.cfg.get("pos")
            if pos:
                x, y = self._clamp_pos(pos[0], pos[1], w, h)
            else:
                x, y = self._clamp_pos(
                    self.winfo_screenwidth() - w - 20,
                    self.winfo_screenheight() - h - 84,
                    w, h,
                )
        self._win_xy = [x, y]
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self._last_px = (w, h)
        self.canvas.config(width=w, height=h)
        if self.mini and self._hwnd:
            tb_hwnd, _, _ = self._dock.get_geometry()
            self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)
        self._capture_bg(x, y)
        self.render(force=True)
        self._save()

    def _schedule_save(self):
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = self.after(450, self._save)

    # ---------- 自适应帧率渲染循环（交互/动态背景 30 FPS，静态/任务栏自动降频，托盘隐藏完全停帧）
    def _start_frames(self):
        if self._frame_job is None and not self.hidden and not self._fs_hidden:
            self._frame_job = self.after(FRAME_MS, self._frame_tick)

    def _stop_frames(self):
        if self._frame_job is not None:
            try:
                self.after_cancel(self._frame_job)
            except Exception:
                pass
            self._frame_job = None

    def _frame_tick(self):
        self._frame_job = None
        if self.hidden or self._fs_hidden:
            return
        now = time.monotonic()
        self._frame_count += 1
        interactive = (
            self.drag_mode is not None
            or self.hover is not None
            or abs(self.vol - self.anim_vol) > 0.002
            or now < self._active_until
        )

        # 任务栏迷你胶囊：每 ~350ms 维护置于任务栏之上，并在全屏视频/游戏时自动避让
        if self.mini and self._hwnd and now - self._last_z_ts >= 0.35:
            self._last_z_ts = now
            tb_hwnd, _, _ = self._dock.get_geometry()
            if self._dock.is_fullscreen_covering(self._hwnd, tb_hwnd):
                self._fs_hidden = True
                self.withdraw()
                return
            self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)

        # 自适应背景采样：活跃态 30fps，桌面静态 ~6fps，任务栏静止每 2.0s 检查一次
        if self.drag_mode != "win":
            if self.mini and not interactive:
                bg_interval = 2.0
            elif interactive:
                bg_interval = 0.032
            else:
                bg_interval = 0.15
            if now - self._last_bg_ts >= bg_interval:
                self._last_bg_ts = now
                if self._capture_bg():
                    # 背景真的在动（如视频/动画）：自动拉回 30fps 保持丝滑折射
                    if not self.mini:
                        self._active_until = max(self._active_until, now + 1.2)
                        interactive = True

        # 音量弹性插值
        if self.drag_mode != "slider":
            diff = self.vol - self.anim_vol
            if abs(diff) > 0.002:
                self.anim_vol += diff * 0.42
                interactive = True
            else:
                self.anim_vol = self.vol

        # 实时音频峰值呼吸：仅展开态且降频至 ~8fps（避免播放音乐时每秒重绘 30 次烧 CPU）
        if not self.mini and self.hub.alive() and not self.muted:
            if now - self._last_peak_ts >= 0.12:
                self._last_peak_ts = now
                raw = self.audio.read_peak()
                if raw > self.smooth_peak:
                    self.smooth_peak = self.smooth_peak * 0.35 + raw * 0.65
                else:
                    self.smooth_peak = self.smooth_peak * 0.72 + raw * 0.28
                if self.smooth_peak < 0.03:
                    self.smooth_peak = 0.0
        elif self.smooth_peak != 0.0:
            self.smooth_peak = 0.0

        self.render()
        if interactive:
            delay = FRAME_MS
        elif self.mini:
            delay = FRAME_MINI_MS
        else:
            delay = FRAME_IDLE_MS
        self._frame_job = self.after(delay, self._frame_tick)

    def tick(self):
        self.hub.tick()
        tpid = self.hub.proc.pid if self.hub.alive() else 0
        info = self.audio.query(EXE_NAME, target_pid=tpid)
        self.sess = info["session"]
        self.endpoint_name = info["endpoint_name"] or self.endpoint_name
        pid = info["pid"]

        if pid is None:
            self.last_pid = None
        elif pid != self.last_pid:
            self.last_pid = pid
            if self._pending_tablet_vol is not None:
                ratio, is_muted = self._pending_tablet_vol
                self.vol = pos_of(ratio)
                self.muted = is_muted
                self._pending_tablet_vol = None
            write_volume(self.sess, act_of(self.vol))
            write_mute(self.sess, self.muted)
        elif self._pending_tablet_vol is not None:
            ratio, is_muted = self._pending_tablet_vol
            self.vol = pos_of(ratio)
            self.muted = is_muted
            if write_volume(self.sess, ratio):
                write_mute(self.sess, is_muted)
                self._pending_tablet_vol = None
        elif self.drag_mode != "slider":
            try:
                self.vol = clamp(pos_of(self.sess.SimpleAudioVolume.GetMasterVolume()))
                self.muted = info["muted"]
            except Exception:
                pass

        if os.path.exists(FLAG):
            try:
                os.remove(FLAG)
            except Exception:
                pass
            if self.mini:
                self._toggle_mini()
            self.show_panel()

        if self.mini and not self.hidden and self._hwnd:
            tb_hwnd, _, _ = self._dock.get_geometry()
            fs = self._dock.is_fullscreen_covering(self._hwnd, tb_hwnd)
            if self._fs_hidden and not fs:
                self._fs_hidden = False
                self.deiconify()
                self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)
                self._capture_bg()
                self.render(force=True)
                self._start_frames()
            elif not self._fs_hidden and not fs:
                self._dock.keep_above_taskbar(self._hwnd, tb_hwnd)
                # 周期性检测任务栏组件变化（如 TaskbarLyrics 显示/隐藏、新开应用）并自动平滑避让
                if self.drag_mode != "win" and bool(self.cfg.get("mini_tb_avoid", True)):
                    w_p, h_p = self._win_px()
                    nx, ny = self._taskbar_slot(w_p, h_p)
                    if abs(nx - self._win_xy[0]) >= 3 or abs(ny - self._win_xy[1]) >= 2:
                        self._win_xy = [nx, ny]
                        self.geometry("+%d+%d" % (nx, ny))
                        self._capture_bg(nx, ny)
                        self.render(force=True)

        if self.tray is not None:
            pct = int(round(act_of(self.vol) * 100))
            if self.hub.alive() and self.hub.enabled:
                suffix = "静音" if self.muted else "%d%%" % pct
                self.tray.set_title("音频路由 · 平板在播 (%s)" % suffix)
            else:
                self.tray.set_title("音频路由 · %s" % self.hub.status_text())

        self.render()
        self.after(TICK_MS, self.tick)

    # ---------- 收尾与一键重启
    def _save(self):
        self._save_job = None
        self.cfg["vol"] = round(self.vol, 4)
        self.cfg["muted"] = bool(self.muted)
        self.cfg["theme"] = self.theme
        self.cfg["glass_clear"] = round(self.glass_clear, 2)
        self.cfg["glass_blur"] = round(self.glass_blur, 2)
        self.cfg["mini"] = bool(self.mini)
        if self.mini:
            self.cfg["mini_tb_x"] = int(self._win_xy[0])
        save_cfg(self.cfg)

    def _cleanup_gdi(self):
        if self._layered is not None:
            try:
                self._layered._release_dib()
            except Exception:
                pass
        try:
            self._sampler._release_buf()
        except Exception:
            pass

    def restart_app(self):
        """一键干净重启整个音频路由进程（释放互斥锁 -> 停子进程 -> 拉起新实例）。"""
        log("用户触发一键重启")
        self._stop_frames()
        self._save()
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        self.hub.stop_all()
        self._cleanup_gdi()
        release_single_instance()
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable]
            else:
                pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
                exe = pyw if os.path.isfile(pyw) else sys.executable
                cmd = [exe, os.path.abspath(__file__)]
            # DETACHED_PROCESS (0x08) | CREATE_NEW_PROCESS_GROUP (0x0200)
            subprocess.Popen(
                cmd,
                cwd=BASE,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=0x00000208,
            )
        except Exception as e:
            log("一键重启拉起新进程失败: %r" % (e,), "ERROR")
        try:
            self.destroy()
        except Exception:
            pass

    def _quit(self):
        log("用户退出音频路由")
        self._stop_frames()
        self._save()
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        self.hub.stop_all()
        self._cleanup_gdi()
        release_single_instance()
        try:
            self.destroy()
        except Exception:
            pass


# ------------------------------------------------------------------ 单实例
_MUTEX = None


def single_instance():
    global _MUTEX
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        _MUTEX = k32.CreateMutexW(None, False, "Local\\AudioHub_OneInstance")
        if ctypes.get_last_error() == 183:
            with open(FLAG, "w", encoding="utf-8") as f:
                f.write("show")
            return False
    except Exception:
        pass
    return True


def release_single_instance():
    global _MUTEX
    if _MUTEX:
        try:
            ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(_MUTEX)
        except Exception:
            pass
        _MUTEX = None


# ------------------------------------------------------------------ 系统电源与关机钩子
WM_QUERYENDSESSION = 0x0011
WM_POWERBROADCAST = 0x0218
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012

_WNDPROC = ctypes.WINFUNCTYPE(
    wintypes.LPARAM, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


_wndproc_ref = None


def install_system_hook(on_shutdown, on_resume=None):
    """监听关机事件与休眠唤醒广播。"""
    global _wndproc_ref
    user32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32

    user32.DefWindowProcW.restype = wintypes.LPARAM
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]

    @_WNDPROC
    def _proc(hwnd, msg, wp, lp):
        if msg == WM_QUERYENDSESSION:
            try:
                on_shutdown()
            except Exception:
                pass
            return 1
        if msg == WM_POWERBROADCAST and wp in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC):
            if on_resume is not None:
                try:
                    on_resume()
                except Exception:
                    pass
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    _wndproc_ref = _proc

    def run():
        try:
            wc = _WNDCLASSW()
            wc.lpfnWndProc = _proc
            wc.hInstance = k32.GetModuleHandleW(None)
            wc.lpszClassName = "AudioHubSystemHook"
            user32.RegisterClassW(ctypes.byref(wc))
            hwnd = user32.CreateWindowExW(
                0, wc.lpszClassName, "AudioHubSystemHook", 0,
                0, 0, 0, 0, None, None, wc.hInstance, None
            )
            if not hwnd:
                return
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass

    threading.Thread(target=run, name="system-hook", daemon=True).start()


def dpi_setup():
    global SCALE
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        SCALE = max(1.0, min(3.0, ctypes.windll.user32.GetDpiForSystem() / 96.0))
    except Exception:
        SCALE = 1.0


def detach_console():
    if not _IS_PYTHONW:
        return
    try:
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass


def main():
    detach_console()
    dpi_setup()
    if not single_instance():
        return 0
    log("音频路由启动 (SCALE=%.2f)" % SCALE)
    cfg = load_cfg()
    hub = Hub(cfg)
    app = Panel(cfg, hub)
    install_system_hook(hub.quick_stop, hub.on_system_resume)
    try:
        app.mainloop()
    except Exception:
        err = traceback.format_exc()
        log("主循环未捕获异常:\n%s" % err, "ERROR")
        hub.stop_all()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
