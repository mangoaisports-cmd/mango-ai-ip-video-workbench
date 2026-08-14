"""Pure failure classification and bounded recovery policy for one-click jobs.

This module deliberately has no project-state or provider dependencies. It only
turns an observed failure into a deterministic, safe decision for the worker.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any


RECOVERY_DELAYS = (3, 10)
MAX_TECHNICAL_DETAIL = 240


_SOLUTIONS: dict[str, dict[str, Any]] = {
    "resume_import_download": {
        "id": "resume_import_download",
        "label": "恢复临时导入",
        "description": "复用临时导入目录和已有下载进度，重新检查并继续导入。",
        "resume_stage": "import",
        "required_artifacts": ["import_staging"],
        "validation_id": "validate_import_resume_inputs",
        "forbidden": ["digital_human", "publish"],
    },
    "resume_local_analysis": {
        "id": "resume_local_analysis",
        "label": "恢复本地分析",
        "description": "保留已下载的对标素材，从转写或分析阶段继续。",
        "resume_stage": "transcribe_benchmark",
        "required_artifacts": ["benchmark_source"],
        "validation_id": "validate_local_analysis_resume_inputs",
        "forbidden": ["digital_human", "publish"],
    },
    "resume_speech_verification": {
        "id": "resume_speech_verification",
        "label": "恢复语音核验",
        "description": "复用已生成的数字人原片，只重新核验冻结稿与实际语音。",
        "resume_stage": "verify_speech",
        "required_artifacts": ["digital-human-raw.mp4", "approved_script_fingerprint"],
        "validation_id": "validate_speech_resume_inputs",
        "forbidden": ["digital_human", "publish"],
    },
    "resume_hyperframes_render": {
        "id": "resume_hyperframes_render",
        "label": "恢复 HyperFrames 渲染",
        "description": "复用数字人原片、冻结稿和已通过的语音核验，从制作规划继续。",
        "resume_stage": "hyperframes_plan",
        "required_artifacts": [
            "digital-human-raw.mp4",
            "speech_verification.json",
            "approved_script_fingerprint",
            "style_selection.json",
        ],
        "validation_id": "validate_hyperframes_resume_inputs",
        "forbidden": ["digital_human", "publish"],
    },
    "restart_workbench_resume_checkpoint": {
        "id": "restart_workbench_resume_checkpoint",
        "label": "重启工作台并恢复断点",
        "description": "工作台恢复后先校验安全产物，再从最近已验证断点继续。",
        "resume_stage": "checkpoint_validation",
        "required_artifacts": ["task_state.json"],
        "validation_id": "validate_safe_checkpoint",
        "forbidden": ["provider_resubmit", "publish"],
    },
    "wait_for_heygen_web_import": {
        "id": "wait_for_heygen_web_import",
        "label": "等待 HeyGen 网页成片导入",
        "description": "保留网页订阅人工交接状态，等待用户导入成片。",
        "resume_stage": "heygen_web_manual",
        "required_artifacts": ["approved_script_fingerprint", "style_selection.json"],
        "validation_id": "validate_manual_web_handoff",
        "forbidden": ["provider_api", "publish"],
    },
    "manual_credit_or_web": {
        "id": "manual_credit_or_web",
        "label": "人工处理额度",
        "description": "检查 API 钱包额度，或由用户明确切换到已登录的网页订阅流程。",
        "resume_stage": "digital_human",
        "required_artifacts": [],
        "validation_id": "manual_credit_resolution_required",
        "forbidden": ["automatic_provider_retry", "publish"],
    },
    "verify_provider_identity": {
        "id": "verify_provider_identity",
        "label": "人工核验数字人身份",
        "description": "按不可变 provider ID 和本地指纹重新核验 Avatar 与 Voice。",
        "resume_stage": "digital_human",
        "required_artifacts": ["provider_asset_registry"],
        "validation_id": "validate_provider_identity",
        "forbidden": ["name_guessing", "automatic_provider_retry", "publish"],
    },
    "inspect_provider_task": {
        "id": "inspect_provider_task",
        "label": "人工确认 Provider 任务",
        "description": "确认 Provider 任务 ID、状态和是否已扣费后再决定下一步。",
        "resume_stage": "digital_human",
        "required_artifacts": ["provider_submission_id"],
        "validation_id": "validate_provider_submission_state",
        "forbidden": ["automatic_provider_retry", "publish"],
    },
    "manual_content_review": {
        "id": "manual_content_review",
        "label": "人工复核冻结稿与语音",
        "description": "修正并重新冻结文案，确认实际语音没有替换或漏读。",
        "resume_stage": "audit",
        "required_artifacts": ["approved_script_fingerprint", "speech_verification.json"],
        "validation_id": "manual_content_approval_required",
        "forbidden": ["subtitle_from_unapproved_asr", "publish"],
    },
    "manual_qa_review": {
        "id": "manual_qa_review",
        "label": "人工复核成片 QA",
        "description": "查看黑帧、字幕安全区、音频或画面语义问题后再重新渲染。",
        "resume_stage": "hyperframes_qa",
        "required_artifacts": ["qa_report.json", "hyperframes_project_manifest.json"],
        "validation_id": "manual_qa_approval_required",
        "forbidden": ["automatic_delivery", "publish"],
    },
    "hold_style_selection": {
        "id": "hold_style_selection",
        "label": "等待选择制作风格",
        "description": "保持 STYLE_SELECTION_REQUIRED，不能绕过用户确认进入高成本制作。",
        "resume_stage": "STYLE_SELECTION_REQUIRED",
        "required_artifacts": ["approved_script_fingerprint", "style_candidates.json"],
        "validation_id": "manual_style_selection_required",
        "forbidden": ["digital_human", "final_render", "publish"],
    },
    "hold_content_review": {
        "id": "hold_content_review",
        "label": "等待确认内容冻结",
        "description": "保持 CONTENT_REVIEW_REQUIRED，不能绕过用户确认进入风格选择。",
        "resume_stage": "CONTENT_REVIEW_REQUIRED",
        "required_artifacts": ["content_review.json"],
        "validation_id": "manual_content_review_required",
        "forbidden": ["digital_human", "final_render", "publish"],
    },
    "manual_inspection": {
        "id": "manual_inspection",
        "label": "人工排查未知错误",
        "description": "保留原始错误和当前阶段，确认原因后再从安全断点继续。",
        "resume_stage": "manual_review",
        "required_artifacts": [],
        "validation_id": "manual_failure_inspection_required",
        "forbidden": ["blind_retry", "publish"],
    },
    "restore_source_or_artifact": {
        "id": "restore_source_or_artifact",
        "label": "人工恢复缺失素材",
        "description": "恢复并核验原始素材或授权副本，禁止用历史成片冒充输入。",
        "resume_stage": "import",
        "required_artifacts": ["source_media"],
        "validation_id": "validate_restored_source",
        "forbidden": ["old_video_substitution", "publish"],
    },
    "resolve_material_authorization": {
        "id": "resolve_material_authorization",
        "label": "人工补充素材授权",
        "description": "补充可验证的素材来源、使用权和授权凭证后再继续。",
        "resume_stage": "material_analysis",
        "required_artifacts": ["material_authorization_manifest"],
        "validation_id": "validate_material_authorization",
        "forbidden": ["unlicensed_material", "automatic_render", "publish"],
    },
}


def recovery_delay(attempt: int) -> int | None:
    """Return the bounded delay before an automatic repair attempt."""

    return RECOVERY_DELAYS[attempt - 1] if 1 <= attempt <= len(RECOVERY_DELAYS) else None


def _solution(solution_id: str) -> dict[str, Any]:
    return deepcopy(_SOLUTIONS[solution_id])


def _decision(
    category: str,
    recoverable: bool,
    solution_id: str,
    paid_call_risk: str,
    root_cause: str,
    shortest_action: str,
    failed_stage: str,
    provider_submission_id: str,
) -> dict[str, Any]:
    return {
        "category": category,
        "failed_stage": failed_stage,
        "root_cause": root_cause,
        "recoverable": recoverable,
        "auto_retry_allowed": recoverable,
        "matched_solution": _solution(solution_id),
        "paid_call_risk": paid_call_risk,
        "shortest_action": shortest_action,
        "provider_submission_id_present": bool(provider_submission_id.strip()),
    }


def _contains(text: str, *tokens: str) -> bool:
    return any(token in text for token in tokens)


def classify_failure(
    error_text: str,
    failed_stage: str,
    digital_human_mode: str,
    provider_submission_id: str = "",
) -> dict[str, Any]:
    """Classify one failure using an ordered, deterministic safety policy.

    Human gates and paid-provider uncertainty are intentionally evaluated before
    generic network tokens. This prevents a provider timeout from becoming an
    unsafe second paid submission.
    """

    raw_error = str(error_text or "")
    lowered = raw_error.lower()
    stage = str(failed_stage or "").strip()
    mode = str(digital_human_mode or "").strip().lower()
    stage_lower = stage.lower()
    provider_id = str(provider_submission_id or "")

    # Explicit human gates always win over generic process or network wording.
    if stage == "CONTENT_REVIEW_REQUIRED" or _contains(
        lowered,
        "content review required",
        "awaiting_content_review",
        "awaiting content review",
        "内容确认",
        "确认冻结",
    ):
        return _decision(
            "human_gate",
            False,
            "hold_content_review",
            "none",
            "完整逐字稿、赛道方向或新口播稿尚未由用户确认冻结。",
            "检查完整逐字稿、赛道方向和新口播稿后确认冻结",
            stage,
            provider_id,
        )

    if stage == "STYLE_SELECTION_REQUIRED" or _contains(
        lowered, "style selection required", "选择风格", "风格尚未确认", "awaiting_style_selection"
    ):
        return _decision(
            "human_gate",
            False,
            "hold_style_selection",
            "none",
            "制作风格尚未由用户确认。",
            "请先选择并确认制作风格，系统才会进入数字人或最终渲染。",
            stage,
            provider_id,
        )

    if (
        stage_lower == "heygen_web_manual"
        or (stage_lower == "digital_human" and mode == "heygen_web_manual")
        or _contains(
        lowered, "awaiting_manual", "awaiting manual", "等待网页成片", "manual heygen web"
        )
    ):
        return _decision(
            "human_gate",
            False,
            "wait_for_heygen_web_import",
            "none",
            "当前是 HeyGen 网页订阅人工交接，不应自动操作账号。",
            "请在 HeyGen 网页完成生成并把成片导入当前任务。",
            stage,
            provider_id,
        )

    if stage_lower.startswith("hyperframes_qa") or _contains(
        lowered, "qa hard failure", "qa 硬失败", "黑帧", "black frame", "safe area", "安全区"
    ):
        return _decision(
            "human_gate",
            False,
            "manual_qa_review",
            "none",
            "成片 QA 存在硬失败，不能自动标记为可交付。",
            "请查看 QA 报告，修正画面、字幕或音频问题后从 QA 断点重做。",
            stage,
            provider_id,
        )

    if _contains(
        lowered,
        "frozen_script",
        "approved text",
        "speech does not match",
        "语音不一致",
        "冻结稿不一致",
        "冻结文案与实际语音",
    ):
        return _decision(
            "content_mismatch",
            False,
            "manual_content_review",
            "none",
            "实际语音与已冻结文案不一致，字幕不能直接采用未批准文本。",
            "请修改或重新冻结文案，并重新进行语音核验。",
            stage,
            provider_id,
        )

    if _contains(
        lowered,
        "material authorization missing",
        "asset authorization missing",
        "copyright proof missing",
        "license evidence missing",
        "licensed image proof unavailable",
        "素材授权缺失",
        "素材授权不足",
        "版权凭证缺失",
        "授权凭证缺失",
        "使用权不足",
    ):
        return _decision(
            "human_gate",
            False,
            "resolve_material_authorization",
            "none",
            "素材来源、版权或使用授权无法验证。",
            "请提供并确认可使用的授权素材或授权凭证，再从素材分析关卡继续。",
            stage,
            provider_id,
        )

    # Provider credit and identity failures are explicit and never retried.
    if _contains(lowered, "insufficient_credit", "insufficient credit", "额度不足", "余额不足"):
        return _decision(
            "provider_credit",
            False,
            "manual_credit_or_web",
            "possible",
            "HeyGen API 额度不足；API 钱包与网页订阅额度不是同一计费通道。",
            "请检查 API 钱包，或明确切换到已登录的网页订阅流程。",
            stage,
            provider_id,
        )

    if _contains(
        lowered,
        "avatar_not_found",
        "avatar not found",
        "voice_not_found",
        "voice not found",
        "identity authorization missing",
        "身份授权缺失",
    ):
        return _decision(
            "provider_identity",
            False,
            "verify_provider_identity",
            "none",
            "Provider 的 Avatar、Voice 或授权状态无法确认。",
            "请按不可变 provider ID 和本地指纹重新核验身份，不要按名称猜测资产。",
            stage,
            provider_id,
        )

    # Any API digital-human failure is treated as an uncertain submission. Even
    # a connection reset may happen after the provider accepted the request.
    if stage_lower == "digital_human" and mode == "heygen_api_auto":
        return _decision(
            "provider_unknown_submission",
            False,
            "inspect_provider_task",
            "possible",
            "HeyGen API 请求结果不确定，可能已经提交或产生费用。",
            "请先确认 provider task ID、状态和扣费结果，确认失败后再人工决定是否重试。",
            stage,
            provider_id,
        )

    if _contains(lowered, "source file missing", "原始素材丢失", "输入素材不存在", "source missing"):
        return _decision(
            "missing_artifact",
            False,
            "restore_source_or_artifact",
            "none",
            "原始素材不存在或无法访问，当前没有可验证的输入副本。",
            "请恢复并核验原始素材或授权副本，不能使用历史视频替代。",
            stage,
            provider_id,
        )

    if _contains(lowered, "missing artifact", "artifact missing", "产物缺失", "文件不存在"):
        if stage_lower == "verify_speech" and _contains(
            lowered, "speech_verification", "语音核验", "speech verification"
        ):
            return _decision(
                "missing_artifact",
                True,
                "resume_speech_verification",
                "none",
                "语音核验报告缺失，但数字人原片可从安全断点重新核验。",
                "重新校验数字人原片和冻结稿后，从语音核验断点继续。",
                stage,
                provider_id,
            )
        return _decision(
            "missing_artifact",
            False,
            "restore_source_or_artifact",
            "none",
            "任务所需产物缺失，无法证明可以安全复用已有结果。",
            "请恢复并核验缺失产物，再从人工确认的安全断点继续。",
            stage,
            provider_id,
        )

    # Once a paid digital-human raw file has been bound to the frozen script,
    # speech verification is a local-only checkpoint. Keep its ASR/media
    # interruptions on that checkpoint rather than falling back to benchmark
    # analysis (which has unrelated input requirements).
    if stage_lower == "verify_speech" and _contains(
        lowered,
        "whisper",
        "funasr",
        "transcription",
        "转写",
        "语音识别",
        "ffmpeg",
        "subprocess",
        "process exited",
        "process interrupted",
        "unexpected eof",
        "timeout",
        "timed out",
        "connection reset",
        "connection refused",
        "network interruption",
        "network error",
        "网络超时",
        "连接重置",
        "网络中断",
        "中断",
        "退出",
    ):
        return _decision(
            "local_runtime",
            True,
            "resume_speech_verification",
            "none",
            "语音核验使用的本地转写或媒体进程发生瞬时中断。",
            "重新预检本地语音核验能力，复用已绑定的数字人原片和冻结稿继续。",
            stage,
            provider_id,
        )

    # Local transcription and media subprocess failures are safe only when no
    # paid provider submission is involved.
    if stage_lower.startswith("transcribe") or _contains(
        lowered, "whisper", "funasr", "transcription process", "转写进程", "语音识别进程"
    ):
        if _contains(
            lowered,
            "subprocess",
            "process exited",
            "process interrupted",
            "killed",
            "signal",
            "ffmpeg",
            "中断",
            "退出",
        ):
            return _decision(
                "local_runtime",
                True,
                "resume_local_analysis",
                "none",
                "本地转写进程瞬时中断，已下载的对标素材可以复用。",
                "重新预检本地转写能力，从转写或分析断点继续。",
                stage,
                provider_id,
            )

    if _contains(lowered, "service exited", "workbench service", "worker stopped", "服务进程退出", "工作台退出"):
        return _decision(
            "service_interrupted",
            True,
            "restart_workbench_resume_checkpoint",
            "none",
            "工作台服务意外退出，任务没有完成当前阶段的持久化确认。",
            "服务恢复后校验任务锁和产物哈希，从最近安全断点继续。",
            stage,
            provider_id,
        )

    network_error = _contains(
        lowered,
        "unexpected eof",
        "timeout",
        "timed out",
        "connection reset",
        "connection refused",
        "响应过慢",
        "网络超时",
        "连接重置",
        "网络中断",
        " eof",
    ) or lowered.endswith("eof")

    hyperframes_runtime_error = network_error or _contains(
        lowered,
        "browser process",
        "browser closed",
        "browser crashed",
        "page crashed",
        "render process interrupted",
        "render process exited",
        "renderer process exited",
        "local render failed",
        "chromium exited",
        "渲染进程中断",
        "渲染进程退出",
        "浏览器进程中断",
    )

    if hyperframes_runtime_error and stage_lower.startswith("hyperframes"):
        return _decision(
            "local_runtime",
            True,
            "resume_hyperframes_render",
            "none",
            "HyperFrames 本地渲染或浏览器运行时瞬时中断。",
            "重新预检本地渲染能力，复用数字人原片和冻结稿从 HyperFrames 断点继续。",
            stage,
            provider_id,
        )

    if network_error:
        return _decision(
            "transient_network",
            True,
            "resume_import_download" if stage_lower == "import" else "resume_local_analysis",
            "none",
            "网络或临时媒体读取发生瞬时中断。",
            "复用已保存的临时素材和进度，重新预检后从当前本地阶段继续。",
            stage,
            provider_id,
        )

    return _decision(
        "unknown",
        False,
        "manual_inspection",
        "none",
        "错误没有匹配到已验证的自动修复方案。",
        "请保留原始错误和当前阶段，人工确认原因后再从安全断点继续。",
        stage,
        provider_id,
    )


def build_failure_summary(
    error_text: str,
    failed_stage: str,
    digital_human_mode: str,
    provider_submission_id: str = "",
    attempt: int = 0,
) -> dict[str, Any]:
    """Build the persisted, user-visible failure summary without performing I/O."""

    decision = classify_failure(
        error_text,
        failed_stage,
        digital_human_mode,
        provider_submission_id=provider_submission_id,
    )
    technical_detail = str(error_text or "").strip()
    if len(technical_detail) > MAX_TECHNICAL_DETAIL:
        technical_detail = technical_detail[:MAX_TECHNICAL_DETAIL]

    summary = dict(decision)
    summary.update(
        {
            "technical_detail": technical_detail,
            "recovery_attempt": max(0, int(attempt)),
            "next_delay_seconds": recovery_delay(int(attempt)),
        }
    )
    return summary


__all__ = [
    "RECOVERY_DELAYS",
    "build_failure_summary",
    "classify_failure",
    "recovery_delay",
]
