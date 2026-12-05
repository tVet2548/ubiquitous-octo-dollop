#!/usr/bin/env python3
"""
Pure-Python Android liblp (super.img) dynamic partition unpacker.
Validates LP_METADATA_GEOMETRY_MAGIC (0x616c4467) and LP_METADATA_HEADER_MAGIC (0x414C5030),
and extracts partitions (e.g., system_a / system) using zero external C++ build dependencies.
"""
import os
import struct
import sys

LP_PARTITION_RESERVED_BYTES = 4096
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_TARGET_TYPE_LINEAR = 0
LP_TARGET_TYPE_ZERO = 1
LP_SECTOR_SIZE = 512


def unpack_super(super_path: str, out_dir: str, target_prefix: str = "system") -> str:
    os.makedirs(out_dir, exist_ok=True)
    with open(super_path, "rb") as f:
        f.seek(LP_PARTITION_RESERVED_BYTES)
        geom = f.read(52)
        magic, struct_size, _checksum, max_metadata_size, metadata_slot_count, logical_block_size = struct.unpack(
            "<II32sIII", geom
        )
        if magic != LP_METADATA_GEOMETRY_MAGIC:
            raise RuntimeError(
                f"Invalid LP_METADATA_GEOMETRY_MAGIC: 0x{magic:08x} (expected 0x{LP_METADATA_GEOMETRY_MAGIC:08x})"
            )

        header_offset = LP_PARTITION_RESERVED_BYTES + (2 * LP_METADATA_GEOMETRY_SIZE)
        f.seek(header_offset)
        hdr_raw = f.read(128)
        hdr_magic, major_ver, minor_ver, header_size = struct.unpack("<IHHI", hdr_raw[:12])
        if hdr_magic != LP_METADATA_HEADER_MAGIC:
            raise RuntimeError(f"Invalid LP_METADATA_HEADER_MAGIC: 0x{hdr_magic:08x}")

        tables_offset = header_offset + header_size
        # Descriptor layout after header_size: partitions, extents, groups, block_devices
        if major_ver == 10 and minor_ver >= 0:
            # v10.0 / v10.2 header: tables_size at 44, partitions descriptor at 80
            part_off, part_count, part_entry_sz = struct.unpack("<III", hdr_raw[80:92])
            ext_off, ext_count, ext_entry_sz = struct.unpack("<III", hdr_raw[92:104])
        else:
            part_off, part_count, part_entry_sz = struct.unpack("<III", hdr_raw[80:92])
            ext_off, ext_count, ext_entry_sz = struct.unpack("<III", hdr_raw[92:104])

        partitions = []
        for i in range(part_count):
            f.seek(tables_offset + part_off + i * part_entry_sz)
            entry = f.read(part_entry_sz)
            name = entry[:36].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            _attrs, first_ext_idx, num_extents, _group_idx = struct.unpack("<IIII", entry[36:52])
            partitions.append((name, first_ext_idx, num_extents))

        extents = []
        for i in range(ext_count):
            f.seek(tables_offset + ext_off + i * ext_entry_sz)
            entry = f.read(ext_entry_sz)
            num_sectors, target_type, target_data, _target_source = struct.unpack("<QIQI", entry[:24])
            extents.append((num_sectors, target_type, target_data))

        print(f"Found {len(partitions)} dynamic partitions: {[p[0] for p in partitions]}")

        selected = None
        for p in partitions:
            if p[0] in (target_prefix, f"{target_prefix}_a") and p[2] > 0:
                selected = p
                break
        if not selected:
            for p in partitions:
                if p[0].startswith(target_prefix) and p[2] > 0:
                    selected = p
                    break
        if not selected:
            raise RuntimeError(f"Could not find non-empty '{target_prefix}' partition inside super.img")

        name, first_idx, count = selected
        out_path = os.path.join(out_dir, "system.img")
        print(f"Extracting dynamic partition '{name}' ({count} extents) -> {out_path}")
        chunk_size = 4 * 1024 * 1024
        with open(out_path, "wb") as out_f:
            for ext_idx in range(first_idx, first_idx + count):
                num_sectors, target_type, target_data = extents[ext_idx]
                byte_len = num_sectors * LP_SECTOR_SIZE
                if target_type == LP_TARGET_TYPE_ZERO:
                    out_f.truncate(out_f.tell() + byte_len)
                    out_f.seek(0, os.SEEK_END)
                elif target_type == LP_TARGET_TYPE_LINEAR:
                    f.seek(target_data * LP_SECTOR_SIZE)
                    remaining = byte_len
                    while remaining > 0:
                        buf = f.read(min(chunk_size, remaining))
                        if not buf:
                            raise RuntimeError("Unexpected EOF reading linear extent from super.img")
                        out_f.write(buf)
                        remaining -= len(buf)
                else:
                    raise RuntimeError(f"Unsupported extent target_type={target_type}")
        return out_path


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(f"Usage: {sys.argv[0]} <super_raw.img> <out_dir> [partition_prefix]", file=sys.stderr)
        sys.exit(1)
    prefix = sys.argv[3] if len(sys.argv) > 3 else "system"
    result = unpack_super(sys.argv[1], sys.argv[2], prefix)
    print(f"Unpacked: {result}")
