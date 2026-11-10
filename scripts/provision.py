#!/usr/bin/env python3
"""
Shared utility library for fetch.py and deploy.py.

Not intended to be run directly — import from fetch.py or deploy.py.
"""

import base64
import hashlib
import json
import platform
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("ERROR: PyYAML is required.  Run: pip install pyyaml")


GITHUB_RAW = "https://raw.githubusercontent.com/conan-io/conan-center-index/master"
GITHUB_API = "https://api.github.com/repos/conan-io/conan-center-index/contents"
CCI_DEFAULT_URL = "https://github.com/conan-io/conan-center-index"


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------

def _gh_headers(token=""):
    h = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "conan2-provision-script",
    }
    if token:
        h["Authorization"] = f"token {token}"
    return h


def gh_fetch_text(path, token=""):
    url = f"{GITHUB_RAW}/{path}"
    req = urllib.request.Request(url, headers=_gh_headers(token))
    try:
        with urllib.request.urlopen(req) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR: Could not fetch {url} — HTTP {e.code}")


def gh_list_dir(path, token=""):
    url = f"{GITHUB_API}/{path}?ref=master"
    req = urllib.request.Request(url, headers=_gh_headers(token))
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR: Could not list {url} — HTTP {e.code}")


def gh_fetch_recipe_dir(github_path, local_dir, token="", skip=None):
    """Recursively download a GitHub directory into local_dir."""
    skip = skip or set()
    local_dir.mkdir(parents=True, exist_ok=True)
    for item in gh_list_dir(github_path, token):
        if item["name"] in skip:
            continue
        dest = local_dir / item["name"]
        if item["type"] == "file":
            if not dest.exists():
                print(f"      {item['name']}")
                dest.write_text(gh_fetch_text(f"{github_path}/{item['name']}", token))
        elif item["type"] == "dir":
            gh_fetch_recipe_dir(f"{github_path}/{item['name']}", dest, token, skip)


# ---------------------------------------------------------------------------
# Conan OS names (for OS-keyed conandata sources, e.g. cmake's `binary` recipe)
# ---------------------------------------------------------------------------

_HOST_CONAN_OS = {"Linux": "Linux", "Windows": "Windows", "Darwin": "Macos"}.get(
    platform.system(), "Linux"
)
_ALL_CONAN_OS = {
    "Linux", "Windows", "Macos", "Android", "iOS", "tvOS",
    "watchOS", "FreeBSD", "SunOS", "AIX", "Neutrino", "Arduino",
    "Emscripten", "VxWorks",
}


# ---------------------------------------------------------------------------
# Source URL helpers
# ---------------------------------------------------------------------------

def source_filename(url):
    """Derive a descriptive local filename for an upstream source URL."""
    m = re.search(r"github\.com/[^/]+/([^/]+)/archive/(.+)", url)
    if m:
        repo = m.group(1)
        basename = m.group(2).split("/")[-1]
        return f"{repo}-{basename}"
    return url.rstrip("/").split("/")[-1]


def walk_sources(node):
    """Yield (url, sha256) from file-based conandata source entries (skip git sources).

    Some recipes (e.g. cmake's `binary` variant) key their sources by Conan OS
    name to ship a separate binary per platform. When a dict's keys are
    exactly the set of Conan OS names, only the host OS's branch is walked —
    mirrors the settings.os filtering already applied to conditional
    requires() in _cond_skip.
    """
    if isinstance(node, dict):
        if "commit" in node:
            return
        if "url" in node:
            url = node["url"]
            sha256 = node.get("sha256", "")
            if isinstance(url, list):
                for u in url:
                    yield u, sha256
            else:
                yield url, sha256
        elif node and set(node) <= _ALL_CONAN_OS:
            yield from walk_sources(node.get(_HOST_CONAN_OS, {}))
        else:
            for v in node.values():
                yield from walk_sources(v)
    elif isinstance(node, list):
        for item in node:
            yield from walk_sources(item)


def _iter_git_sources(node):
    """Yield (url, commit) pairs from git-based conandata source entries."""
    if isinstance(node, dict):
        if "commit" in node:
            yield node.get("url", ""), node["commit"]
        else:
            for v in node.values():
                yield from _iter_git_sources(v)


def _sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _file_checksums(path, algorithms=("sha256", "sha1", "md5")):
    """Compute multiple checksums of a file in a single read pass."""
    hashers = {name: hashlib.new(name) for name in algorithms}
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            for h in hashers.values():
                h.update(chunk)
    return {name: h.hexdigest() for name, h in hashers.items()}


# ---------------------------------------------------------------------------
# Artifactory helpers
# ---------------------------------------------------------------------------

def _basic_auth(user, password):
    return base64.b64encode(f"{user}:{password}".encode()).decode()


def art_exists(url, user, password):
    req = urllib.request.Request(url, method="HEAD")
    req.add_header("Authorization", f"Basic {_basic_auth(user, password)}")
    try:
        urllib.request.urlopen(req)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def art_upload(local_path, target_url, user, password, sha256=None, sha1=None, md5=None):
    """Upload local_path to target_url.

    Any of sha256/sha1/md5 given are sent as X-Checksum-* deploy headers.
    Artifactory verifies the uploaded content against them server-side and
    rejects the upload (409) on a mismatch.
    """
    checksum_headers = []
    for name, value in (("Sha256", sha256), ("Sha1", sha1), ("Md5", md5)):
        if value:
            checksum_headers += ["-H", f"X-Checksum-{name}: {value}"]
    subprocess.run(
        ["curl", "--silent", "--show-error", "--fail",
         "-u", f"{user}:{password}", *checksum_headers, "-T", str(local_path), target_url],
        check=True,
    )


# ---------------------------------------------------------------------------
# Conan CLI helpers
# ---------------------------------------------------------------------------

def conan_json(cmd):
    """Run a conan subcommand and parse its --format=json output, or None on any failure.

    A non-zero exit or unparseable output means the check itself is broken
    (bad conan install, malformed args, remote unreachable at the transport
    level) rather than a normal "not found", so it's worth a warning — unlike
    a valid JSON response reporting "not found", which conan itself uses as
    its routine way of saying a recipe/package doesn't exist yet.
    """
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  WARNING: `{' '.join(cmd)}` failed (exit {result.returncode}): "
              f"{result.stderr.strip()[:200]}")
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        print(f"  WARNING: `{' '.join(cmd)}` produced unparseable output — treating as unknown.")
        return None


def conan_option_args(name, options):
    """Build -o name/*:opt=value args for `conan create`/`conan graph info`."""
    args = []
    for opt_name, opt_val in (options or {}).items():
        conan_val = "True" if opt_val is True else "False" if opt_val is False else str(opt_val)
        args += ["-o", f"{name}/*:{opt_name}={conan_val}"]
    return args


def conan_cppstd_args(cppstd):
    """`-s compiler.cppstd=...` override, or nothing to keep the profile's own value."""
    return ["-s", f"compiler.cppstd={cppstd}"] if cppstd else []


def conan_package_id(recipe_dir, name, version, profile_path, cppstd, options):
    """Return the package_id conan would build for this recipe+profile+options.

    cppstd overrides the profile's compiler.cppstd; None keeps the profile's.

    None if it can't be determined (e.g. a dependency isn't resolvable yet) —
    callers should fall through to building in that case.
    """
    cmd = [
        "conan", "graph", "info", str(recipe_dir),
        "--version", version,
        f"--profile:build={profile_path}", f"--profile:host={profile_path}",
        *conan_cppstd_args(cppstd),
        *conan_option_args(name, options),
        "--format=json",
    ]
    data = conan_json(cmd)
    if data is None:
        return None
    graph = data.get("graph", {})
    root_id = next(iter(graph.get("root", {})), None)
    return graph.get("nodes", {}).get(root_id, {}).get("package_id")


def conan_package_exists(name, version, package_id, remote_name):
    """Return True if this exact package_id is already uploaded to the given remote."""
    cmd = ["conan", "list", f"{name}/{version}:{package_id}",
           "-r", remote_name, "--format=json"]
    data = conan_json(cmd)
    if data is None:
        return False
    info = next(iter(data.values()), {})
    if not isinstance(info, dict) or "error" in info:
        return False  # not found, or the query itself failed — either way, don't skip the build
    for ref_data in info.values():
        for rrev_data in ref_data.get("revisions", {}).values():
            if package_id in rrev_data.get("packages", {}):
                return True
    return False


# ---------------------------------------------------------------------------
# Packages YAML
# ---------------------------------------------------------------------------

def load_packages_file(path):
    """Parse packages.yml and return list of (name, version, folder, options)."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    specs = []
    for entry in data.get("packages", []):
        ref = entry.get("ref", "")
        raw_opts = entry.get("options") or {}
        folder = None
        if ":" in ref:
            ref, folder = ref.rsplit(":", 1)
        if "/" not in ref:
            sys.exit(f"ERROR: Invalid ref '{ref}' in {path}. Expected name/version.")
        name, version = ref.split("/", 1)
        options = {str(k): v for k, v in raw_opts.items()}
        specs.append((name, version, folder, options))
    return specs
