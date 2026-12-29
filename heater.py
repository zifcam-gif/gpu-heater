# -*- coding: utf-8 -*-
"""
取暖器 Pro —— 机箱侧开暖腿小工具（强风力 + CPU/GPU 协同 + 零显存压力）

特性：
  * 强风直吹：通过 NVML 直接控制显卡全部风扇通道（最高 100% 满速），
    既大幅提升出风风力，又让 GPU 核心与 GDDR6X 显存运行在更低更安全的温度
  * CPU 协同供暖：利用多核低优先级（IDLE）算力增加 ~120W 机箱热源，
    同时自然拉高 CPU 散热器与机箱风扇转速，零显存占用、不影响日常操作
  * 零显存压力：GPU 仅运行纯寄存器 FMA/ALU 计算，不读写大块显存，显存增量 ≈ 0 MB
  * 额外提供「纯风暖(仅CPU)」模式：0% GPU 负载、0 MB 显存，同时显卡风扇 100% 强吹
  * 关闭或停止时自动恢复显卡默认功耗上限与自动风扇策略
"""

import atexit
import ctypes
import hashlib
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    """以管理员权限重启当前程序，解锁 NVML 风扇满速与功耗调节"""
    try:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in sys.argv[1:])
        else:
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in sys.argv)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return rc > 32
    except Exception:
        return False


# ---------------------------------------------------------------------------
# NVML（NVIDIA 驱动自带：监控 + 功耗上限 + 多通道风扇强控）
# ---------------------------------------------------------------------------

class NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong),
                ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class NVML:
    def __init__(self):
        self.dll = ctypes.WinDLL("nvml.dll")
        d = self.dll
        c = ctypes
        init = getattr(d, "nvmlInit_v2", None) or d.nvmlInit
        init.restype = c.c_int
        if init() != 0:
            raise RuntimeError("NVML 初始化失败")
        self._ok = True
        self._fan_overridden = False

        u, i, vp, s, cp = (c.c_uint, c.c_int, c.c_void_p, c.c_char_p,
                           c.POINTER(c.c_void_p))

        d.nvmlShutdown.argtypes = []
        d.nvmlShutdown.restype = i
        d.nvmlDeviceGetCount_v2.argtypes = [c.POINTER(u)]
        d.nvmlDeviceGetCount_v2.restype = i
        d.nvmlDeviceGetHandleByIndex_v2.argtypes = [u, cp]
        d.nvmlDeviceGetHandleByIndex_v2.restype = i
        d.nvmlDeviceGetName.argtypes = [vp, s, u]
        d.nvmlDeviceGetName.restype = i
        d.nvmlDeviceGetTemperature.argtypes = [vp, i, c.POINTER(u)]
        d.nvmlDeviceGetTemperature.restype = i
        d.nvmlDeviceGetPowerUsage.argtypes = [vp, c.POINTER(u)]
        d.nvmlDeviceGetPowerUsage.restype = i
        d.nvmlDeviceGetMemoryInfo.argtypes = [vp, c.POINTER(NvmlMemory)]
        d.nvmlDeviceGetMemoryInfo.restype = i
        d.nvmlDeviceGetFanSpeed.argtypes = [vp, c.POINTER(u)]
        d.nvmlDeviceGetFanSpeed.restype = i
        if hasattr(d, "nvmlDeviceGetFanSpeedRPM"):
            d.nvmlDeviceGetFanSpeedRPM.argtypes = [vp, c.POINTER(u)]
            d.nvmlDeviceGetFanSpeedRPM.restype = i
        if hasattr(d, "nvmlDeviceGetNumFans"):
            d.nvmlDeviceGetNumFans.argtypes = [vp, c.POINTER(u)]
            d.nvmlDeviceGetNumFans.restype = i
        if hasattr(d, "nvmlDeviceGetFanSpeed_v2"):
            d.nvmlDeviceGetFanSpeed_v2.argtypes = [vp, u, c.POINTER(u)]
            d.nvmlDeviceGetFanSpeed_v2.restype = i
        if hasattr(d, "nvmlDeviceSetFanSpeed_v2"):
            d.nvmlDeviceSetFanSpeed_v2.argtypes = [vp, u, u]
            d.nvmlDeviceSetFanSpeed_v2.restype = i
        if hasattr(d, "nvmlDeviceSetDefaultFanSpeed_v2"):
            d.nvmlDeviceSetDefaultFanSpeed_v2.argtypes = [vp, u]
            d.nvmlDeviceSetDefaultFanSpeed_v2.restype = i
        d.nvmlDeviceGetUtilizationRates.argtypes = [vp, c.POINTER(NvmlUtil)]
        d.nvmlDeviceGetUtilizationRates.restype = i
        d.nvmlDeviceGetPowerManagementLimit.argtypes = [vp, c.POINTER(u)]
        d.nvmlDeviceGetPowerManagementLimit.restype = i
        d.nvmlDeviceSetPowerManagementLimit.argtypes = [vp, u]
        d.nvmlDeviceSetPowerManagementLimit.restype = i
        if hasattr(d, "nvmlDeviceGetPowerManagementLimitConstraints"):
            d.nvmlDeviceGetPowerManagementLimitConstraints.argtypes = [
                vp, c.POINTER(u), c.POINTER(u)
            ]
            d.nvmlDeviceGetPowerManagementLimitConstraints.restype = i

        count = u()
        if d.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
            raise RuntimeError("未找到 NVIDIA 显卡")
        self.handle = vp()
        if d.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.handle)) != 0:
            raise RuntimeError("无法获取显卡句柄")
        buf = ctypes.create_string_buffer(128)
        self.name = (buf.value.decode("utf-8", "replace")
                     if d.nvmlDeviceGetName(self.handle, buf, 128) == 0
                     else "NVIDIA GPU")
        self.orig_limit = self.get_power_limit_w()
        self.min_limit, self.max_limit = self.get_power_constraints_w()
        self.num_fans = self._detect_num_fans()

    def _detect_num_fans(self):
        fn = getattr(self.dll, "nvmlDeviceGetNumFans", None)
        if fn:
            v = ctypes.c_uint()
            if fn(self.handle, ctypes.byref(v)) == 0 and v.value > 0:
                return int(v.value)
        return 1

    def close(self):
        if self._ok:
            try:
                self.restore_fan_auto()
                if self.orig_limit:
                    self.set_power_limit_w(self.orig_limit)
                self.dll.nvmlShutdown()
            except Exception:
                pass
            self._ok = False

    def _uint(self, fn, *args):
        v = ctypes.c_uint()
        try:
            return v.value if fn(*args, ctypes.byref(v)) == 0 else None
        except Exception:
            return None

    def temp(self):
        return self._uint(self.dll.nvmlDeviceGetTemperature, self.handle, 0)

    def power_w(self):
        v = self._uint(self.dll.nvmlDeviceGetPowerUsage, self.handle)
        return v / 1000.0 if v is not None else None

    def mem_mb(self):
        m = NvmlMemory()
        try:
            return (self.dll.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(m)) == 0
                    and (m.used / 1048576.0, m.total / 1048576.0) or None)
        except Exception:
            return None

    def fan(self):
        fn = getattr(self.dll, "nvmlDeviceGetFanSpeed_v2", None)
        if fn and self.num_fans > 0:
            vals = []
            for idx in range(self.num_fans):
                v = self._uint(fn, self.handle, idx)
                if v is not None:
                    vals.append(v)
            if vals:
                return int(round(sum(vals) / len(vals)))
        return self._uint(self.dll.nvmlDeviceGetFanSpeed, self.handle)

    def fan_rpm(self):
        fn = getattr(self.dll, "nvmlDeviceGetFanSpeedRPM", None)
        return self._uint(fn, self.handle) if fn else None

    def set_fan_speed(self, pct):
        """将所有显卡风扇通道设定为指定百分比（需要管理员权限）"""
        fn = getattr(self.dll, "nvmlDeviceSetFanSpeed_v2", None)
        if not fn:
            return False
        pct = max(30, min(100, int(pct)))
        ok_any = False
        for idx in range(self.num_fans):
            try:
                if fn(self.handle, idx, pct) == 0:
                    ok_any = True
            except Exception:
                pass
        if ok_any:
            self._fan_overridden = True
        return ok_any

    def restore_fan_auto(self):
        """恢复显卡默认自动风扇曲线"""
        fn = getattr(self.dll, "nvmlDeviceSetDefaultFanSpeed_v2", None)
        if not fn:
            return False
        ok_any = False
        for idx in range(self.num_fans):
            try:
                if fn(self.handle, idx) == 0:
                    ok_any = True
            except Exception:
                pass
        self._fan_overridden = False
        return ok_any

    def util(self):
        u = NvmlUtil()
        try:
            return (self.dll.nvmlDeviceGetUtilizationRates(self.handle, ctypes.byref(u)) == 0
                    and u.gpu or None)
        except Exception:
            return None

    def get_power_limit_w(self):
        v = self._uint(self.dll.nvmlDeviceGetPowerManagementLimit, self.handle)
        return v / 1000.0 if v is not None else None

    def get_power_constraints_w(self):
        fn = getattr(self.dll, "nvmlDeviceGetPowerManagementLimitConstraints", None)
        if not fn:
            return 100.0, 350.0
        mn, mx = ctypes.c_uint(), ctypes.c_uint()
        try:
            if fn(self.handle, ctypes.byref(mn), ctypes.byref(mx)) == 0:
                return mn.value / 1000.0, mx.value / 1000.0
        except Exception:
            pass
        return 100.0, 350.0

    def set_power_limit_w(self, watts):
        try:
            w = max(self.min_limit, min(self.max_limit, float(watts)))
            return self.dll.nvmlDeviceSetPowerManagementLimit(
                self.handle, int(round(w * 1000))) == 0
        except Exception:
            return False


# ---------------------------------------------------------------------------
# OpenCL 纯寄存器算力内核（零显存带宽压力，仅占 4 字节缓冲区）
# ---------------------------------------------------------------------------

KERNEL_SRC = r"""
__kernel void heater_reg(__global float *out, const uint iters) {
    float a0 = 1.000001f + (float)(get_global_id(0) & 255) * 1e-6f;
    float a1 = 1.000002f, a2 = 1.000003f, a3 = 1.000004f;
    float a4 = 1.000005f, a5 = 1.000006f, a6 = 1.000007f, a7 = 1.000008f;
    uint  k0 = (uint)get_global_id(0) * 1664525u + 1013904223u;
    uint  k1 = k0 ^ 0x9E3779B9u;
    const float b = 0.9999991f, c = 1.0e-6f;
    for (uint i = 0; i < iters; ++i) {
        a0 = fma(a0, b, c); a1 = fma(a1, b, c);
        a2 = fma(a2, b, c); a3 = fma(a3, b, c);
        a4 = fma(a4, b, c); a5 = fma(a5, b, c);
        a6 = fma(a6, b, c); a7 = fma(a7, b, c);
        k0 = k0 * 1664525u + 1013904223u;
        k1 = (k1 ^ (k0 >> 7)) * 2246822519u;
        a0 = fma(a0, b, native_sin(a1) * 1e-6f);
        a4 = fma(a4, b, native_cos(a5) * 1e-6f);
    }
    if (get_global_id(0) == 0) {
        out[0] = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7 + (float)(k1 & 255u) * 1e-6f;
    }
}
"""

CL_DEVICE_TYPE_GPU = 1 << 2
CL_DEVICE_MAX_COMPUTE_UNITS = 0x1002
CL_DEVICE_NAME = 0x102B
CL_MEM_READ_WRITE = 1 << 1


class GpuHeater:
    def __init__(self):
        self.dll = ctypes.WinDLL("OpenCL.dll")
        d, c = self.dll, ctypes
        u, i, vp, sz, pp = (c.c_uint, c.c_int, c.c_void_p, c.c_size_t,
                            c.POINTER(c.c_void_p))

        d.clGetPlatformIDs.argtypes = [u, pp, c.POINTER(u)]
        d.clGetPlatformIDs.restype = i
        d.clGetDeviceIDs.argtypes = [vp, c.c_ulong, u, pp, c.POINTER(u)]
        d.clGetDeviceIDs.restype = i
        d.clGetDeviceInfo.argtypes = [vp, u, sz, c.c_void_p, c.POINTER(sz)]
        d.clGetDeviceInfo.restype = i
        d.clCreateContext.argtypes = [pp, u, pp, vp, vp, c.POINTER(i)]
        d.clCreateContext.restype = vp
        d.clCreateCommandQueue.argtypes = [vp, vp, c.c_ulong, c.POINTER(i)]
        d.clCreateCommandQueue.restype = vp
        d.clCreateProgramWithSource.argtypes = [vp, u, c.POINTER(c.c_char_p),
                                                c.POINTER(sz), c.POINTER(i)]
        d.clCreateProgramWithSource.restype = vp
        d.clBuildProgram.argtypes = [vp, u, pp, c.c_char_p, vp, vp]
        d.clBuildProgram.restype = i
        d.clCreateKernel.argtypes = [vp, c.c_char_p, c.POINTER(i)]
        d.clCreateKernel.restype = vp
        d.clCreateBuffer.argtypes = [vp, c.c_ulong, sz, vp, c.POINTER(i)]
        d.clCreateBuffer.restype = vp
        d.clSetKernelArg.argtypes = [vp, u, sz, c.c_void_p]
        d.clSetKernelArg.restype = i
        d.clEnqueueNDRangeKernel.argtypes = [vp, vp, u, c.POINTER(sz),
                                             c.POINTER(sz), c.POINTER(sz),
                                             u, vp, vp]
        d.clEnqueueNDRangeKernel.restype = i
        d.clFinish.argtypes = [vp]
        d.clFinish.restype = i
        for fn in ("clReleaseMemObject", "clReleaseKernel", "clReleaseProgram",
                   "clReleaseCommandQueue", "clReleaseContext"):
            getattr(d, fn).argtypes = [vp]
            getattr(d, fn).restype = i

        n = u()
        if d.clGetPlatformIDs(0, None, ctypes.byref(n)) != 0 or n.value == 0:
            raise RuntimeError("系统未安装 OpenCL 平台")
        plats = (vp * n.value)()
        d.clGetPlatformIDs(n.value, plats, None)
        self.dev = None
        for p in plats:
            dn = u()
            if d.clGetDeviceIDs(p, CL_DEVICE_TYPE_GPU, 0, None, ctypes.byref(dn)) != 0:
                continue
            if dn.value == 0:
                continue
            devs = (vp * dn.value)()
            if d.clGetDeviceIDs(p, CL_DEVICE_TYPE_GPU, dn.value, devs, None) != 0:
                continue
            for dev in devs:
                nb = sz()
                if d.clGetDeviceInfo(dev, CL_DEVICE_NAME, 0, None, ctypes.byref(nb)) == 0:
                    namebuf = ctypes.create_string_buffer(nb.value)
                    d.clGetDeviceInfo(dev, CL_DEVICE_NAME, nb.value, namebuf, None)
                    if "NVIDIA" in namebuf.value.decode("utf-8", "replace").upper():
                        self.dev = vp(dev)
                        break
            if self.dev:
                break
        if self.dev is None:
            raise RuntimeError("未找到支持 OpenCL 的 NVIDIA GPU")

        units = u()
        d.clGetDeviceInfo(self.dev, CL_DEVICE_MAX_COMPUTE_UNITS,
                          ctypes.sizeof(u), ctypes.byref(units), None)
        self.units = units.value or 32

        err = i()
        self.ctx = vp(d.clCreateContext(None, 1, ctypes.byref(self.dev), None, None,
                                        ctypes.byref(err)))
        if not self.ctx.value or err.value != 0:
            raise RuntimeError("OpenCL 上下文创建失败")
        self.queue = vp(d.clCreateCommandQueue(self.ctx, self.dev, 0, ctypes.byref(err)))
        if not self.queue.value or err.value != 0:
            raise RuntimeError("OpenCL 命令队列创建失败")

        src = KERNEL_SRC.encode("utf-8")
        src_ptr = ctypes.c_char_p(src)
        self.prog = vp(d.clCreateProgramWithSource(self.ctx, 1, ctypes.byref(src_ptr),
                                                   None, ctypes.byref(err)))
        if not self.prog.value:
            raise RuntimeError("OpenCL 程序创建失败")
        if d.clBuildProgram(self.prog, 1, ctypes.byref(self.dev), None, None, None) != 0:
            raise RuntimeError("发热内核编译失败")
        self.kernel = vp(d.clCreateKernel(self.prog, b"heater_reg", ctypes.byref(err)))
        if not self.kernel.value:
            raise RuntimeError("OpenCL 内核创建失败")
        # 仅分配 4 字节输出，彻底不占显存、不压显存带宽
        self.buf = vp(d.clCreateBuffer(self.ctx, CL_MEM_READ_WRITE,
                                       ctypes.sizeof(ctypes.c_float), None, ctypes.byref(err)))
        if not self.buf.value:
            raise RuntimeError("OpenCL 缓冲区创建失败")

        # 单次内核切片控制在 ~8ms（避免抢占 Windows 桌面渲染 DWM 导致卡顿）
        iters = ctypes.c_uint(6_500)
        d.clSetKernelArg(self.kernel, 0, ctypes.sizeof(vp), ctypes.byref(self.buf))
        d.clSetKernelArg(self.kernel, 1, ctypes.sizeof(iters), ctypes.byref(iters))
        self.local = sz(256)
        self.global_size = sz(min(self.units * 32, 3072) * 256)

    def burn_once(self):
        """执行一轮短切片纯寄存器发热计算（约 8ms，保证桌面流畅不卡顿）"""
        err = self.dll.clEnqueueNDRangeKernel(
            self.queue, self.kernel, 1, None,
            ctypes.byref(self.global_size), ctypes.byref(self.local),
            0, None, None)
        if err != 0:
            raise RuntimeError("OpenCL 执行失败 (code %d)" % err)
        if self.dll.clFinish(self.queue) != 0:
            raise RuntimeError("OpenCL 同步失败")

    def close(self):
        d = self.dll
        for fn, obj in (("clReleaseMemObject", self.buf),
                        ("clReleaseKernel", self.kernel),
                        ("clReleaseProgram", self.prog),
                        ("clReleaseCommandQueue", self.queue),
                        ("clReleaseContext", self.ctx)):
            try:
                if obj:
                    getattr(d, fn)(obj)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# CPU 低优先级协同发热（释放 GIL 的 C 层哈希计算，触发 CPU+机箱风扇提速）
# ---------------------------------------------------------------------------

class FILETIME(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    @property
    def val(self):
        return (self.hi << 32) | self.lo


class CpuMonitor:
    def __init__(self):
        self._k32 = ctypes.windll.kernel32
        self._prev = self._read()

    def _read(self):
        i, k, u = FILETIME(), FILETIME(), FILETIME()
        self._k32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
        return i.val, k.val, u.val

    def usage_pct(self):
        cur = self._read()
        di = cur[0] - self._prev[0]
        dk = cur[1] - self._prev[1]
        du = cur[2] - self._prev[2]
        self._prev = cur
        tot = dk + du
        if tot <= 0:
            return 0.0
        return max(0.0, min(100.0, (tot - di) / tot * 100.0))


class CpuHeater:
    """使用 IDLE 优先级线程运行 C 层 PBKDF2-SHA256，不卡系统、零显存占用"""

    def __init__(self):
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._threads = []
        self._ratio = 0.0
        self.total_cores = os.cpu_count() or 8

    def set_paused(self, paused):
        """前台有别的程序时暂停 CPU 协同发热，切回即恢复"""
        if paused:
            self._pause.set()
        else:
            self._pause.clear()

    def start(self, ratio):
        self.stop()
        ratio = max(0.0, min(1.0, float(ratio)))
        if ratio <= 0.0:
            return
        self._ratio = ratio
        self._stop.clear()
        # 最多只用 4 个 IDLE 线程：避免 20 线程占满 L3/调度器导致系统卡顿
        usable = max(1, min(4, self.total_cores - 4))
        n = max(1, min(usable, int(round(usable * ratio))))
        for idx in range(n):
            t = threading.Thread(target=self._run_one, args=(idx,), daemon=True)
            t.start()
            self._threads.append(t)

    def _run_one(self, idx):
        try:
            k32 = ctypes.windll.kernel32
            # THREAD_PRIORITY_IDLE = -15，保证日常软件与游戏绝对优先
            k32.SetThreadPriority(k32.GetCurrentThread(), -15)
        except Exception:
            pass
        payload = (f"warm-case-thread-{idx}" * 64).encode("ascii")
        salt = b"ryzen-heater"
        while not self._stop.is_set():
            if self._pause.is_set():
                self._pause.wait(0.2)
                continue
            hashlib.pbkdf2_hmac("sha256", payload, salt, 4000)

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()
        self._ratio = 0.0


# ---------------------------------------------------------------------------
# 档位与风力定义
# ---------------------------------------------------------------------------

LEVELS = [
    {
        "name": "纯风暖",
        "cpu_ratio": 1.00,
        "gpu_on": False,
        "watts": 0,
        "duty": 0.0,
        "default_fan": 100,
        "desc": "仅 CPU 轻载发热 (2~4 线程) + 显卡强吹 · 0% GPU / 0 显存占用",
    },
    {
        "name": "温和",
        "cpu_ratio": 0.50,
        "gpu_on": True,
        "watts": 180,
        "duty": 0.35,
        "default_fan": 85,
        "desc": "CPU 2 线程 + GPU 轻载 · 柔和暖风，最流畅",
    },
    {
        "name": "舒适",
        "cpu_ratio": 0.75,
        "gpu_on": True,
        "watts": 260,
        "duty": 0.65,
        "default_fan": 90,
        "desc": "CPU 3 线程 + GPU ~300W · 暖风充足且流畅（推荐）",
    },
    {
        "name": "强劲暖腿",
        "cpu_ratio": 1.00,
        "gpu_on": True,
        "watts": 340,
        "duty": 1.00,
        "default_fan": 35,
        "desc": "CPU 4 线程 + GPU 满功率 350W · 稳 61°C+，放宽风扇曲线可冲 80°C",
    },
]

FAN_PRESETS = [
    ("自动", 0),
    ("35% 冲温", 35),
    ("80%", 80),
    ("90%", 90),
    ("100% 满速", 100),
]

MAX_FAN_RPM = 2600       # 3080 Ti 三风扇满速约 2500~2800 RPM
MAX_FAN_SPEED_MS = 9.0   # 对应出风口风速约 9.0 m/s


def estimate_warm_air(gpu_temp, total_power_w, fan_pct, ambient):
    """按热平衡模型估算侧开出风口温度与风速"""
    if fan_pct is None or fan_pct <= 0:
        return ambient, 0.0, 0
    p = total_power_w if total_power_w is not None else 0.0
    rise = 4.5 * p / max(fan_pct, 12)
    cap = (gpu_temp if gpu_temp is not None else ambient + 18.0) + 4.0
    out_t = max(ambient, min(ambient + rise, max(cap, ambient + 22.0)))
    speed = MAX_FAN_SPEED_MS * fan_pct / 100.0
    return out_t, speed, int(round(MAX_FAN_RPM * fan_pct / 100.0))


# ---------------------------------------------------------------------------
# 后台供暖线程
# ---------------------------------------------------------------------------

class HeaterWorker(threading.Thread):
    def __init__(self, nvml, level_idx, max_temp, fan_target, on_state,
                 yield_getter=None, hwnd_getter=None):
        super().__init__(daemon=True)
        self.nvml = nvml
        self.level_idx = level_idx
        self.max_temp = max_temp
        self.fan_target = fan_target  # 0=自动, 30..100=强制百分比
        self.on_state = on_state
        self.yield_getter = yield_getter or (lambda: True)
        self.hwnd_getter = hwnd_getter or (lambda: 0)
        self._user32 = ctypes.windll.user32
        self._user32.GetForegroundWindow.restype = ctypes.c_size_t
        self._user32.GetAncestor.argtypes = [ctypes.c_size_t, ctypes.c_uint]
        self._user32.GetAncestor.restype = ctypes.c_size_t
        self._user32.GetClassNameW.argtypes = [ctypes.c_size_t, ctypes.c_wchar_p, ctypes.c_int]
        self.stop_ev = threading.Event()
        self.started = time.time()
        self._cpu = CpuHeater()
        self._fan_lock = threading.Lock()
        self.fan_ok = False
        self.limit_ok = False
        self._holding = False
        self._was_yielding = False

    def _should_yield(self):
        """前台是别的程序窗口（非桌面、非本软件）时自动降载让路"""
        if not self.yield_getter():
            return False
        try:
            fg = self._user32.GetForegroundWindow()
            if not fg:
                return False
            fg = self._user32.GetAncestor(fg, 2) or fg  # GA_ROOT
            me = self.hwnd_getter()
            me = self._user32.GetAncestor(me, 2) or me
            if fg == me:
                return False
            cls = ctypes.create_unicode_buffer(64)
            self._user32.GetClassNameW(fg, cls, 64)
            if cls.value in ("Progman", "WorkerW"):
                return False
            return True
        except Exception:
            return False

    def update_fan_target(self, pct):
        with self._fan_lock:
            self.fan_target = pct
        self._apply_fan(pct)

    def update_max_temp(self, max_temp):
        self.max_temp = max_temp

    def _apply_fan(self, pct):
        if pct and pct > 0:
            self.fan_ok = self.nvml.set_fan_speed(pct)
        else:
            self.nvml.restore_fan_auto()
            self.fan_ok = True

    def run(self):
        heater = None
        try:
            lv = LEVELS[self.level_idx]
            # 1. 应用强风风扇设定
            self._apply_fan(self.fan_target)
            # 2. 启动 CPU 协同发热（自动带动 CPU 散热器 + 机箱风扇提速）
            if lv["cpu_ratio"] > 0:
                self._cpu.start(lv["cpu_ratio"])

            # 3. 如果仅 CPU 纯风暖模式，不初始化 OpenCL，彻底零 GPU/显存占用
            if not lv["gpu_on"]:
                last_fan_enforce = time.time()
                while not self.stop_ev.is_set():
                    yielding = self._should_yield()
                    if yielding != self._was_yielding:
                        self._cpu.set_paused(yielding)
                        self._was_yielding = yielding
                    self.on_state("让路中" if yielding else "纯风暖中",
                                  limit_ok=True, fan_ok=self.fan_ok)
                    if time.time() - last_fan_enforce > 3.0 and self.fan_target > 0:
                        self._apply_fan(self.fan_target)
                        last_fan_enforce = time.time()
                    self.stop_ev.wait(0.35)
                return

            # 4. GPU 纯寄存器发热（零显存压力）
            heater = GpuHeater()
            self.limit_ok = self.nvml.set_power_limit_w(lv["watts"])
            last_fan_enforce = time.time()

            while not self.stop_ev.is_set():
                # 定期刷新风扇设定，防止驱动或温控重置
                if time.time() - last_fan_enforce > 3.0 and self.fan_target > 0:
                    self._apply_fan(self.fan_target)
                    last_fan_enforce = time.time()

                yielding = self._should_yield()
                if yielding != self._was_yielding:
                    self._cpu.set_paused(yielding)
                    self._was_yielding = yielding
                normal_state = "让路中" if yielding else "强风供暖"

                t = self.nvml.temp()
                if t is not None and t >= self.max_temp:
                    # 超温保护：暂停 GPU 计算，保持风扇散热
                    self.on_state("温控保护", limit_ok=self.limit_ok, fan_ok=self.fan_ok)
                    self.stop_ev.wait(0.4)
                    continue

                # 强劲档 80°C 目标恒温：到 80°C 暂停算力，降到 77°C 以下自动恢复
                if self.level_idx == 3 and self.max_temp >= 80:
                    if t is not None and t >= 80:
                        self._holding = True
                        self.on_state("80°C 恒温", limit_ok=self.limit_ok, fan_ok=self.fan_ok)
                        self.stop_ev.wait(0.35)
                        continue
                    if self._holding and t is not None and t >= 77:
                        # 77~80°C 滞回区维持暂停，避免频繁启停
                        self.on_state("80°C 恒温", limit_ok=self.limit_ok, fan_ok=self.fan_ok)
                        self.stop_ev.wait(0.35)
                        continue
                    self._holding = False

                self.on_state(normal_state, limit_ok=self.limit_ok, fan_ok=self.fan_ok)
                t0 = time.perf_counter()
                heater.burn_once()
                busy = time.perf_counter() - t0
                # 前台在跑别的程序时降到 ~40% 占空比：既让出 GPU/CPU 保流畅，又保留明显暖风
                # 平时按档位占空比，温和/舒适档留 4ms 给 DWM 保流畅，强劲档满功率冲温
                duty = 0.40 if yielding else lv["duty"]
                min_idle = 0.006 if yielding else 0.004
                idle = max(min_idle, busy * (1.0 - duty) / duty) if duty < 0.95 else 0.0
                if idle > 0:
                    self.stop_ev.wait(idle)
        except Exception as e:
            self.on_state("错误", error=str(e))
        finally:
            self._cpu.stop()
            if heater:
                heater.close()
            try:
                self.nvml.restore_fan_auto()
            except Exception:
                pass
            try:
                if self.nvml.orig_limit:
                    self.nvml.set_power_limit_w(self.nvml.orig_limit)
            except Exception:
                pass

    def stop(self):
        self.stop_ev.set()
        self._cpu.stop()
        self.join(timeout=3.5)


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

BG = "#F5F6FA"
CARD = "#FFFFFF"
INK = "#1E2430"
MUTED = "#7B8497"
ACCENT = "#F08C45"
ACCENT_DARK = "#DC722C"
BLUE = "#2E78D2"
GREEN = "#2E9E6B"
RED = "#E25B5B"
LINE = "#E6E9F0"


class HeaterApp:
    def __init__(self, root, nvml):
        self.root = root
        self.nvml = nvml
        self.cpu_mon = CpuMonitor()
        self.admin = is_admin()
        self.worker = None
        self.level_idx = 3        # 默认「强劲暖腿」，打开即冲 60+°C
        self.fan_target = 35      # 对应强劲档的 35% 冲温风力
        self.max_temp = 85        # 安全上限 85°C；强劲档目标 80°C 恒温
        self.ambient = 18
        self.state = "待机"
        self.limit_ok = self.admin
        self.fan_ok = self.admin
        self.error = None

        root.title("取暖器 Pro · 强风暖腿版")
        root.geometry("520x900")
        root.resizable(False, False)
        root.configure(bg=BG)
        try:
            root.iconbitmap(default="")
        except Exception:
            pass

        self._build()
        root.update_idletasks()
        req_h = min(root.winfo_reqheight(), root.winfo_screenheight() - 60)
        root.geometry(f"520x{req_h}")

        self.start_mem = self.nvml.mem_mb()
        self._poll()
        self.toggle()  # 打开即开始供暖，无需再点按钮

    def _card(self, parent, **kw):
        return tk.Frame(parent, bg=CARD, highlightthickness=1,
                        highlightbackground=LINE, **kw)

    def _build(self):
        r = self.root

        # 顶栏
        hdr = tk.Frame(r, bg=BG)
        hdr.pack(fill="x", padx=20, pady=(14, 2))
        left_h = tk.Frame(hdr, bg=BG)
        left_h.pack(side="left")
        tk.Label(left_h, text="取 暖 器 Pro", font=("Microsoft YaHei UI", 19, "bold"),
                 bg=BG, fg=INK).pack(anchor="w")
        tk.Label(left_h, text=f"{self.nvml.name}  ·  {os.cpu_count() or 8} 线程 CPU",
                 font=("Microsoft YaHei UI", 8), bg=BG, fg=MUTED).pack(anchor="w")

        tk.Button(hdr, text="打开风扇曲线设置",
                  font=("Microsoft YaHei UI", 8, "bold"),
                  bg="#FFF3E8", fg=ACCENT_DARK, relief="flat",
                  cursor="hand2", padx=8, pady=4,
                  command=self._open_fan_curve).pack(side="right", pady=4)

        # 暖风与温度双联卡片
        top_card = self._card(r)
        top_card.pack(fill="x", padx=18, pady=(10, 8), ipady=10)

        t_hdr = tk.Frame(top_card, bg=CARD)
        t_hdr.pack(fill="x", padx=16)
        tk.Label(t_hdr, text="暖风输出 & GPU 安全温度",
                 font=("Microsoft YaHei UI", 10, "bold"),
                 bg=CARD, fg=INK).pack(side="left")
        self.state_lbl = tk.Label(t_hdr, text="待机",
                                  font=("Microsoft YaHei UI", 9, "bold"),
                                  bg="#EEF0F5", fg=MUTED, padx=10, pady=2)
        self.state_lbl.pack(side="right")

        cols = tk.Frame(top_card, bg=CARD)
        cols.pack(fill="x", padx=16, pady=(8, 4))

        def metric(parent, title, unit, color):
            f = tk.Frame(parent, bg=CARD)
            f.pack(side="left", expand=True, fill="x")
            tk.Label(f, text=title, font=("Microsoft YaHei UI", 9),
                     bg=CARD, fg=MUTED).pack(anchor="w")
            row = tk.Frame(f, bg=CARD)
            row.pack(anchor="w")
            sv = tk.StringVar(value="--")
            tk.Label(row, textvariable=sv, font=("Segoe UI", 28, "bold"),
                     bg=CARD, fg=color).pack(side="left")
            tk.Label(row, text=unit, font=("Segoe UI", 11),
                     bg=CARD, fg=MUTED).pack(side="left", pady=(10, 0), padx=(2, 0))
            return sv

        self.out_temp_var = metric(cols, "估算风温", "°C", ACCENT_DARK)
        tk.Frame(cols, bg=LINE, width=1).pack(side="left", fill="y", padx=8, pady=4)
        self.wind_var = metric(cols, "出风风速", "m/s", BLUE)
        tk.Frame(cols, bg=LINE, width=1).pack(side="left", fill="y", padx=8, pady=4)
        self.temp_var = metric(cols, "GPU 温度", "°C", INK)

        self.bar = tk.Canvas(top_card, height=8, bg=CARD, highlightthickness=0)
        self.bar.pack(fill="x", padx=16, pady=(4, 4))
        self.bar_bg = self.bar.create_rectangle(0, 0, 100, 8, fill="#ECEEF4", width=0)
        self.bar_fg = self.bar.create_rectangle(0, 0, 0, 8, fill=ACCENT, width=0)
        self.bar.bind("<Configure>", lambda e: self._draw_bar())

        foot = tk.Frame(top_card, bg=CARD)
        foot.pack(fill="x", padx=16, pady=(2, 0))
        self.fan_info = tk.StringVar(value="显卡风扇 -- %")
        tk.Label(foot, textvariable=self.fan_info, font=("Microsoft YaHei UI", 9),
                 bg=CARD, fg=MUTED).pack(side="left")
        amb = tk.Frame(foot, bg=CARD)
        amb.pack(side="right")
        tk.Label(amb, text="室温", font=("Microsoft YaHei UI", 9),
                 bg=CARD, fg=MUTED).pack(side="left")
        tk.Button(amb, text="−", font=("Segoe UI", 9, "bold"), width=2,
                  bg="#EEF0F5", fg=INK, relief="flat", cursor="hand2",
                  command=lambda: self._adjust_ambient(-1)).pack(side="left", padx=(4, 0))
        self.ambient_var = tk.StringVar(value=f"{self.ambient}°C")
        tk.Label(amb, textvariable=self.ambient_var, font=("Segoe UI", 9, "bold"),
                 bg=CARD, fg=INK, width=5).pack(side="left")
        tk.Button(amb, text="+", font=("Segoe UI", 9, "bold"), width=2,
                  bg="#EEF0F5", fg=INK, relief="flat", cursor="hand2",
                  command=lambda: self._adjust_ambient(1)).pack(side="left")

        # 供暖模式卡片
        lvl_card = self._card(r)
        lvl_card.pack(fill="x", padx=18, pady=5, ipady=10)
        tk.Label(lvl_card, text="供暖模式（零显存压力 · 不卡系统）",
                 font=("Microsoft YaHei UI", 10, "bold"),
                 bg=CARD, fg=INK).pack(anchor="w", padx=16)
        row = tk.Frame(lvl_card, bg=CARD)
        row.pack(fill="x", padx=12, pady=(8, 2))
        self.lvl_btns = []
        for idx, lv in enumerate(LEVELS):
            b = tk.Button(row, text=lv["name"], font=("Microsoft YaHei UI", 9, "bold"),
                          relief="flat", cursor="hand2", pady=7,
                          command=lambda i=idx: self.set_level(i))
            b.pack(side="left", expand=True, fill="x", padx=3)
            self.lvl_btns.append(b)
        self.lvl_desc = tk.Label(lvl_card, text=LEVELS[self.level_idx]["desc"],
                                 font=("Microsoft YaHei UI", 8), bg=CARD, fg=MUTED)
        self.lvl_desc.pack(anchor="w", padx=16, pady=(5, 0))
        self._style_levels()

        # 风力强吹卡片（核心解决风力不够）
        fan_card = self._card(r)
        fan_card.pack(fill="x", padx=18, pady=5, ipady=10)
        fh = tk.Frame(fan_card, bg=CARD)
        fh.pack(fill="x", padx=16)
        tk.Label(fh, text="显卡风力（35% 冲温 / 满速强风）",
                 font=("Microsoft YaHei UI", 10, "bold"),
                 bg=CARD, fg=INK).pack(side="left")
        self.fan_target_var = tk.StringVar(value="100% 满速")
        tk.Label(fh, textvariable=self.fan_target_var,
                 font=("Segoe UI", 9, "bold"),
                 bg=CARD, fg=BLUE).pack(side="right")

        frow = tk.Frame(fan_card, bg=CARD)
        frow.pack(fill="x", padx=12, pady=(8, 0))
        self.fan_btns = []
        for label, pct in FAN_PRESETS:
            b = tk.Button(frow, text=label, font=("Microsoft YaHei UI", 9, "bold"),
                          relief="flat", cursor="hand2", pady=6,
                          command=lambda p=pct: self.set_fan_target(p))
            b.pack(side="left", expand=True, fill="x", padx=3)
            self.fan_btns.append((b, pct))
        self._style_fans()

        # 安全温控卡片
        t_card = self._card(r)
        t_card.pack(fill="x", padx=18, pady=5, ipady=8)
        th = tk.Frame(t_card, bg=CARD)
        th.pack(fill="x", padx=16)
        tk.Label(th, text="GPU 安全温度上限（强劲档 80°C 恒温，超温自动卸载）",
                 font=("Microsoft YaHei UI", 9, "bold"),
                 bg=CARD, fg=INK).pack(side="left")
        self.limit_var = tk.StringVar(value=f"{self.max_temp} °C")
        tk.Label(th, textvariable=self.limit_var, font=("Segoe UI", 10, "bold"),
                 bg=CARD, fg=ACCENT_DARK).pack(side="right")
        self.temp_scale = tk.Scale(t_card, from_=55, to=90, resolution=1,
                                   orient="horizontal", showvalue=False,
                                   bg=CARD, fg=ACCENT, troughcolor="#ECEEF4",
                                   highlightthickness=0, activebackground=ACCENT,
                                   command=self._on_scale)
        self.temp_scale.set(self.max_temp)
        self.temp_scale.pack(fill="x", padx=10, pady=(2, 0))

        # 前台让路开关
        yield_row = tk.Frame(r, bg=BG)
        yield_row.pack(fill="x", padx=22, pady=(6, 0))
        self.yield_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            yield_row,
            text="前台软件优先（勾选后降功率不卡，但温度会掉到 ~45°C；默认不勾选，温度优先）",
            variable=self.yield_var, font=("Microsoft YaHei UI", 8),
            bg=BG, fg=MUTED, activebackground=BG, selectcolor=CARD,
            relief="flat", cursor="hand2", activeforeground=INK
        ).pack(anchor="w")

        # 主开关
        self.toggle_btn = tk.Button(r, text="开始强风供暖",
                                    font=("Microsoft YaHei UI", 13, "bold"),
                                    bg=ACCENT, fg="white", relief="flat",
                                    activebackground=ACCENT_DARK, activeforeground="white",
                                    cursor="hand2", pady=11, command=self.toggle)
        self.toggle_btn.pack(fill="x", padx=18, pady=(10, 8))

        # 实时状态卡片
        stat_card = self._card(r)
        stat_card.pack(fill="x", padx=18, pady=(0, 8), ipady=8)
        grid = tk.Frame(stat_card, bg=CARD)
        grid.pack(fill="x", padx=16, pady=2)
        self.stats = {}
        items = [
            ("总发热功率(估)", "-- W"), ("GPU 功耗", "-- W"), ("CPU 负载", "-- %"),
            ("风扇转速", "-- %"), ("显存增量", "0 MB"), ("运行时长", "00:00"),
        ]
        for idx, (k, v) in enumerate(items):
            cell = tk.Frame(grid, bg=CARD)
            cell.grid(row=idx // 3, column=idx % 3, sticky="ew", padx=(0, 8), pady=5)
            grid.columnconfigure(idx % 3, weight=1)
            tk.Label(cell, text=k, font=("Microsoft YaHei UI", 8),
                     bg=CARD, fg=MUTED).pack(anchor="w")
            sv = tk.StringVar(value=v)
            tk.Label(cell, textvariable=sv, font=("Segoe UI", 11, "bold"),
                     bg=CARD, fg=INK).pack(anchor="w")
            self.stats[k] = sv

        tk.Label(r, text="纯寄存器计算不压显存 · 满功率供暖 · 停止自动恢复默认风扇与功耗",
                 font=("Microsoft YaHei UI", 8), bg=BG, fg=MUTED).pack(pady=(0, 10))
        r.protocol("WM_DELETE_WINDOW", self.on_close)

    def _open_fan_curve(self):
        """直接拉起 Armoury Crate，并给出把 GPU 推到 80°C 的精确曲线值"""
        import subprocess
        launched = False
        try:
            app_id = "B9ECED6F.ArmouryCrate_6.7.6.0_x64__qmba6cd70vzyy!App"
            os.startfile("shell:AppsFolder\\" + app_id)
            launched = True
        except Exception:
            try:
                subprocess.Popen(["explorer.exe", "shell:AppsFolder\\B9ECED6F.ArmouryCrate_6.7.6.0_x64__qmba6cd70vzyy!App"])
                launched = True
            except Exception:
                pass
        if not launched:
            messagebox.showinfo(
                "打开 Armoury Crate",
                "请从开始菜单打开 Armoury Crate，然后：\n\n"
                "设备 → 显卡 → 风扇曲线 → 切「手动」\n"
                "把 60°C→30%、70°C→35%、80°C→40%，点「应用」。\n\n"
                "之后回到取暖器开「强劲暖腿」，即可冲到 80°C 恒温。"
            )
        else:
            messagebox.showinfo(
                "风扇曲线设置",
                "已打开 Armoury Crate。\n\n"
                "进入：设备 → 显卡 → 风扇曲线 → 切「手动」，\n"
                "把 60°C→30%、70°C→35%、80°C→40%，点「应用」。\n\n"
                "之后回到取暖器开「强劲暖腿」+「自动」风力，\n"
                "软件会自动把 GPU 稳在 80°C。"
            )

    def _draw_bar(self, temp=None):
        w = self.bar.winfo_width()
        if w <= 2:
            return
        self.bar.coords(self.bar_bg, 0, 0, w, 8)
        t = temp if temp is not None else (self.nvml.temp() or 30)
        ratio = max(0.0, min(1.0, (t - 25) / 60.0))
        self.bar.coords(self.bar_fg, 0, 0, int(w * ratio), 8)
        active = self.state in ("强风供暖", "纯风暖中", "让路中")
        color = RED if t >= self.max_temp - 3 else (ACCENT if active else "#B8C0D0")
        self.bar.itemconfig(self.bar_fg, fill=color)

    def _on_scale(self, val):
        self.max_temp = int(float(val))
        self.limit_var.set(f"{self.max_temp} °C")
        if self.worker and self.worker.is_alive():
            self.worker.update_max_temp(self.max_temp)
        self._draw_bar()

    def _adjust_ambient(self, delta):
        self.ambient = max(5, min(35, self.ambient + delta))
        self.ambient_var.set(f"{self.ambient}°C")

    def _style_levels(self):
        for i, b in enumerate(self.lvl_btns):
            on = (i == self.level_idx)
            b.config(bg=ACCENT if on else "#EEF0F5",
                     fg="white" if on else INK)

    def _style_fans(self):
        for b, pct in self.fan_btns:
            on = (pct == self.fan_target)
            b.config(bg=BLUE if on else "#EEF0F5",
                     fg="white" if on else INK)
        self.fan_target_var.set(
            "自动曲线" if self.fan_target == 0
            else ("35% 冲温" if self.fan_target == 35 else f"{self.fan_target}% 强吹")
        )

    def set_level(self, idx):
        was_running = bool(self.worker and self.worker.is_alive())
        self.level_idx = idx
        self.lvl_desc.config(text=LEVELS[idx]["desc"])
        self._style_levels()
        # 切换档位时同步推荐风力
        self.fan_target = LEVELS[idx]["default_fan"]
        self._style_fans()
        if was_running:
            self.worker.stop()
            self.worker = None
            self.toggle()

    def set_fan_target(self, pct):
        self.fan_target = pct
        self._style_fans()
        if self.worker and self.worker.is_alive():
            self.worker.update_fan_target(pct)

    def toggle(self):
        if self.worker and self.worker.is_alive():
            self.worker.stop()
            self.worker = None
            self.state = "待机"
            self._refresh_state()
            return
        self.error = None
        self.state = "启动中"
        self._refresh_state()
        self.worker = HeaterWorker(
            self.nvml, self.level_idx, self.max_temp, self.fan_target, self._on_state,
            yield_getter=lambda: bool(self.yield_var.get()),
            hwnd_getter=lambda: int(self.root.winfo_id()),
        )
        self.worker.start()

    def _on_state(self, state, limit_ok=None, fan_ok=None, error=None):
        self.state = state
        if limit_ok is not None:
            self.limit_ok = limit_ok
        if fan_ok is not None:
            self.fan_ok = fan_ok
        if error:
            self.error = error

    def _refresh_state(self):
        cfg = {
            "待机": ("待机", "#EEF0F5", MUTED, "开始强风供暖", ACCENT),
            "启动中": ("启动中", "#FFF3E8", ACCENT_DARK, "停止供暖", RED),
            "强风供暖": ("强风供暖中", "#E8F7EF", GREEN, "停止供暖", RED),
            "让路中": ("让路中 · 前台优先", "#E8F1FD", BLUE, "停止供暖", RED),
            "80°C 恒温": ("80°C 恒温中", "#FFF0E2", ACCENT_DARK, "停止供暖", RED),
            "纯风暖中": ("纯CPU风暖", "#E8F1FD", BLUE, "停止供暖", RED),
            "温控保护": ("温控降载吹风", "#FFF3E8", ACCENT_DARK, "停止供暖", RED),
            "错误": ("出错", "#FDECEC", RED, "重试供暖", ACCENT),
        }
        st, bg, fg, btn_txt, btn_bg = cfg.get(self.state, cfg["待机"])
        self.state_lbl.config(text=st, bg=bg, fg=fg)
        self.toggle_btn.config(
            text=btn_txt, bg=btn_bg,
            activebackground=ACCENT_DARK if btn_bg == ACCENT else "#C84A4A"
        )

    def _poll(self):
        t = self.nvml.temp()
        if t is not None:
            self.temp_var.set(str(int(round(t))))
            self._draw_bar(t)
        p_gpu = self.nvml.power_w() or 0.0
        mem = self.nvml.mem_mb()
        fan = self.nvml.fan()
        rpm = self.nvml.fan_rpm()
        cpu_pct = self.cpu_mon.usage_pct()

        # 估算 CPU 功耗（5900X 待机约 30W，满载约 135W）
        est_cpu_w = 25.0 + 115.0 * (cpu_pct / 100.0)
        total_w = p_gpu + est_cpu_w

        out_t, speed, est_rpm = estimate_warm_air(t, total_w, fan, self.ambient)
        self.out_temp_var.set(f"{out_t:.0f}")
        self.wind_var.set(f"{speed:.1f}" if fan and fan > 0 else "0.0")
        shown_rpm = rpm or est_rpm
        self.fan_info.set(
            f"显卡风扇({self.nvml.num_fans}通道) {fan if fan is not None else 0}% · "
            f"{str(rpm) if rpm else '~' + str(shown_rpm)} RPM"
        )

        self.stats["总发热功率(估)"].set(f"{total_w:.0f} W")
        self.stats["GPU 功耗"].set(f"{p_gpu:.0f} W")
        self.stats["CPU 负载"].set(f"{cpu_pct:.0f} %")
        self.stats["风扇转速"].set(f"{fan if fan is not None else 0} %")
        if self.start_mem and mem:
            delta = mem[0] - self.start_mem[0]
            self.stats["显存增量"].set(f"{delta:+.0f} MB")
        if self.worker and self.worker.is_alive():
            sec = int(time.time() - self.worker.started)
            self.stats["运行时长"].set(f"{sec // 60:02d}:{sec % 60:02d}")
        else:
            self.stats["运行时长"].set("00:00")

        if (self.worker and self.worker.is_alive()
                and self.fan_target > 0 and not self.fan_ok):
            self.fan_target_var.set("风扇锁定 · 点右上角调曲线")
        else:
            self._style_fans()

        self._refresh_state()
        if self.error:
            err = self.error
            self.error = None
            messagebox.showerror("取暖器", f"启动失败：{err}")
        self.root.after(400, self._poll)

    def on_close(self):
        if self.worker and self.worker.is_alive():
            self.worker.stop()
        self.nvml.close()
        self.root.destroy()


def selftest():
    """无界面自检：验证 NVML、OpenCL 纯寄存器内核、CPU 发热"""
    nvml = NVML()
    print("GPU:", nvml.name, "| 风扇通道:", nvml.num_fans, "| 管理员:", is_admin())
    t0, p0 = nvml.temp(), nvml.power_w()
    m0 = nvml.mem_mb()
    print(f"开始: 温度={t0}°C 功耗={p0:.0f}W 显存={m0[0] if m0 else -1:.0f}MB 风扇={nvml.fan()}%")

    h = GpuHeater()
    print("OpenCL 纯寄存器内核就绪: compute units =", h.units)
    cpu = CpuHeater()
    mon = CpuMonitor()
    cpu.start(1.0)
    end = time.time() + 3.0
    peak_p, peak_t = p0 or 0.0, t0 or 0
    while time.time() < end:
        h.burn_once()
        t, p = nvml.temp(), nvml.power_w()
        if t:
            peak_t = max(peak_t, t)
        if p:
            peak_p = max(peak_p, p)
    cpu_u = mon.usage_pct()
    m1 = nvml.mem_mb()
    cpu.stop()
    h.close()
    delta_m = (m1[0] - m0[0]) if (m1 and m0) else 0
    print(f"峰值: GPU温度={peak_t}°C GPU功耗={peak_p:.0f}W CPU负载={cpu_u:.0f}% 显存增量={delta_m:+.0f}MB")
    nvml.close()


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        try:
            nv = NVML()
        except Exception as e:
            messagebox.showerror("取暖器", f"无法初始化：{e}")
            sys.exit(1)
        atexit.register(nv.close)
        root = tk.Tk()
        app = HeaterApp(root, nv)
        root.mainloop()
