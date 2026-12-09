const pkg = require('./package.json');
const { DEEPLINK_SCHEMES } = require('./electron/deeplink');
const { PRODUCT_DISPLAY_NAME } = require('./electron/product-name');

module.exports = {
  schemaVersion: 1,
  id: '26032588hqdzk',
  // The file-system name (Imbue Studio.app, /opt/Imbue Studio): passed
  // explicitly so the dashboard's app name can never override package.json.
  productName: pkg.productName,
  // Registers imbue-studio:// as this app's URL scheme (CFBundleURLTypes on
  // macOS), plus the previous scheme while links in the wild still use it.
  // Runtime handling lives in electron/main.js (handleDeeplink).
  // CLEANUP: drop 'minds' once two stable releases have shipped with both
  // schemes (specs/imbue-studio-rename/05_cleanup.md).
  appProtocolScheme: [...DEEPLINK_SCHEMES],
  icon: './electron/assets/icon.png',
  appPath: '.',
  // Everything `appFiles` matches is packed into app.asar, and the packaged app
  // loads only its Electron shell from there: electron/ (less its dev-only
  // pyproject, a test fixture and the module a start from source reads the
  // doorway repository with) and this file, which electron/updater.js reads
  // the app id from. The rest is what ToDesktop's agent installs
  // node_modules from. The backend runs from the wheels in the resources
  // payload, which `extraResources` delivers, so nothing else under apps/minds
  // -- tests, docs, Python sources, a developer's dotenv files -- may ride
  // along. test/unit/todesktop-app-files.test.js holds this list to what the
  // main process loads.
  appFiles: [
    'electron/**',
    '!electron/pyproject/**',
    '!electron/link-externality-vectors.json',
    '!electron/doorway-repository.js',
    'todesktop.js',
    'package.json',
    'pnpm-lock.yaml',
    'pnpm-workspace.yaml',
    '.npmrc',
    '.nvmrc',
  ],
  // One upload carries every target's tools (see scripts/build.js), and
  // build.js fails before uploading when ToDesktop's dry run puts it over this.
  uploadSizeLimit: 1100,
  nodeVersion: pkg.engines.node,
  pnpmVersion: pkg.engines.pnpm,
  // One complete resources tree per shipped target (see scripts/build.js and
  // scripts/download-binaries.js SHIPPED_TARGETS), each landing at the root
  // of the packaged resources dir, which is what paths.getResourcesDir()
  // reads. Per-target lists rather than a base list with a Linux
  // platformOverride: ToDesktop shipped the base list's bytes to Linux under
  // every platformOverrides shape tried (see specs/minds-linux-packaging).
  // ToDesktop pairs the lists by `to` plus the source directory's name, so
  // every source is a directory named `payload` and only its parent differs.
  // Every architecture the ToDesktop dashboard enables needs its list here.
  targetOverrides: {
    mac: {
      arm64: { extraResources: [{ from: 'resources/darwin-arm64/payload/', to: '.' }] },
    },
    linux: {
      x64: { extraResources: [{ from: 'resources/linux-x64/payload/', to: '.' }] },
    },
  },
  // Pinned rather than ToDesktop's default because `linux.noSandbox` only
  // reaches the AppImage launcher through app-builder-lib 26.9.0 or later,
  // and because a pin makes every build reproducible. The same version builds
  // the macOS app, which minds-launch-to-msg.yml verifies.
  appBuilderLibVersion: '26.15.7',
  // No `mac.additionalBinariesToSign`: ToDesktop deep-signs every Mach-O
  // under Contents/Resources with this plist regardless of that list, and
  // each entry would have to stay in the appFiles upload -- the builder's
  // signing preflight rejects a listed path that is missing -- putting a
  // second copy of its subtree in app.asar.
  mac: {
    entitlements: 'entitlements.mac.plist',
    // macOS 26 reads a legacy `.icns` as artwork to light: it separates the
    // cream figure from the brown plate and gives it the Liquid Glass
    // material, so the flat tile the brand draws arrives in the Dock bevelled
    // and glossy. An Icon Composer `.icon` states the material instead, which
    // is the only way to decline it. The builder compiles the package with
    // `actool` (Xcode 26+, on the build machine) and cuts the legacy
    // `icon.icns` from it too, so the top-level `icon` never reaches macOS.
    icon: './electron/assets/icon.icon',
    // Finder, the Dock and Get Info read this. CFBundleName is deliberately
    // absent so it defaults to productName: Electron resolves the helper apps
    // as `<CFBundleName> Helper.app` while the builder names them from
    // productName, and any override lets the two drift apart again.
    extendInfo: {
      CFBundleDisplayName: PRODUCT_DISPLAY_NAME,
    },
  },
  linux: {
    category: 'Development',
    // Linux desktops draw the icon file as it is -- none of them mask it to a
    // platform shape the way the Dock does -- so Linux's cut bakes in its own
    // squarer corner, where `mac.icon` leaves the shape to the system.
    icon: './electron/assets/icon-linux.png',
    // Chromium's sandbox needs either a root-owned setuid helper, which an
    // AppImage's user-owned mount cannot carry, or unprivileged user
    // namespaces, which Ubuntu 24.04 restricts through AppArmor. "probe"
    // passes --no-sandbox only on hosts where namespaces are unavailable to
    // the launcher's shell; a .deb whose own AppArmor profile still makes the
    // sandbox available drops the flag itself (electron/linux-sandbox.js).
    noSandbox: 'probe',
  },
};
