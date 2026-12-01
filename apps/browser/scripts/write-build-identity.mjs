#!/usr/bin/env node

import {createHash, randomUUID} from 'node:crypto';
import {
  chmodSync,
  existsSync,
  linkSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  readlinkSync,
  realpathSync,
  renameSync,
  rmSync,
  rmdirSync,
  statSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import {homedir, release as osRelease, tmpdir} from 'node:os';
import {
  basename,
  dirname,
  isAbsolute,
  join,
  relative,
  resolve,
  sep,
} from 'node:path';
import {fileURLToPath} from 'node:url';
import {spawn, spawnSync} from 'node:child_process';
import {once} from 'node:events';
import {
  macAppExecutableNameSync,
  macAppExecutablePath,
  macAppFrameworkExecutablePath,
} from './aegis-mac-app.mjs';
import {collectPatchEvidence, isVerifiedPatchLineage} from './patch-lineage.mjs';

const scriptPath = realpathSync(fileURLToPath(import.meta.url));
const scriptDir = dirname(scriptPath);
const browserRoot = realpathSync(resolve(scriptDir, '..'));
const repoRoot = realpathSync(resolve(browserRoot, '../..'));
const sourceIdentityExcludes = realpathSync(
  join(browserRoot, 'config', 'source-identity-excludes'),
);
const releaseBoundary = 'internal-local-only';

class IdentityError extends Error {}

function fail(message) {
  throw new IdentityError(message);
}

function assert(condition, message) {
  if (!condition) {
    fail(message);
  }
}

function run(command, args, cwd, {binary = false} = {}) {
  const result = spawnSync(command, args, {
    cwd,
    encoding: binary ? undefined : 'utf8',
    env: {...process.env, DEPOT_TOOLS_UPDATE: '0', GIT_NO_REPLACE_OBJECTS: '1'},
    maxBuffer: 64 * 1024 * 1024,
  });
  if (result.status !== 0) {
    fail(
      `${command} ${args.join(' ')} failed: ${
        result.stderr?.toString().trim() || result.error?.message || result.status
      }`,
    );
  }
  return binary ? result.stdout : result.stdout.trim();
}

function runWithInput(command, args, cwd, input) {
  const result = spawnSync(command, args, {
    cwd,
    encoding: 'utf8',
    env: {...process.env, DEPOT_TOOLS_UPDATE: '0', GIT_NO_REPLACE_OBJECTS: '1'},
    input,
    maxBuffer: 64 * 1024 * 1024,
  });
  if (result.status !== 0) {
    fail(
      `${command} ${args.join(' ')} failed: ${
        result.stderr?.trim() || result.error?.message || result.status
      }`,
    );
  }
  return result.stdout;
}

function canonical(value) {
  if (Array.isArray(value)) {
    return `[${value.map((entry) => canonical(entry)).join(',')}]`;
  }
  if (value && typeof value === 'object') {
    return `{${Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`)
      .join(',')}}`;
  }
  return JSON.stringify(value);
}

function sha256Buffer(value) {
  return createHash('sha256').update(value).digest('hex');
}

function readStableFile(path) {
  const before = statSync(path);
  const value = readFileSync(path);
  const after = statSync(path);
  assert(
    before.ino === after.ino &&
      before.size === after.size &&
      before.mtimeMs === after.mtimeMs,
    `file changed while hashing: ${path}`,
  );
  return value;
}

function sha256File(path) {
  return sha256Buffer(readStableFile(path));
}

function fileEvidence(path) {
  const entry = lstatSync(path);
  assert(entry.isFile(), `expected regular file: ${path}`);
  return {
    mode: entry.mode & 0o7777,
    sizeBytes: entry.size,
    sha256: sha256File(path),
  };
}

function pathIsInside(root, candidate) {
  return candidate === root || candidate.startsWith(`${root}${sep}`);
}

function lstatOrNull(path) {
  try {
    return lstatSync(path);
  } catch (error) {
    if (error?.code === 'ENOENT') {
      return null;
    }
    throw error;
  }
}

function safeRelativePath(root, path) {
  const realRoot = realpathSync(root);
  const realPath = realpathSync(path);
  assert(
    pathIsInside(realRoot, realPath),
    `artifact resolves outside artifact root: ${path}`,
  );
  const value = relative(realRoot, realPath);
  assert(
    value && !isAbsolute(value) && value !== '..' && !value.startsWith(`..${sep}`),
    `artifact must be a child of artifact root: ${path}`,
  );
  return value.split(sep).join('/');
}

function expectedArtifactPath(root, path) {
  const realRoot = realpathSync(root);
  const absolutePath = resolve(path);
  const realParent = realpathSync(dirname(absolutePath));
  const resolvedPath = join(realParent, basename(absolutePath));
  assert(
    pathIsInside(realRoot, resolvedPath),
    `expected artifact resolves outside out-dir: ${path}`,
  );
  assert(
    lstatOrNull(absolutePath) === null,
    `expected artifact already exists or is a dangling symlink: ${path}`,
  );
  return relative(realRoot, resolvedPath).split(sep).join('/');
}

function treeEvidence(root) {
  const requestedRoot = resolve(root);
  const rootEntry = lstatSync(requestedRoot);
  assert(rootEntry.isDirectory(), `expected directory tree: ${requestedRoot}`);
  const realRoot = realpathSync(requestedRoot);
  const hash = createHash('sha256');
  let directoryCount = 0;
  let fileCount = 0;
  let logicalSizeBytes = 0;
  let symlinkCount = 0;

  function visit(path) {
    const entry = lstatSync(path);
    const name = relative(realRoot, path).split(sep).join('/') || '.';
    const mode = entry.mode & 0o7777;
    if (entry.isSymbolicLink()) {
      const target = readlinkSync(path);
      let resolvedTarget;
      try {
        resolvedTarget = realpathSync(path);
      } catch {
        fail(`artifact contains dangling symlink: ${name}`);
      }
      assert(
        pathIsInside(realRoot, resolvedTarget),
        `artifact symlink escapes tree: ${name} -> ${target}`,
      );
      symlinkCount += 1;
      hash.update(`L\0${name}\0${mode.toString(8)}\0${target}\n`);
      return;
    }
    if (entry.isDirectory()) {
      directoryCount += 1;
      hash.update(`D\0${name}\0${mode.toString(8)}\n`);
      for (const child of readdirSync(path).sort()) {
        visit(join(path, child));
      }
      return;
    }
    assert(entry.isFile(), `unsupported artifact entry: ${path}`);
    const digest = sha256File(path);
    fileCount += 1;
    logicalSizeBytes += entry.size;
    hash.update(
      `F\0${name}\0${mode.toString(8)}\0${entry.size}\0${digest}\n`,
    );
  }

  visit(realRoot);
  return {
    kind: 'directory-tree',
    logicalSizeBytes,
    directoryCount,
    fileCount,
    symlinkCount,
    sha256: hash.digest('hex'),
  };
}

function filteredGitStatus(path, excludedPaths) {
  const statusArgs = [
    '-c',
    `core.excludesFile=${sourceIdentityExcludes}`,
    'status',
    '--porcelain=v1',
    '--untracked-files=all',
    '--ignore-submodules=none',
  ];
  statusArgs.push('--', '.');
  statusArgs.push(...excludedPaths.map((value) => `:(exclude)${value}`));
  return run('git', statusArgs, path);
}

function gitIdentity(path, detailed = false, excludedPaths = [], verifiedStatus) {
  const sha = run('git', ['rev-parse', 'HEAD'], path);
  const tree = run('git', ['rev-parse', 'HEAD^{tree}'], path);
  const status = verifiedStatus ?? filteredGitStatus(path, excludedPaths);
  const identity = {sha, tree, dirty: status.length > 0};
  if (detailed) {
    identity.statusEntryCount = status.split(/\r?\n/u).filter(Boolean).length;
    identity.statusSha256 = sha256Buffer(status);
  }
  return identity;
}

function toolIdentity(name, path, versionArgs = ['--version']) {
  assert(existsSync(path), `missing ${name} tool: ${path}`);
  const resolvedPath = realpathSync(path);
  // 多用途工具按调用名选择行为；哈希核对真实文件，执行保留入口名。
  const version = run(path, versionArgs, repoRoot)
    .replace(/^InstalledDir:.*$/gmu, '')
    .replace(/\n{2,}/gu, '\n')
    .trim();
  return {version, sha256: sha256File(resolvedPath)};
}

function linkerIdentity(llvmRoot) {
  const executable = process.platform === 'darwin' ? 'ld64.lld' :
    process.platform === 'win32' ? 'lld-link.exe' : 'ld.lld';
  const identity = toolIdentity('Chromium LLD', join(llvmRoot, 'bin', executable));
  const provenance = join(llvmRoot, 'aegis-lld-backport.json');
  if (existsSync(provenance)) {
    const record = JSON.parse(readFileSync(provenance, 'utf8'));
    assert(record.schemaVersion === 1 && record.binarySha256 === identity.sha256,
      'LLD backport identity does not match the installed linker');
    assert(record.compilerSha256 === sha256File(join(llvmRoot, 'bin', 'clang')),
      'LLD backport compiler baseline changed');
    identity.backport = fileEvidence(provenance);
  }
  return identity;
}

function configuredChromiumSource() {
  const marker = join(browserRoot, '.chromium-root');
  const configuredRoot =
    process.env.CHROMIUM_ROOT?.trim() ||
    (existsSync(marker) ? readFileSync(marker, 'utf8').trim() : '') ||
    join(homedir(), 'Projects/GCSA-aegis-build/macos');
  return realpathSync(process.env.CHROMIUM_SRC?.trim() || join(configuredRoot, 'src'));
}

function mappedTreeEvidence(sourceRoot, targetRoot) {
  const realSourceRoot = realpathSync(sourceRoot);
  const realTargetRoot = realpathSync(targetRoot);
  const hash = createHash('sha256');
  let directoryCount = 0;
  let fileCount = 0;
  let logicalSizeBytes = 0;
  let symlinkCount = 0;

  function visit(sourcePath) {
    const name = relative(realSourceRoot, sourcePath).split(sep).join('/') || '.';
    const targetPath = name === '.' ? realTargetRoot : join(realTargetRoot, ...name.split('/'));
    const sourceEntry = lstatSync(sourcePath);
    const targetEntry = lstatSync(targetPath);
    let realMappedTarget;
    try {
      realMappedTarget = realpathSync(targetPath);
    } catch {
      fail(`overlay target is dangling or inaccessible: ${name}`);
    }
    assert(
      pathIsInside(realTargetRoot, realMappedTarget),
      `overlay target escapes Chromium checkout: ${name}`,
    );
    const sourceMode = sourceEntry.mode & 0o7777;
    const targetMode = targetEntry.mode & 0o7777;
    assert(sourceMode === targetMode, `overlay mode mismatch in Chromium checkout: ${name}`);
    if (sourceEntry.isSymbolicLink()) {
      assert(targetEntry.isSymbolicLink(), `overlay type mismatch in Chromium checkout: ${name}`);
      const sourceTarget = readlinkSync(sourcePath);
      const targetTarget = readlinkSync(targetPath);
      assert(sourceTarget === targetTarget, `overlay symlink mismatch in Chromium checkout: ${name}`);
      symlinkCount += 1;
      hash.update(`L\0${name}\0${targetMode.toString(8)}\0${targetTarget}\n`);
      return;
    }
    if (sourceEntry.isDirectory()) {
      assert(targetEntry.isDirectory(), `overlay type mismatch in Chromium checkout: ${name}`);
      directoryCount += 1;
      hash.update(`D\0${name}\0${targetMode.toString(8)}\n`);
      for (const child of readdirSync(sourcePath).sort()) {
        visit(join(sourcePath, child));
      }
      return;
    }
    assert(sourceEntry.isFile(), `unsupported overlay entry: ${sourcePath}`);
    assert(targetEntry.isFile(), `overlay type mismatch in Chromium checkout: ${name}`);
    const digest = sha256File(targetPath);
    fileCount += 1;
    logicalSizeBytes += targetEntry.size;
    hash.update(
      `F\0${name}\0${targetMode.toString(8)}\0${targetEntry.size}\0${digest}\n`,
    );
  }

  visit(realSourceRoot);
  return {
    kind: 'directory-tree',
    logicalSizeBytes,
    directoryCount,
    fileCount,
    symlinkCount,
    sha256: hash.digest('hex'),
  };
}

function buildDriverEvidence(identityTarget, productCommit) {
  const drivers = [
    'config/source-identity-excludes',
    'scripts/apply-patches.sh',
    'scripts/build-release.sh',
    'scripts/common.sh',
    'scripts/patch-lineage.mjs',
    'scripts/status.sh',
    'scripts/write-build-identity.mjs',
  ];
  if (identityTarget === 'android') {
    drivers.push('scripts/aegis-mac-app.mjs', 'scripts/android-build-profile.sh', 'scripts/build-android.sh',
      'scripts/build_processes.py', 'scripts/package-android.sh', 'scripts/verify-build-source.py',
      'scripts/release-contract.py', 'scripts/ci/candidate.py');
  }
  return drivers.map((name) => {
    const evidence = fileEvidence(join(browserRoot, name));
    if (identityTarget === 'android') {
      const [mode, type, oid] = run('git', ['ls-tree', productCommit, '--', `apps/browser/${name}`], repoRoot).split(/\s+/u);
      const expectedMode = (evidence.mode & 0o100) !== 0 ? '100755' : '100644';
      assert(type === 'blob' && mode === expectedMode, `Android build driver mode differs from the product commit: ${name}`);
      const bytes = run('git', ['cat-file', 'blob', oid], repoRoot, {binary: true});
      assert(sha256Buffer(bytes) === evidence.sha256,
        `Android build driver bytes differ from the product commit: ${name}`);
    }
    return {name, ...evidence};
  });
}

function gnToolPath(chromiumSrc, identityTarget) {
  const gnPlatform = {
    darwin: 'mac',
    linux: identityTarget !== 'android' && process.arch === 'arm64' ? 'linux_arm64' : 'linux64',
    win32: 'win',
  }[process.platform];
  assert(gnPlatform, `unsupported host platform for GN identity: ${process.platform}`);
  return join(chromiumSrc, 'buildtools', gnPlatform, 'gn');
}

function normalizedGnArgs(gnPath, value) {
  return runWithInput(gnPath, ['format', '--stdin'], repoRoot, value);
}

const internalAndroidOutputs = new Map([
  ['alpha', 'AegisAndroidInternalAlpha'],
  ['debug', 'AegisAndroidInternalDebug'],
]);

function androidProfileForOutput(outDir) {
  const root = join(configuredChromiumSource(), 'out');
  for (const [channel, name] of internalAndroidOutputs) {
    if (outDir === join(root, name)) return `internal-${channel}`;
  }
  return 'default';
}

function expectedGnArgs(gnPath, template, identityTarget, outDir) {
  if (identityTarget !== 'android') {
    return normalizedGnArgs(gnPath, template);
  }
  const argsPathInGraph = join(outDir, 'args.gn');
  assert(existsSync(argsPathInGraph), `missing GN args: ${argsPathInGraph}`);
  const generated = normalizedGnArgs(gnPath, readFileSync(argsPathInGraph, 'utf8'));
  // The producing shell can be native x64 or ARM64 with the x64 override.
  // Compare against both controlled templates and require effective x64 below.
  for (const hostArch of ['x86_64', 'arm64']) {
    const args = runWithInput('bash', [
      join(scriptDir, 'android-build-profile.sh'), '--profile-args', '-', androidProfileForOutput(outDir), hostArch,
    ], repoRoot, template);
    const expected = normalizedGnArgs(gnPath, args);
    if (expected === generated) {
      return expected;
    }
  }
  fail('generated args.gn does not semantically match the selected target template');
}

function verifyGnArgs(gnPath, args, expectedSha256) {
  const normalized = normalizedGnArgs(gnPath, args);
  assert(
    sha256Buffer(normalized) === expectedSha256,
    'generated args.gn does not semantically match the selected target template',
  );
  return normalized;
}

function verifyAndroidSource(chromiumSrc, productCommit, androidProducerHost, androidSourceBaseline) {
  const verificationArgs = ['-B', join(scriptDir, 'verify-build-source.py'), '--platform', 'android',
    '--source', chromiumSrc, '--product-commit', productCommit];
  if (androidSourceBaseline) {
    verificationArgs.push('--source-baseline', androidSourceBaseline);
  }
  if (androidProducerHost) {
    verificationArgs.push('--producer-host', androidProducerHost.platform, androidProducerHost.architecture);
  }
  return JSON.parse(run('python3', verificationArgs, repoRoot));
}

function collectSourceSnapshot(outDir, androidProducerHost, expectedProductCommit, androidSourceBaseline, verifiedAndroidSource) {
  const resolvedOutDir = realpathSync(outDir);
  const chromiumSrc = configuredChromiumSource();
  assert(
    pathIsInside(chromiumSrc, resolvedOutDir),
    `out-dir must be inside Chromium source: ${resolvedOutDir}`,
  );
  const identityTarget = process.env.AEGIS_IDENTITY_TARGET || 'desktop';
  assert(['desktop', 'android'].includes(identityTarget), 'unsupported identity target');
  const android = identityTarget === 'android';
  const product = gitIdentity(repoRoot);
  assert(!expectedProductCommit || product.sha === expectedProductCommit,
    'product checkout differs from the Android producer commit');
  const androidVerification = android ? (verifiedAndroidSource ??
    verifyAndroidSource(chromiumSrc, product.sha, androidProducerHost, androidSourceBaseline)) : null;
  const pin = android
    ? {commit: androidVerification.chromiumBase, version: androidVerification.chromiumVersion}
    : {
      commit: readFileSync(join(browserRoot, 'CHROMIUM_COMMIT'), 'utf8').trim(),
      version: readFileSync(join(browserRoot, 'CHROMIUM_VERSION'), 'utf8').trim(),
      patchDirectory: 'patches',
    };
  const chromiumBase = pin.commit;
  assert(/^[0-9a-f]{40}$/u.test(chromiumBase), 'Chromium pin is invalid');
  const patches = android ? null : realpathSync(resolve(browserRoot, pin.patchDirectory));
  assert(android || pathIsInside(browserRoot, patches), 'patch directory must be inside apps/browser');
  const v8Source = realpathSync(join(chromiumSrc, 'v8'));
  const v8Base = run('git', ['rev-parse', `${chromiumBase}:v8`], chromiumSrc);
  assert(/^[0-9a-f]{40}$/u.test(v8Base), 'pinned Chromium commit has no V8 gitlink');
  const gnPath = gnToolPath(chromiumSrc, identityTarget);
  const releaseArgsPath = join(browserRoot, 'args', android ? 'aegis-android.gn' : 'aegis-release.gn');
  const androidTemplatePath = 'apps/browser/args/aegis-android.gn';
  const releaseArgs = android
    ? runWithInput('git', ['show', `${product.sha}:${androidTemplatePath}`], repoRoot)
    : readFileSync(releaseArgsPath, 'utf8');
  const canonicalArgs = expectedGnArgs(gnPath, releaseArgs, identityTarget, resolvedOutDir);
  let overlay = null;
  if (!android) {
    const repository = treeEvidence(join(browserRoot, 'overlay'));
    const applied = mappedTreeEvidence(join(browserRoot, 'overlay'), chromiumSrc);
    assert(
      canonical(repository) === canonical(applied),
      'Chromium checkout does not exactly contain the repository overlay',
    );
    overlay = {repository, applied, exactCheckoutMatch: true};
  }
  // Android's verifier distinguishes omitted platform dependencies from dirty checkouts.
  const verifiedStatus = androidVerification ? '' : undefined;
  const chromium = gitIdentity(chromiumSrc, true, ['v8'], verifiedStatus);
  const v8 = gitIdentity(v8Source, true, [], verifiedStatus);
  if (androidVerification) {
    const sourceChecked = androidSourceBaseline
      ? androidVerification.sourceVerified === false && androidVerification.sourceMatchesBaseline === true
      : androidVerification.sourceVerified === true;
    assert(sourceChecked && androidVerification.productCommit === product.sha &&
      androidVerification.sourceHead === chromium.sha &&
      androidVerification.chromiumTree === chromium.tree && androidVerification.v8Tree === v8.tree &&
      androidVerification.v8Head === v8.sha && /^[0-9a-f]{64}$/u.test(androidVerification.dependenciesSha256),
    'Android source changed during the exact-tree verification');
  }
  const source = {
    root: product,
    chromium,
    v8: {
      base: v8Base,
      checkout: v8,
      patches: android ? {method: 'exact-tree-replay', tree: v8.tree}
        : collectPatchEvidence(v8Source, v8Base, join(patches, 'v8'), 'V8'),
    },
    chromiumBase,
    chromiumVersion: pin.version,
    patches: android ? {method: 'exact-tree-replay', tree: chromium.tree}
      : collectPatchEvidence(chromiumSrc, chromiumBase, patches),
    overlay,
    releaseArgsTemplate: android ? {
      mode: parseInt(run('git', ['ls-tree', product.sha, '--', androidTemplatePath], repoRoot).split(' ')[0], 8) & 0o7777,
      sizeBytes: Buffer.byteLength(releaseArgs),
      sha256: sha256Buffer(releaseArgs),
    } : fileEvidence(releaseArgsPath),
    buildDrivers: buildDriverEvidence(identityTarget, product.sha),
  };
  if (androidVerification) {
    source.dependenciesSha256 = androidVerification.dependenciesSha256;
    source.syncHostCpu = androidVerification.syncHostCpu;
  }
  const host = {
    platform: process.platform,
    architecture: process.arch,
    osRelease: osRelease(),
    node: process.version,
  };
  if (androidVerification) {
    host.nodeArchitecture = process.arch;
    host.platform = androidVerification.producerHost.platform;
    host.architecture = androidVerification.producerHost.architecture;
  }
  const build = {
    target: identityTarget === 'android' ? 'chrome_public_apk' : 'chrome',
    outDir: relative(chromiumSrc, resolvedOutDir).split(sep).join('/'),
    expectedGnArgsSha256: sha256Buffer(canonicalArgs),
    host: (android && androidProducerHost) || host,
    toolchain: {
      git: run('git', ['--version'], repoRoot),
      clang: toolIdentity(
        'Chromium clang',
        join(chromiumSrc, 'third_party/llvm-build/Release+Asserts/bin/clang'),
      ),
      lld: linkerIdentity(join(chromiumSrc, 'third_party/llvm-build/Release+Asserts')),
      gn: toolIdentity(
        'Chromium GN',
        gnPath,
      ),
      ninja: toolIdentity(
        'Chromium Ninja',
        join(chromiumSrc, 'third_party/ninja/ninja'),
      ),
    },
  };
  if (android) {
    const profile = androidProfileForOutput(resolvedOutDir);
    if (profile !== 'default') {
      build.androidProfile = profile;
      build.targets = ['chrome_public_apk', 'aegis_access_options_test_apk'];
    }
  }
  return {
    source,
    build,
    inputSha256: sha256Buffer(canonical({source, build})),
  };
}

function buildLogEvidence(outDir) {
  const path = join(realpathSync(outDir), '.ninja_log');
  return existsSync(path) ? fileEvidence(path) : null;
}

function androidNinjaManifestEvidence(outDir) {
  const pending = ['build.ninja'];
  const manifests = new Map();
  while (pending.length > 0) {
    const name = pending.pop();
    const path = resolve(outDir, name);
    assert(!isAbsolute(name) && pathIsInside(outDir, path) && realpathSync(path) === path,
      `Android Ninja manifest must be a real file inside the output directory: ${name}`);
    const key = relative(outDir, path);
    if (manifests.has(key)) {
      continue;
    }
    const entry = lstatSync(path);
    assert(entry.isFile(), `expected regular Ninja manifest: ${path}`);
    const bytes = readStableFile(path);
    manifests.set(key, {mode: entry.mode & 0o7777, sha256: sha256Buffer(bytes)});
    const contents = bytes.toString('utf8')
      .replace(/^[ \t]*#[^\r\n]*/gmu, '')
      .replace(/(\$\$)|\$\r?\n[ \t]*/gu, (_, dollars) => dollars ?? '');
    for (const [, directive] of contents.matchAll(/^(?:include|subninja)[ \t]+([^\r\n]*)/gmu)) {
      // GN emits paths relative to Ninja's output directory. Its filenames may use Ninja escapes.
      const literal = /^(?<name>(?:\$\$|\$ |\$:|[^ \t$:#])+)(?:[ \t]*(?:#.*)?)$/u.exec(directive);
      assert(literal, `unsupported Android Ninja include in ${key}: ${directive}`);
      pending.push(literal.groups.name.replace(/\$([ $:])/gu, '$1'));
    }
  }
  return {fileCount: manifests.size, sha256: sha256Buffer(canonical(Object.fromEntries(manifests)))};
}

function collectBuildGraphSnapshot(outDir, androidProducerHost, expectedProductCommit, androidSourceBaseline, verifiedAndroidSource) {
  const input = collectSourceSnapshot(outDir, androidProducerHost, expectedProductCommit, androidSourceBaseline, verifiedAndroidSource);
  const resolvedOutDir = realpathSync(outDir);
  const chromiumSrc = configuredChromiumSource();
  const gnArgsPath = join(resolvedOutDir, 'args.gn');
  const buildNinjaPath = join(resolvedOutDir, 'build.ninja');
  assert(existsSync(gnArgsPath), `missing GN args: ${gnArgsPath}`);
  assert(existsSync(buildNinjaPath), `missing build graph: ${buildNinjaPath}`);
  const gnArgs = readFileSync(gnArgsPath, 'utf8');
  const android = input.build.target === 'chrome_public_apk';
  const gnPath = gnToolPath(chromiumSrc, android ? 'android' : 'desktop');
  const normalized = verifyGnArgs(gnPath, gnArgs, input.build.expectedGnArgsSha256);
  if (android) {
    run('bash', [join(scriptDir, 'android-build-profile.sh'), '--verify', resolvedOutDir,
      input.build.androidProfile ?? 'default', gnPath], chromiumSrc);
  }
  const graph = {
    gnArgsSha256: sha256Buffer(gnArgs),
    normalizedGnArgsSha256: input.build.expectedGnArgsSha256,
    expectedGnArgsMatch: true,
    isComponentBuild: /(?:^|\n)\s*is_component_build\s*=\s*true\s*(?:\n|$)/u.test(
      normalized,
    ),
    buildNinja: fileEvidence(buildNinjaPath),
  };
  if (android) {
    graph.ninjaManifests = androidNinjaManifestEvidence(resolvedOutDir);
  }
  return {
    ...input,
    graph,
    graphSha256: sha256Buffer(
      canonical({inputSha256: input.inputSha256, graph}),
    ),
  };
}

function artifactEvidence(artifactRoot, path) {
  const absolutePath = realpathSync(path);
  const relativePath = safeRelativePath(artifactRoot, absolutePath);
  const entry = lstatSync(absolutePath);
  const evidence = entry.isDirectory()
    ? treeEvidence(absolutePath)
    : entry.isFile()
      ? {kind: 'file', ...fileEvidence(absolutePath)}
      : fail(`artifact is not a file or directory: ${absolutePath}`);
  const result = {name: basename(absolutePath), relativePath, ...evidence};
  if (entry.isDirectory() && basename(absolutePath).endsWith('.app')) {
    const executableName = macAppExecutableNameSync(absolutePath);
    const criticalFiles = [
      'Contents/Info.plist',
      relative(absolutePath, macAppExecutablePath(absolutePath, executableName)),
      relative(
        absolutePath,
        macAppFrameworkExecutablePath(absolutePath, executableName),
      ),
    ];
    result.criticalFiles = criticalFiles.map((name) => ({
      name,
      ...fileEvidence(join(absolutePath, ...name.split('/'))),
    }));
  }
  return result;
}

function sealDocument(value) {
  const document = structuredClone(value);
  document.payloadSha256 = sha256Buffer(canonical(document));
  return document;
}

function validateSealedDocument(document) {
  assert(document && typeof document === 'object', 'manifest must be an object');
  assert(
    typeof document.payloadSha256 === 'string' &&
      /^[0-9a-f]{64}$/u.test(document.payloadSha256),
    'manifest payloadSha256 is invalid',
  );
  const payloadSha256 = document.payloadSha256;
  const payload = structuredClone(document);
  delete payload.payloadSha256;
  assert(
    sha256Buffer(canonical(payload)) === payloadSha256,
    'manifest payload digest mismatch',
  );
}

function atomicPublish(path, content, replaceExisting) {
  mkdirSync(dirname(path), {recursive: true});
  const temporary = join(
    dirname(path),
    `.${basename(path)}.${process.pid}.${randomUUID()}.tmp`,
  );
  writeFileSync(temporary, content, {encoding: 'utf8', flag: 'wx', mode: 0o644});
  try {
    if (replaceExisting) {
      renameSync(temporary, path);
    } else {
      linkSync(temporary, path);
      unlinkSync(temporary);
    }
  } catch (error) {
    rmSync(temporary, {force: true});
    if (!replaceExisting && existsSync(path)) {
      fail(`refusing to overwrite existing identity file: ${path}`);
    }
    throw error;
  }
}

function writeDocument(path, value, replaceExisting) {
  const document = sealDocument(value);
  const bytes = `${JSON.stringify(document, null, 2)}\n`;
  const fileSha256 = sha256Buffer(bytes);
  const sidecarPath = `${path}.sha256`;
  if (!replaceExisting) {
    assert(!existsSync(path), `refusing to overwrite existing identity file: ${path}`);
    assert(
      !existsSync(sidecarPath),
      `refusing to overwrite existing identity sidecar: ${sidecarPath}`,
    );
  }
  atomicPublish(path, bytes, replaceExisting);
  atomicPublish(
    sidecarPath,
    `${fileSha256}  ${basename(path)}\n`,
    replaceExisting,
  );
  return {document, fileSha256, sidecarPath};
}

function readDocument(path, expectedSha256 = null) {
  const absolutePath = realpathSync(path);
  const before = statSync(absolutePath);
  const bytes = readFileSync(absolutePath);
  const after = statSync(absolutePath);
  assert(
    before.ino === after.ino &&
      before.size === after.size &&
      before.mtimeMs === after.mtimeMs,
    `manifest changed while reading: ${absolutePath}`,
  );
  const fileSha256 = sha256Buffer(bytes);
  if (expectedSha256) {
    assert(fileSha256 === expectedSha256, 'manifest pinned SHA-256 mismatch');
  }
  const sidecar = readFileSync(`${absolutePath}.sha256`, 'utf8').trim();
  const sidecarMatch = sidecar.match(/^([0-9a-f]{64})\s{2}([^/]+)$/u);
  assert(sidecarMatch, 'manifest sidecar format is invalid');
  assert(sidecarMatch[1] === fileSha256, 'manifest sidecar SHA-256 mismatch');
  assert(sidecarMatch[2] === basename(absolutePath), 'manifest sidecar name mismatch');
  let document;
  try {
    document = JSON.parse(bytes.toString('utf8'));
  } catch (error) {
    fail(`manifest JSON is invalid: ${error.message}`);
  }
  validateSealedDocument(document);
  return {path: absolutePath, fileSha256, document};
}

function nextValue(argv, index, option) {
  const value = argv[index + 1];
  assert(value && !value.startsWith('--'), `${option} is missing a value`);
  return value;
}

function parseArgs(argv) {
  const parsed = {
    allowDirty: false,
    artifacts: [],
    phase: 'snapshot',
    replace: false,
    selfTest: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === '--phase') {
      parsed.phase = nextValue(argv, index, arg);
      index += 1;
    } else if (arg === '--artifact') {
      parsed.artifacts.push(resolve(nextValue(argv, index, arg)));
      index += 1;
    } else if (arg === '--output') {
      parsed.output = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--input') {
      parsed.input = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--manifest') {
      parsed.manifest = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--parent-manifest') {
      parsed.parentManifest = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--parent-manifest-sha256') {
      parsed.parentManifestSha256 = nextValue(argv, index, arg);
      index += 1;
    } else if (arg === '--expected-sha256') {
      parsed.expectedSha256 = nextValue(argv, index, arg);
      index += 1;
    } else if (arg === '--product-commit') {
      parsed.productCommit = nextValue(argv, index, arg);
      assert(/^[0-9a-f]{40}$/u.test(parsed.productCommit), '--product-commit must be a full SHA');
      index += 1;
    } else if (arg === '--android-source-baseline') {
      parsed.androidSourceBaseline = nextValue(argv, index, arg);
      index += 1;
    } else if (arg === '--out-dir') {
      parsed.outDir = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--artifact-root') {
      parsed.artifactRoot = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--lock') {
      parsed.lock = resolve(nextValue(argv, index, arg));
      index += 1;
    } else if (arg === '--allow-dirty') {
      parsed.allowDirty = true;
    } else if (arg === '--replace') {
      parsed.replace = true;
    } else if (arg === '--self-test') {
      parsed.selfTest = true;
    } else {
      fail(`unknown argument: ${arg}`);
    }
  }
  if (parsed.expectedSha256) {
    assert(
      /^[0-9a-f]{64}$/u.test(parsed.expectedSha256),
      '--expected-sha256 must be 64 lowercase hexadecimal characters',
    );
  }
  assert(!parsed.androidSourceBaseline ||
    (parsed.phase === 'begin' && parsed.productCommit && process.env.AEGIS_IDENTITY_TARGET === 'android'),
  '--android-source-baseline is only available for an Android build input');
  assert(
    Boolean(parsed.parentManifest) === Boolean(parsed.parentManifestSha256),
    '--parent-manifest and --parent-manifest-sha256 must be provided together',
  );
  if (parsed.parentManifestSha256) {
    assert(
      /^[0-9a-f]{64}$/u.test(parsed.parentManifestSha256),
      '--parent-manifest-sha256 must be 64 lowercase hexadecimal characters',
    );
  }
  return parsed;
}

function qualificationFor(snapshot, allowDirty) {
  const dirty =
    snapshot.source.root.dirty ||
    snapshot.source.chromium.dirty ||
    snapshot.source.v8.checkout.dirty;
  if (dirty && !allowDirty) {
    fail(
      `refusing dirty source (root=${snapshot.source.root.dirty}, ` +
        `chromium=${snapshot.source.chromium.dirty}, ` +
        `v8=${snapshot.source.v8.checkout.dirty}); pass --allow-dirty only ` +
        'for a diagnostic-only build',
    );
  }
  return dirty ? 'diagnostic-only' : 'candidate';
}

function ensureUniqueArtifacts(artifacts) {
  const names = new Set();
  const paths = new Set();
  for (const artifact of artifacts) {
    assert(!names.has(artifact.name), `duplicate artifact name: ${artifact.name}`);
    assert(
      !paths.has(artifact.relativePath),
      `duplicate artifact path: ${artifact.relativePath}`,
    );
    names.add(artifact.name);
    paths.add(artifact.relativePath);
  }
}

function beginBuild(args) {
  assert(
    args.output && args.outDir && args.lock && args.artifacts.length > 0,
    'begin requires --output, --out-dir, --lock and --artifact',
  );
  const lockEntry = lstatSync(args.lock);
  assert(lockEntry.isDirectory(), `build lock is not a directory: ${args.lock}`);
  const lockPath = safeRelativePath(args.outDir, args.lock);
  const expectedArtifacts = args.artifacts.map((path) =>
    expectedArtifactPath(args.outDir, path),
  );
  assert(
    new Set(expectedArtifacts).size === expectedArtifacts.length,
    'duplicate expected artifact path',
  );
  const snapshot = collectBuildGraphSnapshot(args.outDir, undefined, args.productCommit, args.androidSourceBaseline);
  const qualification = qualificationFor(snapshot, args.allowDirty);
  const startedAtEpochMs = Date.now();
  const buildLogBefore = buildLogEvidence(args.outDir);
  const result = writeDocument(
    args.output,
    {
      schemaVersion: 3,
      kind: 'aegis-build-input',
      phase: 'begin',
      manifestId: randomUUID(),
      generatedAt: new Date().toISOString(),
      startedAtEpochMs,
      releaseBoundary,
      qualification,
      source: snapshot.source,
      build: {...snapshot.build, ...snapshot.graph},
      expectedArtifacts,
      binding: {
        inputSha256: snapshot.inputSha256,
        graphSha256: snapshot.graphSha256,
        ...(args.androidSourceBaseline ? {sourceVerification: 'baseline-comparison'} : {}),
        artifactAbsentAtBegin: true,
        buildLogBefore,
        lockPath,
        trustLevel: 'cooperative-local-workflow',
        trustedBuildAttestation: false,
      },
    },
    args.replace,
  );
  return {
    operation: 'begin',
    path: realpathSync(args.output),
    sha256: result.fileSha256,
    qualification,
    inputSha256: snapshot.inputSha256,
    graphSha256: snapshot.graphSha256,
    expectedArtifacts,
  };
}

function finalizeBuild(args) {
  assert(
    args.input &&
      args.output &&
      args.outDir &&
      args.lock &&
      args.artifacts.length > 0,
    'finalize requires --input, --output, --out-dir, --lock and --artifact',
  );
  assert(lstatSync(args.lock).isDirectory(), `build lock is not a directory: ${args.lock}`);
  const begin = readDocument(args.input);
  assert(begin.document.schemaVersion === 3, 'unsupported build input schema');
  assert(begin.document.kind === 'aegis-build-input', 'input is not a build input');
  assert(begin.document.phase === 'begin', 'input phase is not begin');
  assert(
    begin.document.releaseBoundary === releaseBoundary,
    'build input release boundary mismatch',
  );
  assert(
    safeRelativePath(args.outDir, args.lock) === begin.document.binding.lockPath,
    'build lock does not match begin phase',
  );
  // Finalized Android identities always independently replay the committed patches.
  const current = collectBuildGraphSnapshot(args.outDir, undefined, args.productCommit);
  assert(
    current.inputSha256 === begin.document.binding.inputSha256,
    'build inputs changed after begin; refusing to bind the artifact',
  );
  assert(
    current.graphSha256 === begin.document.binding.graphSha256,
    'build graph changed after begin; refusing to bind the artifact',
  );
  const artifacts = args.artifacts.map((path) => artifactEvidence(args.outDir, path));
  ensureUniqueArtifacts(artifacts);
  assert(
    canonical(artifacts.map((entry) => entry.relativePath).sort()) ===
      canonical([...begin.document.expectedArtifacts].sort()),
    'final artifacts do not match the artifact set declared at begin',
  );
  for (const path of args.artifacts) {
    const entry = lstatSync(path);
    assert(
      entry.ctimeMs >= begin.document.startedAtEpochMs - 1_000,
      `artifact was not created during this build attempt: ${path}`,
    );
  }
  const buildLogAfter = buildLogEvidence(args.outDir);
  assert(
    buildLogAfter !== null &&
      canonical(buildLogAfter) !== canonical(begin.document.binding.buildLogBefore),
    'build log did not change after begin; refusing construction observation',
  );
  const result = writeDocument(
    args.output,
    {
      schemaVersion: 3,
      kind: 'aegis-build-identity',
      phase: 'finalize',
      manifestId: begin.document.manifestId,
      generatedAt: new Date().toISOString(),
      releaseBoundary,
      qualification: begin.document.qualification,
      source: current.source,
      build: {...current.build, ...current.graph},
      artifacts,
      binding: {
        method: 'locked-two-phase-local-build-with-graph-and-artifact-tree-hash',
        beginManifestSha256: begin.fileSha256,
        enumeratedInputBeforeSha256: begin.document.binding.inputSha256,
        enumeratedInputAfterSha256: current.inputSha256,
        graphBeforeSha256: begin.document.binding.graphSha256,
        graphAfterSha256: current.graphSha256,
        enumeratedInputsUnchanged: true,
        graphUnchanged: true,
        artifactAbsentAtBegin: true,
        artifactAppearedAfterBegin: true,
        lockPath: begin.document.binding.lockPath,
        buildLogBefore: begin.document.binding.buildLogBefore,
        buildLogAfter,
        buildActivityObserved: true,
        trustLevel: 'cooperative-local-workflow',
        localWorkflowConstructionObserved: true,
        trustedBuildAttestation: false,
      },
    },
    args.replace,
  );
  return {
    operation: 'finalize',
    path: realpathSync(args.output),
    sha256: result.fileSha256,
    qualification: begin.document.qualification,
    localSourceArtifactBinding: true,
    trustLevel: 'cooperative-local-workflow',
    trustedBuildAttestation: false,
    artifacts: artifacts.map((entry) => ({
      relativePath: entry.relativePath,
      sha256: entry.sha256,
    })),
  };
}

function verifyFinalizedManifest(manifest) {
  assert(manifest.schemaVersion === 3, 'unsupported build manifest schema');
  assert(manifest.kind === 'aegis-build-identity', 'not a build identity');
  assert(manifest.phase === 'finalize', 'build identity is not finalized');
  assert(manifest.releaseBoundary === releaseBoundary, 'release boundary mismatch');
  assert(
    manifest.binding?.enumeratedInputsUnchanged === true &&
      manifest.binding.graphUnchanged === true &&
      manifest.binding.artifactAbsentAtBegin === true &&
      manifest.binding.artifactAppearedAfterBegin === true &&
      manifest.binding.buildActivityObserved === true &&
      Object.hasOwn(manifest.binding, 'buildLogBefore') &&
      manifest.binding.buildLogAfter !== null &&
      canonical(manifest.binding.buildLogBefore) !==
        canonical(manifest.binding.buildLogAfter) &&
      manifest.binding.localWorkflowConstructionObserved === true &&
      manifest.binding.trustedBuildAttestation === false &&
      manifest.binding.enumeratedInputBeforeSha256 ===
        manifest.binding.enumeratedInputAfterSha256 &&
      manifest.binding.graphBeforeSha256 === manifest.binding.graphAfterSha256,
    'manifest does not contain a complete local two-phase construction record',
  );
}

function verifyManifestInputs(manifest, current) {
  assert(
    current.inputSha256 === manifest.binding.enumeratedInputAfterSha256,
    'current build inputs do not match the finalized manifest',
  );
  assert(
    current.graphSha256 === manifest.binding.graphAfterSha256,
    'current build graph does not match the finalized manifest',
  );
  assert(canonical(current.source) === canonical(manifest.source), 'source evidence mismatch');
  assert(
    canonical({...current.build, ...current.graph}) === canonical(manifest.build),
    'build evidence mismatch',
  );
}

function verifyBuild(args, verifiedAndroidSource) {
  assert(
    args.manifest && args.outDir && args.artifacts.length > 0,
    'verify requires --manifest, --out-dir and --artifact',
  );
  const loaded = readDocument(args.manifest, args.expectedSha256);
  const manifest = loaded.document;
  verifyFinalizedManifest(manifest);
  const current = collectBuildGraphSnapshot(args.outDir,
    manifest.build.target === 'chrome_public_apk' ? manifest.build.host : undefined, args.productCommit, undefined, verifiedAndroidSource);
  verifyManifestInputs(manifest, current);
  const artifacts = args.artifacts.map((path) => artifactEvidence(args.outDir, path));
  ensureUniqueArtifacts(artifacts);
  assert(
    artifacts.length === manifest.artifacts?.length,
    'explicit artifact set does not match manifest artifact count',
  );
  for (const actual of artifacts) {
    const matches = manifest.artifacts.filter(
      (expected) => expected.relativePath === actual.relativePath,
    );
    assert(matches.length === 1, `artifact is not uniquely bound: ${actual.relativePath}`);
    assert(
      canonical(matches[0]) === canonical(actual),
      `artifact evidence mismatch: ${actual.relativePath}`,
    );
  }
  const formalRelease =
    manifest.build.outDir === 'out/AegisRelease' &&
    manifest.build.target === 'chrome' &&
    manifest.build.isComponentBuild === false;
  const localCandidate =
    manifest.qualification === 'candidate' &&
    manifest.source.root.dirty === false &&
    manifest.source.chromium.dirty === false &&
    manifest.source.v8.checkout.dirty === false;
  return {
    schemaVersion: 1,
    kind: 'aegis-build-identity-verification',
    verified: true,
    releaseBoundary: manifest.releaseBoundary,
    qualification: manifest.qualification,
    localCandidate: localCandidate && formalRelease,
    releaseCandidate: false,
    trustLevel: manifest.binding.trustLevel,
    trustedBuildAttestation: false,
    manifest: {
      path: loaded.path,
      sha256: loaded.fileSha256,
      expectedSha256: args.expectedSha256 ?? null,
      manifestId: manifest.manifestId,
      payloadSha256: manifest.payloadSha256,
    },
    source: {
      root: manifest.source.root,
      chromium: manifest.source.chromium,
      v8: manifest.source.v8,
      inputSha256: current.inputSha256,
      ...(manifest.build.target === 'chrome_public_apk' ? {sourceSha256: sha256Buffer(canonical(current.source))} : {}),
    },
    build: {
      target: manifest.build.target,
      outDir: manifest.build.outDir,
      gnArgsSha256: manifest.build.gnArgsSha256,
      isComponentBuild: manifest.build.isComponentBuild,
      formalRelease,
    },
    artifacts: artifacts.map((entry) => ({
      name: entry.name,
      relativePath: entry.relativePath,
      kind: entry.kind,
      sha256: entry.sha256,
    })),
    checks: {
      pinnedManifestDigest: Boolean(args.expectedSha256),
      sidecarDigest: true,
      payloadDigest: true,
      enumeratedInputsBeforeAfterUnchanged: true,
      buildGraphBeforeAfterUnchanged: true,
      currentSourceMatches: true,
      currentBuildGraphMatches: true,
      artifactTreeMatches: true,
      patchLineageMatches:
        isVerifiedPatchLineage(manifest.source.patches.lineage) &&
        isVerifiedPatchLineage(manifest.source.v8.patches.lineage),
      overlayMatches: manifest.source.overlay?.exactCheckoutMatch === true,
      gnArgsMatch: manifest.build.expectedGnArgsMatch === true,
      localWorkflowConstructionObserved: true,
      trustedBuildAttestation: false,
      rootCheckoutClean: manifest.source.root.dirty === false,
      chromiumCheckoutClean: manifest.source.chromium.dirty === false,
      v8CheckoutClean: manifest.source.v8.checkout.dirty === false,
    },
  };
}

async function verifyAndroidAcceptanceSet(channel) {
  assert(internalAndroidOutputs.has(channel), 'Android acceptance set requires alpha or debug');
  const src = configuredChromiumSource();
  const root = process.env.CHROMIUM_ROOT ? realpathSync(process.env.CHROMIUM_ROOT) : dirname(src);
  const lock = join(root, '.aegis-ci-lock');
  const signals = {SIGHUP: 129, SIGINT: 130, SIGTERM: 143};
  let child;
  let cancelled;
  let locked = false;
  const owner = randomUUID();
  const ownerFile = join(lock, 'verify-set.owner');
  function cancel(signal) {
    if (cancelled) return;
    cancelled = signal;
    child?.kill(signal);
  }
  for (const signal of Object.keys(signals)) process.on(signal, cancel);
  try {
    mkdirSync(lock);
    locked = true;
    writeFileSync(ownerFile, owner, {flag: 'wx', mode: 0o600});
    // The native supervisor waits for the verifier and any Git or GN descendants.
    // Buffer its report until both verification and cancellation handling finish.
    const supervisor = run('git', ['show', 'HEAD:apps/browser/scripts/build_processes.py'], repoRoot);
    child = spawn('python3', ['-B', '-c', supervisor, '--lock-source', src, process.execPath,
      scriptPath, '--android-set-profiles', channel], {
      env: {...process.env, AEGIS_IDENTITY_TARGET: 'android', AEGIS_ANDROID_SET_OWNER: owner},
      stdio: ['ignore', 'pipe', 'inherit'],
    });
    const chunks = [];
    child.stdout.on('data', (chunk) => chunks.push(chunk));
    const [code, signal] = await once(child, 'close');
    if (cancelled) {
      process.exitCode = signals[cancelled];
      return;
    }
    assert(code === 0, `Android profile verification failed (${signal || code})`);
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch (error) {
    if (!locked && error.code === 'EEXIST') fail(`Another Chromium operation holds ${lock}`);
    throw error;
  } finally {
    if (locked) {
      rmSync(ownerFile, {force: true});
      rmdirSync(lock);
    }
    for (const signal of Object.keys(signals)) process.off(signal, cancel);
  }
}

function verifyLockedAndroidSet(src, channel) {
  const productCommit = run('git', ['rev-parse', 'HEAD'], repoRoot);
  const verifiedAndroidSource = verifyAndroidSource(src, productCommit);
  const reports = [];
  for (const [profile, output, names] of [
    ['default', 'AegisAndroid', ['ChromePublic.apk']],
    [`internal-${channel}`, internalAndroidOutputs.get(channel), ['ChromePublic.apk', 'AegisAccessOptionsTest.apk', 'ChromiumNetTestSupport.apk']],
  ]) {
    const outDir = join(src, 'out', output);
    const manifest = join(outDir, '.aegis', 'build-manifest.json');
    const artifacts = names.map((name) => join(outDir, 'apks', name));
    for (const path of [manifest, ...artifacts]) {
      assert(realpathSync(path) === path, `Android acceptance path is redirected: ${path}`);
    }
    const report = verifyBuild({outDir, manifest, artifacts, productCommit}, verifiedAndroidSource);
    assert(report.qualification === 'candidate' && report.checks.rootCheckoutClean &&
      report.checks.chromiumCheckoutClean && report.checks.v8CheckoutClean,
    `Android acceptance requires a clean candidate manifest for ${profile}`);
    reports.push({profile, sourceSha256: report.source.sourceSha256, manifestSha256: report.manifest.sha256, artifacts: report.artifacts});
  }
  assert(reports[0].sourceSha256 === reports[1].sourceSha256, 'Android builds used different source inputs');
  assert(run('git', ['rev-parse', 'HEAD'], repoRoot) === productCommit, 'Android producer changed during verification');
  return {productCommit, profiles: reports};
}

function snapshotArtifacts(args) {
  assert(
    args.output && args.outDir && args.artifacts.length > 0,
    'snapshot requires --output, --out-dir and --artifact',
  );
  const parent = args.parentManifest ? readDocument(args.parentManifest, args.parentManifestSha256) : null;
  if (parent) {
    assert(
      parent.document.schemaVersion === 3 &&
        parent.document.kind === 'aegis-build-identity' &&
        parent.document.phase === 'finalize',
      'parent manifest is not a finalized schema v3 build identity',
    );
  }
  const snapshot = collectBuildGraphSnapshot(args.outDir,
    parent?.document.build.target === 'chrome_public_apk' ? parent.document.build.host : undefined);
  qualificationFor(snapshot, args.allowDirty);
  const artifactRoot = args.artifactRoot ?? args.outDir;
  const artifacts = args.artifacts.map((path) => artifactEvidence(artifactRoot, path));
  ensureUniqueArtifacts(artifacts);
  let parentBuild = null;
  if (parent) {
    if (snapshot.build.target === 'chrome_public_apk' || parent.document.build.target === 'chrome_public_apk') {
      verifyFinalizedManifest(parent.document);
      assert(snapshot.inputSha256 === parent.document.binding.enumeratedInputAfterSha256 &&
        snapshot.graphSha256 === parent.document.binding.graphAfterSha256,
      'source or generated inputs changed while staging the default APK');
      verifyManifestInputs(parent.document, snapshot);
      const original = parent.document.artifacts?.[0];
      const liveApk = artifactEvidence(args.outDir, join(args.outDir, 'apks', 'ChromePublic.apk'));
      assert(parent.document.artifacts?.length === 1 && original?.kind === 'file' &&
        canonical(original) === canonical(liveApk) &&
        artifacts.every((artifact) => artifact.kind === 'file' && artifact.sha256 === original.sha256),
      'staged APK bytes do not match the successful default build');
    }
    parentBuild = {
      path: parent.path,
      sha256: parent.fileSha256,
      manifestId: parent.document.manifestId,
      sourceArtifactSha256: parent.document.artifacts?.[0]?.sha256 ?? null,
      transform: parent.document.build.target === 'chrome_public_apk'
        ? 'local-apk-copy'
        : 'local-copy-plist-and-sign-post-processing',
    };
  }
  const result = writeDocument(
    args.output,
    {
      schemaVersion: 3,
      kind: 'aegis-artifact-snapshot',
      phase: 'snapshot',
      manifestId: randomUUID(),
      generatedAt: new Date().toISOString(),
      releaseBoundary,
      qualification: 'diagnostic-only',
      source: snapshot.source,
      build: {...snapshot.build, ...snapshot.graph},
      artifactRoot: basename(realpathSync(artifactRoot)),
      parentBuild,
      artifacts,
      binding: {
        method: 'post-hoc-snapshot-only',
        sourceArtifactBinding: false,
        trustLevel: 'post-hoc-local-snapshot',
        trustedBuildAttestation: false,
        reason: 'No build-begin input freeze was supplied.',
      },
    },
    args.replace,
  );
  return {
    operation: 'snapshot',
    path: realpathSync(args.output),
    sha256: result.fileSha256,
    qualification: 'diagnostic-only',
    sourceArtifactBinding: false,
  };
}

function runSelfTest() {
  const root = mkdtempSync(join(tmpdir(), 'aegis-build-identity-test-'));
  const tests = [];
  const record = (name, callback) => {
    try {
      callback();
      tests.push({name, passed: true});
    } catch (error) {
      tests.push({name, passed: false, error: error.message});
    }
  };
  try {
    record('链接器入口名保留，真实二进制变化可被检测', () => {
      const directory = join(root, 'linker');
      mkdirSync(join(directory, 'bin'), {recursive: true});
      const executable = process.platform === 'darwin' ? 'ld64.lld' :
        process.platform === 'win32' ? 'lld-link.exe' : 'ld.lld';
      const binary = join(directory, 'bin', 'lld');
      const source = `#!/bin/sh\ncase "$0" in *${executable}) echo 'LLD test';; *) exit 2;; esac\n`;
      writeFileSync(binary, source, {mode: 0o755});
      symlinkSync('lld', join(directory, 'bin', executable));
      const before = linkerIdentity(directory);
      writeFileSync(binary, source + '# 测试内容变化\n');
      assert(linkerIdentity(directory).sha256 !== before.sha256, 'linker tamper missed');
      writeFileSync(binary, source);
      assert(linkerIdentity(directory).sha256 === before.sha256, 'linker recovery failed');
    });
    record('链接器回补记录必须匹配链接器和编译器', () => {
      const directory = join(root, 'linker');
      const compiler = join(directory, 'bin', 'clang');
      writeFileSync(compiler, '合成编译器');
      const provenance = join(directory, 'aegis-lld-backport.json');
      const entry = {schemaVersion: 1, binarySha256: linkerIdentity(directory).sha256,
        compilerSha256: sha256File(compiler)};
      writeFileSync(provenance, JSON.stringify({...entry, binarySha256: 'wrong'}));
      let rejected = false;
      try { linkerIdentity(directory); } catch (error) { rejected = error instanceof IdentityError; }
      assert(rejected, 'wrong linker was accepted');
      writeFileSync(provenance, JSON.stringify({...entry, compilerSha256: 'wrong'}));
      rejected = false;
      try { linkerIdentity(directory); } catch (error) { rejected = error instanceof IdentityError; }
      assert(rejected, 'wrong compiler was accepted');
      writeFileSync(provenance, JSON.stringify(entry));
      assert(linkerIdentity(directory).backport.sha256 === sha256File(provenance),
        'backport recovery failed');
    });
    const tree = join(root, 'tree');
    mkdirSync(join(tree, 'nested'), {recursive: true});
    writeFileSync(join(tree, 'nested', 'value.txt'), 'alpha');
    symlinkSync('nested/value.txt', join(tree, 'value-link'));
    const original = treeEvidence(tree);
    record('目录树哈希具有确定性', () => {
      assert(canonical(treeEvidence(tree)) === canonical(original), 'tree hash drifted');
    });
    record('内容变化会改变目录树哈希', () => {
      writeFileSync(join(tree, 'nested', 'value.txt'), 'beta');
      assert(treeEvidence(tree).sha256 !== original.sha256, 'content tamper missed');
      writeFileSync(join(tree, 'nested', 'value.txt'), 'alpha');
    });
    record('权限变化会改变目录树哈希', () => {
      const path = join(tree, 'nested', 'value.txt');
      chmodSync(path, 0o744);
      assert(treeEvidence(tree).sha256 !== original.sha256, 'mode tamper missed');
      chmodSync(path, 0o644);
    });
    record('逃逸符号链接会被拒绝', () => {
      const path = join(tree, 'escape-link');
      symlinkSync('../outside', path);
      writeFileSync(join(root, 'outside'), 'outside');
      let rejected = false;
      try {
        treeEvidence(tree);
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      unlinkSync(path);
      assert(rejected, 'escaping symlink was accepted');
    });
    record('现有清单不会被静默覆盖', () => {
      const path = join(root, 'atomic.json');
      atomicPublish(path, 'first\n', false);
      let rejected = false;
      try {
        atomicPublish(path, 'second\n', false);
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      assert(rejected, 'existing file was overwritten');
      assert(readFileSync(path, 'utf8') === 'first\n', 'existing content changed');
    });
    record('payload 篡改会被拒绝', () => {
      const sealed = sealDocument({schemaVersion: 3, value: 'before'});
      sealed.value = 'after';
      let rejected = false;
      try {
        validateSealedDocument(sealed);
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      assert(rejected, 'payload tamper was accepted');
    });
    record('仅排除独立校验的 V8 gitlink 脏状态', () => {
      const repository = join(root, 'gitlink-status');
      mkdirSync(repository);
      run('git', ['init', '-q'], repository);
      run('git', ['config', 'user.name', 'Aegis Test'], repository);
      run('git', ['config', 'user.email', 'aegis@example.invalid'], repository);
      writeFileSync(join(repository, 'root.txt'), 'root\n');
      run('git', ['add', 'root.txt'], repository);
      run('git', ['commit', '-q', '-m', 'root'], repository);

      for (const path of ['v8', 'third_party/dependency']) {
        const checkout = join(repository, path);
        mkdirSync(checkout, {recursive: true});
        run('git', ['init', '-q'], checkout);
        run('git', ['config', 'user.name', 'Aegis Test'], checkout);
        run('git', ['config', 'user.email', 'aegis@example.invalid'], checkout);
        writeFileSync(join(checkout, 'value.txt'), 'clean\n');
        run('git', ['add', 'value.txt'], checkout);
        run('git', ['commit', '-q', '-m', 'base'], checkout);
        const sha = run('git', ['rev-parse', 'HEAD'], checkout);
        run(
          'git',
          ['update-index', '--add', '--cacheinfo', `160000,${sha},${path}`],
          repository,
        );
      }
      run('git', ['commit', '-q', '-m', 'gitlinks'], repository);
      run('git', ['config', 'diff.ignoreSubmodules', 'dirty'], repository);

      writeFileSync(join(repository, 'v8', 'value.txt'), 'dirty v8\n');
      writeFileSync(
        join(repository, 'third_party/dependency', '.DS_Store'),
        'local metadata\n',
      );
      assert(
        gitIdentity(repository, true, ['v8']).dirty === false,
        'V8-only dirt and untracked dependency metadata should be ignored',
      );
      writeFileSync(
        join(repository, 'third_party/dependency', 'untracked-header.h'),
        'build input\n',
      );
      assert(
        gitIdentity(repository, true, ['v8']).dirty === true,
        'untracked dependency source was hidden',
      );
      unlinkSync(join(repository, 'third_party/dependency', 'untracked-header.h'));
      writeFileSync(
        join(repository, 'third_party/dependency', 'value.txt'),
        'dirty dependency\n',
      );
      assert(
        gitIdentity(repository, true, ['v8']).dirty === true,
        'non-V8 gitlink dirt was hidden',
      );
    });
    record('artifact 路径穿越会被拒绝', () => {
      let rejected = false;
      try {
        safeRelativePath(tree, join(root, 'outside'));
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      assert(rejected, 'path traversal was accepted');
    });
    record('品牌 App 身份绑定使用 Info.plist 中的可执行文件名', () => {
      const app = join(root, 'Aegis Browser.app');
      const executableName = 'Aegis Browser';
      mkdirSync(join(app, 'Contents', 'MacOS'), {recursive: true});
      mkdirSync(
        join(
          app,
          'Contents',
          'Frameworks',
          `${executableName} Framework.framework`,
          'Versions',
          'Current',
        ),
        {recursive: true},
      );
      writeFileSync(
        join(app, 'Contents', 'Info.plist'),
        '<plist><dict><key>CFBundleExecutable</key>' +
          `<string>${executableName}</string></dict></plist>`,
      );
      writeFileSync(macAppExecutablePath(app, executableName), 'browser');
      writeFileSync(
        macAppFrameworkExecutablePath(app, executableName),
        'framework',
      );
      const evidence = artifactEvidence(root, app);
      assert(
        evidence.criticalFiles.some(
          (entry) => entry.name === 'Contents/MacOS/Aegis Browser',
        ),
        'branded executable was not bound',
      );
      assert(
        evidence.criticalFiles.some((entry) =>
          entry.name.endsWith('/Aegis Browser Framework'),
        ),
        'branded framework was not bound',
      );
    });
    record('artifact 父目录符号链接逃逸会被拒绝', () => {
      const artifactRoot = join(root, 'artifact-root');
      const outsideRoot = join(root, 'artifact-outside');
      mkdirSync(artifactRoot);
      mkdirSync(outsideRoot);
      writeFileSync(join(outsideRoot, 'payload.bin'), 'outside');
      symlinkSync(outsideRoot, join(artifactRoot, 'escaped-parent'));
      let rejected = false;
      try {
        safeRelativePath(
          artifactRoot,
          join(artifactRoot, 'escaped-parent', 'payload.bin'),
        );
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      assert(rejected, 'parent symlink escape was accepted');
    });
    record('overlay 父目录符号链接逃逸会被拒绝', () => {
      const overlay = join(root, 'mapped-overlay');
      const checkout = join(root, 'mapped-checkout');
      const outside = join(root, 'mapped-outside');
      mkdirSync(join(overlay, 'nested'), {recursive: true});
      mkdirSync(checkout);
      mkdirSync(outside);
      writeFileSync(join(overlay, 'nested', 'value.txt'), 'same');
      writeFileSync(join(outside, 'value.txt'), 'same');
      symlinkSync(outside, join(checkout, 'nested'));
      let rejected = false;
      try {
        mappedTreeEvidence(overlay, checkout);
      } catch (error) {
        rejected = error instanceof IdentityError;
      }
      assert(rejected, 'overlay parent symlink escape was accepted');
    });
  } finally {
    rmSync(root, {force: true, recursive: true});
  }
  return {
    schemaVersion: 1,
    kind: 'aegis-build-identity-self-test',
    passed: tests.every((entry) => entry.passed),
    tests,
  };
}

async function main() {
  if (process.env.CHROMIUM_ROOT) process.env.CHROMIUM_ROOT = resolve(process.env.CHROMIUM_ROOT);
  if (process.argv[2] === '--verify-android-set') {
    assert(process.argv.length === 4, 'verify-android-set requires exactly one channel');
    const report = await verifyAndroidAcceptanceSet(process.argv[3]);
    if (report) process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    return;
  }
  if (process.argv[2] === '--android-set-profiles') {
    const src = configuredChromiumSource();
    const root = process.env.CHROMIUM_ROOT || dirname(src);
    assert(process.env.AEGIS_IDENTITY_TARGET === 'android' && internalAndroidOutputs.has(process.argv[3]) &&
      process.env.AEGIS_ANDROID_SET_OWNER &&
      readFileSync(join(root, '.aegis-ci-lock', 'verify-set.owner'), 'utf8') === process.env.AEGIS_ANDROID_SET_OWNER,
    'Android profile verification requires its own checkout lock');
    process.stdout.write(JSON.stringify(verifyLockedAndroidSet(src, process.argv[3])));
    return;
  }
  if (process.argv[2] === '--verify-android-drivers') {
    const commit = process.argv[3] ?? '';
    assert(process.argv.length === 4 && /^[0-9a-f]{40}$/u.test(commit),
      'verify-android-drivers requires a full product commit SHA');
    buildDriverEvidence('android', commit);
    return;
  }
  const args = parseArgs(process.argv.slice(2));
  if (args.selfTest) {
    const report = runSelfTest();
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
    if (!report.passed) {
      process.exitCode = 1;
    }
    return;
  }
  const operation = {
    begin: beginBuild,
    finalize: finalizeBuild,
    verify: verifyBuild,
    snapshot: snapshotArtifacts,
  }[args.phase];
  assert(operation, `unsupported phase: ${args.phase}`);
  const result = operation(args);
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
}

try {
  await main();
} catch (error) {
  process.stderr.write(`build identity: ${error.message}\n`);
  process.exitCode = 1;
}
