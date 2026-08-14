from __future__ import annotations

from typing import Any

from .content_foundation import extract_supported_url, load_state
from .digital_human import build_digital_human_plan


def choose_benchmark_text(explicit_text: str = "") -> str:
    explicit_text = explicit_text.strip()
    if explicit_text:
        extract_supported_url(explicit_text)
        return explicit_text

    workspace = load_state()
    benchmarks = sorted(
        workspace.get("benchmarks", []),
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    for item in benchmarks:
        candidate = str(item.get("url") or "").strip()
        if not candidate:
            continue
        try:
            extract_supported_url(candidate)
            return candidate
        except ValueError:
            continue
    raise ValueError("AI分身还没有可用对标链接，请先粘贴一次爆款视频链接")


def viral_avatar_profile() -> dict[str, Any]:
    workspace = load_state()
    account = workspace.get("account", {})
    benchmark_text = ""
    try:
        benchmark_text = choose_benchmark_text()
    except ValueError:
        pass
    digital_human = build_digital_human_plan(workspace)
    digital_human_ready = digital_human.get("state") == "ready_to_render"
    return {
        "name": "本地创作者爆款分身",
        "role": "选题总监 + 爆款编剧 + 口播导演 + 剪辑监制 + 发布助理",
        "account": account.get("account_name") or "本地创作者",
        "positioning": account.get("positioning") or "待确认内容定位",
        "benchmark_ready": bool(benchmark_text),
        "source_ready": bool(digital_human["appearance"].get("asset_id")),
        "digital_human_ready": digital_human_ready,
        "digital_human": digital_human,
        "autonomy": [
            "自动选取最近可用对标",
            "自动生成并评分爆款候选",
            "冻结原创文案并交给本人授权克隆音色",
            "自动完成文案审查与视觉包装",
            "用数字人新口播生成唯一 HyperFrames 主版",
            "停止在发布前，保留最终人工确认",
        ],
        "ready": bool(benchmark_text) and digital_human_ready,
        "promise_boundary": "优化爆款结构和停留概率，不承诺真实流量结果",
    }
