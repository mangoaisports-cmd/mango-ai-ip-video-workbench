from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union
from urllib.parse import urlparse

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.background import BackgroundTask

from .content_foundation import (
    ASSETS_DIR,
    get_asset,
    kind_from_suffix,
    load_state,
    persist_stream,
    analyze_account,
    generate_scripts,
    register_asset,
)
from .data_driven_next_video import prepare_data_driven_next_job
from .form_contracts import AuthorityManifest
from .form_state_store import StateConflictError
from .link_import_jobs import (
    list_import_jobs,
    load_import_job,
    prepare_import_job,
    prepare_retry,
    run_import_job,
)
from .ip_video_agent import (
    approve_ip_video_plan,
    load_ip_video_plan,
    prepare_ip_video_plan,
    public_capabilities as ip_video_capabilities,
    run_ip_video_job,
)
from .ip_autofill import (
    build_ip_autofill,
    load_ip_autofill,
    save_ip_autofill,
)
from .ip_memory_db import IPMemoryDatabase
from .ip_memory_learning import IPMemoryLearning
from .ip_memory_service import IPMemoryService, IPMemoryValidationError
from .ip_memory_store import IPMemoryStore
from .ip_memory_transfer import IPMemoryTransfer, TransferValidationError
from .media_engines import (
    EngineRenderError,
    EngineSetupRequired,
    complete_dreamina_login,
    connect_grok,
    connect_heygen,
    connect_openai,
    public_engine_state,
    start_dreamina_login,
    update_engine_settings,
)
from .one_click_jobs import (
    ONE_CLICK_DIR,
    confirm_ip_snapshot,
    drain_ip_memory_learning_outbox,
    list_one_click_jobs,
    load_one_click_job,
    prepare_heygen_web_import,
    prepare_ip_context,
    prepare_one_click_job,
    prepare_one_click_retry,
    prepare_speech_review_decision,
    prepare_style_rerender,
    retranscribe_benchmark_content,
    reconcile_interrupted_one_click_jobs,
    refresh_style_candidates,
    record_content_edit_pattern,
    run_one_click_job,
    confirm_frozen_content,
    read_authoritative_one_click_job,
    rotate_one_click_authority,
    save_frozen_content,
    select_form,
    select_one_click_style,
    start_reconciled_one_click_jobs,
)
from .pipeline import JOBS_DIR, JobSpec, create_job_dir, load_brand_profile, process_video
from .performance_analysis import analyze_video_metrics
from .platform_metrics_collection import (
    collect_sau_job_metrics,
    initialize_tracking_platforms,
    record_collection_error,
)
from .platform_accounts import (
    PLATFORMS,
    account_cookie_path,
    apply_check_result,
    build_upload_command,
    check_enabled_accounts,
    check_platform_account,
    load_account_state,
    preserve_succeeded_publish_states,
    public_account_state,
    run_session_maintenance_cycle,
    save_account_state,
    succeeded_publish_platforms,
    terminal_login_command,
    validate_account_alias,
    validate_platform,
)
from .production_rules import add_production_rule, load_production_rules
from .runtime_paths import resolve_runtime_paths
from .runtime_doctor import collect_runtime_doctor
from .runtime_settings import RuntimeSettings, resolve_runtime_settings
from .viral_avatar import choose_benchmark_text, viral_avatar_profile
from .viral_cover import select_viral_cover


RUNTIME_PATHS = resolve_runtime_paths()
RUNTIME_SETTINGS = resolve_runtime_settings(paths=RUNTIME_PATHS)
ROOT = RUNTIME_PATHS.source_root
STATIC = ROOT / "app" / "static"
INDEX = STATIC / "index.html"
SAU_ROOT = RUNTIME_SETTINGS.sau_root or (RUNTIME_PATHS.data_root / "publisher-sidecar")
SAU_BIN = RUNTIME_SETTINGS.sau_bin
APPROVAL_LOCK = threading.Lock()
ACCOUNT_STATE_LOCK = threading.Lock()
ACCOUNT_MONITOR_STOP = threading.Event()
ACCOUNT_MONITOR_THREAD: threading.Thread | None = None
ACCOUNT_MONITOR_POLL_SECONDS = max(
    30, int(os.getenv("MANGO_ACCOUNT_MONITOR_POLL_SECONDS", "60"))
)
ACCOUNT_MONITOR_INITIAL_DELAY_SECONDS = max(
    5, int(os.getenv("MANGO_ACCOUNT_MONITOR_INITIAL_DELAY_SECONDS", "30"))
)
IP_MEMORY_SERVICE_LOCK = threading.Lock()
_IP_MEMORY_SERVICE: Optional[IPMemoryService] = None
_IP_MEMORY_LEARNING: Optional[IPMemoryLearning] = None
_IP_MEMORY_TRANSFER: Optional[IPMemoryTransfer] = None


def get_ip_memory_service() -> IPMemoryService:
    global _IP_MEMORY_SERVICE
    with IP_MEMORY_SERVICE_LOCK:
        if _IP_MEMORY_SERVICE is None:
            database = IPMemoryDatabase(RUNTIME_PATHS.ip_memory_database)
            database.migrate()
            database.backup_if_due(datetime.now())
            _IP_MEMORY_SERVICE = IPMemoryService(IPMemoryStore(database))
        return _IP_MEMORY_SERVICE


def get_ip_memory_learning() -> IPMemoryLearning:
    global _IP_MEMORY_LEARNING
    service = get_ip_memory_service()
    with IP_MEMORY_SERVICE_LOCK:
        if _IP_MEMORY_LEARNING is None:
            _IP_MEMORY_LEARNING = IPMemoryLearning(service.store, one_click_root=ONE_CLICK_DIR)
        return _IP_MEMORY_LEARNING


def get_ip_memory_transfer() -> IPMemoryTransfer:
    global _IP_MEMORY_TRANSFER
    service = get_ip_memory_service()
    with IP_MEMORY_SERVICE_LOCK:
        if _IP_MEMORY_TRANSFER is None:
            _IP_MEMORY_TRANSFER = IPMemoryTransfer(
                service.store._database,
                snapshot_dir=service.snapshot_dir,
            )
        return _IP_MEMORY_TRANSFER


def _raise_ip_memory_http_error(error: Exception) -> None:
    if isinstance(error, TransferValidationError):
        raise HTTPException(
            status_code=422,
            detail={"code": error.code, "message": str(error)},
        ) from error
    if isinstance(error, IPMemoryValidationError):
        raise HTTPException(
            status_code=422,
            detail={"code": error.code, "message": str(error)},
        ) from error
    if isinstance(error, LookupError):
        raise HTTPException(
            status_code=404,
            detail={"code": "ip_memory_not_found", "message": str(error)},
        ) from error
    if isinstance(error, FileNotFoundError):
        raise HTTPException(
            status_code=409,
            detail={"code": "profile_snapshot_stale", "message": str(error)},
        ) from error
    if isinstance(error, (OSError, sqlite3.Error)):
        raise HTTPException(
            status_code=503,
            detail={"code": "backup_unavailable", "message": str(error)},
        ) from error
    if isinstance(error, ValueError):
        raise HTTPException(
            status_code=422,
            detail={"code": "ip_memory_validation_error", "message": str(error)},
        ) from error
    raise error


IP_MEMORY_IMPORT_MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
IP_MEMORY_IMPORT_MAX_MEMBERS = 32
IP_MEMORY_IMPORT_MAX_MEMBER_BYTES = 20 * 1024 * 1024
IP_MEMORY_IMPORT_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def _extract_ip_memory_zip(archive: Path, destination: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = [member for member in bundle.infolist() if not member.is_dir()]
            if len(members) > IP_MEMORY_IMPORT_MAX_MEMBERS:
                raise TransferValidationError("import archive contains too many files")
            if sum(member.file_size for member in members) > IP_MEMORY_IMPORT_MAX_UNCOMPRESSED_BYTES:
                raise TransferValidationError("import archive expands beyond the allowed size")
            names: set[str] = set()
            for member in members:
                member_path = Path(member.filename)
                if (
                    member_path.is_absolute()
                    or len(member_path.parts) != 1
                    or ".." in member_path.parts
                    or "/" in member.filename
                    or "\\" in member.filename
                    or "\x00" in member.filename
                ):
                    raise TransferValidationError("import archive contains an unsafe path")
                if member.filename in names:
                    raise TransferValidationError("import archive contains duplicate files")
                names.add(member.filename)
                if member.file_size > IP_MEMORY_IMPORT_MAX_MEMBER_BYTES:
                    raise TransferValidationError("import archive member exceeds the allowed size")
                target = destination / member_path.name
                with bundle.open(member) as source, target.open("xb") as output:
                    written = 0
                    while chunk := source.read(1024 * 1024):
                        written += len(chunk)
                        if written > IP_MEMORY_IMPORT_MAX_MEMBER_BYTES:
                            raise TransferValidationError(
                                "import archive member exceeds the allowed size"
                            )
                        output.write(chunk)
    except zipfile.BadZipFile as error:
        raise TransferValidationError("import package is not a valid ZIP archive") from error


LOGGER = logging.getLogger(__name__)
_JOB_DIR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UNSAFE_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_LOOPBACK_ORIGINS = {"127.0.0.1", "localhost", "::1", "testserver"}


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    LOGGER.info(
        "This workbench has no authentication. Bind the host port to 127.0.0.1 only; "
        "do not publish the container to 0.0.0.0 on the host."
    )
    try:
        start_account_monitor()
        try:
            reconciled_job_ids = reconcile_interrupted_one_click_jobs()
            start_reconciled_one_click_jobs(reconciled_job_ids)
        except Exception as error:
            LOGGER.warning("One-click startup reconciliation skipped (%s)", error)
        yield
    finally:
        stop_account_monitor()


app = FastAPI(
    title="Mango AI IP Video Workbench", version="1.6.1", lifespan=app_lifespan
)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _is_loopback_origin(origin: str) -> bool:
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_ORIGINS


@app.middleware("http")
async def reject_cross_origin_writes(request: Request, call_next):
    if request.method in _UNSAFE_HTTP_METHODS:
        origin = request.headers.get("origin")
        if origin and not _is_loopback_origin(origin):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": {
                        "code": "cross_origin_blocked",
                        "message": "拒绝跨源写操作。本工作台仅接受本机回环来源。",
                    }
                },
            )
    return await call_next(request)


def resolve_job_directory(job_id: str) -> Path:
    if not _JOB_DIR_ID_RE.fullmatch(job_id or ""):
        raise HTTPException(status_code=400, detail="任务 ID 无效")
    job_dir = JOBS_DIR / job_id
    if not job_dir.resolve().is_relative_to(JOBS_DIR.resolve()):
        raise HTTPException(status_code=400, detail="任务 ID 无效")
    return job_dir


def resolve_contained_file(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    path = Path(candidate).expanduser().resolve()
    if not path.is_relative_to(resolved_root):
        raise HTTPException(status_code=404, detail="文件不在允许的数据目录内")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


class ApprovalPayload(BaseModel):
    gate: Literal["script", "video", "platform"]
    approved: bool


class MetricsPayload(BaseModel):
    play: str = ""
    watch: str = ""
    likes: str = ""
    comments: str = ""
    saves: str = ""
    shares: str = ""
    messages: str = ""
    qualified_parent_leads: str = ""
    p0_intent: str = ""
    notes: str = ""


class AccountPayload(BaseModel):
    account: str = Field(default="local-account", pattern=r"^[A-Za-z0-9_-]{1,48}$")


class PlatformAccountEntry(BaseModel):
    account: str = Field(default="local-account", pattern=r"^[A-Za-z0-9_-]{1,48}$")
    enabled: bool = False
    session_monitor_enabled: bool = False
    auto_recover: bool = False
    settings: dict[str, Any] = Field(default_factory=dict)


class PlatformAccountsPayload(BaseModel):
    accounts: dict[str, PlatformAccountEntry]


class MultiPublishPayload(BaseModel):
    targets: list[str] = Field(default_factory=list)
    confirmed_targets: list[str] = Field(default_factory=list)


class IPMemoryCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=200)


class IPMemoryLanePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    audience: str = Field(min_length=1, max_length=300)
    objective: Literal["traffic", "persona", "conversion", "mixed"]


class IPMemoryFirstSixPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_lane_id: str = Field(min_length=1)
    answers: Dict[str, Any]


class IPMemoryCandidatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=1, max_length=4000)
    source_type: Literal["task", "document", "manual", "import"]
    confidence: float = Field(ge=0.0, le=1.0)
    content_lane_id: Optional[str] = None
    source_ref: Optional[str] = None
    source_timestamp: Optional[str] = None
    category: Literal["identity", "experience", "product", "case", "boundary"] = "identity"
    scope: Optional[Literal["global", "content_lane"]] = None


class IPMemoryFactConfirmationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ids: List[str] = Field(min_length=1)
    statement: str = Field(min_length=1, max_length=4000)
    content_lane_id: Optional[str] = None
    category: Literal["identity", "experience", "product", "case", "boundary"] = "identity"
    scope: Optional[Literal["global", "content_lane"]] = None
    sensitivity: Literal["normal", "personal", "sensitive"] = "normal"
    allowed_uses: List[str] = Field(default_factory=list)
    prohibited_uses: List[str] = Field(default_factory=list)
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    confirmed_by: str = Field(default="user", min_length=1, max_length=200)
    relation_types: Dict[str, Literal["primary", "corroborating", "superseding"]] = Field(
        default_factory=dict
    )


class IPMemoryFactRetirementPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class IPMemoryAssetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_type: Literal["image", "audio", "video", "document", "provider"] = "document"
    content_lane_id: Optional[str] = None
    local_path: Optional[str] = None
    provider: Optional[str] = None
    provider_asset_id: Optional[str] = None
    file_sha256: Optional[str] = None
    mime_type: Optional[str] = None
    status: Literal["available", "missing_file", "provider_unavailable", "deleted"] = "available"


class IPMemoryAuthorizationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1)
    owner_identity: str = Field(min_length=1, max_length=300)
    authorized_subject: str = Field(min_length=1, max_length=300)
    content_lane_id: Optional[str] = None
    allowed_accounts: List[str] = Field(default_factory=list)
    allowed_platforms: List[str] = Field(default_factory=list)
    allowed_purposes: List[str] = Field(default_factory=list)
    valid_until: Optional[str] = None
    revocable: bool = True
    status: Literal["valid", "expiring", "revoked", "deleted"] = "valid"


class IPMemoryVersionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_summary: str = Field(min_length=1, max_length=1000)


class IPMemorySnapshotPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1)
    ip_id: str = Field(min_length=1)
    content_lane_id: str = Field(min_length=1)
    requested_profile_version: Optional[Union[str, int]] = None
    profile_snapshot_id: Optional[str] = None
    personal_fact_ids: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def selectors_are_exclusive(self):
        if (
            self.requested_profile_version is not None
            and self.profile_snapshot_id is not None
        ):
            raise ValueError(
                "requested_profile_version and profile_snapshot_id are mutually exclusive"
            )
        return self


class IPMemoryPerformanceIngestionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=12)


class IPMemoryBootstrapPreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: Dict[str, Any]


class IPMemoryImportApplyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["new_ip", "merge"] = "new_ip"
    target_ip_id: Optional[str] = None
    conflict_resolutions: Dict[str, Literal["keep_existing", "import_as_new", "skip"]] = Field(
        default_factory=dict
    )


class LinkImportPayload(BaseModel):
    text: str
    rights_confirmed: bool = False


class OneClickPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    source_asset_id: str = ""
    digital_human: Literal[True] = True
    digital_human_mode: Literal["heygen_api_auto", "heygen_web_manual"] = "heygen_api_auto"
    ip_id: Optional[str] = Field(default=None, min_length=1)
    content_lane_id: Optional[str] = Field(default=None, min_length=1)
    requested_profile_version: Optional[Union[str, int]] = None
    profile_snapshot_id: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def selectors_are_exclusive(self):
        if (
            self.requested_profile_version is not None
            and self.profile_snapshot_id is not None
        ):
            raise ValueError(
                "requested_profile_version and profile_snapshot_id are mutually exclusive"
            )
        return self


class NextVideoProductionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    digital_human_mode: Literal[
        "heygen_api_auto", "heygen_web_manual"
    ] = "heygen_web_manual"
    ip_id: Optional[str] = Field(default=None, min_length=1)
    content_lane_id: Optional[str] = Field(default=None, min_length=1)
    requested_profile_version: Optional[Union[str, int]] = None
    profile_snapshot_id: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def requires_scope_and_one_profile_selector(self):
        if not self.ip_id or not self.content_lane_id:
            raise ValueError("ip_scope_required")
        if (
            self.requested_profile_version is not None
            and self.profile_snapshot_id is not None
        ):
            raise ValueError("profile_snapshot_selection_invalid")
        return self


class SpeechReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=1000)


class AccountContextPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_lane: str = Field(max_length=200)
    audience: str = Field(max_length=300)
    video_direction: str = Field(max_length=300)
    core_point: str = Field(default="", max_length=500)
    desired_action: str = Field(default="", max_length=500)
    fact_boundary: str = Field(default="", max_length=1000)


class DeliveryProfilePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speed: float = Field(default=1.10, ge=0.75, le=1.25)
    pitch: int = Field(default=0, ge=-10, le=10)
    emotion: Literal[
        "natural_confident", "warm_explainer", "urgent_reminder"
    ] = "natural_confident"
    energy: int = Field(default=3, ge=1, le=5)
    emphasis_words: list[str] = Field(default_factory=list, max_length=8)
    pause_plan: list[str] = Field(default_factory=list, max_length=8)
    custom_direction: str = Field(default="", max_length=1000)


class FactConfirmationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    confirmed: bool
    authorized: bool


class FrozenContentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=120)
    hook: str | None = Field(default=None, max_length=240)
    primary_script: str | None = Field(default=None, max_length=8000)
    alternate_script: str | None = Field(default=None, max_length=16000)
    description: str | None = Field(default=None, max_length=4000)
    tags: list[str] | None = None
    cover_variants: list[str] | None = None
    subtitle_emphasis: list[str] | None = None
    visual_notes: list[dict[str, Any]] | None = None
    fact_confirmations: list[FactConfirmationPayload] | None = Field(
        default=None, max_length=50
    )
    cta: str | None = Field(default=None, max_length=500)
    account_context: AccountContextPayload | None = None
    delivery_profile: DeliveryProfilePayload | None = None
    regenerate_from_context: bool | None = None
    expected_content_revision: int | None = Field(default=None, ge=1)
    expected_script_fingerprint: str | None = Field(
        default=None, min_length=16, max_length=128
    )


class ContentConfirmationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_content_revision: int = Field(ge=1)
    expected_script_fingerprint: str = Field(min_length=16, max_length=128)


class StyleParametersPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pace: Literal["slow", "medium", "fast"] | None = None
    caption_density: Literal["low", "medium", "high"] | None = None
    pip: bool | None = None
    transition_intensity: int | None = Field(default=None, ge=1, le=3)
    color_intensity: int | None = Field(default=None, ge=1, le=3)
    custom_requirements: str | None = Field(default=None, max_length=1000)


class StyleSelectionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style_id: str = Field(min_length=1, max_length=80)
    parameters: StyleParametersPayload = Field(default_factory=StyleParametersPayload)


class FormConfirmPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_revision: int = Field(ge=0)
    generation_id: Optional[str] = Field(default=None, min_length=1, max_length=240)
    form: str = Field(min_length=1, max_length=160)
    presentation_mode: Optional[Literal["human", "digital_human", "hybrid"]] = None
    accepted_cost_ceiling: Optional[float] = Field(default=None, ge=0)
    rationale: str = Field(default="", max_length=1000)


class ContinueProductionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_revision: int = Field(ge=0)


class AuthorityManifestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ip_profile_version: str = Field(min_length=1, max_length=120)
    fact_asset_ids: List[str] = Field(default_factory=list)
    authorization_refs: List[str] = Field(default_factory=list)
    upstream_refs: List[str] = Field(min_length=1)


class AuthorityRotationReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_revision: int = Field(ge=0)
    change_kind: Literal["content", "fact_asset", "authorization"]
    reason: str = Field(min_length=1, max_length=1000)
    manifest: AuthorityManifestPayload


class ViralAvatarPayload(BaseModel):
    text: str = ""
    source_asset_id: str = ""
    digital_human: Literal[True] = True


class EngineSettingsPayload(BaseModel):
    digital_human_provider: Literal["heygen", "heygem"] = "heygen"
    static_visual_provider: Literal["gpt_image", "none"] = "none"
    visual_provider: Literal["dreamina", "grok", "none"] = "none"
    digital_human_enabled: bool = True
    static_visual_enabled: bool = False
    visual_assets_enabled: bool = False
    max_static_images: int = 2
    max_visual_clips: int = 2
    heygen: dict[str, Any] = Field(default_factory=dict)
    openai: dict[str, Any] = Field(default_factory=dict)
    grok: dict[str, Any] = Field(default_factory=dict)
    dreamina: dict[str, Any] = Field(default_factory=dict)


class EngineSecretPayload(BaseModel):
    api_key: str


class DreaminaCheckPayload(BaseModel):
    device_code: str


class ProductionRulePayload(BaseModel):
    category: str
    trigger: str
    rule: str
    source_job_id: str = ""


class CoverSelectionPayload(BaseModel):
    filename: str


class AccountAnalysisPayload(BaseModel):
    account_name: str = ""
    positioning: str = ""
    audience: str = ""
    proof: str = ""
    content_pillars: str = ""
    cta: str = ""
    benchmark_title: str = ""
    benchmark_hook: str = ""
    benchmark_url: str = ""
    benchmark_notes: str = ""


class ScriptGenerationPayload(BaseModel):
    content_line: Literal["education", "business"] = "education"
    objective: str = "认知"
    topic: str
    audience: str = ""
    pain: str = ""
    result: str = ""
    evidence: str = ""
    cta: str = ""
    duration: int = 60


class IPVideoPlanPayload(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    hook: str = Field(min_length=1, max_length=120)
    script: str = Field(min_length=1, max_length=5000)
    content_line: Literal["education", "business"] = "education"
    objective: str = "认知"
    voice_name: str = "zh-CN-XiaoxiaoNeural"
    voice_rate: float = Field(default=1.0, ge=0.6, le=1.5)
    source_asset_ids: list[str] = Field(default_factory=list)


class IPVideoExecutePayload(BaseModel):
    approved: bool = False


class IPAutofillPayload(BaseModel):
    direction_hint: str = Field(default="", max_length=240)
    content_line: Literal["auto", "education", "business"] = "auto"
    objective: str = Field(default="auto", max_length=20)
    duration: int = Field(default=60, ge=30, le=180)
    pain: str = Field(default="", max_length=160)
    result: str = Field(default="", max_length=160)
    benchmark_title: str = Field(default="", max_length=160)
    benchmark_hook: str = Field(default="", max_length=240)
    benchmark_url: str = Field(default="", max_length=1000)
    benchmark_notes: str = Field(default="", max_length=500)
    source_asset_id: str = Field(default="", max_length=40)
    voice_name: str = "zh-CN-XiaoxiaoNeural"
    voice_rate: float = Field(default=1.0, ge=0.6, le=1.5)


def sau_available() -> bool:
    return bool(
        RUNTIME_SETTINGS.publishing_enabled
        and SAU_BIN is not None
        and SAU_BIN.is_file()
    )


def sau_command() -> str:
    if not sau_available() or SAU_BIN is None:
        raise RuntimeError("本地发布适配器尚未启用")
    return str(SAU_BIN)


def publish_capability() -> dict[str, Any]:
    if not RUNTIME_SETTINGS.publishing_enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "code": "publishing_disabled",
            "sau_available": False,
            "requires_platform_confirmation": True,
            "message": "公开版默认关闭多平台发布；请在本地配置后显式启用。",
        }
    if RUNTIME_SETTINGS.sau_root is None or RUNTIME_SETTINGS.sau_bin is None:
        return {
            "enabled": False,
            "status": "adapter_not_configured",
            "code": "publisher_adapter_not_configured",
            "sau_available": False,
            "requires_platform_confirmation": True,
            "message": "发布已启用，但尚未配置本地发布侧车。",
        }
    if not sau_available():
        return {
            "enabled": False,
            "status": "adapter_unavailable",
            "code": "publisher_adapter_unavailable",
            "sau_available": False,
            "requires_platform_confirmation": True,
            "message": "发布侧车路径已配置，但未找到可执行的本地发布适配器。",
        }
    return {
        "enabled": True,
        "status": "available",
        "code": "publisher_available",
        "sau_available": True,
        "requires_platform_confirmation": True,
        "message": "本地发布适配器可用；每个平台仍需人工确认。",
    }


def require_publishing() -> dict[str, Any]:
    capability = publish_capability()
    if not capability["enabled"]:
        status_code = 403 if capability["code"] == "publishing_disabled" else 503
        raise HTTPException(status_code=status_code, detail=capability)
    return capability


def validate_manual_publish_targets(
    targets: list[str], confirmed_targets: list[str]
) -> list[str]:
    normalized_targets = list(dict.fromkeys(validate_platform(item) for item in targets))
    normalized_confirmed = list(
        dict.fromkeys(validate_platform(item) for item in confirmed_targets)
    )
    if set(normalized_targets) != set(normalized_confirmed):
        raise ValueError("请先逐个平台完成人工确认")
    return normalized_targets


def account_supervisor_status() -> dict[str, Any]:
    thread = ACCOUNT_MONITOR_THREAD
    return {
        "running": bool(thread and thread.is_alive()),
        "poll_seconds": ACCOUNT_MONITOR_POLL_SECONDS,
        "initial_delay_seconds": ACCOUNT_MONITOR_INITIAL_DELAY_SECONDS,
        "process_restart": "LaunchAgent KeepAlive",
    }


def _login_failure_message(platform: str, output: str) -> str:
    name = PLATFORMS[platform]["name"]
    if "未获取到视频号登录二维码地址" in output:
        return f"{name}二维码加载失败，请重新打开登录窗口"
    if "Page crashed" in output:
        return f"{name}登录窗口异常退出，请关闭多余浏览器窗口后重试"
    if "timeout" in output.lower() or "超时" in output:
        return f"{name}等待扫码超时，请重新登录"
    return f"{name}登录未完成，请重新扫码并在手机端确认"


def run_platform_login(platform: str, account: str, command: list[str]) -> None:
    """Run login in the background, then persist the real checked state."""
    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        result = subprocess.run(
            command,
            cwd=SAU_ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=420,
            check=False,
        )
        output = (result.stdout or "")[-6000:]
        if result.returncode == 0:
            with ACCOUNT_STATE_LOCK:
                state = load_account_state()
                state["accounts"][platform].update(
                    {
                        "account": account,
                        "login_state": "checking",
                        "status_message": "扫码完成，正在验证登录态",
                    }
                )
                save_account_state(state)
            check_result = check_platform_account(
                sau_command(), SAU_ROOT, platform, account
            )
        else:
            check_result = {
                "platform": platform,
                "valid": False,
                "cookie_present": account_cookie_path(
                    SAU_ROOT, platform, account
                ).is_file(),
                "message": _login_failure_message(platform, output),
                "output": output,
                "checked_at": checked_at,
            }
    except subprocess.TimeoutExpired as error:
        output = str(error)
        check_result = {
            "platform": platform,
            "valid": False,
            "cookie_present": account_cookie_path(SAU_ROOT, platform, account).is_file(),
            "message": f"{PLATFORMS[platform]['name']}等待扫码超时，请重新登录",
            "output": output,
            "checked_at": checked_at,
        }
    except Exception as error:
        check_result = {
            "platform": platform,
            "valid": False,
            "cookie_present": account_cookie_path(SAU_ROOT, platform, account).is_file(),
            "message": f"{PLATFORMS[platform]['name']}登录检查异常，请重试",
            "output": str(error),
            "checked_at": checked_at,
        }

    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        state["accounts"][platform]["account"] = account
        save_account_state(apply_check_result(state, check_result))


def start_platform_login_task(
    platform: str, account: str, *, automatic: bool = False
) -> dict[str, Any]:
    platform = validate_platform(platform)
    account = validate_account_alias(account)
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        record = state["accounts"][platform]
        if (
            record["account"] == account
            and record["login_state"] in {"pending", "checking"}
        ):
            return {"started": False, "already_running": True}
        record.update(
            {
                "account": account,
                "valid": None,
                "last_checked": "",
                "status_message": (
                    "登录已失效，自动恢复窗口已打开，等待扫码和手机确认"
                    if automatic
                    else "登录窗口已打开，等待扫码和手机确认"
                ),
                "login_state": "pending",
                "login_started_at": started_at,
                "login_finished_at": "",
                "recovery_state": "waiting_user",
                "recovery_started_at": started_at,
            }
        )
        save_account_state(state)
    command = (
        terminal_login_command(sau_command(), platform, account)
        if platform == "bilibili"
        else [
            sau_command(),
            platform,
            "login",
            "--account",
            account,
            "--headed",
            "--debug",
        ]
    )
    if platform == "bilibili":
        subprocess.Popen(
            command,
            cwd=SAU_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
        threading.Thread(
            target=run_platform_login,
            args=(platform, account, command),
            daemon=True,
            name=f"login-{platform}-{account}",
        ).start()
    return {"started": True, "already_running": False}


def run_account_monitor_cycle() -> dict[str, Any]:
    if not sau_available():
        return {"checked": 0, "recovery_started": 0, "message": "SAU CLI不可用"}
    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        refreshed, results, recovery_requests = run_session_maintenance_cycle(
            sau_command(), SAU_ROOT, state
        )
        save_account_state(refreshed)
    started = 0
    for request in recovery_requests:
        outcome = start_platform_login_task(
            request["platform"], request["account"], automatic=True
        )
        started += int(bool(outcome["started"]))
    return {
        "checked": len(results),
        "recovery_started": started,
        "results": results,
    }


def _account_monitor_loop() -> None:
    if ACCOUNT_MONITOR_STOP.wait(ACCOUNT_MONITOR_INITIAL_DELAY_SECONDS):
        return
    while not ACCOUNT_MONITOR_STOP.is_set():
        try:
            run_account_monitor_cycle()
        except Exception:
            pass
        ACCOUNT_MONITOR_STOP.wait(ACCOUNT_MONITOR_POLL_SECONDS)


def start_account_monitor() -> None:
    global ACCOUNT_MONITOR_THREAD
    if ACCOUNT_MONITOR_THREAD and ACCOUNT_MONITOR_THREAD.is_alive():
        return
    ACCOUNT_MONITOR_STOP.clear()
    ACCOUNT_MONITOR_THREAD = threading.Thread(
        target=_account_monitor_loop,
        daemon=True,
        name="account-session-supervisor",
    )
    ACCOUNT_MONITOR_THREAD.start()


def stop_account_monitor() -> None:
    ACCOUNT_MONITOR_STOP.set()


def account_cookie(account: str) -> Path:
    try:
        return account_cookie_path(SAU_ROOT, "douyin", account)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def write_publish_status(job_dir: Path, payload: dict[str, Any]) -> None:
    payload["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    (job_dir / "publish_status.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def write_multi_publish_status(job_dir: Path, payload: dict[str, Any]) -> None:
    payload["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    (job_dir / "multi_publish_status.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def run_multi_publish(
    job_dir: Path, targets: list[str], accounts: dict[str, dict[str, Any]]
) -> None:
    pack = json.loads((job_dir / "publish_pack.json").read_text(encoding="utf-8"))
    platform_states: dict[str, dict[str, Any]] = {
        platform: {
            "state": "queued",
            "name": PLATFORMS[platform]["name"],
            "account": accounts[platform]["account"],
            "message": "等待上传",
        }
        for platform in targets
    }
    platform_states = preserve_succeeded_publish_states(job_dir, platform_states)
    status: dict[str, Any] = {
        "state": "running",
        "message": "正在按账号矩阵自动分发",
        "targets": targets,
        "platforms": platform_states,
    }
    write_multi_publish_status(job_dir, status)
    for platform in targets:
        platform_states[platform].update({"state": "running", "message": "正在上传"})
        write_multi_publish_status(job_dir, status)
        try:
            command = build_upload_command(
                sau_command(), platform, accounts[platform], job_dir, pack
            )
            result = subprocess.run(
                command,
                cwd=SAU_ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=900,
                check=False,
            )
            succeeded = result.returncode == 0
            platform_states[platform].update(
                {
                    "state": "succeeded" if succeeded else "failed",
                    "message": "平台已接收发布任务" if succeeded else "上传失败，请查看回执",
                    "returncode": result.returncode,
                    "output": (result.stdout or "")[-6000:],
                }
            )
        except Exception as error:
            platform_states[platform].update(
                {"state": "failed", "message": "发布进程异常", "output": str(error)}
            )
        write_multi_publish_status(job_dir, status)

    succeeded_count = sum(
        item["state"] == "succeeded" for item in platform_states.values()
    )
    status["state"] = (
        "succeeded"
        if succeeded_count == len(targets)
        else ("partial" if succeeded_count else "failed")
    )
    status["message"] = (
        f"全网分发完成：{succeeded_count}/{len(targets)} 个平台成功"
    )
    write_multi_publish_status(job_dir, status)
    if platform_states.get("tencent", {}).get("state") == "succeeded":
        try:
            collect_job_platform_metrics(job_dir, targets=["tencent"])
        except Exception as error:
            LOGGER.warning("视频号发布后首轮指标采集失败: %s", error)


def load_job_platform_analysis(job_dir: Path) -> dict[str, Any]:
    path = job_dir / "platform_metrics_analysis.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def collect_job_platform_metrics(
    job_dir: Path, *, targets: list[str] | None = None
) -> dict[str, Any]:
    status_path = job_dir / "multi_publish_status.json"
    pack_path = job_dir / "publish_pack.json"
    if not status_path.exists() or not pack_path.exists():
        raise ValueError("发布回执或发布包不存在")
    status = json.loads(status_path.read_text(encoding="utf-8"))
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    supported = ("douyin", "xiaohongshu", "tencent")
    account_state = load_account_state()
    enabled_accounts = {
        platform: item
        for platform, item in account_state.get("accounts", {}).items()
        if platform in supported and item.get("enabled")
    }
    requested = targets or list(enabled_accounts)
    selected = [platform for platform in requested if platform in supported]
    if not selected:
        raise ValueError("请先在账号管理启用至少一个可同步平台")

    platform_rows: dict[str, dict[str, str]] = {}
    for platform in selected:
        status_item = status.get("platforms", {}).get(platform, {})
        account_item = enabled_accounts.get(platform, {})
        platform_rows[platform] = {
            "account": str(
                status_item.get("account")
                or account_item.get("account")
                or "local-account"
            ),
            "name": PLATFORMS[platform]["name"],
        }
    tracking = initialize_tracking_platforms(job_dir, platform_rows)
    errors: dict[str, str] = {}
    for platform in selected:
        account = platform_rows[platform]["account"]
        platform_pack = (pack.get("platform_packages") or {}).get(platform) or {}
        title = str(platform_pack.get("title") or pack.get("title") or "")
        try:
            tracking = collect_sau_job_metrics(
                job_dir,
                platform=platform,
                sau_bin=sau_command(),
                sau_root=SAU_ROOT,
                account=account,
                title=title,
            )
        except Exception as error:
            message = str(error).strip() or "平台数据采集失败"
            errors[platform] = message
            tracking = record_collection_error(
                job_dir,
                platform=platform,
                account=account,
                message=message,
            )

    metrics_path = job_dir / "metrics.json"
    analysis: dict[str, Any] = {}
    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        analysis = analyze_video_metrics(
            metrics,
            title=str(pack.get("title") or ""),
            hook="",
            platform_analysis=load_job_platform_analysis(job_dir),
        )
        (job_dir / "next_video_analysis.json").write_text(
            json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return {"tracking": tracking, "analysis": analysis, "errors": errors}


def run_publish(job_dir: Path, account: str) -> None:
    pack = json.loads((job_dir / "publish_pack.json").read_text(encoding="utf-8"))
    command = [
        sau_command(), "douyin", "upload-video",
        "--account", account,
        "--file", str(job_dir / "final.mp4"),
        "--title", pack["title"],
        "--desc", pack.get("description", ""),
        "--tags", ",".join(pack.get("tags", [])),
        "--headed",
    ]
    portrait_cover = job_dir / "cover.jpg"
    landscape_cover = job_dir / "cover-landscape.jpg"
    if portrait_cover.is_file():
        command.extend(["--thumbnail-portrait", str(portrait_cover)])
    if landscape_cover.is_file():
        command.extend(["--thumbnail-landscape", str(landscape_cover)])
    write_publish_status(job_dir, {"state": "running", "account": account, "message": "正在上传抖音"})
    try:
        result = subprocess.run(
            command,
            cwd=SAU_ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=900,
            check=False,
        )
        output = result.stdout[-6000:]
        state = "succeeded" if result.returncode == 0 else "failed"
        message = "抖音已接收发布任务" if result.returncode == 0 else "发布失败，请查看回执"
        write_publish_status(job_dir, {
            "state": state,
            "account": account,
            "message": message,
            "returncode": result.returncode,
            "output": output,
        })
    except Exception as error:
        write_publish_status(job_dir, {
            "state": "failed", "account": account, "message": "发布进程异常", "output": str(error)
        })


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return INDEX.read_text(encoding="utf-8")


@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "name": "Mango AI IP Video Workbench",
        "mode": "BASE_LAYER",
        "version": "1.6.1",
        "active_modules": [
            "一键对标改爆款",
            "克隆音色数字人新口播",
            "数字人主版HyperFrames风格剪辑",
            "冻结文案与成片语音一致性校验",
            "文本优先旁白混剪与策略确认",
            "IP方向与全流程需求自动填写",
            "账号登录态巡检与失效恢复",
            "授权BGM自动匹配与人声压低",
            "文案关联词与分平台发布包自动填写",
            "发布数据追踪与下一条方向建议",
        ],
        "supported_publish_platforms": list(PLATFORMS),
        "publish_capability": publish_capability(),
        "account_session_supervisor": account_supervisor_status(),
        "deferred_modules": ["Seedance新版本视频生成", "HeyGem本地数字人渲染", "GPT-SoVITS本地音色克隆", "GPT Image/Grok外部视觉路由"],
    }


@app.get("/api/runtime/capabilities")
def runtime_capabilities() -> dict:
    return {
        "publishing": publish_capability(),
        "runtime_data_root_configured": bool(os.getenv("MANGO_DATA_ROOT", "").strip()),
    }


@app.get("/api/doctor")
def runtime_doctor() -> dict:
    return collect_runtime_doctor(RUNTIME_PATHS, RUNTIME_SETTINGS)


@app.get("/api/ip-video-agent/capabilities")
def ip_video_agent_capabilities() -> dict:
    capabilities = ip_video_capabilities()
    capabilities["ip_autofill"] = {
        "available": True,
        "fills": [
            "IP方向",
            "受众痛点",
            "可信凭证",
            "三版脚本",
            "授权素材",
            "三比例封面",
            "六平台发布包",
        ],
        "auto_publish": False,
    }
    return capabilities


@app.post("/api/ip-video-agent/autofill")
def ip_video_agent_autofill(body: IPAutofillPayload) -> dict:
    state = public_account_state(load_account_state(), SAU_ROOT, sau_available())
    result = build_ip_autofill(
        body.model_dump(),
        workspace=load_state(),
        profile=load_brand_profile(),
        platform_state=state,
    )
    return save_ip_autofill(result)


@app.get("/api/ip-video-agent/autofill/latest")
def ip_video_agent_latest_autofill() -> dict:
    result = load_ip_autofill()
    if result is None:
        raise HTTPException(status_code=404, detail="尚未生成IP自动填写方案")
    return result


@app.post("/api/ip-video-agent/plan")
def ip_video_agent_plan(body: IPVideoPlanPayload) -> dict:
    try:
        return prepare_ip_video_plan(body.model_dump())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/ip-video-agent/{job_id}/plan")
def ip_video_agent_get_plan(job_id: str) -> dict:
    try:
        return load_ip_video_plan(job_id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/ip-video-agent/{job_id}/execute")
def ip_video_agent_execute(
    job_id: str,
    body: IPVideoExecutePayload,
    background_tasks: BackgroundTasks,
) -> dict:
    if not body.approved:
        raise HTTPException(status_code=409, detail="必须先人工确认剪辑策略")
    try:
        plan = approve_ip_video_plan(job_id)
        background_tasks.add_task(run_ip_video_job, job_id)
        return plan
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/media-engines")
def media_engines() -> dict:
    return public_engine_state()


@app.post("/api/media-engines/settings")
def media_engine_settings(body: EngineSettingsPayload) -> dict:
    try:
        update_engine_settings(body.model_dump())
        return public_engine_state()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/media-engines/heygen/connect")
def media_engine_heygen_connect(body: EngineSecretPayload) -> dict:
    try:
        connect_heygen(body.api_key)
        return public_engine_state()
    except (ValueError, EngineSetupRequired, EngineRenderError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/media-engines/grok/connect")
def media_engine_grok_connect(body: EngineSecretPayload) -> dict:
    try:
        connect_grok(body.api_key)
        return public_engine_state()
    except (ValueError, EngineSetupRequired, EngineRenderError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/media-engines/openai/connect")
def media_engine_openai_connect(body: EngineSecretPayload) -> dict:
    try:
        connect_openai(body.api_key)
        return public_engine_state()
    except (ValueError, EngineSetupRequired, EngineRenderError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/media-engines/dreamina/login")
def media_engine_dreamina_login() -> dict:
    try:
        return start_dreamina_login()
    except (ValueError, EngineSetupRequired, EngineRenderError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/media-engines/dreamina/check")
def media_engine_dreamina_check(body: DreaminaCheckPayload) -> dict:
    try:
        complete_dreamina_login(body.device_code)
        return public_engine_state()
    except (ValueError, EngineSetupRequired, EngineRenderError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/profile")
def profile() -> dict:
    return load_brand_profile()


@app.get("/api/production-rules")
def production_rules() -> dict:
    return load_production_rules()


@app.post("/api/production-rules")
def production_rule_add(body: ProductionRulePayload) -> dict:
    try:
        item = add_production_rule(
            category=body.category,
            trigger=body.trigger,
            rule=body.rule,
            source_job_id=body.source_job_id,
        )
        return {"ok": True, "rule": item, "library": load_production_rules()}
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/foundation")
def foundation() -> dict:
    return load_state()


@app.post("/api/ip-memory/ips")
def ip_memory_create_ip(body: IPMemoryCreatePayload) -> dict:
    try:
        return get_ip_memory_service().store.create_ip(body.display_name)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}")
def ip_memory_summary(ip_id: str) -> dict:
    try:
        service = get_ip_memory_service()
        profile = service.store.get_ip(ip_id)
        if profile is None:
            raise LookupError("ip profile does not exist")
        return {
            "ip": profile,
            "content_lanes": service.store.list_content_lanes(ip_id),
            "assets": service.store.list_assets(ip_id),
            "authorizations": service.store.list_authorizations(ip_id),
            "current_profile_version": service.get_current_profile_version(ip_id),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/lanes")
def ip_memory_create_lane(ip_id: str, body: IPMemoryLanePayload) -> dict:
    try:
        return get_ip_memory_service().store.create_content_lane(
            ip_id, body.name, body.audience, body.objective
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/lanes")
def ip_memory_list_lanes(ip_id: str) -> dict:
    try:
        service = get_ip_memory_service()
        if service.store.get_ip(ip_id) is None:
            raise LookupError("ip profile does not exist")
        return {"ip_id": ip_id, "content_lanes": service.store.list_content_lanes(ip_id)}
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/first-six")
def ip_memory_save_first_six(ip_id: str, body: IPMemoryFirstSixPayload) -> dict:
    try:
        return get_ip_memory_service().save_first_six(
            ip_id, body.content_lane_id, body.answers
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/first-six")
def ip_memory_get_first_six(ip_id: str, content_lane_id: str) -> dict:
    try:
        return get_ip_memory_service().get_first_six(ip_id, content_lane_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/candidates")
def ip_memory_create_candidate(ip_id: str, body: IPMemoryCandidatePayload) -> dict:
    try:
        return get_ip_memory_service().create_fact_candidate(
            ip_id,
            body.statement,
            source_type=body.source_type,
            confidence=body.confidence,
            content_lane_id=body.content_lane_id,
            source_ref=body.source_ref,
            source_timestamp=body.source_timestamp,
            category=body.category,
            scope=body.scope,
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/candidates")
def ip_memory_list_candidates(
    ip_id: str,
    content_lane_id: Optional[str] = None,
    status: Optional[Literal["pending", "confirmed", "rejected", "superseded"]] = None,
) -> dict:
    try:
        return {
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "candidates": get_ip_memory_service().list_fact_candidates(
                ip_id, content_lane_id=content_lane_id, status=status
            ),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/candidates/{candidate_id}/conflicts")
def ip_memory_candidate_conflicts(ip_id: str, candidate_id: str) -> dict:
    try:
        return {
            "ip_id": ip_id,
            "candidate_id": candidate_id,
            "conflicts": get_ip_memory_service().detect_fact_conflicts(ip_id, candidate_id),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/facts/confirm")
def ip_memory_confirm_fact(
    ip_id: str, body: IPMemoryFactConfirmationPayload
) -> dict:
    try:
        return get_ip_memory_service().confirm_fact(
            ip_id,
            body.candidate_ids,
            body.statement,
            **body.model_dump(
                exclude={"candidate_ids", "statement"}, exclude_none=True
            ),
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/facts")
def ip_memory_list_facts(
    ip_id: str, content_lane_id: Optional[str] = None
) -> dict:
    try:
        return {
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "facts": get_ip_memory_service().list_confirmed_facts(
                ip_id, content_lane_id=content_lane_id
            ),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/facts/{fact_id}")
def ip_memory_get_fact(ip_id: str, fact_id: str) -> dict:
    try:
        fact = get_ip_memory_service().get_confirmed_fact(ip_id, fact_id)
        if fact is None:
            raise LookupError("confirmed fact does not belong to ip")
        return fact
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/facts/{fact_id}/retire")
def ip_memory_retire_fact(
    ip_id: str, fact_id: str, body: IPMemoryFactRetirementPayload
) -> dict:
    try:
        return get_ip_memory_service().retire_fact(ip_id, fact_id, body.reason)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/assets")
def ip_memory_register_asset(ip_id: str, body: IPMemoryAssetPayload) -> dict:
    try:
        return get_ip_memory_service().store.register_asset(ip_id, body.model_dump())
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/assets")
def ip_memory_list_assets(ip_id: str) -> dict:
    try:
        service = get_ip_memory_service()
        if service.store.get_ip(ip_id) is None:
            raise LookupError("ip profile does not exist")
        return {"ip_id": ip_id, "assets": service.store.list_assets(ip_id)}
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/authorizations")
def ip_memory_authorize_asset(ip_id: str, body: IPMemoryAuthorizationPayload) -> dict:
    try:
        record = body.model_dump(exclude={"asset_id"})
        return get_ip_memory_service().store.authorize_asset(
            ip_id, body.asset_id, record
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/authorizations")
def ip_memory_list_authorizations(
    ip_id: str,
    asset_id: Optional[str] = None,
) -> dict:
    try:
        service = get_ip_memory_service()
        if service.store.get_ip(ip_id) is None:
            raise LookupError("ip profile does not exist")
        return {
            "ip_id": ip_id,
            "authorizations": service.store.list_authorizations(ip_id, asset_id),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/assets/{asset_id}/authorizations/usable")
def ip_memory_usable_authorizations(
    ip_id: str,
    asset_id: str,
    platform: Optional[str] = None,
    account_id: Optional[str] = None,
    purpose: Optional[str] = None,
    content_lane_id: Optional[str] = None,
) -> dict:
    try:
        service = get_ip_memory_service()
        return {
            "ip_id": ip_id,
            "asset_id": asset_id,
            "authorizations": service.store.list_usable_authorizations(
                ip_id,
                asset_id,
                platform=platform,
                account_id=account_id,
                purpose=purpose,
                content_lane_id=content_lane_id,
            ),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/authorizations/{authorization_id}/revoke")
def ip_memory_revoke_authorization(ip_id: str, authorization_id: str) -> dict:
    try:
        return get_ip_memory_service().store.revoke_authorization(ip_id, authorization_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/versions")
def ip_memory_create_version(ip_id: str, body: IPMemoryVersionPayload) -> dict:
    try:
        return get_ip_memory_service().create_profile_version(ip_id, body.change_summary)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/versions/current")
def ip_memory_current_version(ip_id: str) -> dict:
    try:
        version = get_ip_memory_service().get_current_profile_version(ip_id)
        if version is None:
            raise LookupError("current profile version does not exist")
        return version
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/backups")
def ip_memory_backup_status(ip_id: str) -> dict:
    try:
        return get_ip_memory_service().get_backup_status(ip_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/versions/{version_id}")
def ip_memory_get_version(ip_id: str, version_id: str) -> dict:
    try:
        version = get_ip_memory_service().get_profile_version(ip_id, version_id)
        if version is None:
            raise LookupError("profile version does not belong to ip")
        return version
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/versions/{version_id}/restore")
def ip_memory_restore_version(ip_id: str, version_id: str) -> dict:
    try:
        return get_ip_memory_service().restore_profile_version(ip_id, version_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/snapshots")
def ip_memory_freeze_snapshot(body: IPMemorySnapshotPayload) -> dict:
    try:
        arguments: Dict[str, Any] = {"personal_fact_ids": body.personal_fact_ids}
        if body.profile_snapshot_id is not None:
            arguments["profile_snapshot_id"] = body.profile_snapshot_id
        elif "requested_profile_version" in body.model_fields_set:
            arguments["requested_profile_version"] = body.requested_profile_version
        return get_ip_memory_service().freeze_task_snapshot(
            body.job_id,
            body.ip_id,
            body.content_lane_id,
            **arguments,
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/snapshots/{profile_snapshot_id}")
def ip_memory_load_snapshot(profile_snapshot_id: str) -> dict:
    try:
        return get_ip_memory_service().load_snapshot(profile_snapshot_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/bootstrap/preview")
def ip_memory_bootstrap_preview(body: IPMemoryBootstrapPreviewPayload) -> dict:
    try:
        return get_ip_memory_service().preview_legacy_bootstrap(body.workspace)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/bootstrap/{preview_id}/apply")
def ip_memory_bootstrap_apply(preview_id: str) -> dict:
    try:
        return get_ip_memory_service().apply_legacy_bootstrap(preview_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/export")
def ip_memory_export(ip_id: str) -> FileResponse:
    try:
        transfer = get_ip_memory_transfer()
        transfer.work_dir.mkdir(parents=True, exist_ok=True)
        export_root = Path(tempfile.mkdtemp(prefix="mango-ip-export-", dir=transfer.work_dir))
        package_dir = transfer.export_ip(ip_id, export_root / "package")
        archive = export_root / f"{ip_id}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(package_dir.iterdir(), key=lambda item: item.name):
                if path.is_file():
                    bundle.write(path, arcname=path.name)
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"mango-ip-memory-{ip_id}.zip",
            background=BackgroundTask(shutil.rmtree, export_root, ignore_errors=True),
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/import/preview")
async def ip_memory_import_preview(
    package: UploadFile = File(...), target_ip_id: Optional[str] = Form(None)
) -> dict:
    preview_root: Path | None = None
    try:
        transfer = get_ip_memory_transfer()
        transfer.work_dir.mkdir(parents=True, exist_ok=True)
        preview_root = Path(tempfile.mkdtemp(prefix="mango-ip-preview-", dir=transfer.work_dir))
        archive = preview_root / "package.zip"
        received = 0
        with archive.open("wb") as destination:
            while chunk := await package.read(1024 * 1024):
                received += len(chunk)
                if received > IP_MEMORY_IMPORT_MAX_ARCHIVE_BYTES:
                    raise TransferValidationError("import archive exceeds the upload size limit")
                destination.write(chunk)
        extracted = preview_root / "package"
        extracted.mkdir()
        _extract_ip_memory_zip(archive, extracted)
        return transfer.preview_import(extracted, target_ip_id=target_ip_id)
    except Exception as error:
        if preview_root is not None:
            shutil.rmtree(preview_root, ignore_errors=True)
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/import/{preview_id}/apply")
def ip_memory_import_apply(
    preview_id: str, body: IPMemoryImportApplyPayload
) -> dict:
    try:
        return get_ip_memory_transfer().apply_import(
            preview_id,
            mode=body.mode,
            target_ip_id=body.target_ip_id,
            conflict_resolutions=body.conflict_resolutions,
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/ip-memory/ips/{ip_id}/learning/performance/ingest")
def ip_memory_ingest_performance(
    ip_id: str, body: IPMemoryPerformanceIngestionPayload
) -> dict:
    try:
        return get_ip_memory_learning().ingest_performance_job(ip_id, body.job_id)
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/learning/records")
def ip_memory_list_learning_records(
    ip_id: str, content_lane_id: str, platform: Optional[str] = None
) -> dict:
    try:
        return get_ip_memory_learning().list_learning_records(
            ip_id, content_lane_id, platform
        )
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.get("/api/ip-memory/ips/{ip_id}/learning/recommendations")
def ip_memory_list_recommendations(
    ip_id: str, content_lane_id: str, platform: str
) -> dict:
    try:
        return {
            "ip_id": ip_id,
            "content_lane_id": content_lane_id,
            "platform": platform,
            "recommendations": get_ip_memory_learning().list_applicable_recommendations(
                ip_id, content_lane_id, platform
            ),
        }
    except Exception as error:
        _raise_ip_memory_http_error(error)


@app.post("/api/one-click")
def one_click(body: OneClickPayload, background_tasks: BackgroundTasks) -> dict:
    if not body.ip_id or not body.content_lane_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ip_context_required",
                "message": "新的一键任务必须明确提供 ip_id 和 content_lane_id",
            },
        )
    try:
        job = prepare_one_click_job(
            body.text,
            source_asset_id=body.source_asset_id,
            digital_human=body.digital_human,
            digital_human_mode=body.digital_human_mode,
            ip_id=body.ip_id,
            content_lane_id=body.content_lane_id,
            requested_profile_version=body.requested_profile_version,
            profile_snapshot_id=body.profile_snapshot_id,
            ip_memory_service=get_ip_memory_service(),
        )
        background_tasks.add_task(run_one_click_job, job["job_id"])
        return job
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/ip-context/prepare")
def one_click_prepare_ip_context(job_id: str) -> dict:
    try:
        return prepare_ip_context(job_id, ip_memory_service=get_ip_memory_service())
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "one_click_job_not_found", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "ip_context_invalid", "message": str(error)},
        ) from error


@app.post("/api/one-click/{job_id}/ip-snapshot/confirm")
def one_click_confirm_ip_snapshot(
    job_id: str, background_tasks: BackgroundTasks
) -> dict:
    try:
        job = confirm_ip_snapshot(job_id, ip_memory_service=get_ip_memory_service())
        if job.get("stage") == "IP_SNAPSHOT_FROZEN":
            background_tasks.add_task(run_one_click_job, job_id)
        return job
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "one_click_job_not_found", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "ip_snapshot_invalid", "message": str(error)},
        ) from error


@app.get("/api/viral-avatar")
def viral_avatar() -> dict:
    profile = viral_avatar_profile()
    latest = next(
        (
            job
            for job in list_one_click_jobs(limit=20)
            if job.get("initiated_by") == "viral_avatar"
        ),
        None,
    )
    profile["latest_job"] = latest
    return profile


@app.post("/api/viral-avatar/run")
def viral_avatar_run(body: ViralAvatarPayload, background_tasks: BackgroundTasks) -> dict:
    try:
        benchmark_text = choose_benchmark_text(body.text)
        job = prepare_one_click_job(
            benchmark_text,
            source_asset_id=body.source_asset_id,
            digital_human=body.digital_human,
            initiated_by="viral_avatar",
        )
        background_tasks.add_task(run_one_click_job, job["job_id"])
        job["avatar"] = viral_avatar_profile()
        return job
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/one-click-jobs")
def one_click_jobs(limit: int = 20) -> dict:
    return {"jobs": list_one_click_jobs(limit=limit)}


@app.get("/api/one-click/{job_id}")
def one_click_job(job_id: str) -> dict:
    try:
        return load_one_click_job(job_id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error



def _first_available_presentation_mode(candidate: dict[str, Any]) -> str:
    for option in candidate.get("presentation_modes") or []:
        if isinstance(option, dict) and option.get("available"):
            return str(option.get("mode") or "")
    return ""


def _form_option_contract(candidate: dict[str, Any]) -> dict[str, Any]:
    presentation_mode = _first_available_presentation_mode(candidate)
    fallback = str(candidate.get("fallback_plan") or "").strip()
    return {
        "form": candidate.get("form_type"),
        "form_id": candidate.get("form_id"),
        "form_version": candidate.get("form_version"),
        "display_name": candidate.get("display_name"),
        "summary": candidate.get("summary"),
        "recommended": bool(candidate.get("recommended")),
        "score": candidate.get("score"),
        "presentation_mode": presentation_mode,
        "presentation_modes": list(candidate.get("presentation_modes") or []),
        "conditions": list(candidate.get("applicable_when") or []),
        "applicable_conditions": list(candidate.get("applicable_when") or []),
        "not_applicable_conditions": list(candidate.get("not_applicable_when") or []),
        "required_assets": list(candidate.get("required_assets") or []),
        "missing_assets": list(candidate.get("missing_assets") or []),
        "authenticity_requirements": list(candidate.get("truth_requirements") or []),
        "authorization_requirements": list(candidate.get("authorization_requirements") or []),
        "authorization_risk": candidate.get("authorization_risk"),
        "estimated_cost": candidate.get("estimated_cost") or {},
        "estimated_duration_minutes": candidate.get("estimated_duration_minutes"),
        "preview_plan": candidate.get("preview_plan") or "",
        "fallback_event": {
            "event_id": f"fallback:{candidate.get('form_type') or candidate.get('form_id')}",
            "trigger": "required_asset_or_authorization_missing",
            "fallback_plan": fallback,
            "explicit": True,
        },
        "qa_profile": {
            "standard": list(candidate.get("qa_standard") or []),
            "risk_flags": list(candidate.get("risk_flags") or []),
            "blocking_issues": list(candidate.get("block_reasons") or []),
            "blocked": bool(candidate.get("blocked")),
        },
        "blocked": bool(candidate.get("blocked")),
        "block_reasons": list(candidate.get("block_reasons") or []),
    }


def _form_review_contract(job: dict[str, Any]) -> dict[str, Any]:
    selection = dict(job.get("form_selection") or {})
    rotation = dict(job.get("authority_rotation") or {})
    generation_id = str(
        job.get("authority_generation_id")
        or job.get("generation_id")
        or selection.get("generation_id")
        or rotation.get("new_generation_id")
        or ""
    )
    revalidation = dict(job.get("form_asset_revalidation") or {})
    revalidation_required = bool(
        revalidation.get("required")
        or job.get("state") == "awaiting_form_asset_revalidation"
        or job.get("stage") == "FORM_ASSET_REVALIDATION_REQUIRED"
    )
    return {
        "job_id": job.get("job_id"),
        "state": job.get("state"),
        "stage": job.get("stage"),
        "status_revision": job.get("status_revision"),
        "publish_allowed": False,
        "current_generation_id": generation_id or None,
        "generation_id": generation_id or None,
        "current_form": selection.get("form_type") or None,
        "current_presentation_mode": selection.get("presentation_mode") or None,
        "form_selection": selection or None,
        "options": [_form_option_contract(item) for item in list(job.get("form_candidates") or [])],
        "blocking": {
            "status": job.get("stage") or job.get("state"),
            "qa": list(job.get("blocking_issues") or []),
            "revalidation_required": revalidation_required,
        },
        "revalidation": {**revalidation, "required": revalidation_required},
        "rotation": rotation or None,
        "confirmation_required": revalidation_required or job.get("state") in {
            "awaiting_form_selection",
            "awaiting_form_asset_revalidation",
        },
    }


def _form_selection_from_confirmation(job: dict[str, Any], body: FormConfirmPayload) -> dict[str, Any]:
    candidates = [dict(item) for item in list(job.get("form_candidates") or [])]
    candidate = next(
        (
            item for item in candidates
            if body.form in {str(item.get("form_type") or ""), str(item.get("form_id") or "")}
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(
            status_code=422,
            detail={"code": "unknown_form_candidate", "message": "视频表现形式候选不存在"},
        )
    presentation_mode = body.presentation_mode or _first_available_presentation_mode(candidate)
    if not presentation_mode:
        raise HTTPException(
            status_code=422,
            detail={"code": "presentation_mode_not_allowed", "message": "候选形式没有可用呈现方式"},
        )
    cost = dict(candidate.get("estimated_cost") or {})
    ceiling = body.accepted_cost_ceiling
    if ceiling is None:
        ceiling = float(cost.get("amount") or 0)
    review = dict(job.get("content_review") or {})
    current_generation_id = str(
        job.get("authority_generation_id")
        or job.get("generation_id")
        or ""
    )
    if job.get("state") == "awaiting_form_asset_revalidation" and (
        not body.generation_id or body.generation_id != current_generation_id
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stale_authority_generation",
                "message": "权威 generation 已变化，请刷新后重新确认",
            },
        )
    if body.generation_id and current_generation_id and body.generation_id != current_generation_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stale_authority_generation",
                "message": "权威 generation 已变化，请刷新后重新确认",
            },
        )
    return {
        "form_id": candidate.get("form_id"),
        "form_type": candidate.get("form_type"),
        "form_version": candidate.get("form_version"),
        "presentation_mode": presentation_mode,
        "accepted_cost_ceiling": ceiling,
        "script_fingerprint": str(review.get("script_fingerprint") or ""),
        "content_revision": int(review.get("content_revision") or 0),
        "rationale": body.rationale,
        "expected_generation_id": body.generation_id,
    }


def _manifest_from_payload(payload: AuthorityManifestPayload) -> AuthorityManifest:
    return AuthorityManifest(
        ip_profile_version=payload.ip_profile_version,
        fact_asset_ids=tuple(payload.fact_asset_ids),
        authorization_refs=tuple(payload.authorization_refs),
        upstream_refs=tuple(payload.upstream_refs),
    )


@app.get("/api/one-click/{job_id}/form-options")
def one_click_form_options(job_id: str) -> dict:
    try:
        return _form_review_contract(read_authoritative_one_click_job(job_id))
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "authoritative_job_not_found", "message": str(error)},
        ) from error


@app.post("/api/one-click/{job_id}/form-options")
def one_click_form_options_post(job_id: str) -> dict:
    return one_click_form_options(job_id)


@app.get("/api/one-click/{job_id}/form-status")
def one_click_form_status(job_id: str) -> dict:
    try:
        return _form_review_contract(read_authoritative_one_click_job(job_id))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "authoritative_job_not_found", "message": str(error)},
        ) from error


@app.post("/api/one-click/{job_id}/form-confirm")
def one_click_form_confirm(job_id: str, body: FormConfirmPayload) -> dict:
    try:
        current = read_authoritative_one_click_job(job_id)
        selection = _form_selection_from_confirmation(current, body)
        job = select_form(
            job_id,
            selection,
            expected_revision=body.status_revision,
        )
        return _form_review_contract(job)
    except HTTPException:
        raise
    except StateConflictError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "stale_status_revision", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "authoritative_job_not_found", "message": str(error)},
        ) from error


_CONTINUE_MANUAL_GATES = {
    "awaiting_content_review": "content_review",
    "awaiting_form_selection": "form_selection",
    "awaiting_form_asset_revalidation": "form_asset_revalidation",
    "awaiting_style_selection": "style_selection",
    "awaiting_manual": "manual_handoff",
    "awaiting_final_review": "final_review",
    "render_repair_required": "render_repair",
    "failed_needs_action": "manual_recovery",
}


def _raise_continue_conflict(code: str, message: str, next_gate: str) -> None:
    raise HTTPException(
        status_code=409,
        detail={"code": code, "message": message, "next_gate": next_gate},
    )


@app.post("/api/one-click/{job_id}/continue-production")
def one_click_continue_production(
    job_id: str, body: ContinueProductionPayload, background_tasks: BackgroundTasks
) -> dict:
    try:
        job = read_authoritative_one_click_job(job_id)
        if int(job["status_revision"]) != body.status_revision:
            raise HTTPException(
                status_code=409,
                detail={"code": "stale_status_revision", "message": "任务状态版本已变化，请刷新后再继续"},
            )
        selection = dict(job.get("form_selection") or {})
        generation_id = str(
            job.get("authority_generation_id")
            or job.get("generation_id")
            or selection.get("generation_id")
            or ""
        )
        if not selection or not generation_id:
            _raise_continue_conflict(
                "form_confirmation_required",
                "请先确认当前视频表现形式",
                "form_selection",
            )
        revalidation = dict(job.get("form_asset_revalidation") or {})
        if revalidation.get("required") or job.get("state") == "awaiting_form_asset_revalidation":
            _raise_continue_conflict(
                "fresh_form_confirmation_required",
                "权威来源已轮换，请重新确认形式",
                "form_asset_revalidation",
            )
        if str(selection.get("generation_id") or "") != generation_id:
            _raise_continue_conflict(
                "fresh_form_confirmation_required",
                "当前形式确认不属于最新 generation，请重新确认",
                "form_asset_revalidation",
            )
        state = str(job.get("state") or "")
        if next_gate := _CONTINUE_MANUAL_GATES.get(state):
            _raise_continue_conflict(
                "human_gate_pending",
                "当前人工确认关卡尚未完成",
                next_gate,
            )
        if state not in {"queued", "running"}:
            _raise_continue_conflict(
                "production_not_continuable",
                "当前任务状态不能继续制作",
                str(job.get("stage") or state or "unknown"),
            )
        scheduled = state == "queued"
        if scheduled:
            background_tasks.add_task(run_one_click_job, job_id)
        response = _form_review_contract(job)
        response.update(
            {
                "continue_accepted": True,
                "consumed_generation_id": generation_id,
                "provider_call_started": False,
                "scheduled": scheduled,
            }
        )
        return response
    except HTTPException:
        raise
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "authoritative_job_not_found", "message": str(error)},
        ) from error


@app.post("/api/one-click/{job_id}/authority-rotation/review")
def one_click_authority_rotation_review(
    job_id: str, body: AuthorityRotationReviewPayload
) -> dict:
    try:
        job = rotate_one_click_authority(
            job_id,
            expected_revision=body.status_revision,
            change_kind=body.change_kind,
            manifest=_manifest_from_payload(body.manifest),
            reason=body.reason,
        )
        response = _form_review_contract(job)
        rotation = job.get("rotation_result") or job.get("authority_rotation") or {}
        response.update(
            {
                "committed": True,
                "confirmation_required": True,
                "rotation": rotation,
                "current_generation_id": dict(rotation).get("new_generation_id")
                or response.get("current_generation_id"),
                "generation_id": dict(rotation).get("new_generation_id")
                or response.get("generation_id"),
                "publish_allowed": False,
            }
        )
        response["blocking"] = {
            **dict(response.get("blocking") or {}),
            "status": job.get("stage") or dict(rotation).get("status"),
            "revalidation_required": True,
        }
        response["revalidation"] = {
            **dict(response.get("revalidation") or {}),
            "required": True,
            "status": job.get("stage") or dict(rotation).get("status"),
        }
        return response
    except StateConflictError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "stale_status_revision", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/one-click/{job_id}/style-options")
def one_click_style_options(job_id: str) -> dict:
    try:
        job = load_one_click_job(job_id)
        return {
            "job_id": job_id,
            "state": job.get("state"),
            "stage": job.get("stage"),
            "content_review": job.get("content_review"),
            "material_summary": job.get("material_summary"),
            "style_candidates": job.get("style_candidates") or [],
            "style_selection": job.get("style_selection"),
            "primary_renderer": "HyperFrames",
        }
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.put("/api/one-click/{job_id}/frozen-content")
def one_click_frozen_content(job_id: str, body: FrozenContentPayload) -> dict:
    try:
        previous = load_one_click_job(job_id, include_render=False)
        job = save_frozen_content(
            job_id,
            body.model_dump(exclude_none=True),
        )
        try:
            learning_result = record_content_edit_pattern(
                job_id,
                str((previous.get("copy") or {}).get("short_script") or ""),
                str((job.get("copy") or {}).get("short_script") or ""),
                ip_memory_learning=get_ip_memory_learning(),
            )
        except Exception as error:  # The frozen write is already durable.
            learning_result = {
                "learning_status": "pending",
                "learning_error": str(error),
            }
        job.update(learning_result)
        return job
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/learning/retry")
def one_click_learning_retry(job_id: str) -> dict:
    try:
        return drain_ip_memory_learning_outbox(
            job_id,
            ip_memory_learning=get_ip_memory_learning(),
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/content-confirm")
def one_click_content_confirm(job_id: str, body: ContentConfirmationPayload) -> dict:
    try:
        return confirm_frozen_content(
            job_id,
            expected_content_revision=body.expected_content_revision,
            expected_script_fingerprint=body.expected_script_fingerprint,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/retranscribe-benchmark")
def one_click_retranscribe_benchmark(job_id: str) -> dict:
    try:
        return retranscribe_benchmark_content(job_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/style-refresh")
def one_click_style_refresh(job_id: str) -> dict:
    try:
        return refresh_style_candidates(job_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/style-select")
def one_click_style_select(
    job_id: str, body: StyleSelectionPayload, background_tasks: BackgroundTasks
) -> dict:
    try:
        job = select_one_click_style(
            job_id,
            {
                "style_id": body.style_id,
                "parameters": body.parameters.model_dump(exclude_none=True),
            },
        )
        background_tasks.add_task(run_one_click_job, job_id)
        return job
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/style-rerender")
def one_click_style_rerender(job_id: str) -> dict:
    try:
        return prepare_style_rerender(job_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/one-click/{job_id}/style-preview/{style_id}")
def one_click_style_preview(job_id: str, style_id: str) -> FileResponse:
    try:
        job = load_one_click_job(job_id, include_render=False)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    candidate = next(
        (
            item
            for item in job.get("style_candidates") or []
            if item.get("style_id") == style_id
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(status_code=404, detail="风格预览不存在")
    path = Path(str(candidate.get("storyboard_path") or "")).resolve()
    expected_root = (ONE_CLICK_DIR / job_id / "style_previews").resolve()
    if not path.is_relative_to(expected_root) or not path.is_file():
        raise HTTPException(status_code=404, detail="风格预览文件不存在")
    return FileResponse(path, media_type="image/jpeg")


@app.post("/api/one-click/{job_id}/retry")
def one_click_job_retry(job_id: str, background_tasks: BackgroundTasks) -> dict:
    try:
        job = prepare_one_click_retry(job_id)
        background_tasks.add_task(run_one_click_job, job_id)
        return job
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/speech-review")
def one_click_speech_review(
    job_id: str,
    body: SpeechReviewPayload,
    background_tasks: BackgroundTasks,
) -> dict:
    try:
        job = prepare_speech_review_decision(
            job_id,
            decision=body.decision,
            note=body.note,
        )
        if body.decision == "approve":
            background_tasks.add_task(run_one_click_job, job_id)
        return job
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/one-click/{job_id}/heygen-web-import")
async def one_click_job_heygen_web_import(
    job_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
) -> dict:
    try:
        job = prepare_heygen_web_import(job_id, file.filename or "", file.file)
        background_tasks.add_task(run_one_click_job, job_id)
        return job
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/foundation/import-link")
def foundation_import_link(body: LinkImportPayload, background_tasks: BackgroundTasks) -> dict:
    try:
        job, should_start = prepare_import_job(
            body.text, rights_confirmed=body.rights_confirmed
        )
        if should_start:
            background_tasks.add_task(run_import_job, job["job_id"])
        return job
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/import-jobs")
def import_jobs(limit: int = 20) -> dict:
    return {"jobs": list_import_jobs(limit=limit)}


@app.get("/api/import-jobs/{job_id}")
def import_job(job_id: str) -> dict:
    try:
        return load_import_job(job_id)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/import-jobs/{job_id}/retry")
def retry_import_job(job_id: str, background_tasks: BackgroundTasks) -> dict:
    try:
        job, should_start = prepare_retry(job_id)
        if should_start:
            background_tasks.add_task(run_import_job, job_id)
        return job
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/foundation/analyze")
def foundation_analyze(body: AccountAnalysisPayload) -> dict:
    return analyze_account(body.model_dump())


@app.post("/api/foundation/scripts")
def foundation_scripts(body: ScriptGenerationPayload) -> dict:
    try:
        scripts = generate_scripts(body.model_dump(), load_brand_profile())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"scripts": scripts}


@app.post("/api/assets")
async def upload_asset(
    file: UploadFile = File(...),
    title: str = Form(""),
    tags: str = Form(""),
    rights_confirmed: bool = Form(False),
) -> dict:
    suffix = Path(file.filename or "asset").suffix.lower()
    try:
        kind = kind_from_suffix(suffix)
        asset_id, destination, size = persist_stream(file.file, suffix)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return register_asset(
        {
            "asset_id": asset_id,
            "title": title.strip() or file.filename or asset_id,
            "kind": kind,
            "path": destination,
            "source_type": "upload",
            "tags": [item.strip() for item in tags.split(",") if item.strip()],
            "rights_confirmed": rights_confirmed,
            "size": size,
        }
    )


@app.get("/api/assets/{asset_id}/file")
def asset_file(asset_id: str) -> FileResponse:
    asset = get_asset(asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="素材不存在")
    try:
        path = resolve_contained_file(ASSETS_DIR, Path(str(asset["path"])))
    except HTTPException:
        raise HTTPException(status_code=404, detail="素材文件已丢失") from None
    return FileResponse(path, filename=path.name)


@app.get("/api/jobs")
def jobs() -> list[dict]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    for directory in sorted(JOBS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not directory.is_dir():
            continue
        status_path = directory / "status.json"
        status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
        results.append({"job_id": directory.name, **status})
    return results


@app.post("/api/jobs")
async def create_job(
    background_tasks: BackgroundTasks,
    video: UploadFile | None = File(None),
    source_asset_id: str = Form(""),
    title: str = Form(...),
    hook: str = Form(...),
    content_line: str = Form("education"),
    objective: str = Form("认知"),
    script_id: str = Form(""),
    script_body: str = Form(""),
    benchmark_asset_id: str = Form(""),
    rebuild_hook: bool = Form(False),
    bgm_asset_id: str = Form(""),
    bgm_volume: float = Form(0.08),
    bgm_ducking: bool = Form(True),
) -> dict:
    if content_line not in {"education", "business"}:
        raise HTTPException(status_code=400, detail="content_line 必须是 education 或 business")
    if bool(video and video.filename) == bool(source_asset_id.strip()):
        raise HTTPException(status_code=400, detail="请上传原片或从素材库选择一项")
    job_dir = create_job_dir()
    source_url: str | None = None
    source_name: str | None = None
    if source_asset_id.strip():
        source_asset = get_asset(source_asset_id.strip())
        if not source_asset:
            raise HTTPException(status_code=404, detail="原片素材不存在")
        if source_asset["kind"] != "video":
            raise HTTPException(status_code=400, detail="剪辑原片必须是视频")
        if not source_asset.get("rights_confirmed"):
            raise HTTPException(status_code=409, detail="该素材仅用于对标分析，未确认剪辑授权")
        source_path = Path(source_asset["path"])
        if not source_path.exists():
            raise HTTPException(status_code=404, detail="原片素材文件已丢失")
        suffix = source_path.suffix.lower()
        source = job_dir / f"upload{suffix}"
        shutil.copy2(source_path, source)
        source_url = source_asset.get("source_url")
        source_name = source_asset.get("title")
    else:
        assert video is not None
        suffix = Path(video.filename or "source.mp4").suffix.lower()
        if suffix not in {".mp4", ".mov", ".m4v", ".webm"}:
            raise HTTPException(status_code=400, detail="仅支持 MP4、MOV、M4V、WEBM")
        source = job_dir / f"upload{suffix}"
        with source.open("wb") as output:
            shutil.copyfileobj(video.file, output)
        source_name = video.filename

    benchmark_path: str | None = None
    benchmark_title: str | None = None
    benchmark_url: str | None = None
    if benchmark_asset_id.strip():
        benchmark_asset = get_asset(benchmark_asset_id.strip())
        if not benchmark_asset:
            raise HTTPException(status_code=404, detail="对标素材不存在")
        if benchmark_asset["kind"] != "video":
            raise HTTPException(status_code=400, detail="对标素材必须是视频")
        benchmark_source = Path(benchmark_asset["path"])
        if not benchmark_source.exists():
            raise HTTPException(status_code=404, detail="对标视频文件已丢失")
        benchmark_path = str(benchmark_source)
        benchmark_title = benchmark_asset.get("title")
        benchmark_url = benchmark_asset.get("source_url")
    elif rebuild_hook:
        raise HTTPException(status_code=400, detail="启用爆款开头重构前，请先选择一条对标视频")

    bgm_path: str | None = None
    if bgm_asset_id.strip():
        bgm_asset = get_asset(bgm_asset_id.strip())
        if not bgm_asset:
            raise HTTPException(status_code=404, detail="BGM 素材不存在")
        if bgm_asset["kind"] != "audio":
            raise HTTPException(status_code=400, detail="BGM 必须是音频素材")
        if not bgm_asset.get("rights_confirmed"):
            raise HTTPException(status_code=409, detail="BGM 未确认版权或使用授权")
        bgm_source = Path(bgm_asset["path"])
        if not bgm_source.exists():
            raise HTTPException(status_code=404, detail="BGM 文件已丢失")
        bgm_copy = job_dir / f"bgm{bgm_source.suffix.lower()}"
        shutil.copy2(bgm_source, bgm_copy)
        bgm_path = str(bgm_copy)

    spec = JobSpec(
        title=title.strip(),
        hook=hook.strip(),
        content_line=content_line,
        objective=objective.strip(),
        source_name=source_name,
        source_url=source_url,
        script_id=script_id.strip() or None,
        script_body=script_body.strip() or None,
        benchmark_asset_id=benchmark_asset_id.strip() or None,
        benchmark_title=benchmark_title,
        benchmark_url=benchmark_url,
        benchmark_path=benchmark_path,
        rebuild_hook=rebuild_hook,
        bgm_path=bgm_path,
        bgm_asset_id=bgm_asset_id.strip() or None,
        bgm_volume=max(0.0, min(0.35, bgm_volume)),
        bgm_ducking=bgm_ducking,
    )
    (job_dir / "spec.json").write_text(json.dumps(spec.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
    background_tasks.add_task(process_video, source, spec, job_dir)
    return {"job_id": job_dir.name, "status": "queued"}


@app.get("/api/jobs/{job_id}")
def job(job_id: str) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    payload: dict = {"job_id": job_id}
    for name in [
        "status",
        "spec",
        "result",
        "qa_report",
        "publish_pack",
        "timeline",
        "benchmark_analysis",
        "benchmark_deep_analysis",
        "edit_decisions",
        "one_click_package",
        "approvals",
        "metrics",
        "metrics_tracking",
        "next_video_analysis",
        "publish_status",
        "multi_publish_status",
        "cover_manifest",
        "ip_video_plan",
        "edl",
        "source_manifest",
        "self_eval",
        "jianying_export",
    ]:
        path = job_dir / f"{name}.json"
        if path.exists():
            payload[name] = json.loads(path.read_text(encoding="utf-8"))
    approvals = payload.get("approvals", {"script": False, "video": False, "platform": False})
    payload["approvals"] = approvals
    payload["publish_ready"] = all(approvals.get(key, False) for key in ("script", "video", "platform"))
    payload["published_platforms"] = succeeded_publish_platforms(job_dir)
    platform_accounts = public_account_state(
        load_account_state(), SAU_ROOT, sau_available()
    )
    capability = publish_capability()
    default_account = next(iter(platform_accounts["accounts"].values()), {})
    payload["publish_capability"] = {
        **capability,
        "account_cookie_present": account_cookie(str(default_account.get("account") or "local-account")).exists() if sau_available() else False,
        "enabled_count": platform_accounts["enabled_count"],
        "ready_count": platform_accounts["ready_count"],
        "message": (
            f"全网发布组件已就绪：{platform_accounts['ready_count']}/{platform_accounts['enabled_count']} 个启用账号通过预检"
            if capability["enabled"]
            else capability["message"]
        ),
    }
    return payload


@app.post("/api/jobs/{job_id}/cover")
def choose_job_cover(job_id: str, body: CoverSelectionPayload) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return select_viral_cover(job_dir, body.filename)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/jobs/{job_id}/approvals")
def approve(job_id: str, body: ApprovalPayload) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    path = job_dir / "approvals.json"
    with APPROVAL_LOCK:
        approvals = {"script": False, "video": False, "platform": False}
        if path.exists():
            approvals.update(json.loads(path.read_text(encoding="utf-8")))
        approvals[body.gate] = body.approved
        approvals["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        path.write_text(json.dumps(approvals, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"approvals": approvals, "publish_ready": all(approvals[key] for key in ("script", "video", "platform"))}


@app.get("/api/platforms/accounts")
def platform_accounts() -> dict:
    result = public_account_state(load_account_state(), SAU_ROOT, sau_available())
    result["supervisor"] = account_supervisor_status()
    result["publisher"] = publish_capability()
    return result


@app.post("/api/platforms/accounts")
def save_platform_accounts(body: PlatformAccountsPayload) -> dict:
    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        for platform, incoming in body.accounts.items():
            try:
                validate_platform(platform)
                account = validate_account_alias(incoming.account)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            current = state["accounts"][platform]
            if current["account"] != account:
                current["valid"] = None
                current["last_checked"] = ""
                current["status_message"] = "账号别名已变更，请重新登录检查"
                current["login_state"] = "idle"
                current["login_started_at"] = ""
                current["login_finished_at"] = ""
            current["account"] = account
            current["enabled"] = incoming.enabled
            current["session_monitor_enabled"] = incoming.session_monitor_enabled
            current["auto_recover"] = (
                incoming.auto_recover and incoming.session_monitor_enabled
            )
            current["settings"].update(incoming.settings)
        try:
            saved = save_account_state(state)
        except (ValueError, TypeError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
    result = public_account_state(saved, SAU_ROOT, sau_available())
    result["supervisor"] = account_supervisor_status()
    return result


@app.post("/api/platforms/{platform}/login")
def login_platform(platform: str, body: AccountPayload) -> dict:
    require_publishing()
    try:
        platform = validate_platform(platform)
        account = validate_account_alias(body.account)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    outcome = start_platform_login_task(platform, account)
    hint = "终端登录窗口已打开，请按提示扫码" if platform == "bilibili" else "登录窗口已打开；扫码并在手机确认后，工作台会自动检测"
    return {
        "started": outcome["started"],
        "already_running": outcome["already_running"],
        "platform": platform,
        "message": (
            f"{PLATFORMS[platform]['name']}登录流程已经在运行"
            if outcome["already_running"]
            else f"{PLATFORMS[platform]['name']}：{hint}"
        ),
    }


@app.post("/api/platforms/{platform}/check")
def check_platform(platform: str, body: AccountPayload) -> dict:
    require_publishing()
    try:
        platform = validate_platform(platform)
        account = validate_account_alias(body.account)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    result = check_platform_account(sau_command(), SAU_ROOT, platform, account)
    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        state["accounts"][platform]["account"] = account
        saved = save_account_state(apply_check_result(state, result))
    result["account_state"] = public_account_state(
        saved, SAU_ROOT, sau_available()
    )["accounts"][platform]
    return result


@app.post("/api/platforms/check-all")
def check_all_platforms() -> dict:
    require_publishing()
    state = load_account_state()
    enabled = [item for item in state["accounts"].values() if item["enabled"]]
    if not enabled:
        raise HTTPException(status_code=409, detail="请至少启用一个平台")
    results = check_enabled_accounts(sau_command(), SAU_ROOT, state)
    with ACCOUNT_STATE_LOCK:
        state = load_account_state()
        for result in results:
            state = apply_check_result(state, result)
        saved = save_account_state(state)
    public = public_account_state(saved, SAU_ROOT, sau_available())
    public["supervisor"] = account_supervisor_status()
    return {
        "results": results,
        "ready": public["ready_count"] == public["enabled_count"],
        "accounts": public,
    }


@app.get("/api/platforms/preflight")
def platform_preflight() -> dict:
    state = public_account_state(load_account_state(), SAU_ROOT, sau_available())
    capability = publish_capability()
    if not capability["enabled"]:
        return {
            "ready": False,
            "enabled_count": state["enabled_count"],
            "ready_count": state["ready_count"],
            "targets": [],
            "blockers": [capability["message"]],
            "publisher": capability,
            "supervisor": account_supervisor_status(),
        }
    enabled = [item for item in state["accounts"].values() if item["enabled"]]
    blockers = [
        f"{item['name']}：{item['session_health_message'] if item['stale'] else item['status_message']}"
        for item in enabled
        if item["valid"] is not True or not item["cookie_present"] or item["stale"]
    ]
    return {
        "ready": bool(enabled) and not blockers and sau_available(),
        "enabled_count": len(enabled),
        "ready_count": state["ready_count"],
        "targets": [item["platform"] for item in enabled],
        "blockers": blockers,
        "publisher": capability,
        "supervisor": account_supervisor_status(),
    }


@app.post("/api/publish/login")
def login_douyin(body: AccountPayload) -> dict:
    require_publishing()
    account_cookie(body.account)
    subprocess.Popen(
        [sau_command(), "douyin", "login", "--account", body.account, "--headed", "--debug"],
        cwd=SAU_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"started": True, "message": "登录窗口已打开，请扫码确认"}


@app.post("/api/publish/check")
def check_douyin(body: AccountPayload) -> dict:
    require_publishing()
    account_cookie(body.account)
    result = subprocess.run(
        [sau_command(), "douyin", "check", "--account", body.account],
        cwd=SAU_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
        check=False,
    )
    return {
        "valid": result.returncode == 0,
        "message": "抖音账号登录有效" if result.returncode == 0 else "账号未登录或登录已失效",
        "output": result.stdout[-2000:],
    }


@app.post("/api/jobs/{job_id}/publish")
def publish_job(job_id: str, background_tasks: BackgroundTasks, body: AccountPayload) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    require_publishing()
    approvals_path = job_dir / "approvals.json"
    approvals = json.loads(approvals_path.read_text(encoding="utf-8")) if approvals_path.exists() else {}
    if not all(approvals.get(key, False) for key in ("script", "video", "platform")):
        raise HTTPException(status_code=409, detail="请先完成文案、成片、平台信息三道确认")
    if "douyin" in succeeded_publish_platforms(job_dir):
        raise HTTPException(status_code=409, detail="抖音已发布成功，无需重复提交")
    if not account_cookie(body.account).exists():
        raise HTTPException(status_code=409, detail="请先完成抖音扫码登录")
    status_path = job_dir / "publish_status.json"
    if status_path.exists():
        status = json.loads(status_path.read_text(encoding="utf-8"))
        if status.get("state") == "running":
            raise HTTPException(status_code=409, detail="当前发布任务正在执行")
    background_tasks.add_task(run_publish, job_dir, body.account)
    write_publish_status(job_dir, {"state": "queued", "account": body.account, "message": "发布任务已排队"})
    return {"queued": True, "message": "已进入抖音上传队列"}


@app.post("/api/jobs/{job_id}/publish-multi")
def publish_job_multi(
    job_id: str, background_tasks: BackgroundTasks, body: MultiPublishPayload
) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    require_publishing()
    if not (job_dir / "final.mp4").is_file() or not (job_dir / "publish_pack.json").is_file():
        raise HTTPException(status_code=409, detail="成片或发布包尚未生成")
    approvals_path = job_dir / "approvals.json"
    approvals = json.loads(approvals_path.read_text(encoding="utf-8")) if approvals_path.exists() else {}
    if not all(approvals.get(key, False) for key in ("script", "video", "platform")):
        raise HTTPException(status_code=409, detail="请先完成文案、成片、平台信息三道确认")

    state = public_account_state(load_account_state(), SAU_ROOT, sau_available())
    enabled = {
        platform: item
        for platform, item in state["accounts"].items()
        if item["enabled"]
    }
    try:
        requested = body.targets or list(enabled)
        targets = validate_manual_publish_targets(requested, body.confirmed_targets)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if not targets:
        raise HTTPException(status_code=409, detail="请先在账号管理中启用至少一个平台")
    disabled = [PLATFORMS[item]["name"] for item in targets if item not in enabled]
    if disabled:
        raise HTTPException(status_code=409, detail=f"以下平台尚未启用：{'、'.join(disabled)}")
    blockers = [
        f"{item['name']}尚未通过登录预检"
        for platform, item in enabled.items()
        if platform in targets
        and (item["valid"] is not True or not item["cookie_present"] or item["stale"])
    ]
    if blockers:
        raise HTTPException(status_code=409, detail="；".join(blockers))

    published = succeeded_publish_platforms(job_dir)
    skipped = [platform for platform in targets if platform in published]
    targets = [platform for platform in targets if platform not in published]
    if not targets:
        names = "、".join(PLATFORMS[item]["name"] for item in skipped)
        raise HTTPException(status_code=409, detail=f"已发布成功，无需重复提交：{names}")

    status_path = job_dir / "multi_publish_status.json"
    if status_path.exists():
        status = json.loads(status_path.read_text(encoding="utf-8"))
        if status.get("state") in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="当前全网发布任务正在执行")

    (job_dir / "publish_confirmation.json").write_text(
        json.dumps(
            {
                "confirmed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "confirmed_targets": targets,
                "manual_confirmation": True,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    account_snapshot = {
        platform: {
            "account": enabled[platform]["account"],
            "settings": enabled[platform]["settings"],
        }
        for platform in targets
    }
    queued_status = {
        "state": "queued",
        "message": f"已进入全网发布队列：{len(targets)} 个平台",
        "targets": targets,
        "platforms": {
            platform: {
                "state": "queued",
                "name": PLATFORMS[platform]["name"],
                "account": account_snapshot[platform]["account"],
                "message": "等待上传",
            }
            for platform in targets
        },
    }
    write_multi_publish_status(job_dir, queued_status)
    background_tasks.add_task(run_multi_publish, job_dir, targets, account_snapshot)
    return {
        "queued": True,
        "targets": targets,
        "skipped": skipped,
        "message": f"已进入全网发布队列：{len(targets)} 个平台",
    }


@app.post("/api/jobs/{job_id}/metrics")
def save_metrics(job_id: str, body: MetricsPayload) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    payload: dict[str, Any] = body.model_dump()
    payload["collected_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    interaction_filled = any(
        value.strip() for value in (body.likes, body.comments, body.saves, body.shares)
    )
    payload["architecture_decision_ready"] = bool(
        body.play.strip()
        and body.watch.strip()
        and interaction_filled
        and body.messages.strip()
        and body.qualified_parent_leads.strip()
        and body.p0_intent.strip()
    )
    (job_dir / "metrics.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    spec_path = job_dir / "spec.json"
    publish_pack_path = job_dir / "publish_pack.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8")) if spec_path.exists() else {}
    publish_pack = (
        json.loads(publish_pack_path.read_text(encoding="utf-8"))
        if publish_pack_path.exists()
        else {}
    )
    analysis = analyze_video_metrics(
        payload,
        title=str(publish_pack.get("title") or spec.get("title") or ""),
        hook=str(spec.get("hook") or ""),
        platform_analysis=load_job_platform_analysis(job_dir),
    )
    (job_dir / "next_video_analysis.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    payload["next_video_analysis"] = analysis
    return payload


@app.post("/api/jobs/{source_job_id}/next-video/create")
def create_data_driven_next_video(
    source_job_id: str, body: NextVideoProductionPayload
) -> dict:
    source_dir = resolve_job_directory(source_job_id)
    if not source_dir.exists():
        raise HTTPException(status_code=404, detail="源任务不存在")
    account = dict(load_state().get("account") or {})
    try:
        return prepare_data_driven_next_job(
            source_job_id,
            source_dir=source_dir,
            account=account,
            digital_human_mode=body.digital_human_mode,
            ip_id=body.ip_id,
            content_lane_id=body.content_lane_id,
            requested_profile_version=body.requested_profile_version,
            profile_snapshot_id=body.profile_snapshot_id,
        )
    except ValueError as error:
        message = str(error)
        status_code = 409 if "核心数据" in message else 422
        raise HTTPException(status_code=status_code, detail=message) from error


@app.post("/api/jobs/{job_id}/metrics/collect")
def collect_metrics(job_id: str, platform: str | None = None) -> dict:
    job_dir = resolve_job_directory(job_id)
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    if platform is not None and platform not in {"douyin", "xiaohongshu", "tencent"}:
        raise HTTPException(status_code=400, detail="该平台尚不支持自动同步")
    try:
        result = collect_job_platform_metrics(
            job_dir, targets=[platform] if platform else None
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {
        "collected": True,
        "metrics": (
            json.loads((job_dir / "metrics.json").read_text(encoding="utf-8"))
            if (job_dir / "metrics.json").exists()
            else {}
        ),
        "metrics_tracking": result["tracking"],
        "next_video_analysis": result["analysis"],
        "errors": result["errors"],
    }


@app.get("/api/jobs/{job_id}/files/{filename}")
def job_file(job_id: str, filename: str) -> FileResponse:
    allowed = {
        "final.mp4",
        "cover.jpg",
        "cover-01.jpg",
        "cover-02.jpg",
        "cover-03.jpg",
        "cover-vertical.jpg",
        "cover-vertical-01.jpg",
        "cover-vertical-02.jpg",
        "cover-vertical-03.jpg",
        "enhanced-frame.jpg",
        "cover-landscape.jpg",
        "cover_manifest.json",
        "publish_pack.md",
        "qa_report.json",
        "digital_human_pack.json",
        "digital_human_plan.json",
        "digital-human-final.mp4",
        "digital-human-raw.mp4",
        "static_visual_materials.json",
        "visual_materials.json",
        "transcript.json",
        "timeline.json",
        "benchmark_analysis.json",
        "benchmark_deep_analysis.json",
        "edit_decisions.json",
        "one_click_package.json",
    }
    if filename not in allowed:
        raise HTTPException(status_code=403, detail="文件不允许访问")
    job_dir = resolve_job_directory(job_id)
    path = resolve_contained_file(job_dir, job_dir / filename)
    return FileResponse(path)
