// 教程实操模块
let _runSeq = 0;
var NL = String.fromCharCode(10);

// ---- 代码框的 Tab 键处理 ----
// 默认行为是"跳到下一个可聚焦元素"，在代码框里非常碍事：
// 想缩进却直接把焦点丢到下一栏去了。这里接管 Tab：
//   Tab / Shift+Tab  单行：插入 4 空格 / 删除行首 4 空格
//   多行选中时      整体缩进 / 反缩进，并保持选区不变
var INDENT = "    ";

function insertIndent(ta, outdent) {
  var s = ta.selectionStart, e = ta.selectionEnd, v = ta.value;
  var lineStart = v.lastIndexOf("\n", s - 1) + 1;
  var multi = v.slice(s, e).indexOf("\n") >= 0;

  if (!outdent) {
    if (multi) {
      // 选中多行：每行前加缩进
      var seg = v.slice(lineStart, e);
      var lines = seg.split("\n");
      for (var i = 0; i < lines.length; i++) lines[i] = INDENT + lines[i];
      var grown = lines.join("\n");
      ta.value = v.slice(0, lineStart) + grown + v.slice(e);
      ta.selectionStart = lineStart;
      ta.selectionEnd = lineStart + grown.length;
    } else {
      ta.value = v.slice(0, s) + INDENT + v.slice(e);
      ta.selectionStart = ta.selectionEnd = s + INDENT.length;
    }
    return;
  }

  // 反缩进：选区覆盖的每一行，去掉一个 INDENT 前缀
  var endLine = v.indexOf("\n", e);
  if (endLine === -1) endLine = v.length;
  var block = v.slice(lineStart, endLine);
  var rows = block.split("\n");
  var removedFirst = 0, removedTotal = 0;
  for (var j = 0; j < rows.length; j++) {
    var cut = 0;
    if (rows[j].slice(0, INDENT.length) === INDENT) cut = INDENT.length;
    else if (rows[j][0] === "\t") cut = 1;
    else {
      // 不足一个缩进宽度时，去掉行首连续空格
      while (cut < INDENT.length && rows[j][cut] === " ") cut++;
    }
    if (j === 0) removedFirst = cut;
    removedTotal += cut;
    rows[j] = rows[j].slice(cut);
  }
  var shrunk = rows.join("\n");
  ta.value = v.slice(0, lineStart) + shrunk + v.slice(endLine);
  if (multi) {
    ta.selectionStart = Math.max(lineStart, s - removedFirst);
    ta.selectionEnd = Math.max(ta.selectionStart, e - removedTotal);
  } else {
    var ns = Math.max(lineStart, s - INDENT.length);
    ta.selectionStart = ta.selectionEnd = ns;
  }
}

function attachTabKey(ta) {
  if (!ta || !ta.addEventListener) return ta;
  // dataset 在极简 DOM 环境（测试 mock）里可能不存在，用属性兜底，
  // 免得为了"幂等绑定"反倒让调用方崩掉。
  var marked = ta.dataset ? ta.dataset.tabBound === "1" : ta.__tabBound === true;
  if (marked) return ta;
  if (ta.dataset) ta.dataset.tabBound = "1";
  else ta.__tabBound = true;
  ta.addEventListener("keydown", function (ev) {
    if (ev.key !== "Tab") return;
    ev.preventDefault();          // 关键：阻止焦点跳到下一个元素
    ev.stopPropagation();
    var before = ta.value;
    insertIndent(ta, ev.shiftKey);
    // 值变了才派发 input，让自动保存等逻辑照常触发
    if (ta.value !== before) {
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    }
  });
  return ta;
}

// 语言别名归一：教程里可能写 py / python3 / JS / TS 等
function normLang(l) {
  var s = String(l || "python").trim().toLowerCase();
  var map = {
    "py": "python", "python3": "python", "python": "python",
    "js": "javascript", "node": "javascript", "javascript": "javascript",
    "ts": "typescript", "typescript": "typescript",
    "java": "java", "sh": "shell", "bash": "shell", "shell": "shell",
    "c#": "csharp", "csharp": "csharp", "cs": "csharp",
    "go": "go", "golang": "go",
    "rust": "rust", "rs": "rust",
    "c": "c", "cpp": "cpp", "c++": "cpp", "cxx": "cpp",
  };
  return map[s] || s;
}
// 后端能执行的语言（/api/langs 的 runnable）；未知语言不给运行按钮，
// 免得点了报"暂不支持"——直接不显示比报错友好。
var _runnableLangs = null;
function ensureRunnableLangs(cb) {
  if (_runnableLangs) { cb(_runnableLangs); return; }
  // fetch 可能同步抛错（如测试环境里相对 URL 无法解析），
  // Promise 的 .catch 抓不到，所以整段包 try/catch。
  var p;
  try {
    p = fetch("/api/langs");
  } catch (e) {
    _runnableLangs = ["python"];
    cb(_runnableLangs);
    return;
  }
  p.then(function (r) { return r.json(); }).then(function (d) {
    _runnableLangs = d.runnable || [];
    cb(_runnableLangs);
  }).catch(function () {
    _runnableLangs = ["python"];
    cb(_runnableLangs);
  });
}

function codeLab(src, lang) {
  var id = "lab" + (++_runSeq);
  var nl = normLang(lang);
  var lines = src.split("\n").length;
  var rows = Math.min(18, Math.max(4, lines));
  var d = document.createElement("div");
  d.className = "lab";
  // dataset 在极简 DOM 环境（测试 mock）里可能不存在，用属性兜底
  if (d.dataset) d.dataset.lang = nl;
  else d.setAttribute("data-lang", nl);
  var bar = document.createElement("div");
  bar.className = "row";
  var tag = document.createElement("span");
  tag.className = "pill";
  tag.textContent = nl;
  bar.appendChild(tag);
  // 运行按钮：不在此硬编码"哪些语言能跑"，交给后端 /api/langs 的 runnable
  // 单点决定。这里只做两件事：
  //   1) 常见语言先给按钮（避免等网络），后端说不可用再撤掉
  //   2) 完全未知的语言不给按钮 —— 点了只会得到"暂不支持"，不如不显示
  var KNOWN = { python: 1, javascript: 1, typescript: 1, java: 1,
               shell: 1, csharp: 1, go: 1, rust: 1, c: 1, cpp: 1 };
  var canRun = !!KNOWN[nl];
  if (canRun) {
    var btn = document.createElement("button");
    btn.className = "go";
    btn.textContent = "▶ 运行";
    btn.onclick = function () { runLab(id); };
    bar.appendChild(btn);
    var st = document.createElement("span");
    st.className = "stat";
    st.id = id + "-st";
    bar.appendChild(st);
    // 异步校正：后端说这个语言其实跑不了，就把按钮换成提示
    ensureRunnableLangs(function (runnable) {
      if (runnable.indexOf(nl) >= 0) return;
      btn.style.display = "none";
      var tip = document.createElement("span");
      tip.className = "stat";
      tip.style.color = "#e9a23b";
      tip.textContent = "（此语言暂不可运行）";
      bar.appendChild(tip);
    });
  }
  d.appendChild(bar);
  var ta = document.createElement("textarea");
  ta.id = id;
  ta.rows = rows;
  ta.spellcheck = false;
  ta.style.fontFamily = "Consolas,Monaco,Courier New,monospace";
  ta.style.fontSize = "13px";
  ta.style.width = "100%";
  ta.style.tabSize = "4";
  ta.style.lineHeight = "1.5";
  ta.style.whiteSpace = "pre";
  ta.value = src;
  attachTabKey(ta);
  d.appendChild(ta);
  var out = document.createElement("pre");
  out.id = id + "-out";
  out.className = "result";
  out.style.display = "none";
  out.style.maxHeight = "260px";
  d.appendChild(out);
  return d;
}

async function runLab(id) {
  var ta = document.getElementById(id);
  var out = document.getElementById(id + "-out");
  var st = document.getElementById(id + "-st");
  if (!ta || !out || !st) return;
  var host = ta.closest ? ta.closest(".lab") : null;
  // dataset / data-lang 双路读取，兼容无 dataset 的环境
  var lang = (host && ((host.dataset && host.dataset.lang)
             || host.getAttribute && host.getAttribute("data-lang"))) || "python";
  st.innerHTML = "<span class=\"st-running\">运行中…</span>";
  out.style.display = "none";
  try {
    var resp = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: ta.value, lang: lang })
    });
    var r = await resp.json();
    var text = r.output || "";
    if (r.error) text += (text ? NL + "[error] " : "") + r.error;
    if (!text) text = "(无输出)";
    out.textContent = text;
    out.style.display = "";
    if (r.ok) {
      st.innerHTML = "<span class=\"st-done\">✓ 运行成功</span>";
    } else {
      st.innerHTML = "<span class=\"bad\">✗ 有错误</span>";
    }
  } catch (err) {
    out.textContent = "请求失败: " + err;
    out.style.display = "";
    st.innerHTML = "<span class=\"bad\">✗ 请求失败</span>";
  }
}

// 按 ``` 围栏解析：围栏外文本 → <pre>，围栏内代码 → codeLab 练习框。
// 用正则全局扫描配对围栏（开头 ```lang 行 + 结尾 ``` 行），未闭合围栏按原文显示，不会串块。
// <details><summary>…</summary>…</details> 渲染为原生可折叠块（练习参考答案常用），
// 折叠块内外的练习框/文本各归其位；未闭合的 <details> 收尾时也会挂载。
function tutorialHtml(container, content, defaultLang) {
  var s = String(content);
  var re = /^```([A-Za-z0-9+#-]*)[ \t]*\r?\n([\s\S]*?)\r?\n?^```[ \t]*(?=\r?\n|$)/gm;
  var stack = [container];   // 挂载点栈：进入 <details> 后节点挂到折叠块内
  var pending = [];          // 缓冲的普通文本行
  function cur() { return stack[stack.length - 1]; }
  function flush() {
    var t = pending.join("\n").replace(/^\r?\n+/, "").replace(/\r?\n+$/, "");
    pending = [];
    if (!t.trim()) return;
    var pre = document.createElement("pre");
    pre.className = "result";
    pre.style.whiteSpace = "pre-wrap";
    pre.textContent = t;
    cur().appendChild(pre);
  }
  function addText(t) {
    String(t).split(/\r?\n/).forEach(function (line) {
      if (/^\s*<details>\s*$/i.test(line)) {
        flush();
        var d = document.createElement("details");
        d.style.margin = "10px 0";
        stack.push(d);
        return;
      }
      var m = line.match(/^\s*<summary>([\s\S]*?)<\/summary>\s*$/i);
      if (m) {
        flush();
        var sum = document.createElement("summary");
        sum.textContent = m[1];
        sum.style.cursor = "pointer";
        cur().appendChild(sum);
        return;
      }
      if (/^\s*<\/details>\s*$/i.test(line)) {
        flush();
        if (stack.length > 1) {
          var d = stack.pop();   // 先出栈再挂载：cur() 求值时栈顶已换回外层
          cur().appendChild(d);
        }
        return;
      }
      pending.push(line);
    });
  }
  var m, last = 0;
  while ((m = re.exec(s)) !== null) {
    addText(s.slice(last, m.index));
    flush();
    var body = m[2].replace(/^\r?\n/, "").replace(/\r?\n$/, "");
    if (body.trim()) {
      cur().appendChild(codeLab(body, m[1] || defaultLang || "python"));
    }
    last = re.lastIndex;
  }
  addText(s.slice(last));
  flush();
  while (stack.length > 1) {
    var d = stack.pop();   // 未闭合的 <details> 收尾兜底挂载
    cur().appendChild(d);
  }
}

// 渲染完成后把占位 div 填成带代码实操的教程正文
function hydrateTutorials(jobs) {
  var byId = {};
  (jobs || []).forEach(function (j) { byId[j.id] = j; });
  var nodes = document.querySelectorAll(".tut-body[data-job]");
  for (var k = 0; k < nodes.length; k++) {
    var el = nodes[k];
    if (el.getAttribute("data-done") === "1") continue;
    var job = byId[el.getAttribute("data-job")];
    if (!job || job.status !== "done") continue;
    var text = (job.result || {}).summary || "";
    el.innerHTML = "";
    tutorialHtml(el, text, "python");
    el.setAttribute("data-done", "1");
  }
}

// ====== 强化学习闭环：练习判题 + 智能复习卡渲染 ======
var _pracResults = {};

// ---- 作答草稿：让「上次没做完的练习」下次接着做 ----
// 只存代码/通过状态/做到第几题。题目本身不存——它会随重新生成变化，
// 而用户敲进去的代码才是真正怕丢的东西。
var _draftTimers = {};

function draftUrl(lang, topic) {
  return "/api/practice/draft?lang=" + encodeURIComponent(lang || "") +
         "&topic=" + encodeURIComponent(topic || "");
}

async function loadDraft(lang, topic) {
  if (!lang || !topic) return null;
  try {
    var r = await fetch(draftUrl(lang, topic));
    var d = await r.json();
    return d && !d.empty ? d : null;
  } catch (e) { return null; }
}

// 防抖保存：停止输入约 1.2 秒后再发，避免每敲一个字都打后端
function scheduleDraftSave(state, delay) {
  if (!state || !state.lang || !state.topic) return;
  var key = state.lang + "||" + state.topic;
  if (_draftTimers[key]) clearTimeout(_draftTimers[key]);
  _draftTimers[key] = setTimeout(function () {
    saveDraft(state);
  }, delay === undefined ? 1200 : delay);
}

async function saveDraft(state) {
  if (!state || !state.lang || !state.topic) return;
  var items = {};
  var total = state.total || 0;
  for (var i = 0; i < total; i++) {
    var ta = document.getElementById(state.taPrefix + i);
    var rec = state.items[i] || {};
    // 编辑框还在就读当前值，已被移出 DOM 就用上次记住的
    var code = ta ? ta.value : (rec.code || "");
    if (!ta && !rec.code && !rec.passed) continue;
    items[String(i)] = {
      code: code,
      passed: !!rec.passed,
      tries: rec.tries || 0
    };
  }
  try {
    await fetch("/api/practice/draft", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        lang: state.lang, topic: state.topic, items: items,
        cursor: state.cursor || 0, total: total
      })
    });
    state.savedAt = Date.now();
    var tip = document.getElementById("prac-draft-" + state.jobId);
    if (tip) {
      tip.textContent = "· 已自动保存 " + new Date().toLocaleTimeString().slice(0, 5);
    }
  } catch (e) { /* 保存失败不打断做题 */ }
}

function hydratePractices(jobs) {
  var byId = {};
  (jobs || []).forEach(function (j) { byId[j.id] = j; });
  var nodes = document.querySelectorAll(".prac-body[data-job]");
  for (var k = 0; k < nodes.length; k++) {
    var el = nodes[k];
    if (el.getAttribute("data-done") === "1") continue;
    var job = byId[el.getAttribute("data-job")];
    if (!job || job.status !== "done") continue;
    el.setAttribute("data-done", "1");
    el.innerHTML = "";
    var r = job.result || {};
    if (job.kind === "smartreview") {
      tutorialHtml(el, r.summary || "", "python");
      continue;
    }
    var set = null;
    try { set = JSON.parse(r.summary || "{}"); } catch (e) { set = null; }
    if (!set || !set.items || !set.items.length) {
      var err = document.createElement("p");
      err.className = "stat bad";
      err.textContent = r.summary || "练习数据无效";
      el.appendChild(err);
      continue;
    }
    buildPracticeSet(el, job, set);
  }
}

function buildPracticeSet(el, job, set) {
  var lang = set.lang || "python";
  var topic = set.topic || "";
  var state = {
    jobId: job.id, lang: lang, topic: topic, total: set.items.length,
    passed: {}, items: {}, cursor: 0,
    taPrefix: "prac-" + job.id + "-"
  };
  _pracResults[job.id] = state;

  var head = document.createElement("p");
  head.className = "stat";
  head.textContent = "🎯 练习集：" + topic + " · 共 " + set.items.length +
    " 题（改代码后点▶运行判题，错题自动记入薄弱点）";
  el.appendChild(head);

  // 草稿状态条：告诉用户有没有上次的进度
  var draftTip = document.createElement("p");
  draftTip.className = "stat";
  draftTip.id = "prac-draft-" + job.id;
  draftTip.style.cssText = "color:#7d8aa3;font-size:12px;margin:2px 0 8px;";
  draftTip.textContent = "正在读取上次进度…";
  el.appendChild(draftTip);

  // 先把题目渲染出来（不阻塞），草稿到了再回填代码
  for (var i = 0; i < set.items.length; i++) {
    el.appendChild(buildPracticeItem(job.id, i, set.items[i], lang, topic));
  }
  var banner = document.createElement("div");
  banner.id = "prac-banner-" + job.id;
  el.appendChild(banner);

  restoreDraft(state, set).then(function () {
    var done = 0, tries = 0, edited = 0;
    for (var k in state.items) {
      if (state.items[k].passed) done++;
      tries += state.items[k].tries || 0;
      if ((state.items[k].code || "").trim()) edited++;
    }
    // 只要有任何作答痕迹（判过题 或 写过代码）就算"上次有进度"。
    // 之前只认 passed/tries，会让"写了一半就关掉"的用户回来时
    // 看到"代码会自动保存"这种首次提示，误以为进度丢了。
    if (done === 0 && tries === 0 && edited === 0) {
      draftTip.textContent = "提示：代码会自动保存，下次打开这一课能接着做。";
      return;
    }
    var when = state.updatedText ? "（" + state.updatedText + "）" : "";
    var progress = done > 0
      ? "做完 <b>" + done + "/" + state.total + "</b> 题"
      : "已填 <b>" + edited + "</b> 题代码，还没判题";
    draftTip.innerHTML = "↩ 已恢复上次进度" + when + "：" + progress +
      (done < state.total ? "，点下面▶继续" : "，已全部完成 🎉");
    // 有未完成的题就滚到第一道未完成的
    if (done < state.total) {
      var firstUndone = -1;
      for (var i2 = 0; i2 < state.total; i2++) {
        if (!(state.items[i2] && state.items[i2].passed)) { firstUndone = i2; break; }
      }
      if (firstUndone > 0) {
        var target = document.getElementById(state.taPrefix + firstUndone);
        if (target) {
          target.style.outline = "2px solid #5b9dff";
          target.style.outlineOffset = "2px";
          setTimeout(function () {
            target.style.outline = "";
            target.scrollIntoView({ behavior: "smooth", block: "center" });
          }, 900);
        }
      }
    }
  });
}

async function restoreDraft(state, set) {
  var d = await loadDraft(state.lang, state.topic);
  if (!d) return;
  state.updatedText = d.updated_text || "";
  state.cursor = d.cursor || 0;
  var its = d.items || {};
  for (var key in its) {
    var idx = parseInt(key, 10);
    if (isNaN(idx) || idx < 0 || idx >= state.total) continue;
    var rec = its[key] || {};
    state.items[idx] = {
      code: rec.code || "", passed: !!rec.passed, tries: rec.tries || 0
    };
    var ta = document.getElementById(state.taPrefix + idx);
    // 只回填「和 starter 不同」的代码，避免把用户没动过的模板也当成草稿
    if (ta && rec.code) ta.value = rec.code;
    if (state.items[idx].passed) {
      var st = document.getElementById(state.taPrefix + idx + "-st");
      if (st) st.innerHTML = "<span class=\"st-done\">✓ 上次已通过</span>";
    }
  }
  state.passed = {};
  for (var k in state.items) if (state.items[k].passed) state.passed[k] = true;
  var ok = 0;
  for (var p in state.passed) if (state.passed[p]) ok++;
  var banner = document.getElementById("prac-banner-" + state.jobId);
  if (banner && ok === state.total && state.total > 0) {
    banner.innerHTML = "<p class=\"stat\">🎉 本组全部通过！可以学下一课，或点🧠智能复习巩固记忆。</p>";
  }
}

function buildPracticeItem(jobId, idx, it, lang, topic) {
  var box = document.createElement("div");
  box.className = "lab";
  var h = document.createElement("b");
  h.textContent = "练习" + (idx + 1) + "：" + (it.title || "");
  box.appendChild(h);
  var task = document.createElement("pre");
  task.className = "result";
  task.style.whiteSpace = "pre-wrap";
  task.textContent = it.task || "";
  box.appendChild(task);
  var id = "prac-" + jobId + "-" + idx;
  var ta = document.createElement("textarea");
  ta.id = id;
  ta.rows = Math.min(16, Math.max(5, String(it.starter || "").split(NL).length));
  ta.spellcheck = false;
  ta.style.fontFamily = "Consolas,Monaco,Courier New,monospace";
  ta.style.fontSize = "13px";
  ta.style.width = "100%";
  ta.style.whiteSpace = "pre";
  ta.style.tabSize = "4";
  ta.value = it.starter || "";
  attachTabKey(ta);
  box.appendChild(ta);
  var bar = document.createElement("div");
  bar.className = "row";
  var btn = document.createElement("button");
  btn.className = "go";
  btn.textContent = "▶ 运行判题";
  btn.onclick = function () { judgePracticeItem(jobId, idx, it, id); };
  bar.appendChild(btn);
  var st = document.createElement("span");
  st.className = "stat";
  st.id = id + "-st";
  bar.appendChild(st);
  box.appendChild(bar);
  var out = document.createElement("pre");
  out.id = id + "-out";
  out.className = "result";
  out.style.display = "none";
  box.appendChild(out);
  // 停止输入 1.2 秒后自动保存，用户不用管
  ta.addEventListener("input", function () {
    var st = _pracResults[jobId];
    if (!st) return;
    if (!st.items[idx]) st.items[idx] = { code: "", passed: false, tries: 0 };
    st.items[idx].code = ta.value;
    scheduleDraftSave(st);
  });
  return box;
}

// 判题结果里若带"需要安装 X / 暂不支持"的提示，用醒目样式呈现，
// 避免用户把环境问题误当成自己代码写错了。
function showRuntimeHint(el, msg) {
  if (!el || !msg) return;
  el.innerHTML = "";
  var box = document.createElement("div");
  box.style.cssText = "background:#fdf3e3;border:1px solid #f5e2c4;color:#8a6a12;" +
    "border-radius:10px;padding:10px 14px;font-size:13px;line-height:1.6;";
  box.textContent = "\u26a0 " + msg;
  el.appendChild(box);
  el.style.display = "";
}

async function judgePracticeItem(jobId, idx, it, taId) {
  var ta = document.getElementById(taId);
  var out = document.getElementById(taId + "-out");
  var st = document.getElementById(taId + "-st");
  if (!ta || !out || !st) return;
  st.innerHTML = "<span class=\"st-running\">运行中…</span>";
  out.style.display = "none";
  var state = _pracResults[jobId] || {};
  try {
    var resp = await fetch("/api/practice/judge", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: ta.value, expects: it.expects || [] })
    });
    var r = await resp.json();
    // 环境问题（缺运行时/语言不支持）用醒目提示，不混进普通输出，
    // 免得用户把"没装 Node"误当成自己代码写错了。
    if (r.error && /需要|暂不支持|尚未支持/.test(r.error)) {
      showRuntimeHint(out, r.error);
      st.innerHTML = "<span class=\"bad\">✗ 环境未就绪</span>";
      return;
    }
    out.textContent = (r.output || r.error || "") || "(无输出)";
    out.style.display = "";
    // 记到作答状态里：通过与否、尝试次数、当前代码
    if (!state.items[idx]) state.items[idx] = { code: "", passed: false, tries: 0 };
    state.items[idx].tries = (state.items[idx].tries || 0) + 1;
    state.items[idx].code = ta.value;
    state.items[idx].passed = !!r.ok;
    if (r.ok) {
      st.innerHTML = "<span class=\"st-done\">✓ 通过</span>";
      _pracResults[jobId].passed[idx] = true;
    } else {
      st.innerHTML = "<span class=\"bad\">✗ 未通过，已记入薄弱点</span>";
      _pracResults[jobId].passed[idx] = false;
    }
    // 立刻落盘，不等防抖——判题结果是用户最想保住的进度
    saveDraft(state);
    fetch("/api/practice/record", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lang: state.lang, topic: state.topic,
        title: it.title || "", passed: !!r.ok })
    });
    var all = state.total, ok = 0;
    for (var k2 in state.passed) if (state.passed[k2]) ok++;
    var banner = document.getElementById("prac-banner-" + jobId);
    if (banner && ok === all) {
      banner.innerHTML = "<p class=\"stat\">🎉 本组全部通过！可以学下一课，或点🧠智能复习巩固记忆。</p>";
      var tip = document.getElementById("prac-draft-" + jobId);
      if (tip) tip.textContent = "· 进度已保存（" + all + "/" + all + " 全部完成）";
    } else {
      var tip2 = document.getElementById("prac-draft-" + jobId);
      if (tip2) tip2.textContent = "· 进度已保存（" + ok + "/" + all + "），下次可接着做";
    }
  } catch (err) {
    out.textContent = "判题请求失败: " + err;
    out.style.display = "";
    st.innerHTML = "<span class=\"bad\">✗ 请求失败</span>";
  }
}
