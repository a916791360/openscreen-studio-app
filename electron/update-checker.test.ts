import { describe, expect, it, vi } from "vitest";
import { checkLatestRelease, compareVersions } from "./update-checker";

const REPO = "a916791360/openscreen-studio-app";
const LATEST_URL = `https://github.com/${REPO}/releases/latest`;
const ATOM_URL = `https://github.com/${REPO}/releases.atom`;

function releaseResponse(payload: unknown, status = 200) {
	return {
		ok: status >= 200 && status < 300,
		status,
		json: vi.fn().mockResolvedValue(payload),
		text: vi
			.fn()
			.mockResolvedValue(typeof payload === "string" ? payload : JSON.stringify(payload)),
	};
}

function atomFeed(tags: string[]) {
	const entries = tags
		.map(
			(tag) => `  <entry>
    <id>tag:github.com,2008:Repository/1/${tag}</id>
    <link rel="alternate" type="text/html" href="https://github.com/${REPO}/releases/tag/${tag}"/>
    <title>${tag}</title>
  </entry>`,
		)
		.join("\n");
	return `<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">\n${entries}\n</feed>`;
}

describe("compareVersions", () => {
	it("implements semantic version ordering for stable and prerelease builds", () => {
		expect(compareVersions("v2.0.0", "1.9.9")).toBeGreaterThan(0);
		expect(compareVersions("1.9.0", "1.9.0-rc.2")).toBeGreaterThan(0);
		expect(compareVersions("1.9.0-rc.10", "1.9.0-rc.2")).toBeGreaterThan(0);
		expect(compareVersions("1.9.0+build.2", "v1.9.0+build.1")).toBe(0);
	});

	it("preserves precision for oversized core identifiers", () => {
		expect(compareVersions("9007199254740993.0.0", "9007199254740992.0.0")).toBeGreaterThan(0);
	});

	it.each([
		"01.0.0",
		"1.02.0",
		"1.0.03",
		"1.0.0-rc.01",
	])("rejects leading-zero numeric identifiers in %s", (version) => {
		expect(() => compareVersions(version, "1.0.0")).toThrow("invalid semantic version");
	});
});

describe("checkLatestRelease", () => {
	it("reports a newer official stable release from github.com web JSON", async () => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				id: 12345,
				tag_name: "v4.1.0",
				update_url: `/${REPO}/releases/tag/v4.1.0`,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).resolves.toEqual({
			kind: "available",
			currentVersion: "4.0.0",
			latestVersion: "4.1.0",
			releaseUrl: `https://github.com/${REPO}/releases/tag/v4.1.0`,
		});
		expect(fetchLatest).toHaveBeenCalledWith(
			LATEST_URL,
			expect.objectContaining({
				headers: expect.objectContaining({ Accept: "application/json" }),
			}),
		);
	});

	it("also accepts REST-shaped payloads carrying html_url", async () => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v4.2.0",
				html_url: `https://github.com/${REPO}/releases/tag/v4.2.0`,
				draft: false,
				prerelease: false,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).resolves.toEqual({
			kind: "available",
			currentVersion: "4.0.0",
			latestVersion: "4.2.0",
			releaseUrl: `https://github.com/${REPO}/releases/tag/v4.2.0`,
		});
	});

	it("reports current when the installed version is equal or newer", async () => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v4.0.0",
				update_url: `/${REPO}/releases/tag/v4.0.0`,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.1", fetchLatest })).resolves.toEqual({
			kind: "current",
			currentVersion: "4.0.1",
			latestVersion: "4.0.0",
		});
		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).resolves.toEqual({
			kind: "current",
			currentVersion: "4.0.0",
			latestVersion: "4.0.0",
		});
	});

	it("reports current cleanly when the repository has no published releases yet (web index or 404)", async () => {
		const emptyIndex = vi.fn().mockResolvedValue(
			releaseResponse({
				payload: {
					releasesIndexRoute: {
						repository: { ownerLogin: "a916791360", name: "openscreen-studio-app" },
					},
				},
			}),
		);
		await expect(
			checkLatestRelease({ currentVersion: "4.0.0", fetchLatest: emptyIndex }),
		).resolves.toEqual({
			kind: "current",
			currentVersion: "4.0.0",
			latestVersion: "4.0.0",
		});

		const notFound = vi.fn().mockResolvedValue(releaseResponse({}, 404));
		await expect(
			checkLatestRelease({ currentVersion: "4.0.0", fetchLatest: notFound }),
		).resolves.toEqual({
			kind: "current",
			currentVersion: "4.0.0",
			latestVersion: "4.0.0",
		});
	});

	it("forwards the cancellation signal", async () => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v4.0.0",
				update_url: `/${REPO}/releases/tag/v4.0.0`,
			}),
		);
		const controller = new AbortController();

		await checkLatestRelease({
			currentVersion: "4.0.0",
			fetchLatest,
			signal: controller.signal,
		});

		expect(fetchLatest).toHaveBeenCalledWith(
			LATEST_URL,
			expect.objectContaining({ signal: controller.signal }),
		);
	});

	it.each([
		{ draft: true, prerelease: false },
		{ draft: false, prerelease: true },
	])("rejects draft and prerelease payloads: %o", async ({ draft, prerelease }) => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v4.1.0",
				html_url: `https://github.com/${REPO}/releases/tag/v4.1.0`,
				draft,
				prerelease,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).rejects.toThrow(
			"invalid GitHub release response",
		);
	});

	it("rejects a release URL outside the official repository", async () => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v9.9.9",
				html_url: "https://example.com/openscreen-9.9.9.exe",
				draft: false,
				prerelease: false,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).rejects.toThrow(
			"untrusted release URL",
		);
	});

	it.each([
		`https://github.com/${REPO}/releases/download/v9.9.9/app.zip`,
		`https://github.com/${REPO}/releases/tag/v9.9.8`,
		`https://github.com/${REPO}/releases/tag/v9.9.9?download=1`,
		`https://github.com/${REPO}/releases/tag/v9.9.9#notes`,
		"https://github.com/getopenscreen/openscreen/releases/tag/v9.9.9",
	])("rejects an invalid official-repository URL: %s", async (htmlUrl) => {
		const fetchLatest = vi.fn().mockResolvedValue(
			releaseResponse({
				tag_name: "v9.9.9",
				html_url: htmlUrl,
				draft: false,
				prerelease: false,
			}),
		);

		await expect(checkLatestRelease({ currentVersion: "4.0.0", fetchLatest })).rejects.toThrow(
			"untrusted release URL",
		);
	});

	// releases/latest never returns a prerelease, so an RC reads the Atom release feed (#1447).
	describe("on a release candidate", () => {
		const feed = atomFeed(["v4.0.0", "v4.1.0-rc.2", "v4.1.0-rc.1", "nightly"]);

		it("offers the next RC from the Atom release feed", async () => {
			const fetchLatest = vi.fn().mockResolvedValue(releaseResponse(feed));

			await expect(
				checkLatestRelease({ currentVersion: "4.1.0-rc.1", fetchLatest }),
			).resolves.toEqual({
				kind: "available",
				currentVersion: "4.1.0-rc.1",
				latestVersion: "4.1.0-rc.2",
				releaseUrl: `https://github.com/${REPO}/releases/tag/v4.1.0-rc.2`,
			});
			expect(fetchLatest).toHaveBeenCalledWith(ATOM_URL, expect.anything());
		});

		it("offers the stable release that supersedes it", async () => {
			const fetchLatest = vi
				.fn()
				.mockResolvedValue(releaseResponse(atomFeed(["v4.1.0", "v4.1.0-rc.2"])));

			await expect(
				checkLatestRelease({ currentVersion: "4.1.0-rc.2", fetchLatest }),
			).resolves.toMatchObject({ kind: "available", latestVersion: "4.1.0" });
		});

		it("reports current on the newest RC or empty feed", async () => {
			const fetchLatest = vi.fn().mockResolvedValue(releaseResponse(feed));

			await expect(
				checkLatestRelease({ currentVersion: "4.1.0-rc.2", fetchLatest }),
			).resolves.toMatchObject({ kind: "current", latestVersion: "4.1.0-rc.2" });

			const emptyFeed = vi.fn().mockResolvedValue(releaseResponse(atomFeed([])));
			await expect(
				checkLatestRelease({ currentVersion: "4.1.0-rc.1", fetchLatest: emptyFeed }),
			).resolves.toEqual({
				kind: "current",
				currentVersion: "4.1.0-rc.1",
				latestVersion: "4.1.0-rc.1",
			});
		});

		it("rejects non-Atom XML responses", async () => {
			const fetchLatest = vi.fn().mockResolvedValue(releaseResponse("<html>not a feed</html>"));
			await expect(
				checkLatestRelease({ currentVersion: "4.1.0-rc.1", fetchLatest }),
			).rejects.toThrow("invalid GitHub release response");
		});
	});

	it("rejects unsuccessful or malformed GitHub responses", async () => {
		const unavailable = vi.fn().mockResolvedValue(releaseResponse({}, 503));
		await expect(
			checkLatestRelease({ currentVersion: "4.0.0", fetchLatest: unavailable }),
		).rejects.toThrow("GitHub release check failed (503)");

		const malformed = vi.fn().mockResolvedValue(releaseResponse({ tag_name: "v4.1.0" }));
		await expect(
			checkLatestRelease({ currentVersion: "4.0.0", fetchLatest: malformed }),
		).rejects.toThrow("invalid GitHub release response");
	});
});
