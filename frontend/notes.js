// 记忆正文只从当前本机记录读取，历史对话仅保存编号和版本。
(() => {
  "use strict";
  const memory = window.workMemory;
  const $ = id => document.getElementById(id);
  const el = textElement;
  const dialog = $("personal-memory"), content = $("note-content"), status = $("memory-status");
  const endpoint = "/business/memories";
  const kinds = {fact:"工作事实", experience:"任务经验"};
  const list = () => requestJSON(endpoint, {cache:"no-store"});
  let revision = 0;

  function button(label, fn, style = "text-button") {
    const control = el("button", label, style);
    control.type = "button";
    control.onclick = fn;
    return control;
  }

  function field(name, input) {
    const label = el("label", name);
    label.append(input);
    return label;
  }

  function select(options, value) {
    const input = el("select", "");
    for (const [key, name] of Object.entries(options)) input.add(new Option(name, key));
    input.value = value;
    return input;
  }

  function refreshTraces() {
    document.querySelectorAll(".note-trace[open]").forEach(item => item.ontoggle());
  }

  function edit(item = {}, previous, onSave) {
    revision++;
    showStatus(status, "");
    const candidate = "target" in item;
    const key = candidate ? item.target : item.id;
    const form = el("form", "", "note-editor");
    const kind = select(kinds, item.kind || "fact");
    kind.disabled = candidate;
    const days = select({30:"30 天",90:"90 天",365:"1 年",0:"长期保留"}, item.days ?? 90);
    const title = el("input", ""), body = el("textarea", "");
    Object.assign(title, {type:"text", required:true, minLength:2, maxLength:32, value:item.title || "", placeholder:"例如，工作职责"});
    Object.assign(body, {required:true, minLength:2, maxLength:200, rows:3, value:item.text || "", placeholder:"只记录非敏感的背景或工作方法"});
    const share = el("input", "");
    share.type = "checkbox";
    share.checked = !!item.share;
    // 修改正文或主题时，原授权不自动延续到新内容。
    title.oninput = body.oninput = () => { share.checked = false; };
    const consent = el("label", "", "note-consent");
    consent.append(share, el("span","允许将这条记忆发给 DeepSeek"));
    const options = el("div", "", "note-options");
    options.append(field("类别", kind), field("有效期", days));
    const controls = el("div", "", "row");
    const submit = el("button", previous ? "确认替换" : "确认保存", "primary");
    submit.type = "submit";
    controls.append(submit, button("取消", () => candidate ? dialog.close() : showList()));
    if (previous) form.append(el("p","同一主题已有记录。确认替换后，旧版本将不再参与召回。原内容为“" + previous.text + "”。","note-conflict"));
    form.append(options, field("主题", title), field("内容", body), consent,
      el("p","不勾选时只在本机匹配。可随时撤销对后续请求的授权。","hint"), controls);
    form.onsubmit = async event => {
      event.preventDefault();
      submit.disabled = true;
      const data = {
        kind:kind.value, title:title.value.trim(), text:body.value.trim(), days:Number(days.value),
        share:share.checked, enabled:item.enabled ?? true, version:item.version || 0,
        confirmed:true, candidate:candidate ? item.id : undefined, replace:!!previous
      };
      try {
        await requestJSON(endpoint + (key ? "/" + key : ""), {
          method:key ? "PUT" : "POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)
        });
        refreshTraces();
        onSave?.();
        if (form.isConnected) await showList(data.share ? "已保存并允许发送给 DeepSeek。" : "已保存，仅在本机匹配。");
      } catch (error) {
        submit.disabled = false;
        showStatus(status, error.message, true);
      }
    };
    content.replaceChildren(form);
    title.focus();
  }

  async function showList(message = "") {
    const request = ++revision;
    content.replaceChildren();
    showStatus(status, "正在读取记忆…");
    try {
      const notes = await list();
      if (request !== revision) return;
      const bar = el("div", "", "row spread note-bar");
      bar.append(el("strong", "已保存 " + notes.length + " 条"), button("新增记忆", () => edit(), "secondary"));
      content.append(bar);
      if (!notes.length) {
        content.append(el("p","试着在对话中说“记住我负责新员工电脑领用”，也可以从已完成的协作中提取经验。","hint"));
      }
      for (const note of notes) {
        const row = el("div", "", "note-row");
        const controls = el("div", "", "row");
        const heading = el("div", "", "row spread");
        const local = note.share ? "允许发送" : "仅本机";
        const until = note.expires_at ? new Date(note.expires_at * 1000).toLocaleDateString("zh-CN") + " 到期" : "长期保留";
        async function change(remove) {
          if (remove && !confirm("遗忘“" + note.title + "”？这条记忆将不再参与召回。已经生成的回答会保留。")) return;
          const path = endpoint + "/" + note.id;
          const {kind,title,text,days,share,version} = note;
          try {
            if (remove) await requestJSON(path + "?version=" + version, {method:"DELETE"});
            else await requestJSON(path, {method:"PUT", headers:{"Content-Type":"application/json"},
              body:JSON.stringify({kind,title,text,days,share,version,confirmed:true,enabled:!note.enabled})});
            refreshTraces();
            await showList(remove ? "已遗忘这条记忆。" : note.enabled ? "已停用。" : "已启用。");
          } catch (error) { showStatus(status,error.message,true); }
        }
        controls.append(button("编辑", () => edit(note)), button(note.enabled ? "停用" : "启用", () => change(false)),
          button("遗忘", () => change(true), "text-button caution"));
        heading.append(el("strong", note.title), el("span", kinds[note.kind] + " · " + (note.enabled ? local : "已停用"),"hint"));
        row.append(heading, el("p",note.text), el("span", note.source + " · " + until, "hint"), controls);
        content.append(row);
      }
      showStatus(status,message);
    } catch (error) {
      if (request === revision) showStatus(status,error.message,true);
    }
  }

  memory.switchPane = notes => {
    revision++;
    $("pref-pane").hidden = notes;
    $("note-pane").hidden = !notes;
    $("pref-tab").setAttribute("aria-pressed",String(!notes));
    $("note-tab").setAttribute("aria-pressed",String(notes));
    showStatus(status,"");
  };
  $("pref-tab").onclick = () => memory.switchPane(false);
  $("note-tab").onclick = () => { memory.switchPane(true); showList(); };
  dialog.addEventListener("close", () => { revision++; content.replaceChildren(); });

  memory.candidate = (item, result, remove) => {
    const row = el("div", "", "note-row");
    const controls = el("div", "", "row");
    const review = button(item.target ? "对比并确认" : "核对并保存", async () => {
      memory.switchPane(true);
      dialog.showModal();
      const request = revision;
      try {
        const previous = item.target ? (await list()).find(n => n.id === item.target && n.version === item.version) : null;
        if (request !== revision) return;
        if (item.target && !previous) throw new Error("原记忆已更新或过期，请重新提取。");
        edit(item, previous, () => {
          remove();
          showStatus(result,"已保存，下次相关对话生效。");
        });
      } catch (error) { showStatus(status,error.message,true); }
    }, "secondary");
    controls.append(review, button("跳过", async () => {
      try {
        await requestJSON(endpoint + "/candidates/" + item.id, {method:"DELETE"});
        remove();
        showStatus(result,"已跳过，原有记忆保持不变。");
      } catch (error) { showStatus(result,error.message,true); }
    }));
    row.append(el("strong",item.title + " · " + kinds[item.kind]), el("p",item.text), controls);
    return row;
  };

  function extractFrom(root, label, path) {
    const result = el("span","","hint");
    result.setAttribute("role","status");
    const extract = button(label, async () => {
      extract.disabled = true;
      try {
        const items = await requestJSON(endpoint + path, {method:"POST"});
        if (!extract.isConnected) return;
        if (!items.length) return showStatus(result,"没有发现新的可保存记忆。");
        const row = memory.candidate(items[0],result,() => { extract.hidden = false; row.remove(); });
        extract.parentNode.append(row);
        extract.hidden = true;
        showStatus(result,"请核对后再保存。");
      } catch (error) { showStatus(result,error.message,true); }
      finally { extract.disabled = false; }
    });
    const group = el("div","","note-extract");
    group.append(extract, result);
    root.append(group);
  }
  memory.fromTask = (root, task, run) => extractFrom(root, "提取本轮经验", "/tasks/" + task + "/" + run);
  memory.fromQuestion = (root, id, version) => extractFrom(root, "从提问提取事实", "/conversations/" + id + "/" + version);

  memory.trace = (root, trace) => {
    if (!trace?.hits?.length) return;
    const uses = trace.nodes ? Object.values(trace.nodes) : [trace];
    const sent = new Set(uses.flatMap(t => t.sent));
    const cost = uses.reduce((sum,t) => sum + t.estimated_tokens,0);
    const block = el("details", "", "note-trace");
    const detail = el("div","");
    const label = "匹配 " + trace.hits.length + " 条记忆 · " + (sent.size ? "发送 " + sent.size + " 条" : "仅本机");
    block.append(el("summary",label), detail);
    block.ontoggle = async () => {
      detail.replaceChildren();
      if (!block.open) return;
      const usage = "记忆用量" + (cost ? "约 " + cost : " 0") + " Token";
      const total = trace.total_tokens ? " · 本次请求共 " + trace.total_tokens + " Token" : "";
      detail.append(el("p", usage + total, "hint"));
      if (trace.nodes) {
        for (const use of uses) {
          if (use.title) detail.append(el("p", use.title + " · " +
            (use.sent.length ? "发送 " + use.sent.length + " 条，约 " + use.estimated_tokens + " Token" : "仅本机，0 Token"), "hint"));
        }
      }
      const rows = el("div","");
      detail.append(rows);
      try {
        const items = await list();
        for (const hit of trace.hits) {
          const note = items.find(n => n.id === hit.id && n.version === hit.version);
          const mode = sent.has(hit.id) ? "已随请求发送" : "仅本机匹配";
          const row = el("div","","note-match");
          row.append(el("strong", note ? note.title : kinds[hit.kind] + " · 原版本已失效"), el("span",mode));
          if (note) row.append(el("p",note.text));
          row.append(el("span",hit.reason + " · 相似度 " + Math.round(hit.score * 100) + "%","hint"));
          rows.append(row);
        }
      } catch (error) { showStatus(rows,error.message,true); }
    };
    root.append(block);
  };
})();
