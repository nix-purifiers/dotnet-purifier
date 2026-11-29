# SPDX-License-Identifier: MIT
"""Stage the declared Darwin ICU libraries beside a framework-dependent app."""

import argparse
import json
from pathlib import Path
import re


APP_LOCAL = "System.Globalization.AppLocalIcu"
INVARIANT = "System.Globalization.Invariant"
LIBRARIES = ("icuuc", "icui18n", "icudata")


def declare_native_icu(deps_text, assembly, library_names):
    model = json.loads(deps_text)
    target = model["targets"][model["runtimeTarget"]["name"]]
    owners = [key for key, assets in target.items()
              if assembly + ".dll" in assets.get("runtime", {})]
    if len(owners) != 1 or model["libraries"].get(owners[0], {}).get("type") != "project":
        raise ValueError(f"expected one active dependency entry for {assembly}.dll")
    for assets in target.values():
        existing = set(assets.get("native", {}))
        existing.update(path for path, metadata in assets.get("runtimeTargets", {}).items()
                        if metadata.get("assetType") == "native")
        collisions = {Path(path).name.casefold() for path in existing}
        if any(name.casefold() in collisions for name in library_names):
            raise ValueError("published dependency manifest already declares an ICU asset")
    native = target[owners[0]].setdefault("native", {})
    native.update({name: {} for name in library_names})
    return json.dumps(model, indent=2, ensure_ascii=False) + "\n"


def stage(runtime_config, icu_root):
    properties = json.loads(runtime_config.read_text())["runtimeOptions"].get("configProperties", {})
    if APP_LOCAL in properties or properties.get(INVARIANT) is True:
        return None

    icu_root = icu_root.resolve(strict=True)
    lib = icu_root / "lib"
    versions = set()
    for path in lib.glob("libicuuc.*.dylib"):
        match = re.fullmatch(r"libicuuc\.([0-9]+\.[0-9]+)\.dylib", path.name)
        if match:
            versions.add(match[1])
    if len(versions) != 1:
        raise ValueError("expected one declared Darwin ICU major.minor library version")
    version = versions.pop()

    links = []
    for library in LIBRARIES:
        name = f"lib{library}.{version}.dylib"
        source = lib / name
        target = runtime_config.parent / name
        resolved = source.resolve(strict=True)
        if not resolved.is_relative_to(icu_root) or not resolved.is_file():
            raise ValueError(f"ICU library is outside the declared provider: {name}")
        if target.exists() or target.is_symlink():
            raise ValueError(f"published file conflicts with the declared ICU library: {name}")
        links.append((source, target))

    assembly = runtime_config.name.removesuffix(".runtimeconfig.json")
    deps = runtime_config.with_name(assembly + ".deps.json")
    updated_deps = declare_native_icu(deps.read_text(), assembly,
                                      [target.name for _, target in links])
    for source, target in links:
        target.symlink_to(source)
    deps.write_text(updated_deps)
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime_config", type=Path)
    parser.add_argument("icu_root", type=Path)
    args = parser.parse_args()
    version = stage(args.runtime_config, args.icu_root)
    if version is not None:
        print(version)
