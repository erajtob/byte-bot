from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from byte_bot.storage import (
    StateCorruptError,
    StateTooLargeError,
    UnsafePathError,
    load_json,
    read_private_token,
)

MAX_REGISTRATION_BYTES = 8 * 1024
MAX_SERVICE_PASSWORD_BYTES = 4 * 1024


class OpenCodeServiceDiscoveryError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ManagedOpenCodeEndpoint:
    url: str
    password: str = field(repr=False)
    pid: int
    version: str | None
    contract: str


def state_directory(
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    raw = env.get("XDG_STATE_HOME")
    if raw:
        root = Path(raw)
        if not root.is_absolute():
            raise OpenCodeServiceDiscoveryError(
                "managed_service_invalid",
                "OpenCode state directory is not absolute",
            )
    else:
        root = (Path.home() if home is None else Path(home)) / ".local" / "state"
    return root / "opencode"


def _password(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service credential is invalid",
        )
    if len(value.encode("utf-8")) > MAX_SERVICE_PASSWORD_BYTES:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service credential is invalid",
        )
    if value != value.strip() or any(mark in value for mark in ("\x00", "\r", "\n")):
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service credential is invalid",
        )
    return value


def _registration_fields(
    value: object,
    *,
    contract: str,
    password: str | None = None,
) -> ManagedOpenCodeEndpoint:
    if not isinstance(value, dict):
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service registration is invalid",
        )
    url = value.get("url")
    pid = value.get("pid")
    version = value.get("version")
    if not isinstance(url, str) or not url:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service registration is invalid",
        )
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service registration is invalid",
        )
    if version is not None and (not isinstance(version, str) or not version):
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service registration is invalid",
        )
    secret = _password(value.get("password") if password is None else password)
    return ManagedOpenCodeEndpoint(
        url=url,
        password=secret,
        pid=pid,
        version=version,
        contract=contract,
    )


def _read_json(path: Path) -> dict[str, object]:
    try:
        return load_json(path, max_bytes=MAX_REGISTRATION_BYTES)
    except FileNotFoundError:
        raise
    except (
        PermissionError,
        UnsafePathError,
        StateTooLargeError,
        StateCorruptError,
        ValueError,
    ) as exc:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_unsafe",
            "OpenCode managed-service registration is unavailable or unsafe",
        ) from exc


def _released_contract(directory: Path) -> ManagedOpenCodeEndpoint | None:
    path = directory / "service.json"
    if not os.path.lexists(path):
        return None
    value = _read_json(path)
    return _registration_fields(value, contract="service-json-v1")


def _split_contract(directory: Path) -> ManagedOpenCodeEndpoint | None:
    path = directory / "server.json"
    if not os.path.lexists(path):
        return None
    value = _read_json(path)
    try:
        secret = read_private_token(
            directory / "password",
            max_bytes=MAX_SERVICE_PASSWORD_BYTES,
        )
    except FileNotFoundError:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_invalid",
            "OpenCode managed-service credential is missing",
        ) from None
    except (
        PermissionError,
        UnsafePathError,
        StateTooLargeError,
        StateCorruptError,
        ValueError,
    ) as exc:
        raise OpenCodeServiceDiscoveryError(
            "managed_service_unsafe",
            "OpenCode managed-service credential is unavailable or unsafe",
        ) from exc
    return _registration_fields(
        value,
        contract="server-json-password-v1",
        password=secret,
    )


def discover_managed_services(
    *,
    directory: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[ManagedOpenCodeEndpoint, ...]:
    root = directory if directory is not None else state_directory(environ=environ, home=home)
    candidates: list[ManagedOpenCodeEndpoint] = []
    errors: list[OpenCodeServiceDiscoveryError] = []

    for reader in (_split_contract, _released_contract):
        try:
            candidate = reader(root)
        except OpenCodeServiceDiscoveryError as exc:
            errors.append(exc)
            continue
        if candidate is not None:
            candidates.append(candidate)

    if candidates:
        return tuple(candidates)
    if errors:
        raise errors[0]
    return ()
