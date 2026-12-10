"""gr2's PyPI page shows its licence only if pyproject says so and the licence file ships.

PEP 639 (setuptools>=77): `license = "MIT"` becomes the wheel's License-Expression and every
`license-files` path becomes a License-File. setuptools refuses a license-files path outside the
project directory, so gr2/LICENSE is a copy of the repo root's LICENSE; this test pins the copy so
it cannot drift from the root file.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

GR2 = Path(__file__).resolve().parents[1]
ROOT = GR2.parent


def _project() -> dict:
    return tomllib.loads((GR2 / "pyproject.toml").read_text(encoding="utf-8"))


def test_pyproject_declares_the_mit_licence() -> None:
    assert _project()["project"].get("license") == "MIT"


def test_every_license_file_is_declared_and_exists() -> None:
    files = _project()["project"].get("license-files")
    assert files, "license-files is missing, so the wheel carries no licence file"
    for name in files:
        assert (GR2 / name).is_file(), f"license-files names {name}, which is not in gr2/"


def test_the_gr2_licence_is_a_byte_copy_of_the_repo_root() -> None:
    assert (GR2 / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_the_build_requires_a_setuptools_that_reads_pep_639() -> None:
    requires = _project()["build-system"]["requires"]
    assert "setuptools>=77.0" in requires, requires


def _setuptools_requirement(requirements: list[str]) -> list[str]:
    return [r for r in requirements if r.replace(" ", "").startswith("setuptools")]


def test_the_dev_extra_floor_matches_the_build_floor() -> None:
    # test_version_build_stamp.py builds wheels with the test interpreter's own setuptools, so a dev
    # environment below the build-system floor cannot build this pyproject (76.1.0 refuses the string
    # `license`). The two floors must be one number.
    project = _project()
    build = _setuptools_requirement(project["build-system"]["requires"])
    dev = _setuptools_requirement(project["project"]["optional-dependencies"]["dev"])
    assert build and dev and build == dev, (build, dev)
