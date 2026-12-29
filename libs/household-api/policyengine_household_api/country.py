import importlib
from flask import Response
import json
from policyengine_core.taxbenefitsystems import TaxBenefitSystem
from policyengine_household_api.constants import COUNTRY_PACKAGE_VERSIONS
from typing import Union
from policyengine_household_api.utils.json import get_safe_json
from policyengine_household_api.utils.number_inputs import read_number_inputs
from policyengine_household_api.utils.period_inputs import (
    normalize_period_keys,
)
from policyengine_household_api.utils.scan_axes import (
    is_scan,
    normalize_axes,
)
from policyengine_core.errors import SituationParsingError
from policyengine_core.parameters import (
    ParameterNode,
    Parameter,
    ParameterScale,
    ParameterScaleBracket,
)
from policyengine_core.parameters import get_parameter
from policyengine_core.model_api import Enum
from policyengine_core.periods import instant
from datetime import date
import logging
import math
from uuid import uuid4


class InvalidCalculationInputError(ValueError):
    """The household or policy has a value the country model cannot use."""


def validate_policy_periods(policy_json: Union[dict, None]) -> None:
    """Reject policy period keys that aren't ``start.stop`` instant pairs.

    Every period key in a policy dict must be two dot-separated instants
    (``"2026-01-01.2026-12-31"``), the grammar the core simulation path
    has always enforced. Without this check, looser grammars reach the
    engine and either crash mid-calculation or — on the UK path, whose
    Scenario mechanism accepts bare instants — silently apply the change
    to a single day, returning near-baseline numbers with a 200.

    This lives here, next to the code that consumes the grammar, and runs
    on every ``calculate()`` regardless of caller; the calculate endpoint
    also calls it directly — after all household validation, matching the
    endpoint's historical error precedence — so clients get the message
    unwrapped. Raises ``ValueError`` with a user-safe message on failure.
    """
    if policy_json is None:
        return
    if not isinstance(policy_json, dict):
        raise ValueError("'policy' must be a JSON object")

    for parameter_name, changes in policy_json.items():
        if not isinstance(changes, dict):
            raise ValueError(
                f"'policy.{parameter_name}' must be a JSON object keyed "
                'by "start.stop" period strings'
            )
        for time_period in changes:
            parts = str(time_period).split(".")
            if len(parts) != 2 or not all(
                _is_valid_instant(part) for part in parts
            ):
                raise ValueError(
                    f"Invalid policy period key `{time_period}` for "
                    f"`{parameter_name}`. Expected two dot-separated "
                    'instants, e.g. "2026-01-01.2026-12-31".'
                )


def _is_valid_instant(candidate: str) -> bool:
    try:
        instant(candidate)
    except ValueError:
        return False
    return True


def _cast_bool(value) -> bool:
    """Interpret a JSON-borne reform value as a boolean.

    ``bool("false")`` is True in Python and ``bool(2)`` hides client
    mistakes, so only unambiguous forms are accepted: booleans, the
    numbers 0 and 1, and the strings "true"/"false"/"1"/"0".
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    raise ValueError(
        f"Cannot interpret {value!r} as a boolean parameter value; "
        'use true/false (or "true"/"false").'
    )


class PolicyEngineCountry:
    def __init__(self, country_package_name: str, country_id: str):
        self.country_package_name = country_package_name
        self.country_id = country_id
        self.country_package = importlib.import_module(country_package_name)
        self.tax_benefit_system: TaxBenefitSystem = (
            self.country_package.CountryTaxBenefitSystem()
        )
        # policyengine-uk >= 2.43 replaced its core Simulation subclass
        # with a wrapper that builds its own tax-benefit system, takes
        # reforms as a constructor argument, and decodes enum results to
        # plain string arrays. Route by country id here, once, so every
        # UK-specific accommodation lives in a UK strategy function and
        # all other countries share the standard core path.
        if country_id == "uk":
            self._build_simulation = self._build_simulation_uk
            self._axes_result_values = self._axes_result_values_uk
            self._enum_result_name = self._enum_result_name_uk
        else:
            self._build_simulation = self._build_simulation_standard
            self._axes_result_values = self._axes_result_values_standard
            self._enum_result_name = self._enum_result_name_standard
        self.policyengine_bundle = self.build_policyengine_bundle()
        self.build_metadata()

    def build_policyengine_bundle(self) -> dict:
        return {
            "model_version": COUNTRY_PACKAGE_VERSIONS[self.country_id],
            "data_version": None,
            "dataset": None,
        }

    def build_metadata(self):
        self.metadata = dict(
            status="ok",
            message=None,
            result=dict(
                variables=self.build_variables(),
                parameters=self.build_parameters(),
                entities=self.build_entities(),
                variableModules=self.tax_benefit_system.variable_module_metadata,
                economy_options=self.build_microsimulation_options(),
                current_law_id={
                    "uk": 1,
                    "us": 2,
                    "ca": 3,
                    "ng": 4,
                    "il": 5,
                }[self.country_id],
                basicInputs=self.tax_benefit_system.basic_inputs,
                modelled_policies=self.tax_benefit_system.modelled_policies,
                version=self.policyengine_bundle["model_version"],
            ),
        )

    def build_microsimulation_options(self) -> dict:
        # { region: [{ name: "uk", label: "the UK" }], time_period: [{ name: 2022, label: "2022", ... }] }
        options = dict()
        if self.country_id == "uk":
            region = [
                dict(name="uk", label="the UK"),
                dict(name="eng", label="England"),
                dict(name="scot", label="Scotland"),
                dict(name="wales", label="Wales"),
                dict(name="ni", label="Northern Ireland"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
                dict(name=2024, label="2024"),
                dict(name=2022, label="2022"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "us":
            region = [
                dict(name="us", label="the US"),
                dict(name="enhanced_us", label="the US (enhanced CPS)"),
                dict(name="al", label="Alabama"),
                dict(name="ak", label="Alaska"),
                dict(name="az", label="Arizona"),
                dict(name="ar", label="Arkansas"),
                dict(name="ca", label="California"),
                dict(name="co", label="Colorado"),
                dict(name="ct", label="Connecticut"),
                dict(name="de", label="Delaware"),
                dict(name="dc", label="District of Columbia"),
                dict(name="fl", label="Florida"),
                dict(name="ga", label="Georgia"),
                dict(name="hi", label="Hawaii"),
                dict(name="id", label="Idaho"),
                dict(name="il", label="Illinois"),
                dict(name="in", label="Indiana"),
                dict(name="ia", label="Iowa"),
                dict(name="ks", label="Kansas"),
                dict(name="ky", label="Kentucky"),
                dict(name="la", label="Louisiana"),
                dict(name="me", label="Maine"),
                dict(name="md", label="Maryland"),
                dict(name="ma", label="Massachusetts"),
                dict(name="mi", label="Michigan"),
                dict(name="mn", label="Minnesota"),
                dict(name="ms", label="Mississippi"),
                dict(name="mo", label="Missouri"),
                dict(name="mt", label="Montana"),
                dict(name="ne", label="Nebraska"),
                dict(name="nv", label="Nevada"),
                dict(name="nh", label="New Hampshire"),
                dict(name="nj", label="New Jersey"),
                dict(name="nm", label="New Mexico"),
                dict(name="ny", label="New York"),
                dict(name="nyc", label="New York City"),  # Region, not State
                dict(name="nc", label="North Carolina"),
                dict(name="nd", label="North Dakota"),
                dict(name="oh", label="Ohio"),
                dict(name="ok", label="Oklahoma"),
                dict(name="or", label="Oregon"),
                dict(name="pa", label="Pennsylvania"),
                dict(name="ri", label="Rhode Island"),
                dict(name="sc", label="South Carolina"),
                dict(name="sd", label="South Dakota"),
                dict(name="tn", label="Tennessee"),
                dict(name="tx", label="Texas"),
                dict(name="ut", label="Utah"),
                dict(name="vt", label="Vermont"),
                dict(name="va", label="Virginia"),
                dict(name="wa", label="Washington"),
                dict(name="wv", label="West Virginia"),
                dict(name="wi", label="Wisconsin"),
                dict(name="wy", label="Wyoming"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
                dict(name=2022, label="2022"),
                dict(name=2021, label="2021"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "ca":
            region = [
                dict(name="ca", label="Canada"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "ng":
            region = [
                dict(name="ng", label="Nigeria"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "il":
            region = [
                dict(name="il", label="Israel"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        return options

    def build_variables(self) -> dict:
        variables = self.tax_benefit_system.variables
        variable_data = {}
        for variable_name, variable in variables.items():
            variable_data[variable_name] = {
                "documentation": variable.documentation,
                "entity": variable.entity.key,
                "valueType": variable.value_type.__name__,
                "definitionPeriod": variable.definition_period,
                "name": variable_name,
                "label": variable.label,
                "category": variable.category,
                "unit": variable.unit,
                "moduleName": variable.module_name,
                "indexInModule": variable.index_in_module,
                "isInputVariable": variable.is_input_variable(),
                "defaultValue": (
                    variable.default_value
                    if isinstance(variable.default_value, (int, float, bool))
                    else None
                ),
                "adds": variable.adds,
                "subtracts": variable.subtracts,
                "hidden_input": variable.hidden_input,
            }
            if variable.value_type.__name__ == "Enum":
                variable_data[variable_name]["possibleValues"] = [
                    dict(value=value.name, label=value.value)
                    for value in variable.possible_values
                ]
                variable_data[variable_name]["defaultValue"] = (
                    variable.default_value.name
                )
        return variable_data

    def build_parameters(self) -> dict:
        parameters = self.tax_benefit_system.parameters
        parameter_data = {}
        for parameter in parameters.get_descendants():
            if "gov" != parameter.name[:3]:
                continue
            end_name = parameter.name.split(".")[-1]
            if isinstance(parameter, ParameterScale):
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                }
            elif isinstance(parameter, ParameterScaleBracket):
                bracket_index = int(
                    parameter.name[parameter.name.index("[") + 1 : -1]
                )
                # Set the label to 'first bracket' for the first bracket, 'second bracket' for the second, etc.
                bracket_label = f"bracket {bracket_index + 1}"
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get("label", bracket_label),
                }
            elif isinstance(parameter, Parameter):
                parameter_data[parameter.name] = {
                    "type": "parameter",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                    "unit": parameter.metadata.get("unit"),
                    "period": parameter.metadata.get("period"),
                    "values": {
                        value_at_instant.instant_str: get_safe_json(
                            value_at_instant.value
                        )
                        for value_at_instant in parameter.values_list
                    },
                    "economy": parameter.metadata.get("economy", True),
                    "household": parameter.metadata.get("household", True),
                }
            elif isinstance(parameters, ParameterNode):
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                    "economy": parameter.metadata.get("economy", True),
                    "household": parameter.metadata.get("household", True),
                }
        return parameter_data

    def build_entities(self) -> dict:
        data = {}
        for entity in self.tax_benefit_system.entities:
            entity_data = {
                "plural": entity.plural,
                "label": entity.label,
                "doc": entity.doc,
                "is_person": entity.is_person,
                "key": entity.key,
            }
            if hasattr(entity, "roles"):
                entity_data["roles"] = {
                    role.key: {
                        "plural": role.plural,
                        "label": role.label,
                        "doc": role.doc,
                    }
                    for role in entity.roles
                }
            else:
                entity_data["roles"] = {}
            data[entity.key] = entity_data
        return data

    @staticmethod
    def _cast_reform_value(parameter, value):
        """Cast a reform value to the parameter's value type.

        JSON payloads carry numbers as strings and integers where the
        parameter is a float; core's parameter interpolation needs the
        stored type to be consistent, so coerce explicitly per type. The
        reference type comes from the parameter's most recent non-null
        value (``values_list`` is ordered newest-first; null placeholders
        carry no type information).

        Raises ``ValueError`` when the value cannot be interpreted as the
        parameter's type.
        """
        node_type = next(
            (
                type(known.value)
                for known in parameter.values_list
                if known.value is not None
            ),
            float,
        )
        if node_type is bool:
            return _cast_bool(value)
        if node_type in (int, float):
            # Ints are stored as floats: reform values may be fractional
            # and interpolation expects one numeric type.
            return float(value)
        # Core restricts parameter values to float/int/bool/None/list;
        # lists (and any future type) coerce through their constructor.
        return node_type(value)

    def _cast_reform_values(
        self, reform: Union[dict, None]
    ) -> Union[dict, None]:
        """Validate a policy dict's period keys and cast every value.

        Both simulation builders consume the result: the standard builder
        applies it to a cloned system, and the UK builder routes it
        through a Scenario (which does no casting of its own). Parameter
        paths are resolved against the shared system only to find each
        node type; nothing is mutated.

        Raises ``ValueError`` for malformed period keys, and an
        ``InvalidCalculationInputError`` for a parameter the model lacks or
        a value it cannot read.
        """
        if not reform:
            return None

        validate_policy_periods(reform)

        cast: dict = {}
        for parameter_name, changes in reform.items():
            try:
                parameter = get_parameter(
                    self.tax_benefit_system.parameters, parameter_name
                )
                cast[parameter_name] = {
                    time_period: self._cast_reform_value(parameter, value)
                    for time_period, value in changes.items()
                }
            except Exception as error:
                raise InvalidCalculationInputError(
                    f"Cannot read `policy.{parameter_name}`: {error}"
                ) from error
        return cast

    def _build_simulation_standard(
        self,
        normalized_household: dict,
        reform: Union[dict, None],
    ):
        """Build a core-style Simulation (US, CA, NG, IL).

        Reforms are applied by mutating a clone of the shared system
        before construction, so the shared instance stays pristine for
        concurrent requests.
        """
        system = self.tax_benefit_system
        if reform:
            system = self.tax_benefit_system.clone()
            for parameter_name, changes in reform.items():
                parameter = get_parameter(system.parameters, parameter_name)
                for time_period, value in changes.items():
                    start_instant, end_instant = time_period.split(".")
                    parameter.update(
                        start=instant(start_instant),
                        stop=instant(end_instant),
                        value=value,
                    )
        simulation = self.country_package.Simulation(
            tax_benefit_system=system,
            situation=normalized_household,
        )
        return system, simulation

    def _build_simulation_uk(
        self,
        normalized_household: dict,
        reform: Union[dict, None],
    ):
        """Build a policyengine-uk wrapper-style Simulation.

        The wrapper constructs its own tax-benefit system internally, so
        reforms go in through its Scenario mechanism rather than a mutated
        clone. ``applied_before_data_load`` must be True: the wrapper
        creates structural reforms from parameter values during
        construction, so parameter changes applied afterwards (the
        default for ``Simulation(reform=...)``) never activate the
        structural reforms they gate. Note the wrapper samples those
        trigger parameters at its ``default_input_period``, so a reform
        must cover that instant — not just the calculation period — to
        activate a structural reform.
        """
        scenario = None
        if reform:
            scenario = self.country_package.Scenario.from_reform(reform)
            scenario.applied_before_data_load = True
        simulation = self.country_package.Simulation(
            scenario=scenario,
            situation=normalized_household,
        )
        # The shared system serves variable metadata in the response
        # loop; the wrapper's internal system is the one calculated on.
        return self.tax_benefit_system, simulation

    def _axes_result_values_standard(
        self, result, count_entities: int, entity_index: int, variable
    ) -> list:
        """Return this entity's value at each point of a scan."""
        if variable.value_type == Enum:
            result = result.decode_to_str()
        values = result.reshape((-1, count_entities)).T[entity_index]
        if variable.value_type is float:
            return [write_number(value) for value in values.tolist()]
        return [_write_value(value, variable) for value in values]

    def _axes_result_values_uk(
        self, result, count_entities: int, entity_index: int, variable
    ) -> list:
        """UK axes results: enums arrive as decoded string arrays."""
        if variable.value_type == Enum:
            return (
                result.reshape((-1, count_entities)).T[entity_index].tolist()
            )
        return self._axes_result_values_standard(
            result, count_entities, entity_index, variable
        )

    @staticmethod
    def _enum_result_name_standard(result, entity_index: int) -> str:
        return result.decode()[entity_index].name

    @staticmethod
    def _enum_result_name_uk(result, entity_index: int) -> str:
        # The wrapper's calculate() has already decoded enum results to
        # plain string arrays.
        return str(result[entity_index])

    def calculate(
        self,
        household: dict,
        reform: Union[dict, None] = None,
    ) -> dict:
        """Return the household with each requested value filled in."""
        return self.calculate_with_warnings(household, reform)[0]

    def calculate_with_warnings(
        self,
        household: dict,
        reform: Union[dict, None] = None,
    ) -> tuple[dict, list[str]]:
        """Fill in each requested value, and say which ones have none.

        Raises ``InvalidCalculationInputError`` when the model cannot read the
        household or the policy.
        """
        reform = self._cast_reform_values(reform)

        # Check the household as it was given: normalizing drops an annual
        # value whose months are all given.
        read_number_inputs(household, self.tax_benefit_system)

        # Normalizing copies the household, so the response can echo the
        # caller's own keys. It reads only variable metadata, which a
        # parametric reform never changes, so the shared system serves both
        # builders here.
        normalized_household = read_number_inputs(
            normalize_period_keys(household, self.tax_benefit_system),
            self.tax_benefit_system,
        )
        axes = normalized_household.pop("axes", None)
        point_count = 1
        if axes is not None:
            axes = normalize_axes(axes)
            normalized_household["axes"] = axes
            point_count = math.prod(
                dimension[0]["count"] for dimension in axes
            )

        try:
            system, simulation = self._build_simulation(
                normalized_household, reform
            )
        except (SituationParsingError, ValueError) as error:
            # Building the simulation only reads the request, and the models
            # raise these to say what is wrong with it.
            raise InvalidCalculationInputError(
                f"Invalid household payload: {error}"
            ) from error

        # The loop below fills in this copy.
        household = json.loads(json.dumps(household))
        warnings = []

        for (
            entity_plural,
            entity_id,
            variable_name,
            period,
        ) in get_requested_computations(household):
            try:
                variable = system.get_variable(variable_name)
                _calculate_prerequisites(simulation, system, variable, period)
                result = simulation.calculate(variable_name, period)
                population = simulation.get_population(entity_plural)
                if is_scan(household):
                    # The model adds groups for people the request leaves out
                    # of one, after the request's own.
                    count_entities = population.count // point_count
                    entity_index = list(household[entity_plural]).index(
                        entity_id
                    )
                    value = self._axes_result_values(
                        result, count_entities, entity_index, variable
                    )
                else:
                    entity_index = population.get_index(entity_id)
                    if variable.value_type == Enum:
                        value = self._enum_result_name(result, entity_index)
                    else:
                        value = _write_value(result[entity_index], variable)
            except Exception:
                reference = uuid4().hex
                logging.exception(
                    "Could not calculate %s (reference %s)",
                    variable_name,
                    reference,
                )
                value = None
                warnings.append(
                    f"`{variable_name}` on `{entity_plural}/{entity_id}` for "
                    f"`{period}` could not be calculated, so it is null. If "
                    f"you report this, give the reference {reference}."
                )
            household[entity_plural][entity_id][variable_name][period] = value

        return household, warnings


def _calculate_prerequisites(simulation, system, variable, period) -> None:
    """Calculate the variables that core requires before ``variable``."""
    prerequisites = []
    required_name = variable.requires_computation_after
    while required_name is not None and required_name not in prerequisites:
        prerequisites.append(required_name)
        required_name = system.get_variable(
            required_name
        ).requires_computation_after
    for required_name in reversed(prerequisites):
        simulation.calculate(required_name, period)


def _write_value(value, variable):
    """Return one calculated value as JSON can hold it."""
    if variable.value_type is float:
        return write_number(float(str(value)))
    if variable.value_type is date:
        written = str(value)[:10]
        return None if written == "NaT" else written
    if variable.value_type is str:
        return str(value)
    return value.item() if hasattr(value, "item") else value


def write_number(value: float) -> float | str:
    """Return a number as JSON can hold it: text, when it isn't finite."""
    if math.isfinite(value):
        return value
    if math.isnan(value):
        return "NaN"
    return "Infinity" if value > 0 else "-Infinity"


def get_requested_computations(household: dict):
    """List (entity plural, entity id, variable, period) for each None cell.

    Only dictionaries are walked, so a None inside a list, such as a blank
    field in ``axes``, is not a cell to calculate.
    """
    return [
        (entity_plural, entity_id, variable_name, period)
        for entity_plural, entities in _dict_items(household)
        for entity_id, variables in _dict_items(entities)
        for variable_name, values in _dict_items(variables)
        for period, value in _dict_items(values)
        if value is None
    ]


def _dict_items(value):
    """Return a dictionary's items, or nothing for any other value."""
    return value.items() if isinstance(value, dict) else ()


COUNTRIES = {
    "uk": PolicyEngineCountry("policyengine_uk", "uk"),
    "us": PolicyEngineCountry("policyengine_us", "us"),
    "ca": PolicyEngineCountry("policyengine_canada", "ca"),
    "ng": PolicyEngineCountry("policyengine_ng", "ng"),
    "il": PolicyEngineCountry("policyengine_il", "il"),
}


def validate_country(country_id: str) -> Union[None, Response]:
    """Validate that a country ID is valid. If not, return a 404 response.

    Args:
        country_id (str): The country ID to validate.

    Returns:

    """
    if country_id not in COUNTRIES:
        body = dict(
            status="error",
            message=f"Country {country_id} not found. Available countries are: {', '.join(COUNTRIES.keys())}",
        )
        return Response(json.dumps(body), status=404)
    return None
