# Chẩn đoán treo sau `audit: type=1403` (PixelOS 17 Portable)

## Bằng chứng đã có (từ 2 log trong `public/assets/aistudio/` + log bạn gửi)

| Cấu hình đã thử | Kết quả |
|---|---|
| virt, `-cpu max`, `tcg=multi`, ramdisk KSU | treo sau 1403 |
| virt, a57, `tcg=single`, 3 nhân, SwiftShader, ramdisk KSU | treo sau 1403 |
| virt, a57, `tcg=single`, 3 nhân, ANGLE, ramdisk KSU | treo sau 1403 |
| virt, a57, `tcg=single`, 4 nhân, ramdisk KSU | treo sau 1403 |
| mọi lần "fallback Stock" ở bản cũ | **chết ngay** `PCI bus not available for virtio-snd-pci / hda` (máy `ranchu` không có PCI bus) → chưa bao giờ thật sự boot Stock |

Kết luận có cơ sở:

1. **Không phải TCG threading** (multi và single đều treo y hệt) → workflow cũ ghi sai.
2. **Chưa chứng minh được KernelSU là thủ phạm**: chưa từng có lần boot Stock + `virt`.
3. QEMU rảnh (0–1,4 % CPU) và RAM đứng yên (451 MB) = guest bị **chặn**, không phải chậm.
4. Vùng treo: sau khi nạp policy, trước dòng đầu tiên của `init second_stage`
   (`restorecon /system/bin/init` → `execv` → khởi tạo log). Ứng viên: hook `execve` của KernelSU,
   `restorecon`/`file_contexts`, hoặc policy `precompiled_sepolicy` do CI tự dựng.

## Cách chạy phép thử (launcher mới tự làm)

Khi treo với KernelSU, launcher tự chạy lại bằng ramdisk **Stock** ("A/B"):

- Stock boot được → KernelSU là thủ phạm. Launcher tự đặt Chế độ Root = Stock.
- Stock cũng treo → KernelSU vô tội; nghi SELinux/exec init/`system.img`. Gửi 2 file
  `data/boot_primary.log` và `data/boot_ab-stock.log` để tìm tiếp.

Không dùng launcher: `Start_PixelOS17.bat` (mặc định Stock) hoặc `Start_PixelOS17.bat --ksu`.

Nếu chạy bằng `.bat`: bấm vào cửa sổ console sẽ vào chế độ Select và **đóng băng QEMU** (CPU 0 %).
Nhấn `Esc`/`Enter` nếu thấy tiêu đề cửa sổ có chữ "Select".

## Kỳ vọng hiệu năng (nói thẳng)

Android 17 ARM64 chạy bằng TCG (dịch lệnh) trên i5-3475S (Ivy Bridge, 2012) **sẽ không mượt**:
boot lạnh mất vài chục phút, UI chậm. Không cờ nào sửa được điều đó. Những gì có tác dụng thật:

- Emulator v37 **tự nâng RAM lên 4096 MB** cho API 37 dù cấu hình 2560/3072 → máy 8 GB + tiny11 sát giới hạn
  (từng gặp `failed to allocate 268435456 bytes`). Đóng ứng dụng khác, để pagefile tự động.
- NTFS compression (`compact /c`) trên `system.img`/`userdata.img` làm mỗi lần đọc tốn CPU giải nén →
  đã chuyển thành tuỳ chọn `--compact`. Nếu đã nén: `compact /u "rom_data\*.img"`.
- `thread=multi` (`--turbo`) có thể nhanh hơn nhưng **chưa kiểm chứng** trên cấu hình này; chỉ thử sau khi đã boot được.
- Launcher giờ chờ ADB tối đa 900 s và `sys.boot_completed` 1800 s (trước đây 360 s / 480 s,
  dễ cắt ngang một lần boot đang chạy bình thường).

## Lưu ý về `system.img`

`system.img` của OneOS PixelOS POCO F7 không phải GSI thuần: pipeline chỉ lấy phân vùng `system`, nên
`system_ext` / `product` bị thiếu (log: `DM_DEV_STATUS failed for system_ext/product`). init vẫn chạy
được, nhưng SystemUI (nằm trong `system_ext`) sẽ không có nếu ROM tách riêng các phân vùng đó.
