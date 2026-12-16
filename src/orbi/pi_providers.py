"""Pi provider-file loading and selected-key findings (Issues #157, #1852, #2687).

Owns the single read/validation path for the configured `pi_providers`
file and the value-free key finding for each selected provider, so the
implementation selection and a distinct review selection are resolved
from one parse and both unresolved keys are reported.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orbi.config import RunnerConfig


def load_provider_selections(path: Path, pi_provider: str | None,
                             pi_model: str | None,
                             review_pi_provider: str | None,
                             review_pi_model: str | None, env_file: Path, *,
                             check_api_key: bool = True,
                             ) -> tuple[dict, dict | None, dict | None]:
    """Read the provider file once and validate both selections.

    Returns `(data, implementation_finding, review_finding)` where the
    implementation field holds the implementation selection's finding, or
    the review selection's finding when only the review key fails (Issue
    #1893), and the review field always holds the review finding so both
    are named when both keys are unresolved (Issue #2687).
    """
    data, implementation_finding = _load_pi_providers(
        path, pi_provider, pi_model, env_file,
        check_api_key=check_api_key,
    )
    review_finding = None
    # The provider file is parsed once; a distinct review selection is
    # validated against that same parsed data.
    review_provider = review_pi_provider or pi_provider
    review_model = review_pi_model or pi_model
    if (review_provider, review_model) != (pi_provider, pi_model):
        try:
            # With the API-key gate disabled (the doctor diagnostic load)
            # this returns the review selection's finding instead of
            # raising.
            review_finding = _select_pi_provider(
                data, path, review_provider, review_model, env_file,
                check_api_key=check_api_key,
            )
            if implementation_finding is None:
                implementation_finding = review_finding
        except ValueError as exc:
            raise ValueError(
                f"review provider selection invalid: {exc}"
            ) from exc
    return data, implementation_finding, review_finding


def pi_provider_key_findings(config: RunnerConfig) -> tuple[dict, ...]:
    """Return every distinct unresolved provider-selection key finding.

    Implementation first, then a distinct review finding. The single
    `pi_provider_key_finding` remains compatible with callers that only
    read one finding; both selections are named when both keys fail.
    """
    findings = []
    if config.pi_provider_key_finding is not None:
        findings.append(config.pi_provider_key_finding)
    review = config.review_pi_provider_key_finding
    if review is not None and review != config.pi_provider_key_finding:
        findings.append(review)
    return tuple(
        finding for finding in findings
        if finding.get("variable") != "-"
    )


def _load_pi_providers(path: Path, pi_provider: str | None,
                       pi_model: str | None, env_file: Path, *,
                       check_api_key: bool = True) -> tuple[dict, dict | None]:
    """Read the Pi provider file once, validate one selection.

    Returns `(data, finding)`: the parsed provider file and the
    value-free selected-provider key finding (None when the key
    resolves or the selection does not reference one). The finding is
    returned instead of stashed on the function so one call cannot
    leak its result into another (Issue #1852).
    """
    data = _read_pi_providers(path)
    finding = _select_pi_provider(
        data, path, pi_provider, pi_model, env_file,
        check_api_key=check_api_key,
    )
    return data, finding


def _read_pi_providers(path: Path) -> dict:
    """Read and structurally validate the Pi provider file.

    The file uses Pi's own `models.json` shape (`{"providers": {id:
    {baseUrl, api, apiKey, models: [...]}}}`) — verified against the
    installed Pi 0.84.3 docs (`docs/models.md`). Fail fast with a
    specific message: file missing, invalid JSON, missing `providers`
    object, or a provider entry with `models` but no `baseUrl` or no
    `api` (provider- or model-level — Pi's own schema requirement).
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"pi_providers file {path} is not valid JSON: {exc}"
        ) from None
    if not isinstance(data, dict):
        raise ValueError(
            f"pi_providers file {path} must have a 'providers' object"
        )
    providers = data.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise ValueError(
            f"pi_providers file {path} must have a 'providers' object"
        )
    for provider_id, entry in providers.items():
        if not isinstance(entry, dict):
            raise ValueError(
                f"pi_providers file {path}: provider {provider_id!r} "
                "must be an object"
            )
        models = entry.get("models")
        if models is not None:
            if not isinstance(models, list) or not models:
                raise ValueError(
                    f"pi_providers file {path}: provider {provider_id!r} "
                    "models must be a non-empty list"
                )
            if not isinstance(entry.get("baseUrl"), str) or not entry["baseUrl"]:
                raise ValueError(
                    f"pi_providers file {path}: provider {provider_id!r} "
                    "is missing baseUrl"
                )
            if not isinstance(entry.get("api"), str) or not entry["api"]:
                if not all(
                    isinstance(model, dict)
                    and isinstance(model.get("api"), str)
                    and model["api"]
                    for model in models
                ):
                    raise ValueError(
                        f"pi_providers file {path}: provider "
                        f"{provider_id!r} is missing api"
                    )
            for model in models:
                if not isinstance(model, dict) or not model.get("id"):
                    raise ValueError(
                        f"pi_providers file {path}: provider "
                        f"{provider_id!r} has a model without an id"
                    )
    return data


def _select_pi_provider(data: dict, path: Path, pi_provider: str | None,
                        pi_model: str | None, env_file: Path, *,
                        check_api_key: bool = True) -> dict | None:
    """Validate one provider/model selection against parsed provider data.

    Returns the value-free key finding for the selected provider (None when
    the key resolves), raising the same errors as before. The finding is a
    return value, never a function attribute (Issue #1852).
    """
    if pi_provider is None:
        return None
    providers = data["providers"]
    if pi_provider not in providers:
        raise ValueError(
            f"pi_provider {pi_provider!r} is not defined in "
            f"pi_providers file {path}"
        )
    entry = providers[pi_provider]
    # Only the SELECTED provider's key must resolve: an unselected
    # provider with a missing key just stays unavailable in Pi
    # (verified against real Pi 0.84.3), it never breaks the run.
    finding = _pi_provider_api_key_finding(
        path, pi_provider, entry, env_file,
    )
    if finding and check_api_key:
        raise ValueError(finding["error"])
    if pi_model is not None:
        model_ids = [
            model["id"] for model in entry.get("models", [])
        ] if isinstance(entry.get("models"), list) else []
        if pi_model not in model_ids:
            raise ValueError(
                f"pi_model {pi_model!r} is not defined for provider "
                f"{pi_provider!r} in pi_providers file {path}"
            )
    return finding


def _pi_provider_api_key_finding(path: Path, provider_id: str,
                                  entry: dict, env_file: Path) -> dict | None:
    """Return an unresolved selected-provider key finding, without key data."""
    api_key = entry.get("apiKey")
    if not isinstance(api_key, str) or not api_key:
        return None
    for match in re.finditer(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        api_key,
    ):
        name = match.group(1) or match.group(2)
        if name not in os.environ:
            state = "is not set"
        elif os.environ[name] == "":
            state = "is set but empty"
        else:
            continue
        return {
            "provider": provider_id, "variable": name, "path": path,
            "env_file": env_file,
            "state": state,
            "error": (
                f"API key for provider {provider_id!r} references "
                f"environment variable {name} {state} "
                f"(pi_providers file {path}). Export {name} in your "
                f"shell or add it to {env_file} (the unit's EnvironmentFile)."
            ),
        }
    return None
