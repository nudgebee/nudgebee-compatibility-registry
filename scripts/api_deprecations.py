#!/usr/bin/env python3
"""Check or update api_deprecations.json from the Kubernetes source.

    python3 scripts/api_deprecations.py            # list differences, exit 1 if there are any
    python3 scripts/api_deprecations.py --write    # apply them to api_deprecations.json

Needs Python 3.9+, git and access to github.com. It reads the release branch of
every released minor from 1.32 on, and uses two things from each:

- api/discovery: what an API server with every API enabled serves. An API that
  is no longer listed has been removed. A kind that can't be listed is never
  stored (SelfSubjectReview, for example), so it is left out.
- zz_generated.prerelease-lifecycle.go: the lifecycle markers, which hold the
  deprecation version, the planned removal and sometimes the replacement.

APIs removed in 1.32 or earlier are not checked. Their entries stay as they are.
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

KUBERNETES = "https://github.com/kubernetes/kubernetes"
OLDEST = 32  # first minor to read; removals are found from the next one on
LISTED_TWICE_FROM = 22  # deprecated in this minor or later, then removed: listed under both

# Facts the source doesn't have, or has differently. These win over the markers.
# Keep this list short, and say where each fact comes from.
MANUAL = {
    # No marker. https://kubernetes.io/blog/2025/04/24/endpoints-deprecation/
    ("", "v1", "Endpoints"): {
        "deprecated": 33,
        "replacement": ("discovery.k8s.io", "v1", "EndpointSlice"),
        "description": "v1 Endpoints deprecated but still fully supported; Kubernetes does not plan to remove it. "
        "Use discovery.k8s.io/v1 EndpointSlice (available since v1.21).",
    },
    # No marker. CHANGELOG-1.19.md
    ("", "v1", "ComponentStatus"): {
        "deprecated": 19,
        "description": "v1 ComponentStatus deprecated, with no replacement API. Check the health endpoints of etcd, "
        "kube-scheduler and kube-controller-manager directly.",
    },
    # CHANGELOG-1.33.md deprecates these. The marker, and the server's warning, say 1.35.
    **{
        ("resource.k8s.io", "v1beta1", kind): {"deprecated": 33}
        for kind in ("DeviceClass", "ResourceClaim", "ResourceClaimTemplate", "ResourceSlice")
    },
}

MARKER = re.compile(r"func \(in \*(\w+)\) APILifecycle(\w+)\(\)[^{]*\{\s*return (.*?)\n\}", re.S)
REMOVAL_NOTE = re.compile(r" ?(?:Removed in|Removal planned for) v1\.\d+\.")


# --- Reading the Kubernetes source ---


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE, text=True).stdout


def fetch_releases(repo):
    """Yield (minor, checkout folder) for each released minor, oldest first."""
    git(repo, "init", "-q")
    tags = git(repo, "ls-remote", "--tags", "--refs", KUBERNETES, "v1.*.0")
    released = [int(m) for m in re.findall(r"refs/tags/v1\.(\d+)\.0$", tags, re.M)]
    minors = [m for m in sorted(released) if m >= OLDEST]
    git(repo, "sparse-checkout", "set", "--no-cone",
        "/api/discovery/aggregated_v2.json", "/api/discovery/api__v1.json",
        "/staging/**/register.go", "/staging/**/zz_generated.prerelease-lifecycle.go")
    git(repo, "remote", "add", "origin", KUBERNETES)
    git(repo, "fetch", "-q", "--depth=1", "--filter=blob:none", "origin",
        *(f"+refs/heads/release-1.{m}:refs/remotes/origin/release-1.{m}" for m in minors))
    for minor in minors:
        git(repo, "checkout", "-q", "--detach", f"origin/release-1.{minor}")
        yield minor, repo


def read_served(source):
    """The stored kinds a server offers, as {(group, version, kind)}."""
    discovery = source / "api/discovery"
    served = set()
    for group in json.loads((discovery / "aggregated_v2.json").read_text())["items"]:
        for version in group["versions"]:
            for resource in version["resources"]:
                if "list" in resource["verbs"]:
                    served.add((group["metadata"]["name"], version["version"], resource["responseKind"]["kind"]))
    for resource in json.loads((discovery / "api__v1.json").read_text())["resources"]:
        if "list" in resource["verbs"]:
            served.add(("", "v1", resource["kind"]))
    return served


def read_markers(source):
    """Lifecycle markers, as {(group, version, kind): {introduced, deprecated, removed, replacement}}."""
    markers = {}
    for path in source.glob("staging/**/zz_generated.prerelease-lifecycle.go"):
        group = re.search(r'\bGroupName\s*=\s*"([^"]*)"', (path.parent / "register.go").read_text())
        if not group:
            raise SystemExit(f"No GroupName in {path.parent / 'register.go'}")
        for kind, name, value in MARKER.findall(path.read_text()):
            if name == "Replacement":
                fact = tuple(re.findall(r'(?:Group|Version|Kind):\s*"([^"]*)"', value))
                if len(fact) != 3:
                    raise SystemExit(f"{path}: can't read the replacement of {kind}: {value}")
            else:
                major, fact = (int(n) for n in value.split(","))
                if major != 1:
                    raise SystemExit(f"{path}: this script only knows Kubernetes 1.x, found {value}")
            markers.setdefault((group[1], path.parent.name, kind), {})[name.lower()] = fact
    return markers


# --- Working out the entries ---


def stability(version):
    """Sort key for API versions, the way Kubernetes orders them: v2 > v1 > v1beta2 > v1alpha3."""
    major, stage, number = re.fullmatch(r"v(\d+)(?:(alpha|beta)(\d+))?", version).groups()
    return ("alpha", "beta", None).index(stage), int(major), int(number or 0)


def find_replacement(api, served, marker, at):
    """The most stable newer version served in minor `at`, or the marker's, whichever is more stable."""
    group, version, kind = api
    marked = marker.get("replacement")
    if marked not in set().union(*served.values()):  # markers have named kinds that don't exist
        marked = None
    if marked and (marked[0], marked[2]) != (group, kind):
        return marked
    options = {v for g, v, k in served[at] if (g, k) == (group, kind)} | ({marked[1]} if marked else set())
    best = max((v for v in options if stability(v) > stability(version)), key=stability, default=None)
    return (group, best, kind) if best else None


def describe(api, action, replacement, since):
    group, version, kind = api
    text = f"{group + '/' if group else ''}{version} {kind} {action}."
    if not replacement:
        return text + " No newer version is available yet."
    target = replacement[1]
    if (replacement[0], replacement[2]) != (group, kind):
        target = f"{replacement[0]}/{replacement[1]} {replacement[2]}"
    return f"{text} Migrate to {target}" + (f" (available since v1.{since})." if since else ".")


def build_entries(served, markers):
    """Return {(list name, minor, api): entry} from {minor: read_served()} and {minor: read_markers()}."""
    oldest, latest = min(served), max(served)
    entries = {}
    for api in sorted(set().union(*served.values())):
        name = "/".join(api).lstrip("/")
        last_served = max(m for m in served if api in served[m])
        # Generated dates can move between releases, so take the newest release that still has the kind.
        marker = next((markers[m][api] for m in sorted(markers, reverse=True) if api in markers[m]), {})
        manual = MANUAL.get(api, {})
        facts = {**marker, **manual}

        if facts.get("removed", latest + 1) <= last_served:
            raise SystemExit(f"{name}: marked as removed in 1.{facts['removed']}, but 1.{last_served} serves it")
        removed = last_served + 1 if last_served < latest else None
        deprecated = facts.get("deprecated")
        if deprecated and deprecated >= (removed or latest + 1):
            deprecated = None  # planned for later, or removed before it was ever deprecated
        if not removed and not deprecated:
            continue

        # Prefer a version that exists when the change happens. If there was none, one may have arrived since.
        changed_in = max(removed or deprecated, oldest)
        replacement = find_replacement(api, served, facts, changed_in) or find_replacement(api, served, facts, latest)
        since = None
        if replacement:
            since = min(m for m in served if replacement in served[m])
            if since == oldest:  # it may be older than the releases read here
                since = next((markers[m][replacement].get("introduced")
                              for m in markers if replacement in markers[m]), None)

        def add(list_name, minor, action, note=""):
            entry = {"kind": api[2], "group": api[0], "version": api[1]}
            if list_name == "deleted":
                entry["deleted_version"] = f"1.{removed}"
            if deprecated:
                entry["deprecated_version"] = f"1.{deprecated}"
            if replacement:
                entry["replacement_group"], entry["replacement_version"] = replacement[:2]
                if replacement[2] != api[2]:
                    entry["replacement_kind"] = replacement[2]
            text = describe(api, action, replacement, since) + note
            entry["description"] = text if removed else manual.get("description", text)
            entries[list_name, minor, api] = entry

        if removed:
            add("deleted", removed, "removed")
        if deprecated and (not removed or deprecated >= LISTED_TWICE_FROM):
            note = ""
            if removed:
                note = f" Removed in v1.{removed}."
            elif "removed" in facts:
                note = f" Removal planned for v1.{facts['removed']}."
            add("deprecated", deprecated, "deprecated", note)
    return entries


# --- Comparing with the file ---


def keep_description(old, new):
    """Keep a hand-written description, but correct what it says about the removal.

    A new replacement needs new text, because the old text names the old one.
    """
    if any(old.get(f) != new.get(f) for f in ("replacement_group", "replacement_version", "replacement_kind")):
        return new["description"]
    if "deleted_version" in new:  # already removed, so there is no planned removal to correct
        return old["description"]
    note = REMOVAL_NOTE.search(new["description"])
    old_note = REMOVAL_NOTE.search(old["description"])
    if (note and note[0].strip()) == (old_note and old_note[0].strip()):
        return old["description"]
    return REMOVAL_NOTE.sub("", old["description"]) + (note[0] if note else "")


def update(registry, entries, latest):
    """Apply the entries to the registry in place. Return the differences as text."""
    changes = []
    for minor in range(OLDEST, latest + 1):
        if f"1.{minor}" not in registry:
            registry[f"1.{minor}"] = {"deleted": [], "deprecated": []}
            changes.append(f"add version 1.{minor}")

    old_removals = {
        (e["group"], e["version"], e["kind"])
        for lists in registry.values() for e in lists["deleted"]
        if int(e["deleted_version"].split(".")[1]) <= OLDEST
    }
    left = dict(entries)
    for release, lists in registry.items():
        for list_name in ("deleted", "deprecated"):
            kept = []
            for old in lists[list_name]:
                api = (old["group"], old["version"], old["kind"])
                where = f"1.{release.split('.')[1]} {list_name} {'/'.join(api).lstrip('/')}"
                new = left.pop((list_name, int(release.split(".")[1]), api), None)
                if new:
                    new = {**new, "description": keep_description(old, new)}
                    changes += [f"change {where}: {field} {old.get(field)!r} -> {new.get(field)!r}"
                                for field in {**old, **new} if old.get(field) != new.get(field)]
                    kept.append(new)
                elif api in old_removals:
                    kept.append(old)
                else:
                    changes.append(f"remove {where}: {old.get('description')}")
            lists[list_name] = kept
    for (list_name, minor, api), new in sorted(left.items()):
        registry.setdefault(f"1.{minor}", {"deleted": [], "deprecated": []})[list_name].append(new)
        changes.append(f"add 1.{minor} {list_name} {'/'.join(api).lstrip('/')}: {new['description']}")
    ordered = sorted(registry.items(), key=lambda item: int(item[0].split(".")[1]))
    registry.clear()
    registry.update(ordered)
    return changes


def main():
    parser = argparse.ArgumentParser(description="Check or update api_deprecations.json from the Kubernetes source.")
    parser.add_argument("--write", action="store_true", help="update the file instead of only listing differences")
    parser.add_argument("--file", type=Path, default=Path(__file__).parent.parent / "api_deprecations.json")
    args = parser.parse_args()
    registry = json.loads(args.file.read_text())

    served, markers = {}, {}
    with tempfile.TemporaryDirectory() as folder:
        for minor, source in fetch_releases(Path(folder)):
            served[minor], markers[minor] = read_served(source), read_markers(source)
    latest = max(served)

    changes = update(registry, build_entries(served, markers), latest)
    print(f"Read Kubernetes 1.{OLDEST} to 1.{latest}. {len(changes) or 'No'} difference{'s' * (len(changes) != 1)}.")
    for change in changes:
        print(f"- {change}")
    if args.write and changes:
        args.file.write_text(json.dumps(registry, indent=2))
        print(f"Updated {args.file}")
    return 1 if changes and not args.write else 0


if __name__ == "__main__":
    sys.exit(main())
