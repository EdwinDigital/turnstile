from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import distributions
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from cryptography.fernet import Fernet
from pydantic import ValidationError

from backend.services.auth_service import hash_password
from scripts.apim_upgrade import (
    UPGRADE_VERSION,
    ApimUpgradeError,
    AzureUpgradeBackend,
    GatewaySnapshot,
    ImageUpgradePlan,
    document_digest,
    execute_image_upgrade,
    plan_image_upgrade,
    upgrade_parameters,
    validate_upgrade_what_if,
)
from scripts.stage_deployment import REPOSITORY_ROOT, stage_deployment, validate_source_snapshot
from turnstile_core.config import core_runtime_digest
from turnstile_core.domain.gateway_targets import (
    ApimTargetTopology,
    ApimTargetTopologyList,
    ApimTargetWrite,
)
from turnstile_core.integrations.gateway_connection_probe import (
    GatewayConnectionProbe,
    GatewayConnectionProbeError,
)

JsonObject = dict[str, Any]
PasswordReader = Callable[[str], str]
SECRET_PARAMETER_NAMES = {
    "postgresAdministratorPassword",
    "credentialEncryptionKey",
    "managementApiKey",
    "apimSubscriptionKey",
    "apimProbeSubscriptionKey",
    "bootstrapOwnerPasswordHash",
}
STATE_SECRET_NAMES = SECRET_PARAMETER_NAMES | {"observerAdapterSharedKey"}
EXPECTED_FUNCTIONS = {
    "telemetryFunctionName": {
        "telemetry_health",
        "process_usage_events",
        "reconcile_stream_usage",
        "sync_budget_ledger",
    },
    "controlPlaneFunctionName": {
        "publish_gateway_changes",
        "process_gateway_release_operations",
        "synchronize_directory",
        "project_directory_identities",
    },
}
FIXED_ZIP_TIMESTAMP = (2020, 1, 1, 0, 0, 0)
POSTGRES_VERSION = "16"
POSTGRES_AVAILABILITY_ZONE = "1"
DEFAULT_POSTGRES_SKU_NAME = "Standard_B1ms"
DEFAULT_POSTGRES_TIER = "Burstable"
DEFAULT_OBSERVER_PLAN_SKU_NAME = "P0v3"
DEFAULT_OBSERVER_PLAN_WORKER_COUNT = 1
DIRECTORY_INITIALIZATION_PARAMETER = "directoryEmptyInitializationAllowed"
APIM_TARGETS_PATH = "/api/v1/model-management/apim-targets"
DEFAULT_APIM_DASHBOARD_SUBSCRIPTION_ID = "turnstile-dashboard"
OBSERVER_PLAN_SKU_NAMES = frozenset({"P0v3", "P1v3", "P2v3", "P3v3"})
OBSERVER_ORCHESTRATOR_PARAMETERS = {
    "observerPlanSkuName",
    "observerPlanWorkerCount",
}
OBSERVER_SHARED_PATHS = (
    "turnstile_core/domain/budget_completion.py",
    "turnstile_core/integrations/budget_completion.py",
    "turnstile_core/integrations/table_batch.py",
)
OBSERVER_RUNTIME_FILES = ("Dockerfile", "entrypoint.py", "shipper.py", "envoy.yaml.template")


class DeploymentError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeploymentInputs:
    subscription: str
    parameters_path: Path
    parameters: JsonObject
    resource_group_name: str
    resource_prefix: str
    location: str
    postgres_location: str
    postgres_sku_name: str
    postgres_tier: str
    observer_plan_sku_name: str
    observer_plan_worker_count: int
    owner_email: str
    state_path: Path
    directory_empty_initialization_allowed: bool | None

    @classmethod
    def load(
        cls,
        subscription: str,
        parameters_path: Path,
        state_path: Path | None = None,
    ) -> DeploymentInputs:
        try:
            document = json.loads(parameters_path.read_text(encoding="utf-8"))
            raw_parameters = document["parameters"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise DeploymentError(f"Invalid ARM parameter file: {parameters_path}") from error
        if not isinstance(raw_parameters, dict):
            raise DeploymentError("The ARM parameter file must contain a parameters object")
        parameters: JsonObject = {}
        for name, entry in raw_parameters.items():
            if not isinstance(entry, dict) or "value" not in entry:
                raise DeploymentError(f"Parameter {name} must contain a value")
            parameters[str(name)] = entry["value"]
        leaked = sorted(name for name in SECRET_PARAMETER_NAMES if name in parameters)
        if leaked:
            raise DeploymentError(
                "Keep secure parameters out of the public parameter file: " + ", ".join(leaked)
            )
        initialize_directory = parameters.get(DIRECTORY_INITIALIZATION_PARAMETER)
        if DIRECTORY_INITIALIZATION_PARAMETER in parameters and not isinstance(
            initialize_directory, bool
        ):
            raise DeploymentError(f"{DIRECTORY_INITIALIZATION_PARAMETER} must be a boolean")
        tenant_ids = parameters.get("entraAllowedTenantIds", [])
        if not isinstance(tenant_ids, list) or not all(
            isinstance(value, str) for value in tenant_ids
        ):
            raise DeploymentError("entraAllowedTenantIds must be an array of tenant UUIDs")
        try:
            parameters["entraAllowedTenantIds"] = list(
                dict.fromkeys(str(UUID(value)) for value in tenant_ids)
            )
        except ValueError as error:
            raise DeploymentError(
                "entraAllowedTenantIds must be an array of tenant UUIDs"
            ) from error
        if _string_parameter(parameters, "apimSkuName", "StandardV2") not in {
            "Developer", "StandardV2",
        }:
            raise DeploymentError(
                "Private-ledger bootstrap supports Developer or StandardV2; "
                "BasicV2 cannot reach the private ledger"
            )
        resource_prefix = _required_string(parameters, "resourcePrefix")
        location = _required_string(parameters, "location")
        postgres_location = _string_parameter(parameters, "postgresLocation", location)
        postgres_sku_name = _string_parameter(
            parameters, "postgresSkuName", DEFAULT_POSTGRES_SKU_NAME
        )
        postgres_tier = _string_parameter(parameters, "postgresTier", DEFAULT_POSTGRES_TIER)
        observer_plan_sku_name = _string_parameter(
            parameters, "observerPlanSkuName", DEFAULT_OBSERVER_PLAN_SKU_NAME
        )
        if observer_plan_sku_name not in OBSERVER_PLAN_SKU_NAMES:
            raise DeploymentError(
                "Parameter observerPlanSkuName must be one of: "
                + ", ".join(sorted(OBSERVER_PLAN_SKU_NAMES))
            )
        observer_plan_worker_count = _integer_parameter(
            parameters,
            "observerPlanWorkerCount",
            DEFAULT_OBSERVER_PLAN_WORKER_COUNT,
            minimum=1,
            maximum=30,
        )
        owner_email = _required_string(parameters, "bootstrapOwnerEmail").strip().lower()
        if "@" not in owner_email:
            raise DeploymentError("bootstrapOwnerEmail must be an email address")
        resource_group_name = str(
            parameters.get("resourceGroupName") or f"{resource_prefix}-platform"
        )
        resolved_state = state_path or (
            REPOSITORY_ROOT / ".turnstile" / "deployments" / f"{resource_group_name}.json"
        )
        return cls(
            subscription=subscription,
            parameters_path=parameters_path,
            parameters=parameters,
            resource_group_name=resource_group_name,
            resource_prefix=resource_prefix,
            location=location,
            postgres_location=postgres_location,
            postgres_sku_name=postgres_sku_name,
            postgres_tier=postgres_tier,
            observer_plan_sku_name=observer_plan_sku_name,
            observer_plan_worker_count=observer_plan_worker_count,
            owner_email=owner_email,
            state_path=resolved_state,
            directory_empty_initialization_allowed=initialize_directory,
        )


@dataclass(frozen=True)
class SecretMaterial:
    values: dict[str, str]
    owner_password: str | None


@dataclass(frozen=True)
class ExistingCore:
    apim_name: str
    apim_resource_group_name: str
    apim_principal_id: str
    apim_gateway_url: str

    @classmethod
    def from_outputs(cls, outputs: Mapping[str, Any]) -> ExistingCore:
        apim_resource_group_name = outputs.get("apimResourceGroupName")
        if not isinstance(apim_resource_group_name, str) or not apim_resource_group_name:
            apim_resource_group_name = _output_string(outputs, "resourceGroupName")
        return cls(
            apim_name=_output_string(outputs, "apimName"),
            apim_resource_group_name=apim_resource_group_name,
            apim_principal_id=_output_string(outputs, "apimPrincipalId"),
            apim_gateway_url=_output_string(outputs, "apimGatewayUrl"),
        )

    @classmethod
    def from_parameters(cls, parameters: Mapping[str, Any]) -> ExistingCore | None:
        fields = {
            "existingApimName": "apim_name",
            "existingApimResourceGroupName": "apim_resource_group_name",
            "existingApimPrincipalId": "apim_principal_id",
            "existingApimGatewayUrl": "apim_gateway_url",
        }
        configured = {
            field: str(parameters.get(parameter) or "").strip()
            for parameter, field in fields.items()
        }
        if not any(configured.values()):
            return None
        missing = [parameter for parameter, field in fields.items() if not configured[field]]
        if missing:
            raise DeploymentError("Existing APIM adoption requires: " + ", ".join(sorted(missing)))
        return cls(**configured)


class CommandRunner:
    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        print("$ " + " ".join(command))
        return subprocess.run(
            list(command),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=True,
            capture_output=capture,
            text=True,
        )

    def run_json(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> JsonObject:
        result = self.run(command, cwd=cwd, env=env, capture=True)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise DeploymentError(f"Command did not return JSON: {' '.join(command)}") from error
        if not isinstance(value, dict):
            raise DeploymentError(f"Command returned a non-object JSON value: {' '.join(command)}")
        return value


def _required_string(parameters: Mapping[str, Any], name: str) -> str:
    value = parameters.get(name)
    if not isinstance(value, str) or not value.strip():
        raise DeploymentError(f"Parameter {name} is required")
    return value.strip()


def _string_parameter(parameters: Mapping[str, Any], name: str, default: str) -> str:
    value = parameters.get(name, default)
    if not isinstance(value, str) or not value.strip():
        raise DeploymentError(f"Parameter {name} must be a non-empty string")
    return value.strip()


def _integer_parameter(
    parameters: Mapping[str, Any],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = parameters.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DeploymentError(f"Parameter {name} must be an integer")
    if value < minimum or value > maximum:
        raise DeploymentError(f"Parameter {name} must be between {minimum} and {maximum}")
    return value


def _read_owner_password(read_password: PasswordReader) -> str:
    password = read_password("Initial Owner password: ")
    if password != read_password("Repeat Initial Owner password: "):
        raise DeploymentError("Initial Owner passwords do not match")
    if len(password) < 12:
        raise DeploymentError("Initial Owner password must be at least 12 characters")
    return password


def owner_credentials_password(path: Path, expected_email: str) -> str:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise DeploymentError(f"Owner credentials permissions must be 0600: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DeploymentError(f"Invalid Owner credentials file: {path}") from error
    if not isinstance(document, dict) or set(document) != {"email", "password"}:
        raise DeploymentError("Owner credentials must contain only email and password")
    email = document.get("email")
    password = document.get("password")
    if not isinstance(email, str) or email.strip().lower() != expected_email:
        raise DeploymentError("Owner credentials email does not match bootstrapOwnerEmail")
    if not isinstance(password, str) or len(password) < 12:
        raise DeploymentError("Owner password must be at least 12 characters")
    return password


def load_or_create_secret_material(
    inputs: DeploymentInputs,
    *,
    read_password: PasswordReader = getpass.getpass,
    require_owner_password: bool,
) -> SecretMaterial:
    state_path = inputs.state_path
    owner_password: str | None = None
    if state_path.exists():
        mode = stat.S_IMODE(state_path.stat().st_mode)
        if mode & 0o077:
            raise DeploymentError(f"Secret state permissions must be 0600: {state_path}")
        try:
            document = json.loads(state_path.read_text(encoding="utf-8"))
            values = document["parameters"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise DeploymentError(f"Invalid secret state: {state_path}") from error
        if not isinstance(values, dict) or any(
            not isinstance(values.get(name), str) or not values[name] for name in STATE_SECRET_NAMES
        ):
            raise DeploymentError(f"Secret state is incomplete: {state_path}")
        if require_owner_password:
            owner_password = read_password("Owner password for verification: ")
        return SecretMaterial(dict(values), owner_password)

    owner_password = _read_owner_password(read_password)
    values = {
        "postgresAdministratorPassword": secrets.token_urlsafe(32),
        "credentialEncryptionKey": Fernet.generate_key().decode("ascii"),
        "managementApiKey": secrets.token_urlsafe(32),
        "apimSubscriptionKey": secrets.token_hex(32),
        "apimProbeSubscriptionKey": secrets.token_hex(32),
        "bootstrapOwnerPasswordHash": hash_password(owner_password),
        "observerAdapterSharedKey": secrets.token_urlsafe(32),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"version": 1, "parameters": values}, handle, indent=2)
        handle.write("\n")
    print(f"Created secret state: {state_path}")
    return SecretMaterial(values, owner_password if require_owner_password else None)


def deployment_parameters(
    inputs: DeploymentInputs,
    secrets_: SecretMaterial,
    *,
    observer: Mapping[str, str] | None = None,
    existing_core: ExistingCore | None = None,
    resume_existing_environment: bool = False,
) -> JsonObject:
    values = dict(inputs.parameters)
    if inputs.directory_empty_initialization_allowed:
        if resume_existing_environment:
            raise DeploymentError("Existing installations require a reviewed directory upgrade")
        values["directoryExpectedCoreDigest"] = core_runtime_digest()
    for name in OBSERVER_ORCHESTRATOR_PARAMETERS:
        values.pop(name, None)
    if existing_core is not None and not resume_existing_environment:
        isolated_apim_defaults = {
            "apimApiId": f"{inputs.resource_prefix}-llm",
            "gatewayApiRelativePath": f"{inputs.resource_prefix}/llm",
            "apimProductId": f"{inputs.resource_prefix}-ai-consumers",
            "apimDashboardSubscriptionId": f"{inputs.resource_prefix}-dashboard",
            "apimProbeSubscriptionId": f"{inputs.resource_prefix}-publisher-probe",
            "apimAppInsightsLoggerId": f"{inputs.resource_prefix}-appinsights",
            "apimEventHubLoggerId": f"{inputs.resource_prefix}-eventhub",
            "apimDiagnosticSettingName": f"{inputs.resource_prefix}-gateway-logs",
            "observerAdapterKeyNamedValueName": f"{inputs.resource_prefix}-observer-key",
        }
        for name, default in isolated_apim_defaults.items():
            if not str(values.get(name) or "").strip():
                values[name] = default
    values.update({name: secrets_.values[name] for name in SECRET_PARAMETER_NAMES})
    values.update(
        bootstrapOwnerEmail=inputs.owner_email,
        provisionControlPlane=True,
        gatewayApplicationKeyManagementEnabled=True,
        controlPlaneEnabled=observer is not None,
        gatewayReleaseWorkerEnabled=observer is not None,
        provisionApimService=existing_core is None,
        provisionPostgres=not resume_existing_environment,
        deployApimBootstrap=not resume_existing_environment,
        existingApimName=existing_core.apim_name if existing_core else "",
        existingApimResourceGroupName=(
            existing_core.apim_resource_group_name if existing_core else ""
        ),
        existingApimPrincipalId=(existing_core.apim_principal_id if existing_core else ""),
        existingApimGatewayUrl=existing_core.apim_gateway_url if existing_core else "",
    )
    if observer is None:
        values["apimUsageObserver"] = {
            "mode": "disabled",
            "url": "",
            "keyNamedValue": "",
            "legacyFoundryUpstreamHost": "",
            "legacyFoundryUpstreamBasePath": "",
            "legacyDatabricksUpstreamHost": "",
            "legacyDatabricksUpstreamBasePath": "",
        }
    else:
        values["apimUsageObserver"] = {
            "mode": "enabled",
            "url": observer["webAppUrl"],
            "keyNamedValue": observer["adapterKeyNamedValueName"],
            "legacyFoundryUpstreamHost": "unused.invalid",
            "legacyFoundryUpstreamBasePath": "/",
            "legacyDatabricksUpstreamHost": "unused.invalid",
            "legacyDatabricksUpstreamBasePath": "/",
        }
    return _arm_parameter_document(values)


def _arm_parameter_document(values: Mapping[str, Any]) -> JsonObject:
    return {
        "$schema": (
            "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": {name: {"value": value} for name, value in values.items()},
    }


@contextmanager
def temporary_parameter_file(document: Mapping[str, Any], directory: Path) -> Iterator[Path]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, raw_path = tempfile.mkstemp(prefix="parameters-", suffix=".json", dir=directory)
    path = Path(raw_path)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
            handle.write("\n")
        yield path
    finally:
        path.unlink(missing_ok=True)


def require_prerequisites(runner: CommandRunner, subscription: str) -> None:
    missing = [name for name in ("az", "git", "uv", "npm") if shutil.which(name) is None]
    if missing:
        raise DeploymentError("Missing required tools: " + ", ".join(missing))
    runner.run_json(["az", "account", "show", "--subscription", subscription, "--output", "json"])
    runner.run(["az", "bicep", "version"], capture=True)


def require_new_postgres_target(runner: CommandRunner, inputs: DeploymentInputs) -> None:
    group = runner.run(
        [
            "az", "group", "exists", "--subscription", inputs.subscription,
            "--name", inputs.resource_group_name, "--output", "tsv",
        ],
        capture=True,
    ).stdout.strip()
    if group == "false":
        return
    if group != "true":
        raise DeploymentError("Azure did not confirm whether the target resource group exists")
    servers = runner.run(
        [
            "az", "postgres", "flexible-server", "list", "--subscription", inputs.subscription,
            "--resource-group", inputs.resource_group_name, "--query", "[].name", "--output", "tsv",
        ],
        capture=True,
    ).stdout.splitlines()
    prefix = f"pg-{inputs.resource_prefix}-"
    suffix = inputs.parameters.get("suffix")
    # The default Bicep suffix is uniqueString(subscription().id, resourceGroupName).
    suffix_pattern = re.escape(str(suffix)) if suffix is not None else r"[a-z0-9]{13}"
    pattern = re.escape(prefix) + suffix_pattern
    if any(re.fullmatch(pattern, server.strip(), re.IGNORECASE) for server in servers):
        raise DeploymentError(
            "Target PostgreSQL server already exists but deployment outputs are missing. "
            "Recover the original deployment state and outputs before continuing."
        )


def validate_flex_consumption_capabilities(runner: CommandRunner, inputs: DeploymentInputs) -> None:
    provider = runner.run(
        [
            "az",
            "provider",
            "show",
            "--subscription",
            inputs.subscription,
            "--namespace",
            "Microsoft.App",
            "--query",
            "registrationState",
            "--output",
            "tsv",
        ],
        capture=True,
    )
    if provider.stdout.strip() != "Registered":
        raise DeploymentError(
            "Microsoft.App must be registered before deploying Flex Consumption apps"
        )
    locations = runner.run(
        [
            "az",
            "functionapp",
            "list-flexconsumption-locations",
            "--subscription",
            inputs.subscription,
            "--query",
            "[].name",
            "--output",
            "tsv",
        ],
        capture=True,
    )
    available = {location.strip().lower() for location in locations.stdout.splitlines()}
    if inputs.location.lower() not in available:
        raise DeploymentError(
            f"Flex Consumption is unavailable in {inputs.location} for this subscription"
        )


def validate_postgres_capabilities(runner: CommandRunner, inputs: DeploymentInputs) -> None:
    if inputs.parameters.get("provisionPostgres", True) is False:
        return
    capabilities = runner.run_json(
        [
            "az",
            "postgres",
            "flexible-server",
            "list-skus",
            "--subscription",
            inputs.subscription,
            "--location",
            inputs.postgres_location,
            "--query",
            (
                "[0].{reason:reason,versions:supportedServerVersions[].name,"
                "editions:supportedServerEditions[].{name:name,"
                "skus:supportedServerSkus[].{name:name,zones:supportedZones}}}"
            ),
            "--output",
            "json",
        ]
    )
    versions = capabilities.get("versions")
    if not isinstance(versions, list) or POSTGRES_VERSION not in versions:
        reason = capabilities.get("reason")
        detail = f": {reason}" if isinstance(reason, str) and reason else ""
        raise DeploymentError(
            f"PostgreSQL {POSTGRES_VERSION} is unavailable in {inputs.postgres_location}{detail}"
        )

    combination_supported = False
    editions = capabilities.get("editions")
    if isinstance(editions, list):
        for edition in editions:
            if not isinstance(edition, dict) or edition.get("name") != inputs.postgres_tier:
                continue
            skus = edition.get("skus")
            if not isinstance(skus, list):
                continue
            for sku in skus:
                if not isinstance(sku, dict) or sku.get("name") != inputs.postgres_sku_name:
                    continue
                zones = sku.get("zones")
                combination_supported = (
                    isinstance(zones, list) and POSTGRES_AVAILABILITY_ZONE in zones
                )
                if combination_supported:
                    break
    if not combination_supported:
        raise DeploymentError(
            f"PostgreSQL {inputs.postgres_tier}/{inputs.postgres_sku_name} in zone "
            f"{POSTGRES_AVAILABILITY_ZONE} is unavailable in {inputs.postgres_location}"
        )


def _deployment_command(
    action: str,
    inputs: DeploymentInputs,
    template: Path,
    parameter_file: Path,
    deployment_name: str,
) -> list[str]:
    command = [
        "az",
        "deployment",
        "sub",
        action,
        "--subscription",
        inputs.subscription,
        "--name",
        deployment_name,
        "--location",
        inputs.location,
        "--template-file",
        str(template),
        "--parameters",
        f"@{parameter_file}",
        "--output",
        "json",
    ]
    if action == "what-if":
        command.extend(["--no-pretty-print", "--result-format", "FullResourcePayloads"])
    return command


def _resource_group_deployment_command(
    action: str,
    inputs: DeploymentInputs,
    template: Path,
    parameter_file: Path,
    deployment_name: str,
) -> list[str]:
    command = [
        "az",
        "deployment",
        "group",
        action,
        "--subscription",
        inputs.subscription,
        "--resource-group",
        inputs.resource_group_name,
        "--name",
        deployment_name,
        "--template-file",
        str(template),
        "--parameters",
        f"@{parameter_file}",
        "--output",
        "json",
    ]
    if action == "what-if":
        command.extend(["--no-pretty-print", "--result-format", "FullResourcePayloads"])
    return command


def _what_if_counts(result: Mapping[str, Any]) -> Counter[str]:
    changes = result.get("changes")
    if not isinstance(changes, list):
        properties = result.get("properties")
        changes = properties.get("changes", []) if isinstance(properties, dict) else []
    if not isinstance(changes, list):
        raise DeploymentError("Azure what-if returned an invalid changes value")
    counts = Counter(
        str(change.get("changeType", "Unknown")) for change in changes if isinstance(change, dict)
    )
    print("What-if: " + ", ".join(f"{name}={count}" for name, count in sorted(counts.items())))
    if counts["Delete"]:
        raise DeploymentError("What-if contains Delete changes; deployment stopped")
    return counts


def what_if(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> Counter[str]:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        result = runner.run_json(
            _deployment_command("what-if", inputs, template, parameter_file, deployment_name)
        )
    return _what_if_counts(result)


def what_if_resource_group(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> Counter[str]:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        result = runner.run_json(
            _resource_group_deployment_command(
                "what-if", inputs, template, parameter_file, deployment_name
            )
        )
    return _what_if_counts(result)


def deploy_template(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> JsonObject:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        return runner.run_json(
            _deployment_command("create", inputs, template, parameter_file, deployment_name)
        )


def deploy_resource_group_template(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> JsonObject:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        return runner.run_json(
            _resource_group_deployment_command(
                "create", inputs, template, parameter_file, deployment_name
            )
        )


def deployment_outputs(result: Mapping[str, Any]) -> dict[str, Any]:
    properties = result.get("properties")
    raw_outputs = properties.get("outputs") if isinstance(properties, dict) else None
    if not isinstance(raw_outputs, dict):
        raise DeploymentError("Azure deployment returned no outputs")
    outputs: dict[str, Any] = {}
    for name, entry in raw_outputs.items():
        if isinstance(entry, dict) and "value" in entry:
            outputs[str(name)] = entry["value"]
    return outputs


def source_version(runner: CommandRunner) -> str:
    result = runner.run(
        ["git", "rev-parse", "--short=12", "HEAD"],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    return result.stdout.strip()


def observer_source_version(runner: CommandRunner) -> str:
    result = runner.run(
        ["git", "rev-parse", "HEAD:infra/envoy-cache-adapter",
         *(f"HEAD:{path}" for path in OBSERVER_SHARED_PATHS)],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    return hashlib.sha256(result.stdout.strip().encode()).hexdigest()[:12]


@contextmanager
def observer_build_context(root: Path = REPOSITORY_ROOT) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="turnstile-observer-build-") as temporary:
        context = Path(temporary)
        sources = {
            **{name: root / "infra/envoy-cache-adapter" / name for name in OBSERVER_RUNTIME_FILES},
            **{name: root / name for name in OBSERVER_SHARED_PATHS},
        }
        for relative, source in sources.items():
            if not source.is_file() or source.is_symlink():
                raise DeploymentError("Observer build requires regular allowlisted source files")
            destination = context / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        yield context


def deterministic_zip(source: Path, destination: Path) -> None:
    with zipfile.ZipFile(
        destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for path in sorted(item for item in source.rglob("*") if item.is_file()):
            relative = path.relative_to(source).as_posix()
            info = zipfile.ZipInfo(relative, FIXED_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            source_mode = path.stat().st_mode
            archive_permissions = 0o755 if source_mode & 0o111 else 0o644
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | archive_permissions) << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)


def linux_dependency_command(staged: Path) -> list[str]:
    target = staged / ".python_packages" / "lib" / "site-packages"
    target.mkdir(parents=True)
    return [
        "uv",
        "pip",
        "install",
        "--python-platform",
        "x86_64-manylinux_2_28",
        "--python-version",
        "3.11",
        "--target",
        str(target),
        "--requirements",
        str(staged / "requirements.txt"),
        "--constraint",
        str(staged / "constraints.txt"),
    ]


def pip_linux_dependency_command(staged: Path, pip: str | Sequence[str]) -> list[str]:
    target = staged / ".python_packages" / "lib" / "site-packages"
    target.mkdir(parents=True, exist_ok=True)
    return [
        *([pip] if isinstance(pip, str) else pip),
        "install",
        "--disable-pip-version-check",
        "--only-binary=:all:",
        "--platform",
        "manylinux_2_28_x86_64",
        "--platform",
        "manylinux_2_17_x86_64",
        "--platform",
        "manylinux2014_x86_64",
        "--implementation",
        "cp",
        "--python-version",
        "3.11",
        "--target",
        str(target),
        "--requirement",
        str(staged / "requirements.txt"),
        "--constraint",
        str(staged / "constraints.txt"),
    ]


def validate_packaged_dependencies(staged: Path) -> None:
    lock_bytes = (REPOSITORY_ROOT / "uv.lock").read_bytes()
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    allowed: dict[str, set[str]] = {}
    for package in lock["package"]:
        name = re.sub(r"[-_.]+", "-", package["name"]).lower()
        allowed.setdefault(name, set()).add(package["version"])
    installed: dict[str, str] = {}
    target = staged / ".python_packages" / "lib" / "site-packages"
    for distribution in distributions(path=[str(target)]):
        name = re.sub(r"[-_.]+", "-", distribution.metadata["Name"] or "").lower()
        version = distribution.version
        if name in installed or version not in allowed.get(name, set()):
            raise DeploymentError(f"Packaged dependency does not match uv.lock: {name}=={version}")
        installed[name] = version
    if not installed:
        raise DeploymentError("The deployment package contains no installed dependencies")
    (staged / "dependency-manifest.json").write_text(
        json.dumps(
            {
                "lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
                "packages": dict(sorted(installed.items())),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _install_linux_dependencies(runner: CommandRunner, staged: Path) -> None:
    runner.run(
        [
            "uv",
            "export",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(staged / "constraints.txt"),
        ],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    try:
        runner.run(linux_dependency_command(staged), cwd=REPOSITORY_ROOT)
    except subprocess.CalledProcessError:
        candidates = [
            os.environ.get("TURNSTILE_BUILD_PYTHON"),
            sys.executable,
            shutil.which("python3"),
        ]
        build_python = None
        for candidate in dict.fromkeys(value for value in candidates if value):
            probe = subprocess.run(
                [
                    candidate,
                    "-c",
                    "import sys,pip; sys.exit(0 if sys.version_info >= (3,11) else 1)",
                ],
                capture_output=True,
                check=False,
            )
            if probe.returncode == 0:
                build_python = candidate
                break
        if build_python is None:
            raise DeploymentError(
                "uv failed; pip fallback requires Python 3.11+ with pip. "
                "Set TURNSTILE_BUILD_PYTHON to an existing compatible interpreter."
            ) from None
        print("uv dependency installation failed; retrying with pip.")
        runner.run(
            pip_linux_dependency_command(staged, [build_python, "-m", "pip"]),
            cwd=REPOSITORY_ROOT,
        )
    validate_packaged_dependencies(staged)


def build_packages(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    version: str,
) -> dict[str, Path]:
    environment = dict(os.environ)
    environment["VITE_ENTRA_CLIENT_ID"] = str(inputs.parameters.get("entraClientId") or "")
    tenants = inputs.parameters.get("entraAllowedTenantIds", [])
    environment["VITE_ENTRA_TENANT_ID"] = tenants[0] if len(tenants) == 1 else ""
    runner.run(["npm", "--prefix", "frontend", "ci"], cwd=REPOSITORY_ROOT)
    runner.run(
        ["npm", "--prefix", "frontend", "run", "build"],
        cwd=REPOSITORY_ROOT,
        env=environment,
    )
    build_root = inputs.state_path.parent / "build" / version
    if build_root.exists():
        shutil.rmtree(build_root)
    build_root.mkdir(parents=True)
    packages: dict[str, Path] = {}
    for target in ("api", "telemetry", "control-plane"):
        staged = build_root / target
        stage_deployment(target, staged)
        _install_linux_dependencies(runner, staged)
        archive = build_root / f"{target}.zip"
        deterministic_zip(staged, archive)
        packages[target] = archive
    return packages


def deploy_webapp_package(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    app_name: str,
    package: Path,
) -> None:
    token_result = runner.run_json(
        [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            inputs.subscription,
            "--resource",
            "https://management.azure.com/",
            "--query",
            "{accessToken:accessToken}",
            "--output",
            "json",
        ]
    )
    access_token = _output_string(token_result, "accessToken")
    publish_url = (
        f"https://{app_name}.scm.azurewebsites.net/api/publish?type=zip&clean=true&restart=true"
    )
    try:
        payload = package.read_bytes()
        request = urllib.request.Request(
            publish_url,
            data=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/zip",
            },
            method="POST",
        )
        print(f"$ POST {publish_url} (Microsoft Entra authentication)")
        _open_without_proxy(request, 1800)
    except (OSError, urllib.error.URLError) as error:
        raise DeploymentError(
            f"Microsoft Entra package deployment failed for {app_name}: {error}"
        ) from error


def deploy_packages(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    packages: Mapping[str, Path],
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    api_name = _output_string(outputs, "apiName")
    deploy_webapp_package(runner, inputs, api_name, packages["api"])
    wait_for_health(_output_string(outputs, "apiUrl"), timeout_seconds=1800)
    for output_name, package_name in (
        ("telemetryFunctionName", "telemetry"),
        ("controlPlaneFunctionName", "control-plane"),
    ):
        function_name = _output_string(outputs, output_name)
        deploy_function_package(
            runner,
            inputs,
            resource_group,
            function_name,
            packages[package_name],
        )


def deploy_function_package(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    resource_group: str,
    function_name: str,
    package: Path,
) -> None:
    for attempt in range(1, 4):
        try:
            deploy_webapp_package(runner, inputs, function_name, package)
            return
        except DeploymentError:
            if attempt == 3:
                raise
            print(
                f"Function package deployment failed for {function_name}; "
                f"restarting before retry {attempt + 1}/3."
            )
            runner.run(
                [
                    "az",
                    "functionapp",
                    "restart",
                    "--subscription",
                    inputs.subscription,
                    "--resource-group",
                    resource_group,
                    "--name",
                    function_name,
                ]
            )
            time.sleep(15)


def restart_runtime_apps(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    api_name = _output_string(outputs, "apiName")
    for action in ("stop", "start"):
        runner.run(
            [
                "az",
                "webapp",
                action,
                "--subscription",
                inputs.subscription,
                "--resource-group",
                resource_group,
                "--name",
                api_name,
            ]
        )
    runner.run(
        [
            "az",
            "functionapp",
            "restart",
            "--subscription",
            inputs.subscription,
            "--resource-group",
            resource_group,
            "--name",
            _output_string(outputs, "controlPlaneFunctionName"),
        ]
    )


def _output_string(outputs: Mapping[str, Any], name: str) -> str:
    value = outputs.get(name)
    if not isinstance(value, str) or not value:
        raise DeploymentError(f"Deployment output {name} is missing")
    return value


def observer_names(inputs: DeploymentInputs) -> tuple[str, str]:
    digest = hashlib.sha256(
        f"{inputs.subscription}:{inputs.resource_group_name}".encode()
    ).hexdigest()[:12]
    compact_prefix = re.sub(r"[^a-z0-9]", "", inputs.resource_prefix.lower())
    return f"cr{compact_prefix}{digest}"[:50], f"obs-{compact_prefix}-{digest}"[:60]


def observer_plan_name(inputs: DeploymentInputs) -> str:
    digest = hashlib.sha256(
        f"{inputs.subscription}:{inputs.resource_group_name}".encode()
    ).hexdigest()[:12]
    return f"plan-obs-{digest}"


def observer_parameters(
    inputs: DeploymentInputs,
    platform_outputs: Mapping[str, Any],
    secrets_: SecretMaterial,
    version: str,
    existing_observer: Mapping[str, Any] | None = None,
) -> JsonObject:
    if existing_observer is None:
        acr_name, web_app_name = observer_names(inputs)
    else:
        acr_name = _output_string(existing_observer, "acrName")
        web_app_name = _output_string(existing_observer, "webAppName")
    apim_resource_group_name = platform_outputs.get("apimResourceGroupName")
    if not isinstance(apim_resource_group_name, str) or not apim_resource_group_name:
        apim_resource_group_name = _output_string(platform_outputs, "resourceGroupName")
    if existing_observer is None:
        acr_resource_group_name = _output_string(platform_outputs, "resourceGroupName")
    elif "acrResourceGroupName" in existing_observer:
        acr_resource_group_name = _output_string(existing_observer, "acrResourceGroupName")
    else:
        acr_resource_group_name = apim_resource_group_name
    adapter_key_named_value_name = platform_outputs.get("observerAdapterKeyNamedValueName")
    if not isinstance(adapter_key_named_value_name, str) or not adapter_key_named_value_name:
        adapter_key_named_value_name = "turnstile-envoy-adapter-key"
    return _arm_parameter_document(
        {
            "resourceGroupName": _output_string(platform_outputs, "resourceGroupName"),
            "apimResourceGroupName": apim_resource_group_name,
            "location": inputs.location,
            "appServicePlanName": observer_plan_name(inputs),
            "appServicePlanSkuName": inputs.observer_plan_sku_name,
            "appServicePlanWorkerCount": inputs.observer_plan_worker_count,
            "webAppName": web_app_name,
            "acrName": acr_name,
            "acrResourceGroupName": acr_resource_group_name,
            "provisionAcr": existing_observer is None,
            "imageTag": version,
            "eventHubNamespaceName": _output_string(platform_outputs, "eventHubNamespaceName"),
            "eventHubName": "token-usage",
            "apimName": _output_string(platform_outputs, "apimName"),
            "adapterKeyNamedValueName": adapter_key_named_value_name,
            "adapterSharedKey": secrets_.values["observerAdapterSharedKey"],
        }
    )


def runtime_release_parameters(
    secrets_: SecretMaterial,
    platform_outputs: Mapping[str, Any],
    observer_outputs: Mapping[str, Any],
    current_api_settings: Mapping[str, str],
    current_control_plane_settings: Mapping[str, str],
) -> JsonObject:
    return _arm_parameter_document(
        {
            "apiName": _output_string(platform_outputs, "apiName"),
            "controlPlaneFunctionName": _output_string(
                platform_outputs, "controlPlaneFunctionName"
            ),
            "apimGatewayUrl": _output_string(platform_outputs, "gatewayApiPath"),
            "apimSubscriptionKey": secrets_.values["apimSubscriptionKey"],
            "usageObserverUrl": _output_string(observer_outputs, "webAppUrl"),
            "usageObserverKeyNamedValue": _output_string(
                observer_outputs, "adapterKeyNamedValueName"
            ),
            "publicationWorkerEnabled": True,
            "releaseWorkerEnabled": True,
            "currentApiSettings": dict(current_api_settings),
            "currentControlPlaneSettings": dict(current_control_plane_settings),
        }
    )


def current_app_settings(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    app_name: str,
) -> dict[str, str]:
    resource_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        f"/providers/Microsoft.Web/sites/{app_name}/config/appsettings/list"
    )
    result = runner.run_json(
        [
            "az",
            "rest",
            "--method",
            "post",
            "--url",
            f"https://management.azure.com{resource_id}?api-version=2024-11-01",
            "--output",
            "json",
        ]
    )
    properties = result.get("properties")
    if not isinstance(properties, dict) or any(
        not isinstance(name, str) or not isinstance(value, str)
        for name, value in properties.items()
    ):
        raise DeploymentError(f"App Service returned invalid settings for {app_name}")
    return dict(properties)


def build_and_start_observer(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    observer_outputs: Mapping[str, Any],
    version: str,
) -> None:
    acr_name = _output_string(observer_outputs, "acrName")
    image = _output_string(observer_outputs, "image")
    image_repository_and_tag = image.split("/", maxsplit=1)[1]
    try:
        runner.run(
            [
                "az",
                "acr",
                "repository",
                "show",
                "--subscription",
                inputs.subscription,
                "--name",
                acr_name,
                "--image",
                image_repository_and_tag,
                "--output",
                "none",
            ],
            capture=True,
        )
    except subprocess.CalledProcessError:
        pass
    else:
        print(f"Observer image already exists: {image_repository_and_tag} ({version})")
        return
    with observer_build_context() as context:
        runner.run(
            [
                "az", "acr", "build", "--subscription", inputs.subscription,
                "--registry", acr_name, "--image", image_repository_and_tag,
                "--file", "Dockerfile", ".",
            ],
            cwd=context,
        )
    web_app_name = _output_string(observer_outputs, "webAppName")
    runner.run(
        [
            "az",
            "webapp",
            "restart",
            "--subscription",
            inputs.subscription,
            "--resource-group",
            inputs.resource_group_name,
            "--name",
            web_app_name,
        ]
    )
    print(f"Observer image ready: {image_repository_and_tag} ({version})")


def _open_without_proxy(request: urllib.request.Request, timeout: float) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        body = response.read()
    if not isinstance(body, bytes):
        raise DeploymentError("HTTP response body was not bytes")
    return body


def wait_for_health(api_url: str, timeout_seconds: int = 180) -> str:
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    while time.monotonic() < deadline:
        try:
            body = _open_without_proxy(
                urllib.request.Request(f"{api_url.rstrip('/')}/health"), 15
            ).decode("utf-8")
            return body
        except (OSError, urllib.error.URLError) as error:
            last_error = str(error)
        time.sleep(3)
    raise DeploymentError(f"API health check did not recover: {last_error}")


def wait_for_observer_health(observer_url: str) -> str:
    return wait_for_health(observer_url, timeout_seconds=1800)


def _directory_response(client: httpx.Client, path: str) -> Any:
    try:
        response = client.get(path)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as error:
        raise DeploymentError(
            f"Directory verification failed for {path}: HTTP {error.response.status_code}"
        ) from error
    except (httpx.RequestError, ValueError) as error:
        raise DeploymentError(f"Directory verification could not read {path}") from error


def verify_directory_access(client: httpx.Client, *, organization_management: bool) -> None:
    if organization_management:
        capabilities = _directory_response(client, "/api/v1/organization-management/capabilities")
        if not isinstance(capabilities, dict) or any(
            capabilities.get(key) is not True
            for key in ("available", "can_read", "can_manage_organizations")
        ):
            raise DeploymentError("Organization management is unavailable to the Owner")
        version = capabilities.get("directory_version")
        if type(version) is not int or version < 1:
            raise DeploymentError(
                "Organization management did not report an active directory version"
            )
        organizations = _directory_response(client, "/api/v1/organization-management/organizations")
        if not isinstance(organizations, list):
            raise DeploymentError("Organization management did not return an organization list")
        print(f"Organization management verified: directory version {version}")

    permissions = _directory_response(client, "/api/v1/permission-management")
    if (
        not isinstance(permissions, dict)
        or permissions.get("download_policy_available") is not True
        or not isinstance(permissions.get("groups"), dict)
    ):
        raise DeploymentError("Permission management did not return the database directory policy")
    print("Permission management verified")


def deployed_apim_target(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any]
) -> ApimTargetWrite:
    core = ExistingCore.from_outputs(outputs)
    api_id = _output_string(outputs, "apimApiId")
    scope = [
        "--subscription", inputs.subscription, "--resource-group", core.apim_resource_group_name,
    ]
    service = runner.run_json([
        "az", "apim", "show", *scope, "--name", core.apim_name,
        "--query", "{id:id,state:provisioningState,gateway:gatewayUrl,"
        "hostnames:hostnameConfigurations[?type=='Proxy'].hostName,principal:identity.principalId}",
        "--output", "json",
    ])
    api = runner.run_json([
        "az", "apim", "api", "show", *scope, "--service-name", core.apim_name,
        "--api-id", api_id, "--query", "{id:id,path:path}", "--output", "json",
    ])
    account = runner.run_json([
        "az", "account", "show", "--subscription", inputs.subscription,
        "--query", "{subscription:id,tenant:tenantId}", "--output", "json",
    ])
    resource_id = (
        f"/subscriptions/{account.get('subscription')}/resourceGroups/{core.apim_resource_group_name}"
        f"/providers/Microsoft.ApiManagement/service/{core.apim_name}"
    )
    management_endpoint = f"https://management.azure.com{resource_id}"
    gateway_origin = core.apim_gateway_url.rstrip("/")
    gateway_endpoint = _output_string(outputs, "gatewayApiPath").rstrip("/")
    gateway_origins = {str(service.get("gateway")).rstrip("/").casefold()}
    gateway_origins.update(f"https://{name.casefold()}" for name in service.get("hostnames") or [])
    if (
        service.get("state") != "Succeeded"
        or str(service.get("id")).casefold() != resource_id.casefold()
        or str(service.get("principal")).casefold() != core.apim_principal_id.casefold()
        or str(api.get("id")).casefold() != f"{resource_id}/apis/{api_id}".casefold()
        or not api.get("path")
        or gateway_origin.casefold() not in gateway_origins
        or gateway_endpoint != f"{gateway_origin}/{api['path']}"
    ):
        raise DeploymentError(
            f"Azure APIM {core.apim_name}/{api_id} does not match the deployment outputs"
        )
    # Older saved deployments predate the dashboard subscription output.
    dashboard_default = (
        f"{inputs.resource_prefix}-dashboard"
        if ExistingCore.from_parameters(inputs.parameters) is not None
        else DEFAULT_APIM_DASHBOARD_SUBSCRIPTION_ID
    )
    dashboard_subscription_id = outputs.get("apimDashboardSubscriptionId") or _string_parameter(
        inputs.parameters, "apimDashboardSubscriptionId", dashboard_default
    )
    profile_id = uuid5(NAMESPACE_URL, f"{management_endpoint}/{api_id}".casefold())
    try:
        target = ApimTargetWrite.model_validate({
            "gateway_profile_id": profile_id,
            "name": core.apim_name,
            "management_endpoint": management_endpoint,
            "tenant_id": account.get("tenant"),
            "subscription_id": account.get("subscription"),
            "resource_group": core.apim_resource_group_name,
            "service_name": core.apim_name,
            "api_id": api_id,
            "gateway_endpoint": gateway_endpoint,
            "dashboard_subscription_id": dashboard_subscription_id,
            "probe_subscription_id": _output_string(outputs, "apimProbeSubscriptionId"),
        })
    except ValidationError as error:
        raise DeploymentError(
            "The deployment outputs contain an invalid APIM registration identity"
        ) from error
    print(f"Azure APIM verified: {core.apim_name}/{api_id}")
    return target


def verify_apim_gateway(
    target: ApimTargetWrite, principal_id: str, settings: Mapping[str, Mapping[str, str]]
) -> None:
    endpoint = str(target.gateway_endpoint).rstrip("/")
    expected_identity = {
        "AZURE_SUBSCRIPTION_ID": str(target.subscription_id),
        "APIM_RESOURCE_GROUP": target.resource_group,
        "APIM_SERVICE_NAME": target.service_name,
        "APIM_API_ID": target.api_id,
    }
    for app in ("api", "control-plane"):
        app_settings = settings[app]
        if app_settings.get("APIM_TARGET_REGISTRY_ENABLED", "").lower() != "true":
            raise DeploymentError(f"APIM target registration is disabled on {app}")
        mismatches = [
            key for key, value in expected_identity.items()
            if app_settings.get(key, "").casefold() != value.casefold()
        ]
        if app_settings.get("APIM_GATEWAY_URL", "").rstrip("/") != endpoint:
            mismatches.append("APIM_GATEWAY_URL")
        if (
            app == "api"
            and app_settings.get("APIM_PRINCIPAL_ID", "").casefold() != principal_id.casefold()
        ):
            mismatches.append("APIM_PRINCIPAL_ID")
        if (
            app == "control-plane"
            and app_settings.get("APIM_PROBE_SUBSCRIPTION_ID") != target.probe_subscription_id
        ):
            mismatches.append("APIM_PROBE_SUBSCRIPTION_ID")
        if mismatches:
            raise DeploymentError(
                f"The {app} APIM settings differ from Azure: {', '.join(mismatches)}"
            )
    credential = settings["api"].get("APIM_DASHBOARD_SUBSCRIPTION_KEY")
    if not credential:
        raise DeploymentError("The API has no APIM dashboard subscription credential")
    with httpx.Client(timeout=15, trust_env=False) as client:
        try:
            GatewayConnectionProbe(client).validate(
                target.gateway_endpoint,
                header_name="Ocp-Apim-Subscription-Key",
                credential=credential,
            )
        except GatewayConnectionProbeError as error:
            raise DeploymentError("APIM dashboard GET /v1/models did not pass") from error
    print("APIM dashboard GET /v1/models verified")


def _find_apim_registration(
    client: httpx.Client, expected: ApimTargetWrite, principal_id: str
) -> ApimTargetTopology | None:
    try:
        response = client.get(APIM_TARGETS_PATH)
        response.raise_for_status()
        topology = ApimTargetTopologyList.model_validate_json(response.content)
    except httpx.HTTPStatusError as error:
        raise DeploymentError(
            f"APIM registration read failed: HTTP {error.response.status_code}"
        ) from error
    except (httpx.RequestError, ValidationError) as error:
        raise DeploymentError("Could not read the Turnstile APIM registration list") from error
    if topology.total != len(topology.items) or not topology.resource_lifecycle_available:
        raise DeploymentError("The API did not return a complete APIM registration list")
    resource_id = (expected.management_endpoint.path or "").casefold()
    endpoint = str(expected.gateway_endpoint).rstrip("/")
    matches = [
        item for item in topology.items
        if item.target.arm_resource_id.rstrip("/").casefold() == resource_id
        or str(item.gateway_endpoint).rstrip("/") == endpoint
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise DeploymentError("Multiple APIM registrations match the deployed resource or endpoint")
    item = matches[0]
    target = item.target
    if (
        target.arm_resource_id.rstrip("/").casefold() != resource_id
        or target.api_id.casefold() != expected.api_id.casefold()
        or target.tenant_id != expected.tenant_id
        or str(target.principal_id).casefold() != principal_id.casefold()
        or target.probe_subscription_id != expected.probe_subscription_id
        or str(item.gateway_endpoint).rstrip("/") != endpoint
    ):
        raise DeploymentError("The APIM registration conflicts with the deployed APIM identity")
    managed = [
        row.deployment for row in item.deployments
        if row.deployment.kind == "managed" and row.deployment.retired_at is None
    ]
    if (
        target.drift_state != "in_sync"
        or len(managed) != 1
        or managed[0].apim_target_id != target.gateway_profile_id
        or str(managed[0].endpoint_url).rstrip("/") != endpoint
    ):
        raise DeploymentError(
            "The APIM registration has drift or is missing its matching Managed Gateway"
        )
    return item


def verify_apim_registration(
    client: httpx.Client, expected: ApimTargetWrite, principal_id: str, *, register_missing: bool
) -> ApimTargetTopology:
    registration = _find_apim_registration(client, expected, principal_id)
    if registration is not None:
        print(f"Turnstile APIM registration verified: {expected.service_name}/{expected.api_id}")
        return registration
    if not register_missing:
        raise DeploymentError(
            f"Turnstile APIM registration missing: {expected.service_name}/{expected.api_id}"
        )
    outcome = "no response"
    try:
        response = client.post(APIM_TARGETS_PATH, json=expected.model_dump(mode="json"))
        outcome = f"HTTP {response.status_code}"
    except httpx.RequestError:
        # A concurrent deployment or a lost response may have already registered the target.
        pass
    registration = _find_apim_registration(client, expected, principal_id)
    if registration is None:
        raise DeploymentError(f"APIM registration did not pass readback after {outcome}")
    print(f"Turnstile APIM registration confirmed: {expected.service_name}/{expected.api_id}")
    return registration


def verify_apim_model_publication(client: httpx.Client, registration: ApimTargetTopology) -> None:
    target = registration.target
    name = f"{target.service_name}/{target.api_id}"
    path = (
        f"/api/v1/model-management/gateways/{target.gateway_profile_id}/program-upgrades/preview"
    )
    try:
        response = client.get(path)
        if response.status_code == 409:
            raise DeploymentError(f"APIM {name} has no installed model publication program")
        response.raise_for_status()
        preview = response.json()
    except httpx.HTTPStatusError as error:
        raise DeploymentError(
            f"APIM {name} model publication check returned HTTP {error.response.status_code}"
        ) from error
    except (httpx.RequestError, ValueError) as error:
        raise DeploymentError(
            f"Could not read the APIM {name} model publication program"
        ) from error
    if not isinstance(preview, dict):
        raise DeploymentError(f"APIM {name} returned an invalid publication program preview")
    publication_id = preview.get("previous_publication_id")
    installation_digest = preview.get("previous_installation_sha256")
    installation = preview.get("current_installation")
    if installation is None:
        pending_upgrade = preview.get("registration")
        if pending_upgrade is None:
            installation = preview.get("installation")
        elif isinstance(pending_upgrade, dict) and (
            pending_upgrade.get("previous_publication_id") == publication_id
            and pending_upgrade.get("previous_installation_sha256") == installation_digest
        ):
            installation = pending_upgrade.get("installation")
    if (
        not publication_id
        or not isinstance(installation_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", installation_digest)
        or not isinstance(installation, dict)
        or installation.get("model_additions_enabled") is not True
    ):
        raise DeploymentError(f"APIM {name} is not ready to publish models")
    print(f"Turnstile model publication program verified: {name}")


def verify_expected_model_deployments(
    client: httpx.Client,
    gateway_client: httpx.Client,
    registration: ApimTargetTopology,
    credential: str,
    expected_deployments: Sequence[str],
) -> None:
    try:
        registry = client.get("/api/v1/model-management")
        registry.raise_for_status()
        models = registry.json()["models"]
        if not isinstance(models, list):
            raise ValueError("Invalid model registry")
        aliases: dict[str, set[str]] = {}
        for model in models:
            deployment = model["upstream_model_id"]
            alias = model["model_key"]
            if not isinstance(deployment, str) or not isinstance(alias, str) or not alias:
                raise ValueError("Invalid model identity")
            if model["enabled"] is True:
                aliases.setdefault(deployment.casefold(), set()).add(alias)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise DeploymentError("Could not read the enabled Turnstile model aliases") from error

    endpoint = str(registration.gateway_endpoint).rstrip("/")
    try:
        catalog = gateway_client.get(
            f"{endpoint}/v1/models",
            headers={"Ocp-Apim-Subscription-Key": credential, "Cache-Control": "no-cache"},
            follow_redirects=False,
        )
        catalog.raise_for_status()
        entries = catalog.json()["data"]
        if not isinstance(entries, list):
            raise ValueError("Invalid model catalog")
        published = {entry["id"] for entry in entries}
        if any(not isinstance(alias, str) or not alias for alias in published):
            raise ValueError("Invalid catalog alias")
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise DeploymentError(
            "Could not read model aliases from authenticated APIM catalog"
        ) from error

    missing_registry = []
    missing_apim = []
    for deployment in expected_deployments:
        registered_aliases = aliases.get(deployment.casefold())
        if not registered_aliases:
            missing_registry.append(deployment)
        elif published.isdisjoint(registered_aliases):
            missing_apim.append(deployment)
    failures = []
    if missing_registry:
        failures.append(f"missing or disabled in Turnstile: {', '.join(missing_registry)}")
    if missing_apim:
        failures.append(f"missing from APIM catalog: {', '.join(missing_apim)}")
    if failures:
        raise DeploymentError("Expected model deployments: " + ". ".join(failures))
    print(f"Expected model deployments verified in Turnstile and APIM: {len(expected_deployments)}")


def verify_owner_login(
    api_url: str,
    email: str,
    password: str,
    timeout_seconds: int = 180,
    *,
    directory_settings: Mapping[str, str] | None = None,
    verify_apim: Callable[[httpx.Client], None] | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    with httpx.Client(base_url=api_url, trust_env=False, timeout=30) as client:
        while time.monotonic() < deadline:
            try:
                result = client.post(
                    "/api/v1/auth/login", json={"email": email, "password": password}
                )
                result.raise_for_status()
                identity = result.json()
                if (
                    isinstance(identity, dict)
                    and identity.get("email") == email
                    and identity.get("role") == "owner"
                    and identity.get("method") == "password"
                ):
                    break
                last_error = "unexpected identity response"
            except httpx.HTTPStatusError as error:
                last_error = f"HTTP {error.response.status_code}"
            except (httpx.RequestError, ValueError):
                last_error = "no valid response"
            time.sleep(3)
        else:
            raise DeploymentError(f"Initial Owner password login failed: {last_error}")

        print(f"Initial Owner verified: {email} (role=owner, method=password)")
        if directory_settings and directory_settings.get("DIRECTORY_SOURCE") == "database":
            verify_directory_access(
                client,
                organization_management=directory_settings.get(
                    "ORGANIZATION_MANAGEMENT_ENABLED", ""
                ).lower() == "true",
            )
        if verify_apim is not None:
            verify_apim(client)


def verify_deployment_access(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    settings: Mapping[str, Mapping[str, str]],
    password: str,
    *,
    register_missing_apim: bool,
    expected_deployments: Sequence[str] = (),
) -> None:
    def verify_apim(client: httpx.Client) -> None:
        target = deployed_apim_target(runner, inputs, outputs)
        principal_id = _output_string(outputs, "apimPrincipalId")
        verify_apim_gateway(target, principal_id, settings)
        registration = verify_apim_registration(
            client, target, principal_id, register_missing=register_missing_apim
        )
        verify_apim_model_publication(client, registration)
        if expected_deployments:
            with httpx.Client(timeout=15, trust_env=False) as gateway_client:
                verify_expected_model_deployments(
                    client, gateway_client, registration,
                    settings["api"]["APIM_DASHBOARD_SUBSCRIPTION_KEY"], expected_deployments,
                )

    verify_owner_login(
        _output_string(outputs, "apiUrl"), inputs.owner_email, password,
        timeout_seconds=180 if register_missing_apim else 30,
        directory_settings=settings["api"],
        verify_apim=verify_apim,
    )


def _frontend_asset_name(index: str) -> str:
    match = re.search(r"assets/index-[A-Za-z0-9_-]+\.js", index)
    if match is None:
        raise DeploymentError("Frontend index does not identify its built JavaScript asset")
    return match.group(0)


def frontend_asset(index_path: Path = REPOSITORY_ROOT / "frontend" / "dist" / "index.html") -> str:
    return _frontend_asset_name(index_path.read_text(encoding="utf-8"))


def verify_frontend_asset(api_url: str, expected_asset: str | None = None) -> None:
    body = _open_without_proxy(urllib.request.Request(f"{api_url.rstrip('/')}/"), 30).decode(
        "utf-8"
    )
    asset = _frontend_asset_name(body)
    if expected_asset is not None and asset != expected_asset:
        raise DeploymentError(
            f"Served frontend asset does not match the package: expected {expected_asset}"
        )
    request = urllib.request.Request(f"{api_url.rstrip('/')}/{asset}")
    script = _open_without_proxy(request, 30).lstrip()
    if not script or script.startswith(b"<"):
        raise DeploymentError(f"Served frontend asset is not JavaScript: {asset}")
    print(f"Frontend asset verified: {asset}")


def verify_function_indexing(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    for output_name, expected in EXPECTED_FUNCTIONS.items():
        function_name = _output_string(outputs, output_name)
        result = runner.run(
            [
                "az",
                "functionapp",
                "function",
                "list",
                "--subscription",
                inputs.subscription,
                "--resource-group",
                resource_group,
                "--name",
                function_name,
                "--query",
                "[].name",
                "--output",
                "tsv",
            ],
            capture=True,
        )
        indexed = {name.rsplit("/", maxsplit=1)[-1] for name in result.stdout.splitlines()}
        missing = expected - indexed
        if missing:
            raise DeploymentError(
                f"Function app {function_name} did not index: {', '.join(sorted(missing))}"
            )
        print(f"Function indexing verified: {function_name} ({len(expected)} expected functions)")


def verify_telemetry_function_health(
    outputs: Mapping[str, Any], timeout_seconds: int = 1800
) -> None:
    function_name = _output_string(outputs, "telemetryFunctionName")
    health_url = f"https://{function_name}.azurewebsites.net/api"
    wait_for_health(health_url, timeout_seconds=timeout_seconds)
    print(f"Telemetry Function host verified: {function_name}")


def _confirm_deployment(assume_yes: bool) -> None:
    if assume_yes:
        return
    if input("Type 'deploy' to create or update these resources: ").strip() != "deploy":
        raise DeploymentError("Deployment cancelled")


def _outputs_path(inputs: DeploymentInputs) -> Path:
    return inputs.state_path.with_name(inputs.state_path.stem + ".outputs.json")


def load_saved_outputs(inputs: DeploymentInputs) -> dict[str, Any] | None:
    path = _outputs_path(inputs)
    if not path.exists():
        return None
    try:
        outputs = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DeploymentError(f"Invalid deployment outputs: {path}") from error
    if not isinstance(outputs, dict):
        raise DeploymentError(f"Deployment outputs must be an object: {path}")
    return outputs


def load_existing_core(inputs: DeploymentInputs) -> ExistingCore | None:
    outputs = load_saved_outputs(inputs)
    return ExistingCore.from_outputs(outputs) if outputs is not None else None


def _write_outputs(inputs: DeploymentInputs, outputs: Mapping[str, Any]) -> None:
    destination = _outputs_path(inputs)
    _write_private_json(destination, outputs)
    print(f"Deployment outputs: {destination}")


def _write_private_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix="upgrade-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _upgrade_lock(directory: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as error:
        raise DeploymentError("APIM upgrades require a POSIX deployment host") from error
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a+") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DeploymentError("Another process owns this APIM upgrade") from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def gateway_upgrade(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    action: str,
    *,
    assume_yes: bool = False,
) -> None:
    if (
        _output_string(outputs, "resourceGroupName").casefold()
        != inputs.resource_group_name.casefold()
    ):
        raise DeploymentError("Saved deployment outputs belong to a different resource group")
    core = ExistingCore.from_outputs(outputs)
    api_id = _output_string(outputs, "apimApiId")
    resource_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{core.apim_resource_group_name}"
        f"/providers/Microsoft.ApiManagement/service/{core.apim_name}/apis/{api_id}"
    )
    application_ids = tuple(
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        f"/providers/Microsoft.Web/sites/{_output_string(outputs, name)}"
        for name in ("apiName", "controlPlaneFunctionName")
    )
    template = REPOSITORY_ROOT / "infra/apim-upgrade.bicep"
    parent_path = REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml"
    denial_path = REPOSITORY_ROOT / "infra/policies/provider-neutral-images-policy.xml"
    canonical = parent_path.read_text(encoding="utf-8")
    denial = denial_path.read_text(encoding="utf-8")
    bindings = {
        "apiResourceId": resource_id,
        "applications": list(application_ids),
        "templates": {
            str(path.relative_to(REPOSITORY_ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                template,
                REPOSITORY_ROOT / "infra/modules/apim-upgrade.bicep",
                parent_path,
                denial_path,
                REPOSITORY_ROOT / "scripts/apim_upgrade.py",
                REPOSITORY_ROOT / "scripts/deploy.py",
            )
        },
    }
    directory = inputs.state_path.with_suffix(".upgrades") / UPGRADE_VERSION
    credentials = runner.run_json(
        [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            inputs.subscription,
            "--resource",
            "https://management.azure.com/",
            "--output",
            "json",
        ]
    )
    token = credentials.pop("accessToken")
    with (
        _upgrade_lock(directory),
        httpx.Client(
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=60,
            trust_env=False,
        ) as client,
    ):
        token = ""

        def preview(
            plan: ImageUpgradePlan,
            stage: str,
            revision: str,
            create_revision: bool,
        ) -> tuple[JsonObject, str]:
            parameters = _arm_parameter_document(
                upgrade_parameters(plan, stage, revision, create_revision=create_revision)
            )
            name = f"apim-{document_digest(plan.document())[:24]}-{stage}"
            with temporary_parameter_file(parameters, directory) as parameter_file:
                result = runner.run_json(
                    _deployment_command("what-if", inputs, template, parameter_file, name)
                )
            validate_upgrade_what_if(result, plan, stage, revision)
            _what_if_counts(result)
            _write_private_json(directory / f"what-if-{stage}.json", result)
            return parameters, name

        def deploy(
            plan: ImageUpgradePlan,
            stage: str,
            revision: str,
            create_revision: bool,
        ) -> None:
            name = f"apim-{document_digest(plan.document())[:24]}-{stage}"
            prior = client.get(
                f"https://management.azure.com/subscriptions/{inputs.subscription}"
                f"/providers/Microsoft.Resources/deployments/{name}",
                params={"api-version": "2025-04-01"},
            )
            if prior.status_code == 200:
                state = prior.json().get("properties", {}).get("provisioningState")
                if state not in {"Succeeded", "Failed", "Canceled"}:
                    raise ApimUpgradeError(
                        "The previous ARM upgrade operation is not terminal; do not retry"
                    )
            elif prior.status_code != 404:
                raise ApimUpgradeError("The previous ARM upgrade status could not be verified")
            parameters, name = preview(plan, stage, revision, create_revision)
            with temporary_parameter_file(parameters, directory) as parameter_file:
                result = runner.run_json(
                    _deployment_command("create", inputs, template, parameter_file, name)
                )
            if result.get("properties", {}).get("provisioningState") != "Succeeded":
                raise ApimUpgradeError("ARM upgrade has not completed successfully")

        backend = AzureUpgradeBackend(
            client, resource_id, (application_ids[0], application_ids[1]), deploy
        )
        current = backend.read()
        if current is None:
            raise DeploymentError("Saved API is absent; an upgrade cannot initialize a new API")
        if action == "check":
            if plan_image_upgrade(resource_id, current, canonical).required:
                raise DeploymentError(
                    "APIM infrastructure upgrade required before package deployment: "
                    "run scripts.deploy plan-upgrade, then upgrade in a maintenance window"
                )
            return
        plan_path, journal_path = directory / "plan.json", directory / "journal.json"
        if plan_path.exists():
            document = json.loads(plan_path.read_text(encoding="utf-8"))
            if document.get("binding") != bindings:
                raise DeploymentError(
                    "The saved upgrade plan inputs changed; review the prior plan"
                )
            raw = document["plan"]
            plan = ImageUpgradePlan(**{**raw, "source": GatewaySnapshot(**raw["source"])})
            if (
                plan.document()
                != plan_image_upgrade(resource_id, plan.source, canonical).document()
            ):
                raise DeploymentError("The saved upgrade plan failed validation")
        else:
            if action != "plan-upgrade":
                raise DeploymentError("Run plan-upgrade before applying or rolling back an upgrade")
            plan = plan_image_upgrade(resource_id, current, canonical)
            _write_private_json(plan_path, {"binding": bindings, "plan": plan.document()})
        if not plan.required:
            if plan_image_upgrade(resource_id, current, canonical).required:
                raise DeploymentError("The API no longer satisfies the recorded no-change plan")
            print("APIM infrastructure is current; no resource writes are required")
            return
        journal = (
            json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else None
        )
        if (
            action != "rollback-upgrade"
            and journal is not None
            and journal.get("status") == "passed"
            and current.revision != plan.revision
            and not plan_image_upgrade(resource_id, current, canonical).required
        ):
            print("The current revision retains the completed upgrade; no resource writes required")
            return
        if action == "plan-upgrade":
            candidate = backend.read(plan.revision)
            preview(plan, "prepare", plan.revision, candidate is None)
            print(f"APIM upgrade plan: {plan_path}")
            print("Drain publication work and stop API/Control-plane before applying this plan")
            return
        _confirm_deployment(assume_yes)
        result = execute_image_upgrade(
            plan,
            backend,
            denial,
            journal,
            lambda value: _write_private_json(journal_path, value),
            rollback=action == "rollback-upgrade",
        )
        print(f"APIM infrastructure upgrade: {result['status']}")
        print("API and Control-plane remain stopped; resume through the reviewed package rollout")


def current_directory_runtime_settings(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any]
) -> dict[str, dict[str, str]]:
    return {
        name: current_app_settings(runner, inputs, _output_string(outputs, output_name))
        for name, output_name in (
            ("api", "apiName"),
            ("telemetry", "telemetryFunctionName"),
            ("control-plane", "controlPlaneFunctionName"),
        )
    }


def validate_directory_runtime_release(
    settings: Mapping[str, Mapping[str, str]], *, require_initialization: bool = False
) -> None:
    if not require_initialization and not any(
        values.get("DIRECTORY_SOURCE") == "database" for values in settings.values()
    ):
        return
    expected = core_runtime_digest()
    if set(settings) != {"api", "telemetry", "control-plane"} or any(
        values.get("DIRECTORY_SOURCE") != "database"
        or values.get("DIRECTORY_EXPECTED_CORE_DIGEST") != expected
        for values in settings.values()
    ):
        if require_initialization:
            raise DeploymentError(
                "Fresh directory requires database mode and the matching core digest on the API, "
                "Telemetry and Control-plane apps. Review the platform settings before deploying."
            )
        raise DeploymentError(
            "Active database directory requires a compatible three-package maintenance update. "
            "Do not publish a changed core against the old expected digest. "
            "Follow plan/organization-management/operations.md Compatible Runtime Updates."
        )
    if require_initialization and any(
        settings["api"].get(flag, "").lower() != "true"
        for flag in ("DIRECTORY_EMPTY_INITIALIZATION_ALLOWED", "ORGANIZATION_MANAGEMENT_ENABLED")
    ):
        raise DeploymentError(
            "Fresh directory requires initialization and organization management on the API"
        )


def verify_existing_deployment(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    password: str,
    *,
    hostname: str | None,
    expected_deployments: Sequence[str] = (),
) -> None:
    api_url = _output_string(outputs, "apiUrl")
    public_url = api_url
    if hostname:
        hostname = hostname.lower()
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", hostname):
            raise DeploymentError("--hostname must be a hostname without a scheme, port or path")
        public_url = f"https://{hostname}"
    failures: list[str] = []

    def check(label: str, action: Callable[[], Any]) -> None:
        try:
            action()
        except (DeploymentError, OSError, subprocess.CalledProcessError) as error:
            failures.append(label)
            print(f"[FAIL] {label}: {error}", file=sys.stderr, flush=True)
        else:
            print(f"[PASS] {label}", flush=True)

    settings: dict[str, dict[str, str]] = {}

    def verify_custom_domain() -> None:
        app = runner.run_json([
            "az", "webapp", "show", "--subscription", inputs.subscription,
            "--resource-group", _output_string(outputs, "resourceGroupName"),
            "--name", _output_string(outputs, "apiName"),
            "--query",
            "{httpsOnly:httpsOnly,bindings:hostNameSslStates[].{name:name,state:sslState}}",
            "--output", "json",
        ])
        if app.get("httpsOnly") is not True or not any(
            binding.get("name") == hostname
            and binding.get("state") in {"SniEnabled", "IpBasedEnabled"}
            for binding in app.get("bindings") or []
        ):
            raise DeploymentError(f"{hostname} has no HTTPS binding on the deployed Web App")
        wait_for_health(public_url, timeout_seconds=30)

    def verify_settings() -> None:
        settings.update(current_directory_runtime_settings(runner, inputs, outputs))
        validate_directory_runtime_release(settings)
        if inputs.directory_empty_initialization_allowed and (
            settings["api"].get("DIRECTORY_SOURCE") != "database"
            or settings["api"].get("ORGANIZATION_MANAGEMENT_ENABLED", "").lower() != "true"
        ):
            raise DeploymentError(
                "The configured database directory or organization management is inactive"
            )

    def verify_access() -> None:
        verify_deployment_access(
            runner, inputs, outputs, settings, password,
            register_missing_apim=False, expected_deployments=expected_deployments,
        )

    check("Web App health", lambda: wait_for_health(api_url, timeout_seconds=30))
    if hostname:
        check("Custom domain HTTPS binding and health", verify_custom_domain)
    check("Frontend asset", lambda: verify_frontend_asset(public_url))
    check("Runtime settings", verify_settings)
    check("Function indexing", lambda: verify_function_indexing(runner, inputs, outputs))
    check(
        "Telemetry Function health",
        lambda: verify_telemetry_function_health(outputs, timeout_seconds=30),
    )
    check(
        "Observer health",
        lambda: wait_for_health(_output_string(outputs, "webAppUrl"), timeout_seconds=30),
    )
    if settings:
        label = "Owner, directory and APIM model publication readiness"
        if expected_deployments:
            label += " and expected deployments"
        check(label, verify_access)
    if failures:
        raise DeploymentError("Verification failed for: " + ", ".join(failures))
    print("Turnstile deployment verification passed.")


def execute(args: argparse.Namespace, runner: CommandRunner) -> None:
    if args.expect_model and args.action != "verify":
        raise DeploymentError("--expect-model is only supported by verify")
    if any(not name.strip() for name in args.expect_model):
        raise DeploymentError("--expect-model requires a nonblank deployment name")
    inputs = DeploymentInputs.load(
        args.subscription,
        args.parameters.resolve(),
        args.state.resolve() if args.state else None,
    )
    saved_outputs = load_saved_outputs(inputs)
    if args.action == "verify":
        if saved_outputs is None:
            raise DeploymentError("Verification requires the original deployment outputs")
        password = (
            owner_credentials_password(args.owner_credentials.resolve(), inputs.owner_email)
            if args.owner_credentials is not None
            else getpass.getpass("Current Owner password: ")
        )
        verify_existing_deployment(
            runner, inputs, saved_outputs, password, hostname=args.hostname,
            expected_deployments=args.expect_model,
        )
        return
    initialize_directory = inputs.directory_empty_initialization_allowed
    new_directory = saved_outputs is None and initialize_directory is True
    if saved_outputs is None and args.action in {"plan", "deploy"} and initialize_directory is None:
        raise DeploymentError(
            f"Set {DIRECTORY_INITIALIZATION_PARAMETER} to true for a fresh environment with an "
            "empty business database, or explicitly set false for legacy mode. "
            "For an existing environment, use its original deployment state and outputs."
        )
    require_prerequisites(runner, inputs.subscription)
    if not args.allow_dirty:
        validate_source_snapshot(REPOSITORY_ROOT)
    if args.action in {"plan-upgrade", "upgrade", "rollback-upgrade"}:
        if saved_outputs is None:
            raise DeploymentError("An incremental upgrade requires the original deployment outputs")
        gateway_upgrade(runner, inputs, saved_outputs, args.action, assume_yes=args.yes)
        return
    if saved_outputs is not None:
        gateway_upgrade(runner, inputs, saved_outputs, "check")
        settings = current_directory_runtime_settings(runner, inputs, saved_outputs)
        validate_directory_runtime_release(settings)
        if initialize_directory and (
            settings["api"].get("DIRECTORY_SOURCE") != "database"
            or settings["api"].get("ORGANIZATION_MANAGEMENT_ENABLED", "").lower() != "true"
        ):
            raise DeploymentError(
                "Existing installations require a reviewed directory upgrade or activation. "
                "Follow plan/organization-management/operations.md Existing Installation."
            )
    else:
        require_new_postgres_target(runner, inputs)
        validate_flex_consumption_capabilities(runner, inputs)
        validate_postgres_capabilities(runner, inputs)
    password_reader: PasswordReader = getpass.getpass
    if args.owner_credentials is not None:
        configured_password = owner_credentials_password(
            args.owner_credentials.resolve(), inputs.owner_email
        )

        def configured_password_reader(_: str) -> str:
            return configured_password

        password_reader = configured_password_reader
    secrets_ = load_or_create_secret_material(
        inputs,
        read_password=password_reader,
        require_owner_password=args.action == "deploy",
    )
    main_template = REPOSITORY_ROOT / "infra" / "main.bicep"
    release_template = REPOSITORY_ROOT / "infra" / "runtime-release.bicep"
    if saved_outputs is None:
        base_parameters = deployment_parameters(
            inputs, secrets_, existing_core=ExistingCore.from_parameters(inputs.parameters)
        )
        what_if(
            runner,
            inputs,
            main_template,
            base_parameters,
            f"{inputs.resource_prefix}-platform",
        )
        if args.action == "plan":
            return
        _confirm_deployment(args.yes)
        require_new_postgres_target(runner, inputs)
        base_result = deploy_template(
            runner,
            inputs,
            main_template,
            base_parameters,
            f"{inputs.resource_prefix}-platform",
        )
        platform_outputs = deployment_outputs(base_result)
        if new_directory:
            validate_directory_runtime_release(
                current_directory_runtime_settings(runner, inputs, platform_outputs),
                require_initialization=True,
            )
    else:
        platform_outputs = saved_outputs
        release_parameters = runtime_release_parameters(
            secrets_,
            platform_outputs,
            platform_outputs,
            settings["api"],
            settings["control-plane"],
        )
        what_if_resource_group(
            runner,
            inputs,
            release_template,
            release_parameters,
            f"{inputs.resource_prefix}-runtime-release",
        )
        if args.action == "plan":
            return
        _confirm_deployment(args.yes)
    version = source_version(runner)
    observer_version = observer_source_version(runner)
    packages = build_packages(runner, inputs, version)
    expected_asset = frontend_asset()
    deploy_packages(runner, inputs, platform_outputs, packages)

    observer_document = observer_parameters(
        inputs,
        platform_outputs,
        secrets_,
        observer_version,
        existing_observer=platform_outputs if saved_outputs is not None else None,
    )
    observer_template = REPOSITORY_ROOT / "infra" / "envoy-cache-adapter" / "main.bicep"
    what_if(
        runner,
        inputs,
        observer_template,
        observer_document,
        f"{inputs.resource_prefix}-observer",
    )
    observer_result = deploy_template(
        runner,
        inputs,
        observer_template,
        observer_document,
        f"{inputs.resource_prefix}-observer",
    )
    observer_outputs = deployment_outputs(observer_result)
    build_and_start_observer(runner, inputs, observer_outputs, observer_version)
    wait_for_observer_health(_output_string(observer_outputs, "webAppUrl"))

    api_settings = current_app_settings(runner, inputs, _output_string(platform_outputs, "apiName"))
    control_plane_settings = current_app_settings(
        runner,
        inputs,
        _output_string(platform_outputs, "controlPlaneFunctionName"),
    )
    release_parameters = runtime_release_parameters(
        secrets_,
        platform_outputs,
        observer_outputs,
        api_settings,
        control_plane_settings,
    )
    what_if_resource_group(
        runner,
        inputs,
        release_template,
        release_parameters,
        f"{inputs.resource_prefix}-runtime-release",
    )
    deploy_resource_group_template(
        runner,
        inputs,
        release_template,
        release_parameters,
        f"{inputs.resource_prefix}-runtime-release",
    )
    _write_outputs(inputs, {**platform_outputs, **observer_outputs})
    final_settings = current_directory_runtime_settings(runner, inputs, platform_outputs)
    validate_directory_runtime_release(final_settings, require_initialization=new_directory)
    if any(
        final_settings["api"].get(key) != api_settings.get(key)
        for key in ("DIRECTORY_SOURCE", "ORGANIZATION_MANAGEMENT_ENABLED")
    ):
        raise DeploymentError("Runtime release changed the API directory mode or management flag")
    restart_runtime_apps(runner, inputs, platform_outputs)
    api_url = _output_string(platform_outputs, "apiUrl")
    wait_for_health(api_url, timeout_seconds=1800)
    verify_frontend_asset(api_url, expected_asset)
    if secrets_.owner_password is None:
        raise DeploymentError("Initial Owner password is required for verification")
    verify_deployment_access(
        runner, inputs, platform_outputs, final_settings, secrets_.owner_password,
        register_missing_apim=True,
    )
    verify_function_indexing(runner, inputs, platform_outputs)
    verify_telemetry_function_health(platform_outputs)
    print("Turnstile deployment completed.")
    print(f"Open: {api_url}")
    print(
        "Foundry onboarding uses APIM principal "
        f"{_output_string(platform_outputs, 'apimPrincipalId')} with Cognitive Services User."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan, deploy or verify a self-hosted Turnstile environment."
    )
    parser.add_argument(
        "action",
        choices=("plan", "deploy", "verify", "plan-upgrade", "upgrade", "rollback-upgrade"),
    )
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--parameters", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument(
        "--owner-credentials",
        type=Path,
        help="Optional private 0600 JSON file containing the Owner email and current password.",
    )
    parser.add_argument("--hostname", help="Custom HTTPS hostname to check with verify.")
    parser.add_argument(
        "--expect-model", action="append", default=[], metavar="DEPLOYMENT",
        help="Require this enabled deployment in Turnstile and APIM. Repeat with verify.",
    )
    parser.add_argument("--yes", action="store_true")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Development only: package the current dirty worktree.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        execute(build_parser().parse_args(argv), CommandRunner())
    except (
        DeploymentError,
        ApimUpgradeError,
        httpx.HTTPError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
