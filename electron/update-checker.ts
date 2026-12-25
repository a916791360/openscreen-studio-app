const REPO_OWNER = "a916791360";
const REPO_NAME = "openscreen-studio-app";
// Use github.com web endpoints (same as electron-updater's GitHubProvider) rather than
// api.github.com, which enforces a strict 60 req/hr per-IP limit and regularly returns HTTP 403
// behind shared NATs or proxy nodes.
const LATEST_RELEASE_URL = `https://github.com/${REPO_OWNER}/${REPO_NAME}/releases/latest`;
const RELEASES_ATOM_URL = `https://github.com/${REPO_OWNER}/${REPO_NAME}/releases.atom`;
const OFFICIAL_RELEASE_PREFIX = `/${REPO_OWNER}/${REPO_NAME}/releases/tag/`;

interface ReleaseResponse {
	ok: boolean;
	status: number;
	json(): Promise<unknown>;
	text?(): Promise<string>;
}

type FetchLatestRelease = (
	url: string,
	init: {
		headers: Record<string, string>;
		signal?: AbortSignal;
	},
) => Promise<ReleaseResponse>;

interface ParsedVersion {
	major: bigint;
	minor: bigint;
	patch: bigint;
	prerelease: string[];
	normalized: string;
}

function parseVersion(value: string): ParsedVersion {
	const match = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(
		value.trim(),
	);
	if (!match) throw new Error(`invalid semantic version: ${value}`);
	const prerelease = match[4]?.split(".") ?? [];
	const coreIdentifiers = [match[1], match[2], match[3]];
	if (
		[...coreIdentifiers, ...prerelease].some(
			(identifier) => /^\d+$/.test(identifier) && identifier.length > 1 && identifier[0] === "0",
		)
	) {
		throw new Error(`invalid semantic version: ${value}`);
	}
	const major = BigInt(match[1]);
	const minor = BigInt(match[2]);
	const patch = BigInt(match[3]);
	const core = `${major}.${minor}.${patch}`;
	return {
		major,
		minor,
		patch,
		prerelease,
		normalized: prerelease.length > 0 ? `${core}-${prerelease.join(".")}` : core,
	};
}

function comparePrerelease(left: string[], right: string[]): number {
	if (left.length === 0 || right.length === 0) {
		return left.length === right.length ? 0 : left.length === 0 ? 1 : -1;
	}
	for (let i = 0; i < Math.max(left.length, right.length); i++) {
		const a = left[i];
		const b = right[i];
		if (a === undefined || b === undefined) return a === b ? 0 : a === undefined ? -1 : 1;
		if (a === b) continue;
		const aNumeric = /^\d+$/.test(a);
		const bNumeric = /^\d+$/.test(b);
		if (aNumeric && bNumeric) return BigInt(a) > BigInt(b) ? 1 : -1;
		if (aNumeric !== bNumeric) return aNumeric ? -1 : 1;
		return a > b ? 1 : -1;
	}
	return 0;
}

export function compareVersions(left: string, right: string): number {
	const a = parseVersion(left);
	const b = parseVersion(right);
	for (const key of ["major", "minor", "patch"] as const) {
		if (a[key] !== b[key]) return a[key] > b[key] ? 1 : -1;
	}
	return comparePrerelease(a.prerelease, b.prerelease);
}

function officialReleaseUrl(value: string, tag: string): string {
	let url: URL;
	try {
		url = new URL(value);
	} catch {
		throw new Error("untrusted release URL");
	}
	const encodedTag = url.pathname.slice(OFFICIAL_RELEASE_PREFIX.length);
	let decodedTag = "";
	try {
		decodedTag = decodeURIComponent(encodedTag);
	} catch {
		throw new Error("untrusted release URL");
	}
	if (
		url.protocol !== "https:" ||
		url.hostname !== "github.com" ||
		url.port !== "" ||
		!url.pathname.startsWith(OFFICIAL_RELEASE_PREFIX) ||
		decodedTag !== tag ||
		url.search !== "" ||
		url.hash !== ""
	) {
		throw new Error("untrusted release URL");
	}
	return url.toString();
}

export type UpdateCheckResult =
	| {
			kind: "available";
			currentVersion: string;
			latestVersion: string;
			releaseUrl: string;
	  }
	| {
			kind: "current";
			currentVersion: string;
			latestVersion: string;
	  };

interface Release {
	tag_name: string;
	html_url: string;
}

/** GitHub's `/releases/latest` web endpoint redirects to `/releases` when a repository has no
 *  published releases yet, returning a JSON envelope with `payload.releasesIndexRoute` and no
 *  `tag_name`. Treat that as "no newer release exists" rather than a broken check. */
function isEmptyReleasesIndex(payload: unknown): boolean {
	if (typeof payload !== "object" || payload === null) return false;
	const root = payload as Record<string, unknown>;
	if (typeof root.tag_name === "string") return false;
	const inner = root.payload;
	return (
		typeof inner === "object" &&
		inner !== null &&
		"releasesIndexRoute" in (inner as Record<string, unknown>)
	);
}

function asRelease(payload: unknown, allowPrerelease: boolean): Release {
	const fields = payload as Record<string, unknown>;
	if (typeof payload !== "object" || payload === null || typeof fields.tag_name !== "string") {
		throw new Error("invalid GitHub release response");
	}
	// REST API responses carry explicit `draft`/`prerelease` flags; github.com web `/releases/latest`
	// JSON omits them because the endpoint itself only resolves to published stable releases.
	if (fields.draft !== undefined && fields.draft !== false) {
		throw new Error("invalid GitHub release response");
	}
	if (fields.prerelease !== undefined) {
		if (allowPrerelease ? typeof fields.prerelease !== "boolean" : fields.prerelease !== false) {
			throw new Error("invalid GitHub release response");
		}
	}
	let htmlUrl: string;
	if (typeof fields.html_url === "string") {
		htmlUrl = fields.html_url;
	} else if (typeof fields.update_url === "string" && fields.update_url.startsWith("/")) {
		htmlUrl = `https://github.com${fields.update_url}`;
	} else {
		throw new Error("invalid GitHub release response");
	}
	return { tag_name: fields.tag_name, html_url: htmlUrl };
}

function parseAtomReleases(xml: string): Release[] {
	if (!/<feed\b/i.test(xml)) {
		throw new Error("invalid GitHub release response");
	}
	const releases: Release[] = [];
	const entryRegex = /<entry\b[^>]*>([\s\S]*?)<\/entry>/gi;
	for (const match of xml.matchAll(entryRegex)) {
		const entryXml = match[1];
		const linkMatch = /<link\b[^>]*\bhref=["']([^"']+)["'][^>]*>/i.exec(entryXml);
		if (!linkMatch) continue;
		const href = linkMatch[1];
		let parsed: URL;
		try {
			parsed = new URL(href);
		} catch {
			continue;
		}
		if (!parsed.pathname.startsWith(OFFICIAL_RELEASE_PREFIX)) continue;
		let tag: string;
		try {
			tag = decodeURIComponent(parsed.pathname.slice(OFFICIAL_RELEASE_PREFIX.length));
		} catch {
			continue;
		}
		try {
			parseVersion(tag);
			const verifiedUrl = officialReleaseUrl(href, tag);
			releases.push({ tag_name: tag, html_url: verifiedUrl });
		} catch {
			// Skip non-semver tags (e.g. rolling asset tags) rather than aborting the update check.
		}
	}
	return releases;
}

function newestRelease(releases: Release[]): Release {
	return releases.reduce((newest, release) =>
		compareVersions(release.tag_name, newest.tag_name) > 0 ? release : newest,
	);
}

export async function checkLatestRelease(options: {
	currentVersion: string;
	fetchLatest: FetchLatestRelease;
	signal?: AbortSignal;
}): Promise<UpdateCheckResult> {
	const current = parseVersion(options.currentVersion);
	// releases/latest only ever resolves to a stable release, so an RC would never be offered the
	// next RC (#1447). An RC tester opted into prereleases: read the Atom release feed instead.
	const onPrerelease = current.prerelease.length > 0;
	const response = await options.fetchLatest(
		onPrerelease ? RELEASES_ATOM_URL : LATEST_RELEASE_URL,
		{
			headers: {
				Accept: onPrerelease
					? "application/atom+xml, application/xml, text/xml"
					: "application/json",
				"User-Agent": "OpenScreen-Studio",
			},
			...(options.signal ? { signal: options.signal } : {}),
		},
	);
	if (response.status === 404) {
		return {
			kind: "current",
			currentVersion: current.normalized,
			latestVersion: current.normalized,
		};
	}
	if (!response.ok) throw new Error(`GitHub release check failed (${response.status})`);

	let release: Release;
	if (onPrerelease) {
		if (typeof response.text !== "function") {
			throw new Error("invalid GitHub release response");
		}
		const xml = await response.text();
		const releases = parseAtomReleases(xml);
		if (releases.length === 0) {
			return {
				kind: "current",
				currentVersion: current.normalized,
				latestVersion: current.normalized,
			};
		}
		release = newestRelease(releases);
	} else {
		const payload = await response.json();
		if (isEmptyReleasesIndex(payload)) {
			return {
				kind: "current",
				currentVersion: current.normalized,
				latestVersion: current.normalized,
			};
		}
		release = asRelease(payload, false);
	}

	const latest = parseVersion(release.tag_name);
	const comparison = compareVersions(latest.normalized, current.normalized);
	if (comparison <= 0) {
		return {
			kind: "current",
			currentVersion: current.normalized,
			latestVersion: latest.normalized,
		};
	}

	return {
		kind: "available",
		currentVersion: current.normalized,
		latestVersion: latest.normalized,
		releaseUrl: officialReleaseUrl(release.html_url, release.tag_name),
	};
}
