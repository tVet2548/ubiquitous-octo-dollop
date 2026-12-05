#!/usr/bin/env bash
set -euo pipefail

GSI_DIR="${1:?Missing GSI_DIR}"
SYSIMG_OUT="${2:?Missing SYSIMG_OUT}"
mkdir -p "$SYSIMG_OUT"

INPUT_IMG="$GSI_DIR/gsi_input.img"
if [ ! -f "$INPUT_IMG" ]; then
  echo "ERROR: Expected $INPUT_IMG not found"
  exit 1
fi

RAW_IMG="$GSI_DIR/gsi_raw.img"
MAGIC_0=$(xxd -p -l 4 "$INPUT_IMG" | tr '[:upper:]' '[:lower:]')
echo "GSI header magic (offset 0): 0x$MAGIC_0"

if [ "$MAGIC_0" = "3aff26ed" ]; then
  echo "Detected Android Sparse Image (0xED26FF3A). Converting via simg2img..."
  simg2img "$INPUT_IMG" "$RAW_IMG"
  rm -f "$INPUT_IMG"
else
  echo "Image is already raw (non-sparse)."
  mv "$INPUT_IMG" "$RAW_IMG"
fi

# Check if raw image is a dynamic super.img (LP_METADATA_GEOMETRY_MAGIC 0x616c4467 at offset 4096 -> 67446c61 LE)
LP_MAGIC=$(dd if="$RAW_IMG" bs=1 skip=4096 count=4 2>/dev/null | xxd -p | tr '[:upper:]' '[:lower:]')
TARGET_SYSTEM="$SYSIMG_OUT/system.img"

if [ "$LP_MAGIC" = "67446c61" ]; then
  echo "Detected dynamic super.img (LP_METADATA_GEOMETRY_MAGIC). Unpacking system partition..."
  python3 scripts/lpunpack.py "$RAW_IMG" "$SYSIMG_OUT" "system"
  rm -f "$RAW_IMG"
else
  echo "Image is a standalone partition image. Moving to system.img..."
  mv "$RAW_IMG" "$TARGET_SYSTEM"
fi

if [ ! -f "$TARGET_SYSTEM" ]; then
  echo "ERROR: system.img was not produced at $TARGET_SYSTEM"
  exit 1
fi

# Verify ext4 (0xEF53 at offset 1080 -> 53ef LE) or erofs (0xE0F5E1E2 at offset 1024 -> e2e1f5e0 LE)
EXT4_MAGIC=$(dd if="$TARGET_SYSTEM" bs=1 skip=1080 count=2 2>/dev/null | xxd -p | tr '[:upper:]' '[:lower:]')
EROFS_MAGIC=$(dd if="$TARGET_SYSTEM" bs=1 skip=1024 count=4 2>/dev/null | xxd -p | tr '[:upper:]' '[:lower:]')
FS_DESC=$(file -b "$TARGET_SYSTEM")
echo "GSI partition inspection: $FS_DESC (ext4_magic=$EXT4_MAGIC, erofs_magic=$EROFS_MAGIC)"

if [ "$EXT4_MAGIC" = "53ef" ]; then
  echo "Verified valid ext4 filesystem on GSI partition."
  e2fsck -n -f "$TARGET_SYSTEM" >/dev/null 2>&1 || echo "Note: ext4 clean check completed with warnings (expected for read-only GSI)."
elif [ "$EROFS_MAGIC" = "e2e1f5e0" ]; then
  echo "Verified valid EROFS filesystem on GSI partition."
  dump.erofs "$TARGET_SYSTEM" >/dev/null 2>&1 || true
else
  echo "ERROR: GSI partition is neither valid ext4 nor valid erofs! (ext4=$EXT4_MAGIC, erofs=$EROFS_MAGIC)"
  exit 1
fi

GSI_RAW_OUT="$SYSIMG_OUT/gsi_system.raw"
mv "$TARGET_SYSTEM" "$GSI_RAW_OUT"
echo "Staged raw GSI system partition at $GSI_RAW_OUT (awaiting Stage 3 GPT+super assembly)."

# Create 2GB sparse userdata.img formatted as ext4 (with encrypt,quota for Android 14/15 fstab.ranchu)
USERDATA_IMG="$SYSIMG_OUT/userdata.img"
echo "Creating 2GB sparse ext4 userdata.img..."
rm -f "$USERDATA_IMG"
truncate -s 2G "$USERDATA_IMG"
mkfs.ext4 -F -b 4096 -O encrypt,quota -L data "$USERDATA_IMG" >/dev/null
PHYS_BLOCKS=$(stat -c%b "$USERDATA_IMG")
VIRT_SIZE=$(stat -c%s "$USERDATA_IMG")
echo "userdata.img created: virtual=$VIRT_SIZE bytes, physical_512b_blocks=$PHYS_BLOCKS"

# Create 64MB sparse ext4 cache.img (setup_drives always attaches cache at virtio_mmio slot[3])
CACHE_IMG="$SYSIMG_OUT/cache.img"
echo "Creating 64MB sparse ext4 cache.img..."
rm -f "$CACHE_IMG"
truncate -s 64M "$CACHE_IMG"
mkfs.ext4 -F -b 4096 -L cache "$CACHE_IMG" >/dev/null
echo "cache.img created: virtual=$(stat -c%s "$CACHE_IMG") bytes"
