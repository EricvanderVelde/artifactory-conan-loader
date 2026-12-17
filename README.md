# Conan 2 Air-Gapped Package Provisioner

Provisions Conan packages from [conan-center-index](https://github.com/conan-io/conan-center-index) into a self-hosted JFrog Artifactory instance in a fully disconnected environment.

The workflow spans three environments:

```
Disconnected machine          Connected machine        Disconnected machine
(has local CCI clone,         (internet access)        (has Artifactory)
 no internet)
──────────────────────        ─────────────────        ────────────────────
1. fetch.py                                            3. deploy.py
   • reads local CCI             2. download_sources.py    • uploads sources
   • conan resolves deps ──────►    • curl downloads   ──► • patches recipes
   • copies recipes               • git clone+archive      • conan create
   • generates                                             • conan upload
     download_sources.{json,py}                            • (run tests)
```

---

## Prerequisites

| Tool | Where needed |
|---|---|
| Python 3.10+ with `pyyaml` | disconnected machine |
| `git` | disconnected machine (to read local CCI) |
| Conan 2 (tested with 2.34) | disconnected machine (fetch.py resolves dependencies with it; deploy.py builds with it) |
| `python3`, `curl`, `git` | connected machine (to run download script) |
| CMake 3.16+, GCC 9+ | disconnected machine (to build packages) |
| Docker + Docker Compose | disconnected machine (to run Artifactory) |
| Node.js 22+ (`npx`), `jq` | connected machine (optional — to check for updates with Renovate) |

```bash
pip install pyyaml
```

---

## Repository layout

```
packages.yml              # packages to provision (edit this)
renovate.json             # Renovate config: checks packages.yml for newer versions
renovate-airgap.js        # same, but looks versions up in the local CCI clone (air-gapped side)
.gitlab-ci.yml            # pipeline for the air-gapped GitLab: fetch, deploy, test, Renovate
profiles/
  linux-x86_64-gcc-cxx17  # default Conan build profile
scripts/
  fetch.py                # Step 1 — resolve deps, copy recipes, generate download script
  deploy.py               # Step 3 — upload to Artifactory and build packages
  provision.py            # shared utility library (not run directly)
  01_setup_artifactory.sh # one-time Artifactory setup
  config.sh               # shared Artifactory config
vendor/sources/           # pre-fetched tarballs for git-only sources unreachable
                          # from some networks (e.g. gnu-config); fetch.py seeds
                          # bundle/sources/ from here so Phase 1.5 can skip them
vendor/certs/             # files some recipes fetch directly in source() rather
                          # than via conandata.yml (e.g. libcurl's cacert.pem);
                          # deploy.py redirects the build to these via `-c`
test_project/             # sample C++ project using protobuf
Dockerfile                # Artifactory OSS container image
docker-compose.yml        # Artifactory + PostgreSQL
```

---

## Step 0 — Start Artifactory (disconnected machine, once)

```bash
docker compose up -d
bash scripts/01_setup_artifactory.sh
```

`01_setup_artifactory.sh` waits for Artifactory to become ready, creates the
`conan-sources` (generic) and `conan-local` (Conan) repositories, and
registers and logs in to the Conan remote.

Default credentials: `admin` / `password` — override via environment variables
or edit `scripts/config.sh`.

---

## Step 1 — Fetch (disconnected machine)

Run `fetch.py` on the disconnected machine, pointing it at your local
conan-center-index clone:

```bash
python3 scripts/fetch.py \
    --packages-file packages.yml \
    --cci-path /path/to/local/conan-center-index \
    --output-dir bundle/
```

Or let `fetch.py` manage the clone: pass `--cci-url` (or set `CCI_URL`) with
the git repository of conan-center-index — e.g. a mirror in the disconnected
network — and it clones it to `bundle/conan-center-index` (or `--cci-path`)
and brings that clone to the latest commit on every run.  `--cci-ref` (or
`CCI_REF`) picks a branch, tag or commit instead of the default branch:

```bash
python3 scripts/fetch.py \
    --packages-file packages.yml \
    --cci-url https://git.example.internal/mirrors/conan-center-index.git \
    --cci-ref 2026-11-snapshot \
    --output-dir bundle/
```

`fetch.py` only updates a clone that was cloned from that same URL and has no
local changes; otherwise it stops with an error instead of overwriting
anything.  Without `--cci-url`, an existing clone is used as it is.  Either
way, `manifest.yml` records the conan-center-index commit the bundle was
resolved from.

What the script produces in `bundle/`:

| Path | Contents |
|---|---|
| `recipes/` | Recipe files copied from CCI (original upstream URLs — no Artifactory baked in) |
| `manifest.yml` | Resolved build order: package names, versions, folders, options |
| `locks/` | One Conan lockfile per `packages.yml` entry: the versions of its whole graph |
| `download_sources.json` | **Generated data** — every URL/checksum (or git ref) to fetch |
| `download_sources.py` | Generic downloader script (copied verbatim, not generated) — reads the JSON above |

### Dependency resolution

You only need to list the packages you want in `packages.yml`.  Conan itself
resolves all transitive dependencies: `fetch.py` registers the CCI clone as a
[local-recipes-index](https://docs.conan.io/2/devops/devops_local_recipes_index.html)
remote in a throwaway `CONAN_HOME` and runs `conan graph info` for every
`packages.yml` entry.  No network access is needed, and your own Conan cache,
remotes and profiles are not touched.

Because Conan evaluates each recipe for real, the bundle contains exactly the
graph `conan create` will build — one version of each dependency per graph,
with options, settings and version-specific requirements all taken into
account.  Options you set also shape the graph: setting
`with_otlp_grpc: false` means the gRPC stack is not included.

The graph depends on the build profile (OS, compiler, C++ standard), so
resolve for the same profiles you deploy with:

```bash
python3 scripts/fetch.py --packages-file packages.yml --cci-path ~/cci \
    --profile linux-x86_64-gcc-cxx17 --profile linux-x86_64-gcc-cxx20
```

`--profile` takes a path or a file name under `profiles/`.  Without it,
`fetch.py` uses `$CONAN_PROFILE`, or else every profile under `profiles/`.
With several profiles the bundle holds the union of all their graphs.

Every package listed at the top level of `packages.yml` is automatically
pinned to the version you gave it, so transitive requirements (e.g. a
`cmake/[>=3.16]` build requirement) reuse that version instead of picking
the newest one available in CCI.  Listing the same package twice with two
different versions is ambiguous, so it's left unpinned in that case.
Pinning uses a partial Conan lockfile: a pin only applies where a recipe's
version range includes it, and `fetch.py` warns about every range that
excludes it.

```bash
# Pin a transitive dependency that isn't listed directly in packages.yml
python3 scripts/fetch.py --packages-file packages.yml \
    --cci-path ~/cci --pin openssl=3.4.1
```

Each entry's resolved graph (merged over all profiles) is saved as a
lockfile under `bundle/locks/`, which `deploy.py` builds that entry with —
so deploy builds exactly the versions resolved here, including pins, rather
than resolving version ranges again against whatever its Conan cache holds.
There is one lockfile per entry, not one for the bundle: with two versions of
a package in the bundle (say a `frozen:` `zlib/1.3.1` and a newer one another
graph needs), a shared lockfile would resolve every range that allows both
to the newer one.  The lockfiles hold versions only, no recipe revisions,
because `deploy.py` patches the recipes and so changes their revisions.

---

## Step 2 — Download (connected machine)

Transfer `bundle/download_sources.json` and `bundle/download_sources.py`
(same directory) to a machine with internet access and run:

```bash
python3 bundle/download_sources.py
```

The script downloads every source tarball and git-based source archive into
`bundle/sources/` next to the JSON file.  It verifies SHA-256 checksums and is
safe to re-run — already-downloaded files are skipped.

You can pass an explicit destination directory:

```bash
python3 download_sources.py /tmp/conan-sources
```

**Copy `bundle/` back to the disconnected machine** (including the newly
populated `sources/` directory) before proceeding to Step 3.

---

## Step 3 — Deploy (disconnected machine)

```bash
python3 scripts/deploy.py \
    --bundle-dir bundle/ \
    --sources-url http://localhost:8082/artifactory
```

What the script does:

1. Reads `bundle/manifest.yml` for the package list and build order.
2. Uploads every source tarball from `bundle/sources/` to the Artifactory
   generic repository (`conan-sources`), sending its SHA-256, SHA-1, and MD5
   as `X-Checksum-*` headers so Artifactory verifies the upload server-side
   and rejects it (409) on a mismatch, instead of storing it as unverified.
3. Patches each `conandata.yml` in-place to replace upstream URLs with
   Artifactory URLs.
4. Exports every bundled recipe (`conan export`) to the local Conan cache.
5. For each profile and each `packages.yml` entry, builds that entry's whole
   dependency graph, one package at a time, locked to the versions `fetch.py`
   resolved (`--lockfile=bundle/locks/<entry>.lock`):
   - `conan graph build-order --build=missing -r <remote>` lists every binary
     the graph needs, dependencies first, with the exact arguments to build
     each one — including dependencies whose options a consumer changes
     (e.g. `lightpcapng` with `shared=True` needs a shared `zlib`) and build
     tools.  If Artifactory already has them all, the entry is skipped
     without downloading anything.
   - Each missing binary is built on its own (`conan install` with those
     arguments) and **uploaded straight away**.
   - Binaries that are only in the local Conan cache are uploaded too; anything
     Artifactory already has is skipped.

The lockfiles are strict: if a graph needs a package that `fetch.py` didn't
resolve for it, deploy stops instead of picking a version itself.  That
happens when you deploy with a profile (or `--cppstd`) that `fetch.py` didn't
resolve for — re-run `fetch.py` with every profile you deploy with.  A bundle
from an older `fetch.py` has no lockfiles; deploy then warns and resolves
versions itself, as before.

Artifactory ends up with exactly the binaries the `packages.yml` entries
need, per profile.  A dependency is only built with the options its
consumers ask for — if you also need, say, a default static `zlib` on its
own, list `zlib` in `packages.yml`.

Because every binary is uploaded as soon as it is built, deploy can be
interrupted at any point — e.g. by a CI job timeout — and simply run again:
it loses at most the package that was being built, and the next run starts
with what is still missing.  In GitLab CI, give the job a `timeout:` that
fits within the runner's maximum and a `retry:`, or run it again until it
reports nothing to build.

Step 5 (the actual Conan package upload) authenticates via the Conan remote
you already configured and logged in to in Step 0 — it needs no credentials
of its own. `--sources-url`/`--sources-user`/`--sources-pass` are only used
for step 2, which is a plain HTTP upload to a *generic* Artifactory repo
(outside Conan's own remote/auth protocol, so `conan remote` can't cover it).

### Options

| Flag | Description |
|---|---|
| `--no-mirror` | Skip source upload (assume sources already in Artifactory) |
| `--no-build` | Skip `conan export` / `conan install` / `conan upload` |
| `--force-build` | Rebuild every package in each graph from source (`--build='*'`), even binaries Artifactory already has |
| `--run-tests` | Build and run `test_project/` after provisioning |
| `--cppstd STD` | Override `compiler.cppstd` for every profile (default: each profile's own `compiler.cppstd`) |
| `--profile NAME` | Conan profile name or path; repeatable to deploy every package per profile (default: `$CONAN_PROFILE`, or every profile from `conan profile list`) |
| `--sources-url URL` | Artifactory base URL for the generic sources-repo upload (default: `http://localhost:8082/artifactory`) |
| `--sources-user USER` | HTTP Basic Auth user for the sources-repo upload (default: `admin`) |
| `--sources-pass PASS` | HTTP Basic Auth password for the sources-repo upload (default: `password`) |
| `--sources-repo REPO` | Artifactory generic repo name for source tarballs (default: `conan-sources`) |

### Environment variables

| Variable | Default | Used by |
|---|---|---|
| `CCI_URL` | _(none)_ — git repository of conan-center-index to clone and keep up to date | fetch.py |
| `CCI_REF` | _(the repository's default branch)_ | fetch.py |
| `CCI_PATH` | `bundle/conan-center-index` | fetch.py, renovate-airgap.js |
| `ARTIFACTORY_URL` | `http://localhost:8082/artifactory` | deploy.py (default for `--sources-url`) |
| `ARTIFACTORY_USER` | `admin` | deploy.py (default for `--sources-user`) |
| `ARTIFACTORY_PASSWORD` | `password` | deploy.py (default for `--sources-pass`) |
| `CONAN_REMOTE_NAME` | `artifactory` | deploy.py |
| `CONAN_PROFILE` | `linux-x86_64-gcc-cxx17` | deploy.py |

---

## Customising packages.yml

Edit `packages.yml` to choose which packages to provision and which build
options to enable.  Only list the packages you want — dependencies are
resolved automatically.

```yaml
packages:
  - ref: zlib/1.3.2

  - ref: opentelemetry-cpp/1.26.0
    options:
      with_otlp_http: true
      with_otlp_grpc: false
      with_zipkin: false
```

Setting an option to `false` also prevents the dependency it guards from
being included.  Options not listed use the recipe's own `default_options`.

Use `name/version:folder` to pin a specific recipe folder:

```yaml
  - ref: cmake/3.31.12:binary
```

### Versions for supported releases (`frozen:`)

`packages:` holds the current versions; Renovate proposes upgrades for them.
Older versions that still-supported software releases need go in the
`frozen:` list.  Both lists are provisioned, but Renovate never touches
`frozen:`:

```yaml
packages:
  - ref: boost/1.91.0

frozen:
  - ref: boost/1.90.0
    options:
      bzip2: false
  - ref: boost/1.90.0
```

Before upgrading a version a release still uses, add it to `frozen:`;
Renovate then moves `packages:` forward while that version stays
provisioned.  Remove a `frozen:` entry once no supported release uses it any
more.  A version listed in both lists is resolved and built once.  Keep
`packages:` above `frozen:`: Renovate updates the first matching line in the
file.

### Build fixes (`conf:`)

Some packages need an extra Conan setting to build with your toolchain.  List
those settings under `conf:` instead of changing the profiles in your build
container. `fetch.py` copies them into `manifest.yml`, and `deploy.py` passes
each one as `-c:a` to every build, for every profile:

```yaml
conf:
  # krb5 1.21.2 is old C that GCC 15's default (C23) rejects.
  - 'krb5/*:tools.build:cflags=["-std=gnu17"]'
  # Setting WARN_CFLAGS stops krb5's configure from adding its own -Werror flags.
  - 'krb5/*:tools.gnu:extra_configure_args=["WARN_CFLAGS=-Wall"]'
```

Start each line with a package pattern (`krb5/*:`) so it only affects that
package.  The fix then applies wherever that package appears in a dependency
graph, including when it isn't a `packages.yml` entry itself.  Quote each line
as a string.  Remove the fix once a newer recipe version no longer needs it.

---

## Checking for newer versions (Renovate)

[`renovate.json`](renovate.json) teaches [Renovate](https://docs.renovatebot.com/)
to read the `- ref:` lines in the `packages:` section of `packages.yml` (never
`frozen:`, see [Versions for supported releases](#versions-for-supported-releases-frozen)).
It looks up the latest version
of each package in conan-center-index's `recipes/<name>/config.yml` on
GitHub — the same list `fetch.py` picks versions from.  Renovate also checks
`test_project/conanfile.txt`, `docker-compose.yml` and the `Dockerfile`.

### Running it locally

On a connected machine, from the repository root:

```bash
RENOVATE_CONFIG_FILE=renovate.json LOG_LEVEL=warn \
  npx -y renovate@41 --platform=local --dry-run=lookup \
    --onboarding=false --require-config=ignored \
    --report-type=file --report-path=renovate-report.json

jq -r '.repositories[].packageFiles[][] | .packageFile as $f | .deps[]
       | select(.updates | length > 0)
       | "\($f): \(.depName) \(.currentValue) -> \(.updates | map("\(.newValue) (\(.updateType))") | join(", "))"' \
   renovate-report.json
```

Example output:

```
packages.yml: cmake 3.31.12 -> 4.4.4 (major)
docker-compose.yml: postgres 15-alpine -> 18-alpine (major)
```

This only reports — `--dry-run=lookup` changes no files and opens no pull
requests.  `--require-config=ignored` makes Renovate use the
`RENOVATE_CONFIG_FILE` given on the command line, so uncommitted edits to
`renovate.json` are picked up too.

Renovate's lookups go through the GitHub API, which allows 60 unauthenticated
requests per hour.  That is plenty for this repository; if you hit the limit,
set `GITHUB_COM_TOKEN` to a GitHub token (no scopes needed).

### Running it in the air-gapped environment

`renovate.json` looks versions up on GitHub, which isn't reachable from the
air-gapped side.  [`renovate-airgap.js`](renovate-airgap.js) reuses it but
reads each package's versions from `recipes/<name>/config.yml` in the local
conan-center-index clone instead, so it needs no network at all.  It answers
*"which `packages.yml` entries can I upgrade with the recipes I have here?"* —
to see newer versions, bring in a newer CCI snapshot first.  Only
`packages.yml` is checked; the Docker images and `test_project/conanfile.txt`
need registries that aren't reachable from there.

The clone must be inside the repository, because Renovate refuses to read
files outside it.  The default is `bundle/conan-center-index`; set
`CCI_PATH` (relative to the repository root) for another location under it.

With the Renovate Docker image (Renovate 41 or newer — check with
`docker run --rm <image> --version`), from the repository root:

```bash
docker run --rm -v "$PWD":/usr/src/app -w /usr/src/app \
    --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -e RENOVATE_CONFIG_FILE=/usr/src/app/renovate-airgap.js -e LOG_LEVEL=warn \
    <your-registry>/renovate/renovate:41 \
    --platform=local --dry-run=lookup --onboarding=false --require-config=ignored \
    --report-type=file --report-path=renovate-report.json
```

then print the result with the same `jq` command as above.  With Renovate
installed directly, it's the command from [Running it locally](#running-it-locally)
with `RENOVATE_CONFIG_FILE=renovate-airgap.js`.  `--user` lets the container
write `renovate-report.json` into your checkout.

### Dependencies

Renovate only sees the packages listed in `packages.yml`.  Their dependencies
are picked by `fetch.py` from the local conan-center-index clone, so those
stay up to date with the clone.  With `CCI_URL` set (see
[Step 1](#step-1--fetch-disconnected-machine)), `fetch.py` updates the clone
itself on every run; a clone you manage yourself can be updated with:

```bash
git -C bundle/conan-center-index fetch --depth=1 origin HEAD
git -C bundle/conan-center-index checkout --detach FETCH_HEAD
```

(A plain `git pull` refuses to merge into this shallow clone.)

Conan always picks the newest version a recipe allows, so a dependency only
stays behind when the recipe that requires it asks for an exact version or a
range that excludes newer ones.  Every `fetch.py` run ends with a report of
those, offline, on either side of the air gap:

```
=== Newer versions in conan-center-index ===
  cmake        3.31.12  → 4.4.4   listed in packages.yml (Renovate reports it)
  protobuf     6.33.5   → 7.36.2  required as: grpc/1.84.0 → protobuf/[>=5.27.0 <7], ...
  nlohmann_json 3.11.3  → 3.12.0  required as: opentelemetry-cpp/1.26.0 → nlohmann_json/3.11.3
```

`packages.yml` can't change those — a `--pin` only applies inside the range a
recipe allows.  They move when a later CCI snapshot brings newer recipes, so
compare the report before and after updating the clone.

---

## Build profile

The default profile is `profiles/linux-x86_64-gcc-cxx17`:

```ini
[settings]
os=Linux
arch=x86_64
compiler=gcc
compiler.version=15
compiler.libcxx=libstdc++11
compiler.cppstd=17
build_type=Release
```

Copy and edit this file to target a different compiler or architecture, then
pass `--profile your-profile` to `deploy.py`. Pass `--profile` multiple times
to deploy every package under each profile in turn; if `--profile` is omitted
and `CONAN_PROFILE` is unset, `deploy.py` deploys every profile returned by
`conan profile list` (i.e. every profile registered in the environment, not
just the one under `profiles/`).

---

## Test project

`test_project/` is a small C++ application that uses protobuf.  After
provisioning, verify the packages work end-to-end:

```bash
python3 scripts/deploy.py --bundle-dir bundle/ --run-tests
```

Or run the build script directly:

```bash
bash test_project/build.sh
```

---

## GitLab CI

[`.gitlab-ci.yml`](.gitlab-ci.yml) is meant for the GitLab in the air-gapped
network.  Define these CI/CD variables (Settings → CI/CD → Variables):

| Variable | Contents |
|---|---|
| `ARTIFACTORY_URL` | e.g. `https://artifactory.example/artifactory` |
| `ARTIFACTORY_USER`, `ARTIFACTORY_PASSWORD` | protected; the password also masked (an access token works too) |
| `CCI_URL` | git repository of conan-center-index in the disconnected network (the `CCI_REF` variable in `.gitlab-ci.yml` picks a branch, tag or commit; empty = default branch) |
| `BUILD_IMAGE` | image with the profile's compiler (gcc 15), CMake, Python 3 + PyYAML, Conan 2, git, curl |
| `RENOVATE_IMAGE` | e.g. `<registry>/renovate/renovate:41` |

The pipeline follows the steps above:

1. **fetch** runs on every change to `packages.yml`, `profiles/` or
   `scripts/`.  It clones `CCI_URL` itself; its artifact is the bundle
   without sources, whose `manifest.yml` records the conan-center-index
   commit it was resolved against.  The job log ends with the "Newer
   versions" report.
2. **Download (by hand)**: take that artifact to the connected side, run
   `python3 bundle/download_sources.py`, and bring the complete bundle back
   as one `bundle.tar.gz` with `bundle/` as its top-level folder — e.g. into
   a generic repository in Artifactory.
3. **deploy** runs when you start the pipeline (Build → Pipelines → Run
   pipeline) with `BUNDLE_URL` set to that tarball: one job per profile (list
   them in the job's `parallel: matrix`).  Each job has a 3-hour timeout —
   lower it if your runners allow less — and is retried after a timeout,
   continuing where it stopped.
4. **test** then builds and runs `test_project/` against Artifactory.

A pipeline schedule (Build → Pipeline schedules) runs the **renovate** job:
it lists the `packages.yml` entries that can be upgraded with the
conan-center-index snapshot, and shows as a warning when there are any.

---

## Troubleshooting

**`fatal: repository '...' not found`** during fetch  
The URL passed to `--cci-url` is unreachable.  Check the URL and that git
credentials are configured if the server requires authentication.

**`X has no sources entry`** or **`not found in CCI config.yml`** during fetch  
The local CCI clone doesn't know that version — usually because the clone is
older than the version you asked for.  Update the clone (see
[Dependencies](#dependencies)), or pick a version from the listed ones.

**`conan graph info ... failed`** during fetch  
Conan could not resolve the graph, e.g. because of a version conflict between
two recipes or a `--pin` of a version that isn't in CCI.  Conan's own error
message follows the line.

**`ERROR: Source not found in bundle`** during deploy  
A source tarball is missing from `bundle/sources/`.  Re-run
`download_sources.py` on the connected machine and copy the files back.

**Conan exit code 6** (ConanInvalidConfiguration)  
The package is not buildable on this platform (e.g. a Windows-only
dependency resolved on Linux).  Logged as a warning; the rest of the run
continues.
