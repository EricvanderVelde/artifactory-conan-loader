#!/usr/bin/env python3
"""
Phase 2 — Upload bundle to Artifactory and build Conan packages.

Run on the air-gapped machine after copying the bundle produced by fetch.py.
Reads the manifest, uploads source tarballs to Artifactory, patches
conandata.yml files to use Artifactory URLs, exports the recipes, then for
every packages.yml entry and profile builds the entry's whole dependency
graph, locked to the versions fetch.py resolved, in Conan's build order,
one package at a time, uploading each binary as soon as it is built — so an
interrupted run can simply be started again.
Optionally builds and runs the test project.

Usage:
    python3 scripts/deploy.py \\
        --bundle-dir bundle/ \\
        --sources-url http://artifactory:8082/artifactory

    # Skip conan build (sources-only upload):
    python3 scripts/deploy.py --bundle-dir bundle/ --no-build

    # Rebuild every package in each graph from source:
    python3 scripts/deploy.py --bundle-dir bundle/ --force-build

    # Also build and run the test project after provisioning:
    python3 scripts/deploy.py --bundle-dir bundle/ --run-tests

Environment variables:
    ARTIFACTORY_URL       ARTIFACTORY_USER      ARTIFACTORY_PASSWORD
    CONAN_REMOTE_NAME     CONAN_PROFILE
"""

import argparse
import json
import os
import re
import shlex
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
    art_exists, art_upload,
    _sha256_file, _file_checksums,
    walk_sources, _iter_git_sources, source_filename,
    conan_option_args, conan_profile_args, find_profile,
)

VENDOR_CERTS_DIR = Path(__file__).resolve().parent.parent / "vendor" / "certs"


def _extra_conf_args():
    """Extra `-c` conf overrides needed to build fully offline.

    A handful of recipes fetch something directly in Python code during
    source() rather than declaring it in conandata.yml, so fetch.py's
    source discovery never sees it and it would otherwise reach out to the
    network during this air-gapped build:

    - libcurl always downloads a CA bundle (cacert.pem) from curl.se. The
      recipe itself exposes `user.libcurl.cert:url`/`:sha256` for exactly
      this kind of override; point it at the vendored copy via a file://
      URL, which conan's own download() tool supports natively.

    A user.* conf only means something to the recipe that reads it, so these
    are passed for every graph — libcurl may be built as a dependency of any
    packages.yml entry, not only when it is listed itself.
    """
    cacert = VENDOR_CERTS_DIR / "cacert-2025-11-04.pem"
    if cacert.exists():
        return ["-c", f"user.libcurl.cert:url=file://{cacert}"]
    return []


class Deployer:
    def __init__(self, args):
        self.a = args
        self.bundle_dir = Path(args.bundle_dir)
        self.recipes_dir = self.bundle_dir / "recipes"
        self.sources_dir = self.bundle_dir / "sources"

        manifest_path = self.bundle_dir / "manifest.yml"
        if not manifest_path.exists():
            sys.exit(
                f"ERROR: No manifest.yml found in {self.bundle_dir}\n"
                f"  Run fetch.py first to populate the bundle."
            )
        data = yaml.safe_load(manifest_path.read_text()) or {}
        packages = data.get("packages", [])
        self.pkg_list = [
            (p["name"], p["version"], p["folder"], p.get("options") or {})
            for p in packages
        ]
        # The packages.yml entries, whose dependency graphs get built, each
        # with the lockfile fetch.py wrote for it (None from an older fetch.py).
        self.top_level = [(p["name"], p["version"], p.get("options") or {},
                           self.bundle_dir / p["lockfile"] if p.get("lockfile") else None)
                          for p in packages if p.get("top_level")]
        # Conan conf lines from packages.yml's conf: list, for every build.
        self.conf_args = [arg for line in data.get("conf") or [] for arg in ("-c:a", line)]

        # A name that isn't a file is passed on as is: Conan then looks it up
        # as a profile registered in its own home.
        self.profile_paths = [find_profile(name) or Path(name) for name in args.profile]
        self.profile_path = self.profile_paths[0]

        self.url_map: dict = {}  # upstream URL -> Artifactory URL
        self._uploaded: set = set()  # package references uploaded (or checked) this run

    # -- source upload -------------------------------------------------------

    def _upload_file(self, src, filename, sha256=None):
        """Upload src to Artifactory.

        sha256, if given, should be the upstream-declared checksum (from
        conandata.yml) rather than one computed from src, so the upload is
        verified against the authoritative value — catching corruption
        anywhere between the original download and this upload, not just in
        transit during this curl call. Falls back to hashing src itself when
        no declared checksum is available (e.g. git-based sources, identified
        by commit instead). conandata.yml never declares sha1/md5, so those
        are always computed from src.
        """
        art_target = f"{self.a.sources_url}/{self.a.sources_repo}/{filename}"
        if art_exists(art_target, self.a.sources_user, self.a.sources_pass):
            print(f"    {filename}: already in Artifactory.")
        else:
            print(f"    Uploading {filename} ...")
            checksums = _file_checksums(src)
            art_upload(src, art_target, self.a.sources_user, self.a.sources_pass,
                       sha256=sha256 or checksums["sha256"],
                       sha1=checksums["sha1"], md5=checksums["md5"])
            print(f"    {filename}: uploaded.")
        return art_target

    def upload_sources(self, name, version, recipe_dir):
        conandata_path = recipe_dir / "conandata.yml"
        if not conandata_path.exists():
            print("  No conandata.yml, skipping.")
            return

        conandata = yaml.safe_load(conandata_path.read_text())
        sources = conandata.get("sources", {})
        if version not in sources:
            print(f"  No sources entry for {version}.")
            return

        # --- git-based sources (tarball was archived by fetch.py) ---
        git_refs = list(_iter_git_sources(sources[version]))
        if git_refs:
            print("  Uploading git-based source ...")
            for _git_url, git_commit in git_refs:
                filename = f"{name}-{version}.tar.gz"
                tarball = self.sources_dir / filename
                if not tarball.exists():
                    sys.exit(f"ERROR: Source tarball not in bundle: {tarball}\n  Re-run fetch.py.")
                sha256 = _sha256_file(tarball)
                art_target = self._upload_file(tarball, filename, sha256=sha256)
                conandata["sources"][version] = {"url": art_target, "sha256": sha256}
            conandata_path.write_text(
                yaml.dump(conandata, default_flow_style=False, allow_unicode=True, sort_keys=False)
            )
            print("  Patched conandata.yml: git source → tarball.")
            self._patch_conanfile_git_to_tarball(recipe_dir)
            return

        # --- file-based sources ---
        print("  Uploading sources ...")
        for url, sha256 in walk_sources(sources[version]):
            if url in self.url_map:
                continue
            filename = source_filename(url)
            cached = self.sources_dir / filename
            if not cached.exists():
                sys.exit(
                    f"ERROR: Source not found in bundle: {cached}\n"
                    f"  Re-run fetch.py to download missing sources."
                )
            self.url_map[url] = self._upload_file(cached, filename, sha256=sha256)

        # Patch conandata.yml with Artifactory URLs (single-pass)
        text = conandata_path.read_text()
        if self.url_map:
            url_re = re.compile("|".join(re.escape(u) for u in self.url_map))
            patched = url_re.sub(lambda m: self.url_map[m.group(0)], text)
        else:
            patched = text
        if patched != text:
            conandata_path.write_text(patched)
            print("  Patched conandata.yml with Artifactory URLs.")

    def _patch_conanfile_git_to_tarball(self, recipe_dir):
        conanfile = recipe_dir / "conanfile.py"
        text = conanfile.read_text()
        if "git.fetch_commit" not in text:
            return
        orig = text
        text = re.sub(
            r"(from conan\.tools\.files import\b)([^\n]+)",
            lambda m: m.group(0) if re.search(r"\bget\b", m.group(2))
                      else m.group(1) + m.group(2).rstrip() + ", get",
            text,
        )
        text = re.sub(r"\nfrom conan\.tools\.scm import Git\b[^\n]*", "", text)
        text = re.sub(
            r'git\s*=\s*Git\(self\)\s*\n(\s*)git\.fetch_commit\('
            r'\*\*self\.conan_data\["sources"\]\[self\.version\]\)',
            r'get(self, **self.conan_data["sources"][self.version], strip_root=True)',
            text,
        )
        if text != orig:
            conanfile.write_text(text)
            print("  Patched conanfile.py: git.fetch_commit() → get().")

    # -- conan build & upload ------------------------------------------------

    def _profile_args(self):
        # compiler.cppstd comes from the profile unless --cppstd overrides it,
        # so profiles for different C++ standards really build different
        # binaries (instead of all being forced to one standard and then
        # skipped as "already in Artifactory").
        return conan_profile_args(self.profile_path, self.a.cppstd)

    def export_recipes(self):
        """Export every bundled recipe (with its patched conandata.yml) to the local cache.

        The graphs built below then resolve every package from these exports,
        never from a remote recipe.
        """
        recipes = {(name, version): folder for name, version, folder, _opts in self.pkg_list}
        for (name, version), folder in recipes.items():
            result = subprocess.run(
                ["conan", "export", str(self._recipe_dir(name, folder)), "--version", version],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                sys.exit(f"ERROR: conan export {name}/{version} failed:\n{result.stderr.strip()}")
            print(f"  {name}/{version}")

    def build_and_upload(self, name, version, options=None, lockfile=None):
        """Build the dependency graph of one packages.yml entry, one package at a time.

        Conan's build order (`conan graph build-order`) lists every binary the
        graph needs — including dependencies with non-default options set by
        their consumers, and build tools — level by level, each with the exact
        `conan install` arguments to build it on its own. Each package that
        Artifactory doesn't have yet is built and uploaded straight away, so an
        interrupted run (e.g. a CI job timeout) loses at most the package in
        progress: the next run's build order no longer contains it.

        lockfile, fetch.py's lockfile for this entry, fixes every version in
        the graph to the one fetch.py resolved (and found sources for). It is
        strict: a requirement it doesn't cover is an error, not resolved anew.
        """
        ref = f"{name}/{version}"
        if options:
            print(f"  Options: {options}")
        common = [*self._profile_args(), "-r", self.a.remote_name,
                  *_extra_conf_args(), *self.conf_args]
        if lockfile:
            if not lockfile.exists():
                sys.exit(f"ERROR: Lockfile not in bundle: {lockfile}\n  Re-run fetch.py.")
            common.append(f"--lockfile={lockfile}")

        items = self._build_order(ref, name, options, common)
        if items is None:
            return

        # A binary in the local cache isn't rebuilt, but may never have reached
        # Artifactory (a run stopped between building and uploading it).
        for item in items:
            if item["binary"] == "Cache":
                self._upload(item["pref"])

        todo = [item for item in items if item["binary"] == "Build"]
        if not todo:
            print(f"  {ref}: every binary already in Artifactory — nothing to build.")
            return
        for i, item in enumerate(todo, 1):
            print(f"\n  [{i}/{len(todo)}] {item['ref'].split('#')[0]} ({item['context']})")
            with tempfile.TemporaryDirectory(prefix="deploy-") as tmp:
                # --output-folder keeps the generated conanbuild.sh/conanrun.sh
                # etc. out of the current directory; nothing here needs them.
                subprocess.run(
                    ["conan", "install", *shlex.split(item["build_args"]), *common,
                     f"--output-folder={tmp}"],
                    check=True,
                )
            self._upload(item["pref"])

    def _build_order(self, ref, name, options, common):
        """Every package of ref's graph in build order (dependencies first), or None
        if the graph is an invalid configuration for this profile."""
        with tempfile.TemporaryDirectory(prefix="deploy-") as tmp:
            out_file = Path(tmp) / "build-order.json"
            # Not --reduce: that silently drops invalid packages instead of
            # reporting them, and hides binaries that are only in the cache.
            result = subprocess.run(
                ["conan", "graph", "build-order", f"--requires={ref}",
                 *conan_option_args(name, options), *common,
                 "--build=*" if self.a.force_build else "--build=missing",
                 "--order-by=configuration", "--format=json", f"--out-file={out_file}"],
                capture_output=True, text=True,
            )
            # On an invalid graph Conan still writes the order, then exits 1.
            order = json.loads(out_file.read_text())["order"] if out_file.exists() else None
        items = [item for level in order or [] for item in level]
        invalid = sorted({i["ref"].split("#")[0] for i in items if i["binary"] == "Invalid"})
        if invalid:
            print(f"  WARNING: {ref} skipped — invalid configuration for this profile: "
                  f"{', '.join(invalid)}")
            return None
        if order is None or result.returncode != 0:
            hint = ""
            if "not in lockfile" in result.stderr:
                hint = ("\n  The graph needs a package fetch.py didn't resolve for it — most likely "
                        "this profile (or --cppstd) isn't one fetch.py resolved for. Re-run "
                        "fetch.py with --profile for every profile you deploy with.")
            sys.exit(f"ERROR: conan graph build-order for {ref} failed:\n"
                     f"{result.stderr.strip()}{hint}")
        return items

    def _upload(self, pref):
        """Upload one binary with its recipe, unless the remote already has it."""
        if pref in self._uploaded:
            return
        self._uploaded.add(pref)
        result = subprocess.run(
            ["conan", "upload", pref, "--remote", self.a.remote_name, "--confirm",
             "-vwarning", "--format=json"],
            stdout=subprocess.PIPE, text=True, check=True,
        )
        uploaded = any(
            prev.get("upload")
            for ref_data in json.loads(result.stdout).get(self.a.remote_name, {}).values()
            for rrev in ref_data.get("revisions", {}).values()
            for pkg in rrev.get("packages", {}).values()
            for prev in pkg.get("revisions", {}).values()
        )
        if uploaded:
            print(f"  Uploaded {pref.split('#')[0]}:{pref.split(':')[-1][:12]}")

    # -- test project --------------------------------------------------------

    def run_tests(self):
        repo_root = Path(__file__).resolve().parent.parent
        test_dir = repo_root / "test_project"
        if not test_dir.exists():
            print("WARNING: test_project/ not found, skipping tests.")
            return

        print("\n=== Building test project ===")
        build_dir = test_dir / "build"
        build_dir.mkdir(exist_ok=True)

        print("  conan install ...")
        subprocess.run(
            [
                "conan", "install", str(test_dir),
                f"--output-folder={build_dir}",
                *self._profile_args(),
                "--build=missing",
                "--remote", self.a.remote_name,
            ],
            check=True,
        )

        # Locate protoc from the local Conan cache and put it on PATH
        result = subprocess.run(
            ["conan", "list", "protobuf/*:*", "--format=json"],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
                revs = next(iter(next(iter(data["Local Cache"].values()))["revisions"].values()))
                pkg_id = next(iter(revs["packages"].keys()))
                pkg_ref = next(iter(next(iter(data["Local Cache"].keys())).split("/")))
                protoc_result = subprocess.run(
                    ["conan", "cache", "path", f"protobuf/{pkg_id}"],
                    capture_output=True, text=True,
                )
                if protoc_result.returncode == 0:
                    import os as _os
                    protoc_bin = Path(protoc_result.stdout.strip()) / "bin"
                    _os.environ["PATH"] = str(protoc_bin) + _os.pathsep + _os.environ["PATH"]
                    print(f"  Using protoc from: {protoc_bin}")
            except Exception:
                pass  # non-fatal; CMake may find protoc another way

        # Clear stale CMake cache so protoc is re-detected
        (build_dir / "CMakeCache.txt").unlink(missing_ok=True)
        import shutil as _shutil
        proto_out = build_dir / "proto"
        if proto_out.exists():
            _shutil.rmtree(proto_out)

        print("  cmake configure ...")
        subprocess.run(
            [
                "cmake", str(test_dir),
                "-B", str(build_dir),
                f"-DCMAKE_TOOLCHAIN_FILE={build_dir}/conan_toolchain.cmake",
                "-DCMAKE_BUILD_TYPE=Release",
            ],
            check=True,
        )

        print("  cmake build ...")
        import multiprocessing
        subprocess.run(
            ["cmake", "--build", str(build_dir),
             "--parallel", str(multiprocessing.cpu_count())],
            check=True,
        )

        binary = build_dir / "protobuf_demo"
        if not binary.exists():
            print("  WARNING: protobuf_demo binary not found.")
            return
        print("  Running protobuf_demo ...")
        subprocess.run([str(binary)], check=True)
        print("  Test passed.")

    # -- orchestration -------------------------------------------------------

    def _recipe_dir(self, name, folder):
        recipe_dir = self.recipes_dir / name / folder
        if not recipe_dir.exists():
            sys.exit(
                f"ERROR: Recipe not found in bundle: {recipe_dir}\n"
                f"  Re-run fetch.py."
            )
        return recipe_dir

    def run(self):
        if not self.pkg_list:
            sys.exit("ERROR: Manifest is empty — run fetch.py first.")

        print(f"=== Deploying {len(self.pkg_list)} packages "
              f"({len(self.top_level)} packages.yml entries) "
              f"across {len(self.profile_paths)} profile(s) ===")

        if not self.a.no_mirror:
            print("\n=== Uploading sources ===")
            for name, version, folder, options in self.pkg_list:
                print(f"\n=== {name}/{version} ===")
                self.upload_sources(name, version, self._recipe_dir(name, folder))

        if not self.a.no_build:
            if not self.top_level:
                sys.exit("ERROR: manifest.yml marks no packages.yml entries (top_level) — it was "
                         "written by an older fetch.py.\n  Re-run fetch.py to rebuild the bundle.")
            if self.conf_args:
                print("\nConf from packages.yml (-c:a): " + ", ".join(self.conf_args[1::2]))
            if not all(lock for *_, lock in self.top_level):
                print("\nWARNING: manifest.yml names no lockfiles (written by an older fetch.py): "
                      "versions are resolved again here and may differ from fetch.py's.\n"
                      "  Re-run fetch.py to rebuild the bundle with lockfiles.")
            print("\n=== Exporting recipes ===")
            self.export_recipes()
            for profile_path in self.profile_paths:
                self.profile_path = profile_path
                print(f"\n=== Building with profile: {profile_path} ===")
                for name, version, options, lockfile in self.top_level:
                    print(f"\n=== {name}/{version} ===")
                    self.build_and_upload(name, version, options or None, lockfile)

        if self.a.run_tests:
            for profile_path in self.profile_paths:
                self.profile_path = profile_path
                print(f"\n=== Running tests with profile: {profile_path} ===")
                self.run_tests()

        print("\n=== All packages deployed ===")


def _conan_profile_list():
    """Names of every Conan profile registered in the current environment."""
    result = subprocess.run(
        ["conan", "profile", "list", "--format=json"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        sys.exit(f"ERROR: 'conan profile list' failed:\n{result.stderr}")
    names = json.loads(result.stdout)
    if not names:
        sys.exit("ERROR: No Conan profiles found — run 'conan profile detect' "
                  "or pass --profile explicitly.")
    return sorted(names)


def main():
    # Line-buffer our own output so it stays in order with Conan's in CI logs.
    sys.stdout.reconfigure(line_buffering=True)
    repo_root = Path(__file__).resolve().parent.parent

    p = argparse.ArgumentParser(
        description="Phase 2: Upload bundle to Artifactory and build Conan packages",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--bundle-dir", metavar="DIR",
                   default=str(repo_root / "bundle"),
                   help="Bundle directory produced by fetch.py (default: ./bundle)")

    g = p.add_argument_group("Conan")
    g.add_argument("--profile", metavar="NAME_OR_PATH", action="append",
                   help="Conan profile name (looked up under profiles/, then as a "
                        "registered Conan profile) or absolute path. May be given "
                        "multiple times to deploy every package under each profile in "
                        "turn. Default: $CONAN_PROFILE, or every profile returned by "
                        "'conan profile list' if that's unset.")
    g.add_argument("--remote-name", metavar="NAME",
                   default=os.environ.get("CONAN_REMOTE_NAME", "artifactory"))
    g.add_argument("--cppstd", default=None, metavar="STD",
                   help="Override compiler.cppstd for every profile (e.g. 17, 20, "
                        "gnu17). Default: use each profile's own compiler.cppstd.")

    g = p.add_argument_group("Source upload")
    g.add_argument("--sources-url", metavar="URL",
                   default=os.environ.get("ARTIFACTORY_URL", "http://localhost:8082/artifactory"),
                   help="Base URL of the Artifactory instance to mirror source tarballs into")
    g.add_argument("--sources-user", metavar="USER",
                   default=os.environ.get("ARTIFACTORY_USER", "admin"),
                   help="HTTP Basic Auth user for uploading to the generic sources repo")
    g.add_argument("--sources-pass", metavar="PASS",
                   default=os.environ.get("ARTIFACTORY_PASSWORD", "password"),
                   help="HTTP Basic Auth password for uploading to the generic sources repo")
    g.add_argument("--sources-repo", default="conan-sources", metavar="REPO",
                   help="Artifactory generic repo for source tarballs (default: conan-sources)")

    g = p.add_argument_group("Skip steps")
    g.add_argument("--no-mirror", action="store_true",
                   help="Skip source upload to Artifactory")
    g.add_argument("--no-build", action="store_true",
                   help="Skip conan export, install and upload")
    g.add_argument("--force-build", action="store_true",
                   help="Rebuild every package in each graph from source "
                        "(conan install --build='*'), even binaries the remote "
                        "already has")

    g = p.add_argument_group("Testing")
    g.add_argument("--run-tests", action="store_true",
                   help="Build and run test_project after provisioning")

    args = p.parse_args()
    if not args.profile:
        env_profile = os.environ.get("CONAN_PROFILE")
        args.profile = [env_profile] if env_profile else _conan_profile_list()

    Deployer(args).run()


if __name__ == "__main__":
    main()
