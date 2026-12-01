# Pinned factory tool packages. No secrets, no mutable state: everything here is
# a fixed-source derivation. Update versions/hashes only through a reviewed change.
#
#   zeroshot : official release tarball (contains `zeroshot` + its `restic`
#              sidecar; the sidecar must sit beside the binary, on PATH, or be
#              named by ZEROSHOT_RESTIC). Linux builds are static musl, so there
#              is no loader/library patching to do.
#   pi       : the published @earendil-works/pi-coding-agent npm distribution,
#              installed with the vendored package-lock.json (locked deps) and
#              launched on a private Node runtime.
#   tools    : the factory wrapper plus its immutable resource bundle, rendered
#              to $out/share/factory and reached as $FACTORY_HOME.

{ pkgs, lib }:

let
  versions = {
    zeroshot = "17.5.0";
    pi = "1.7.0";
    tools = "0.1.0";
  };

  # Private Node runtime for Pi (>=22.19 required by pi's engines field).
  # Deliberately independent of any project's languages.javascript setting.
  piNode = pkgs.nodejs_24;

  # Release targets published by the-open-engine/zeroshot for v17.5.0.
  # Hashes are the upstream SHA256SUMS entries, verified at pin time.
  zeroshotRelease = {
    "aarch64-darwin" = {
      target = "aarch64-apple-darwin";
      sha256 = "7b965654f969d2869a5c2455bb8ea2a436e9aeb5644bf408eac5334c90005d4b";
    };
    "x86_64-darwin" = {
      target = "x86_64-apple-darwin";
      sha256 = "402ea71ef7dd4331b7126e6295663704cf67c1293016aabf837cc701409ce6b0";
    };
    "aarch64-linux" = {
      target = "aarch64-unknown-linux-musl";
      sha256 = "4c4a76e656b5f08af3696a1abd85c28696975e78a0e61ba1ab3a6fb3d88e7159";
    };
    "x86_64-linux" = {
      target = "x86_64-unknown-linux-musl";
      sha256 = "46daf74d86cb25f1470969ae093f58d2efa399067f358bc3721a6a611375f214";
    };
  };

  system = pkgs.stdenv.hostPlatform.system;
  zsTarget =
    zeroshotRelease.${system}
      or (throw "factory: no pinned zeroshot binary for ${system}; extend zeroshotRelease in nix/packages.nix");

  zeroshot = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "zeroshot";
    version = versions.zeroshot;

    src = pkgs.fetchurl {
      url = "https://github.com/the-open-engine/zeroshot/releases/download/v${finalAttrs.version}/zeroshot-v${finalAttrs.version}-${zsTarget.target}.tar.gz";
      inherit (zsTarget) sha256;
    };

    sourceRoot = ".";
    nativeBuildInputs = [ pkgs.makeBinaryWrapper ];

    installPhase = ''
      runHook preInstall
      # Keep the shipped pair together in libexec so the binary finds its
      # restic sidecar beside itself; expose only `zeroshot` on PATH.
      install -Dm755 ./zeroshot $out/libexec/zeroshot
      install -Dm755 ./restic   $out/libexec/restic
      mkdir -p $out/bin
      makeBinaryWrapper $out/libexec/zeroshot $out/bin/zeroshot \
        --set-default ZEROSHOT_RESTIC $out/libexec/restic
      runHook postInstall
    '';

    doInstallCheck = true;
    installCheckPhase = ''
      runHook preInstallCheck
      version="$($out/bin/zeroshot --version)"
      test "$version" = "zeroshot ${finalAttrs.version}"
      $out/libexec/restic version
      runHook postInstallCheck
    '';

    meta.mainProgram = "zeroshot";
  });

  piTarball = pkgs.fetchurl {
    url = "https://registry.npmjs.org/@earendil-works/pi-coding-agent/-/pi-coding-agent-${versions.pi}.tgz";
    hash = "sha512-opRelA1oqV/o+cByICMYU87oiHuICeCkghHMqsZsDwDz9F6qo8HFhoH4J/wZkr6tBeFor7ryOSwEmpZsusYrbA==";
  };

  # Source tree = published npm distribution (prebuilt dist/) + the vendored
  # lockfile at its root, so fetchNpmDeps and `npm ci` see one locked source.
  piSrc = pkgs.runCommand "pi-coding-agent-${versions.pi}-src" { } ''
    mkdir -p $out
    tar -xzf ${piTarball} -C $out --strip-components=1
    cp ${./pi-package-lock.json} $out/package-lock.json
  '';

  pi = pkgs.buildNpmPackage (finalAttrs: {
    pname = "pi-coding-agent";
    version = versions.pi;
    src = piSrc;
    nodejs = piNode;

    npmDepsHash = "sha256-23tOa7v6jXRQuCUxGFSc3rBjvMM91SPUwDUHKLvGehw=";

    # The tarball ships prebuilt dist/; no compile step.
    dontNpmBuild = true;
    # Native-looking deps (photon, quickjs-wasi) ship prebuilt artifacts; skip
    # lifecycle scripts rather than building them in the sandbox.
    npmFlags = [ "--ignore-scripts" ];

    nativeBuildInputs = [ pkgs.makeBinaryWrapper ];

    installPhase = ''
      runHook preInstall
      mkdir -p $out/lib/node_modules/@earendil-works $out/bin
      cp -R . "$out/lib/node_modules/@earendil-works/pi-coding-agent"
      makeBinaryWrapper ${piNode}/bin/node $out/bin/pi \
        --add-flags "$out/lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js" \
        --prefix PATH : ${
          lib.makeBinPath [
            pkgs.ripgrep
            pkgs.fd
          ]
        } \
        --set-default PI_SKIP_VERSION_CHECK 1 \
        --set-default PI_TELEMETRY 0
      runHook postInstall
    '';

    doInstallCheck = true;
    installCheckPhase = ''
      runHook preInstallCheck
      version="$(HOME=$TMPDIR $out/bin/pi --version)"
      test "$version" = "${finalAttrs.version}"
      runHook postInstallCheck
    '';

    meta.mainProgram = "pi";
  });

  tools = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "factory-tools";
    version = versions.tools;
    src = lib.fileset.toSource {
      root = ../.;
      fileset = lib.fileset.unions [
        ../README.md
        ../bin/factory
        ../bin/factory-git-credential
        ../docs
        (lib.fileset.fileFilter (file: file.hasExt "py") ../libexec)
        ../resources
        ../runtime
      ];
    };

    dontBuild = true;

    installPhase = ''
      runHook preInstall
      mkdir -p $out/bin $out/share/factory
      cp -R resources runtime docs libexec $out/share/factory/
      cp README.md $out/share/factory/README.md
      substitute bin/factory $out/bin/factory \
        --replace-fail "@FACTORY_HOME@" "$out/share/factory" \
        --replace-fail "@FACTORY_PYTHON@" "${pkgs.python314}/bin/python3"
      chmod 755 $out/bin/factory
      install -Dm755 bin/factory-git-credential $out/bin/factory-git-credential
      runHook postInstall
    '';

    doInstallCheck = true;
    installCheckPhase = ''
      runHook preInstallCheck
      test -x $out/bin/factory
      test -f $out/share/factory/runtime/pi.json.in
      test -f $out/share/factory/resources/extensions/common.ts
      test -f $out/share/factory/libexec/factory_job.py
      test -f $out/share/factory/libexec/factory_resources.py
      test -f $out/share/factory/libexec/factory_locks.py
      test -f $out/share/factory/libexec/factory_files.py
      test -f $out/share/factory/libexec/factory_status.py
      test -f $out/share/factory/libexec/factory_observation.py
      test -f $out/share/factory/libexec/factory_done.py
      # Run from outside the source tree; a missing job is an expected error.
      mkdir -p "$TMPDIR/override" "$TMPDIR/elsewhere"
      cp $out/share/factory/libexec/*.py "$TMPDIR/override/"
      (cd "$TMPDIR/elsewhere" && unset FACTORY_JOB_IMPL && HOME="$TMPDIR" \
        "$out/bin/factory" observe "$TMPDIR/no-such-job") >"$TMPDIR/worker.out" 2>&1 && exit 1
      grep -F 'is not a factory job directory' "$TMPDIR/worker.out" >/dev/null
      (cd "$TMPDIR/elsewhere" && HOME="$TMPDIR" FACTORY_JOB_IMPL="$TMPDIR/override/factory_job.py" \
        "$out/bin/factory" observe "$TMPDIR/no-such-job") >"$TMPDIR/worker.out" 2>&1 && exit 1
      grep -F 'is not a factory job directory' "$TMPDIR/worker.out" >/dev/null
      printf 'print("override-dispatched")\n' > "$TMPDIR/override/sentinel.py"
      (cd "$TMPDIR/elsewhere" && HOME="$TMPDIR" FACTORY_JOB_IMPL="$TMPDIR/override/sentinel.py" \
        "$out/bin/factory" observe "$TMPDIR/no-such-job") >"$TMPDIR/worker.out" 2>&1
      grep -qx 'override-dispatched' "$TMPDIR/worker.out"
      ${pkgs.jq}/bin/jq -e . $out/share/factory/runtime/pi.json.in >/dev/null
      runHook postInstallCheck
    '';

    meta.mainProgram = "factory";
  });

  # `gh` replacement for the factory profile: answers instance-wide API calls
  # (meta, graphql) that repo-scoped GitHub proxies cannot serve. The real gh
  # stays in the closure through the @REAL_GH@ reference. Give the shim
  # priority over a consuming project's ordinary gh only in profiles.factory.
  ghShim = lib.hiPrio (
    pkgs.runCommand "gh-repo-proxy-shim-${versions.tools}" { } ''
      mkdir -p $out/bin
      substitute ${../bin/gh-repo-proxy-shim} $out/bin/gh \
        --replace-fail "@REAL_GH@" "${pkgs.gh}/bin/gh"
      chmod 755 $out/bin/gh
    ''
  );

in
{
  inherit
    zeroshot
    pi
    tools
    ghShim
    versions
    piNode
    ;
}
