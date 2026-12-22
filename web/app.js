/* 延吉文旅导游 —— 豆包风格前端（原生 JS，无框架） */
"use strict";

const $ = (id) => document.getElementById(id);
const chat = $("chat");
const API = "";  // 同源：FastAPI 静态托管 + /api 接口

/* ================= 状态 ================= */
let sessionId = crypto.randomUUID ? crypto.randomUUID()
  : "s-" + Date.now() + "-" + Math.random().toString(36).slice(2, 10);
let messages = [];            // {role, content, imgUrl?, citations?, meta?}
let pendingImage = null;      // {b64, mime, name, dataUrl}
let voiceMode = true;         // true=按住说话 false=键盘输入
let recording = false;
let cancelFlag = false;
let mediaRecorder = null;
let chunks = [];
let recStart = 0;
let recTimer = null;
let startY = 0;
let streamingAbort = null;

/* ================= 初始化 ================= */
window.addEventListener("DOMContentLoaded", () => {
  try { bindEvents(); } catch (err) { console.error("事件绑定失败:", err); }
  try { loadSession(); } catch (err) { console.error("历史加载失败:", err); renderHistory(); }
});

/* ================= 事件绑定 ================= */
function bindEvents() {
  // 胶囊
  $("chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    const kind = chip.dataset.chip;
    const presets = {
      food: "延吉有什么必吃美食？推荐几家代表性的店",
      route: "帮我规划一个延吉2天1晚行程，预算1000元左右，不要太赶",
      weather: "延吉现在天气怎么样？第一次去冬天要注意什么？",
    };
    if (kind === "photo") $("fileImage").click();
    else if (kind === "voice") setVoiceMode(true);
    else if (kind === "chat") setVoiceMode(voiceMode);
    else if (presets[kind]) sendText(presets[kind]);
  });

  // 欢迎页快捷提问：点一下直接提问并出答案
  document.querySelectorAll(".quick-asks button").forEach((btn) => {
    btn.addEventListener("click", () => {
      const q = (btn.dataset.q || "").trim();
      if (q) sendText(q);
    });
  });

  // 模式切换 / 更多 / 相机
  $("btnMode").addEventListener("click", () => setVoiceMode(!voiceMode));
  $("fileImage").addEventListener("change", onImagePicked);
  $("btnMore").addEventListener("click", () => { $("sheetMask").classList.remove("hidden"); });
  $("sheetMask").addEventListener("click", onSheet);
  $("btnNew").addEventListener("click", newChat);

  // 按住说话（pointer 统一鼠标/触摸）
  const hold = $("btnHold");
  hold.addEventListener("pointerdown", onHoldStart);
  hold.addEventListener("pointerup", onHoldEnd);
  hold.addEventListener("pointerleave", onHoldLeave);
  hold.addEventListener("contextmenu", (e) => e.preventDefault());

  // 文字输入
  const input = $("textInput");
  input.addEventListener("input", () => $("btnSend").classList.toggle("hidden", !input.value.trim()));
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && input.value.trim()) sendText(); });
  $("btnSend").addEventListener("click", sendText);

  // 待发图片移除
  $("pendingImgRemove").addEventListener("click", clearPendingImage);

  // 右侧地图面板
  $("mapClose").addEventListener("click", hideMapPanel);

  // 审核卡
  $("reviewOk").addEventListener("click", () => reviewResume(true));
  $("reviewCancel").addEventListener("click", () => reviewResume(false));

  // 设置面板
  $("btnSettings").addEventListener("click", openSettings);
  $("setX").addEventListener("click", closeSettings);
  $("settingsMask").addEventListener("click", (e) => { if (e.target === $("settingsMask")) closeSettings(); });
  document.querySelectorAll(".snav").forEach((btn) => btn.addEventListener("click", () => {
    const nav = btn.dataset.snav;
    document.querySelectorAll(".snav").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".stab").forEach((sec) => sec.classList.toggle("hidden", sec.dataset.stab !== nav));
  }));
  $("setSave").addEventListener("click", onSaveSettings);
  $("setClose").addEventListener("click", closeSettings);
  $("setResetMem").addEventListener("click", onResetServerMemory);
  $("setClearLocal").addEventListener("click", onClearLocalData);
}

function setVoiceMode(on) {
  voiceMode = on;
  $("holdWrap").classList.toggle("hidden", !on);
  $("textWrap").classList.toggle("hidden", on);
  $("btnMode").textContent = on ? "键盘" : "语音";
}

/* ================= 会话与历史 ================= */
const HISTORY_KEY = "geo_sessions";
let sessions = [];   // [{id, summary, updated, messages}]

function loadSessions() {
  try { sessions = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]"); }
  catch { sessions = []; }
  if (!Array.isArray(sessions)) sessions = [];
}

function saveSessions() {
  const trim = (list) => JSON.stringify(list.slice(0, 50));
  try { localStorage.setItem(HISTORY_KEY, trim(sessions)); return; } catch {}
  // 空间不够时：把非当前会话的图片去掉再存一次
  try {
    const slim = sessions.map((s) => s.id === sessionId ? s : {
      ...s, messages: s.messages.map((m) => ({ ...m, imgUrl: null })),
    });
    localStorage.setItem(HISTORY_KEY, trim(slim));
  } catch {}
}

function currentSummary() {
  const first = messages.find((m) => m.role === "user" && m.content);
  return first ? first.content.slice(0, 40) : "新对话";
}

function saveSession() {
  if (!messages.length) { renderHistory(); return; }
  const entry = { id: sessionId, summary: currentSummary(), updated: Date.now(), messages };
  const idx = sessions.findIndex((s) => s.id === sessionId);
  if (idx >= 0) sessions[idx] = entry; else sessions.unshift(entry);
  sessions.sort((a, b) => b.updated - a.updated);
  saveSessions();
  renderHistory();
}

function fmtTime(ts) {
  const d = new Date(ts), p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}月${d.getDate()}日 ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function renderHistory() {
  const list = $("historyList");
  if (!list) return;  // 旧缓存页面没有侧栏时直接跳过
  list.innerHTML = "";
  sessions.forEach((s) => {
    const item = document.createElement("div");
    item.className = "history-item" + (s.id === sessionId ? " active" : "");
    const title = document.createElement("div");
    title.className = "hi-title";
    title.textContent = s.summary;
    const time = document.createElement("div");
    time.className = "hi-time";
    time.textContent = fmtTime(s.updated);
    item.appendChild(title);
    item.appendChild(time);
    item.addEventListener("click", () => switchSession(s.id));
    list.appendChild(item);
  });
}

function switchSession(id) {
  if (id === sessionId) return;
  const target = sessions.find((s) => s.id === id);
  if (!target) return;
  sessionId = id;
  messages = target.messages.map((m) => ({ ...m }));
  chat.querySelectorAll(".msg, .review-card").forEach((el) => el.remove());
  $("reviewCard").classList.add("hidden");
  if (messages.length) {
    messages.forEach((m) => renderMessage(m, false));
    $("welcome").classList.add("hidden");
  } else {
    $("welcome").classList.remove("hidden");
    hideMapPanel();
  }
  showLastMap();
  renderHistory();
  scrollBottom(true);
}

function loadSession() {
  loadSessions();
  // 兼容旧的单会话存档
  try {
    const legacy = JSON.parse(localStorage.getItem("geo_session") || "null");
    if (legacy && legacy.id && Array.isArray(legacy.messages) && legacy.messages.length
        && !sessions.find((s) => s.id === legacy.id)) {
      sessions.push({
        id: legacy.id,
        summary: (legacy.messages.find((m) => m.role === "user" && m.content) || {}).content?.slice(0, 40) || "历史对话",
        updated: Date.now(),
        messages: legacy.messages,
      });
      sessions.sort((a, b) => b.updated - a.updated);
      saveSessions();
    }
    localStorage.removeItem("geo_session");
  } catch {}
  if (sessions.length) {
    sessionId = sessions[0].id;
    messages = sessions[0].messages;
    messages.forEach((m) => renderMessage(m, false));
    $("welcome").classList.add("hidden");
    scrollBottom();
    showLastMap();
  }
  renderHistory();
}

function newChat() {
  sessionId = crypto.randomUUID();
  messages = [];
  chat.querySelectorAll(".msg, .review-card").forEach((el) => el.remove());
  $("welcome").classList.remove("hidden");
  $("reviewCard").classList.add("hidden");
  hideMapPanel();
  closeSheet();
  renderHistory();
}

/* ================= 右侧高德地图面板 ================= */
function showMapPanel(url, title) {
  if (!url) return;
  $("mapTitle").textContent = (title || "高德地图").slice(0, 30);
  $("mapFrame").src = url;
  $("mapOpenLink").href = url;
  $("mapPanel").classList.remove("hidden");
}

function hideMapPanel() {
  $("mapPanel").classList.add("hidden");
  $("mapFrame").src = "";
}

function showLastMap() {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role === "assistant" && m.mapUrl) {
      const q = (messages[i - 1] && messages[i - 1].role === "user")
        ? messages[i - 1].content : "";
      showMapPanel(m.mapUrl, q || "高德地图");
      return;
    }
    if (m.role === "user") return;  // 只看最后一轮
  }
}

/* ================= 设置面板 =================
   所有设置项都会随每次 /chat 请求真实生效：
   - 自定义指令/语气 → user_memory.custom_instruction（answer 节点每轮注入 prompt）
   - 忌口/同行人/预算/体力 → user_memory 对应字段（answer 节点注入 + 写入服务端画像）
   - MultiQuery 开关 → need_multiquery（服务端检索改写开关）
   - 画像档位 → profile_id（一人多档，各自记忆） */
const SETTINGS_KEY = "geo_settings";
const DEFAULT_SETTINGS = {
  instruction: "", tone: "", food: "", companion: "",
  budget: "", no_climb: false, mq: "default", profile_id: "default",
};

function getSettings() {
  try { return { ...DEFAULT_SETTINGS, ...(JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}")) }; }
  catch { return { ...DEFAULT_SETTINGS }; }
}

function saveSettings(s) {
  try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(s)); } catch {}
}

function settingsPayload() {
  const s = getSettings();
  const mem = {};
  const ci = [s.instruction.trim(), s.tone ? "回答语气：" + s.tone : ""]
    .filter(Boolean).join("；");
  if (ci) mem.custom_instruction = ci;
  const pref = {};
  if (s.food.trim()) pref.dislike_food = s.food.trim();
  if (Object.keys(pref).length) mem.preference = pref;
  if (s.companion.trim()) mem.companion = s.companion.trim();
  const n = parseFloat(s.budget);
  if (n > 0) mem.budget = { daily_max: n };
  if (s.no_climb) mem.physical = { can_climb: false };
  return {
    user_memory: mem,
    need_multiquery: s.mq === "on" ? true : (s.mq === "off" ? false : null),
    profile_id: s.profile_id || "default",
  };
}

function openSettings() {
  const s = getSettings();
  $("setInstruction").value = s.instruction;
  $("setTone").value = s.tone || "默认（口语自然）";
  $("setFood").value = s.food;
  $("setCompanion").value = s.companion;
  $("setBudget").value = s.budget;
  $("setNoClimb").checked = !!s.no_climb;
  $("setMQ").value = s.mq || "default";
  $("setProfile").value = s.profile_id || "default";
  $("setSaved").classList.add("hidden");
  $("settingsMask").classList.remove("hidden");
}

function closeSettings() { $("settingsMask").classList.add("hidden"); }

function onSaveSettings() {
  saveSettings({
    instruction: $("setInstruction").value,
    tone: $("setTone").value === "默认（口语自然）" ? "" : $("setTone").value,
    food: $("setFood").value.trim(),
    companion: $("setCompanion").value.trim(),
    budget: $("setBudget").value.trim(),
    no_climb: $("setNoClimb").checked,
    mq: $("setMQ").value,
    profile_id: $("setProfile").value,
  });
  $("setSaved").classList.remove("hidden");
  setTimeout(() => $("setSaved").classList.add("hidden"), 2200);
}

async function onResetServerMemory() {
  const s = getSettings();
  if (!confirm("确定清空云端画像记忆？（当前档位：" + s.profile_id + "，清空后不可恢复）")) return;
  try {
    const r = await fetch("/memory/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ profile_id: s.profile_id || "default" }),
    });
    const d = await r.json();
    toast(d.ok ? "云端画像记忆已清空" : "清空失败：" + (d.detail || "未知错误"));
  } catch (err) {
    toast("请求失败：" + err.message);
  }
}

function onClearLocalData() {
  if (!confirm("确定清空本浏览器的全部对话历史？不可恢复。")) return;
  sessions = [];
  try { localStorage.removeItem(HISTORY_KEY); } catch {}
  try { localStorage.removeItem("geo_session"); } catch {}
  newChat();
  toast("本地对话历史已清空");
}

/* ================= 图片 ================= */
async function onImagePicked(e) {
  const f = e.target.files && e.target.files[0];
  e.target.value = "";
  if (!f) return;
  try {
    const { b64, dataUrl } = await compressImage(f);
    pendingImage = { b64, mime: "image/jpeg", name: f.name || "图片", dataUrl };
    $("pendingImgThumb").src = dataUrl;
    $("pendingImgName").textContent = f.name || "图片";
    $("pendingImg").classList.remove("hidden");
    toast("图片已就绪，配合一句话发送（如：这家店怎么样）");
  } catch (err) {
    toast("图片读取失败：" + err.message);
  }
}
function clearPendingImage() {
  pendingImage = null;
  $("pendingImg").classList.add("hidden");
}
function compressImage(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      const MAX = 1280;
      let { width: w, height: h } = img;
      if (Math.max(w, h) > MAX) {
        const k = MAX / Math.max(w, h);
        w = Math.round(w * k); h = Math.round(h * k);
      }
      const cv = document.createElement("canvas");
      cv.width = w; cv.height = h;
      cv.getContext("2d").drawImage(img, 0, 0, w, h);
      const dataUrl = cv.toDataURL("image/jpeg", 0.85);
      URL.revokeObjectURL(url);
      resolve({ b64: dataUrl.split(",")[1], dataUrl });
    };
    img.onerror = () => reject(new Error("无法解析该图片"));
    img.src = url;
  });
}

/* ================= 按住说话 ================= */
async function onHoldStart(e) {
  if (!voiceMode || recording) return;
  e.preventDefault();
  if (e.pointerType !== "mouse" || e.button === 0) {
    startY = e.clientY;
    cancelFlag = false;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      chunks = [];
      const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
        ? "audio/webm;codecs=opus" : "";
      mediaRecorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
      mediaRecorder.ondataavailable = (ev) => { if (ev.data.size) chunks.push(ev.data); };
      mediaRecorder.onstop = onRecordStop;
      mediaRecorder.start(200);
      recording = true;
      recStart = Date.now();
      hold.classList.add("recording");
      hold.textContent = "松开 发送";
      $("recTip").classList.remove("hidden");
      recTimer = setInterval(() => {
        $("recTime").textContent = ((Date.now() - recStart) / 1000).toFixed(1) + "s";
      }, 100);
    } catch (err) {
      toast("麦克风权限被拒绝：" + err.message);
    }
  }
}

function onHoldEnd(e) {
  if (!recording) return;
  e.preventDefault();
  stopRecording();
}

function onHoldLeave(e) {
  if (!recording) return;
  if (Math.abs(e.clientY - startY) > 80) cancelFlag = true;  // 上滑取消
}

document.addEventListener("pointermove", (e) => {
  if (!recording) return;
  if (startY - e.clientY > 80) {
    cancelFlag = true;
    $("btnHold").textContent = "松开 取消";
  } else {
    cancelFlag = false;
    $("btnHold").textContent = "松开 发送";
  }
});

/* 手指/鼠标滑出按钮后松开：在 document 层兜底结束录音 */
document.addEventListener("pointerup", (e) => {
  if (recording) stopRecording();
});

function stopRecording() {
  clearInterval(recTimer);
  recording = false;
  $("btnHold").classList.remove("recording");
  $("btnHold").textContent = "按住说话";
  $("recTip").classList.add("hidden");
  if (mediaRecorder && mediaRecorder.state !== "inactive") mediaRecorder.stop();
}

async function onRecordStop() {
  const blob = new Blob(chunks, { type: mediaRecorder.mimeType || "audio/webm" });
  mediaRecorder.stream.getTracks().forEach((t) => t.stop());
  if (cancelFlag) { toast("已取消"); return; }
  if (blob.size < 2000) { toast("说话时间太短，没录到内容"); return; }
  toastWrap("识别中…");
  try {
    const wav = await blobToWav16k(blob);
    const fd = new FormData();
    fd.append("file", new Blob([wav], { type: "audio/wav" }), "speech.wav");
    const r = await fetch("/asr/transcribe", { method: "POST", body: fd });
    if (!r.ok) {
      const t = await r.text();
      toast("识别失败：" + t.slice(0, 140));
      return;
    }
    const d = await r.json();
    const text = (d.text || "").trim();
    if (!text) { toast("未识别到语音内容"); return; }
    closeToast();
    sendText(text);
  } catch (err) {
    toast("语音识别出错：" + err.message);
  }
}

/* MediaRecorder 产物统一解码 → 16kHz 单声道 WAV（服务端稳定支持） */
async function blobToWav16k(blob) {
  const buf = await blob.arrayBuffer();
  const AC = window.AudioContext || window.webkitAudioContext;
  const ctx = new AC();
  const audio = await ctx.decodeAudioData(buf);
  const ch = audio.getChannelData(0);
  const target = 16000;
  const ratio = audio.sampleRate / target;
  const len = Math.floor(ch.length / ratio);
  const data = new Float32Array(len);
  for (let i = 0; i < len; i++) data[i] = ch[Math.floor(i * ratio)];
  await ctx.close();
  // WAV 编码（16bit PCM）
  const buffer = new ArrayBuffer(44 + len * 2);
  const view = new DataView(buffer);
  const ws = (o, s) => { for (let i = 0; i < s.length; i++) view.setUint8(o + i, s.charCodeAt(i)); };
  ws(0, "RIFF"); view.setUint32(4, 36 + len * 2, true); ws(8, "WAVE");
  ws(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true);
  view.setUint16(22, 1, true); view.setUint32(24, target, true);
  view.setUint32(28, target * 2, true); view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ws(36, "data"); view.setUint32(40, len * 2, true);
  let off = 44;
  for (let i = 0; i < len; i++, off += 2) {
    const v = Math.max(-1, Math.min(1, data[i]));
    view.setInt16(off, v < 0 ? v * 0x8000 : v * 0x7FFF, true);
  }
  return buffer;
}

/* ================= 发送 /chat ================= */
function sendText(forced) {
  const input = $("textInput");
  const q = (forced !== undefined ? forced : input.value).trim();
  if (!q && !pendingImage) return;
  if (!q && pendingImage) { toast("请配一句话，例如：这是什么地方？"); return; }
  input.value = "";
  $("btnSend").classList.add("hidden");
  $("welcome").classList.add("hidden");
  closeSheet();

  const imgForMsg = pendingImage;
  const userMsg = { role: "user", content: q, imgUrl: imgForMsg ? imgForMsg.dataUrl : null };
  messages.push(userMsg);
  renderMessage(userMsg, true);
  if (imgForMsg) clearPendingImage();
  saveSession();
  streamChat(q, imgForMsg ? imgForMsg.b64 : "");
}

async function streamChat(query, imageB64) {
  const payload = {
    session_id: sessionId,
    query,
    ...settingsPayload(),
    history: messages.slice(-11, -1)
      .filter((m) => m.content && !m.content.startsWith("📷"))
      .map((m) => ({ role: m.role, content: m.content }))
      .slice(-10),
    image_base64: imageB64 || "",
  };
  const aiMsg = { role: "assistant", content: "", citations: [], meta: null };
  messages.push(aiMsg);
  const el = renderMessage(aiMsg, true);
  const bubble = el.querySelector(".bubble");
  const contentEl = document.createElement("div");
  contentEl.className = "md";
  bubble.appendChild(contentEl);
  const cursor = document.createElement("span");
  cursor.className = "cursor";
  bubble.appendChild(cursor);
  scrollBottom();

  streamingAbort = new AbortController();
  try {
    const resp = await fetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: streamingAbort.signal,
    });
    if (resp.status === 429) {
      const info = await resp.json().catch(() => ({}));
      aiMsg.content = (info.message || "请求过于频繁，请稍后再试")
        + (info.retry_after ? `（约 ${info.retry_after} 秒后可重试）` : "");
      contentEl.innerHTML = mdToHtml(aiMsg.content);
      saveSession();
      return;
    }
    if (!resp.ok || !resp.body) {
      aiMsg.content = `后端返回异常（HTTP ${resp.status}）`;
      contentEl.innerHTML = mdToHtml(aiMsg.content);
      return;
    }

    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    let currentEvent = "message";
    let firstToken = true;
    const result = { mapUrl: "", review: null, reviewId: "", visionMsg: "" };

    const handleData = (line) => {
      let d;
      try { d = JSON.parse(line.slice(5).trim()); } catch { return; }
      if (currentEvent === "vision_unavailable" || d.code === "vision_disabled" || d.code === "vision_error") {
        result.visionMsg = d.message || d.detail || "视觉模型不可用，已按纯文本回答";
        currentEvent = "message";
        return;
      }
      if (d.heartbeat === true) return;
      if (Array.isArray(d.citations) && d.citations.length) { aiMsg.citations = d.citations; return; }
      if ((d.review && typeof d.review === "object") || (d.review_required && d.review_id)) {
        result.review = d.review && typeof d.review === "object" ? (d.review.payload || d.review) : {};
        result.reviewId = d.review_id || (d.review && d.review.review_id) || "";
        return;
      }
      if (d.content === "[DONE]") {
        result.mapUrl = d.map_url || "";
        aiMsg.meta = {
          trace_id: d.trace_id, streaming: d.streaming,
          first_token_ms: d.first_token_ms, usage: d.usage,
        };
        if (d.review_required && d.review_id) {
          result.review = result.review || d.review || {};
          result.reviewId = d.review_id;
        }
        return;
      }
      if (typeof d.content === "string") {
        aiMsg.content += d.content;
        if (firstToken) { cursor.remove(); firstToken = false; }
        contentEl.innerHTML = mdToHtml(aiMsg.content);
        scrollBottom(true);
      }
    };

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!line) { currentEvent = "message"; continue; }
        if (line.startsWith("event:")) { currentEvent = line.slice(6).trim(); continue; }
        if (line.startsWith("data:")) handleData(line);
      }
    }
    cursor.remove();
    if (!aiMsg.content && result.review) {
      bubble.remove();
      messages.pop();
    } else if (!aiMsg.content) {
      aiMsg.content = result.visionMsg || "（后端没有返回内容）";
      contentEl.innerHTML = mdToHtml(aiMsg.content);
    } else if (result.visionMsg) {
      const tip = document.createElement("div");
      tip.className = "meta";
      tip.textContent = "提示：" + result.visionMsg;
      bubble.appendChild(tip);
    }
    if (result.mapUrl) {
      const a = document.createElement("a");
      a.className = "map-chip";
      a.href = result.mapUrl; a.target = "_blank";
      a.textContent = "查看地图路线";
      bubble.appendChild(document.createElement("br"));
      bubble.appendChild(a);
      aiMsg.mapUrl = result.mapUrl;
      showMapPanel(result.mapUrl, query);
    }
    renderMeta(el, aiMsg);
    renderCitations(el, aiMsg);
    if (result.review && result.reviewId !== undefined) showReviewCard(result.review, result.reviewId, query, payload.history, imageB64);
    saveSession();
  } catch (err) {
    if (err.name === "AbortError") { aiMsg.content += "（已停止）"; contentEl.innerHTML = mdToHtml(aiMsg.content); }
    else { aiMsg.content = "网络异常：" + err.message; contentEl.innerHTML = mdToHtml(aiMsg.content); }
    saveSession();
  } finally {
    streamingAbort = null;
    scrollBottom();
  }
}

/* ================= 人工审核卡 ================= */
let reviewCtx = null;
function showReviewCard(review, reviewId, query, history, imageB64) {
  reviewCtx = { reviewId, query, history, imageB64 };
  const r = review || {};
  $("reviewTitle").textContent = r.title || "长途自驾路线需要你确认";
  const parts = [];
  if (r.reason) parts.push("原因：" + r.reason);
  if (r.detail) parts.push(r.detail);
  if (r.suggestion) parts.push("建议：" + r.suggestion);
  if (!parts.length) parts.push(JSON.stringify(r).slice(0, 300));
  $("reviewBody").textContent = parts.join("\n");
  $("reviewCard").classList.remove("hidden");
  scrollBottom();
}
async function reviewResume(approved) {
  if (!reviewCtx) return;
  $("reviewCard").classList.add("hidden");
  const { reviewId, query, history, imageB64 } = reviewCtx;
  reviewCtx = null;
  streamChatResume(query, history, imageB64, reviewId, approved);
}
async function streamChatResume(query, history, imageB64, reviewId, approved) {
  const aiMsg = { role: "assistant", content: "", citations: [], meta: null };
  messages.push(aiMsg);
  const el = renderMessage(aiMsg, true);
  const bubble = el.querySelector(".bubble");
  bubble.textContent = approved ? "已确认，重新规划中…" : "好的，换个方案中…";
  scrollBottom();
  try {
    const resp = await fetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: sessionId, query, ...settingsPayload(), history,
        review_id: reviewId, approved,
        image_base64: imageB64 || "",
      }),
    });
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    const handle = (line) => {
      let d; try { d = JSON.parse(line.slice(5).trim()); } catch { return; }
      if (d.heartbeat) return;
      if (d.content === "[DONE]") {
        aiMsg.meta = { trace_id: d.trace_id, usage: d.usage };
        if (d.map_url) aiMsg.mapUrl = d.map_url;
        return;
      }
      if (typeof d.content === "string") aiMsg.content += d.content;
    };
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (line.startsWith("data:")) handle(line);
      }
    }
    bubble.innerHTML = mdToHtml(aiMsg.content || "（无返回）");
    if (aiMsg.mapUrl) {
      const a = document.createElement("a");
      a.className = "map-chip"; a.href = aiMsg.mapUrl; a.target = "_blank";
      a.textContent = "查看地图路线";
      bubble.appendChild(document.createElement("br"));
      bubble.appendChild(a);
      showMapPanel(aiMsg.mapUrl, query);
    }
    renderMeta(el, aiMsg);
    saveSession();
  } catch (err) {
    bubble.textContent = "网络异常：" + err.message;
  }
  scrollBottom();
}

/* ================= 轻量 Markdown 渲染 =================
   先转义防注入，再渲染加粗/斜体/代码/标题/列表，流式期间整段重绘 */
function mdToHtml(src) {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const inline = (s) => esc(s)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\s][^*\n]*?)\*/g, "$1<em>$2</em>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
  const lines = String(src).split("\n");
  let html = "", para = [], list = null, items = [];
  const flushPara = () => { if (para.length) { html += "<p>" + para.map(inline).join("<br>") + "</p>"; para = []; } };
  const flushList = () => {
    if (list) { html += "<" + list + ">" + items.map((i) => "<li>" + inline(i) + "</li>").join("") + "</" + list + ">"; list = null; items = []; }
  };
  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");
    if (!line.trim()) { flushPara(); flushList(); continue; }
    let m;
    if ((m = line.match(/^\s*#{1,6}\s+(.+)$/))) { flushPara(); flushList(); html += "<h4>" + inline(m[1]) + "</h4>"; continue; }
    if ((m = line.match(/^\s*[-•]\s+(.+)$/))) { flushPara(); if (list !== "ul") { flushList(); list = "ul"; } items.push(m[1]); continue; }
    if ((m = line.match(/^\s*\d+[.、]\s+(.+)$/))) { flushPara(); if (list !== "ol") { flushList(); list = "ol"; } items.push(m[1]); continue; }
    if ((m = line.match(/^\s*\*\s+(.+)$/))) { flushPara(); if (list !== "ul") { flushList(); list = "ul"; } items.push(m[1]); continue; }
    flushList(); para.push(line);
  }
  flushPara(); flushList();
  return html;
}

/* ================= 渲染 ================= */
function renderMessage(m, animate) {
  $("welcome").classList.add("hidden");
  const wrap = document.createElement("div");
  wrap.className = "msg " + (m.role === "user" ? "user" : "ai");
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  if (m.imgUrl) {
    const img = document.createElement("img");
    img.className = "thumb"; img.src = m.imgUrl;
    bubble.appendChild(img);
  }
  if (m.role === "assistant") {
    const md = document.createElement("div");
    md.className = "md";
    md.innerHTML = mdToHtml(m.content);
    bubble.appendChild(md);
  } else {
    const textNode = document.createElement("span");
    textNode.textContent = m.content + (m.imgUrl ? "\n已附带图片" : "");
    bubble.appendChild(textNode);
  }
  wrap.appendChild(bubble);
  chat.appendChild(wrap);
  if (animate) scrollBottom();
  if (m.role === "assistant") { renderMeta(wrap, m); renderCitations(wrap, m); if (m.mapUrl) {/* 历史地图链接略 */} }
  return wrap;
}
function renderMeta(el, m) {
  if (!m.meta) return;
  const bits = [];
  if (m.meta.trace_id) bits.push("trace " + String(m.meta.trace_id).slice(0, 10));
  if (m.meta.first_token_ms) bits.push("首字 " + m.meta.first_token_ms + "ms");
  if (m.meta.streaming) bits.push(m.meta.streaming === "token" ? "真流式" : "分片");
  const u = m.meta.usage;
  if (u && u.tokens) bits.push(u.tokens + " tok · ¥" + (u.cost_cny || 0).toFixed(4));
  if (!bits.length) return;
  const meta = document.createElement("div");
  meta.className = "meta";
  meta.textContent = bits.join(" · ");
  el.querySelector(".bubble").appendChild(meta);
}
function renderCitations(el, m) {
  if (!m.citations || !m.citations.length) return;
  const det = document.createElement("details");
  det.className = "citations";
  const sum = document.createElement("summary");
  sum.textContent = `依据（${m.citations.length} 条）`;
  det.appendChild(sum);
  const ul = document.createElement("ul");
  m.citations.forEach((c) => {
    const li = document.createElement("li");
    li.textContent = (c.title || c.source || "知识片段") + (c.preview ? "：" + String(c.preview).slice(0, 60) : "");
    ul.appendChild(li);
  });
  det.appendChild(ul);
  el.querySelector(".bubble").appendChild(det);
}
function scrollBottom(force) {
  const near = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 160;
  if (near || force) chat.scrollTop = chat.scrollHeight;
}

/* ================= 底部菜单 / toast ================= */
function onSheet(e) {
  const act = (e.target.closest("button") || {}).dataset ? e.target.closest("button").dataset.act : null;
  if (!act) return;
  closeSheet();
  if (act === "upload") $("fileImage").click();
  if (act === "mode") setVoiceMode(!voiceMode);
  if (act === "new") newChat();
  if (act === "clear") {
    messages = [];
    chat.querySelectorAll(".msg").forEach((el) => el.remove());
    $("welcome").classList.remove("hidden");
    saveSession();
  }
}
function closeSheet() { $("sheetMask").classList.add("hidden"); }

let toastTimer = null;
let toastEl = null;
function toastWrap(text) { toast(text, 0); }
function toast(text, ms = 2600) {
  const t = $("toast");
  t.textContent = text;
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  if (ms) toastTimer = setTimeout(() => t.classList.add("hidden"), ms);
}
function closeToast() { $("toast").classList.add("hidden"); }
