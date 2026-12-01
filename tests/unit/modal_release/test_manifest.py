from copy import deepcopy
from datetime import datetime, timezone
from itertools import product
from string import ascii_letters, digits

from hypothesis import given, strategies as st
import pytest

from policyengine_household_common.analytics_migration import (
    ANALYTICS_ALEMBIC_MINIMUM_REVISION,
)
from policyengine_household_common.release_manifest import (
    MANIFEST_SCHEMA_VERSION,
    WorkerResourceProfile,
    active_app_deployments,
    apply_release_config,
    build_app_reference,
    build_app_name,
    cleanup_app_names_for_target,
    current_package_versions,
    prune_cleaned_retired_apps,
    require_active_current_and_frontier,
    rewrite_existing_manifest_for_storage,
    rewrite_manifest_for_storage,
    validate_manifest,
)
from policyengine_household_common import (
    release_manifest as manifest_module,
)
from policyengine_household_common.release_config import (
    CleanupTarget,
    ModalReleaseConfig,
    ModalReleaseConfigError,
    NewAppTarget,
)


def _app(name, *, uk="2.31.0", us="1.691.1"):
    return {
        "app_name": name,
        "package_versions": {"uk": uk, "us": us},
        "deployed_at": "2026-01-01T00:00:00+00:00",
    }


APP_NAMES = st.sampled_from(("app-a", "app-b", "app-c"))
VERSIONS = st.text(
    alphabet=ascii_letters + digits + "._-+!", min_size=1, max_size=24
)
PACKAGE_VERSIONS = st.fixed_dictionaries({"uk": VERSIONS, "us": VERSIONS})
TIMESTAMPS = st.datetimes(timezones=st.just(timezone.utc)).map(
    datetime.isoformat
)
APP_FIELDS = {
    "app_name": APP_NAMES,
    "package_versions": PACKAGE_VERSIONS,
    "deployed_at": TIMESTAMPS,
}
REVISION = st.none() | st.text(alphabet=digits + "_", max_size=16)
ANALYTICS_FIELDS = {
    "analytics_migration_minimum_revision": REVISION,
    "analytics_database_revision": REVISION,
}
APP_REFERENCES = st.fixed_dictionaries(APP_FIELDS, optional=ANALYTICS_FIELDS)
RETIRED_REFERENCES = st.builds(
    dict,
    APP_REFERENCES,
    retired_at=TIMESTAMPS,
    retirement_reason=st.sampled_from(
        ("replaced-current", "replaced-frontier", "frontier-cleared")
    ),
)
MANIFESTS = st.fixed_dictionaries(
    {
        "schema_version": st.just(MANIFEST_SCHEMA_VERSION),
        "current": st.none() | APP_REFERENCES,
        "frontier": st.none() | APP_REFERENCES,
        "retired": st.lists(RETIRED_REFERENCES, max_size=4),
    }
)


def _release_configs(allow_active_cleanup):
    valid = []
    for fields in product(NewAppTarget, (False, True), CleanupTarget):
        config = ModalReleaseConfig(*fields)
        try:
            config.validate(allow_active_cleanup=allow_active_cleanup)
        except ModalReleaseConfigError:
            continue
        valid.append(config)
    return st.permutations(valid)


@given(manifest=st.none() | MANIFESTS)
def test_validation_is_idempotent_and_preserves_input(manifest):
    before = deepcopy(manifest)

    validated = validate_manifest(manifest)

    assert manifest == before
    assert validate_manifest(validated) == validated
    if manifest is not None:
        assert validated == before


@pytest.mark.parametrize(
    "configs",
    (_release_configs(False), _release_configs(True)),
    ids=("pr-configs", "active-cleanup-allowed"),
)
@given(manifest=MANIFESTS, new_app=APP_REFERENCES, data=st.data())
def test_release_transition_properties(configs, manifest, new_app, data):
    # Generate the order while exercising every valid config per manifest.
    for config in data.draw(configs, label="release configs"):
        _assert_transition_properties(manifest, config, new_app)


def _assert_transition_properties(manifest, config, new_app):
    before = deepcopy(manifest)
    new_app_before = deepcopy(new_app)
    timestamp = "2026-01-02T00:00:00+00:00"

    try:
        if config.promote_existing_frontier and before["frontier"] is None:
            with pytest.raises(ValueError, match="without an active frontier"):
                apply_release_config(
                    manifest, config, new_app=new_app, timestamp=timestamp
                )
            return
        updated = apply_release_config(
            manifest, config, new_app=new_app, timestamp=timestamp
        )
    finally:
        assert manifest == before
        assert new_app == new_app_before

    assert validate_manifest(updated) == updated
    retired = updated["retired"]
    assert retired[: len(before["retired"])] == before["retired"]
    newly_retired = retired[len(before["retired"]) :]
    for app in newly_retired:
        assert app["retired_at"] == timestamp
        assert app["retirement_reason"]

    # Compare full references, even when two deployments share a name.
    remaining = [updated["current"], updated["frontier"]]
    remaining.extend(
        {
            key: value
            for key, value in app.items()
            if key not in {"retired_at", "retirement_reason"}
        }
        for app in newly_retired
    )
    for channel in ("current", "frontier"):
        if before[channel] is not None:
            assert before[channel] in remaining

    target = config.new_app_target
    if target == NewAppTarget.FRONTIER:
        retained_channel = (
            "frontier" if config.promote_existing_frontier else "current"
        )
        expected_channels = (before[retained_channel], new_app_before)
    elif target == NewAppTarget.CURRENT:
        expected_channels = (new_app_before, None)
    elif target == NewAppTarget.BOTH:
        expected_channels = (new_app_before, new_app_before)
    else:
        assert updated == before
        return

    assert (updated["current"], updated["frontier"]) == expected_channels


@pytest.mark.parametrize("target", list(CleanupTarget))
@pytest.mark.parametrize("use_previous", (False, True))
@given(manifest=MANIFESTS, previous=MANIFESTS)
def test_cleanup_selects_only_eligible_names(
    target, use_previous, manifest, previous
):
    active = {
        manifest[channel]["app_name"]
        for channel in ("current", "frontier")
        if manifest[channel] is not None
    }
    previous_manifest = previous if use_previous else None
    expected_names = []
    if target == CleanupTarget.RETIRED:
        expected_names = list(
            dict.fromkeys(
                app["app_name"]
                for app in manifest["retired"]
                if app["app_name"] not in active
            )
        )
    elif target in {CleanupTarget.CURRENT, CleanupTarget.FRONTIER}:
        source = previous if use_previous else manifest
        candidate = source[target.value]
        if candidate is not None:
            app_name = candidate["app_name"]
            if app_name in active:
                with pytest.raises(
                    ValueError, match="Refusing to clean up active"
                ):
                    cleanup_app_names_for_target(
                        manifest, target, previous_manifest=previous_manifest
                    )
                return
            expected_names = [app_name]

    assert (
        cleanup_app_names_for_target(
            manifest, target, previous_manifest=previous_manifest
        )
        == expected_names
    )


@given(manifest=MANIFESTS, names=st.sets(APP_NAMES | st.just("absent")))
def test_prune_removes_only_named_retired_references(manifest, names):
    before = deepcopy(manifest)
    expected = [
        app for app in before["retired"] if app["app_name"] not in names
    ]

    assert prune_cleaned_retired_apps(manifest, names) == {
        **before,
        "retired": expected,
    }
    assert manifest == before


@given(manifest=MANIFESTS)
def test_active_app_deployments_matches_channels(manifest):
    current, frontier = manifest["current"], manifest["frontier"]
    if current is None or frontier is None:
        with pytest.raises(ValueError, match="must configure both"):
            active_app_deployments(manifest)
        return

    shared_name = current["app_name"] == frontier["app_name"]
    if (
        shared_name
        and current["package_versions"] != frontier["package_versions"]
    ):
        with pytest.raises(ValueError, match="conflicting package versions"):
            active_app_deployments(manifest)
        return

    assert active_app_deployments(manifest) == [
        {
            "app_name": app["app_name"],
            "package_versions": app["package_versions"],
            "resource_profile": profile,
        }
        for app, profile in (
            (current, WorkerResourceProfile.CURRENT),
            (frontier, WorkerResourceProfile.FRONTIER),
        )
        if profile == WorkerResourceProfile.CURRENT or not shared_name
    ]


@given(versions=PACKAGE_VERSIONS)
def test_build_app_name_is_deterministic(versions):
    assert build_app_name(versions) == build_app_name(
        {"us": versions["us"], "uk": versions["uk"]}
    )


def test_promotion_requires_frontier_before_retiring_current():
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "current": _app("current-app"),
        "frontier": None,
        "retired": [],
    }
    config = ModalReleaseConfig(
        NewAppTarget.FRONTIER, True, CleanupTarget.RETIRED
    )

    with pytest.raises(ValueError, match="without an active frontier"):
        apply_release_config(
            manifest, config, new_app=_app("new-frontier-app")
        )


def test_reused_retired_name_is_excluded_from_cleanup():
    old_app = dict(
        _app("reused-app"),
        retired_at="2026-01-02T00:00:00+00:00",
        retirement_reason="replaced-frontier",
    )
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "current": None,
        "frontier": None,
        "retired": [old_app],
    }
    config = ModalReleaseConfig(
        NewAppTarget.FRONTIER, False, CleanupTarget.RETIRED
    )
    new_app = _app("reused-app", uk="2.32.0")

    updated = apply_release_config(manifest, config, new_app=new_app)

    assert updated["frontier"] == new_app
    assert updated["retired"] == [old_app]
    assert cleanup_app_names_for_target(updated, config.cleanup_target) == []


@pytest.mark.parametrize("target", list(CleanupTarget))
def test_cleanup_without_deploying(target):
    shared_app = _app("shared-app")
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "current": shared_app,
        "frontier": shared_app,
        "retired": [_app("shared-app"), _app("old-app")],
    }
    config = ModalReleaseConfig(NewAppTarget.NONE, False, target)
    config.validate(allow_active_cleanup=True)

    updated = apply_release_config(manifest, config)

    assert updated == manifest
    if target in {CleanupTarget.CURRENT, CleanupTarget.FRONTIER}:
        with pytest.raises(ValueError, match="Refusing to clean up active"):
            cleanup_app_names_for_target(
                updated, target, previous_manifest=manifest
            )
    else:
        assert cleanup_app_names_for_target(
            updated, target, previous_manifest=manifest
        ) == (["old-app"] if target == CleanupTarget.RETIRED else [])


def test_default_release_promotes_frontier_and_retires_current():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }
    config = ModalReleaseConfig(
        new_app_target=NewAppTarget.FRONTIER,
        promote_existing_frontier=True,
        cleanup_target=CleanupTarget.NONE,
    )

    updated = apply_release_config(
        manifest,
        config,
        new_app=_app("new-frontier-app"),
        timestamp="2026-01-02T00:00:00+00:00",
    )

    assert updated["current"]["app_name"] == "frontier-app"
    assert updated["frontier"]["app_name"] == "new-frontier-app"
    assert updated["retired"][0]["app_name"] == "current-app"
    assert updated["retired"][0]["retirement_reason"] == "replaced-current"


def test_direct_current_release_retires_current_and_frontier():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }
    config = ModalReleaseConfig(
        new_app_target=NewAppTarget.CURRENT,
        promote_existing_frontier=False,
        cleanup_target=CleanupTarget.NONE,
    )

    updated = apply_release_config(
        manifest,
        config,
        new_app=_app("new-current-app"),
        timestamp="2026-01-02T00:00:00+00:00",
    )

    assert updated["current"]["app_name"] == "new-current-app"
    assert updated["frontier"] is None
    assert [app["app_name"] for app in updated["retired"]] == [
        "current-app",
        "frontier-app",
    ]


def test_both_release_sets_current_and_frontier_to_new_app():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app", us="1.690.0"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }
    config = ModalReleaseConfig(
        new_app_target=NewAppTarget.BOTH,
        promote_existing_frontier=False,
        cleanup_target=CleanupTarget.RETIRED,
    )
    new_app = _app("new-shared-app", uk="2.88.18")

    updated = apply_release_config(
        manifest,
        config,
        new_app=new_app,
        timestamp="2026-01-02T00:00:00+00:00",
    )

    assert updated["current"] == new_app
    assert updated["frontier"] == new_app
    assert [app["app_name"] for app in updated["retired"]] == [
        "current-app",
        "frontier-app",
    ]
    assert [app["retirement_reason"] for app in updated["retired"]] == [
        "replaced-current",
        "replaced-frontier",
    ]
    assert cleanup_app_names_for_target(
        updated,
        CleanupTarget.RETIRED,
    ) == ["current-app", "frontier-app"]


def test_retired_cleanup_excludes_active_apps():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [_app("current-app"), _app("old-app")],
    }

    assert cleanup_app_names_for_target(
        manifest,
        CleanupTarget.RETIRED,
    ) == ["old-app"]


def test_active_cleanup_is_refused():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": None,
        "retired": [],
    }

    with pytest.raises(ValueError, match="Refusing"):
        cleanup_app_names_for_target(manifest, CleanupTarget.CURRENT)


def test_replaced_active_cleanup_uses_previous_channel_app():
    previous = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }
    updated = {
        "schema_version": 1,
        "current": _app("new-current-app"),
        "frontier": None,
        "retired": [_app("current-app"), _app("frontier-app")],
    }

    assert cleanup_app_names_for_target(
        updated,
        CleanupTarget.FRONTIER,
        previous_manifest=previous,
    ) == ["frontier-app"]


def test_previous_active_cleanup_refuses_still_active_app():
    previous = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }
    updated = {
        "schema_version": 1,
        "current": _app("frontier-app"),
        "frontier": _app("new-frontier-app"),
        "retired": [_app("current-app")],
    }

    with pytest.raises(ValueError, match="Refusing"):
        cleanup_app_names_for_target(
            updated,
            CleanupTarget.FRONTIER,
            previous_manifest=previous,
        )


def test_prune_cleaned_retired_apps_removes_listed_apps():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [_app("old-app"), _app("older-app")],
    }

    pruned = prune_cleaned_retired_apps(manifest, {"old-app"})

    assert [app["app_name"] for app in pruned["retired"]] == ["older-app"]
    # Active channels are never touched by a retired-history prune.
    assert pruned["current"]["app_name"] == "current-app"
    assert pruned["frontier"]["app_name"] == "frontier-app"


def test_prune_cleaned_retired_apps_is_noop_when_no_names():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [_app("old-app")],
    }

    pruned = prune_cleaned_retired_apps(manifest, set())

    assert [app["app_name"] for app in pruned["retired"]] == ["old-app"]


def test_prune_after_retired_cleanup_clears_handled_history():
    # The release path computes the retired cleanup list, then prunes exactly
    # those apps from the stored manifest so they are not re-listed next time.
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [_app("ghost-app"), _app("recently-retired-app")],
    }

    cleanup_app_names = cleanup_app_names_for_target(
        manifest, CleanupTarget.RETIRED
    )
    assert cleanup_app_names == ["ghost-app", "recently-retired-app"]

    pruned = prune_cleaned_retired_apps(manifest, set(cleanup_app_names))

    assert pruned["retired"] == []


def test_app_reference_includes_analytics_migration_metadata():
    app = build_app_reference(
        app_name="worker-app",
        package_versions={"uk": "2.31.0", "us": "1.691.1"},
        deployed_at="2026-01-01T00:00:00+00:00",
        analytics_database_revision="20260512_0003",
    )

    assert (
        app["analytics_migration_minimum_revision"]
        == ANALYTICS_ALEMBIC_MINIMUM_REVISION
    )
    assert app["analytics_database_revision"] == "20260512_0003"
    assert "source_commit" not in app


def test_app_reference_rejects_unsupported_package_version_keys():
    with pytest.raises(ValueError, match="unsupported country key"):
        build_app_reference(
            app_name="worker-app",
            package_versions={
                "uk": "2.31.0",
                "us": "1.691.1",
                "ca": "0.96.3",
            },
            deployed_at="2026-01-01T00:00:00+00:00",
        )


def test_app_name_only_includes_us_and_uk_package_versions():
    app_name = build_app_name(
        {
            "uk": "2.31.0",
            "us": "1.691.1",
        }
    )

    assert app_name == "policyengine-household-api-uk2-31-0-us1-691-1"


def test_app_name_rejects_unsupported_package_version_keys():
    with pytest.raises(ValueError, match="unsupported country key"):
        build_app_name(
            {
                "uk": "2.31.0",
                "us": "1.691.1",
                "ca": "0.96.3",
            }
        )


def test_current_package_versions_only_includes_us_and_uk(monkeypatch):
    monkeypatch.setattr(
        manifest_module,
        "COUNTRY_PACKAGE_VERSIONS",
        {
            "uk": "2.31.0",
            "us": "1.691.1",
            "ca": "0.96.3",
            "ng": "0.5.1",
            "il": "0.1.0",
        },
    )

    assert current_package_versions() == {"uk": "2.31.0", "us": "1.691.1"}


def test_validate_manifest_rejects_legacy_app_reference_fields():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("current-app"),
            "source_commit": "abc123",
        },
        "frontier": None,
        "retired": [],
    }

    with pytest.raises(ValueError, match="unsupported key"):
        validate_manifest(manifest)


def test_validate_manifest_rejects_unsupported_package_version_keys():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("current-app"),
            "package_versions": {
                "uk": "2.31.0",
                "us": "1.691.1",
                "ca": "0.96.3",
            },
        },
        "frontier": None,
        "retired": [],
    }

    with pytest.raises(ValueError, match="unsupported country key"):
        validate_manifest(manifest)


def test_validate_manifest_rejects_unsupported_schema_version():
    manifest = {
        "schema_version": 2,
        "current": _app("current-app"),
        "frontier": None,
        "retired": [],
    }

    with pytest.raises(ValueError, match="Unsupported"):
        validate_manifest(manifest)


def test_validate_manifest_rejects_missing_top_level_keys():
    with pytest.raises(ValueError, match="missing required key"):
        validate_manifest({"schema_version": 1})


def test_validate_manifest_rejects_unsupported_top_level_keys():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": None,
        "retired": [],
        "source_commit": "abc123",
    }

    with pytest.raises(ValueError, match="unsupported key"):
        validate_manifest(manifest)


def test_active_app_deployments_deduplicates_matching_active_app_names():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("shared-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
        },
        "frontier": {
            **_app("shared-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
        },
        "retired": [],
    }

    assert active_app_deployments(manifest) == [
        {
            "app_name": "shared-app",
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
            "resource_profile": WorkerResourceProfile.CURRENT,
        }
    ]


def test_active_app_deployments_assigns_channel_resource_profiles():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("current-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.690.0"},
        },
        "frontier": {
            **_app("frontier-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
        },
        "retired": [],
    }

    assert active_app_deployments(manifest) == [
        {
            "app_name": "current-app",
            "package_versions": {"uk": "2.31.0", "us": "1.690.0"},
            "resource_profile": WorkerResourceProfile.CURRENT,
        },
        {
            "app_name": "frontier-app",
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
            "resource_profile": WorkerResourceProfile.FRONTIER,
        },
    ]


def test_active_app_deployments_rejects_conflicting_active_app_versions():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("shared-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.690.0"},
        },
        "frontier": {
            **_app("shared-app"),
            "package_versions": {"uk": "2.31.0", "us": "1.691.1"},
        },
        "retired": [],
    }

    with pytest.raises(ValueError, match="conflicting package versions"):
        active_app_deployments(manifest)


def test_require_active_current_and_frontier_rejects_missing_current():
    manifest = {
        "schema_version": 1,
        "current": None,
        "frontier": _app("frontier-app"),
        "retired": [],
    }

    with pytest.raises(ValueError, match="missing `current`"):
        require_active_current_and_frontier(manifest)


def test_require_active_current_and_frontier_rejects_missing_frontier():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": None,
        "retired": [],
    }

    with pytest.raises(ValueError, match="missing `frontier`"):
        require_active_current_and_frontier(manifest)


def test_require_active_current_and_frontier_accepts_both_channels():
    manifest = {
        "schema_version": 1,
        "current": _app("current-app"),
        "frontier": _app("frontier-app"),
        "retired": [],
    }

    assert require_active_current_and_frontier(manifest) == manifest


def test_active_app_deployments_requires_release_package_versions():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("current-app"),
            "package_versions": {"us": "1.691.1"},
        },
        "frontier": _app("frontier-app"),
        "retired": [],
    }

    with pytest.raises(ValueError, match="must declare"):
        active_app_deployments(manifest)


def test_rewrite_manifest_uses_legacy_current_and_frontier_values():
    manifest = {
        "schema_version": 1,
        "current": {
            **_app("current-app"),
            "source_commit": "abc123",
            "package_versions": {
                "uk": "2.31.0",
                "us": "1.691.1",
                "ca": "0.96.3",
            },
        },
        "frontier": {
            **_app("frontier-app", us="1.692.0"),
            "package_versions": {
                "uk": "2.31.0",
                "us": "1.692.0",
                "ng": "0.5.1",
            },
        },
        "retired": [
            _app("current-app"),
            _app("old-app"),
        ],
    }

    rewritten = rewrite_manifest_for_storage(manifest)

    assert rewritten == {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "current": _app("current-app"),
        "frontier": _app("frontier-app", us="1.692.0"),
        "retired": [],
    }


def test_rewrite_existing_manifest_rejects_missing_manifest():
    with pytest.raises(ValueError, match="missing Modal release manifest"):
        rewrite_existing_manifest_for_storage(None)


def test_rewrite_existing_manifest_rejects_manifest_without_active_apps():
    manifest = {
        "schema_version": 1,
        "current": None,
        "frontier": None,
        "retired": [_app("old-app")],
    }

    with pytest.raises(ValueError, match="without an active"):
        rewrite_existing_manifest_for_storage(manifest)
