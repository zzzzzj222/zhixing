const uploadForm = document.querySelector("#upload-form");
const fileInput = document.querySelector("#document-file");
const uploadButton = document.querySelector("#upload-button");
const uploadStatus = document.querySelector("#upload-status");
const uploadResults = document.querySelector("#upload-results");
const refreshButton = document.querySelector("#refresh-button");
const documentsStatus = document.querySelector("#documents-status");
const documentList = document.querySelector("#document-list");
const documentCount = document.querySelector("#document-count");
const askForm = document.querySelector("#ask-form");
const questionInput = document.querySelector("#question");
const askButton = document.querySelector("#ask-button");
const askStatus = document.querySelector("#ask-status");
const resultPanel = document.querySelector("#result");
const answer = document.querySelector("#answer");
const answerState = document.querySelector("#answer-state");
const sourcesSection = document.querySelector("#sources-section");
const sources = document.querySelector("#sources");
const newConversationButton = document.querySelector("#new-conversation-button");
const conversationStatus = document.querySelector("#conversation-status");
const conversationHistory = document.querySelector("#conversation-history");
const olderTurns = document.querySelector("#older-turns");
const sessionList = document.querySelector("#session-list");
const sessionsStatus = document.querySelector("#sessions-status");
const refreshConversationsButton = document.querySelector("#refresh-conversations-button");
const archiveButton = document.querySelector("#archive-button");
const archiveView = document.querySelector("#archive-view");
const conversationView = document.querySelector("#conversation-view");
const backToConversation = document.querySelector("#back-to-conversation");
const archiveList = document.querySelector("#archive-list");
const archiveStatus = document.querySelector("#archive-status");
const archiveSelectAll = document.querySelector("#archive-select-all");
const deleteArchivedButton = document.querySelector("#delete-archived-button");
const archivedNotice = document.querySelector("#archived-notice");
const restoreConversationButton = document.querySelector("#restore-conversation-button");
const selectedDocuments = new Set();
const documentCheckboxes = new Map();
let documentsLoaded = false;
let conversationId = null;
let conversationVersion;
let olderBefore = null;
let totalTurns = 0;
let turns = [];
let conversationBusy = false;
let currentArchived = false;
let sessions = [];
let archivedSessions = [];
let sessionControls = [];
let archiveControls = [];
const selectedArchives = new Set();

function saveConversationId() {
  try {
    if (conversationId) localStorage.setItem("knowledge-qa-conversation", conversationId);
    else localStorage.removeItem("knowledge-qa-conversation");
  } catch {
    showStatus(conversationStatus, "浏览器禁止保存会话标识，刷新后需新建会话。", true);
  }
}

function renderAnswer(result, question = "") {
  globalThis.workMemory?.answer(result.memory, conversationId);
  answer.dataset.question = question;
  answer.textContent = result.answer;
  answer.classList.remove("empty");
  answerState.textContent = result.needs_clarification ? "需要补充信息" : result.answerable ? "已找到依据" : "依据不足";
  answerState.dataset.state = result.answerable ? "success" : "refusal";
  sources.replaceChildren();
  for (const source of result.sources) {
    const card = textElement("article", "", "source");
    card.append(textElement("h3", `[${source.citation}] ${source.filename}`),
      textElement("p", source.location, "location"), textElement("blockquote", source.text));
    sources.append(card);
  }
  sourcesSection.hidden = result.sources.length === 0;
}

function renderHistory(earlier = false) {
  conversationHistory.replaceChildren();
  for (const turn of turns) {
    const item = textElement("article", "", "conversation-turn");
    const view = textElement("button", "查看回答与引用", "text-button");
    view.type = "button";
    view.addEventListener("click", () => renderAnswer(turn.response, turn.question));
    item.append(textElement("p", `你：${turn.question}`), textElement("p", turn.response.answer), view);
    conversationHistory.append(item);
  }
  archivedNotice.hidden = !currentArchived;
  conversationHistory.scrollTop = earlier ? 0 : conversationHistory.scrollHeight;
  olderTurns.hidden = !olderBefore;
  const count = "已显示 " + turns.length + " / " + totalTurns + " 轮";
  showStatus(conversationStatus, currentArchived ? "已归档，" + count + "。恢复后可继续提问。" : turns.length ? count + "，可直接追问。" : "新会话，可连续追问。");
}

// 作用：创建纯文本节点，避免文档或模型输出被当作 HTML 执行；参数：标签、文字、样式类；返回：元素。
function textElement(tag, text, className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = className;
  return element;
}

// 作用：显示操作状态；参数：目标元素、信息、是否为错误；返回：无。
function showStatus(element, message, error = false) {
  element.textContent = message;
  element.classList.toggle("error", error);
}

// 作用：请求同源接口并解释 HTTP 错误；参数：相对路径、fetch 选项；返回：JSON 数据。
async function requestJSON(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("无法连接服务，请确认已启动项目服务，再重试。");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail) ? detail.map(item => item.msg).join("；") : detail;
    const error = new Error(typeof message === "string" ? message : `请求失败（HTTP ${response.status}），请稍后重试。`);
    error.status = response.status;
    error.clarification = data?.clarification;
    throw error;
  }
  if (data === null) throw new Error("服务返回格式异常，请检查服务日志。");
  return data;
}

// 作用：刷新当前知识库列表；参数：无；返回：异步完成，错误显示在列表区域。
async function loadDocuments() {
  refreshButton.disabled = true;
  showStatus(documentsStatus, "正在读取文档列表…");
  try {
    const documents = await requestJSON("/documents");
    documentsLoaded = true;
    documentList.replaceChildren();
    documentCheckboxes.clear();
    documentCount.textContent = documents.length;
    for (const doc of documents) {
      const item = textElement("li", "");
      item.append(textElement("p", doc.filename, "document-name"),
        textElement("p", `${doc.chunks} 个文本块`, "document-meta"));
      item.title = `文档 ID：${doc.document_id}`;
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = selectedDocuments.has(doc.document_id);
      checkbox.disabled = conversationBusy || currentArchived;
      checkbox.setAttribute("aria-label", `查询 ${doc.filename}`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) selectedDocuments.add(doc.document_id);
        else selectedDocuments.delete(doc.document_id);
      });
      documentCheckboxes.set(doc.document_id, checkbox);
      item.append(checkbox);
      const remove = textElement("button", "删除", "text-button");
      remove.type = "button";
      remove.setAttribute("aria-label", `删除 ${doc.filename}`);
      remove.addEventListener("click", async () => {
        if (!confirm(`确定删除《${doc.filename}》？删除后不再参与检索，已有会话里保存的引用仍可查看。`)) return;
        try {
          await requestJSON(`/documents/${encodeURIComponent(doc.document_id)}`, { method: "DELETE" });
          selectedDocuments.delete(doc.document_id);
          await loadDocuments();
          showStatus(documentsStatus, `已删除：${doc.filename}。`);
        } catch (error) {
          showStatus(documentsStatus, `删除失败。${error.message}`, true);
        }
      });
      item.append(remove);
      documentList.append(item);
    }
    // 切换集合或删除文档后旧 ID 不再存在，留着会让之后的提问被 422 拒绝。
    for (const id of [...selectedDocuments]) if (!documentCheckboxes.has(id)) selectedDocuments.delete(id);
    showStatus(documentsStatus, documents.length ? "" : "还没有资料，请先上传一份文档。");
  } catch (error) {
    showStatus(documentsStatus, `列表刷新失败，已显示的内容可能过期。${error.message}`, true);
  } finally {
    refreshButton.disabled = false;
  }
}

function updateArchiveSelection() {
  archiveSelectAll.checked = archivedSessions.length > 0 && selectedArchives.size === archivedSessions.length;
  archiveSelectAll.indeterminate = selectedArchives.size > 0 && selectedArchives.size < archivedSessions.length;
  archiveSelectAll.disabled = conversationBusy || !archivedSessions.length;
  deleteArchivedButton.disabled = conversationBusy || !selectedArchives.size;
  deleteArchivedButton.textContent = `删除选中（${selectedArchives.size}）`;
}

function setConversationBusy(busy) {
  conversationBusy = busy;
  askButton.disabled = busy || currentArchived;
  questionInput.disabled = busy || currentArchived;
  for (const button of [newConversationButton, archiveButton, backToConversation, refreshConversationsButton,
    restoreConversationButton, ...sessionControls, ...archiveControls]) button.disabled = busy;
  for (const checkbox of documentCheckboxes.values()) checkbox.disabled = busy || currentArchived;
  updateArchiveSelection();
}

async function conversationAction(action, status = sessionsStatus) {
  if (conversationBusy) return;
  setConversationBusy(true);
  try { await action(); }
  catch (error) { showStatus(status, error.message, true); }
  finally { setConversationBusy(false); }
}

function showArchiveView(show) {
  archiveView.hidden = !show;
  conversationView.hidden = show;
  archiveButton.setAttribute("aria-pressed", String(show));
}

function resetConversation() {
  conversationId = null;
  conversationVersion = undefined;
  olderBefore = null;
  totalTurns = 0;
  globalThis.workMemory?.answer();
  globalThis.workMemory?.clear("qa");
  currentArchived = false;
  saveConversationId();
  turns = [];
  selectedDocuments.clear();
  for (const checkbox of documentCheckboxes.values()) checkbox.checked = false;
  renderHistory();
  questionInput.value = "";
  answer.textContent = "已开始新会话，请输入问题。";
  answerState.textContent = "等待提问";
  answerState.dataset.state = "";
  sources.replaceChildren();
  sourcesSection.hidden = true;
  renderSessions();
  showStatus(askStatus, "已开始新会话，请输入问题。");
}

function applyConversation(conversation) {
  conversationId = conversation.conversation_id;
  conversationVersion = conversation.version;
  olderBefore = conversation.older_before;
  totalTurns = conversation.turn_count ?? conversation.turns.length;
  globalThis.workMemory?.answer();
  globalThis.workMemory?.clear("qa");
  currentArchived = Boolean(conversation.archived);
  turns = conversation.turns;
  selectedDocuments.clear();
  for (const id of conversation.context.selected_document_ids || []) {
    if (!documentsLoaded || documentCheckboxes.has(id)) selectedDocuments.add(id);
  }
  for (const [id, checkbox] of documentCheckboxes) checkbox.checked = selectedDocuments.has(id);
  saveConversationId();
  renderHistory();
  sources.replaceChildren();
  sourcesSection.hidden = true;
  answer.textContent = "此会话还没有消息。";
  answerState.textContent = "等待提问";
  answerState.dataset.state = "";
  if (turns.length) renderAnswer(turns.at(-1).response, turns.at(-1).question);
  renderSessions();
}

async function openConversation(id) {
  await conversationAction(async () => {
    const conversation = await requestJSON(`/conversations/${encodeURIComponent(id)}`);
    applyConversation(conversation);
    questionInput.value = "";
    showArchiveView(false);
    showStatus(askStatus, currentArchived ? "已打开归档会话，恢复后可继续。" : "已恢复会话，可继续提问。");
  }, archiveView.hidden ? sessionsStatus : archiveStatus);
}

function conversationMeta(conversation) {
  const time = conversation.updated_at ? new Date(conversation.updated_at).toLocaleString("zh-CN") : "未记录时间";
  return `${conversation.turn_count} 轮 · ${time}`;
}

function renderSessions() {
  sessionList.replaceChildren();
  sessionControls = [];
  for (const conversation of sessions) {
    const item = textElement("li", "", "session-item");
    item.dataset.current = String(conversation.conversation_id === conversationId);
    const open = textElement("button", conversation.title, "conversation-open");
    open.type = "button";
    open.setAttribute("aria-current", item.dataset.current);
    open.addEventListener("click", () => openConversation(conversation.conversation_id));
    const actions = textElement("div", "", "session-actions");
    const archive = textElement("button", "归档", "text-button");
    archive.type = "button";
    archive.setAttribute("aria-label", `归档会话：${conversation.title}`);
    archive.addEventListener("click", () => conversationAction(async () => {
      await requestJSON(`/conversations/${encodeURIComponent(conversation.conversation_id)}`, {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ archived: true }),
      });
      if (conversationId === conversation.conversation_id) resetConversation();
      const loaded = await loadSessions();
      if (!archiveView.hidden) await loadArchives();
      if (loaded) showStatus(sessionsStatus, "会话已归档，可在左侧“已归档会话”中查看。");
    }));
    const remove = textElement("button", "删除", "text-button danger-text");
    remove.type = "button";
    remove.setAttribute("aria-label", `删除会话：${conversation.title}`);
    remove.addEventListener("click", () => {
      if (conversationBusy || !confirm(`永久删除会话“${conversation.title}”及其全部消息？此操作无法恢复。`)) return;
      return conversationAction(async () => {
        await requestJSON(`/conversations/${encodeURIComponent(conversation.conversation_id)}`, { method: "DELETE" });
        if (conversationId === conversation.conversation_id) resetConversation();
        if (await loadSessions()) showStatus(sessionsStatus, "会话已删除。");
      });
    });
    for (const button of [open, archive, remove]) { button.disabled = conversationBusy; sessionControls.push(button); }
    actions.append(archive, remove);
    item.append(open, textElement("p", conversationMeta(conversation), "session-meta"), actions);
    sessionList.append(item);
  }
}

async function loadSessions() {
  try {
    sessions = await requestJSON("/conversations?archived=false");
    renderSessions();
    showStatus(sessionsStatus, sessions.length ? "" : "还没有历史会话，提问后会自动保存。");
    return true;
  } catch (error) {
    showStatus(sessionsStatus, `历史会话刷新失败，列表可能过期。${error.message}`, true);
    return false;
  }
}

function renderArchives() {
  archiveList.replaceChildren();
  archiveControls = [];
  for (const conversation of archivedSessions) {
    const item = textElement("li", "", "archive-item");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = selectedArchives.has(conversation.conversation_id);
    checkbox.setAttribute("aria-label", `选择归档会话：${conversation.title}`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selectedArchives.add(conversation.conversation_id);
      else selectedArchives.delete(conversation.conversation_id);
      updateArchiveSelection();
    });
    const content = textElement("div", "", "archive-item-content");
    const open = textElement("button", conversation.title, "conversation-open");
    open.type = "button";
    open.addEventListener("click", () => openConversation(conversation.conversation_id));
    for (const control of [checkbox, open]) { control.disabled = conversationBusy; archiveControls.push(control); }
    content.append(open, textElement("p", conversationMeta(conversation), "session-meta"));
    item.append(checkbox, content);
    archiveList.append(item);
  }
  updateArchiveSelection();
}

async function loadArchives() {
  try {
    archivedSessions = await requestJSON("/conversations?archived=true");
    const known = new Set(archivedSessions.map(conversation => conversation.conversation_id));
    for (const id of selectedArchives) if (!known.has(id)) selectedArchives.delete(id);
    renderArchives();
    showStatus(archiveStatus, archivedSessions.length ? "" : "还没有已归档会话。");
    return true;
  } catch (error) {
    showStatus(archiveStatus, `归档列表刷新失败。${error.message}`, true);
    return false;
  }
}

uploadForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (uploadButton.disabled || !fileInput.files.length) return;
  const files = Array.from(fileInput.files);
  uploadButton.disabled = true;
  fileInput.disabled = true;
  uploadForm.setAttribute("aria-busy", "true");
  uploadResults.replaceChildren();
  let succeeded = 0;
  try {
    for (const [index, file] of files.entries()) {
      uploadButton.textContent = `正在入库 ${index + 1}/${files.length}…`;
      showStatus(uploadStatus, `正在处理 ${index + 1}/${files.length}：${file.name}`);
      const item = textElement("li", `${file.name}：正在入库…`, "status");
      uploadResults.append(item);
      try {
        const body = new FormData();
        body.append("file", file);
        const document = await requestJSON("/documents", { method: "POST", body });
        succeeded += 1;
        showStatus(item, `${file.name}：已入库（${document.chunks} 个文本块）。`);
      } catch (error) {
        showStatus(item, `${file.name}：上传失败。${error.message}`, true);
      }
    }
    const failed = files.length - succeeded;
    showStatus(uploadStatus, `上传完成：已入库 ${succeeded} 个，失败 ${failed} 个。${failed ? "请重新选择失败文件重试。" : ""}`, failed > 0);
    if (!failed) uploadForm.reset();
    if (succeeded) await loadDocuments();
  } finally {
    uploadButton.disabled = false;
    fileInput.disabled = false;
    uploadForm.setAttribute("aria-busy", "false");
    uploadButton.textContent = "上传并入库";
  }
});

askForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (askButton.disabled) return;
  const question = questionInput.value.trim();
  if (!question) {
    showStatus(askStatus, "请输入问题，不能只有空格。", true);
    questionInput.focus();
    return;
  }
  setConversationBusy(true);
  globalThis.workMemory?.answer();
  askButton.textContent = "正在查找…";
  resultPanel.setAttribute("aria-busy", "true");
  sources.replaceChildren();
  sourcesSection.hidden = true;
  answer.textContent = "正在检索资料并生成回答…";
  answer.classList.add("empty");
  answerState.textContent = "处理中";
  answerState.dataset.state = "";
  showStatus(askStatus, "首次调用模型可能较慢，请等待。请勿重复提交。");
  try {
    if (!conversationId) {
      const conversation = await requestJSON("/conversations", { method: "POST" });
      conversationId = conversation.conversation_id;
      conversationVersion = conversation.version;
      saveConversationId();
    }
    const result = await requestJSON("/ask", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, conversation_id: conversationId, conversation_version: conversationVersion, document_ids: [...selectedDocuments] }),
    });
    await globalThis.workMemory?.propose("qa",result.candidates);
    if (result.preferences_only) {
      questionInput.value = "";
      if (turns.length) renderAnswer(turns.at(-1).response,turns.at(-1).question);
      else {
        answer.textContent = "本次只处理个人记忆。可以继续提问。";
        answerState.textContent = "等待提问";
        answerState.dataset.state = "";
      }
      showStatus(askStatus,result.candidates.length ? "请逐条核对候选记忆。" : result.answer);
      return;
    }
    conversationVersion = result.memory?.version;
    totalTurns++;
    const displayed = result.memory?.display_question || question;
    if (displayed !== question) questionInput.value = displayed;
    renderAnswer(result, displayed);
    turns.push({ question:displayed, response:{...result, candidates:[]} });
    renderHistory();
    await loadSessions();
    showStatus(askStatus, result.needs_clarification ? "请在输入框补充信息后继续提问。" : "回答完成。请结合引用原文核对内容。");
  } catch (error) {
    answer.textContent = "本次请求未完成，请查看上方错误信息后重试。";
    answerState.textContent = "请求失败";
    answerState.dataset.state = "error";
    showStatus(askStatus, error.message, true);
  } finally {
    setConversationBusy(false);
    askButton.textContent = "查找答案";
    resultPanel.setAttribute("aria-busy", "false");
  }
});

olderTurns.addEventListener("click", async () => {
  if (conversationBusy || !olderBefore || !conversationId) return;
  olderTurns.disabled = true;
  const id = conversationId;
  try {
    const page = await requestJSON("/conversations/" + encodeURIComponent(id) + "?before=" + olderBefore);
    if (conversationId !== id) return;
    if (conversationVersion !== page.version) throw new Error("会话已更新，请从历史会话重新打开。");
    turns = [...page.turns,...turns];
    olderBefore = page.older_before;
    renderHistory(true);
  } catch (error) {
    if (conversationId === id) showStatus(conversationStatus,error.message,true);
  } finally { olderTurns.disabled = false; }
});
refreshButton.addEventListener("click", loadDocuments);
newConversationButton.addEventListener("click", () => {
  if (conversationBusy) return;
  resetConversation();
  showArchiveView(false);
  setConversationBusy(false);
  showStatus(askStatus, "新会话不会继承之前的条件和文档范围。");
});

archiveButton.addEventListener("click", () => conversationAction(async () => {
  showArchiveView(true);
  await loadArchives();
}, archiveStatus));
backToConversation.addEventListener("click", () => { if (!conversationBusy) showArchiveView(false); });
refreshConversationsButton.addEventListener("click", () => conversationAction(loadSessions));
archiveSelectAll.addEventListener("change", () => {
  if (conversationBusy) return;
  selectedArchives.clear();
  if (archiveSelectAll.checked) for (const conversation of archivedSessions) selectedArchives.add(conversation.conversation_id);
  renderArchives();
});
deleteArchivedButton.addEventListener("click", () => {
  if (conversationBusy || !selectedArchives.size) return;
  const ids = [...selectedArchives];
  if (ids.length > 1000) { showStatus(archiveStatus, "单次最多删除1000个会话，请减少选择。", true); return; }
  if (!confirm(`永久删除选中的 ${ids.length} 个归档会话及全部消息？此操作无法恢复。`)) return;
  return conversationAction(async () => {
    await requestJSON("/conversations/archived/delete", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_ids: ids }) });
    if (ids.includes(conversationId)) resetConversation();
    selectedArchives.clear();
    if (await loadArchives()) showStatus(archiveStatus, `已删除 ${ids.length} 个归档会话。`);
    await loadSessions();
  }, archiveStatus);
});
restoreConversationButton.addEventListener("click", () => conversationAction(async () => {
  const conversation = await requestJSON(`/conversations/${encodeURIComponent(conversationId)}`, {
    method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ archived: false }),
  });
  applyConversation(conversation);
  selectedArchives.delete(conversationId);
  archivedSessions = archivedSessions.filter(item => item.conversation_id !== conversationId);
  renderArchives();
  await loadSessions();
  showStatus(askStatus, "会话已恢复，可继续提问。");
}, askStatus));

async function initializeConversation() {
  showArchiveView(false);
  setConversationBusy(true);
  try {
    try { conversationId = localStorage.getItem("knowledge-qa-conversation"); }
    catch { showStatus(conversationStatus, "浏览器禁止保存会话标识，仅当前页面可连续追问。"); }
    if (conversationId) {
      const conversation = await requestJSON(`/conversations/${encodeURIComponent(conversationId)}`);
      applyConversation(conversation);
    }
  } catch (error) {
    conversationId = null;
    saveConversationId();
    showStatus(conversationStatus, `会话恢复失败，已改为新会话。${error.message}`, true);
  } finally {
    await loadDocuments();
    await loadSessions();
    setConversationBusy(false);
  }
}
initializeConversation();
