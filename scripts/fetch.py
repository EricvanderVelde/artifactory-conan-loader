#!/usr/bin/env python3
"""
Phase 1 — Analyse packages.yml and generate a download script.

Run this on the disconnected machine, which only needs a local
conan-center-index clone and Conan 2.  Conan itself resolves the full
dependency graph for every build profile (the clone serves as a
local-recipes-index remote in a throwaway CONAN_HOME).  The script then
copies all required recipe files into the bundle, and writes a data file
(bundle/download_sources.json) listing every file that needs to be
downloaded, alongside the generic downloader script that reads it.

Workflow
--------
1. On the disconnected machine — run this script:

     python3 scripts/fetch.py \\
         --packages-file packages.yml \\
         --cci-path /path/to/local/conan-center-index \\
         --output-dir bundle/

   Output:
     bundle/recipes/             — recipe files (conanfile.py, conandata.yml, patches)
     bundle/manifest.yml         — resolved build order with versions and options
     bundle/locks/               — one Conan lockfile per packages.yml entry
     bundle/download_sources.json — generated data: every URL/checksum to fetch
     bundle/download_sources.py  — generic downloader script (copied verbatim)

2. Take bundle/download_sources.json and bundle/download_sources.py to a
   connected machine (same directory) and run:

     python3 bundle/download_sources.py

   Downloads are saved to bundle/sources/ next to the JSON file.

3. Copy bundle/ back to the disconnected machine.

4. On the disconnected machine — run deploy.py:

     python3 scripts/deploy.py --bundle-dir bundle/

Environment variables:
    CCI_URL    Git repository of conan-center-index (see --cci-url)
    CCI_REF    Branch, tag or commit of CCI_URL (see --cci-ref)
    CCI_PATH   Folder of the conan-center-index clone (see --cci-path)
"""

import argparse
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("ERROR: PyYAML is required.  Run: pip install pyyaml")

sys.path.insert(0, str(Path(__file__).parent))
from provision import (
    CCI_DEFAULT_URL, PROFILES_DIR,
    walk_sources, _iter_git_sources, source_filename,
    conan_option_args, conan_profile_args, find_profile,
    load_packages_file, load_build_conf,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_SOURCES_DIR = REPO_ROOT / "vendor" / "sources"


def _version_items(version):
    items = []
    for part in str(version).split("+", 1)[0].split("."):
        try:
            items.append(int(part))
        except ValueError:
            items.append(part)
    while items and items[-1] == 0:
        items.pop()
    return items


def version_cmp(a, b):
    """Compare two versions the way Conan orders them: item by item, numerically
    where both items are numbers, as text otherwise; trailing zeros ignored.
    (Conan's pre-release/build qualifiers aren't modelled — CCI doesn't use them.)
    """
    ia, ib = _version_items(a), _version_items(b)
    for x, y in zip(ia, ib):
        if x == y:
            continue
        try:
            return -1 if x < y else 1
        except TypeError:
            return -1 if str(x) < str(y) else 1
    return (len(ia) > len(ib)) - (len(ia) < len(ib))


def _opts_key(options):
    """Hashable, order-independent form of an options dict."""
    return tuple(sorted((options or {}).items()))


def resolve_profile(name):
    """find_profile(), or exit: resolving needs the profile file itself."""
    return find_profile(name) or sys.exit(
        f"ERROR: Profile not found: {name} (looked for it as a path and under {PROFILES_DIR})")


class ConanResolver:
    """Resolve dependency graphs with Conan itself, from the local CCI clone.

    The clone is registered as a local-recipes-index remote in a throwaway
    CONAN_HOME, so resolving needs no network access and never touches the
    user's own Conan cache, remotes, profiles or settings. Conan evaluates
    each recipe's requirements() for real — version-specific branches,
    options, settings, <host_version>, f-strings — and picks one version per
    package for the whole graph, the same graph `conan create` will build.
    """

    REMOTE = "cci"

    def __init__(self, cci_path):
        self._home = tempfile.TemporaryDirectory(prefix="fetch-conan-home-")
        self.home = Path(self._home.name)
        self.env = {**os.environ, "CONAN_HOME": self._home.name}
        self.lockfile = None
        self._conan("remote", "remove", "conancenter", check=False)
        self._conan("remote", "add", self.REMOTE, str(Path(cci_path).resolve()),
                    "--type=local-recipes-index")

    def _conan(self, *args, check=True):
        try:
            result = subprocess.run(["conan", *args], env=self.env,
                                    capture_output=True, text=True)
        except FileNotFoundError:
            sys.exit("ERROR: fetch.py needs Conan 2 (tested with 2.34) on PATH to resolve dependencies.\n"
                     "  Install it with:  pip install conan")
        if check and result.returncode != 0:
            sys.exit(f"ERROR: `conan {' '.join(args)}` failed (exit {result.returncode}):\n"
                     f"{result.stderr.strip()}")
        return result

    def pin(self, pins):
        """Pin versions through a partial lockfile.

        A requirement whose version range includes the pinned version resolves
        to it; one whose range excludes it resolves as if unpinned.
        """
        if not pins:
            return
        self.lockfile = Path(self._home.name) / "pins.lock"
        args = []
        for name, version in sorted(pins.items()):
            args += [f"--requires={name}/{version}", f"--build-requires={name}/{version}"]
        self._conan("lock", "add", *args, f"--lockfile-out={self.lockfile}")

    def graph(self, name, version, options, profile, lockfile_out=None):
        """Return the nodes of the resolved graph for name/version, keyed by node id.

        With lockfile_out, also write the graph's lockfile there (only the
        versions this graph uses: pins it doesn't need are left out).
        """
        cmd = [
            "graph", "info", f"--requires={name}/{version}", "-r", self.REMOTE,
            *conan_profile_args(profile),
            *conan_option_args(name, options),
            "--format=json",
        ]
        if self.lockfile:
            cmd += [f"--lockfile={self.lockfile}", "--lockfile-partial"]
        if lockfile_out:
            cmd += [f"--lockfile-out={lockfile_out}", "--lockfile-clean"]
        return json.loads(self._conan(*cmd).stdout)["graph"]["nodes"]

    def merge_locks(self, paths, out):
        """Merge lockfiles into out, without recipe revisions.

        deploy.py patches conandata.yml (and sometimes conanfile.py) before
        exporting, which gives every recipe a new revision; a lockfile naming
        the CCI revisions would reject them. Without revisions the lockfile
        still fixes every version, and accepts whichever revision is exported.
        """
        for path in paths:
            data = json.loads(path.read_text())
            for section in ("requires", "build_requires", "python_requires"):
                if section in data:
                    data[section] = list(dict.fromkeys(r.split("#", 1)[0] for r in data[section]))
            path.write_text(json.dumps(data, indent=2))
        self._conan("lock", "merge", *(f"--lockfile={p}" for p in paths), f"--lockfile-out={out}")


def _vendored_tarball(name, version):
    """Path to a pre-fetched tarball checked into vendor/sources/, or None.

    Some CCI recipes (e.g. gnu-config) only source from git, which requires
    reaching the upstream git host from the connected machine in Phase 1.5 —
    not always possible behind restrictive network policies. Checking a
    matching tarball into vendor/sources/ (built once with the same
    git-clone-and-archive approach as download_sources.py) lets fetch.py
    seed bundle/sources/ directly, so that step's cache-hit check skips the
    network entirely for that package.
    """
    path = VENDOR_SOURCES_DIR / f"{name}-{version}.tar.gz"
    return path if path.exists() else None


def _git(path, *args):
    """Run git in path; exit with git's own message if it fails."""
    result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"ERROR: git {' '.join(args)} (in {path}) failed:\n{result.stderr.strip()}")
    return result.stdout.strip()


def sync_cci_clone(path, url, ref=None):
    """Bring the conan-center-index clone at path to ref of url (a branch, tag or
    commit; default: the repository's default branch), as a shallow clone.

    Clones when path doesn't exist yet. An existing clone is only updated when
    it was cloned from the same URL and has no local changes — anything else is
    an error rather than silently overwritten.
    """
    path = Path(path)
    if not path.exists():
        print(f"Cloning conan-center-index from {url} ...")
        path.mkdir(parents=True)
        _git(path, "init", "--quiet")
        _git(path, "remote", "add", "origin", url)
    else:
        if not (path / ".git").exists():
            sys.exit(f"ERROR: {path} exists but isn't a git clone, so it can't be updated "
                     f"from {url}.\n  Remove it, or drop --cci-url to use it as it is.")
        origin = _git(path, "remote", "get-url", "origin")
        if origin.rstrip("/").removesuffix(".git") != url.rstrip("/").removesuffix(".git"):
            sys.exit(f"ERROR: {path} was cloned from {origin}, not {url}.\n"
                     f"  Remove it, or pass --cci-path for a separate clone.")
        if _git(path, "status", "--porcelain"):
            sys.exit(f"ERROR: {path} has local changes; fetch.py won't overwrite them.\n"
                     f"  Commit, stash or discard them, or drop --cci-url to use it as it is.")
        print(f"Updating conan-center-index from {url} ...")
    _git(path, "fetch", "--quiet", "--depth=1", "origin", ref or "HEAD")
    _git(path, "checkout", "--quiet", "--detach", "FETCH_HEAD")


def git_commit(path):
    """{'commit', 'date'} of the checked-out commit in path, or None if it isn't a git clone."""
    result = subprocess.run(["git", "-C", str(path), "log", "-1", "--format=%H %cs"],
                            capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    commit, date = result.stdout.split()
    return {"commit": commit, "date": date}


class Fetcher:
    def __init__(self, args):
        self.a = args
        self.output_dir = Path(args.output_dir)
        self.recipes_dir = self.output_dir / "recipes"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.recipes_dir.mkdir(parents=True, exist_ok=True)

        # CCI clone: --cci-path, else <output-dir>/conan-center-index. With
        # --cci-url, fetch.py keeps it at the latest commit of --cci-ref;
        # without, an existing clone is used as it is.
        self.cci_path = (Path(args.cci_path) if args.cci_path
                         else self.output_dir / "conan-center-index")
        if args.cci_url:
            sync_cci_clone(self.cci_path, args.cci_url, args.cci_ref)
        elif not self.cci_path.exists():
            sync_cci_clone(self.cci_path, CCI_DEFAULT_URL, args.cci_ref)
        elif args.cci_ref:
            print(f"  WARNING: --cci-ref ignored: {self.cci_path} is used as it is "
                  f"(pass --cci-url to have fetch.py update it).")
        self.cci_commit = git_commit(self.cci_path)
        print(f"conan-center-index: {self.cci_path}"
              + (f" at {self.cci_commit['commit'][:12]} ({self.cci_commit['date']})"
                 if self.cci_commit else " (not a git clone)"))

        self.profiles = [resolve_profile(p) for p in args.profile]

        self._config_cache: dict = {}
        self._copied: set = set()  # (name, folder) recipes refreshed from CCI this run
        # Filled by resolve_packages():
        self.top_keys: set = set()      # entries listed in packages.yml (deploy builds their graphs)
        self.lockfiles: dict = {}       # top-level key -> its lockfile, relative to output_dir
        # (name, version) -> {(requirer "name/version", requirement as written)},
        # for report_newer_versions()
        self.required_by: dict = {}
        self.pins: dict = {}
        for pin in (args.pin or []):
            if "=" in pin:
                n, v = pin.split("=", 1)
                self.pins[n.strip()] = v.strip()

    # -- CCI helpers ---------------------------------------------------------

    def _cci_read_optional(self, rel_path):
        p = self.cci_path / rel_path
        return p.read_text() if p.exists() else None

    def _fetch_config(self, name):
        if name not in self._config_cache:
            text = self._cci_read_optional(f"recipes/{name}/config.yml")
            self._config_cache[name] = yaml.safe_load(text) or {} if text else {}
        return self._config_cache[name]

    def _auto_folder(self, name, version):
        versions = self._fetch_config(name).get("versions", {})
        if version not in versions:
            sys.exit(
                f"ERROR: {name}/{version} not found in CCI config.yml.\n"
                f"  Available: {sorted(versions.keys())}"
            )
        return versions[version]["folder"]

    # -- recipe copying ------------------------------------------------------

    def copy_recipe(self, name, version, folder):
        if folder is None:
            folder = self._auto_folder(name, version)
        dest = self.recipes_dir / name / folder
        # Refresh once per run rather than only when missing: a copy left over
        # from an earlier run against an older CCI checkout would otherwise be
        # kept, and versions it doesn't know (e.g. gtest/1.18.0 added to CCI
        # after gtest/1.17.0 was first fetched) would silently get no sources.
        if (name, folder) not in self._copied:
            src = self.cci_path / "recipes" / name / folder
            if not src.exists():
                sys.exit(f"ERROR: Recipe not found in CCI clone: {src}")
            if dest.exists():
                shutil.rmtree(dest)
            self._copied.add((name, folder))
            shutil.copytree(
                src, dest,
                ignore=shutil.ignore_patterns("test_package", "test_v1_package"),
            )
        return dest, folder

    # -- dependency resolution -----------------------------------------------

    def resolve_packages(self, specs):
        """Resolve every spec under every profile with Conan; return the merged build order.

        Each packages.yml entry is resolved as its own graph: two versions of
        one package, or one version with two option sets, can't share a graph.
        The graphs are merged into one list in dependency order, keyed on
        (name, version, options). Only a top-level entry carries options (the
        ones from packages.yml); every dependency is keyed with none.

        Each entry's graphs (one per profile) are also written to a lockfile
        of its own under locks/, which deploy.py builds that entry with, so
        it builds exactly these versions. One lockfile per entry rather than
        one for the bundle: where a bundle holds two versions of a package,
        a shared lockfile would resolve every range that allows both to the
        newer one, whatever the entry's own graph used.
        """
        resolver = ConanResolver(self.cci_path)
        resolver.pin(self.pins)
        locks_dir = self.output_dir / "locks"
        if locks_dir.exists():
            shutil.rmtree(locks_dir)
        locks_dir.mkdir()

        edges: dict = {}               # key -> [dependency keys], in first-seen order
        folders: dict = {}             # key -> explicit recipe folder (top-level refs only)
        resolved_versions: dict = {}   # name -> {versions}, for the pin check below

        for name, version, folder, options in specs:
            top_key = (name, version, _opts_key(options))
            self.top_keys.add(top_key)
            config_folder = self._auto_folder(name, version)  # clear error if not in CCI
            if folder:
                if folder != config_folder:
                    sys.exit(f"ERROR: {name}/{version}:{folder} — CCI config.yml maps this "
                             f"version to folder '{config_folder}', and Conan resolves with that.")
                folders[top_key] = folder

            graph_locks = []
            for profile in self.profiles:
                graph_locks.append(resolver.home / f"graph-{len(graph_locks)}.lock")
                nodes = resolver.graph(name, version, options, profile, graph_locks[-1])
                top_ids = {i for i in nodes["0"].get("dependencies", {})
                           if nodes[i]["name"] == name and nodes[i]["context"] == "host"}
                keys = {nid: top_key if nid in top_ids else (n["name"], str(n["version"]), ())
                        for nid, n in nodes.items() if nid != "0"}

                graph_keys = set()
                for nid, node in nodes.items():
                    if nid == "0":
                        continue
                    key = keys[nid]
                    graph_keys.add(key)
                    resolved_versions.setdefault(node["name"], set()).add(str(node["version"]))
                    deps = edges.setdefault(key, [])
                    for dep_id, dep in node.get("dependencies", {}).items():
                        dep_key = keys[dep_id]
                        if dep_key != key and dep_key not in deps:
                            deps.append(dep_key)
                        if dep.get("direct") and dep.get("require"):
                            self.required_by.setdefault(dep_key[:2], set()).add(
                                (f"{node['name']}/{node['version']}", dep["require"]))
                    if node.get("binary") == "Invalid":
                        print(f"  WARNING: {node['ref'].split('#')[0]} is an invalid "
                              f"configuration for profile {profile.name}.")

                opt_hint = f"  {options}" if options else ""
                print(f"  {name}/{version}{opt_hint}  [{profile.name}]  →  "
                      f"{len(graph_keys)} packages")

            lock_name, n = f"{name}-{version}.lock", 1
            while (locks_dir / lock_name).exists():  # same version, other options
                n += 1
                lock_name = f"{name}-{version}-{n}.lock"
            resolver.merge_locks(graph_locks, locks_dir / lock_name)
            self.lockfiles[top_key] = f"locks/{lock_name}"

        for pname, pver in sorted(self.pins.items()):
            other = sorted(v for v in resolved_versions.get(pname, ()) if v != pver)
            if other:
                print(f"  WARNING: Pin {pname}={pver} not applied where a version range "
                      f"excludes it — also resolved: {', '.join(other)}")

        # Merge all graphs into one dependency-first order.
        order, done = [], set()

        def visit(key):
            if key in done:
                return
            done.add(key)
            for dep in edges.get(key, ()):
                visit(dep)
            order.append(key)

        for key in list(edges):
            visit(key)

        pkg_list = []
        for key in order:
            name, version, opts = key
            _recipe_dir, actual_folder = self.copy_recipe(name, version, folders.get(key))
            pkg_list.append((name, version, actual_folder, dict(opts)))
        return pkg_list

    def report_newer_versions(self, pkg_list):
        """List every package the CCI clone has a newer version of, and why it isn't used.

        Renovate only sees packages.yml; this covers the dependencies too. A
        dependency stays behind when a recipe that requires it asks for an
        exact version or a range that excludes newer ones (shown as the
        requirement Conan reports; once a version is settled for the graph,
        Conan may show that version rather than the original range), or when
        it is pinned. Only a newer recipe in a later CCI snapshot moves those.
        """
        top_names = {(n, v) for n, v, _opts in self.top_keys}
        lines = []
        for name, version in dict.fromkeys((n, v) for n, v, _f, _o in pkg_list):
            versions = [v for v in self._fetch_config(name).get("versions", {})
                        if "-" not in str(v)]  # Conan skips pre-releases by default
            newest = max((str(v) for v in versions), key=functools.cmp_to_key(version_cmp),
                         default=version)
            if version_cmp(newest, version) <= 0:
                continue
            if (name, version) in top_names:
                why = "listed in packages.yml (Renovate reports it)"
            elif self.pins.get(name) == version:
                why = "pinned (packages.yml or --pin)"
            else:
                # Per requiring recipe, a range says more than an exact version
                # (e.g. grpc requires protobuf/[>=5.27.0 <7] as a library and
                # protobuf/6.33.5 as its build tool, via <host_version>).
                by_requirer: dict = {}
                for requirer, req in self.required_by.get((name, version), ()):
                    by_requirer.setdefault(requirer, set()).add(req)
                reqs = []
                for requirer, req_set in sorted(by_requirer.items()):
                    ranges = {r for r in req_set if "[" in r}
                    reqs += [f"{requirer} → {r}" for r in sorted(ranges or req_set)]
                why = ("required as: " + ", ".join(reqs)
                       if reqs else "required by a recipe in the graph")
            lines.append(f"  {name:20} {version:14} → {newest:14} {why}")

        print("\n=== Newer versions in conan-center-index ===")
        if lines:
            print("\n".join(lines))
        else:
            print("  None — every package is on the newest version in the CCI clone.")

    # -- download data generation ---------------------------------------------

    def generate_download_data(self, pkg_list):
        """Write bundle/download_sources.json and copy the downloader script next to it."""
        seen_urls: set = set()
        packages: list[dict] = []

        for name, version, folder, _options in pkg_list:
            conandata_path = self.recipes_dir / name / folder / "conandata.yml"
            if not conandata_path.exists():
                continue
            conandata = yaml.safe_load(conandata_path.read_text())
            sources = conandata.get("sources", {})
            if version not in sources:
                sys.exit(
                    f"ERROR: {name}/{version} has no sources entry in {conandata_path}.\n"
                    f"  Available: {sorted(sources.keys())}"
                )

            entries: list[dict] = []

            git_refs = list(_iter_git_sources(sources[version]))
            if git_refs:
                vendored = _vendored_tarball(name, version)
                if vendored:
                    sources_dir = self.output_dir / "sources"
                    sources_dir.mkdir(parents=True, exist_ok=True)
                    dest = sources_dir / vendored.name
                    if not dest.exists():
                        shutil.copyfile(vendored, dest)
                    print(f"  {name}/{version}: using vendored source ({vendored}).")
                for git_url, git_commit in git_refs:
                    entries.append({"type": "git", "url": git_url, "commit": git_commit})
            else:
                for url, sha256 in walk_sources(sources[version]):
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    entry = {"type": "download", "url": url, "file": source_filename(url)}
                    if sha256:
                        entry["sha256"] = sha256
                    entries.append(entry)

            if entries:
                packages.append({"name": name, "version": version, "sources": entries})

        data_path = self.output_dir / "download_sources.json"
        data_path.write_text(json.dumps({"packages": packages}, indent=2) + "\n")

        script_src = Path(__file__).resolve().parent / "download_sources.py"
        script_path = self.output_dir / "download_sources.py"
        shutil.copyfile(script_src, script_path)
        script_path.chmod(0o755)

        return data_path, script_path

    # -- pinning ---------------------------------------------------------------

    def _auto_pin_top_level(self, specs):
        """Pin every top-level ref's version so transitive deps reuse it instead
        of picking the newest CCI version that satisfies their range.

        --pin on the CLI always wins (self.pins is pre-populated from it before
        this runs). A name listed at the top level with two different versions
        is ambiguous, so it's left alone rather than guessing.
        """
        versions_by_name: dict = {}
        for name, version, _folder, _options in specs:
            versions_by_name.setdefault(name, set()).add(version)

        for name, versions in versions_by_name.items():
            if name in self.pins:
                continue
            if len(versions) > 1:
                print(f"  NOTE: {name} listed at top level with multiple versions "
                      f"{sorted(versions)} — not auto-pinning.")
                continue
            self.pins[name] = next(iter(versions))

    # -- orchestration -------------------------------------------------------

    def run(self, cli_specs):
        if self.a.packages_file:
            specs = load_packages_file(self.a.packages_file)
        else:
            specs = []
            for spec in cli_specs:
                folder = None
                if ":" in spec:
                    spec, folder = spec.rsplit(":", 1)
                if "/" not in spec:
                    sys.exit(f"ERROR: Invalid spec '{spec}'. Expected name/version[:folder].")
                name, version = spec.split("/", 1)
                specs.append((name, version, folder, {}))

        self._auto_pin_top_level(specs)

        print("=== Resolving dependency tree ===")
        pkg_list = self.resolve_packages(specs)

        print(f"\n=== Build order ({len(pkg_list)} packages) ===")
        for name, version, folder, options in pkg_list:
            opt_hint = f"  {options}" if options else ""
            print(f"  {name}/{version}  [{folder}]{opt_hint}")

        manifest = {
            # The conan-center-index commit these recipes and versions come from.
            "cci": {"url": self.a.cci_url or None, **(self.cci_commit or {})},
            # packages.yml's conf: list; deploy.py passes each line as -c:a.
            "conf": load_build_conf(self.a.packages_file) if self.a.packages_file else [],
            # A top-level entry also names its lockfile (relative to the bundle).
            "packages": [
                {"name": n, "version": v, "folder": f, "options": opts,
                 "top_level": (n, v, _opts_key(opts)) in self.top_keys,
                 **({"lockfile": self.lockfiles[(n, v, _opts_key(opts))]}
                    if (n, v, _opts_key(opts)) in self.lockfiles else {})}
                for n, v, f, opts in pkg_list
            ]
        }
        manifest_path = self.output_dir / "manifest.yml"
        manifest_path.write_text(
            yaml.dump(manifest, default_flow_style=False, allow_unicode=True, sort_keys=False)
        )

        print("\n=== Generating download data ===")
        data_path, script_path = self.generate_download_data(pkg_list)

        self.report_newer_versions(pkg_list)

        print(f"\n=== Done ===")
        print(f"  Recipes  : {self.recipes_dir}/")
        print(f"  Manifest : {manifest_path}")
        print(f"  Locks    : {self.output_dir / 'locks'}/")
        print(f"  Data     : {data_path}")
        print(f"  Script   : {script_path}")
        print(f"\nNext steps:")
        print(f"  1. Take {data_path} and {script_path} to a connected machine")
        print(f"     (same directory) and run:")
        print(f"       python3 {script_path.name}")
        print(f"     Sources will be saved to {self.output_dir}/sources/")
        print(f"  2. Copy {self.output_dir}/ back to this machine.")
        print(f"  3. Run deploy.py:")
        print(f"       python3 scripts/deploy.py --bundle-dir {self.output_dir}")


def main():
    # Line-buffer our own output so progress shows up promptly in CI logs.
    sys.stdout.reconfigure(line_buffering=True)
    p = argparse.ArgumentParser(
        description="Phase 1: Resolve packages and generate a source download script",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("packages", nargs="*", metavar="PKG_SPEC",
                   help="name/version or name/version:folder  "
                        "(omit when using --packages-file)")
    p.add_argument("--packages-file", metavar="FILE",
                   help="YAML file listing packages and options")
    p.add_argument("--output-dir", metavar="DIR",
                   default=str(REPO_ROOT / "bundle"),
                   help="Directory for the output bundle (default: ./bundle)")

    g = p.add_argument_group("conan-center-index")
    g.add_argument("--cci-url", metavar="URL",
                   default=os.environ.get("CCI_URL", ""),
                   help="Git repository of conan-center-index, e.g. a mirror in the "
                        "disconnected network. fetch.py clones it to the --cci-path "
                        "folder and brings that clone to the latest commit of "
                        "--cci-ref on every run. Without it, an existing --cci-path "
                        f"is used as it is (and a missing one is cloned from "
                        f"{CCI_DEFAULT_URL}).")
    g.add_argument("--cci-ref", metavar="REF",
                   default=os.environ.get("CCI_REF", ""),
                   help="Branch, tag or commit of --cci-url to use "
                        "(default: the repository's default branch).")
    g.add_argument("--cci-path", metavar="PATH",
                   default=os.environ.get("CCI_PATH", ""),
                   help="Folder of the conan-center-index clone "
                        "(default: <output-dir>/conan-center-index).")

    g = p.add_argument_group("Dependency resolution")
    g.add_argument("--profile", metavar="NAME_OR_PATH", action="append",
                   help="Conan profile to resolve the dependency graph for (a path, or "
                        "a file name under profiles/). May be given multiple times; "
                        "the bundle then holds the union of all graphs. Use the same "
                        "profiles you deploy with. Default: $CONAN_PROFILE, or every "
                        "profile under profiles/.")
    g.add_argument("--pin", metavar="name=version", action="append",
                   help="Pin a dependency to a specific version (may be repeated). "
                        "Every top-level PKG_SPEC/--packages-file ref is pinned "
                        "automatically; use --pin to override or to pin a "
                        "transitive dependency that isn't listed directly. A pin "
                        "only applies where a version range includes it.")

    args = p.parse_args()
    if not args.packages and not args.packages_file:
        p.error("Provide at least one PKG_SPEC or --packages-file.")
    if not args.profile:
        env_profile = os.environ.get("CONAN_PROFILE")
        args.profile = ([env_profile] if env_profile
                        else sorted(str(f) for f in PROFILES_DIR.iterdir() if f.is_file()))
        if not args.profile:
            p.error(f"No --profile given and no profiles found under {PROFILES_DIR}.")

    Fetcher(args).run(args.packages)


if __name__ == "__main__":
    main()
