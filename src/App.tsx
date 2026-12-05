import { useMemo, useState } from 'react';
import {
  Check,
  Copy,
  Download,
  FileCode2,
  FolderArchive,
  HardDrive,
  RotateCcw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Terminal,
} from 'lucide-react';
import {
  ASSERTION_MATRIX,
  BuildTarget,
  DEFAULT_PIPELINE_CONFIG,
  EmulatorTrack,
  GkiPreference,
  GpuBackend,
  MachineType,
  PipelineConfig,
  SysimgSource,
  getAllGeneratedFiles,
} from './generators/pipelineTemplates';
import { buildZipBlob } from './utils/zipBuilder';

type ActiveTab = 'studio' | 'workflow' | 'scripts' | 'matrix';
type StageFilter =
  | 'All'
  | 'Stage 1: Acquisition'
  | 'Stage 2: Partitions'
  | 'Stage 3: KernelSU'
  | 'Stage 4: Portable VM';

interface StageSpec {
  id: number;
  title: string;
  summary: string;
  inputs: string;
  outputs: string;
  commands: string[];
  criticalGuard: string;
}

function downloadTextFile(filename: string, content: string): void {
  const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
}

export default function App() {
  const [config, setConfig] = useState<PipelineConfig>(DEFAULT_PIPELINE_CONFIG);
  const [activeTab, setActiveTab] = useState<ActiveTab>('studio');
  const [selectedWorkflowId, setSelectedWorkflowId] = useState<'workflow-yaml' | 'launcher-workflow-yaml'>('workflow-yaml');
  const [selectedStageId, setSelectedStageId] = useState<number>(1);
  const [selectedFileId, setSelectedFileId] = useState<string>('pixelos-launcher-py');
  const [matrixStage, setMatrixStage] = useState<StageFilter>('All');
  const [matrixQuery, setMatrixQuery] = useState<string>('');
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [exportState, setExportState] = useState<'idle' | 'exported'>('idle');

  const generatedFiles = useMemo(() => getAllGeneratedFiles(config), [config]);
  const workflowFiles = useMemo(
    () => generatedFiles.filter((f) => f.id === 'workflow-yaml' || f.id === 'launcher-workflow-yaml'),
    [generatedFiles],
  );
  const workflowFile = useMemo(
    () => workflowFiles.find((f) => f.id === selectedWorkflowId) ?? workflowFiles[0],
    [workflowFiles, selectedWorkflowId],
  );
  const scriptFiles = useMemo(
    () => generatedFiles.filter((f) => f.id !== 'workflow-yaml' && f.id !== 'launcher-workflow-yaml'),
    [generatedFiles],
  );
  const activeScriptFile = useMemo(
    () => scriptFiles.find((f) => f.id === selectedFileId) ?? scriptFiles[0],
    [scriptFiles, selectedFileId],
  );

  const isUrlValid = useMemo(() => {
    try {
      const parsed = new URL(config.gsiUrl.trim());
      return parsed.protocol === 'https:' || parsed.protocol === 'http:';
    } catch {
      return false;
    }
  }, [config.gsiUrl]);

  const activeVmMode = config.buildTarget === 'google-a17-pure' ? 'google-a17-pure' : 'pixelos-gsi';
  const activeTcgThread = config.tcgMultiThread ? 'multi' : 'single';

  const stages: StageSpec[] = useMemo(
    () => [
      {
        id: 1,
        title: `01. Runner Cleanup & Emulator (${config.emulatorTrack})`,
        summary:
          `Reclaims ~20 GB on ubuntu-latest, validates target matrix (${config.buildTarget}), resolves Emulator track ${config.emulatorTrack} (v37.3.10 -> v32.1.15 fallback), verifies SwiftShader + DX11 ANGLE DLLs, and fetches GSI when needed.`,
        inputs: config.buildTarget === 'google-a17-pure' ? `Google Sysimg: ${config.sysimgSource}` : config.gsiUrl,
        outputs: `qemu/windows-x86_64/qemu-system-aarch64(-headless).exe (${config.emulatorTrack}) · gles_swiftshader & gles_angle · kernel-ranchu`,
        commands: [
          'curl -sIL -o /dev/null -w "%{http_code}" https://dl.google.com/android/repository/emulator-windows_x64-16970787.zip',
          ...(config.buildTarget !== 'google-a17-pure'
            ? ['aria2c -x 8 -s 8 --user-agent="Wget/1.21.4" "$GSI_URL"']
            : ['# Skips fetch_gsi.sh when vm_mode == google-a17-pure']),
          `python3 scripts/resolve_sdk.py --vm-mode ${activeVmMode} --sysimg-source ${config.sysimgSource} --gki-preference ${config.gkiPreference} --ksu-release ${config.ksuReleaseTag} --emulator-track ${config.emulatorTrack}`,
        ],
        criticalGuard:
          'Verifies both Qt6 (v37+) and Qt5 (v32.x) DLL pairs and isolates gles_swiftshader vs gles_angle so neither shadows the other.',
      },
      {
        id: 2,
        title: '02. Partition Prep & 2GB Userdata',
        summary:
          config.buildTarget === 'google-a17-pure'
            ? 'Preserves untouched Google Android 17 super system.img, vendor.img, VerifiedBootParams.textproto, and native 6.12 kernel while provisioning a clean 2 GB encrypt/quota userdata.img.'
            : 'Preserves OneOS PixelOS 17 GSI system payload intact, extracts ONLY kernel/ramdisk/vendor/dlkm from lightest Pure AOSP base, and formats a 2 GB encrypt/quota userdata.img.',
        inputs: config.buildTarget === 'google-a17-pure' ? 'Official Google API 37 Ranchu system-image' : 'gsi_input.img (OneOS PixelOS 17 GSI)',
        outputs: config.buildTarget === 'google-a17-pure' ? 'Untouched system.img + vendor.img + VerifiedBootParams.textproto + 2GB userdata.img' : 'rom_data/gsi_system.raw + AOSP Ranchu vendor/kernel + 2GB userdata.img',
        commands: [
          ...(config.buildTarget !== 'google-a17-pure'
            ? [
                'simg2img gsi_input.img gsi_raw.img && rm -f gsi_input.img',
                'python3 scripts/lpunpack.py gsi_raw.img rom_data system',
              ]
            : ['# Keeps native Google system.img & vendor.img untouched']),
          'truncate -s 2G userdata.img && mkfs.ext4 -F -b 4096 -O encrypt,quota -L data userdata.img',
        ],
        criticalGuard:
          'Prevents Windows 7-Zip sparse expansion bloat; Start_PixelOS17.bat only runs NTFS compact /c when started with --compact (off by default: it costs CPU on every disk read).',
      },
      {
        id: 3,
        title: '03. Mode-Aware SEPolicy & KernelSU LKM',
        summary:
          `Fetches .ko + ksud + APK from single tiann/KernelSU release (${config.ksuReleaseTag}), verifies ELF .modinfo vermagic against native kernel-ranchu, builds ramdisk_stock.img & ramdisk_ksu.img, and runs SELinux 3.10 CIL precompile when vm_mode=pixelos-gsi.`,
        inputs: `GKI Policy: ${config.gkiPreference} · KSU: ${config.ksuReleaseTag}`,
        outputs: 'rom_data/ramdisk_stock.img · rom_data/ramdisk_ksu.img · tools/apk/KernelSU.apk',
        commands: [
          'Verify .ko ELF .modinfo vermagic= matches kernel-ranchu KMI (android16-6.12)',
          'ksud boot-patch -b ramdisk_stock.img -m kernelsu.ko --kmi "$KMI" --ramdisk --out-name ramdisk_ksu.img',
          'Assert kernelsu.ko byte size inside ramdisk_ksu.img CPIO == downloaded .ko size',
        ],
        criticalGuard:
          'Enforces single-release KSU LKM/ksud/APK alignment and clean ramdisk_stock.img fallback so Stock & KernelSU modes both boot cleanly.',
      },
      {
        id: 4,
        title: '04. Safe Virt Launch, Auto-Fallback & 7z',
        summary:
          `Writes generic_arm64 config.ini (vm.heapSize=576), launches qemu-system-aarch64(-headless).exe with -machine type=${config.machineType} -accel tcg,thread=${activeTcgThread}${config.cpuMax ? ' -cpu max' : ''} and -gpu ${config.gpuBackend} for i5-3475S + Intel HD 4000, and splits -mx=1 7z volumes < 1.9 GB.`,
        inputs: `${config.vmCores} Cores · ${config.memoryMb} MB · ${config.machineType} · tcg=${activeTcgThread} · -gpu ${config.gpuBackend}`,
        outputs: `${config.buildTarget === 'google-a17-pure' ? 'Google_Android17_Portable' : 'PixelOS17_Portable'}.7z.* + Start_PixelOS17.bat + PixelOS_Launcher.exe`,
        commands: [
          `qemu-system-aarch64-headless.exe -avd PixelOS17 -sysdir rom_data -gpu ${config.gpuBackend} -accel off -dns-server 8.8.8.8,1.1.1.1 -show-kernel${config.verboseKmsg ? ' -verbose' : ''}${config.selinuxPermissive ? ' -selinux permissive' : ''} -qemu -machine type=${config.machineType}${config.cpuMax ? ' -cpu max' : ''} -accel tcg,thread=${activeTcgThread} -no-reboot`,
          'Start_PixelOS17.bat --stock | --safe | --turbo | --angle | --swiftshader',
          `7z a -t7z -mx=1 -mmt=on -v${config.splitVolumeMb}m PortableVM.7z PortableVM`,
        ],
        criticalGuard:
          'PixelOS Launcher uses -machine type=virt, detects post-audit-1403 stalls by CPU activity, retries with the Stock ramdisk (A/B vs KernelSU) when KernelSU is loaded, and falls back to 2-core/2048MB Virt LowMem on OOM.',
      },
    ],
    [config, activeVmMode, activeTcgThread],
  );

  const selectedStage = useMemo(
    () => stages.find((s) => s.id === selectedStageId) ?? stages[0],
    [stages, selectedStageId],
  );

  const filteredAssertions = useMemo(() => {
    return ASSERTION_MATRIX.filter((row) => {
      const stageMatch = matrixStage === 'All' || row.stage === matrixStage;
      const q = matrixQuery.trim().toLowerCase();
      const textMatch =
        q === '' ||
        row.target.toLowerCase().includes(q) ||
        row.check.toLowerCase().includes(q) ||
        row.threshold.toLowerCase().includes(q) ||
        row.onFailure.toLowerCase().includes(q);
      return stageMatch && textMatch;
    });
  }, [matrixStage, matrixQuery]);

  const diskBudgetRows = [
    { phase: 'Initial ubuntu-latest free space', delta: '+14.0 GB', freeAfter: '14.0 GB', note: 'Baseline runner' },
    { phase: 'Purge Android SDK, .NET, GHC, Boost', delta: '+18.5 GB', freeAfter: '32.5 GB', note: 'Pre-build cleanup' },
    { phase: 'Download GSI (.gz) & extract raw', delta: '-10.2 GB', freeAfter: '22.3 GB', note: 'Before deleting .gz' },
    { phase: 'Delete .gz / sparse image after convert', delta: '+4.8 GB', freeAfter: '27.1 GB', note: 'Immediate rm -f' },
    { phase: 'Emulator (v37/v32) + ADB + ARM64 GKI', delta: '-2.8 GB', freeAfter: '24.3 GB', note: 'ZIP deleted post-unzip' },
    { phase: '2 GB Sparse ext4 userdata.img', delta: '-0.03 GB', freeAfter: '24.2 GB', note: '~7.5GB extracted on NTFS' },
    { phase: 'Fast -mx=1 Split 7z (< 1.9 GB/part)', delta: '-3.6 GB', freeAfter: '20.6 GB', note: '~1 min archive step' },
  ];

  const handleCopy = async (id: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      setTimeout(() => setCopiedId((prev) => (prev === id ? null : prev)), 1800);
    } catch {
      // Fallback ignored if clipboard permissions are restricted
    }
  };

  const handleExportBundle = () => {
    const zipBlob = buildZipBlob(
      generatedFiles.map((file) => ({
        path: file.path,
        content: file.content,
        executable: file.executable,
      })),
    );
    const url = URL.createObjectURL(zipBlob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = 'pixelos17-portable-vm-pipeline.zip';
    document.body.appendChild(anchor);
    anchor.click();
    document.body.removeChild(anchor);
    URL.revokeObjectURL(url);
    setExportState('exported');
    setTimeout(() => setExportState('idle'), 2400);
  };

  return (
    <div className="min-h-screen flex flex-col bg-slate-50 text-slate-900">
      {/* Top Bar Contract: 3 zones separated by gap-8 */}
      <header className="sticky top-0 z-30 bg-white border-b border-slate-200 px-6 py-3.5">
        <div className="max-w-[1440px] mx-auto flex items-center justify-between gap-8">
          <button
            type="button"
            onClick={() => setActiveTab('studio')}
            className="font-display text-lg font-bold tracking-tight text-slate-900 whitespace-nowrap shrink-0 cursor-pointer focus-visible:outline-2 focus-visible:outline-blue-600 rounded"
          >
            PixelOS VM Studio
          </button>

          <nav className="hidden md:flex items-center gap-6 text-sm font-medium text-slate-600" aria-label="Workspace sections">
            {(
              [
                { id: 'studio', label: 'Pipeline Studio' },
                { id: 'workflow', label: 'Workflow YAML' },
                { id: 'scripts', label: 'Scripts & Batch' },
                { id: 'matrix', label: 'Verification Matrix' },
              ] as const
            ).map((item) => {
              const isActive = activeTab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setActiveTab(item.id)}
                  className={`py-1 whitespace-nowrap shrink-0 transition-colors duration-150 cursor-pointer border-b-2 focus-visible:outline-2 focus-visible:outline-blue-600 ${
                    isActive
                      ? 'text-blue-600 border-blue-600 font-semibold'
                      : 'text-slate-600 border-transparent hover:text-slate-900'
                  }`}
                >
                  {item.label}
                </button>
              );
            })}
          </nav>

          <div className="flex items-center shrink-0">
            <button
              type="button"
              onClick={handleExportBundle}
              className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors duration-150 whitespace-nowrap shrink-0 cursor-pointer focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            >
              {exportState === 'exported' ? <Check className="w-4 h-4" /> : <FolderArchive className="w-4 h-4" />}
              <span>{exportState === 'exported' ? 'Bundle Exported' : 'Export Bundle'}</span>
            </button>
          </div>
        </div>
      </header>

      {/* Mobile Tab Bar */}
      <div className="md:hidden bg-white border-b border-slate-200 px-4 py-2 flex items-center gap-2 overflow-x-auto">
        {(
          [
            { id: 'studio', label: 'Pipeline Studio' },
            { id: 'workflow', label: 'Workflow YAML' },
            { id: 'scripts', label: 'Scripts & Batch' },
            { id: 'matrix', label: 'Verification Matrix' },
          ] as const
        ).map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => setActiveTab(item.id)}
            className={`px-3 py-1.5 text-xs font-medium rounded-md whitespace-nowrap shrink-0 ${
              activeTab === item.id ? 'bg-blue-50 text-blue-700' : 'text-slate-600 hover:bg-slate-100'
            }`}
          >
            {item.label}
          </button>
        ))}
      </div>

      {/* Main Workspace */}
      <div className="flex-1 w-full max-w-[1440px] mx-auto px-4 sm:px-6 py-6 flex flex-col lg:flex-row gap-6">
        {/* Configuration Sidebar Rail */}
        <aside className="w-full lg:w-[300px] shrink-0 bg-white border border-slate-200 rounded-xl p-5 self-start">
          <div className="flex items-center justify-between gap-2 pb-4 border-b border-slate-200">
            <h2 className="font-display text-base font-semibold text-slate-900">Build Parameters</h2>
            <button
              type="button"
              onClick={() => setConfig(DEFAULT_PIPELINE_CONFIG)}
              className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-600 hover:text-slate-900 transition-colors whitespace-nowrap shrink-0 cursor-pointer"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              <span>Reset</span>
            </button>
          </div>

          <div className="mt-4 space-y-4">
            <div>
              <label htmlFor="build-target" className="block text-xs font-medium text-slate-700 mb-1.5">
                Portable VM Build Target
              </label>
              <select
                id="build-target"
                value={config.buildTarget}
                onChange={(e) =>
                  setConfig((prev) => ({ ...prev, buildTarget: e.target.value as BuildTarget }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
              >
                <option value="pixelos-gsi">PixelOS 17 GSI + Pure AOSP Kernel/Vendor</option>
                <option value="google-a17-pure">Google Android 17 Pure (Full Official)</option>
                <option value="both">Both VMs (Parallel Matrix Jobs)</option>
              </select>
            </div>

            <div>
              <label htmlFor="gsi-url" className="block text-xs font-medium text-slate-700 mb-1.5">
                PixelOS 17 GSI Download URL
              </label>
              <textarea
                id="gsi-url"
                rows={3}
                value={config.gsiUrl}
                onChange={(e) => setConfig((prev) => ({ ...prev, gsiUrl: e.target.value }))}
                className={`w-full rounded-lg border px-3 py-2 text-xs font-mono text-slate-800 bg-slate-50 focus:bg-white focus:outline-none focus:ring-2 ${
                  isUrlValid
                    ? 'border-slate-200 focus:ring-blue-600'
                    : 'border-red-400 focus:ring-red-500'
                }`}
              />
              <div className="mt-1.5 flex items-center justify-between text-xs">
                {isUrlValid ? (
                  <span className="inline-flex items-center gap-1 text-emerald-700 font-medium">
                    <ShieldCheck className="w-3.5 h-3.5" />
                    <span>Valid HTTP/HTTPS endpoint</span>
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 text-red-700 font-medium">
                    <ShieldAlert className="w-3.5 h-3.5" />
                    <span>Enter a valid URL</span>
                  </span>
                )}
              </div>
            </div>

            <div>
              <label htmlFor="sysimg-source" className="block text-xs font-medium text-slate-700 mb-1.5">
                Ranchu Base Sysimg Priority
              </label>
              <select
                id="sysimg-source"
                value={config.sysimgSource}
                onChange={(e) =>
                  setConfig((prev) => ({ ...prev, sysimgSource: e.target.value as SysimgSource }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
              >
                <option value="aosp-default-first">Pure AOSP First (Lightest, Recommended)</option>
                <option value="aosp-default-only">Pure AOSP Only (Strict)</option>
                <option value="google-apis-first">Google APIs First (Fallback AOSP)</option>
                <option value="google-apis-only">Google APIs Only</option>
              </select>
            </div>

            <div>
              <label htmlFor="gki-policy" className="block text-xs font-medium text-slate-700 mb-1.5">
                GKI Kernel &amp; KernelSU Fallback
              </label>
              <select
                id="gki-policy"
                value={config.gkiPreference}
                onChange={(e) =>
                  setConfig((prev) => ({ ...prev, gkiPreference: e.target.value as GkiPreference }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
              >
                <option value="auto-6.12-to-6.6-to-6.1">Auto: API 37 (6.12) -&gt; 6.6 -&gt; 6.1 (Recommended)</option>
                <option value="6.12-only">Android 17 (API 37.0) GKI 6.12 only</option>
                <option value="auto-6.6-to-6.1">Auto: Android 15/16 (6.6) -&gt; 14 (6.1)</option>
                <option value="auto-6.1-to-6.6">Auto: Android 14 (6.1) -&gt; 15/16 (6.6)</option>
                <option value="6.6-only">Android 15/16 GKI 6.6 only</option>
                <option value="6.1-only">Android 14 GKI 6.1 only</option>
              </select>
            </div>

            <div>
              <label htmlFor="ksu-release" className="block text-xs font-medium text-slate-700 mb-1.5">
                KernelSU Release Tag
              </label>
              <input
                id="ksu-release"
                type="text"
                value={config.ksuReleaseTag}
                onChange={(e) =>
                  setConfig((prev) => ({ ...prev, ksuReleaseTag: e.target.value.trim() || 'latest' }))
                }
                placeholder="latest or v3.3.1"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-mono text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label htmlFor="emu-track" className="block text-xs font-medium text-slate-700 mb-1.5">
                  Emulator Track
                </label>
                <select
                  id="emu-track"
                  value={config.emulatorTrack}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, emulatorTrack: e.target.value as EmulatorTrack }))
                  }
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs font-mono text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                >
                  <option value="auto-37-to-32">Auto v37.3.10 -&gt; v32</option>
                  <option value="v37.3.10">v37.3.10 (API 37)</option>
                  <option value="v32.1.15">v32.1.15 (Legacy)</option>
                </select>
              </div>
              <div>
                <label htmlFor="machine-type" className="block text-xs font-medium text-slate-700 mb-1.5">
                  QEMU Machine
                </label>
                <select
                  id="machine-type"
                  value={config.machineType}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, machineType: e.target.value as MachineType }))
                  }
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs font-mono text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                >
                  <option value="virt">virt (Emulator 37 Default)</option>
                  <option value="ranchu">ranchu (Legacy v32 only)</option>
                </select>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label htmlFor="vm-cores" className="block text-xs font-medium text-slate-700 mb-1.5">
                  CPU Cores
                </label>
                <select
                  id="vm-cores"
                  value={config.vmCores}
                  onChange={(e) => setConfig((prev) => ({ ...prev, vmCores: Number(e.target.value) }))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-mono tabular-nums text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                >
                  <option value={2}>2 cores</option>
                  <option value={3}>3 cores</option>
                  <option value={4}>4 cores</option>
                </select>
              </div>
              <div>
                <label htmlFor="vm-ram" className="block text-xs font-medium text-slate-700 mb-1.5">
                  RAM Allocation
                </label>
                <select
                  id="vm-ram"
                  value={config.memoryMb}
                  onChange={(e) => setConfig((prev) => ({ ...prev, memoryMb: Number(e.target.value) }))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-mono tabular-nums text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                >
                  <option value={2048}>2048 MB</option>
                  <option value={2560}>2560 MB</option>
                  <option value={3072}>3072 MB</option>
                  <option value={4096}>4096 MB</option>
                  <option value={6144}>6144 MB</option>
                </select>
              </div>
            </div>

            <div>
              <label htmlFor="gpu-backend" className="block text-xs font-medium text-slate-700 mb-1.5">
                GPU Renderer (Intel HD 4000 0x0162)
              </label>
              <select
                id="gpu-backend"
                value={config.gpuBackend}
                onChange={(e) =>
                  setConfig((prev) => ({ ...prev, gpuBackend: e.target.value as GpuBackend }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-mono text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
              >
                <option value="swiftshader_indirect">swiftshader_indirect (Safe CPU)</option>
                <option value="angle_indirect">angle_indirect (DX11 HD 4000)</option>
                <option value="host">host (Native OpenGL)</option>
              </select>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label htmlFor="anim-scale" className="block text-xs font-medium text-slate-700 mb-1.5">
                  ADB Anim Scale
                </label>
                <select
                  id="anim-scale"
                  value={config.animationScale}
                  onChange={(e) => setConfig((prev) => ({ ...prev, animationScale: e.target.value }))}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-mono tabular-nums text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                >
                  <option value="0.25">0.25x (UI Boost)</option>
                  <option value="0.5">0.5x (Crisp)</option>
                  <option value="0.0">0.0x (Off)</option>
                  <option value="1.0">1.0x (Stock)</option>
                </select>
              </div>
              <div>
                <label htmlFor="split-mb" className="block text-xs font-medium text-slate-700 mb-1.5">
                  7z Split (MB)
                </label>
                <input
                  id="split-mb"
                  type="number"
                  min={500}
                  max={1940}
                  step={50}
                  value={config.splitVolumeMb}
                  onChange={(e) => {
                    const val = Math.min(1940, Math.max(500, Number(e.target.value) || 1900));
                    setConfig((prev) => ({ ...prev, splitVolumeMb: val }));
                  }}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-mono tabular-nums text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-600"
                />
              </div>
            </div>

            <div className="pt-2 border-t border-slate-200 space-y-2.5">
              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>ARM64 -cpu max (Experimental)</span>
                <input
                  type="checkbox"
                  checked={config.cpuMax}
                  onChange={(e) => setConfig((prev) => ({ ...prev, cpuMax: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>

              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>Verbose kmsg &amp; init logs</span>
                <input
                  type="checkbox"
                  checked={config.verboseKmsg}
                  onChange={(e) => setConfig((prev) => ({ ...prev, verboseKmsg: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>

              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>SELinux permissive (GSI)</span>
                <input
                  type="checkbox"
                  checked={config.selinuxPermissive}
                  onChange={(e) => setConfig((prev) => ({ ...prev, selinuxPermissive: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>

              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>QEMU TCG multi-thread (Turbo)</span>
                <input
                  type="checkbox"
                  checked={config.tcgMultiThread}
                  onChange={(e) => setConfig((prev) => ({ ...prev, tcgMultiThread: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>

              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>Disable boot animation</span>
                <input
                  type="checkbox"
                  checked={config.disableBootAnim}
                  onChange={(e) => setConfig((prev) => ({ ...prev, disableBootAnim: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>

              <label className="flex items-center justify-between gap-2 text-sm text-slate-700 cursor-pointer">
                <span>Auto-install KernelSU.apk</span>
                <input
                  type="checkbox"
                  checked={config.autoInstallKsu}
                  onChange={(e) => setConfig((prev) => ({ ...prev, autoInstallKsu: e.target.checked }))}
                  className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-600"
                />
              </label>
            </div>
          </div>
        </aside>

        {/* Main Content Viewport */}
        <main className="flex-1 min-w-0 space-y-6">
          {/* Page Header & Unboxed Metadata */}
          <section className="bg-white border border-slate-200 rounded-xl p-6">
            <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-4">
              <div>
                <h1 className="font-display text-2xl font-bold tracking-tight text-slate-900 max-w-2xl [text-wrap:balance]">
                  PixelOS 17 &amp; Google Android 17 Portable VM Pipeline
                </h1>
                <div className="mt-2 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-slate-500">
                  <span>Target: {config.buildTarget}</span>
                  <span aria-hidden="true">·</span>
                  <span>i5-3475S + HD 4000 (0x0162)</span>
                  <span aria-hidden="true">·</span>
                  <span>{config.machineType} / tcg={activeTcgThread}</span>
                  <span aria-hidden="true">·</span>
                  <span className="font-mono tabular-nums">
                    {config.vmCores} Cores / {config.memoryMb} MB / {config.gpuBackend}
                  </span>
                  <span aria-hidden="true">·</span>
                  <span className="font-mono tabular-nums">Split {config.splitVolumeMb} MB</span>
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <button
                  type="button"
                  onClick={() => setActiveTab('workflow')}
                  className="px-3.5 py-2 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-lg transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                >
                  Inspect YAML
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab('matrix')}
                  className="px-3.5 py-2 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-lg transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                >
                  {ASSERTION_MATRIX.length} Assertions
                </button>
              </div>
            </div>
          </section>

          {activeTab === 'studio' && (
            <>
              {/* Interactive 4-Stage Pipeline Explorer */}
              <section className="bg-white border border-slate-200 rounded-xl p-6">
                <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pb-4 border-b border-slate-200">
                  <div>
                    <h2 className="font-display text-base font-semibold text-slate-900">
                      Pipeline Execution Architecture
                    </h2>
                    <p className="text-sm text-slate-600 mt-0.5">
                      Select a stage to inspect exact CLI commands, inputs, and failure exit gates.
                    </p>
                  </div>
                </div>

                <div className="mt-4 grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3">
                  {stages.map((stage) => {
                    const active = stage.id === selectedStage.id;
                    return (
                      <button
                        key={stage.id}
                        type="button"
                        onClick={() => setSelectedStageId(stage.id)}
                        className={`text-left p-4 rounded-lg border transition-colors duration-150 cursor-pointer ${
                          active
                            ? 'border-blue-600 bg-blue-50/50'
                            : 'border-slate-200 bg-white hover:bg-slate-50'
                        }`}
                      >
                        <div className="text-sm font-semibold text-slate-900">{stage.title}</div>
                        <p className="mt-1.5 text-xs text-slate-600 line-clamp-2">{stage.summary}</p>
                      </button>
                    );
                  })}
                </div>

                <div className="mt-5 pt-5 border-t border-slate-200 space-y-4">
                  <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-2">
                    <h3 className="font-display text-base font-semibold text-slate-900">
                      {selectedStage.title}
                    </h3>
                    <span className="text-xs font-medium text-emerald-700 inline-flex items-center gap-1.5">
                      <ShieldCheck className="w-4 h-4 shrink-0" />
                      <span>Strict assertion gate active</span>
                    </span>
                  </div>
                  <p className="text-sm text-slate-600 leading-relaxed">{selectedStage.summary}</p>

                  <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
                    <div className="bg-slate-50 border border-slate-200 rounded-lg p-3.5">
                      <div className="font-medium text-slate-500">Stage Input</div>
                      <div className="mt-1 font-mono text-slate-900 break-all">{selectedStage.inputs}</div>
                    </div>
                    <div className="bg-slate-50 border border-slate-200 rounded-lg p-3.5">
                      <div className="font-medium text-slate-500">Verified Output Artifacts</div>
                      <div className="mt-1 font-mono text-slate-900 break-words">{selectedStage.outputs}</div>
                    </div>
                  </div>

                  <div className="bg-slate-900 text-slate-100 rounded-lg p-4 font-mono text-xs space-y-1.5 overflow-x-auto">
                    {selectedStage.commands.map((cmd, idx) => (
                      <div key={idx} className="flex items-start gap-2.5">
                        <span className="text-slate-500 select-none">$</span>
                        <span className="whitespace-pre-wrap break-all">{cmd}</span>
                      </div>
                    ))}
                  </div>

                  <div className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-lg px-3.5 py-2.5 flex items-start gap-2">
                    <ShieldAlert className="w-4 h-4 text-amber-700 shrink-0 mt-0.5" />
                    <span>{selectedStage.criticalGuard}</span>
                  </div>
                </div>
              </section>

              {/* Runner Disk Budget Table + Git Push Instructions */}
              <div className="grid grid-cols-1 xl:grid-cols-12 gap-6">
                <section className="xl:col-span-7 bg-white border border-slate-200 rounded-xl p-6">
                  <div className="flex items-center justify-between gap-3 pb-4 border-b border-slate-200">
                    <div className="flex items-center gap-2">
                      <HardDrive className="w-4 h-4 text-slate-700" />
                      <h2 className="font-display text-base font-semibold text-slate-900">
                        Runner Storage Budget (ubuntu-latest)
                      </h2>
                    </div>
                    <span className="text-xs font-mono tabular-nums text-emerald-700 font-medium">
                      Peak Free &gt;= 20.5 GB
                    </span>
                  </div>

                  <div className="mt-4 overflow-x-auto">
                    <table className="w-full text-left text-xs">
                      <thead>
                        <tr className="border-b border-slate-200 text-slate-500">
                          <th className="py-2 pr-3 font-medium">Pipeline Phase</th>
                          <th className="py-2 px-3 font-medium text-right">Delta</th>
                          <th className="py-2 px-3 font-medium text-right">Free Space</th>
                          <th className="py-2 pl-3 font-medium">Handling</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {diskBudgetRows.map((row) => (
                          <tr key={row.phase} className="hover:bg-slate-50">
                            <td className="py-2.5 pr-3 text-slate-800 font-medium">{row.phase}</td>
                            <td
                              className={`py-2.5 px-3 text-right font-mono tabular-nums ${
                                row.delta.startsWith('+') ? 'text-emerald-700' : 'text-slate-700'
                              }`}
                            >
                              {row.delta}
                            </td>
                            <td className="py-2.5 px-3 text-right font-mono tabular-nums font-medium text-slate-900">
                              {row.freeAfter}
                            </td>
                            <td className="py-2.5 pl-3 text-slate-500">{row.note}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>

                <section className="xl:col-span-5 bg-white border border-slate-200 rounded-xl p-6 flex flex-col justify-between">
                  <div>
                    <div className="flex items-center gap-2 pb-4 border-b border-slate-200">
                      <Terminal className="w-4 h-4 text-slate-700" />
                      <h2 className="font-display text-base font-semibold text-slate-900">
                        Deploy to GitHub Actions
                      </h2>
                    </div>
                    <p className="mt-3 text-sm text-slate-600 leading-relaxed">
                      Click <strong className="font-semibold text-slate-900">Export Bundle</strong> in
                      the header to download all workflow, Python, Bash, and Windows Batch files in
                      one archive, then push them to your repository and trigger{' '}
                      <span className="font-mono text-xs text-slate-800">workflow_dispatch</span>.
                    </p>
                    <div className="mt-4 bg-slate-900 text-slate-100 rounded-lg p-3.5 font-mono text-xs space-y-1">
                      <div>unzip pixelos17-portable-vm-pipeline.zip -d pixelos-vm</div>
                      <div>cd pixelos-vm</div>
                      <div>git init &amp;&amp; git add .</div>
                      <div>git commit -m &quot;Add PixelOS 17 Portable VM pipeline&quot;</div>
                      <div>git push -u origin main</div>
                    </div>
                  </div>

                  <div className="mt-4 pt-4 border-t border-slate-200 flex items-center justify-between gap-3">
                    <span className="text-xs text-slate-500 font-mono tabular-nums">
                      {generatedFiles.length} files included in bundle
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        handleCopy(
                          'git-cmds',
                          'unzip pixelos17-portable-vm-pipeline.zip -d pixelos-vm\ncd pixelos-vm\ngit init && git add .\ngit commit -m "Add PixelOS 17 Portable VM pipeline"\ngit push -u origin main',
                        )
                      }
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors cursor-pointer"
                    >
                      {copiedId === 'git-cmds' ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                      <span>{copiedId === 'git-cmds' ? 'Copied' : 'Copy Commands'}</span>
                    </button>
                  </div>
                </section>
              </div>
            </>
          )}

          {activeTab === 'workflow' && (
            <section className="bg-white border border-slate-200 rounded-xl overflow-hidden">
              <div className="px-6 py-4 border-b border-slate-200 space-y-3">
                <div className="flex flex-wrap items-center gap-1.5 p-1 bg-slate-100 rounded-lg w-fit">
                  {workflowFiles.map((wf) => {
                    const isSelected = wf.id === workflowFile.id;
                    return (
                      <button
                        key={wf.id}
                        type="button"
                        onClick={() => setSelectedWorkflowId(wf.id as 'workflow-yaml' | 'launcher-workflow-yaml')}
                        className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                          isSelected
                            ? 'bg-white text-slate-900 shadow-sm'
                            : 'text-slate-600 hover:text-slate-900'
                        }`}
                      >
                        {wf.label}
                      </button>
                    );
                  })}
                </div>
                <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
                  <div>
                    <h2 className="font-display text-base font-semibold text-slate-900 font-mono">
                      {workflowFile.path}
                    </h2>
                    <p className="text-xs text-slate-500 mt-0.5">{workflowFile.description}</p>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => handleCopy(workflowFile.id, workflowFile.content)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      {copiedId === workflowFile.id ? (
                        <Check className="w-3.5 h-3.5" />
                      ) : (
                        <Copy className="w-3.5 h-3.5" />
                      )}
                      <span>{copiedId === workflowFile.id ? 'Copied' : 'Copy YAML'}</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => downloadTextFile(workflowFile.label, workflowFile.content)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      <Download className="w-3.5 h-3.5" />
                      <span>Download .yml</span>
                    </button>
                  </div>
                </div>
              </div>

              <div className="bg-slate-950 text-slate-100 p-4 overflow-x-auto max-h-[680px] overflow-y-auto">
                <pre className="font-mono text-xs leading-6">
                  {workflowFile.content.split('\n').map((line, i) => (
                    <div key={i} className="flex">
                      <span className="w-10 pr-4 text-right text-slate-600 select-none shrink-0 tabular-nums">
                        {i + 1}
                      </span>
                      <span className="whitespace-pre">{line}</span>
                    </div>
                  ))}
                </pre>
              </div>
            </section>
          )}

          {activeTab === 'scripts' && (
            <section className="bg-white border border-slate-200 rounded-xl overflow-hidden">
              <div className="px-6 py-4 border-b border-slate-200 space-y-3">
                <div className="flex flex-wrap items-center gap-1.5 p-1 bg-slate-100 rounded-lg">
                  {scriptFiles.map((file) => {
                    const isSelected = file.id === activeScriptFile.id;
                    return (
                      <button
                        key={file.id}
                        type="button"
                        onClick={() => setSelectedFileId(file.id)}
                        className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                          isSelected
                            ? 'bg-white text-slate-900 shadow-sm'
                            : 'text-slate-600 hover:text-slate-900'
                        }`}
                      >
                        {file.label}
                      </button>
                    );
                  })}
                </div>

                <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pt-1">
                  <div>
                    <div className="flex items-center gap-2 text-sm font-semibold text-slate-900 font-mono">
                      <FileCode2 className="w-4 h-4 text-blue-600 shrink-0" />
                      <span>{activeScriptFile.path}</span>
                    </div>
                    <p className="text-xs text-slate-500 mt-0.5">
                      {activeScriptFile.stage} · {activeScriptFile.description}
                    </p>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => handleCopy(activeScriptFile.id, activeScriptFile.content)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      {copiedId === activeScriptFile.id ? (
                        <Check className="w-3.5 h-3.5" />
                      ) : (
                        <Copy className="w-3.5 h-3.5" />
                      )}
                      <span>{copiedId === activeScriptFile.id ? 'Copied' : 'Copy File'}</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => downloadTextFile(activeScriptFile.label, activeScriptFile.content)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-blue-600 hover:bg-blue-700 rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer"
                    >
                      <Download className="w-3.5 h-3.5" />
                      <span>Download</span>
                    </button>
                  </div>
                </div>
              </div>

              <div className="bg-slate-950 text-slate-100 p-4 overflow-x-auto max-h-[640px] overflow-y-auto">
                <pre className="font-mono text-xs leading-6">
                  {activeScriptFile.content.split('\n').map((line, i) => (
                    <div key={i} className="flex">
                      <span className="w-10 pr-4 text-right text-slate-600 select-none shrink-0 tabular-nums">
                        {i + 1}
                      </span>
                      <span className="whitespace-pre">{line}</span>
                    </div>
                  ))}
                </pre>
              </div>
            </section>
          )}

          {activeTab === 'matrix' && (
            <section className="bg-white border border-slate-200 rounded-xl p-6">
              <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4 pb-4 border-b border-slate-200">
                <div>
                  <h2 className="font-display text-base font-semibold text-slate-900">
                    Strict Assertion & Failure Exit Matrix
                  </h2>
                  <p className="text-xs text-slate-500 mt-0.5">
                    Every check below executes with set -euo pipefail; any failure terminates the runner immediately.
                  </p>
                </div>
                <div className="relative w-full lg:w-64">
                  <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                  <input
                    type="text"
                    placeholder="Filter assertions..."
                    value={matrixQuery}
                    onChange={(e) => setMatrixQuery(e.target.value)}
                    className="w-full rounded-lg border border-slate-200 pl-9 pr-3 py-1.5 text-sm text-slate-800 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-blue-600"
                  />
                </div>
              </div>

              <div className="mt-4 flex flex-wrap items-center gap-1 p-1 bg-slate-100 rounded-lg w-fit">
                {(
                  [
                    'All',
                    'Stage 1: Acquisition',
                    'Stage 2: Partitions',
                    'Stage 3: KernelSU',
                    'Stage 4: Portable VM',
                  ] as const
                ).map((st) => (
                  <button
                    key={st}
                    type="button"
                    onClick={() => setMatrixStage(st)}
                    className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 cursor-pointer ${
                      matrixStage === st
                        ? 'bg-white text-slate-900 shadow-sm'
                        : 'text-slate-600 hover:text-slate-900'
                    }`}
                  >
                    {st}
                  </button>
                ))}
              </div>

              <div className="mt-4 overflow-x-auto">
                {filteredAssertions.length === 0 ? (
                  <div className="py-10 text-center text-sm text-slate-500">
                    No assertion rules matched your filter. Try clearing the search box.
                  </div>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-slate-200 text-slate-500">
                        <th className="py-2.5 pr-4 font-medium">Stage</th>
                        <th className="py-2.5 px-4 font-medium">Target</th>
                        <th className="py-2.5 px-4 font-medium">Verification Mechanism</th>
                        <th className="py-2.5 px-4 font-medium">Pass Threshold</th>
                        <th className="py-2.5 pl-4 font-medium">On Failure</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {filteredAssertions.map((rule) => (
                        <tr key={rule.id} className="hover:bg-slate-50 align-top">
                          <td className="py-3 pr-4 text-slate-600 whitespace-nowrap">{rule.stage}</td>
                          <td className="py-3 px-4 font-medium text-slate-900 whitespace-nowrap">
                            {rule.target}
                          </td>
                          <td className="py-3 px-4 text-slate-700 font-mono">{rule.check}</td>
                          <td className="py-3 px-4 text-emerald-700 font-mono tabular-nums">
                            {rule.threshold}
                          </td>
                          <td className="py-3 pl-4 text-red-700 font-medium">{rule.onFailure}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </section>
          )}
        </main>
      </div>
    </div>
  );
}
