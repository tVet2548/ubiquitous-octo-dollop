#!/usr/bin/env bash
set -euo pipefail

PORTABLE_DIR="${1:?Missing PORTABLE_DIR}"
VM_MODE="${2:-pixelos-gsi}"

echo "=== Running strict Portable VM integrity assertions on $PORTABLE_DIR (mode=$VM_MODE) ==="

BUILD_PROP="$PORTABLE_DIR/rom_data/build.prop"
if [ ! -s "$BUILD_PROP" ]; then
  echo "ASSERTION FAILED: Missing or empty $BUILD_PROP"
  exit 1
fi

API_LEVEL=$(grep -E '^ro\.build\.version\.sdk=' "$BUILD_PROP" | head -n1 | cut -d= -f2 | tr -d '[:space:]')
if [ -z "$API_LEVEL" ] || [ "$API_LEVEL" -lt 30 ]; then
  echo "ASSERTION FAILED: rom_data/build.prop ro.build.version.sdk must be >= 30 (got '${API_LEVEL:-empty}')"
  exit 1
fi
echo "Detected dynamic guest API level: android-$API_LEVEL"

REQUIRED_FILES=(
  "$PORTABLE_DIR/Start_PixelOS17.bat"
  "$PORTABLE_DIR/platforms/android-$API_LEVEL/source.properties"
  "$PORTABLE_DIR/platform-tools/source.properties"
  "$PORTABLE_DIR/rom_data/source.properties"
  "$PORTABLE_DIR/rom_data/build.prop"
  "$PORTABLE_DIR/rom_data/advancedFeatures.ini"
  "$PORTABLE_DIR/rom_data/encryptionkey.img"
  "$PORTABLE_DIR/emulator/emulator.exe"
  "$PORTABLE_DIR/emulator/platform-tools/adb.exe"
  "$PORTABLE_DIR/rom_data/kernel-ranchu"
  "$PORTABLE_DIR/rom_data/ramdisk_stock.img"
  "$PORTABLE_DIR/rom_data/ramdisk_ksu.img"
  "$PORTABLE_DIR/rom_data/system.img"
  "$PORTABLE_DIR/rom_data/vendor.img"
  "$PORTABLE_DIR/rom_data/userdata.img"
  "$PORTABLE_DIR/rom_data/cache.img"
  "$PORTABLE_DIR/tools/apk/KernelSU.apk"
  "$PORTABLE_DIR/avd/PixelOS17.ini"
  "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini"
  "$PORTABLE_DIR/avd/PixelOS17.avd/encryptionkey.img"
  "$PORTABLE_DIR/avd/PixelOS17.avd/cache.img"
)

for f in "${REQUIRED_FILES[@]}"; do
  if [ ! -s "$f" ]; then
    echo "ASSERTION FAILED: Missing or empty required file: $f"
    exit 1
  fi
done

if grep -qE '__[A-Z0-9_]+__' "$PORTABLE_DIR/Start_PixelOS17.bat"; then
  echo "ASSERTION FAILED: Unreplaced template placeholders found in Start_PixelOS17.bat!"
  grep -nE '__[A-Z0-9_]+__' "$PORTABLE_DIR/Start_PixelOS17.bat" || true
  exit 1
fi

if [ "$VM_MODE" = "pixelos-gsi" ]; then
  if [ -e "$PORTABLE_DIR/rom_data/VerifiedBootParams.textproto" ]; then
    echo "ASSERTION FAILED: VerifiedBootParams.textproto must be omitted in pixelos-gsi mode to bypass AVB dm-verity!"
    exit 1
  fi
else
  if [ ! -s "$PORTABLE_DIR/rom_data/VerifiedBootParams.textproto" ]; then
    echo "WARNING: VerifiedBootParams.textproto not present in google-a17-pure sysimg (continuing)."
  else
    echo "Verified untouched Google VerifiedBootParams.textproto preserved."
  fi
fi

if [ -e "$PORTABLE_DIR/rom_data/gsi_system.raw" ]; then
  echo "ASSERTION FAILED: Transient gsi_system.raw was not cleaned up after super assembly!"
  exit 1
fi

if ! grep -q "^path\.rel=PixelOS17\.avd$" "$PORTABLE_DIR/avd/PixelOS17.ini"; then
  echo "ASSERTION FAILED: avd/PixelOS17.ini must set path.rel=PixelOS17.avd"
  exit 1
fi

if ! grep -q "^target=android-$API_LEVEL$" "$PORTABLE_DIR/avd/PixelOS17.ini"; then
  echo "ASSERTION FAILED: avd/PixelOS17.ini must match target=android-$API_LEVEL"
  exit 1
fi

if grep -qE '^[[:space:]]+' "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini"; then
  echo "ASSERTION FAILED: avd/PixelOS17.avd/config.ini contains leading whitespace!"
  exit 1
fi

if grep -q "^hw\.device\.name=pixel_7$" "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini"; then
  echo "ASSERTION FAILED: avd/PixelOS17.avd/config.ini must not hardcode hw.device.name=pixel_7 (forces 4096MB RAM floor)!"
  exit 1
fi

if ! grep -q '^disk\.cachePartition=yes$' "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini"; then
  echo "ASSERTION FAILED: avd/PixelOS17.avd/config.ini must enable disk.cachePartition=yes"
  exit 1
fi

USERDATA_BYTES=$(stat -c%s "$PORTABLE_DIR/rom_data/userdata.img")
if [ "$USERDATA_BYTES" -gt 2147483648 ]; then
  echo "ASSERTION FAILED: userdata.img exceeds 2GB limit ($USERDATA_BYTES bytes)"
  exit 1
fi

python3 - "$PORTABLE_DIR/rom_data" "$VM_MODE" <<'PYEOF'
import gzip
import os
import struct
import subprocess
import sys

rom_dir = sys.argv[1]
vm_mode = sys.argv[2]
sys_img = os.path.join(rom_dir, "system.img")
ven_img = os.path.join(rom_dir, "vendor.img")

def read_gpt(path):
    with open(path, "rb") as f:
        f.seek(512)
        hdr = f.read(92)
        assert hdr[:8] == b"EFI PART", f"{path}: missing EFI PART GPT signature"
        part_lba = struct.unpack_from("<Q", hdr, 72)[0]
        num_ent, ent_sz = struct.unpack_from("<II", hdr, 80)
        f.seek(part_lba * 512)
        raw = f.read(num_ent * ent_sz)
        parts = {}
        for i in range(num_ent):
            ent = raw[i * ent_sz : (i + 1) * ent_sz]
            if ent[:16] == b"\x00" * 16:
                continue
            first_lba, last_lba = struct.unpack_from("<QQ", ent, 32)
            name = ent[56:128].decode("utf-16-le", errors="ignore").rstrip("\x00")
            if name:
                parts[name] = (first_lba, last_lba)
        return parts

sys_parts = read_gpt(sys_img)
if vm_mode == "pixelos-gsi":
    assert "vbmeta" in sys_parts and "super" in sys_parts, f"system.img GPT missing vbmeta/super: {sys_parts}"
    with open(sys_img, "rb") as f:
        vb_off = sys_parts["vbmeta"][0] * 512
        f.seek(vb_off)
        vb = f.read(256)
        assert vb[:4] == b"AVB0", "vbmeta missing AVB0 magic"
        flags = struct.unpack_from(">I", vb, 120)[0]
        assert flags == 3, f"vbmeta flags must be 3 (disabled), got {flags}"

        sup_off = sys_parts["super"][0] * 512
        f.seek(sup_off + 4096)
        geom_magic = struct.unpack_from("<I", f.read(4), 0)[0]
        assert geom_magic == 0x616C4467, f"super missing LP_METADATA_GEOMETRY_MAGIC: 0x{geom_magic:08x}"
        f.seek(sup_off + 12288)
        hdr = f.read(128)
        hdr_magic = struct.unpack_from("<I", hdr, 0)[0]
        assert hdr_magic == 0x414C5030, f"super missing LP_METADATA_HEADER_MAGIC: 0x{hdr_magic:08x}"
        part_off, part_cnt, part_sz = struct.unpack_from("<III", hdr, 80)
        tables_off = sup_off + 12288 + struct.unpack_from("<I", hdr, 8)[0]
        lp_names = []
        for i in range(part_cnt):
            f.seek(tables_off + part_off + i * part_sz)
            lp_names.append(f.read(36).split(b"\x00", 1)[0].decode("utf-8", errors="replace"))
        assert "system" in lp_names and "vendor" in lp_names, f"super missing system/vendor: {lp_names}"
        print(f"Verified system.img GPT+AVB0(flags=3)+super partitions: {lp_names}")

    ven_parts = read_gpt(ven_img)
    assert "vendor" in ven_parts, f"vendor.img GPT missing vendor: {ven_parts}"
    print(f"Verified vendor.img GPT partitions: {list(ven_parts.keys())}")

    import tempfile
    v_first, v_last = ven_parts["vendor"]
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tf:
        tmp_vendor = tf.name
    try:
        with open(ven_img, "rb") as src, open(tmp_vendor, "wb") as dst:
            src.seek(v_first * 512)
            rem = (v_last - v_first + 1) * 512
            while rem > 0:
                chunk = src.read(min(rem, 4 * 1024 * 1024))
                if not chunk:
                    break
                dst.write(chunk)
                rem -= len(chunk)

        se_bin = subprocess.run(
            ["debugfs", "-R", "cat etc/selinux/precompiled_sepolicy", tmp_vendor],
            capture_output=True,
            check=True,
        ).stdout
        assert len(se_bin) > 1024 and struct.unpack_from("<I", se_bin, 0)[0] == 0xF97CFF8C, (
            f"vendor precompiled_sepolicy invalid (len={len(se_bin)}, magic={se_bin[:4].hex()})"
        )

        se_sha = subprocess.run(
            ["debugfs", "-R", "cat etc/selinux/precompiled_sepolicy.plat_sepolicy_and_mapping.sha256", tmp_vendor],
            capture_output=True,
            check=True,
        ).stdout
        assert len(se_sha.strip()) >= 32, "vendor precompiled_sepolicy.plat_sepolicy_and_mapping.sha256 missing/empty"

        init_rc = subprocess.run(
            ["debugfs", "-R", "cat etc/init/hw/init.ranchu.rc", tmp_vendor],
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", errors="replace")
        for unpatched in (
            "/system_ext/bin/init.ranchu.adb.setup.sh",
            "/system_ext/bin/init.adb-setup.ranchu.sh",
            "/system_ext/bin/init.adb-start.ranchu.sh",
        ):
            assert unpatched not in init_rc, f"init.ranchu.rc still references {unpatched}"
        assert "PIXELOS_SECOND_STAGE_TRACE_AND_ADB" in init_rc, (
            "init.ranchu.rc missing second_stage loglevel/kmsg trace & early ADB hooks"
        )
        print("Verified vendor precompiled_sepolicy (0xf97cff8c), sha256 stamp, relocated ADB scripts, and second_stage trace hooks.")
    finally:
        if os.path.exists(tmp_vendor):
            os.remove(tmp_vendor)
else:
    assert "super" in sys_parts, f"Google A17 system.img GPT missing super partition: {sys_parts}"
    ven_parts = read_gpt(ven_img)
    assert "vendor" in ven_parts or len(ven_parts) > 0, f"Google A17 vendor.img GPT invalid: {ven_parts}"
    print(f"Verified untouched Google A17 system.img GPT={list(sys_parts.keys())} & vendor.img GPT={list(ven_parts.keys())}")

def inspect_ramdisk(rd_path, require_ksu):
    raw = open(rd_path, "rb").read()
    if raw[:4] in (b"\x02\x21\x4c\x18", b"\x04\x22\x4d\x18"):
        cpio_blob = subprocess.run(["lz4", "-d", "-c"], input=raw, capture_output=True, check=True).stdout
    elif raw[:2] == b"\x1f\x8b":
        cpio_blob = gzip.decompress(raw)
    elif raw[:6] == b"070701":
        cpio_blob = raw
    else:
        raise AssertionError(f"Unexpected magic in {rd_path}: {raw[:8].hex()}")

    pos = 0
    found = {}
    while pos + 110 <= len(cpio_blob):
        hdr = cpio_blob[pos : pos + 110]
        if hdr[:6] != b"070701":
            pos += 1
            continue
        fsize = int(hdr[54:62], 16)
        nsize = int(hdr[94:102], 16)
        nstart = pos + 110
        name = cpio_blob[nstart : nstart + nsize].rstrip(b"\x00").decode("utf-8", errors="replace")
        dstart = (nstart + nsize + 3) & ~3
        dend = dstart + fsize
        pos = (dend + 3) & ~3
        if name == "TRAILER!!!":
            continue
        found[name] = cpio_blob[dstart:dend]

    assert "first_stage_ramdisk/fstab.ranchu" in found, f"{rd_path}: missing first_stage_ramdisk/fstab.ranchu"
    assert any(k == "lib/modules/virtio_blk.ko" or k.endswith("/virtio_blk.ko") for k in found), (
        f"{rd_path}: missing virtio_blk.ko"
    )
    if require_ksu:
        for req_entry in ("init", "init.real", "kernelsu.ko"):
            assert req_entry in found and len(found[req_entry]) > 0, f"{rd_path}: missing {req_entry}"
    if vm_mode == "pixelos-gsi":
        fstab = found["first_stage_ramdisk/fstab.ranchu"].decode("utf-8", errors="replace")
        for line in fstab.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                cols = s.split()
                assert cols[0] not in ("product", "system_ext", "odm"), f"{rd_path}: unfiltered mount in fstab: {s}"
    print(f"Verified {os.path.basename(rd_path)} ({len(found)} CPIO entries, ksu={require_ksu}, virtio_blk.ko present)")

inspect_ramdisk(os.path.join(rom_dir, "ramdisk_stock.img"), require_ksu=False)
inspect_ramdisk(os.path.join(rom_dir, "ramdisk_ksu.img"), require_ksu=True)
PYEOF

QEMU_AARCH64=$(find "$PORTABLE_DIR/emulator" -type f -name "qemu-system-aarch64.exe" | head -n1 || true)
if [ -z "$QEMU_AARCH64" ] || [ ! -s "$QEMU_AARCH64" ]; then
  echo "ASSERTION FAILED: Missing qemu-system-aarch64.exe under $PORTABLE_DIR/emulator"
  exit 1
fi
echo "Found QEMU ARM64 binary: $QEMU_AARCH64"

QEMU_DIR=$(dirname "$QEMU_AARCH64")
if [ ! -s "$QEMU_DIR/libEGL.dll" ] || [ ! -s "$QEMU_DIR/libGLESv2.dll" ]; then
  echo "ASSERTION FAILED: SwiftShader libEGL.dll / libGLESv2.dll missing in $QEMU_DIR"
  exit 1
fi
if [ -d "$PORTABLE_DIR/emulator/lib64/gles_angle" ]; then
  echo "Verified DX11 ANGLE directory present (emulator/lib64/gles_angle/)."
fi
if [ -s "$PORTABLE_DIR/emulator/lib64/libgfxstream_backend.dll" ]; then
  echo "Verified gfxstream render backend DLL (Emulator v37+)."
elif [ -s "$PORTABLE_DIR/emulator/lib64/libOpenglRender.dll" ]; then
  echo "Verified OpenglRender backend DLL (Emulator v32.x)."
else
  echo "ASSERTION FAILED: Missing QEMU render backend DLL (libgfxstream_backend.dll or libOpenglRender.dll) under $PORTABLE_DIR/emulator/lib64/"
  exit 1
fi
if [ -s "$PORTABLE_DIR/emulator/lib64/qt/lib/Qt6CoreAndroidEmu.dll" ] && [ -s "$PORTABLE_DIR/emulator/lib64/qt/plugins/platforms/qwindowsAndroidEmu.dll" ]; then
  echo "Verified Qt6 (Emulator v37+) runtime DLLs."
elif [ -s "$PORTABLE_DIR/emulator/lib64/qt/lib/Qt5CoreAndroidEmu.dll" ] && [ -s "$PORTABLE_DIR/emulator/lib64/qt/plugins/platforms/qwindows.dll" ]; then
  echo "Verified Qt5 (Emulator v32.x) runtime DLLs."
else
  echo "ASSERTION FAILED: Missing Qt5/Qt6 runtime DLLs under $PORTABLE_DIR/emulator/lib64/qt/"
  exit 1
fi
echo "Verified SwiftShader & Qt/lib64 runtime DLLs for direct QEMU launch: $QEMU_DIR"

for exe in \
  "$PORTABLE_DIR/emulator/emulator.exe" \
  "$QEMU_AARCH64" \
  "$PORTABLE_DIR/emulator/platform-tools/adb.exe"; do
  INFO=$(file -b "$exe")
  echo "Binary check: $(basename "$exe") -> $INFO"
  if ! echo "$INFO" | grep -qiE "PE32\+|x86-64|MS Windows"; then
    echo "ASSERTION FAILED: $exe is not a valid Windows executable"
    exit 1
  fi
done

echo "All portable bundle assertions passed cleanly ($VM_MODE)."
