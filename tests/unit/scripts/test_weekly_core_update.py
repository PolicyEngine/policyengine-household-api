from unittest.mock import Mock

import pytest
import requests

NEW_US = {"policyengine_us": "2.17.2", "policyengine_uk": "2.88.18"}
NEW_US_AND_UK = {"policyengine_us": "2.17.2", "policyengine_uk": "3.29.3"}


@pytest.mark.parametrize("name", ["policyengine-core", "policyengine_core"])
def test_bumps_core_to_smallest_compatible_release(
    check_updates, weekly_project, pypi_metadata, mock_pypi, name
):
    pypi_metadata["https://pypi.org/pypi/policyengine-us/2.17.2/json"]["info"][
        "requires_dist"
    ] = [f"{name}>=3.32.8"]

    assert check_updates.find_required_core_update(
        weekly_project.read_text(), NEW_US
    ) == {"policyengine_core": {"old": "3.30.3", "new": "3.32.8"}}


def test_keeps_compatible_core_without_fetching_releases(
    check_updates, weekly_project, mock_pypi
):
    content = weekly_project.read_text().replace("3.30.3", "3.32.9")

    assert check_updates.find_required_core_update(content, NEW_US) == {}
    assert mock_pypi.call_count == 2


def test_respects_bounds_and_excludes_unavailable_releases(
    check_updates, weekly_project, pypi_metadata, mock_pypi
):
    pypi_metadata["https://pypi.org/pypi/policyengine-us/2.17.2/json"]["info"][
        "requires_dist"
    ] = ["policyengine-core>=3.32.8,<3.33,!=3.32.9"]
    pypi_metadata["https://pypi.org/pypi/policyengine-core/json"][
        "releases"
    ] = {
        "3.32.8": [{"yanked": True}],
        "3.32.9": [{"yanked": False}],
        "3.32.10rc1": [{"yanked": False}],
        "3.32.10.dev1": [{"yanked": False}],
        "3.32.10": [],
        "3.32.11": [{"yanked": False}],
        "3.33.0": [{"yanked": False}],
    }

    assert (
        check_updates.find_required_core_update(
            weekly_project.read_text(), NEW_US
        )["policyengine_core"]["new"]
        == "3.32.11"
    )


@pytest.mark.parametrize(
    "requirements",
    [None, ["pandas>=3"], ['policyengine-core>=4; extra == "dev"']],
)
def test_no_core_update_without_unconditional_requirement(
    check_updates, weekly_project, pypi_metadata, mock_pypi, requirements
):
    for release in ("policyengine-us/2.17.2", "policyengine-uk/2.88.18"):
        pypi_metadata[f"https://pypi.org/pypi/{release}/json"]["info"][
            "requires_dist"
        ] = requirements

    assert (
        check_updates.find_required_core_update(
            weekly_project.read_text(), NEW_US
        )
        == {}
    )
    assert mock_pypi.call_count == 2


def test_fails_when_no_compatible_core_upgrade_exists(
    check_updates, weekly_project, pypi_metadata, mock_pypi
):
    pypi_metadata["https://pypi.org/pypi/policyengine-core/json"][
        "releases"
    ] = {"3.30.3": [{"yanked": False}]}

    with pytest.raises(
        ValueError, match="No stable policyengine-core upgrade"
    ):
        check_updates.find_required_core_update(
            weekly_project.read_text(), NEW_US
        )


def test_picks_a_core_release_that_both_countries_accept(
    check_updates, weekly_project, mock_pypi
):
    assert check_updates.find_required_core_update(
        weekly_project.read_text(), NEW_US_AND_UK
    ) == {"policyengine_core": {"old": "3.30.3", "new": "3.32.10"}}


def test_respects_a_limit_set_by_the_country_that_is_not_updated(
    check_updates, weekly_project, pypi_metadata, mock_pypi
):
    pypi_metadata["https://pypi.org/pypi/policyengine-uk/2.88.18/json"][
        "info"
    ]["requires_dist"] = ["policyengine-core>=3.30.1,<3.32"]

    with pytest.raises(ValueError, match="for one country"):
        check_updates.find_required_core_update(
            weekly_project.read_text(), NEW_US
        )


def test_main_updates_both_countries_and_core(
    check_updates,
    weekly_project,
    mock_pypi,
    latest_versions,
    changelogs,
    tmp_path,
):
    latest_versions(**NEW_US_AND_UK)

    assert check_updates.main() == 0

    content = weekly_project.read_text()
    assert '"policyengine_us==2.17.2"' in content
    assert '"policyengine_uk==3.29.3"' in content
    assert '"policyengine-core==3.32.10"' in content
    assert '"flask>=3.1.3"' in content

    us_list = (tmp_path / "change-lists/us.md").read_text()
    assert "- US fix." in us_list
    assert "UK" not in us_list and "Old US entry" not in us_list
    uk_list = (tmp_path / "change-lists/uk.md").read_text()
    assert "- UK removal.\n  Use the new name." in uk_list
    assert "US" not in uk_list and "Old UK entry" not in uk_list

    body = (tmp_path / "pr_body.md").read_text()
    assert "| policyengine-us | 2.9.0 | 2.17.2 |" in body
    assert "| policyengine-uk | 2.88.18 | 3.29.3 |" in body
    assert "| policyengine-core | 3.30.3 | 3.32.10 |" in body
    assert "promote_existing_frontier: true" in body
    assert "https://github.example/runs/1" in body

    fragments = {
        fragment.name: fragment.read_text()
        for fragment in (tmp_path / "changelog.d").iterdir()
    }
    assert fragments == {
        "policyengine-us-2.17.2.changed.md": (
            "Update PolicyEngine US to 2.17.2.\n"
        ),
        "policyengine-uk-3.29.3.changed.md": (
            "Update PolicyEngine UK to 3.29.3.\n"
        ),
        "policyengine-core-3.32.10.changed.md": (
            "Update PolicyEngine Core to 3.32.10.\n"
        ),
    }
    output = (tmp_path / "github-output").read_text()
    assert "has_updates=true" in output
    assert (
        "updates_summary=policyengine-us 2.17.2, policyengine-uk 3.29.3, "
        "policyengine-core 3.32.10" in output
    )


def test_main_updates_only_the_uk_when_the_us_is_current(
    check_updates,
    weekly_project,
    mock_pypi,
    latest_versions,
    changelogs,
    pypi_metadata,
    tmp_path,
):
    pypi_metadata["https://pypi.org/pypi/policyengine-us/2.9.0/json"] = {
        "info": {"requires_dist": ["policyengine-core>=3.30.3"]}
    }
    latest_versions(policyengine_us="2.9.0", policyengine_uk="3.29.3")

    assert check_updates.main() == 0

    content = weekly_project.read_text()
    assert '"policyengine_us==2.9.0"' in content
    assert '"policyengine_uk==3.29.3"' in content
    assert not (tmp_path / "change-lists/us.md").exists()
    assert (tmp_path / "change-lists/uk.md").exists()
    assert (
        "promote_existing_frontier: false"
        in (tmp_path / "pr_body.md").read_text()
    )


@pytest.mark.parametrize(
    ("countries", "updated", "unchanged"),
    [
        ("us", "policyengine_us==2.17.2", "policyengine_uk==2.88.18"),
        ("uk", "policyengine_uk==3.29.3", "policyengine_us==2.9.0"),
    ],
)
def test_main_updates_only_the_chosen_country(
    check_updates,
    weekly_project,
    mock_pypi,
    latest_versions,
    changelogs,
    pypi_metadata,
    monkeypatch,
    countries,
    updated,
    unchanged,
):
    pypi_metadata["https://pypi.org/pypi/policyengine-us/2.9.0/json"] = {
        "info": {"requires_dist": ["policyengine-core>=3.30.3"]}
    }
    latest_versions(**NEW_US_AND_UK)
    monkeypatch.setenv("COUNTRIES", countries)

    assert check_updates.main() == 0

    content = weekly_project.read_text()
    assert f'"{updated}"' in content
    assert f'"{unchanged}"' in content


def test_main_changes_nothing_when_both_countries_are_current(
    check_updates, weekly_project, mock_pypi, latest_versions, tmp_path
):
    original = weekly_project.read_text()
    latest_versions(policyengine_us="2.9.0", policyengine_uk="2.88.18")

    assert check_updates.main() == 0

    assert weekly_project.read_text() == original
    assert (tmp_path / "github-output").read_text() == "has_updates=false\n"
    mock_pypi.assert_not_called()


def test_main_fails_when_a_country_has_no_exact_pin(
    check_updates, weekly_project, mock_pypi, latest_versions
):
    weekly_project.write_text(
        weekly_project.read_text().replace(
            "policyengine_uk==2.88.18", "policyengine_uk>=2.88.18"
        )
    )
    latest_versions(**NEW_US_AND_UK)

    with pytest.raises(ValueError, match="policyengine_uk"):
        check_updates.main()


@pytest.mark.parametrize("failing_part", ["core requirement", "changelog"])
def test_a_failed_download_writes_nothing(
    check_updates,
    weekly_project,
    mock_pypi,
    latest_versions,
    changelogs,
    monkeypatch,
    tmp_path,
    failing_part,
):
    original = weekly_project.read_text()
    latest_versions(**NEW_US_AND_UK)
    unavailable = Mock(side_effect=requests.HTTPError("unavailable"))
    if failing_part == "core requirement":
        mock_pypi.side_effect = unavailable
    else:
        monkeypatch.setattr(check_updates, "fetch_changelog", unavailable)

    with pytest.raises(requests.HTTPError, match="unavailable"):
        check_updates.main()

    assert weekly_project.read_text() == original
    for name in ("pr_body.md", "change-lists", "changelog.d"):
        assert not (tmp_path / name).exists()


@pytest.mark.parametrize(
    "download", ["get_latest_versions", "fetch_changelog"]
)
def test_an_error_response_is_not_read_as_no_change(
    check_updates, monkeypatch, download
):
    response = Mock()
    response.raise_for_status.side_effect = requests.HTTPError("503")
    monkeypatch.setattr(
        check_updates.requests, "get", Mock(return_value=response)
    )
    argument = (
        ["policyengine_us"]
        if download == "get_latest_versions"
        else "policyengine_us"
    )

    with pytest.raises(requests.HTTPError, match="503"):
        getattr(check_updates, download)(argument)
