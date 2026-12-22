import { type ChildProcess, spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { app, type IpcMain } from "electron";

export interface StudioStatus {
	running: boolean;
	url: string | null;
	port: number | null;
	error: string | null;
}

export interface StudioEnsureResult {
	ok: boolean;
	url?: string;
	port?: number;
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
let lastError: string | null = null;
let startPromise: Promise<StudioEnsureResult> | null = null;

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

async function fetchHealth(baseUrl: string): Promise<Record<string, unknown> | null> {
	try {
		const ctrl = new AbortController();
		const timer = setTimeout(() => ctrl.abort(), 1500);
		const res = await fetch(`${baseUrl}/api/health`, { signal: ctrl.signal });
		clearTimeout(timer);
		if (!res.ok) return null;
		return (await res.json()) as Record<string, unknown>;
	} catch {
		return null;
	}
}

export async function ensureStudioRunning(): Promise<StudioEnsureResult> {
	if (childProc && sidecarUrl) {
		const health = await fetchHealth(sidecarUrl);
		if (health?.ok) {
			return {
				ok: true,
				url: sidecarUrl,
				port: sidecarPort ?? undefined,
				version: typeof health.version === "string" ? health.version : undefined,
				ffmpeg: Boolean(health.ffmpeg),
				ffprobe: Boolean(health.ffprobe),
				edgeTts: Boolean(health.edgeTts),
				dataDir: typeof health.dataDir === "string" ? health.dataDir : undefined,
			};
		}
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

		const args = [scriptPath, "--port", "0", "--no-browser", "--data-dir", dataDir];
		if (ffmpegDir) {
			args.push("--ffmpeg-dir", ffmpegDir);
		}

		const env: NodeJS.ProcessEnv = {
			...process.env,
			PYTHONUTF8: "1",
			PYTHONIOENCODING: "utf-8",
			PYTHONUNBUFFERED: "1",
			OPENSCREEN_STUDIO_NO_BROWSER: "1",
			OPENSCREEN_STUDIO_DATA_DIR: dataDir,
		};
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
						void fetchHealth(sidecarUrl).then((health) => {
							finish({
								ok: true,
								url: sidecarUrl ?? undefined,
								port: sidecarPort ?? undefined,
								version: typeof health?.version === "string" ? health.version : "V4.0",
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
				finish({ ok: false, error: msg });
			});

			proc.on("exit", (code, signal) => {
				if (childProc === proc) {
					childProc = null;
					sidecarUrl = null;
					sidecarPort = null;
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

export async function shutdownStudio(): Promise<void> {
	const proc = childProc;
	childProc = null;
	sidecarUrl = null;
	sidecarPort = null;
	if (!proc || proc.killed) return;
	await new Promise<void>((resolve) => {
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

export function registerStudioIpc(ipcMain: IpcMain): void {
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
}
