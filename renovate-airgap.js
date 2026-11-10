// Renovate config for the air-gapped side (see README: "Running it in the
// air-gapped environment").
//
// renovate.json looks versions up on GitHub. This config reuses it, but reads
// each package's versions from recipes/<name>/config.yml in the local
// conan-center-index clone instead — so it answers "which packages.yml entries
// can I upgrade with the recipes I have here?". Only packages.yml is checked;
// the other managers (Docker images, test_project/conanfile.txt) need
// registries that aren't reachable from here.
//
// CCI_PATH (also used by fetch.py) points at the clone; default:
// bundle/conan-center-index. Renovate only reads files inside the repository,
// so the clone must live somewhere under the repository root.

const path = require("path");
const { $schema, ...base } = require("./renovate.json");

const repoRoot = process.cwd();
const cciAbs = path.resolve(repoRoot, process.env.CCI_PATH || "bundle/conan-center-index");
const cciPath = path.relative(repoRoot, cciAbs);
if (cciPath.startsWith("..") || path.isAbsolute(cciPath)) {
  const msg =
    `CCI_PATH ${cciAbs} is outside the repository (${repoRoot}); Renovate only ` +
    `reads files inside it. Put the conan-center-index clone under the repository, ` +
    `e.g. bundle/conan-center-index.`;
  console.error(`ERROR: ${msg}`); // Renovate itself only logs config-file errors at debug level
  throw new Error(msg);
}

module.exports = {
  ...base,
  enabledManagers: ["custom.regex"],
  customManagers: base.customManagers.map((manager) => ({
    ...manager,
    datasourceTemplate: "custom.cci",
    packageNameTemplate: "{{depName}}",
  })),
  customDatasources: {
    cci: {
      defaultRegistryUrlTemplate: `file://${cciPath}/recipes/{{packageName}}/config.yml`,
      format: "yaml",
      transformTemplates: ['{"releases": $keys(versions).{"version": $}}'],
    },
  },
};
