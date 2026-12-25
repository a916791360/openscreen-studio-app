import { type ChildProcess, execFile, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { app, BrowserWindow, dialog, type IpcMain, session, shell } from "electron";

export interface StudioStatus {
	running: boolean;
	url: string | null;
	port: number | null;
	error: string | null;
}

export interface VoiceExtConfig {
	linkedPython?: string;
	useMirror?: boolean;
	hfEndpoint?: string;
}

export interface VoiceExtStatus {
	installed: boolean;
	source: "managed" | "linked" | "env" | "none";
	pythonPath: string | null;
	device: "mps" | "cuda" | "cpu" | null;
	sizeBytes: number;
	installing: boolean;
	step: "idle" | "venv" | "deps" | "verify" | "done" | "error";
	useMirror: boolean;
	hfEndpoint: string;
	dataDir: string;
	customVoiceDir: string;
	managedVenvDir: string;
	error: string | null;
}

export interface VoiceExtEvent {
	type: "step" | "log" | "done" | "error";
	step?: VoiceExtStatus["step"];
	line?: string;
	message?: string;
	status?: VoiceExtStatus;
}

export interface StudioEnsureResult {
	ok: boolean;
	url?: string;
	port?: number;
	token?: string;
	version?: string;
	ffmpeg?: boolean;
	ffprobe?: boolean;
	edgeTts?: boolean;
	dataDir?: string;
	error?: string;
}

let childProc: ChildProcess | null = null;
let sidecarUrl: string | null = null;
let sidecarPort: number | null = null;
let sidecarToken: string | null = null;
let lastError: string | null = null;
let startPromise: Promise<StudioEnsureResult> | null = null;
let voiceInstallProc: ChildProcess | null = null;
let voiceInstallCancelRequested = false;
let voiceInstallStep: VoiceExtStatus["step"] = "idle";
let voiceInstallError: string | null = null;
let prewarmTimer: ReturnType<typeof setTimeout> | null = null;
let getRecordingsDirProvider: (() => string) | null = null;

function killProcessTree(proc: ChildProcess): Promise<void> {
	if (!proc || proc.exitCode !== null || proc.killed) return Promise.resolve();
	const pid = proc.pid;
	if (process.platform === "win32" && pid) {
		return new Promise<void>((resolve) => {
			execFile(
				"taskkill",
				["/F", "/T", "/PID", String(pid)],
				{ timeout: 4000, windowsHide: true },
				() => {
					try {
						if (proc.exitCode === null) proc.kill();
					} catch {
						// ignore
					}
					resolve();
				},
			);
		});
	}
	return new Promise<void>((resolve) => {
		const timer = setTimeout(() => {
			try {
				proc.kill("SIGKILL");
			} catch {
				// ignore
			}
			resolve();
		}, 2500);
		proc.once("exit", () => {
			clearTimeout(timer);
			resolve();
		});
		try {
			proc.kill("SIGTERM");
		} catch {
			clearTimeout(timer);
			resolve();
		}
	});
}

async function resolveSystemProxyEnv(): Promise<Record<string, string>> {
	if (
		process.env.HTTPS_PROXY ||
		process.env.https_proxy ||
		process.env.HTTP_PROXY ||
		process.env.http_proxy ||
		process.env.ALL_PROXY ||
		process.env.all_proxy
	) {
		return {};
	}
	try {
		const proxyRule = await session.defaultSession.resolveProxy("https://speech.platform.bing.com");
		for (const part of proxyRule.split(";")) {
			const trimmed = part.trim();
			const m = /^(PROXY|HTTPS|SOCKS5?)\s+([^\s;]+)$/i.exec(trimmed);
			if (!m) continue;
			const kind = m[1].toUpperCase();
			const hostPort = m[2];
			const scheme =
				kind === "HTTPS"
					? "https"
					: kind === "SOCKS5"
						? "socks5"
						: kind === "SOCKS"
							? "socks"
							: "http";
			const proxyUrl = `${scheme}://${hostPort}`;
			return { HTTP_PROXY: proxyUrl, HTTPS_PROXY: proxyUrl };
		}
	} catch {
		// Best-effort proxy detection; fall back to direct network
	}
	return {};
}

interface DirSizeCacheEntry {
	dirPath: string;
	mtimeMs: number;
	sizeBytes: number;
	checkedAt: number;
}
interface VoiceProbeCacheEntry {
	pyPath: string;
	pyMtimeMs: number;
	cfgMtimeMs: number;
	result: { ok: boolean; device: "mps" | "cuda" | "cpu" | null; error?: string };
	checkedAt: number;
}
let dirSizeCache: DirSizeCacheEntry | null = null;
let voiceProbeCache: VoiceProbeCacheEntry | null = null;

function invalidateVoiceExtCache(): void {
	dirSizeCache = null;
	voiceProbeCache = null;
}

function getMtimeMsSafe(p: string): number {
	try {
		return fs.statSync(p).mtimeMs;
	} catch {
		return 0;
	}
}

function resolveStudioDir(): string {
	if (app.isPackaged) {
		return path.join(process.resourcesPath, "studio");
	}
	const appPath = path.join(app.getAppPath(), "studio");
	if (fs.existsSync(path.join(appPath, "studio.py"))) return appPath;
	return path.join(process.cwd(), "studio");
}

function resolveRuntimeDir(): string {
	if (app.isPackaged) {
		return path.join(process.resourcesPath, "studio_runtime");
	}
	const appPath = path.join(app.getAppPath(), "studio_runtime");
	if (fs.existsSync(appPath)) return appPath;
	return path.join(process.cwd(), "studio_runtime");
}

function resolvePythonExecutable(studioDir: string, runtimeDir: string): string {
	const isWin = process.platform === "win32";
	const candidates = [
		// Bundled standalone Python (packaged .dmg / .exe)
		isWin
			? path.join(runtimeDir, "python", "python.exe")
			: path.join(runtimeDir, "python", "bin", "python3"),
		// Local studio virtualenv (dev fallback)
		isWin
			? path.join(studioDir, ".venv", "Scripts", "python.exe")
			: path.join(studioDir, ".venv", "bin", "python"),
		// System Python (dev fallback)
		isWin ? "python" : "python3",
	];
	for (const c of candidates) {
		if (!path.isAbsolute(c)) return c;
		if (fs.existsSync(c)) return c;
	}
	return isWin ? "python" : "python3";
}

function resolveFfmpegDir(runtimeDir: string): string | null {
	const binDir = path.join(runtimeDir, "bin");
	if (!fs.existsSync(binDir)) return null;
	const ffName = process.platform === "win32" ? "ffmpeg.exe" : "ffmpeg";
	return fs.existsSync(path.join(binDir, ffName)) ? binDir : null;
}

function getDataDir(): string {
	const dir = path.join(app.getPath("userData"), "studio");
	fs.mkdirSync(dir, { recursive: true });
	return dir;
}

function getCustomVoiceDir(): string {
	const dir = path.join(getDataDir(), "custom_voice");
	fs.mkdirSync(dir, { recursive: true });
	return dir;
}

function getManagedVenvDir(): string {
	return path.join(getDataDir(), ".venv_tts");
}

function getVenvPython(venvDir: string): string {
	return process.platform === "win32"
		? path.join(venvDir, "Scripts", "python.exe")
		: path.join(venvDir, "bin", "python");
}

function getVoiceExtConfigPath(): string {
	return path.join(getDataDir(), "voice_ext.json");
}

function readVoiceExtConfig(): VoiceExtConfig {
	try {
		const p = getVoiceExtConfigPath();
		if (!fs.existsSync(p)) return { useMirror: true, hfEndpoint: "https://hf-mirror.com" };
		const parsed = JSON.parse(fs.readFileSync(p, "utf8")) as VoiceExtConfig;
		const useMirror = parsed.useMirror !== false;
		return {
			linkedPython: typeof parsed.linkedPython === "string" ? parsed.linkedPython.trim() : "",
			useMirror,
			hfEndpoint:
				typeof parsed.hfEndpoint === "string"
					? parsed.hfEndpoint.trim()
					: useMirror
						? "https://hf-mirror.com"
						: "",
		};
	} catch {
		return { useMirror: true, hfEndpoint: "https://hf-mirror.com" };
	}
}

function writeVoiceExtConfig(next: VoiceExtConfig): VoiceExtConfig {
	const useMirror = next.useMirror !== false;
	const clean: VoiceExtConfig = {
		linkedPython: (next.linkedPython ?? "").trim(),
		useMirror,
		hfEndpoint: useMirror ? (next.hfEndpoint ?? "https://hf-mirror.com").trim() : "",
	};
	const dest = getVoiceExtConfigPath();
	const tmp = `${dest}.${process.pid}.${Date.now()}.tmp`;
	fs.writeFileSync(tmp, JSON.stringify(clean, null, 2), "utf8");
	fs.renameSync(tmp, dest);
	return clean;
}

async function measureDirSizeAsync(dirPath: string): Promise<number> {
	try {
		const st = await fs.promises.lstat(dirPath);
		if (st.isSymbolicLink() || !st.isDirectory()) return 0;
		const now = Date.now();
		if (
			dirSizeCache &&
			dirSizeCache.dirPath === dirPath &&
			dirSizeCache.mtimeMs === st.mtimeMs &&
			now - dirSizeCache.checkedAt < 60_000
		) {
			return dirSizeCache.sizeBytes;
		}
		let total = 0;
		if (process.platform !== "win32") {
			total = await new Promise<number>((resolve) => {
				execFile("du", ["-sk", dirPath], { timeout: 10_000 }, (err, stdout) => {
					if (!err && stdout) {
						const kb = Number.parseInt(stdout.trim().split(/\s+/)[0] ?? "", 10);
						if (Number.isFinite(kb) && kb >= 0) {
							resolve(kb * 1024);
							return;
						}
					}
					resolve(-1);
				});
			});
		} else {
			total = -1;
		}
		if (total < 0) {
			total = 0;
			let visited = 0;
			const stack = [dirPath];
			while (stack.length > 0 && visited < 40_000) {
				const current = stack.pop();
				if (!current) break;
				let entries: fs.Dirent[];
				try {
					entries = await fs.promises.readdir(current, { withFileTypes: true });
				} catch {
					continue;
				}
				for (const entry of entries) {
					visited += 1;
					const full = path.join(current, entry.name);
					if (entry.isSymbolicLink()) continue;
					if (entry.isDirectory()) {
						stack.push(full);
					} else if (entry.isFile()) {
						try {
							total += (await fs.promises.stat(full)).size;
						} catch {
							// skip transient files
						}
					}
				}
			}
		}
		dirSizeCache = { dirPath, mtimeMs: st.mtimeMs, sizeBytes: total, checkedAt: Date.now() };
		return total;
	} catch {
		return 0;
	}
}

function probeVoicePython(
	pyPath: string,
	timeoutMs = 20_000,
	force = false,
): Promise<{ ok: boolean; device: "mps" | "cuda" | "cpu" | null; error?: string }> {
	const pyMtimeMs = getMtimeMsSafe(pyPath);
	const cfgMtimeMs = getMtimeMsSafe(getVoiceExtConfigPath());
	const now = Date.now();
	if (
		!force &&
		voiceProbeCache &&
		voiceProbeCache.pyPath === pyPath &&
		voiceProbeCache.pyMtimeMs === pyMtimeMs &&
		voiceProbeCache.cfgMtimeMs === cfgMtimeMs &&
		(voiceProbeCache.result.ok
			? now - voiceProbeCache.checkedAt < 120_000
			: now - voiceProbeCache.checkedAt < 10_000)
	) {
		return Promise.resolve(voiceProbeCache.result);
	}
	return new Promise((resolve) => {
		const code = [
			"import json, sys",
			"import torch, f5_tts",
			"dev = 'cpu'",
			"if sys.platform == 'darwin' and hasattr(torch.backends, 'mps') and torch.backends.mps.is_available(): dev = 'mps'",
			"elif torch.cuda.is_available(): dev = 'cuda'",
			"print('OSS_PROBE:' + json.dumps({'device': dev}))",
		].join("\n");
		execFile(
			pyPath,
			["-c", code],
			{ timeout: timeoutMs, windowsHide: true },
			(err, stdout, stderr) => {
				let res: { ok: boolean; device: "mps" | "cuda" | "cpu" | null; error?: string };
				if (err) {
					const detail = (stderr || err.message || "").trim().split(/\r?\n/).slice(-3).join(" ");
					res = { ok: false, device: null, error: detail || "缺少 PyTorch 或 F5-TTS 依赖" };
				} else {
					const match = /OSS_PROBE:(\{.*\})/.exec(stdout || "");
					let dev: "mps" | "cuda" | "cpu" = "cpu";
					if (match) {
						try {
							const data = JSON.parse(match[1]) as { device?: string };
							if (data.device === "mps" || data.device === "cuda") dev = data.device;
						} catch {
							// fall through
						}
					}
					res = { ok: true, device: dev };
				}
				voiceProbeCache = { pyPath, pyMtimeMs, cfgMtimeMs, result: res, checkedAt: Date.now() };
				resolve(res);
			},
		);
	});
}

function detectNvidiaGpu(): Promise<boolean> {
	if (process.platform !== "win32") return Promise.resolve(false);
	return new Promise((resolve) => {
		execFile("nvidia-smi", ["-L"], { timeout: 3000, windowsHide: true }, (err, stdout) => {
			resolve(!err && Boolean(stdout && stdout.trim()));
		});
	});
}

export async function getVoiceExtStatus(): Promise<VoiceExtStatus> {
	const dataDir = getDataDir();
	const customVoiceDir = getCustomVoiceDir();
	const managedVenvDir = getManagedVenvDir();
	const cfg = readVoiceExtConfig();

	const candidates: Array<{ source: VoiceExtStatus["source"]; path: string }> = [];
	if (cfg.linkedPython && fs.existsSync(cfg.linkedPython)) {
		candidates.push({ source: "linked", path: cfg.linkedPython });
	}
	const envPy = (process.env.OPENSCREEN_STUDIO_VOICE_PYTHON ?? "").trim();
	if (envPy && fs.existsSync(envPy)) {
		candidates.push({ source: "env", path: envPy });
	}
	const managedPy = getVenvPython(managedVenvDir);
	if (fs.existsSync(managedPy)) {
		candidates.push({ source: "managed", path: managedPy });
	}
	const homePy = getVenvPython(path.join(os.homedir(), ".openscreen-studio", ".venv_tts"));
	if (fs.existsSync(homePy)) {
		candidates.push({ source: "linked", path: homePy });
	}

	let installed = false;
	let source: VoiceExtStatus["source"] = "none";
	let pythonPath: string | null = null;
	let device: VoiceExtStatus["device"] = null;
	let probeError: string | null = null;

	for (const cand of candidates) {
		const res = await probeVoicePython(cand.path);
		if (res.ok) {
			installed = true;
			source = cand.source;
			pythonPath = cand.path;
			device = res.device;
			probeError = null;
			break;
		}
		if (!probeError) probeError = res.error ?? null;
	}

	const sizeBytes = await measureDirSizeAsync(managedVenvDir);

	return {
		installed,
		source,
		pythonPath,
		device,
		sizeBytes,
		installing: Boolean(voiceInstallProc),
		step: voiceInstallProc ? voiceInstallStep : installed ? "done" : voiceInstallStep,
		useMirror: cfg.useMirror !== false,
		hfEndpoint: cfg.hfEndpoint ?? "",
		dataDir,
		customVoiceDir,
		managedVenvDir,
		error: voiceInstallError ?? (installed ? null : probeError),
	};
}

function emitVoiceExtEvent(event: VoiceExtEvent): void {
	for (const win of BrowserWindow.getAllWindows()) {
		if (!win.isDestroyed()) {
			win.webContents.send("studio:voice-ext-event", event);
		}
	}
}

function runStreamedProcess(
	cmd: string,
	args: string[],
	env: NodeJS.ProcessEnv,
	cwd: string,
): Promise<{ code: number | null; stderrTail: string }> {
	return new Promise((resolve, reject) => {
		let stderrTail = "";
		const proc = spawn(cmd, args, {
			cwd,
			env,
			stdio: ["ignore", "pipe", "pipe"],
			windowsHide: true,
		});
		voiceInstallProc = proc;
		let lineBuf = "";
		const flush = (chunk: Buffer, isErr: boolean) => {
			const text = chunk.toString("utf8");
			if (isErr) stderrTail = (stderrTail + text).slice(-2000);
			lineBuf += text;
			const parts = lineBuf.split(/\r?\n/);
			lineBuf = parts.pop() ?? "";
			for (const line of parts) {
				const trimmed = line.trim();
				if (trimmed) emitVoiceExtEvent({ type: "log", line: trimmed });
			}
		};
		proc.stdout?.on("data", (c: Buffer) => flush(c, false));
		proc.stderr?.on("data", (c: Buffer) => flush(c, true));
		proc.on("error", (err) => {
			if (voiceInstallProc === proc) voiceInstallProc = null;
			reject(err);
		});
		proc.on("exit", (code) => {
			if (lineBuf.trim()) emitVoiceExtEvent({ type: "log", line: lineBuf.trim() });
			if (voiceInstallProc === proc) voiceInstallProc = null;
			resolve({ code, stderrTail });
		});
	});
}

export async function installVoiceExtension(options?: {
	useMirror?: boolean;
}): Promise<{ ok: boolean; error?: string; status?: VoiceExtStatus }> {
	if (voiceInstallProc) {
		return { ok: false, error: "克隆引擎正在安装中，请稍候。" };
	}
	const useMirror = options?.useMirror !== false;
	const cfg = readVoiceExtConfig();
	writeVoiceExtConfig({
		...cfg,
		useMirror,
		hfEndpoint: useMirror ? "https://hf-mirror.com" : "",
	});

	voiceInstallCancelRequested = false;
	voiceInstallError = null;
	const studioDir = resolveStudioDir();
	const runtimeDir = resolveRuntimeDir();
	const basePython = resolvePythonExecutable(studioDir, runtimeDir);
	const venvDir = getManagedVenvDir();
	const venvPython = getVenvPython(venvDir);
	const reqFile = path.join(studioDir, "requirements-voice.txt");
	const proxyEnv = await resolveSystemProxyEnv();
	const env: NodeJS.ProcessEnv = {
		...process.env,
		...proxyEnv,
		PYTHONUTF8: "1",
		PYTHONIOENCODING: "utf-8",
		PIP_DISABLE_PIP_VERSION_CHECK: "1",
		...(useMirror ? { HF_ENDPOINT: "https://hf-mirror.com" } : {}),
	};

	const fail = async (message: string) => {
		voiceInstallStep = "error";
		voiceInstallError = message;
		emitVoiceExtEvent({ type: "error", step: "error", message });
		return { ok: false, error: message, status: await getVoiceExtStatus() };
	};

	try {
		if (!fs.existsSync(reqFile)) {
			return await fail(`未找到依赖清单：${reqFile}`);
		}

		// Step 1: Create isolated virtualenv
		voiceInstallStep = "venv";
		emitVoiceExtEvent({ type: "step", step: "venv", message: "正在创建独立 Python 环境…" });
		if (!fs.existsSync(venvPython)) {
			const r1 = await runStreamedProcess(basePython, ["-m", "venv", venvDir], env, studioDir);
			if (voiceInstallCancelRequested) return await fail("已取消安装。");
			if (r1.code !== 0 || !fs.existsSync(venvPython)) {
				return await fail(`创建虚拟环境失败（code=${r1.code}）。${r1.stderrTail.slice(-300)}`);
			}
		} else {
			emitVoiceExtEvent({ type: "log", line: `复用已有环境目录：${venvDir}` });
		}

		// Step 2: Install PyTorch + F5-TTS dependencies
		voiceInstallStep = "deps";
		emitVoiceExtEvent({
			type: "step",
			step: "deps",
			message: "正在安装 PyTorch 与 F5-TTS（体积较大，可能需要数分钟）…",
		});
		const mirrorArgs = useMirror
			? [
					"-i",
					"https://pypi.tuna.tsinghua.edu.cn/simple",
					"--trusted-host",
					"pypi.tuna.tsinghua.edu.cn",
				]
			: [];
		await runStreamedProcess(
			venvPython,
			["-m", "pip", "install", "--upgrade", "pip", ...mirrorArgs],
			env,
			studioDir,
		);
		if (voiceInstallCancelRequested) return await fail("已取消安装。");

		if (process.platform === "win32") {
			const hasNvidia = await detectNvidiaGpu();
			if (hasNvidia) {
				emitVoiceExtEvent({
					type: "log",
					line: "检测到 NVIDIA 独立显卡，优先安装 CUDA GPU 加速版 PyTorch（cu124）…",
				});
				let rt = await runStreamedProcess(
					venvPython,
					[
						"-m",
						"pip",
						"install",
						"torch>=2.2.0",
						"torchaudio>=2.2.0",
						"--index-url",
						"https://download.pytorch.org/whl/cu124",
					],
					env,
					studioDir,
				);
				if (voiceInstallCancelRequested) return await fail("已取消安装。");
				if (rt.code !== 0) {
					emitVoiceExtEvent({
						type: "log",
						line: "cu124 源安装未成功，尝试 cu121 CUDA 源…",
					});
					rt = await runStreamedProcess(
						venvPython,
						[
							"-m",
							"pip",
							"install",
							"torch>=2.2.0",
							"torchaudio>=2.2.0",
							"--index-url",
							"https://download.pytorch.org/whl/cu121",
						],
						env,
						studioDir,
					);
					if (voiceInstallCancelRequested) return await fail("已取消安装。");
				}
				if (rt.code !== 0) {
					emitVoiceExtEvent({
						type: "log",
						line: "CUDA 源安装未完成，继续尝试默认源（将降级 CPU 推理）…",
					});
				}
			} else {
				emitVoiceExtEvent({
					type: "log",
					line: "未检测到 NVIDIA 独立显卡，优先安装轻量 CPU 版 PyTorch。",
				});
				const rt = await runStreamedProcess(
					venvPython,
					[
						"-m",
						"pip",
						"install",
						"torch>=2.2.0",
						"torchaudio>=2.2.0",
						"--index-url",
						"https://download.pytorch.org/whl/cpu",
					],
					env,
					studioDir,
				);
				if (voiceInstallCancelRequested) return await fail("已取消安装。");
				if (rt.code !== 0) {
					emitVoiceExtEvent({ type: "log", line: "CPU 源安装未完成，继续尝试默认源…" });
				}
			}
		}

		const r2 = await runStreamedProcess(
			venvPython,
			["-m", "pip", "install", "-r", reqFile, ...mirrorArgs],
			env,
			studioDir,
		);
		if (voiceInstallCancelRequested) return await fail("已取消安装。");
		if (r2.code !== 0) {
			const tail = r2.stderrTail.slice(-400);
			const longPathHint =
				process.platform === "win32" && /FileNotFoundError|No such file or directory/i.test(tail)
					? "（提示：Windows 默认限制路径 260 字符，可在管理员 PowerShell 中开启 LongPathsEnabled 后重试）"
					: "";
			return await fail(`依赖安装失败（code=${r2.code}）。${tail}${longPathHint}`);
		}

		// Step 3: Verify imports
		voiceInstallStep = "verify";
		invalidateVoiceExtCache();
		emitVoiceExtEvent({ type: "step", step: "verify", message: "正在校验 PyTorch 与 F5-TTS…" });
		const probe = await probeVoicePython(venvPython, 30_000, true);
		if (!probe.ok) {
			return await fail(`环境校验失败：${probe.error ?? "未知错误"}`);
		}

		writeVoiceExtConfig({
			linkedPython: "",
			useMirror,
			hfEndpoint: useMirror ? "https://hf-mirror.com" : "",
		});
		invalidateVoiceExtCache();
		voiceInstallStep = "done";
		voiceInstallError = null;
		const status = await getVoiceExtStatus();
		emitVoiceExtEvent({ type: "done", step: "done", message: "克隆引擎已就绪", status });
		return { ok: true, status };
	} catch (err) {
		const msg = err instanceof Error ? err.message : String(err);
		return await fail(voiceInstallCancelRequested ? "已取消安装。" : msg);
	}
}

export async function cancelVoiceInstall(): Promise<{ ok: boolean }> {
	voiceInstallCancelRequested = true;
	const proc = voiceInstallProc;
	voiceInstallProc = null;
	if (!proc) return { ok: true };
	await killProcessTree(proc);
	return { ok: true };
}

export async function linkVoicePython(
	parentWindow?: BrowserWindow | null,
	explicitPath?: string,
): Promise<{ ok: boolean; canceled?: boolean; error?: string; status?: VoiceExtStatus }> {
	let target = (explicitPath ?? "").trim();
	if (!target) {
		const pickOpts: Electron.OpenDialogOptions = {
			title: "选择已有克隆环境的 Python 可执行文件（如 .venv_tts/bin/python）",
			properties: ["openFile"],
		};
		const res = parentWindow
			? await dialog.showOpenDialog(parentWindow, pickOpts)
			: await dialog.showOpenDialog(pickOpts);
		if (res.canceled || res.filePaths.length === 0) {
			return { ok: false, canceled: true };
		}
		target = res.filePaths[0];
	}
	if (!fs.existsSync(target)) {
		return { ok: false, error: `找不到文件：${target}` };
	}
	const probe = await probeVoicePython(target, 25_000, true);
	if (!probe.ok) {
		return {
			ok: false,
			error: `所选 Python 环境缺少 PyTorch 或 F5-TTS：${probe.error ?? "校验失败"}`,
		};
	}
	const cfg = readVoiceExtConfig();
	writeVoiceExtConfig({ ...cfg, linkedPython: target });
	invalidateVoiceExtCache();
	voiceInstallError = null;
	voiceInstallStep = "done";
	return { ok: true, status: await getVoiceExtStatus() };
}

export async function unlinkVoicePython(): Promise<{ ok: boolean; status: VoiceExtStatus }> {
	const cfg = readVoiceExtConfig();
	writeVoiceExtConfig({ ...cfg, linkedPython: "" });
	invalidateVoiceExtCache();
	voiceInstallStep = "idle";
	voiceInstallError = null;
	return { ok: true, status: await getVoiceExtStatus() };
}

export async function removeVoiceExtension(): Promise<{
	ok: boolean;
	error?: string;
	status?: VoiceExtStatus;
}> {
	if (voiceInstallProc) {
		return { ok: false, error: "请先取消正在进行的安装。" };
	}
	try {
		const venvDir = getManagedVenvDir();
		if (fs.existsSync(venvDir)) {
			await fs.promises.rm(venvDir, { recursive: true, force: true });
		}
		const cfg = readVoiceExtConfig();
		if (cfg.linkedPython?.startsWith(venvDir)) {
			writeVoiceExtConfig({ ...cfg, linkedPython: "" });
		}
		invalidateVoiceExtCache();
		voiceInstallStep = "idle";
		voiceInstallError = null;
		return { ok: true, status: await getVoiceExtStatus() };
	} catch (err) {
		return { ok: false, error: err instanceof Error ? err.message : String(err) };
	}
}

export async function setVoiceExtMirror(useMirror: boolean): Promise<{
	ok: boolean;
	status: VoiceExtStatus;
}> {
	const cfg = readVoiceExtConfig();
	writeVoiceExtConfig({
		...cfg,
		useMirror,
		hfEndpoint: useMirror ? "https://hf-mirror.com" : "",
	});
	invalidateVoiceExtCache();
	return { ok: true, status: await getVoiceExtStatus() };
}

export async function openCustomVoiceDir(): Promise<{ ok: boolean; path: string }> {
	const dir = getCustomVoiceDir();
	await shell.openPath(dir);
	return { ok: true, path: dir };
}

export function revealStudioFile(rawPath: string): { ok: boolean; error?: string } {
	const cleaned = String(rawPath || "").trim();
	if (!cleaned) return { ok: false, error: "缺少文件路径" };
	try {
		const resolved = path.resolve(cleaned);
		if (!fs.existsSync(resolved)) return { ok: false, error: "文件不存在" };
		const allowedRoots = [
			path.resolve(getDataDir()),
			path.resolve(app.getPath("downloads")),
			...(getRecordingsDirProvider ? [path.resolve(getRecordingsDirProvider())] : []),
		];
		const isAllowed = allowedRoots.some((root) => {
			const rel = path.relative(root, resolved);
			return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
		});
		if (!isAllowed) return { ok: false, error: "不在允许的媒体目录内" };
		shell.showItemInFolder(resolved);
		return { ok: true };
	} catch (err) {
		return { ok: false, error: err instanceof Error ? err.message : String(err) };
	}
}

export async function notifyStudioRecordingsDirChanged(dir: string): Promise<void> {
	if (!dir || !sidecarUrl) return;
	try {
		const ctrl = new AbortController();
		const timer = setTimeout(() => ctrl.abort(), 2000);
		const headers: Record<string, string> = { "Content-Type": "application/json" };
		if (sidecarToken) headers["X-Studio-Token"] = sidecarToken;
		await fetch(`${sidecarUrl}/api/set-recordings-dir`, {
			method: "POST",
			headers,
			body: JSON.stringify({ dir }),
			signal: ctrl.signal,
		});
		clearTimeout(timer);
	} catch {
		// Best-effort sync; next sidecar restart reads live RecordingsDirProvider
	}
}

async function fetchHealth(
	baseUrl: string,
	token?: string | null,
): Promise<Record<string, unknown> | null> {
	try {
		const ctrl = new AbortController();
		const timer = setTimeout(() => ctrl.abort(), 1500);
		const headers: Record<string, string> = {};
		if (token) headers["X-Studio-Token"] = token;
		const res = await fetch(`${baseUrl}/api/health`, { signal: ctrl.signal, headers });
		clearTimeout(timer);
		if (!res.ok) return null;
		return (await res.json()) as Record<string, unknown>;
	} catch {
		return null;
	}
}

export async function ensureStudioRunning(): Promise<StudioEnsureResult> {
	if (childProc && sidecarUrl) {
		const health = await fetchHealth(sidecarUrl, sidecarToken);
		if (health?.ok) {
			return {
				ok: true,
				url: sidecarUrl,
				port: sidecarPort ?? undefined,
				token: sidecarToken ?? undefined,
				version: typeof health.version === "string" ? health.version : undefined,
				ffmpeg: Boolean(health.ffmpeg),
				ffprobe: Boolean(health.ffprobe),
				edgeTts: Boolean(health.edgeTts),
				dataDir: typeof health.dataDir === "string" ? health.dataDir : undefined,
			};
		}
		// Health check failed while childProc still exists (hung/zombie): kill old process before respawning
		await shutdownStudio();
	}

	if (startPromise) return startPromise;

	startPromise = new Promise<StudioEnsureResult>((resolve) => {
		const studioDir = resolveStudioDir();
		const scriptPath = path.join(studioDir, "studio.py");
		if (!fs.existsSync(scriptPath)) {
			const msg = `Studio backend not found at ${scriptPath}`;
			lastError = msg;
			startPromise = null;
			resolve({ ok: false, error: msg });
			return;
		}

		const runtimeDir = resolveRuntimeDir();
		const pyBin = resolvePythonExecutable(studioDir, runtimeDir);
		const ffmpegDir = resolveFfmpegDir(runtimeDir);
		const dataDir = getDataDir();
		const sessionToken = crypto.randomBytes(16).toString("hex");

		const args = [scriptPath, "--port", "0", "--no-browser", "--data-dir", dataDir];
		if (ffmpegDir) {
			args.push("--ffmpeg-dir", ffmpegDir);
		}

		const voiceCfg = readVoiceExtConfig();
		const recordingsDir = getRecordingsDirProvider ? getRecordingsDirProvider() : "";
		const startWithProxy = async () => {
			const proxyEnv = await resolveSystemProxyEnv();
			const env: NodeJS.ProcessEnv = {
				...process.env,
				...proxyEnv,
				PYTHONUTF8: "1",
				PYTHONIOENCODING: "utf-8",
				PYTHONUNBUFFERED: "1",
				OPENSCREEN_STUDIO_NO_BROWSER: "1",
				OPENSCREEN_STUDIO_DATA_DIR: dataDir,
				OPENSCREEN_USER_DATA_DIR: app.getPath("userData"),
				OPENSCREEN_STUDIO_TOKEN: sessionToken,
			};
			if (recordingsDir) {
				env.OPENSCREEN_RECORDINGS_DIR = recordingsDir;
			}
			if (voiceCfg.linkedPython) {
				env.OPENSCREEN_STUDIO_VOICE_PYTHON = voiceCfg.linkedPython;
			}
			if (voiceCfg.useMirror && voiceCfg.hfEndpoint) {
				env.HF_ENDPOINT = voiceCfg.hfEndpoint;
			}
			if (ffmpegDir) {
				env.OPENSCREEN_STUDIO_FFMPEG_DIR = ffmpegDir;
			}

			let settled = false;
			let stderrTail = "";
			const finish = (result: StudioEnsureResult) => {
				if (settled) return;
				settled = true;
				clearTimeout(timeout);
				startPromise = null;
				resolve(result);
			};

			const timeout = setTimeout(() => {
				const msg = `Studio backend startup timed out.${stderrTail ? `\n${stderrTail}` : ""}`;
				lastError = msg;
				void shutdownStudio();
				finish({ ok: false, error: msg });
			}, 20_000);

			try {
				const proc = spawn(pyBin, args, {
					cwd: studioDir,
					env,
					stdio: ["ignore", "pipe", "pipe"],
					windowsHide: true,
				});
				childProc = proc;
				lastError = null;

				let stdoutBuf = "";
				proc.stdout?.on("data", (chunk: Buffer) => {
					stdoutBuf += chunk.toString("utf8");
					const lines = stdoutBuf.split(/\r?\n/);
					stdoutBuf = lines.pop() ?? "";
					for (const line of lines) {
						const m = /^STUDIO_READY\s+(http:\/\/127\.0\.0\.1:(\d+))/.exec(line.trim());
						if (m) {
							sidecarUrl = m[1];
							sidecarPort = Number(m[2]);
							sidecarToken = sessionToken;
							void fetchHealth(sidecarUrl, sessionToken).then((health) => {
								finish({
									ok: true,
									url: sidecarUrl ?? undefined,
									port: sidecarPort ?? undefined,
									token: sessionToken,
									version: typeof health?.version === "string" ? health.version : "4.0.0",
									ffmpeg: Boolean(health?.ffmpeg),
									ffprobe: Boolean(health?.ffprobe),
									edgeTts: Boolean(health?.edgeTts),
									dataDir,
								});
							});
						}
					}
				});

				proc.stderr?.on("data", (chunk: Buffer) => {
					stderrTail = (stderrTail + chunk.toString("utf8")).slice(-1200);
				});

				proc.on("error", (err) => {
					const msg = `Failed to launch Python (${pyBin}): ${err.message}`;
					lastError = msg;
					childProc = null;
					sidecarUrl = null;
					sidecarPort = null;
					sidecarToken = null;
					finish({ ok: false, error: msg });
				});

				proc.on("exit", (code, signal) => {
					if (childProc === proc) {
						childProc = null;
						sidecarUrl = null;
						sidecarPort = null;
						sidecarToken = null;
					}
					if (!settled) {
						const msg = `Studio exited early (code=${code}, signal=${signal}).${
							stderrTail ? `\n${stderrTail}` : ""
						}`;
						lastError = msg;
						finish({ ok: false, error: msg });
					}
				});
			} catch (err) {
				const msg = err instanceof Error ? err.message : String(err);
				lastError = msg;
				finish({ ok: false, error: msg });
			}
		};
		void startWithProxy();
	});

	return startPromise;
}

export function getStudioStatus(): StudioStatus {
	return {
		running: Boolean(childProc && sidecarUrl),
		url: sidecarUrl,
		port: sidecarPort,
		error: lastError,
	};
}

export function saveStudioHandoff(payload: {
	document: unknown;
	projectTitle?: string | null;
	exportedVideoPath?: string | null;
}): { ok: boolean; handoffPath?: string; error?: string } {
	try {
		const handoffDir = path.join(getDataDir(), "handoffs");
		fs.mkdirSync(handoffDir, { recursive: true });
		const filePath = path.join(handoffDir, `handoff_${Date.now()}.json`);
		fs.writeFileSync(
			filePath,
			JSON.stringify(
				{
					createdAt: new Date().toISOString(),
					projectTitle: payload.projectTitle ?? null,
					exportedVideoPath: payload.exportedVideoPath ?? null,
					document: payload.document,
				},
				null,
				2,
			),
			"utf8",
		);
		// Prune old snapshots beyond the 10 most recent
		const files = fs
			.readdirSync(handoffDir)
			.filter((n) => n.startsWith("handoff_") && n.endsWith(".json"))
			.map((n) => {
				const full = path.join(handoffDir, n);
				return { full, mtime: fs.statSync(full).mtimeMs };
			})
			.sort((a, b) => b.mtime - a.mtime);
		for (const stale of files.slice(10)) {
			try {
				fs.unlinkSync(stale.full);
			} catch {
				// Best-effort cleanup
			}
		}
		return { ok: true, handoffPath: filePath };
	} catch (err) {
		return { ok: false, error: err instanceof Error ? err.message : String(err) };
	}
}

export function prewarmStudioInBackground(delayMs = 2500): void {
	if (prewarmTimer || childProc || startPromise) return;
	prewarmTimer = setTimeout(() => {
		prewarmTimer = null;
		if (childProc || startPromise) return;
		void ensureStudioRunning().catch(() => {
			// Best-effort prewarm; StudioOverlay will surface real errors when explicitly opened
		});
	}, delayMs);
}

export async function shutdownStudio(): Promise<void> {
	if (prewarmTimer) {
		clearTimeout(prewarmTimer);
		prewarmTimer = null;
	}
	await cancelVoiceInstall();
	const proc = childProc;
	const url = sidecarUrl;
	const token = sidecarToken;
	childProc = null;
	sidecarUrl = null;
	sidecarPort = null;
	sidecarToken = null;
	if (!proc || proc.killed || proc.exitCode !== null) return;
	// Ask the sidecar to cleanly tear down its F5-TTS worker and ffmpeg children before
	// terminating the process tree (critical on Windows where SIGTERM hard-kills immediately).
	if (url) {
		try {
			const ctrl = new AbortController();
			const t = setTimeout(() => ctrl.abort(), 800);
			const headers: Record<string, string> = {};
			if (token) headers["X-Studio-Token"] = token;
			await fetch(`${url}/api/shutdown`, { method: "POST", headers, signal: ctrl.signal });
			clearTimeout(t);
			await new Promise<void>((resolve) => {
				if (proc.exitCode !== null) {
					resolve();
					return;
				}
				const waitTimer = setTimeout(resolve, 700);
				proc.once("exit", () => {
					clearTimeout(waitTimer);
					resolve();
				});
			});
		} catch {
			// Fall through to forced tree kill
		}
	}
	await killProcessTree(proc);
}

export function registerStudioIpc(ipcMain: IpcMain, getRecordingsDir?: () => string): void {
	if (getRecordingsDir) getRecordingsDirProvider = getRecordingsDir;
	ipcMain.handle("studio:ensure-running", () => ensureStudioRunning());
	ipcMain.handle("studio:get-status", () => getStudioStatus());
	ipcMain.handle(
		"studio:save-handoff",
		(
			_event,
			payload: {
				document: unknown;
				projectTitle?: string | null;
				exportedVideoPath?: string | null;
			},
		) => saveStudioHandoff(payload),
	);
	ipcMain.handle("studio:stop", async () => {
		await shutdownStudio();
		return { ok: true };
	});
	ipcMain.handle("studio:reveal-file", (_event, filePath: string) => revealStudioFile(filePath));
	ipcMain.handle("studio:voice-ext-status", () => getVoiceExtStatus());
	ipcMain.handle("studio:voice-ext-install", (_event, opts?: { useMirror?: boolean }) =>
		installVoiceExtension(opts),
	);
	ipcMain.handle("studio:voice-ext-cancel", () => cancelVoiceInstall());
	ipcMain.handle("studio:voice-ext-link", (event, explicitPath?: string) =>
		linkVoicePython(BrowserWindow.fromWebContents(event.sender), explicitPath),
	);
	ipcMain.handle("studio:voice-ext-unlink", () => unlinkVoicePython());
	ipcMain.handle("studio:voice-ext-remove", () => removeVoiceExtension());
	ipcMain.handle("studio:voice-ext-set-mirror", (_event, useMirror: boolean) =>
		setVoiceExtMirror(Boolean(useMirror)),
	);
	ipcMain.handle("studio:voice-ext-open-dir", () => openCustomVoiceDir());
}
