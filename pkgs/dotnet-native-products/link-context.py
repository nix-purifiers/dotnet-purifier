# SPDX-License-Identifier: MIT
"""Retain Darwin linker inputs and assess, without changing, deployment targets."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct


def version(text):
    values = tuple(int(x) for x in text.split('.'))
    return values + (0,) * (3 - len(values))


def packed_version(value):
    return '.'.join(map(str, (value >> 16, (value >> 8) & 255, value & 255)))


def macho(path):
    with Path(path).open('rb') as file:
        header = file.read(65536)
    assert header[:4] == b'\xcf\xfa\xed\xfe', ('not a little-endian Mach-O64', str(path))
    cpu, subtype, kind, count, size = struct.unpack_from('<iiIII', header, 4)
    assert kind == 6, ('not a dylib', str(path), kind)
    assert cpu in (0x100000c, 0x1000007), ('expected Darwin64 architecture', str(path), cpu)
    assert 32 + size <= len(header), ('load commands exceed header bound', str(path))
    minimum = None
    install_name = None
    loads = []
    offset = 32
    for _ in range(count):
        command, length = struct.unpack_from('<II', header, offset)
        assert length >= 8 and offset + length <= 32 + size
        data = header[offset:offset + length]
        code = command & 0x7fffffff
        if code in (12, 24, 31, 35):
            name_offset = struct.unpack_from('<I', data, 8)[0]
            assert 24 <= name_offset < length
            loads.append(data[name_offset:].split(b'\0', 1)[0].decode())
        elif code == 13:  # LC_ID_DYLIB
            assert install_name is None and length >= 24, 'invalid dylib identity command'
            name_offset = struct.unpack_from('<I', data, 8)[0]
            assert 24 <= name_offset < length, 'invalid dylib identity offset'
            name, separator, _ = data[name_offset:].partition(b'\0')
            assert separator and name, 'unterminated or empty dylib identity'
            install_name = name.decode()
        elif code == 50:
            system, raw_minimum = struct.unpack_from('<II', data, 8)
            assert system == 1, ('not macOS', str(path), system)
            minimum = packed_version(raw_minimum)
        elif code == 36:
            minimum = packed_version(struct.unpack_from('<I', data, 8)[0])
        offset += length
    assert offset == 32 + size and minimum is not None, str(path)
    result = {'minimumMacOS': minimum, 'loads': loads, 'cpuType': cpu}
    if install_name is not None:
        result['installName'] = install_name
    return result


def stage_linker_contract(library, pkg_config, install_name):
    prefix = '@rpath/'
    assert install_name and install_name.startswith(prefix), 'expected @rpath dylib identity'
    basename = install_name[len(prefix):]
    assert basename.endswith('.dylib') and '/' not in basename and basename != '.dylib', (
        'dylib identity must name a library directly under @rpath', install_name)
    alias = library.with_name(basename)
    flags = pkg_config.read_text().splitlines(keepends=True)
    indexes = [i for i, line in enumerate(flags) if line.startswith('Libs: ')]
    assert len(indexes) == 1, 'expected one pkg-config Libs field'
    index = indexes[0]
    flags[index] = flags[index].rstrip('\n') + ' -Wl,-rpath,${libdir}\n'
    if alias != library:
        if alias.exists() or alias.is_symlink():
            assert not alias.is_symlink() and alias.samefile(library), ('dylib alias collision', alias)
        else:
            alias.symlink_to(library.name)
    pkg_config.write_text(''.join(flags))
    return {'installName': install_name, 'lookupBasename': basename, 'pkgConfigRpath': '${libdir}'}


def dependency_metadata(library):
    pending = [Path(library)]
    seen = set()
    rows = []
    while pending:
        path = pending.pop().resolve(strict=True)
        assert str(path).startswith('/nix/store/'), ('non-store dependency', str(path))
        if path in seen:
            continue
        seen.add(path)
        assert len(seen) <= 64, 'native dependency metadata exceeds bound'
        row = dict(path=str(path), **macho(path))
        rows.append(row)
        pending.extend(Path(x) for x in row['loads'] if x.startswith('/nix/store/'))
    return rows


def strip_provider(expected, package_version):
    selected = shutil.which('strip')
    assert selected is not None, 'strip not selected'
    resolved = Path(selected).resolve(strict=True)
    assert resolved == Path(expected).resolve(strict=True), ('unexpected strip provider', selected, expected)
    assert str(resolved).startswith('/nix/store/'), ('non-store strip provider', str(resolved))
    digest = hashlib.sha256()
    with resolved.open('rb') as file:
        while chunk := file.read(1024**2):
            digest.update(chunk)
    return dict(selected=selected, resolved=str(resolved), sha256=digest.hexdigest(),
                declaredPackageVersion=package_version,
                versionScope='declared cctools package, not a version probe')


def capture(directory, library, nix_minimum, core_stubs, overlay_sdk, strip=None, strip_version=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    keys = ('SDKROOT', 'DOTNET_ROOT', 'DEVELOPER_DIR', 'MACOSX_DEPLOYMENT_TARGET',
            'NIX_LDFLAGS', 'NIX_CFLAGS_COMPILE')
    context = {key: os.environ.get(key, '') for key in keys}
    context.update(clang=shutil.which('clang'), nixMinimumMacOS=nix_minimum,
                   swiftCoreStubs=str(core_stubs), swiftOverlaySdk=str(overlay_sdk),
                   icuLibrary=str(library), buildHostMacOS=platform.mac_ver()[0])
    path = directory / 'link-environment.json'
    # Persist the environment even if dependency metadata or SDK assertions fail.
    path.write_text(json.dumps(context) + '\n')
    if strip is not None:
        context['stripProvider'] = strip_provider(strip, strip_version)
        path.write_text(json.dumps(context) + '\n')
    context['dependencies'] = dependency_metadata(library)
    path.write_text(json.dumps(context) + '\n')
    assert context['SDKROOT'].startswith('/nix/store/'), ('non-store SDKROOT', context['SDKROOT'])
    return context


def assess(context, log, produced_dependencies=None):
    targets = sorted(set(re.findall(r'--target=(?:arm64|aarch64|x86_64)-apple-macos([0-9.]+)', log)), key=version)
    assert len(targets) == 1, ('ambiguous or absent actual link target', targets)
    dependencies = context['dependencies'] if produced_dependencies is None else produced_dependencies
    providers = []
    if produced_dependencies is not None:
        prefix = str(Path(context['icuLibrary']).parent) + '/'
        for row in produced_dependencies:
            if row['path'].startswith(prefix):
                providers.append(row['path'])
            for path in row['loads']:
                if Path(path).name.startswith('libicu'):
                    assert path.startswith(prefix), ('host or unexpected ICU provider', path, prefix)
    minimum = max((row['minimumMacOS'] for row in dependencies), key=version)
    declared = max((targets[0], context['nixMinimumMacOS']), key=version)
    effective = max((declared, minimum), key=version)
    # Do not alter Apple's target. A dependency may not silently exceed both
    # the Nix baseline and the project's explicit target. A higher explicit
    # project target remains valid and is included in the runtime requirement.
    assert version(declared) >= version(minimum), (
        'dependencies exceed declared platform/project minimum', declared, minimum)
    return {'linkTargetMacOS': targets[0], 'dependencyMinimumMacOS': minimum,
            'effectiveMinimumMacOS': effective, 'nixMinimumMacOS': context['nixMinimumMacOS'],
            'linkTargetCoversDependencies': version(targets[0]) >= version(minimum),
            'lowerTargetRuntimeCoverageClaimed': False,
            'actualProducedDependenciesInspected': produced_dependencies is not None,
            'actualICUProviderPaths': sorted(providers),
            'dependencyMetadata': dependencies}


def runtime_assessment(deployment, host):
    assert host and version(host) >= version(deployment['effectiveMinimumMacOS']), (
        'runtime host below dependency minimum', host, deployment['effectiveMinimumMacOS'])
    return dict(deployment, executedHostMacOS=host, runtimeScope='actual executed host only')


def failure(directory, log):
    path = Path(directory) / 'link-environment.json'
    context = json.loads(path.read_text()) if path.is_file() else {
        key: os.environ.get(key, '') for key in ('SDKROOT', 'DOTNET_ROOT', 'NIX_LDFLAGS', 'MACOSX_DEPLOYMENT_TARGET')}
    info = Path(directory) / 'dotnet-info.txt'
    if info.is_file():
        context['dotnetInfo'] = info.read_text()[:65536]
        # Keep the full bounded text in the compact JSON below. Printing it
        # twice pushes the original failure out of Nix's last-25-lines tail.
    if Path(log).is_file():
        lines = []
        with Path(log).open(errors='replace') as file:
            for line in file:
                if 'clang' in line and ('--target=' in line or '.dylib' in line):
                    lines.append(line.rstrip())
                    lines = lines[-4:]
        for line in lines:
            print('NATIVE_LINK_COMMAND ' + line)
    # Last, compact, so Nix's short failure tail retains the actual context.
    print('NATIVE_LINK_CONTEXT ' + json.dumps(context, separators=(',', ':')))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('capture', 'assess', 'failure'))
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--log', type=Path)
    parser.add_argument('--published', type=Path)
    parser.add_argument('--pkg-config', type=Path)
    parser.add_argument('--icu', type=Path)
    parser.add_argument('--nix-minimum')
    parser.add_argument('--core-stubs', type=Path)
    parser.add_argument('--overlay-sdk', type=Path)
    parser.add_argument('--strip', type=Path)
    parser.add_argument('--strip-version')
    args = parser.parse_args()
    if args.mode == 'capture':
        capture(args.directory, args.icu, args.nix_minimum, args.core_stubs, args.overlay_sdk, args.strip, args.strip_version)
    elif args.mode == 'failure':
        failure(args.directory, args.log)
    else:
        context = json.loads((args.directory / 'link-environment.json').read_text())
        assert args.published is not None, 'published library required for assessment'
        dependencies = dependency_metadata(args.published)
        result = assess(context, args.log.read_text(), dependencies)
        if args.pkg_config is not None:
            result['linkerContract'] = stage_linker_contract(
                args.published, args.pkg_config, dependencies[0].get('installName'))
        (args.directory / 'deployment.json').write_text(json.dumps(result, indent=2) + '\n')
