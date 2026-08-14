const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];

const steps = $$('.step');
const panels = $$('[data-panel]');
let currentJob = null;
let currentDetail = null;
let foundationState = null;
let platformState = null;
let runtimeCapabilities = null;
let publishPreflight = null;
let publishTargetSelection = new Set();
let publishTargetConfirmations = new Set();
let publishTargetSelectionJobId = '';
let currentImportJob = null;
let importPollTimer = null;
let currentOneClickJob = null;
let ipMemoryState = {ipId: '', laneId: '', summary: null};
let ipMemoryImportPreview = null;
let publishSourceOneClickJobId = '';
let mediaEngineState = null;
let oneClickPollTimer = null;
let currentIPVideoPlan = null;
let latestIPAutofill = null;
const completedImportJobs = new Set();
const loginPollTimers = new Map();
const expandedMetricsPlatforms = new Set();
let visibleScripts = [];
let toastTimer = null;

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function stripAnsi(value) {
  return String(value ?? '').replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, '');
}

function showToast(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.add('hidden'), 3800);
}

async function api(url, options = {}) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (_) {
    throw new Error('工作台后台未连接，正在尝试恢复；请稍后再点一次。');
  }
  let payload = {};
  try { payload = await response.json(); } catch (_) { payload = {}; }
  if (!response.ok) {
    const detail = payload.detail;
    const message = typeof detail === 'string'
      ? detail
      : (detail?.message || detail?.[0]?.msg || '操作失败');
    const error = new Error(message);
    error.status = response.status;
    error.code = detail?.code || detail?.[0]?.type || '';
    throw error;
  }
  return payload;
}

function showView(name) {
  steps.forEach(step => step.classList.toggle('active', step.dataset.view === name));
  panels.forEach(panel => panel.classList.toggle('hidden', panel.dataset.panel !== name));
  window.scrollTo({top: 0, behavior: 'smooth'});
  if (name === 'accounts') loadPlatformAccounts().catch(error => showToast(error.message));
  if (name === 'publish') refreshPreflight().catch(error => showToast(error.message));
  if (name === 'ip-memory' && ipMemoryState.ipId) loadIPMemory(ipMemoryState.ipId).catch(error => showToast(error.message));
}

steps.forEach(step => step.addEventListener('click', () => showView(step.dataset.view)));
$$('[data-go]').forEach(button => button.addEventListener('click', () => showView(button.dataset.go)));

function setFormValues(form, values) {
  if (!form || !values) return;
  Object.entries(values).forEach(([key, value]) => {
    const input = form.elements.namedItem(key);
    if (input && value != null && !input.value) input.value = value;
  });
}

function formatBytes(value) {
  const bytes = Number(value || 0);
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function renderImportJob(job) {
  currentImportJob = job.job_id;
  const progress = $('#link-progress');
  const bar = $('#link-progress-bar');
  const status = $('#link-status');
  const button = $('#link-form button[type=submit]');
  const retry = $('#link-retry');
  const percent = typeof job.percent === 'number' ? Math.max(0, Math.min(100, job.percent)) : null;
  progress.classList.remove('hidden');
  bar.style.width = percent == null ? '35%' : `${percent}%`;
  bar.classList.toggle('indeterminate', percent == null && ['queued', 'running'].includes(job.state));
  $('#link-progress-stage').textContent = job.message || '正在处理';
  $('#link-progress-size').textContent = job.total_bytes
    ? `${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`
    : formatBytes(job.downloaded_bytes);
  status.className = `inline-status${job.state === 'succeeded' ? ' success' : job.state === 'failed' ? ' error' : ''}`;
  status.textContent = job.state === 'succeeded'
    ? `${job.message}：${job.asset?.title || '素材已入库'}`
    : job.message;
  retry.classList.toggle('hidden', job.state !== 'failed' || !job.can_retry);
  button.disabled = ['queued', 'running'].includes(job.state);
  button.textContent = job.state === 'succeeded'
    ? '继续导入其他链接'
    : job.state === 'failed'
      ? '重新提交这条链接'
      : '后台下载中…';
}

async function monitorImportJob(jobId) {
  clearTimeout(importPollTimer);
  try {
    const job = await api(`/api/import-jobs/${encodeURIComponent(jobId)}`);
    renderImportJob(job);
    if (['queued', 'running'].includes(job.state)) {
      importPollTimer = setTimeout(() => monitorImportJob(jobId), 1200);
    } else if (job.state === 'succeeded' && !completedImportJobs.has(jobId)) {
      completedImportJobs.add(jobId);
      await loadFoundation();
      showToast(`链接素材已入库：${job.asset?.title || job.asset_id}`);
    }
  } catch (error) {
    $('#link-status').textContent = `进度读取失败：${error.message}`;
    importPollTimer = setTimeout(() => monitorImportJob(jobId), 2500);
  }
}

async function restoreLatestImportJob() {
  const result = await api('/api/import-jobs?limit=1');
  const latest = result.jobs?.[0];
  if (!latest) return;
  renderImportJob(latest);
  if (['queued', 'running'].includes(latest.state)) monitorImportJob(latest.job_id);
}

const oneClickStageOrder = ['import', 'transcribe_benchmark', 'analyze_benchmark', 'copy', 'audit', 'material_analysis', 'CONTENT_REVIEW_REQUIRED', 'FORM_SELECTION_REQUIRED', 'FORM_ASSET_REVALIDATION_REQUIRED', 'STYLE_SELECTION_REQUIRED', 'style_confirmed', 'digital_human', 'heygen_web_manual', 'verify_speech', 'hyperframes_plan', 'hyperframes_preview', 'hyperframes_render', 'hyperframes_qa', 'render_repair_required', 'complete'];
const oneClickStageDetails = {
  import: '仅临时读取 360p 对标音画，不进入素材库；分析完成后自动清除缓存。',
  transcribe_benchmark: '正在识别整条对标口播，生成完整逐字稿。',
  analyze_benchmark: '正在每 2.5 秒抽帧，用本机视觉模型同步拆解画面、要点、钩子和话术。',
  copy: '正在学习对标结构并原创生成标题、钩子和完整新口播稿。',
  audit: '正在审查风险表达并冻结唯一新稿，后续语音、字幕和剪辑只认这一版。',
  material_analysis: '正在识别人物口播、录屏、产品镜头和本地授权素材。',
  CONTENT_REVIEW_REQUIRED: '完整逐字稿、原创改写、事实素材和口播方向已准备；必须由你确认冻结内容后才会进入形式选择。',
  FORM_SELECTION_REQUIRED: '内容已冻结；请确认视频表现形式、呈现方式、素材授权、成本和QA边界。',
  FORM_ASSET_REVALIDATION_REQUIRED: '权威来源已轮换；旧确认失效，必须重验证素材并重新确认形式。',
  STYLE_SELECTION_REQUIRED: '对标、原创稿和素材分析已保存；必须由你确认风格后才会进入高成本制作。',
  style_confirmed: '风格与制作参数已记录，正在从确认断点继续。',
  digital_human: '正在用本人授权 Avatar 和克隆音色按冻结新稿生成数字人口播。',
  verify_speech: '正在转写数字人实际语音，与冻结新稿逐字核验；不一致就停止。',
  hyperframes_plan: '正在把已核验的数字人口播转换为 HyperFrames 可编辑场景、字幕和安全区任务。',
  hyperframes_preview: '正在生成所选风格的低成本预览和关键帧检查。',
  hyperframes_render: '正在使用本地 HyperFrames 渲染主版，FFmpeg 与 MoviePy 仅提供支撑能力。',
  hyperframes_qa: '正在检查身份、语音、字幕、安全区、黑帧、响度、封面和授权。',
  render_repair_required: 'HyperFrames 渲染需要修复；任务已保留在断点，不会静默换渲染器。',
  complete: '工作流已完成，正在等待你审核成片与发布信息。',
  failed: '任务没有继续执行；下面保留具体原因，可以修复后重新提交。'
};
const oneClickWorkingStates = new Set([
  'queued',
  'running',
  'diagnosing_failure',
  'auto_repair_waiting',
  'auto_repairing'
]);
const oneClickTerminalFailureStates = new Set(['failed', 'failed_needs_action']);
let oneClickLastStage = '';
let oneClickContentGateFocusedJobId = '';
let oneClickStyleGateFocusedJobId = '';
let oneClickFormGateFocusedJobId = '';
let oneClickSpeechGateFocusedJobId = '';

function formatRecoveryTime(value) {
  if (!value) return '未安排';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString('zh-CN', {hour12: false});
}

function renderOneClickRecovery(job) {
  const panel = $('#one-click-recovery');
  const summary = job.failure_summary;
  if (!panel) return;
  if (!summary || typeof summary !== 'object') {
    panel.classList.add('hidden');
    panel.removeAttribute('aria-busy');
    return;
  }
  const solution = summary.matched_solution && typeof summary.matched_solution === 'object'
    ? summary.matched_solution : {};
  const protectedArtifacts = Array.isArray(job.protected_artifacts) && job.protected_artifacts.length
    ? job.protected_artifacts : (Array.isArray(solution.required_artifacts) ? solution.required_artifacts : []);
  const attempts = Number(job.auto_recovery_attempts ?? summary.recovery_attempt ?? 0);
  const maxAttempts = Number(job.auto_recovery_max_attempts || 2);
  const paidRiskLabels = {
    none: '无',
    possible: '可能产生费用',
    confirmed: '已产生费用'
  };
  const stateLabels = {
    diagnosing_failure: '正在诊断',
    auto_repair_waiting: '等待自动修复',
    auto_repairing: '正在自动修复',
    failed_needs_action: '等待人工处理',
    failed: '任务失败'
  };
  $('#recovery-state').textContent = stateLabels[job.state] || '已记录';
  $('#recovery-root-cause').textContent = summary.root_cause || summary.category || '正在识别故障原因';
  $('#recovery-solution').textContent = solution.label || solution.description || '暂无匹配方案';
  $('#recovery-attempts').textContent = `${Math.max(0, attempts)} / ${Math.max(0, maxAttempts)}`;
  $('#recovery-paid-risk').textContent = paidRiskLabels[summary.paid_call_risk] || summary.paid_call_risk || '未确认';
  $('#recovery-artifacts').textContent = protectedArtifacts.length ? protectedArtifacts.join('、') : '暂无可复用产物';
  $('#recovery-next-action').textContent = summary.shortest_action || '请查看当前任务状态后再继续。';
  $('#recovery-next-time').textContent = formatRecoveryTime(job.next_recovery_at);
  panel.classList.remove('hidden');
  panel.setAttribute('aria-busy', String(oneClickWorkingStates.has(job.state)));
}

function activateContentReviewTab(tabName) {
  $$('[data-review-tab]').forEach(item => {
    item.classList.toggle('active', item.dataset.reviewTab === tabName);
  });
  $$('[data-review-view]').forEach(view => {
    view.classList.toggle('active', view.dataset.reviewView === tabName);
  });
}

function reviewValueText(value) {
  if (Array.isArray(value)) return value.map(reviewValueText).filter(Boolean).join('、');
  if (value && typeof value === 'object') {
    return Object.entries(value).map(([key, item]) => `${key}：${reviewValueText(item)}`).join('；');
  }
  return value == null ? '' : String(value);
}

function renderReviewList(values, emptyMessage) {
  const items = Array.isArray(values) ? values : [];
  if (!items.length) return `<p>${escapeHtml(emptyMessage)}</p>`;
  return `<ul class="review-detail-list">${items.map((item, index) => `
    <li><span>${index + 1}</span><p>${escapeHtml(reviewValueText(item))}</p></li>`).join('')}</ul>`;
}

function renderRewriteTimeline(items) {
  const timeline = Array.isArray(items) ? items : [];
  if (!timeline.length) return '<p class="review-empty">暂无时间轴。</p>';
  return `<ol class="review-timeline-list">${timeline.map(item => {
    const detail = [
      item.scene_intent ? `画面意图：${item.scene_intent}` : '',
      item.subtitle_emphasis ? `字幕重读：${item.subtitle_emphasis}` : '',
      item.editing_note ? `剪辑备注：${item.editing_note}` : ''
    ].filter(Boolean).join(' · ');
    return `<li><b>${escapeHtml(Number(item.start || 0).toFixed(2))}–${escapeHtml(Number(item.end || 0).toFixed(2))}s</b><p>${escapeHtml(item.text || '')}</p>${detail ? `<small>${escapeHtml(detail)}</small>` : ''}</li>`;
  }).join('')}</ol>`;
}

function renderBenchmarkAnalysisDetails(benchmark) {
  const groups = [
    ['timeline', '音画时间轴'],
    ['visual_nodes', '画面节点'],
    ['transitions', '转场'],
    ['pip_changes', '画中画变化'],
    ['subtitle_changes', '字幕变化'],
    ['emotion_changes', '情绪变化']
  ];
  return groups.map(([key, label]) => {
    const values = Array.isArray(benchmark?.[key]) ? benchmark[key] : [];
    return `<details ${key === 'timeline' ? 'open' : ''}><summary><b>${label}</b><small>${key} · ${values.length} 项</small></summary>${renderReviewList(values, `暂无${label}记录。`)}</details>`;
  }).join('');
}

function renderFactLedger(facts) {
  const entries = Array.isArray(facts) ? facts : [];
  return entries.map((item, index) => {
    const positions = Array.isArray(item.allowed_positions) ? item.allowed_positions : [];
    return `<section data-fact-index="${index}"><b>${escapeHtml(item.statement || '')}</b><p>来源：${escapeHtml(item.source || '待补充')}</p><p>允许位置：${escapeHtml(positions.join('、') || '待确认')}</p><div class="fact-confirmation-controls"><label><input type="checkbox" data-fact-confirmed="${index}" ${item.confirmed ? 'checked' : ''}>事实内容属实</label><label><input type="checkbox" data-fact-authorized="${index}" ${item.authorized ? 'checked' : ''}>我有权使用相关素材或表述</label></div><small>${item.authorized ? '素材已授权' : '授权待确认'} · ${item.confirmed ? '事实已确认' : '事实待确认'}</small></section>`;
  }).join('') || '<p>本条没有可直接使用的外部事实；未证实数字、案例和效果不会进入证据窗。</p>';
}

function setContentReviewActionsDisabled(disabled) {
  ['#save-content-edits', '#regenerate-content-from-context', '#confirm-frozen-content', '#retranscribe-benchmark'].forEach(selector => {
    const control = $(selector);
    if (control) control.disabled = disabled;
  });
}

function formGateVisibility(state) {
  return state === 'awaiting_form_selection' || state === 'awaiting_form_asset_revalidation';
}

function reviewGateVisibility(state) {
  return {
    content: state === 'awaiting_content_review',
    style: state === 'awaiting_style_selection'
  };
}

function renderContentReview(job) {
  const panel = $('#content-review-panel');
  const waiting = reviewGateVisibility(job.state).content;
  panel.classList.toggle('hidden', !waiting);
  setContentReviewActionsDisabled(!waiting);
  if (!waiting) return;
  const review = job.content_review || {};
  const dataDriven = job.initiated_by === 'data_driven_next';
  const dataSource = review.data_driven_source || job.data_driven_source || {};
  const dataBanner = $('#data-driven-review-source');
  dataBanner.classList.toggle('hidden', !dataDriven);
  const benchmarkTab = $('[data-review-tab="benchmark"]');
  benchmarkTab.textContent = dataDriven ? '上一条成片与数据' : '对标原稿';
  $('#source-script-review-label').textContent = dataDriven ? '上一条成片口播稿' : '对标视频完整原文案';
  const retranscribe = $('#retranscribe-benchmark');
  retranscribe.classList.toggle('hidden', dataDriven);
  if (dataDriven) {
    dataBanner.innerHTML = `<b>本稿依据真实发布数据生成</b><p>来源：${escapeHtml(dataSource.source_title || '上一条成片')} · 数据时间 ${escapeHtml(dataSource.source_analysis_updated_at || '--')}</p><small>数据只用于改进钩子、节奏、时长和CTA，不作为对外成绩宣传。</small>`;
  }
  const benchmark = review.benchmark || {};
  const completeness = benchmark.transcript_completeness || {};
  const rewrite = review.rewrite || {};
  const autofill = review.autofill || {};
  const sampleOnly = job.initiated_by === 'local_ui_verification';
  $('#transcript-completeness').innerHTML = dataDriven
    ? `<b>上一条成片与数据已锁定</b><span>源任务 ${escapeHtml(dataSource.source_job_id || job.source_job_id || '--')} · 修改依据见“修改分析”页。</span>`
    : sampleOnly
    ? '<b>界面验证样例</b><span>当前两句仅用于检查界面。提交真实链接后会读取整条视频，并展示全部 ASR 时间戳分段。</span>'
    : `<b>${completeness.all_segments_included ? '完整分段已载入' : '逐字稿需要复核'}</b><span>共 ${escapeHtml(completeness.segment_count || 0)} 段 · 最后时间戳 ${escapeHtml(Number(completeness.last_timestamp || 0).toFixed(2))} 秒${completeness.video_duration ? ` / 视频 ${escapeHtml(Number(completeness.video_duration).toFixed(2))} 秒` : ''} · ${completeness.reported_text_was_shorter ? '已用全部时间戳分段替换截短汇总' : '显示全部识别分段'}</span>`;
  $('#benchmark-original-transcript').value = benchmark.transcript || (dataDriven ? '上一条成片口播稿未归档' : '未识别到对标口播原稿');
  $('#benchmark-original-timeline').innerHTML = renderRewriteTimeline(benchmark.segments || []);
  $('#benchmark-analysis-details').innerHTML = renderBenchmarkAnalysisDetails(benchmark);
  const primary = rewrite.primary || {};
  const alternate = rewrite.alternate || {};
  $('#rewrite-comparison').innerHTML = `
    <section><span>${dataDriven ? '上一条成片口播' : '对标原稿'}</span><p>${escapeHtml(benchmark.transcript || '')}</p></section>
    <section><span>${escapeHtml(primary.label || '15–25秒主稿')} · 预计 ${escapeHtml(primary.estimated_seconds || 0)} 秒</span><p>${escapeHtml(primary.script || '')}</p>${renderRewriteTimeline(primary.timeline || [])}</section>
    <section><span>${escapeHtml(alternate.label || '45–60秒备选稿')} · 预计 ${escapeHtml(alternate.estimated_seconds || 0)} 秒</span><p>${escapeHtml(alternate.script || '')}</p>${renderRewriteTimeline(alternate.timeline || [])}<small>只供人工备选，不自动渲染。</small></section>`;
  $('#rewrite-change-analysis').innerHTML = (review.change_analysis || []).map(item => `
    <section><b>${escapeHtml(item.dimension || '修改说明')}</b><p><strong>保留：</strong>${escapeHtml((item.retained || []).join('；'))}</p><p><strong>修改：</strong>${escapeHtml(item.changed || '')}</p><p><strong>原因：</strong>${escapeHtml(item.reason || '')}</p><small>${escapeHtml(item.originality_boundary || '')} · ${escapeHtml(item.risk || '')}</small></section>`).join('') || '<p>暂无修改分析。</p>';
  $('#content-fact-ledger').innerHTML = renderFactLedger(review.fact_ledger || []);
  $('#content-subtitle-emphasis').innerHTML = renderReviewList(autofill.subtitle_emphasis, '暂无字幕重读词。');
  $('#content-visual-notes').innerHTML = renderReviewList(autofill.visual_notes, '暂无画面备注。');
  const materialEntries = Object.entries(review.material_summary || {});
  $('#content-material-summary').innerHTML = materialEntries.length
    ? `<h4>可用素材</h4>${materialEntries.map(([key, value]) => `<section><b>${escapeHtml(key)}</b><p>${escapeHtml(reviewValueText(value) || '无')}</p></section>`).join('')}`
    : '<h4>可用素材</h4><p>当前没有额外授权素材，制作时只使用已确认内容。</p>';
  const form = $('#content-review-form');
  ['title', 'hook', 'primary_script', 'alternate_script', 'description', 'cta'].forEach(name => {
    form.elements[name].value = autofill[name] || '';
  });
  form.elements.tags.value = (autofill.tags || []).join('，');
  form.elements.cover_variants.value = (autofill.cover_variants || []).join('\n');
  const accountContext = review.account_context || {};
  ['content_lane', 'audience', 'video_direction', 'core_point', 'desired_action', 'fact_boundary'].forEach(name => {
    form.elements[name].value = accountContext[name] || '';
  });
  const deliveryProfile = review.delivery_profile || {};
  form.elements.delivery_speed.value = deliveryProfile.speed ?? 1.10;
  form.elements.delivery_pitch.value = deliveryProfile.pitch ?? 0;
  form.elements.delivery_emotion.value = deliveryProfile.emotion || 'natural_confident';
  form.elements.delivery_energy.value = deliveryProfile.energy ?? 3;
  form.elements.delivery_emphasis.value = (deliveryProfile.emphasis_words || []).join('，');
  form.elements.delivery_pause_plan.value = (deliveryProfile.pause_plan || []).join('\n');
  form.elements.delivery_custom_direction.value = deliveryProfile.custom_direction || '';
}

function formList(values, emptyMessage) {
  const items = Array.isArray(values) ? values.filter(Boolean) : [];
  if (!items.length) return `<p>${escapeHtml(emptyMessage)}</p>`;
  return `<ul>${items.map(item => `<li>${escapeHtml(reviewValueText(item))}</li>`).join('')}</ul>`;
}

function formCandidateContract(candidate) {
  const card = candidate || {};
  const qa = card.qa_profile || {};
  const fallback = card.fallback_event || {};
  const presentationModes = Array.isArray(card.presentation_modes) ? card.presentation_modes : [];
  return {
    form: card.form || card.form_type || card.form_id || '',
    formId: card.form_id || '',
    displayName: card.display_name || card.form || card.form_type || '',
    summary: card.summary || '',
    recommended: !!card.recommended,
    presentationMode: card.presentation_mode || presentationModes.find(mode => mode.available)?.mode || '',
    presentationModes,
    conditions: card.conditions || card.applicable_conditions || card.applicable_when || [],
    requiredAssets: card.required_assets || [],
    missingAssets: card.missing_assets || [],
    authenticityRequirements: card.authenticity_requirements || card.truth_requirements || [],
    authorizationRequirements: card.authorization_requirements || [],
    authorizationRisk: card.authorization_risk || 'low',
    estimatedCost: card.estimated_cost || {},
    previewPlan: card.preview_plan || '',
    fallbackPlan: fallback.fallback_plan || card.fallback_plan || '',
    qaStandard: qa.standard || card.qa_standard || [],
    blockingIssues: qa.blocking_issues || card.block_reasons || [],
    blocked: !!card.blocked
  };
}

function formReviewContract(job) {
  const source = job || {};
  const selection = source.form_selection || {};
  const revalidation = source.revalidation || source.form_asset_revalidation || {};
  const blocking = source.blocking || {};
  const generationId = source.current_generation_id
    || source.authority_generation_id
    || source.generation_id
    || revalidation.to_generation_id
    || selection.generation_id
    || '';
  const candidates = (Array.isArray(source.options) ? source.options : (source.form_candidates || []))
    .map(formCandidateContract);
  const waiting = formGateVisibility(source.state);
  const currentForm = source.current_form || selection.form_type || '';
  const currentPresentationMode = source.current_presentation_mode || selection.presentation_mode || '';
  const confirmed = !!currentForm;
  const confirmedCurrent = confirmed && !!selection.generation_id && selection.generation_id === generationId;
  const confirmationRequired = !!source.confirmation_required
    || !!revalidation.required
    || waiting
    || (confirmed && !confirmedCurrent);
  const blockingItems = Array.isArray(blocking.qa)
    ? blocking.qa
    : (Array.isArray(source.blocking_issues) ? source.blocking_issues : []);
  return {
    selection,
    revalidation,
    generationId,
    candidates,
    currentForm,
    currentPresentationMode,
    confirmed,
    confirmedCurrent,
    confirmationRequired,
    blockingItems,
    canConfirm: waiting && candidates.some(card => !card.blocked),
    canContinue: confirmedCurrent && !confirmationRequired && source.state === 'queued'
  };
}

function formConfirmationPayload(job, candidate, presentationMode = '') {
  const review = formReviewContract(job);
  const card = candidate || {};
  return {
    status_revision: job.status_revision,
    generation_id: review.generationId || null,
    form: card.form,
    presentation_mode: presentationMode || card.presentationMode || 'digital_human',
    accepted_cost_ceiling: Number(card.estimatedCost?.amount || 0)
  };
}

function renderFormSelection(job) {
  const panel = $('#form-selection-panel');
  if (!panel) return;
  const review = formReviewContract(job);
  panel.classList.toggle('hidden', !(formGateVisibility(job.state) || review.confirmed || review.revalidation.required));
  if (panel.classList.contains('hidden')) return;
  $('#form-status-revision').textContent = job.status_revision ?? '--';
  $('#form-generation-id').textContent = review.generationId || '--';
  $('#form-current-selection').textContent = review.confirmed
    ? `${review.currentForm || '--'} / ${review.currentPresentationMode || '--'}`
    : '尚未确认';
  $('#form-revalidation-state').textContent = review.confirmationRequired ? '需要重新确认' : '当前有效';
  $('#form-gate-state').textContent = review.revalidation.required ? '重验证' : review.confirmed ? '已确认' : '待确认';
  const blocking = $('#form-blocking-state');
  const blockingItems = [
    ...review.blockingItems,
    ...(review.revalidation.required ? [`权威来源已轮换：${review.revalidation.change_kind || 'authority'}`] : [])
  ];
  blocking.classList.toggle('hidden', !blockingItems.length);
  blocking.innerHTML = blockingItems.length ? formList(blockingItems, '') : '';
  const candidates = review.candidates;
  $('#form-candidate-grid').innerHTML = candidates.map((card, index) => {
    const checked = review.currentForm ? review.currentForm === card.form : index === 0;
    return `<label class="form-candidate ${card.recommended ? 'recommended' : ''} ${card.blocked ? 'blocked' : ''}">
      <input type="radio" name="one_click_form" value="${escapeHtml(card.form)}" data-mode="${escapeHtml(card.presentationMode)}" ${checked ? 'checked' : ''} ${card.blocked ? 'disabled' : ''} />
      <span class="style-card-title"><b>${escapeHtml(card.displayName || card.form)}</b>${card.recommended ? '<i>推荐</i>' : ''}</span>
      <p>${escapeHtml(card.summary || '')}</p>
      <small><strong>适用：</strong>${escapeHtml(card.conditions.join(' · '))}</small>
      <small><strong>素材：</strong>${escapeHtml(card.requiredAssets.join(' / ') || '无额外素材')}；缺失 ${escapeHtml(card.missingAssets.join(' / ') || '无')}</small>
      <small><strong>真实性：</strong>${escapeHtml(card.authenticityRequirements.join('；') || '遵循冻结脚本')}</small>
      <small><strong>授权：</strong>${escapeHtml(card.authorizationRequirements.join('；') || '沿用当前授权')} · ${escapeHtml(card.authorizationRisk)}</small>
      <small><strong>成本：</strong>${escapeHtml(card.estimatedCost.currency || 'CNY')} ${escapeHtml(card.estimatedCost.amount ?? 0)} · ${escapeHtml(card.previewPlan)}</small>
      <small><strong>降级：</strong>${escapeHtml(card.fallbackPlan)}</small>
      <small><strong>QA：</strong>${escapeHtml(card.qaStandard.join(' / '))}</small>
      ${card.blocked ? `<em>${escapeHtml(card.blockingIssues.join('；'))}</em>` : ''}
    </label>`;
  }).join('') || '<p class="review-empty">当前没有可确认的形式候选。</p>';
  const confirmButton = $('#confirm-form-selection');
  const continueButton = $('#continue-production');
  confirmButton.disabled = !review.canConfirm;
  continueButton.disabled = !review.canContinue;
}

function renderStyleSelection(job) {
  const panel = $('#style-selection-panel');
  const waiting = reviewGateVisibility(job.state).style;
  panel.classList.toggle('hidden', !waiting);
  ['#refresh-style-candidates', '#adopt-recommended-style', '#confirm-style-selection'].forEach(selector => {
    $(selector).disabled = !waiting;
  });
  if (!waiting) return;
  $('#style-candidate-grid').innerHTML = (job.style_candidates || []).map((card, index) => `
    <label class="style-candidate ${card.recommended ? 'recommended' : ''}">
      <input type="radio" name="one_click_style" value="${escapeHtml(card.style_id)}" ${index === 0 ? 'checked' : ''} />
      <img src="/api/one-click/${encodeURIComponent(job.job_id)}/style-preview/${encodeURIComponent(card.style_id)}" alt="${escapeHtml(card.name_zh)} 分镜预览" />
      <span class="style-card-title"><b>${escapeHtml(card.name_zh)}</b>${card.recommended ? '<i>推荐</i>' : ''}</span>
      <p>${escapeHtml(card.summary)}</p>
      <small><strong>适用：</strong>${escapeHtml(card.suitable_for)}</small>
      <small><strong>剪辑：</strong>${escapeHtml((card.editing_features || []).join(' · '))}</small>
      <small><strong>能力：</strong>${escapeHtml((card.capabilities || []).join(' / '))}</small>
      <small><strong>预计：</strong>${escapeHtml(card.estimated_minutes)} 分钟 · ${card.paid_services?.length ? escapeHtml(card.paid_services.join('；')) : '本地处理，无付费 API'}</small>
      <em>${escapeHtml(card.recommendation_reason || '')}</em>
      <a href="/api/one-click/${encodeURIComponent(job.job_id)}/style-preview/${encodeURIComponent(card.style_id)}" target="_blank" rel="noopener">查看预览</a>
    </label>`).join('');
}

function renderHeyGenWebHandoff(job) {
  const panel = $('#heygen-web-handoff');
  const stage = $('[data-one-stage="heygen_web_manual"]');
  const handoff = job.manual_handoff || {};
  const awaitingManual = job.state === 'awaiting_manual' && handoff.state === 'awaiting_manual';
  panel.classList.toggle('hidden', !awaitingManual);
  stage.classList.toggle('hidden', job.digital_human_mode !== 'heygen_web_manual');
  if (!awaitingManual) return;
  $('#heygen-handoff-title').textContent = handoff.title || '';
  $('#heygen-handoff-avatar').textContent = handoff.avatar_id || '请在 HeyGen 网页选择本人 Avatar';
  $('#heygen-handoff-voice').textContent = handoff.voice_id || '请在 HeyGen 网页选择本人音色';
  $('#heygen-handoff-script').textContent = handoff.approved_script || '';
}

function renderSpeechManualReview(job) {
  const panel = $('#speech-manual-review');
  const waiting = job.state === 'needs_manual_review';
  panel.classList.toggle('hidden', !waiting);
  if (!waiting) return;
  const review = job.content_review || {};
  const delivery = review.delivery_profile || {};
  const verification = job.speech_verification || {};
  const applied = job.provider_applied_voice_settings
    || job.digital_human_binding?.provider_applied_voice_settings
    || {};
  const supported = {
    speed: delivery.speed ?? 1.10,
    pitch: delivery.pitch ?? 0
  };
  const directorOnly = {
    emotion: delivery.emotion || '未设置',
    energy: delivery.energy ?? '未设置',
    emphasis_words: delivery.emphasis_words || [],
    pause_plan: delivery.pause_plan || [],
    custom_direction: delivery.custom_direction || ''
  };
  const silence = verification.long_silence_diagnostics || {};
  $('#speech-review-revision').textContent = `第 ${review.content_revision || '--'} 版`;
  $('#speech-review-frozen-at').textContent = review.frozen_at || '未记录';
  $('#speech-review-director').textContent = JSON.stringify(directorOnly);
  $('#speech-review-supported').textContent = JSON.stringify(supported);
  $('#speech-review-applied').textContent = Object.keys(applied).length
    ? JSON.stringify(applied)
    : '未提供 Provider 实际应用证据';
  $('#speech-review-rate').textContent = verification.duration_seconds
    ? `${verification.characters_per_minute ?? '--'} 字符/分钟 · 目标 ${verification.target_characters_per_minute ?? '--'} · 偏差 ${Math.round(Number(verification.speed_deviation_ratio || 0) * 100)}%`
    : '时长不可用，无法验证语速';
  $('#speech-review-transcript').textContent = verification.transcript_match
    ? `匹配 · 相似度 ${Math.round(Number(verification.similarity || 0) * 100)}% · 覆盖 ${Math.round(Number(verification.coverage || 0) * 100)}%`
    : '不匹配，已硬阻断';
  $('#speech-review-pauses').textContent = silence.available
    ? `${silence.count || 0} 处长停顿 · ${JSON.stringify(silence.intervals || [])}`
    : '没有可验证的停顿时间戳';
  $('#speech-review-status').textContent = `${verification.status || 'needs_manual_review'} · ${job.message || '等待人工复核'}`;
  $('#speech-review-video').src = job.render_job_id
    ? `/api/jobs/${encodeURIComponent(job.render_job_id)}/files/digital-human-raw.mp4`
    : '';
  $('#approve-speech-review').dataset.jobId = job.job_id || '';
  $('#reject-speech-review').dataset.jobId = job.job_id || '';
  $('#approve-speech-review').disabled = !$('#speech-review-listened').checked;
}

function renderViralAvatar(profile) {
  const digital = profile.digital_human || {};
  const services = digital.services || {};
  $('#viral-avatar-role').textContent = profile.role || '选题总监 + 爆款编剧 + 口播导演 + 剪辑监制 + 发布助理';
  $('#viral-avatar-boundary').textContent = `${profile.promise_boundary || '优化爆款结构，不承诺真实流量结果'}；生成后停在审核页，不会擅自发布。`;
  const readiness = $('#viral-avatar-readiness');
  readiness.textContent = profile.ready
    ? '数字人主工作流已就绪'
    : profile.benchmark_ready
      ? (digital.preflight?.message || '还需配置数字人与克隆音色')
      : '还需一个对标链接';
  readiness.classList.toggle('warn', !profile.ready);
  $('#digital-human-name').textContent = digital.name || '本人数字人分身';
  $('#digital-human-appearance').textContent = digital.preflight?.avatar_id_configured
    ? '本人 Avatar ID 已配置'
    : '缺少本人 Avatar ID';
  $('#digital-human-voice').textContent = digital.voice?.label || '待配置本人克隆音色';
  $('#digital-human-provider').textContent = services.ready ? `${services.label || '所选引擎'}已就绪` : '数字人引擎待配置';
  $('#digital-human-provider-note').textContent = services.ready
    ? '可按冻结新稿进入数字人渲染'
    : '未就绪会阻止任务，不回退旧视频';
  const button = $('#viral-avatar-run');
  button.disabled = !profile.ready;
  button.textContent = profile.ready
    ? '一键生成数字人新口播'
    : (profile.benchmark_ready ? '请先补齐 Avatar、Voice ID 与凭据' : '请先补充一个对标链接');
  if (profile.latest_job && ['queued', 'running'].includes(profile.latest_job.state)) {
    button.disabled = true;
    button.textContent = 'AI 分身正在生成数字人新口播…';
  }
}

async function loadViralAvatar() {
  const profile = await api('/api/viral-avatar');
  renderViralAvatar(profile);
  return profile;
}

function renderMediaEngines(state) {
  mediaEngineState = state;
  const settings = state.settings || {};
  const form = $('#engine-settings-form');
  form.elements.digital_human_provider.value = settings.digital_human_provider || 'heygen';
  form.elements.static_visual_provider.value = settings.static_visual_provider || 'gpt_image';
  form.elements.visual_provider.value = settings.visual_provider || 'dreamina';
  form.elements.max_visual_clips.value = String(settings.max_visual_clips ?? 2);
  form.elements.digital_human_enabled.checked = settings.digital_human_enabled !== false;
  form.elements.static_visual_enabled.checked = settings.static_visual_enabled !== false;
  form.elements.visual_assets_enabled.checked = settings.visual_assets_enabled !== false;
  form.elements.heygen_avatar_id.value = settings.heygen?.avatar_id || '';
  form.elements.heygen_voice_id.value = settings.heygen?.voice_id || '';
  form.elements.openai_quality.value = settings.openai?.quality || 'medium';
  const engineItems = {
    heygen: state.digital_human?.heygen,
    heygem: state.digital_human?.heygem,
    gpt_image: state.static_visual?.gpt_image,
    dreamina: state.dynamic_visual?.dreamina || state.visual?.dreamina,
    grok: state.dynamic_visual?.grok || state.visual?.grok
  };
  Object.entries(engineItems).forEach(([id, item]) => {
    const element = $(`#${id.replace('_', '-')}-state`);
    if (!element || !item) return;
    element.textContent = item.ready ? '已就绪' : item.authenticated ? '已连接 · 待配置' : '待连接';
    element.className = item.ready ? 'ready' : 'pending';
    element.title = item.message || '';
  });
  const digitalReady = Boolean(state.primary_digital_human?.ready);
  const staticReady = Boolean(state.selected?.static_visual?.ready || settings.static_visual_provider === 'none');
  const dynamicReady = Boolean(state.selected?.dynamic_visual?.ready || state.selected?.visual?.ready || settings.visual_provider === 'none');
  const optionalReadyCount = [staticReady, dynamicReady].filter(Boolean).length;
  $('#engine-overall-state').textContent = digitalReady
    ? `数字人主链已就绪 · 辅助 ${optionalReadyCount}/2`
    : state.primary_digital_human?.message || '数字人主链待配置';
  $('#engine-overall-state').classList.toggle('warn', !digitalReady);
  $('#auto-source-name').textContent = digitalReady
    ? 'Avatar、克隆音色与 HeyGen 凭据已就绪'
    : state.primary_digital_human?.message || '数字人主链待配置';
}

function assertDigitalHumanPrimaryReady(state = mediaEngineState) {
  const primary = state?.primary_digital_human;
  if (!primary?.ready) {
    throw new Error(primary?.message || '请先配置本人 Avatar、克隆音色 Voice ID 与 HeyGen 凭据');
  }
}

async function loadMediaEngines() {
  const state = await api('/api/media-engines');
  renderMediaEngines(state);
  return state;
}

function engineSettingsPayload() {
  const form = $('#engine-settings-form');
  return {
    digital_human_provider: form.elements.digital_human_provider.value,
    static_visual_provider: form.elements.static_visual_provider.value,
    visual_provider: form.elements.visual_provider.value,
    max_static_images: Number(form.elements.max_visual_clips.value || 2),
    max_visual_clips: Number(form.elements.max_visual_clips.value || 2),
    digital_human_enabled: true,
    static_visual_enabled: form.elements.static_visual_enabled.checked,
    visual_assets_enabled: form.elements.visual_assets_enabled.checked,
    heygen: {
      avatar_id: form.elements.heygen_avatar_id.value.trim(),
      voice_id: form.elements.heygen_voice_id.value.trim(),
      resolution: '1080p'
    },
    openai: {
      ...(mediaEngineState?.settings?.openai || {}),
      model: 'gpt-image-2',
      size: '1024x1536',
      quality: form.elements.openai_quality.value,
      output_format: 'png'
    },
    grok: mediaEngineState?.settings?.grok || {},
    dreamina: mediaEngineState?.settings?.dreamina || {}
  };
}

async function saveEngineSettings(showMessage = true) {
  const state = await api('/api/media-engines/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(engineSettingsPayload())
  });
  renderMediaEngines(state);
  if (showMessage) showToast('总控路由已保存，下一条任务会按所选引擎执行。');
  return state;
}

$('#engine-settings-form').addEventListener('submit', event => {
  event.preventDefault();
  saveEngineSettings().catch(error => showToast(error.message));
});

$('#connect-heygen').addEventListener('click', async event => {
  const key = $('#heygen-api-key').value.trim();
  if (!key) return showToast('请在本机输入 HeyGen API Key。');
  event.currentTarget.disabled = true;
  try {
    await saveEngineSettings(false);
    const state = await api('/api/media-engines/heygen/connect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({api_key: key})});
    $('#heygen-api-key').value = '';
    renderMediaEngines(state);
    showToast('HeyGen 已真实验证；密钥不会显示在页面或任务文案中。');
  } catch (error) { showToast(error.message); }
  finally { event.currentTarget.disabled = false; }
});

$('#connect-grok').addEventListener('click', async event => {
  const key = $('#grok-api-key').value.trim();
  if (!key) return showToast('请在本机输入 xAI API Key。');
  event.currentTarget.disabled = true;
  try {
    const state = await api('/api/media-engines/grok/connect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({api_key: key})});
    $('#grok-api-key').value = '';
    renderMediaEngines(state);
    showToast('xAI 密钥已写入本机权限文件；下一条任务可调用 Grok Imagine。');
  } catch (error) { showToast(error.message); }
  finally { event.currentTarget.disabled = false; }
});

$('#connect-openai').addEventListener('click', async event => {
  const key = $('#openai-api-key').value.trim();
  if (!key) return showToast('请在本机输入 OpenAI API Key。');
  event.currentTarget.disabled = true;
  try {
    await saveEngineSettings(false);
    const state = await api('/api/media-engines/openai/connect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({api_key: key})});
    $('#openai-api-key').value = '';
    renderMediaEngines(state);
    showToast('GPT Image 2 已真实验证；下一条任务会先生成9:16关键帧。');
  } catch (error) { showToast(error.message); }
  finally { event.currentTarget.disabled = false; }
});

$('#login-dreamina').addEventListener('click', async event => {
  event.currentTarget.disabled = true;
  try {
    const login = await api('/api/media-engines/dreamina/login', {method: 'POST'});
    const box = $('#dreamina-login-box');
    box.innerHTML = `<a href="${escapeHtml(login.verification_uri)}" target="_blank" rel="noopener">打开即梦授权页</a><b>授权码：${escapeHtml(login.user_code)}</b><button type="button" class="secondary">我已授权，检查登录</button>`;
    box.classList.remove('hidden');
    box.querySelector('button').addEventListener('click', async checkEvent => {
      checkEvent.currentTarget.disabled = true;
      try {
        const state = await api('/api/media-engines/dreamina/check', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({device_code: login.device_code})});
        renderMediaEngines(state);
        box.classList.add('hidden');
        showToast('即梦 OAuth 登录已验证。');
      } catch (error) { showToast(error.message); }
      finally { checkEvent.currentTarget.disabled = false; }
    });
    window.open(login.verification_uri, '_blank', 'noopener');
  } catch (error) { showToast(error.message); }
  finally { event.currentTarget.disabled = false; }
});

function renderOneClickJob(job) {
  currentOneClickJob = job;
  renderIPSnapshotGate(job);
  const progress = $('#one-click-progress');
  const button = $('#one-click-form button[type=submit]');
  const avatarButton = $('#viral-avatar-run');
  const retryButton = $('#one-click-retry');
  const percent = Math.max(0, Math.min(100, Number(job.progress || 0)));
  renderHeyGenWebHandoff(job);
  renderContentReview(job);
  renderFormSelection(job);
  renderStyleSelection(job);
  renderSpeechManualReview(job);
  renderOneClickRecovery(job);
  const awaitingContent = job.state === 'awaiting_content_review';
  const awaitingForm = job.state === 'awaiting_form_selection' || job.state === 'awaiting_form_asset_revalidation';
  const awaitingStyle = job.state === 'awaiting_style_selection';
  const awaitingManual = job.state === 'awaiting_manual';
  const needsSpeechManual = job.state === 'needs_manual_review';
  const paused = job.state === 'paused';
  const working = oneClickWorkingStates.has(job.state);
  const terminalFailure = oneClickTerminalFailureStates.has(job.state);
  const rerenderButton = $('#rerender-selected-style');
  if (rerenderButton) {
    rerenderButton.disabled = !job.job_id || !['succeeded', 'render_repair_required', 'failed'].includes(job.state);
  }
  if (awaitingContent && oneClickContentGateFocusedJobId !== job.job_id) {
    oneClickContentGateFocusedJobId = job.job_id;
    activateContentReviewTab('benchmark');
    requestAnimationFrame(() => {
      $('#content-review-panel').scrollIntoView({behavior: 'smooth', block: 'start'});
    });
  } else if (!awaitingContent && oneClickContentGateFocusedJobId === job.job_id) {
    oneClickContentGateFocusedJobId = '';
  }
  if (awaitingForm && oneClickFormGateFocusedJobId !== job.job_id) {
    oneClickFormGateFocusedJobId = job.job_id;
    requestAnimationFrame(() => {
      $('#form-selection-panel').scrollIntoView({behavior: 'smooth', block: 'start'});
    });
  } else if (!awaitingForm && oneClickFormGateFocusedJobId === job.job_id) {
    oneClickFormGateFocusedJobId = '';
  }
  if (awaitingStyle && oneClickStyleGateFocusedJobId !== job.job_id) {
    oneClickStyleGateFocusedJobId = job.job_id;
    requestAnimationFrame(() => {
      $('#style-selection-panel').scrollIntoView({behavior: 'smooth', block: 'start'});
    });
  } else if (!awaitingStyle && oneClickStyleGateFocusedJobId === job.job_id) {
    oneClickStyleGateFocusedJobId = '';
  }
  if (needsSpeechManual && oneClickSpeechGateFocusedJobId !== job.job_id) {
    oneClickSpeechGateFocusedJobId = job.job_id;
    requestAnimationFrame(() => {
      $('#speech-manual-review').scrollIntoView({behavior: 'smooth', block: 'start'});
    });
  } else if (!needsSpeechManual && oneClickSpeechGateFocusedJobId === job.job_id) {
    oneClickSpeechGateFocusedJobId = '';
  }
  progress.classList.remove('hidden');
  progress.classList.toggle('running', working);
  progress.classList.toggle('failed', terminalFailure);
  progress.classList.toggle('succeeded', job.state === 'succeeded');
  $('#one-click-status').textContent = job.message || '正在处理';
  $('#one-click-percent').textContent = `${Math.round(percent)}%`;
  $('#one-click-progress-bar').style.width = `${percent}%`;
  $('#one-click-stage-detail').textContent = oneClickStageDetails[job.stage] || job.message || '正在读取任务状态。';
  const activeIndex = oneClickStageOrder.indexOf(job.stage);
  $$('[data-one-stage]').forEach(item => {
    const itemIndex = oneClickStageOrder.indexOf(item.dataset.oneStage);
    item.classList.toggle('done', job.state === 'succeeded' || (activeIndex >= 0 && itemIndex < activeIndex));
    const active = (working || awaitingContent || awaitingManual || awaitingStyle || needsSpeechManual) && itemIndex === activeIndex;
    item.classList.toggle('active', active);
    if (active && oneClickLastStage !== job.stage) {
      item.classList.remove('stage-entered');
      requestAnimationFrame(() => item.classList.add('stage-entered'));
    } else if (itemIndex !== activeIndex) {
      item.classList.remove('stage-entered');
    }
  });
  oneClickLastStage = job.stage || '';
  // Manual gates belong to the current task; they must not block starting a separate test task.
  button.disabled = working;
  button.classList.toggle('is-working', working);
  button.textContent = awaitingManual
    ? '等待导入 HeyGen 网页成片'
    : awaitingContent ? '等待你确认冻结内容'
    : awaitingForm ? '等待你确认视频形式'
    : awaitingStyle ? '等待你确认制作风格'
    : needsSpeechManual ? '语音 QA 等待人工复核'
    : working ? '后台正在处理本条任务…' : '按这条对标生成数字人新口播';
  if (avatarButton) {
    avatarButton.disabled = working;
    avatarButton.classList.toggle('is-working', working && job.initiated_by === 'viral_avatar');
    avatarButton.textContent = working && job.initiated_by === 'viral_avatar'
      ? 'AI 分身正在生成数字人新口播…'
      : '一键生成数字人新口播';
  }
  if (terminalFailure) {
    $('#one-click-status').textContent = job.message || '任务需要人工处理';
    $('#one-click-progress-bar').style.background = '#f04b2a';
    button.classList.remove('is-working');
    avatarButton?.classList.remove('is-working');
    const manualRetryAllowed = job.failure_summary?.manual_retry_allowed === true;
    retryButton.classList.toggle('hidden', !job.job_id || !manualRetryAllowed);
    if (job.job_id) retryButton.dataset.jobId = job.job_id;
    return;
  }
  retryButton.classList.add('hidden');
  $('#one-click-progress-bar').style.background = '';
  if (awaitingContent || awaitingManual || awaitingForm || awaitingStyle || needsSpeechManual) return;
  if (job.state === 'succeeded' && job.copy) renderOneClickResult(job);
}

function renderOneClickResult(job) {
  const copy = job.copy || {};
  bindOneClickResultToPublish(job).catch(error => showToast(error.message));
  const selectedStyle = job.style_selection || job.result?.style_selection || {};
  $('#one-click-title').textContent = copy.title || '';
  $('#one-click-hook').textContent = copy.hook || '';
  $('#one-click-script').textContent = copy.short_script || copy.shootable_script || '';
  $('#one-click-long-script').textContent = copy.long_script || '本次未生成长版人工备选';
  $('#selected-style-summary').innerHTML = selectedStyle.style_id
    ? `<b>${escapeHtml(selectedStyle.name_zh || selectedStyle.style_id)}</b><p>版本 ${escapeHtml(selectedStyle.style_version || '--')} · ${escapeHtml((selectedStyle.capabilities || []).join(' / '))}</p><small>${escapeHtml(JSON.stringify(selectedStyle.parameters || {}))}</small>`
    : '<p>历史任务没有风格选择元数据。</p>';
  const editor = copy.editor_recommendations || {};
  const riskHits = editor.publication_risk_hits || [];
  $('#one-click-editor-diagnostics').innerHTML = `
    <b>前2秒：${escapeHtml(editor.first_two_seconds || copy.hook || '等待诊断')}</b>
    <p>${escapeHtml(editor.diagnostic?.goal || '真实冲突、结果、数字凭证或工作流前置')}</p>
    <small>封面：${escapeHtml(editor.cover_formula || '家长一眼识别 + AI/Codex具体结果 + 不焦虑')}</small>
    ${riskHits.length ? `<p class="warn">公开适宜性需确认：${riskHits.map(escapeHtml).join('、')}</p>` : '<p>公开适宜性负样本：未命中</p>'}`;
  $('#one-click-provider').textContent = copy.provider?.startsWith('ollama:')
    ? `本机AI生成 · ${copy.provider.replace('ollama:', '')}`
    : '本机规则兜底生成 · 可直接使用';
  const terms = [
    ...(copy.keywords || []),
    ...(copy.tags || []).map(item => `#${item}`),
    ...(copy.related_terms || []),
    ...(copy.hotspot_associations || []).map(item => `关联话题：${item.term}`)
  ];
  $('#one-click-terms').innerHTML = [...new Set(terms)].map(item => `<i>${escapeHtml(item)}</i>`).join('');
  $('#one-click-patterns').innerHTML = (copy.benchmark_patterns || []).map(item => `<li>${escapeHtml(item)}</li>`).join('');
  renderBenchmarkDeepAnalysis(copy.benchmark_deep_analysis || job.result?.benchmark_deep_analysis);
  const audit = copy.compliance_audit || {};
  const auditLabel = audit.status === 'revised' ? '已自动修订' : audit.status === 'needs_review' ? '需重点确认' : '审查通过';
  $('#one-click-audit-score').textContent = `${audit.score ?? '--'}分 · ${auditLabel}`;
  $('#one-click-audit').innerHTML = `
    <p>${escapeHtml(audit.summary || '等待自动审查结果')}</p>
    <ul>${(audit.checks || []).map(item => `<li class="${item.passed ? 'pass' : 'warn'}">${item.passed ? '✓' : '!'} ${escapeHtml(item.name)}：${escapeHtml(item.detail)}</li>`).join('')}</ul>
    ${(audit.revisions || []).length ? `<small>已自动改写 ${audit.revisions.length} 处风险表达</small>` : '<small>没有发现需要自动改写的高风险表达</small>'}`;
  const style = copy.style_profile || {};
  $('#one-click-style').innerHTML = `
    <b>${escapeHtml(style.hook_style || '先给价值，再解释')}</b>
    <p>${escapeHtml(style.rhythm || '')}</p>
    <small>${escapeHtml(style.learning_boundary || '')}</small>`;
  $('#one-click-topics').innerHTML = (copy.topic_candidates || []).map(item => `
    <article class="${item.recommended ? 'recommended' : ''}">
      <i>${String(item.rank).padStart(2, '0')}</i><div><b>${escapeHtml(item.title)}</b><small>封面：${escapeHtml(item.cover)} · ${escapeHtml(item.reason)}</small></div><em>${escapeHtml(item.editor_signal_score ?? item.score)}分</em>
    </article>`).join('');
  const summary = copy.automation_summary || {};
  $('#one-click-visuals').innerHTML = `<b>${escapeHtml(summary.visual_beats || summary.visual_cards || 0)} 个高密度视觉节拍</b><p>平均 ${escapeHtml(summary.visual_beat_interval || '--')} 秒切换：大标题、对比、流程、数字、清单、证据窗、规则卡和安全区图</p><small>${escapeHtml(summary.bgm || '自动检查授权BGM')}</small>`;
  $('#one-click-platforms').innerHTML = Object.values(copy.platform_packages || {}).map(item => `<i title="${escapeHtml(item.strategy || '')}">${escapeHtml(item.name)}</i>`).join('');
  const plan = copy.production_plan || {};
  const planSummary = plan.summary || {};
  const actualBatches = job.result?.render_batches?.batches || plan.batches || [];
  $('#production-chain-score').textContent = actualBatches.length
    ? `${actualBatches.length}批 · ${planSummary.semantic_tasks || 0}项任务`
    : '等待新任务生成';
  $('#production-boundary').textContent = plan.professional_boundary || 'AI做执行，人做证据、语义和最终审美判断。';
  $('#safe-zone-rule').textContent = plan.safe_zone?.rule || '主体居中，证据在左，扩展标题在右；不满足构图时使用下方安全卡。';
  $('#production-batches').innerHTML = actualBatches.map(item => `
    <article><i>${String(item.batch).padStart(2, '0')}</i><div><b>${escapeHtml(item.label || `第${item.batch}批 · ${Number(item.start).toFixed(0)}-${Number(item.end).toFixed(1)}秒`)}</b><small>${escapeHtml(item.gate)}</small></div></article>`).join('');
  const beatPlan = plan.visual_beat_plan || job.result?.visual_beat_plan || {};
  const visualBeats = beatPlan.beats || [];
  $('#visual-beat-rule').textContent = beatPlan.rule || '数字人新口播连续，信息层每2.4–3.4秒切换。';
  $('#visual-beat-timeline').innerHTML = visualBeats.map(item => `
    <article data-beat-type="${escapeHtml(item.type || 'headline')}" title="口播：${escapeHtml(item.spoken_text || '')}">
      <time>${Number(item.start).toFixed(1)}–${Number(item.end).toFixed(1)}s</time>
      <i>${String(item.index || '').padStart(2, '0')}</i>
      <b>${escapeHtml(item.type_label || item.type || '视觉节拍')}</b>
      <strong>${escapeHtml(item.title || '')}</strong>
      <small>${escapeHtml(item.transition || 'fade')} · ${item.human_review_required ? '人工确认证据' : '自动执行'}</small>
    </article>`).join('');
  const beatTypes = beatPlan.summary?.type_counts || {};
  $('#visual-beat-legend').innerHTML = Object.entries(beatTypes)
    .filter(([, count]) => count)
    .map(([type, count]) => `<i data-beat-type="${escapeHtml(type)}">${escapeHtml(type)} × ${escapeHtml(count)}</i>`).join('');
  $('#semantic-tasks').innerHTML = (plan.tasks || []).slice(0, 50).map(item => `
    <article>
      <time>${Number(item.start).toFixed(1)}-${Number(item.end).toFixed(1)}s</time>
      <em>${escapeHtml(item.visual_mode)}</em>
      <b title="${escapeHtml(item.spoken_text)}">${escapeHtml(item.spoken_text)}</b>
      <small title="${escapeHtml(item.title_extension)}">扩展：${escapeHtml(item.title_extension)}</small>
      <strong class="${item.human_review_required ? 'review' : ''}">${item.human_review_required ? '人工确认证据' : 'AI可执行'}</strong>
    </article>`).join('');
  renderProductionRules(copy.production_rules || plan.rule_snapshot || {});
  $('#one-click-video').src = job.final_video_url || '';
  const digital = job.digital_human || job.result?.digital_human;
  const verification = job.speech_verification || job.result?.speech_verification || digital?.speech_verification;
  const digitalResult = $('#digital-human-result');
  if (digital) {
    const stateLabels = {
      succeeded: '真实成片已生成',
      rendered: '原片已生成 · 正在包装',
      ready_to_render: '引擎已就绪 · 等待任务',
      setup_required: '待连接引擎 · 尚未生成',
      failed: '真实渲染失败',
      disabled: '数字人输出已关闭',
      speech_verified: '新稿语音已核验'
    };
    const stateLabel = stateLabels[digital.state] || '数字人主版尚未生成';
    $('#digital-result-title').textContent = digital.output?.primary || '数字人新口播 HyperFrames 主版';
    $('#digital-result-message').textContent = digital.message || stateLabel;
    $('#digital-result-appearance').textContent = digital.preflight?.avatar_id_configured ? '本人 Avatar 已验证' : '尚未验证';
    $('#digital-result-voice').textContent = digital.voice?.label || '本人克隆音色';
    $('#digital-result-script').textContent = verification?.passed
      ? `通过 · 相似度 ${Math.round(Number(verification.similarity || 0) * 100)}%`
      : '未通过';
    $('#digital-result-provider').textContent = stateLabel;
    const staticVisuals = job.static_visual_materials || job.result?.static_visual_materials || {};
    const visuals = job.visual_materials || job.result?.visual_materials || {};
    const generatedImages = (staticVisuals.images || []).filter(item => item.state === 'generated').length;
    const generatedClips = (visuals.clips || []).filter(item => item.state === 'generated').length;
    const inserted = Boolean(visuals.inserted_into_video || staticVisuals.inserted_into_video);
    $('#visual-engine-result').innerHTML = `<b>可选视觉：${escapeHtml(staticVisuals.provider || '静态未选择')} → ${escapeHtml(visuals.provider || '动态未选择')}</b><span>关键帧：${escapeHtml(staticVisuals.message || staticVisuals.state || '未执行')}；动态：${escapeHtml(visuals.message || visuals.state || '未执行')}</span><small>${generatedImages} 张关键帧 · ${generatedClips} 个动态镜头 · ${inserted ? '已插入数字人主版' : '未插入'} · AI素材不作事实证据</small>`;
    digitalResult.classList.remove('hidden');
  } else {
    digitalResult.classList.add('hidden');
  }
  const coverJobId = job.review_job_id || job.render_job_id || '';
  const inlineCoverManifest = job.result?.cover_manifest || job.cover_manifest || {};
  renderCoverGallery($('#one-click-covers'), inlineCoverManifest, coverJobId);
  if (!inlineCoverManifest?.variants?.length && coverJobId) {
    api(`/api/jobs/${encodeURIComponent(coverJobId)}`).then(detail => {
      renderCoverGallery($('#one-click-covers'), detail.cover_manifest || {}, coverJobId);
    }).catch(() => {});
  }
  $('#one-click-result').classList.remove('hidden');
}

function summaryBlock(value) {
  if (Array.isArray(value)) {
    return value.length
      ? `<ul>${value.map(item => `<li>${escapeHtml(item)}</li>`).join('')}</ul>`
      : '<p>暂无可确认结论</p>';
  }
  return `<p>${escapeHtml(value || '暂无可确认结论')}</p>`;
}

function renderBenchmarkDeepAnalysis(analysis) {
  const panel = $('#benchmark-deep-analysis');
  if (!panel || !analysis) {
    panel?.classList.add('hidden');
    return;
  }
  const summary = analysis.summary || {};
  const providers = analysis.providers || {};
  const timeline = analysis.timeline || [];
  $('#benchmark-analysis-provider').textContent = providers.vision?.startsWith('ollama:')
    ? `本机视觉 · ${providers.vision.replace('ollama:', '')}`
    : '本机抽帧 · 规则分析';
  $('#benchmark-analysis-stats').innerHTML = [
    `完整时长 ${Number(analysis.duration_seconds || 0).toFixed(1)} 秒`,
    `每 ${Number(analysis.interval_seconds || 2.5).toFixed(1)} 秒一格`,
    `${analysis.frame_count || timeline.length} 个画面节点`,
    '临时缓存已自动清除'
  ].map(item => `<i>${escapeHtml(item)}</i>`).join('');
  $('#benchmark-hook-summary').innerHTML = summaryBlock(summary.hook);
  $('#benchmark-structure-summary').innerHTML = summaryBlock(summary.content_structure);
  $('#benchmark-talking-points').innerHTML = summaryBlock(summary.talking_points);
  $('#benchmark-rhetoric').innerHTML = summaryBlock(summary.rhetoric);
  $('#benchmark-visual-rules').innerHTML = summaryBlock([
    ...(summary.visual_patterns || []),
    ...(summary.reusable_rules || [])
  ]);
  $('#benchmark-full-transcript').textContent = analysis.transcript?.text || '';
  $('#benchmark-analysis-timeline').innerHTML = timeline.map(item => `
    <article>
      <time>${Number(item.start || 0).toFixed(1)}–${Number(item.end || 0).toFixed(1)}s</time>
      <em>${escapeHtml(item.content_role || '解释/推进')}</em>
      <b>${escapeHtml(item.spoken_text || '这一段无清晰口播')}</b>
      <p>${escapeHtml(item.visual || '画面待复核')}</p>
      <small>${escapeHtml(item.attention_device || '纯口播')} · ${escapeHtml(item.transition || '稳定')} · 屏幕字：${escapeHtml(item.screen_text || '不可确认')}</small>
    </article>`).join('');
  panel.classList.remove('hidden');
}

function renderCoverGallery(container, manifest, jobId) {
  if (!container) return;
  const variants = manifest?.variants || [];
  if (!variants.length || !jobId) {
    container.innerHTML = '<small>当前旧任务只有普通抽帧封面；重新生成后自动升级为三张网感封面。</small>';
    return;
  }
  container.innerHTML = variants.map(item => `
    <button type="button" class="cover-choice ${item.selected ? 'selected' : ''}" data-cover-file="${escapeHtml(item.filename)}" title="${escapeHtml(item.reason || '')}">
      <img src="/api/jobs/${encodeURIComponent(jobId)}/files/${encodeURIComponent(item.filename)}" alt="${escapeHtml(item.label || '封面候选')}" />
      <b>${escapeHtml(item.label || `候选${item.rank}`)}</b>
      ${manifest.version >= 2 ? `<small>${item.hand_detected ? '表情·直视·手势通过' : '未检测到完整手势·请复核'}</small>` : ''}
    </button>`).join('');
  container.querySelectorAll('.cover-choice').forEach(button => button.addEventListener('click', async () => {
    if (button.classList.contains('selected')) return;
    try {
      const updated = await api(`/api/jobs/${encodeURIComponent(jobId)}/cover`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filename: button.dataset.coverFile})
      });
      renderCoverGallery(container, updated, jobId);
      if ($('#review-covers') !== container && currentJob === jobId) renderCoverGallery($('#review-covers'), updated, jobId);
      showToast('主封面已切换；仍需成片与发布确认后才会发布。');
    } catch (error) {
      showToast(error.message || '封面切换失败');
    }
  }));
}

function renderProductionRules(library) {
  const rules = Array.isArray(library) ? library : (library.rules || []);
  $('#production-rules').innerHTML = rules.slice(0, 10).map(item => `
    <article><i>${item.source === 'correction' ? '本次纠错' : '系统规则'} · ${escapeHtml(item.category)}</i><b>${escapeHtml(item.rule)}</b><small>触发：${escapeHtml(item.trigger)}</small></article>`).join('');
}

async function monitorOneClickJob(jobId) {
  clearTimeout(oneClickPollTimer);
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}`);
    renderOneClickJob(job);
    if (oneClickWorkingStates.has(job.state)) {
      oneClickPollTimer = setTimeout(() => monitorOneClickJob(jobId), 1400);
    } else if (job.state === 'awaiting_content_review') {
      showToast('完整逐字稿和原创改写已准备，请先复核并确认冻结内容。');
    } else if (job.state === 'awaiting_style_selection') {
      showToast('对标、原创稿和素材分析已准备，请查看详情并确认 HyperFrames 制作风格。');
    } else if (job.state === 'awaiting_manual') {
      showToast('冻结稿已准备，请使用 HeyGen 网页订阅额度生成，下载 MP4 后导回当前任务。');
    } else if (job.state === 'needs_manual_review') {
      showToast('语音 QA 需要人工复核，任务已停住且不会重复调用付费数字人。');
    } else if (job.state === 'succeeded') {
      await fetchJobs();
      const digitalState = job.digital_human?.state || job.result?.digital_human?.state;
      showToast(digitalState === 'succeeded'
        ? '新文案、克隆音色数字人口播和 HyperFrames 主版均已真实生成。'
        : '数字人主版未完成，任务不会回退到旧真人口播。');
      await loadViralAvatar().catch(() => {});
    }
  } catch (error) {
    $('#one-click-progress').classList.add('running');
    $('#one-click-status').textContent = '后台连接短暂中断，正在自动重连…';
    $('#one-click-stage-detail').textContent = error.message;
    oneClickPollTimer = setTimeout(() => monitorOneClickJob(jobId), 2600);
  }
}

function beginOneClickFeedback(initiatedBy) {
  oneClickLastStage = '';
  renderOneClickJob({
    state: 'running',
    stage: 'import',
    progress: 2,
    initiated_by: initiatedBy,
    message: initiatedBy === 'viral_avatar'
      ? 'AI分身已启动，正在选择对标并准备原创新稿…'
      : '已收到点击，正在连接后台并创建任务…'
  });
  $('#one-click-result').classList.add('hidden');
  $('#one-click-progress').scrollIntoView({behavior: 'smooth', block: 'nearest'});
}

async function restoreLatestOneClickJob() {
  const result = await api('/api/one-click-jobs?limit=1');
  const latest = result.jobs?.[0];
  if (!latest) return;
  renderOneClickJob(latest);
  if (oneClickWorkingStates.has(latest.state)) monitorOneClickJob(latest.job_id);
}

function platformSettingsMarkup(platform, settings = {}) {
  if (platform === 'bilibili') {
    return `<label>B站分区ID<input type="number" min="1" data-setting="tid" value="${escapeHtml(settings.tid || 249)}" /></label>`;
  }
  if (platform === 'tencent') {
    return `<label>视频号原创分类<input data-setting="category" value="${escapeHtml(settings.category || '教育')}" /></label>`;
  }
  if (platform === 'youtube') {
    const visibility = settings.visibility || 'public';
    return `<label>公开度<select data-setting="visibility"><option value="public" ${visibility === 'public' ? 'selected' : ''}>公开</option><option value="unlisted" ${visibility === 'unlisted' ? 'selected' : ''}>不公开列出</option><option value="private" ${visibility === 'private' ? 'selected' : ''}>私密</option></select></label><label>播放列表<input data-setting="playlist" value="${escapeHtml(settings.playlist || '')}" placeholder="可留空" /></label>`;
  }
  return '<p class="setting-note">使用平台默认视频发布参数</p>';
}

function renderPlatformAccounts(state) {
  platformState = state;
  const accounts = Object.values(state.accounts || {});
  const publisher = state.publisher || runtimeCapabilities?.publishing || {};
  const publishingEnabled = Boolean(publisher.enabled || runtimeCapabilities?.publishing?.enabled);
  $('#account-ready-score').textContent = `${state.ready_count || 0} / ${state.enabled_count || 0}`;
  const supervisor = state.supervisor?.running ? '巡检守护已启动' : '巡检守护等待服务启动';
  $('#account-summary').textContent = publishingEnabled
    ? `${accounts.length} 个平台可接入，已启用 ${state.enabled_count || 0} 个，通过预检 ${state.ready_count || 0} 个；${supervisor}，自动巡检 ${state.monitor?.monitored_count || 0} 个。`
    : (publisher.message || '本地发布适配器未启用；账号信息仅保留为本地配置，不会登录或上传。');
  $('#account-cards').innerHTML = accounts.map(item => {
    const loginPending = item.login_state === 'pending' || item.login_state === 'checking';
    const statusClass = item.valid === true && item.cookie_present && !item.stale ? 'ready' : (item.valid === false || item.stale ? 'invalid' : 'waiting');
    const statusText = item.stale
      ? item.session_health_message
      : item.valid === true && item.cookie_present
      ? '登录有效'
      : (loginPending ? item.status_message : (item.cookie_present ? item.status_message : (item.status_message || '未登录')));
    const loginLabel = item.login_state === 'checking' ? '自动验证中…' : (item.login_state === 'pending' ? '等待扫码…' : '登录 / 扫码');
    return `<article class="platform-card" data-platform-card="${escapeHtml(item.platform)}">
      <div class="platform-card-head"><span class="platform-logo">${escapeHtml(item.short)}</span><div><h3>${escapeHtml(item.name)}</h3><p>${escapeHtml(item.description)}</p></div><label class="platform-switch"><input type="checkbox" data-account-field="enabled" ${item.enabled ? 'checked' : ''} /><span></span></label></div>
      <label>账号别名<input data-account-field="account" value="${escapeHtml(item.account)}" placeholder="仅字母、数字、_、-" /></label>
      <div class="platform-settings">${platformSettingsMarkup(item.platform, item.settings)}</div>
      <div class="account-session-controls"><label><input type="checkbox" data-account-field="session_monitor_enabled" ${item.session_monitor_enabled ? 'checked' : ''} />定时自动巡检</label><label><input type="checkbox" data-account-field="auto_recover" ${item.auto_recover ? 'checked' : ''} />失效后拉起登录</label></div>
      <div class="platform-card-foot"><span class="platform-state ${statusClass}"><i></i>${escapeHtml(statusText)}</span><div><button type="button" class="secondary platform-login" data-platform="${escapeHtml(item.platform)}" ${publishingEnabled ? '' : 'disabled'}>${escapeHtml(loginLabel)}</button><button type="button" class="secondary platform-check" data-platform="${escapeHtml(item.platform)}" ${publishingEnabled ? '' : 'disabled'}>检查</button></div></div>
      <small>${item.last_checked ? `最近检查：${escapeHtml(item.last_checked)}` : '尚未执行登录有效性检查'}${item.next_check_at ? ` · 下次：${escapeHtml(item.next_check_at)}` : ''}</small>
    </article>`;
  }).join('');
  $$('.platform-login').forEach(button => button.addEventListener('click', () => loginPlatform(button.dataset.platform, button)));
  $$('.platform-check').forEach(button => button.addEventListener('click', () => checkPlatform(button.dataset.platform, button)));
  $$('[data-account-field=auto_recover]').forEach(input => input.addEventListener('change', () => {
    if (input.checked) input.closest('[data-platform-card]').querySelector('[data-account-field=session_monitor_enabled]').checked = true;
  }));
  renderPublishTargets();
  renderPublishAccountSummary(state, publishPreflight);
}

function publishAccountStatus(item) {
  if (!item.enabled) return {className: 'disabled', label: '未启用'};
  if (item.stale) return {className: 'warning', label: '检查已过期'};
  if (item.valid === true && item.cookie_present) return {className: 'ready', label: '登录有效'};
  if (item.cookie_present) return {className: 'warning', label: item.status_message || '需要重新检查'};
  return {className: 'invalid', label: item.status_message || '未登录'};
}

function renderPublishAccountSummary(state = platformState, preflight = publishPreflight) {
  const container = $('#publish-account-summary');
  if (!container) return;
  const publisher = preflight?.publisher || state?.publisher || runtimeCapabilities?.publishing || {};
  if (!publisher.enabled) {
    container.innerHTML = `<span>${escapeHtml(publisher.message || '本地发布适配器未启用；不会登录或上传。')}</span>`;
    return;
  }
  const accounts = Object.values(state?.accounts || {}).filter(item => item.enabled);
  if (!accounts.length) {
    container.innerHTML = '<span>尚未启用发布账号，请进入账号管理完成配置。</span>';
    return;
  }
  const blockers = new Set(preflight?.blockers || []);
  container.innerHTML = accounts.map(item => {
    const status = publishAccountStatus(item);
    const checked = item.last_checked
      ? `最近检查：${escapeHtml(item.last_checked)}`
      : '尚未执行登录有效性检查';
    const blocker = [...blockers].find(text => String(text).includes(item.name));
    return `<article class="publish-account-row ${status.className}">
      <div class="publish-account-identity"><span class="platform-logo">${escapeHtml(item.short)}</span><div><b>${escapeHtml(item.name)} · ${escapeHtml(item.account)}</b><small>${checked}${blocker ? ` · ${escapeHtml(blocker)}` : ''}</small></div></div>
      <div class="publish-account-actions"><strong>${escapeHtml(status.label)}</strong><button type="button" class="secondary" data-publish-account-check="${escapeHtml(item.platform)}">重新检查</button></div>
    </article>`;
  }).join('');
  $$('[data-publish-account-check]').forEach(button => button.addEventListener('click', async () => {
    await checkPlatform(button.dataset.publishAccountCheck, button);
  }));
}

function collectAccountPayload() {
  const accounts = {};
  $$('[data-platform-card]').forEach(card => {
    const platform = card.dataset.platformCard;
    const settings = {};
    card.querySelectorAll('[data-setting]').forEach(input => {
      settings[input.dataset.setting] = input.type === 'number' ? Number(input.value) : input.value;
    });
    accounts[platform] = {
      account: card.querySelector('[data-account-field=account]').value.trim(),
      enabled: card.querySelector('[data-account-field=enabled]').checked,
      session_monitor_enabled: card.querySelector('[data-account-field=session_monitor_enabled]').checked,
      auto_recover: card.querySelector('[data-account-field=auto_recover]').checked,
      settings
    };
  });
  return {accounts};
}

async function loadPlatformAccounts() {
  const [state, capabilities] = await Promise.all([
    api('/api/platforms/accounts'),
    api('/api/runtime/capabilities')
  ]);
  runtimeCapabilities = capabilities;
  renderPlatformAccounts(state);
  await refreshPreflight();
}

async function saveAccounts(notify = true) {
  const payload = collectAccountPayload();
  const state = await api('/api/platforms/accounts', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
  renderPlatformAccounts(state);
  await refreshPreflight();
  if (notify) showToast('账号矩阵已保存。');
  return state;
}

async function loginPlatform(platform, button) {
  button.disabled = true;
  try {
    const state = await saveAccounts(false);
    const account = state.accounts[platform].account;
    const result = await api(`/api/platforms/${encodeURIComponent(platform)}/login`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({account})});
    showToast(result.message);
    await loadPlatformAccounts();
    monitorPlatformLogin(platform);
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; }
}

function monitorPlatformLogin(platform, attempt = 0) {
  const previous = loginPollTimers.get(platform);
  if (previous) clearTimeout(previous);
  const timer = setTimeout(async () => {
    try {
      const state = await api('/api/platforms/accounts');
      renderPlatformAccounts(state);
      await refreshPreflight();
      const item = state.accounts?.[platform];
      if (!item) return loginPollTimers.delete(platform);
      if (item.valid === true && item.cookie_present && item.login_state === 'succeeded') {
        loginPollTimers.delete(platform);
        showToast(`${item.name}扫码成功，账号已自动检测为登录有效。`);
        return;
      }
      if (item.login_state === 'failed') {
        loginPollTimers.delete(platform);
        showToast(item.status_message || `${item.name}登录未完成，请重试。`);
        return;
      }
      if (attempt >= 210) {
        loginPollTimers.delete(platform);
        showToast(`${item.name}仍在等待扫码确认，可点击“检查”查看最新状态。`);
        return;
      }
      monitorPlatformLogin(platform, attempt + 1);
    } catch (error) {
      if (attempt < 210) monitorPlatformLogin(platform, attempt + 1);
      else loginPollTimers.delete(platform);
    }
  }, attempt === 0 ? 1000 : 2000);
  loginPollTimers.set(platform, timer);
}

async function checkPlatform(platform, button) {
  button.disabled = true;
  button.textContent = '检查中…';
  try {
    const state = await saveAccounts(false);
    const account = state.accounts[platform].account;
    const result = await api(`/api/platforms/${encodeURIComponent(platform)}/check`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({account})});
    showToast(result.message);
    await loadPlatformAccounts();
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '检查'; }
}

async function refreshPreflight() {
  publishPreflight = await api('/api/platforms/preflight');
  if (publishPreflight.publisher) {
    runtimeCapabilities = {...(runtimeCapabilities || {}), publishing: publishPreflight.publisher};
  }
  const publisher = publishPreflight.publisher || runtimeCapabilities?.publishing || {};
  const status = !publisher.enabled
    ? (publisher.message || '本地发布适配器未启用。')
    : publishPreflight.ready
    ? `${publishPreflight.ready_count}/${publishPreflight.enabled_count} 个启用账号全部通过，可以全网发布。`
    : (publishPreflight.blockers?.join('；') || '请至少启用一个平台。');
  $('#preflight-status').textContent = status;
  $('#preflight-status').classList.toggle('success', Boolean(publishPreflight.ready));
  $('#publish-preflight').textContent = status;
  $('#publish-preflight').classList.toggle('success', Boolean(publishPreflight.ready));
  renderPublishTargets();
  renderPublishAccountSummary(platformState, publishPreflight);
  updatePublishButton();
  return publishPreflight;
}

function renderPublishTargets() {
  if (!platformState) return;
  const publisher = publishPreflight?.publisher || platformState.publisher || runtimeCapabilities?.publishing || {};
  if (!publisher.enabled) {
    publishTargetSelection = new Set();
    publishTargetConfirmations = new Set();
    $('#publish-targets').innerHTML = '<span>本地发布适配器未启用</span>';
    renderPublishTargetConfirmations();
    updatePublishButton();
    return;
  }
  const enabled = Object.values(platformState.accounts || {}).filter(item => item.enabled);
  const published = new Set(currentDetail?.published_platforms || []);
  const pending = enabled.filter(item => !published.has(item.platform));
  if (publishTargetSelectionJobId !== (currentDetail?.job_id || '')) {
    publishTargetSelectionJobId = currentDetail?.job_id || '';
    publishTargetSelection = new Set(pending.map(item => item.platform));
    publishTargetConfirmations = new Set();
  } else {
    publishTargetSelection = new Set(
      [...publishTargetSelection].filter(platform => pending.some(item => item.platform === platform))
    );
    publishTargetConfirmations = new Set(
      [...publishTargetConfirmations].filter(platform => publishTargetSelection.has(platform))
    );
  }
  $('#publish-targets').innerHTML = enabled.length
    ? enabled.map(item => {
      const isPublished = published.has(item.platform);
      const isReady = item.valid === true && item.cookie_present && !item.stale;
      if (isPublished) {
        return `<span class="published">${escapeHtml(item.name)} · ${escapeHtml(item.account)} · 已发布</span>`;
      }
      return `<label class="publish-target-option ${isReady ? 'ready' : 'not-ready'}"><input type="checkbox" data-publish-target="${escapeHtml(item.platform)}" ${publishTargetSelection.has(item.platform) ? 'checked' : ''} /><span>${escapeHtml(item.name)} · ${escapeHtml(item.account)}${isReady ? '' : ' · 待登录确认'}</span></label>`;
    }).join('')
    : '<span>尚未启用平台</span>';
  $$('[data-publish-target]').forEach(input => input.addEventListener('change', () => {
    if (input.checked) publishTargetSelection.add(input.dataset.publishTarget);
    else {
      publishTargetSelection.delete(input.dataset.publishTarget);
      publishTargetConfirmations.delete(input.dataset.publishTarget);
    }
    renderPublishTargetConfirmations();
    updatePublishButton();
  }));
  renderPublishTargetConfirmations();
}

function selectedPendingPublishTargets() {
  const published = new Set(currentDetail?.published_platforms || []);
  return [...publishTargetSelection].filter(platform => (publishPreflight?.targets || []).includes(platform) && !published.has(platform));
}

function renderPublishTargetConfirmations() {
  const container = $('#publish-target-confirmations');
  if (!container) return;
  const targets = selectedPendingPublishTargets();
  if (!targets.length) {
    container.innerHTML = '<small>请先选择至少一个发送平台。</small>';
    return;
  }
  const names = {douyin: '抖音', xiaohongshu: '小红书', tencent: '视频号'};
  container.innerHTML = `<b>逐平台人工确认</b>${targets.map(platform => `<label><input type="checkbox" data-publish-target-confirmation="${escapeHtml(platform)}" ${publishTargetConfirmations.has(platform) ? 'checked' : ''} />我已核对${names[platform] || platform}账号、标题、简介、封面和成片</label>`).join('')}`;
  $$('[data-publish-target-confirmation]').forEach(input => input.addEventListener('change', () => {
    if (input.checked) publishTargetConfirmations.add(input.dataset.publishTargetConfirmation);
    else publishTargetConfirmations.delete(input.dataset.publishTargetConfirmation);
    updatePublishButton();
  }));
}

function updatePublishButton() {
  const button = $('#publish-action');
  if (!button) return;
  const publisher = currentDetail?.publish_capability || publishPreflight?.publisher || platformState?.publisher || runtimeCapabilities?.publishing || {};
  if (!publisher.enabled) {
    button.disabled = true;
    button.textContent = '本地发布适配器未启用';
    return;
  }
  const published = new Set(currentDetail?.published_platforms || []);
  const pendingTargets = selectedPendingPublishTargets();
  const confirmedTargets = pendingTargets.filter(platform => publishTargetConfirmations.has(platform));
  const gatesReady = $$('[data-gate]').every(input => input.checked);
  const sourceReady = Boolean(publishSourceOneClickJobId || currentJob);
  const allAccountsReady = Boolean(publishPreflight?.ready);
  const selectedAccountsReady = pendingTargets.length > 0 && pendingTargets.every(platform => {
    const account = platformState?.accounts?.[platform];
    return account?.valid === true && account.cookie_present && !account.stale;
  });
  const preflightReady = allAccountsReady || selectedAccountsReady;
  button.disabled = !(gatesReady && currentDetail?.publish_ready && preflightReady && confirmedTargets.length === pendingTargets.length && sourceReady);
  button.textContent = pendingTargets.length
    ? (confirmedTargets.length === pendingTargets.length
      ? `人工确认后发送到：${pendingTargets.map(platform => platformState?.accounts?.[platform]?.name || platform).join('、')}`
      : `还需确认 ${pendingTargets.length - confirmedTargets.length} 个平台`)
    : '请先选择发送平台';
}

async function bindOneClickResultToPublish(job) {
  if (job.state !== 'succeeded' || !job.job_id || !job.final_video_url || !job.render_job_id) return;
  const detail = await api(`/api/jobs/${encodeURIComponent(job.render_job_id)}`);
  publishSourceOneClickJobId = job.job_id;
  currentJob = job.render_job_id;
  currentDetail = detail;
  renderDetail(detail);
}

async function rebindLatestOneClickResultToPublish() {
  const result = await api('/api/one-click-jobs?limit=20');
  const latestSucceeded = (result.jobs || []).find(
    job => job.state === 'succeeded' && job.final_video_url && job.render_job_id
  );
  if (latestSucceeded) await bindOneClickResultToPublish(latestSucceeded);
}

function renderPublishResults(status) {
  const container = $('#publish-results');
  if (!status?.platforms) {
    container.innerHTML = '';
    return;
  }
  container.innerHTML = `<h3>逐平台发布回执</h3><div class="publish-result-grid">${Object.entries(status.platforms).map(([platform, item]) => {
    const receipt = stripAnsi(item.output || '').trim();
    const receiptId = `publish-receipt-detail-${platform}`;
    const failed = item.state === 'failed';
    return `<article class="publish-result ${escapeHtml(item.state || 'queued')}" data-publish-result="${escapeHtml(platform)}">
      <span>${escapeHtml(item.name || platform)}</span>
      ${failed
        ? `<button class="publish-receipt-link" type="button" data-publish-receipt="${escapeHtml(platform)}">${escapeHtml(item.message || '上传失败')} · 查看失败回执</button>`
        : `<b>${escapeHtml(item.message || item.state)}</b>`}
      <small>${escapeHtml(item.account || '')}</small>
      ${receipt ? `<details id="${receiptId}" class="publish-receipt-detail"><summary>${failed ? '失败回执与定位信息' : '查看平台回执'}</summary><pre>${escapeHtml(receipt)}</pre></details>` : ''}
    </article>`;
  }).join('')}</div>`;
  $$('[data-publish-receipt]').forEach(button => button.addEventListener('click', () => {
    const platform = button.dataset.publishReceipt;
    const detail = document.getElementById(`publish-receipt-detail-${platform}`);
    const card = document.querySelector(`[data-publish-result="${CSS.escape(platform)}"]`);
    if (!detail) return showToast('该平台暂未返回可查看的详细回执。');
    detail.open = true;
    card?.classList.add('receipt-focused');
    detail.scrollIntoView({behavior: 'smooth', block: 'center'});
    window.setTimeout(() => card?.classList.remove('receipt-focused'), 2200);
  }));
}

function renderAssets(assets = []) {
  const list = $('#asset-list');
  if (!assets.length) {
    list.innerHTML = '<div class="asset-item"><span class="asset-kind">EMPTY</span><div><b>素材库还是空的</b><p>可以粘贴链接或上传本地文件。</p></div></div>';
  } else {
    list.innerHTML = assets.map(asset => {
      const rightsClass = asset.rights_confirmed ? 'rights' : 'rights analysis';
      const rightsText = asset.rights_confirmed ? '已授权 · 可剪辑' : '仅对标分析';
      const meta = [asset.creator, asset.duration ? `${Math.round(asset.duration)}秒` : '', (asset.tags || []).join(' / ')].filter(Boolean).join(' · ');
      return `<article class="asset-item">
        <span class="asset-kind">${escapeHtml(asset.kind)}</span>
        <div><b>${escapeHtml(asset.title)}</b><p>${escapeHtml(meta || asset.source_type || '本地素材')}</p><p class="${rightsClass}">${rightsText}</p></div>
        <a href="/api/assets/${encodeURIComponent(asset.asset_id)}/file" target="_blank">查看</a>
      </article>`;
    }).join('');
  }

  const sourceSelect = $('#source-asset-select');
  const benchmarkSelect = $('#benchmark-asset-select');
  const bgmSelect = $('#bgm-asset-select');
  const ipSourceSelect = $('#ip-source-assets');
  const previousSource = sourceSelect.value;
  const previousBenchmark = benchmarkSelect.value;
  const previousBgm = bgmSelect.value;
  const previousIPSources = ipSourceSelect ? [...ipSourceSelect.selectedOptions].map(option => option.value) : [];
  const videoOptions = assets.filter(item => item.kind === 'video' && item.rights_confirmed)
    .map(item => `<option value="${escapeHtml(item.asset_id)}">${escapeHtml(item.title)}</option>`).join('');
  const audioOptions = assets.filter(item => item.kind === 'audio' && item.rights_confirmed)
    .map(item => `<option value="${escapeHtml(item.asset_id)}">${escapeHtml(item.title)}</option>`).join('');
  const benchmarkOptions = assets.filter(item => item.kind === 'video')
    .map(item => `<option value="${escapeHtml(item.asset_id)}">${escapeHtml(item.title)} · ${item.rights_confirmed ? '已授权' : '仅对标'}</option>`).join('');
  sourceSelect.innerHTML = `<option value="">不使用素材库</option>${videoOptions}`;
  benchmarkSelect.innerHTML = `<option value="">不使用对标素材</option>${benchmarkOptions}`;
  bgmSelect.innerHTML = `<option value="">不使用BGM</option>${audioOptions}`;
  if (ipSourceSelect) {
    ipSourceSelect.innerHTML = videoOptions || '<option value="" disabled>请先上传已授权视频素材</option>';
    [...ipSourceSelect.options].forEach(option => { option.selected = previousIPSources.includes(option.value); });
    if (!previousIPSources.length && ipSourceSelect.options.length) ipSourceSelect.options[0].selected = true;
  }
  if ([...sourceSelect.options].some(option => option.value === previousSource)) sourceSelect.value = previousSource;
  if ([...benchmarkSelect.options].some(option => option.value === previousBenchmark)) benchmarkSelect.value = previousBenchmark;
  if ([...bgmSelect.options].some(option => option.value === previousBgm)) bgmSelect.value = previousBgm;
}

function renderAnalysis(analysis) {
  const panel = $('#analysis-result');
  if (!analysis) return panel.classList.add('hidden');
  const dimensions = Object.entries(analysis.dimensions || {}).map(([name, score]) =>
    `<div class="dimension"><b>${escapeHtml(score)}/20</b><small>${escapeHtml(name)}</small></div>`).join('');
  const patterns = (analysis.reusable_patterns || []).map(item => `<li>${escapeHtml(item)}</li>`).join('');
  const gaps = (analysis.gaps || []).map(item => `<li>${escapeHtml(item)}</li>`).join('');
  panel.innerHTML = `
    <div class="analysis-header"><div class="analysis-score" style="--score:${Number(analysis.score || 0)}%"><span>${escapeHtml(analysis.score || 0)}分</span></div><div><p class="kicker">ACCOUNT DIAGNOSIS</p><h2>${escapeHtml(analysis.positioning_sentence)}</h2><p>${escapeHtml(analysis.recommended_mix)}</p></div></div>
    <div class="dimension-grid">${dimensions}</div>
    <div class="analysis-columns"><div class="analysis-box"><h3>可复用结构</h3><ul>${patterns}</ul></div><div class="analysis-box"><h3>当前差距</h3><ul>${gaps}</ul></div></div>`;
  panel.classList.remove('hidden');
}

function renderScripts(scripts = []) {
  visibleScripts = scripts;
  const container = $('#script-results');
  if (!scripts.length) {
    container.innerHTML = '';
    return;
  }
  container.innerHTML = scripts.map((script, index) => {
    const warnings = (script.warnings || []).map(item => `<p class="warning">${escapeHtml(item)}</p>`).join('');
    return `<article class="script-card">
      <span class="framework">${escapeHtml(script.framework)} · ${escapeHtml(script.duration)}秒</span>
      <h3>${escapeHtml(script.title)}</h3>
      <p class="hook">${escapeHtml(script.hook)}</p>
      ${warnings}
      <div class="body-preview">${escapeHtml(script.body)}</div>
      <button type="button" class="use-script" data-index="${index}">选这版进入剪辑</button>
    </article>`;
  }).join('');
  $$('.use-script').forEach(button => button.addEventListener('click', () => useScript(Number(button.dataset.index))));
}

function useScript(index) {
  const script = visibleScripts[index];
  if (!script) return;
  const form = $('#job-form');
  form.elements.title.value = script.title;
  form.elements.hook.value = script.hook;
  form.elements.script_id.value = script.script_id;
  form.elements.script_body.value = script.body;
  form.elements.content_line.value = script.content_line;
  form.elements.objective.value = script.objective;
  const ipForm = $('#ip-video-plan-form');
  ipForm.elements.title.value = script.title;
  ipForm.elements.hook.value = script.hook;
  ipForm.elements.script.value = script.body;
  ipForm.elements.content_line.value = script.content_line;
  showView('production');
  showToast('脚本已带入真人原片和旁白混剪两种生产模式。');
}

async function loadFoundation() {
  foundationState = await api('/api/foundation');
  renderAssets(foundationState.assets || []);
  setFormValues($('#strategy-form'), foundationState.account || {});
  setFormValues($('#script-form'), {
    audience: foundationState.account?.audience,
    evidence: foundationState.account?.proof,
    cta: foundationState.account?.cta
  });
  renderAnalysis(foundationState.analysis);
  if (!visibleScripts.length) renderScripts((foundationState.scripts || []).slice(0, 3));
  $('#auto-account-name').textContent = foundationState.account?.account_name
    ? `${foundationState.account.account_name} · ${foundationState.account.positioning || '已配置'}`
    : '使用当前本地创作者定位';
  const authorizedBgm = (foundationState.assets || []).filter(item => item.kind === 'audio' && item.rights_confirmed);
  $('#bgm-auto-state').textContent = authorizedBgm.length
    ? `已有 ${authorizedBgm.length} 条授权BGM，下一个任务会自动匹配`
    : '暂无授权BGM，任务会安全留空';
  $('#bgm-auto-list').textContent = authorizedBgm.length
    ? authorizedBgm.slice(0, 4).map(item => item.title || item.asset_id).join(' · ')
    : '可以先上传一次授权音频，以后无需每条手动填写。';
  $('#auto-source-name').textContent = mediaEngineState?.primary_digital_human?.ready
    ? 'Avatar、克隆音色与 HeyGen 凭据已就绪'
    : mediaEngineState?.primary_digital_human?.message || '正在检查数字人主链…';
}

$('#one-click-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  const formData = new FormData(event.target);
  const text = formData.get('text');
  const digitalHumanMode = formData.get('digital_human_mode') || 'heygen_web_manual';
  try {
    beginOneClickFeedback('one_click');
    const job = await api('/api/one-click', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text, digital_human: true, digital_human_mode: digitalHumanMode})
    });
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast(digitalHumanMode === 'heygen_web_manual'
      ? '已选择网页订阅额度；冻结稿完成后会停在 HeyGen 交接页。'
      : '任务已在后台运行，可以离开页面，回来后仍会保留进度。');
  } catch (error) {
    renderOneClickJob({state: 'failed', stage: 'failed', progress: 0, message: error.message, initiated_by: 'one_click'});
    showToast(error.message);
    button.disabled = false;
    button.textContent = '按这条对标生成数字人新口播';
  }
});

$$('[data-review-tab]').forEach(button => button.addEventListener('click', () => {
  activateContentReviewTab(button.dataset.reviewTab);
}));

function splitReviewList(value, pattern) {
  return String(value || '').split(pattern).map(item => item.trim()).filter(Boolean);
}

function reviewNumber(data, name, fallback) {
  const raw = String(data.get(name) ?? '').trim();
  if (!raw) return fallback;
  const value = Number(raw);
  return Number.isFinite(value) ? value : fallback;
}

function buildFrozenContentPayload(form, regenerateFromContext = false) {
  const data = new FormData(form);
  const accountContext = {
    content_lane: data.get('content_lane'),
    audience: data.get('audience'),
    video_direction: data.get('video_direction'),
    core_point: data.get('core_point'),
    desired_action: data.get('desired_action'),
    fact_boundary: data.get('fact_boundary')
  };
  const deliveryProfile = {
    speed: reviewNumber(data, 'delivery_speed', 1.10),
    pitch: reviewNumber(data, 'delivery_pitch', 0),
    emotion: data.get('delivery_emotion') || 'natural_confident',
    energy: reviewNumber(data, 'delivery_energy', 3),
    emphasis_words: splitReviewList(data.get('delivery_emphasis'), /[，,]/).slice(0, 8),
    pause_plan: splitReviewList(data.get('delivery_pause_plan'), /\n/).slice(0, 8),
    custom_direction: data.get('delivery_custom_direction')
  };
  const reviewJob = typeof currentOneClickJob === 'undefined' ? null : currentOneClickJob;
  const facts = Array.isArray(reviewJob?.content_review?.fact_ledger)
    ? reviewJob.content_review.fact_ledger : [];
  const factConfirmations = facts.map((item, index) => ({
    index,
    confirmed: Boolean(document.querySelector(`[data-fact-confirmed="${index}"]`)?.checked),
    authorized: Boolean(document.querySelector(`[data-fact-authorized="${index}"]`)?.checked)
  }));
  if (regenerateFromContext) {
    return {
      account_context: accountContext,
      delivery_profile: deliveryProfile,
      fact_confirmations: factConfirmations,
      regenerate_from_context: true
    };
  }
  return {
    title: data.get('title'),
    hook: data.get('hook'),
    primary_script: data.get('primary_script'),
    alternate_script: data.get('alternate_script'),
    description: data.get('description'),
    tags: splitReviewList(data.get('tags'), /[，,]/),
    cover_variants: splitReviewList(data.get('cover_variants'), /\n/),
    cta: data.get('cta'),
    fact_confirmations: factConfirmations,
    account_context: accountContext,
    delivery_profile: deliveryProfile,
    regenerate_from_context: false
  };
}

async function saveContentReview(regenerateFromContext, {silent = false} = {}) {
  const jobId = currentOneClickJob?.job_id;
  if (!jobId || currentOneClickJob?.state !== 'awaiting_content_review') {
    return showToast('当前没有等待内容复核的任务。');
  }
  const form = $('#content-review-form');
  if (!form.reportValidity()) return null;
  setContentReviewActionsDisabled(true);
  try {
    const payload = buildFrozenContentPayload(form, regenerateFromContext);
    const expectedReview = currentOneClickJob?.content_review || {};
    payload.expected_content_revision = expectedReview.content_revision;
    payload.expected_script_fingerprint = expectedReview.script_fingerprint;
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/frozen-content`, {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    renderOneClickJob(job);
    if (!silent) {
      showToast(regenerateFromContext
        ? `已按账号赛道重新生成并冻结为第 ${job.content_review?.content_revision || '--'} 版。`
        : `你的文案修改已原样保存并冻结为第 ${job.content_review?.content_revision || '--'} 版。`);
    }
    return job;
  } catch (error) {
    showToast(error.message);
    return null;
  }
  finally {
    setContentReviewActionsDisabled(currentOneClickJob?.state !== 'awaiting_content_review');
  }
}

$('#content-review-form').addEventListener('submit', async event => {
  event.preventDefault();
  await saveContentReview(false);
});

$('#regenerate-content-from-context').addEventListener('click', async () => {
  await saveContentReview(true);
});

$('#retranscribe-benchmark').addEventListener('click', async () => {
  const jobId = currentOneClickJob?.job_id;
  if (!jobId || currentOneClickJob?.state !== 'awaiting_content_review') {
    return showToast('当前没有可重新转写的内容复核任务。');
  }
  setContentReviewActionsDisabled(true);
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/retranscribe-benchmark`, {
      method: 'POST'
    });
    renderOneClickJob(job);
    showToast(`已仅用本地音画重新转写，对标审阅更新为第 ${job.content_review?.content_revision || '--'} 版。`);
  } catch (error) {
    showToast(error.message);
  } finally {
    setContentReviewActionsDisabled(currentOneClickJob?.state !== 'awaiting_content_review');
  }
});

$('#confirm-frozen-content').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  if (!jobId || currentOneClickJob?.state !== 'awaiting_content_review') {
    return showToast('当前没有等待内容确认的任务。');
  }
  const saved = await saveContentReview(false, {silent: true});
  if (!saved || saved.state !== 'awaiting_content_review') return;
  const review = saved.content_review || {};
  setContentReviewActionsDisabled(true);
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/content-confirm`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        expected_content_revision: review.content_revision,
        expected_script_fingerprint: review.script_fingerprint
      })
    });
    renderOneClickJob(job);
    if (job.state !== 'awaiting_form_selection') {
      return showToast('内容确认已返回，但任务尚未进入形式选择，请刷新后重试。');
    }
    $('#form-selection-panel').scrollIntoView({behavior: 'smooth', block: 'start'});
    showToast('文案已冻结，现在请确认视频表现形式。');
  } catch (error) {
    showToast(error.message);
  } finally {
    setContentReviewActionsDisabled(currentOneClickJob?.state !== 'awaiting_content_review');
  }
});

$('#refresh-style-candidates').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  if (!jobId || currentOneClickJob?.state !== 'awaiting_style_selection') {
    return showToast('当前没有等待风格选择的任务。');
  }
  event.currentTarget.disabled = true;
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/style-refresh`, {method: 'POST'});
    renderOneClickJob(job);
    showToast('已按本条内容更换一批风格候选。');
  } catch (error) { showToast(error.message); }
  finally { event.currentTarget.disabled = currentOneClickJob?.state !== 'awaiting_style_selection'; }
});

$('#adopt-recommended-style').addEventListener('click', () => {
  if (currentOneClickJob?.state !== 'awaiting_style_selection') {
    return showToast('当前没有等待风格选择的任务。');
  }
  const recommended = (currentOneClickJob?.style_candidates || []).find(item => item.recommended) || currentOneClickJob?.style_candidates?.[0];
  if (!recommended) return showToast('推荐风格尚未准备完成。');
  const radio = document.querySelector(`input[name="one_click_style"][value="${CSS.escape(recommended.style_id)}"]`);
  if (radio) radio.checked = true;
  showToast(`已选中推荐风格：${recommended.name_zh}`);
});

$('#confirm-form-selection').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  const selected = document.querySelector('input[name="one_click_form"]:checked');
  if (!jobId || !formGateVisibility(currentOneClickJob?.state)) return showToast('当前没有等待确认形式的任务。');
  if (!selected) return showToast('请选择一种视频表现形式。');
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const review = formReviewContract(currentOneClickJob);
    const card = review.candidates.find(item => item.form === selected.value) || {};
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/form-confirm`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(formConfirmationPayload(currentOneClickJob, card, selected.dataset.mode))
    });
    renderOneClickJob(job);
    showToast('视频表现形式已确认；继续制作仍需单独点击。');
  } catch (error) { showToast(error.message); button.disabled = false; }
});

$('#continue-production').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  const review = formReviewContract(currentOneClickJob || {});
  if (!jobId || !review.canContinue) return showToast('请先完成当前人工确认关卡。');
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/continue-production`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({status_revision: currentOneClickJob.status_revision})
    });
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast('已按当前确认的 generation 继续制作。');
  } catch (error) { showToast(error.message); button.disabled = false; }
});

$('#confirm-style-selection').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  const selected = document.querySelector('input[name="one_click_style"]:checked');
  if (!jobId || currentOneClickJob?.state !== 'awaiting_style_selection') return showToast('当前没有等待确认风格的任务。');
  if (!selected) return showToast('请选择一种制作风格。');
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/style-select`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        style_id: selected.value,
        parameters: {custom_requirements: $('#custom-style-requirements').value.trim()}
      })
    });
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast('风格已确认，正在从断点继续；不会重新分析对标。');
  } catch (error) { showToast(error.message); button.disabled = false; }
});

$('#rerender-selected-style').addEventListener('click', async event => {
  const jobId = currentOneClickJob?.job_id;
  if (!jobId || !['succeeded', 'render_repair_required', 'failed'].includes(currentOneClickJob?.state)) {
    return showToast('当前任务尚未完成，不能重新选择风格。');
  }
  if (!window.confirm('只重做 HyperFrames 包装；数字人原片和语音核验会复用，不会重复扣数字人额度。继续吗？')) return;
  event.currentTarget.disabled = true;
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/style-rerender`, {method: 'POST'});
    renderOneClickJob(job);
    $('#style-selection-panel').scrollIntoView({behavior: 'smooth', block: 'start'});
    showToast('已回到风格关卡，数字人原片和语音核验保持不变。');
  } catch (error) { showToast(error.message); }
  finally {
    event.currentTarget.disabled = !['succeeded', 'render_repair_required', 'failed'].includes(currentOneClickJob?.state);
  }
});

$('#open-heygen-web').addEventListener('click', () => {
  const url = currentOneClickJob?.manual_handoff?.official_url;
  if (!url) return showToast('HeyGen 网页交接参数还没有准备完成。');
  window.open(url, '_blank', 'noopener');
});

$$('[data-copy-handoff]').forEach(button => button.addEventListener('click', async () => {
  const field = button.dataset.copyHandoff;
  const value = currentOneClickJob?.manual_handoff?.[field];
  if (!value) return showToast('这项交接参数还没有准备完成。');
  await navigator.clipboard.writeText(String(value));
  showToast('交接参数已复制。');
}));

$('#heygen-web-import-form').addEventListener('submit', async event => {
  event.preventDefault();
  const jobId = currentOneClickJob?.job_id;
  const file = event.target.elements.file.files[0];
  if (!jobId || currentOneClickJob?.state !== 'awaiting_manual') {
    return showToast('当前没有等待导入的 HeyGen 网页任务。');
  }
  if (!file) return showToast('请选择从 HeyGen 下载的 MP4。');
  const button = event.target.querySelector('button[type=submit]');
  const payload = new FormData();
  payload.append('file', file);
  button.disabled = true;
  button.textContent = '正在导入并校验…';
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/heygen-web-import`, {
      method: 'POST',
      body: payload
    });
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast('HeyGen 成片已导入，正在从语音核验断点继续。');
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = '导入 HeyGen 成片并从断点继续';
  }
});

$('#viral-avatar-run').addEventListener('click', async event => {
  const button = event.currentTarget;
  try {
    const engines = await loadMediaEngines();
    assertDigitalHumanPrimaryReady(engines);
    beginOneClickFeedback('viral_avatar');
    const job = await api('/api/viral-avatar/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({digital_human: true})
    });
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast('已自动选择最近对标，正在生成原创新稿并等待确认 HyperFrames 制作风格。');
  } catch (error) {
    renderOneClickJob({state: 'failed', stage: 'failed', progress: 0, message: error.message, initiated_by: 'viral_avatar'});
    showToast(error.message);
    button.disabled = false;
    button.textContent = '一键生成数字人新口播';
  }
});

$('#one-click-retry').addEventListener('click', async event => {
  const jobId = event.currentTarget.dataset.jobId;
  if (!jobId) return showToast('没有可恢复的任务。');
  beginOneClickFeedback(currentOneClickJob?.initiated_by || 'one_click');
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/retry`, {method: 'POST'});
    renderOneClickJob(job);
    monitorOneClickJob(job.job_id);
    showToast('已读取保留进度，正在继续这条工作流。');
  } catch (error) {
    renderOneClickJob({state: 'failed', stage: 'failed', progress: 0, message: error.message});
    showToast(error.message);
  }
});

async function submitSpeechReview(decision, button) {
  const jobId = button.dataset.jobId || currentOneClickJob?.job_id;
  if (!jobId) return;
  if (decision === 'approve' && !$('#speech-review-listened').checked) {
    showToast('请先完整试听，并勾选试听确认。');
    return;
  }
  button.disabled = true;
  try {
    const job = await api(`/api/one-click/${encodeURIComponent(jobId)}/speech-review`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        decision,
        note: $('#speech-review-note').value.trim()
      })
    });
    renderOneClickJob(job);
    if (decision === 'approve') {
      showToast('语音已人工确认，正在从 HyperFrames 断点继续。');
      pollOneClick(jobId);
    } else {
      showToast('语音已退回，请重新生成并导入 HeyGen 成片。');
    }
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
  }
}

$('#approve-speech-review').addEventListener('click', event => {
  submitSpeechReview('approve', event.currentTarget);
});

$('#reject-speech-review').addEventListener('click', event => {
  submitSpeechReview('reject', event.currentTarget);
});

$('#speech-review-listened').addEventListener('change', event => {
  $('#approve-speech-review').disabled = !event.currentTarget.checked;
});

$('#copy-one-click').addEventListener('click', async () => {
  const copy = currentOneClickJob?.copy;
  if (!copy) return showToast('文案还没有生成完成。');
  const benchmarkAnalysis = copy.benchmark_deep_analysis || {};
  const benchmarkSummary = benchmarkAnalysis.summary || {};
  const text = [
    `标题：${copy.title || ''}`,
    `前三秒：${copy.hook || ''}`,
    '',
    '15-25秒默认短版：',
    copy.short_script || copy.shootable_script || '',
    '',
    '45-60秒人工备选（不自动渲染或发布）：',
    copy.long_script || '未生成',
    '',
    `关键词：${(copy.keywords || []).join('、')}`,
    `标签：${(copy.tags || []).map(item => `#${item}`).join(' ')}`,
    `关联词：${(copy.related_terms || []).join('、')}`
    ,'',
    '后续连续选题：',
    ...(copy.topic_candidates || []).map(item => `${item.rank}. ${item.title}（封面：${item.cover}）`),
    '',
    `合规审查：${copy.compliance_audit?.score ?? '--'}分，${copy.compliance_audit?.summary || ''}`,
    '',
    '对标视频深度拆解：',
    `钩子：${benchmarkSummary.hook || ''}`,
    `结构：${(benchmarkSummary.content_structure || []).join('；')}`,
    `核心要点：${(benchmarkSummary.talking_points || []).join('；')}`,
    `话术机制：${(benchmarkSummary.rhetoric || []).join('；')}`,
    `可复用规则：${(benchmarkSummary.reusable_rules || []).join('；')}`,
    '',
    '对标完整逐字稿：',
    benchmarkAnalysis.transcript?.text || ''
  ].join('\n');
  await navigator.clipboard.writeText(text);
  showToast('标题、口播稿、对标逐字稿、深度拆解、关联词和审查结果已全部复制。');
});

$('#open-one-click-review').addEventListener('click', () => {
  const jobId = currentOneClickJob?.review_job_id || currentOneClickJob?.render_job_id;
  if (!jobId) return showToast('成片还没有生成完成。');
  openJob(jobId);
});

$('#production-rule-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  const data = Object.fromEntries(new FormData(event.target).entries());
  button.disabled = true;
  button.textContent = '正在写入规则库…';
  try {
    const result = await api('/api/production-rules', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...data, source_job_id: currentOneClickJob?.render_job_id || ''})
    });
    if (currentOneClickJob?.copy) currentOneClickJob.copy.production_rules = result.library;
    renderProductionRules(result.library);
    event.target.reset();
    showToast('这次纠错已写入规则库，下一次任务会自动读取。');
  } catch (error) {
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = '把这次纠错写入规则库';
  }
});

$('#link-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  const status = $('#link-status');
  const data = new FormData(event.target);
  button.disabled = true;
  button.textContent = '正在创建后台任务…';
  status.className = 'inline-status';
  status.textContent = '正在校验链接；提交成功后可以离开此页面。';
  try {
    const job = await api('/api/foundation/import-link', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: data.get('text'), rights_confirmed: data.get('rights_confirmed') === 'on'})
    });
    renderImportJob(job);
    if (job.state === 'succeeded') {
      await loadFoundation();
    } else {
      monitorImportJob(job.job_id);
    }
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
    button.textContent = '创建后台导入任务';
  }
});

$('#link-retry').addEventListener('click', async event => {
  if (!currentImportJob) return showToast('没有可恢复的导入任务。');
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = '正在恢复…';
  try {
    const job = await api(`/api/import-jobs/${encodeURIComponent(currentImportJob)}/retry`, {method: 'POST'});
    renderImportJob(job);
    monitorImportJob(job.job_id);
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '从断点继续'; }
});

$('#asset-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  button.disabled = true;
  button.textContent = '正在上传…';
  try {
    const result = await api('/api/assets', {method: 'POST', body: new FormData(event.target)});
    event.target.reset();
    await loadFoundation();
    showToast(`素材已入库：${result.title}`);
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '上传并入库'; }
});

$('#strategy-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  button.disabled = true;
  try {
    const payload = Object.fromEntries(new FormData(event.target).entries());
    const result = await api('/api/foundation/analyze', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    renderAnalysis(result.analysis);
    foundationState.account = result.account;
    setFormValues($('#script-form'), {
      audience: result.account.audience,
      evidence: result.account.proof,
      cta: result.account.cta
    });
    showToast('账号与对标分析已保存。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; }
});

$('#script-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  button.disabled = true;
  button.textContent = '正在组织 3 种结构…';
  try {
    const payload = Object.fromEntries(new FormData(event.target).entries());
    payload.duration = Number(payload.duration);
    const result = await api('/api/foundation/scripts', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    renderScripts(result.scripts);
    showToast('已生成3个原创结构，选一版进入剪辑。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '生成 3 个可拍版本'; }
});

const volumeInput = $('#job-form [name=bgm_volume]');
volumeInput.addEventListener('input', () => $('#bgm-volume-value').textContent = `${Math.round(Number(volumeInput.value) * 100)}%`);

const ipVoiceRate = $('#ip-video-plan-form [name=voice_rate]');
ipVoiceRate.addEventListener('input', () => $('#ip-voice-rate-value').textContent = `${Number(ipVoiceRate.value).toFixed(1)}×`);

function renderIPAutofill(result) {
  latestIPAutofill = result;
  const payload = result.ip_video_payload || {};
  const ipForm = $('#ip-video-plan-form');
  ['title', 'hook', 'script', 'content_line', 'voice_name', 'voice_rate'].forEach(name => {
    if (ipForm.elements[name] && payload[name] != null) ipForm.elements[name].value = payload[name];
  });
  $('#ip-voice-rate-value').textContent = `${Number(payload.voice_rate || 1).toFixed(1)}×`;
  const selectedSources = new Set(payload.source_asset_ids || []);
  [...$('#ip-source-assets').options].forEach(option => option.selected = selectedSources.has(option.value));

  const scriptForm = $('#script-form');
  const requirements = result.requirements || {};
  ['content_line', 'objective', 'duration', 'topic', 'audience', 'pain', 'result', 'cta'].forEach(name => {
    if (scriptForm.elements[name] && requirements[name] != null) scriptForm.elements[name].value = requirements[name];
  });
  if (scriptForm.elements.evidence) scriptForm.elements.evidence.value = requirements.evidence || '';
  renderScripts(result.script_variants || []);

  const blockers = result.readiness?.blockers || [];
  const log = (result.autofill_log || []).map(item => `<li><b>${escapeHtml(item.field)}</b><span>${escapeHtml(item.value)}</span><small>${escapeHtml(item.source)}</small></li>`).join('');
  const targets = (result.distribution?.enabled_targets || []).map(item => escapeHtml(platformState?.accounts?.[item]?.name || item)).join('、') || '未启用发布平台';
  $('#ip-autofill-result').innerHTML = `<div class="ip-autofill-summary"><div><span>${result.state === 'ready_for_plan' ? '已自动填完' : '已填完可推断项'}</span><h3>${escapeHtml(result.selected_script?.title || '')}</h3></div><strong>${escapeHtml(result.direction?.content_line === 'business' ? 'AI商业IP' : '教育招生')} · ${escapeHtml(result.direction?.objective || '')}</strong></div><ul>${log}</ul><p class="ip-autofill-targets">发布包：${targets}；仍停在人工确认。</p>${blockers.length ? `<div class="ip-autofill-blockers"><b>继续成片前需要补齐</b>${blockers.map(item => `<span>${escapeHtml(item)}</span>`).join('')}</div>` : ''}`;
  $('#ip-autofill-result').classList.remove('hidden');
  $('#ip-agent-state').textContent = result.state === 'ready_for_plan' ? '全流程已填写' : '等待补充素材';
}

$('#ip-autofill-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.target.querySelector('button[type=submit]');
  const values = Object.fromEntries(new FormData(event.target).entries());
  values.duration = Number(values.duration);
  button.disabled = true;
  button.textContent = '正在读取IP档案并填写…';
  try {
    const result = await api('/api/ip-video-agent/autofill', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(values)
    });
    renderIPAutofill(result);
    showToast(result.readiness?.can_render ? 'IP方向、脚本、素材和发布包已填入，下一步生成剪辑策略。' : '文案已填入；补一条授权真人素材后即可成片。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '一键填写 IP 全流程'; }
});

function renderIPVideoPlan(plan) {
  currentIPVideoPlan = plan;
  $('#ip-strategy-name').textContent = plan.strategy?.name || '文本优先旁白混剪';
  $('#ip-strategy-duration').textContent = `预计 ${Number(plan.strategy?.estimated_duration || 0).toFixed(1)} 秒`;
  $('#ip-strategy-decisions').innerHTML = (plan.strategy?.decisions || []).map(item => `<li>${escapeHtml(item)}</li>`).join('');
  $('#ip-video-strategy').classList.remove('hidden');
  $('#ip-agent-state').textContent = '等待策略确认';
  $('#ip-video-execute').disabled = false;
}

$('#ip-video-plan-form').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector('button[type=submit]');
  const sourceAssetIds = [...$('#ip-source-assets').selectedOptions].map(option => option.value).filter(Boolean);
  if (!sourceAssetIds.length) return showToast('请至少选择一条已授权画面素材。');
  const values = Object.fromEntries(new FormData(form).entries());
  button.disabled = true;
  button.textContent = '正在生成策略…';
  try {
    const plan = await api('/api/ip-video-agent/plan', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...values, source_asset_ids: sourceAssetIds, voice_rate: Number(values.voice_rate)})
    });
    renderIPVideoPlan(plan);
    await fetchJobs();
    showToast('剪辑策略已生成，确认后才会开始旁白与成片。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '生成剪辑策略'; }
});

$('#ip-video-execute').addEventListener('click', async event => {
  if (!currentIPVideoPlan?.job_id) return showToast('请先生成剪辑策略。');
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = '正在进入队列…';
  try {
    await api(`/api/ip-video-agent/${encodeURIComponent(currentIPVideoPlan.job_id)}/execute`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({approved: true})
    });
    currentJob = currentIPVideoPlan.job_id;
    $('#ip-agent-state').textContent = 'HyperFrames 生成中';
    await fetchJobs();
    showToast('策略已确认，任务开始执行；成片完成后仍需三道人工确认。');
  } catch (error) {
    button.disabled = false;
    button.textContent = '确认策略并开始 HyperFrames 成片';
    showToast(error.message);
  }
});

$('#job-form').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.target;
  const file = form.elements.video.files[0];
  const assetId = form.elements.source_asset_id.value;
  if ((!file && !assetId) || (file && assetId)) return showToast('请在「上传原片」和「素材库原片」中二选一。');
  const button = form.querySelector('button[type=submit]');
  const payload = new FormData(form);
  if (!file) payload.delete('video');
  payload.set('rebuild_hook', form.elements.rebuild_hook.checked ? 'true' : 'false');
  payload.set('bgm_ducking', form.elements.bgm_ducking.checked ? 'true' : 'false');
  button.disabled = true;
  button.textContent = '上传并创建任务…';
  try {
    const result = await api('/api/jobs', {method: 'POST', body: payload});
    currentJob = result.job_id;
    await fetchJobs();
    showToast('剪辑任务已进入队列。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '创建工作流并开始剪辑'; }
});

async function fetchJobs() {
  const jobs = await api('/api/jobs');
  const jobsEl = $('#jobs');
  if (!jobs.length) {
    jobsEl.innerHTML = '<article class="job"><div><h3>还没有任务</h3><p>选择原片、脚本和BGM，开始第一次生产。</p></div></article>';
    return;
  }
  $('#queue-note').textContent = `${jobs.length} 个任务，最新：${jobs[0].message || jobs[0].stage || '等待'}`;
  jobsEl.innerHTML = jobs.map(job => {
    const state = job.stage === 'complete'
      ? '等待人工确认'
      : (job.stage === 'awaiting_strategy' ? '等待策略确认' : (job.stage === 'failed' ? '处理失败' : '处理中'));
    return `<article class="job"><div><h3>${escapeHtml(job.job_id)} · ${state}</h3><p>${escapeHtml(job.message || '排队中')}</p><div class="progress"><i style="width:${Number(job.progress || 2)}%"></i></div></div><button class="secondary open-job" data-job="${escapeHtml(job.job_id)}" type="button">打开工作流</button></article>`;
  }).join('');
  $$('.open-job').forEach(button => button.addEventListener('click', () => openJob(button.dataset.job)));
  if (!currentDetail) {
    const latestComplete = jobs.find(job => job.stage === 'complete');
    if (latestComplete) await openJob(latestComplete.job_id, false);
  }
}

async function openJob(jobId, navigate = true) {
  currentJob = jobId;
  currentDetail = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
  renderDetail(currentDetail);
  if (navigate) showView('review');
}

function resetReviewDelivery() {
  const video = $('#video-preview');
  video.pause();
  $('#video-preview').removeAttribute('src');
  video.load();
  $('#benchmark-review').innerHTML = '';
  $('#benchmark-review').classList.add('hidden');
  $('#review-covers').innerHTML = '';
  $('#review-cover-card').classList.add('hidden');
  $('#qa-checks').innerHTML = '';
  $('#transcript').innerHTML = '';
  $('#artifacts').innerHTML = '';
  $('#metrics-platform-list').innerHTML = '';
}

function renderDetail(detail) {
  resetReviewDelivery();
  const complete = detail.status?.stage === 'complete';
  $('#detail-status').textContent = detail.status?.message || '处理中';
  if (!complete) return;
  $('#video-preview').src = `/api/jobs/${encodeURIComponent(detail.job_id)}/files/final.mp4`;
  const benchmark = detail.benchmark_analysis;
  const deepBenchmark = detail.benchmark_deep_analysis;
  const decision = detail.edit_decisions;
  const benchmarkReview = $('#benchmark-review');
  if (benchmark || deepBenchmark || decision?.mode === 'spoken_cold_open') {
    const adaptations = (
      benchmark?.adaptation
      || deepBenchmark?.summary?.reusable_rules
      || []
    ).map(item => `<li>${escapeHtml(item)}</li>`).join('');
    benchmarkReview.innerHTML = `<h3>这版已实际应用对标结构</h3><p>对标：<strong>${escapeHtml(benchmark?.title || detail.spec?.benchmark_title || '已完成临时深度分析')}</strong></p><p>实剪：${escapeHtml(decision?.hook_text || detail.spec?.hook || '')}</p><ul>${adaptations}</ul>`;
    benchmarkReview.classList.remove('hidden');
  } else {
    benchmarkReview.innerHTML = '';
    benchmarkReview.classList.add('hidden');
  }
  const names = {vertical_1080x1920:'1080×1920竖屏', h264:'H.264视频', aac:'AAC音频', no_long_silence:'无长静音', benchmark_applied:'已应用对标结构', spoken_hook_reordered:'真人原声强句已前置', human_review_required:'需要人工审核'};
  const coverCard = $('#review-cover-card');
  if (detail.cover_manifest?.variants?.length) {
    $('#review-cover-rule').textContent = detail.cover_manifest.selection_rule || '系统已自动选主封面';
    renderCoverGallery($('#review-covers'), detail.cover_manifest, detail.job_id);
    coverCard.classList.remove('hidden');
  } else {
    coverCard.classList.add('hidden');
  }
  $('#qa-checks').innerHTML = Object.entries(detail.qa_report?.checks || {}).map(([key, value]) => `<div class="check"><span>${escapeHtml(names[key] || key)}</span><strong>${value ? '通过' : '检查'}</strong></div>`).join('');
  const segments = detail.timeline?.segments || [];
  $('#transcript').innerHTML = segments.map(segment => `<p><time>${Number(segment.start).toFixed(1)}s</time>${escapeHtml(segment.text)}</p>`).join('');
  const benchmarkArtifact = `${benchmark ? `<a href="/api/jobs/${detail.job_id}/files/benchmark_analysis.json">开头解析</a>` : ''}${deepBenchmark ? `<a href="/api/jobs/${detail.job_id}/files/benchmark_deep_analysis.json">完整逐字稿与2.5秒拆解</a>` : ''}${decision ? `<a href="/api/jobs/${detail.job_id}/files/edit_decisions.json">实剪决策</a>` : ''}`;
  const coverV2Artifacts = detail.cover_manifest?.version >= 2
    ? `<a href="/api/jobs/${detail.job_id}/files/cover-vertical.jpg">9:16封面</a><a href="/api/jobs/${detail.job_id}/files/cover-landscape.jpg">4:3封面</a><a href="/api/jobs/${detail.job_id}/files/enhanced-frame.jpg">增强原帧</a>`
    : '';
  const ipArtifacts = detail.ip_video_plan
    ? `<a href="/api/jobs/${detail.job_id}/files/ip_video_plan.json">剪辑策略</a><a href="/api/jobs/${detail.job_id}/files/edl.json">EDL</a><a href="/api/jobs/${detail.job_id}/files/self_eval.json">三轮自检</a><a href="/api/jobs/${detail.job_id}/files/project.md">项目记忆</a>${detail.jianying_export ? `<a href="/api/jobs/${detail.job_id}/files/jianying_export.json">剪映草稿交接</a>` : ''}`
    : '';
  $('#artifacts').innerHTML = `<a href="/api/jobs/${detail.job_id}/files/final.mp4">成片</a><a href="/api/jobs/${detail.job_id}/files/cover.jpg">3:4封面</a>${coverV2Artifacts}<a href="/api/jobs/${detail.job_id}/files/publish_pack.md">发布包</a><a href="/api/jobs/${detail.job_id}/files/qa_report.json">质检报告</a>${ipArtifacts}${benchmarkArtifact}`;
  const pack = detail.publish_pack || {};
  $('#publish-title').textContent = pack.title || '发布标题';
  $('#publish-desc').textContent = pack.description || '';
  $('#publish-tags').textContent = (pack.tags || []).map(tag => `#${tag}`).join(' ');
  $('#publish-capability').textContent = detail.publish_capability?.message || '';
  const publishStatus = detail.multi_publish_status || detail.publish_status;
  $('#publish-status').textContent = publishStatus ? `${publishStatus.message} · ${publishStatus.updated_at || ''}` : '不会绕过登录与人工确认。';
  renderPublishResults(detail.multi_publish_status);
  renderPublishTargets();
  $$('[data-gate]').forEach(input => input.checked = Boolean(detail.approvals?.[input.dataset.gate]));
  renderPublishTargetConfirmations();
  updatePublishButton();
  const metrics = detail.metrics || {};
  $$('#metrics-form [name]').forEach(input => input.value = metrics[input.name] || '');
  renderMetricsTracking(detail.metrics_tracking, detail.published_platforms || []);
  renderNextVideoAnalysis(detail.next_video_analysis || metrics.next_video_analysis);
}

function renderMetricsTracking(tracking, publishedPlatforms = []) {
  const container = $('#metrics-platform-list');
  const platforms = tracking?.platforms || {};
  const platformOrder = ['douyin', 'xiaohongshu', 'tencent'];
  const names = {douyin: '抖音', xiaohongshu: '小红书', tencent: '视频号'};
  const stateLabels = {
    collected: '已同步',
    waiting_sync: '待同步',
    login_required: '需登录',
    sync_failed: '同步失败',
    collecting: '同步中'
  };
  const compactTime = value => {
    if (!value) return '-';
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value);
    return parsed.toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false
    }).replace('/', '-');
  };
  const metricLabels = {
    two_second_bounce_rate: '2秒跳出',
    three_second_completion_rate: '3秒留存',
    five_second_completion_rate: '5秒完播',
    average_watch_seconds: '平均观看',
    full_completion_rate: '完整完播'
  };
  const renderFunnel = analysis => {
    const funnel = analysis?.funnel || {};
    return Object.entries(metricLabels).map(([key, label]) => {
      const metric = funnel[key] || {state: 'unsupported', value: null, message: '平台暂未提供'};
      const value = metric.state === 'unsupported' || metric.value == null
        ? escapeHtml(metric.message || '平台暂未提供')
        : `${escapeHtml(metric.value)}${escapeHtml(metric.unit || '%')}`;
      const baseline = metric.baseline == null ? '' : `<small>账号平均 ${escapeHtml(metric.baseline)}${escapeHtml(metric.unit || '%')}</small>`;
      return `<div class="metrics-funnel-item ${escapeHtml(metric.state || 'unsupported')}"><span>${escapeHtml(label)}</span><b>${value}</b>${baseline}</div>`;
    }).join('');
  };
  const renderAudience = item => {
    const postAudience = item.post_viewer_profile;
    const accountAudience = item.account_audience_profile;
    const audience = postAudience || accountAudience;
    const scopeLabel = postAudience ? '本作品观众画像' : '账号粉丝画像';
    const groups = audience ? [
      ['年龄', audience.age],
      ['地区', audience.regions],
      ['兴趣', audience.interests],
      ['活跃', audience.active_hours]
    ] : [];
    const details = groups.map(([label, values]) => {
      const visible = (values || []).slice(0, 5);
      if (!visible.length) return '';
      return `<div><span>${escapeHtml(label)}</span><p>${visible.map(entry => `${escapeHtml(entry.label)} ${escapeHtml(entry.value)}%`).join(' · ')}</p></div>`;
    }).join('');
    return `<section class="metrics-audience"><header><b>${scopeLabel}</b><small>本作品观众画像：${postAudience ? '已提供' : '平台暂未提供'}</small></header>${details || '<p>平台暂未提供可核验的人群细分。</p>'}</section>`;
  };
  const renderDiagnosis = (platform, item) => {
    const detailClass = expandedMetricsPlatforms.has(platform)
      ? 'metrics-detail-panel'
      : 'metrics-detail-panel hidden';
    const analysis = item.analysis;
    if (!analysis) {
      const unavailableMessage = item.deep_metrics_message
        || '同步后会显示真实留存、账号基线、用户人群和逐秒改片建议；平台暂未提供的字段不会估算。';
      return `<section id="metrics-detail-${escapeHtml(platform)}" class="${detailClass}"><div class="metrics-detail-empty"><b>${escapeHtml(item.name || names[platform])}深度诊断尚未生成</b><p>${escapeHtml(unavailableMessage)}</p></div></section>`;
    }
    const repairs = analysis.repair_recommendations || [];
    const speech = analysis.speech_qa || {};
    const replacements = speech.replacements || [];
    const source = analysis.metric_provenance || item.metric_provenance || {};
    const confidence = String(analysis.confidence || 'low').toUpperCase();
    const platformName = item.name || names[platform] || platform;
    const deepMessage = item.deep_metrics_message || '深度指标已同步';
    return `<section id="metrics-detail-${escapeHtml(platform)}" class="${detailClass}">
      <div class="metrics-diagnosis">
        <header class="metrics-diagnosis-head"><div><span>${escapeHtml(platformName)} · ${escapeHtml(confidence)} CONFIDENCE</span><b>${escapeHtml(analysis.summary || '等待更多真实数据')}</b></div><small>${escapeHtml(deepMessage)} · 来源 ${escapeHtml(source.source || '平台内容管理页')} · ${escapeHtml(compactTime(source.collected_at || item.last_collected_at))}</small></header>
        <div class="metrics-funnel">${renderFunnel(analysis)}</div>
        ${renderAudience(item)}
        <section class="metrics-repairs"><header><b>逐秒改片建议</b><small>按真实留存损失排序</small></header>
          ${repairs.length ? `<ol>${repairs.map(repair => `<li><time>${escapeHtml(repair.timeline_range)}</time><div><b>${escapeHtml(repair.evidence)}</b><p>${escapeHtml(repair.action)}</p></div></li>`).join('')}</ol>` : '<p>当前没有触发硬阈值，继续收集样本。</p>'}
        </section>
        <section class="metrics-speech-qa ${speech.hard_failure ? 'failed' : ''}"><header><b>语音与重点核验</b><small>${speech.hard_failure ? '硬失败，建议先修语音' : escapeHtml(speech.message || '暂无语音阻断')}</small></header>
          ${replacements.length ? `<ul>${replacements.map(entry => `<li><del>${escapeHtml(entry.expected)}</del><span>实际疑似读成</span><ins>${escapeHtml(entry.actual)}</ins></li>`).join('')}</ul>` : ''}
        </section>
      </div>
    </section>`;
  };
  const published = new Set(publishedPlatforms);
  container.innerHTML = `
    <div class="metrics-table-scroll">
      <table class="metrics-platform-table">
        <thead><tr><th>平台 / 作品</th><th>状态</th><th>播放</th><th>点赞</th><th>评论</th><th>收藏</th><th>分享</th><th>最近同步</th><th><span class="sr-only">操作</span></th></tr></thead>
        <tbody>${platformOrder.map(platform => {
    const item = platforms[platform] || {};
    const latest = item.latest || {};
    const state = item.state || (published.has(platform) ? 'waiting_sync' : 'waiting_sync');
    const actionLabel = state === 'login_required' ? '账号管理' : (state === 'collected' ? '刷新' : '同步');
    const title = item.matched_title || (published.has(platform) ? '已发布作品，等待匹配' : '按当前发布包标题自动匹配');
    const detailsExpanded = expandedMetricsPlatforms.has(platform);
    return `<tr>
      <td><div class="metrics-platform-name"><b>${escapeHtml(item.name || names[platform])}</b><small>${escapeHtml(title)}</small></div></td>
      <td><span class="metrics-state ${escapeHtml(state)}">${escapeHtml(stateLabels[state] || state)}</span><small class="metrics-message">${escapeHtml(item.message || '点击同步读取真实数据')}</small></td>
      <td class="metric-number">${escapeHtml(latest.play ?? '-')}</td>
      <td class="metric-number">${escapeHtml(latest.likes ?? '-')}</td>
      <td class="metric-number">${escapeHtml(latest.comments ?? '-')}</td>
      <td class="metric-number">${escapeHtml(latest.saves ?? '-')}</td>
      <td class="metric-number">${escapeHtml(latest.shares ?? '-')}</td>
      <td class="metrics-sync-time"><small>${escapeHtml(compactTime(item.last_collected_at || item.last_attempt_at))}</small></td>
      <td><div class="metrics-row-actions"><button type="button" class="ghost compact metrics-row-action" data-metrics-details="${escapeHtml(platform)}" aria-expanded="${detailsExpanded}">${detailsExpanded ? '收起诊断' : '查看诊断'}</button><button type="button" class="ghost compact metrics-row-action" data-metrics-platform="${escapeHtml(platform)}" data-login-required="${state === 'login_required'}">${escapeHtml(actionLabel)}</button></div></td>
    </tr>`;
  }).join('')}</tbody>
      </table>
    </div>
    <div class="metrics-diagnostics-stack">${platformOrder.map(platform => renderDiagnosis(platform, platforms[platform] || {})).join('')}</div>`;
}

function setNextAnalysisProgress(state, message) {
  const progress = $('#next-analysis-progress');
  progress.className = state;
  progress.textContent = message;
}

function renderNextVideoAnalysis(analysis) {
  const container = $('#next-video-analysis');
  if (!analysis) {
    container.className = 'next-video-analysis empty';
    container.innerHTML = '<b>等待真实发布后数据</b><p>填写后会自动生成下一条的优先级、标题、钩子和表达形式。</p>';
    container.dataset.copyText = '';
    setNextAnalysisProgress('idle', '尚未开始分析');
    return;
  }
  if (analysis.state === 'running') {
    container.className = 'next-video-analysis running';
    container.dataset.copyText = '';
    container.innerHTML = `
      <div class="next-analysis-running"><i></i><div><b>正在生成下一条方向</b><p>正在合并平台留存、互动和线索数据，再生成钩子、标题与成片形式。</p></div></div>
      <div class="next-analysis-steps"><span>保存复盘数据</span><span>合并真实平台留存</span><span>生成下一条建议</span></div>`;
    setNextAnalysisProgress('running', '分析进行中');
    return;
  }
  const next = analysis.next_video || {};
  const missing = analysis.missing || [];
  const signals = analysis.signals || {};
  const updatedAt = (() => {
    if (!analysis.source_updated_at) return '';
    const parsed = new Date(analysis.source_updated_at);
    if (Number.isNaN(parsed.getTime())) return String(analysis.source_updated_at);
    return parsed.toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false
    }).replace('/', '-');
  })();
  const sourceLabel = signals.watch_source && signals.watch_source !== 'manual'
    ? '真实平台留存 + 已保存互动数据'
    : '已保存的真实复盘数据';
  container.className = `next-video-analysis ${analysis.state === 'ready' ? 'ready' : 'collecting'}`;
  container.dataset.copyText = [
    `下一条方向：${next.direction || ''}`,
    `建议标题：${next.title || ''}`,
    `前3秒：${next.hook || ''}`,
    `成片形式：${next.format || ''}`,
  ].join('\n');
  container.innerHTML = `
    <div class="next-analysis-head"><div><span>${analysis.state === 'ready' ? '已生成 · 可用于下一条' : '数据待补全'}</span><h3>${escapeHtml(next.direction || '下一条方向待定')}</h3></div><small>${missing.length ? `还缺：${escapeHtml(missing.join('、'))}` : `${escapeHtml(sourceLabel)}${updatedAt ? ` · ${escapeHtml(updatedAt)}` : ''}`}</small></div>
    <div class="next-direction-grid"><section><span>建议标题</span><b>${escapeHtml(next.title || '')}</b></section><section><span>前3秒</span><b>${escapeHtml(next.hook || '')}</b></section><section><span>成片形式</span><b>${escapeHtml(next.format || '')}</b></section></div>
    <ol>${(analysis.priorities || []).map(item => `<li><i>${escapeHtml(item.level)}</i><div><b>${escapeHtml(item.focus)}</b><p>${escapeHtml(item.action)}</p></div></li>`).join('')}</ol>
    <footer class="next-analysis-footer"><small>生成结果保存在本任务中，刷新后仍可查看。</small><div class="next-analysis-actions"><button type="button" class="secondary compact" data-copy-next-direction ${analysis.state === 'ready' ? '' : 'disabled'}>复制下一条方向</button><button type="button" class="compact" data-create-next-video ${analysis.state === 'ready' ? '' : 'disabled'}>采用此方向制作视频</button></div></footer>`;
  setNextAnalysisProgress(
    analysis.state === 'ready' ? 'complete' : 'waiting',
    analysis.state === 'ready' ? '分析完成，结果见下方' : `等待补充：${missing.join('、')}`
  );
}

$$('[data-gate]').forEach(input => input.addEventListener('change', async () => {
  if (!currentJob) return showToast('请先打开一个已完成任务。');
  await api(`/api/jobs/${currentJob}/approvals`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gate: input.dataset.gate, approved: input.checked})});
  await openJob(currentJob, false);
}));

$('#copy-pack').addEventListener('click', async () => {
  const text = `${$('#publish-title').textContent}\n\n${$('#publish-desc').textContent}\n\n${$('#publish-tags').textContent}`;
  await navigator.clipboard.writeText(text);
  showToast('发布文案已复制。');
});

$('#save-accounts').addEventListener('click', () => saveAccounts().catch(error => showToast(error.message)));

$('#check-all-accounts').addEventListener('click', async event => {
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = '正在检查全部账号…';
  try {
    await saveAccounts(false);
    const result = await api('/api/platforms/check-all', {method: 'POST'});
    renderPlatformAccounts(result.accounts);
    await refreshPreflight();
    showToast(result.ready ? '全部已启用账号登录有效。' : '部分账号未通过，请逐项重新登录。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = '检查全部已启用账号'; }
});

$('#publish-action').addEventListener('click', async () => {
  if (!currentJob) return showToast('请先打开已完成任务。');
  const publisher = currentDetail?.publish_capability || publishPreflight?.publisher || platformState?.publisher || runtimeCapabilities?.publishing || {};
  if (!publisher.enabled) return showToast(publisher.message || '本地发布适配器未启用。');
  if (!currentDetail?.publish_capability?.sau_available) return showToast('本地发布适配器不可用。');
  await refreshPreflight();
  const targets = selectedPendingPublishTargets();
  if (!targets.length) return showToast('当前启用平台均已发布，无需重复提交。');
  const missingConfirmations = targets.filter(platform => !publishTargetConfirmations.has(platform));
  if (missingConfirmations.length) return showToast(`请先完成人工确认：${missingConfirmations.join('、')}`);
  const notReady = targets.filter(platform => {
    const account = platformState?.accounts?.[platform];
    return !(account?.valid === true && account.cookie_present && !account.stale);
  });
  if (notReady.length) return showToast(`请先完成登录预检：${notReady.join('、')}`);
  try {
    const result = await api(`/api/jobs/${currentJob}/publish-multi`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({targets, confirmed_targets: targets})});
    $('#publish-status').textContent = result.message;
    await openJob(currentJob, false);
  } catch (error) { showToast(error.message); }
});

$('#metrics-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!currentJob) return showToast('请先打开首期任务。');
  const button = $('#save-metrics-analysis');
  const originalLabel = button.textContent;
  button.disabled = true;
  button.textContent = '正在保存并分析…';
  renderNextVideoAnalysis({state: 'running'});
  try {
    const payload = Object.fromEntries(new FormData(event.target).entries());
    const result = await api(`/api/jobs/${currentJob}/metrics`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    renderNextVideoAnalysis(result.next_video_analysis);
    requestAnimationFrame(() => $('#next-video-result-heading').scrollIntoView({behavior: 'smooth', block: 'start'}));
    showToast(result.next_video_analysis?.state === 'ready' ? '数据已保存，下一条视频方向已生成。' : '数据已保存，待核心指标补全后再定下一条。');
  } catch (error) {
    setNextAnalysisProgress('failed', '分析失败，请查看提示后重试');
    showToast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = originalLabel;
  }
});

function buildDataDrivenNextVideoPayload(sourceJobId, sourceStatus, oneClickJob, digitalHumanMode) {
  const matchingOneClickJob = oneClickJob && [
    oneClickJob.job_id,
    oneClickJob.render_job_id,
    oneClickJob.review_job_id,
  ].includes(sourceJobId) ? oneClickJob : null;
  const contexts = [matchingOneClickJob, sourceStatus, sourceStatus?.ip_context]
    .filter(context => context && typeof context === 'object');
  const scope = contexts.find(context => (
    String(context.ip_id || '').trim() && String(context.content_lane_id || '').trim()
  ));
  if (!scope) return null;
  const snapshotId = contexts
    .map(context => String(context.profile_snapshot_id || '').trim())
    .find(Boolean);
  const payload = {
    digital_human_mode: digitalHumanMode,
    ip_id: String(scope.ip_id).trim(),
    content_lane_id: String(scope.content_lane_id).trim(),
  };
  if (snapshotId) {
    payload.profile_snapshot_id = snapshotId;
  } else {
    const requestedProfileVersion = contexts
      .map(context => context.requested_profile_version)
      .find(version => version !== undefined && version !== null && String(version).trim());
    payload.requested_profile_version = requestedProfileVersion ?? 'current';
  }
  return payload;
}

async function requestDataDrivenNextVideo(sourceJobId, payload) {
  if (!payload) return null;
  return api(`/api/jobs/${sourceJobId}/next-video/create`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
}

$('#next-video-analysis').addEventListener('click', async event => {
  const copyButton = event.target.closest('[data-copy-next-direction]');
  if (copyButton) {
    const text = $('#next-video-analysis').dataset.copyText || '';
    if (!text) return showToast('下一条方向尚未生成。');
    await navigator.clipboard.writeText(text);
    showToast('下一条方向已复制。');
    return;
  }
  const createButton = event.target.closest('[data-create-next-video]');
  if (!createButton) return;
  if (!currentJob) return showToast('请先打开需要复盘的源任务。');
  const mode = document.querySelector('input[name="digital_human_mode"]:checked')?.value || 'heygen_web_manual';
  const payload = buildDataDrivenNextVideoPayload(
    currentJob, currentDetail?.status, currentOneClickJob, mode
  );
  if (!payload) {
    setNextAnalysisProgress('waiting', '请先为源任务绑定 IP 与内容线');
    return showToast('当前源任务缺少 IP 与内容线绑定，请先选择并冻结资料后再制作下一条。');
  }
  const originalLabel = createButton.textContent;
  createButton.disabled = true;
  createButton.textContent = '正在生成数据驱动口播稿…';
  setNextAnalysisProgress('running', '正在锁定真实数据');
  try {
    const job = await requestDataDrivenNextVideo(currentJob, payload);
    setNextAnalysisProgress('complete', '新任务已创建，正在打开内容复核');
    showView('overview');
    renderOneClickJob(job);
    showToast(job.idempotent_reuse ? '已打开同一数据版本的内容复核任务。' : '数据驱动新稿已生成，请先复核完整文案。');
  } catch (error) {
    const validationFailure = error.status === 422;
    setNextAnalysisProgress(
      'failed',
      validationFailure ? 'IP 资料或冻结快照校验失败，请修正后重试' : '制作任务创建失败，请按提示处理'
    );
    showToast(validationFailure ? `IP 资料或冻结快照校验失败：${error.message}` : error.message);
  } finally {
    createButton.disabled = false;
    createButton.textContent = originalLabel;
  }
});

async function syncPlatformMetrics(button, platform = '') {
  if (!currentJob) return showToast('请先打开一个已发布任务。');
  button.disabled = true;
  const originalLabel = button.textContent;
  button.textContent = '同步中…';
  try {
    const suffix = platform ? `?platform=${encodeURIComponent(platform)}` : '';
    const result = await api(`/api/jobs/${currentJob}/metrics/collect${suffix}`, {method: 'POST'});
    $$('#metrics-form [name]').forEach(input => input.value = result.metrics?.[input.name] || '');
    renderMetricsTracking(result.metrics_tracking, currentDetail?.published_platforms || []);
    renderNextVideoAnalysis(result.next_video_analysis);
    showToast(result.errors && Object.keys(result.errors).length ? '已同步可用平台，请查看失败行的具体原因。' : '平台真实数据已同步。');
  } catch (error) { showToast(error.message); }
  finally { button.disabled = false; button.textContent = originalLabel; }
}

$('#sync-platform-metrics').addEventListener('click', event => {
  syncPlatformMetrics(event.currentTarget).catch(error => showToast(error.message));
});

$('#metrics-platform-list').addEventListener('click', event => {
  const detailsButton = event.target.closest('[data-metrics-details]');
  if (detailsButton) {
    const detailRow = $(`#metrics-detail-${detailsButton.dataset.metricsDetails}`);
    if (!detailRow) return;
    const opening = detailRow.classList.contains('hidden');
    detailRow.classList.toggle('hidden', !opening);
    if (opening) expandedMetricsPlatforms.add(detailsButton.dataset.metricsDetails);
    else expandedMetricsPlatforms.delete(detailsButton.dataset.metricsDetails);
    detailsButton.setAttribute('aria-expanded', String(opening));
    detailsButton.textContent = opening ? '收起诊断' : '查看诊断';
    return;
  }
  const button = event.target.closest('[data-metrics-platform]');
  if (!button) return;
  if (button.dataset.loginRequired === 'true') {
    showView('accounts');
    showToast('请在账号管理重新登录后再同步。');
    return;
  }
  syncPlatformMetrics(button, button.dataset.metricsPlatform).catch(error => showToast(error.message));
});

function ipMemoryUrl(ipId, suffix = '') {
  return `/api/ip-memory/ips/${encodeURIComponent(ipId)}${suffix}`;
}

function setCurrentIPScope(ipId, laneId = '') {
  ipMemoryState.ipId = String(ipId || '').trim();
  ipMemoryState.laneId = String(laneId || '').trim();
  $('#ip-memory-ip-id').value = ipMemoryState.ipId;
  $('#one-click-ip-id').value = ipMemoryState.ipId;
  $('#one-click-lane-id').value = ipMemoryState.laneId;
  $('#one-click-ip-scope').textContent = ipMemoryState.ipId
    ? `${ipMemoryState.ipId}${ipMemoryState.laneId ? ` / ${ipMemoryState.laneId}` : ' / 请选择内容线'}`
    : '请先在 IP记忆 选择当前 IP 与内容线';
}

function renderIPMemoryRecords(target, records, emptyText, renderItem) {
  target.innerHTML = records.length
    ? records.map(renderItem).join('')
    : `<p class="inline-status">${escapeHtml(emptyText)}</p>`;
}

function restoreIPMemoryFirstSix(result) {
  const form = $('#ip-memory-first-six-form');
  const answers = result?.answers || {};
  for (let question = 1; question <= 6; question += 1) {
    const field = form.elements.namedItem(String(question));
    if (field) field.value = answers[String(question)] || '';
  }
  const restored = Object.keys(answers).length;
  const pending = (result?.candidates || []).filter(item => item.status === 'pending').length;
  $('#ip-memory-first-six-note').textContent = restored
    ? `已从服务端恢复 ${restored} 项 · 待确认 ${pending} 项`
    : '当前范围尚未保存答案；保存只进入候选资料，仍需人工确认。';
}

function renderIPMemoryCandidates(records) {
  renderIPMemoryRecords(
    $('#ip-memory-candidate-list'),
    records,
    '当前 IP 与内容线没有待确认资料。',
    candidate => {
      const source = candidate.source_ref || candidate.source_type || '来源未命名';
      const scope = candidate.scope === 'content_lane' ? '当前内容线' : 'IP 全局';
      return `<article class="ip-memory-record">
        <b>${escapeHtml(candidate.category || 'identity')} · ${escapeHtml(scope)}</b>
        <span>${escapeHtml(candidate.statement || '')}</span>
        <small>${escapeHtml(candidate.source_type || 'manual')} · ${escapeHtml(source)} · 置信度 ${escapeHtml(candidate.confidence ?? '--')}</small>
        <button type="button" class="secondary compact" data-confirm-candidate="${escapeHtml(candidate.candidate_id)}" data-statement="${escapeHtml(candidate.statement || '')}" data-category="${escapeHtml(candidate.category || 'identity')}" data-scope="${escapeHtml(candidate.scope || 'global')}">确认事实</button>
      </article>`;
    }
  );
}

function renderIPMemoryFacts(records) {
  renderIPMemoryRecords(
    $('#ip-memory-fact-list'),
    records,
    '当前资料版本没有正式事实。',
    fact => {
      const sources = (fact.sources || []).map(source => `
        <li><b>${escapeHtml(source.relation_type || 'source')}</b><span>${escapeHtml(source.source_type || 'manual')} · ${escapeHtml(source.source_ref || source.candidate_id || '')}</span></li>`).join('');
      return `<article class="ip-memory-record">
        <b>${escapeHtml(fact.category || 'identity')} · ${escapeHtml(fact.scope === 'content_lane' ? '当前内容线' : 'IP 全局')}</b>
        <span>${escapeHtml(fact.statement || '')}</span>
        <small>${escapeHtml(fact.sensitivity || 'normal')} · ${escapeHtml(fact.fact_id || '')}</small>
        <ul class="ip-memory-source-list">${sources || '<li><span>没有可用来源记录</span></li>'}</ul>
      </article>`;
    }
  );
}

function renderIPMemoryLearning(result) {
  if (result?.error) {
    $('#ip-memory-learning-list').innerHTML = `<p class="inline-status">学习记录读取失败：${escapeHtml(result.error)}，请刷新重试。</p>`;
    return;
  }
  const records = [
    ...(result.preference_candidates || []).map(item => ({...item, kind: 'preference_candidate'})),
    ...(result.confirmed_preferences || []).map(item => ({...item, kind: 'confirmed_preference'})),
    ...(result.performance_memories || []).map(item => ({...item, kind: 'performance'})),
  ];
  renderIPMemoryRecords($('#ip-memory-learning-list'), records, '当前范围尚无学习记录，继续收集真实任务与平台数据。', item => {
    const label = item.kind === 'performance'
      ? `效果经验 · ${item.platform || '--'}`
      : item.kind === 'confirmed_preference' ? '已确认偏好' : '偏好提案';
    const evidence = item.examples?.length
      ? `样本 ${item.occurrence_count ?? item.examples.length} · 示例 ${item.examples.length}`
      : `样本 ${item.sample_size ?? '--'}`;
    const detail = item.kind === 'performance'
      ? (item.recommendation || '继续收集已校验样本')
      : (item.pattern || item.rule || '未命名偏好');
    return `<article class="ip-memory-record"><b>${escapeHtml(label)}</b><span>${escapeHtml(detail)}</span><small>${escapeHtml(evidence)} · 置信度 ${escapeHtml(item.confidence_level || item.confidence || '--')} · 仅作证据，不自动判定因果</small></article>`;
  });
}

function renderIPMemoryRecommendations(result) {
  if (result?.error) {
    $('#ip-memory-learning-list').innerHTML = `<p class="inline-status">平台建议读取失败：${escapeHtml(result.error)}，请刷新重试。</p>`;
    return;
  }
  const records = result?.recommendations || [];
  renderIPMemoryRecords($('#ip-memory-learning-list'), records, '当前平台暂无达到阈值的建议；全量学习证据仍已自动读取。', item => {
    const label = item.kind === 'performance'
      ? `平台建议 · ${item.platform || '--'}`
      : '偏好建议 · 待人工确认';
    const evidence = item.examples?.length
      ? `样本 ${item.sample_size ?? item.examples.length} · 示例 ${item.examples.length}`
      : `样本 ${item.sample_size ?? '--'}`;
    const detail = item.kind === 'performance'
      ? (item.recommendation || item.explanation || '继续收集已校验样本')
      : (item.explanation || item.pattern || '未命名偏好');
    return `<article class="ip-memory-record"><b>${escapeHtml(label)}</b><span>${escapeHtml(detail)}</span><small>${escapeHtml(evidence)} · 置信度 ${escapeHtml(item.confidence_level || item.confidence || '--')} · 仅作证据，不自动判定因果</small></article>`;
  });
}

function renderIPMemoryBackupStatus(result) {
  if (result?.error) {
    $('#ip-memory-backup-detail').innerHTML = `<p class="inline-status">备份状态读取失败：${escapeHtml(result.error)}，请刷新重试。</p>`;
    return;
  }
  const latest = result?.latest_backup;
  $('#ip-memory-backup-detail').innerHTML = `<article class="ip-memory-record"><b>SQLite ${escapeHtml(result?.journal_mode || 'unknown').toUpperCase()} · 每日保留 ${escapeHtml(result?.daily_retention ?? '--')} 份</b><span>${latest ? `最近备份：${escapeHtml(latest.name)}` : '尚未生成每日备份'}</span><small>每日备份 ${escapeHtml(result?.daily_count ?? 0)} 份 · 迁移前备份 ${escapeHtml(result?.pre_migration_count ?? 0)} 份 · 状态只读</small></article>`;
}

async function loadIPMemory(ipId) {
  if (!ipId) return;
  const base = `/api/ip-memory/ips/${encodeURIComponent(ipId)}`;
  const [summary, lanesResult, assetsResult, authResult, versionResult, backupResult] = await Promise.all([
    api(base), api(`${base}/lanes`), api(`${base}/assets`),
    api(`${base}/authorizations`), api(`${base}/versions/current`).catch(() => null),
    api(`${base}/backups`).catch(error => ({error: error.message}))
  ]);
  const lanes = lanesResult.content_lanes || [];
  const assets = assetsResult.assets || [];
  const authorizations = authResult.authorizations || [];
  ipMemoryState.summary = summary;
  if (!lanes.some(item => item.content_lane_id === ipMemoryState.laneId)) ipMemoryState.laneId = lanes[0]?.content_lane_id || '';
  setCurrentIPScope(ipId, ipMemoryState.laneId);
  const laneQuery = encodeURIComponent(ipMemoryState.laneId);
  const [firstSixResult, candidatesResult, factsResult] = ipMemoryState.laneId
    ? await Promise.all([
      api(`${base}/first-six?content_lane_id=${laneQuery}`),
      api(`${base}/candidates?content_lane_id=${laneQuery}&status=pending`),
      api(`${base}/facts?content_lane_id=${laneQuery}`),
    ])
    : [{answers: {}, candidates: []}, {candidates: []}, {facts: []}];
  $('#ip-memory-name').textContent = summary.ip?.display_name || ipId;
  $('#ip-memory-updated').textContent = `服务端资料已读取 · ${new Date().toLocaleString('zh-CN')}`;
  $('#ip-memory-lane-count').textContent = String(lanes.length);
  $('#ip-memory-asset-count').textContent = String(assets.length);
  $('#ip-memory-auth-count').textContent = String(authorizations.filter(item => item.status === 'valid').length);
  $('#ip-memory-version-count').textContent = versionResult?.version_number ?? versionResult?.profile_version ?? '--';
  renderIPMemoryRecords($('#ip-memory-lane-list'), lanes, '尚未创建内容线。', lane => `
    <button type="button" class="ip-memory-record ${lane.content_lane_id === ipMemoryState.laneId ? 'selected' : ''}" data-ip-lane="${escapeHtml(lane.content_lane_id)}">
      <b>${escapeHtml(lane.name)}</b><span>${escapeHtml(lane.audience)}</span><small>${escapeHtml(lane.objective)} · ${escapeHtml(lane.content_lane_id)}</small>
    </button>`);
  renderIPMemoryRecords($('#ip-memory-asset-list'), assets, '当前 IP 尚无资产登记。', asset => {
    const usable = authorizations.filter(auth => auth.asset_id === asset.asset_id && auth.status === 'valid').length;
    return `<article class="ip-memory-record"><b>${escapeHtml(asset.asset_type)} · ${escapeHtml(asset.asset_id)}</b><span>${escapeHtml(asset.local_path || asset.provider_asset_id || '无本地路径')}</span><small>${escapeHtml(asset.status)} · 有效授权 ${usable}</small></article>`;
  });
  restoreIPMemoryFirstSix(firstSixResult);
  renderIPMemoryCandidates(candidatesResult.candidates || []);
  renderIPMemoryFacts(factsResult.facts || []);
  $('#ip-memory-version-detail').innerHTML = versionResult
    ? `<article class="ip-memory-record"><b>版本 ${escapeHtml(versionResult.version_number ?? versionResult.profile_version ?? '--')}</b><span>${escapeHtml(versionResult.change_summary || '服务端当前版本')}</span><small>${escapeHtml(versionResult.profile_version_id || versionResult.version_id || '')}</small></article>`
    : '<p class="inline-status">尚未创建资料版本。</p>';
  renderIPMemoryBackupStatus(backupResult);
  const learningResult = ipMemoryState.laneId
    ? await api(`${base}/learning/records?content_lane_id=${laneQuery}`).catch(error => ({error: error.message}))
    : {preference_candidates: [], confirmed_preferences: [], performance_memories: []};
  renderIPMemoryLearning(learningResult);
}

async function loadIPRecommendations(platform) {
  const {ipId, laneId} = ipMemoryState;
  if (!ipId || !laneId || !platform) throw new Error('请先选择 IP、内容线并填写平台。');
  const result = await api(`${ipMemoryUrl(ipId)}/learning/recommendations?content_lane_id=${encodeURIComponent(laneId)}&platform=${encodeURIComponent(platform)}`);
  renderIPMemoryRecommendations(result);
}

function renderIPSnapshotGate(job) {
  const panel = $('#ip-snapshot-confirmation');
  if (!panel) return;
  const awaiting = job.stage === 'IP_SNAPSHOT_CONFIRMATION_REQUIRED' || job.state === 'ip_snapshot_confirmation_required';
  const snapshotFrozen = Boolean(job.profile_snapshot_id) && ['IP_SNAPSHOT_FROZEN', 'ip_snapshot_frozen'].includes(job.stage || job.state);
  panel.classList.toggle('hidden', !awaiting && !snapshotFrozen);
  if (!awaiting && !snapshotFrozen) return;
  $('#ip-snapshot-status').textContent = job.message || (snapshotFrozen ? '服务端冻结快照已核验。' : '等待你确认本任务资料范围。');
  $('#ip-snapshot-state').textContent = snapshotFrozen ? '已冻结' : '待确认';
  $('#ip-snapshot-scope').textContent = `${job.ip_id || '--'} / ${job.content_lane_id || '--'}`;
  $('#ip-snapshot-version').textContent = String(job.profile_version || job.requested_profile_version || 'current');
  $('#ip-snapshot-authorizations').textContent = '冻结时由服务端按 IP、内容线和有效期筛选';
  $('#ip-snapshot-performance').textContent = '仅纳入达到样本阈值且适用当前范围的经验';
  $('#ip-snapshot-sensitive').textContent = 'sensitive 永不进入任务；personal 默认排除';
  $('#ip-snapshot-id').textContent = job.profile_snapshot_id || '尚未由服务端冻结';
  const continueButton = $('#ip-snapshot-continue');
  continueButton.disabled = !snapshotFrozen;
  $('#ip-snapshot-confirm').disabled = snapshotFrozen;
}

$('#ip-memory-load-form').addEventListener('submit', async event => {
  event.preventDefault();
  const ipId = new FormData(event.currentTarget).get('ip_id')?.trim();
  try { await loadIPMemory(ipId); showToast('IP 资料已从服务端读取。'); } catch (error) { showToast(error.message); }
});
$('#ip-memory-create-toggle').addEventListener('click', () => $('#ip-memory-create-form').classList.toggle('hidden'));
$('#ip-memory-create-form').addEventListener('submit', async event => {
  event.preventDefault();
  const displayName = new FormData(event.currentTarget).get('display_name')?.trim();
  try {
    const created = await api('/api/ip-memory/ips', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({display_name: displayName})});
    await loadIPMemory(created.ip_id); event.currentTarget.reset(); showToast('IP 已创建。');
  } catch (error) { showToast(error.message); }
});
$('#ip-memory-refresh').addEventListener('click', () => loadIPMemory(ipMemoryState.ipId).catch(error => showToast(error.message)));
$('#ip-memory-lane-list').addEventListener('click', event => {
  const button = event.target.closest('[data-ip-lane]'); if (!button) return;
  setCurrentIPScope(ipMemoryState.ipId, button.dataset.ipLane); loadIPMemory(ipMemoryState.ipId).catch(error => showToast(error.message));
});
$('#ip-memory-lane-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!ipMemoryState.ipId) return showToast('请先读取或创建 IP。');
  const values = Object.fromEntries(new FormData(event.currentTarget));
  try { const lane = await api(`${ipMemoryUrl(ipMemoryState.ipId)}/lanes`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values)}); setCurrentIPScope(ipMemoryState.ipId, lane.content_lane_id); event.currentTarget.reset(); await loadIPMemory(ipMemoryState.ipId); } catch (error) { showToast(error.message); }
});
$('#ip-memory-first-six-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!ipMemoryState.ipId || !ipMemoryState.laneId) return showToast('请先选择 IP 与内容线。');
  const answers = Object.fromEntries([...new FormData(event.currentTarget)].filter(([, value]) => String(value).trim()));
  try { await api(`${ipMemoryUrl(ipMemoryState.ipId)}/first-six`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({content_lane_id: ipMemoryState.laneId, answers})}); await loadIPMemory(ipMemoryState.ipId); showToast('首次六问已保存为候选资料，请继续治理确认。'); } catch (error) { showToast(error.message); }
});
$('#ip-memory-first-six-skip').addEventListener('click', () => showToast('已安全跳过；空白答案不会进入资料或任务提示词。'));
$('#ip-memory-candidate-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!ipMemoryState.ipId) return showToast('请先选择 IP。');
  const values = Object.fromEntries(new FormData(event.currentTarget));
  if (values.scope === 'content_lane') values.content_lane_id = ipMemoryState.laneId;
  Object.assign(values, {source_type: 'manual', confidence: 1});
  try {
    await api(`${ipMemoryUrl(ipMemoryState.ipId)}/candidates`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values)});
    event.currentTarget.reset();
    await loadIPMemory(ipMemoryState.ipId);
  } catch (error) { showToast(error.message); }
});
$('#ip-memory-candidate-list').addEventListener('click', async event => {
  const button = event.target.closest('[data-confirm-candidate]'); if (!button) return;
  const payload = {candidate_ids: [button.dataset.confirmCandidate], statement: button.dataset.statement, category: button.dataset.category, scope: button.dataset.scope, sensitivity: 'normal', confirmed_by: 'user'};
  if (payload.scope === 'content_lane') payload.content_lane_id = ipMemoryState.laneId;
  try { await api(`${ipMemoryUrl(ipMemoryState.ipId)}/facts/confirm`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)}); await loadIPMemory(ipMemoryState.ipId); showToast('候选已确认并进入正式事实。'); } catch (error) { showToast(error.message); }
});
$('#ip-memory-learning-form').addEventListener('submit', event => { event.preventDefault(); loadIPRecommendations(new FormData(event.currentTarget).get('platform')?.trim()).catch(error => showToast(error.message)); });
$('#ip-memory-export').addEventListener('click', async event => {
  if (!ipMemoryState.ipId) return showToast('请先读取或创建要导出的 IP。');
  event.currentTarget.disabled = true;
  $('#ip-memory-transfer-status').textContent = '正在生成仅含结构化资料和资产清单的导出包…';
  try {
    const response = await fetch(`/api/ip-memory/ips/${encodeURIComponent(ipMemoryState.ipId)}/export`, {method: 'POST'});
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail?.message || payload.detail || '导出失败');
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `mango-ip-memory-${ipMemoryState.ipId}.zip`;
    link.click();
    URL.revokeObjectURL(url);
    $('#ip-memory-transfer-status').textContent = '导出完成。ZIP 不包含密钥、平台认证状态或供应商登录信息。';
  } catch (error) { showToast(error.message); $('#ip-memory-transfer-status').textContent = error.message; }
  finally { event.currentTarget.disabled = false; }
});

function clearIPMemoryImportPreview() {
  ipMemoryImportPreview = null;
  $('#ip-memory-import-preview').classList.add('hidden');
  const applyButton = $('#ip-memory-import-apply');
  applyButton.disabled = true;
  $('#ip-memory-import-form').reset();
}

function collectIPMemoryConflictResolutions() {
  const resolutions = {};
  const controls = $$('[data-import-conflict-resolution]');
  controls.forEach(control => {
    if (control.value) resolutions[control.dataset.importConflictResolution] = control.value;
  });
  return {resolutions, complete: controls.every(control => Boolean(control.value))};
}

function refreshIPMemoryImportApplyState() {
  const merge = $('#ip-memory-import-mode').value === 'merge';
  const targetReady = Boolean(ipMemoryImportPreview?.target_ip_id);
  const resolutionState = collectIPMemoryConflictResolutions();
  $('#ip-memory-import-apply').disabled = !ipMemoryImportPreview?.hashes_valid
    || (merge && (!targetReady || !resolutionState.complete));
}

function renderIPMemoryImportPreview(preview) {
  ipMemoryImportPreview = preview;
  $('#ip-memory-import-preview').classList.remove('hidden');
  $('#ip-memory-import-hash-state').textContent = preview.hashes_valid ? '全部哈希通过' : '校验失败';
  $('#ip-memory-import-source').textContent = `${preview.source_display_name || '--'} · ${preview.source_ip_id || '--'}`;
  $('#ip-memory-import-id-count').textContent = `${Object.keys(preview.id_map || {}).length} 项`;
  $('#ip-memory-import-asset-warnings').textContent = `缺失 ${(preview.missing_assets || []).length} · 云端 ${(preview.cloud_only_assets || []).length}`;
  $('#ip-memory-import-auth-warnings').textContent = `${(preview.unusable_authorizations || []).length} 项保持不可用`;
  renderIPMemoryRecords(
    $('#ip-memory-import-conflicts'),
    preview.conflicts || [],
    '没有发现 ID 或正式事实冲突。',
    item => {
      if (item.type !== 'confirmed_fact') {
        return `<article class="ip-memory-record"><b>${escapeHtml(item.type || '冲突')}</b><span>${escapeHtml(item.statement || item.source_id || '')}</span><small>${escapeHtml(item.resolution || '已安全规划重映射')}</small></article>`;
      }
      const targetStatements = (item.target_statements || [])
        .map(target => `${target.statement || '--'}${target.confirmed_at ? ` · ${target.confirmed_at}` : ''}`)
        .join('\n');
      const kind = item.conflict_kind === 'duplicate' ? '重复事实' : '潜在冲突';
      return `<article class="ip-memory-record ip-memory-conflict-record">
        <b>${escapeHtml(kind)} · ${escapeHtml(item.source_fact_id || '')}</b>
        <span><strong>导入：</strong>${escapeHtml(item.statement || '')}</span>
        <small><strong>当前 IP：</strong>${escapeHtml(targetStatements || '未读到对照内容')}</small>
        <label>处理方式
          <select data-import-conflict-resolution="${escapeHtml(item.source_fact_id || '')}">
            <option value="">请逐项选择</option>
            <option value="keep_existing">保留当前事实，导入内容只作来源</option>
            <option value="import_as_new">保留两条，导入为新事实</option>
            <option value="skip">跳过该导入事实</option>
          </select>
        </label>
      </article>`;
    }
  );
  $('#ip-memory-import-mode').value = 'new_ip';
  const applyButton = $('#ip-memory-import-apply');
  applyButton.disabled = !preview.hashes_valid;
  refreshIPMemoryImportApplyState();
  $('#ip-memory-transfer-status').textContent = 'dry-run 已完成；数据库尚未发生任何写入。请复核后再应用。';
}

$('#ip-memory-import-form').addEventListener('submit', async event => {
  event.preventDefault();
  const file = $('#ip-memory-import-file').files?.[0];
  if (!file) return showToast('请选择 IP 资料 ZIP。');
  clearIPMemoryImportPreview();
  const form = new FormData();
  form.append('package', file);
  if (ipMemoryState.ipId) form.append('target_ip_id', ipMemoryState.ipId);
  const button = event.currentTarget.querySelector('button[type=submit]');
  button.disabled = true;
  $('#ip-memory-transfer-status').textContent = '正在校验 manifest、文件哈希、缺失资产和授权状态…';
  try {
    renderIPMemoryImportPreview(await api('/api/ip-memory/import/preview', {method: 'POST', body: form}));
  } catch (error) { showToast(error.message); $('#ip-memory-transfer-status').textContent = `预检失败：${error.message}`; }
  finally { button.disabled = false; }
});

$('#ip-memory-import-mode').addEventListener('change', event => {
  const merge = event.currentTarget.value === 'merge';
  refreshIPMemoryImportApplyState();
  if (merge && !ipMemoryImportPreview?.target_ip_id) {
    showToast('该预演未绑定合并目标，请先读取目标 IP 后重新预检。');
  }
});
$('#ip-memory-import-conflicts').addEventListener('change', event => {
  if (event.target.matches('[data-import-conflict-resolution]')) {
    refreshIPMemoryImportApplyState();
  }
});
$('#ip-memory-import-cancel').addEventListener('click', clearIPMemoryImportPreview);
$('#ip-memory-import-apply').addEventListener('click', async event => {
  if (!ipMemoryImportPreview) return showToast('请先完成 dry-run 预检。');
  const mode = $('#ip-memory-import-mode').value;
  const resolutionState = collectIPMemoryConflictResolutions();
  if (mode === 'merge' && !resolutionState.complete) {
    return showToast('合并前必须逐条选择正式事实的处理方式。');
  }
  event.currentTarget.disabled = true;
  try {
    const result = await api(`/api/ip-memory/import/${encodeURIComponent(ipMemoryImportPreview.preview_id)}/apply`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        mode,
        target_ip_id: mode === 'merge' ? ipMemoryImportPreview.target_ip_id : null,
        conflict_resolutions: mode === 'merge' ? resolutionState.resolutions : {}
      })
    });
    clearIPMemoryImportPreview();
    await loadIPMemory(result.ip_id);
    showToast('IP 资料已安全导入并生成新的当前版本。');
    $('#ip-memory-transfer-status').textContent = `导入完成：${result.ip_id} · 撤回授权恢复 0 项。`;
  } catch (error) { showToast(error.message); event.currentTarget.disabled = false; }
});
$('#ip-snapshot-refresh').addEventListener('click', async () => {
  if (!currentOneClickJob?.job_id) return showToast('当前没有一键任务。');
  try { renderOneClickJob(await api(`/api/one-click/${currentOneClickJob.job_id}`)); } catch (error) { showToast(error.message); }
});
$('#ip-snapshot-confirm').addEventListener('click', async event => {
  if (!currentOneClickJob?.job_id) return showToast('当前没有等待确认的任务。');
  event.currentTarget.disabled = true;
  try {
    const personal_fact_ids = [];
    const job = await api(`/api/one-click/${currentOneClickJob.job_id}/ip-snapshot/confirm`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({personal_fact_ids})});
    renderOneClickJob(job); showToast('服务端已冻结本任务 IP 资料。');
  } catch (error) { showToast(error.message); event.currentTarget.disabled = false; }
});
$('#ip-snapshot-continue').addEventListener('click', async () => {
  if (!currentOneClickJob?.job_id || !currentOneClickJob.profile_snapshot_id) return;
  try { renderOneClickJob(await api(`/api/one-click/${currentOneClickJob.job_id}/ip-context/prepare`, {method: 'POST'})); } catch (error) { showToast(error.message); }
});

setCurrentIPScope('', '');

showView('overview');
Promise.allSettled([loadMediaEngines(), loadViralAvatar(), loadFoundation(), loadPlatformAccounts(), fetchJobs(), restoreLatestImportJob(), restoreLatestOneClickJob()])
  .then(rebindLatestOneClickResultToPublish)
  .catch(error => showToast(error.message));
setInterval(async () => {
  await fetchJobs().catch(() => {});
  if (currentJob && !document.querySelector('[data-panel=publish]').classList.contains('hidden')) {
    await openJob(currentJob, false).catch(() => {});
  }
}, 4000);
