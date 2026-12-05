#!/usr/bin/env bash
set -euo pipefail

GSI_URL="${1:?Missing GSI_URL}"
OUT_DIR="${2:?Missing OUT_DIR}"
mkdir -p "$OUT_DIR"

ARCHIVE_PATH="$OUT_DIR/gsi_download.bin"

echo "=== Downloading GSI from: $GSI_URL ==="
if command -v aria2c >/dev/null 2>&1; then
  aria2c \
    --dir="$OUT_DIR" \
    --out="gsi_download.bin" \
    --max-connection-per-server=8 \
    --split=8 \
    --min-split-size=4M \
    --max-tries=5 \
    --retry-wait=5 \
    --connect-timeout=30 \
    --timeout=120 \
    --user-agent="Wget/1.21.4" \
    --allow-overwrite=true \
    --file-allocation=none \
    "$GSI_URL" || {
      echo "aria2c failed, falling back to curl -fL..."
      rm -f "$ARCHIVE_PATH"
      curl -fL --retry 5 --retry-delay 5 -A "Wget/1.21.4" -o "$ARCHIVE_PATH" "$GSI_URL"
    }
else
  curl -fL --retry 5 --retry-delay 5 -A "Wget/1.21.4" -o "$ARCHIVE_PATH" "$GSI_URL"
fi

if [ ! -f "$ARCHIVE_PATH" ]; then
  echo "ERROR: Download did not produce $ARCHIVE_PATH"
  exit 1
fi

SIZE_BYTES=$(stat -c%s "$ARCHIVE_PATH")
echo "Downloaded payload size: $SIZE_BYTES bytes"
if [ "$SIZE_BYTES" -lt 104857600 ]; then
  echo "ERROR: Downloaded file is too small ($SIZE_BYTES bytes < 100MB). Likely an HTML error or redirect page."
  head -c 512 "$ARCHIVE_PATH" || true
  exit 1
fi

FILE_DESC=$(file -b "$ARCHIVE_PATH")
MAGIC_HEX=$(xxd -p -l 6 "$ARCHIVE_PATH" | tr '[:upper:]' '[:lower:]')
echo "File type: $FILE_DESC (magic: $MAGIC_HEX)"

if echo "$FILE_DESC" | grep -qiE "HTML|XML|ASCII text|UTF-8 text"; then
  echo "ERROR: Downloaded payload is text/HTML instead of a binary ROM image!"
  head -n 30 "$ARCHIVE_PATH" || true
  exit 1
fi

TARGET_IMG="$OUT_DIR/gsi_input.img"

case "$MAGIC_HEX" in
  1f8b*)
    echo "Detected gzip stream. Decompressing and deleting archive..."
    mv "$ARCHIVE_PATH" "$OUT_DIR/gsi.img.gz"
    if command -v pigz >/dev/null 2>&1; then
      pigz -dc "$OUT_DIR/gsi.img.gz" > "$TARGET_IMG"
    else
      gzip -dc "$OUT_DIR/gsi.img.gz" > "$TARGET_IMG"
    fi
    rm -f "$OUT_DIR/gsi.img.gz"
    ;;
  fd377a585a00*)
    echo "Detected xz stream. Decompressing and deleting archive..."
    mv "$ARCHIVE_PATH" "$OUT_DIR/gsi.img.xz"
    xz -dc "$OUT_DIR/gsi.img.xz" > "$TARGET_IMG"
    rm -f "$OUT_DIR/gsi.img.xz"
    ;;
  504b0304*)
    echo "Detected zip archive. Extracting largest .img and deleting zip..."
    mv "$ARCHIVE_PATH" "$OUT_DIR/gsi.zip"
    LARGEST_ENTRY=$(unzip -l "$OUT_DIR/gsi.zip" | awk '/\.img$/ {print $1, $4}' | sort -nr | head -n1 | awk '{print $2}')
    if [ -z "$LARGEST_ENTRY" ]; then
      echo "ERROR: No .img entry found inside downloaded zip archive."
      exit 1
    fi
    unzip -p "$OUT_DIR/gsi.zip" "$LARGEST_ENTRY" > "$TARGET_IMG"
    rm -f "$OUT_DIR/gsi.zip"
    ;;
  *)
    echo "Treating downloaded payload as direct .img binary."
    mv "$ARCHIVE_PATH" "$TARGET_IMG"
    ;;
esac

IMG_SIZE=$(stat -c%s "$TARGET_IMG")
echo "Extracted GSI image size: $IMG_SIZE bytes"
if [ "$IMG_SIZE" -lt 524288000 ]; then
  echo "ERROR: Extracted image is smaller than 500MB ($IMG_SIZE bytes). Aborting."
  exit 1
fi

echo "GSI download and decompression verified successfully."
