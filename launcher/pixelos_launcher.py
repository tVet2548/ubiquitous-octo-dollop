#!/usr/bin/env python3
"""
PixelOS 17 Portable Desktop Launcher & Performance Control Center
Zero-install portable GUI; tunes itself per host (hardware GPU via -gpu host, or SwiftShader on old iGPUs).
Manages Android Emulator (ARM64 Ranchu), ADB post-boot mods, Scrcpy mirroring,
Drag-and-Drop APK/APKS/XAPK installation, GSF ID extraction, and +10GB sparse expansion.
"""
from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
import webbrowser
import zipfile

import customtkinter as ctk


try:
    import windnd  # type: ignore
    HAS_WINDND = True
except Exception:
    HAS_WINDND = False


# ==============================================================================
# Stall detection after 'audit: type=1403' (SELinux policy loaded, init second_stage not started)
# ==============================================================================
# Why CPU time matters: under TCG a slow-but-working guest burns a full host core
# (>= ~15 CPU-s per 60 s). A deadlocked guest idles in WFI and burns almost nothing
# (observed 0-1.4% of 4 cores = < ~3.5 CPU-s per 60 s). Output silence alone cannot tell them apart.
STALL_MIN_ELAPSED = 120.0  # s since 1403 before any verdict
STALL_MIN_QUIET = 60.0     # s without any kernel/init output
STALL_FORCE_IDLE = 240.0   # s since 1403: idle verdict even if some output keeps trickling
BUSY_HARD_LIMIT = 900.0    # s: a CPU-busy guest may run this long before we give up
CPU_WINDOW_S = 60.0        # CPU is sampled over this window
CPU_BUSY_DELTA = 8.0       # CPU-seconds gained inside the window => guest is really executing

IDLE = "idle"
BUSY_TIMEOUT = "busy_timeout"


def classify_stall(elapsed: float, quiet: float, cpu_delta: float | None) -> str | None:
    """Verdict for a guest that printed 1403 but never reached second_stage.

    elapsed:   seconds since 1403.
    quiet:     seconds since the last kernel/init output line.
    cpu_delta: host CPU-seconds used by qemu over the last CPU_WINDOW_S, or None if unknown.
    Returns None (keep waiting), IDLE (deadlock-like) or BUSY_TIMEOUT (working but hopeless).
    """
    if elapsed < STALL_MIN_ELAPSED:
        return None
    if cpu_delta is not None and cpu_delta >= CPU_BUSY_DELTA:
        return BUSY_TIMEOUT if elapsed >= BUSY_HARD_LIMIT else None
    if quiet >= STALL_MIN_QUIET or elapsed >= STALL_FORCE_IDLE:
        return IDLE
    return None


def process_cpu_seconds(proc: subprocess.Popen | None) -> float | None:
    """Kernel+user CPU seconds of a Popen child (Windows only; None elsewhere or on error)."""
    if sys.platform != "win32" or proc is None:
        return None
    try:
        handle = getattr(proc, "_handle", None)
        if not handle:
            return None
        ft = [wintypes.FILETIME() for _ in range(4)]  # creation, exit, kernel, user
        ok = ctypes.windll.kernel32.GetProcessTimes(
            wintypes.HANDLE(int(handle)), *[ctypes.byref(x) for x in ft]
        )
        if not ok:
            return None

        def secs(f: wintypes.FILETIME) -> float:
            return ((f.dwHighDateTime << 32) | f.dwLowDateTime) / 1e7

        return secs(ft[2]) + secs(ft[3])
    except Exception:
        return None


# ==============================================================================
# Host detection & hardware preset (the folder is portable: it may be copied to another PC)
# ==============================================================================
# Hardware GPU rendering needs a windowed emulator: every recorded headless run logged
# "gpu_mode_requested: swiftshader, no_window: 1" even when a hardware mode was requested.
# Current Emulator modes: "host" (GPU) and "swiftshader" (CPU). The *_indirect names are deprecated (34.2.14 / 36.4.9).
HW_GPU_BACKENDS = ("host",)
GPU_SOFTWARE = "swiftshader"
_LEGACY_GPU_NAMES = {"swiftshader_indirect": GPU_SOFTWARE, "swangle_indirect": GPU_SOFTWARE, "angle_indirect": "host"}
_VIRTUAL_GPU = re.compile(r"microsoft basic|remote|virtual|vmware|hyper-v|parsec|indirect display|citrix", re.I)
_LEGACY_INTEL_GPU = re.compile(r"(?<![a-z])hd graphics\s*(2000|2500|3000|4000)?\s*$", re.I)


def parse_host_probe(text: str) -> dict:
    host: dict = {"cpu": "", "gpus": [], "ram_gb": 0.0, "threads": max(1, os.cpu_count() or 1)}
    for line in text.splitlines():
        key, _, val = line.strip().partition("|")
        val = val.strip()
        if key == "CPU" and val:
            host["cpu"] = val
        elif key == "GPU" and val:
            host["gpus"].append(val)
        elif key == "RAM" and val.isdigit():
            host["ram_gb"] = round(int(val) / 2**30, 1)
    return host


def probe_host() -> dict:
    """CPU/GPU/RAM names via one PowerShell call (wmic is gone on current Windows). Empty on failure."""
    if sys.platform != "win32":
        return parse_host_probe("")
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "'CPU|'+(Get-CimInstance Win32_Processor|Select-Object -First 1).Name;"
        "Get-CimInstance Win32_VideoController|ForEach-Object{'GPU|'+$_.Name};"
        "'RAM|'+(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=CREATE_NO_WINDOW,
        )
        return parse_host_probe(res.stdout)
    except Exception:
        return parse_host_probe("")


def host_signature(host: dict) -> str:
    return f"{host.get('cpu', '')}|{'+'.join(sorted(host.get('gpus', [])))}"


def _gpu_can_accelerate(name: str) -> bool:
    low = name.lower()
    if _VIRTUAL_GPU.search(name):
        return False
    if any(k in low for k in ("amd", "radeon", "nvidia", "geforce", "quadro", "rtx", "gtx")):
        return True
    # Intel UHD/Iris/Xe/HD 5xx+ yes; Ivy Bridge era "HD Graphics 2500/4000" keeps the software path.
    return "intel" in low and not _LEGACY_INTEL_GPU.search(name)


def choose_host_preset(host: dict) -> tuple[dict, str]:
    threads = max(1, int(host.get("threads") or 1))
    gpu_txt = ", ".join(host.get("gpus", [])) or "không rõ GPU"
    if any(_gpu_can_accelerate(g) for g in host.get("gpus", [])):
        preset = {
            "cpu_cores": max(1, min(3 if threads < 8 else 4, threads)),
            # 1 host thread per vCPU; leaves a thread for QEMU I/O + the GPU/UI thread on a 4-thread CPU.
            "tcg_mode": "multi" if threads >= 4 else "single",
            "gpu_backend": "host",
            "show_qemu_window": True,
            # The QEMU window already shows the screen and plays audio; scrcpy would add a 2nd window plus an
            # H.264 software encode inside a TCG guest. virt_compat is the profile that keeps audio enabled.
            "auto_scrcpy": False,
            "qemu_profile": "virt_compat",
        }
        note = f"GPU phần cứng ({gpu_txt}) -> -gpu host + cửa sổ QEMU (tiếng phát trực tiếp từ QEMU, tắt auto-scrcpy), TCG {preset['tcg_mode']}, {preset['cpu_cores']} nhân"
        if 0 < float(host.get("ram_gb") or 0) < 7:
            note += f". CẢNH BÁO: chỉ {host['ram_gb']} GB RAM khả dụng; Emulator v37 cần 4 GB cho guest"
        return preset, note
    preset = {
        "cpu_cores": max(1, min(3, threads)),
        "tcg_mode": "single",
        "gpu_backend": GPU_SOFTWARE,
        "show_qemu_window": False,
        "auto_scrcpy": True,  # headless: scrcpy is the only display
    }
    return preset, f"Không có GPU tăng tốc được ({gpu_txt}) -> SwiftShader CPU, TCG single, {preset['cpu_cores']} nhân"


def apply_host_preset(cfg: dict, host: dict) -> str | None:
    """Apply the preset once per host signature. None = nothing to do (same host, or probe failed)."""
    if not host.get("cpu") and not host.get("gpus"):
        return None
    sig = host_signature(host)
    if cfg.get("host_sig") == sig:
        return None
    preset, note = choose_host_preset(host)
    cfg.update(preset)
    cfg["host_sig"] = sig
    return note


# ==============================================================================
# Portable Path Resolution & Persistent Config
# ==============================================================================
def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = get_base_dir()
CONFIG_PATH = BASE_DIR / "config.json"
EMULATOR_DIR = BASE_DIR / "emulator"
EMULATOR_EXE = EMULATOR_DIR / "emulator.exe"
QEMU_AARCH64_EXE = EMULATOR_DIR / "qemu" / "windows-x86_64" / "qemu-system-aarch64.exe"
QEMU_AARCH64_HEADLESS_EXE = EMULATOR_DIR / "qemu" / "windows-x86_64" / "qemu-system-aarch64-headless.exe"
ADB_EXE = EMULATOR_DIR / "platform-tools" / "adb.exe"
ROM_DATA_DIR = BASE_DIR / "rom_data"
AVD_DIR = BASE_DIR / "avd"
DATA_DIR = BASE_DIR / "data"
SCRCPY_EXE = BASE_DIR / "tools" / "scrcpy" / "scrcpy.exe"
KSU_APK = BASE_DIR / "tools" / "apk" / "KernelSU.apk"
SCREENSHOT_DIR = BASE_DIR / "screenshots"
RECORDING_DIR = BASE_DIR / "recordings"
EXPAND_PENDING_FLAG = ROM_DATA_DIR / ".expand_userdata_pending"

HOST_CPU_MAX = max(1, os.cpu_count() or 4)
DEFAULT_CORES = min(3, HOST_CPU_MAX)
# Cold boot of Android 17 under ARM64-on-x86 TCG takes many minutes; 360s/480s cut off healthy boots.
ADB_WAIT_S = 900
BOOT_COMPLETE_WAIT_S = 1800

RESOLUTION_PRESETS: dict[str, tuple[int, int, int] | None] = {
    "Native / Default": None,
    "720x1600 (HD+ Siêu mượt)": (720, 1600, 320),
    "1080x2400 (FHD+)": (1080, 2400, 420),
    "1280x720 (Ngang / Tablet)": (1280, 720, 240),
    "Custom": (1080, 2400, 420),
}

DEFAULT_CONFIG: dict = {
    "cpu_cores": DEFAULT_CORES,
    "ram_mb": 2560,
    "resolution_preset": "Native / Default",
    "custom_width": 1080,
    "custom_height": 2400,
    "custom_dpi": 420,
    "root_mode": "stock",
    "ui_boost": True,
    "watchdog_enabled": True,
    "auto_scrcpy": True,
    "scrcpy_no_audio": True,
    "dns_server": "8.8.8.8,1.1.1.1",
    "show_boot_anim": False,
    "show_qemu_window": False,
    "cpu_max": False,
    "tcg_mode": "single",
    "auto_fallback": True,
    "gpu_backend": GPU_SOFTWARE,
    "host_sig": "",
    "verbose_kmsg": True,
    "selinux_permissive": True,
    "qemu_profile": "virt_compat",
    "scrcpy_bitrate": "8M",
    "scrcpy_max_fps": 60,
}

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
CREATE_NEW_CONSOLE = 0x00000010 if sys.platform == "win32" else 0


def read_rom_api_level() -> str:
    build_prop = ROM_DATA_DIR / "build.prop"
    if build_prop.is_file():
        try:
            for line in build_prop.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("ro.build.version.sdk="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit() and int(val) >= 30:
                        return val
        except Exception:
            pass
    return "37"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    # Migrate legacy Ranchu/Virt profiles that crash with 'PCI bus not available' on Emulator v37
    legacy_profile = cfg.get("qemu_profile", "virt_compat")
    if legacy_profile in ("ranchu_safe", "ranchu_no_audio", "ranchu_legacy", "virt_minimal", "virt_standard"):
        cfg["qemu_profile"] = "virt_lowmem" if legacy_profile == "ranchu_no_audio" else "virt_compat"
        cfg["tcg_mode"] = cfg.get("tcg_mode", "single")
        cfg["cpu_max"] = False
        if int(cfg.get("cpu_cores", DEFAULT_CORES)) >= 4:
            cfg["cpu_cores"] = DEFAULT_CORES
        if int(cfg.get("ram_mb", 2560)) == 3072:
            cfg["ram_mb"] = 2560
    if cfg.get("qemu_profile") not in ("virt_compat", "virt_lowmem"):
        cfg["qemu_profile"] = "virt_compat"
    if cfg.get("tcg_mode") not in ("single", "multi"):
        cfg["tcg_mode"] = "single"
    cfg["gpu_backend"] = _LEGACY_GPU_NAMES.get(cfg.get("gpu_backend"), cfg.get("gpu_backend"))
    if cfg.get("gpu_backend") not in (GPU_SOFTWARE, "host"):
        cfg["gpu_backend"] = GPU_SOFTWARE
    cfg["cpu_cores"] = max(1, min(HOST_CPU_MAX, int(cfg.get("cpu_cores", DEFAULT_CORES))))
    cfg["ram_mb"] = max(2048, min(16384, int(cfg.get("ram_mb", 2560))))
    return cfg


def save_config(cfg: dict) -> None:
    tmp_path = CONFIG_PATH.with_suffix(".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, CONFIG_PATH)
    except Exception:
        pass


# ==============================================================================
# Windows Job Object (Anti-Zombie Child Process Guard)
# ==============================================================================
class Win32JobGuard:
    """Assigns spawned VM/Scrcpy processes to a Kill-On-Close Job Object on Windows."""

    def __init__(self) -> None:
        self.job_handle = None
        if sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            self.job_handle = kernel32.CreateJobObjectW(None, None)
            if not self.job_handle:
                return

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint64) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            kernel32.SetInformationJobObject(
                self.job_handle,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        except Exception:
            self.job_handle = None

    def assign(self, proc: subprocess.Popen | None) -> None:
        if sys.platform != "win32" or not self.job_handle or not proc:
            return
        try:
            handle = getattr(proc, "_handle", None)
            if handle:
                ctypes.windll.kernel32.AssignProcessToJobObject(self.job_handle, int(handle))
        except Exception:
            pass

    def close(self) -> None:
        if sys.platform == "win32" and self.job_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self.job_handle)
            except Exception:
                pass
            self.job_handle = None


def set_ntfs_sparse_and_extend(file_path: Path, add_bytes: int) -> int:
    """Marks file as NTFS sparse via Win32 DeviceIoControl and appends virtual bytes."""
    if sys.platform == "win32":
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x80
        FSCTL_SET_SPARSE = 0x000900C4
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateFileW(
            str(file_path), GENERIC_WRITE, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None
        )
        if handle != wintypes.HANDLE(-1).value:
            try:
                bytes_ret = wintypes.DWORD(0)
                kernel32.DeviceIoControl(
                    handle, FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(bytes_ret), None
                )
            finally:
                kernel32.CloseHandle(handle)

    with open(file_path, "r+b") as f:
        f.seek(0, os.SEEK_END)
        current = f.tell()
        target = current + add_bytes
        f.truncate(target)
        return target


def kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass


def is_process_running_windows(image_name: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return image_name.lower() in (res.stdout or "").lower()
    except Exception:
        return False


# ==============================================================================
# Main Desktop Application
# ==============================================================================
class PixelOSLauncherApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("PixelOS 17 Portable — Control & Performance Studio")
        self.geometry("1060x780")
        self.minsize(960, 710)

        self.cfg = load_config()
        self.host_info = probe_host()
        self._host_note = apply_host_preset(self.cfg, self.host_info)
        if self._host_note:
            save_config(self.cfg)
        self.job_guard = Win32JobGuard()
        self.ui_queue: queue.Queue = queue.Queue()

        self.emulator_proc: subprocess.Popen | None = None
        self.scrcpy_proc: subprocess.Popen | None = None
        self.record_proc: subprocess.Popen | None = None

        self.vm_state = "idle"  # idle | booting_kernel | starting_services | ready | stopping | error
        self.boot_start_time: float | None = None
        self.active_adb_serial: str = "emulator-5554"
        self.stop_requested = threading.Event()
        self.apk_queue_items: list[dict] = []
        self.apk_installing = False
        self.nav_gesture_mode = True
        self.is_recording = False

        self._build_ui()
        self._apply_config_to_ui()
        self._schedule_ui_pump()
        self._start_watchdog_thread()
        self.protocol("WM_DELETE_WINDOW", self._on_app_close)

    # --------------------------------------------------------------------------
    # UI Construction
    # --------------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header Strip
        header = ctk.CTkFrame(self, corner_radius=0, height=56, fg_color="#0F172A")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            header,
            text="PixelOS 17 Portable Studio",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
            text_color="#F8FAFC",
        ).grid(row=0, column=0, padx=18, pady=12, sticky="w")

        self.root_path_label = ctk.CTkLabel(
            header,
            text=f"Root: {BASE_DIR}",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color="#94A3B8",
        )
        self.root_path_label.grid(row=0, column=1, padx=8, sticky="w")

        self.header_action_btn = ctk.CTkButton(
            header,
            text="Khởi Chạy VM",
            width=145,
            height=34,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._toggle_vm,
        )
        self.header_action_btn.grid(row=0, column=2, padx=18, pady=10, sticky="e")

        # Main Tabview
        self.tabview = ctk.CTkTabview(self, corner_radius=10)
        self.tabview.grid(row=1, column=0, padx=14, pady=(10, 8), sticky="nsew")

        self.tab_control = self.tabview.add("1. Điều Khiển & Hiệu Năng")
        self.tab_apk = self.tabview.add("2. Cài Đặt APK (Kéo Thả)")
        self.tab_tools = self.tabview.add("3. Tiện Ích & Độ Chế")

        self._build_tab_control()
        self._build_tab_apk()
        self._build_tab_tools()

        # Bottom Status & Boot Telemetry Bar
        status_bar = ctk.CTkFrame(self, corner_radius=8, height=40, fg_color="#1E293B")
        status_bar.grid(row=2, column=0, padx=14, pady=(0, 12), sticky="ew")
        status_bar.grid_columnconfigure(1, weight=1)

        self.status_badge = ctk.CTkLabel(
            status_bar,
            text="TRẠNG THÁI: SẴN SÀNG (IDLE)",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
            text_color="#94A3B8",
        )
        self.status_badge.grid(row=0, column=0, padx=14, pady=8, sticky="w")

        self.scrcpy_badge = ctk.CTkLabel(
            status_bar,
            text="Scrcpy: Chưa kết nối",
            font=ctk.CTkFont(family="Consolas", size=12),
            text_color="#94A3B8",
        )
        self.scrcpy_badge.grid(row=0, column=1, padx=12, pady=8, sticky="w")

        self.boot_timer_label = ctk.CTkLabel(
            status_bar,
            text="Boot Timer: 00:00.0",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
            text_color="#E2E8F0",
        )
        self.boot_timer_label.grid(row=0, column=2, padx=14, pady=8, sticky="e")

    def _build_tab_control(self) -> None:
        self.tab_control.grid_columnconfigure((0, 1), weight=1)
        self.tab_control.grid_rowconfigure(2, weight=1)

        # Left Panel: CPU, RAM, Resolution & DPI
        hw_frame = ctk.CTkFrame(self.tab_control, corner_radius=10)
        hw_frame.grid(row=0, column=0, padx=(6, 6), pady=6, sticky="nsew")
        hw_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            hw_frame,
            text="Phần Cứng & Độ Phân Giải",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=3, padx=14, pady=(12, 8), sticky="w")

        # CPU Slider
        ctk.CTkLabel(hw_frame, text="Số nhân CPU:").grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self.cpu_val_label = ctk.CTkLabel(hw_frame, text=f"{DEFAULT_CORES} nhân", font=ctk.CTkFont(family="Consolas", weight="bold"))
        self.cpu_val_label.grid(row=1, column=2, padx=14, pady=6, sticky="e")
        self.cpu_slider = ctk.CTkSlider(
            hw_frame,
            from_=1,
            to=max(2, HOST_CPU_MAX),
            number_of_steps=max(1, HOST_CPU_MAX - 1),
            command=self._on_cpu_slider,
        )
        self.cpu_slider.grid(row=1, column=1, padx=8, pady=6, sticky="ew")

        # RAM Slider
        ctk.CTkLabel(hw_frame, text="Dung lượng RAM:").grid(row=2, column=0, padx=14, pady=6, sticky="w")
        self.ram_val_label = ctk.CTkLabel(hw_frame, text="2560 MB", font=ctk.CTkFont(family="Consolas", weight="bold"))
        self.ram_val_label.grid(row=2, column=2, padx=14, pady=6, sticky="e")
        self.ram_slider = ctk.CTkSlider(
            hw_frame,
            from_=2048,
            to=16384,
            number_of_steps=28,
            command=self._on_ram_slider,
        )
        self.ram_slider.grid(row=2, column=1, padx=8, pady=6, sticky="ew")

        # Resolution & DPI Preset
        ctk.CTkLabel(hw_frame, text="Độ phân giải:").grid(row=3, column=0, padx=14, pady=6, sticky="w")
        self.res_menu = ctk.CTkOptionMenu(
            hw_frame,
            values=list(RESOLUTION_PRESETS.keys()),
            command=self._on_res_preset_change,
        )
        self.res_menu.grid(row=3, column=1, columnspan=2, padx=(8, 14), pady=6, sticky="ew")

        # Custom W x H + DPI row
        custom_row = ctk.CTkFrame(hw_frame, fg_color="transparent")
        custom_row.grid(row=4, column=0, columnspan=3, padx=14, pady=(4, 10), sticky="ew")
        custom_row.grid_columnconfigure((0, 1, 2), weight=1)

        self.width_entry = ctk.CTkEntry(custom_row, placeholder_text="Width", width=74)
        self.width_entry.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        self.height_entry = ctk.CTkEntry(custom_row, placeholder_text="Height", width=74)
        self.height_entry.grid(row=0, column=1, padx=4, sticky="ew")
        self.dpi_entry = ctk.CTkEntry(custom_row, placeholder_text="DPI", width=66)
        self.dpi_entry.grid(row=0, column=2, padx=4, sticky="ew")

        ctk.CTkButton(
            custom_row, text="Áp dụng ADB", width=95, command=self._apply_resolution_live
        ).grid(row=0, column=3, padx=4)
        ctk.CTkButton(
            custom_row,
            text="Reset Gốc",
            width=82,
            fg_color="#475569",
            hover_color="#334155",
            command=self._reset_resolution_default,
        ).grid(row=0, column=4, padx=(4, 0))

        # Right Panel: Root Mode & Turbo Tweaks
        mod_frame = ctk.CTkFrame(self.tab_control, corner_radius=10)
        mod_frame.grid(row=0, column=1, padx=(6, 6), pady=6, sticky="nsew")
        mod_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            mod_frame,
            text="Chế Độ Root & Cấu Hình Ổn Định",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, padx=14, pady=(10, 6), sticky="w")

        self.root_switch = ctk.CTkSegmentedButton(
            mod_frame,
            values=["Boot với KernelSU (Rooted)", "Boot Thường (Stock / No-KSU)"],
            command=self._on_root_mode_change,
        )
        self.root_switch.grid(row=1, column=0, padx=14, pady=(2, 8), sticky="ew")

        self.ui_boost_var = tk.BooleanVar(value=True)
        self.watchdog_var = tk.BooleanVar(value=True)
        self.auto_scrcpy_var = tk.BooleanVar(value=True)
        self.no_audio_var = tk.BooleanVar(value=True)
        self.show_boot_anim_var = tk.BooleanVar(value=False)
        self.show_qemu_var = tk.BooleanVar(value=False)
        self.cpu_max_var = tk.BooleanVar(value=False)
        self.tcg_multi_var = tk.BooleanVar(value=False)
        self.auto_fallback_var = tk.BooleanVar(value=True)
        self.verbose_kmsg_var = tk.BooleanVar(value=True)
        self.selinux_permissive_var = tk.BooleanVar(value=True)

        ctk.CTkSwitch(
            mod_frame,
            text="Siêu Mượt (Anim 0.25x, Tắt Blur, Fixed Performance)",
            variable=self.ui_boost_var,
            command=self._sync_ui_to_config,
        ).grid(row=2, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Watchdog + Auto Safe-Fallback (Tự hạ Virt Tối Giản nếu OOM, giữ KernelSU)",
            variable=self.auto_fallback_var,
            command=self._sync_ui_to_config,
        ).grid(row=3, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Giám sát tiến trình QEMU + Scrcpy khi đang chạy",
            variable=self.watchdog_var,
            command=self._sync_ui_to_config,
        ).grid(row=4, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Tự mở Scrcpy Direct3D H.264 ngay khi boot xong",
            variable=self.auto_scrcpy_var,
            command=self._sync_ui_to_config,
        ).grid(row=5, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Tắt âm thanh Scrcpy (--no-audio, tránh vọng tiếng QEMU)",
            variable=self.no_audio_var,
            command=self._on_scrcpy_audio_switch,
        ).grid(row=6, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Hiển thị Boot Animation (Tắt mặc định để boot nhanh)",
            variable=self.show_boot_anim_var,
            command=self._sync_ui_to_config,
        ).grid(row=7, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Hiện cửa sổ QEMU gốc (Bắt buộc nếu dùng Host GPU)",
            variable=self.show_qemu_var,
            command=self._sync_ui_to_config,
        ).grid(row=8, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Bật -cpu max (Thử nghiệm LSE/PAC — tắt mặc định cho Virt/TCG)",
            variable=self.cpu_max_var,
            command=self._sync_ui_to_config,
        ).grid(row=9, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="TCG Multi-Thread (Thử nghiệm — tắt để tránh treo second_stage)",
            variable=self.tcg_multi_var,
            command=self._sync_ui_to_config,
        ).grid(row=10, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="Verbose Kernel & Init Logs (in full dmesg/second_stage live)",
            variable=self.verbose_kmsg_var,
            command=self._sync_ui_to_config,
        ).grid(row=11, column=0, padx=14, pady=2, sticky="w")

        ctk.CTkSwitch(
            mod_frame,
            text="SELinux Permissive (-selinux permissive cho Custom GSI)",
            variable=self.selinux_permissive_var,
            command=self._sync_ui_to_config,
        ).grid(row=12, column=0, padx=14, pady=(2, 4), sticky="w")

        qemu_row = ctk.CTkFrame(mod_frame, fg_color="transparent")
        qemu_row.grid(row=13, column=0, padx=14, pady=(2, 4), sticky="ew")
        qemu_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(qemu_row, text="Hồ sơ QEMU:", width=90, anchor="w").grid(row=0, column=0, sticky="w")
        self.qemu_profile_menu = ctk.CTkOptionMenu(
            qemu_row,
            values=[
                "Virt Chuẩn (Emulator 37 - WiFi + Âm thanh)",
                "Virt Tối Giản (2GB/OOM Safe - Tắt WiFi & Âm thanh)",
            ],
            command=self._on_qemu_profile_change,
        )
        self.qemu_profile_menu.grid(row=0, column=1, padx=(6, 0), sticky="ew")

        gpu_row = ctk.CTkFrame(mod_frame, fg_color="transparent")
        gpu_row.grid(row=14, column=0, padx=14, pady=(2, 10), sticky="ew")
        gpu_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(gpu_row, text="GPU Backend:", width=90, anchor="w").grid(row=0, column=0, sticky="w")
        self.gpu_backend_menu = ctk.CTkOptionMenu(
            gpu_row,
            values=[
                "SwiftShader CPU (Mặc định ổn định)",
                "Host GPU (AMD/NVIDIA/Intel mới · cần cửa sổ QEMU)",
            ],
            command=self._on_gpu_backend_change,
        )
        self.gpu_backend_menu.grid(row=0, column=1, padx=(6, 0), sticky="ew")

        # Quick Scrcpy & Capture Bar
        action_bar = ctk.CTkFrame(self.tab_control, corner_radius=10)
        action_bar.grid(row=1, column=0, columnspan=2, padx=6, pady=4, sticky="ew")

        self.btn_reopen_scrcpy = ctk.CTkButton(
            action_bar, text="Mở lại Scrcpy", width=115, command=self._launch_scrcpy_async
        )
        self.btn_reopen_scrcpy.pack(side="left", padx=(12, 6), pady=10)

        self.btn_scrcpy_audio = ctk.CTkButton(
            action_bar,
            text="Âm thanh Scrcpy: TẮT",
            width=160,
            fg_color="#475569",
            hover_color="#334155",
            command=self._toggle_scrcpy_audio_async,
        )
        self.btn_scrcpy_audio.pack(side="left", padx=6, pady=10)

        self.btn_screenshot = ctk.CTkButton(
            action_bar,
            text="Chụp Ảnh Màn Hình",
            width=140,
            fg_color="#0EA5E9",
            hover_color="#0284C7",
            command=self._take_screenshot_async,
        )
        self.btn_screenshot.pack(side="left", padx=6, pady=10)

        self.btn_record = ctk.CTkButton(
            action_bar,
            text="Quay Video (MP4)",
            width=135,
            fg_color="#475569",
            hover_color="#334155",
            command=self._toggle_recording_async,
        )
        self.btn_record.pack(side="left", padx=6, pady=10)

        self.hw_summary_label = ctk.CTkLabel(
            action_bar,
            text="ARM64 TCG (Single) · Virt · -gpu swiftshader",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color="#94A3B8",
        )
        self.hw_summary_label.pack(side="right", padx=14)

        # Live Telemetry Console
        self.console_box = ctk.CTkTextbox(
            self.tab_control,
            font=ctk.CTkFont(family="Consolas", size=12),
            activate_scrollbars=True,
        )
        self.console_box.grid(row=2, column=0, columnspan=2, padx=6, pady=(6, 4), sticky="nsew")
        self._log("PixelOS 17 Portable Studio đã sẵn sàng.")
        host = getattr(self, "host_info", {}) or {}
        if host.get("cpu"):
            self._log(f"[HOST] {host['cpu']} · {host.get('threads', '?')} luồng · {host.get('ram_gb', '?')} GB RAM · GPU: {', '.join(host.get('gpus', [])) or 'không rõ'}")
        if getattr(self, "_host_note", None):
            self._log(f"[HOST] Máy mới/đổi phần cứng -> áp preset: {self._host_note}. Có thể chỉnh lại bên dưới.")

    def _build_tab_apk(self) -> None:
        self.tab_apk.grid_columnconfigure(0, weight=1)
        self.tab_apk.grid_rowconfigure(1, weight=1)

        self.drop_zone = ctk.CTkFrame(
            self.tab_apk,
            height=135,
            corner_radius=12,
            border_width=2,
            border_color="#3B82F6",
            fg_color="#0F172A",
        )
        self.drop_zone.grid(row=0, column=0, padx=8, pady=(8, 6), sticky="ew")
        self.drop_zone.grid_propagate(False)
        self.drop_zone.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.drop_zone,
            text="Kéo thả file .APK / .APKS / .XAPK từ Windows Explorer vào đây",
            font=ctk.CTkFont(size=15, weight="bold"),
            text_color="#F8FAFC",
        ).grid(row=0, column=0, pady=(24, 4))

        ctk.CTkLabel(
            self.drop_zone,
            text="Hỗ trợ tự giải nén split APKs (.apks / .xapk) và cài hàng loạt qua adb install-multiple",
            font=ctk.CTkFont(size=12),
            text_color="#94A3B8",
        ).grid(row=1, column=0, pady=(0, 10))

        btn_row = ctk.CTkFrame(self.drop_zone, fg_color="transparent")
        btn_row.grid(row=2, column=0, pady=(0, 12))
        ctk.CTkButton(btn_row, text="Chọn file APK / XAPK...", command=self._browse_apks).pack(side="left", padx=6)
        ctk.CTkButton(
            btn_row,
            text="Xóa danh sách xong",
            fg_color="#475569",
            hover_color="#334155",
            command=self._clear_done_apks,
        ).pack(side="left", padx=6)

        if HAS_WINDND and sys.platform == "win32":
            try:
                windnd.hook_dropfiles(self, func=self._on_windnd_drop)
            except Exception as exc:
                self._log(f"[WARN] Không thể móc windnd vào cửa sổ: {exc}")

        self.apk_progress = ctk.CTkProgressBar(self.tab_apk)
        self.apk_progress.set(0)
        self.apk_progress.grid(row=2, column=0, padx=8, pady=(4, 6), sticky="ew")

        self.apk_log_box = ctk.CTkTextbox(self.tab_apk, font=ctk.CTkFont(family="Consolas", size=12))
        self.apk_log_box.grid(row=1, column=0, padx=8, pady=6, sticky="nsew")

    def _build_tab_tools(self) -> None:
        self.tab_tools.grid_columnconfigure((0, 1), weight=1)
        self.tab_tools.grid_rowconfigure(1, weight=1)

        # Card 1: GSF ID Extractor
        gsf_card = ctk.CTkFrame(self.tab_tools, corner_radius=10)
        gsf_card.grid(row=0, column=0, padx=6, pady=6, sticky="nsew")
        gsf_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            gsf_card,
            text="Google Services Framework ID (GSF ID)",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, padx=14, pady=(12, 4), sticky="w")
        ctk.CTkLabel(
            gsf_card,
            text="Trích xuất ID qua content query hoặc fallback đọc gservices.db để đăng ký Google Uncertified.",
            font=ctk.CTkFont(size=12),
            text_color="#94A3B8",
            wraplength=420,
            justify="left",
        ).grid(row=1, column=0, padx=14, pady=(0, 8), sticky="w")

        self.gsf_entry = ctk.CTkEntry(
            gsf_card,
            placeholder_text="Nhấn 'Lấy GSF ID' khi máy ảo đã boot...",
            font=ctk.CTkFont(family="Consolas", size=13),
        )
        self.gsf_entry.grid(row=2, column=0, padx=14, pady=6, sticky="ew")

        gsf_btns = ctk.CTkFrame(gsf_card, fg_color="transparent")
        gsf_btns.grid(row=3, column=0, padx=14, pady=(4, 14), sticky="ew")
        ctk.CTkButton(gsf_btns, text="Lấy GSF ID", width=115, command=self._fetch_gsf_id_async).pack(side="left", padx=(0, 6))
        ctk.CTkButton(gsf_btns, text="Copy ID", width=95, command=self._copy_gsf_id).pack(side="left", padx=6)
        ctk.CTkButton(
            gsf_btns,
            text="Trang Đăng Ký Google",
            width=165,
            fg_color="#0EA5E9",
            hover_color="#0284C7",
            command=lambda: webbrowser.open("https://www.google.com/android/uncertified"),
        ).pack(side="left", padx=6)

        # Card 2: +10GB Sparse Userdata Expansion
        disk_card = ctk.CTkFrame(self.tab_tools, corner_radius=10)
        disk_card.grid(row=0, column=1, padx=6, pady=6, sticky="nsew")
        disk_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            disk_card,
            text="Mở Rộng Bộ Nhớ (+10GB Userspace Sparse)",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, padx=14, pady=(12, 4), sticky="w")
        ctk.CTkLabel(
            disk_card,
            text="Nới rộng userdata.img dạng NTFS sparse (+10GB ảo, không tốn ổ cứng thật) và tự resize2fs bảo toàn 100% dữ liệu ở lần boot tới.",
            font=ctk.CTkFont(size=12),
            text_color="#94A3B8",
            wraplength=420,
            justify="left",
        ).grid(row=1, column=0, padx=14, pady=(0, 8), sticky="w")

        self.userdata_info_label = ctk.CTkLabel(
            disk_card,
            text=self._describe_userdata(),
            font=ctk.CTkFont(family="Consolas", size=12),
            text_color="#E2E8F0",
        )
        self.userdata_info_label.grid(row=2, column=0, padx=14, pady=6, sticky="w")

        ctk.CTkButton(
            disk_card,
            text="Mở Rộng +10GB Userspace Ngay",
            fg_color="#D97706",
            hover_color="#B45309",
            command=self._expand_userdata_10gb,
        ).grid(row=3, column=0, padx=14, pady=(4, 14), sticky="w")

        # Card 3: Dev Bonus Practical Tweaks
        bonus_card = ctk.CTkFrame(self.tab_tools, corner_radius=10)
        bonus_card.grid(row=1, column=0, columnspan=2, padx=6, pady=6, sticky="nsew")
        bonus_card.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkLabel(
            bonus_card,
            text="Khu Vực Sáng Tạo Của Dev — Tiện Ích Thực Chiến GSI",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 8), sticky="w")

        ctk.CTkButton(
            bonus_card,
            text="Mở ADB Shell Nhanh (Console Riêng)",
            height=40,
            command=self._open_adb_shell_console,
        ).grid(row=1, column=0, padx=14, pady=8, sticky="ew")

        ctk.CTkButton(
            bonus_card,
            text="Gửi File PC -> /sdcard/Download",
            height=40,
            command=self._push_file_to_download_async,
        ).grid(row=1, column=1, padx=14, pady=8, sticky="ew")

        ctk.CTkButton(
            bonus_card,
            text="Dọn Dẹp RAM Máy Ảo Tức Thì (Trim + Drop Caches)",
            height=40,
            fg_color="#059669",
            hover_color="#047857",
            command=self._flush_vm_ram_async,
        ).grid(row=2, column=0, padx=14, pady=8, sticky="ew")

        ctk.CTkButton(
            bonus_card,
            text="Đổi Thanh Điều Hướng (Cử Chỉ <-> 3 Nút)",
            height=40,
            fg_color="#475569",
            hover_color="#334155",
            command=self._toggle_nav_bar_async,
        ).grid(row=2, column=1, padx=14, pady=8, sticky="ew")

    # --------------------------------------------------------------------------
    # Config & UI Binding
    # --------------------------------------------------------------------------
    def _apply_config_to_ui(self) -> None:
        self.cpu_slider.set(self.cfg["cpu_cores"])
        self.cpu_val_label.configure(text=f"{self.cfg['cpu_cores']} nhân")
        self.ram_slider.set(self.cfg["ram_mb"])
        self.ram_val_label.configure(text=f"{self.cfg['ram_mb']} MB")

        preset = self.cfg.get("resolution_preset", "Native / Default")
        if preset not in RESOLUTION_PRESETS:
            preset = "Native / Default"
        self.res_menu.set(preset)
        self._populate_res_entries(
            self.cfg.get("custom_width", 1080),
            self.cfg.get("custom_height", 2400),
            self.cfg.get("custom_dpi", 420),
        )

        root_label = (
            "Boot với KernelSU (Rooted)"
            if self.cfg.get("root_mode", "stock") == "ksu"
            else "Boot Thường (Stock / No-KSU)"
        )
        self.root_switch.set(root_label)
        self.ui_boost_var.set(bool(self.cfg.get("ui_boost", True)))
        self.watchdog_var.set(bool(self.cfg.get("watchdog_enabled", True)))
        self.auto_scrcpy_var.set(bool(self.cfg.get("auto_scrcpy", True)))
        self.no_audio_var.set(bool(self.cfg.get("scrcpy_no_audio", True)))
        self.show_boot_anim_var.set(bool(self.cfg.get("show_boot_anim", False)))
        self.show_qemu_var.set(bool(self.cfg.get("show_qemu_window", False)))
        self.cpu_max_var.set(bool(self.cfg.get("cpu_max", False)))
        self.tcg_multi_var.set(self.cfg.get("tcg_mode", "single") == "multi")
        self.auto_fallback_var.set(bool(self.cfg.get("auto_fallback", True)))
        self.verbose_kmsg_var.set(bool(self.cfg.get("verbose_kmsg", True)))
        self.selinux_permissive_var.set(bool(self.cfg.get("selinux_permissive", True)))

        qemu_profile = self.cfg.get("qemu_profile", "virt_compat")
        if qemu_profile == "virt_lowmem":
            profile_label = "Virt Tối Giản (2GB/OOM Safe - Tắt WiFi & Âm thanh)"
        else:
            profile_label = "Virt Chuẩn (Emulator 37 - WiFi + Âm thanh)"
        self.qemu_profile_menu.set(profile_label)

        gpu_backend = self.cfg.get("gpu_backend", GPU_SOFTWARE)
        if gpu_backend in HW_GPU_BACKENDS:
            self.gpu_backend_menu.set("Host GPU (AMD/NVIDIA/Intel mới · cần cửa sổ QEMU)")
        else:
            self.gpu_backend_menu.set("SwiftShader CPU (Mặc định ổn định)")

        self._update_hw_summary_label()
        self._update_scrcpy_audio_btn()

    def _update_hw_summary_label(self) -> None:
        if not hasattr(self, "hw_summary_label"):
            return
        tcg_lbl = "Multi" if self.cfg.get("tcg_mode", "single") == "multi" else "Single"
        prof = self.cfg.get("qemu_profile", "virt_compat")
        if prof == "virt_lowmem":
            mach_lbl = "Virt (LowMem)"
        else:
            mach_lbl = "Virt"
        gpu_lbl = self.cfg.get("gpu_backend", GPU_SOFTWARE)
        self.hw_summary_label.configure(text=f"ARM64 TCG ({tcg_lbl}) · {mach_lbl} · -gpu {gpu_lbl}")

    def _populate_res_entries(self, w: int, h: int, dpi: int) -> None:
        for entry, val in ((self.width_entry, w), (self.height_entry, h), (self.dpi_entry, dpi)):
            entry.delete(0, "end")
            entry.insert(0, str(val))

    def _sync_ui_to_config(self) -> None:
        self.cfg["ui_boost"] = bool(self.ui_boost_var.get())
        self.cfg["watchdog_enabled"] = bool(self.watchdog_var.get())
        self.cfg["auto_scrcpy"] = bool(self.auto_scrcpy_var.get())
        self.cfg["scrcpy_no_audio"] = bool(self.no_audio_var.get())
        self.cfg["show_boot_anim"] = bool(self.show_boot_anim_var.get())
        self.cfg["show_qemu_window"] = bool(self.show_qemu_var.get())
        self.cfg["cpu_max"] = bool(self.cpu_max_var.get())
        self.cfg["tcg_mode"] = "multi" if self.tcg_multi_var.get() else "single"
        self.cfg["auto_fallback"] = bool(self.auto_fallback_var.get())
        self.cfg["verbose_kmsg"] = bool(self.verbose_kmsg_var.get())
        self.cfg["selinux_permissive"] = bool(self.selinux_permissive_var.get())
        try:
            self.cfg["custom_width"] = max(320, int(self.width_entry.get().strip()))
            self.cfg["custom_height"] = max(480, int(self.height_entry.get().strip()))
            self.cfg["custom_dpi"] = max(120, int(self.dpi_entry.get().strip()))
        except ValueError:
            pass
        self._update_hw_summary_label()
        save_config(self.cfg)

    def _on_cpu_slider(self, value: float) -> None:
        cores = max(1, min(HOST_CPU_MAX, round(value)))
        self.cfg["cpu_cores"] = cores
        self.cpu_val_label.configure(text=f"{cores} nhân")
        save_config(self.cfg)

    def _on_ram_slider(self, value: float) -> None:
        ram = max(2048, min(16384, round(value / 512) * 512))
        self.cfg["ram_mb"] = ram
        self.ram_val_label.configure(text=f"{ram} MB")
        save_config(self.cfg)

    def _on_res_preset_change(self, choice: str) -> None:
        self.cfg["resolution_preset"] = choice
        dims = RESOLUTION_PRESETS.get(choice)
        if dims is not None:
            self._populate_res_entries(*dims)
            self.cfg["custom_width"], self.cfg["custom_height"], self.cfg["custom_dpi"] = dims
        save_config(self.cfg)

    def _on_root_mode_change(self, choice: str) -> None:
        self.cfg["root_mode"] = "ksu" if "KernelSU" in choice else "stock"
        save_config(self.cfg)
        self._log(f"Đã chuyển chế độ boot sang: {choice}")

    def _on_qemu_profile_change(self, choice: str) -> None:
        if "Tối Giản" in choice or "LowMem" in choice:
            self.cfg["qemu_profile"] = "virt_lowmem"
        else:
            self.cfg["qemu_profile"] = "virt_compat"
        self._update_hw_summary_label()
        save_config(self.cfg)
        self._log(f"Đã chuyển hồ sơ QEMU sang: {choice}")

    def _on_gpu_backend_change(self, choice: str) -> None:
        self.cfg["gpu_backend"] = "host" if "Host" in choice else GPU_SOFTWARE
        if self.cfg["gpu_backend"] in HW_GPU_BACKENDS and not bool(self.cfg.get("show_qemu_window", False)):
            # Headless Emulator 37 always falls back to SwiftShader, so a hardware GPU choice needs the window.
            self.cfg["show_qemu_window"] = True
            self.show_qemu_var.set(True)
            self._log("[GPU] Host GPU chỉ hoạt động khi có cửa sổ QEMU -> đã tự bật 'Hiện cửa sổ QEMU gốc'.")
        self._update_hw_summary_label()
        save_config(self.cfg)
        self._log(f"Đã chuyển GPU Renderer sang: {choice} ({self.cfg['gpu_backend']})")

    # --------------------------------------------------------------------------
    # Thread-Safe Logging & Status Queue
    # --------------------------------------------------------------------------
    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.ui_queue.put(("log", f"[{stamp}] {msg}"))

    def _apk_log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.ui_queue.put(("apk_log", f"[{stamp}] {msg}"))

    def _set_state(self, state: str, label: str, color: str = "#94A3B8") -> None:
        self.vm_state = state
        self.ui_queue.put(("status", (label, color)))

    def _schedule_ui_pump(self) -> None:
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.console_box.insert("end", payload + "\n")
                self.console_box.see("end")
            elif kind == "apk_log":
                self.apk_log_box.insert("end", payload + "\n")
                self.apk_log_box.see("end")
            elif kind == "status":
                text, color = payload
                self.status_badge.configure(text=text, text_color=color)
            elif kind == "scrcpy_status":
                text, color = payload
                self.scrcpy_badge.configure(text=text, text_color=color)
            elif kind == "gsf":
                self.gsf_entry.delete(0, "end")
                self.gsf_entry.insert(0, payload)
            elif kind == "userdata_refresh":
                self.userdata_info_label.configure(text=self._describe_userdata())
            elif kind == "apk_progress":
                self.apk_progress.set(payload)
            elif kind == "btn_state":
                text, fg, hover = payload
                self.header_action_btn.configure(text=text, fg_color=fg, hover_color=hover)

        # Update boot timer smoothly while booting
        if self.boot_start_time is not None and self.vm_state in ("booting_kernel", "starting_services"):
            elapsed = time.monotonic() - self.boot_start_time
            mins, secs = divmod(elapsed, 60)
            self.boot_timer_label.configure(text=f"Boot Timer: {int(mins):02d}:{secs:04.1f}")

        self.after(150, self._schedule_ui_pump)

    # --------------------------------------------------------------------------
    # ADB Helpers (Non-Blocking Safe Wrappers)
    # --------------------------------------------------------------------------
    def _run_adb(self, args: list[str], timeout: int = 20, use_serial: bool = True) -> subprocess.CompletedProcess:
        if not ADB_EXE.is_file():
            raise FileNotFoundError(f"Không tìm thấy adb.exe tại {ADB_EXE}")
        cmd = [str(ADB_EXE)]
        if use_serial and args and args[0] not in ("start-server", "kill-server", "devices", "reconnect"):
            cmd.extend(["-s", self.active_adb_serial])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _detect_emulator_serial(self) -> tuple[str | None, bool]:
        """Returns (ready_serial, saw_offline_emulator)."""
        try:
            res = self._run_adb(["devices"], timeout=5, use_serial=False)
        except Exception:
            return None, False
        saw_offline = False
        fallback_ready = None
        for line in (res.stdout or "").splitlines():
            parts = line.strip().split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            if not serial.startswith("emulator-"):
                continue
            if state == "device":
                if serial == "emulator-5554":
                    return serial, False
                fallback_ready = serial
            elif state == "offline":
                saw_offline = True
        return fallback_ready, saw_offline

    def _ensure_avd_files(self, w: int, h: int, dpi: int) -> None:
        avd_subdir = AVD_DIR / "PixelOS17.avd"
        avd_subdir.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / ".android").mkdir(parents=True, exist_ok=True)
        api_level = read_rom_api_level()

        # avdInfo_getDevicePath checks <avd_subdir>/encryptionkey.img (ignoring -encryption-key CLI)
        # to compute androidboot.boot_devices=<slot>.virtio_mmio for vbmeta/super.
        for asset_name in ("encryptionkey.img", "cache.img"):
            src_asset = ROM_DATA_DIR / asset_name
            dst_asset = avd_subdir / asset_name
            if src_asset.is_file() and (not dst_asset.is_file() or dst_asset.stat().st_size != src_asset.stat().st_size):
                try:
                    shutil.copy2(src_asset, dst_asset)
                except Exception:
                    pass

        has_cache_img = (avd_subdir / "cache.img").is_file()
        cache_ini_block = (
            "disk.cachePartition=yes\ndisk.cachePartition.size=64M\n"
            if has_cache_img
            else "disk.cachePartition=no\n"
        )

        with open(AVD_DIR / "PixelOS17.ini", "w", encoding="utf-8") as f:
            f.write(
                "avd.ini.encoding=UTF-8\n"
                f"path={avd_subdir}\n"
                "path.rel=PixelOS17.avd\n"
                f"target=android-{api_level}\n"
            )

        gpu_mode = self.cfg.get("gpu_backend", GPU_SOFTWARE)
        with open(avd_subdir / "config.ini", "w", encoding="utf-8") as f:
            f.write(
                "AvdId=PixelOS17\n"
                "abi.type=arm64-v8a\n"
                "avd.ini.displayname=PixelOS 17 Portable\n"
                "avd.ini.encoding=UTF-8\n"
                "image.sysdir.1=rom_data/\n"
                f"{cache_ini_block}"
                "disk.dataPartition.size=2048M\n"
                "fastboot.forceColdBoot=yes\n"
                "hw.accelerometer=yes\n"
                "hw.audioInput=yes\n"
                "hw.battery=yes\n"
                "hw.camera.back=emulated\n"
                "hw.camera.front=emulated\n"
                "hw.cpu.arch=arm64\n"
                f"hw.cpu.ncore={self.cfg['cpu_cores']}\n"
                "hw.dPad=no\n"
                "hw.device.name=generic_arm64\n"
                "hw.gps=yes\n"
                "hw.gpu.enabled=yes\n"
                f"hw.gpu.mode={gpu_mode}\n"
                "hw.initialOrientation=Portrait\n"
                "hw.keyboard=yes\n"
                f"hw.lcd.density={dpi}\n"
                f"hw.lcd.height={h}\n"
                f"hw.lcd.width={w}\n"
                "hw.mainKeys=no\n"
                f"hw.ramSize={self.cfg['ram_mb']}\n"
                "hw.sdCard=no\n"
                "hw.sensors.orientation=yes\n"
                "hw.sensors.proximity=yes\n"
                "runtime.network.latency=none\n"
                "runtime.network.speed=full\n"
                "showDeviceFrame=no\n"
                "skin.dynamic=yes\n"
                "vm.heapSize=576\n"
            )

    # --------------------------------------------------------------------------
    # VM Lifecycle (Launch, Boot Monitor, Post-Boot Mods, Watchdog, Clean Stop)
    # --------------------------------------------------------------------------
    def _toggle_vm(self) -> None:
        if self.vm_state == "idle" or self.vm_state == "error":
            self._start_vm_async()
        elif self.vm_state != "stopping":
            self._stop_vm_async()

    def _start_vm_async(self) -> None:
        self._sync_ui_to_config()

        missing = [
            p for p in (
                QEMU_AARCH64_EXE,
                ADB_EXE,
                ROM_DATA_DIR / "kernel-ranchu",
                ROM_DATA_DIR / "system.img",
                ROM_DATA_DIR / "vendor.img",
                ROM_DATA_DIR / "userdata.img",
            )
            if not p.is_file()
        ]
        if missing:
            messagebox.showerror(
                "Thiếu file thành phần",
                "Không tìm thấy các file bắt buộc:\n" + "\n".join(str(m) for m in missing),
            )
            return

        use_ksu = self.cfg.get("root_mode", "stock") == "ksu"
        pending_expand = EXPAND_PENDING_FLAG.is_file()
        if pending_expand and not use_ksu:
            use_ksu = True
            self._log(
                "[STORAGE] Phát hiện yêu cầu mở rộng +10GB chờ xử lý: tạm chuyển 1 lần sang ramdisk_ksu.img để chạy resize2fs an toàn."
            )

        ramdisk_path = ROM_DATA_DIR / ("ramdisk_ksu.img" if use_ksu else "ramdisk_stock.img")
        if not ramdisk_path.is_file():
            fallback = ROM_DATA_DIR / "ramdisk.img"
            if fallback.is_file():
                ramdisk_path = fallback
            else:
                messagebox.showerror("Thiếu Ramdisk", f"Không tìm thấy {ramdisk_path}")
                return

        preset = self.cfg.get("resolution_preset", "Native / Default")
        dims = RESOLUTION_PRESETS.get(preset)
        if dims is not None:
            w, h, dpi = dims
        else:
            w = int(self.cfg.get("custom_width", 1080))
            h = int(self.cfg.get("custom_height", 2400))
            dpi = int(self.cfg.get("custom_dpi", 420))

        self._ensure_avd_files(w, h, dpi)

        self.stop_requested.clear()
        self.boot_start_time = time.monotonic()
        self.ui_queue.put(("btn_state", ("Dừng VM", "#DC2626", "#B91C1C")))
        self._set_state("booting_kernel", "TRẠNG THÁI: ĐANG BOOT KERNEL...", "#F59E0B")

        threading.Thread(
            target=self._vm_worker,
            args=(ramdisk_path, use_ksu, pending_expand, preset, w, h, dpi),
            daemon=True,
        ).start()

    def _sync_gpu_dlls(self, gpu_backend: str, qemu_dir: Path, lib64_dir: Path) -> Path | None:
        swift_dir = lib64_dir / "gles_swiftshader"
        angle_dir = lib64_dir / "gles_angle"
        if gpu_backend in HW_GPU_BACKENDS and angle_dir.is_dir():
            if qemu_dir.is_dir():
                for stale in ("libEGL.dll", "libGLESv2.dll", "libGLES_CM.dll"):
                    p = qemu_dir / stale
                    if p.is_file():
                        try:
                            p.unlink()
                        except Exception:
                            pass
                for dll_name in ("libEGL.dll", "libGLESv2.dll", "d3dcompiler_47.dll"):
                    src_dll = angle_dir / dll_name
                    if src_dll.is_file():
                        try:
                            shutil.copy2(src_dll, qemu_dir / dll_name)
                        except Exception:
                            pass
            return angle_dir

        if qemu_dir.is_dir() and swift_dir.is_dir():
            stale_angle = qemu_dir / "d3dcompiler_47.dll"
            if stale_angle.is_file():
                try:
                    stale_angle.unlink()
                except Exception:
                    pass
            for dll_name in ("libEGL.dll", "libGLESv2.dll", "libGLES_CM.dll"):
                src_dll = swift_dir / dll_name
                if src_dll.is_file():
                    try:
                        shutil.copy2(src_dll, qemu_dir / dll_name)
                    except Exception:
                        pass
        return swift_dir if swift_dir.is_dir() else None

    def _run_vm_attempt(
        self,
        ramdisk_path: Path,
        use_ksu: bool,
        pending_expand: bool,
        preset: str,
        w: int,
        h: int,
        dpi: int,
        attempt_cfg: dict,
        attempt_label: str,
    ) -> str:
        env = os.environ.copy()
        env["ANDROID_SDK_ROOT"] = str(BASE_DIR)
        env["ANDROID_HOME"] = str(BASE_DIR)  # ANDROID_SDK_ROOT is deprecated; keep both for older bundled tools
        env["ANDROID_SDK_HOME"] = str(DATA_DIR)
        env["ANDROID_AVD_HOME"] = str(AVD_DIR)
        env["ANDROID_EMULATOR_HOME"] = str(DATA_DIR / ".android")
        env["ANDROID_USER_HOME"] = str(DATA_DIR / ".android")  # ANDROID_SDK_HOME is for pre-4.3 tools only
        env["ANDROID_EMULATOR_LAUNCHER_DIR"] = str(EMULATOR_DIR)
        env["ANDROID_EMU_ENABLE_CRASH_REPORTING"] = "0"

        qemu_dir = EMULATOR_DIR / "qemu" / "windows-x86_64"
        lib64_dir = EMULATOR_DIR / "lib64"
        qt_lib_dir = lib64_dir / "qt" / "lib"
        qt_plugins_dir = lib64_dir / "qt" / "plugins"
        gpu_backend = str(attempt_cfg.get("gpu_backend", GPU_SOFTWARE))
        active_gles_dir = self._sync_gpu_dlls(gpu_backend, qemu_dir, lib64_dir)

        if qt_plugins_dir.is_dir():
            env["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(qt_plugins_dir)
            env["QT_PLUGIN_PATH"] = str(qt_plugins_dir)
        env["QT_LOGGING_RULES"] = "default.warning=false"
        env["QT_OPENGL"] = "software"
        env["QMLSCENE_DEVICE"] = "softwarecontext"

        dll_search_dirs = [
            str(d) for d in (active_gles_dir, qt_lib_dir, lib64_dir, qemu_dir, EMULATOR_DIR) if d and d.is_dir()
        ]
        if dll_search_dirs:
            env["PATH"] = os.pathsep.join(dll_search_dirs) + os.pathsep + env.get("PATH", "")

        qemu_running = (
            is_process_running_windows("qemu-system-aarch64.exe")
            or is_process_running_windows("qemu-system-aarch64-headless.exe")
        )
        if sys.platform == "win32" and not qemu_running:
            avd_run_dirs = {Path(tempfile.gettempdir()) / "avd" / "running"}
            local_appdata = os.environ.get("LOCALAPPDATA", "")
            if local_appdata:
                avd_run_dirs.add(Path(local_appdata) / "Temp" / "avd" / "running")
            for run_dir in avd_run_dirs:
                if run_dir.is_dir():
                    for stale in run_dir.iterdir():
                        try:
                            if stale.is_file() or stale.is_symlink():
                                stale.unlink()
                        except Exception:
                            pass

        try:
            self._run_adb(["start-server"], timeout=10, use_serial=False)
        except Exception:
            pass

        api_level = read_rom_api_level()
        avd_subdir = AVD_DIR / "PixelOS17.avd"
        enc_key_path = avd_subdir / "encryptionkey.img"
        if not enc_key_path.is_file():
            enc_key_path = ROM_DATA_DIR / "encryptionkey.img"
        cache_img_path = avd_subdir / "cache.img"
        qemu_profile = str(attempt_cfg.get("qemu_profile", "virt_compat"))
        show_boot_anim = bool(attempt_cfg.get("show_boot_anim", False))
        show_qemu_window = bool(attempt_cfg.get("show_qemu_window", False))
        if gpu_backend in HW_GPU_BACKENDS and not show_qemu_window:
            show_qemu_window = True
            self._log(f"[GPU] -gpu {gpu_backend} cần emulator có cửa sổ (headless luôn bị ép về SwiftShader) -> bật cửa sổ QEMU.")
        cpu_max = bool(attempt_cfg.get("cpu_max", False))
        tcg_mode = "multi" if attempt_cfg.get("tcg_mode", "single") == "multi" else "single"
        verbose_kmsg = bool(attempt_cfg.get("verbose_kmsg", True))
        selinux_permissive = bool(attempt_cfg.get("selinux_permissive", True))

        qemu_bin = (
            QEMU_AARCH64_HEADLESS_EXE
            if (not show_qemu_window and QEMU_AARCH64_HEADLESS_EXE.is_file())
            else QEMU_AARCH64_EXE
        )

        if qemu_profile == "virt_lowmem":
            machine_type = "virt"
            feature_flags = (
                "-WindowsHypervisorPlatform,-Vulkan,-VirtioSndCard,-VirtconsoleLogcat,"
                "-VirtioWifi,-VirtioVsockPipe,-VirtioInput,-VirtioGpuNativeSync,"
                "-VirtioMouse,-VirtioTablet,-VirtioDualModeMouse"
            )
            no_audio_flag = True
        else:
            machine_type = "virt"
            feature_flags = "-WindowsHypervisorPlatform,-Vulkan,-VirtioVsockPipe,-VirtioInput"
            no_audio_flag = False

        dns_server = str(attempt_cfg.get("dns_server", "8.8.8.8,1.1.1.1")).strip() or "8.8.8.8,1.1.1.1"
        cmd = [
            str(qemu_bin),
            "-avd", "PixelOS17",
            "-sysdir", str(ROM_DATA_DIR),
            "-kernel", str(ROM_DATA_DIR / "kernel-ranchu"),
            "-ramdisk", str(ramdisk_path),
            "-system", str(ROM_DATA_DIR / "system.img"),
            "-vendor", str(ROM_DATA_DIR / "vendor.img"),
        ]
        if enc_key_path.is_file():
            cmd.extend(["-encryption-key", str(enc_key_path)])
        cmd.extend(["-data", str(ROM_DATA_DIR / "userdata.img")])
        if cache_img_path.is_file():
            cmd.extend(["-cache", str(cache_img_path)])
        else:
            cmd.append("-no-cache")
        cmd.extend([
            "-cores", str(attempt_cfg["cpu_cores"]),
            "-memory", str(attempt_cfg["ram_mb"]),
            "-gpu", gpu_backend,
            "-accel", "off",
            "-feature", feature_flags,
            "-dns-server", dns_server,
            "-no-snapshot",
            "-no-snapshot-save",
            "-no-snapshot-load",
            "-show-kernel",
        ])
        if verbose_kmsg:
            cmd.append("-verbose")
        if selinux_permissive:
            cmd.extend(["-selinux", "permissive"])
        if no_audio_flag:
            cmd.append("-no-audio")
        if not show_boot_anim:
            cmd.append("-no-boot-anim")
        if not show_qemu_window:
            cmd.append("-no-window")
        if preset != "Native / Default":
            cmd.extend(["-skin", f"{w}x{h}"])
        cmd.extend(["-qemu", "-machine", f"type={machine_type}"])
        if cpu_max:
            cmd.extend(["-cpu", "max"])
        cmd.extend(["-accel", f"tcg,thread={tcg_mode}", "-no-reboot"])

        self._log(
            f"[{attempt_label}] Khởi chạy {qemu_bin.name} (API {api_level}, {attempt_cfg['cpu_cores']} nhân, {attempt_cfg['ram_mb']} MB, "
            f"ramdisk={ramdisk_path.name}, machine={machine_type}, cpu={'max' if cpu_max else 'cortex-a57'}, "
            f"tcg={tcg_mode}, gpu={gpu_backend}, profile={qemu_profile}, "
            f"selinux={'permissive' if selinux_permissive else 'enforcing'})"
        )
        boot_log_path = DATA_DIR / f"boot_{attempt_label.lower()}.log"
        recent_lines: deque[str] = deque(maxlen=150)
        last_milestone = {"line": ""}
        fatal_err = {"msg": ""}
        fatal_event = threading.Event()
        stage_ts: dict[str, float | None] = {
            "audit_1403": None,
            "second_stage": None,
            "early_init_trace": None,
            "last_kmsg_output": None,
        }

        self.emulator_proc = subprocess.Popen(
            cmd,
            cwd=str(EMULATOR_DIR),
            env=env,
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )
        self.job_guard.assign(self.emulator_proc)

        def _drain_emu_output(proc: subprocess.Popen) -> None:
            kmsg_ts_re = re.compile(r"^\s*(?:\[QEMU\]\s*)?\[\s*\d+\.\d+\]")
            keywords = (
                "fatal", "panic", "error", "warning |", "linux version",
                "first_stage", "first stage", "second stage", "second_stage",
                "pixelos-vm:", "kernelsu", "ksuinit", "init:",
                "kernel command line", "freeing unused", "ueventd",
                "selinux", "secilc", "avc:", "apexd", "bootanim", "adbd", "mounted",
                "androidboot", "bootconfig", "zygote", "servicemanager", "hwservicemanager",
                "surfaceflinger", "system_server", "vold", "keystore", "logd",
                "restorecon", "mount_all", "userdata", "failed to mount",
                "el0_da", "el0_undef", "sigsegv", "segmentation fault", "tombstone",
                "audit: type=1403", "failed to read vbmeta", "realpath failed",
                "unable to open selinux policy", "failed to allocate", "gmem.c",
            )
            verbose_stream_markers = (
                "init:", "first stage", "first_stage", "second stage", "second_stage",
                "pixelos-vm:", "kernelsu", "ksuinit", "avc:", "kernel command line",
                "freeing unused", "ueventd", "selinux", "secilc", "apexd", "bootanim",
                "adbd", "zygote", "servicemanager", "hwservicemanager", "surfaceflinger",
                "system_server", "vold", "keystore", "logd", "restorecon", "mount_all",
                "failed to mount", "androidboot", "bootconfig", "audit: type=1403",
                "failed to read vbmeta", "realpath failed", "unable to open selinux policy",
                "el0_da", "el0_undef", "attempted to kill init", "sigsegv", "tombstone",
                "failed to allocate", "gmem.c",
            )
            fatal_patterns = (
                "pci bus not available",
                "unsupported machine type",
                "invalid machine type",
                "kernel panic - not syncing",
                "fatal |",
                "failed to allocate",
                "gmem.c:",
                "out of memory",
            )
            panic_trigger_patterns = (
                "internal error:",
                "unable to handle kernel",
                "oops - cfi",
                "kernel panic",
                "attempted to kill init",
                "el0_da",
                "el0_undef",
            )
            panic_capture_left = 0
            panic_summary = ""
            try:
                with open(boot_log_path, "w", encoding="utf-8", errors="replace") as lf:
                    if proc.stdout is None:
                        return
                    for raw_line in proc.stdout:
                        line = raw_line.rstrip("\r\n")
                        lf.write(line + "\n")
                        lf.flush()
                        if not line.strip():
                            continue
                        recent_lines.append(line)
                        low = line.lower()
                        is_kmsg_line = bool(kmsg_ts_re.match(line))

                        if is_kmsg_line or "init:" in low or "pixelos-vm:" in low or "avc:" in low:
                            stage_ts["last_kmsg_output"] = time.monotonic()

                        if ("audit: type=1403" in low or "loading selinux policy" in low) and stage_ts["audit_1403"] is None:
                            stage_ts["audit_1403"] = time.monotonic()
                        if "pixelos-vm: second_stage" in low:
                            now_ts = time.monotonic()
                            if stage_ts["early_init_trace"] is None:
                                stage_ts["early_init_trace"] = now_ts
                            stage_ts["second_stage"] = now_ts
                        elif (
                            "second stage started" in low
                            or "init second stage" in low
                            or "adbd" in low
                            or "servicemanager" in low
                            or "zygote" in low
                            or "vold" in low
                            or "surfaceflinger" in low
                        ):
                            stage_ts["second_stage"] = time.monotonic()

                        if any(p in low for p in panic_trigger_patterns):
                            self._log(f"[QEMU] {line[:180]}")
                            if not panic_summary or "kernel panic" in low or "attempted to kill init" in low:
                                panic_summary = line[:220]
                            if panic_capture_left == 0:
                                panic_capture_left = 40
                        elif panic_capture_left > 0:
                            panic_capture_left -= 1
                            self._log(f"[QEMU] {line[:180]}")
                            if panic_capture_left == 0 and not fatal_event.is_set():
                                fatal_err["msg"] = fatal_err["msg"] or panic_summary or line[:220]
                                fatal_event.set()
                        if any(p in low for p in fatal_patterns) and not fatal_event.is_set():
                            if not fatal_err["msg"] or "kernel panic" in low or "failed to allocate" in low:
                                fatal_err["msg"] = line[:220]
                            if "kernel panic" not in low:
                                fatal_event.set()
                        if is_kmsg_line or any(k in low for k in keywords):
                            if not ("androidboot." in low and not is_kmsg_line):
                                last_milestone["line"] = line[:140]
                            should_stream = any(
                                k in low
                                for k in (
                                    "fatal", "panic", "error", "first_stage", "second stage",
                                    "second_stage", "pixelos-vm:", "kernelsu", "ksuinit",
                                    "adbd", "avc:", "audit: type=1403", "failed to read vbmeta",
                                    "realpath failed", "failed to allocate", "gmem.c",
                                )
                            )
                            if verbose_kmsg and (is_kmsg_line or any(m in low for m in verbose_stream_markers)):
                                should_stream = True
                            if (
                                should_stream
                                and panic_capture_left == 0
                                and not any(p in low for p in panic_trigger_patterns)
                            ):
                                self._log(f"[QEMU] {line[:180]}")
                        if "kernel panic - not syncing" in low and not fatal_event.is_set():
                            def _delayed_fatal(msg: str = line[:220]) -> None:
                                time.sleep(0.8)
                                if not fatal_event.is_set():
                                    fatal_err["msg"] = fatal_err["msg"] or msg
                                    fatal_event.set()
                            threading.Thread(target=_delayed_fatal, daemon=True).start()
            except Exception:
                pass

        threading.Thread(target=_drain_emu_output, args=(self.emulator_proc,), daemon=True).start()

        adb_ready = False
        cpu_hist: deque[tuple[float, float]] = deque(maxlen=int(CPU_WINDOW_S // 5) + 1)
        for tick in range(ADB_WAIT_S):
            if self.stop_requested.is_set():
                return "stopped"

            t_1403 = stage_ts["audit_1403"]
            if t_1403 is not None and stage_ts["second_stage"] is None:
                now_mono = time.monotonic()
                elapsed_1403 = now_mono - t_1403
                last_out = stage_ts["last_kmsg_output"]
                quiet_secs = (now_mono - last_out) if last_out is not None else elapsed_1403
                if tick % 5 == 0:
                    cpu_now = process_cpu_seconds(self.emulator_proc)
                    if cpu_now is not None:
                        cpu_hist.append((now_mono, cpu_now))
                cpu_delta = None
                if len(cpu_hist) >= cpu_hist.maxlen and cpu_hist[-1][0] - cpu_hist[0][0] >= CPU_WINDOW_S - 6:
                    cpu_delta = cpu_hist[-1][1] - cpu_hist[0][1]
                verdict = classify_stall(elapsed_1403, quiet_secs, cpu_delta)
                if verdict is not None:
                    cpu_txt = "không đo được" if cpu_delta is None else f"+{cpu_delta:.1f}s CPU/{int(CPU_WINDOW_S)}s"
                    trace = "có" if stage_ts["early_init_trace"] is not None else "KHÔNG có"
                    if verdict == IDLE:
                        raise RuntimeError(
                            f"STALL_AFTER_1403: {int(elapsed_1403)}s sau 'audit: type=1403' init second_stage chưa chạy; "
                            f"QEMU rảnh (CPU {cpu_txt}, im lặng {int(quiet_secs)}s) => guest bị chặn/deadlock, KHÔNG phải chậm. "
                            f"Dấu vết 'pixelos-vm: second_stage': {trace}."
                        )
                    raise RuntimeError(
                        f"STALL_AFTER_1403: quá {int(BUSY_HARD_LIMIT)}s sau 'audit: type=1403' dù QEMU còn chạy (CPU {cpu_txt}); "
                        "guest chậm bất thường trên TCG."
                    )

            if fatal_event.is_set():
                time.sleep(0.4)
                tail = " | ".join(list(recent_lines)[-20:])
                tail_low = (fatal_err["msg"] + " " + tail).lower()
                hint = ""
                if "failed to allocate" in tail_low or "gmem.c" in tail_low or "out of memory" in tail_low:
                    hint = (
                        " | Gợi ý: Máy chủ Windows 8GB thiếu commit RAM cho QEMU/netsimd. "
                        "Hãy dùng 2-3 nhân, 2048-2560 MB RAM hoặc hồ sơ 'Virt Tối Giản'."
                    )
                elif "secilc" in tail_low or "unable to open selinux policy" in tail_low:
                    hint = (
                        " | Gợi ý: /system/bin/secilc trên GSI lỗi SIGSEGV khi tự compile SEPolicy. "
                        "Hãy rebuild bản portable mới nhất (CI đã precompile sẵn precompiled_sepolicy + đồng bộ .sha256)."
                    )
                elif "vbmeta" in tail_low or "/dev/block/by-name/super" in tail_low:
                    hint = (
                        " | Gợi ý: init không thấy phân vùng vbmeta/super do lệch slot virtio_mmio "
                        "(androidboot.boot_devices). Kiểm tra avd/PixelOS17.avd/encryptionkey.img."
                    )
                elif "attempted to kill init" in tail_low or "el0_da" in tail_low or "el0_undef" in tail_low:
                    hint = (
                        " | Gợi ý: init userspace crash (EL0). Hãy giữ 'Virt Chuẩn', TCG Single-Thread, "
                        "SELinux Permissive, hoặc kiểm tra log Stock vs KernelSU."
                    )
                elif use_ksu and ("panic" in tail_low or "cfi" in tail_low):
                    hint = " | Gợi ý: Lỗi kernel/CFI với LKM hiện tại; hãy thử 'Boot Thường (Stock / No-KSU)' để đối chiếu."
                raise RuntimeError(f"QEMU lỗi khởi động: {fatal_err['msg']}{hint}")
            if self.emulator_proc.poll() is not None:
                tail = " | ".join(list(recent_lines)[-8:])
                raise RuntimeError(f"Emulator thoát sớm (code={self.emulator_proc.returncode}): {tail[-400:]}")
            serial, saw_offline = self._detect_emulator_serial()
            if serial:
                self.active_adb_serial = serial
                adb_ready = True
                break
            if saw_offline and stage_ts["second_stage"] is None:
                stage_ts["second_stage"] = time.monotonic()
                self._log("[BOOT] Đã phát hiện emulator ADB offline — second_stage init và adbd đã khởi chạy.")
            if tick > 0 and tick % 20 == 0:
                if saw_offline:
                    try:
                        self._run_adb(["reconnect", "offline"], timeout=5, use_serial=False)
                    except Exception:
                        pass
                hint = f" | {last_milestone['line']}" if last_milestone["line"] else ""
                self._log(f"[BOOT] Đang chờ ADB ({tick}s/{ADB_WAIT_S}s)...{hint}")
            time.sleep(1.0)

        if not adb_ready:
            tail = " | ".join(list(recent_lines)[-6:])
            raise RuntimeError(
                f"Hết thời gian chờ ADB nhận diện thiết bị ảo ({ADB_WAIT_S}s). Xem {boot_log_path}. Log cuối: {tail[-320:]}"
            )

        self._set_state("starting_services", "TRẠNG THÁI: ĐANG KHỞI ĐỘNG ANDROID SERVICES...", "#38BDF8")
        self._log(f"ADB đã kết nối ({self.active_adb_serial}). Đang chờ sys.boot_completed=1...")

        seen_logcat: deque[str] = deque(maxlen=200)
        booted = False
        for tick in range(int(BOOT_COMPLETE_WAIT_S / 1.5)):
            if self.stop_requested.is_set() or (self.emulator_proc and self.emulator_proc.poll() is not None):
                return "stopped"
            res = self._run_adb(["shell", "getprop", "sys.boot_completed"], timeout=6)
            if res.returncode == 0 and res.stdout.strip() == "1":
                booted = True
                break
            if verbose_kmsg and tick % 8 == 0:
                try:
                    lc = self._run_adb(
                        ["logcat", "-d", "-b", "main,system,crash", "-t", "20", "*:E"],
                        timeout=6,
                    )
                    if lc.returncode == 0 and lc.stdout:
                        new_lines = [
                            ln.strip()
                            for ln in lc.stdout.splitlines()
                            if ln.strip() and not ln.startswith("---------") and ln.strip() not in seen_logcat
                        ]
                        for ln in new_lines[-4:]:
                            seen_logcat.append(ln)
                            self._log(f"[LOGCAT] {ln[:180]}")
                except Exception:
                    pass
            if tick > 0 and tick % 20 == 0:
                self._log(f"[BOOT] Đang khởi động Android ART/SystemServer ({int(tick * 1.5)}s)...")
            time.sleep(1.5)

        if not booted:
            raise RuntimeError(f"Android không hoàn tất boot trong thời gian quy định ({BOOT_COMPLETE_WAIT_S}s).")

        elapsed = time.monotonic() - (self.boot_start_time or time.monotonic())
        self._log(f"Boot hoàn tất sau {elapsed:.1f} giây!")
        self._set_state("ready", f"TRẠNG THÁI: SẴN SÀNG ({elapsed:.1f}s)", "#22C55E")

        # Execute Post-Boot Automations
        if pending_expand:
            self._perform_online_userdata_resize()

        if use_ksu:
            if KSU_APK.is_file():
                pm_check = self._run_adb(["shell", "pm", "path", "me.weishu.kernelsu"], timeout=10)
                if "package:" not in pm_check.stdout:
                    self._log("Đang cài đặt KernelSU Manager (tools/apk/KernelSU.apk)...")
                    inst = self._run_adb(["install", "-r", "-d", str(KSU_APK)], timeout=60)
                    self._log("Cài KernelSU.apk: " + ("Thành công" if inst.returncode == 0 else inst.stderr.strip()))
            su_res = self._run_adb(["shell", "su", "-c", "id"], timeout=8)
            if su_res.returncode == 0 and "uid=0" in (su_res.stdout or ""):
                self._log(f"[KernelSU] Root LKM hoạt động chuẩn: {su_res.stdout.strip()}")
            else:
                self._log("[KernelSU] Đã nạp LKM; hãy mở KernelSU Manager trong VM để cấp quyền root cho ADB shell khi cần.")

        if preset != "Native / Default":
            self._run_adb(["shell", "wm", "size", f"{w}x{h}"], timeout=10)
            self._run_adb(["shell", "wm", "density", str(dpi)], timeout=10)
            self._log(f"Đã áp dụng độ phân giải {w}x{h} @ {dpi} DPI.")

        if attempt_cfg.get("ui_boost", True):
            self._apply_ui_boost()

        if attempt_cfg.get("auto_scrcpy", True):
            self._launch_scrcpy_worker()

        return "ready"

    @staticmethod
    def _is_aggressive(cfg: dict) -> bool:
        return (
            cfg.get("tcg_mode") == "multi"
            or bool(cfg.get("cpu_max"))
            or cfg.get("gpu_backend") in HW_GPU_BACKENDS
        )

    @staticmethod
    def _conservative(cfg: dict) -> dict:
        safe = dict(cfg)
        safe.update(tcg_mode="single", cpu_max=False, gpu_backend=GPU_SOFTWARE, qemu_profile="virt_compat")
        return safe

    def _stall_ladder(
        self,
        exc: Exception,
        ramdisk_path: Path,
        use_ksu: bool,
        primary_cfg: dict,
        preset: str,
        w: int,
        h: int,
        dpi: int,
    ) -> tuple[bool, Exception]:
        """Stall after 'audit: type=1403': re-boot changing exactly ONE variable per step.

        1. KernelSU loaded -> same config with the Stock ramdisk (isolates KernelSU).
        2. Accelerated config (TCG multi / -cpu max / hardware GPU) -> conservative config
           (isolates the speed options this launcher enables by default).
        Returns (True, exc) when a step booted (and the culprit is saved to config), else (False, last_exc).
        """
        stock = ROM_DATA_DIR / "ramdisk_stock.img"
        steps: list[tuple[str, Path, bool, dict, str]] = []
        base_rd, base_ksu = ramdisk_path, use_ksu
        if use_ksu and stock.is_file():
            steps.append(("AB-STOCK", stock, False, dict(primary_cfg), "ramdisk"))
            base_rd, base_ksu = stock, False
        if self._is_aggressive(primary_cfg):
            steps.append(("AB-SAFE-CFG", base_rd, base_ksu, self._conservative(primary_cfg), "cfg"))

        self._log(f"[A/B] {exc}")
        tested_ramdisk = False
        for label, rd, ksu, cfg, changed in steps:
            what = "ramdisk KernelSU -> Stock" if changed == "ramdisk" else "cấu hình tăng tốc -> an toàn (TCG single, SwiftShader)"
            self._log(f"[A/B] Bước {label}: chỉ đổi {what} để cô lập nguyên nhân...")
            self.boot_start_time = time.monotonic()
            self._set_state("booting_kernel", f"TRẠNG THÁI: A/B - {label}...", "#F59E0B")
            time.sleep(1.5)
            try:
                self._run_vm_attempt(rd, ksu, False, preset, w, h, dpi, cfg, label)
            except Exception as step_exc:
                if self.emulator_proc and self.emulator_proc.poll() is None:
                    kill_process_tree(self.emulator_proc.pid)
                    self.emulator_proc = None
                exc = step_exc
                tested_ramdisk = tested_ramdisk or changed == "ramdisk"
                continue
            if changed == "ramdisk":
                self.cfg["root_mode"] = "stock"
                self._log(
                    "[A/B] KẾT LUẬN: Stock boot được, KernelSU làm treo init. Đã đặt Chế độ Root = Stock "
                    "(chọn lại 'KernelSU' trong UI chỉ khi đã có bản LKM mới)."
                )
            else:
                for key in ("tcg_mode", "cpu_max", "gpu_backend"):
                    self.cfg[key] = cfg[key]
                self._log(
                    "[A/B] KẾT LUẬN: cấu hình tăng tốc (TCG multi / -cpu max / GPU phần cứng) làm treo; "
                    "cấu hình an toàn boot được. Đã lưu TCG single + SwiftShader. Thử bật lại từng mục sau khi boot ổn định."
                )
            save_config(self.cfg)
            return True, exc

        if tested_ramdisk:
            self._log(
                "[A/B] KẾT LUẬN: Stock cũng treo đúng chỗ cũ => KernelSU KHÔNG phải nguyên nhân. "
                "Nghi vấn còn lại: SELinux precompiled_sepolicy tự dựng, restorecon/exec init, hoặc "
                "system.img thiếu system_ext/product. Gửi data/boot_primary.log và các file boot_ab-*.log."
            )
        elif base_ksu:
            self._log(
                "[A/B] Không có rom_data/ramdisk_stock.img nên không loại trừ được KernelSU. "
                "Hãy dựng lại bundle (cần cả ramdisk_stock.img) rồi chạy lại."
            )
        else:
            self._log(
                "[A/B] KẾT LUẬN: đã boot không-KernelSU với cấu hình an toàn mà vẫn treo sau 1403 => lỗi nằm ở "
                "SELinux/init/system image, không phải KernelSU, TCG hay GPU. Bỏ qua các fallback giảm cấu hình (vô ích)."
            )
        return False, exc

    def _vm_worker(
        self,
        ramdisk_path: Path,
        use_ksu: bool,
        pending_expand: bool,
        preset: str,
        w: int,
        h: int,
        dpi: int,
    ) -> None:
        primary_cfg = dict(self.cfg)
        try:
            self._run_vm_attempt(
                ramdisk_path, use_ksu, pending_expand, preset, w, h, dpi, primary_cfg, "PRIMARY"
            )
            return
        except Exception as exc:
            if self.emulator_proc and self.emulator_proc.poll() is None:
                kill_process_tree(self.emulator_proc.pid)
                self.emulator_proc = None

            auto_fallback = bool(self.cfg.get("auto_fallback", True)) and not self.stop_requested.is_set()

            stalled = str(exc).startswith("STALL_AFTER_1403")
            if auto_fallback and stalled:
                handled, exc = self._stall_ladder(exc, ramdisk_path, use_ksu, primary_cfg, preset, w, h, dpi)
                if handled:
                    return
                auto_fallback = False  # same stall again; lowmem/virt retries cannot change the outcome

            is_already_lowmem = (
                primary_cfg.get("qemu_profile") == "virt_lowmem"
                and int(primary_cfg.get("cpu_cores", 3)) <= 2
                and int(primary_cfg.get("ram_mb", 2560)) <= 2048
                and primary_cfg.get("tcg_mode", "single") == "single"
                and not bool(primary_cfg.get("cpu_max", False))
                and primary_cfg.get("gpu_backend") not in HW_GPU_BACKENDS
            )

            if auto_fallback and not is_already_lowmem:
                self._log(f"[AUTO-FALLBACK] Phát hiện lỗi/treo ({exc}). Đang dọn dẹp và thử lại tự động trên Virt...")
                fallback_cfg = dict(primary_cfg)
                fallback_cfg["tcg_mode"] = "single"
                fallback_cfg["cpu_max"] = False
                if primary_cfg.get("gpu_backend") in HW_GPU_BACKENDS:
                    fallback_cfg["gpu_backend"] = GPU_SOFTWARE
                    self._log("[AUTO-FALLBACK] Hoàn nguyên GPU về SwiftShader (loại trừ lỗi khởi tạo GPU phần cứng).")
                exc_low = str(exc).lower()
                is_oom = any(
                    tok in exc_low
                    for tok in ("failed to allocate", "gmem.c", "3221226505", "0xc0000409", "out of memory")
                )

                # Retry virt keeping user's selected KSU/Stock ramdisk first; step down cores/RAM on OOM or single-thread failures
                # A hardware-GPU failure is fixed by the GPU revert above; dropping to lowmem would also mute audio.
                if (
                    is_oom
                    or (primary_cfg.get("tcg_mode", "single") == "single" and primary_cfg.get("gpu_backend") not in HW_GPU_BACKENDS)
                ):
                    fallback_cfg["qemu_profile"] = "virt_lowmem"
                    fallback_cfg["cpu_cores"] = min(2, int(primary_cfg.get("cpu_cores", 3)))
                    fallback_cfg["ram_mb"] = min(2048, int(primary_cfg.get("ram_mb", 2560)))
                    self._log(
                        f"[AUTO-FALLBACK] Giữ nguyên ramdisk ({ramdisk_path.name}), hạ xuống Virt Tối Giản "
                        f"({fallback_cfg['cpu_cores']} nhân / {fallback_cfg['ram_mb']} MB, tắt âm thanh & WiFi) để tránh OOM."
                    )
                else:
                    fallback_cfg["qemu_profile"] = "virt_compat"
                    self._log(
                        f"[AUTO-FALLBACK] Giữ nguyên ramdisk ({ramdisk_path.name}), chuyển về Virt Chuẩn Single-Thread (tắt -cpu max / tcg=multi)."
                    )

                self.boot_start_time = time.monotonic()
                self._set_state("booting_kernel", "TRẠNG THÁI: FALLBACK VIRT SAFE MODE...", "#F59E0B")
                time.sleep(1.5)
                try:
                    self._run_vm_attempt(
                        ramdisk_path,
                        use_ksu,
                        pending_expand,
                        preset,
                        w,
                        h,
                        dpi,
                        fallback_cfg,
                        "SAFE-FALLBACK",
                    )
                    return
                except Exception as fb_exc:
                    if self.emulator_proc and self.emulator_proc.poll() is None:
                        kill_process_tree(self.emulator_proc.pid)
                        self.emulator_proc = None
                    exc = fb_exc

            self._log(f"[LỖI VM] {exc}")
            self._log(f"[LỖI VM] Log từng lần thử: {DATA_DIR}\\boot_primary.log, boot_ab-stock.log, boot_safe-fallback.log")
            self._set_state("error", "TRẠNG THÁI: LỖI KHỞI CHẠY", "#EF4444")
            self.ui_queue.put(("btn_state", ("Khởi Chạy VM", "#2563EB", "#1D4ED8")))

    def _apply_ui_boost(self) -> None:
        cmds = [
            ["shell", "settings", "put", "global", "window_animation_scale", "0.25"],
            ["shell", "settings", "put", "global", "transition_animation_scale", "0.25"],
            ["shell", "settings", "put", "global", "animator_duration_scale", "0.25"],
            ["shell", "settings", "put", "global", "disable_window_blurs", "1"],
            ["shell", "cmd", "power", "set-fixed-performance-mode-enabled", "true"],
            ["shell", "am", "kill-all"],
        ]
        for c in cmds:
            try:
                self._run_adb(c, timeout=8)
            except Exception:
                pass
        self._log("[UI BOOST] Đã bật tối ưu cân bằng: anim 0.25x, tắt blur, fixed performance mode.")

    def _perform_online_userdata_resize(self) -> None:
        try:
            self._log("[STORAGE] Đang tìm block device của /data để chạy resize2fs...")
            df_res = self._run_adb(["shell", "df", "-P", "/data"], timeout=10)
            lines = [ln.strip() for ln in df_res.stdout.splitlines() if ln.strip()]
            dev_path = None
            for ln in lines[1:]:
                parts = ln.split()
                if parts and parts[0].startswith("/dev/"):
                    dev_path = parts[0]
                    break
            if not dev_path:
                raise RuntimeError(f"Không xác định được block device từ df /data: {df_res.stdout}")

            res = self._run_adb(["shell", "su", "-c", f"resize2fs {dev_path}"], timeout=90)
            if res.returncode == 0:
                if EXPAND_PENDING_FLAG.is_file():
                    EXPAND_PENDING_FLAG.unlink()
                self._log(f"[STORAGE] resize2fs {dev_path} thành công! Đã nhận đủ +10GB bảo toàn dữ liệu.")
                self.ui_queue.put(("userdata_refresh", None))
            else:
                self._log(f"[STORAGE] resize2fs thất bại (cần cấp quyền su cho shell hoặc kiểm tra root): {res.stderr.strip()}")
        except Exception as exc:
            self._log(f"[STORAGE] Lỗi mở rộng phân vùng /data: {exc}")

    def _update_scrcpy_audio_btn(self) -> None:
        if not hasattr(self, "btn_scrcpy_audio"):
            return
        muted = bool(self.cfg.get("scrcpy_no_audio", True))
        if muted:
            self.btn_scrcpy_audio.configure(
                text="Âm thanh Scrcpy: TẮT",
                fg_color="#475569",
                hover_color="#334155",
            )
        else:
            self.btn_scrcpy_audio.configure(
                text="Âm thanh Scrcpy: BẬT",
                fg_color="#059669",
                hover_color="#047857",
            )

    def _on_scrcpy_audio_switch(self) -> None:
        self._sync_ui_to_config()
        self._update_scrcpy_audio_btn()
        state_lbl = "TẮT (--no-audio)" if self.cfg.get("scrcpy_no_audio", True) else "BẬT"
        self._log(f"[SCRCPY] Đã chuyển âm thanh Scrcpy sang: {state_lbl}.")
        if self.scrcpy_proc and self.scrcpy_proc.poll() is None and self.vm_state == "ready":
            threading.Thread(target=self._restart_scrcpy_worker, daemon=True).start()

    def _toggle_scrcpy_audio_async(self) -> None:
        new_no_audio = not bool(self.cfg.get("scrcpy_no_audio", True))
        self.cfg["scrcpy_no_audio"] = new_no_audio
        self.no_audio_var.set(new_no_audio)
        save_config(self.cfg)
        self._update_scrcpy_audio_btn()
        state_lbl = "TẮT (--no-audio)" if new_no_audio else "BẬT (truyền qua Scrcpy)"
        self._log(f"[SCRCPY] Âm thanh Scrcpy -> {state_lbl}.")
        if self.scrcpy_proc and self.scrcpy_proc.poll() is None and self.vm_state == "ready":
            threading.Thread(target=self._restart_scrcpy_worker, daemon=True).start()

    def _restart_scrcpy_worker(self) -> None:
        proc = self.scrcpy_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                kill_process_tree(proc.pid)
        self.scrcpy_proc = None
        self._launch_scrcpy_worker()

    def _launch_scrcpy_async(self) -> None:
        threading.Thread(target=self._launch_scrcpy_worker, daemon=True).start()

    def _launch_scrcpy_worker(self) -> None:
        if not SCRCPY_EXE.is_file():
            self._log(f"[SCRCPY] Không tìm thấy {SCRCPY_EXE}. Hãy chạy workflow build-launcher hoặc chép tools/scrcpy/.")
            return
        if self.scrcpy_proc and self.scrcpy_proc.poll() is None:
            self._log("[SCRCPY] Cửa sổ Scrcpy đang chạy sẵn.")
            return

        env = os.environ.copy()
        env["ADB"] = str(ADB_EXE)
        cmd = [
            str(SCRCPY_EXE),
            f"--serial={self.active_adb_serial}",
            "--video-codec=h264",
            f"--max-fps={self.cfg.get('scrcpy_max_fps', 60)}",
            f"--video-bit-rate={self.cfg.get('scrcpy_bitrate', '8M')}",
            "--render-driver=direct3d",
            "--window-title=PixelOS 17 Portable (DX11)",
        ]
        no_audio = bool(self.cfg.get("scrcpy_no_audio", True))
        if no_audio:
            cmd.append("--no-audio")

        try:
            self.scrcpy_proc = subprocess.Popen(
                cmd,
                cwd=str(SCRCPY_EXE.parent),
                env=env,
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.job_guard.assign(self.scrcpy_proc)
            audio_tag = "Audio: OFF" if no_audio else "Audio: ON"
            self.ui_queue.put(("scrcpy_status", (f"Scrcpy: Đang kết nối (DX11 · {audio_tag})", "#22C55E")))
            self._log(f"Đã mở Scrcpy (--render-driver=direct3d --video-codec=h264, {audio_tag}).")
        except Exception as exc:
            self._log(f"[SCRCPY] Lỗi khởi chạy: {exc}")

    def _stop_vm_async(self) -> None:
        self.stop_requested.set()
        self._set_state("stopping", "TRẠNG THÁI: ĐANG DỪNG MÁY ẢO...", "#F59E0B")
        threading.Thread(target=self._stop_vm_worker, daemon=True).start()

    def _stop_vm_worker(self) -> None:
        for proc in (self.record_proc, self.scrcpy_proc):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    kill_process_tree(proc.pid)

        self.is_recording = False
        self.scrcpy_proc = None
        self.record_proc = None

        try:
            if ADB_EXE.is_file():
                self._run_adb(["emu", "kill"], timeout=6)
        except Exception:
            pass

        if self.emulator_proc:
            try:
                self.emulator_proc.wait(timeout=6)
            except Exception:
                kill_process_tree(self.emulator_proc.pid)
        self.emulator_proc = None

        if sys.platform == "win32":
            for exe_name in ("qemu-system-aarch64.exe", "qemu-system-aarch64-headless.exe"):
                if is_process_running_windows(exe_name):
                    subprocess.run(
                        ["taskkill", "/F", "/IM", exe_name],
                        creationflags=CREATE_NO_WINDOW,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

        self.boot_start_time = None
        self.ui_queue.put(("scrcpy_status", ("Scrcpy: Chưa kết nối", "#94A3B8")))
        self.ui_queue.put(("btn_state", ("Khởi Chạy VM", "#2563EB", "#1D4ED8")))
        self._set_state("idle", "TRẠNG THÁI: SẴN SÀNG (IDLE)", "#94A3B8")
        self._log("Đã tắt máy ảo sạch sẽ (không còn tiến trình mồ côi).")

    def _start_watchdog_thread(self) -> None:
        def watch() -> None:
            while True:
                time.sleep(1.5)
                if not self.cfg.get("watchdog_enabled", True):
                    continue
                if self.vm_state in ("booting_kernel", "starting_services", "ready"):
                    if self.emulator_proc and self.emulator_proc.poll() is not None and not self.stop_requested.is_set():
                        self._log(f"[WATCHDOG] Cảnh báo: Emulator đã dừng đột ngột (code={self.emulator_proc.returncode}).")
                        self.boot_start_time = None
                        self.ui_queue.put(("btn_state", ("Khởi Chạy VM", "#2563EB", "#1D4ED8")))
                        self._set_state("error", "TRẠNG THÁI: CRASH DETECTED", "#EF4444")
                        self.ui_queue.put(("scrcpy_status", ("Scrcpy: Ngắt kết nối", "#EF4444")))
                if self.vm_state == "ready":
                    if self.scrcpy_proc and self.scrcpy_proc.poll() is not None:
                        self.ui_queue.put(("scrcpy_status", ("Scrcpy: Đã đóng cửa sổ", "#F59E0B")))
                        self.scrcpy_proc = None

        threading.Thread(target=watch, daemon=True).start()

    # --------------------------------------------------------------------------
    # Resolution, Screenshot & Screen Recording
    # --------------------------------------------------------------------------
    def _apply_resolution_live(self) -> None:
        try:
            w = max(320, int(self.width_entry.get().strip()))
            h = max(480, int(self.height_entry.get().strip()))
            dpi = max(120, int(self.dpi_entry.get().strip()))
        except ValueError:
            messagebox.showwarning("Sai định dạng", "Width, Height và DPI phải là số nguyên hợp lệ.")
            return

        self.cfg["resolution_preset"] = "Custom"
        self.cfg["custom_width"], self.cfg["custom_height"], self.cfg["custom_dpi"] = w, h, dpi
        self.res_menu.set("Custom")
        save_config(self.cfg)

        if self.vm_state == "ready":
            def run_apply() -> None:
                self._run_adb(["shell", "wm", "size", f"{w}x{h}"], timeout=10)
                self._run_adb(["shell", "wm", "density", str(dpi)], timeout=10)
                self._log(f"Đã cập nhật trực tiếp qua ADB: {w}x{h} @ {dpi} DPI.")

            threading.Thread(target=run_apply, daemon=True).start()
        else:
            self._log(f"Đã lưu cấu hình độ phân giải {w}x{h} @ {dpi} DPI cho lần boot tới.")

    def _reset_resolution_default(self) -> None:
        self.cfg["resolution_preset"] = "Native / Default"
        self.cfg["custom_width"], self.cfg["custom_height"], self.cfg["custom_dpi"] = 1080, 2400, 420
        self.res_menu.set("Native / Default")
        self._populate_res_entries(1080, 2400, 420)
        save_config(self.cfg)

        if self.vm_state == "ready":
            def run_reset() -> None:
                self._run_adb(["shell", "wm", "size", "reset"], timeout=10)
                self._run_adb(["shell", "wm", "density", "reset"], timeout=10)
                self._log("Đã reset độ phân giải & DPI về mặc định gốc của ROM.")

            threading.Thread(target=run_reset, daemon=True).start()
        else:
            self._log("Đã reset độ phân giải về Native / Default.")

    def _take_screenshot_async(self) -> None:
        def worker() -> None:
            try:
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                out_file = SCREENSHOT_DIR / f"pixelos_{time.strftime('%Y%m%d_%H%M%S')}.png"
                res = subprocess.run(
                    [str(ADB_EXE), "-s", self.active_adb_serial, "exec-out", "screencap", "-p"],
                    creationflags=CREATE_NO_WINDOW,
                    capture_output=True,
                    timeout=15,
                )
                if res.returncode == 0 and res.stdout.startswith(b"\x89PNG"):
                    out_file.write_bytes(res.stdout)
                    self._log(f"Đã lưu ảnh chụp màn hình: {out_file}")
                else:
                    self._log("Không thể chụp ảnh màn hình (kiểm tra máy ảo đã boot chưa).")
            except Exception as exc:
                self._log(f"Lỗi chụp ảnh: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_recording_async(self) -> None:
        if not self.is_recording:
            if not SCRCPY_EXE.is_file():
                self._log("Thiếu tools/scrcpy/scrcpy.exe để quay video.")
                return
            RECORDING_DIR.mkdir(parents=True, exist_ok=True)
            out_mp4 = RECORDING_DIR / f"rec_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
            env = os.environ.copy()
            env["ADB"] = str(ADB_EXE)
            try:
                self.record_proc = subprocess.Popen(
                    [
                        str(SCRCPY_EXE),
                        f"--serial={self.active_adb_serial}",
                        "--no-playback",
                        "--no-audio",
                        "--video-codec=h264",
                        f"--record={out_mp4}",
                    ],
                    cwd=str(SCRCPY_EXE.parent),
                    env=env,
                    creationflags=CREATE_NO_WINDOW,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.job_guard.assign(self.record_proc)
                self.is_recording = True
                self.btn_record.configure(text="Dừng Quay Video", fg_color="#DC2626", hover_color="#B91C1C")
                self._log(f"Đang quay video màn hình -> {out_mp4}")
            except Exception as exc:
                self._log(f"Lỗi quay video: {exc}")
        else:
            if self.record_proc and self.record_proc.poll() is None:
                self.record_proc.terminate()
            self.record_proc = None
            self.is_recording = False
            self.btn_record.configure(text="Quay Video (MP4)", fg_color="#475569", hover_color="#334155")
            self._log("Đã dừng quay video và đóng gói file MP4.")

    # --------------------------------------------------------------------------
    # Tab 2: Drag-and-Drop APK / APKS / XAPK Installer
    # --------------------------------------------------------------------------
    def _on_windnd_drop(self, raw_files: list[bytes]) -> None:
        paths: list[str] = []
        for item in raw_files:
            try:
                decoded = item.decode("utf-8")
            except UnicodeDecodeError:
                decoded = item.decode("mbcs", errors="replace")
            if Path(decoded).suffix.lower() in (".apk", ".apks", ".xapk"):
                paths.append(decoded)
        if paths:
            self.tabview.set("2. Cài Đặt APK (Kéo Thả)")
            self._enqueue_apks(paths)
        else:
            self._apk_log("Bỏ qua file không phải .apk / .apks / .xapk.")

    def _browse_apks(self) -> None:
        files = filedialog.askopenfilenames(
            title="Chọn file APK / APKS / XAPK",
            filetypes=[("Android Packages", "*.apk *.apks *.xapk"), ("All Files", "*.*")],
        )
        if files:
            self._enqueue_apks(list(files))

    def _clear_done_apks(self) -> None:
        self.apk_log_box.delete("1.0", "end")
        self.apk_progress.set(0)

    def _enqueue_apks(self, paths: list[str]) -> None:
        for p in paths:
            self.apk_queue_items.append({"path": p})
            self._apk_log(f"[HÀNG ĐỢI] {Path(p).name}")
        if not self.apk_installing:
            self.apk_installing = True
            threading.Thread(target=self._process_apk_queue, daemon=True).start()

    def _process_apk_queue(self) -> None:
        total = len(self.apk_queue_items)
        done = 0
        try:
            while self.apk_queue_items:
                item = self.apk_queue_items.pop(0)
                pkg_path = Path(item["path"])
                ext = pkg_path.suffix.lower()
                self._apk_log(f"Đang cài đặt: {pkg_path.name}...")

                try:
                    if ext == ".apk":
                        res = self._run_adb(["install", "-r", "-d", str(pkg_path)], timeout=180)
                    else:
                        # Extract split APKs from .apks or .xapk and run install-multiple
                        with tempfile.TemporaryDirectory(prefix="apk_bundle_") as tmpdir:
                            with zipfile.ZipFile(pkg_path, "r") as zf:
                                apk_entries = [
                                    m for m in zf.namelist()
                                    if m.lower().endswith(".apk") and not m.startswith("__MACOSX")
                                ]
                                if not apk_entries:
                                    raise RuntimeError("Không tìm thấy file .apk bên trong gói nén.")
                                extracted = []
                                for entry in apk_entries:
                                    out = Path(tmpdir) / Path(entry).name
                                    with zf.open(entry) as src, open(out, "wb") as dst:
                                        shutil.copyfileobj(src, dst)
                                    extracted.append(str(out))
                            res = self._run_adb(["install-multiple", "-r", "-d", *extracted], timeout=240)

                    if res.returncode == 0:
                        self._apk_log(f"[SUCCESS] {pkg_path.name} -> Đã cài thành công.")
                    else:
                        err = (res.stderr or res.stdout).strip()
                        self._apk_log(f"[FAILED] {pkg_path.name} -> {err}")
                except Exception as exc:
                    self._apk_log(f"[ERROR] {pkg_path.name} -> {exc}")

                done += 1
                total_now = max(total, done + len(self.apk_queue_items))
                self.ui_queue.put(("apk_progress", done / max(1, total_now)))
        finally:
            self.apk_installing = False

    # --------------------------------------------------------------------------
    # Tab 3: GSF ID, +10GB Sparse Userdata, and Dev Bonus Tweaks
    # --------------------------------------------------------------------------
    def _fetch_gsf_id_async(self) -> None:
        def worker() -> None:
            try:
                res = self._run_adb(
                    [
                        "shell",
                        "content",
                        "query",
                        "--uri",
                        "content://com.google.android.gsf.gservices",
                        "--projection",
                        "value",
                        "--where",
                        "name='android_id'",
                    ],
                    timeout=12,
                )
                m = re.search(r"value=(\d+)", res.stdout or "")
                if m:
                    gsf_id = m.group(1)
                    self.ui_queue.put(("gsf", gsf_id))
                    self._log(f"[GSF ID] Lấy thành công qua content query: {gsf_id}")
                    return

                # Fallback: stream gservices.db via root su and query with Python's built-in sqlite3
                db_res = subprocess.run(
                    [
                        str(ADB_EXE),
                        "-s",
                        self.active_adb_serial,
                        "exec-out",
                        "su",
                        "-c",
                        "cat /data/data/com.google.android.gsf/databases/gservices.db",
                    ],
                    creationflags=CREATE_NO_WINDOW,
                    capture_output=True,
                    timeout=15,
                )
                if db_res.returncode == 0 and db_res.stdout.startswith(b"SQLite format 3"):
                    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                        tf.write(db_res.stdout)
                        tmp_db = tf.name
                    try:
                        conn = sqlite3.connect(tmp_db)
                        row = conn.execute("SELECT value FROM main WHERE name='android_id'").fetchone()
                        conn.close()
                        if row and row[0]:
                            self.ui_queue.put(("gsf", str(row[0])))
                            self._log(f"[GSF ID] Lấy thành công từ gservices.db: {row[0]}")
                            return
                    finally:
                        os.remove(tmp_db)

                self._log("[GSF ID] Chưa có android_id (hãy mở Play Store/GSF hoặc kiểm tra quyền root).")
            except Exception as exc:
                self._log(f"[GSF ID] Lỗi truy vấn: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _copy_gsf_id(self) -> None:
        val = self.gsf_entry.get().strip()
        if not val:
            return
        self.clipboard_clear()
        self.clipboard_append(val)
        self._log(f"Đã copy GSF ID ({val}) vào Clipboard.")

    def _describe_userdata(self) -> str:
        ud = ROM_DATA_DIR / "userdata.img"
        if not ud.is_file():
            return "rom_data/userdata.img: Chưa tìm thấy"
        gb = ud.stat().st_size / (1024 ** 3)
        pending = " (Đang chờ resize2fs)" if EXPAND_PENDING_FLAG.is_file() else ""
        return f"Dung lượng ảo hiện tại: {gb:.2f} GB{pending}"

    def _expand_userdata_10gb(self) -> None:
        if (
            self.vm_state != "idle"
            or is_process_running_windows("qemu-system-aarch64.exe")
            or is_process_running_windows("qemu-system-aarch64-headless.exe")
        ):
            messagebox.showwarning(
                "Máy ảo đang chạy",
                "Vui lòng tắt hoàn toàn máy ảo trước khi mở rộng userdata.img!",
            )
            return

        ud = ROM_DATA_DIR / "userdata.img"
        if not ud.is_file():
            messagebox.showerror("Thiếu file", f"Không tìm thấy {ud}")
            return

        try:
            new_bytes = set_ntfs_sparse_and_extend(ud, 10 * (1024 ** 3))
            EXPAND_PENDING_FLAG.write_text(str(new_bytes), encoding="utf-8")
            self.userdata_info_label.configure(text=self._describe_userdata())
            self._log(
                f"[STORAGE] Đã nới rộng userdata.img dạng sparse lên {new_bytes / (1024**3):.2f} GB. Sẽ tự resize2fs ở lần boot kế tiếp!"
            )
            messagebox.showinfo(
                "Mở rộng thành công",
                f"userdata.img đã tăng thêm +10GB (tổng {new_bytes / (1024**3):.2f} GB).\n"
                "Lần boot tiếp theo, hệ thống sẽ tự chạy resize2fs bảo toàn dữ liệu.",
            )
        except Exception as exc:
            messagebox.showerror("Lỗi mở rộng bộ nhớ", str(exc))

    def _open_adb_shell_console(self) -> None:
        if not ADB_EXE.is_file():
            messagebox.showerror("Thiếu ADB", f"Không tìm thấy {ADB_EXE}")
            return
        try:
            subprocess.Popen(
                ["cmd.exe", "/k", str(ADB_EXE), "-s", self.active_adb_serial, "shell"],
                creationflags=CREATE_NEW_CONSOLE,
            )
        except Exception as exc:
            self._log(f"Lỗi mở ADB Shell: {exc}")

    def _push_file_to_download_async(self) -> None:
        files = filedialog.askopenfilenames(title="Chọn file gửi vào /sdcard/Download")
        if not files:
            return

        def worker() -> None:
            for fpath in files:
                p = Path(fpath)
                dest = f"/sdcard/Download/{p.name}"
                res = self._run_adb(["push", str(p), dest], timeout=180)
                if res.returncode == 0:
                    self._run_adb(
                        [
                            "shell",
                            "am",
                            "broadcast",
                            "-a",
                            "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                            "-d",
                            f"file://{dest}",
                        ],
                        timeout=10,
                    )
                    self._log(f"[PUSH] Đã gửi thành công: {dest}")
                else:
                    self._log(f"[PUSH] Thất bại ({p.name}): {res.stderr.strip()}")

        threading.Thread(target=worker, daemon=True).start()

    def _flush_vm_ram_async(self) -> None:
        def worker() -> None:
            try:
                self._run_adb(["shell", "am", "kill-all"], timeout=10)
                self._run_adb(["shell", "cmd", "package", "trim-caches", "128M"], timeout=15)
                self._run_adb(["shell", "su", "-c", "sync && echo 3 > /proc/sys/vm/drop_caches"], timeout=10)
                self._log("[RAM CLEAN] Đã dọn dẹp tiến trình nền, cache gói và kernel pagecache.")
            except Exception as exc:
                self._log(f"[RAM CLEAN] Lỗi: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_nav_bar_async(self) -> None:
        self.nav_gesture_mode = not self.nav_gesture_mode
        target_overlay = (
            "com.android.internal.systemui.navbar.gestural"
            if self.nav_gesture_mode
            else "com.android.internal.systemui.navbar.threebutton"
        )
        other_overlay = (
            "com.android.internal.systemui.navbar.threebutton"
            if self.nav_gesture_mode
            else "com.android.internal.systemui.navbar.gestural"
        )

        def worker() -> None:
            try:
                self._run_adb(["shell", "cmd", "overlay", "disable", other_overlay], timeout=10)
                self._run_adb(["shell", "cmd", "overlay", "enable", target_overlay], timeout=10)
                mode_name = "Cử chỉ toàn màn hình" if self.nav_gesture_mode else "3 nút truyền thống"
                self._log(f"[NAV] Đã chuyển thanh điều hướng sang: {mode_name}.")
            except Exception as exc:
                self._log(f"[NAV] Lỗi đổi thanh điều hướng: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    # --------------------------------------------------------------------------
    # Clean Shutdown
    # --------------------------------------------------------------------------
    def _on_app_close(self) -> None:
        if self.vm_state != "idle":
            if not messagebox.askyesno(
                "Xác nhận thoát",
                "Máy ảo đang chạy. Bạn có muốn dừng máy ảo và thoát an toàn không?",
            ):
                return

            def shutdown_and_exit() -> None:
                self._stop_vm_worker()
                self.after(0, self._finalize_exit)

            self._set_state("stopping", "TRẠNG THÁI: ĐANG ĐÓNG AN TOÀN...", "#F59E0B")
            threading.Thread(target=shutdown_and_exit, daemon=True).start()
            return
        self._finalize_exit()

    def _finalize_exit(self) -> None:
        self.job_guard.close()
        self.destroy()


if __name__ == "__main__":
    app = PixelOSLauncherApp()
    app.mainloop()
