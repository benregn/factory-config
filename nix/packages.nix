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
    zeroshot = "11.1.0";
    pi = "1.5.0";
    tools = "0.1.0";
  };

  # Private Node runtime for Pi (>=22.19 required by pi's engines field).
  # Deliberately independent of any project's languages.javascript setting.
  piNode = pkgs.nodejs_24;

  # Release targets published by the-open-engine/zeroshot for v11.1.0.
  # Hashes are the upstream SHA256SUMS entries, verified at pin time.
  zeroshotRelease = {
    "aarch64-darwin" = {
      target = "aarch64-apple-darwin";
      sha256 = "1252ef03bea4456e4ea8fec4b59dc9114fc7cf470b9a63244f264e12dce86c31";
    };
    "x86_64-darwin" = {
      target = "x86_64-apple-darwin";
      sha256 = "e1ee10f7701cff325154f14ca02d4c5fa0905e16bc86e930f5e6184c2f005ae8";
    };
    "aarch64-linux" = {
      target = "aarch64-unknown-linux-musl";
      sha256 = "917614b784bb28d8856bd1e6a39396e4b1982f9ccfa24f23d87ca88673de3c2f";
    };
    "x86_64-linux" = {
      target = "x86_64-unknown-linux-musl";
      sha256 = "01f176aef643d8f4cf99f66e929e11d53f7e52d1c5b6ce8d576ee0431924bb11";
    };
  };

  system = pkgs.stdenv.hostPlatform.system;
  zsTarget =
    zeroshotRelease.${system} or (throw
      "factory: no pinned zeroshot binary for ${system}; extend zeroshotRelease in nix/packages.nix");

  zeroshot = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "zeroshot";
    version = versions.zeroshot;

    src = pkgs.fetchurl {
      url =
        "https://github.com/the-open-engine/zeroshot/releases/download/v${finalAttrs.version}/zeroshot-v${finalAttrs.version}-${zsTarget.target}.tar.gz";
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
      $out/bin/zeroshot --version | grep -F "${finalAttrs.version}" >/dev/null
      test -x $out/libexec/restic
    '';

    meta.mainProgram = "zeroshot";
  });

  piTarball = pkgs.fetchurl {
    url =
      "https://registry.npmjs.org/@earendil-works/pi-coding-agent/-/pi-coding-agent-${versions.pi}.tgz";
    hash = "sha512-xNDZ5kqowO6Z03FS2gwAkPEGk1ssxVcYKQ6qZId84mFEvwACvvyc2l0vAMOS+c5zvxLRMLBE9r4y44IGYkMJaQ==";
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

    npmDepsHash = "sha256-7lexpEvkAZ9dbqLdMebzLzkKGx2/IP313jgNlpQIC94=";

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
        --prefix PATH : ${lib.makeBinPath [ pkgs.ripgrep pkgs.fd ]} \
        --set-default PI_SKIP_VERSION_CHECK 1 \
        --set-default PI_TELEMETRY 0
      runHook postInstall
    '';

    doInstallCheck = true;
    installCheckPhase = ''
      HOME=$TMPDIR $out/bin/pi --version | grep -F "${finalAttrs.version}" >/dev/null
    '';

    meta.mainProgram = "pi";
  });

  tools = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "factory-tools";
    version = versions.tools;
    src = lib.cleanSource ../.;

    dontBuild = true;

    installPhase = ''
      runHook preInstall
      mkdir -p $out/bin $out/share/factory
      cp -R resources runtime docs $out/share/factory/
      cp README.md $out/share/factory/README.md
      substitute bin/factory $out/bin/factory \
        --replace-fail "@FACTORY_HOME@" "$out/share/factory"
      chmod 755 $out/bin/factory
      install -Dm755 bin/factory-git-credential $out/bin/factory-git-credential
      runHook postInstall
    '';

    doInstallCheck = true;
    installCheckPhase = ''
      test -x $out/bin/factory
      test -f $out/share/factory/runtime/pi.json.in
      test -f $out/share/factory/resources/extensions/common.ts
      ${pkgs.jq}/bin/jq -e . $out/share/factory/runtime/pi.json.in >/dev/null
    '';

    meta.mainProgram = "factory";
  });

  # `gh` replacement for the factory profile: answers instance-wide API calls
  # (meta, graphql) that repo-scoped GitHub proxies cannot serve. The real gh
  # stays in the closure through the @REAL_GH@ reference; every other call is
  # exec'd through unchanged. Low priority: in envs that also carry a real gh
  # (e.g. profiles.control over the dev shell), the real gh must win — the
  # shim only serves proxy-scoped worker environments.
  ghShim = pkgs.lib.lowPrio (pkgs.runCommand "gh-repo-proxy-shim-${versions.tools}" { } ''
    mkdir -p $out/bin
    substitute ${../bin/gh-repo-proxy-shim} $out/bin/gh \
      --replace-fail "@REAL_GH@" "${pkgs.gh}/bin/gh"
    chmod 755 $out/bin/gh
  '');

in
{
  inherit zeroshot pi tools ghShim versions piNode;
}
