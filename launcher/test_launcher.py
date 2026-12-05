"""Headless tests for the launcher: stall classification + _vm_worker A/B fallback flow.

No GUI, no emulator, no pytest. Run: python launcher/test_launcher.py
"""
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

# --- stub GUI deps so the module imports headless ---------------------------------
ctk = types.ModuleType("customtkinter")
ctk.CTk = type("CTk", (), {})
sys.modules["customtkinter"] = ctk
for name in ("tkinter", "tkinter.filedialog", "tkinter.messagebox", "windnd"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["tkinter"].filedialog = sys.modules["tkinter.filedialog"]
sys.modules["tkinter"].messagebox = sys.modules["tkinter.messagebox"]

sys.path.insert(0, str(Path(__file__).parent))
import pixelos_launcher as pl  # noqa: E402


# ---- classify_stall / process_cpu_seconds ------------------------------------------
IDLE, BUSY_TIMEOUT = pl.IDLE, pl.BUSY_TIMEOUT
classify_stall, process_cpu_seconds = pl.classify_stall, pl.process_cpu_seconds
# Too early: never a verdict, whatever the CPU says.
assert classify_stall(30, 30, 0.0) is None
assert classify_stall(119, 119, 0.0) is None

# Observed real case: idle CPU (~2 CPU-s/min), silent -> deadlock-like.
assert classify_stall(125, 70, 2.0) == IDLE
# Idle but output still trickling: wait until the force limit.
assert classify_stall(150, 10, 2.0) is None
assert classify_stall(240, 10, 2.0) == IDLE
# CPU unknown (non-Windows / handle error) behaves like idle rules.
assert classify_stall(130, 65, None) == IDLE
assert classify_stall(130, 10, None) is None

# Slow-but-working guest (full core, ~55 CPU-s/min) must NOT be killed early...
assert classify_stall(300, 120, 55.0) is None
assert classify_stall(899, 500, 55.0) is None
# ...but is given up on at the hard limit.
assert classify_stall(900, 500, 55.0) == BUSY_TIMEOUT

# Boundary: exactly at the busy threshold counts as busy.
assert classify_stall(300, 120, 8.0) is None
assert classify_stall(300, 120, 7.99) == IDLE

# Non-Windows hosts must not raise.
assert process_cpu_seconds(None) is None


# ---- _vm_worker A/B flow -------------------------------------------------------------
tmp = Path(tempfile.mkdtemp())
(tmp / "ramdisk_stock.img").write_bytes(b"x")
(tmp / "ramdisk_ksu.img").write_bytes(b"x")
pl.ROM_DATA_DIR = tmp
pl.save_config = lambda cfg: None
pl.time.sleep = lambda _s: None
pl.kill_process_tree = lambda _pid: None

STALL = RuntimeError("STALL_AFTER_1403: idle")


def make_app(cfg):
    app = pl.PixelOSLauncherApp.__new__(pl.PixelOSLauncherApp)
    app.cfg = dict(cfg)
    app.emulator_proc = None
    app.stop_requested = mock.Mock(is_set=lambda: False)
    app.boot_start_time = 0.0
    app.logs = []
    app._log = app.logs.append
    app._set_state = lambda *a, **k: None
    app.ui_queue = mock.Mock()
    return app


def run(cfg, use_ksu, behaviours):
    """behaviours: label -> exception to raise, or None for success."""
    app = make_app(cfg)
    calls = []

    def fake_attempt(ramdisk, ksu, pend, preset, w, h, dpi, acfg, label):
        calls.append((label, ramdisk.name, ksu))
        exc = behaviours.get(label)
        if exc is not None:
            raise exc
        return "ready"

    app._run_vm_attempt = fake_attempt
    ramdisk = tmp / ("ramdisk_ksu.img" if use_ksu else "ramdisk_stock.img")
    app._vm_worker(ramdisk, use_ksu, False, "Native / Default", 1080, 2400, 420)
    return app, calls


BASE = dict(pl.DEFAULT_CONFIG, auto_fallback=True)

# 1. KSU stalls, Stock boots -> exactly KSU then Stock, root_mode switched to stock.
app, calls = run(dict(BASE, root_mode="ksu"), True, {"PRIMARY": STALL})
assert calls == [("PRIMARY", "ramdisk_ksu.img", True), ("AB-STOCK", "ramdisk_stock.img", False)], calls
assert app.cfg["root_mode"] == "stock"
assert any("KernelSU làm treo init" in m for m in app.logs)

# 2. KSU stalls, Stock stalls too -> no pointless lowmem retries, verdict says KSU is innocent.
app, calls = run(dict(BASE, root_mode="ksu"), True, {"PRIMARY": STALL, "AB-STOCK": STALL})
assert [c[0] for c in calls] == ["PRIMARY", "AB-STOCK"], calls
assert any("KernelSU KHÔNG phải nguyên nhân" in m for m in app.logs)
assert any("[LỖI VM]" in m for m in app.logs)

# 3. Stock primary stalls -> no retries at all.
app, calls = run(dict(BASE, root_mode="stock"), False, {"PRIMARY": STALL})
assert [c[0] for c in calls] == ["PRIMARY"], calls

# 4. Non-stall failure (OOM) keeps the old low-memory fallback and keeps the user's ramdisk.
oom = RuntimeError("QEMU lỗi khởi động: failed to allocate 268435456 bytes")
app, calls = run(dict(BASE, root_mode="ksu"), True, {"PRIMARY": oom})
assert [c[0] for c in calls] == ["PRIMARY", "SAFE-FALLBACK"], calls
assert calls[1][1] == "ramdisk_ksu.img"

# 5. auto_fallback off -> single attempt even on stall.
app, calls = run(dict(BASE, root_mode="ksu", auto_fallback=False), True, {"PRIMARY": STALL})
assert [c[0] for c in calls] == ["PRIMARY"], calls

# 6. Default config now boots Stock first.
assert pl.DEFAULT_CONFIG["root_mode"] == "stock"

# 7. Accelerated config (Ryzen preset: multi + host GPU), KSU primary: change ONE variable per step.
AMD_CFG = dict(BASE, root_mode="ksu", tcg_mode="multi", gpu_backend="host", show_qemu_window=True)
app, calls = run(AMD_CFG, True, {"PRIMARY": STALL, "AB-STOCK": STALL})
assert [c[0] for c in calls] == ["PRIMARY", "AB-STOCK", "AB-SAFE-CFG"], calls
assert calls[1][1:] == ("ramdisk_stock.img", False)          # step 1: same cfg, Stock ramdisk
assert calls[2][1:] == ("ramdisk_stock.img", False)          # step 2: Stock + conservative cfg
assert app.cfg["tcg_mode"] == "single" and app.cfg["gpu_backend"] == "swiftshader"
assert app.cfg["root_mode"] == "ksu"                          # KernelSU was not the culprit here
assert any("cấu hình tăng tốc" in m and "KẾT LUẬN" in m for m in app.logs)

# 8. Stock primary with accelerated config stalls -> conservative retry saves the safe config.
app, calls = run(dict(AMD_CFG, root_mode="stock"), False, {"PRIMARY": STALL})
assert [c[0] for c in calls] == ["PRIMARY", "AB-SAFE-CFG"], calls
assert app.cfg["tcg_mode"] == "single" and app.cfg["gpu_backend"] == "swiftshader"

# 9. Everything stalls -> final error, no pointless low-memory retry afterwards.
app, calls = run(dict(AMD_CFG, root_mode="stock"), False, {"PRIMARY": STALL, "AB-SAFE-CFG": STALL})
assert [c[0] for c in calls] == ["PRIMARY", "AB-SAFE-CFG"], calls
assert any("không phải KernelSU, TCG hay GPU" in m for m in app.logs)

# 10. Non-stall failure with hardware GPU: fallback must drop back to SwiftShader.
seen = {}
app = make_app(dict(AMD_CFG, root_mode="stock"))


def capture(ramdisk, ksu, pend, preset, w, h, dpi, acfg, label):
    seen[label] = dict(acfg)
    if label == "PRIMARY":
        raise RuntimeError("QEMU lỗi khởi động: glinit failed")


app._run_vm_attempt = capture
app._vm_worker(tmp / "ramdisk_stock.img", False, False, "Native / Default", 1080, 2400, 420)
assert seen["SAFE-FALLBACK"]["gpu_backend"] == "swiftshader", seen
assert seen["SAFE-FALLBACK"]["tcg_mode"] == "single"

# 11. GPU-only failure (hardware GPU + TCG single, not OOM): revert GPU, keep virt_compat so audio stays on.
seen = {}
app = make_app(dict(AMD_CFG, root_mode="stock", tcg_mode="single", qemu_profile="virt_compat"))
app._run_vm_attempt = capture
app._vm_worker(tmp / "ramdisk_stock.img", False, False, "Native / Default", 1080, 2400, 420)
assert seen["SAFE-FALLBACK"]["gpu_backend"] == "swiftshader", seen["SAFE-FALLBACK"]
assert seen["SAFE-FALLBACK"]["qemu_profile"] == "virt_compat", seen["SAFE-FALLBACK"]["qemu_profile"]
assert seen["SAFE-FALLBACK"]["cpu_cores"] == seen["PRIMARY"]["cpu_cores"]

# 12. The QEMU command line actually built (Popen mocked): GPU/window/audio flags per host type.
LAST_ENV: dict = {}


class _Stop(Exception):
    pass


def build_cmd(cfg):
    got = {}

    def fake_popen(cmd, *a, **k):
        got["cmd"] = [str(c) for c in cmd]
        LAST_ENV.clear()
        LAST_ENV.update(k.get("env") or {})
        raise _Stop()

    app = make_app(cfg)
    app._run_adb = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")
    with mock.patch.object(pl.subprocess, "Popen", fake_popen):
        try:
            app._run_vm_attempt(tmp / "ramdisk_stock.img", False, False, "Native / Default", 1080, 2400, 420, dict(app.cfg), "PRIMARY")
        except _Stop:
            pass
    assert "cmd" in got, "never reached Popen"
    return got["cmd"], app.logs


def has_flag_pair(cmd, flag, val):
    return any(cmd[i] == flag and cmd[i + 1] == val for i in range(len(cmd) - 1))


# 12a. AMD preset: hardware GPU, windowed exe, TCG multi, audio NOT disabled (no -no-audio, VirtioSndCard untouched).
cmd, _ = build_cmd(dict(pl.DEFAULT_CONFIG, gpu_backend="host", show_qemu_window=True, tcg_mode="multi", qemu_profile="virt_compat"))
assert has_flag_pair(cmd, "-gpu", "host") and has_flag_pair(cmd, "-accel", "tcg,thread=multi")
assert "-no-window" not in cmd and "-no-audio" not in cmd
assert Path(cmd[0]).name == "qemu-system-aarch64.exe"
assert "VirtioSndCard" not in cmd[cmd.index("-feature") + 1]

# 12b. Hardware GPU with the window switched off: the window is forced back on (headless would silently use SwiftShader).
cmd, logs = build_cmd(dict(pl.DEFAULT_CONFIG, gpu_backend="host", show_qemu_window=False))
assert "-no-window" not in cmd and has_flag_pair(cmd, "-gpu", "host")
assert any("[GPU]" in m for m in logs)

# 12c. Old-Intel preset: software GPU, headless, audio still on.
cmd, _ = build_cmd(dict(pl.DEFAULT_CONFIG, gpu_backend="swiftshader", show_qemu_window=False))
assert "-no-window" in cmd and "-no-audio" not in cmd and has_flag_pair(cmd, "-gpu", "swiftshader")

# 12d. Only the explicit low-memory profile mutes the guest.
cmd, _ = build_cmd(dict(pl.DEFAULT_CONFIG, qemu_profile="virt_lowmem"))
assert "-no-audio" in cmd

# 13. No deprecated Emulator names are ever emitted (docs: deprecated since 34.2.14 / 36.4.9); old saved configs migrate.
assert pl.DEFAULT_CONFIG["gpu_backend"] == "swiftshader"
for old_val, new_val in (("swiftshader_indirect", "swiftshader"), ("angle_indirect", "host"), ("swangle_indirect", "swiftshader"), ("bogus", "swiftshader")):
    cfg_path = tmp / "config.json"
    cfg_path.write_text('{"gpu_backend": "%s"}' % old_val, encoding="utf-8")
    pl.CONFIG_PATH = cfg_path
    assert pl.load_config()["gpu_backend"] == new_val, (old_val, pl.load_config()["gpu_backend"])
cfg_path.write_text('{"qemu_profile": "ranchu_legacy"}', encoding="utf-8")
assert pl.load_config()["qemu_profile"] == "virt_compat"  # Ranchu never worked on Emulator 37 (no PCI bus)
pl.CONFIG_PATH = tmp / "missing.json"
cmd, _ = build_cmd(dict(pl.DEFAULT_CONFIG, gpu_backend="host", show_qemu_window=True))
assert not any("_indirect" in c for c in cmd), cmd
cmd, _ = build_cmd(dict(pl.DEFAULT_CONFIG, qemu_profile="ranchu_legacy"))  # stale in-memory value must still boot as virt
assert has_flag_pair(cmd, "-qemu", "-machine") and "type=virt" in cmd

# 14. Environment: current SDK variables next to the legacy ones (ANDROID_SDK_ROOT is deprecated, ANDROID_HOME replaces it).
build_cmd(dict(pl.DEFAULT_CONFIG))
assert LAST_ENV["ANDROID_HOME"] == LAST_ENV["ANDROID_SDK_ROOT"]
assert LAST_ENV["ANDROID_USER_HOME"] == LAST_ENV["ANDROID_EMULATOR_HOME"]

# 15. Shipped scripts/workflows never request deprecated GPU modes or the --angle alias.
ROOT = Path(__file__).resolve().parent.parent
for rel in ("portable/Start_PixelOS17.bat", ".github/workflows/build-portable-vm.yml", ".github/workflows/build-launcher.yml"):
    text = (ROOT / rel).read_text(encoding="utf-8")
    for dead in ("swiftshader_indirect", "angle_indirect", "swangle_indirect", '"--angle"'):
        assert dead not in text, (rel, dead)
bat = (ROOT / "portable/Start_PixelOS17.bat").read_text(encoding="utf-8")
assert 'set "ANDROID_HOME=%VM_ROOT%"' in bat and 'set "ANDROID_USER_HOME=' in bat

# ---- host detection / preset --------------------------------------------------------
RYZEN = pl.parse_host_probe(
    "CPU|AMD Ryzen 3 2200G with Radeon Vega Graphics\nGPU|AMD Radeon(TM) Vega 8 Graphics\nRAM|16000000000\n"
)
RYZEN["threads"] = 4
preset, note = pl.choose_host_preset(RYZEN)
assert preset == {
    "cpu_cores": 3, "tcg_mode": "multi", "gpu_backend": "host", "show_qemu_window": True,
    "auto_scrcpy": False, "qemu_profile": "virt_compat",  # QEMU window = display + audio; virt_compat keeps audio on
}, preset
assert "CẢNH BÁO" not in note

IVY = {"cpu": "Intel(R) Core(TM) i5-3475S CPU @ 2.90GHz", "gpus": ["Intel(R) HD Graphics 4000"], "threads": 4, "ram_gb": 8.0}
preset, _ = pl.choose_host_preset(IVY)
assert preset["gpu_backend"] == "swiftshader" and preset["tcg_mode"] == "single" and not preset["show_qemu_window"]
assert preset["auto_scrcpy"] is True  # headless: scrcpy is the only display

assert pl.choose_host_preset(dict(IVY, gpus=["Intel(R) UHD Graphics 630"]))[0]["gpu_backend"] == "host"
assert pl.choose_host_preset(dict(IVY, gpus=["Intel(R) HD Graphics 530"]))[0]["gpu_backend"] == "host"
assert pl.choose_host_preset(dict(IVY, gpus=["NVIDIA GeForce GTX 1050"]))[0]["gpu_backend"] == "host"
assert pl.choose_host_preset(dict(IVY, gpus=["Microsoft Basic Display Adapter"]))[0]["gpu_backend"] == "swiftshader"
assert pl.choose_host_preset(dict(IVY, gpus=["Intel(R) HD Graphics"]))[0]["gpu_backend"] == "swiftshader"
assert pl.choose_host_preset(dict(RYZEN, ram_gb=5.5))[1].count("CẢNH BÁO") == 1
assert pl.choose_host_preset(dict(RYZEN, threads=2))[0]["tcg_mode"] == "single"
assert pl.choose_host_preset(dict(RYZEN, threads=12))[0]["cpu_cores"] == 4

# Preset is applied once per host signature, never overrides user edits on the same host.
cfg = dict(pl.DEFAULT_CONFIG, gpu_backend="swiftshader")
assert pl.apply_host_preset(cfg, RYZEN) is not None and cfg["gpu_backend"] == "host" and cfg["host_sig"]
cfg["tcg_mode"] = "single"                                   # user edit
assert pl.apply_host_preset(cfg, RYZEN) is None and cfg["tcg_mode"] == "single"
assert pl.apply_host_preset(cfg, IVY) is not None and cfg["gpu_backend"] == "swiftshader"  # PC changed
assert cfg["auto_scrcpy"] is True  # moved back to the headless PC: scrcpy must be back on
cfg_low = dict(pl.DEFAULT_CONFIG, qemu_profile="virt_lowmem")
pl.apply_host_preset(cfg_low, RYZEN)
assert cfg_low["qemu_profile"] == "virt_compat" and cfg_low["auto_scrcpy"] is False
cfg_unknown = dict(pl.DEFAULT_CONFIG)
assert pl.apply_host_preset(cfg_unknown, pl.parse_host_probe("")) is None   # probe failed: leave config alone
assert pl.HW_GPU_BACKENDS == ("host",)

print("launcher: all asserts passed")
