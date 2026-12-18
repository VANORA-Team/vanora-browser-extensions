#!/usr/bin/env python3
"""Build loadable extension directories and portable archives for every target.

Targets share one source tree and one manifest per engine family: the manifests
directory holds base.json plus a small overlay per family, and edge reuses the
Chromium overlay because Microsoft Edge runs the same Manifest V3 package.
"""

import argparse
import json
from pathlib import Path
from shutil import copyfile, rmtree
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "src"
MANIFESTS = ROOT / "manifests"
# target -> (manifest overlay, archive suffix)
TARGETS = {
    "chromium": ("chromium.json", "zip"),
    "edge": ("chromium.json", "zip"),
    "firefox": ("firefox.json", "xpi"),
}
ENTRY_POINTS = (("background", "service_worker"), ("background", "page"),
                ("action", "default_popup"), ("browser_action", "default_popup"))


def merge(base, overlay):
    result = dict(base)
    for key, value in overlay.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def resolve(name, seen=()):
    if name in seen:
        raise SystemExit(f"Manifest overlay cycle at {name}")
    data = json.loads((MANIFESTS / name).read_text("utf-8"))
    parent = data.pop("$extends", None)
    if parent is None:
        return data
    return merge(resolve(parent, (*seen, name)), data)


def validate(manifest, folder):
    if "$extends" in manifest:
        raise SystemExit("Unresolved $extends in the generated manifest")
    for section, key in ENTRY_POINTS:
        name = manifest.get(section, {}).get(key)
        if name and not (folder / name).is_file():
            raise SystemExit(f"Manifest entry {section}.{key} is missing: {name}")


def build(target, output):
    manifest_name, suffix = TARGETS[target]
    folder = output / target
    if folder.exists():
        rmtree(folder)
    folder.mkdir(parents=True)
    assets = sorted(path for path in SOURCE.iterdir() if path.is_file())
    for path in assets:
        copyfile(path, folder / path.name)
    copyfile(ROOT / "LICENSE", folder / "LICENSE")
    manifest = resolve(manifest_name)
    validate(manifest, folder)
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
    archive = output / f"vanora-{target}.{suffix}"
    with ZipFile(archive, "w") as bundle:
        for path in sorted(folder.iterdir()):
            entry = ZipInfo(path.name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, path.read_bytes(), compress_type=ZIP_DEFLATED)
    return folder, archive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", default=None, metavar="TARGET")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    targets = args.targets or list(TARGETS)
    unknown = sorted(set(targets) - set(TARGETS))
    if unknown:
        parser.error(f"unknown target(s): {', '.join(unknown)}; choose from {', '.join(TARGETS)}")
    for target in targets:
        folder, archive = build(target, args.output)
        print(folder)
        print(archive)


if __name__ == "__main__":
    main()
