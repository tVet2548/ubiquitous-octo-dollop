#!/usr/bin/env python3
"""
Pure-Python Android GPT + disabled-AVB vbmeta + liblp v10.0 super.img builder and extractor.
Zero external C++ lpmake/avbtool dependencies:
- make_vbmeta_disabled(): constructs a 1 MiB AVB0 vbmeta image with flags=3 (verification disabled)
- build_super_and_gpt(): streams dynamic partitions (system, vendor, optional system_dlkm) into a
  valid GPT disk image containing 1 MiB vbmeta + liblp v10.0 super partition
- wrap_single_gpt(): wraps a standalone raw partition image (e.g. vendor.img) in protective MBR + GPT
- extract_gpt_partition(): extracts a named partition from a GPT disk image
- extract_super_partitions(): extracts named logical partitions from raw super.img or GPT super
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import uuid
import zlib

SECTOR_SIZE = 512
ALIGN_1MB = 1048576
FIRST_USABLE_LBA = 2048  # 1 MiB alignment
GPT_ENTRY_COUNT = 128
GPT_ENTRY_SIZE = 128
GPT_ARRAY_SECTORS = (GPT_ENTRY_COUNT * GPT_ENTRY_SIZE) // SECTOR_SIZE  # 32 sectors

LP_PARTITION_RESERVED_BYTES = 4096
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_MAX_METADATA_SIZE = 65536
LP_METADATA_SLOT_COUNT = 2
LP_DATA_START_SECTOR = 2048  # 1 MiB inside super partition
LP_TARGET_TYPE_LINEAR = 0
LP_TARGET_TYPE_ZERO = 1
LP_PARTITION_ATTR_READONLY = 1 << 0

LINUX_FS_TYPE_GUID = uuid.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4").bytes_le
CHUNK_SIZE = 4 * 1024 * 1024


def _align_up(val: int, align: int) -> int:
    return ((val + align - 1) // align) * align


def _crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _det_guid(seed: str) -> bytes:
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"pixelos-vm.{seed}").bytes_le


def make_vbmeta_disabled(size_bytes: int = ALIGN_1MB) -> bytes:
    """Builds an AVB0 vbmeta image with HASHTREE_DISABLED | VERIFICATION_DISABLED (flags=3)."""
    buf = bytearray(size_bytes)
    struct.pack_into(">4sII", buf, 0, b"AVB0", 1, 0)
    struct.pack_into(">I", buf, 120, 3)  # flags = 3 (verification + hashtree disabled)
    rel = b"avbtool 1.2.0"
    buf[128 : 128 + len(rel)] = rel
    return bytes(buf)


def _build_mbr_and_gpt(
    total_lba: int,
    part_specs: list[tuple[str, int, int]],
    disk_seed: str,
) -> tuple[bytes, bytes, bytes]:
    """
    Returns (leading_1mb_bytes, backup_entries_bytes, backup_header_bytes).
    part_specs: list of (name, first_lba, last_lba_inclusive).
    """
    last_lba = total_lba - 1
    backup_entries_lba = total_lba - 1 - GPT_ARRAY_SECTORS
    last_usable_lba = backup_entries_lba - 1

    # LBA 0: Protective MBR
    mbr = bytearray(SECTOR_SIZE)
    mbr_lba_count = min(total_lba - 1, 0xFFFFFFFF)
    struct.pack_into("<BBBBBBBBII", mbr, 446, 0x00, 0x00, 0x02, 0x00, 0xEE, 0xFF, 0xFF, 0xFF, 1, mbr_lba_count)
    struct.pack_into("<H", mbr, 510, 0xAA55)

    # Partition entries array (128 * 128 = 16384 bytes)
    entries = bytearray(GPT_ENTRY_COUNT * GPT_ENTRY_SIZE)
    for idx, (name, first_lba, part_last_lba) in enumerate(part_specs):
        if idx >= GPT_ENTRY_COUNT:
            raise ValueError("Too many GPT partitions")
        name_u16 = name.encode("utf-16-le")[:72].ljust(72, b"\x00")
        struct.pack_into(
            "<16s16sQQQ72s",
            entries,
            idx * GPT_ENTRY_SIZE,
            LINUX_FS_TYPE_GUID,
            _det_guid(f"{disk_seed}.part.{name}"),
            first_lba,
            part_last_lba,
            0,
            name_u16,
        )

    entries_crc = _crc32(entries)
    disk_guid = _det_guid(f"{disk_seed}.disk")

    def make_gpt_header(cur_lba: int, alt_lba: int, ent_lba: int) -> bytes:
        hdr = bytearray(SECTOR_SIZE)
        struct.pack_into(
            "<8sIIIIQQQQ16sQIII",
            hdr,
            0,
            b"EFI PART",
            0x00010000,
            92,
            0,
            0,
            cur_lba,
            alt_lba,
            FIRST_USABLE_LBA,
            last_usable_lba,
            disk_guid,
            ent_lba,
            GPT_ENTRY_COUNT,
            GPT_ENTRY_SIZE,
            entries_crc,
        )
        hcrc = _crc32(hdr[:92])
        struct.pack_into("<I", hdr, 16, hcrc)
        return bytes(hdr)

    primary_hdr = make_gpt_header(1, last_lba, 2)
    backup_hdr = make_gpt_header(last_lba, 1, backup_entries_lba)

    lead = bytearray(FIRST_USABLE_LBA * SECTOR_SIZE)
    lead[0:SECTOR_SIZE] = mbr
    lead[SECTOR_SIZE : 2 * SECTOR_SIZE] = primary_hdr
    lead[2 * SECTOR_SIZE : 2 * SECTOR_SIZE + len(entries)] = entries
    return bytes(lead), bytes(entries), backup_hdr


def _build_liblp_metadata_area(
    part_layout: list[tuple[str, int, int]],
    super_total_bytes: int,
) -> bytes:
    """
    Constructs the 1 MiB (LP_DATA_START_SECTOR * 512) leading liblp metadata block:
    - 4096 reserved
    - 4096 primary LpMetadataGeometry
    - 4096 backup LpMetadataGeometry
    - Slot 0 + Slot 1 primary headers/tables
    - Slot 0 + Slot 1 backup headers/tables
    part_layout: list of (name, start_sector_in_super, num_sectors)
    """
    area = bytearray(LP_DATA_START_SECTOR * SECTOR_SIZE)

    geom = bytearray(LP_METADATA_GEOMETRY_SIZE)
    struct.pack_into(
        "<II32sIII",
        geom,
        0,
        LP_METADATA_GEOMETRY_MAGIC,
        52,
        b"\x00" * 32,
        LP_MAX_METADATA_SIZE,
        LP_METADATA_SLOT_COUNT,
        4096,
    )
    geom_sha = hashlib.sha256(geom[:52]).digest()
    geom[8:40] = geom_sha
    area[LP_PARTITION_RESERVED_BYTES : LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE] = geom
    area[
        LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE : LP_PARTITION_RESERVED_BYTES
        + 2 * LP_METADATA_GEOMETRY_SIZE
    ] = geom

    partitions_tbl = bytearray()
    extents_tbl = bytearray()
    for idx, (name, start_sec, num_sec) in enumerate(part_layout):
        name_b = name.encode("utf-8")[:36].ljust(36, b"\x00")
        partitions_tbl += struct.pack(
            "<36sIIII",
            name_b,
            LP_PARTITION_ATTR_READONLY,
            idx,  # first_extent_index
            1,    # num_extents
            0,    # group_index
        )
        extents_tbl += struct.pack(
            "<QIQI",
            num_sec,
            LP_TARGET_TYPE_LINEAR,
            start_sec,
            0,
        )

    groups_tbl = struct.pack("<36sIQ", b"default".ljust(36, b"\x00"), 0, 0)
    block_devices_tbl = struct.pack(
        "<QIIQ36sI",
        LP_DATA_START_SECTOR,
        ALIGN_1MB,
        0,
        super_total_bytes,
        b"super".ljust(36, b"\x00"),
        0,
    )

    p_off = 0
    e_off = p_off + len(partitions_tbl)
    g_off = e_off + len(extents_tbl)
    b_off = g_off + len(groups_tbl)
    tables = bytes(partitions_tbl + extents_tbl + groups_tbl + block_devices_tbl)
    tables_sha = hashlib.sha256(tables).digest()

    hdr = bytearray(128)
    struct.pack_into(
        "<IHHI32sI32sIIIIIIIIIIII",
        hdr,
        0,
        LP_METADATA_HEADER_MAGIC,
        10,
        0,
        128,
        b"\x00" * 32,
        len(tables),
        tables_sha,
        p_off,
        len(part_layout),
        52,
        e_off,
        len(part_layout),
        24,
        g_off,
        1,
        48,
        b_off,
        1,
        64,
    )
    hdr_sha = hashlib.sha256(hdr).digest()
    hdr[12:44] = hdr_sha

    slot_blob = bytes(hdr) + tables
    if len(slot_blob) > LP_MAX_METADATA_SIZE:
        raise RuntimeError(f"liblp metadata exceeds {LP_MAX_METADATA_SIZE} bytes")

    base = LP_PARTITION_RESERVED_BYTES + 2 * LP_METADATA_GEOMETRY_SIZE
    for slot_idx in range(4):  # primary slot 0,1 + backup slot 0,1
        off = base + slot_idx * LP_MAX_METADATA_SIZE
        area[off : off + len(slot_blob)] = slot_blob

    return bytes(area)


def _stream_file(src_path: str, dst_f, total_aligned_bytes: int) -> None:
    written = 0
    with open(src_path, "rb") as src:
        while True:
            buf = src.read(CHUNK_SIZE)
            if not buf:
                break
            dst_f.write(buf)
            written += len(buf)
    pad = total_aligned_bytes - written
    if pad > 0:
        dst_f.write(b"\x00" * pad)


def build_super_and_gpt(partitions: list[tuple[str, str]], out_path: str) -> None:
    """
    Streams partitions=[(name, file_path), ...] into a GPT disk image with:
      - Partition 1: vbmeta (1 MiB, AVB0 flags=3)
      - Partition 2: super (liblp v10.0 containing all partitions, 1 MiB aligned)
    """
    if not partitions:
        raise ValueError("partitions list cannot be empty")

    cur_sector = LP_DATA_START_SECTOR
    layout: list[tuple[str, int, int, str, int]] = []
    for name, fpath in partitions:
        raw_sz = os.path.getsize(fpath)
        aligned_sz = _align_up(max(raw_sz, 4096), ALIGN_1MB)
        num_sectors = aligned_sz // SECTOR_SIZE
        layout.append((name, cur_sector, num_sectors, fpath, aligned_sz))
        cur_sector += num_sectors

    super_total_bytes = cur_sector * SECTOR_SIZE
    super_sectors = super_total_bytes // SECTOR_SIZE

    vbmeta_first_lba = FIRST_USABLE_LBA  # 2048
    vbmeta_sectors = ALIGN_1MB // SECTOR_SIZE  # 2048
    vbmeta_last_lba = vbmeta_first_lba + vbmeta_sectors - 1  # 4095

    super_first_lba = vbmeta_last_lba + 1  # 4096
    super_last_lba = super_first_lba + super_sectors - 1
    total_lba = super_last_lba + 1 + GPT_ARRAY_SECTORS + 1

    lead, backup_entries, backup_hdr = _build_mbr_and_gpt(
        total_lba=total_lba,
        part_specs=[
            ("vbmeta", vbmeta_first_lba, vbmeta_last_lba),
            ("super", super_first_lba, super_last_lba),
        ],
        disk_seed="system-super",
    )
    vbmeta_bytes = make_vbmeta_disabled(ALIGN_1MB)
    lp_meta = _build_liblp_metadata_area(
        [(n, s, nsec) for n, s, nsec, _, _ in layout],
        super_total_bytes=super_total_bytes,
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as out_f:
        out_f.write(lead)
        out_f.write(vbmeta_bytes)
        out_f.write(lp_meta)
        for name, _, _, fpath, aligned_sz in layout:
            print(f"Streaming '{name}' ({os.path.getsize(fpath)} -> {aligned_sz} bytes aligned) into super...")
            _stream_file(fpath, out_f, aligned_sz)
        out_f.write(backup_entries)
        out_f.write(backup_hdr)

    print(
        f"Built GPT+AVB(disabled)+super disk image at {out_path} "
        f"({os.path.getsize(out_path)} bytes, partitions={[p[0] for p in layout]})."
    )


def wrap_single_gpt(part_name: str, part_path: str, out_path: str) -> None:
    raw_sz = os.path.getsize(part_path)
    aligned_sz = _align_up(max(raw_sz, 4096), SECTOR_SIZE)
    part_sectors = aligned_sz // SECTOR_SIZE
    first_lba = FIRST_USABLE_LBA
    last_part_lba = first_lba + part_sectors - 1
    total_lba = last_part_lba + 1 + GPT_ARRAY_SECTORS + 1

    lead, backup_entries, backup_hdr = _build_mbr_and_gpt(
        total_lba=total_lba,
        part_specs=[(part_name, first_lba, last_part_lba)],
        disk_seed=f"single-{part_name}",
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as out_f:
        out_f.write(lead)
        _stream_file(part_path, out_f, aligned_sz)
        out_f.write(backup_entries)
        out_f.write(backup_hdr)
    print(f"Wrapped '{part_name}' in GPT disk -> {out_path} ({os.path.getsize(out_path)} bytes)")


def parse_gpt_entries(disk_path: str) -> list[tuple[str, int, int]]:
    with open(disk_path, "rb") as f:
        f.seek(SECTOR_SIZE)
        hdr = f.read(92)
        if len(hdr) < 92 or hdr[:8] != b"EFI PART":
            return []
        part_lba = struct.unpack_from("<Q", hdr, 72)[0]
        num_entries, entry_size = struct.unpack_from("<II", hdr, 80)
        f.seek(part_lba * SECTOR_SIZE)
        raw = f.read(num_entries * entry_size)
        out: list[tuple[str, int, int]] = []
        for i in range(num_entries):
            ent = raw[i * entry_size : (i + 1) * entry_size]
            if len(ent) < 128 or ent[:16] == b"\x00" * 16:
                continue
            first_lba, last_lba = struct.unpack_from("<QQ", ent, 32)
            name = ent[56:128].decode("utf-16-le", errors="ignore").rstrip("\x00")
            if name and last_lba >= first_lba:
                out.append((name, first_lba, last_lba))
        return out


def extract_gpt_partition(disk_path: str, part_name: str, out_path: str) -> bool:
    entries = parse_gpt_entries(disk_path)
    match = next((e for e in entries if e[0] == part_name), None)
    if not match:
        return False
    _, first_lba, last_lba = match
    total_bytes = (last_lba - first_lba + 1) * SECTOR_SIZE
    with open(disk_path, "rb") as src, open(out_path, "wb") as dst:
        src.seek(first_lba * SECTOR_SIZE)
        rem = total_bytes
        while rem > 0:
            buf = src.read(min(CHUNK_SIZE, rem))
            if not buf:
                raise RuntimeError(f"Unexpected EOF extracting GPT partition '{part_name}'")
            dst.write(buf)
            rem -= len(buf)
    print(f"Extracted GPT partition '{part_name}' ({total_bytes} bytes) -> {out_path}")
    return True


def extract_super_partitions(disk_path: str, target_names: list[str], out_dir: str) -> dict[str, str]:
    """
    Finds liblp super (either raw at offset 0 or inside GPT partition 'super') and extracts
    matching logical partitions to <out_dir>/<name>.img.
    """
    os.makedirs(out_dir, exist_ok=True)
    super_offset = 0
    entries = parse_gpt_entries(disk_path)
    for name, first_lba, _ in entries:
        if name == "super":
            super_offset = first_lba * SECTOR_SIZE
            break

    extracted: dict[str, str] = {}
    with open(disk_path, "rb") as f:
        f.seek(super_offset + LP_PARTITION_RESERVED_BYTES)
        geom = f.read(52)
        if len(geom) < 52:
            return extracted
        magic = struct.unpack_from("<I", geom, 0)[0]
        if magic != LP_METADATA_GEOMETRY_MAGIC:
            return extracted

        header_offset = super_offset + LP_PARTITION_RESERVED_BYTES + (2 * LP_METADATA_GEOMETRY_SIZE)
        f.seek(header_offset)
        hdr = f.read(128)
        hdr_magic, _maj, _min, hdr_sz = struct.unpack("<IHHI", hdr[:12])
        if hdr_magic != LP_METADATA_HEADER_MAGIC:
            return extracted

        tables_offset = header_offset + hdr_sz
        part_off, part_count, part_entry_sz = struct.unpack("<III", hdr[80:92])
        ext_off, ext_count, ext_entry_sz = struct.unpack("<III", hdr[92:104])

        parts = []
        for i in range(part_count):
            f.seek(tables_offset + part_off + i * part_entry_sz)
            ent = f.read(part_entry_sz)
            pname = ent[:36].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            _attrs, first_ext, num_ext, _grp = struct.unpack("<IIII", ent[36:52])
            parts.append((pname, first_ext, num_ext))

        exts = []
        for i in range(ext_count):
            f.seek(tables_offset + ext_off + i * ext_entry_sz)
            ent = f.read(ext_entry_sz)
            num_sec, ttype, tdata, _tsrc = struct.unpack("<QIQI", ent[:24])
            exts.append((num_sec, ttype, tdata))

        for target in target_names:
            found = next((p for p in parts if p[0] in (target, f"{target}_a") and p[2] > 0), None)
            if not found:
                continue
            pname, first_ext, num_ext = found
            dest = os.path.join(out_dir, f"{target}.img")
            with open(dest, "wb") as out_f:
                for idx in range(first_ext, first_ext + num_ext):
                    num_sec, ttype, tdata = exts[idx]
                    blen = num_sec * SECTOR_SIZE
                    if ttype == LP_TARGET_TYPE_ZERO:
                        out_f.truncate(out_f.tell() + blen)
                        out_f.seek(0, os.SEEK_END)
                    elif ttype == LP_TARGET_TYPE_LINEAR:
                        f.seek(super_offset + tdata * SECTOR_SIZE)
                        rem = blen
                        while rem > 0:
                            buf = f.read(min(CHUNK_SIZE, rem))
                            if not buf:
                                raise RuntimeError(f"Unexpected EOF extracting '{pname}' from super")
                            out_f.write(buf)
                            rem -= len(buf)
            extracted[target] = dest
            print(f"Extracted super logical partition '{pname}' -> {dest} ({os.path.getsize(dest)} bytes)")
    return extracted


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build GPT+AVB(disabled)+super or extract GPT/super partitions")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build-super-gpt")
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--part", action="append", required=True, help="name=path")

    p_wrap = sub.add_parser("wrap-gpt")
    p_wrap.add_argument("--name", required=True)
    p_wrap.add_argument("--in", dest="inp", required=True)
    p_wrap.add_argument("--out", required=True)

    args = parser.parse_args()
    if args.cmd == "build-super-gpt":
        parsed = []
        for item in args.part:
            name, path = item.split("=", 1)
            parsed.append((name, path))
        build_super_and_gpt(parsed, args.out)
    elif args.cmd == "wrap-gpt":
        wrap_single_gpt(args.name, args.inp, args.out)
