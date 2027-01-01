"""Unit tests for check_updates.py"""

import pytest
from policyengine_household_common.release_config import (
    parse_modal_release_config_from_body,
)

from check_updates import (
    PR_BODY_LIMIT,
    build_pr_body,
    find_updates,
    generate_changelog_fragments,
    get_changes_between_versions,
    get_current_versions,
    parse_changelog_md,
    parse_version,
    selected_packages,
    update_pyproject_content,
)

RUN_URL = "https://github.example/runs/1"
US_UPDATE = {"policyengine_us": {"old": "1.0.0", "new": "1.5.0"}}
UK_UPDATE = {"policyengine_uk": {"old": "2.0.0", "new": "3.0.0"}}


class TestParseVersion:
    def test_simple_version(self):
        assert parse_version("1.2.3") == (1, 2, 3)

    def test_large_numbers(self):
        assert parse_version("10.20.30") == (10, 20, 30)

    def test_zero_version(self):
        assert parse_version("0.0.1") == (0, 0, 1)


class TestGetCurrentVersions:
    def test_extracts_underscore_version(self):
        pyproject_content = """
[project]
dependencies = [
    "policyengine_us==1.2.3",
]
"""
        versions = get_current_versions(pyproject_content)
        assert versions == {"policyengine_us": "1.2.3"}

    def test_extracts_hyphen_version(self):
        pyproject_content = """
[project]
dependencies = [
    "policyengine-us==4.5.6",
]
"""
        versions = get_current_versions(pyproject_content)
        assert versions == {"policyengine_us": "4.5.6"}

    def test_no_match_returns_empty(self):
        pyproject_content = """
[project]
dependencies = [
    "some_other_package==1.0.0",
]
"""
        versions = get_current_versions(pyproject_content)
        assert versions == {}


class TestFindUpdates:
    def test_finds_update_when_versions_differ(self):
        current = {"policyengine_us": "1.0.0"}
        latest = {"policyengine_us": "1.1.0"}
        updates = find_updates(current, latest)
        assert updates == {"policyengine_us": {"old": "1.0.0", "new": "1.1.0"}}

    def test_no_update_when_versions_match(self):
        current = {"policyengine_us": "1.0.0"}
        latest = {"policyengine_us": "1.0.0"}
        updates = find_updates(current, latest)
        assert updates == {}

    def test_handles_missing_package(self):
        current = {}
        latest = {"policyengine_us": "1.0.0"}
        updates = find_updates(current, latest)
        assert updates == {}

    def test_finds_updates_for_both_countries(self):
        current = {"policyengine_us": "1.9.0", "policyengine_uk": "2.0.0"}
        latest = {"policyengine_us": "1.10.0", "policyengine_uk": "3.0.0"}
        assert find_updates(current, latest) == {
            "policyengine_us": {"old": "1.9.0", "new": "1.10.0"},
            "policyengine_uk": {"old": "2.0.0", "new": "3.0.0"},
        }

    def test_never_moves_to_an_older_version(self):
        current = {"policyengine_us": "1.10.0"}
        latest = {"policyengine_us": "1.9.0"}
        assert find_updates(current, latest) == {}


class TestSelectedPackages:
    @pytest.mark.parametrize(
        ("countries", "packages"),
        [
            ("both", ["policyengine_us", "policyengine_uk"]),
            ("us", ["policyengine_us"]),
            ("uk", ["policyengine_uk"]),
        ],
    )
    def test_reads_the_choice(self, countries, packages):
        assert selected_packages(countries) == packages

    def test_rejects_an_unknown_choice(self):
        with pytest.raises(ValueError, match="ca"):
            selected_packages("ca")


class TestUpdatePyprojectContent:
    def test_updates_version_with_underscore(self):
        pyproject_content = '"policyengine_us==1.0.0"'
        updates = {"policyengine_us": {"old": "1.0.0", "new": "2.0.0"}}
        result = update_pyproject_content(pyproject_content, updates)
        assert result == '"policyengine_us==2.0.0"'

    def test_updates_version_with_hyphen(self):
        pyproject_content = '"policyengine-us==1.0.0"'
        updates = {"policyengine_us": {"old": "1.0.0", "new": "2.0.0"}}
        result = update_pyproject_content(pyproject_content, updates)
        assert result == '"policyengine-us==2.0.0"'

    def test_preserves_other_content(self):
        pyproject_content = """[project]
dependencies = [
    "flask==2.0.0",
    "policyengine_us==1.0.0",
    "requests==2.28.0",
]"""
        updates = {"policyengine_us": {"old": "1.0.0", "new": "1.5.0"}}
        result = update_pyproject_content(pyproject_content, updates)
        assert "flask==2.0.0" in result
        assert "policyengine_us==1.5.0" in result
        assert "requests==2.28.0" in result

    def test_keeps_another_package_with_the_same_version(self):
        content = '"policyengine_uk==1.0.0", "policyengine_us==1.0.0"'
        assert (
            update_pyproject_content(content, US_UPDATE)
            == '"policyengine_uk==1.0.0", "policyengine_us==1.5.0"'
        )

    @pytest.mark.parametrize(
        "content",
        ['"policyengine_us>=1.0.0"', '"policyengine_us==1.0.0"\n' * 2],
    )
    def test_fails_unless_one_pin_is_replaced(self, content):
        with pytest.raises(ValueError, match="policyengine_us"):
            update_pyproject_content(content, US_UPDATE)


class TestGetChangesBetweenVersions:
    def test_returns_empty_for_none_changelog(self):
        result = get_changes_between_versions(None, "1.0.0", "2.0.0")
        assert result == []

    def test_filters_entries_between_versions(self):
        changelog = [
            {"version": "2.0.0", "changes": {"changed": ["Breaking change"]}},
            {"version": "1.1.0", "changes": {"added": ["New feature"]}},
            {"version": "1.0.1", "changes": {"fixed": ["Bug fix"]}},
            {"version": "1.0.0", "changes": {"added": ["Initial"]}},
        ]
        result = get_changes_between_versions(changelog, "1.0.0", "1.1.0")
        # Should include 1.0.1 and 1.1.0, but not 1.0.0 or 2.0.0
        assert len(result) == 2
        assert result[0]["changes"]["added"] == ["New feature"]
        assert result[1]["changes"]["fixed"] == ["Bug fix"]

    def test_returns_empty_for_same_version(self):
        changelog = [
            {"version": "1.0.0", "changes": {"added": ["Initial"]}},
        ]
        result = get_changes_between_versions(changelog, "1.0.0", "1.0.0")
        assert result == []


class TestParseChangelogMd:
    def test_single_version(self):
        text = "## [1.0.0] - 2024-01-01\n\n### Added\n\n- Initial release\n"
        result = parse_changelog_md(text)
        assert len(result) == 1
        assert result[0]["version"] == "1.0.0"
        assert result[0]["changes"]["Added"] == ["Initial release"]

    def test_multiple_versions(self):
        text = (
            "## [1.1.0] - 2024-02-01\n\n### Added\n\n- New feature\n\n"
            "## [1.0.0] - 2024-01-01\n\n### Added\n\n- Initial release\n"
        )
        result = parse_changelog_md(text)
        assert len(result) == 2
        assert result[0]["version"] == "1.1.0"
        assert result[1]["version"] == "1.0.0"

    def test_multiple_categories(self):
        text = (
            "## [1.0.0] - 2024-01-01\n\n"
            "### Added\n\n- Feature A\n\n"
            "### Fixed\n\n- Bug B\n\n"
            "### Changed\n\n- Update C\n\n"
            "### Removed\n\n- Old thing D\n"
        )
        result = parse_changelog_md(text)
        assert len(result) == 1
        changes = result[0]["changes"]
        assert changes["Added"] == ["Feature A"]
        assert changes["Fixed"] == ["Bug B"]
        assert changes["Changed"] == ["Update C"]
        assert changes["Removed"] == ["Old thing D"]

    def test_dates_with_timestamps_ignored(self):
        text = "## [2.0.0] - 2024-06-15\n\n### Changed\n\n- Big update\n"
        result = parse_changelog_md(text)
        assert result[0]["version"] == "2.0.0"

    def test_h1_changelog_heading_ignored(self):
        text = (
            "# Changelog\n\n"
            "## [1.0.0] - 2024-01-01\n\n### Added\n\n- Something\n"
        )
        result = parse_changelog_md(text)
        assert len(result) == 1
        assert result[0]["version"] == "1.0.0"

    def test_empty_input(self):
        assert parse_changelog_md("") == []
        assert parse_changelog_md(None) == []

    def test_keeps_the_full_heading_and_later_rows_of_an_entry(self):
        text = (
            "## [3.0.0] - 2026-12-10\n\n### Breaking changes\n\n"
            "- First row.\n  Second row.\n\n- Next entry.\n"
        )
        result = parse_changelog_md(text)
        assert result[0]["changes"] == {
            "Breaking changes": ["First row.\n  Second row.", "Next entry."]
        }
        assert result[0]["text"] == text

    def test_drops_a_repeated_list_marker(self):
        # Many policyengine-uk entries start with "- - ".
        text = "## [3.0.0] - 2026-12-10\n\n### Fixed\n\n- - A fix.\n"
        result = parse_changelog_md(text)
        assert result[0]["changes"] == {"Fixed": ["A fix."]}


def entries(version, **changes):
    return [{"version": version, "text": "", "changes": changes}]


class TestBuildPrBody:
    @pytest.mark.parametrize(
        ("updates", "promotes"),
        [
            (US_UPDATE, True),
            (UK_UPDATE, False),
            ({**US_UPDATE, **UK_UPDATE}, True),
        ],
    )
    def test_only_a_us_update_moves_frontier_to_current(
        self, updates, promotes
    ):
        changes = {package: [] for package in updates}
        body = build_pr_body(updates, changes, RUN_URL)
        config = parse_modal_release_config_from_body(body)
        assert config.new_app_target == "frontier"
        assert config.promote_existing_frontier is promotes
        assert config.cleanup_target == "retired"

    def test_counts_all_changes_and_quotes_only_the_urgent_ones(self):
        changes = {
            "policyengine_uk": [
                {
                    "version": "3.0.0",
                    "text": "",
                    "changes": {
                        "Breaking changes": ["A new error."],
                        "Fixed": ["Fix one.", "Fix two."],
                        "Removed": ["An old variable."],
                    },
                }
            ]
        }
        body = build_pr_body(UK_UPDATE, changes, RUN_URL)
        assert "Breaking changes: 1, Fixed: 2, Removed: 1" in body
        assert "- A new error." in body
        assert "- An old variable." in body
        assert "Fix one." not in body
        assert f"]({RUN_URL})" in body

    def test_leaves_out_quotes_that_would_not_fit(self):
        changes = {
            "policyengine_uk": entries("3.0.0", Removed=["x" * PR_BODY_LIMIT])
        }
        body = build_pr_body(UK_UPDATE, changes, RUN_URL)
        assert len(body) < PR_BODY_LIMIT
        assert "Removed: 1" in body
        assert parse_modal_release_config_from_body(body)


class TestGenerateChangelogFragments:
    def test_writes_one_fragment_for_each_package(self):
        assert generate_changelog_fragments({**US_UPDATE, **UK_UPDATE}) == {
            "policyengine-us-1.5.0.changed.md": (
                "Update PolicyEngine US to 1.5.0.\n"
            ),
            "policyengine-uk-3.0.0.changed.md": (
                "Update PolicyEngine UK to 3.0.0.\n"
            ),
        }
