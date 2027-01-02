"""Independent core/optional dependency and reviewed CVE policies."""
import tomllib
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_test_dependencies_are_group_only_in_manifest_and_lock():
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    hermes = next(package for package in lock["package"] if package["name"] == manifest["project"]["name"])
    assert manifest["tool"]["uv"]["default-groups"] == []
    assert "dev" in manifest["dependency-groups"]
    assert "dev" not in manifest["project"]["optional-dependencies"]
    assert "dev" in hermes["dev-dependencies"]
    assert "dev" not in hermes.get("optional-dependencies", {})


def test_core_and_optional_speech_dependencies():
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    core = {Requirement(dep).name for dep in project["dependencies"]}
    assert "packaging" in core  # Runtime code imports it directly, not transitively.
    assert "faster-whisper" not in core

    assert "faster-whisper" in {
        Requirement(dep).name for dep in project["optional-dependencies"]["whisper"]
    }


def test_packaging_is_declared_on_every_supported_python():
    """The HF image runs Debian system Python 3.13 with `uv sync --no-dev`. A packaging
    requirement gated on 3.14+ leaves plugin discovery without the module, so no profile
    adapter starts. The direct import must be covered on every supported interpreter."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = [Requirement(dep) for dep in project["dependencies"]
                    if Requirement(dep).name == "packaging"]
    assert requirements
    base = default_environment()
    for version in ("3.11", "3.12", "3.13", "3.14"):
        env = {**base, "python_version": version, "python_full_version": f"{version}.0"}
        assert any(req.marker is None or req.marker.evaluate(env) for req in requirements), version


def test_defusedxml_is_declared_on_every_supported_python():
    """read_extract and the Windows gateway paths import defusedxml directly at
    call time on every interpreter; a 3.14+-only requirement leaves DOCX/XLSX
    extraction dead on the 3.11 host. Same twin-marker shape as packaging."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = [Requirement(dep) for dep in project["dependencies"]
                    if Requirement(dep).name == "defusedxml"]
    assert requirements
    base = default_environment()
    for version in ("3.11", "3.12", "3.13", "3.14"):
        env = {**base, "python_version": version, "python_full_version": f"{version}.0"}
        assert any(req.marker is None or req.marker.evaluate(env) for req in requirements), version


def test_starlette_server_pins_and_lock_exclude_cve_2026_48710():
    # BadHost's reviewed fixed boundary is independent of today's exact pin.
    floor = Version("1.0.1")
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    found = set()
    for extra, specs in metadata["project"]["optional-dependencies"].items():
        for requirement in map(Requirement, specs):
            if requirement.name != "starlette":
                continue
            pins = list(requirement.specifier)
            assert len(pins) == 1 and pins[0].operator == "==", (extra, requirement)
            assert Version(pins[0].version) >= floor, (extra, requirement)
            found.add(extra)
    assert {"web", "mcp", "computer-use"} <= found
    dev = [req for req in map(Requirement, metadata["dependency-groups"]["dev"])
           if req.name == "starlette"]
    assert len(dev) == 1
    pins = list(dev[0].specifier)
    assert len(pins) == 1 and pins[0].operator == "==" and Version(pins[0].version) >= floor
    versions = [Version(row["version"]) for row in lock["package"] if row["name"] == "starlette"]
    assert versions and all(version >= floor for version in versions)


CA_TRUST_PACKAGES = {"certifi"}
# Temporary quarantine exemptions for reviewed releases inside the 14-day window.
# Each entry maps package -> (reviewed_version, fixed_utc_cutoff_rfc3339),
# recording the reviewed release; under this fork's policy the package itself
# is exempted with `false` in [tool.uv.exclude-newer-package] (exact pins are
# exempt, see the test below). Remove each entry once its release is >= 14 days old.
TEMPORARY_RELEASE_AGE_EXEMPTIONS: dict[str, tuple[str, str]] = {}


def test_every_dependency_is_held_to_one_fourteen_day_release_age():
    """Fork policy: deps must be >= 14 days old when locked, exact pins exempt.

    Upstream moved to a 3-day window with only certifi exempt (Teknium ruling).
    This fork keeps 14 days with every exact pin exempt, because the fork
    exact-pins at least one dependency to a version published days before each
    release (observed v0.20.0 -> v0.20.6: snowballstemmer, psutil, fastapi /
    uvicorn and messaging pins all bricked `hermes update` for two weeks until
    the window passed). An exact pin cannot move without a reviewed bump, so
    the cutoff adds zero float protection for it — the pin bump WAS the review
    — while it can still brick installs. The check runs at lock time only, so
    users never need a mirror that serves upload times.
    """
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    uv = manifest["tool"]["uv"]
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert uv["exclude-newer"] == "14 days"
    exempt = uv.get("exclude-newer-package", {})
    assert all(value is False for value in exempt.values()), exempt
    assert CA_TRUST_PACKAGES <= {name for name, value in exempt.items() if value is False}
    assert set(TEMPORARY_RELEASE_AGE_EXEMPTIONS) <= set(exempt)
    assert lock["options"].get("exclude-newer-span") == "P14D"
    assert lock["options"].get("exclude-newer-package", {}) == exempt


def test_httpx2_pins_and_lock_exclude_ghsa_7mj9_2mp8_4m2p_family():
    # 2.12.0 is the first httpx2/httpcore2 release clear of GHSA-7mj9-2mp8-4m2p,
    # GHSA-f2fp-rgf2-35cp, GHSA-h4x7-gw46-3wm6, GHSA-pf96-p4fj-6566 and
    # GHSA-8xx6-hgc6-gc2m; the boundary is independent of today's exact pin.
    floor = Version("2.12.0")
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    declared = dict(metadata["project"]["optional-dependencies"])
    declared["group:dev"] = metadata["dependency-groups"]["dev"]
    found = set()
    for where, specs in declared.items():
        for requirement in map(Requirement, specs):
            if requirement.name != "httpx2":
                continue
            pins = list(requirement.specifier)
            assert len(pins) == 1 and pins[0].operator == "==", (where, requirement)
            assert Version(pins[0].version) >= floor, (where, requirement)
            found.add(where)
    assert {"mcp", "computer-use", "group:dev"} <= found
    for name in ("httpx2", "httpcore2"):
        versions = [Version(row["version"]) for row in lock["package"] if row["name"] == name]
        assert versions and all(version >= floor for version in versions), (name, versions)


def test_core_multipart_range_and_lock_exclude_releases_with_known_advisories():
    # 0.0.31 is the first python-multipart release clear of GHSA-5rvq-cxj2-64vf and
    # GHSA-v9pg-7xvm-68hf. The core range must refuse older releases by itself, without
    # relying on today's lock or on the exact pin in the `web` extra.
    metadata = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    core = [req for req in map(Requirement, metadata["project"]["dependencies"])
            if req.name == "python-multipart"]
    assert len(core) == 1
    assert "0.0.30" not in core[0].specifier
    versions = [row["version"] for row in lock["package"] if row["name"] == "python-multipart"]
    assert versions and all(version in core[0].specifier for version in versions)
