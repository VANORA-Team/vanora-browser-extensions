#!/usr/bin/env python3
"""Build unpacked Chromium and Firefox extensions and portable archives."""

from pathlib import Path
from shutil import copyfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
ASSETS = ("page.js", "actions.js", "background.js", "popup.css", "popup.html", "popup.js")


def build(engine, suffix):
    output = ROOT / "dist" / engine
    output.mkdir(parents=True, exist_ok=True)
    files = {"manifest.json": ROOT / "manifests" / f"{engine}.json", "LICENSE": ROOT / "LICENSE"}
    files.update({name: ROOT / "extension" / name for name in ASSETS})
    archive = output.parent / f"vanora-{engine}.{suffix}"
    with ZipFile(archive, "w") as bundle:
        for name, source in files.items():
            copyfile(source, output / name)
            entry = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, source.read_bytes(), compress_type=ZIP_DEFLATED)
    print(output)
    print(archive)


if __name__ == "__main__":
    build("chromium", "zip")
    build("firefox", "xpi")
