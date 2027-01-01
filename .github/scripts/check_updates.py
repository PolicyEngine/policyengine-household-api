#!/usr/bin/env python3
"""
Prepare the weekly update of the US and UK country packages.

This script checks PyPI for newer versions of the country packages and
updates their pins, and the policyengine-core pin when the new versions
need it. It also writes the pull request's text and one list of changes
for each updated country.

Environment variables:
    COUNTRIES - `both` (the default), `us` or `uk`
    RUN_URL - address of the workflow run that holds the change lists
"""

import os
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path

import requests
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

# Packages to track
PACKAGES = ["policyengine_us", "policyengine_uk"]

# Map package names to GitHub repos
REPO_MAP = {
    "policyengine_us": "PolicyEngine/policyengine-us",
    "policyengine_uk": "PolicyEngine/policyengine-uk",
}

LABELS = {
    "policyengine_us": "US",
    "policyengine_uk": "UK",
    "policyengine_core": "Core",
}

PYPROJECT_PATH = Path("libs/household-api/pyproject.toml")
PR_BODY_PATH = Path("pr_body.md")
CHANGE_LISTS_DIR = Path("change-lists")
CHANGELOG_DIR = Path("changelog.d")

DEFAULT_RUN_URL = (
    "https://github.com/PolicyEngine/policyengine-household-api"
    "/actions/workflows/weekly-update.yaml"
)

# Entries under these changelog headings are quoted in the pull request
QUOTED_HEADINGS = ("Breaking changes", "Removed")

# GitHub refuses a pull request body longer than this
PR_BODY_LIMIT = 65_536

REQUEST_TIMEOUT_SECONDS = 30


def pypi_name(pkg):
    """Return the name that PyPI shows for a package."""
    return pkg.replace("_", "-")


def selected_packages(countries):
    """Return the packages to update for `both`, `us` or `uk`."""
    if countries == "both":
        return list(PACKAGES)
    package = f"policyengine_{countries}"
    if package not in PACKAGES:
        raise ValueError(f"Unknown choice of countries: {countries}")
    return [package]


def parse_version(version_str):
    """Parse a version string into a tuple of integers."""
    return tuple(map(int, version_str.split(".")))


def get_current_versions(pyproject_content, packages=PACKAGES):
    """Extract current package versions from pyproject.toml content."""
    current_versions = {}
    dependencies = tomllib.loads(pyproject_content)["project"].get(
        "dependencies", []
    )
    for pkg in packages:
        package_names = (pkg, pkg.replace("_", "-"))
        for dependency in dependencies:
            for package_name in package_names:
                if dependency.startswith(f"{package_name}=="):
                    current_versions[pkg] = dependency.split("==", 1)[1]
                    break
            if pkg in current_versions:
                break
    return current_versions


def get_latest_versions(packages):
    """Fetch the latest version of each package from PyPI."""
    latest_versions = {}
    for pkg in packages:
        response = requests.get(
            f"https://pypi.org/pypi/{pypi_name(pkg)}/json",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        latest_versions[pkg] = response.json()["info"]["version"]
    return latest_versions


def find_updates(current_versions, latest_versions):
    """Compare current and latest versions to find updates."""
    updates = {}
    for pkg in PACKAGES:
        if pkg in current_versions and pkg in latest_versions:
            if Version(latest_versions[pkg]) > Version(current_versions[pkg]):
                updates[pkg] = {
                    "old": current_versions[pkg],
                    "new": latest_versions[pkg],
                }
    return updates


def fetch_core_requirements(pkg, version):
    """Fetch the policyengine-core versions that a release accepts."""
    response = requests.get(
        f"https://pypi.org/pypi/{pypi_name(pkg)}/{version}/json",
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    requirements = [
        Requirement(value)
        for value in response.json()["info"].get("requires_dist") or []
    ]
    return [
        requirement.specifier
        for requirement in requirements
        if canonicalize_name(requirement.name) == "policyengine-core"
        and requirement.marker is None
    ]


def find_required_core_update(pyproject_content, country_versions):
    """Raise the core pin only when the country versions require it.

    `country_versions` holds the version of every country package after the
    update, including one that isn't changing, because they share one core.
    """
    core_requirements = [
        specifier
        for pkg, version in country_versions.items()
        for specifier in fetch_core_requirements(pkg, version)
    ]
    if not core_requirements:
        return {}

    current_version = get_current_versions(
        pyproject_content, packages=["policyengine_core"]
    )["policyengine_core"]
    if all(current_version in specifier for specifier in core_requirements):
        return {}

    response = requests.get(
        "https://pypi.org/pypi/policyengine-core/json",
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    candidates = [
        version
        for version, files in response.json()["releases"].items()
        if Version(version) > Version(current_version)
        and all(
            specifier.contains(version, prereleases=False)
            for specifier in core_requirements
        )
        and any(not file.get("yanked", False) for file in files)
    ]
    if not candidates:
        releases = " and ".join(
            f"{pypi_name(pkg)} {version}"
            for pkg, version in country_versions.items()
        )
        raise ValueError(
            f"No stable policyengine-core upgrade from {current_version} "
            f"satisfies {releases}. Running the update for one country may "
            "avoid this."
        )
    return {
        "policyengine_core": {
            "old": current_version,
            "new": min(candidates, key=Version),
        }
    }


def update_pyproject_content(pyproject_content, updates):
    """Update pyproject.toml content with new versions.

    Raises an error unless each package has exactly one pin to replace.
    """
    new_content = pyproject_content
    for pkg, versions in updates.items():
        pattern = (
            rf'("{pkg.replace("_", "[-_]")}==)'
            rf'{re.escape(versions["old"])}(")'
        )
        new_content, replaced = re.subn(
            pattern,
            rf"\g<1>{versions['new']}\g<2>",
            new_content,
        )
        if replaced != 1:
            raise ValueError(
                f"Expected one {pkg}=={versions['old']} pin, found {replaced}"
            )
    return new_content


def fetch_changelog(pkg):
    """Fetch changelog from GitHub for a package."""
    response = requests.get(
        f"https://raw.githubusercontent.com/{REPO_MAP[pkg]}/main/CHANGELOG.md",
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.text


def parse_changelog_md(text):
    """Parse a Keep a Changelog markdown file into structured entries.

    Returns a list of dicts like:
        [{"version": "1.2.3", "text": "## [1.2.3] - ...",
          "changes": {"Added": [...], "Fixed": [...]}}, ...]
    """
    if not text:
        return []

    entries = []
    current_entry = None
    current_category = None

    for line in text.splitlines():
        # Match version heading: ## [1.2.3] - 2024-01-01
        version_match = re.match(r"^##\s+\[(\d+\.\d+\.\d+)\]", line)
        if version_match:
            current_entry = {
                "version": version_match.group(1),
                "text": f"{line}\n",
                "changes": {},
            }
            entries.append(current_entry)
            current_category = None
            continue

        if current_entry is None:
            continue
        current_entry["text"] += f"{line}\n"

        # Match category heading: ### Added, ### Changed, etc.
        category_match = re.match(r"^###\s+(.+)", line)
        if category_match:
            current_category = category_match.group(1).strip()
            continue

        # Match list item: - Some change description
        item_match = re.match(r"^(?:-\s+)+(.+)", line)
        if item_match and current_category:
            current_entry["changes"].setdefault(current_category, [])
            current_entry["changes"][current_category].append(
                item_match.group(1)
            )
            continue

        # Match a later row of the same list item, which is indented
        items = current_entry["changes"].get(current_category)
        if items and re.match(r"^\s+\S", line):
            items[-1] += f"\n{line}"

    return entries


def get_changes_between_versions(changelog, old_version, new_version):
    """Extract changelog entries between old and new versions."""
    if not changelog:
        return []

    old_v = parse_version(old_version)
    new_v = parse_version(new_version)

    relevant_entries = []
    for entry in changelog:
        if "version" not in entry:
            continue
        version = parse_version(entry["version"])
        if old_v < version <= new_v:
            relevant_entries.append(entry)

    return relevant_entries


def release_block(updates):
    """Return the Modal release settings for the pull request.

    A US update moves the version on `frontier` to `current`, as every week.
    A UK-only update replaces `frontier` alone, so that the US version on
    `current` doesn't change between the weekly US updates.
    """
    promote = "true" if "policyengine_us" in updates else "false"
    return (
        "```yaml\n"
        "modal_release:\n"
        "  new_app_target: frontier\n"
        f"  promote_existing_frontier: {promote}\n"
        "  cleanup_target: retired\n"
        "```"
    )


def describe_changes(pkg, versions, entries, quote=True):
    """Describe one country's changes for the pull request."""
    counts = Counter()
    quoted = {heading: [] for heading in QUOTED_HEADINGS}
    for entry in entries:
        for heading, items in entry["changes"].items():
            counts[heading] += len(items)
            if heading in quoted:
                quoted[heading].extend(items)

    parts = [f"## {LABELS[pkg]}: {versions['old']} → {versions['new']}"]
    if counts:
        parts.append(
            ", ".join(
                f"{heading}: {count}"
                for heading, count in sorted(counts.items())
            )
        )
    else:
        parts.append("No changelog entries found between these versions.")
    if quote:
        parts.extend(
            f"### {heading}\n\n" + "\n".join(f"- {item}" for item in items)
            for heading, items in quoted.items()
            if items
        )
    return "\n\n".join(parts)


def build_pr_body(updates, changes, run_url):
    """Build the pull request body.

    It quotes breaking changes and removals, unless they would make the body
    too long for GitHub. The change lists hold every entry.
    """
    version_table = "| Package | Old version | New version |\n|---|---|---|"
    for pkg, versions in updates.items():
        version_table += (
            f"\n| {pypi_name(pkg)} | {versions['old']} | {versions['new']} |"
        )
    introduction = [
        "Automated weekly update of the country packages.",
        "Related to #1178",
        "## Modal Version Release",
        release_block(updates),
        "## Version Updates",
        version_table,
        "Every change is in the `change-lists` file attached to "
        f"[the workflow run]({run_url}), with one list for each country.",
    ]
    for quote in (True, False):
        body = "\n\n".join(
            introduction
            + [
                describe_changes(pkg, updates[pkg], entries, quote)
                for pkg, entries in changes.items()
            ]
        )
        if len(body) < PR_BODY_LIMIT:
            break
    return f"{body}\n"


def build_change_list(pkg, versions, entries):
    """Build one country's full list of changes, as its changelog has them."""
    title = f"# {pypi_name(pkg)} {versions['old']} → {versions['new']}"
    sections = "".join(entry["text"] for entry in entries)
    return (
        f"{title}\n\n"
        f"{sections or 'No changelog entries found between these versions.'}"
    )


def generate_changelog_fragments(updates):
    """Return this repo's towncrier fragments, by file name."""
    return {
        f"{pypi_name(pkg)}-{versions['new']}.changed.md": (
            f"Update PolicyEngine {LABELS[pkg]} to {versions['new']}.\n"
        )
        for pkg, versions in updates.items()
    }


def write_github_output(key, value):
    """Write output to GitHub Actions output file."""
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as f:
            f.write(f"{key}={value}\n")


def main():
    """Main entry point for the script."""
    packages = selected_packages(os.environ.get("COUNTRIES") or "both")
    pyproject_content = PYPROJECT_PATH.read_text()

    current_versions = get_current_versions(pyproject_content)
    print(f"Current versions: {current_versions}")
    unpinned = [pkg for pkg in PACKAGES if pkg not in current_versions]
    if unpinned:
        raise ValueError(f"No exact pin found for {', '.join(unpinned)}")

    latest_versions = get_latest_versions(packages)
    print(f"Latest versions: {latest_versions}")

    updates = find_updates(current_versions, latest_versions)
    if not updates:
        print("No updates available.")
        write_github_output("has_updates", "false")
        return 0

    # Every download comes before the first write, so that a failed one
    # leaves nothing half updated.
    changes = {
        pkg: get_changes_between_versions(
            parse_changelog_md(fetch_changelog(pkg)),
            versions["old"],
            versions["new"],
        )
        for pkg, versions in updates.items()
    }
    new_versions = {pkg: versions["new"] for pkg, versions in updates.items()}
    updates.update(
        find_required_core_update(
            pyproject_content, {**current_versions, **new_versions}
        )
    )
    print(f"Updates available: {updates}")

    PYPROJECT_PATH.write_text(
        update_pyproject_content(pyproject_content, updates)
    )
    PR_BODY_PATH.write_text(
        build_pr_body(
            updates, changes, os.environ.get("RUN_URL") or DEFAULT_RUN_URL
        )
    )
    CHANGE_LISTS_DIR.mkdir(exist_ok=True)
    for pkg, entries in changes.items():
        change_list_path = CHANGE_LISTS_DIR / f"{LABELS[pkg].lower()}.md"
        change_list_path.write_text(
            build_change_list(pkg, updates[pkg], entries)
        )
    CHANGELOG_DIR.mkdir(exist_ok=True)
    for name, fragment in generate_changelog_fragments(updates).items():
        (CHANGELOG_DIR / name).write_text(fragment)

    write_github_output("has_updates", "true")
    write_github_output(
        "updates_summary",
        ", ".join(
            f"{pypi_name(pkg)} {versions['new']}"
            for pkg, versions in updates.items()
        ),
    )

    print("Updates prepared successfully!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
