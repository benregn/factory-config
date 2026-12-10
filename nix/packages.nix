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
#   devin    : official CLI release archive, installed with its companion files.
#   devin-2api : pinned upstream binary for the unofficial Devin API adapter.
#   pi-devin : prebuilt, pinned npm extension in the factory resource bundle.
#   tools    : the factory wrapper plus its immutable resource bundle, rendered
#              to $out/share/factory and reached as $FACTORY_HOME.

{ pkgs, lib }:

let
  versions = {
    zeroshot = "17.6.2";
    pi = "1.8.0";
    devin = "3000.15.14";
    devin2api = "0.18.0";
    piDevin = "0.1.17";
    tools = "0.1.0";
  };

  # Private Node runtime for Pi (>=22.19 required by pi's engines field).
  # Deliberately independent of any project's languages.javascript setting.
  piNode = pkgs.nodejs_24;

  # Release targets published by the-open-engine/zeroshot for v17.6.2.
  # Hashes are the upstream SHA256SUMS entries, verified at pin time.
  zeroshotRelease = {
    "aarch64-darwin" = {
      target = "aarch64-apple-darwin";
      sha256 = "33a20ef4943d8f6bb83dc11ab2b4fbedf3cc6582dd8c264f787141411274509c";
    };
    "x86_64-darwin" = {
      target = "x86_64-apple-darwin";
      sha256 = "68f3ea8186259e0e6c341cd2947be0bb99cf60fce380e054bb8e89a5e2a32666";
    };
    "aarch64-linux" = {
      target = "aarch64-unknown-linux-musl";
      sha256 = "89e1808bdbc65555970b56d9bf90f3c7213b239eac58faa851845c203c08a19d";
    };
    "x86_64-linux" = {
      target = "x86_64-unknown-linux-musl";
      sha256 = "f8794a75056f99f25828e24fa7a6aa3bc0239d2c67a1b29a15c129b86107c707";
    };
  };

  system = pkgs.stdenv.hostPlatform.system;
  # Hashes from the official 3000.15.14 release manifest.
  devinRelease = {
    "aarch64-darwin" = {
      artifact = "aarch64-apple-darwin";
      hash = "23911fdf9b5c45ebefa382e57ff1996e762c2b30a2fe1f4b536fa633e2fcbd1f";
    };
    "x86_64-darwin" = {
      artifact = "x86_64-apple-darwin";
      hash = "5f9197bac49d90c1c213a9405326588503d7813942f347cdcc4a21bdab6b5189";
    };
    "aarch64-linux" = {
      artifact = "aarch64-unknown-linux";
      hash = "66a84d89ffff16bb0c4acdd8597102d752b3f4bf4ab53ff249637ac6ec698f87";
    };
    "x86_64-linux" = {
      artifact = "x86_64-unknown-linux";
      hash = "d219f885ed601d1424ae2ecdf5b37441cf60f15a38a4961d2a6f0b41ec913f28";
    };
  };
  devinTarget =
    devinRelease.${system}
      or (throw "factory: no pinned devin binary for ${system}; extend devinRelease in nix/packages.nix");

  devin = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "devin";
    version = versions.devin;
    src = pkgs.fetchurl {
      url = "https://static.devin.ai/cli/${finalAttrs.version}/devin-${finalAttrs.version}-${devinTarget.artifact}.tar.gz";
      sha256 = devinTarget.hash;
    };
    sourceRoot = ".";
    dontStrip = true;
    installPhase = ''
      runHook preInstall
      mkdir -p $out
      cp -R bin libexec share $out/
      runHook postInstall
    '';
    doInstallCheck = true;
    installCheckPhase = ''
      runHook preInstallCheck
      version="$(HOME="$TMPDIR" $out/bin/devin --version)"
      test "''${version%% (*}" = "devin ${finalAttrs.version}"
      runHook postInstallCheck
    '';
    meta.mainProgram = "devin";
  });

  # SHA-256s from the WncFht/devin2api v0.18.0 release checksums.txt.
  devin2apiRelease = {
    "aarch64-darwin" = {
      artifact = "devin-2api-darwin-arm64";
      hash = "fb8343ef93b3d796db7e2b0856355ae16a383bc33f69572e4ae0e398b1c1469a";
    };
    "x86_64-darwin" = {
      artifact = "devin-2api-darwin-amd64";
      hash = "b49db6f9900c544ec9bcba22bdd1eb7b14c0f832ae765fa423dd7f92c30f9a8a";
    };
    "aarch64-linux" = {
      artifact = "devin-2api-linux-arm64";
      hash = "52eb0eea54d44ff0aeee71d6088b1253b85b930d4687a79c1ddd39db5085ce5a";
    };
    "x86_64-linux" = {
      artifact = "devin-2api-linux-amd64";
      hash = "d8dd5b2800c08104613f0b48be89b458a520f5ff4fef357de9b37f45e73d0734";
    };
  };
  devin2apiTarget =
    devin2apiRelease.${system}
      or (throw "factory: no pinned devin-2api binary for ${system}; extend devin2apiRelease in nix/packages.nix");

  devin2api = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "devin-2api";
    version = versions.devin2api;
    src = pkgs.fetchurl {
      url = "https://github.com/WncFht/devin2api/releases/download/v${finalAttrs.version}/${devin2apiTarget.artifact}";
      sha256 = devin2apiTarget.hash;
    };

    # These are raw, CGO-disabled Go executables. Preserve the verified bytes.
    dontUnpack = true;
    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      install -Dm755 "$src" "$out/bin/devin-2api"
      runHook postInstall
    '';

    doInstallCheck = pkgs.stdenv.buildPlatform.canExecute pkgs.stdenv.hostPlatform;
    installCheckPhase = ''
      runHook preInstallCheck
      version="$(HOME="$TMPDIR" "$out/bin/devin-2api" --version)"
      test "$version" = "v${finalAttrs.version}"
      runHook postInstallCheck
    '';

    meta = {
      description = "Unofficial Devin model API adapter";
      homepage = "https://github.com/WncFht/devin2api";
      license = lib.licenses.mit;
      mainProgram = "devin-2api";
      platforms = builtins.attrNames devin2apiRelease;
    };
  });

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
    hash = "sha512-0ZsEDc+/Gl/ag6TNpPGecIWfC0DGsaVJonAT/8erGfBbSBwd8y/MQHZ+27uKT6SdWRsNjORQgcOz+dBILLep5g==";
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

    npmDepsHash = "sha256-5PjBZVeZ0xEIkXebjQDnHMIjX51hta9LCrwpuUq129M=";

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

  # The published extension bundles its runtime dependencies; Pi supplies the
  # peer APIs. Keep the whole tarball, including its chunks and license files.
  piDevinTarball = pkgs.fetchurl {
    url = "https://registry.npmjs.org/@buyong/pi-devin/-/pi-devin-${versions.piDevin}.tgz";
    hash = "sha512-7F8TeufP+vfpAJjdUbcq/zafnFakyxQpAj5IfCyL+nxHQVnbu4TF6m+rn5X6QbBpwLGd9bFgBo16L0apa8fEMg==";
  };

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
        (lib.fileset.fileFilter (file: file.hasExt "py") ../factory)
        ../resources
        ../runtime
      ];
    };

    dontBuild = true;

    installPhase = ''
      runHook preInstall
      mkdir -p $out/bin $out/share/factory
      cp -R resources runtime docs factory $out/share/factory/
      mkdir -p $out/share/factory/resources/extensions/pi-devin
      tar -xzf ${piDevinTarball} -C $out/share/factory/resources/extensions/pi-devin --strip-components=1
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
      test -f $out/share/factory/resources/extensions/pi-devin/dist/index.js
      test -f $out/share/factory/factory/worker/job.py
      test -f $out/share/factory/factory/worker/turn.py
      test -f $out/share/factory/factory/worker/submission.py
      test -f $out/share/factory/factory/worker/resources.py
      test -f $out/share/factory/factory/worker/locks.py
      test -f $out/share/factory/factory/worker/files.py
      test -f $out/share/factory/factory/worker/status.py
      test -f $out/share/factory/factory/worker/observation.py
      test -f $out/share/factory/factory/worker/done.py
      test -f $out/share/factory/factory/control/coordinator.py
      test -f $out/share/factory/factory/dashboard/dashboard.py
      # Run from outside the source tree; a missing job is an expected error.
      mkdir -p "$TMPDIR/override" "$TMPDIR/elsewhere"
      cp -R $out/share/factory/factory "$TMPDIR/override/factory"
      (cd "$TMPDIR/elsewhere" && HOME="$TMPDIR" \
        "$out/bin/factory" observe "$TMPDIR/no-such-job") >"$TMPDIR/worker.out" 2>&1 && exit 1
      grep -F 'is not a factory job directory' "$TMPDIR/worker.out" >/dev/null
      (cd "$TMPDIR/elsewhere" && HOME="$TMPDIR" FACTORY_IMPL="$TMPDIR/override" \
        "$out/bin/factory" observe "$TMPDIR/no-such-job") >"$TMPDIR/worker.out" 2>&1 && exit 1
      grep -F 'is not a factory job directory' "$TMPDIR/worker.out" >/dev/null
      printf 'print("override-dispatched")\n' > "$TMPDIR/override/factory/worker/job.py"
      (cd "$TMPDIR/elsewhere" && HOME="$TMPDIR" FACTORY_IMPL="$TMPDIR/override" \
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
    devin
    devin2api
    tools
    ghShim
    versions
    piNode
    ;
}
