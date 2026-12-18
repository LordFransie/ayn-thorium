"""Build README.md from ayn-thorium.json and pages/*.md, with each app's current version.

Versions are looked up the way Obtainium does it. The approach is adapted from
https://github.com/RJNY/Obtainium-Emulation-Pack (public domain).

  python scripts/build_readme.py           look up versions and write README.md
  python scripts/build_readme.py --check   only validate ayn-thorium.json, offline

Exits 1 if the config is invalid (nothing is written) or if any app could not be
resolved (README.md is still written, keeping that app's last known version).
Set GITHUB_TOKEN to avoid GitHub's rate limit.
"""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "ayn-thorium.json"
README = ROOT / "README.md"
PAGES = ROOT / "pages"
USER_AGENT = "Obtainium/1.0"
ADD_LINK = "https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/"
UNKNOWN = "-"


def validate(config):
    errors = []
    categories = json.loads(config["settings"]["categories"])
    seen = set()
    for app in config["apps"]:
        name = app["name"]
        for key in (app["id"], app["url"].lower()):
            if key in seen:
                errors.append(f"{name}: duplicate {key}")
            seen.add(key)
        if not app["categories"]:
            errors.append(f"{name}: has no category")
        errors += [f"{name}: unknown category {c}" for c in app["categories"] if c not in categories]
        if app["overrideSource"] not in ("GitHub", "HTML"):
            errors.append(f"{name}: source {app['overrideSource']} is not supported by this script")
        settings = json.loads(app["additionalSettings"])
        if settings.get("github-creds"):
            errors.append(f"{name}: github-creds must be empty, this repo is public")
        for owner in [settings, *settings.get("intermediateLink", [])]:
            for key, value in owner.items():
                if "regex" in key.lower() and value:
                    try:
                        re.compile(value)
                    except re.error as e:
                        errors.append(f"{name}: bad {key}: {e}")
    return errors


def fetch(url, headers=None):
    request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as response:
                return response.read().decode("utf-8", "replace"), response.url
        except OSError as e:
            # HTTP 4xx is a real answer; timeouts, resets and 5xx are worth another try.
            if attempt == 2 or 400 <= getattr(e, "code", 500) < 500:
                raise
            time.sleep(3 * (attempt + 1))


def extract_version(text, settings):
    pattern = settings.get("versionExtractionRegEx")
    if not pattern:
        return text
    match = re.search(pattern, text)
    if not match:
        raise ValueError("versionExtractionRegEx matched nothing")
    group = settings.get("matchGroupToUse") or "$0"
    group = f"${group}" if group.isdigit() else group
    return re.sub(r"\$(\d+)", lambda m: match.group(int(m[1])) or "", group)


def filter_apks(names, settings):
    pattern = settings.get("apkFilterRegEx")
    if not pattern:
        return names
    return [n for n in names if bool(re.search(pattern, n)) != settings.get("invertAPKFilter", False)]


def github_version(app, settings):
    owner, repo = urlparse(app["url"]).path.strip("/").split("/")[:2]
    token = os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body, _ = fetch(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100", headers)
    releases = [r for r in json.loads(body) if not r["draft"]]
    for release in sorted(releases, key=lambda r: r["published_at"], reverse=True):
        if release["prerelease"] and not settings.get("includePrereleases"):
            continue
        if not re.search(settings.get("filterReleaseTitlesByRegEx") or "", release["name"] or ""):
            continue
        if not re.search(settings.get("filterReleaseNotesByRegEx") or "", release["body"] or ""):
            continue
        apks = [a["name"] for a in release["assets"] if a["name"].lower().endswith((".apk", ".xapk"))]
        if not settings.get("trackOnly") and not filter_apks(apks, settings):
            if settings.get("fallbackToOlderReleases", True):
                continue
            break
        use_title = settings.get("releaseTitleAsVersion") and release["name"]
        return extract_version(release["name"] if use_title else release["tag_name"], settings)
    raise ValueError("no release with a matching APK")


def natural_key(text):
    return [(1, int(p), "") if p.isdigit() else (0, 0, p) for p in re.findall(r"\d+|\D+", text)]


def find_links(body, base, rule):
    links = [unescape(h) for h in re.findall(r"""<a\s[^>]*?href\s*=\s*["']([^"']+)""", body, re.I)]
    if not links or rule.get("matchLinksOutsideATags"):
        links = re.findall(r"""https?://[^\s"'<>\\]+""", body)
    links = [urljoin(base, link) for link in links]
    pattern = rule.get("customLinkFilterRegex")
    links = [x for x in links if (re.search(pattern, x) if pattern else x.lower().endswith((".apk", ".xapk")))]
    if not rule.get("skipSort"):
        last = rule.get("sortByLastLinkSegment")
        links.sort(key=lambda x: natural_key(x.rstrip("/").rsplit("/", 1)[-1] if last else x))
        if rule.get("reverseSort"):
            links.reverse()
    return links


def html_version(app, settings):
    headers = dict(h["requestHeader"].split(": ", 1) for h in settings.get("requestHeader", []) if h["requestHeader"])
    url = app["url"]
    for step in settings.get("intermediateLink", []):
        links = find_links(*fetch(url, headers), step)
        if not links:
            raise ValueError(f"no matching link on {url}")
        url = links[-1]
    body, base = fetch(url, headers)
    links = filter_apks(find_links(body, base, settings), settings)
    if not links:
        raise ValueError(f"no APK link on {url}")
    if not settings.get("versionExtractionRegEx"):
        return UNKNOWN
    return extract_version(body if settings.get("versionExtractWholePage") else links[-1], settings)


def look_up(app):
    """(version, None) or (None, error)."""
    settings = json.loads(app["additionalSettings"])
    try:
        return (github_version if app["overrideSource"] == "GitHub" else html_version)(app, settings), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def previous_versions():
    if not README.exists():
        return {}
    return dict(re.findall(r"^\| <img [^|]*\| \[([^\]]+)\][^|]*\| `?([^|`]+?)`? \|", README.read_text("utf-8"), re.M))


def row(app, version, extras):
    extra = extras.get(app["id"], {})
    owner = extra.get("iconOwner") or urlparse(app["url"]).path.split("/")[1]
    src = extra.get("icon") or f"https://github.com/{owner}.png?size=64"
    icon = f'<img src="{src}" width="32" height="32" alt="">'
    about = json.loads(app["additionalSettings"]).get("about", "").replace("|", "\\|")
    add = ADD_LINK + quote(json.dumps(app, separators=(",", ":"), ensure_ascii=False), safe="")
    if " " in version:  # some apps use a whole release title as their version
        number = re.search(r"v?\d+(?:\.\d+)+", version)
        version = number[0] if number else version
    version = version if version == UNKNOWN else f"`{version.replace('|', '')}`"
    return f"| {icon} | [{app['name']}]({extra.get('page') or app['url']}) | {version} | {about} | [Add]({add}) |"


def build(config, versions):
    extras = json.loads((PAGES / "apps.json").read_text("utf-8"))
    lines = [(PAGES / "header.md").read_text("utf-8").strip(), ""]
    for category in json.loads(config["settings"]["categories"]):
        apps = sorted((a for a in config["apps"] if category in a["categories"]), key=lambda a: a["name"].lower())
        if apps:
            lines += [f"### {category}", "", "| | App | Version | What it is | Obtainium |", "|---|---|---|---|---|"]
            lines += [row(a, versions[a["id"]], extras) for a in apps]
            lines.append("")
    lines.append((PAGES / "footer.md").read_text("utf-8").strip())
    return "\n".join(lines) + "\n"


def main():
    config = json.loads(CONFIG.read_text("utf-8"))
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "ERROR "
    errors = validate(config)
    if errors:
        print("\n".join(prefix + e for e in errors))
        return 1
    print(f"Config is valid: {len(config['apps'])} apps")
    if "--check" in sys.argv[1:]:
        return 0

    old, versions, failed = previous_versions(), {}, 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for app, (version, error) in zip(config["apps"], pool.map(look_up, config["apps"])):
            versions[app["id"]] = version or old.get(app["name"], UNKNOWN)
            if error:
                failed += 1
                print(f"{prefix}{app['name']}: {error}")
            else:
                print(f"ok    {app['name']}: {version}")
    README.write_text(build(config, versions), "utf-8")
    print(f"README.md written, {failed} app(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
