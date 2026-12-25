import { ArrowLeft, Loader2, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import logoMark from "@/assets/openscreen-mark.png";
import type { Theme } from "@/hooks/useTheme";
import styles from "./StudioOverlay.module.css";

export interface StudioHandoffTarget {
	videoPath?: string | null;
	handoffPath?: string | null;
	isExported?: boolean;
	hasProject?: boolean;
	projectTitle?: string | null;
	rawVideoPath?: string | null;
	nonce: number;
}

interface StudioHistoryOption {
	idx: string;
	label: string;
}

interface StudioOverlayProps {
	open: boolean;
	target: StudioHandoffTarget | null;
	onClose: () => void;
	onOpenExport?: () => void;
}

function readDocumentTheme(): Theme {
	return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
}

export function StudioOverlay({ open, target, onClose, onOpenExport }: StudioOverlayProps) {
	const [theme, setTheme] = useState<Theme>(() => readDocumentTheme());
	const iframeRef = useRef<HTMLIFrameElement | null>(null);
	const [baseUrl, setBaseUrl] = useState<string | null>(null);
	const [initialSrc, setInitialSrc] = useState<string | null>(null);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [historyItems, setHistoryItems] = useState<StudioHistoryOption[]>([]);
	const [selectedHistory, setSelectedHistory] = useState("");
	const lastSentNonceRef = useRef<number>(-1);
	const iframeLoadedRef = useRef<boolean>(false);

	const targetOrigin = (() => {
		if (!baseUrl) return null;
		try {
			return new URL(baseUrl).origin;
		} catch {
			return null;
		}
	})();

	const postToFrame = useCallback(
		(payload: Record<string, unknown>) => {
			if (!targetOrigin) return false;
			const win = iframeRef.current?.contentWindow;
			if (!win) return false;
			win.postMessage(payload, targetOrigin);
			return true;
		},
		[targetOrigin],
	);

	// Observe the root data-theme attribute because EditorTopBar calls its own useTheme() instance.
	useEffect(() => {
		const sync = () => setTheme(readDocumentTheme());
		sync();
		const observer = new MutationObserver(sync);
		observer.observe(document.documentElement, {
			attributes: true,
			attributeFilter: ["data-theme"],
		});
		return () => observer.disconnect();
	}, []);

	const startSidecar = useCallback(async () => {
		setLoading(true);
		setError(null);
		try {
			const api = window.electronAPI?.studio;
			if (!api) {
				setError("当前环境未挂载桌面端 Studio 服务接口。");
				setLoading(false);
				return;
			}
			const res = await api.ensureRunning();
			if (!res.ok || !res.url) {
				setError(res.error || "Studio 后端启动失败，请重试。");
				setLoading(false);
				return;
			}
			setBaseUrl(res.url);
			const activeTheme = readDocumentTheme();
			const nextOrigin = new URL(res.url).origin;
			setInitialSrc((prev) => {
				// Preserve existing iframe only if it points at the same live sidecar origin;
				// if the sidecar restarted on a new port after a crash, reload seamlessly.
				if (prev) {
					try {
						if (new URL(prev).origin === nextOrigin) return prev;
					} catch {
						// fall through and rebuild URL
					}
				}
				const params = new URLSearchParams({ embedded: "1", desktopBar: "1", theme: activeTheme });
				if (res.token) params.set("token", res.token);
				if (target?.videoPath) params.set("video", target.videoPath);
				if (target?.handoffPath) params.set("handoff", target.handoffPath);
				iframeLoadedRef.current = false;
				// Only mark this nonce as already delivered via query params when a concrete
				// exported videoPath was encoded in the URL; otherwise let handleFrameLoad
				// deliver openscreen-studio:editor-context once the iframe finishes booting.
				lastSentNonceRef.current = target?.videoPath ? (target.nonce ?? -1) : -1;
				return `${res.url}/?${params.toString()}`;
			});
			setLoading(false);
		} catch (err) {
			setError(err instanceof Error ? err.message : String(err));
			setLoading(false);
		}
	}, [target]);

	useEffect(() => {
		if (!open) {
			// Pause hidden video/audio playback inside Studio iframe to free hardware decoders
			if (initialSrc && iframeLoadedRef.current) {
				postToFrame({ type: "openscreen-studio:visibility", visible: false });
			}
			return;
		}
		if (!baseUrl) {
			void startSidecar();
			return;
		}
		// Self-heal if sidecar crashed while overlay was hidden
		const api = window.electronAPI?.studio;
		if (!api) return;
		void api
			.getStatus()
			.then((st) => {
				if (!st?.running || st.url !== baseUrl) {
					void startSidecar();
				}
			})
			.catch(() => {
				void startSidecar();
			});
	}, [open, baseUrl, initialSrc, startSidecar, postToFrame]);

	const deliverTargetToFrame = useCallback(
		(handoffTarget: StudioHandoffTarget | null) => {
			if (!handoffTarget) return false;
			if (handoffTarget.videoPath) {
				return postToFrame({
					type: "openscreen-studio:load-handoff",
					videoPath: handoffTarget.videoPath,
					handoffPath: handoffTarget.handoffPath ?? "",
					isExported: handoffTarget.isExported !== false,
					projectTitle: handoffTarget.projectTitle ?? "",
					rawVideoPath: handoffTarget.rawVideoPath ?? "",
				});
			}
			return postToFrame({
				type: "openscreen-studio:editor-context",
				hasProject: Boolean(handoffTarget.hasProject),
				projectTitle: handoffTarget.projectTitle ?? "",
				rawVideoPath: handoffTarget.rawVideoPath ?? "",
				handoffPath: handoffTarget.handoffPath ?? "",
			});
		},
		[postToFrame],
	);

	// Push new video/project handoffs seamlessly into the already-loaded Studio iframe
	useEffect(() => {
		if (!open || !baseUrl || !initialSrc || !iframeLoadedRef.current || !target) return;
		if (lastSentNonceRef.current === target.nonce) return;
		if (deliverTargetToFrame(target)) {
			lastSentNonceRef.current = target.nonce;
		}
	}, [open, baseUrl, initialSrc, target, deliverTargetToFrame]);

	// Sync light/dark theme to embedded Studio whenever Editor theme changes
	useEffect(() => {
		if (!initialSrc || !iframeLoadedRef.current) return;
		postToFrame({ type: "openscreen-studio:set-theme", theme });
	}, [initialSrc, theme, postToFrame]);

	// Listen for messages from embedded Studio iframe (strictly scoped to live sidecar origin)
	useEffect(() => {
		const onMessage = (event: MessageEvent) => {
			if (!targetOrigin || event.origin !== targetOrigin) return;
			if (!event.data || typeof event.data !== "object") return;
			const msg = event.data as {
				type?: string;
				items?: unknown;
				reqId?: string;
				action?: string;
				path?: string;
				payload?: Record<string, unknown>;
			};
			if (msg.type === "openscreen-studio:back-to-editor") {
				onClose();
			} else if (msg.type === "openscreen-studio:open-export") {
				if (onOpenExport) {
					onOpenExport();
				} else {
					onClose();
				}
			} else if (msg.type === "openscreen-studio:reveal-file" && typeof msg.path === "string") {
				void window.electronAPI?.studio?.revealFile?.(msg.path);
			} else if (msg.type === "openscreen-studio:history-updated" && Array.isArray(msg.items)) {
				setHistoryItems(
					msg.items.filter(
						(item): item is StudioHistoryOption =>
							Boolean(item) &&
							typeof item === "object" &&
							typeof (item as StudioHistoryOption).idx === "string" &&
							typeof (item as StudioHistoryOption).label === "string",
					),
				);
			} else if (msg.type === "openscreen-studio:voice-ext-req" && msg.reqId && msg.action) {
				const api = window.electronAPI?.studio;
				const reply = (result: unknown) => {
					postToFrame({ type: "openscreen-studio:voice-ext-res", reqId: msg.reqId, result });
				};
				if (!api) {
					reply({ ok: false, error: "当前非桌面客户端环境" });
					return;
				}
				const run = async () => {
					switch (msg.action) {
						case "status":
							return await api.voiceExtStatus();
						case "install":
							return await api.voiceExtInstall({
								useMirror: msg.payload?.useMirror !== false,
							});
						case "cancel":
							return await api.voiceExtCancel();
						case "link":
							return await api.voiceExtLink(
								typeof msg.payload?.pythonPath === "string" ? msg.payload.pythonPath : undefined,
							);
						case "unlink":
							return await api.voiceExtUnlink();
						case "remove":
							return await api.voiceExtRemove();
						case "set-mirror":
							return await api.voiceExtSetMirror(Boolean(msg.payload?.useMirror));
						case "open-dir":
							return await api.voiceExtOpenDir();
						default:
							return { ok: false, error: `Unknown voice-ext action: ${msg.action}` };
					}
				};
				void run()
					.then(reply)
					.catch((err) =>
						reply({ ok: false, error: err instanceof Error ? err.message : String(err) }),
					);
			}
		};
		window.addEventListener("message", onMessage);
		return () => window.removeEventListener("message", onMessage);
	}, [onClose, onOpenExport, targetOrigin, postToFrame]);

	// Forward live voice-extension installation progress/logs from Electron main to Studio iframe
	useEffect(() => {
		const sub = window.electronAPI?.studio?.onVoiceExtEvent;
		if (!sub) return;
		return sub((evt) => {
			if (iframeLoadedRef.current) {
				postToFrame({ type: "openscreen-studio:voice-ext-event", event: evt });
			}
		});
	}, [postToFrame]);

	// Allow Escape to return when loading/error
	useEffect(() => {
		if (!open || (initialSrc && !error)) return;
		const onKey = (e: KeyboardEvent) => {
			if (e.key === "Escape") onClose();
		};
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	}, [open, initialSrc, error, onClose]);

	const handleFrameLoad = useCallback(() => {
		iframeLoadedRef.current = true;
		const activeTheme = readDocumentTheme();
		setTheme(activeTheme);
		postToFrame({ type: "openscreen-studio:set-theme", theme: activeTheme });
		// Flush any handoff or editor context that arrived while iframe was still booting
		if (target && lastSentNonceRef.current !== target.nonce) {
			if (deliverTargetToFrame(target)) {
				lastSentNonceRef.current = target.nonce;
			}
		}
	}, [postToFrame, target, deliverTargetToFrame]);

	const handleHistorySelect = useCallback(
		(idx: string) => {
			setSelectedHistory(idx);
			if (!idx) return;
			postToFrame({ type: "openscreen-studio:load-history", idx });
		},
		[postToFrame],
	);

	// Keep iframe mounted once loaded so switching back and forth preserves scripts/audio state
	if (!open && !initialSrc) return null;

	return (
		<div
			className={`${styles.overlay}${open ? "" : ` ${styles.overlayHidden}`}`}
			role="dialog"
			aria-label="OpenScreen Studio AI 配音与字幕"
		>
			<div className={styles.titlebar}>
				<img src={logoMark} alt="" aria-hidden className={styles.logoMark} />
				<span className={styles.brandText}>OpenScreen Studio</span>
				<span className={styles.sep} aria-hidden />
				<button type="button" className={styles.backBtn} onClick={onClose}>
					<ArrowLeft size={14} />
					<span>返回编辑器</span>
				</button>
				<select
					className={styles.historySelect}
					value={selectedHistory}
					onChange={(e) => handleHistorySelect(e.target.value)}
					title="一键回载历史项目快照（还原视频、文案、分镜秒数、打码区间与音色）"
					aria-label="历史项目回载"
				>
					<option value="">历史项目回载 ({historyItems.length})</option>
					{historyItems.map((item) => (
						<option key={item.idx} value={item.idx}>
							{item.label}
						</option>
					))}
				</select>
				<div className={styles.spacer} />
				<div className={styles.engineStatus} title="服务在线">
					<span className={styles.engineText}>Engine: F5-TTS · Edge-TTS · OpenScreen</span>
					<span className={styles.onlineDot} aria-hidden />
				</div>
			</div>
			{loading && !initialSrc ? (
				<div className={styles.stateScreen}>
					<Loader2 size={24} className="animate-spin" />
					<p className={styles.stateTitle}>正在启动 AI 配音与字幕工作台…</p>
					<p className={styles.stateDesc}>首次启动需要加载本地引擎，大约 1~2 秒。</p>
				</div>
			) : error && !initialSrc ? (
				<div className={styles.stateScreen}>
					<p className={styles.stateTitle}>AI 配音与字幕工作台启动失败</p>
					<div className={styles.errorBox}>{error}</div>
					<div className={styles.actions}>
						<button type="button" className={styles.btn} onClick={onClose}>
							<ArrowLeft size={14} />
							返回编辑器
						</button>
						<button
							type="button"
							className={`${styles.btn} ${styles.btnPrimary}`}
							onClick={() => void startSidecar()}
						>
							<RefreshCw size={14} />
							重试启动
						</button>
					</div>
				</div>
			) : initialSrc ? (
				<iframe
					ref={iframeRef}
					src={initialSrc}
					onLoad={handleFrameLoad}
					title="OpenScreen Studio AI 配音与字幕"
					className={styles.frame}
					allow="clipboard-read; clipboard-write"
				/>
			) : null}
		</div>
	);
}
