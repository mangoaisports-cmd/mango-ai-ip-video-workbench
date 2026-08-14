from __future__ import annotations

import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .runtime_paths import resolve_runtime_paths

RUNTIME_PATHS = resolve_runtime_paths()
ACCOUNTS_PATH = RUNTIME_PATHS.platform_accounts_path
ACCOUNT_ALIAS = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
SESSION_VALIDITY_MINUTES = 360
SESSION_CHECK_INTERVAL_MINUTES = 240
SESSION_RECOVERY_COOLDOWN_MINUTES = 30

PLATFORMS: dict[str, dict[str, Any]] = {
    "douyin": {
        "name": "抖音",
        "short": "抖",
        "description": "主阵地；支持登录检查、立即发布与定时发布。",
        "settings": {},
    },
    "kuaishou": {
        "name": "快手",
        "short": "快",
        "description": "支持视频发布、封面与定时发布。",
        "settings": {},
    },
    "xiaohongshu": {
        "name": "小红书",
        "short": "红",
        "description": "支持视频发布；标题与标签会自动适配平台限制。",
        "settings": {},
    },
    "bilibili": {
        "name": "B站",
        "short": "B",
        "description": "登录时打开交互式终端；发布前必须设置分区。",
        "settings": {"tid": 249},
    },
    "tencent": {
        "name": "视频号",
        "short": "视",
        "description": "支持视频发布、原创分类与封面参数。",
        "settings": {"category": "教育"},
    },
    "youtube": {
        "name": "YouTube",
        "short": "YT",
        "description": "支持公开度与播放列表配置。",
        "settings": {"visibility": "public", "playlist": ""},
    },
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_platform(platform: str) -> str:
    if platform not in PLATFORMS:
        raise ValueError("不支持的平台")
    return platform


def validate_account_alias(account: str) -> str:
    account = account.strip()
    if not ACCOUNT_ALIAS.fullmatch(account):
        raise ValueError("账号别名仅支持 1-48 位字母、数字、下划线或短横线")
    return account


def default_account_state() -> dict[str, Any]:
    accounts: dict[str, Any] = {}
    for platform, meta in PLATFORMS.items():
        accounts[platform] = {
            "account": "local-account",
            "enabled": False,
            "valid": None,
            "last_checked": "",
            "status_message": "尚未检查",
            "login_state": "idle",
            "login_started_at": "",
            "login_finished_at": "",
            "session_monitor_enabled": False,
            "auto_recover": False,
            "last_valid_at": "",
            "next_check_at": "",
            "consecutive_failures": 0,
            "recovery_state": "idle",
            "recovery_attempts": 0,
            "recovery_started_at": "",
            "settings": deepcopy(meta["settings"]),
        }
    return {
        "version": 3,
        "monitor": {
            "enabled": False,
            "interval_minutes": SESSION_CHECK_INTERVAL_MINUTES,
            "validity_minutes": SESSION_VALIDITY_MINUTES,
            "last_run_at": "",
        },
        "accounts": accounts,
        "updated_at": "",
    }


def normalize_account_state(payload: dict[str, Any] | None) -> dict[str, Any]:
    state = default_account_state()
    if not isinstance(payload, dict):
        return state
    incoming = payload.get("accounts", {})
    if not isinstance(incoming, dict):
        return state
    for platform, current in state["accounts"].items():
        raw = incoming.get(platform)
        if not isinstance(raw, dict):
            continue
        try:
            current["account"] = validate_account_alias(str(raw.get("account", current["account"])))
        except ValueError:
            pass
        current["enabled"] = bool(raw.get("enabled", current["enabled"]))
        valid = raw.get("valid")
        if valid is None or isinstance(valid, bool):
            current["valid"] = valid
        current["last_checked"] = str(raw.get("last_checked", ""))
        current["status_message"] = str(raw.get("status_message", current["status_message"]))
        login_state = str(raw.get("login_state", current["login_state"]))
        if login_state in {"idle", "pending", "checking", "succeeded", "failed"}:
            current["login_state"] = login_state
        current["login_started_at"] = str(raw.get("login_started_at", ""))
        current["login_finished_at"] = str(raw.get("login_finished_at", ""))
        current["session_monitor_enabled"] = bool(
            raw.get("session_monitor_enabled", False)
        )
        current["auto_recover"] = bool(raw.get("auto_recover", False))
        current["last_valid_at"] = str(raw.get("last_valid_at", ""))
        current["next_check_at"] = str(raw.get("next_check_at", ""))
        try:
            current["consecutive_failures"] = max(
                0, int(raw.get("consecutive_failures", 0))
            )
            current["recovery_attempts"] = max(
                0, int(raw.get("recovery_attempts", 0))
            )
        except (TypeError, ValueError):
            current["consecutive_failures"] = 0
            current["recovery_attempts"] = 0
        recovery_state = str(raw.get("recovery_state", "idle"))
        if recovery_state in {
            "idle",
            "healthy",
            "relogin_required",
            "launch_requested",
            "waiting_user",
        }:
            current["recovery_state"] = recovery_state
        current["recovery_started_at"] = str(raw.get("recovery_started_at", ""))
        settings = raw.get("settings", {})
        if isinstance(settings, dict):
            current["settings"].update(settings)
    incoming_monitor = payload.get("monitor", {})
    if isinstance(incoming_monitor, dict):
        state["monitor"]["enabled"] = bool(incoming_monitor.get("enabled", True))
        for key, fallback in (
            ("interval_minutes", SESSION_CHECK_INTERVAL_MINUTES),
            ("validity_minutes", SESSION_VALIDITY_MINUTES),
        ):
            try:
                state["monitor"][key] = max(
                    5, min(24 * 60, int(incoming_monitor.get(key, fallback)))
                )
            except (TypeError, ValueError):
                state["monitor"][key] = fallback
        state["monitor"]["last_run_at"] = str(
            incoming_monitor.get("last_run_at", "")
        )
    state["updated_at"] = str(payload.get("updated_at", ""))
    return state


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def account_session_health(
    account: dict[str, Any],
    *,
    at: datetime | None = None,
    validity_minutes: int = SESSION_VALIDITY_MINUTES,
) -> dict[str, Any]:
    now = at or datetime.now().astimezone()
    checked = _parse_datetime(str(account.get("last_checked", "")))
    valid = account.get("valid")
    if valid is False:
        state = "expired"
        message = "登录已失效，等待重新登录"
    elif valid is not True:
        state = "unchecked"
        message = "尚未完成登录有效性检查"
    elif checked is None:
        state = "stale"
        message = "登录记录缺少检查时间，需要重新检查"
    else:
        age_minutes = max(0, int((now - checked).total_seconds() // 60))
        if age_minutes > validity_minutes:
            state = "stale"
            message = f"上次检查已过去{age_minutes}分钟，需要重新检查"
        else:
            state = "healthy"
            message = f"登录有效，{age_minutes}分钟前检查"
    return {
        "state": state,
        "message": message,
        "stale": state == "stale",
        "requires_login": state == "expired",
    }


def accounts_due_for_check(
    state: dict[str, Any], *, at: datetime | None = None
) -> list[tuple[str, str]]:
    normalized = normalize_account_state(state)
    if not normalized["monitor"]["enabled"]:
        return []
    now = at or datetime.now().astimezone()
    due: list[tuple[str, str]] = []
    for platform, account in normalized["accounts"].items():
        if not account["enabled"] or not account["session_monitor_enabled"]:
            continue
        if account["login_state"] in {"pending", "checking"}:
            continue
        next_check = _parse_datetime(account["next_check_at"])
        if next_check is None or next_check <= now:
            due.append((platform, account["account"]))
    return due


def load_account_state(path: Path = ACCOUNTS_PATH) -> dict[str, Any]:
    if not path.exists():
        return default_account_state()
    try:
        return normalize_account_state(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return default_account_state()


def save_account_state(payload: dict[str, Any], path: Path = ACCOUNTS_PATH) -> dict[str, Any]:
    state = normalize_account_state(payload)
    for platform, account in state["accounts"].items():
        account["account"] = validate_account_alias(account["account"])
        if platform == "bilibili":
            tid = int(account["settings"].get("tid", 249))
            if tid <= 0:
                raise ValueError("B站分区 ID 必须是正整数")
            account["settings"]["tid"] = tid
        if platform == "youtube":
            visibility = account["settings"].get("visibility", "public")
            if visibility not in {"public", "unlisted", "private"}:
                raise ValueError("YouTube 公开度参数无效")
    state["updated_at"] = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)
    return state


def public_account_state(
    state: dict[str, Any], sau_root: Path, sau_available: bool
) -> dict[str, Any]:
    result = normalize_account_state(state)
    validity_minutes = int(result["monitor"]["validity_minutes"])
    for platform, account in result["accounts"].items():
        account["platform"] = platform
        account["name"] = PLATFORMS[platform]["name"]
        account["short"] = PLATFORMS[platform]["short"]
        account["description"] = PLATFORMS[platform]["description"]
        account["cookie_present"] = account_cookie_path(
            sau_root, platform, account["account"]
        ).is_file()
        account["cli_available"] = sau_available
        health = account_session_health(
            account, validity_minutes=validity_minutes
        )
        account["session_health"] = health["state"]
        account["session_health_message"] = health["message"]
        account["stale"] = health["stale"]
    result["supported_platforms"] = list(PLATFORMS)
    result["enabled_count"] = sum(
        1 for account in result["accounts"].values() if account["enabled"]
    )
    result["ready_count"] = sum(
        1
        for account in result["accounts"].values()
        if account["enabled"]
        and account["valid"] is True
        and account["cookie_present"]
        and not account["stale"]
    )
    result["monitor"].update(
        {
            "monitored_count": sum(
                1
                for account in result["accounts"].values()
                if account["enabled"] and account["session_monitor_enabled"]
            ),
            "auto_recover_count": sum(
                1
                for account in result["accounts"].values()
                if account["enabled"] and account["auto_recover"]
            ),
            "due_count": len(accounts_due_for_check(result)),
        }
    )
    return result


def account_cookie_path(sau_root: Path, platform: str, account: str) -> Path:
    validate_platform(platform)
    safe_account = validate_account_alias(account)
    return sau_root / "cookies" / f"{platform}_{safe_account}.json"


def succeeded_publish_platforms(job_dir: Path) -> list[str]:
    succeeded: list[str] = []
    legacy_path = job_dir / "publish_status.json"
    if legacy_path.exists():
        legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        if legacy.get("state") == "succeeded":
            succeeded.append("douyin")
    multi_path = job_dir / "multi_publish_status.json"
    if multi_path.exists():
        multi = json.loads(multi_path.read_text(encoding="utf-8"))
        for platform, status in multi.get("platforms", {}).items():
            if platform in PLATFORMS and status.get("state") == "succeeded":
                succeeded.append(platform)
    return list(dict.fromkeys(succeeded))


def preserve_succeeded_publish_states(
    job_dir: Path, current_states: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    merged = dict(current_states)
    status_path = job_dir / "multi_publish_status.json"
    if not status_path.exists():
        return merged
    previous = json.loads(status_path.read_text(encoding="utf-8"))
    for platform, status in previous.get("platforms", {}).items():
        if (
            platform in PLATFORMS
            and status.get("state") == "succeeded"
            and platform not in merged
        ):
            merged[platform] = status
    return merged


def check_platform_account(
    sau_bin: str,
    sau_root: Path,
    platform: str,
    account: str,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    validate_platform(platform)
    validate_account_alias(account)
    cookie_present = account_cookie_path(sau_root, platform, account).is_file()
    if not cookie_present:
        return {
            "platform": platform,
            "valid": False,
            "cookie_present": False,
            "message": f"{PLATFORMS[platform]['name']}尚未登录",
            "output": "",
            "checked_at": now_iso(),
        }
    try:
        result = runner(
            [sau_bin, platform, "check", "--account", account],
            cwd=sau_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=90,
            check=False,
        )
        valid = result.returncode == 0
        return {
            "platform": platform,
            "valid": valid,
            "cookie_present": True,
            "message": f"{PLATFORMS[platform]['name']}登录有效" if valid else f"{PLATFORMS[platform]['name']}登录已失效",
            "output": (result.stdout or "")[-2000:],
            "checked_at": now_iso(),
        }
    except Exception as error:
        return {
            "platform": platform,
            "valid": False,
            "cookie_present": True,
            "message": f"{PLATFORMS[platform]['name']}检查异常",
            "output": str(error),
            "checked_at": now_iso(),
        }


def check_enabled_accounts(
    sau_bin: str,
    sau_root: Path,
    state: dict[str, Any],
    max_workers: int = 3,
) -> list[dict[str, Any]]:
    accounts = normalize_account_state(state)["accounts"]
    enabled = [
        (platform, item["account"])
        for platform, item in accounts.items()
        if item["enabled"]
    ]
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 3))) as executor:
        futures = {
            executor.submit(check_platform_account, sau_bin, sau_root, platform, account): platform
            for platform, account in enabled
        }
        for future in as_completed(futures):
            results.append(future.result())
    order = {platform: index for index, platform in enumerate(PLATFORMS)}
    return sorted(results, key=lambda item: order[item["platform"]])


def apply_check_result(
    state: dict[str, Any],
    result: dict[str, Any],
    *,
    interval_minutes: int | None = None,
) -> dict[str, Any]:
    normalized = normalize_account_state(state)
    account = normalized["accounts"][validate_platform(result["platform"])]
    checked_at = str(result["checked_at"])
    checked_time = _parse_datetime(checked_at) or datetime.now().astimezone()
    interval = interval_minutes or int(normalized["monitor"]["interval_minutes"])
    account["valid"] = bool(result["valid"])
    account["last_checked"] = checked_at
    account["status_message"] = str(result["message"])
    account["login_state"] = "succeeded" if result["valid"] else "failed"
    account["login_finished_at"] = checked_at
    if result["valid"]:
        account["last_valid_at"] = checked_at
        account["consecutive_failures"] = 0
        account["recovery_state"] = "healthy"
        next_check = checked_time + timedelta(minutes=interval)
    else:
        account["consecutive_failures"] += 1
        account["recovery_state"] = "relogin_required"
        next_check = checked_time + timedelta(
            minutes=min(interval, SESSION_RECOVERY_COOLDOWN_MINUTES)
        )
    account["next_check_at"] = next_check.isoformat(timespec="seconds")
    return normalized


def run_session_maintenance_cycle(
    sau_bin: str,
    sau_root: Path,
    state: dict[str, Any],
    *,
    at: datetime | None = None,
    checker: Callable[..., dict[str, Any]] = check_platform_account,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, str]]]:
    """Check due sessions and return explicit recovery requests without opening browsers."""
    now = at or datetime.now().astimezone()
    normalized = normalize_account_state(state)
    results: list[dict[str, Any]] = []
    recovery_requests: list[dict[str, str]] = []
    for platform, account_alias in accounts_due_for_check(normalized, at=now):
        result = checker(sau_bin, sau_root, platform, account_alias)
        results.append(result)
        normalized = apply_check_result(normalized, result)
        account = normalized["accounts"][platform]
        if not result["valid"] and account["auto_recover"]:
            account["recovery_state"] = "launch_requested"
            account["recovery_attempts"] += 1
            account["recovery_started_at"] = now.isoformat(timespec="seconds")
            recovery_requests.append(
                {"platform": platform, "account": account_alias}
            )
    normalized["monitor"]["last_run_at"] = now.isoformat(timespec="seconds")
    return normalized, results, recovery_requests


def build_upload_command(
    sau_bin: str,
    platform: str,
    account_config: dict[str, Any],
    job_dir: Path,
    publish_pack: dict[str, Any],
) -> list[str]:
    validate_platform(platform)
    account = validate_account_alias(str(account_config.get("account", "")))
    platform_pack = (publish_pack.get("platform_packages") or {}).get(platform) or {}
    title = str(platform_pack.get("title") or publish_pack.get("title", "")).strip()
    description = str(
        platform_pack.get("description") or publish_pack.get("description", "")
    ).strip()
    selected_tags = platform_pack.get("tags") or publish_pack.get("tags", [])
    tags = [str(item).strip().lstrip("#") for item in selected_tags if str(item).strip()]
    if not title:
        raise ValueError("发布标题不能为空")
    if platform == "xiaohongshu":
        title = title[:20]
        tags = tags[:10]
    elif platform == "youtube":
        title = title[:100]

    command = [
        sau_bin,
        platform,
        "upload-video",
        "--account",
        account,
        "--file",
        str(job_dir / "final.mp4"),
        "--title",
        title,
        "--desc",
        description,
        "--tags",
        ",".join(tags),
    ]
    portrait_cover = job_dir / "cover.jpg"
    landscape_cover = job_dir / "cover-landscape.jpg"
    settings = account_config.get("settings", {})
    use_custom_cover = not (
        platform == "douyin" and settings.get("cover_mode") == "platform_auto"
    )
    if platform in {"douyin", "tencent"} and portrait_cover.is_file() and use_custom_cover:
        command.extend(["--thumbnail-portrait", str(portrait_cover)])
        if landscape_cover.is_file():
            command.extend(["--thumbnail-landscape", str(landscape_cover)])
    elif platform in {"kuaishou", "xiaohongshu", "youtube"} and portrait_cover.is_file():
        command.extend(["--thumbnail", str(portrait_cover)])
    if platform == "bilibili":
        command.extend(["--tid", str(int(settings.get("tid", 249)))])
    elif platform == "tencent":
        category = str(settings.get("category", "")).strip()
        if category:
            command.extend(["--category", category])
        command.append("--headless")
    elif platform == "youtube":
        command.extend(["--visibility", str(settings.get("visibility", "public"))])
        playlist = str(settings.get("playlist", "")).strip()
        if playlist:
            command.extend(["--playlist", playlist])
        command.append("--headless")
    else:
        command.append("--headless")
    return command


def terminal_login_command(sau_bin: str, platform: str, account: str) -> list[str]:
    validate_platform(platform)
    validate_account_alias(account)
    command = f"{shlex_quote(sau_bin)} {platform} login --account {shlex_quote(account)}"
    return [
        "osascript",
        "-e",
        'tell application "Terminal" to activate',
        "-e",
        f'tell application "Terminal" to do script "{command}"',
    ]


def shlex_quote(value: str) -> str:
    # The account alias is already restricted, and this keeps binary paths safe.
    if re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def resolve_sau_binary(sau_root: Path) -> str:
    bundled = sau_root / ".venv" / "bin" / "sau"
    return str(bundled) if bundled.is_file() else (shutil.which("sau") or "sau")
