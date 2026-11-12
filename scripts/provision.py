#!/usr/bin/env python3
"""
Shared utility library for fetch.py and deploy.py.

Not intended to be run directly — import from fetch.py or deploy.py.
"""

import base64
import hashlib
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


CCI_DEFAULT_URL = "https://github.com/conan-io/conan-center-index"
PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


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

def conan_option_args(name, options):
    """Build -o name/*:opt=value args for `conan create`/`conan graph info`."""
    args = []
    for opt_name, opt_val in (options or {}).items():
        conan_val = "True" if opt_val is True else "False" if opt_val is False else str(opt_val)
        args += ["-o", f"{name}/*:{opt_name}={conan_val}"]
    return args


def find_profile(name):
    """A profile path as given, else a file of that name under profiles/; None if neither exists."""
    for candidate in (Path(name), PROFILES_DIR / name):
        if candidate.is_file():
            return candidate.resolve()
    return None


def conan_profile_args(profile, cppstd=None):
    """Use one profile for both build and host context; cppstd overrides the
    profile's compiler.cppstd (None keeps the profile's own value)."""
    args = [f"--profile:build={profile}", f"--profile:host={profile}"]
    if cppstd:
        args += ["-s", f"compiler.cppstd={cppstd}"]
    return args


# ---------------------------------------------------------------------------
# Packages YAML
# ---------------------------------------------------------------------------

def load_packages_file(path):
    """Parse packages.yml: the `packages:` list plus the `frozen:` list.

    Returns a list of (name, version, folder, options) without duplicates, so a
    version listed in both is resolved and built once.
    """
    data = yaml.safe_load(Path(path).read_text()) or {}
    frozen = data.get("frozen") or []
    if not isinstance(frozen, list):
        sys.exit(f"ERROR: 'frozen' in {path} must be a list of refs, like 'packages'.")
    specs, seen = [], set()
    for entry in [*(data.get("packages") or []), *frozen]:
        ref = entry.get("ref", "")
        raw_opts = entry.get("options") or {}
        folder = None
        if ":" in ref:
            ref, folder = ref.rsplit(":", 1)
        if "/" not in ref:
            sys.exit(f"ERROR: Invalid ref '{ref}' in {path}. Expected name/version.")
        name, version = ref.split("/", 1)
        options = {str(k): v for k, v in raw_opts.items()}
        key = (name, version, folder, tuple(sorted(options.items())))
        if key not in seen:
            seen.add(key)
            specs.append((name, version, folder, options))
    return specs


def load_build_conf(path):
    """The `conf:` list of packages.yml: Conan conf lines deploy.py passes as
    `-c:a` to every build, e.g. 'krb5/*:tools.build:cflags=["-std=gnu17"]'."""
    conf = (yaml.safe_load(Path(path).read_text()) or {}).get("conf") or []
    if not isinstance(conf, list) or not all(isinstance(c, str) and "=" in c for c in conf):
        sys.exit(f"ERROR: 'conf' in {path} must be a list of Conan conf lines "
                 f"(name=value, optionally pattern:name=value), quoted as strings.")
    return conf
