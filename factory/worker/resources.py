"""Repository-local factory resource discovery and CLI adapter."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

# ------------------------------------------------------ repo resources --
#
# `.factory/` in a target repo supplies pi `--skill`/`--extension` paths
# merged into the rendered runtime plan (devenv-factory-mvp phase 7).
# Audiences are graph node names — exact (worker/acceptance/code) or
# alias (reviewers -> acceptance+code, all -> all agent nodes) — declared
# by `.factory/factory.json` manifest entries or a skill's own
# `metadata.factory.nodes` frontmatter. Resolution: manifest > frontmatter
# > all. `.agents/skills/` is never bulk-loaded; the manifest names what
# the factory takes (audited-bundle rule, same as resources/).

AGENT_NODES = ("worker", "acceptance", "code")
NODE_ALIASES = {"reviewers": ("acceptance", "code"), "all": AGENT_NODES}


class RepoResourceError(Exception):
    pass


def _node_set(value: Any, where: str) -> tuple[str, ...]:
    """Expand a nodes declaration (list or CSV) to exact node names."""
    names = ([str(v).strip() for v in value] if isinstance(value, list)
             else [v.strip() for v in str(value).split(",")])
    out: list[str] = []
    for name in names:
        name = name.strip().strip("'\"")
        if not name:
            continue
        for node in NODE_ALIASES.get(name, (name,)):
            if node not in AGENT_NODES:
                raise RepoResourceError(
                    f"{where}: unknown node target {name!r} — want "
                    f"{', '.join((*AGENT_NODES, *NODE_ALIASES))}")
            if node not in out:
                out.append(node)
    if not out:
        raise RepoResourceError(f"{where}: nodes resolves to no nodes")
    return tuple(out)


_FM_KEY = re.compile(r"^\s*factory\.nodes\s*:\s*(?P<val>.*)$")
# A context line ends after the colon — a trailing `# comment` is valid
# YAML and must still open the nested mapping.
_FM_CTX = re.compile(r"^(metadata|factory)\s*:\s*(?:#.*)?$")
# The same keys carrying an inline value: a flow map the small parser
# cannot see into.
_FM_CTX_INLINE = re.compile(r"^(metadata|factory)\s*:\s*(?P<val>\S.*)$")
# A nested key inside an inline value — the value may hide an audience.
_FM_NESTED = re.compile(r"\b(?:nodes|factory)\s*:")
_FM_NODES = re.compile(r"^nodes\s*:\s*(?P<val>.*)$")
_FM_SCALAR = re.compile(r":\s*[|>][-+0-9]*\s*(?:#.*)?$")
_FM_DELIM = re.compile(r"^---\s*$")


def _skill_frontmatter_nodes(skill_md: Path) -> tuple[str, ...] | None:
    """`metadata.factory.nodes` from a SKILL.md's frontmatter, or None.

    Deliberately small parser covering the shapes a repo can write: a
    literal `factory.nodes:` key at any depth, and `nodes:` nested under
    a `factory:` mapping wherever that mapping sits (the documented
    `metadata:` -> `factory:` -> `nodes:` shape, or a bare/deeper
    `factory:` map — `factory` is the audience namespace). The value may
    be a flow list `[a, b]`, a CSV scalar, or a `- item` block list, and
    context lines tolerate trailing `# comments`. Lines inside
    `key: |`/`>` block scalars (docs, examples) are skipped so example
    text cannot self-declare an audience. Anything that LOOKS like an
    audience declaration the parser cannot see into — a `nodes:` key
    outside a `factory:` mapping, or `nodes:`/`factory:` hidden inside an
    inline `metadata:`/`factory:` value — is rejected, never silently
    defaulted to all nodes.
    """
    try:
        lines = skill_md.read_text(errors="replace").splitlines()
    except OSError as e:
        raise RepoResourceError(f"{skill_md}: {e}")
    if not lines or not _FM_DELIM.match(lines[0].lstrip("\ufeff")):
        return None
    end = next((i for i, line in enumerate(lines[1:], 1)
                if _FM_DELIM.match(line)), None)
    if end is None:
        raise RepoResourceError(f"{skill_md}: unterminated frontmatter")
    fm = lines[1:end]

    def parse_value(val: str, i: int) -> tuple[str, ...]:
        val = re.sub(r"(^|\s)#.*$", "", val).strip()
        if val.startswith("["):
            if not val.endswith("]"):
                raise RepoResourceError(
                    f"{skill_md}: malformed factory.nodes {val!r}")
            return _node_set(val[1:-1].split(","), str(skill_md))
        if val:
            return _node_set(val, str(skill_md))
        items: list[str] = []
        indent = len(fm[i]) - len(fm[i].lstrip())
        for nxt in fm[i + 1:]:
            stripped = nxt.lstrip()
            nindent = len(nxt) - len(stripped)
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("- ") and nindent >= indent:
                items.append(
                    re.sub(r"(^|\s)#.*$", "", stripped[2:]).strip())
            else:
                break
        return _node_set(items, str(skill_md))

    factory_indent: int | None = None
    scalar_indent: int | None = None
    for i, line in enumerate(fm):
        stripped = line.lstrip()
        nindent = len(line) - len(stripped)
        if scalar_indent is not None:
            if not stripped or nindent > scalar_indent:
                continue
            scalar_indent = None
        if not stripped or stripped.startswith("#"):
            continue
        if factory_indent is not None and nindent <= factory_indent:
            factory_indent = None
        m = _FM_KEY.match(line)
        if m is not None:
            return parse_value(m.group("val"), i)
        nm = _FM_NODES.match(stripped)
        if nm is not None:
            if factory_indent is None:
                raise RepoResourceError(
                    f"{skill_md}: `nodes:` outside a `factory:` mapping — "
                    "cannot tell whether it declares an audience; write "
                    "`metadata.factory.nodes` or a literal `factory.nodes:` "
                    "key")
            return parse_value(nm.group("val"), i)
        if _FM_SCALAR.search(stripped):
            scalar_indent = nindent
            continue
        cm = _FM_CTX.match(stripped)
        if cm is not None:
            # `factory:` opens the audience mapping at any depth;
            # `metadata:` needs no tracking — its nested `factory:` is
            # found on the way down.
            if cm.group(1) == "factory":
                factory_indent = nindent
            continue
        im = _FM_CTX_INLINE.match(stripped)
        if im is not None and _FM_NESTED.search(im.group("val")):
            raise RepoResourceError(
                f"{skill_md}: `{stripped.strip()}` hides a nested "
                "nodes/factory key in an inline value the small parser "
                "cannot read — write nested maps or a literal "
                "`factory.nodes:` key")
    return None


def repo_resources(workspace: Path) -> dict[str, list[str]]:
    """Resolve a checkout's `.factory/` into per-node resource paths.

    Returns {"worker", "acceptance", "code": [skill dirs],
    "extensions": [.ts files]} — absolute, sorted, deduplicated. Raises
    RepoResourceError on anything malformed; callers fail closed.
    """
    if not workspace.is_dir():
        raise RepoResourceError(f"{workspace}: not a directory")
    ws = workspace.resolve()
    out: dict[str, list[str]] = {n: [] for n in AGENT_NODES}
    out["extensions"] = []
    fd = ws / ".factory"
    if not fd.is_dir():
        return out

    def _inside(resolved: Path, where: str) -> Path:
        if resolved != ws and ws not in resolved.parents:
            raise RepoResourceError(f"{where}: {resolved} escapes the checkout")
        return resolved

    def _rel(path: Path, where: str) -> Path:
        if path.is_absolute():
            raise RepoResourceError(
                f"{where}: absolute path {path} — use a repo-relative path")
        resolved = _inside((ws / path).resolve(), where)
        if resolved == ws:
            raise RepoResourceError(
                f"{where}: {path!r} resolves to the checkout root")
        return resolved

    def add_skill(resolved: Path, nodes: tuple[str, ...] | None,
                  where: str) -> None:
        md = resolved / "SKILL.md"
        if not resolved.is_dir() or not md.is_file():
            raise RepoResourceError(f"{where}: no SKILL.md at {resolved}")
        for node in (nodes if nodes is not None
                     else _skill_frontmatter_nodes(md) or AGENT_NODES):
            entry = str(resolved)
            if entry not in out[node]:
                out[node].append(entry)

    def add_extension(path: Path, where: str, resolved: Path) -> None:
        if path.suffix != ".ts" or not resolved.is_file():
            raise RepoResourceError(f"{where}: expected a .ts file at {path}")
        entry = str(resolved)
        if entry not in out["extensions"]:
            out["extensions"].append(entry)

    manifest_named: set[Path] = set()
    manifest = fd / "factory.json"
    if manifest.exists() and not manifest.is_file():
        raise RepoResourceError(f"{manifest}: expected a JSON file, "
                                "not a directory")
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise RepoResourceError(f"{manifest}: {e}")
        if not isinstance(data, dict):
            raise RepoResourceError(f"{manifest}: expected a JSON object")
        for key in ("skills", "extensions"):
            if data.get(key) is not None and not isinstance(
                    data[key], list):
                raise RepoResourceError(
                    f"{manifest}: {key!r} must be a list")
        for i, entry in enumerate(data.get("skills") or []):
            where = f"{manifest.name} skills[{i}]"
            if not isinstance(entry, dict) or not isinstance(
                    entry.get("path"), str):
                raise RepoResourceError(
                    f"{where}: expected an object with a \"path\" string")
            nodes = entry.get("nodes")
            if nodes is not None and not isinstance(nodes, (list, str)):
                raise RepoResourceError(
                    f"{where}: \"nodes\" must be a list or CSV string")
            resolved = _rel(Path(entry["path"]), where)
            add_skill(resolved,
                      _node_set(nodes, where) if nodes is not None else None,
                      where)
            manifest_named.add(resolved)
        for i, ext in enumerate(data.get("extensions") or []):
            where = f"{manifest.name} extensions[{i}]"
            if not isinstance(ext, str):
                raise RepoResourceError(f"{where}: expected a path string")
            add_extension(Path(ext), where, _rel(Path(ext), where))

    skills_dir = fd / "skills"
    if skills_dir.exists() and not skills_dir.is_dir():
        raise RepoResourceError(
            f"{skills_dir}: expected a directory of <name>/SKILL.md skills")
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            if child.resolve() in manifest_named:
                continue
            if not child.is_dir():
                raise RepoResourceError(
                    f"{child}: stray file under skills/ — "
                    "only <name>/SKILL.md directories")
            add_skill(_inside(child.resolve(), str(child)),
                      None, str(child))
    ext_dir = fd / "extensions"
    if ext_dir.exists() and not ext_dir.is_dir():
        raise RepoResourceError(
            f"{ext_dir}: expected a directory of .ts extensions")
    if ext_dir.is_dir():
        for child in sorted(ext_dir.iterdir()):
            add_extension(child, str(child), _inside(child.resolve(),
                                                   str(child)))

    for key in out:
        out[key].sort()
    return out


def cmd_repo_resources(args: list[str]) -> int:
    if len(args) != 1:
        print("repo-resources: workspace path required", file=sys.stderr)
        return 2
    try:
        print(json.dumps(repo_resources(Path(args[0])), indent=2))
    except RepoResourceError as e:
        print(f"repo-resources: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # OSError/TypeError — still fail closed, not a traceback
        print(f"repo-resources: {e!r}", file=sys.stderr)
        return 1
    return 0
