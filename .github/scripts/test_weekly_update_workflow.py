"""Checks on the weekly US and UK update workflow and its shell scripts."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/weekly-update.yaml"
CREATE_PR = REPO_ROOT / ".github/scripts/create_pr.sh"
COMMIT = REPO_ROOT / ".github/scripts/commit-weekly-update.sh"


@pytest.fixture
def workflow():
    return yaml.safe_load(WORKFLOW_PATH.read_text())


@pytest.fixture
def steps(workflow):
    return {
        step["name"]: step
        for step in workflow["jobs"]["update-packages"]["steps"]
    }


def test_scheduled_runs_update_both_countries(workflow, steps):
    # YAML reads the unquoted key `on` as true.
    countries = workflow[True]["workflow_dispatch"]["inputs"]["countries"]
    assert countries["options"] == ["both", "us", "uk"]
    assert countries["default"] == "both"

    check = steps["Check for updates and write the change lists"]
    # `inputs` is empty on a scheduled run.
    assert check["env"]["COUNTRIES"] == "${{ inputs.countries || 'both' }}"
    assert "github.run_id" in check["env"]["RUN_URL"]


def test_attaches_the_change_lists(steps):
    upload = steps["Attach the change lists"]
    assert upload["uses"] == "actions/upload-artifact@v7"
    assert upload["with"]["path"] == "change-lists/"
    assert upload["with"]["if-no-files-found"] == "error"


@pytest.fixture
def run_create_pr(tmp_path):
    """Run create_pr.sh with a `gh` that records its arguments."""

    def run(existing_pull_request):
        (tmp_path / "pr_body.md").write_text("The body.\n")
        calls = tmp_path / "calls"
        gh = tmp_path / "gh"
        gh.write_text(
            "#!/bin/bash\n"
            f'echo "$@" >> "{calls}"\n'
            f'if [ "$2" = list ]; then echo "{existing_pull_request}"; fi\n'
        )
        gh.chmod(0o755)
        environment = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
        }
        subprocess.run(
            ["bash", str(CREATE_PR)],
            cwd=tmp_path,
            env=environment,
            check=True,
        )
        return calls.read_text()

    return run


def test_creates_a_pull_request_from_the_written_body(run_create_pr):
    calls = run_create_pr("")
    assert "pr create" in calls
    assert "--body-file pr_body.md" in calls


def test_updates_the_open_pull_request(run_create_pr):
    calls = run_create_pr("17")
    assert "pr create" not in calls
    assert "--method PATCH /repos/{owner}/{repo}/pulls/17" in calls
    assert "-F body=@pr_body.md" in calls


def test_both_scripts_use_the_same_branch():
    branches = {
        row
        for script in (CREATE_PR, COMMIT)
        for row in script.read_text().splitlines()
        if row.startswith("BRANCH_NAME=")
    }
    assert branches == {'BRANCH_NAME="bot/weekly-country-update"'}
