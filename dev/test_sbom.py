# SPDX-FileCopyrightText: 2026 missing-foss
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""dev/sbom.py: the release SBOM, and each way it refuses to write one.

    python3 -m unittest discover -v -s dev -p 'test_*.py'

The RealTrivy tests run the Trivy on the PATH and skip without one; CI
downloads the pinned Trivy and sets SBOM_REQUIRE_TRIVY, so they can't skip
there.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sbom  # noqa: E402

MANIFEST = {"domain": "trobar", "version": "1.2.3", "requirements": []}


def trivy_output(
    packages: list[tuple[str, str]] = (), extra: list[dict] | None = None
) -> dict:
    """What Trivy 0.77 writes for a requirements file holding these pins
    (measured: a file component appears only when there are pins)."""
    root = {
        "type": "application",
        "name": "/somewhere/requirements.txt",
        "bom-ref": "root-ref",
    }
    components, deps = [], []
    if packages:
        components.append(
            {"type": "application", "name": "requirements.txt", "bom-ref": "file-ref"}
        )
        deps.append({"ref": "root-ref", "dependsOn": ["file-ref"]})
        deps.append(
            {"ref": "file-ref", "dependsOn": [f"pkg:pypi/{n}@{v}" for n, v in packages]}
        )
    else:
        deps.append({"ref": "root-ref", "dependsOn": []})
    for name, version in packages:
        ref = f"pkg:pypi/{name}@{version}"
        components.append(
            {
                "type": "library",
                "name": name,
                "version": version,
                "purl": ref,
                "bom-ref": ref,
            }
        )
        deps.append({"ref": ref, "dependsOn": []})
    components += extra or []
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.7",
        "metadata": {"component": root},
        "components": components,
        "dependencies": deps,
        "vulnerabilities": [],
    }


class AssembleTests(unittest.TestCase):
    def test_no_requirements_gives_the_integration_alone(self):
        bom = sbom.assemble(trivy_output(), MANIFEST)
        self.assertEqual(
            bom["metadata"]["component"],
            {
                "type": "application",
                "bom-ref": "root-ref",
                "name": "trobar-ha",
                "version": "1.2.3",
                "purl": "pkg:generic/trobar-ha@1.2.3",
                "licenses": [{"license": {"id": "GPL-3.0-or-later"}}],
            },
        )
        self.assertEqual(bom["components"], [])
        self.assertEqual(bom["dependencies"], [{"ref": "root-ref", "dependsOn": []}])
        self.assertNotIn("/somewhere", json.dumps(bom))

    def test_a_requirement_is_listed_and_the_integration_depends_on_it(self):
        manifest = {**MANIFEST, "requirements": ["Some_Lib==2.0.1"]}
        bom = sbom.assemble(trivy_output([("some-lib", "2.0.1")]), manifest)
        self.assertEqual(
            [(c["name"], c["version"]) for c in bom["components"]],
            [("some-lib", "2.0.1")],
        )
        self.assertEqual(
            bom["dependencies"][0],
            {"ref": "root-ref", "dependsOn": ["pkg:pypi/some-lib@2.0.1"]},
        )
        self.assertNotIn("file-ref", json.dumps(bom))

    def test_it_refuses(self):
        # Each case gives the start of the message it must fail with, so that
        # a case refused for some other reason does not pass for this one.
        pinned = {**MANIFEST, "requirements": ["some-lib==2.0.1"]}
        nested = trivy_output([("some-lib", "2.0.1")])
        nested["components"] = [
            c | ({"components": [{"name": "inner"}]} if c.get("purl") else {})
            for c in nested["components"]
        ]
        planted = {"type": "library", "name": "evil", "version": "6.6"}
        in_file = trivy_output([("some-lib", "2.0.1")])
        in_file["components"] = [
            c | ({"components": [planted]} if c["name"] == "requirements.txt" else {})
            for c in in_file["components"]
        ]
        in_root = trivy_output()
        in_root["metadata"]["component"]["components"] = [planted]
        no_pins_but_a_file = trivy_output(
            extra=[{"type": "application", "name": "requirements.txt", "bom-ref": "f"}]
        )
        cases = {
            # Trivy's answer matches the requirement, so only the pin check
            # can refuse it.
            "a requirement with no exact pin": (
                trivy_output([("some-lib", "2")]),
                {**MANIFEST, "requirements": ["some-lib>=2"]},
                "a requirement that is not an exact pin",
            ),
            "a requirement declared twice": (
                trivy_output([("some-lib", "2.0.1")]),
                {**MANIFEST, "requirements": ["some-lib==2.0.1", "Some_Lib==2.0.1"]},
                "a requirement declared twice",
            ),
            "a pin Trivy missed": (
                trivy_output(),
                pinned,
                "Trivy's packages are not the manifest's pins: missing ['some-lib']",
            ),
            "a package the manifest doesn't declare": (
                trivy_output([("some-lib", "2.0.1"), ("other", "1.0")]),
                pinned,
                "Trivy's packages are not the manifest's pins: "
                "missing [], extra ['other']",
            ),
            "another version": (
                trivy_output([("some-lib", "2.0.2")]),
                pinned,
                "Trivy's packages are not the manifest's pins: missing [], extra [], "
                "other version ['some-lib']",
            ),
            "a package listed twice": (
                trivy_output([("some-lib", "2.0.1"), ("some_lib", "2.0.1")]),
                pinned,
                "Trivy listed a package twice",
            ),
            "a component that is not a package": (
                trivy_output(extra=[{"type": "file", "name": "x", "bom-ref": "x"}]),
                MANIFEST,
                "Trivy listed components other than",
            ),
            "a file component with no requirements": (
                no_pins_but_a_file,
                MANIFEST,
                "Trivy listed components other than",
            ),
            "a package that nests others": (
                nested,
                pinned,
                "a component nests others: some-lib",
            ),
            "a package nested in the requirements file": (
                in_file,
                pinned,
                "a component nests others: requirements.txt",
            ),
            "a package nested in Trivy's root": (
                in_root,
                MANIFEST,
                "a component nests others: /somewhere/requirements.txt",
            ),
            "no root component": (
                {**trivy_output(), "metadata": {}},
                MANIFEST,
                "Trivy's output has no root component",
            ),
            "another CycloneDX version": (
                {**trivy_output(), "specVersion": "1.6"},
                MANIFEST,
                "Trivy wrote CycloneDX 1.6",
            ),
            "no version in the manifest": (
                trivy_output(),
                {"requirements": []},
                "manifest.json has no version",
            ),
        }
        for name, (trivy_bom, manifest, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises(sbom.SbomError) as caught:
                    sbom.assemble(trivy_bom, manifest)
                self.assertTrue(
                    str(caught.exception).startswith(message), caught.exception
                )


class MainTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="trobar-ha-sbom-"))
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)

    def _fake_trivy(self, exit_code: int) -> str:
        """A trivy that writes valid output for the manifest, then exits."""
        fake = self.out / f"trivy-{exit_code}"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "out = sys.argv[sys.argv.index('--output') + 1]\n"
            f"open(out, 'w').write({json.dumps(json.dumps(trivy_output()))})\n"
            f"sys.exit({exit_code})\n"
        )
        fake.chmod(0o755)
        return str(fake)

    def test_trivy_exiting_with_an_error_writes_nothing(self):
        # The control: the same fake, exiting 0, gives an SBOM, so the exit
        # code alone is what refuses.
        self.assertEqual(
            sbom.main([str(self.out / "ok"), "--trivy", self._fake_trivy(0)]), 0
        )
        self.assertEqual(len(list((self.out / "ok").glob("*.cdx.json"))), 1)
        self.assertEqual(
            sbom.main([str(self.out / "files"), "--trivy", self._fake_trivy(1)]), 1
        )
        self.assertFalse((self.out / "files").exists())

    def test_no_trivy_at_all_writes_nothing(self):
        self.assertEqual(
            sbom.main(
                [str(self.out / "files"), "--trivy", str(self.out / "no-such-trivy")]
            ),
            1,
        )
        self.assertFalse((self.out / "files").exists())

    def test_trivy_is_not_run_on_a_requirement_that_is_not_a_pin(self):
        manifest = self.out / "manifest.json"
        manifest.write_text(json.dumps({**MANIFEST, "requirements": ["some-lib"]}))
        with (
            mock.patch.object(sbom, "MANIFEST", manifest),
            mock.patch.object(sbom, "run_trivy") as run,
        ):
            self.assertEqual(sbom.main([str(self.out / "files")]), 1)
        run.assert_not_called()
        self.assertFalse((self.out / "files").exists())


# CI sets SBOM_REQUIRE_TRIVY, so that a Trivy missing there fails these
# tests instead of skipping them.
class PinTests(unittest.TestCase):
    def test_ci_and_the_release_pin_the_same_trivy(self):
        # CI's workflow sits in a directory the published copy doesn't carry:
        # there, this has nothing to compare.
        root = Path(__file__).resolve().parent.parent
        release_file = root / ".github" / "workflows" / "release.yml"
        ci_files = [
            p
            for p in root.glob(".*/workflows/ci.yml")
            if p.parent.parent.name != ".github"
        ]
        if not ci_files:
            self.skipTest("no development CI workflow in this copy")
        self.assertEqual(len(ci_files), 1, ci_files)
        ci = ci_files[0].read_text()
        release = release_file.read_text()
        ci_pin = (
            re.search(r'^  TRIVY_VERSION: "([^"]+)"$', ci, re.M).group(1),
            re.search(r'^  TRIVY_SHA256: "([0-9a-f]{64})"$', ci, re.M).group(1),
        )
        release_pin = (
            re.search(r"^ +v=(\S+)$", release, re.M).group(1),
            re.search(r"^ +sha=([0-9a-f]{64})$", release, re.M).group(1),
        )
        self.assertEqual(ci_pin, release_pin)


@unittest.skipUnless(
    shutil.which("trivy") or os.environ.get("SBOM_REQUIRE_TRIVY"),
    "needs trivy on the PATH",
)
class RealTrivyTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="trobar-ha-sbom-"))
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)

    def _bom(self) -> dict:
        files = list(self.out.glob("*.cdx.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())

    def test_the_real_manifest(self):
        manifest = json.loads(sbom.MANIFEST.read_text())
        self.assertEqual(sbom.main([str(self.out)]), 0)
        self.assertTrue(
            (self.out / f"trobar-ha-{manifest['version']}.cdx.json").exists()
        )
        bom = self._bom()
        self.assertEqual(bom["specVersion"], "1.7")
        self.assertEqual(
            (
                bom["metadata"]["component"]["name"],
                bom["metadata"]["component"]["version"],
            ),
            ("trobar-ha", manifest["version"]),
        )
        self.assertEqual(
            sorted(c["name"] for c in bom["components"]),
            sorted(
                sbom.norm(r.split("==")[0]) for r in manifest.get("requirements", [])
            ),
        )
        self.assertNotIn(tempfile.gettempdir(), json.dumps(bom))

    def test_a_declared_requirement_reaches_the_sbom(self):
        # The manifest declares nothing today, so an empty list proves little
        # alone: a manifest with one pin shows the same run would list it.
        manifest = self.out / "manifest.json"
        manifest.write_text(
            json.dumps({**MANIFEST, "requirements": ["aiofiles==24.1.0"]})
        )
        with mock.patch.object(sbom, "MANIFEST", manifest):
            self.assertEqual(sbom.main([str(self.out)]), 0)
        bom = self._bom()
        self.assertEqual(
            [(c["name"], c["version"], c["purl"]) for c in bom["components"]],
            [("aiofiles", "24.1.0", "pkg:pypi/aiofiles@24.1.0")],
        )
        self.assertEqual(
            bom["dependencies"][0]["dependsOn"], ["pkg:pypi/aiofiles@24.1.0"]
        )


if __name__ == "__main__":
    unittest.main()
