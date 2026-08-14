"""Shared contracts for selecting and producing a single video form."""

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, TypedDict


FormType = Literal[
    "solo_talk",
    "ip_qa",
    "vlog_process",
    "onsite_case_comparison",
]
PresentationMode = Literal["human", "digital_human", "hybrid"]
AuthorizationRisk = Literal["low", "medium", "high", "blocked"]


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    job_id: str
    input_fingerprint: str
    status: str
    status_revision: int
    publish_allowed: bool
    payload: Mapping[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class AuthorityManifest:
    ip_profile_version: str
    fact_asset_ids: tuple[str, ...]
    authorization_refs: tuple[str, ...]
    upstream_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AuthorityGeneration:
    generation_id: str
    job_id: str
    sequence: int
    manifest: AuthorityManifest
    manifest_hash: str
    created_at: str


@dataclass(frozen=True, slots=True)
class RotationResult:
    rotation_id: str
    job_id: str
    old_generation_id: str
    new_generation_id: str
    change_kind: Literal["content", "fact_asset", "authorization"]
    status: str
    status_revision: int
    reason: str
    manifest_hash: str
    invalidated_artifact_ids: tuple[str, ...]
    quarantined_intent_ids: tuple[str, ...]
    reconciliation_intent_ids: tuple[str, ...]
    created_at: str


@dataclass(frozen=True, slots=True)
class ArtifactBinding:
    artifact_id: str
    job_id: str
    generation_id: str
    artifact_type: str
    artifact_hash: str
    created_at: str
    metadata: Mapping[str, Any] = field(default_factory=dict)
    source_segment_ids: tuple[str, ...] = ()
    usable: bool = True
    tombstoned: bool = False
    integrity_hash: str = ""

    @property
    def content_hash(self) -> str:
        return self.artifact_hash


@dataclass(frozen=True, slots=True)
class PaidCallIntent:
    intent_id: str
    job_id: str
    generation_id: str
    idempotency_key: str
    request_hash: str
    status: str
    payload: Mapping[str, Any]
    created_at: str
    updated_at: str
    operation: str = ""
    provider: str = ""
    payload_hash: str = ""
    artifact_id: str = ""
    artifact_hash: str = ""
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    provider_receipt_ref: str | None = None
    claimed_at: str | None = None
    receipt_recorded_at: str | None = None
    quarantined_at: str | None = None
    quarantine_reason: str | None = None

    def __post_init__(self) -> None:
        if not self.payload_hash and self.request_hash:
            object.__setattr__(self, "payload_hash", self.request_hash)
        elif not self.request_hash and self.payload_hash:
            object.__setattr__(self, "request_hash", self.payload_hash)


class PresentationModeOption(TypedDict):
    mode: PresentationMode
    label: str
    advantages: list[str]
    limitations: list[str]
    required_assets: list[str]
    available: bool


class EstimatedCost(TypedDict):
    currency: str
    amount: float
    breakdown: dict[str, float]
    assumptions: list[str]


class FormCandidate(TypedDict):
    form_id: str
    form_type: FormType
    form_version: str
    display_name: str
    summary: str
    recommended: bool
    score: float
    recommendation_reasons: list[str]
    applicable_when: list[str]
    not_applicable_when: list[str]
    presentation_modes: list[PresentationModeOption]
    required_assets: list[str]
    missing_assets: list[str]
    truth_requirements: list[str]
    authorization_requirements: list[str]
    authorization_risk: AuthorizationRisk
    estimated_cost: EstimatedCost
    estimated_duration_minutes: int
    preview_plan: str
    fallback_plan: str
    qa_standard: list[str]
    risk_flags: list[str]
    blocked: bool
    block_reasons: list[str]


class FormSelection(TypedDict):
    form_id: str
    form_version: str
    selected_at: str
    selected_by: str
    rationale: str


class DirectorPlanShot(TypedDict):
    shot_id: str
    sequence: int
    description: str
    source_segment_ids: list[str]
    presentation_mode: PresentationMode
    required_assets: list[str]
    fallback: str


class DirectorPlan(TypedDict):
    form_id: str
    form_version: str
    shots: list[DirectorPlanShot]
    voiceover: list[str]
    on_screen_text: list[str]
    fallback_events: list[str]


class FallbackEvent(TypedDict):
    event_id: str
    trigger: str
    original_plan: str
    fallback_plan: str
    source_segment_ids: list[str]
    status: str


class AssetCompatibility(TypedDict):
    asset_id: str
    asset_type: str
    compatible: bool
    supported_form_ids: list[str]
    incompatibility_reasons: list[str]
    authorization_status: str


class FormQAReport(TypedDict):
    form_id: str
    form_version: str
    passed: bool
    checks: list[dict[str, object]]
    blocking_issues: list[str]
    warnings: list[str]


class FormContractError(Exception):
    """Base exception for invalid or unusable form contracts."""


class StaleFormSelectionError(FormContractError):
    """Raised when a selection no longer matches the available form version."""


class BlockedFormSelectionError(FormContractError):
    """Raised when a selected form is blocked by contract constraints."""


class MissingFallbackRecordError(FormContractError):
    """Raised when a required fallback event has not been recorded."""
