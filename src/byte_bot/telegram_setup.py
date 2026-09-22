"""Pure helpers for guided Telegram pairing.

These helpers inspect already-fetched Telegram updates and render disclosure
previews. They perform no network calls, filesystem writes, or activation.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from byte_bot.config import Config, telegram_transport

PAIR_COMMAND = "/pair"
PAIR_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
PAIR_CODE_SYMBOLS = 8
PAIR_CODE_GROUP = 4


def normalize_pair_code(value: str) -> str:
    """Canonicalize a human-entered pairing code without relaxing its secret."""

    return "".join(char for char in value.strip().upper() if char not in {"-", " "})


def generate_pair_code() -> str:
    """Return a copy-friendly 40-bit code using an unambiguous 32-symbol alphabet."""

    raw = "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_SYMBOLS))
    return "-".join(
        raw[index : index + PAIR_CODE_GROUP]
        for index in range(0, len(raw), PAIR_CODE_GROUP)
    )


class PairingUpdateKind(StrEnum):
    IGNORE = "ignore"
    REJECT = "reject"
    MATCH = "match"


@dataclass(frozen=True)
class PairingCandidate:
    chat_id: int
    user_id: int
    username: str | None
    update_id: int


@dataclass(frozen=True)
class PairingUpdateResult:
    kind: PairingUpdateKind
    update_id: int | None = None
    candidate: PairingCandidate | None = None


@dataclass(frozen=True)
class TelegramDisclosurePreview:
    project_ids: tuple[str, ...]
    project_labels: tuple[str, ...]
    fields: tuple[str, ...]
    opaque_projects: tuple[str, ...]
    raw_log_projects: tuple[str, ...]


def _strict_id(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def inspect_pairing_update(
    update: Any,
    *,
    code_sha256: str,
) -> PairingUpdateResult:
    """Classify one Telegram update without mutating pairing state."""

    if not isinstance(update, dict):
        return PairingUpdateResult(PairingUpdateKind.IGNORE)
    update_id = _strict_id(update.get("update_id"))
    if update_id is None:
        return PairingUpdateResult(PairingUpdateKind.IGNORE)
    message = update.get("message")
    if not isinstance(message, dict):
        return PairingUpdateResult(PairingUpdateKind.IGNORE, update_id=update_id)
    chat = message.get("chat")
    sender = message.get("from")
    text = message.get("text")
    if (
        not isinstance(chat, dict)
        or not isinstance(sender, dict)
        or not isinstance(text, str)
        or chat.get("type") != "private"
    ):
        return PairingUpdateResult(PairingUpdateKind.IGNORE, update_id=update_id)
    chat_id = _strict_id(chat.get("id"))
    user_id = _strict_id(sender.get("id"))
    if chat_id is None or user_id is None:
        return PairingUpdateResult(PairingUpdateKind.IGNORE, update_id=update_id)

    parts = text.strip().split(maxsplit=1)
    if not parts or parts[0].casefold() != PAIR_COMMAND:
        return PairingUpdateResult(PairingUpdateKind.IGNORE, update_id=update_id)
    if len(parts) != 2 or not parts[1].strip():
        return PairingUpdateResult(PairingUpdateKind.REJECT, update_id=update_id)
    supplied = hashlib.sha256(
        normalize_pair_code(parts[1]).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(code_sha256, supplied):
        return PairingUpdateResult(PairingUpdateKind.REJECT, update_id=update_id)

    username = sender.get("username")
    username = (
        None
        if not isinstance(username, str) or not username.strip()
        else username.strip()
    )
    return PairingUpdateResult(
        PairingUpdateKind.MATCH,
        update_id=update_id,
        candidate=PairingCandidate(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            update_id=update_id,
        ),
    )


def next_update_offset(current: int, updates: list[dict[str, Any]]) -> int:
    """Advance monotonically past all structurally valid update IDs."""

    highest = current - 1
    for update in updates:
        if not isinstance(update, dict):
            continue
        update_id = _strict_id(update.get("update_id"))
        if update_id is not None and update_id > highest:
            highest = update_id
    return highest + 1 if highest >= current else current


def disclosure_preview(config: Config) -> TelegramDisclosurePreview:
    """Describe exactly what an enabled Telegram transport may expose."""

    project_by_id = {
        project.project_id: project.name for project in config.projects
    }
    if config.schema == 1:
        project_ids = tuple(project.project_id for project in config.projects)
        fields = ("project_label", "worker_label", "state", "checks")
        return TelegramDisclosurePreview(
            project_ids=project_ids,
            project_labels=tuple(project_by_id[item] for item in project_ids),
            fields=fields,
            opaque_projects=(),
            raw_log_projects=(),
        )

    transport = telegram_transport(config)
    if transport is None:
        project_ids = tuple(project.project_id for project in config.projects)
        fields = ("project_label", "worker_label", "state", "checks")
        return TelegramDisclosurePreview(
            project_ids=project_ids,
            project_labels=tuple(project_by_id[item] for item in project_ids),
            fields=fields,
            opaque_projects=(),
            raw_log_projects=(),
        )

    project_ids = tuple(transport.projects)
    opaque_projects: list[str] = []
    raw_projects: list[str] = []
    source_projects = {
        source.source_id: source.project_id
        for source in config.sources
        if source.project_id is not None
    }
    for source_id, policy in transport.legacy_disclosure:
        project_id = source_projects.get(source_id)
        if project_id is None:
            continue
        if policy.opaque_views:
            opaque_projects.append(project_id)
        if policy.raw_log:
            raw_projects.append(project_id)

    return TelegramDisclosurePreview(
        project_ids=project_ids,
        project_labels=tuple(project_by_id[item] for item in project_ids),
        fields=tuple(transport.include),
        opaque_projects=tuple(sorted(set(opaque_projects))),
        raw_log_projects=tuple(sorted(set(raw_projects))),
    )


def preview_lines(preview: TelegramDisclosurePreview) -> tuple[str, ...]:
    lines = ["Telegram visibility preview:"]
    if preview.project_ids:
        for project_id, label in zip(
            preview.project_ids,
            preview.project_labels,
            strict=True,
        ):
            lines.append(f"  project: {label} [{project_id}]")
    else:
        lines.append("  projects: none")
    if preview.fields:
        lines.append("  typed information: " + ", ".join(preview.fields))
    else:
        lines.append("  typed information: none")
    if preview.opaque_projects:
        lines.append(
            "  legacy opaque views: " + ", ".join(preview.opaque_projects)
        )
    if preview.raw_log_projects:
        lines.append(
            "  raw journal cache: " + ", ".join(preview.raw_log_projects)
        )
    if not preview.opaque_projects and not preview.raw_log_projects:
        lines.append("  raw/opaque legacy disclosure: none")
    return tuple(lines)
