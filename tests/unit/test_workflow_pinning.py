"""Keep external actions pinned and workflow tokens narrowly scoped."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

JOB_PERMISSIONS = {
    "release.yml": {"release": {"contents": "write"}},
    "auto-fix.yml": {"auto-fix": {"contents": "write", "pull-requests": "write"}},
    "ci.yml": {"coverage-comment": {"contents": "read", "pull-requests": "write"}},
}


@pytest.mark.parametrize("filename", JOB_PERMISSIONS)
def test_external_actions_are_pinned(filename: str) -> None:
    workflow = yaml.safe_load((WORKFLOWS / filename).read_text())
    for job in workflow["jobs"].values():
        for entry in [job, *job.get("steps", [])]:
            uses = entry.get("uses")
            if uses and not uses.startswith("./"):
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), uses


@pytest.mark.parametrize("filename", JOB_PERMISSIONS)
def test_workflow_permissions_are_scoped(filename: str) -> None:
    workflow = yaml.safe_load((WORKFLOWS / filename).read_text())
    assert workflow["permissions"] == {"contents": "read"}
    overrides = {name: job["permissions"] for name, job in workflow["jobs"].items() if "permissions" in job}
    assert overrides == JOB_PERMISSIONS[filename]
