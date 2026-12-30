/* 以服务端的依赖快照为准。显示时折叠可传递的连线，节点详情保留完整输入。 */
(() => {
  "use strict";

  function arrange(items) {
    const pending = new Map(items.map(item => [item.id, item]));
    const levels = [], edges = [], ancestors = new Map(), depth = new Map();
    while (pending.size) {
      const next = [...pending.values()].filter(item => item.depends_on.every(k => ancestors.has(k)));
      if (!next.length) throw new Error("任务依赖不完整，无法展示协作图。");
      levels.push(next.map(item => item.id));
      for (const {id, depends_on: deps} of next) {
        pending.delete(id);
        depth.set(id, levels.length - 1);
        const indirect = new Set(deps.flatMap(k => [...ancestors.get(k)]));
        for (const from of deps) if (!indirect.has(from)) edges.push([from, id]);
        ancestors.set(id, new Set([...indirect, ...deps]));
      }
    }
    return {levels, edges, depth};
  }

  function tasksFor(run) {
    const head = {id:"plan", agent:"plan", depends_on:[]};
    const human = {id:"human", agent:"human", depends_on:["review"]};
    if (run?.graph) {
      return [head, ...run.graph.nodes.map(item => ({
        ...item, depends_on:item.depends_on.length ? item.depends_on : ["plan"]
      })), ...(run.graph.handoff ? [human] : [])];
    }
    // 旧版本的回放只记录了两个分支名称。
    if (!run?.nodes.plan?.roles && !run?.nodes.left) return [head];
    const business = run.route === "经营分析";
    return [head,
      {id:"left", agent:business ? "metric" : "policy", depends_on:["plan"]},
      {id:"right", agent:business ? "metric" : "guide", depends_on:["plan"]},
      {id:"review", agent:"review", depends_on:["left","right"]}, human];
  }

  function mergeEvent(previous, event) {
    // 同一个调度员可调整两次计划。新一轮启动时清空上一轮的结论与用量。
    if (event.node === "replan" && event.state === "running") return {...event};
    return {...previous, ...event};
  }
  function observation(run) {
    return run?.events.findLast(e => e.observation);
  }
  function frameSummary(frame) {
    // 只允许使用选中时刻已经完成的节点。任务顶部与图、时间线共用同一帧。
    const latest = frame.events.findLast(e => e.state === "done" && e.agent && e.agent !== "plan");
    return latest?.observation?.summary || latest?.summary || "当时还没有可展示的指标结果。";
  }
  function decisionText(run) {
    const step = run?.nodes.replan;
    if (step?.state === "running") return "正在评估是否追加核查…";
    const last = run?.graph?.changes.at(-1);
    if (step?.outcome === "limited") return "已到计划上限，未追加核查";
    if (step?.outcome === "declined") return "规划器决定保留原计划";
    const signal = step?.signal || last?.signal || observation(run)?.observation;
    if (!signal?.focus) return step?.summary || last?.reason || "";
    const group = signal.focus;
    const label = group.label.length > 10 ? group.label.slice(0,9) + "…" : group.label;
    const prefix = signal.kind === "negative_profit" ? label + "毛利为负" :
      label + "低 " + group.gap + " 个百分点";
    if (!signal.flag_count) return signal.kind === "negative_profit" ? "各组毛利均非负，保持原计划" :
      "最大差距 " + group.gap + " 个百分点，未达核查线";
    if (last) return prefix + "，新增 " + last.added.length + " 个角色";
    return prefix + (run.graph.limits.replans === 0 ? "，本轮未启用重规划" : "，已达到核查线");
  }

  const svg = tag => document.createElementNS("http://www.w3.org/2000/svg", tag);
  function mount(canvas, layer, buttonFor, stateOf) {
    const nodes = Object.create(null);
    let layout, signature, items = [], addedLinks = new Set();
    function sync(run) {
      items = tasksFor(run);
      addedLinks = new Set(run?.graph?.changes.flatMap(c => (c.links || []).map(pair => pair.join(":"))) || []);
      const next = JSON.stringify(items.map(item => [item.id, item.agent, item.depends_on]));
      canvas.dataset.empty = String(!run);
      if (signature === next) return items;
      signature = next;
      layout = arrange(items);
      const active = document.activeElement;
      for (const key of Object.keys(nodes)) if (!layout.depth.has(key)) {
        nodes[key].remove();
        delete nodes[key];
      }
      const groups = layout.levels.map(keys => {
        const group = document.createElement("div");
        group.className = "flow-level";
        group.style.setProperty("--peers", keys.length);
        for (const key of keys) {
          const node = nodes[key] ??= buttonFor(key);
          group.append(node);
        }
        return group;
      });
      canvas.replaceChildren(layer, ...groups);
      canvas.style.setProperty("--layers", groups.length);
      canvas.dataset.branches = Math.max(...layout.levels.map(keys => keys.length));
      canvas.dataset.deep = String(groups.length > 5);
      if (active && active !== document.body && canvas.contains(active)) active.focus({preventScroll:true});
      return items;
    }

    function connect() {
      if (!layout || !canvas.clientWidth || canvas.hidden) return;
      const count = layout.levels.length;
      const vertical = canvas.clientWidth < Math.max(440, count * 123);
      canvas.dataset.direction = vertical ? "vertical" : "horizontal";
      canvas.dataset.density = !vertical && canvas.clientWidth / count < 168 ? "compact" : "normal";
      const bounds = canvas.getBoundingClientRect();
      const measures = new Map(items.map(({id}) => {
        const box = nodes[id].getBoundingClientRect();
        const x = box.left - bounds.left, y = box.top - bounds.top;
        const group = nodes[id].parentNode;
        return [id, {x, y, w:box.width, h:box.height, cx:x + box.width / 2, cy:y + box.height / 2,
          wrapped: vertical && group.offsetHeight > box.height * 1.75}];
      }));
      const lines = layout.edges.flatMap(([from, to], index) => {
        const a = measures.get(from), b = measures.get(to);
        const skip = layout.depth.get(to) > layout.depth.get(from) + 1;
        let x1 = vertical ? a.cx : a.x+a.w, y1 = vertical ? a.y+a.h : a.cy;
        let x2 = vertical ? b.cx : b.x, y2 = vertical ? b.y : b.cy;
        let path;
        if (vertical && (a.wrapped || b.wrapped)) {
          // 窄屏上较宽的并行层分两列，外侧流入、中间流出，连线不穿过节点。
          if (b.wrapped) {
            const left = b.cx < bounds.width/2;
            x2 = left ? b.x : b.x+b.w;
            y2 = b.cy;
            const rail = left ? 7 : bounds.width-7;
            path = "V"+(y1+10)+"H"+rail+"V"+y2+"H"+x2;
          } else {
            x1 = a.cx < bounds.width/2 ? a.x+a.w : a.x;
            y1 = a.cy;
            path = "H"+(bounds.width/2)+"V"+(y2-10)+"H"+x2+"V"+y2;
          }
        } else if (skip) {
          path = vertical ? "V"+(y1+9)+"H8V"+(y2-9)+"H"+x2+"V"+y2 :
            "H"+(x1+9)+"V12H"+(x2-9)+"V"+y2+"H"+x2;
        } else {
          const mx = (x1+x2)/2, my = (y1+y2)/2;
          path = "C"+(vertical ? [x1,my,x2,my] : [mx,y1,mx,y2]).join(",")+" "+x2+","+y2;
        }
        const line = svg("path");
        line.setAttribute("d","M"+x1+","+y1+path);
        const state = stateOf(to), flow = state.reused ? "reused" : state.state;
        line.setAttribute("class", flow);
        line.dataset.added = String(addedLinks.has(from + ":" + to));
        line.dataset.from = from;
        line.dataset.to = to;
        const pulse = line.cloneNode();
        pulse.setAttribute("class","packet " + flow);
        pulse.setAttribute("pathLength", "100");
        pulse.style.animationDelay = (index % 2 ? -.35 : 0) + "s";
        const ports = [[x1,y1],[x2,y2]].map(([x,y]) => {
          const port = svg("circle");
          port.setAttribute("cx",x);
          port.setAttribute("cy",y);
          port.setAttribute("r",2.7);
          port.setAttribute("class","port " + flow);
          return port;
        });
        return [line, pulse, ...ports];
      });
      layer.replaceChildren(...lines);
    }
    new ResizeObserver(connect).observe(canvas);
    return {sync, connect, nodes, lookup:key => items.find(item => item.id === key)};
  }
  function frames(events) {
    const revisions = new Map();
    for (const event of events) if (event.graph) revisions.set(event.graph.version, event.graph);
    return [...revisions.values()];
  }
  function snapshot(run, version) {
    if (!run?.graph || version === run.graph.version) return null;
    const next = run.events.findIndex(e => e.graph?.version > version);
    if (next < 1) return null;
    // 停在扩图前最后一条工具结果。后续复核、用量及人工状态不倒灌到旧图中。
    const stop = run.events[next-1].node === "replan" ? next-1 : next;
    const events = run.events.slice(0,stop);
    const graph = events.findLast(e => e.graph)?.graph;
    if (!graph || graph.version !== version) return null;
    const nodes = Object.create(null);
    for (const e of events) nodes[e.node] = mergeEvent(nodes[e.node], e);
    const last = events.at(-1);
    return {...run, frame:null, graph, nodes, events, elapsed:last.elapsed, usage:last.usage};
  }
  const api = {arrange, tasksFor, mount, frames, snapshot, observation, frameSummary, decisionText, mergeEvent};
  if (typeof module !== "undefined") module.exports = api;
  else window.agentGraph = api;
})();
