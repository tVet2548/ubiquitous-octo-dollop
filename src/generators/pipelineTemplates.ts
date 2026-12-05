import buildLauncherYml from '../../.github/workflows/build-launcher.yml?raw';
import pixelosLauncherPy from '../../launcher/pixelos_launcher.py?raw';
import launcherTestPy from '../../launcher/test_launcher.py?raw';
import launcherRequirementsTxt from '../../launcher/requirements.txt?raw';
import fetchGsiSh from '../../scripts/fetch_gsi.sh?raw';
import inspectGsiSh from '../../scripts/inspect_gsi.sh?raw';
import lpmakeGptPy from '../../scripts/lpmake_gpt.py?raw';
import lpunpackPy from '../../scripts/lpunpack.py?raw';
import patchKernelSuSh from '../../scripts/patch_kernelsu_ramdisk.sh?raw';
import resolveSdkPy from '../../scripts/resolve_sdk.py?raw';
import verifyBundleSh from '../../scripts/verify_portable_bundle.sh?raw';

export type BuildTarget = 'pixelos-gsi' | 'google-a17-pure' | 'both';
export type SysimgSource =
  | 'aosp-default-first'
  | 'aosp-default-only'
  | 'google-apis-first'
  | 'google-apis-only';
export type GkiPreference =
  | 'auto-6.12-to-6.6-to-6.1'
  | '6.12-only'
  | 'auto-6.6-to-6.1'
  | 'auto-6.1-to-6.6'
  | '6.6-only'
  | '6.1-only';
export type EmulatorTrack = 'auto-37-to-32' | 'v37.3.10' | 'v32.1.15';
export type MachineType = 'ranchu' | 'virt';
export type GpuBackend = 'swiftshader_indirect' | 'angle_indirect' | 'host';

export interface PipelineConfig {
  buildTarget: BuildTarget;
  gsiUrl: string;
  sysimgSource: SysimgSource;
  gkiPreference: GkiPreference;
  ksuReleaseTag: string;
  emulatorTrack: EmulatorTrack;
  machineType: MachineType;
  vmCores: number;
  memoryMb: number;
  gpuBackend: GpuBackend;
  cpuMax: boolean;
  verboseKmsg: boolean;
  selinuxPermissive: boolean;
  tcgMultiThread: boolean;
  disableBootAnim: boolean;
  autoInstallKsu: boolean;
  animationScale: string;
  splitVolumeMb: number;
  releaseTagPrefix: string;
}

export const DEFAULT_PIPELINE_CONFIG: PipelineConfig = {
  buildTarget: 'pixelos-gsi',
  gsiUrl: 'https://sourceforge.net/projects/oneos-mirror/files/images/OneOS_PixelOS17_POCOF7.img.gz/download',
  sysimgSource: 'aosp-default-first',
  gkiPreference: 'auto-6.12-to-6.6-to-6.1',
  ksuReleaseTag: 'latest',
  emulatorTrack: 'auto-37-to-32',
  machineType: 'virt',
  vmCores: 3,
  memoryMb: 2560,
  gpuBackend: 'swiftshader_indirect',
  cpuMax: false,
  verboseKmsg: true,
  selinuxPermissive: true,
  tcgMultiThread: false,
  disableBootAnim: true,
  autoInstallKsu: true,
  animationScale: '0.25',
  splitVolumeMb: 1900,
  releaseTagPrefix: 'pixelos17-vm',
};

export interface GeneratedFileItem {
  id: string;
  path: string;
  label: string;
  language: 'yaml' | 'bash' | 'python' | 'batch' | 'markdown';
  executable: boolean;
  stage: string;
  description: string;
  content: string;
}

export interface AssertionRule {
  id: string;
  stage: 'Stage 1: Acquisition' | 'Stage 2: Partitions' | 'Stage 3: KernelSU' | 'Stage 4: Portable VM';
  target: string;
  check: string;
  threshold: string;
  onFailure: string;
}

export const ASSERTION_MATRIX: AssertionRule[] = [
  {
    id: 'runner-space',
    stage: 'Stage 1: Acquisition',
    target: 'ubuntu-latest root filesystem',
    check: 'df --output=avail / after removing unused SDK/dotnet/ghc/boost',
    threshold: '>= 22,000,000 KB (~21 GB free)',
    onFailure: 'exit 1 before downloading GSI',
  },
  {
    id: 'gsi-payload-size',
    stage: 'Stage 1: Acquisition',
    target: 'gsi_download.bin',
    check: 'stat -c%s size check & file magic reject HTML/XML/ASCII text',
    threshold: '>= 104,857,600 bytes (100 MB) + binary magic',
    onFailure: 'Abort immediately if SourceForge/Drive returns HTML interstitial',
  },
  {
    id: 'gsi-extracted-size',
    stage: 'Stage 1: Acquisition',
    target: 'gsi_input.img',
    check: 'Decompress .gz/.xz/.zip, delete compressed archive, verify image size',
    threshold: '>= 524,288,000 bytes (500 MB)',
    onFailure: 'exit 1 if truncated archive',
  },
  {
    id: 'emulator-binaries',
    stage: 'Stage 1: Acquisition',
    target: 'Android Emulator (v37.3.10 / v32.1.15) + ADB',
    check: 'CI HTTP 200 pre-flight + verify emulator.exe, qemu-system-aarch64(-headless).exe, adb.exe & Qt5/Qt6 DLLs',
    threshold: 'PE32+ x86-64 executable magic verified via file (v37.3.10 -> v32.1.15 -> v31.3.15)',
    onFailure: 'Fall back cleanly or exit 1 if binary missing',
  },
  {
    id: 'gpu-backend-dlls',
    stage: 'Stage 1: Acquisition',
    target: 'SwiftShader & DX11 ANGLE DLLs (Intel HD 4000)',
    check: 'Verify both lib64/gles_swiftshader & lib64/gles_angle exist; dynamically clean & copy selected backend DLLs into qemu/windows-x86_64/',
    threshold: 'No cross-shadowing between SwiftShader and ANGLE DLLs beside qemu-system-aarch64.exe',
    onFailure: 'exit 1 if gles_swiftshader or gles_angle DLLs missing',
  },
  {
    id: 'sparse-convert',
    stage: 'Stage 2: Partitions',
    target: 'Android Sparse Image header (pixelos-gsi)',
    check: 'Detect magic 0xED26FF3A at offset 0 -> run simg2img -> rm sparse (skipped cleanly in google-a17-pure)',
    threshold: 'Raw disk image produced or untouched native Google image kept',
    onFailure: 'simg2img non-zero exit aborts pixelos-gsi build',
  },
  {
    id: 'super-unpack',
    stage: 'Stage 2: Partitions',
    target: 'Dynamic super.img & GPT+AVB0+super assembly',
    check: 'pixelos-gsi: Extract MysticGSI raw system, patch vendor/ramdisk fstab.ranchu, wrap GPT+AVB0(flags=3)+super; google-a17-pure: keep native Google super system.img & vendor.img',
    threshold: 'Valid EFI PART + AVB0 (flags=3) + LP_METADATA_GEOMETRY_MAGIC (0x616c4467)',
    onFailure: 'lpmake_gpt.py / verify_portable_bundle.sh aborts build',
  },
  {
    id: 'system-fs',
    stage: 'Stage 2: Partitions',
    target: 'GSI / Native System Partition',
    check: 'pixelos-gsi verifies ext4 (0xEF53) or erofs (0xE0F5E1E2) superblock; google-a17-pure validates GPT/super magic',
    threshold: 'Valid ext4/erofs superblock or native GPT+super container',
    onFailure: 'exit 1 if unrecognized filesystem',
  },
  {
    id: 'sparse-userdata',
    stage: 'Stage 2: Partitions',
    target: 'rom_data/userdata.img (2GB cap)',
    check: 'truncate -s 2G + mkfs.ext4 -F -b 4096 -O encrypt,quota -L data + opt-in Windows NTFS compact /c (--compact)',
    threshold: '<= 2,147,483,648 bytes virtual (~7.5GB total extracted VM)',
    onFailure: 'mkfs.ext4 failure or > 2GB size aborts build',
  },
  {
    id: 'kmi-match',
    stage: 'Stage 3: KernelSU',
    target: 'kernel-ranchu KMI vs tiann/KernelSU ELF .modinfo',
    check: 'Regex Linux version X.Y.Z-androidNN-M -> fetch 4k aarch64 .ko + ksud + APK from single release -> verify ELF EM_AARCH64, major.minor (6.12), 4k page size, and no conflicting androidNN tag in vermagic',
    threshold: 'Valid EM_AARCH64 + matching 6.12-4k vermagic (supports GKI 6.12 utsrelease without androidNN literal)',
    onFailure: 'exit 1 if ELF arch, kernel major.minor, page size, or androidNN branch mismatches',
  },
  {
    id: 'ramdisk-cpio',
    stage: 'Stage 3: KernelSU',
    target: 'rom_data/ramdisk_stock.img & ramdisk_ksu.img',
    check: 'Preserve ramdisk_stock.img + ksud boot-patch -> assert init, init.real, kernelsu.ko byte size parity, virtio_blk.ko (+ clean fstab.ranchu in pixelos-gsi)',
    threshold: 'Both Stock & KSU ramdisks valid with byte-verified kernelsu.ko',
    onFailure: 'exit 1 if any CPIO entry missing or byte size mismatch',
  },
  {
    id: 'sdk-avb-bypass',
    stage: 'Stage 4: Portable VM',
    target: 'Mode-Aware SEPolicy / Second-Stage Init & generic_arm64 config.ini',
    check: 'pixelos-gsi precompiles SELinux 3.10 CILs, patches init.ranchu.rc (loglevel 7 + kmsg breadcrumbs + early adbd), omits VerifiedBootParams.textproto; google-a17-pure preserves native VerifiedBootParams.textproto & build.prop',
    threshold: 'Valid SEPolicy/AVB per vm_mode + second_stage trace hooks + hw.device.name=generic_arm64',
    onFailure: 'verify_portable_bundle.sh exits 1',
  },
  {
    id: 'portable-paths',
    stage: 'Stage 4: Portable VM',
    target: 'Virt TCG Launch (3c/2560MB) + CPU-aware Audit-1403 Diagnostics',
    check: 'Assert zero __...__ placeholders in Start_PixelOS17.bat, safe -machine type=virt -accel tcg,thread=single defaults, --stock/--safe/--turbo/--angle/--swiftshader flags, su -c id check, and Stock-vs-KernelSU A/B retry on audit-1403 stall',
    threshold: 'All required ROM files, Qt5/Qt6 DLLs, gles_angle, and PE32+ binaries verified',
    onFailure: 'verify_portable_bundle.sh exits 1',
  },
  {
    id: 'launcher-pyinstaller',
    stage: 'Stage 4: Portable VM',
    target: 'PixelOS_Launcher.exe & tools/scrcpy/scrcpy.exe',
    check: 'windows-latest PyInstaller (--collect-all customtkinter windnd) + Genymobile/scrcpy win64',
    threshold: 'EXE >= 5 MB + tools/scrcpy/scrcpy.exe present',
    onFailure: 'build-launcher.yml throws terminating PowerShell error',
  },
  {
    id: 'release-split',
    stage: 'Stage 4: Portable VM',
    target: 'Fast 7z Multi-Volume Release Archives (-mx=1)',
    check: '7z a -t7z -mx=1 -mmt=on + byte count check on every .7z.* part before upload',
    threshold: '< 2,040,109,465 bytes (1.9 GiB hard cap)',
    onFailure: 'exit 1 before GitHub Release upload',
  },
];

function buildQemuTcgFlag(config: PipelineConfig, tcgModeVar?: string): string {
  const parts = ['-qemu', '-machine', `type=${config.machineType}`];
  if (config.cpuMax) {
    parts.push('-cpu', 'max');
  }
  const mode = tcgModeVar ?? (config.tcgMultiThread ? 'multi' : 'single');
  parts.push('-accel', `tcg,thread=${mode}`);
  parts.push('-no-reboot');
  return parts.join(' ');
}

function buildFeatureFlags(config: PipelineConfig): string {
  return config.machineType === 'ranchu'
    ? '-WindowsHypervisorPlatform,-Vulkan,-VirtioVsockPipe,-VirtioInput'
    : '-WindowsHypervisorPlatform,-Vulkan,-VirtioVsockPipe,-VirtioInput';
}

export function generateWorkflowYaml(config: PipelineConfig): string {
  const noAnimFlag = config.disableBootAnim ? '-no-boot-anim' : '';
  const defaultTcgMode = config.tcgMultiThread ? 'multi' : 'single';
  const qemuFlagInWorkflow = buildQemuTcgFlag(config, '$TCG_MODE');
  const featureFlags = buildFeatureFlags(config);
  const gsiUrlEscaped = config.gsiUrl;

  return `name: Build PixelOS 17 & Google Android 17 Portable VM

on:
  push:
    branches:
      - main
      - master
  workflow_dispatch:
    inputs:
      build_target:
        description: "Portable VM target (PixelOS 17 GSI, Full Google Android 17, or Both)"
        required: true
        type: choice
        default: "${config.buildTarget}"
        options:
          - "pixelos-gsi"
          - "google-a17-pure"
          - "both"
      gsi_url:
        description: "Direct download URL for PixelOS 17 GSI (.img.gz / .img.xz / .zip / .img)"
        required: true
        default: "${gsiUrlEscaped}"
      sysimg_source:
        description: "Google Ranchu sysimg source priority (aosp-default-first = lightest Pure AOSP)"
        required: true
        type: choice
        default: "${config.sysimgSource}"
        options:
          - "aosp-default-first"
          - "aosp-default-only"
          - "google-apis-first"
          - "google-apis-only"
      gki_preference:
        description: "GKI kernel selection policy for KernelSU LKM matching"
        required: true
        type: choice
        default: "${config.gkiPreference}"
        options:
          - "auto-6.12-to-6.6-to-6.1"
          - "6.12-only"
          - "auto-6.6-to-6.1"
          - "auto-6.1-to-6.6"
          - "6.6-only"
          - "6.1-only"
      ksu_release_tag:
        description: "Official tiann/KernelSU release tag ('latest' or exact tag e.g. v3.3.1)"
        required: true
        default: "${config.ksuReleaseTag}"
      emulator_track:
        description: "Android Emulator binary track (v37.3.10 recommended for Android 17 GKI 6.12)"
        required: true
        type: choice
        default: "${config.emulatorTrack}"
        options:
          - "auto-37-to-32"
          - "v37.3.10"
          - "v32.1.15"
      tcg_mode:
        description: "QEMU TCG threading mode ('single' is the conservative default; 'multi' is faster but unverified. The stall after 'audit: type=1403' was reproduced with BOTH modes, so it is not caused by this setting)"
        required: true
        type: choice
        default: "${defaultTcgMode}"
        options:
          - "single"
          - "multi"
      vm_cores:
        description: "CPU cores allocated to QEMU/Emulator (3 recommended for 8GB host stability on i5-3475S)"
        required: true
        default: "${config.vmCores}"
      vm_memory_mb:
        description: "RAM in MB allocated to VM (2560 MB safe for 8GB commit charge)"
        required: true
        default: "${config.memoryMb}"
      gpu_backend:
        description: "Emulator GPU backend (swiftshader_indirect stable CPU; angle_indirect DX11 HD 4000)"
        required: true
        type: choice
        default: "${config.gpuBackend}"
        options:
          - "swiftshader_indirect"
          - "angle_indirect"
      split_volume_mb:
        description: "7z multi-volume split size in MB (must stay under 2000MB for GitHub Releases)"
        required: true
        default: "${config.splitVolumeMb}"

permissions:
  contents: write

env:
  WORKDIR: /tmp/vm_build
  GSI_URL: \${{ inputs.gsi_url || '${gsiUrlEscaped}' }}
  SYSIMG_SOURCE: \${{ inputs.sysimg_source || '${config.sysimgSource}' }}
  GKI_PREFERENCE: \${{ inputs.gki_preference || '${config.gkiPreference}' }}
  KSU_RELEASE_TAG: \${{ inputs.ksu_release_tag || '${config.ksuReleaseTag}' }}
  EMULATOR_TRACK: \${{ inputs.emulator_track || '${config.emulatorTrack}' }}
  TCG_MODE: \${{ inputs.tcg_mode || '${defaultTcgMode}' }}
  VM_CORES: \${{ inputs.vm_cores || '${config.vmCores}' }}
  VM_MEMORY_MB: \${{ inputs.vm_memory_mb || '${config.memoryMb}' }}
  GPU_BACKEND: \${{ inputs.gpu_backend || '${config.gpuBackend}' }}
  SPLIT_VOLUME_MB: \${{ inputs.split_volume_mb || '${config.splitVolumeMb}' }}

jobs:
  plan-targets:
    runs-on: ubuntu-latest
    outputs:
      targets: \${{ steps.set-matrix.outputs.targets }}
    steps:
      - id: set-matrix
        run: |
          TARGET="\${{ inputs.build_target || '${config.buildTarget}' }}"
          if [ "$TARGET" = "both" ]; then
            echo 'targets=["pixelos-gsi","google-a17-pure"]' >> "$GITHUB_OUTPUT"
          elif [ "$TARGET" = "google-a17-pure" ]; then
            echo 'targets=["google-a17-pure"]' >> "$GITHUB_OUTPUT"
          else
            echo 'targets=["pixelos-gsi"]' >> "$GITHUB_OUTPUT"
          fi

  build-portable-vm:
    needs: plan-targets
    runs-on: ubuntu-latest
    timeout-minutes: 90
    strategy:
      fail-fast: false
      matrix:
        vm_mode: \${{ fromJson(needs.plan-targets.outputs.targets) }}

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Configure target metadata, reclaim runner disk, and verify capacity
        run: |
          set -euo pipefail
          VM_MODE="\${{ matrix.vm_mode }}"
          if [ "$VM_MODE" = "google-a17-pure" ]; then
            PORTABLE_DIR_NAME="Google_Android17_Portable"
            VM_DISPLAY_NAME="Google Android 17 Pure"
            RELEASE_TAG="google-a17-vm-\${{ github.run_number }}"
            RELEASE_TITLE="Google Android 17 Pure Portable VM (Build #\${{ github.run_number }})"
          else
            PORTABLE_DIR_NAME="PixelOS17_Portable"
            VM_DISPLAY_NAME="PixelOS 17 GSI"
            RELEASE_TAG="${config.releaseTagPrefix}-\${{ github.run_number }}"
            RELEASE_TITLE="PixelOS 17 Portable VM (Build #\${{ github.run_number }})"
          fi
          {
            echo "VM_MODE=$VM_MODE"
            echo "PORTABLE_DIR_NAME=$PORTABLE_DIR_NAME"
            echo "VM_DISPLAY_NAME=$VM_DISPLAY_NAME"
            echo "RELEASE_TAG=$RELEASE_TAG"
            echo "RELEASE_TITLE=$RELEASE_TITLE"
          } >> "$GITHUB_ENV"

          echo "=== Disk usage before cleanup (target=$VM_MODE -> $PORTABLE_DIR_NAME) ==="
          df -h /
          sudo rm -rf \\
            /usr/local/lib/android \\
            /usr/share/dotnet \\
            /opt/ghc \\
            /usr/local/share/boost \\
            /usr/local/share/chromium \\
            /opt/hostedtoolcache/CodeQL || true
          sudo docker system prune -af || true
          echo "=== Disk usage after cleanup ==="
          df -h /
          FREE_KB=$(df --output=avail / | tail -n 1 | tr -d ' ')
          echo "Available KB on /: $FREE_KB"
          if [ "$FREE_KB" -lt 22000000 ]; then
            echo "ERROR: Insufficient free disk space (< 22GB) after cleanup."
            exit 1
          fi
          mkdir -p "$WORKDIR" "$WORKDIR/sdk" "$WORKDIR/gsi" "$WORKDIR/ksu" "$WORKDIR/$PORTABLE_DIR_NAME"
          chmod +x scripts/*.sh scripts/*.py

      - name: Verify Android Emulator download URL (HTTP 200)
        run: |
          set -euo pipefail
          URL37="https://dl.google.com/android/repository/emulator-windows_x64-16970787.zip"
          URL32="https://dl.google.com/android/repository/emulator-windows_x64-10696886.zip"
          if [ "$EMULATOR_TRACK" = "v32.1.15" ]; then
            STATUS=$(curl -sIL -o /dev/null -w "%{http_code}" "$URL32")
            echo "HTTP status for Emulator v32.1.15 ($URL32) -> $STATUS"
            [ "$STATUS" = "200" ]
          elif [ "$EMULATOR_TRACK" = "v37.3.10" ]; then
            STATUS=$(curl -sIL -o /dev/null -w "%{http_code}" "$URL37")
            echo "HTTP status for Emulator v37.3.10 ($URL37) -> $STATUS"
            [ "$STATUS" = "200" ]
          else
            STATUS37=$(curl -sIL -o /dev/null -w "%{http_code}" "$URL37")
            STATUS32=$(curl -sIL -o /dev/null -w "%{http_code}" "$URL32")
            echo "HTTP status: v37.3.10 -> $STATUS37 | v32.1.15 -> $STATUS32"
            if [ "$STATUS37" != "200" ] && [ "$STATUS32" != "200" ]; then
              echo "ERROR: Both Emulator v37.3.10 and v32.1.15 URLs failed HTTP 200 check!"
              exit 1
            fi
          fi

      - name: Install required Linux image, archive, and filesystem utilities
        run: |
          set -euo pipefail
          sudo apt-get update -qq
          sudo apt-get install -y --no-install-recommends \\
            aria2 \\
            curl \\
            jq \\
            file \\
            binutils \\
            build-essential \\
            flex \\
            bison \\
            pkg-config \\
            p7zip-full \\
            pigz \\
            xz-utils \\
            unzip \\
            cpio \\
            lz4 \\
            zstd \\
            e2fsprogs \\
            erofs-utils \\
            android-sdk-libsparse-utils \\
            secilc \\
            python3 \\
            python3-lxml \\
            xxd

      - name: Build upstream SELinux 3.10 (libsepol + secilc) for Android 17 policycaps
        if: matrix.vm_mode == 'pixelos-gsi'
        run: |
          set -euo pipefail
          SELINUX_SRC="/tmp/selinux-3.10"
          rm -rf "$SELINUX_SRC" /tmp/selinux-3.10.tar.gz
          if curl -fsSL --retry 3 "https://github.com/SELinuxProject/selinux/archive/refs/tags/3.10.tar.gz" -o /tmp/selinux-3.10.tar.gz; then
            tar -xzf /tmp/selinux-3.10.tar.gz -C /tmp
            rm -f /tmp/selinux-3.10.tar.gz
            make -C "$SELINUX_SRC/libsepol" -j"$(nproc)" PREFIX=/usr/local
            sudo make -C "$SELINUX_SRC/libsepol" PREFIX=/usr/local LIBDIR=/usr/local/lib SHLIBDIR=/usr/local/lib install
            sudo ldconfig
            make -C "$SELINUX_SRC/secilc" secilc -j"$(nproc)" \\
              CPPFLAGS="-I$SELINUX_SRC/libsepol/include" \\
              LDFLAGS="-L$SELINUX_SRC/libsepol/src -Wl,-rpath,/usr/local/lib"
            sudo install -m 0755 "$SELINUX_SRC/secilc/secilc" /usr/local/bin/secilc
            rm -rf "$SELINUX_SRC"
            echo "Installed upstream secilc: $(/usr/local/bin/secilc --version 2>&1 || true)"
          else
            echo "WARNING: Failed to download SELinux 3.10 tarball; falling back to distro secilc."
          fi

      - name: Stage 1A — Download and verify PixelOS 17 GSI image
        if: matrix.vm_mode == 'pixelos-gsi'
        run: |
          set -euo pipefail
          bash scripts/fetch_gsi.sh "$GSI_URL" "$WORKDIR/gsi"
          df -h /

      - name: Stage 2 — Dissect GSI, unpack sparse/super, and build 2GB sparse userdata
        if: matrix.vm_mode == 'pixelos-gsi'
        run: |
          set -euo pipefail
          bash scripts/inspect_gsi.sh "$WORKDIR/gsi" "$WORKDIR/$PORTABLE_DIR_NAME/rom_data"
          df -h /

      - name: Stage 1B & 3 — Resolve Emulator ($EMULATOR_TRACK), ARM64 Ranchu, SDK, and patch KernelSU LKM
        env:
          GITHUB_TOKEN: \${{ secrets.GITHUB_TOKEN }}
        run: |
          set -euo pipefail
          python3 scripts/resolve_sdk.py \\
            --workdir "$WORKDIR/sdk" \\
            --portable-dir "$WORKDIR/$PORTABLE_DIR_NAME" \\
            --gki-preference "$GKI_PREFERENCE" \\
            --emulator-track "$EMULATOR_TRACK" \\
            --vm-mode "$VM_MODE" \\
            --sysimg-source "$SYSIMG_SOURCE" \\
            --ksu-release "$KSU_RELEASE_TAG" \\
            --ksu-workdir "$WORKDIR/ksu"
          bash scripts/patch_kernelsu_ramdisk.sh \\
            "$WORKDIR/$PORTABLE_DIR_NAME/rom_data" \\
            "$WORKDIR/ksu" \\
            "$WORKDIR/$PORTABLE_DIR_NAME/tools/apk" \\
            "$VM_MODE"
          rm -rf "$WORKDIR/sdk" "$WORKDIR/ksu"
          df -h /

      - name: Stage 4A — Assemble Portable VM configuration, Start_PixelOS17.bat, and run strict assertions
        run: |
          set -euo pipefail
          PORTABLE_DIR="$WORKDIR/$PORTABLE_DIR_NAME"
          mkdir -p "$PORTABLE_DIR/avd/PixelOS17.avd" "$PORTABLE_DIR/data" "$PORTABLE_DIR/tools/scrcpy"

          sed \\
            -e "s|__VM_CORES__|$VM_CORES|g" \\
            -e "s|__VM_MEMORY_MB__|$VM_MEMORY_MB|g" \\
            -e "s|__GPU_BACKEND__|$GPU_BACKEND|g" \\
            -e "s|__NO_ANIM_FLAGS__|${noAnimFlag}|g" \\
            -e "s|__QEMU_FEATURE_FLAGS__|${featureFlags}|g" \\
            -e "s|__QEMU_TCG_FLAGS__|${qemuFlagInWorkflow}|g" \\
            -e "s|__VM_DISPLAY_NAME__|$VM_DISPLAY_NAME|g" \\
            -e "s|__ANIM_SCALE__|${config.animationScale}|g" \\
            portable/Start_PixelOS17.bat > "$PORTABLE_DIR/Start_PixelOS17.bat"
          unix2dos "$PORTABLE_DIR/Start_PixelOS17.bat" 2>/dev/null || sed -i 's/$/\\r/' "$PORTABLE_DIR/Start_PixelOS17.bat"

          cp "$PORTABLE_DIR/rom_data/encryptionkey.img" "$PORTABLE_DIR/avd/PixelOS17.avd/encryptionkey.img"
          cp "$PORTABLE_DIR/rom_data/cache.img" "$PORTABLE_DIR/avd/PixelOS17.avd/cache.img"

          API_LEVEL=$(grep -E '^ro\\.build\\.version\\.sdk=' "$PORTABLE_DIR/rom_data/build.prop" | head -n1 | cut -d= -f2 | tr -d '[:space:]')
          cat > "$PORTABLE_DIR/avd/PixelOS17.ini" << EOF
          avd.ini.encoding=UTF-8
          path.rel=PixelOS17.avd
          target=android-$API_LEVEL
          EOF
          sed -i 's/^[[:space:]]*//' "$PORTABLE_DIR/avd/PixelOS17.ini"

          cat > "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini" << EOF
          AvdId=PixelOS17
          abi.type=arm64-v8a
          avd.ini.displayname=$VM_DISPLAY_NAME Portable
          avd.ini.encoding=UTF-8
          image.sysdir.1=rom_data/
          disk.cachePartition=yes
          disk.cachePartition.size=64M
          disk.dataPartition.size=2048M
          fastboot.forceColdBoot=yes
          hw.accelerometer=yes
          hw.audioInput=yes
          hw.battery=yes
          hw.camera.back=emulated
          hw.camera.front=emulated
          hw.cpu.arch=arm64
          hw.cpu.ncore=$VM_CORES
          hw.dPad=no
          hw.device.name=generic_arm64
          hw.gps=yes
          hw.gpu.enabled=yes
          hw.gpu.mode=$GPU_BACKEND
          hw.initialOrientation=Portrait
          hw.keyboard=yes
          hw.lcd.density=420
          hw.lcd.height=2400
          hw.lcd.width=1080
          hw.mainKeys=no
          hw.ramSize=$VM_MEMORY_MB
          hw.sdCard=no
          hw.sensors.orientation=yes
          hw.sensors.proximity=yes
          runtime.network.latency=none
          runtime.network.speed=full
          showDeviceFrame=no
          skin.dynamic=yes
          vm.heapSize=576
          EOF
          sed -i 's/^[[:space:]]*//' "$PORTABLE_DIR/avd/PixelOS17.avd/config.ini"

          bash scripts/verify_portable_bundle.sh "$PORTABLE_DIR" "$VM_MODE"

      - name: Stage 4B — Fast-compress split 7z archives (-mx=1 < 1.9GB) and generate SHA256SUMS
        run: |
          set -euo pipefail
          mkdir -p "$WORKDIR/release"
          cd "$WORKDIR"
          7z a -t7z -mx=1 -mmt=on "-v\${SPLIT_VOLUME_MB}m" \\
            "$WORKDIR/release/\${PORTABLE_DIR_NAME}.7z" \\
            "$PORTABLE_DIR_NAME"

          cd "$WORKDIR/release"
          for part in \${PORTABLE_DIR_NAME}.7z*; do
            BYTES=$(stat -c%s "$part")
            echo "Archive part: $part ($BYTES bytes)"
            if [ "$BYTES" -ge 2040109465 ]; then
              echo "ERROR: Release file $part exceeds 1.9GB safety threshold ($BYTES bytes)"
              exit 1
            fi
          done
          sha256sum \${PORTABLE_DIR_NAME}.7z* > SHA256SUMS.txt
          cat SHA256SUMS.txt

      - name: Stage 4C — Publish GitHub Release
        uses: softprops/action-gh-release@v2
        with:
          tag_name: \${{ env.RELEASE_TAG }}
          name: \${{ env.RELEASE_TITLE }}
          generate_release_notes: true
          body: |
            ### \${{ env.VM_DISPLAY_NAME }} Portable VM (Windows x64 — Zero Install)
            - **Build Mode**: \`\${{ env.VM_MODE }}\` (\`sysimg_source\`: \`\${{ env.SYSIMG_SOURCE }}\`)
            - **Emulator Engine**: Android Emulator track \`\${{ env.EMULATOR_TRACK }}\` (ARM64 ${config.machineType} + \`-accel tcg,thread=\${{ env.TCG_MODE }}\`)
            - **GKI & KernelSU**: \`\${{ env.GKI_PREFERENCE }}\` · \`tiann/KernelSU\` \`\${{ env.KSU_RELEASE_TAG }}\` (vermagic-verified LKM + \`KernelSU.apk\`, plus Stock \`ramdisk_stock.img\`)
            - **Hardware Target**: Intel Core i5-3475S (\`\${{ env.VM_CORES }}\` cores, \`\${{ env.VM_MEMORY_MB }}MB\` RAM) + Intel HD 4000 (\`0x0162\`, \`-gpu \${{ env.GPU_BACKEND }}\`)
            - **Storage**: 2GB sparse \`userdata.img\` + opt-in NTFS \`compact /c\` (\`--compact\`)
            - **Startup**: Extract \`.7z.001\` with 7-Zip, then run \`Start_PixelOS17.bat\` (default Stock boot; \`--ksu\`, \`--safe\`, \`--angle\`, \`--turbo\`, \`--compact\`) or \`PixelOS_Launcher.exe\`.
          files: |
            /tmp/vm_build/release/*.7z*
            /tmp/vm_build/release/SHA256SUMS.txt
`;
}

export function generateStartBatch(config: PipelineConfig): string {
  const noAnimFlag = config.disableBootAnim ? '-no-boot-anim' : '';
  const qemuFlag = buildQemuTcgFlag(config);
  const featureFlags = buildFeatureFlags(config);
  const displayName =
    config.buildTarget === 'google-a17-pure' ? 'Google Android 17 Pure' : 'PixelOS 17 GSI';
  const extraEmuFlags = [
    '-show-kernel',
    ...(config.verboseKmsg ? ['-verbose'] : []),
    ...(config.selinuxPermissive ? ['-selinux', 'permissive'] : []),
    '-no-window',
  ].join(' ');
  const postBootSpawn = config.autoInstallKsu
    ? `    start "" /b cmd /c ""%~f0" --post-boot %BOOT_TAG%"`
    : `    start "" /b cmd /c ""%~f0" --post-boot Stock"`;
  const apkInstallBlock = config.autoInstallKsu
    ? `if /i "%POST_BOOT_TAG%"=="KernelSU" (
    if exist "%KSU_APK%" "%ADB_EXE%" install -r -d "%KSU_APK%" >nul 2>&1
    "%ADB_EXE%" shell su -c id 2>nul | findstr /i "uid=0" >nul
    if errorlevel 1 (
        echo [POST-BOOT] KernelSU APK synced ^(grant ADB shell in KernelSU Manager if needed^).
    ) else (
        echo [POST-BOOT] KernelSU root verified ^(uid=0^) and Manager installed.
    )
)`
    : '';

  return `@echo off
setlocal enabledelayedexpansion

:: Zero-Install Portable Root Resolution
set "VM_ROOT=%~dp0"
if "%VM_ROOT:~-1%"=="\\" set "VM_ROOT=%VM_ROOT:~0,-1%"

set "ANDROID_SDK_ROOT=%VM_ROOT%"
set "ANDROID_SDK_HOME=%VM_ROOT%\\data"
set "ANDROID_AVD_HOME=%VM_ROOT%\\avd"
set "ANDROID_EMULATOR_HOME=%VM_ROOT%\\data\\.android"
set "EMU_DIR=%VM_ROOT%\\emulator"
set "QEMU_EXE=%EMU_DIR%\\qemu\\windows-x86_64\\qemu-system-aarch64-headless.exe"
if not exist "%QEMU_EXE%" set "QEMU_EXE=%EMU_DIR%\\qemu\\windows-x86_64\\qemu-system-aarch64.exe"
set "ADB_EXE=%EMU_DIR%\\platform-tools\\adb.exe"
set "KSU_APK=%VM_ROOT%\\tools\\apk\\KernelSU.apk"
set "ROM_DIR=%VM_ROOT%\\rom_data"

if "%~1"=="--post-boot" goto :post_boot

:: Parse optional runtime switches: --ksu, --stock, --safe, --turbo, --angle, --swiftshader, --compact
:: Default boots the Stock ramdisk: KernelSU has never been seen booting past 'audit: type=1403'.
set "USE_STOCK=1"
set "DO_COMPACT=0"
set "GPU_MODE=${config.gpuBackend}"
set "QEMU_EXTRA=${qemuFlag}"
for %%A in (%*) do (
    if /i "%%~A"=="--stock" set "USE_STOCK=1"
    if /i "%%~A"=="--ksu" set "USE_STOCK=0"
    if /i "%%~A"=="--compact" set "DO_COMPACT=1"
    if /i "%%~A"=="--safe" set "QEMU_EXTRA=-qemu -machine type=virt -accel tcg,thread=single -no-reboot"
    if /i "%%~A"=="--turbo" set "QEMU_EXTRA=-qemu -machine type=virt -cpu max -accel tcg,thread=multi -no-reboot"
    if /i "%%~A"=="--angle" set "GPU_MODE=angle_indirect"
    if /i "%%~A"=="--swiftshader" set "GPU_MODE=swiftshader_indirect"
)

set "RAMDISK_IMG=%ROM_DIR%\\ramdisk_ksu.img"
set "BOOT_TAG=KernelSU"
if "%USE_STOCK%"=="1" (
    set "RAMDISK_IMG=%ROM_DIR%\\ramdisk_stock.img"
    set "BOOT_TAG=Stock"
)
if not exist "%RAMDISK_IMG%" (
    if exist "%ROM_DIR%\\ramdisk_stock.img" (
        set "RAMDISK_IMG=%ROM_DIR%\\ramdisk_stock.img"
        set "BOOT_TAG=Stock"
    ) else if exist "%ROM_DIR%\\ramdisk.img" (
        set "RAMDISK_IMG=%ROM_DIR%\\ramdisk.img"
        set "BOOT_TAG=Fallback"
    )
)

if not exist "%ANDROID_SDK_HOME%\\.android" mkdir "%ANDROID_SDK_HOME%\\.android"
if not exist "%ANDROID_AVD_HOME%\\PixelOS17.avd" mkdir "%ANDROID_AVD_HOME%\\PixelOS17.avd"

:: Detect guest API level dynamically from rom_data\\build.prop (fallback 37)
set "API_LEVEL=37"
if exist "%ROM_DIR%\\build.prop" (
    for /f "tokens=2 delims==" %%A in ('findstr /b "ro.build.version.sdk=" "%ROM_DIR%\\build.prop" 2^>nul') do set "API_LEVEL=%%A"
)

:: Keep PixelOS17.ini portable across any Windows drive/folder
(
    echo avd.ini.encoding=UTF-8
    echo path=%ANDROID_AVD_HOME%\\PixelOS17.avd
    echo path.rel=PixelOS17.avd
    echo target=android-%API_LEVEL%
) > "%ANDROID_AVD_HOME%\\PixelOS17.ini"

if not exist "%QEMU_EXE%" (
    echo [ERROR] Missing qemu-system-aarch64 executable at "%QEMU_EXE%"
    pause
    exit /b 1
)

echo ============================================================================
echo   Portable Android VM ${displayName} (QEMU ARM64 + %BOOT_TAG%)
echo   Host Target: i5-3475S + Intel HD 4000 (0x0162) ^| ${config.vmCores} Cores / ${config.memoryMb} MB ^| GPU: %GPU_MODE% ^| API %API_LEVEL%
echo   Options: --ksu ^| --stock ^(default^) ^| --safe ^| --turbo ^| --angle ^| --swiftshader ^| --compact
echo ============================================================================
echo.

:: Configure GPU backend DLLs cleanly without cross-shadowing in qemu\\windows-x86_64
set "QEMU_DIR=%EMU_DIR%\\qemu\\windows-x86_64"
set "LIB64_DIR=%EMU_DIR%\\lib64"
set "QT_LIB_DIR=%LIB64_DIR%\\qt\\lib"
set "QT_PLUGINS_DIR=%LIB64_DIR%\\qt\\plugins"
set "SWIFT_DIR=%LIB64_DIR%\\gles_swiftshader"
set "ANGLE_DIR=%LIB64_DIR%\\gles_angle"

set "ANDROID_EMULATOR_LAUNCHER_DIR=%EMU_DIR%"
set "ANDROID_EMU_ENABLE_CRASH_REPORTING=0"
set "QT_QPA_PLATFORM_PLUGIN_PATH=%QT_PLUGINS_DIR%"
set "QT_PLUGIN_PATH=%QT_PLUGINS_DIR%"
set "QT_LOGGING_RULES=default.warning=false"
set "QT_OPENGL=software"
set "QMLSCENE_DEVICE=softwarecontext"

if /i "%GPU_MODE%"=="angle_indirect" (
    if exist "%QEMU_DIR%" (
        del /f /q "%QEMU_DIR%\\libEGL.dll" "%QEMU_DIR%\\libGLESv2.dll" "%QEMU_DIR%\\libGLES_CM.dll" >nul 2>&1
        if exist "%ANGLE_DIR%\\libEGL.dll" copy /Y "%ANGLE_DIR%\\libEGL.dll" "%QEMU_DIR%\\libEGL.dll" >nul 2>&1
        if exist "%ANGLE_DIR%\\libGLESv2.dll" copy /Y "%ANGLE_DIR%\\libGLESv2.dll" "%QEMU_DIR%\\libGLESv2.dll" >nul 2>&1
        if exist "%ANGLE_DIR%\\d3dcompiler_47.dll" copy /Y "%ANGLE_DIR%\\d3dcompiler_47.dll" "%QEMU_DIR%\\d3dcompiler_47.dll" >nul 2>&1
    )
    set "PATH=%ANGLE_DIR%;%QT_LIB_DIR%;%LIB64_DIR%;%QEMU_DIR%;%EMU_DIR%;%PATH%"
) else (
    if exist "%QEMU_DIR%" (
        del /f /q "%QEMU_DIR%\\d3dcompiler_47.dll" >nul 2>&1
        if exist "%SWIFT_DIR%\\libEGL.dll" copy /Y "%SWIFT_DIR%\\libEGL.dll" "%QEMU_DIR%\\libEGL.dll" >nul 2>&1
        if exist "%SWIFT_DIR%\\libGLESv2.dll" copy /Y "%SWIFT_DIR%\\libGLESv2.dll" "%QEMU_DIR%\\libGLESv2.dll" >nul 2>&1
        if exist "%SWIFT_DIR%\\libGLES_CM.dll" copy /Y "%SWIFT_DIR%\\libGLES_CM.dll" "%QEMU_DIR%\\libGLES_CM.dll" >nul 2>&1
    )
    set "PATH=%SWIFT_DIR%;%QT_LIB_DIR%;%LIB64_DIR%;%QEMU_DIR%;%EMU_DIR%;%PATH%"
)

:: Opt-in only (--compact): NTFS compression makes every random read of system.img/userdata.img
:: pay a decompression cost on the same CPU that TCG needs. Undo with: compact /u "rom_data\\*.img"
if "%DO_COMPACT%"=="1" if not exist "%ROM_DIR%\\.ntfs_compacted" (
    echo [STORAGE] Running first-boot NTFS compression on system.img and userdata.img...
    if exist "%ROM_DIR%\\system.img" compact /c "%ROM_DIR%\\system.img" >nul 2>&1
    if exist "%ROM_DIR%\\userdata.img" compact /c "%ROM_DIR%\\userdata.img" >nul 2>&1
    echo compacted>"%ROM_DIR%\\.ntfs_compacted"
)

:: Clean stale AVD running locks from previous crashed launches
if exist "%LOCALAPPDATA%\\Temp\\avd\\running" (
    tasklist /fi "imagename eq qemu-system-aarch64*" 2>nul | find /i "qemu-system-aarch64" >nul
    if errorlevel 1 del /f /q "%LOCALAPPDATA%\\Temp\\avd\\running\\*" >nul 2>&1
)

:: Ensure ADB daemon on port 5037 is alive before emulator launch
if exist "%ADB_EXE%" (
    echo [ADB] Starting ADB server on port 5037...
    "%ADB_EXE%" start-server >nul 2>&1
${postBootSpawn}
)

:: Sync encryptionkey.img and cache.img into AVD folder so avdInfo_getDevicePath computes androidboot.boot_devices=a003600.virtio_mmio
if exist "%ROM_DIR%\\encryptionkey.img" if not exist "%ANDROID_AVD_HOME%\\PixelOS17.avd\\encryptionkey.img" copy /Y "%ROM_DIR%\\encryptionkey.img" "%ANDROID_AVD_HOME%\\PixelOS17.avd\\encryptionkey.img" >nul 2>&1
if exist "%ROM_DIR%\\cache.img" if not exist "%ANDROID_AVD_HOME%\\PixelOS17.avd\\cache.img" copy /Y "%ROM_DIR%\\cache.img" "%ANDROID_AVD_HOME%\\PixelOS17.avd\\cache.img" >nul 2>&1

set ENC_ARG=
if exist "%ANDROID_AVD_HOME%\\PixelOS17.avd\\encryptionkey.img" (
    set "ENC_ARG=-encryption-key "%ANDROID_AVD_HOME%\\PixelOS17.avd\\encryptionkey.img""
) else if exist "%ROM_DIR%\\encryptionkey.img" (
    set "ENC_ARG=-encryption-key "%ROM_DIR%\\encryptionkey.img""
)

set CACHE_ARG=-no-cache
if exist "%ANDROID_AVD_HOME%\\PixelOS17.avd\\cache.img" set "CACHE_ARG=-cache "%ANDROID_AVD_HOME%\\PixelOS17.avd\\cache.img""

"%QEMU_EXE%" ^
  -avd PixelOS17 ^
  -sysdir "%ROM_DIR%" ^
  -kernel "%ROM_DIR%\\kernel-ranchu" ^
  -ramdisk "%RAMDISK_IMG%" ^
  -system "%ROM_DIR%\\system.img" ^
  -vendor "%ROM_DIR%\\vendor.img" ^
  %ENC_ARG% ^
  -data "%ROM_DIR%\\userdata.img" ^
  %CACHE_ARG% ^
  -cores ${config.vmCores} ^
  -memory ${config.memoryMb} ^
  -gpu %GPU_MODE% ^
  -accel off ^
  -feature ${featureFlags} ^
  -dns-server 8.8.8.8,1.1.1.1 ^
  -no-snapshot -no-snapshot-save -no-snapshot-load ^
  ${extraEmuFlags} ^
  ${noAnimFlag} ^
  %QEMU_EXTRA%

goto :eof

:post_boot
set "POST_BOOT_TAG=%~2"
"%ADB_EXE%" wait-for-device >nul 2>&1
set /a RETRIES=0
:wait_boot_loop
set "BOOT_VAL="
for /f "delims=" %%A in ('"%ADB_EXE%" shell getprop sys.boot_completed 2^>nul') do set "BOOT_VAL=%%A"
if "%BOOT_VAL%"=="1" goto :boot_ready
set /a RETRIES+=1
if %RETRIES% GEQ 360 exit /b 0
timeout /t 2 /nobreak >nul
goto :wait_boot_loop

:boot_ready
${apkInstallBlock}
"%ADB_EXE%" shell settings put global window_animation_scale ${config.animationScale} >nul 2>&1
"%ADB_EXE%" shell settings put global transition_animation_scale ${config.animationScale} >nul 2>&1
"%ADB_EXE%" shell settings put global animator_duration_scale ${config.animationScale} >nul 2>&1
echo [POST-BOOT] Animation scale set to ${config.animationScale}x.
exit /b 0
`;
}

export function buildReadme(config: PipelineConfig): string {
  return `# PixelOS 17 & Google Android 17 Portable VM Studio

Generated by **PixelOS VM Studio**. Push this repository bundle to GitHub — **\`Build PixelOS 17 & Google Android 17 Portable VM\`** builds up to 3 clean artifacts cleanly separated by branch/matrix target:

1. **\`Build PixelOS Desktop Launcher (Windows x64)\`** (\`windows-latest\`): Downloads latest \`Genymobile/scrcpy\` win64 into \`tools/scrcpy/\`, compiles standalone \`PixelOS_Launcher.exe\` with PyInstaller, and publishes \`PixelOS_Launcher_Portable.zip\`.
2. **\`Build PixelOS 17 Portable VM\`** (\`vm_mode=pixelos-gsi\`): Keeps your \`OneOS_PixelOS17_POCOF7.img.gz\` intact, extracts **only** \`kernel-ranchu\`, \`ramdisk.img\`, \`vendor.img\`, \`encryptionkey.img\`, and \`advancedFeatures.ini\` from the lightest Pure AOSP Android 17 (\`${config.sysimgSource}\`) image, precompiles SELinux 3.10 CILs, patches \`ramdisk_ksu.img\` with vermagic-verified \`tiann/KernelSU\` (\`${config.ksuReleaseTag}\`), and publishes \`PixelOS17_Portable.7z.*\`.
3. **\`Build Google Android 17 Pure Portable VM\`** (\`vm_mode=google-a17-pure\`): Packages the untouched official Google Android 17 Pure image (\`system.img\`, \`vendor.img\`, \`VerifiedBootParams.textproto\`, native \`6.12\` \`kernel-ranchu\`, \`ramdisk_stock.img\` + vermagic-verified \`ramdisk_ksu.img\`, 2GB sparse \`userdata.img\`) and publishes \`Google_Android17_Portable.7z.*\`.

## Configured Profile
- **Build Target**: \`${config.buildTarget}\` · **Sysimg Source**: \`${config.sysimgSource}\`
- **Default GSI URL**: \`${config.gsiUrl}\`
- **GKI Kernel Policy**: \`${config.gkiPreference}\` · **KernelSU Release**: \`${config.ksuReleaseTag}\` · **Emulator Track**: \`${config.emulatorTrack}\`
- **Hardware Profile**: Intel i5-3475S (${config.vmCores} cores, ${config.memoryMb} MB RAM) + Intel HD 4000 (\`0x0162\`) · \`-machine type=${config.machineType}\` · \`-accel tcg,thread=${config.tcgMultiThread ? 'multi' : 'single'}\` · \`${config.cpuMax ? '-cpu max' : 'stock cortex-a57/ranchu'}\` · \`-gpu ${config.gpuBackend}\`
- **Runtime Switches**: \`Start_PixelOS17.bat [--ksu | --stock | --safe | --turbo | --angle | --swiftshader | --compact]\` (Stock is the default) + Launcher CPU-aware \`audit: type=1403\` stall detection with automatic Stock-vs-KernelSU A/B retry & Virt OOM auto-fallback
`;
}

export function getAllGeneratedFiles(config: PipelineConfig): GeneratedFileItem[] {
  return [
    {
      id: 'workflow-yaml',
      path: '.github/workflows/build-portable-vm.yml',
      label: 'build-portable-vm.yml',
      language: 'yaml',
      executable: false,
      stage: 'Workflow 1 & 3 · Dual-Mode Ubuntu VM Builder',
      description: 'Matrix-based workflow building PixelOS17_Portable (pixelos-gsi), Google_Android17_Portable (google-a17-pure), or both without tag/disk collisions.',
      content: generateWorkflowYaml(config),
    },
    {
      id: 'launcher-workflow-yaml',
      path: '.github/workflows/build-launcher.yml',
      label: 'build-launcher.yml',
      language: 'yaml',
      executable: false,
      stage: 'Workflow 2 · Windows EXE + Scrcpy Builder',
      description: 'Fetches latest Genymobile/scrcpy win64, compiles PixelOS_Launcher.exe via PyInstaller, and publishes PixelOS_Launcher_Portable.zip.',
      content: buildLauncherYml,
    },
    {
      id: 'pixelos-launcher-py',
      path: 'launcher/pixelos_launcher.py',
      label: 'pixelos_launcher.py',
      language: 'python',
      executable: false,
      stage: 'Desktop GUI · CustomTkinter + windnd',
      description: 'Zero-install Windows launcher with Win32 Job Object guard, Emulator 37 Virt defaults (3c/2560MB), CPU-aware audit-1403 stall detection with automatic Stock-vs-KernelSU A/B retry, SwiftShader/DX11 ANGLE DLL switcher, and OOM fallback.',
      content: pixelosLauncherPy,
    },
    {
      id: 'launcher-test-py',
      path: 'launcher/test_launcher.py',
      label: 'test_launcher.py',
      language: 'python',
      executable: false,
      stage: 'Desktop GUI · Headless tests',
      description: 'Asserts stall classification and the _vm_worker A/B fallback flow without GUI or emulator; run by build-launcher.yml before PyInstaller.',
      content: launcherTestPy,
    },
    {
      id: 'launcher-requirements',
      path: 'launcher/requirements.txt',
      label: 'requirements.txt',
      language: 'markdown',
      executable: false,
      stage: 'Desktop GUI · Dependencies',
      description: 'Python dependencies for compiling PixelOS_Launcher.exe on windows-latest.',
      content: launcherRequirementsTxt,
    },
    {
      id: 'start-bat',
      path: 'portable/Start_PixelOS17.bat',
      label: 'Start_PixelOS17.bat',
      language: 'batch',
      executable: false,
      stage: 'Stage 4 · Self-Healing Startup Script',
      description: 'Boots Stock by default; supports --ksu/--stock/--safe/--turbo/--angle/--swiftshader/--compact flags, non-shadowing GPU DLL switching, and post-boot su -c id verification.',
      content: generateStartBatch(config),
    },
    {
      id: 'fetch-gsi',
      path: 'scripts/fetch_gsi.sh',
      label: 'fetch_gsi.sh',
      language: 'bash',
      executable: true,
      stage: 'Stage 1 · GSI Acquisition',
      description: 'Multi-connection aria2c/curl downloader with SourceForge Wget UA handling, HTML rejection, and archive cleanup.',
      content: fetchGsiSh,
    },
    {
      id: 'resolve-sdk',
      path: 'scripts/resolve_sdk.py',
      label: 'resolve_sdk.py',
      language: 'python',
      executable: true,
      stage: 'Stage 1 & 3 · Emulator + Dual-Mode SDK + KernelSU KMI',
      description: 'Resolves Emulator v37/v32, extracts Pure AOSP or Google APIs Ranchu files, handles pixelos-gsi SELinux 3.10 + google-a17-pure untouched system/vendor, and enforces KernelSU .ko vermagic match.',
      content: resolveSdkPy,
    },
    {
      id: 'inspect-gsi',
      path: 'scripts/inspect_gsi.sh',
      label: 'inspect_gsi.sh',
      language: 'bash',
      executable: true,
      stage: 'Stage 2 · Partition Anatomy',
      description: 'Handles sparse-to-raw simg2img, super.img detection, ext4/erofs magic check -> gsi_system.raw, and 2GB encrypt/quota userdata creation.',
      content: inspectGsiSh,
    },
    {
      id: 'lpmake-gpt-py',
      path: 'scripts/lpmake_gpt.py',
      label: 'lpmake_gpt.py',
      language: 'python',
      executable: true,
      stage: 'Stage 2 & 3 · GPT + AVB0 + liblp Super Builder',
      description: 'Pure-Python builder/extractor for GPT disks, disabled AVB0 vbmeta (flags=3), and liblp v10.0 super partitions.',
      content: lpmakeGptPy,
    },
    {
      id: 'lpunpack-py',
      path: 'scripts/lpunpack.py',
      label: 'lpunpack.py',
      language: 'python',
      executable: true,
      stage: 'Stage 2 · Dynamic Partition Extractor',
      description: 'Zero-dependency pure-Python liblp super.img parser validating 0x616c4467 geometry and 0x414C5030 header magic.',
      content: lpunpackPy,
    },
    {
      id: 'patch-ksu',
      path: 'scripts/patch_kernelsu_ramdisk.sh',
      label: 'patch_kernelsu_ramdisk.sh',
      language: 'bash',
      executable: true,
      stage: 'Stage 3 · KernelSU LKM Patcher',
      description: 'Patches ramdisk_stock.img -> ramdisk_ksu.img via official ksud boot-patch --ramdisk and asserts CPIO byte parity for kernelsu.ko, init, init.real & virtio_blk.ko.',
      content: patchKernelSuSh,
    },
    {
      id: 'verify-bundle',
      path: 'scripts/verify_portable_bundle.sh',
      label: 'verify_portable_bundle.sh',
      language: 'bash',
      executable: true,
      stage: 'Stage 4 · Integrity Gate',
      description: 'Mode-aware assertion gate checking unresolved placeholders, generic_arm64 config.ini, PE32+ binaries, SwiftShader/ANGLE DLLs, SEPolicy/AVB, and 2GB userdata.',
      content: verifyBundleSh,
    },
    {
      id: 'readme',
      path: 'README.md',
      label: 'README.md',
      language: 'markdown',
      executable: false,
      stage: 'Documentation',
      description: 'Repository deployment instructions covering all 3 release targets (Launcher EXE, PixelOS 17 GSI VM, and Google Android 17 Pure VM).',
      content: buildReadme(config),
    },
  ];
}
