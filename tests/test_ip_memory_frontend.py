from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "app/static/index.html"
APP = ROOT / "app/static/app.js"
STYLES = ROOT / "app/static/styles.css"


def test_ip_memory_center_has_governance_sections() -> None:
    html = INDEX.read_text(encoding="utf-8")

    assert 'data-view="ip-memory"' in html
    for element_id in (
        "ip-memory-view",
        "ip-memory-summary",
        "ip-memory-lanes",
        "ip-memory-candidates",
        "ip-memory-facts",
        "ip-memory-assets",
        "ip-memory-learning",
        "ip-memory-versions",
        "ip-memory-transfer",
        "ip-memory-first-six",
    ):
        assert f'id="{element_id}"' in html


def test_ip_memory_frontend_restores_governance_records_from_read_apis() -> None:
    javascript = APP.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")

    for endpoint in (
        "/api/ip-memory/ips/${encodeURIComponent(ipId)}",
        "/lanes",
        "/assets",
        "/authorizations",
        "/versions/current",
        "/learning/records",
        "/learning/recommendations",
        "/facts/confirm",
        "/candidates",
        "/first-six?content_lane_id=",
        "/facts?content_lane_id=",
        "/backups",
    ):
        assert endpoint in javascript
    assert "当前 API 未提供候选列表读取" not in html
    assert "当前 API 未提供已确认事实列表读取" not in html
    assert "renderIPMemoryCandidates" in javascript
    assert "renderIPMemoryFacts" in javascript
    assert "restoreIPMemoryFirstSix" in javascript
    assert "当前 API 未提供备份目录读取" not in html
    assert "当前 API 未提供偏好候选全量列表" not in html
    assert "renderIPMemoryLearning" in javascript
    assert "renderIPMemoryRecommendations" in javascript
    assert "renderIPMemoryBackupStatus" in javascript
    assert "学习记录读取失败" in javascript
    assert "备份状态读取失败" in javascript
    assert 'id="ip-memory-export"' in html
    assert 'id="ip-memory-import-form"' in html


def test_transfer_ui_requires_dry_run_before_apply() -> None:
    html = INDEX.read_text(encoding="utf-8")
    javascript = APP.read_text(encoding="utf-8")

    assert 'id="ip-memory-import-preview"' in html
    assert 'id="ip-memory-import-apply"' in html
    assert 'id="ip-memory-import-mode"' in html
    assert "/api/ip-memory/import/preview" in javascript
    assert "/api/ip-memory/import/${encodeURIComponent(ipMemoryImportPreview.preview_id)}/apply" in javascript
    assert "ipMemoryImportPreview = null" in javascript
    assert "applyButton.disabled = true" in javascript


def test_transfer_ui_supports_per_fact_merge_resolution() -> None:
    html = INDEX.read_text(encoding="utf-8")
    javascript = APP.read_text(encoding="utf-8")

    assert 'id="ip-memory-import-conflicts"' in html
    assert "data-import-conflict-resolution" in javascript
    assert "keep_existing" in javascript
    assert "import_as_new" in javascript
    assert "skip" in javascript
    assert "collectIPMemoryConflictResolutions" in javascript
    assert "当前页面尚未提供逐条事实冲突处理" not in javascript


def test_first_six_supports_scope_labels_editing_and_safe_skip() -> None:
    html = INDEX.read_text(encoding="utf-8")
    javascript = APP.read_text(encoding="utf-8")

    for question, scope in (("Q1", "全局"), ("Q4", "全局"), ("Q5", "全局"), ("Q2", "内容线"), ("Q3", "内容线"), ("Q6", "内容线")):
        assert question in html
        assert scope in html
    assert 'id="ip-memory-first-six-form"' in html
    assert 'id="ip-memory-first-six-skip"' in html
    assert "ip-memory-first-six" in javascript
    assert "answers" in javascript


def test_one_click_snapshot_gate_is_inline_and_server_confirmed() -> None:
    html = INDEX.read_text(encoding="utf-8")
    javascript = APP.read_text(encoding="utf-8")

    assert 'id="ip-snapshot-confirmation"' in html
    assert 'id="ip-snapshot-confirm"' in html
    assert 'id="ip-snapshot-refresh"' in html
    assert 'id="ip-snapshot-personal-consent"' in html
    for token in (
        "IP_SNAPSHOT_CONFIRMATION_REQUIRED",
        "personal_fact_ids",
        "/ip-snapshot/confirm",
        "/ip-context/prepare",
        "profile_snapshot_id",
        "sensitive",
    ):
        assert token in javascript
    assert "continueButton.disabled = !snapshotFrozen" in javascript


def test_ip_memory_layout_has_mobile_and_long_text_guards() -> None:
    styles = STYLES.read_text(encoding="utf-8")

    assert ".ip-memory-workspace" in styles
    assert "overflow-wrap: anywhere" in styles
    assert "@media (max-width: 720px)" in styles
