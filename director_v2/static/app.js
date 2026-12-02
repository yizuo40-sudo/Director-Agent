"use strict";

const $ = selector => document.querySelector(selector);
const log = $("#log"), input = $("#input"), sidebar = $("#sidebar");
let sessions = [], activeId = "", mode = "chat", archivedView = false;
let modelOptions = [], defaultModelName = "";
let tasks = new Map(), busy = false, activeRequest = null, recording = null, pendingFiles = [];
let deliveredTaskReplies = new Set();
let initialized = false;
const taskPhases = new Set(["awaiting_review_evidence","awaiting_director_decision","awaiting_system_evidence","degraded_recovery","created", "planning", "ready", "submitting", "submitted", "waiting", "waiting_images", "waiting_video", "recovering", "editing", "registering", "promoting"]);
const phaseLabel = {awaiting_review_evidence:"待修复或补证",awaiting_director_decision:"等待导演决策",awaiting_system_evidence:"系统正在补充证据",degraded_recovery:"等待恢复方案",awaiting_approval:"等待你批准",created:"已创建",planning:"正在规划",ready:"准备提交",submitting:"正在提交",submitted:"已提交",waiting:"生成中",waiting_images:"正在制作角色",waiting_video:"正在制作视频",editing:"正在剪辑",registering:"成片入库",promoting:"转入正式库",complete:"已完成",failed:"失败",cancelled:"已取消",recovering:"正在自动恢复"};
const kindLabel = {image:"图片",video:"视频",review:"检查",project:"导演制作"};
phaseLabel.awaiting_director_review = "等待导演审核";
phaseLabel.awaiting_director_review_attention = "需要总导演处理重试上限";
phaseLabel.workflow_error = "系统执行错误，已保存断点";

function toast(message) {
  const node = $("#toast"); node.textContent = message; node.classList.add("show");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => node.classList.remove("show"), 3200);
}
async function json(url, options = {}) {
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(data.detail || `请求失败（HTTP ${response.status}）`);
  return data;
}
function setMode(next) {
  mode = ["chat", "image", "video"].includes(next) ? next : "chat";
  for (const button of document.querySelectorAll(".mode-picker button"))
    button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  input.placeholder = ({chat:"先讨论剧本；输入“生成剧本”进入审核锁定流程",image:"新任务按剧本→分镜→人物→场景依次审核制作",video:"首轮全部镜头自动生成，审核后只补拍不过的镜头"})[mode];
  input.focus();
}
function updateAuthorizationLabel() {
  const current = sessions.find(item => item.session_id === activeId);
  $("#security-menu span").textContent = current?.authorization_mode === "full_authorized" ? "完全授权" : "本地安全";
}
function updateModelLabel() {
  const current = sessions.find(item => item.session_id === activeId);
  const selected = current?.model_name || defaultModelName;
  const option = modelOptions.find(item => item.id === selected);
  $("#model-label").textContent = option?.label || selected || "本地模型";
}
async function setSessionModel(modelId) {
  if (!activeId || busy) return;
  const changed = await json("/api/sessions/" + encodeURIComponent(activeId) + "/model", {
    method:"PATCH", headers:{"Content-Type":"application/json"}, body:JSON.stringify({model_id:modelId})
  });
  sessions = sessions.map(item => item.session_id === activeId ? changed : item);
  updateModelLabel();
  toast("当前会话已切换至 " + $("#model-label").textContent);
}
async function setAuthorizationMode(next) {
  if (!activeId) return;
  const changed = await json("/api/sessions/" + encodeURIComponent(activeId) + "/authorization", {
    method:"PATCH", headers:{"Content-Type":"application/json"}, body:JSON.stringify({mode:next})
  });
  sessions = sessions.map(item => item.session_id === activeId ? changed : item);
  updateAuthorizationLabel();
  toast(next === "full_authorized" ? "已启用完全授权：生产任务自动执行" : "已启用本地安全：生产任务需逐项批准");
}
function setConnection(state, label) {
  const el = $("#connection"); el.classList.toggle("online", state === "online");
  el.classList.toggle("busy", state === "busy"); el.querySelector("span:last-child").textContent = label;
}
function sessionTitle(item) { return item?.title || "新建任务"; }
function visibleSessions() {
  const query = $("#thread-search").value.trim().toLowerCase();
  return sessions.filter(item => Boolean(item.archived) === archivedView && sessionTitle(item).toLowerCase().includes(query));
}
function showMenu(anchor, rows) {
  document.querySelectorAll(".floating-menu").forEach(node => node.remove());
  const menu = document.createElement("div"); menu.className = "floating-menu";
  for (const [label, action] of rows) {
    const button = document.createElement("button"); button.textContent = label;
    button.onclick = () => { menu.remove(); Promise.resolve(action()).catch(error => toast(error.message)); };
    menu.append(button);
  }
  document.body.append(menu);
  const rect = anchor.getBoundingClientRect();
  menu.style.left = Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8)) + "px";
  menu.style.top = Math.max(8, Math.min(rect.bottom + 4, innerHeight - menu.offsetHeight - 8)) + "px";
  setTimeout(() => document.addEventListener("click", () => menu.remove(), {once:true}), 0);
}
function showDialog(title, build) {
  const dialog = document.createElement("dialog"); dialog.className = "modal";
  const head = document.createElement("div"); head.className = "modal-head";
  const strong = document.createElement("strong"); strong.textContent = title;
  const close = document.createElement("button"); close.className = "icon-btn"; close.textContent = "×";
  close.setAttribute("aria-label", "关闭"); close.onclick = () => dialog.close(); head.append(strong, close);
  const body = document.createElement("div"); body.className = "modal-body";
  dialog.append(head, body); document.body.append(dialog);
  dialog.addEventListener("close", () => dialog.remove()); dialog.showModal();
  build(body); return dialog;
}
function line(body, label, value) {
  const card = document.createElement("div"); card.className = "modal-card";
  const name = document.createElement("strong"); name.textContent = label;
  const detail = document.createElement("div"); detail.textContent = String(value); detail.style.overflowWrap = "anywhere";
  card.append(name, detail); body.append(card);
}
async function loadSessions() {
  sessions = await json("/api/sessions?include_archived=true"); renderSessions();
}
function renderSessions() {
  const host = $("#thread-list"); host.replaceChildren();
  for (const item of visibleSessions()) {
    const row = document.createElement("div"); row.className = "thread" + (item.session_id === activeId ? " active" : "");
    const select = document.createElement("button"); select.className = "thread-select";
    const icon = document.createElement("span"); icon.className = "thread-icon"; icon.textContent = "▤";
    const label = document.createElement("span"); label.className = "thread-title"; label.textContent = sessionTitle(item);
    select.append(icon, label); select.onclick = () => selectSession(item.session_id);
    const more = document.createElement("button"); more.className = "thread-more"; more.textContent = "···";
    more.title = "任务操作"; more.onclick = event => { event.stopPropagation(); showMenu(more, [
      ["重命名", () => renameSession(item)],
      [item.archived ? "取消归档" : "归档", () => setArchived(item, !item.archived)],
      ["复制会话编号", () => navigator.clipboard.writeText(item.session_id).then(() => toast("会话编号已复制"))],
    ]); };
    row.append(select, more); host.append(row);
  }
}
async function renameSession(item) {
  const title = prompt("为任务命名", sessionTitle(item));
  if (!title?.trim()) return;
  await json("/api/sessions/" + encodeURIComponent(item.session_id), {
    method:"PATCH", headers:{"Content-Type":"application/json"}, body:JSON.stringify({title:title.trim()})
  }); await loadSessions();
  if (item.session_id === activeId) $("#thread-name").textContent = title.trim();
}
async function setArchived(item, archived) {
  await json("/api/sessions/" + encodeURIComponent(item.session_id) + (archived ? "/archive" : "/unarchive"), {method:"POST"});
  await loadSessions();
  if (archived && item.session_id === activeId) {
    const next = sessions.find(session => !session.archived);
    if (next) await selectSession(next.session_id); else await createSession();
  }
}
async function createSession() {
  const item = await json("/api/sessions", {method:"POST"});
  await loadSessions(); await selectSession(item.session_id); input.focus();
}
function eventMillis(value) {
  if (typeof value === "number") return value < 1e12 ? value * 1000 : value;
  return value ? Date.parse(value) || 0 : 0;
}
function placeByTime(node, createdAt) {
  const when = eventMillis(createdAt);
  if (when) {
    node.dataset.when = String(when);
    const later = [...log.children].find(child => Number(child.dataset.when || 0) > when);
    if (later) { log.insertBefore(node, later); return; }
  }
  log.append(node);
}
function appendMessage(role, content, createdAt) {
  if (!content?.trim()) return;
  const welcome = log.querySelector(".welcome"); if (welcome) welcome.remove();
  const row = document.createElement("div"); row.className = "entry " + (role === "user" ? "user" : "assistant");
  if (role !== "user") { const avatar = document.createElement("div"); avatar.className = "entry-avatar"; avatar.textContent = "导"; row.append(avatar); }
  const body = document.createElement("div"); body.className = "entry-body"; body.textContent = content;
  row.append(body); placeByTime(row, createdAt); log.scrollTop = log.scrollHeight;
}
function renderRun(run) {
  let card = document.getElementById("run-" + run.run_id);
  if (!card) {
    card = document.createElement("details"); card.id = "run-" + run.run_id;
    card.className = "run-progress"; placeByTime(card, run.created_at);
  }
  const steps = run.steps || [];
  const signature = JSON.stringify([run.status, steps]);
  if (card._renderSignature === signature) return card;
  const wasOpen = card.open;
  const openedGroups = new Set([...card.querySelectorAll(".run-group[open]")].map(group => group.dataset.key));
  const phaseFor = text => /^联网检索|^正在联网|^已取得.*来源|^去重后/.test(text) ? "联网检索" :
    /^网页读取/.test(text) ? "网页读取" :
    /模型|显存|本轮请求已完成/.test(text) ? "模型回答" :
    /错误|失败|异常/.test(text) ? "错误" : "任务准备";
  const groups = [];
  for (const step of steps) {
    const phase = phaseFor(step.text);
    if (!groups.length || groups[groups.length - 1].phase !== phase) groups.push({phase, steps:[]});
    groups[groups.length - 1].steps.push(step);
  }
  card.replaceChildren();
  const summary = document.createElement("summary"); summary.className = "run-summary";
  const title = document.createElement("span"); title.className = "run-title";
  title.textContent = "运行过程 · " + (run.status === "running" ? "进行中" : run.status === "failed" ? "失败" : "已结束");
  const latest = document.createElement("span"); latest.className = "run-latest";
  latest.textContent = steps.at(-1)?.text || "等待服务接收消息…";
  const count = document.createElement("span"); count.className = "run-count";
  count.textContent = `${steps.length} 步`;
  summary.append(title, latest, count); card.append(summary);
  const body = document.createElement("div"); body.className = "run-body";
  for (const [index, group] of groups.entries()) {
    const section = document.createElement("details"); section.className = "run-group";
    section.dataset.key = `${index}:${group.phase}`;
    section.open = openedGroups.has(section.dataset.key);
    const heading = document.createElement("summary"); heading.className = "run-group-summary";
    heading.textContent = `${group.phase} · ${group.steps.length} 步`;
    const events = document.createElement("div"); events.className = "run-events";
    for (const step of group.steps) {
      const event = document.createElement("div"); event.className = "run-event";
      const time = document.createElement("time"); time.textContent = new Date(step.created_at).toLocaleTimeString();
      const detail = document.createElement("span"); detail.textContent = step.text;
      event.append(time, detail); events.append(event);
    }
    section.append(heading, events); body.append(section);
  }
  card.append(body); card.open = wasOpen;
  card._renderSignature = signature;
  card.classList.toggle("failed", run.status === "failed");
  if (log.scrollHeight - log.scrollTop - log.clientHeight < 140) log.scrollTop = log.scrollHeight;
  return card;
}
function showWelcome() {
  const box = document.createElement("div"); box.className = "welcome";
  const mark = document.createElement("div"); mark.className = "welcome-mark"; mark.textContent = "🎬";
  const title = document.createElement("h1"); title.textContent = "今天想拍一个什么故事？";
  const detail = document.createElement("p"); detail.textContent = "一个对话一个任务。你审核产出，系统按锁定内容自动制作；交付后可选择性返修。";
  const suggestions = document.createElement("div"); suggestions.className = "suggestions";
  for (const [text, suggestedMode] of [["构思一部悬疑短剧","chat"],["根据讨论生成剧本","chat"],["生成一部14镜短剧的剧本","chat"]]) {
    const button = document.createElement("button"); button.className = "suggestion"; button.textContent = text;
    button.onclick = () => { setMode(suggestedMode); input.value = text; input.focus(); };
    suggestions.append(button);
  }
  box.append(mark, title, detail, suggestions); log.append(box);
}
function taskAssets(task) {
  const result = task.result || {};
  const clips = task.kind === "video" && Array.isArray(result.sequence?.clips)
    ? result.sequence.clips.filter(clip => clip.asset_id).map((clip, index) => ({
        id:clip.asset_id, kind:"video", name:`镜头 ${index + 1} · ${clip.duration} 秒`
      })) : [];
  for (const source of [result.result, result, result.data, result.job])
    if (source && Array.isArray(source.assets)) return [...clips, ...source.assets];
  return clips;
}
function taskStageLabel(task) {
  if (task.result?.reviewed_workflow) return `第${task.result.workflow_step}步 · ${task.result.workflow_step_label}`;
  if (task.phase === "awaiting_director_decision") return "等待导演决策";
  if (task.phase === "awaiting_system_evidence") return "系统正在补充证据";
  if (task.phase === "degraded_recovery") return "等待恢复方案";
  const tool = task.result?.current_tool || "";
  if (tool.startsWith("scene_reference:")) {
    if (task.phase === "awaiting_review_evidence" || task.phase === "awaiting_system_evidence") return "场景参考待修复或补证";
    if (tool.endsWith(":repair_plan")) return "正在制定场景局部修复方案";
    if (tool.endsWith(":repair_critique")) return "正在独立复核场景修复方案";
    if (tool.endsWith(":repair_generate")) return "正在生成场景修复候选";
    if (tool === "scene_reference:revise_held_lighting") return "正在修订未决室内光照方案";
    if (task.phase === "waiting_images" || tool.endsWith(":generate")) return "正在生成场景九宫格";
    if (tool.endsWith(":review")) return "正在审核场景参考";
    if (tool === "scene_reference:ready") return "场景参考已审核";
    return "正在规划地点与日夜参考";
  }
  if (task.phase === "awaiting_review_evidence" || task.phase === "awaiting_system_evidence") return tool === "edit_preflight" ? "剪辑源片待修复" : "审核待办已保存";
  if (task.phase === "planning") {
    if (tool.startsWith("review:")) return "正在审片";
    if (tool.startsWith("deferred:")) return "待取证镜头已登记";
    if (tool.startsWith("deferred_repair:")) return "局部修复镜头已登记";
    if (tool.startsWith("repair_plan:") || tool === "plan_repair" || tool === "critique_repair_plan") return "正在制定修复方案";
    if (tool === "read_file") return "正在核对素材与证据";
  }
  if (task.phase === "waiting_video" && task.result?.first_pass_total > 0 &&
      task.result.first_pass_completed >= task.result.first_pass_total) return "正在生成补片";
  return phaseLabel[task.phase] || task.phase;
}
function taskProgressText(task, seconds) {
  const result = task.result || {};
  const tool = result.current_tool || "";
  let text = "运行过程 · " + taskStageLabel(task);
  if (tool.startsWith("scene_reference:") && result.scene_reference_total)
    text += ` · 已审核场景参考 ${result.scene_reference_completed || 0}/${result.scene_reference_total}`;
  if (task.kind === "video" && result.sequence) {
    const total = (task.tool_args?.shots || []).length;
    text += ` · 第 ${Math.min((result.sequence.index || 0) + 1, total)} / ${total} 个镜头`;
  }
  if (task.phase === "planning" && tool.startsWith("plan_scene:") && result.scene_planning) {
    const plan = result.scene_planning;
    const step = {draft:"拆分镜头",bindings:"核对角色参考",timing:"安排动作和对白时长"}[plan.step] || "校验分镜";
    text += ` · 已保存 ${Object.keys(plan.scenes || {}).length} 场 · ${plan.current_scene} ${step}`;
  } else if (tool.startsWith("first_pass:")) {
    text += ` · 首轮素材 ${result.first_pass_completed || 0}/${result.first_pass_total || "待统计"}`;
  } else if (task.phase === "planning" && tool.startsWith("review:")) {
    text += ` · ${tool.slice(7)}`;
  } else if (task.phase === "planning" && tool.startsWith("deferred")) {
    text += ` · ${tool.slice(tool.indexOf(":") + 1)} · 继续处理其余镜头`;
  }
  const reviews = Object.values(result.shot_reviews || {});
  if (reviews.length && result.first_pass_total) {
    const sceneReview = Boolean(result.scene_reference_total) || reviews.some(review => review.scene_asset_id && review.scene_reference_sha256);
    const displayedReviews = sceneReview ? reviews.filter(review => review.scene_asset_id && review.scene_reference_sha256) : reviews;
    const detected = displayedReviews.filter(review => (review.limited_checks_passed ?? review.passed) === true).length;
    const defects = displayedReviews.filter(review => review.hard_failure === true && (review.limited_checks_passed ?? review.passed) !== true).length;
    const uncertain = displayedReviews.length - detected - defects;
    text += sceneReview
      ? ` · 场景对照审核记录 ${displayedReviews.length}/${result.first_pass_total} 镜`
      : ` · 已审 ${reviews.length}/${result.first_pass_total} 镜`;
    if (sceneReview && reviews.length > displayedReviews.length) text += ` · 旧记录 ${reviews.length - displayedReviews.length} 镜待复核`;
    text += `：有限检测通过 ${detected}、缺陷 ${defects}、待确认 ${uncertain}`;
    if (["planning", "waiting_video"].includes(task.phase)) text += " · 全部验收后进入剪辑";
  }
  if (typeof seconds === "number") text += ` · 本步骤已运行 ${seconds} 秒`;
  return text;
}
function renderTask(task) {
  if (task.phase === "awaiting_director_decision" && typeof Notification !== "undefined" && Notification.permission === "granted") {
    const noticeKey=`director-wait:${task.task_id}:${task.updated_at}`;
    if (!sessionStorage.getItem(noticeKey)) {
      const wait=task.result?.workflow_wait || {};
      new Notification("Director Agent 等待导演决策",{body:`在等：${wait.waiting_for || "流程决策"}；期限：${wait.timeout_at || "已设置"}`});
      sessionStorage.setItem(noticeKey,"sent");
    }
  }
  tasks.set(task.task_id, task);
  let card = document.getElementById("task-" + task.task_id);
  const wasOpen = card?.classList.contains("open");
  const instructionOpen = Boolean(card?.querySelector(".task-instruction[open]"));
  const mediaTiles = new Map([...card?.querySelectorAll(".task-asset[data-media-key]") || []]
    .map(tile => [tile.dataset.mediaKey, tile]));
  const playing = new Set([...card?.querySelectorAll("video") || []].filter(player => !player.paused && !player.ended));
  if (!card) { card = document.createElement("section"); card.id = "task-" + task.task_id; placeByTime(card, task.created_at); }
  card.className = "task-card" + (wasOpen ? " open" : ""); card.replaceChildren();
  const title = document.createElement("div"); title.className = "task-title";
  title.textContent = (kindLabel[task.kind] || task.kind) + " · " + taskStageLabel(task);
  let instruction;
  if (task.instruction.length > 180) {
    instruction = document.createElement("details"); instruction.className = "task-instruction";
    instruction.open = instructionOpen;
    const preview = document.createElement("summary");
    preview.textContent = task.instruction.slice(0, 130).replace(/\s+/g, " ") + "… 查看完整任务说明";
    const full = document.createElement("pre"); full.textContent = task.instruction;
    instruction.append(preview, full);
  } else {
    instruction = document.createElement("div"); instruction.className = "task-instruction";
    instruction.textContent = task.instruction;
  }
  const meta = document.createElement("div"); meta.className = "task-meta";
  meta.textContent = "任务 " + task.task_id + (task.job_ids?.length ? ` · ${task.job_ids.length} 张素材` : task.job_id ? " · 工作台 " + task.job_id : "");
  const progress = document.createElement("div"); progress.className = "task-progress";
  progress.textContent = taskProgressText(task);
  card.append(title, instruction, meta, progress);
  if (task.result?.reviewed_workflow) {
    const summary = document.createElement("pre");
    const lockNames = {script:"剧本",board:"分镜",characters:"人物",scenes:"场景"};
    summary.textContent = task.result.response + "\n已锁定：" + Object.keys(task.result.locks || {}).map(k => lockNames[k] || k.replace("shot:", "镜头 ")).join("、");
    card.append(summary);
    if (task.result.candidate) {
      const candidate = document.createElement("pre");
      candidate.textContent = typeof task.result.candidate === "string" ? task.result.candidate : JSON.stringify(task.result.candidate, null, 2);
      card.append(candidate);
    }
  }
  const wait = task.result?.workflow_wait;
  if (wait) {
    const waitDetails = document.createElement("pre"); waitDetails.className = "task-wait-details";
    waitDetails.textContent = `在等：${wait.waiting_for || "未说明"}\n负责人：${wait.owner || "未指定"}\n缺少：${wait.missing_what || "无"}\n超时：${wait.timeout_at || "未设置"}`;
    card.append(waitDetails);
  }
  const steps = document.createElement("div"); steps.className = "task-steps";
  steps.textContent = "正在读取运行步骤…"; card.append(steps);
  loadTaskEvents(task.task_id, card).catch(() => { steps.textContent = "运行记录暂不可读"; });
  if (task.error) { const error = document.createElement("p"); error.textContent = task.error; card.append(error); }
  const plan = task.kind === "project" ? task.result?.plan : null;
  if (plan) {
    const details = document.createElement("details"); details.className = "project-plan";
    const summary = document.createElement("summary"); summary.textContent = "查看剧本、角色与分镜";
    const body = document.createElement("pre");
    body.textContent = `${plan.title || "未命名"}\n\n剧本\n${plan.screenplay || ""}\n\n角色\n` +
      (plan.characters || []).map((person, index) => `${index + 1}. ${person.name}：${person.description}`).join("\n") +
      "\n\n分镜\n" + (plan.shots || []).map((shot, index) =>
        `${index + 1}. ${shot.duration}秒 · ${shot.action}`).join("\n\n");
    details.append(summary, body); card.append(details);
  }
  const assets = taskAssets(task);
  if (assets.length) {
    const grid = document.createElement("div"); grid.className = "task-assets";
    for (const asset of assets) {
      if (!asset.id) continue;
      const isVideo = asset.kind === "video" || task.kind === "video";
      const mediaUrl = isVideo
        ? "http://127.0.0.1:8766" + (typeof asset.url === "string" && asset.url.startsWith("/assets/")
          ? asset.url : "/assets/" + encodeURIComponent(asset.id) + ".mp4")
        : "/api/assets/" + encodeURIComponent(asset.id);
      const mediaKey = JSON.stringify([asset.id, isVideo, mediaUrl]);
      let tile = mediaTiles.get(mediaKey);
      if (!tile) {
        tile = document.createElement("div"); tile.className = "task-asset"; tile.dataset.mediaKey = mediaKey;
        if (isVideo) {
          const player = document.createElement("video"); player.src = mediaUrl; player.controls = true;
          player.preload = "metadata"; player.playsInline = true; tile.append(player);
        }
        const link = document.createElement("a"); link.href = mediaUrl;
        link.target = "_blank"; link.rel = "noopener";
        if (!isVideo) { const img = document.createElement("img"); img.src = link.href; img.loading = "lazy"; link.append(img); }
        link.append(document.createElement("span")); tile.append(link);
      }
      const player = tile.querySelector("video");
      const displayName = (asset.shot_id ? asset.shot_id + " · " : "") + (asset.name || "素材 " + asset.id);
      if (player) player.setAttribute("aria-label", displayName);
      const img = tile.querySelector("img"); if (img) img.alt = asset.name || asset.id;
      tile.querySelector("a span").textContent = displayName;
      grid.append(tile);
    }
    card.append(grid);
    for (const player of playing) if (card.contains(player) && player.paused) player.play().catch(() => {});
  }
  const actions = document.createElement("div"); actions.className = "task-actions";
  const detail = document.createElement("button"); detail.textContent = "查看运行记录";
  detail.onclick = () => { card.classList.toggle("open"); if (card.classList.contains("open")) loadTaskEvents(task.task_id, card); };
  actions.append(detail);
  if (task.result?.reviewed_workflow) addWorkflowControls(task, card, actions);
  if (task.phase === "awaiting_review_evidence") {
    const button = document.createElement("button");
    button.textContent = "核对待办并接续";
    button.onclick = () => resumeTask(task.task_id).catch(error => toast(error.message));
    actions.appendChild(button);
  }
  if (task.phase === "degraded_recovery") {
    const retry = document.createElement("button"); retry.textContent = "缩小范围自动重试一次";
    retry.onclick = () => chooseRecovery(task.task_id, "automatic_degraded_retry").catch(error => toast(error.message));
    const waitForDirector = document.createElement("button"); waitForDirector.textContent = "挂起等导演决策";
    waitForDirector.onclick = () => chooseRecovery(task.task_id, "await_director_decision").catch(error => toast(error.message));
    actions.append(retry, waitForDirector);
  }
  if (task.phase === "awaiting_director_decision") {
    const decide = document.createElement("button"); decide.textContent = "已处理，沿断点继续";
    decide.onclick = async () => {
      const resumed=await json("/api/tasks/"+task.task_id+"/decision",{method:"POST"}); renderTask(resumed);
    };
    actions.append(decide);
  }
  if (task.phase === "awaiting_approval") {
    const approve = document.createElement("button"); approve.textContent = "批准并开始";
    approve.onclick = async () => { const changed = await json("/api/tasks/" + task.task_id + "/approve", {method:"POST"}); renderTask(changed); };
    actions.append(approve);
  }
  if (task.phase === "submitted" || task.phase === "waiting" ||
      (task.phase === "recovering" && task.result?.sequence)) {
    const refresh = document.createElement("button");
    refresh.textContent = "刷新状态";
    refresh.onclick = () => resumeTask(task.task_id).catch(error => toast(error.message)); actions.append(refresh);
  }
  if (["awaiting_approval", "created", "planning", "ready"].includes(task.phase)) {
    const cancel = document.createElement("button"); cancel.textContent = "停止";
    cancel.onclick = async () => { const result = await json("/api/tasks/" + task.task_id + "/cancel", {method:"POST"}); renderTask(result.task); };
    actions.append(cancel);
  }
  if (task.phase === "complete" && task.error?.includes("正式入库")) {
    const retry = document.createElement("button"); retry.textContent = "重试入库";
    retry.onclick = () => resumeTask(task.task_id).catch(error => toast(error.message)); actions.append(retry);
  }
  card.append(actions);
  const details = document.createElement("div"); details.className = "task-details"; card.append(details);
  if (wasOpen) loadTaskEvents(task.task_id, card).catch(error => toast(error.message));
  log.scrollTop = log.scrollHeight;
}

function addWorkflowControls(task, card, actions) {
  if (!["review", "needs_director_attention"].includes(task.result.workflow_status)) return;
  const feedback = document.createElement("textarea"); feedback.placeholder = "不过或验收返修：说明哪里不符合要求";
  feedback.style.cssText = "display:block;width:100%;min-height:72px;margin:12px 0;padding:10px;box-sizing:border-box";
  feedback.setAttribute("aria-label", "导演审核意见"); card.append(feedback);
  const shotDecisions = {};
  const step = task.result.workflow_step;
  if ([6, 7].includes(step)) {
    const ids = step === 7 ? task.result.retake_ids : (task.result.assets || []).map(a => a.shot_id);
    for (const id of ids) {
      const row = document.createElement("label"); row.style.marginRight = "12px";
      const checked = document.createElement("input"); checked.type = "checkbox"; checked.checked = true;
      checked.onchange = () => { shotDecisions[id] = checked.checked; };
      shotDecisions[id] = true; row.append(checked, document.createTextNode(id + " 通过")); card.append(row);
    }
  }
  const submit = async (passed) => {
    const decisions = [6, 7].includes(step) ? (passed ? shotDecisions : Object.fromEntries(Object.keys(shotDecisions).map(id => [id, false]))) : null;
    const changed = await json(`/api/workflows/${encodeURIComponent(task.session_id)}/review`, {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({revision:task.result.workflow_revision, passed, reason:feedback.value, decisions})});
    renderTask(changed);
  };
  const approve = document.createElement("button"); approve.textContent = step === 12 ? "验收通过，封存任务" : [6, 7].includes(step) ? "提交逐镜审核，自动继续" : "通过，锁定并自动继续";
  approve.onclick = () => submit(true).catch(e => toast(e.message)); actions.append(approve);
  if (step !== 12) {
    const reject = document.createElement("button"); reject.textContent = [6, 7].includes(step) ? "全部不过，重拍" : "不过，按意见重生成";
    reject.onclick = () => submit(false).catch(e => toast(e.message)); actions.append(reject);
  } else {
    const layer = document.createElement("select");
    for (const [value, text] of [["shots", "指定镜头有问题"], ["characters", "人物有问题"], ["scenes", "场景有问题"]]) {
      const option = document.createElement("option"); option.value = value; option.textContent = text; layer.append(option);
    }
    const ids = document.createElement("input"); ids.placeholder = "镜号，例如 S03,S08";
    const retake = document.createElement("button"); retake.textContent = "按意见解锁返修";
    retake.onclick = async () => {
      try {
        const changed = await json(`/api/workflows/${encodeURIComponent(task.session_id)}/unlock`, {method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({revision:task.result.workflow_revision, layer:layer.value, shot_ids:ids.value.split(/[，,\s]+/).filter(Boolean).map(x=>x.toUpperCase()), reason:feedback.value})});
        renderTask(changed);
      } catch (e) { toast(e.message); }
    };
    actions.append(layer, ids, retake);
  }
  const audit = document.createElement("details"); const label = document.createElement("summary"); label.textContent = "审核与解锁日志";
  const body = document.createElement("pre"); body.textContent = JSON.stringify(task.result.audit, null, 2); audit.append(label, body); card.append(audit);
}
async function loadTaskEvents(id, card) {
  try {
    const events = await json("/api/tasks/" + id + "/events");
    const details = card.querySelector(".task-details");
    const steps = card.querySelector(".task-steps");
    const labels = {created:"任务已建立",awaiting_approval:"等待批准",planning:"正在规划",ready:"参数已准备",
      submitting:"正在提交工作台",submitted:"工作台已接收",waiting:"正在生成",waiting_images:"正在制作参考图",
      waiting_video:"正在制作镜头",editing:"正在剪辑",registering:"正在登记成片",promoting:"正在转入正式库",
      complete:"已完成",failed:"任务失败",recovering:"正在自动恢复",cancelled:"已停止"};
    const lines = events.map(event => `${new Date(event.created_at).toLocaleTimeString()} · ${labels[event.event_type] || event.event_type}`);
    if (steps) steps.textContent = lines.slice(-8).join("\n") || "暂无运行记录";
    if (details) details.textContent = lines.join("\n") || "暂无运行记录";
  } catch (error) { const steps = card.querySelector(".task-steps"); if (steps) steps.textContent = "运行记录暂不可读"; }
}
async function resumeTask(id) {
  const result = await json("/api/tasks/" + id + "/resume", {method:"POST"});
  if (activeId === result.task.session_id) renderTask(result.task);
  return result.task;
}
async function chooseRecovery(id, mode) {
  const task = await json("/api/tasks/" + id + "/recovery", {method:"POST",
    headers:{"Content-Type":"application/json"},body:JSON.stringify({mode})});
  renderTask(task);
}
async function refreshTasks() {
  if (!activeId) return;
  const sessionId = activeId;
  const items = await json("/api/tasks?session_id=" + encodeURIComponent(sessionId));
  if (sessionId !== activeId) return;
  for (const item of items.reverse()) {
    const previous = tasks.get(item.task_id);
    if (!previous || previous.updated_at !== item.updated_at) renderTask(item);
    if (item.result?.autonomous && item.phase === "complete" && item.result?.response?.trim()
        && !deliveredTaskReplies.has(item.task_id)) {
      deliveredTaskReplies.add(item.task_id);
      appendMessage("assistant", item.result.response, item.updated_at);
    }
  }
  const projectChildren = new Set(items.filter(item => item.kind === "project").flatMap(item =>
    [item.result?.image_task_id, item.result?.video_task_id].filter(Boolean)));
  const live = items.filter(item => taskPhases.has(item.phase)
    && !projectChildren.has(item.task_id));
  for (const item of live) {
    const card = document.getElementById("task-" + item.task_id);
    if (card) {
      loadTaskEvents(item.task_id, card);
      if (item.phase === "planning") {
        const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(item.updated_at)) / 1000));
        const progress = card.querySelector(".task-progress");
        if (progress) progress.textContent = taskProgressText(item, seconds);
      }
    }
  }
  if (!busy) {
    const deps = await json("/api/dependencies");
    const missing = [["model_service","模型服务"],["workbench_bridge","工作台"],["comfyui","ComfyUI"]]
      .filter(([key]) => !deps[key]).map(([,label]) => label);
    setConnection(missing.length ? "offline" : "online",
      missing.length ? `未连接：${missing.join("、")}` : live.length ? `${live.length} 项任务运行中` : "服务已连接");
  }
}
async function selectSession(id) {
  activeId = id; localStorage.setItem("director_v2_session", id);
  updateAuthorizationLabel();
  updateModelLabel();
  history.replaceState(null, "", "?session=" + encodeURIComponent(id));
  $("#thread-name").textContent = sessionTitle(sessions.find(item => item.session_id === id));
  $("#sidebar").classList.remove("open"); setMode("chat"); renderSessions();
  const [messages, production, runs] = await Promise.all([
    json("/api/sessions/" + encodeURIComponent(id) + "/messages"),
    json("/api/tasks?session_id=" + encodeURIComponent(id)),
    json("/api/sessions/" + encodeURIComponent(id) + "/runs"),
  ]);
  if (activeId !== id) return;
  // Keep the last visible tasks while the service is temporarily disconnected.
  log.replaceChildren(); tasks = new Map(); deliveredTaskReplies = new Set();
  // Completed replies are already in the saved chat history on initial load.
  deliveredTaskReplies = new Set(production.filter(item => item.result?.autonomous && item.phase === "complete"
    && item.result?.response?.trim()).map(item => item.task_id));
  if (!messages.length && !production.length && !runs.length) showWelcome();
  const runQueues = new Map();
  for (const run of runs) {
    if (!runQueues.has(run.message)) runQueues.set(run.message, []);
    runQueues.get(run.message).push(run);
  }
  let lastRun = null;
  for (const item of messages) {
    if (item.role === "user") {
      lastRun = runQueues.get(item.content)?.shift() || null;
      appendMessage("user", item.content, lastRun?.created_at || item.timestamp);
      if (lastRun) renderRun(lastRun);
    } else {
      appendMessage("assistant", item.content, item.timestamp || lastRun?.updated_at);
    }
  }
  for (const queue of runQueues.values()) for (const run of queue) {
    appendMessage("user", run.message, run.created_at);
    renderRun(run);
  }
  for (const task of production.reverse()) renderTask(task);
  log.scrollTop = log.scrollHeight;
}
async function sendMessage(event) {
  event.preventDefault(); let message = input.value.trim(); if ((!message && !pendingFiles.length) || busy || !activeId) return;
  if (!message) message = mode === "chat" ? "请阅读我添加的文本素材" : "请根据我添加的参考图片完成生成任务";
  input.value = ""; input.style.height = "auto"; busy = true; $("#send").disabled = true;
  $("#abort").disabled = false; setConnection("busy", "正在处理…"); appendMessage("user", message);
  const runId = crypto.randomUUID();
  renderRun({run_id:runId,status:"running",steps:[]});
  const pollRun = async () => {
    try { const run = await json("/api/runs/" + runId); if (run.session_id === activeId) renderRun(run); }
    catch (error) { if (!error.message.includes("404")) console.warn("run progress", error); }
  };
  const runTimer = setInterval(pollRun, 900);
  activeRequest = new AbortController();
  try {
    const result = await json("/api/chat", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({session_id:activeId,message,mode,attachment_keys:pendingFiles.map(file => file.file_key),
                           idempotency_key:crypto.randomUUID(),run_id:runId}), signal:activeRequest.signal});
    if (result.task) renderTask(result.task);
    if (result.related_tasks) result.related_tasks.forEach(renderTask);
    if (result.route === "chat" || !result.task || result.related_tasks)
      appendMessage("assistant", result.text || "任务已记录");
    pendingFiles = []; renderPendingFiles(); await loadSessions();
  } catch (error) { appendMessage("assistant", error.name === "AbortError" ? "本轮已停止。" : "错误：" + error.message); }
  finally { clearInterval(runTimer); await pollRun(); activeRequest = null; busy = false; $("#send").disabled = false; $("#abort").disabled = true;
    setConnection("online", "服务已连接"); input.focus(); }
}
async function openPage(page) {
  sidebar.classList.remove("open");
  if (page === "首页") { toast("已回到当前任务"); return; }
  if (page === "智能体") {
    showDialog("智能体", body => {
      line(body, "导演 Agent V2", "Hermes 对话内核 + 独立任务账本 + 导演工作台适配层");
      line(body, "生产方式", "选择聊天、生图或生视频；所有生产任务保留任务 ID、工作台 ID 和素材记录。");
    }); return;
  }
  if (page === "仪表盘") {
    const all = (await Promise.all(sessions.map(item => json("/api/tasks?session_id=" + encodeURIComponent(item.session_id))))).flat();
    showDialog("仪表盘", body => {
      line(body, "会话数", sessions.length); line(body, "生产任务数", all.length);
      line(body, "已完成", all.filter(item => item.phase === "complete").length);
      line(body, "生成中", all.filter(item => taskPhases.has(item.phase)).length);
    }); return;
  }
  if (page === "系统") {
    const result = await json("/api/status");
    showDialog("系统状态", body => {
      line(body, "本地模型", result.model_name); line(body, "模型地址", result.model_base_url);
      line(body, "导演工作台", result.workbench_error || `${result.workbench_tool_count} 个工具可用`);
      line(body, "服务范围", "仅监听本机 127.0.0.1");
    }); return;
  }
  if (page === "自动化") {
    showDialog("自动化", body => line(body, "任务调度", "当前 V2 未启用定时任务。生产任务可在聊天中提交并持续跟踪。")); return;
  }
  if (page === "插件") {
    const result = await json("/api/plugins");
    showDialog("插件与工具", body => {
      line(body, "导演工作台", `${result.tools.length} 个已连接工具`);
      for (const tool of result.tools) line(body, tool.name, tool.description);
    }); return;
  }
  if (page === "记忆") {
    const result = await json("/api/memory");
    showDialog("导演记忆", body => {
      line(body, "已保存会话", result.sessions.length);
      line(body, "研究资料库", `${result.research_source_count || 0} 条带来源的网页记录`);
      for (const source of result.research_sources || [])
        line(body, source.title, `${source.fetched_at.slice(0, 10)} · ${source.extracted ? "已读取正文" : "搜索摘要"} · ${source.url}`);
      for (const item of result.sessions) line(body, item.title, `${item.message_count} 条对话 · ${item.task_count} 项生产任务`);
    });
  }
}
async function shareSession() {
  const messages = await json("/api/sessions/" + encodeURIComponent(activeId) + "/messages");
  const text = messages.map(item => `${item.role === "user" ? "你" : "导演 Agent"}：\n${item.content}`).join("\n\n");
  await navigator.clipboard.writeText(text); toast("会话内容已复制");
}
function voiceInput() {
  const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Speech) { toast("当前浏览器不支持语音识别"); return; }
  if (recording) { recording.stop(); recording = null; return; }
  recording = new Speech(); recording.lang = "zh-CN"; recording.interimResults = true;
  recording.onresult = event => {
    let text = ""; for (let index = event.resultIndex; index < event.results.length; index++) text += event.results[index][0].transcript;
    input.value = text;
  };
  recording.onend = () => recording = null;
  recording.onerror = () => { recording = null; toast("语音输入未能启动"); };
  recording.start(); toast("正在听，请开始说话");
}
function renderPendingFiles() {
  const host = $("#attachments"); host.replaceChildren(); host.hidden = pendingFiles.length === 0;
  for (const [index, file] of pendingFiles.entries()) {
    const chip = document.createElement("div"); chip.className = "attachment";
    if (file.media_kind === "image") {
      const img = document.createElement("img"); img.className = "attachment-thumb";
      img.src = file.preview_url; img.alt = file.name; chip.append(img);
    }
    const name = document.createElement("span"); name.className = "attachment-name"; name.textContent = file.name;
    const remove = document.createElement("button"); remove.type = "button"; remove.className = "attachment-remove";
    remove.textContent = "×"; remove.title = "移除素材"; remove.onclick = () => { pendingFiles.splice(index, 1); renderPendingFiles(); };
    chip.append(name, remove); host.append(chip);
  }
}
async function uploadFiles(files) {
  for (const file of files) {
    const data = new FormData(); data.append("file", file);
    toast("正在导入 " + file.name);
    try {
      const item = await json("/api/upload", {method:"POST", body:data});
      pendingFiles.push(item); renderPendingFiles(); toast("已添加素材：" + item.name);
    } catch (error) { toast(file.name + "：" + error.message); }
  }
}
async function initialize() {
  const models = await json("/api/models");
  modelOptions = models.options; defaultModelName = models.default_model;
  await loadSessions(); const requested = new URLSearchParams(location.search).get("session") || localStorage.getItem("director_v2_session");
  const initial = sessions.find(item => item.session_id === requested && !item.archived) || sessions.find(item => !item.archived);
  if (initial) await selectSession(initial.session_id); else await createSession();
  setConnection("online", "服务已连接");
  initialized = true;
}

document.querySelectorAll(".mode-picker button").forEach(button => button.onclick = () => setMode(button.dataset.mode));
document.querySelectorAll(".nav-item").forEach(button => button.onclick = () => openPage(button.dataset.page).catch(error => toast(error.message)));
$("#form").addEventListener("submit", sendMessage);
$("#new-thread").onclick = () => createSession().catch(error => toast(error.message));
$("#collapse").onclick = () => $(".app").classList.toggle("collapsed");
$("#mobile-menu").onclick = () => sidebar.classList.toggle("open");
$("#search-toggle").onclick = () => { $("#search-row").classList.toggle("open"); $("#thread-search").focus(); };
$("#search-close").onclick = () => { $("#search-row").classList.remove("open"); $("#thread-search").value = ""; renderSessions(); };
$("#thread-search").oninput = renderSessions;
$("#thread-filter").onclick = event => showMenu(event.currentTarget, [["最近任务", () => { archivedView = false; renderSessions(); }],
  ["已归档", () => { archivedView = true; renderSessions(); }]]);
$("#share-thread").onclick = () => shareSession().catch(error => toast(error.message));
$("#activity-toggle").onclick = () => showDialog("任务详情", body => {
  const items = [...tasks.values()].reverse(); line(body, "当前会话", $("#thread-name").textContent);
  for (const task of items) line(body, (kindLabel[task.kind] || task.kind) + " · " + (phaseLabel[task.phase] || task.phase), task.task_id);
});
$("#more-menu").onclick = event => showMenu(event.currentTarget, [["复制会话", shareSession],
  ["导出会话 JSON", async () => { const messages = await json("/api/sessions/" + activeId + "/messages");
    const blob = new Blob([JSON.stringify({session_id:activeId,messages,tasks:[...tasks.values()]},null,2)],{type:"application/json"});
    const anchor = document.createElement("a"); anchor.href = URL.createObjectURL(blob); anchor.download = "导演Agent-会话.json";
    anchor.click(); setTimeout(() => URL.revokeObjectURL(anchor.href), 1000); }]]);
$("#fullscreen").onclick = () => document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen?.();
$("#security-menu").onclick = event => showMenu(event.currentTarget, [
  ["本地安全 · 生产前审核", () => setAuthorizationMode("local_safe")],
  ["完全授权 · 自动执行", () => setAuthorizationMode("full_authorized")]
]);
$("#model-menu").onclick = event => showMenu(event.currentTarget, modelOptions.map(option => [
  option.label + (option.id === (sessions.find(item => item.session_id === activeId)?.model_name || defaultModelName) ? " ✓" : ""),
  () => setSessionModel(option.id)
]));
$("#voice").onclick = voiceInput;
$("#abort").onclick = () => { activeRequest?.abort(); toast("已停止等待本轮回复；已提交的外部生产任务仍会继续"); };
$("#attach").onclick = () => $("#file-input").click();
$("#attach-folder").onclick = () => $("#folder-input").click();
$("#file-input").onchange = event => { uploadFiles([...event.target.files]); event.target.value = ""; };
$("#folder-input").onchange = event => { uploadFiles([...event.target.files]); event.target.value = ""; };
input.addEventListener("paste", event => {
  const files = [...(event.clipboardData?.files || [])];
  if (files.length) { event.preventDefault(); uploadFiles(files); }
});
$(".profile").onclick = () => showDialog("工作台设置", body => {
  line(body, "服务地址", location.origin); line(body, "任务记录", "本地 SQLite 账本，关闭浏览器后保留");
  line(body, "帮助", "Enter 发送，Shift+Enter 换行。可在输入框上方选择聊天、生图或生视频。生产任务请在任务卡查看结果。");
});
input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 170) + "px"; });
input.addEventListener("keydown", event => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); $("#form").requestSubmit(); } });
document.addEventListener("keydown", event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") { event.preventDefault(); $("#search-toggle").click(); }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "n") { event.preventDefault(); createSession(); }
  if (event.key === "Escape") document.querySelectorAll(".floating-menu").forEach(node => node.remove());
});
let refreshInFlight = false;
setInterval(async () => {
  if (document.hidden || refreshInFlight) return;
  refreshInFlight = true;
  try {
    // A page first opened during an outage must recover without a manual reload.
    if (!initialized) await initialize();
    else await refreshTasks();
  }
  catch (error) { setConnection("offline", "服务暂时断开，正在自动重连；任务记录已保留"); }
  finally { refreshInFlight = false; }
  }, 3000);
initialize().catch(error => { setConnection("offline", "连接失败"); toast(error.message); });


