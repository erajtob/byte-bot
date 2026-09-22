"""Private legacy external-disclosure consent model.

Consent is local configuration authority, never source evidence. Missing, invalid,
wrong-destination, or wrong-generation consent denies opaque external disclosure.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from byte_bot.adapters.legacy import DESTINATION_ID

CONSENT_SCHEMA = 1
MAX_CONSENT_SOURCES = 100


@dataclass(frozen=True)
class LegacySourceConsent:
    opaque_views: bool = False
    raw_log: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.opaque_views, bool):
            raise ValueError("consent opaque_views must be boolean")
        if not isinstance(self.raw_log, bool):
            raise ValueError("consent raw_log must be boolean")

    def to_dict(self) -> dict[str, bool]:
        return {
            "opaque_views": self.opaque_views,
            "raw_log": self.raw_log,
        }

    @classmethod
    def from_dict(cls, raw: object) -> LegacySourceConsent:
        if not isinstance(raw, dict):
            raise ValueError("consent source entry must be an object")
        allowed = {"opaque_views", "raw_log"}
        if set(raw) - allowed:
            raise ValueError("consent source entry contains unknown field")
        opaque_views = raw.get("opaque_views", False)
        raw_log = raw.get("raw_log", False)
        if not isinstance(opaque_views, bool) or not isinstance(raw_log, bool):
            raise ValueError("consent source flags must be boolean")
        return cls(opaque_views=opaque_views, raw_log=raw_log)


@dataclass(frozen=True)
class LegacyConsent:
    destination_id: str
    pairing_generation: int
    revision: int
    sources: tuple[tuple[str, LegacySourceConsent], ...] = ()

    def __post_init__(self) -> None:
        _check_id(self.destination_id, "consent.destination_id")
        _check_nonnegative_int(
            self.pairing_generation, "consent.pairing_generation"
        )
        _check_nonnegative_int(self.revision, "consent.revision")
        if len(self.sources) > MAX_CONSENT_SOURCES:
            raise ValueError("consent source count exceeds bound")
        seen: set[str] = set()
        for source_id, policy in self.sources:
            _check_id(source_id, "consent.source_id")
            if source_id in seen:
                raise ValueError("consent contains duplicate source id")
            seen.add(source_id)
            if not isinstance(policy, LegacySourceConsent):
                raise ValueError("consent source policy invalid")

    @property
    def source_map(self) -> dict[str, LegacySourceConsent]:
        return dict(self.sources)

    def allows(self, source_id: str, view: str) -> bool:
        policy = self.source_map.get(source_id)
        if policy is None:
            return False
        if view in {"status", "agents", "legacy-mobile-status", "legacy-mobile-agents"}:
            return policy.opaque_views
        if view == "journal":
            return policy.raw_log
        return False

    def authorized_for(
        self,
        *,
        destination_id: str,
        pairing_generation: int,
    ) -> bool:
        return (
            self.destination_id == destination_id
            and self.pairing_generation == pairing_generation
        )

    def with_source(
        self,
        source_id: str,
        *,
        opaque_views: bool | None = None,
        raw_log: bool | None = None,
        revision: int | None = None,
    ) -> LegacyConsent:
        mapping = self.source_map
        current = mapping.get(source_id, LegacySourceConsent())
        mapping[source_id] = LegacySourceConsent(
            opaque_views=(
                current.opaque_views if opaque_views is None else opaque_views
            ),
            raw_log=current.raw_log if raw_log is None else raw_log,
        )
        return LegacyConsent(
            destination_id=self.destination_id,
            pairing_generation=self.pairing_generation,
            revision=self.revision + 1 if revision is None else revision,
            sources=tuple(sorted(mapping.items())),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": CONSENT_SCHEMA,
            "destination_id": self.destination_id,
            "pairing_generation": self.pairing_generation,
            "revision": self.revision,
            "sources": {
                source_id: policy.to_dict()
                for source_id, policy in sorted(self.sources)
            },
        }

    @classmethod
    def from_dict(cls, raw: object) -> LegacyConsent:
        if not isinstance(raw, dict) or raw.get("schema") != CONSENT_SCHEMA:
            raise ValueError("invalid legacy consent schema")
        allowed = {
            "schema",
            "destination_id",
            "pairing_generation",
            "revision",
            "sources",
        }
        if set(raw) - allowed:
            raise ValueError("legacy consent contains unknown field")
        destination_id = raw.get("destination_id")
        pairing_generation = raw.get("pairing_generation")
        revision = raw.get("revision")
        sources_raw = raw.get("sources", {})
        _check_id(destination_id, "consent.destination_id")
        _check_nonnegative_int(
            pairing_generation, "consent.pairing_generation"
        )
        _check_nonnegative_int(revision, "consent.revision")
        if not isinstance(sources_raw, dict):
            raise ValueError("consent sources must be an object")
        if len(sources_raw) > MAX_CONSENT_SOURCES:
            raise ValueError("consent source count exceeds bound")
        sources: list[tuple[str, LegacySourceConsent]] = []
        for source_id, policy_raw in sources_raw.items():
            _check_id(source_id, "consent.source_id")
            sources.append(
                (source_id, LegacySourceConsent.from_dict(policy_raw))
            )
        assert isinstance(destination_id, str)
        assert isinstance(pairing_generation, int)
        assert isinstance(revision, int)
        return cls(
            destination_id=destination_id,
            pairing_generation=pairing_generation,
            revision=revision,
            sources=tuple(sorted(sources)),
        )


def consent_path_for_state(state_file: Path) -> Path:
    return Path(state_file).with_name("consent.json")


def empty_legacy_consent(
    pairing_generation: int,
    *,
    revision: int = 0,
) -> LegacyConsent:
    return LegacyConsent(
        destination_id=DESTINATION_ID,
        pairing_generation=pairing_generation,
        revision=revision,
    )


def parse_legacy_consent(raw: object) -> LegacyConsent | None:
    """Fail closed for absent/invalid sidecar content."""

    if raw is None:
        return None
    try:
        return LegacyConsent.from_dict(raw)
    except (TypeError, ValueError):
        return None


def _check_id(value: object, path: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError(f"{path} must be a bounded non-empty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{path} contains control characters")


def _check_nonnegative_int(value: object, path: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{path} must be a non-negative integer")
