import { ArrowLeft, Loader2, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import logoMark from "@/assets/openscreen-mark.png";
import { useTheme } from "@/hooks/useTheme";
import styles from "./StudioOverlay.module.css";

export interface StudioHandoffTarget {
	videoPath?: string | null;
	handoffPath?: string | null;
	isExported?: boolean;
	nonce: number;
}

interface StudioOverlayProps {
	open: boolean;
	target: StudioHandoffTarget | null;
	onClose: () => void;
}

export function StudioOverlay({ open, target, onClose }: StudioOverlayProps) {
	const { theme } = useTheme();
	const iframeRef = useRef<HTMLIFrameElement | null>(null);
	const [baseUrl, setBaseUrl] = useState<string | null>(null);
	const [initialSrc, setInitialSrc] = useState<string | null>(null);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const lastSentNonceRef = useRef<number>(-1);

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
			setInitialSrc((prev) => {
				if (prev) return prev;
				const params = new URLSearchParams({ embedded: "1", desktopBar: "1", theme });
				if (target?.videoPath) params.set("video", target.videoPath);
				if (target?.handoffPath) params.set("handoff", target.handoffPath);
				lastSentNonceRef.current = target?.nonce ?? -1;
				return `${res.url}/?${params.toString()}`;
			});
			setLoading(false);
		} catch (err) {
			setError(err instanceof Error ? err.message : String(err));
			setLoading(false);
		}
	}, [target, theme]);

	useEffect(() => {
		if (!open) return;
		if (!baseUrl) {
			void startSidecar();
		}
	}, [open, baseUrl, startSidecar]);

	// Push new video/project handoffs seamlessly into the already-loaded Studio iframe
	useEffect(() => {
		if (!open || !baseUrl || !initialSrc || !target?.videoPath) return;
		if (lastSentNonceRef.current === target.nonce) return;
		const win = iframeRef.current?.contentWindow;
		if (!win) return;
		win.postMessage(
			{
				type: "openscreen-studio:load-handoff",
				videoPath: target.videoPath,
				handoffPath: target.handoffPath ?? "",
				isExported: target.isExported !== false,
			},
			"*",
		);
		lastSentNonceRef.current = target.nonce;
	}, [open, baseUrl, initialSrc, target]);

	// Sync light/dark theme to embedded Studio
	useEffect(() => {
		if (!open || !initialSrc) return;
		iframeRef.current?.contentWindow?.postMessage(
			{ type: "openscreen-studio:set-theme", theme },
			"*",
		);
	}, [open, initialSrc, theme]);

	// Listen for "返回编辑器" inside Studio iframe
	useEffect(() => {
		const onMessage = (event: MessageEvent) => {
			if (event.data && typeof event.data === "object") {
				if (event.data.type === "openscreen-studio:back-to-editor") {
					onClose();
				}
			}
		};
		window.addEventListener("message", onMessage);
		return () => window.removeEventListener("message", onMessage);
	}, [onClose]);

	// Allow Escape to return when loading/error
	useEffect(() => {
		if (!open || (initialSrc && !error)) return;
		const onKey = (e: KeyboardEvent) => {
			if (e.key === "Escape") onClose();
		};
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	}, [open, initialSrc, error, onClose]);

	const syncThemeToFrame = useCallback(() => {
		iframeRef.current?.contentWindow?.postMessage(
			{ type: "openscreen-studio:set-theme", theme },
			"*",
		);
	}, [theme]);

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
					onLoad={syncThemeToFrame}
					title="OpenScreen Studio AI 配音与字幕"
					className={styles.frame}
					allow="clipboard-read; clipboard-write"
				/>
			) : null}
		</div>
	);
}
