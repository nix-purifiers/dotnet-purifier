# SPDX-License-Identifier: MIT
import importlib.util
import json
import os
from pathlib import Path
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

    def test_explicit_globalization_config_skips_even_without_provider(self):
        for properties in ({icu.APP_LOCAL: ""}, {icu.APP_LOCAL: "custom:80.1"},
                           {icu.INVARIANT: True}):
            self.configure(properties)
            self.assertIsNone(icu.stage(self.config, self.provider / "missing"))
        self.assertEqual(list(self.publish.iterdir()), [self.config])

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
        self.assertEqual(list(self.publish.iterdir()), [self.config])

    def test_ambiguous_provider_versions_leave_no_links(self):
        (self.lib / "libicuuc.79.2.dylib").write_bytes(b"fixture")
        with self.assertRaisesRegex(ValueError, "one declared"):
            icu.stage(self.config, self.provider)
        self.assertEqual(list(self.publish.iterdir()), [self.config])
