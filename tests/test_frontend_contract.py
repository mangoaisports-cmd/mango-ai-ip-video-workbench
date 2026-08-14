from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class FrontendContractTests(unittest.TestCase):
    def run_node_contract(self, executable: str) -> dict:
        result = subprocess.run(
            ["node", "-"],
            input=executable,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_one_click_ui_exposes_short_primary_and_manual_long_alternate(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("15-25秒默认短版", html)
        self.assertIn("45-60秒人工备选", html)
        self.assertIn("不会自动生成、渲染或发布", html)
        self.assertIn("copy.short_script", javascript)
        self.assertIn("copy.long_script", javascript)
        self.assertIn("editor_recommendations", javascript)

    def test_public_ui_discloses_that_publishing_is_closed_by_default(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("let runtimeCapabilities", javascript)
        self.assertIn("/api/runtime/capabilities", javascript)
        self.assertIn("本地发布适配器未启用", javascript)
        self.assertIn("runtimeCapabilities?.publishing?.enabled", javascript)

    def test_one_click_ui_describes_digital_human_primary_flow(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("克隆音色数字人 HyperFrames 主版", html)
        self.assertIn("生成数字人新口播", html)
        self.assertNotIn("按这条对标生成真人 A2-2 口播", html)
        self.assertNotIn("数字人备用版", html)
        self.assertNotIn("A2-2", html)
        self.assertNotIn("A2-2", javascript)

    def test_ip_memory_workspace_uses_the_frozen_snapshot_gate(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn('data-view="ip-memory"', html)
        self.assertIn('id="ip-snapshot-confirmation"', html)
        self.assertIn("IP_SNAPSHOT_CONFIRMATION_REQUIRED", javascript)
        self.assertIn("/ip-snapshot/confirm", javascript)
        self.assertNotIn("A2-2", javascript)

    def test_frontend_cannot_submit_disabled_digital_human(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertNotIn("digital_human: false", javascript)
        self.assertGreaterEqual(javascript.count("digital_human: true"), 2)
        self.assertIn("primary_digital_human", javascript)

    def test_one_click_ui_exposes_separate_api_and_web_modes(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("HeyGen API 全自动", html)
        self.assertIn("HeyGen 网页半自动", html)
        self.assertIn("heygen_api_auto", html)
        self.assertIn("heygen_web_manual", html)
        self.assertIn("digital_human_mode: digitalHumanMode", javascript)

    def test_personal_editor_prefers_heygen_web_subscription_mode(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn(
            'name="digital_human_mode" value="heygen_web_manual" checked', html
        )
        self.assertNotIn(
            'name="digital_human_mode" value="heygen_api_auto" checked', html
        )
        self.assertIn(
            "formData.get('digital_human_mode') || 'heygen_web_manual'", javascript
        )

    def test_review_clears_stale_delivery_before_loading_a_job(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("function resetReviewDelivery()", javascript)
        self.assertIn("resetReviewDelivery();\n  const complete", javascript)
        self.assertIn("$('#video-preview').removeAttribute('src')", javascript)
        self.assertIn("$('#metrics-platform-list').innerHTML = ''", javascript)

    def test_web_mode_has_official_handoff_and_task_import_controls(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("打开 HeyGen 网页", html)
        self.assertIn("导入 HeyGen 成片并从断点继续", html)
        self.assertIn("manual_handoff", javascript)
        self.assertIn("/heygen-web-import", javascript)
        self.assertIn("window.open", javascript)
        self.assertNotIn("document.cookie", javascript)
        self.assertNotIn("localStorage", javascript)

    def test_frontend_exposes_detailed_style_selection_gate(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        required_ids = (
            "style-selection-panel",
            "benchmark-original-transcript",
            "rewrite-comparison",
            "content-review-form",
            "style-candidate-grid",
            "adopt-recommended-style",
            "refresh-style-candidates",
            "custom-style-requirements",
            "confirm-style-selection",
            "selected-style-summary",
            "rerender-selected-style",
        )
        for element_id in required_ids:
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("/style-select", javascript)
        self.assertIn("/frozen-content", javascript)
        self.assertIn("STYLE_SELECTION_REQUIRED", javascript)
        self.assertIn("oneClickStyleGateFocusedJobId", javascript)
        self.assertIn("transcript-completeness", html)
        self.assertIn("scrollIntoView({behavior: 'smooth', block: 'start'})", javascript)

    def test_frontend_exposes_separate_content_and_style_gates(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        required_ids = (
            "content-review-panel",
            "content-lane",
            "content-audience",
            "video-direction",
            "content-core-point",
            "desired-action",
            "fact-boundary",
            "delivery-speed",
            "delivery-pitch",
            "delivery-emotion",
            "delivery-energy",
            "delivery-emphasis",
            "delivery-pause-plan",
            "delivery-custom-direction",
            "regenerate-content-from-context",
            "save-content-edits",
            "confirm-frozen-content",
            "retranscribe-benchmark",
            "style-selection-panel",
            "speech-manual-review",
            "speech-review-video",
            "speech-review-listened",
            "approve-speech-review",
            "reject-speech-review",
        )
        for element_id in required_ids:
            self.assertIn(f'id="{element_id}"', html)
        self.assertLess(
            html.index('id="content-review-panel"'),
            html.index('id="style-selection-panel"'),
        )
        self.assertIn('data-review-tab="benchmark" class="active"', html)
        self.assertIn(
            'class="content-review-view active" data-review-view="benchmark"', html
        )
        self.assertIn("CONTENT_REVIEW_REQUIRED", javascript)
        self.assertIn("awaiting_content_review", javascript)
        self.assertIn("/content-confirm", javascript)
        self.assertIn("/retranscribe-benchmark", javascript)
        self.assertIn("regenerate_from_context", javascript)
        self.assertIn("buildFrozenContentPayload", javascript)
        self.assertIn("expected_content_revision", javascript)
        self.assertIn("expected_script_fingerprint", javascript)
        self.assertIn(
            "payload.expected_content_revision", javascript
        )
        self.assertIn("needs_manual_review", javascript)
        self.assertIn("provider_applied_voice_settings", javascript)
        self.assertIn("/speech-review", javascript)
        self.assertIn("试听后确认通过", html)
        self.assertIn("退回重新制作", html)
        self.assertNotIn("请确认你已完整试听数字人原片", javascript)
        self.assertIn("speech-review-listened", javascript)
        speech_review_start = javascript.index("async function submitSpeechReview")
        speech_review_end = javascript.index(
            "$('#approve-speech-review').addEventListener", speech_review_start
        )
        speech_review_code = javascript[speech_review_start:speech_review_end]
        self.assertIn("'Content-Type': 'application/json'", speech_review_code)

    def test_publish_view_exposes_account_summary_and_latest_one_click_binding(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn('id="publish-account-summary"', html)
        self.assertIn('data-go="accounts"', html)
        self.assertIn("renderPublishAccountSummary", javascript)
        self.assertIn("data-publish-account-check", javascript)
        self.assertIn("bindOneClickResultToPublish", javascript)
        self.assertIn("publishSourceOneClickJobId", javascript)
        self.assertIn("job.final_video_url", javascript)
        self.assertIn("job.render_job_id", javascript)
        self.assertIn("gatesReady", javascript)
        self.assertIn("publishPreflight?.ready", javascript)
        self.assertIn("publishSourceOneClickJobId", javascript)
        self.assertIn("rebindLatestOneClickResultToPublish", javascript)
        self.assertIn("/api/one-click-jobs?limit=20", javascript)
        self.assertIn("job.state === 'succeeded' && job.final_video_url", javascript)
        self.assertIn("Promise.allSettled(", javascript)
        self.assertIn(".then(rebindLatestOneClickResultToPublish)", javascript)
        self.assertIn("data-publish-receipt", javascript)
        self.assertIn("publish-receipt-detail-", javascript)
        self.assertIn("scrollIntoView", javascript)
        self.assertIn("stripAnsi", javascript)
        self.assertIn("oneClickSpeechGateFocusedJobId", javascript)
        self.assertIn("speech-manual-review').scrollIntoView", javascript)

    def test_metrics_table_renders_expandable_deep_diagnosis(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        start = javascript.index("function renderMetricsTracking")
        end = javascript.index("function renderNextVideoAnalysis", start)
        renderer = javascript[start:end]
        result = self.run_node_contract(
            f"""
const container = {{innerHTML: ''}};
const $ = selector => container;
const expandedMetricsPlatforms = new Set(['douyin']);
const escapeHtml = value => String(value ?? '')
  .replaceAll('&', '&amp;')
  .replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;');
{renderer}
renderMetricsTracking({{
  platforms: {{
    douyin: {{
      name: '抖音',
      state: 'collected',
      matched_title: '孩子用AI是偷懒？3个问题判断真实学习',
      latest: {{play: 117, likes: 2, comments: 0, shares: 0}},
      account_audience_profile: {{
        scope: 'account_followers',
        age: [{{label: '31-40', value: 41}}]
      }},
      post_viewer_profile: null,
      deep_metrics_state: 'partial',
      deep_metrics_message: '已同步作品留存和账号基线；粉丝画像暂不可用',
      analysis: {{
        confidence: 'low',
        funnel: {{
          two_second_bounce_rate: {{state: 'available', value: 48.33, baseline: 43.18, unit: '%'}},
          three_second_completion_rate: {{state: 'unsupported', value: null, baseline: null, unit: '%', message: '平台暂未提供'}},
          five_second_completion_rate: {{state: 'available', value: 15, baseline: 28.26, unit: '%'}},
          average_watch_seconds: {{state: 'available', value: 3.78, baseline: 6.35, unit: '秒'}},
          full_completion_rate: {{state: 'available', value: 2.68, baseline: null, unit: '%'}}
        }},
        repair_recommendations: [{{
          timeline_range: '0-2s',
          evidence: '前2秒跳出高于账号平均',
          action: '真实冲突立即前置',
          priority: 1
        }}],
        speech_qa: {{
          hard_failure: true,
          replacements: [{{expected: '交付', actual: '教父'}}]
        }},
        metric_provenance: {{
          source: 'creator_center',
          collected_at: '2026-07-29T16:00:00+08:00'
        }}
      }}
    }}
  }}
}});
console.log(JSON.stringify({{html: container.innerHTML}}));
"""
        )
        html = result["html"]

        self.assertIn("查看诊断", html)
        self.assertIn("data-metrics-details", html)
        self.assertIn("平台暂未提供", html)
        self.assertIn("账号粉丝画像", html)
        self.assertIn("本作品观众画像", html)
        self.assertIn("逐秒改片建议", html)
        self.assertIn("0-2s", html)
        self.assertIn("交付", html)
        self.assertIn("教父", html)
        self.assertIn("抖音 · LOW CONFIDENCE", html)
        self.assertIn("粉丝画像暂不可用", html)
        self.assertIn(
            'class="metrics-diagnostics-stack"', html
        )
        self.assertIn(
            'id="metrics-detail-douyin" class="metrics-detail-panel"', html
        )
        self.assertNotIn(
            'id="metrics-detail-douyin" class="metrics-detail-panel hidden"',
            html,
        )
        self.assertGreater(
            html.index('class="metrics-diagnostics-stack"'),
            html.index("</table>"),
        )

    def test_one_click_creation_does_not_require_provider_before_content_review(
        self,
    ) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        submit_start = javascript.index(
            "$('#one-click-form').addEventListener('submit'"
        )
        submit_end = javascript.index(
            "$$('[data-review-tab]')", submit_start
        )
        submit_handler = javascript[submit_start:submit_end]

        self.assertNotIn("assertDigitalHumanPrimaryReady", submit_handler)
        self.assertNotIn("loadMediaEngines()", submit_handler)

    def test_content_confirmation_saves_form_then_binds_returned_revision(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        handler_start = javascript.index(
            "$('#confirm-frozen-content').addEventListener"
        )
        handler_end = javascript.index(
            "$('#refresh-style-candidates')", handler_start
        )
        handler = javascript[handler_start:handler_end]

        save_call = handler.index("await saveContentReview(false")
        confirm_call = handler.index("/content-confirm")
        self.assertLess(save_call, confirm_call)
        self.assertIn("expected_content_revision", handler)
        self.assertIn("expected_script_fingerprint", handler)

    def test_frozen_content_payload_modes_match_backend_schema(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        helpers_start = javascript.index("function splitReviewList")
        helpers_end = javascript.index("async function saveContentReview")
        helpers = javascript[helpers_start:helpers_end]
        executable = f"""
class FormData {{
  constructor(values) {{ this.values = values; }}
  get(name) {{ return this.values[name] ?? ''; }}
}}
{helpers}
const formValues = {{
  title: '旧标题',
  hook: '旧钩子',
  primary_script: '旧主稿',
  alternate_script: '旧备选稿',
  description: '旧简介',
  tags: '知识，AI',
  cover_variants: '封面一\\n封面二',
  cta: '旧行动',
  content_lane: '家庭 AI',
  audience: '家长',
  video_direction: '真实使用',
  core_point: '先判断再使用',
  desired_action: '保存清单',
  fact_boundary: '只用已确认事实',
  delivery_speed: '0.87',
  delivery_pitch: '-2',
  delivery_emotion: 'warm_explainer',
  delivery_energy: '2',
  delivery_emphasis: '判断，真实',
  delivery_pause_plan: '钩子后停顿\\n结论前停顿',
  delivery_custom_direction: '轻声但坚定'
}};
process.stdout.write(JSON.stringify({{
  direct: buildFrozenContentPayload(formValues, false),
  regenerate: buildFrozenContentPayload(formValues, true)
}}));
"""
        payloads = self.run_node_contract(executable)
        account_context = {
            "content_lane": "家庭 AI",
            "audience": "家长",
            "video_direction": "真实使用",
            "core_point": "先判断再使用",
            "desired_action": "保存清单",
            "fact_boundary": "只用已确认事实",
        }
        delivery_profile = {
            "speed": 0.87,
            "pitch": -2,
            "emotion": "warm_explainer",
            "energy": 2,
            "emphasis_words": ["判断", "真实"],
            "pause_plan": ["钩子后停顿", "结论前停顿"],
            "custom_direction": "轻声但坚定",
        }
        self.assertEqual(
            payloads["direct"],
            {
                "title": "旧标题",
                "hook": "旧钩子",
                "primary_script": "旧主稿",
                "alternate_script": "旧备选稿",
                "description": "旧简介",
                "tags": ["知识", "AI"],
                "cover_variants": ["封面一", "封面二"],
                "cta": "旧行动",
                "fact_confirmations": [],
                "account_context": account_context,
                "delivery_profile": delivery_profile,
                "regenerate_from_context": False,
            },
        )
        self.assertEqual(
            payloads["regenerate"],
            {
                "account_context": account_context,
                "delivery_profile": delivery_profile,
                "fact_confirmations": [],
                "regenerate_from_context": True,
            },
        )

    def test_review_helpers_render_complete_backend_details(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        helpers_start = javascript.index("function reviewValueText")
        helpers_end = javascript.index("function setContentReviewActionsDisabled")
        helpers = javascript[helpers_start:helpers_end]
        executable = f"""
const escapeHtml = value => String(value ?? '')
  .replaceAll('&', '&amp;')
  .replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;')
  .replaceAll("'", '&#039;');
{helpers}
const benchmark = {{
  timeline: [{{start: 0, end: 1.5, text: '时间轴文本', role: 'hook'}}],
  visual_nodes: [{{time: 0.4, subject: '人物近景'}}],
  transitions: [{{at: 1.5, type: 'hard_cut'}}],
  pip_changes: [{{at: 2, state: 'on'}}],
  subtitle_changes: [{{at: 2.2, style: 'keyword'}}],
  emotion_changes: [{{at: 2.4, emotion: 'warm'}}]
}};
process.stdout.write(JSON.stringify({{
  benchmark: renderBenchmarkAnalysisDetails(benchmark),
  primary: renderRewriteTimeline([{{
    start: 0,
    end: 2,
    text: '主稿时间轴文本',
    scene_intent: '人物口播',
    subtitle_emphasis: '主稿',
    editing_note: '快速入场'
  }}]),
  alternate: renderRewriteTimeline([{{
    start: 0,
    end: 3,
    text: '备选时间轴文本',
    scene_intent: '证据画面'
  }}]),
  facts: renderFactLedger([{{
    statement: '已确认事实',
    source: '访谈记录',
    authorized: true,
    confirmed: true,
    allowed_positions: ['正文', '证据窗']
  }}]),
  emphasis: renderReviewList(['重点一', '重点二'], '暂无重读词。'),
  notes: renderReviewList([{{scene: '家庭', note: '保留人物表情'}}], '暂无画面备注。')
}}));
"""
        rendered = self.run_node_contract(executable)
        for expected in (
            "时间轴文本",
            "人物近景",
            "hard_cut",
            "pip_changes",
            "keyword",
            "warm",
        ):
            self.assertIn(expected, rendered["benchmark"])
        for expected in ("主稿时间轴文本", "人物口播", "主稿", "快速入场"):
            self.assertIn(expected, rendered["primary"])
        for expected in ("备选时间轴文本", "证据画面"):
            self.assertIn(expected, rendered["alternate"])
        self.assertIn("正文、证据窗", rendered["facts"])
        self.assertIn("事实内容属实", rendered["facts"])
        self.assertIn("我有权使用", rendered["facts"])
        self.assertIn('data-fact-index="0"', rendered["facts"])
        self.assertIn("重点一", rendered["emphasis"])
        self.assertIn("保留人物表情", rendered["notes"])

    def test_review_gate_states_are_mutually_exclusive(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        helper_start = javascript.index("function reviewGateVisibility")
        helper_end = javascript.index("function renderContentReview")
        helper = javascript[helper_start:helper_end]
        executable = f"""
{helper}
process.stdout.write(JSON.stringify({{
  content: reviewGateVisibility('awaiting_content_review'),
  style: reviewGateVisibility('awaiting_style_selection'),
  running: reviewGateVisibility('running')
}}));
"""
        states = self.run_node_contract(executable)
        self.assertEqual(states["content"], {"content": True, "style": False})
        self.assertEqual(states["style"], {"content": False, "style": True})
        self.assertEqual(states["running"], {"content": False, "style": False})

    def test_form_gate_and_review_payload_are_separate_compatible_contracts(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        helper_start = javascript.index("function formGateVisibility")
        helper_end = javascript.index("function renderFormSelection", helper_start)
        helpers = javascript[helper_start:helper_end]
        executable = f"""
{helpers}
const rotated = {{
  job_id: 'abcdef123456',
  state: 'awaiting_form_asset_revalidation',
  status_revision: 8,
  current_generation_id: 'generation-new',
  current_form: 'solo_talk',
  current_presentation_mode: 'digital_human',
  form_selection: {{
    form_type: 'solo_talk',
    presentation_mode: 'digital_human',
    generation_id: 'generation-old'
  }},
  options: [{{
    form: 'solo_talk',
    presentation_mode: 'digital_human',
    presentation_modes: [{{mode: 'digital_human', available: true}}],
    conditions: ['frozen script'],
    required_assets: ['authorization'],
    missing_assets: [],
    authenticity_requirements: ['truthful'],
    authorization_requirements: ['authorized'],
    estimated_cost: {{currency: 'CNY', amount: 0}},
    preview_plan: 'local preview',
    fallback_event: {{fallback_plan: 'solo talk'}},
    qa_profile: {{standard: ['qa'], blocking_issues: []}},
    blocked: false
  }}],
  blocking: {{qa: ['fresh confirmation required'], revalidation_required: true}},
  revalidation: {{required: true, change_kind: 'authorization'}},
  confirmation_required: true
}};
const model = formReviewContract(rotated);
const request = formConfirmationPayload(rotated, model.candidates[0]);
process.stdout.write(JSON.stringify({{
  legacyReview: reviewGateVisibility('awaiting_form_asset_revalidation'),
  formStates: [
    formGateVisibility('awaiting_form_selection'),
    formGateVisibility('awaiting_form_asset_revalidation'),
    formGateVisibility('awaiting_style_selection')
  ],
  generation: model.generationId,
  blocking: model.blockingItems,
  candidateCount: model.candidates.length,
  canConfirm: model.canConfirm,
  canContinue: model.canContinue,
  request
}}));
"""
        result = self.run_node_contract(executable)
        self.assertEqual(result["legacyReview"], {"content": False, "style": False})
        self.assertEqual(result["formStates"], [True, True, False])
        self.assertEqual(result["generation"], "generation-new")
        self.assertEqual(result["blocking"], ["fresh confirmation required"])
        self.assertEqual(result["candidateCount"], 1)
        self.assertTrue(result["canConfirm"])
        self.assertFalse(result["canContinue"])
        self.assertEqual(
            result["request"],
            {
                "status_revision": 8,
                "generation_id": "generation-new",
                "form": "solo_talk",
                "presentation_mode": "digital_human",
                "accepted_cost_ceiling": 0,
            },
        )

    def test_content_review_request_disables_then_restores_actions_on_failure(
        self,
    ) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        disabled_start = javascript.index("function setContentReviewActionsDisabled")
        disabled_end = javascript.index("function reviewGateVisibility")
        disabled_helper = javascript[disabled_start:disabled_end]
        request_start = javascript.index("function splitReviewList")
        request_end = javascript.index(
            "$('#content-review-form').addEventListener", request_start
        )
        request_helpers = javascript[request_start:request_end]
        executable = f"""
class FormData {{
  constructor(values) {{ this.values = values; }}
  get(name) {{ return this.values[name] ?? ''; }}
}}
const controls = Object.fromEntries(
  ['#save-content-edits', '#regenerate-content-from-context', '#confirm-frozen-content']
    .map(selector => [selector, {{disabled: false}}])
);
const form = {{
  reportValidity: () => true,
  content_lane: '赛道',
  audience: '受众',
  video_direction: '方向',
  delivery_speed: '1.1',
  delivery_pitch: '0',
  delivery_emotion: 'natural_confident',
  delivery_energy: '3'
}};
const $ = selector => selector === '#content-review-form' ? form : controls[selector];
let currentOneClickJob = {{job_id: 'job-1', state: 'awaiting_content_review'}};
let disabledDuringRequest = [];
let toasts = [];
const api = async () => {{
  disabledDuringRequest = Object.values(controls).map(item => item.disabled);
  throw new Error('network failed');
}};
const showToast = message => toasts.push(message);
const renderOneClickJob = () => {{}};
{disabled_helper}
{request_helpers}
(async () => {{
  await saveContentReview(false);
  process.stdout.write(JSON.stringify({{
    disabledDuringRequest,
    disabledAfterFailure: Object.values(controls).map(item => item.disabled),
    toasts
  }}));
}})().catch(error => {{
  process.stderr.write(String(error.stack || error));
  process.exitCode = 1;
}});
"""
        behavior = self.run_node_contract(executable)
        self.assertEqual(behavior["disabledDuringRequest"], [True, True, True])
        self.assertEqual(behavior["disabledAfterFailure"], [False, False, False])
        self.assertEqual(behavior["toasts"], ["network failed"])

    def test_frontend_exposes_structured_auto_recovery(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        required_ids = (
            "one-click-recovery",
            "recovery-root-cause",
            "recovery-solution",
            "recovery-attempts",
            "recovery-paid-risk",
            "recovery-artifacts",
            "recovery-next-action",
            "recovery-next-time",
        )
        for element_id in required_ids:
            self.assertIn(f'id="{element_id}"', html)
        for state in (
            "diagnosing_failure",
            "auto_repair_waiting",
            "auto_repairing",
            "failed_needs_action",
        ):
            self.assertIn(state, javascript)
        self.assertIn("manual_retry_allowed", javascript)
        self.assertIn("renderOneClickRecovery", javascript)

    def test_one_click_monitor_polls_every_working_state_only(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        states_start = javascript.index("const oneClickWorkingStates")
        states_end = javascript.index("const oneClickTerminalFailureStates")
        monitor_start = javascript.index("async function monitorOneClickJob")
        monitor_end = javascript.index("function beginOneClickFeedback", monitor_start)
        executable = f"""
{javascript[states_start:states_end]}
let oneClickPollTimer = null;
let responseState = '';
let scheduled = [];
const api = async () => ({{state: responseState}});
const renderOneClickJob = () => {{}};
const showToast = () => {{}};
const fetchJobs = async () => {{}};
const loadViralAvatar = async () => {{}};
const $ = () => ({{classList: {{add() {{}}}}, textContent: ''}});
const clearTimeout = () => {{}};
const setTimeout = (callback, delay) => {{
  scheduled.push({{callbackType: typeof callback, delay}});
  return scheduled.length;
}};
{javascript[monitor_start:monitor_end]}

(async () => {{
  const results = {{}};
  const states = [
    'queued', 'running', 'diagnosing_failure', 'auto_repair_waiting',
    'auto_repairing', 'failed_needs_action', 'failed', 'paused',
    'awaiting_manual', 'awaiting_content_review', 'awaiting_style_selection',
    'succeeded'
  ];
  for (const state of states) {{
    responseState = state;
    scheduled = [];
    await monitorOneClickJob('behavior-contract');
    results[state] = scheduled;
  }}
  process.stdout.write(JSON.stringify(results));
}})().catch(error => {{
  process.stderr.write(String(error.stack || error));
  process.exitCode = 1;
}});
"""
        result = subprocess.run(
            ["node", "-"],
            input=executable,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        schedules = json.loads(result.stdout)
        for state in (
            "queued",
            "running",
            "diagnosing_failure",
            "auto_repair_waiting",
            "auto_repairing",
        ):
            self.assertEqual(
                schedules[state],
                [{"callbackType": "function", "delay": 1400}],
                f"{state} must schedule the next one-click poll",
            )
        for state in (
            "failed_needs_action",
            "failed",
            "paused",
            "awaiting_manual",
            "awaiting_content_review",
            "awaiting_style_selection",
            "succeeded",
        ):
            self.assertEqual(
                schedules[state],
                [],
                f"{state} must not schedule another one-click poll",
            )

    def test_next_video_direction_shows_progress_and_result_location(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn('id="next-video-result-heading"', html)
        self.assertIn('id="next-analysis-progress"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn('id="save-metrics-analysis"', html)
        self.assertIn("下一条方向生成结果", html)
        self.assertIn("正在合并平台留存、互动和线索数据", javascript)
        self.assertIn("scrollIntoView({behavior: 'smooth', block: 'start'})", javascript)
        self.assertIn("复制下一条方向", javascript)
        self.assertIn("生成结果保存在本任务中", javascript)

    def test_next_video_direction_renderer_handles_persisted_platform_time(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        start = javascript.index("function setNextAnalysisProgress")
        end = javascript.index("$$('[data-gate]')", start)
        renderer = javascript[start:end]
        result = self.run_node_contract(
            f"""
const nodes = {{
  '#next-video-analysis': {{className: '', innerHTML: '', dataset: {{}}}},
  '#next-analysis-progress': {{className: '', textContent: ''}},
}};
const $ = selector => nodes[selector];
const escapeHtml = value => String(value ?? '');
{renderer}
renderNextVideoAnalysis({{
  state: 'ready',
  source_updated_at: '2026-07-29T18:15:40+08:00',
  missing: [],
  signals: {{watch_source: 'creator_center:douyin'}},
  priorities: [{{level: 'P0', focus: '重做前3秒', action: '强结果前置'}}],
  next_video: {{direction: '清单型续篇', title: '标题', hook: '钩子', format: 'HyperFrames'}},
}});
console.log(JSON.stringify({{
  html: nodes['#next-video-analysis'].innerHTML,
  progress: nodes['#next-analysis-progress'].textContent,
}}));
"""
        )

        self.assertIn("清单型续篇", result["html"])
        self.assertIn("真实平台留存", result["html"])
        self.assertEqual(result["progress"], "分析完成，结果见下方")

    def test_ready_next_video_can_create_content_review_task(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn('id="source-script-review-label"', html)
        self.assertIn("采用此方向制作视频", javascript)
        self.assertIn("data-create-next-video", javascript)
        self.assertIn(
            "/next-video/create",
            javascript,
        )
        self.assertIn("正在锁定真实数据", javascript)
        self.assertIn("正在生成数据驱动口播稿", javascript)
        self.assertIn("showView('overview')", javascript)
        self.assertIn("renderOneClickJob(job)", javascript)
        self.assertIn("CONTENT_REVIEW_REQUIRED", javascript)
        self.assertIn("上一条成片口播稿", javascript)
        self.assertIn("retranscribe.classList.toggle('hidden', dataDriven)", javascript)

    def test_next_video_request_binds_source_scope_and_fails_closed_without_it(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        start = javascript.index("function buildDataDrivenNextVideoPayload")
        end = javascript.index("$('#next-video-analysis').addEventListener", start)
        helpers = javascript[start:end]
        result = self.run_node_contract(
            f"""
let requests = [];
const api = async (url, options) => {{
  requests.push({{url, body: JSON.parse(options.body)}});
  return {{job_id: 'next-job'}};
}};
{helpers}
const historical = buildDataDrivenNextVideoPayload(
  'source-job',
  {{ip_id: 'ip-a', content_lane_id: 'lane-a', requested_profile_version: 'current'}},
  {{render_job_id: 'source-job', ip_id: 'ip-a', content_lane_id: 'lane-a', profile_snapshot_id: 'snapshot-historical'}},
  'heygen_web_manual',
);
const fresh = buildDataDrivenNextVideoPayload(
  'source-job',
  {{ip_id: 'ip-b', content_lane_id: 'lane-b'}},
  null,
  'heygen_api_auto',
);
const missing = buildDataDrivenNextVideoPayload('source-job', {{}}, null, 'heygen_web_manual');
const historicalJob = await requestDataDrivenNextVideo('source-job', historical);
const missingJob = await requestDataDrivenNextVideo('source-job', missing);
console.log(JSON.stringify({{historical, fresh, missing, historicalJob, missingJob, requests}}));
"""
        )

        self.assertEqual(result["historical"]["ip_id"], "ip-a")
        self.assertEqual(result["historical"]["content_lane_id"], "lane-a")
        self.assertEqual(result["historical"]["profile_snapshot_id"], "snapshot-historical")
        self.assertNotIn("requested_profile_version", result["historical"])
        self.assertEqual(result["historical"]["digital_human_mode"], "heygen_web_manual")
        self.assertEqual(result["fresh"]["requested_profile_version"], "current")
        self.assertNotIn("profile_snapshot_id", result["fresh"])
        self.assertEqual(result["fresh"]["digital_human_mode"], "heygen_api_auto")
        self.assertNotIn("publish_allowed", result["historical"])
        self.assertIsNone(result["missing"])
        self.assertEqual(result["historicalJob"]["job_id"], "next-job")
        self.assertIsNone(result["missingJob"])
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["requests"][0]["body"], result["historical"])

    def test_next_video_ui_surfaces_validation_errors(self) -> None:
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn("error.status === 422", javascript)
        self.assertIn("IP 资料或冻结快照校验失败", javascript)

    def test_publish_ui_requires_platform_level_manual_confirmation(self) -> None:
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        javascript = (ROOT / "app/static/app.js").read_text(encoding="utf-8")

        self.assertIn('id="publish-target-confirmations"', html)
        self.assertIn("data-publish-target", javascript)
        self.assertIn("data-publish-target-confirmation", javascript)
        self.assertIn("confirmed_targets", javascript)
        self.assertIn("人工确认后发送", html)
        self.assertNotIn("confirm(`确认立即把当前成片自动发布", javascript)


if __name__ == "__main__":
    unittest.main()
