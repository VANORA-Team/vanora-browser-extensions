"""Verify that every build target yields a complete, loadable package.

The tests drive the real builder into a temporary directory, so they check the
files a browser would actually load rather than the sources it was built from.
"""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bridge"))
import build
import server

TARGETS = ("chromium", "edge", "firefox")
# target -> archive name produced next to the loadable directory.
ARCHIVES = {
    "chromium": "vanora-chromium.zip",
    "edge": "vanora-edge.zip",
    "firefox": "vanora-firefox.xpi",
}
# Manifest sections whose paths a browser opens as extension entry points.
ENTRY_POINTS = (("background", "service_worker"), ("background", "page"),
                ("action", "default_popup"), ("browser_action", "default_popup"))
# Every source module is native ESM and must parse as such.
ES_MODULES = sorted((ROOT / "src").glob("*.js"))


def build_package(target, output):
    """Run the real builder, reporting a refusal as a test error."""
    try:
        return build.build(target, output)
    except SystemExit as exc:
        # build.py signals packaging problems with SystemExit, which would
        # otherwise abort the whole run instead of failing one package.
        raise AssertionError(f"build.py refused to build {target}: {exc}") from None


def flatten(value, path=""):
    """Yield (path, value) for every node of a JSON value."""
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            yield from flatten(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from flatten(item, f"{path}[{index}]")


class PackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.output = Path(cls.tmp.name)
        cls.built = {target: build_package(target, cls.output) for target in TARGETS}

    def folder(self, target):
        return self.built[target][0]

    def manifest(self, target):
        return json.loads((self.folder(target) / "manifest.json").read_text("utf-8"))

    def test_every_target_builds_directory_and_archive(self):
        for target in TARGETS:
            with self.subTest(target=target):
                folder, archive = self.built[target]
                self.assertEqual(folder, self.output / target)
                self.assertTrue(folder.is_dir(), f"{target}: no package directory")
                self.assertTrue((folder / "manifest.json").is_file(), f"{target}: no manifest.json")
                # A browser rejects a package whose manifest cannot be parsed.
                manifest = self.manifest(target)
                self.assertIsInstance(manifest, dict)
                self.assertTrue(manifest.get("name"))
                self.assertEqual(archive.name, ARCHIVES[target])
                self.assertTrue(archive.is_file(), f"{target}: no archive")
                self.assertGreater(archive.stat().st_size, 0, f"{target}: empty archive")

    def test_manifests_have_no_unresolved_overlay_keys(self):
        for target in TARGETS:
            with self.subTest(target=target):
                text = (self.folder(target) / "manifest.json").read_text("utf-8")
                self.assertNotIn("$extends", text)
                for path, _ in flatten(self.manifest(target)):
                    self.assertNotEqual(path.rsplit(".", 1)[-1], "$extends")

    def test_version_agrees_across_manifests_and_server(self):
        base = json.loads((ROOT / "manifests" / "base.json").read_text("utf-8"))
        self.assertRegex(str(base.get("version")), r"^\d+\.\d+\.\d+$")
        self.assertEqual(server.SERVER_VERSION, base["version"],
                         "bridge/server.py SERVER_VERSION disagrees with manifests/base.json")
        for target in TARGETS:
            with self.subTest(target=target):
                self.assertEqual(self.manifest(target)["version"], base["version"])

    def test_chromium_and_edge_share_one_manifest(self):
        self.assertEqual(self.manifest("chromium"), self.manifest("edge"))

    def test_chromium_is_module_service_worker_package(self):
        manifest = self.manifest("chromium")
        self.assertEqual(manifest["manifest_version"], 3)
        background = manifest["background"]
        self.assertEqual(background["service_worker"], "background.js")
        self.assertEqual(background["type"], "module")

    def test_firefox_is_background_page_package(self):
        manifest = self.manifest("firefox")
        self.assertEqual(manifest["manifest_version"], 2)
        page = manifest["background"]["page"]
        self.assertTrue((self.folder("firefox") / page).is_file(),
                        f"firefox background.page is missing: {page}")

    def test_manifest_entry_points_exist_in_package(self):
        for target in TARGETS:
            folder = self.folder(target)
            manifest = self.manifest(target)
            seen = False
            for section, key in ENTRY_POINTS:
                name = manifest.get(section, {}).get(key)
                if not name:
                    continue
                seen = True
                with self.subTest(target=target, entry=f"{section}.{key}"):
                    self.assertTrue((folder / name).is_file(), f"{target}: missing {name}")
            self.assertTrue(seen, f"{target}: manifest declares no entry points")

    def test_archive_entries_match_packaged_files(self):
        for target in TARGETS:
            with self.subTest(target=target):
                folder, archive = self.built[target]
                packaged = {path.relative_to(folder).as_posix()
                            for path in folder.rglob("*") if path.is_file()}
                with ZipFile(archive) as bundle:
                    self.assertIsNone(bundle.testzip(), f"{target}: corrupt archive entry")
                    archived = set(bundle.namelist())
                self.assertEqual(archived, packaged,
                                 f"{target}: archive entries differ from the package directory")
                self.assertIn("manifest.json", archived)

    def test_source_modules_parse_as_es_modules(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed, cannot syntax-check extension modules")
        self.assertTrue(ES_MODULES, "src/ contains no .js modules")
        for path in ES_MODULES:
            with self.subTest(module=path.name):
                # Content travels over stdin so node cannot mistake the file for
                # CommonJS based on its location or extension.
                done = subprocess.run(
                    [node, "--input-type=module", "--check"],
                    input=path.read_bytes(), capture_output=True, timeout=120,
                )
                self.assertEqual(done.returncode, 0,
                                 f"{path.name} is not valid ESM:\n"
                                 f"{done.stderr.decode('utf-8', 'replace')}")


if __name__ == "__main__":
    unittest.main()
