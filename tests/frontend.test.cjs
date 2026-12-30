// 无第三方依赖的页面行为检查：模拟 DOM 和 HTTP，不访问真实知识库或模型。
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");
const { setImmediate: nextTurn } = require("node:timers/promises");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.attributes = {};
    this.files = [];
    this.value = "";
    this.classes = new Set();
    this.classList = {
      add: name => this.classes.add(name),
      remove: name => this.classes.delete(name),
      toggle: (name, enabled) => enabled ? this.classes.add(name) : this.classes.delete(name),
    };
  }
  set textContent(value) { this.text = String(value); }
  get textContent() { return this.text || ""; }
  set innerHTML(value) { throw new Error("页面不应将资料作为 HTML 渲染"); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  focus() { this.focused = true; }
  reset() { this.resetCalled = true; }
  submit() { return this.listeners.submit({ preventDefault() {} }); }
}

const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });

async function page(savedConversation = null, conversationReply = null) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const queue = savedConversation ? [conversationReply || response(savedConversation), response([])] : [response([])];
  const calls = [];
  const sessionReplies = [];
  const archiveReplies = [];
  let confirmed = true;
  const storage = new Map(savedConversation ? [["knowledge-qa-conversation", savedConversation.conversation_id]] : []);
  let created = 0;
  const context = vm.createContext({
    document: { querySelector: get, createElement: tag => new Element(tag) },
    FormData,
    confirm: () => confirmed,
    localStorage: { getItem: key => storage.get(key) || null,
      setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    fetch: async (path, options) => {
      calls.push({ path, options });
      if (path === "/conversations" && options?.method === "POST") {
        return response({ conversation_id: `session-${++created}`, turns: [], context: {} }, 201);
      }
      if (path === "/conversations?archived=false" || path === "/conversations?archived=true") {
        const replies = path.endsWith("true") ? archiveReplies : sessionReplies;
        const reply = replies.length ? replies.shift() : response([]);
        if (reply instanceof Error) throw reply;
        return reply;
      }
      assert.ok(queue.length, `意外请求：${path}`);
      const reply = queue.shift();
      if (reply instanceof Error) throw reply;
      return reply;
    },
  });
  vm.runInContext(readFileSync(resolve(__dirname, "../frontend/app.js"), "utf8"), context);
  await nextTurn();
  return { get, queue, calls, storage, sessionReplies, archiveReplies, setConfirm: value => { confirmed = value; } };
}

test("上传使用 multipart；成功后刷新列表，文档名保持纯文本", async () => {
  const { get, queue, calls } = await page();
  assert.match(get("#documents-status").textContent, /还没有资料/);
  const document = { filename: "<b>流程</b>.txt", chunks: 1, document_id: "demo" };
  queue.push(response(document), response([document]));
  get("#document-file").files = [new File(["模拟制度"], document.filename)];
  await get("#upload-form").submit();
  const upload = calls.find(call => call.options?.method === "POST");
  assert.equal(upload.path, "/documents");
  assert.equal(upload.options.body.get("file").name, document.filename);
  assert.equal(get("#document-list").children[0].children[0].textContent, document.filename);
  assert.equal(get("#document-count").textContent, "1");
  assert.equal(get("#upload-button").disabled, false);
  assert.match(get("#upload-status").textContent, /已入库/);
  assert.equal(get("#upload-results").children[0].textContent, `${document.filename}：已入库（1 个文本块）。`);
  assert.equal(get("#upload-form").resetCalled, true);
});

test("回答展示来源原文；拒答清除旧来源；空白问题不发送请求", async () => {
  const { get, queue, calls } = await page();
  const source = { citation: 1, filename: "流程.txt", location: "第 2 页", text: "<img src=x onerror=alert(1)>" };
  queue.push(response({ answer: "十个工作日。[1]", answerable: true, sources: [source] }));
  get("#question").value = " 报销期限？ ";
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).question, "报销期限？");
  assert.equal(get("#answer").textContent, "十个工作日。[1]");
  assert.equal(get("#sources").children[0].children[2].textContent, source.text);
  assert.equal(get("#sources-section").hidden, false);
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  await get("#ask-form").submit();
  assert.equal(get("#answer-state").dataset.state, "refusal");
  assert.equal(get("#sources-section").hidden, true);
  assert.equal(get("#sources").children.length, 0);
  get("#question").value = "  ";
  const previousCalls = calls.length;
  await get("#ask-form").submit();
  assert.equal(calls.length, previousCalls);
});

test("等待时阻止重复提交；HTTP 错误后恢复表单", async () => {
  const { get, queue, calls } = await page();
  let finish;
  queue.push(new Promise(resolve => { finish = resolve; }));
  get("#question").value = "报销期限？";
  const pending = get("#ask-form").submit();
  assert.equal(get("#ask-button").disabled, true);
  assert.equal(get("#result").attributes["aria-busy"], "true");
  await get("#ask-form").submit();
  await nextTurn();
  assert.equal(calls.filter(call => call.path === "/ask").length, 1);
  finish(response({ detail: "模型暂时不可用" }, 502));
  await pending;
  assert.equal(get("#ask-status").textContent, "模型暂时不可用");
  assert.equal(get("#answer-state").dataset.state, "error");
  assert.equal(get("#ask-button").disabled, false);
  assert.equal(get("#question").disabled, false);
  assert.equal(get("#result").attributes["aria-busy"], "false");
});

test("上传失败保留文件供重试，列表断连明确显示失败", async () => {
  const { get, queue } = await page();
  const file = new File(["模拟资料"], "流程.txt");
  get("#document-file").files = [file];
  queue.push(response({ detail: "文件超过大小限制" }, 413));
  await get("#upload-form").submit();
  assert.match(get("#upload-status").textContent, /已入库 0 个，失败 1 个/);
  assert.match(get("#upload-results").children[0].textContent, /文件超过大小限制/);
  assert.equal(get("#document-file").files[0], file);
  assert.equal(get("#document-file").disabled, false);
  queue.push(new Error("offline"));
  await get("#refresh-button").listeners.click();
  assert.match(get("#documents-status").textContent, /无法连接服务/);
  assert.equal(get("#refresh-button").disabled, false);
});

test("批量上传逐份发送 multipart，完成后只刷新一次并汇总", async () => {
  const { get, queue, calls } = await page();
  const docs = ["甲.txt", "乙.docx", "丙.pdf"].map((filename, index) => ({ filename, chunks: index + 1, document_id: String(index) }));
  get("#document-file").files = docs.map(doc => new File(["模拟内容"], doc.filename));
  queue.push(...docs.map(doc => response(doc)), response(docs));
  await get("#upload-form").submit();
  const uploads = calls.filter(call => call.options?.method === "POST");
  assert.deepEqual(uploads.map(call => call.options.body.get("file").name), docs.map(doc => doc.filename));
  assert.ok(uploads.every(call => call.path === "/documents"));
  assert.equal(calls.filter(call => call.path === "/documents" && !call.options).length, 2);
  assert.equal(get("#upload-results").children.length, 3);
  assert.match(get("#upload-status").textContent, /已入库 3 个，失败 0 个/);
  assert.equal(get("#upload-form").resetCalled, true);
  assert.equal(get("#document-count").textContent, "3");
});

test("批量中网络失败和格式错误不中断后续文件，逐项显示错误并保留选择", async () => {
  const { get, queue, calls } = await page();
  const files = ["断连.txt", "坏文件.docx", "正常.txt"].map(name => new File(["模拟内容"], name));
  get("#document-file").files = files;
  const good = { filename: "正常.txt", chunks: 2, document_id: "good" };
  queue.push(new Error("offline"), response({ detail: "无法解析 Word 文件" }, 400), response(good), response([good]));
  await get("#upload-form").submit();
  assert.equal(calls.filter(call => call.options?.method === "POST").length, 3);
  const items = get("#upload-results").children;
  assert.match(items[0].textContent, /断连.txt：上传失败。无法连接服务/);
  assert.match(items[1].textContent, /无法解析 Word 文件/);
  assert.match(items[2].textContent, /正常.txt：已入库/);
  assert.equal(items[0].classes.has("error"), true);
  assert.equal(items[2].classes.has("error"), false);
  assert.match(get("#upload-status").textContent, /已入库 1 个，失败 2 个/);
  assert.equal(get("#upload-form").resetCalled, undefined);
  assert.equal(get("#document-file").files, files);
  assert.equal(get("#upload-button").disabled, false);
});

test("批量严格串行并阻止重复提交，结束后恢复控件与 busy 状态", async () => {
  const { get, queue, calls } = await page();
  let finishFirst, finishSecond;
  const first = { filename: "甲.txt", chunks: 1, document_id: "a" };
  const second = { filename: "乙.txt", chunks: 1, document_id: "b" };
  get("#document-file").files = [first, second].map(doc => new File(["模拟"], doc.filename));
  queue.push(new Promise(resolve => { finishFirst = resolve; }), new Promise(resolve => { finishSecond = resolve; }), response([first, second]));
  const pending = get("#upload-form").submit();
  await nextTurn();
  assert.equal(calls.filter(call => call.options?.method === "POST").length, 1);
  assert.equal(get("#document-file").disabled, true);
  assert.equal(get("#upload-form").attributes["aria-busy"], "true");
  assert.match(get("#upload-status").textContent, /1\/2：甲.txt/);
  await get("#upload-form").submit();
  assert.equal(calls.filter(call => call.options?.method === "POST").length, 1);
  finishFirst(response(first));
  await nextTurn();
  assert.equal(calls.filter(call => call.options?.method === "POST").length, 2);
  assert.match(get("#upload-status").textContent, /2\/2：乙.txt/);
  finishSecond(response(second));
  await pending;
  assert.equal(get("#upload-button").disabled, false);
  assert.equal(get("#document-file").disabled, false);
  assert.equal(get("#upload-form").attributes["aria-busy"], "false");
});

test("批量上传全部失败不刷新列表，上传结果与列表刷新失败分别展示", async () => {
  const { get, queue, calls } = await page();
  get("#document-file").files = [new File(["模拟"], "失败.txt")];
  queue.push(response({ detail: "文件超过大小限制" }, 413));
  await get("#upload-form").submit();
  assert.equal(calls.filter(call => call.path === "/documents").length, 2);
  assert.equal(get("#upload-form").resetCalled, undefined);
  const good = { filename: "成功.txt", chunks: 1, document_id: "a" };
  get("#document-file").files = [new File(["模拟"], good.filename)];
  queue.push(response(good), new Error("offline"));
  await get("#upload-form").submit();
  assert.equal(get("#upload-results").children.length, 1);
  assert.match(get("#upload-status").textContent, /已入库 1 个，失败 0 个/);
  assert.match(get("#documents-status").textContent, /列表刷新失败/);
});

test("追问复用会话；新会话清空上下文和选择范围", async () => {
  const { get, queue, calls, storage } = await page();
  const result = { answer: "请选择哪两份制度", answerable: false, needs_clarification: true, sources: [] };
  for (const question of ["这两份制度呢？", "差旅和报销制度"]) {
    queue.push(response(result));
    get("#question").value = question;
    await get("#ask-form").submit();
  }
  const asks = calls.filter(call => call.path === "/ask");
  assert.equal(JSON.parse(asks[0].options.body).conversation_id, "session-1");
  assert.equal(JSON.parse(asks[1].options.body).conversation_id, "session-1");
  assert.equal(storage.get("knowledge-qa-conversation"), "session-1");
  assert.equal(get("#answer-state").textContent, "需要补充信息");
  assert.equal(get("#conversation-history").children.length, 2);
  get("#new-conversation-button").listeners.click();
  assert.equal(get("#conversation-history").children.length, 0);
  assert.equal(storage.has("knowledge-qa-conversation"), false);
  queue.push(response(result));
  get("#question").value = "新的问题";
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).conversation_id, "session-2");
});

test("刷新恢复保存的会话、回答和引用", async () => {
  const saved = { conversation_id: "saved-session", context: { selected_document_ids: [] },
    turns: [{ question: "报销期限？", response: { answer: "十天。[1]", answerable: true,
      sources: [{ citation: 1, filename: "流程.txt", location: "全文", text: "十天" }] } }] };
  const { get, queue, calls } = await page(saved);
  assert.equal(calls[0].path, "/conversations/saved-session");
  assert.equal(get("#conversation-history").children.length, 1);
  assert.equal(get("#answer").textContent, "十天。[1]");
  assert.equal(get("#sources-section").hidden, false);
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  get("#question").value = "那上海呢？";
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).conversation_id, "saved-session");
});

test("勾选文档随提问发送；新会话清空选择", async () => {
  const { get, queue, calls } = await page();
  queue.push(response([{ document_id: "d", filename: "流程.txt", chunks: 1 }]));
  await get("#refresh-button").listeners.click();
  const checkbox = get("#document-list").children[0].children[2];
  checkbox.checked = true;
  checkbox.listeners.change();
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  get("#question").value = "期限？";
  await get("#ask-form").submit();
  assert.deepEqual(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).document_ids, ["d"]);
  get("#new-conversation-button").listeners.click();
  assert.equal(checkbox.checked, false);
});

test("刷新列表后清掉已不存在的已选文档，提问不再带着旧 ID", async () => {
  const saved = { conversation_id: "saved-session", context: { selected_document_ids: ["gone"] }, turns: [] };
  const { get, queue, calls } = await page(saved);
  assert.equal(get("#document-list").children.length, 0);
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  get("#question").value = "期限？";
  await get("#ask-form").submit();
  assert.deepEqual(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).document_ids, []);
});

test("会话恢复失败时清掉旧会话 ID，下次提问自动新建会话", async () => {
  const saved = { conversation_id: "saved-session", context: { selected_document_ids: [] }, turns: [] };
  const { get, queue, calls, storage } = await page(saved, response({ detail: "会话不存在，请新建会话" }, 404));
  assert.equal(storage.has("knowledge-qa-conversation"), false);
  assert.match(get("#conversation-status").textContent, /已改为新会话/);
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  get("#question").value = "期限？";
  await get("#ask-form").submit();
  assert.ok(calls.some(call => call.path === "/conversations" && call.options?.method === "POST"));
  assert.equal(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).conversation_id, "session-1");
});

test("删除文档后刷新列表并清掉选择", async () => {
  const { get, queue, calls } = await page();
  queue.push(response([{ document_id: "d", filename: "流程.txt", chunks: 1 }]));
  await get("#refresh-button").listeners.click();
  const checkbox = get("#document-list").children[0].children[2];
  checkbox.checked = true;
  checkbox.listeners.change();
  queue.push(response(null, 204), response([]));
  await get("#document-list").children[0].children[3].listeners.click();
  assert.equal(calls.find(call => call.options?.method === "DELETE").path, "/documents/d");
  assert.equal(get("#document-list").children.length, 0);
  assert.match(get("#documents-status").textContent, /已删除/);
  queue.push(response({ answer: "没有依据", answerable: false, sources: [] }));
  get("#question").value = "期限？";
  await get("#ask-form").submit();
  assert.deepEqual(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).document_ids, []);
});

const sessionSummary = (id, title = "历史提问") => ({ conversation_id: id, title, turn_count: 1, updated_at: "2026-11-02T01:00:00Z" });
const savedSession = (id, archived = false, selected = []) => ({ conversation_id: id, archived,
  context: { selected_document_ids: selected }, turns: [{ question: "原问题", response: {
    answer: "历史回答[1]", answerable: true, sources: [{ citation: 1, filename: "制度.txt", location: "段落1", text: "原文" }],
  } }] });

test("右栏安全展示标题，点击恢复消息、引用和有效文档范围，继续使用同一会话", async () => {
  const { get, queue, calls, sessionReplies, storage } = await page();
  queue.push(response([{ document_id: "d", filename: "制度.txt", chunks: 1 }]));
  await get("#refresh-button").listeners.click();
  const title = '<img src=x onerror=alert(1)>';
  sessionReplies.push(response([sessionSummary("old", title)]));
  await get("#refresh-conversations-button").listeners.click();
  assert.equal(get("#session-list").children[0].children[0].textContent, title);
  queue.push(response(savedSession("old", false, ["d", "gone"])));
  await get("#session-list").children[0].children[0].listeners.click();
  assert.equal(get("#answer").textContent, "历史回答[1]");
  assert.equal(get("#sources").children[0].children[2].textContent, "原文");
  assert.equal(get("#document-list").children[0].children[2].checked, true);
  assert.equal(storage.get("knowledge-qa-conversation"), "old");
  queue.push(response({ answer: "新回答", answerable: false, sources: [] }));
  get("#question").value = "继续追问";
  await get("#ask-form").submit();
  const body = JSON.parse(calls.findLast(call => call.path === "/ask").options.body);
  assert.equal(body.conversation_id, "old");
  assert.deepEqual(body.document_ids, ["d"]);
});

test("归档当前会话清理当前状态，历史消息通过左侧归档入口查看", async () => {
  const { get, queue, calls, storage, sessionReplies, archiveReplies } = await page(savedSession("old"));
  sessionReplies.push(response([sessionSummary("old")]));
  await get("#refresh-conversations-button").listeners.click();
  queue.push(response(savedSession("old", true)));
  await get("#session-list").children[0].children[2].children[0].listeners.click();
  assert.equal(calls.find(call => call.options?.method === "PATCH").path, "/conversations/old");
  assert.equal(storage.has("knowledge-qa-conversation"), false);
  assert.equal(get("#conversation-history").children.length, 0);
  archiveReplies.push(response([sessionSummary("old")]));
  await get("#archive-button").listeners.click();
  assert.equal(get("#archive-view").hidden, false);
  assert.equal(get("#conversation-view").hidden, true);
  queue.push(response(savedSession("old", true)));
  await get("#archive-list").children[0].children[1].children[0].listeners.click();
  assert.equal(get("#archived-notice").hidden, false);
  assert.equal(get("#ask-button").disabled, true);
  assert.equal(get("#new-conversation-button").disabled, false);
  assert.equal(get("#answer").textContent, "历史回答[1]");
});

test("归档会话可恢复后继续，刷新加载归档会话保持只读", async () => {
  const { get, queue, calls } = await page(savedSession("old", true));
  assert.equal(get("#ask-button").disabled, true);
  queue.push(response(savedSession("old", false)));
  await get("#restore-conversation-button").listeners.click();
  const patch = calls.find(call => call.options?.method === "PATCH");
  assert.deepEqual(JSON.parse(patch.options.body), { archived: false });
  assert.equal(get("#archived-notice").hidden, true);
  assert.equal(get("#ask-button").disabled, false);
  queue.push(response({ answer: "继续成功", answerable: false, sources: [] }));
  get("#question").value = "继续";
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(call => call.path === "/ask").options.body).conversation_id, "old");
});

test("删除会话先确认，取消不请求；删除当前会话清除浏览器标识和回答", async () => {
  const { get, queue, calls, sessionReplies, storage, setConfirm } = await page(savedSession("old"));
  sessionReplies.push(response([sessionSummary("old")]));
  await get("#refresh-conversations-button").listeners.click();
  const remove = get("#session-list").children[0].children[2].children[1];
  setConfirm(false);
  await remove.listeners.click();
  assert.equal(calls.some(call => call.options?.method === "DELETE"), false);
  assert.equal(storage.get("knowledge-qa-conversation"), "old");
  setConfirm(true);
  queue.push(response(null, 204));
  await remove.listeners.click();
  assert.equal(storage.has("knowledge-qa-conversation"), false);
  assert.equal(get("#conversation-history").children.length, 0);
  assert.equal(get("#sources-section").hidden, true);
  assert.equal(get("#session-list").children.length, 0);
});

test("归档支持单选、多选和全选，批量删除只发送选中的ID", async () => {
  const { get, queue, calls, archiveReplies } = await page();
  archiveReplies.push(response([sessionSummary("a"), sessionSummary("b"), sessionSummary("c")]));
  await get("#archive-button").listeners.click();
  const a = get("#archive-list").children[0].children[0];
  a.checked = true; a.listeners.change();
  assert.equal(get("#delete-archived-button").textContent, "删除选中（1）");
  assert.equal(get("#archive-select-all").indeterminate, true);
  const c = get("#archive-list").children[2].children[0];
  c.checked = true; c.listeners.change();
  assert.equal(get("#delete-archived-button").textContent, "删除选中（2）");
  queue.push(response(null, 204));
  archiveReplies.push(response([sessionSummary("b")]));
  await get("#delete-archived-button").listeners.click();
  const remove = calls.find(call => call.path === "/conversations/archived/delete");
  assert.deepEqual(JSON.parse(remove.options.body).conversation_ids, ["a", "c"]);
  assert.equal(get("#archive-list").children.length, 1);
  assert.equal(get("#delete-archived-button").disabled, true);
  get("#archive-select-all").checked = true;
  get("#archive-select-all").listeners.change();
  assert.equal(get("#archive-list").children[0].children[0].checked, true);
  assert.equal(get("#delete-archived-button").textContent, "删除选中（1）");
});

test("归档批量删除冲突或失败时保留选择和消息，允许刷新后重试", async () => {
  const { get, queue, archiveReplies } = await page();
  archiveReplies.push(response([sessionSummary("a")]));
  await get("#archive-button").listeners.click();
  get("#archive-select-all").checked = true;
  get("#archive-select-all").listeners.change();
  queue.push(response({ detail: "会话已恢复，未删除任何会话" }, 409));
  await get("#delete-archived-button").listeners.click();
  assert.match(get("#archive-status").textContent, /未删除任何会话/);
  assert.equal(get("#archive-list").children.length, 1);
  assert.equal(get("#delete-archived-button").disabled, false);
  assert.equal(get("#archive-list").children[0].children[0].checked, true);
});

test("切换会话等待期间阻止再次切换、归档和提问，失败保留当前会话", async () => {
  const { get, queue, calls, sessionReplies, storage } = await page(savedSession("old"));
  sessionReplies.push(response([sessionSummary("next")]));
  await get("#refresh-conversations-button").listeners.click();
  let finish;
  queue.push(new Promise(resolve => { finish = resolve; }));
  const open = get("#session-list").children[0].children[0];
  const pending = open.listeners.click();
  assert.equal(get("#ask-button").disabled, true);
  assert.equal(get("#archive-button").disabled, true);
  await open.listeners.click();
  get("#new-conversation-button").listeners.click();
  assert.equal(storage.get("knowledge-qa-conversation"), "old");
  assert.equal(calls.filter(call => call.path === "/conversations/next").length, 1);
  finish(response({ detail: "会话不存在" }, 404));
  await pending;
  assert.equal(get("#ask-button").disabled, false);
  assert.equal(get("#answer").textContent, "历史回答[1]");
  assert.match(get("#sessions-status").textContent, /会话不存在/);
});

test("较早的消息按游标接回，继续提问携带会话当前版本", async () => {
  const turn = n => ({ question:"问题" + n, response:{answer:"回答" + n, answerable:true, sources:[]} });
  const saved = { ...savedSession("paged"), version:24, turn_count:23, older_before:4,
    turns:Array.from({length:20},(_,i) => turn(i+4)) };
  const {get, queue, calls} = await page(saved);
  assert.equal(get("#older-turns").hidden,false);
  queue.push(response({...saved,turns:[turn(1),turn(2),turn(3)],older_before:null}));
  await get("#older-turns").listeners.click();
  assert.equal(calls.at(-1).path,"/conversations/paged?before=4");
  assert.equal(get("#conversation-history").children.length,23);
  assert.equal(get("#older-turns").hidden,true);
  assert.match(get("#conversation-history").children[0].children[0].textContent,/问题1$/);
  get("#question").value = "新问题";
  queue.push(response({...turn(24).response, memory:{version:25}}));
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(c=>c.path==="/ask").options.body).conversation_version,24);
  assert.equal(get("#conversation-history").children.length,24);
  get("#question").value = "再问";
  queue.push(response(turn(25).response));
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(c=>c.path==="/ask").options.body).conversation_version,25);
});

test("只提取偏好不补写虚构对话，也不改变历史版本",async () => {
  const saved = {...savedSession("mem"), version:7};
  const {get,queue,calls} = await page(saved);
  const oldAnswer = get("#answer").textContent;
  const count=get("#conversation-history").children.length;
  get("#question").value="以后回答尽量简短";
  queue.push(response({preferences_only:true, candidates:[{key:"length",value:"short"}]}));
  await get("#ask-form").submit();
  assert.equal(get("#conversation-history").children.length,count);
  assert.equal(get("#answer").textContent,oldAnswer);
  get("#question").value="预算是多少？";
  queue.push(response({detail:"会话已更新，请刷新"},409));
  await get("#ask-form").submit();
  assert.equal(JSON.parse(calls.findLast(c=>c.path==="/ask").options.body).conversation_version,7);
  assert.equal(get("#conversation-history").children.length,count);
  assert.equal(get("#question").value,"预算是多少？");
});


const agentGraph = require("../frontend/agent-graph.js");

test("动态协作图按依赖分层，视觉折叠传递边并保留所有实际前置项", () => {
  const graph = {handoff:true, nodes:[
    {id:"r",agent:"risk",depends_on:["m"]},
    {id:"m",agent:"metric",depends_on:[]},
    {id:"check",agent:"order_check",depends_on:["r"]},
    {id:"extra",agent:"metric",depends_on:[]},
    {id:"review",agent:"review",depends_on:["m","extra","r","check"]},
  ]};
  const items = agentGraph.tasksFor({graph});
  const layout = agentGraph.arrange(items);
  assert.deepEqual(layout.levels,[["plan"],["m","extra"],["r"],["check"],["review"],["human"]]);
  assert.deepEqual(layout.edges,[["plan","m"],["plan","extra"],["m","r"],["r","check"],
    ["extra","review"],["check","review"],["review","human"]]);
  assert.deepEqual(items.find(n => n.id === "review").depends_on,["m","extra","r","check"]);
  assert.throws(() => agentGraph.arrange([{id:"x",depends_on:["x"]}]), /依赖/);
});

test("只读、新建、历史协作记录分别展示真实节点数", () => {
  assert.equal(agentGraph.tasksFor(null).length,1);
  const old = {nodes:{plan:{roles:["制度检索","办理规划"]}},route:"设备申领"};
  assert.deepEqual(agentGraph.tasksFor(old).map(n=>n.id), ["plan","left","right","review","human"]);
  const policy = {handoff:false,nodes:[{id:"left",agent:"policy",depends_on:[]}]};
  assert.deepEqual(agentGraph.tasksFor({graph:policy}).map(n=>n.id),["plan","left"]);
});

test("内置模拟回放是真实扩图，调整前计划不会提前显示后续结果或计费", () => {
  const events = JSON.parse(readFileSync(resolve(__dirname,"../frontend/agent-demo.json"),"utf8"));
  const revisions = agentGraph.frames(events);
  assert.ok(revisions.length>=2);
  assert.equal(revisions[0].source,"DeepSeek");
  assert.equal(events.at(-1).node,"human");
  assert.equal(events.at(-1).usage.calls,events.filter(e=>e.called).length);
  assert.ok(events.every(e => !e.data?.rows));
  const run = {events,graph:revisions.at(-1)};
  const initial = agentGraph.snapshot(run,1);
  assert.ok(initial.graph.count < run.graph.count);
  assert.ok(initial.usage.calls < events.at(-1).usage.calls);
  assert.equal(initial.nodes.risk.state,"done");
  assert.equal(initial.nodes.review,undefined);
  assert.equal(initial.nodes.human,undefined);
  assert.equal(initial.nodes.replan,undefined);
  assert.equal(agentGraph.snapshot(run,run.graph.version),null);
  assert.equal(agentGraph.snapshot(run,-1),null);
  assert.equal(events.at(-1).node,"human");
});

function observedExample(name) {
  const events = JSON.parse(readFileSync(resolve(__dirname,"../frontend/agent-" + name + ".json"),"utf8"));
  const nodes = Object.create(null);
  for (const e of events) nodes[e.node] = agentGraph.mergeEvent(nodes[e.node],e);
  return {events, nodes, graph:agentGraph.frames(events).at(-1)};
}

test("两次真实回放使用相同模拟订单，差距决定是否扩图", () => {
  const may = observedExample("observation"), year = observedExample("year");
  for (const run of [may, year]) {
    assert.equal(run.graph.source,"DeepSeek");
    assert.equal(run.nodes.answer.data.readonly,true);
    assert.equal(run.nodes.review,undefined);
    assert.equal(run.nodes.human,undefined);
    assert.equal(run.nodes.answer.usage.calls,run.events.filter(e=>e.called).length);
    assert.equal(run.nodes.answer.usage.tokens,run.events.reduce((n,e)=>n+(e.tokens || 0),0));
    assert.ok(run.events.every(e=>!e.data?.rows && !e.notice));
  }
  assert.equal(may.nodes.left.data.context.dataset,year.nodes.left.data.context.dataset);
  assert.equal(may.nodes.left.data.context.period,"2026-05");
  assert.equal(year.nodes.left.data.context.period,null);
  assert.match(agentGraph.decisionText(may),/华北低 22.19 个百分点，新增 3 个角色/);
  assert.match(agentGraph.decisionText(year),/1.45 个百分点，未达核查线/);
  assert.equal(year.nodes.replan,undefined);
  assert.equal(year.graph.count,2);
  const earlier = agentGraph.snapshot(may,1);
  assert.equal(earlier.usage.calls,2);
  assert.equal(earlier.nodes.replan,undefined);
  assert.equal(earlier.nodes.risk,undefined);
  assert.equal(earlier.nodes.answer,undefined);
  assert.equal(agentGraph.observation(earlier).observation.focus.label,"华北");
  assert.deepEqual(agentGraph.arrange(agentGraph.tasksFor(may)).levels,
    [["plan"],["left"],["cost_check","order_check"],["risk"]]);
  assert.deepEqual(agentGraph.arrange(agentGraph.tasksFor(may)).edges,
    [["plan","left"],["left","cost_check"],["left","order_check"],["cost_check","risk"],["order_check","risk"]]);
});

test("再次重规划时不会继承上一次决策和模型费用", () => {
  const run = observedExample("observation");
  const start = {node:"replan",state:"running",trigger:"order_check",input:"有亏损订单"};
  const pending = agentGraph.mergeEvent(run.nodes.replan,start);
  assert.deepEqual(pending,start);
  assert.match(agentGraph.decisionText({...run,nodes:{replan:pending}}),/正在评估/);
  const final = agentGraph.mergeEvent(pending,{state:"done",outcome:"limited",called:false,tokens:0});
  assert.equal(final.input,start.input);
  assert.equal(final.signal,undefined);
  assert.match(agentGraph.decisionText({...run,nodes:{replan:final}}),/上限/);
});

test("回看 V1 的任务摘要只使用当时已知的指标证据", () => {
  const run = observedExample("observation");
  const initial = agentGraph.snapshot(run,1);
  assert.equal(agentGraph.frameSummary(initial),initial.nodes.left.observation.summary);
  assert.match(agentGraph.frameSummary(initial),/22.19/);
  assert.doesNotMatch(agentGraph.frameSummary(initial),/已核对|成本核对|亏损/);
  assert.match(run.nodes.answer.summary,/已核对 2 笔订单/);
  const legacy = agentGraph.snapshot(observedExample("demo"),1);
  assert.equal(agentGraph.frameSummary(legacy),legacy.nodes.risk.summary);
  assert.doesNotMatch(agentGraph.frameSummary(legacy),/成本核对|已复核/);
});
