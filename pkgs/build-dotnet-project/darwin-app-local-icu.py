# SPDX-License-Identifier: MIT
"""Stage the declared Darwin ICU libraries beside a framework-dependent app."""

import argparse
import json
from pathlib import Path
import re


APP_LOCAL = "System.Globalization.AppLocalIcu"
INVARIANT = "System.Globalization.Invariant"
LIBRARIES = ("icuuc", "icui18n", "icudata")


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

    for source, target in links:
        target.symlink_to(source)
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime_config", type=Path)
    parser.add_argument("icu_root", type=Path)
    args = parser.parse_args()
    version = stage(args.runtime_config, args.icu_root)
    if version is not None:
        print(version)
