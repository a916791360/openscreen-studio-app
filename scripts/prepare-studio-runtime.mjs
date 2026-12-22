// Prepares the self-contained Studio sidecar runtime under `studio_runtime/`:
//   - studio_runtime/python/  (pinned astral-sh/python-build-standalone CPython 3.12)
//   - studio_runtime/bin/     (pinned eugeneware/ffmpeg-static ffmpeg + ffprobe with libass & libx264)
//
// Strictly isolated from OpenScreen's own LGPL ffmpeg tree under crates/thirdparty/.
// Usage: node scripts/prepare-studio-runtime.mjs [--platform darwin-arm64|win32-x64]

import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import zlib from "node:zlib";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(__dirname, "..");
const RUNTIME_DIR = path.join(ROOT, "studio_runtime");

const PYTHON_RELEASE = "20261215";
const PYTHON_VERSION = "3.12.16";
const FFMPEG_TAG = "b6.1.1";

const TARGETS = {
	"darwin-arm64": {
		pythonUrl: `https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_RELEASE}/cpython-${PYTHON_VERSION}%2B${PYTHON_RELEASE}-aarch64-apple-darwin-install_only_stripped.tar.gz`,
		ffmpegUrl: `https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}/ffmpeg-darwin-arm64.gz`,
		ffprobeUrl: `https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}/ffprobe-darwin-arm64.gz`,
		pythonBinRel: path.join("python", "bin", "python3"),
		ffmpegName: "ffmpeg",
		ffprobeName: "ffprobe",
	},
	"win32-x64": {
		pythonUrl: `https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_RELEASE}/cpython-${PYTHON_VERSION}%2B${PYTHON_RELEASE}-x86_64-pc-windows-msvc-install_only_stripped.tar.gz`,
		ffmpegUrl: `https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}/ffmpeg-win32-x64.gz`,
		ffprobeUrl: `https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}/ffprobe-win32-x64.gz`,
		pythonBinRel: path.join("python", "python.exe"),
		ffmpegName: "ffmpeg.exe",
		ffprobeName: "ffprobe.exe",
	},
};

function parseTarget() {
	const args = process.argv.slice(2);
	const idx = args.indexOf("--platform");
	if (idx !== -1 && args[idx + 1]) return args[idx + 1];
	const eq = args.find((a) => a.startsWith("--platform="));
	if (eq) return eq.split("=", 2)[1];
	return `${process.platform}-${process.arch}`;
}

async function downloadFile(url, destPath) {
	console.log(`Downloading ${path.basename(destPath)} from ${new URL(url).host}...`);
	const res = await fetch(url, { redirect: "follow" });
	if (!res.ok) {
		throw new Error(`HTTP ${res.status} downloading ${url}`);
	}
	const buf = Buffer.from(await res.arrayBuffer());
	fs.writeFileSync(destPath, buf);
	console.log(`  saved ${(buf.length / (1024 * 1024)).toFixed(1)} MB`);
}

async function downloadGunzip(url, destPath, makeExec) {
	if (fs.existsSync(destPath) && fs.statSync(destPath).size > 1_000_000) {
		console.log(`Already present: ${path.relative(ROOT, destPath)}`);
		return;
	}
	const gzPath = `${destPath}.gz`;
	await downloadFile(url, gzPath);
	const out = zlib.gunzipSync(fs.readFileSync(gzPath));
	fs.writeFileSync(destPath, out);
	fs.unlinkSync(gzPath);
	if (makeExec && process.platform !== "win32") {
		fs.chmodSync(destPath, 0o755);
	}
	console.log(`  extracted ${(out.length / (1024 * 1024)).toFixed(1)} MB -> ${path.relative(ROOT, destPath)}`);
}

function run(cmd, args, opts = {}) {
	const r = spawnSync(cmd, args, { stdio: "inherit", ...opts });
	if (r.status !== 0) {
		throw new Error(`${cmd} ${args.join(" ")} exited with ${r.status}`);
	}
}

async function main() {
	const target = parseTarget();
	const cfg = TARGETS[target];
	if (!cfg) {
		throw new Error(`Unsupported target '${target}'. Supported: ${Object.keys(TARGETS).join(", ")}`);
	}
	console.log(`Preparing OpenScreen Studio runtime for ${target}...`);

	const pyDir = path.join(RUNTIME_DIR, "python");
	const binDir = path.join(RUNTIME_DIR, "bin");
	fs.mkdirSync(binDir, { recursive: true });

	const pyBin = path.join(RUNTIME_DIR, cfg.pythonBinRel);
	if (!fs.existsSync(pyBin)) {
		const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "studio-py-"));
		const tarball = path.join(tmp, "python.tar.gz");
		await downloadFile(cfg.pythonUrl, tarball);
		fs.rmSync(pyDir, { recursive: true, force: true });
		fs.mkdirSync(RUNTIME_DIR, { recursive: true });
		run("tar", ["-xzf", tarball, "-C", RUNTIME_DIR]);
		fs.rmSync(tmp, { recursive: true, force: true });
	} else {
		console.log(`Python already present: ${path.relative(ROOT, pyBin)}`);
	}

	// Ensure core Studio deps are installed inside the bundled Python
	console.log("Installing Studio core Python packages (edge-tts, pypinyin, Pillow)...");
	run(pyBin, [
		"-m",
		"pip",
		"install",
		"--no-warn-script-location",
		"--no-cache-dir",
		"--upgrade",
		"edge-tts>=6.1.12",
		"pypinyin>=0.51.0",
		"Pillow>=10.0.0",
	]);

	// Verify imports cleanly
	execFileSync(pyBin, ["-c", "import edge_tts, pypinyin, PIL; print('Studio Python OK')"], {
		stdio: "inherit",
	});

	// Trim pip/test bloat inside bundled Python to keep installer lean
	const siteDirs = [
		path.join(pyDir, "lib", "python3.12", "test"),
		path.join(pyDir, "Lib", "test"),
	];
	for (const d of siteDirs) {
		if (fs.existsSync(d)) fs.rmSync(d, { recursive: true, force: true });
	}

	// Download standalone static ffmpeg + ffprobe (with libass + libx264 for 96px dock ASS burning)
	const ffPath = path.join(binDir, cfg.ffmpegName);
	const fpPath = path.join(binDir, cfg.ffprobeName);
	await downloadGunzip(cfg.ffmpegUrl, ffPath, true);
	await downloadGunzip(cfg.ffprobeUrl, fpPath, true);

	// Smoke-test ffmpeg codecs on matching host
	if (target === `${process.platform}-${process.arch}`) {
		const filters = execFileSync(ffPath, ["-hide_banner", "-filters"], { encoding: "utf8" });
		const encoders = execFileSync(ffPath, ["-hide_banner", "-encoders"], { encoding: "utf8" });
		if (!/\bass\b/.test(filters) || !/\blibx264\b/.test(encoders)) {
			throw new Error("Bundled ffmpeg is missing required libass or libx264 support!");
		}
		console.log("Verified bundled ffmpeg has libass + libx264.");
	}

	// Write stamp file
	fs.writeFileSync(
		path.join(RUNTIME_DIR, "runtime-manifest.json"),
		JSON.stringify(
			{
				target,
				pythonVersion: PYTHON_VERSION,
				pythonRelease: PYTHON_RELEASE,
				ffmpegTag: FFMPEG_TAG,
				preparedAt: new Date().toISOString(),
			},
			null,
			2,
		),
	);
	console.log(`Studio runtime ready at ${path.relative(ROOT, RUNTIME_DIR)}`);
}

main().catch((err) => {
	console.error(err);
	process.exit(1);
});
