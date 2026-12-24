#!/usr/bin/env python3
"""Generate a personal AltStore / SideStore source from GitHub releases.

Inputs
------
source.json     source-level metadata: name, identifier, tintColor, ...
apps/*.json     one file per app; each names the upstream GitHub repo to watch,
                which release asset is the iOS build, and how to present it.

Outputs
-------
generated/apps.json     the source document (primary URL)
alt_store.json          identical copy under the classic filename

Every config field lives in JSON so adding an app needs no code change: drop a
file into apps/, commit, and the scheduled workflow picks it up.

Standard library only -- GitHub Actions needs no dependency install step.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.github.com"
USER_AGENT = "pyramid-altstore-self"
TIMEOUT = 60
DEFAULT_MIN_OS = "15.0"
DEFAULT_TINT = "#8E8E93"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def log(message):
    print(message, flush=True)


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def http_get_json(url, token=None, attempts=3):
    """GET JSON with a few retries: one flaky response must not freeze the source."""
    last = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
            },
        )
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (401, 403) or attempt == attempts:
                raise
        except Exception as exc:  # timeouts, resets, truncated bodies
            last = exc
            if attempt == attempts:
                raise
        wait = 2 * attempt
        log(f"    retry {attempt}/{attempts - 1} in {wait}s after {type(last).__name__}: {last}")
        time.sleep(wait)
    raise last


def fetch_releases(repo, token, pages=2):
    """Return releases newest-first, at most `pages` x 100 of them."""
    releases = []
    for page in range(1, pages + 1):
        batch = http_get_json(
            f"{API}/repos/{repo}/releases?per_page=100&page={page}", token
        )
        if not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
    return releases


def find_asset(release, name):
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            return asset
    return None


def pick_asset(release, pattern):
    """First release asset whose name matches the app's asset regex."""
    rx = re.compile(pattern, re.IGNORECASE)
    for asset in release.get("assets", []):
        if rx.search(asset.get("name", "")):
            return asset
    return None


def release_notes(app, release, asset, version):
    """Changelog text: a small JSON asset when the app publishes one, else the body."""
    spec = app.get("notesFromAsset")
    if spec:
        extra = find_asset(release, spec.get("name", ""))
        if extra is not None:
            try:
                # Release assets redirect to a CDN; urllib follows that for us.
                data = http_get_json(extra["browser_download_url"])
            except Exception as exc:  # network hiccup must not lose the release
                log(f"    notes asset unavailable ({type(exc).__name__}); using release body")
            else:
                locale = spec.get("locale")
                localized = data.get("notesByLocale") or {}
                if locale and isinstance(localized.get(locale), str):
                    text = localized[locale].strip()
                    if text:
                        return text
                text = (data.get("notes") or "").strip()
                if text:
                    return text

    body = (release.get("body") or "").strip()
    # Some upstreams only put a one-line banner in the body; a template reads
    # better there, while a real changelog (longer than minBodyLength) still wins.
    template = app.get("notesTemplate")
    if template and len(body) < int(app.get("minBodyLength", 0)):
        return template.replace("{version}", version).replace("{name}", app["name"])
    return body


# --------------------------------------------------------------------------- #
# Building the source
# --------------------------------------------------------------------------- #

def version_entry(app, release, asset):
    tag = release.get("tag_name", "")
    version = tag

    # An asset-name regex wins over the tag: some upstreams rebuild the same app
    # version several times and only the rebuild number changes in the tag
    # (LiveContainer: tag v3.8.15.6-ultimate ships a 3.8.15 ipa). SideStore
    # verifies the downloaded ipa against the source and refuses to install
    # whenever the two disagree, so the version must come from the build itself.
    pattern = app.get("versionRegex")
    name_match = re.search(pattern, asset.get("name", ""), re.IGNORECASE) if pattern else None
    if name_match:
        version = name_match.group(1)
    else:
        prefix = app.get("versionStripPrefix") or ""
        suffix = app.get("versionStripSuffix") or ""
        if prefix and version.startswith(prefix):
            version = version[len(prefix):]
        if suffix and version.endswith(suffix):
            version = version[: -len(suffix)]
        version = version or tag

    entry = {
        "version": version,
        "date": release.get("published_at", ""),
        "localizedDescription": release_notes(app, release, asset, version)
        or f"{app['name']} {version}",
        "downloadURL": asset["browser_download_url"],
        "size": asset.get("size", 0),
        "minOSVersion": app.get("minOSVersion", DEFAULT_MIN_OS),
        "_tag": tag,
    }

    # buildVersion must match CFBundleVersion inside the ipa; only set it when the
    # asset name actually carries it (PiliPlus does, DSH Go leaves it at 1).
    pattern = app.get("buildVersionRegex")
    if pattern:
        match = re.search(pattern, asset.get("name", ""), re.IGNORECASE)
        if match:
            entry["buildVersion"] = match.group(1)
    return entry


def collapse_rebuilds(versions):
    """Keep one entry per version, newest first.

    Upstreams that ship rebuilds under one app version produce several entries
    with the same version string. AltStore/SideStore key on that string, so the
    extras would only be noise; the newest build represents the version.
    """
    kept = {}
    dropped = 0
    for entry in versions:  # already sorted newest-first
        if entry["version"] in kept:
            dropped += 1
            continue
        kept[entry["version"]] = entry
    return list(kept.values()), dropped


def collect_versions(app, releases):
    """Map upstream releases to AltStore version entries, newest first."""
    seen = set()
    versions = []
    for release in releases:
        if release.get("draft"):
            continue
        if release.get("prerelease") and not app.get("includePrerelease"):
            continue
        asset = pick_asset(release, app["assetPattern"])
        if asset is None:
            continue
        entry = version_entry(app, release, asset)
        key = (entry["version"], entry["downloadURL"])
        if key in seen:
            continue
        seen.add(key)
        versions.append(entry)

    versions.sort(key=lambda v: v["date"], reverse=True)
    versions, dropped = collapse_rebuilds(versions)
    if dropped:
        log(f"  collapsed {dropped} rebuild(s) that share an already-listed version")
    cap = app.get("maxVersions")
    if cap:
        versions = versions[: int(cap)]
    return versions


def app_entry(app, versions):
    latest = versions[0]
    entry = {
        "beta": bool(app.get("beta", False)),
        "name": app["name"],
        "bundleIdentifier": app["bundleIdentifier"],
        "developerName": app["developerName"],
        "subtitle": app["subtitle"],
        "localizedDescription": app["localizedDescription"],
        "version": latest["version"],
        "versionDate": latest["date"],
        "versionDescription": latest["localizedDescription"],
        "downloadURL": latest["downloadURL"],
        "size": latest["size"],
        "iconURL": app["iconURL"],
        "tintColor": app.get("tintColor", DEFAULT_TINT),
        "category": app.get("category", "utilities"),
    }
    shots = app.get("screenshots")
    if shots:
        entry["screenshots"] = {
            "iphone": shots.get("iphone", []),
            "ipad": shots.get("ipad", []),
        }
    entry["appPermissions"] = {
        "entitlements": app.get("entitlements", []),
        "privacy": app.get("privacy", {}),
    }
    entry["versions"] = versions
    return entry


def news_entry(app, versions):
    latest = versions[0]
    version = latest["version"]
    return {
        "appID": app["bundleIdentifier"],
        "caption": f"{app['name']} {version} 已发布",
        "date": latest["date"],
        "identifier": f"{app['id']}-{version}",
        "notify": True,
        "tintColor": app.get("tintColor", DEFAULT_TINT),
        "title": f"{app['name']} {version}",
        "url": f"https://github.com/{app['repo']}/releases/tag/{latest['_tag']}",
    }


def strip_internal(versions):
    for entry in versions:
        entry.pop("_tag", None)


def write_outputs(source):
    payload = json.dumps(source, ensure_ascii=False, indent=2) + "\n"
    generated = ROOT / "generated"
    generated.mkdir(exist_ok=True)
    # newline="\n" keeps a Windows checkout byte-identical to the Linux CI run,
    # otherwise every local run would rewrite the file as CRLF and churn the diff.
    for path in (generated / "apps.json", ROOT / "alt_store.json"):
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)


def load_apps():
    configs = []
    for path in sorted((ROOT / "apps").glob("*.json")):
        app = load_json(path)
        app["id"] = app.get("id") or path.stem
        configs.append(app)
    enabled = [a for a in configs if a.get("enabled", True)]
    enabled.sort(key=lambda a: (a.get("order", 1000), a["id"]))
    return enabled


def warn(message):
    """Log a warning that also shows up as an annotation on the Actions run."""
    log(f"WARNING: {message}")
    log(f"::warning::{message}")


def load_previous():
    """Entries from the published source, used when one app cannot refresh."""
    path = ROOT / "generated" / "apps.json"
    if not path.is_file():
        return {}, {}
    try:
        doc = load_json(path)
    except Exception:
        return {}, {}
    apps = {a["bundleIdentifier"]: a for a in doc.get("apps", []) if a.get("versions")}
    news = {n["appID"]: n for n in doc.get("news", [])}
    return apps, news


def main():
    token = os.environ.get("GITHUB_TOKEN")
    source_cfg = load_json(ROOT / "source.json")
    apps = load_apps()
    if not apps:
        log("ERROR: no enabled app configs in apps/")
        return 1

    previous_apps, previous_news = load_previous()

    built = []     # (app, versions, reused_previous)
    missing = []
    for app in apps:
        log(f"[{app['id']}] {app['repo']}")
        versions = None
        try:
            releases = fetch_releases(
                app["repo"], token, pages=int(app.get("maxPages", 2))
            )
        except Exception as exc:
            log(f"  ERROR: cannot fetch releases ({type(exc).__name__}: {exc})")
        else:
            versions = collect_versions(app, releases)
            if versions:
                log(f"  {len(releases)} releases -> {len(versions)} iOS builds, "
                    f"latest {versions[0]['version']}")
                # The upstream usually publishes the APK first and the iOS build
                # afterwards (or not at all when its iOS job fails). Say so instead
                # of looking silently stale.
                newest = next(
                    (r for r in releases if not r.get("draft") and not r.get("prerelease")),
                    None,
                )
                if newest and pick_asset(newest, app["assetPattern"]) is None:
                    warn(f"{app['name']}: 上游最新 {newest['tag_name']} 没有 iOS 包，"
                         f"源里仍是 {versions[0]['version']}")
            else:
                log(f"  ERROR: no iOS build found in {len(releases)} releases")

        if versions:
            built.append((app, versions, False))
            continue

        # One upstream hiccup must not freeze every other app: keep this app's
        # last published entry and let the rest of the source move on.
        previous = previous_apps.get(app["bundleIdentifier"])
        if previous:
            warn(f"{app['name']}: 本次刷新失败，沿用上一版 {previous['version']}，其余应用照常更新")
            built.append((app, previous["versions"], True))
        else:
            missing.append(app["id"])

    # Only a brand-new app without anything to fall back on is fatal.
    if missing:
        log(f"ERROR: no usable release and no previous entry for: {', '.join(missing)}")
        return 1

    app_entries = []
    news = []
    summary = []
    for app, versions, reused in built:
        versions = [dict(v) for v in versions]
        if reused:
            previous_new = previous_news.get(app["bundleIdentifier"])
            if previous_new:
                news.append(previous_new)
        else:
            news.append(news_entry(app, versions))  # needs _tag, so before stripping
        strip_internal(versions)
        app_entries.append(app_entry(app, versions))
        summary.append(
            f"{app['name']} {versions[0]['version']}" + (" (kept)" if reused else "")
        )

    featured = [
        entry["bundleIdentifier"]
        for (app, _, _), entry in zip(built, app_entries)
        if app.get("featured", True)
    ]

    source = {
        "name": source_cfg["name"],
        "identifier": source_cfg["identifier"],
        "website": source_cfg["website"],
        "subtitle": source_cfg["subtitle"],
        "description": source_cfg["description"],
        "iconURL": source_cfg["iconURL"],
        "tintColor": source_cfg.get("tintColor", DEFAULT_TINT),
        "featuredApps": featured,
        "apps": app_entries,
        "news": [n for n in news if _news_enabled(built, n["appID"])],
    }

    write_outputs(source)

    total = sum(len(a["versions"]) for a in app_entries)
    log(f"generated source with {len(app_entries)} apps / {total} versions")
    for line in summary:
        log(f"  {line}")

    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as handle:
            handle.write("summary=" + "; ".join(summary) + "\n")
    return 0


def _news_enabled(built, bundle_id):
    for app, _, _ in built:
        if app["bundleIdentifier"] == bundle_id:
            return bool(app.get("news", True))
    return False


if __name__ == "__main__":
    sys.exit(main())
