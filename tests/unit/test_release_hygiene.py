"""Release hygiene for the public package.

- release.yaml only fires on stable tags and grants the reusable CI job the
  permissions it declares (a called workflow cannot hold more than the caller).
- The publication boundary: no registry code ships in this repository.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release.yaml"
_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yaml"


def _load_workflow(path: Path) -> dict:
    wf = yaml.safe_load(path.read_text(encoding="utf-8"))
    wf["on"] = wf.pop(True, wf.get("on"))  # PyYAML parses bare `on` as True
    return wf


def _release_workflow() -> dict:
    return _load_workflow(_RELEASE_WORKFLOW)


def _gh_glob_to_regex(pattern: str) -> str:
    out = []
    for ch in pattern:
        if ch == ".":
            out.append(r"\.")
        elif ch == "*":
            out.append(".*")
        else:
            out.append(ch)
    return "^" + "".join(out) + "$"


def _release_tag_matches(tag: str) -> bool:
    patterns = _release_workflow()["on"]["push"]["tags"]
    return any(re.match(_gh_glob_to_regex(p), tag) for p in patterns)


def test_release_triggers_on_stable_tags():
    assert _release_tag_matches("v0.1.0")
    assert _release_tag_matches("v1.12.300")


def test_release_ignores_prerelease_tags():
    for tag in ("v0.1.0-staging.6", "v0.1.0rc1", "v0.1", "0.1.0"):
        assert not _release_tag_matches(tag), tag


def test_release_ci_gate_grants_ci_permissions():
    release_wf = _release_workflow()
    ci_wf = _load_workflow(_CI_WORKFLOW)
    called_perms = ci_wf.get("permissions", {})
    caller_perms = release_wf["jobs"]["ci"].get("permissions") or release_wf.get("permissions", {})
    for scope, level in called_perms.items():
        assert caller_perms.get(scope) == level, f"release.yaml must grant {scope}: {level} to ci.yaml"
    assert set(caller_perms) == set(called_perms), "release.yaml should not grant unused permissions to ci.yaml"


def test_github_release_waits_for_the_smoke_install_of_the_built_version():
    jobs = _release_workflow()["jobs"]
    assert set(jobs["release"]["needs"]) == {"publish", "smoke-pypi"}
    assert set(jobs["smoke-pypi"]["needs"]) == {"build", "publish"}
    assert jobs["smoke-pypi"]["env"]["VERSION"] == "${{ needs.build.outputs.version }}"
    steps = jobs["build"]["steps"]
    names = [step.get("name") for step in steps]
    # The version is read after the dry-run step rewrites it.
    assert names.index("Use a unique dev version for TestPyPI dry-runs") < names.index("Export the version being built")


def test_no_registry_code_in_public_repo():
    assert not (_REPO_ROOT / "src" / "fabricgate" / "registry").exists()


def test_pyproject_has_no_server_dependencies():
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = {re.split(r"[<>=!~\[ ]", d, maxsplit=1)[0].lower() for d in data["project"]["dependencies"]}
    assert names.isdisjoint({"fastapi", "uvicorn", "sqlalchemy", "alembic", "psycopg2-binary", "boto3"})


def test_fabricgate_is_a_namespace_package():
    """`fabricgate` must stay a PEP 420 namespace package (no __init__.py).

    The private registry distribution installs `fabricgate.registry` next to
    this package; a regular package here would shadow it.
    """
    assert not (_REPO_ROOT / "src" / "fabricgate" / "__init__.py").exists()
    assert (_REPO_ROOT / "src" / "fabricgate" / "_version.py").exists()


def test_version_module_matches_pyproject():
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    module = (_REPO_ROOT / "src" / "fabricgate" / "_version.py").read_text(encoding="utf-8")
    assert re.search(r'__version__ = "([^"]+)"', module).group(1) == pyproject
