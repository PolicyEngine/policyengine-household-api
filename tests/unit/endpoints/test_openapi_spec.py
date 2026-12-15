import json
import re

import pytest
import yaml
from openapi_schema_validator import OAS30Validator
from openapi_spec_validator import validate
from policyengine_household_api import api
from policyengine_household_api.constants import COUNTRIES
from yaml.constructor import ConstructorError
from yaml.resolver import BaseResolver

HTTP_METHODS = {"delete", "get", "patch", "post", "put"}
INTENTIONALLY_UNDOCUMENTED_OPERATIONS = {
    ("/{country_id}/calculate_demo", "post"),
}


class UniqueKeySafeLoader(yaml.SafeLoader):
    """Load YAML in tests while rejecting duplicate mapping keys."""


def _construct_unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key ({key})",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeySafeLoader.add_constructor(
    BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _load_yaml_with_unique_keys(path):
    with path.open() as yaml_file:
        return yaml.load(yaml_file, Loader=UniqueKeySafeLoader)


def _runtime_operations():
    operations = set()
    for rule in api.app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        path = re.sub(
            r"<(?:(?:[^:>]+):)?([^>]+)>",
            r"{\1}",
            rule.rule,
        )
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            operations.add((path, method.lower()))
    return operations


def _documented_operations(spec):
    return {
        (path, method)
        for path, path_item in spec["paths"].items()
        for method in path_item
        if method in HTTP_METHODS
    }


def test_openapi_test_loader_rejects_duplicate_mapping_keys(tmp_path):
    spec_path = tmp_path / "openapi.yaml"
    spec_path.write_text(
        """
openapi: 3.0.0
info:
  title: First title
  title: Second title
  version: 1.0.0
paths: {}
""".lstrip()
    )

    with pytest.raises(yaml.constructor.ConstructorError, match="title"):
        _load_yaml_with_unique_keys(spec_path)


def test_openapi_document_is_valid():
    spec = _load_yaml_with_unique_keys(api.OPENAPI_SPEC_PATH)
    spec["info"]["version"] = api.get_api_version()

    validate(spec)


def test_openapi_operations_match_runtime_except_calculate_demo():
    spec = api.load_openapi_spec()
    runtime_operations = _runtime_operations()

    assert INTENTIONALLY_UNDOCUMENTED_OPERATIONS <= runtime_operations
    assert _documented_operations(spec) == (
        runtime_operations - INTENTIONALLY_UNDOCUMENTED_OPERATIONS
    )
    assert "/{country_id}/calculate_demo" not in spec["paths"]


def test_calculate_documents_all_supported_countries():
    spec = api.load_openapi_spec()
    country_parameter = next(
        parameter
        for parameter in spec["paths"]["/{country_id}/calculate"]["post"][
            "parameters"
        ]
        if parameter["name"] == "country_id"
    )

    assert set(country_parameter["schema"]["enum"]) == set(COUNTRIES)


@pytest.mark.parametrize("period", ["year:2024", 2024])
@pytest.mark.parametrize(
    "count,nested", [(2, False), (2.0, True), ("2", False)]
)
def test_calculate_scan_matches_openapi_schema(client, count, nested, period):
    axis = {
        "name": "age",
        "period": period,
        "min": 30,
        "max": 31,
        "count": count,
    }
    payload = {
        "household": {
            "people": {"p": {"age": {"2024": None}}},
            "axes": [[axis]] if nested else [axis],
        }
    }
    spec = api.load_openapi_spec()
    operation = spec["paths"]["/{country_id}/calculate"]["post"]
    request = operation["requestBody"]["content"]["application/json"]["schema"]
    success = operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    OAS30Validator({**request, "components": spec["components"]}).validate(
        payload
    )

    response = client.post("/us/calculate", json=payload)

    assert response.status_code == 200
    assert response.json["result"]["axes"] == payload["household"]["axes"]
    OAS30Validator({**success, "components": spec["components"]}).validate(
        response.json
    )


def test_calculate_null_axes_matches_openapi_schema(client):
    payload = {
        "household": {"people": {"p": {"age": {"2024": None}}}, "axes": None}
    }

    response = client.post("/us/calculate", json=payload)

    assert response.status_code == 200
    assert response.json["result"]["axes"] is None
    assert response.json["result"]["people"]["p"]["age"]["2024"] == 40
    components = api.load_openapi_spec()["components"]
    for name, body in (
        ("CalculateRequest", payload),
        ("CalculateSuccessResponse", response.json),
    ):
        OAS30Validator(
            {"$ref": f"#/components/schemas/{name}", "components": components}
        ).validate(body)


def test_home_response_matches_openapi_schema(client):
    response_payload = json.loads(client.get("/").data)
    documented_result = api.load_openapi_spec()["paths"]["/"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]["properties"]["result"][
        "properties"
    ]

    assert set(documented_result) == set(response_payload["result"])
    assert set(documented_result["health_checks"]["properties"]) == set(
        response_payload["result"]["health_checks"]
    )
