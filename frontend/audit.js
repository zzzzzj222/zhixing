(() => {
  "use strict";
  const $ = key => document.getElementById("au-" + key);
  const el = textElement;
  const root = "/business/audit";
  const types = {invoice:"发票", expense:"报销单", contract:"合同"};
  const roles = {parse:"单据解析", policy:"制度检索", amount:"金额核算", duplicate:"重复检查", priority:"风险分级", review:"合规复核"};
  const names = {
    invoice:{number:"发票号码", date:"开票日期", buyer:"购买方", seller:"销售方", net:"不含税金额", tax:"税额", total:"价税合计", claim:"申请金额", code:"发票代码", item:"项目名称"},
    expense:{number:"报销单号",date:"报销日期",buyer:"报销人",seller:"所属部门",net:"票据合计",total:"报销总额",claim:"申请金额"},
    contract:{number:"合同编号",date:"签订日期",buyer:"甲方",seller:"乙方",net:"付款计划合计",total:"合同总额",claim:"申请金额"}
  };
  const amounts = ["net","tax","total","claim"];
  let doc, source, current = 0, pageURL, pageRequest, initialized = false;
  let busy = false, controller, run, decision, dialogVersion = 0;
  let events = [], steps = {}, selected = "review", player, caps;
  const api = (path, options) => requestJSON(root + path, options);
  const json = data => ({method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)});
  const status = (msg, error=false) => showStatus($("status"), msg, error);
  const money = v => v ? Number(v).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2}) + " 元" : "未填";
  const ms = n => n ? n + " ms" : "<1 ms";
  const btn = (text, handler, cls="secondary") => {
    const item = el("button",text,cls);
    item.type = "button";
    item.onclick = handler;
    return item;
  };

  function lock(value) {
    busy = value;
    $("save").disabled = $("saved").disabled = value;
    for (const id of ["demo","upload","cloud","fieldset","start","engine","history","replay","decide","ticket","export"]) $(id).disabled = value;
    $("start").hidden = !!controller;
    $("stop").hidden = !controller;
    $("form").setAttribute("aria-busy", String(value));
  }
  function modal(title, style="") {
    dialogVersion++;
    $("dialog-title").textContent = title;
    $("body").replaceChildren();
    $("dialog").className = style;
    $("dialog-status").textContent = "";
    if (!$("dialog").open) $("dialog").showModal();
    $("dialog").scrollTop = 0;
    return $("body");
  }
  $("close").onclick = () => $("dialog").close();
  $("dialog").onclose = () => { dialogVersion++; $("body").replaceChildren(); };
  function showQuota(data) {
    caps = data;
    $("quota").textContent = (data.configured ? "百度 OCR 已配置" : "未配置百度 OCR，可手动录入") +
      " · 本机本月 " + data.used + " / " + data.limit + " 次";
  }
  async function refresh() {
    try {
      const info = await api("/status");
      showQuota(info.ocr);
      $("engine").options[1].textContent = info.available ? info.model : "未配置 DeepSeek";
      $("engine").options[1].disabled = !info.available;
    } catch { $("quota").textContent = "未获取到 OCR 配置"; }
  }
  async function load(file, kind, allowOCR=false, checkpoint=null) {
    if (busy) return;
    lock(true);
    const data = new FormData();
    data.append("file",file);
    data.append("kind",kind);
    data.append("allow_ocr",String(allowOCR));
    if (checkpoint) data.append("checkpoint_id",checkpoint.id);
    const message = allowOCR ? "正在识别已确认的扫描页…" : "正在本机解析单据…";
    status(message);
    if ($("dialog").open) showStatus($("dialog-status"),message);
    let demo = false;
    try {
      const info = await api("/parse",{method:"POST",body:data,headers:allowOCR ? {"X-Audit-Confirm":"ocr"} : {}});
      if (checkpoint && (checkpoint.digest !== info.digest || checkpoint.kind !== info.kind)) {
        throw new Error("与暂存的单据不一致，请重新选择原件。");
      }
      if ($("dialog").open) $("dialog").close();
      pageRequest?.abort();
      if (pageURL) URL.revokeObjectURL(pageURL);
      doc = info;
      source = file;
      demo = doc.sample;
      $("form").hidden = false;
      $("sample").hidden = !doc.sample;
      $("filename").textContent = file.name;
      $("filename").title = file.name;
      const original = new Image();
      original.id = "au-original";
      original.src = "data:image/jpeg;base64," + doc.preview;
      original.onclick = $("zoom").onclick;
      $("paper").replaceChildren(original);
      current = 0;
      pageControls();
      showQuota(doc.ocr);
      $("method").textContent = [...new Set(doc.methods)].join("、") + " · 金额单位为人民币元";
      $("scanned").hidden = !doc.missing.length;
      if (doc.missing.length) {
        $("missing").textContent = "第 " + doc.missing.join("、") + " 页没有可提取文字。可手动填写，或确认后发送扫描页。";
        $("cloud").textContent = doc.ocr.configured ? "使用百度 OCR" : "查看 OCR 配置";
      }
      fill();
      if (checkpoint) {
        for (const input of $("values").querySelectorAll("input")) input.value = checkpoint.fields[input.name] || "";
        for (const key of ["category","grade","region","nights"]) $(key).value = checkpoint[key] ?? "";
        context();
        revealFields(true);
      }
      invalidate();
      status(checkpoint ? "已核对原件并恢复暂存字段。请确认内容，再次开始审单。" : "");
    } catch (e) {
      const message = e.message + (doc ? " 已保留上一份单据。" : "");
      showStatus($("dialog").open ? $("dialog-status") : $("status"),message,true);
      if ($("dialog").open) status("");
      await refresh();
    } finally { lock(false); }
    if (demo && !checkpoint) await review(false);
  }
  async function sample(checkpoint=null) {
    if (busy) return;
    lock(true);
    status("读取模拟住宿发票…");
    try {
      const response = await fetch(root+"/sample.pdf");
      if (!response.ok) throw new Error("未找到模拟发票，可上传自己的单据。");
      const file = new File([await response.blob()],"模拟住宿发票.pdf",{type:"application/pdf"});
      lock(false);
      await load(file,"invoice",false,checkpoint);
    } catch (e) { lock(false); status(e.message,true); }
  }
  $("demo").onclick = () => sample();
  $("save").onclick = () => {
    const area = modal("暂存审单字段");
    const current = payload(false);
    const save = btn("确认暂存",async () => {
      if (busy) return;
      lock(true);
      save.disabled = true;
      try {
        const options = json(current);
        options.headers["X-Audit-Confirm"] = "checkpoint";
        await api("/checkpoints",options);
        $("dialog").close();
        status("已暂存在本机。可通过“继续暂存”恢复字段。");
      } catch (error) {
        showStatus($("dialog-status"),error.message,true);
        save.disabled = false;
      } finally { lock(false); }
    },"primary");
    area.append(el("p","暂存包含单据编号、交易双方、金额、费用类别等表单字段和文件指纹。原件和审批结论不会写入暂存。"),
      el("p","恢复时要重新核对原件和制度，识别扫描页仍需单独确认。","hint"),save);
  };
  async function savedForms() {
    const area = modal("继续暂存的审单");
    const version = dialogVersion;
    const endpoint = "/business/views/audit";
    try {
      const items = await requestJSON(endpoint,{cache:"no-store"});
      if (version !== dialogVersion) return;
      if (!items.length) return area.append(el("p","暂时没有记录。在核对字段区选择“暂存字段”可保存进度。"));
      const pick = el("select","");
      pick.setAttribute("aria-label","选择暂存记录");
      for (const entry of items) {
        const name = [entry.sample ? "模拟单据" : types[entry.kind],entry.fields.number || "编号待补充",
          new Date(entry.updated_at).toLocaleString("zh-CN")].join(" · ");
        pick.add(new Option(name,entry.id));
      }
      const file = el("input","");
      file.type = "file";
      file.accept = ".pdf,.jpg,.jpeg,.png";
      file.setAttribute("aria-label","重新选择单据原件");
      const selected = () => items[pick.selectedIndex];
      const resume = btn("核对并恢复",async () => {
        if (busy) return;
        const item = selected();
        if (item.sample) await sample(item);
        else if (file.files[0]) await load(file.files[0],item.kind,false,item);
      },"primary");
      const remove = btn("删除暂存",async () => {
        if (busy || !confirm("删除这条暂存？已保存的人工复核记录仍会保留。")) return;
        try {
          await requestJSON(endpoint + "/" + selected().id,{method:"DELETE"});
          if (version === dialogVersion) savedForms();
        } catch (error) { showStatus($("dialog-status"),error.message,true); }
      },"text-button caution");
      const controls = el("div","","row");
      controls.append(resume,remove);
      pick.onchange = () => {
        file.value = "";
        file.hidden = selected().sample;
        resume.disabled = !selected().sample;
      };
      file.onchange = () => resume.disabled = !file.files.length;
      pick.onchange();
      area.append(pick,el("p","请选回同一份原件。模拟单据可直接恢复，之前的结论不会自动沿用。","hint"),file,controls);
    } catch (error) { if (version === dialogVersion) showStatus($("dialog-status"),error.message,true); }
  }
  $("saved").onclick = savedForms;
  $("upload").onclick = () => {
    const area = modal("上传单据");
    const label = el("label","单据类型");
    const kind = el("select","");
    kind.id = "au-kind";
    for (const [id,value] of Object.entries(types)) kind.add(new Option(value,id));
    label.append(kind);
    const file = el("input","");
    file.id = "au-file";
    file.type = "file";
    file.accept = ".pdf,.jpg,.jpeg,.png";
    file.setAttribute("aria-label","选择单据文件");
    const send = btn("读取单据",() => load(file.files[0], kind.value),"primary");
    send.disabled = true;
    file.onchange = () => { send.disabled = !file.files.length; };
    area.append(label,file,el("p","一次上传一份单据，支持 PDF、JPG、PNG，最多 12 页、10 MiB。先在本机读取，原件不入库。","hint"),send);
  };
  $("cloud").onclick = async () => {
    if (busy) return;
    lock(true);
    await refresh();
    lock(false);
    const area = modal("百度 OCR");
    if (!caps?.configured) {
      area.append(el("p","在项目 .env 设置 BAIDU_OCR_API_KEY 后重启服务。使用百度智能云 IAM API Key，并授权增值税发票识别与通用文字识别（标准版）。"),
        el("p","免费额度请以百度控制台为准。请关闭后付费，本机上限无法代替账户额度。","hint"));
      const link = el("a","查看百度官方接入说明");
      link.href="https://cloud.baidu.com/doc/AI_REFERENCE/s/Hm5us339w";
      link.target="_blank"; link.rel="noopener";
      area.append(link);
      return;
    }
    const pages = doc.missing;
    area.append(el("p","将第 " + pages.join("、") + " 页的完整图像发送至百度" +
      (doc.kind === "invoice" ? "增值税发票识别" : "通用文字识别") + "，最多调用 " + pages.length + " 次。"),
      el("p","提取文字缓存在本机，重新识别将替换当前表单。请确认有权上传，并已关闭后付费。"),
      el("p",$("quota").textContent + "。实际免费额度请查看百度控制台。","hint"));
    const send = btn("确认发送并识别",async () => {
      send.disabled = true;
      await load(source,doc.kind,true);
      send.disabled = false;
    },"primary");
    if (caps.used + pages.length > caps.limit) area.append(el("p","本机剩余次数不足，请手动录入。"));
    else area.append(send);
  };
  function pageControls() {
    $("pager").hidden = doc.pages.length <= 1;
    $("page").textContent = (current+1) + " / " + doc.pages.length;
    $("prev").disabled = !current;
    $("next").disabled = current === doc.pages.length-1;
    $("original").alt = "单据原件第 " + (current+1) + " 页";
  }
  async function flip(change) {
    pageRequest?.abort();
    pageRequest = new AbortController();
    const next = current + change;
    const body = new FormData();
    body.append("file",source); body.append("page",next+1);
    const {signal} = pageRequest;
    try {
      const response = await fetch(root+"/preview",{method:"POST",body,signal});
      if (!response.ok) throw new Error("预览失败，请检查这份文件。");
      const blob = await response.blob();
      if (signal.aborted) return;
      if (pageURL) URL.revokeObjectURL(pageURL);
      pageURL = URL.createObjectURL(blob);
      $("original").src = pageURL;
      current = next;
      pageControls();
      status("");
    } catch(e) { if (!signal.aborted) status(e.message,true); }
  }
  $("prev").onclick = () => flip(-1);
  $("next").onclick = () => flip(1);
  $("zoom").onclick = () => {
    const area = modal("单据原件 · 第 " + (current+1) + " 页","au-wide");
    const image = new Image();
    image.src = $("original").src;
    image.alt = $("original").alt;
    const scroller = el("div","","au-scroll");
    scroller.append(image);
    const zoom = btn("查看大图", () => {
      image.classList.toggle("actual");
      zoom.textContent = image.classList.contains("actual") ? "适应宽度" : "查看大图";
    },"text-button");
    area.append(zoom,scroller);
  };
  $("text").onclick = () => {
    const area = modal("提取原文");
    doc.pages.forEach((text,i) => area.append(el("h3","第 "+(i+1)+" 页 · "+doc.methods[i]),el("pre",text || "未读取文字。")));
  };
  function context() {
    const lodging = $("category").value === "差旅住宿";
    $("context").hidden = doc.kind === "contract";
    for (const key of ["grade","region","nights"]) {
      $(key).parentElement.hidden = !lodging;
      $(key).disabled = !lodging;
    }
  }
  const compact = matchMedia("(max-width:959px)");
  function revealFields(open) {
    $("fieldset").hidden = !open;
    $("toggle").textContent = open ? "收起字段" : "核对字段与申请金额";
    $("toggle").setAttribute("aria-expanded",String(open));
  }
  $("toggle").onclick = () => revealFields($("fieldset").hidden);
  compact.addEventListener("change", () => revealFields(true));
  function fill() {
    revealFields(!compact.matches || !doc.sample);
    const inputs = $("values");
    inputs.replaceChildren();
    const more = el("details","");
    more.append(el("summary","发票代码与项目名称"));
    for (const [key,title] of Object.entries(names[doc.kind])) {
      const label = el("label",title,"au-"+key);
      const field = el("input","");
      field.id="au-f-"+key;
      field.name=key;
      field.type=key === "date" ? "date" : "text";
      field.autocomplete="off";
      field.value=doc.fields[key];
      if (amounts.includes(key)) field.inputMode="decimal";
      field.maxLength = {number:48,code:12}[key] || (amounts.includes(key) ? 18 : 100);
      field.placeholder = (["item","code"].includes(key) ? "选填" : "请核对");
      label.append(field);
      if (["item","code"].includes(key)) more.append(label);
      else inputs.append(label);
    }
    if (doc.kind === "invoice") {
      more.open = doc.fields.number.length === 8;
      inputs.append(more);
    }
    $("category").value = doc.kind !== "contract" && doc.lodging ? "差旅住宿" : "其他";
    $("grade").value = doc.sample ? "D级" : "";
    $("region").value = doc.sample ? "一类地区" : "";
    $("nights").value = doc.nights || "";
    $("engine").value="rules";
    $("privacy").hidden=true;
    context();
  }
  function payload(model) {
    const fields = Object.fromEntries([...$("values").querySelectorAll("input")].map(i => [i.name,i.value.trim()]));
    const lodging = $("category").value === "差旅住宿";
    return {document_id:doc.document_id,fields,category:$("category").value,use_model:model,
      grade:lodging ? $("grade").value : "",region:lodging ? $("region").value : "",
      nights:lodging && $("nights").value ? Number($("nights").value) : null};
  }

  const branches = ["policy","amount","duplicate"];
  const map = $("map");
  const paths = $("paths");
  branches.forEach((key,i) => {
    const y = [36,120,204][i];
    for (const [dir,d] of [["in","M 258 120 C 324 120 303 "+y+" 357 "+y],
                             ["out","M 643 "+y+" C 697 "+y+" 676 120 742 120"]]) {
      for (const layer of ["track","pulse"]) {
        const line = document.createElementNS("http://www.w3.org/2000/svg","path");
        line.setAttribute("d",d);
        if (dir === "out") {
          line.dataset.direct = d;
          line.dataset.guard = "M 643 "+y+" C 697 "+y+" 676 65 742 65";
        }
        line.setAttribute("pathLength","100");
        line.setAttribute("class",key+" "+dir+" "+layer);
        paths.append(line);
      }
    }
  });
  for (const layer of ["track","pulse"]) {
    const line = document.createElementNS("http://www.w3.org/2000/svg","path");
    line.setAttribute("d","M 871 97 V 143");
    line.setAttribute("pathLength","100");
    line.setAttribute("class","priority "+layer);
    paths.append(line);
  }
  for (const [key,title] of Object.entries(roles)) {
    const item = btn("", () => { selected=key; paint(true); },"au-node");
    item.id="au-node-"+key;
    item.append(el("strong",title),el("span","待执行"));
    map.append(item);
  }
  function paint(animate=false) {
    const extended = Boolean(steps.priority);
    if (map.dataset.expanded !== String(extended)) {
      map.dataset.expanded = String(extended);
      $("node-priority").hidden = !extended;
      for (const line of paths.querySelectorAll(".out")) {
        line.setAttribute("d",extended ? line.dataset.guard : line.dataset.direct);
      }
    }
    for (const key in roles) {
      const step = steps[key];
      const button = $("node-"+key);
      const state = step?.issues?.length ? "warn" : step?.state || "idle";
      button.dataset.state = state;
      button.setAttribute("aria-pressed",String(key === selected));
      const label = {idle:"待执行",running:"执行中",warn:"待核对",done:"完成",stopped:"已停止"}[state];
      button.lastChild.textContent = label + (step?.duration != null ? " "+ms(step.duration) : "");
    }
    if (animate) {
      paths.querySelectorAll(".flow").forEach(path => path.classList.remove("flow"));
      void paths.getBoundingClientRect();
      const filter = branches.includes(selected) ? "."+selected :
        (selected === "parse" ? ".in" : extended && selected === "review" ? ".priority" : ".out");
      paths.querySelectorAll(filter).forEach(path => path.classList.add("flow"));
    } else if (!events.length) {
      paths.querySelectorAll(".flow").forEach(path => path.classList.remove("flow"));
    }
    const step = steps[selected], info = $("inspect");
    info.replaceChildren();
    if (!step?.tool) {
      info.append(el("span",step?.state === "running" ? roles[selected]+"正在执行…" : "选择节点查看核对过程。"));
      return;
    }
    info.append(el("strong",step.tool+" · "+step.engine+(step.tokens ? " · "+step.tokens+" tokens" : "")),
      el("p",step.notice || step.summary));
    if (step.notice) info.append(el("p",step.summary));
    if (selected === "priority" && step.details.length > 1) {
      for (const item of step.details) info.append(el("p",item));
    }
  }
  function receive(event) {
    if (event.state === "error") throw new Error(event.summary);
    if (event.node === "human") return;
    selected = event.node;
    steps[selected] = event;
    if (selected === "review" && event.state === "done" && steps.policy?.issues.length) selected="policy";
    paint(event.state === "running" || selected === "policy" && event.node === "review");
  }
  function replay() {
    const recording = events.slice();
    const snapshot = steps;
    steps = {};
    let next = 0;
    const finish = () => {
      clearTimeout(player);
      player = null;
      $("replay").lastChild.textContent="回放过程";
      steps = snapshot;
      lock(false);
      showResult();
      paint(true);
    };
    lock(true);
    $("replay").disabled = false;
    $("replay").lastChild.textContent="停止回放";
    $("replay").onclick = finish;
    $("runtime").textContent="正在回放";
    const tick = () => {
      if (next === recording.length) {finish();return;}
      const event=recording[next++];
      receive(event);
      player = setTimeout(tick, event.state === "running" && branches.includes(event.node) ? 130 : 430);
    };
    tick();
  }
  function invalidate() {
    run = decision = null;
    selected = "parse";
    steps = {}; events = [];
    $("runtime").textContent = "等待执行";
    $("outcome").replaceChildren(el("p",doc.kind === "contract" ? "请核对合同金额、付款计划和双方信息后开始审单。" : "请核对字段和费用类别后开始审单。","hint"));
    $("disclaimer").textContent = doc.kind === "contract" ? "仅做形式核对。人工记录不代表法律审核或签署合同。" :
      "使用模拟制度，仅作本机预审。未联网验真，也不会触发付款。";
    $("sources").replaceChildren();
    $("decisions").hidden = $("replay").hidden = true;
    $("start").textContent="开始审单";
    paint();
  }
  $("fieldset").oninput = () => {context(); invalidate();};
  $("engine").onchange = () => { $("privacy").hidden = $("engine").value !== "model"; };
  $("form").onsubmit = e => { e.preventDefault(); review($("engine").value === "model"); };
  $("stop").onclick = () => controller?.abort();
  async function review(useModel) {
    if (busy) return;
    invalidate();
    controller = new AbortController();
    lock(true);
    status("");
    $("runtime").textContent = "协作中";
    $("outcome").textContent = "正在核对金额、制度和本机记录…";
    try {
      const response = await fetch(root+"/review",{...json(payload(useModel)),signal:controller.signal});
      if (!response.ok) {
        const reason = (await response.json()).detail;
        const message = Array.isArray(reason) ? reason.map(r=>r.msg.replace("Value error, ","")).join(" ") : reason;
        throw new Error(message || "请核对输入的单据字段。");
      }
      await window.office.consume(response,event => {
        events.push(event);
        receive(event);
        if (event.node === "human" && event.state === "waiting") run = {id:event.run_id,...event.report,steps};
      });
      if (!run) throw new Error("未收到完整审核报告，请重新审单。");
      showResult();
    } catch (err) {
      invalidate();
      $("outcome").replaceChildren(el("p",err.name==="AbortError" ? "审单已停止，未保存审批记录。" : err.message, "status error"));
    } finally {
      controller = null;
      lock(false);
      if (window.innerWidth < 960 && !doc.sample && !document.getElementById("audit").hidden)
        $("process").scrollIntoView({block:"start"});
    }
  }

  function outcome(area, report) {
    area.replaceChildren();
    const alert = el("div","","au-findings"+(report.can_approve?" ok":""));
    alert.append(el("h3",report.summary));
    report.issues.slice(1).forEach(issue=>alert.append(el("p",issue)));
    const policy = report.steps.policy;
    if (report.conditions.category==="差旅住宿" && report.conditions.nights && report.conditions.grade && report.conditions.region) alert.append(el("p",policy.details[0]));
    alert.append(el("p",report.action+"。"));
    area.append(alert);
    const prior = report.steps.duplicate.previous;
    if (prior) area.append(btn("查看已通过的记录 #"+prior,()=>viewRecord(prior),"text-button"));
    if (Object.values(report.steps).some(s=>s.notice)) area.append(el("p","部分模型请求已改用规则，请点选节点查看详情。","hint"));
    const checks = el("details","");
    checks.append(el("summary","查看核算过程与查重结果"));
    for (const [key,step] of Object.entries(report.steps)) {
      checks.append(el("h3",roles[key]+" · "+step.engine),el("p",step.summary));
      for (const item of step.details) if (item !== step.summary) checks.append(el("p",item));
      if (step.notice) checks.append(el("p",step.notice));
    }
    const edits = report.steps.parse.edits;
    if (edits.length) {
      checks.append(el("h3","人工修订"));
      for (const key of edits) checks.append(el("p",names[report.kind][key]+"   "+(report.original[key]||"未提取")+" → "+(report.fields[key]||"已清空")));
    }
    area.append(checks);
  }
  function showResult() {
    const tokens = Object.values(run.steps).reduce((n,s)=>n+s.tokens,0);
    const usage = run.usage;
    $("runtime").textContent = (run.plan?.count || Object.keys(run.steps).length) + " 个节点 · " +
      (usage?.calls ? usage.calls+" 次模型调用" : tokens ? tokens+" tokens" : "本机规则")+" · "+ms(run.duration);
    $("runtime").title = [run.plan?.reason, usage?.peak ? "峰值并行 "+usage.peak : "", tokens ? tokens+" tokens" : ""].filter(Boolean).join(" · ");
    $("replay").hidden = false;
    $("replay").onclick = replay;
    $("start").textContent="重新审单";
    outcome($("outcome"),run);
    window.office.evidence($("sources"),run.steps.policy.sources);
    $("decisions").hidden = false;
    $("ticket").textContent = run.ticket || decision?.ticket ? "查看关联工单" : "转财务工单";
    $("decide").textContent=decision ? "查看记录 #"+decision.id : "人工复核";
    if (decision) $("outcome").prepend(el("strong","已记录人工"+decision.decision+" · #"+decision.id));
    $("disclaimer").textContent = run.kind==="contract" ? "仅做形式核对。人工记录不代表法律审核或签署合同。" :
      "使用模拟制度，仅作本机预审。未联网验真，也不会触发付款。";
  }
  function decide() {
    if (decision) return viewRecord(decision.id);
    const area=modal("人工复核");
    area.append(el("h3",types[run.kind]+" "+(run.fields.number||"未填写编号")+" · "+money(run.fields.claim)));
    area.append(el("p",run.summary));
    if (!run.can_approve) area.append(el("p","仍有风险项，只能退回。也可关闭窗口，更正后再审。","hint"));
    const label = el("label","处理意见");
    const note = el("textarea","");
    note.id="au-note";
    note.placeholder="退回时请写明原因";
    note.maxLength=500;
    note.rows=3;
    label.append(note);
    const controls=el("div","","row");
    const reject=btn("确认退回",()=>save("退回"),run.can_approve?"secondary":"primary");
    const accept=btn("确认通过",()=>save("通过"),"primary");
    accept.disabled=!run.can_approve;
    controls.append(reject,accept);
    area.append(label,el("p","将单据字段、核对依据和意见写入本机记录，不保存原件或向外发送。","hint"),controls);
    async function save(value) {
      if (busy) return;
      if (value==="退回" && !note.value.trim()) {note.focus();showStatus($("dialog-status"),"请填写退回原因。",true);return;}
      lock(true);
      reject.disabled=accept.disabled=true;
      try {
        decision=await api("/reviews/"+run.id+"/decision",json({decision:value,note:note.value.trim()}));
        $("dialog").close();
        showResult();
      } catch(err) {
        showStatus($("dialog").open?$("dialog-status"):$("status"),err.message,true);
        reject.disabled=false; accept.disabled=!run.can_approve;
      } finally {lock(false);}
    }
  }
  $("decide").onclick=decide;
  window.addEventListener("office:ticket", ({detail}) => {
    if (!run || detail.origin?.auditRun !== run.id) return;
    run.ticket = {id:detail.id,status:detail.status};
    $("ticket").textContent = "查看关联工单";
  });
  $("ticket").onclick=()=> {
    const ticket = run.ticket || decision?.ticket;
    if (ticket) return window.office.openTicket(ticket.id);
    window.office.draft({title:types[run.kind]+"预审复核",department:"财务",
    description:["单据编号 "+(run.fields.number||"待补充"),"申请金额 "+money(run.fields.claim),
      ...run.issues,run.action,decision ? "本机复核 #"+decision.id+" · "+decision.decision+" "+decision.note : "尚未人工确认"].join("\n")},{auditRun:run.id});
  };
  function exportReport(report,record) {
    const rows=["知行 · 智能审单报告", types[report.kind]+(report.sample?"（模拟单据）":""),
      "本机预审，未验真，不作为付款或法律依据。",record ? "人工"+record.decision+" #"+record.id+"  "+record.created_at+"\n"+record.note : "待人工复核",
      "",...Object.entries(names[report.kind]).map(([key,label])=>label+"  "+(amounts.includes(key)?money(report.fields[key]):report.fields[key]||"未填")),
      ...Object.entries(report.conditions).filter(([,v])=>!!v).map(([k,v])=>k==="nights"?v+" 晚":v),
      "",report.summary, ...report.issues.slice(1),report.action,""];
    for (const [key,step] of Object.entries(report.steps)) {
      rows.push(roles[key]+" · "+step.tool+" · "+step.engine+" · "+ms(step.duration),step.summary,...step.details.filter(t=>t!==step.summary),step.notice);
    }
    for (const key of report.steps.parse.edits) rows.push("手动修订 "+names[report.kind][key]+"  "+(report.original[key]||"未提取")+" → "+(report.fields[key]||"已清空"));
    for (const src of report.steps.policy.sources) rows.push("",src.filename+" · "+src.location,src.text);
    const a=document.createElement("a");
    a.href=URL.createObjectURL(new Blob(["\ufeff",rows.join("\n")],{type:"text/plain;charset=utf-8"}));
    a.download="知行-审单报告-"+(record?.id||"待复核")+".txt"; a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),1500);
  }
  $("export").onclick=()=>exportReport(run,decision);
  async function history(before) {
    const area=modal("审单记录");
    const version=dialogVersion;
    const list=el("div","","au-history");
    area.append(el("p","本机只保留已人工处理的单据，原件不会存入记录。","hint"),list);
    try {
      const records=await api("/records"+(before?"?before="+before:""));
      if (version!==dialogVersion) return;
      if (!records.length) area.append(el("p",before?"已到末尾。":"暂无人工复核记录。"));
      for (const entry of records) {
        const row=btn("",()=>viewRecord(entry.id),"au-entry");
        row.append(el("span","#"+entry.id+" · "+(entry.sample?"模拟":"")+types[entry.kind]+" "+(entry.number||"编号待补充")),
           el("strong",entry.decision),el("small",entry.created_at.slice(0,16).replace("T"," ")+" · "+money(entry.amount)));
        list.append(row);
      }
      if (before) area.append(btn("返回最新记录",()=>history(),"text-button"));
      if (records.length===20) area.append(btn("更早的记录",()=>history(records.at(-1).id),"text-button"));
    } catch(e) {if (version===dialogVersion) showStatus($("dialog-status"),e.message,true);}
  }
  async function viewRecord(id) {
    const area=modal("审单记录 #"+id);
    const version=dialogVersion;
    try {
      const entry=await api("/records/"+id);
      if (version!==dialogVersion) return;
      const report=entry.report;
      area.append(el("h3",(report.sample?"模拟":"")+types[report.kind]+" "+report.fields.number+" · "+money(report.fields.claim)),
        el("p","人工"+entry.decision+" · "+entry.created_at.slice(0,16).replace("T"," ")),
        el("p",entry.note||"未填写处理意见"));
      if (entry.ticket) area.append(btn("查看 " + entry.ticket.id + " · " + entry.ticket.status,() => {
        $("dialog").close();
        window.office.openTicket(entry.ticket.id);
      },"text-button"));
      const info=el("div",""), evidence=el("div","");
      outcome(info,report);
      window.office.evidence(evidence,report.steps.policy.sources);
      area.append(info,evidence,btn("下载报告",()=>exportReport(report,entry)),btn("全部记录",()=>history(),"text-button"));
    } catch(e) {if (version===dialogVersion) showStatus($("dialog-status"),e.message,true);}
  }
  $("history").onclick=()=>history();
  window.addEventListener("office:show",event=>{
    if (event.detail!=="audit" || initialized) return;
    initialized=true;
    refresh(); sample();
  });
})();
