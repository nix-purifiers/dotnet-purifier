# SPDX-License-Identifier: MIT
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


helper = Path(os.environ.get("DOTNET_PURIFIER_DARWIN_APP_LOCAL_ICU",
    Path(__file__).resolve().parents[2] / "pkgs/build-dotnet-project/darwin-app-local-icu.py"))
spec = importlib.util.spec_from_file_location("darwin_app_local_icu", helper)
icu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(icu)


class DarwinAppLocalIcuTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.provider = root / "icu"
        self.lib = self.provider / "lib"
        self.lib.mkdir(parents=True)
        self.publish = root / "publish"
        self.publish.mkdir()
        self.config = self.publish / "App.runtimeconfig.json"
        self.deps = self.publish / "App.deps.json"
        self.target = ".NETCoreApp,Version=v10.0"
        self.manifest = {"runtimeTarget": {"name": self.target}, "targets": {
            self.target: {"App/1.0.0": {"runtime": {"App.dll": {}}},
                          "Other/1.0.0": {"runtime": {"Other.dll": {}}}}},
            "libraries": {"App/1.0.0": {"type": "project"}}}
        self.deps.write_text(json.dumps(self.manifest))
        self.names = [f"lib{name}.78.1.dylib" for name in icu.LIBRARIES]
        for name in self.names:
            (self.lib / name).write_bytes(b"fixture")
        self.configure({})

    def configure(self, properties):
        self.config.write_text(json.dumps({"runtimeOptions": {"configProperties": properties}}))

    def test_stages_versioned_triplet_and_leaves_runtime_config_bytes_intact(self):
        original = self.config.read_bytes()
        self.assertEqual(icu.stage(self.config, self.provider), "78.1")
        self.assertEqual(self.config.read_bytes(), original)
        for name in self.names:
            link = self.publish / name
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), self.lib / name)
        self.manifest["targets"][self.target]["App/1.0.0"]["native"] = dict.fromkeys(self.names, {})
        self.assertEqual(json.loads(self.deps.read_text()), self.manifest)

    def test_explicit_globalization_config_skips_even_without_provider(self):
        for properties in ({icu.APP_LOCAL: ""}, {icu.APP_LOCAL: "custom:80.1"},
                           {icu.INVARIANT: True}):
            self.configure(properties)
            self.assertIsNone(icu.stage(self.config, self.provider / "missing"))
        self.assertCountEqual(self.publish.iterdir(), [self.config, self.deps])
        self.assertEqual(self.deps.read_text(), json.dumps(self.manifest))

    def test_package_with_matching_assembly_does_not_become_owner(self):
        self.manifest["libraries"]["App/1.0.0"]["type"] = "package"
        original = json.dumps(self.manifest)
        self.deps.write_text(original)
        with self.assertRaisesRegex(ValueError, "one active dependency entry"):
            icu.stage(self.config, self.provider)
        self.assertCountEqual(self.publish.iterdir(), [self.config, self.deps])
        self.assertEqual(self.deps.read_text(), original)

    def test_conflict_missing_library_and_escape_leave_no_partial_links(self):
        last = self.names[-1]
        conflict = self.publish / last
        conflict.symlink_to(self.publish / "missing")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            icu.stage(self.config, self.provider)
        self.assertTrue(conflict.is_symlink())
        conflict.unlink()
        (self.lib / last).unlink()
        with self.assertRaises(FileNotFoundError):
            icu.stage(self.config, self.provider)
        (self.lib / last).symlink_to(self.config)
        with self.assertRaisesRegex(ValueError, "outside the declared provider"):
            icu.stage(self.config, self.provider)
        self.assertCountEqual(self.publish.iterdir(), [self.config, self.deps])

    def test_ambiguous_provider_versions_leave_no_links(self):
        (self.lib / "libicuuc.79.2.dylib").write_bytes(b"fixture")
        with self.assertRaisesRegex(ValueError, "one declared"):
            icu.stage(self.config, self.provider)
        self.assertCountEqual(self.publish.iterdir(), [self.config, self.deps])

    def test_manifest_collision_or_missing_owner_precedes_staging(self):
        target = self.manifest["targets"][self.target]
        target["Other/1.0.0"]["runtimeTargets"] = {
            "runtimes/osx-arm64/native/" + self.names[0]: {"assetType": "native"}}
        self.deps.write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, "already declares"):
            icu.stage(self.config, self.provider)
        del target["App/1.0.0"]
        self.deps.write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, "one active dependency entry"):
            icu.stage(self.config, self.provider)
        self.assertCountEqual(self.publish.iterdir(), [self.config, self.deps])
        self.assertEqual(self.deps.read_text(), json.dumps(self.manifest))


class FrameworkAppWrapperTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("DOTNET_PURIFIER_FRAMEWORK_APP_PHASES"),
                         "requires generated phases from the Nix check")
    def test_generated_wrapper_keeps_app_argument_and_optional_icu_flags(self):
        path = Path(os.environ["DOTNET_PURIFIER_FRAMEWORK_APP_PHASES"])
        model = json.loads(path.read_text())
        for name in ("App", "App11"):
            phase = model[name]
            command = phase[phase.index("makeWrapper "):phase.index("runHook postInstall")]
            self.assertEqual("darwin-app-local-icu.py" in phase, model["darwin"])
            for flags in ([], ["--set-default", "DOTNET_SYSTEM_GLOBALIZATION_APPLOCALICU", "78.1"]):
                with self.subTest(app=name, flags=flags):
                    actual = subprocess.check_output([
                        "bash", "-c",
                        'makeWrapper() { printf "%s\\0" "$@"; }\n'
                        'icuFlags=("$@")\nout=/fixture\n' + command,
                        "wrapper-test", *flags,
                    ]).decode().split("\0")[:-1]
                    expected = ["--add-flags", f"/fixture/lib/{name}/{name}.dll"]
                    if model["darwin"]:
                        expected += flags
                    self.assertEqual(actual[1:], [f"/fixture/bin/{name}", *expected])
