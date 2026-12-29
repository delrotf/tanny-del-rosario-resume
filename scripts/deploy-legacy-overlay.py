#!/usr/bin/env python3
"""Deploy only this legacy résumé's checkout-controlled synchronization/layout overlay.
Incrementally clones the current production release, preserving all unchanged file
paths, app hashes, serving configuration and rollback versions. Dry run by default.
"""
import argparse
import base64
import gzip
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://firebasehosting.googleapis.com/v1beta1/"
TOKEN = None

VERSION = 'v1'
REPOSITORY = 'delrotf/tanny-del-rosario-resume'
PROJECT = 'tanny-del-rosario-resume'
SITE = 'tanny-del-rosario-resume'
ADAPTER_FILE = 'workspace/resume-sync.js'
LIVE_ASSET = '/resume-sync.js'

def sri_value(algorithm, data):
    return base64.b64encode(hashlib.new(algorithm, data).digest()).decode("ascii")


def request(url, method="GET", data=None, authenticated=False, binary=False):
    headers = {"Cache-Control": "no-cache", "Accept-Encoding": "identity"}
    if authenticated:
        if urllib.parse.urlsplit(url).hostname not in (
            "firebasehosting.googleapis.com", "upload-firebasehosting.googleapis.com"
        ):
            raise RuntimeError("Refusing to send credentials outside Firebase Hosting APIs")
        headers["Authorization"] = "Bearer " + TOKEN
    if data is not None:
        headers["Content-Type"] = "application/octet-stream" if binary else "application/json"
        if not binary:
            data = json.dumps(data).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=90) as response:
        raw = response.read()
        if binary or not authenticated:
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw
        return json.loads(raw or b"{}")


def api(path, method="GET", data=None):
    return request(API + path, method, data, authenticated=True)


def live_version(site):
    channel = api(f"sites/{site}/channels/live")
    version = channel["release"]["version"]["name"]
    if not version.startswith(f"sites/{site}/versions/"):
        raise RuntimeError(f"Unexpected live version for {site}")
    return version


def manifest(version):
    entries = {}
    page = ""
    while True:
        q = urllib.parse.urlencode({"pageSize": 1000, "status": "ACTIVE", **(
            {"pageToken": page} if page else {}
        )})
        result = api(f"{version}/files?{q}")
        for item in result.get("files", []):
            path = "/" + item["path"].lstrip("/")
            sha = item["hash"]
            if not re.fullmatch(r"[0-9a-f]{64}", sha) or path in entries:
                raise RuntimeError(f"Unexpected manifest item: {path}")
            entries[path] = sha
        page = result.get("nextPageToken", "")
        if not page:
            return entries


def fetch_file(site, path):
    url = f"https://{site}.web.app" + urllib.parse.quote(path, safe="/")
    return request(url + "?resume-link-check=" + str(time.time_ns()))


PROFILE_URL = "https://tanny-del-rosario-resume-v3.web.app/profile.json"


def profile_date(profile):
    source = profile["source"]
    return max((source.get(k, "") for k in ("capturedAt", "reviewedAt", "projectsReviewedAt", "importedAt")), default="")


def load_profile():
    profile = json.loads(request(PROFILE_URL + "?sync=" + str(time.time_ns())))
    if profile.get("name") != "Tanny del Rosario":
        raise RuntimeError("Unexpected profile name")
    for key in ("summary", "experience", "projects", "skillGroups", "education", "certifications", "development", "awards", "languages"):
        if not isinstance(profile.get(key), list):
            raise RuntimeError("Missing profile field: " + key)
    if not profile["experience"] or not profile["projects"] or not profile_date(profile):
        raise RuntimeError("Live V3 profile is missing required entries; refusing to publish")
    for key in ("experience", "projects"):
        ids = [row["id"] for row in profile[key]]
        if len(ids) != len(set(ids)):
            raise RuntimeError("Duplicate IDs in " + key)
    print("Current V3 profile:", profile["name"], "updated", profile_date(profile))
    for key in ("experience", "projects", "certifications", "education", "awards", "skillGroups"):
        print(f"  {len(profile[key])} {key} entries")
    return profile



def read_adapter():
    source = (Path(__file__).resolve().parents[1] / ADAPTER_FILE).read_text(encoding="utf-8")
    marker = "const snapshot = "
    if source.count(marker) != 1:
        raise RuntimeError("Missing or duplicated adapter snapshot")
    start = source.index(marker) + len(marker)
    profile, length = json.JSONDecoder().raw_decode(source[start:])
    end = start + length
    if source[end] != ";" or profile.get("name") != "Tanny del Rosario":
        raise RuntimeError("Invalid adapter snapshot")
    if not all(isinstance(profile.get(key), list) for key in ("summary", "experience", "projects", "skillGroups", "education", "certifications", "awards")):
        raise RuntimeError("Incomplete adapter snapshot")
    if "tanny-del-rosario-resume-v3.web.app/profile.json" not in source:
        raise RuntimeError("Adapter does not use the canonical public V3 profile")
    return source, start, end, profile


def build_adapter(profile):
    source, start, end, snapshot = read_adapter()
    if profile_date(profile) < profile_date(snapshot):
        raise RuntimeError("Canonical V3 profile is older than the source fallback")
    return (source[:start] + json.dumps(profile, ensure_ascii=True, separators=(",", ":")) + source[end:]).encode("utf-8")


def update_index(data, site, profile, script):
    text = data.decode("utf-8")
    asset = LIVE_ASSET
    if site.endswith("-v2") and not re.search(r"<app-root\b", text, re.I):
        raise RuntimeError("V2 app shell not found")
    if site == "tanny-del-rosario-resume" and not re.search(r'class=["\'][^"\']*article-history', text, re.I):
        raise RuntimeError("V1 career history not found")
    tag = f'<script id="resume-sync-script" defer src="{asset}?v={hashlib.sha256(script).hexdigest()[:16]}" integrity="sha384-{sri_value("sha384", script)}"></script>'
    # Replace an earlier sync tag if present, otherwise add a single local asset.
    # Original Angular scripts, styles, markup, images and metadata are untouched.
    pattern = r'<script\b(?=[^>]*\bid=["\']resume-sync-script["\'])[^>]*>\s*</script\s*>'
    if re.search(pattern, text, re.I):
        text, n = re.subn(pattern, lambda _: tag, text, flags=re.I)
        if n != 1:
            raise RuntimeError("Multiple resume-sync scripts found")
    else:
        if len(re.findall(r"</body\s*>", text, re.I)) != 1:
            raise RuntimeError("Unexpected index structure")
        text = re.sub(r"</body\s*>", lambda m: tag + "\n" + m.group(0), text, count=1, flags=re.I)
    # V1 pre-dates responsive viewports. Install this only if it is absent.
    if VERSION == "v1" and not re.search(r'<meta\b[^>]*\bname=["\']viewport["\']', text, re.I):
        text, n = re.subn(r"</head\s*>", '<meta name="viewport" content="width=device-width, initial-scale=1">\n</head>', text, count=1, flags=re.I)
        if n != 1:
            raise RuntimeError("Missing HTML head")
    title = "Resume of " + profile["name"] + " - " + profile_date(profile)
    text, n = re.subn(r"<title\b[^>]*>[^<]*</title>", lambda _: "<title>" + html.escape(title) + "</title>", text, count=1, flags=re.I)
    if n != 1:
        raise RuntimeError("Page title not found")
    return text.encode("utf-8")


def plan(project, site, profile, script):
    info = api(f"projects/{project}/sites/{site}")
    if info.get("defaultUrl", "").rstrip("/") != f"https://{site}.web.app":
        raise RuntimeError(f"Site verification failed: {site}")
    old = live_version(site)
    version = api(old)
    files = manifest(old)
    if "/index.html" not in files or (version.get("fileCount") is not None and int(version["fileCount"]) != len(files)):
        raise RuntimeError(f"Incomplete live manifest: {site}")
    changes = {}
    old_index = fetch_file(site, "/index.html")
    new_index = update_index(old_index, site, profile, script)
    if new_index != old_index:
        changes["/index.html"] = new_index
    asset = LIVE_ASSET
    if asset not in files or fetch_file(site, asset) != script:
        changes[asset] = script
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed while inspecting {site}; rerun")
    print(f"\n{site}: {len(files)} existing files; prior version {old}")
    for path in changes:
        print("  Update" if path in files else "  Add", path)
    print(f"  {len(files)} original paths preserved; {len(set(changes)-set(files))} new file(s)")
    return site, old, version, files, changes


def manifest_difference(current, expected):
    missing = sorted(set(expected) - set(current))
    extra = sorted(set(current) - set(expected))
    wrong = sorted(p for p in set(expected) & set(current) if current[p] != expected[p])
    return f"expected {len(expected)} active files, got {len(current)}; missing={missing[:8]}, extra={extra[:8]}, mismatched hashes={wrong[:8]}"


# These two paths are Firebase Hosting's reserved, generated SDK configuration.
# Same-site clones can regenerate their content for the current project. Permit
# only hash changes, never missing/extra paths or changes to actual app files.
FIREBASE_GENERATED = frozenset(("/__/firebase/init.js", "/__/firebase/init.json"))


def manifest_matches(current, expected):
    return set(current) == set(expected) and all(
        current[p] == expected[p] or p in FIREBASE_GENERATED for p in expected
    )


def generated_changes(current, expected):
    return sorted(p for p in FIREBASE_GENERATED & set(current) & set(expected)
                  if current[p] != expected[p])


def report_generated(current, expected):
    changed = generated_changes(current, expected)
    if changed:
        print("  Firebase-managed initialization hashes regenerated:", ", ".join(changed))


def wait_for_manifest(name, expected, config, status):
    # Allow time for a long-running clone's file records to propagate.
    for attempt in range(30):
        version = api(name)
        current = manifest(name)
        if version.get("status") == status and manifest_matches(current, expected):
            count = version.get("fileCount")
            if status != "FINALIZED" or count is None or int(count) == len(expected):
                if version.get("config", {}) != config:
                    raise RuntimeError("Serving configuration changed; no release made")
                report_generated(current, expected)
                return current
        if attempt < 29:
            time.sleep(3)
    raise RuntimeError(
        f"{status} version/manifest verification failed for {name}; "
        f"actual status={version.get('status')}, fileCount={version.get('fileCount')}; "
        f"{manifest_difference(current, expected)}; config matches={version.get('config', {}) == config}; no release made"
    )


def clone_unchanged(site, old, files, modified, config):
    # Exclude only paths that already exist and will be replaced. New assets
    # do not require a clone exclusion. Clone is always within the same site.
    if not old.startswith(f"sites/{site}/versions/"):
        raise RuntimeError("Refusing cross-site clone")
    existing = set(files) & set(modified)
    patterns = ["^/?" + re.escape(path.lstrip("/")) + "$" for path in sorted(existing)]
    body = {"sourceVersion": old, "finalize": False}
    if patterns:
        body["exclude"] = {"regexes": patterns}
    op = api(f"sites/{site}/versions:clone", "POST", body)
    name = op.get("name", "").lstrip("/")
    if not re.fullmatch(r"projects/[^/]+/operations/[^/]+", name):
        raise RuntimeError(f"Unexpected clone operation name: {name}")
    print(f"Cloning unchanged source files from {old}")
    for attempt in range(120):
        if op.get("done"):
            break
        time.sleep(2)
        op = api(name)
    else:
        raise RuntimeError("Clone did not complete; no release made")
    if op.get("error"):
        raise RuntimeError("Clone failed: " + str(op["error"]))
    new = op.get("response", {}).get("name", "").lstrip("/")
    if not new.startswith(f"sites/{site}/versions/"):
        raise RuntimeError(f"Unexpected cloned version: {new}")
    print(f"Staging version {new}")
    unchanged = {p: h for p, h in files.items() if p not in modified}
    wait_for_manifest(new, unchanged, config, "CREATED")
    print(f"Verified all {len(unchanged)} unchanged source paths (application hashes exact).")
    return new


def reusable_created(name, files, modified, config):
    # Every unchanged live file must be present. The only permitted hash
    # differences are Firebase's reserved initialization endpoints.
    try:
        version = api(name)
        current = manifest(name)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        print(f"Earlier stage {name} is no longer available.")
        return False
    unchanged = {p: h for p, h in files.items() if p not in modified}
    current_unchanged = {p: h for p, h in current.items() if p not in modified}
    allowed_changed = all(h in (files.get(p), modified.get(p)) for p, h in current.items() if p in modified)
    if version.get("status") != "CREATED" or version.get("config", {}) != config or not manifest_matches(current_unchanged, unchanged) or not allowed_changed:
        print(f"Earlier stage {name} cannot be reused: status={version.get('status')}; "
              f"{manifest_difference(current_unchanged, unchanged)}; config matches={version.get('config', {}) == config}")
        return False
    report_generated(current_unchanged, unchanged)
    print(f"Reusing earlier verified CREATED stage {name}: {len(unchanged)} unchanged paths preserved; application hashes exact.")
    return True


def prune_modified(new, files, modified, config):
    # populateFiles documents that an empty hash removes only the named path.
    # This is performed on the unreleased draft, never on the live version.
    current = manifest(new)
    existing = {p: "" for p in modified if p in current}
    if existing:
        result = api(new + ":populateFiles", "POST", {"files": existing})
        if result.get("uploadRequiredHashes"):
            raise RuntimeError("Unexpected upload request while removing replaced draft paths")
        print("Removed only paths to replace in the draft:", ", ".join(sorted(existing)))
    unchanged = {p: h for p, h in files.items() if p not in modified}
    verified = wait_for_manifest(new, unchanged, config, "CREATED")
    print(f"Verified {len(unchanged)} unchanged draft file paths (application hashes exact).")
    return verified



def prepare(item, reusable=None, created=None):
    site, old, version, files, changes = item
    if site != SITE:
        raise RuntimeError("Refusing an unexpected site")
    if not changes:
        return None
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; rerun")
    config = version.get("config", {})
    new_files = dict(files)
    uploads = {}
    modified = {}
    for path, data in changes.items():
        compressed = gzip.compress(data, compresslevel=9, mtime=0)
        sha = hashlib.sha256(compressed).hexdigest()
        new_files[path] = sha
        modified[path] = sha
        uploads[sha] = compressed
    # Reuse an earlier fully staged version only if every hash, configuration,
    # and finalized status still matches this run's planned changes.
    if reusable:
        wait_for_manifest(reusable, new_files, config, "FINALIZED")
        print(f"Reusing verified staged version {reusable}: all {len(files)} file paths preserved.")
        return site, old, reusable, changes
    if created and reusable_created(created, files, modified, config):
        new = created
    else:
        new = clone_unchanged(site, old, files, modified, config)
    # Freeze the observed generated hashes from the verified draft. Recheck
    # them alongside the other hashes at finalization (allowing only Firebase
    # to regenerate its two reserved paths again).
    verified_unchanged = prune_modified(new, files, modified, config)
    new_files = dict(verified_unchanged)
    new_files.update(modified)
    pairs = list(modified.items())
    for start in range(0, len(pairs), 1000):
        result = api(new + ":populateFiles", "POST", {"files": dict(pairs[start:start+1000])})
        for sha in result.get("uploadRequiredHashes", []):
            if sha not in uploads:
                raise RuntimeError("Unexpected file upload request; no release made")
            url = result["uploadUrl"].rstrip("/") + "/" + sha
            expected = "https://upload-firebasehosting.googleapis.com/upload/" + new + "/files/" + sha
            if url != expected:
                raise RuntimeError("Unexpected upload URL")
            request(url, "POST", uploads[sha], authenticated=True, binary=True)
    result = api(new + "?update_mask=status", "PATCH", {"status": "FINALIZED"})
    if result.get("status") not in (None, "FINALIZED"):
        raise RuntimeError("Firebase did not finalize the staged version")
    wait_for_manifest(new, new_files, config, "FINALIZED")
    print(f"Verified staged version {new}: expected {len(new_files)} paths; all {len(files)} original paths preserved.")
    return site, old, new, changes


def publish(prepared):
    site, old, new, changes = prepared
    if site != SITE:
        raise RuntimeError("Refusing an unexpected site")
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; refusing release")
    print(f"Publishing {new} (rollback version: {old})")
    api(f"sites/{site}/releases?" + urllib.parse.urlencode({"versionName": new}),
        "POST", {"message": "Publish legacy résumé layout and shared profile update"})
    if live_version(site) != new:
        raise RuntimeError(f"Could not verify new release for {site}")
    for path, expected in changes.items():
        for attempt in range(6):
            if fetch_file(site, path) == expected:
                break
            time.sleep(4)
        else:
            raise RuntimeError(f"Release exists but live bytes not yet verified: {site}{path}")
    print(f"SUCCESS: https://{site}.web.app/ — résumé update published and verified.")


def main():
    global TOKEN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="Validate local adapter without authentication")
    parser.add_argument("--apply", action="store_true", help="Stage and publish only this site's verified overlay")
    parser.add_argument("--ci", action="store_true", help="Non-interactive GitHub master workflow only")
    args = parser.parse_args()
    source, _, _, fallback = read_adapter()
    if args.check_only:
        print(f"Validated {ADAPTER_FILE}: {len(fallback['experience'])} experience and {len(fallback['projects'])} project records.")
        return
    if args.ci:
        expected_ref = REPOSITORY + "/.github/workflows/firebase-hosting.yml@refs/heads/master"
        if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_REF") != "refs/heads/master" or os.environ.get("GITHUB_WORKFLOW_REF") != expected_ref):
            raise RuntimeError("CI is restricted to the named repository's master workflow")
        TOKEN = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN", "").strip()
    else:
        TOKEN = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
    if not TOKEN:
        raise RuntimeError("Google Cloud authentication required")
    profile = load_profile()
    script = build_adapter(profile)
    item = plan(PROJECT, SITE, profile, script)
    if not args.apply:
        print("Dry run only. Use --apply to publish.")
        return
    if not item[-1]:
        print(f"No changes required; live {SITE} already matches the checked-out adapter.")
        return
    if not args.ci and input(f"Publish only https://{SITE}.web.app/? [y/N] ").lower() != "y":
        print("Cancelled; no release made.")
        return
    prepared = prepare(item)
    if prepared:
        publish(prepared)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        print(f"Firebase/HTTP request failed: {error.code} {error.reason}", file=sys.stderr)
        print(error.read().decode(errors="replace")[:1000], file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        sys.exit(1)
