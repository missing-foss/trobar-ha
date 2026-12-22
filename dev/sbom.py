#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 missing-foss
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write the release's SBOM: trobar-ha-<version>.cdx.json, CycloneDX 1.7.

    python3 dev/sbom.py OUT_DIR [--trivy PATH]

A release here is source only, so the SBOM describes the integration as Home
Assistant installs it: custom_components/trobar, at manifest.json's version,
and the Python packages its manifest's "requirements" declare, which Home
Assistant installs with it. Trivy reads exactly those requirements, never
requirements-dev.txt: the dev tools do not ship.

The manifest declares no requirements today, so the SBOM lists the
integration itself and no other component: the absence is stated, not
implied (the handbook's release convention).

It fails closed, writing nothing, when Trivy can't run or exits with an
error, when a requirement is not an exact pin, when the packages Trivy lists
are not exactly the manifest's pins (a package with no version fails here),
when Trivy lists anything else, when a component is listed twice, or when
any component, the root included, nests others.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "custom_components" / "trobar" / "manifest.json"
APP = "trobar-ha"
LICENSE = "GPL-3.0-or-later"
SPEC = "1.7"

_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+!-]*)$")


class SbomError(Exception):
    """The SBOM can't be trusted, so none is written."""


def norm(name: str) -> str:
    """A package name as PEP 503 compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(requirements: list) -> dict[str, str]:
    """name (normalised) -> version, from the manifest's requirements.

    A requirement that is not an exact pin fails: Trivy leaves out what has
    no version, so it would be missing from both sides of the comparison,
    and from the SBOM."""
    out: dict[str, str] = {}
    for req in requirements:
        m = _PIN.match(req.strip()) if isinstance(req, str) else None
        if not m:
            raise SbomError(f"a requirement that is not an exact pin: {req!r}")
        name = norm(m.group(1))
        if name in out:
            raise SbomError(f"a requirement declared twice: {m.group(1)}")
        out[name] = m.group(2)
    return out


def run_trivy(trivy: str, requirements: list) -> dict:
    """Trivy on a requirements file holding the manifest's requirements and
    nothing else."""
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp) / "requirements.txt"
        req.write_text("".join(f"{r}\n" for r in requirements))
        out = Path(tmp) / "trivy.cdx.json"
        try:
            result = subprocess.run(
                [
                    trivy,
                    "fs",
                    "--quiet",
                    "--format",
                    "cyclonedx",
                    "--output",
                    str(out),
                    str(req),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as e:
            raise SbomError(f"Trivy could not be run: {e}") from e
        if result.returncode != 0 or not out.exists():
            raise SbomError(
                f"Trivy failed ({result.returncode}): {result.stderr.strip()[-500:]}"
            )
        return json.loads(out.read_text())


def assemble(trivy_bom: dict, manifest: dict) -> dict:
    """The SBOM from Trivy's output and the manifest."""
    version = manifest.get("version")
    if not version:
        raise SbomError("manifest.json has no version")
    want = pins(manifest.get("requirements", []))
    if trivy_bom.get("specVersion") != SPEC:
        raise SbomError(
            f"Trivy wrote CycloneDX {trivy_bom.get('specVersion')}, not {SPEC}"
        )
    root = trivy_bom.get("metadata", {}).get("component")
    if not root or not root.get("bom-ref"):
        raise SbomError("Trivy's output has no root component")
    # Trivy's root and its requirements-file component are replaced below, so
    # anything nested in them would vanish unseen; a nested package would be
    # left out of the comparison. Nothing nested is accepted, anywhere.
    for c in [root, *trivy_bom.get("components", [])]:
        if c.get("components"):
            raise SbomError(f"a component nests others: {c.get('name')}")
    packages, others = [], []
    for c in trivy_bom.get("components", []):
        (packages if c.get("purl", "").startswith("pkg:pypi/") else others).append(c)
    names = [norm(c.get("name", "")) for c in packages]
    if len(names) != len(set(names)):
        twice = sorted({n for n in names if names.count(n) > 1})
        raise SbomError(f"Trivy listed a package twice: {twice}")
    got = {norm(c["name"]): c.get("version") for c in packages}
    if got != want:
        missing = sorted(set(want) - set(got))
        extra = sorted(set(got) - set(want))
        differ = sorted(k for k in set(got) & set(want) if got[k] != want[k])
        raise SbomError(
            "Trivy's packages are not the manifest's pins: "
            f"missing {missing}, extra {extra}, other version {differ}"
        )
    # Trivy's root is the scan, depending on the requirements file it was
    # given, which depends on the packages; with no requirements there is no
    # file component. The SBOM's subject is the integration itself: the root
    # keeps its bom-ref, takes the integration's name, version and licence,
    # and depends on the packages directly.
    files = [c for c in others if c.get("type") == "application"]
    if len(others) != len(files) or len(files) != (1 if want else 0):
        raise SbomError(
            "Trivy listed components other than the requirements file and "
            f"packages: {[c.get('name') for c in others]}"
        )
    bom = dict(trivy_bom)
    bom["metadata"] = dict(trivy_bom["metadata"])
    bom["metadata"]["component"] = {
        "type": "application",
        "bom-ref": root["bom-ref"],
        "name": APP,
        "version": version,
        "purl": f"pkg:generic/{APP}@{version}",
        "licenses": [{"license": {"id": LICENSE}}],
    }
    bom["components"] = packages
    gone = {root["bom-ref"]} | {c["bom-ref"] for c in files}
    deps = [d for d in trivy_bom.get("dependencies", []) if d.get("ref") not in gone]
    deps.insert(
        0, {"ref": root["bom-ref"], "dependsOn": [c["bom-ref"] for c in packages]}
    )
    bom["dependencies"] = deps
    return bom


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--trivy", default="trivy")
    args = ap.parse_args(argv)
    manifest = json.loads(MANIFEST.read_text())
    try:
        pins(manifest.get("requirements", []))  # before Trivy sees them
        bom = assemble(
            run_trivy(args.trivy, manifest.get("requirements", [])), manifest
        )
    except SbomError as e:
        print(f"sbom: FAIL -- {e}", file=sys.stderr)
        return 1
    args.out_dir.mkdir(parents=True, exist_ok=True)
    path = args.out_dir / f"{APP}-{manifest['version']}.cdx.json"
    path.write_text(json.dumps(bom, indent=2, ensure_ascii=False) + "\n")
    count = len(bom["components"])
    print(f"sbom: {path.name}: {APP} {manifest['version']}, {count} other component(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
