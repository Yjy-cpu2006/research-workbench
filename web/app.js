(function(){
  // 流水线进度：服务端 state.json 为主，localStorage 为静态预览兜底（2026-12-03 上云）
  // 2027-01-01 v3：阶段表改由 GET /api/workflow 下发（下面的 STAGES 仅作 file:// 兜底），
  // 每阶段可记「证据/备注」，门禁是否满足由后端按前置阶段计算。
  var isFile = location.protocol === 'file:';
  var STAGES = [
    {id:'s1', name:'1 定问题', note:'可证伪、挂 project'},
    {id:'s2', name:'2 定检索式', note:'可复查'},
    {id:'s3', name:'3 筛选文献', note:'用评分卡'},
    {id:'s4', name:'4 精读成卡', note:'文件名 = citekey'},
    {id:'x1', name:'X ① 真问题', note:'卡在哪一步', xray:true},
    {id:'x2', name:'X ② 隐含前提', note:'c 类穷举', xray:true},
    {id:'x3', name:'X ③ 创新点层级', note:'A/B/C + 文献号', xray:true},
    {id:'x4', name:'X ④ 结论-证据', note:'D1~D4 映射', xray:true},
    {id:'x5', name:'X ⑤ 失效场景', note:'指到图表号', xray:true},
    {id:'x6', name:'X ⑥ 审稿质疑', note:'主质疑 ≤3', xray:true},
    {id:'x7', name:'X ⑦ 后续方向', note:'有 MVP 才算', xray:true},
    {id:'x8', name:'X ⑧ 迁移课题', note:'说清不能迁移', xray:true},
    {id:'g5', name:'5 GATE 写前', note:'门禁 A', gate:true},
    {id:'s6', name:'6 搭提纲', note:'论点—证据映射'},
    {id:'s7', name:'7 写初稿', note:'不覆盖旧稿'},
    {id:'g8', name:'8 GATE 成文', note:'门禁 B + C', gate:true},
    {id:'s9', name:'9 审稿修订', note:'门禁 D + 重跑 B/C'},
    {id:'s10', name:'10 定稿归档', note:'图号/引用/备份'}
  ];
  var STAGE_KEY = 'workbench-pipeline-stage';
  var stageDone = {};
  var stageNotes = {};
  var gateState = [];
  var hardGates = false;

  // ── 统一交互：自定义弹窗与 toast，替代原生 alert / confirm / prompt ──
  var dialogEl = null;
  function ensureDialog(){
    if (dialogEl) return dialogEl;
    dialogEl = document.createElement('dialog');
    dialogEl.className = 'ui-dialog';
    document.body.appendChild(dialogEl);
    return dialogEl;
  }
  function uiDialog(opts){
    return new Promise(function(resolve){
      var d = ensureDialog();
      if (typeof d.showModal !== 'function'){
        // 极旧浏览器退路：退回原生对话框
        if (opts.prompt) resolve(window.prompt(opts.title, opts.value || ''));
        else resolve(window.confirm(opts.title + '\n' + (opts.message || '')));
        return;
      }
      d.innerHTML = '';
      var form = document.createElement('form');
      form.method = 'dialog';
      var h = document.createElement('h3');
      h.textContent = opts.title || '';
      form.appendChild(h);
      if (opts.message){
        var p = document.createElement('p');
        p.className = 'dmsg';
        p.textContent = opts.message;
        form.appendChild(p);
      }
      var input = null;
      if (opts.prompt){
        input = document.createElement('input');
        input.type = 'text';
        input.maxLength = 40;
        input.value = opts.value || '';
        input.setAttribute('aria-label', opts.title || '');
        form.appendChild(input);
      }
      var acts = document.createElement('div');
      acts.className = 'dacts';
      var cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.textContent = opts.cancelText || '取消';
      var ok = document.createElement('button');
      ok.type = 'submit';
      ok.className = 'primary' + (opts.danger ? ' danger' : '');
      ok.textContent = opts.okText || '确定';
      acts.appendChild(cancel);
      acts.appendChild(ok);
      form.appendChild(acts);
      d.appendChild(form);
      var settled = false;
      function done(v){
        if (settled) return;
        settled = true;
        try { d.close(); } catch(e){}
        resolve(v);
      }
      cancel.addEventListener('click', function(){ done(opts.prompt ? null : false); });
      form.addEventListener('submit', function(ev){
        ev.preventDefault();
        done(opts.prompt ? (input.value.trim() || null) : true);
      });
      d.oncancel = function(ev){ ev.preventDefault(); done(opts.prompt ? null : false); };
      d.showModal();
      if (input){ input.focus(); input.select(); } else { ok.focus(); }
    });
  }
  function uiConfirm(title, message, okText, danger){
    return uiDialog({title:title, message:message, okText:okText || '确定', danger:!!danger});
  }
  function uiPrompt(title, message, value){
    return uiDialog({title:title, message:message, prompt:true, value:value || '', okText:'确定'});
  }
  function uiToast(msg, kind){
    var wrap = document.getElementById('toastWrap');
    if (!wrap){
      wrap = document.createElement('div');
      wrap.id = 'toastWrap';
      wrap.className = 'toast-wrap';
      wrap.setAttribute('aria-live', 'polite');
      document.body.appendChild(wrap);
    }
    var t = document.createElement('div');
    t.className = 'toast' + (kind ? ' ' + kind : '');
    t.textContent = String(msg == null ? '' : msg);
    wrap.appendChild(t);
    setTimeout(function(){ if (t.parentNode) t.parentNode.removeChild(t); }, kind === 'err' ? 6000 : 3500);
  }
  function showOffline(on){
    var el = document.getElementById('offlineBar');
    if (el) el.hidden = !on;
  }

  function stageLocal(){
    try{ return JSON.parse(localStorage.getItem(STAGE_KEY) || '{}'); }catch(e){ return {}; }
  }
  function stageLocalSet(done){
    try{ localStorage.setItem(STAGE_KEY, JSON.stringify(done)); }catch(e){}
  }
  function applyWorkflow(wf){
    if (!wf || !Array.isArray(wf.stages) || !wf.stages.length) return;
    hardGates = !!wf.hard_gates;
    STAGES = wf.stages.map(function(s){
      return {id:s.id, name:s.name, note:s.note || '', gate:!!s.gate, xray:s.group === 'xray'};
    });
    renderStages();
  }
  function gateFor(id){
    for (var i = 0; i < gateState.length; i++){
      if (gateState[i].id === id) return gateState[i];
    }
    return null;
  }
  function renderStages(){
    var box = document.getElementById('stageList');
    if (!box) return;
    box.innerHTML = '';
    STAGES.forEach(function(s){
      var wrap = document.createElement('div');
      wrap.className = 'stage' + (s.gate ? ' gate' : '') + (s.xray ? ' xray' : '') + (stageDone[s.id] ? ' done' : '');
      wrap.setAttribute('data-stage-box', s.id);
      var head = document.createElement('label');
      head.className = 'head';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = !!stageDone[s.id];
      cb.setAttribute('data-stage', s.id);
      var txt = document.createElement('span');
      txt.appendChild(document.createElement('b')).textContent = s.name;
      txt.appendChild(document.createElement('small')).textContent = s.note || '';
      head.appendChild(cb);
      head.appendChild(txt);
      wrap.appendChild(head);
      var note = stageNotes[s.id] || '';
      var nb = document.createElement('button');
      nb.type = 'button';
      nb.className = 'notebtn' + (note ? ' has' : '');
      nb.setAttribute('data-note-for', s.id);
      nb.title = note ? '编辑本阶段证据/备注' : '为本阶段记一条证据或备注';
      nb.textContent = note ? '备注✓' : '备注';
      wrap.appendChild(nb);
      if (note){
        var nd = document.createElement('div');
        nd.className = 'stagenote';
        nd.setAttribute('data-note-view', s.id);
        nd.textContent = note;
        wrap.appendChild(nd);
      }
      if (s.gate){
        var g = gateFor(s.id);
        if (g){
          var gh = document.createElement('div');
          gh.className = 'gatehint' + (g.ready ? ' ok' : '');
          gh.textContent = g.ready ? '门禁已满足：前置阶段全部完成'
            : (hardGates ? '硬门禁未满足（开启后不可勾选）：还差 '
                         : '门禁未满足：还差 ')
              + ((g.missing_names && g.missing_names.length) ? g.missing_names.join('、') : (g.missing || []).join('、'));
          wrap.appendChild(gh);
        }
      }
      box.appendChild(wrap);
    });
    var n = STAGES.filter(function(s){ return stageDone[s.id]; }).length;
    document.getElementById('stageCount').textContent = '已完成 ' + n + ' / ' + STAGES.length;
  }
  function syncMark(ts){
    var el = document.getElementById('stageSync');
    if (!el || !ts) return;
    var d = new Date(ts * 1000);
    function p(n){ return (n < 10 ? '0' : '') + n; }
    el.textContent = '已同步 ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }
  var currentProject = '';
  var projectList = [];
  function applyPipeline(res){
    if (!res) return;
    projectList = (res.projects || []).slice();
    currentProject = res.project || '';
    if (!projectList.length) projectList = [currentProject || '默认'];
    var sel = document.getElementById('projectSel');
    if (sel){
      sel.innerHTML = '';
      projectList.forEach(function(p){
        var o = document.createElement('option');
        o.value = p;
        o.textContent = p;
        sel.appendChild(o);
      });
      sel.value = currentProject || projectList[0];
    }
    stageDone = (res.stages && typeof res.stages === 'object') ? res.stages : {};
    stageNotes = (res.notes && typeof res.notes === 'object') ? res.notes : {};
    gateState = (res.gates && typeof res.gates === 'object') ? res.gates : [];
    stageLocalSet(stageDone);
    renderStages();
    syncMark(res.saved_at);
  }
  function loadPipeline(project){
    return fetch('/api/pipeline' + (project ? '?project=' + encodeURIComponent(project) : ''))
      .then(function(r){ return r.json(); })
      .then(function(res){
        if (res && !res.error) applyPipeline(res);
        else if (res && res.error) uiToast(res.error, 'err');
      })
      .catch(function(){});
  }
  function saveStages(done){
    stageLocalSet(done);
    if (isFile) return;
    fetch('/api/pipeline', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({stages: done, notes: stageNotes, project: currentProject})})
      .then(function(r){ return r.json(); })
      .then(function(res){
        if (res && res.ok){
          currentProject = res.project || currentProject;
          if (res.gates){ gateState = res.gates; renderStages(); }
          syncMark(res.saved_at);
        } else {
          uiToast((res && res.error) || '保存失败', 'err');
        }
      })
      .catch(function(){ uiToast('保存失败：本机服务未响应', 'err'); });
  }
  function openNoteEditor(id){
    var box = document.querySelector('[data-stage-box="' + id + '"]');
    if (!box || box.querySelector('.noteedit')) return;
    var old = box.querySelector('.stagenote');
    if (old) old.style.display = 'none';
    var ta = document.createElement('textarea');
    ta.className = 'noteedit';
    ta.maxLength = 1000;
    ta.placeholder = '本阶段的证据 / 备注（≤1000 字；失焦保存，Esc 取消）';
    ta.value = stageNotes[id] || '';
    box.appendChild(ta);
    ta.focus();
    var closed = false;
    function closeEditor(){
      ta.remove();
      if (old) old.style.display = '';
    }
    ta.addEventListener('blur', function(){
      if (closed) return;
      closed = true;
      var val = ta.value.trim();
      if (val === (stageNotes[id] || '')){ closeEditor(); return; }
      if (val) stageNotes[id] = val; else delete stageNotes[id];
      renderStages();
      saveStages(stageDone);
    });
    ta.addEventListener('keydown', function(e){
      if (e.key === 'Escape'){ closed = true; closeEditor(); }
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ ta.blur(); }
    });
  }
  document.addEventListener('click', function(ev){
    var nb = ev.target.closest && ev.target.closest('[data-note-for]');
    if (!nb) return;
    ev.preventDefault();
    openNoteEditor(nb.getAttribute('data-note-for'));
  });
  document.addEventListener('change', function(ev){
    var cb = ev.target;
    if (!cb.hasAttribute || !cb.hasAttribute('data-stage')) return;
    var done = {};
    STAGES.forEach(function(s){ done[s.id] = !!stageDone[s.id]; });
    done[cb.getAttribute('data-stage')] = cb.checked;
    stageDone = done;
    saveStages(done);
    renderStages();
  });
  var resetBtn = document.getElementById('stageReset');
  if (resetBtn) resetBtn.addEventListener('click', function(){
    uiConfirm('清空当前课题进度',
      '确认清空课题「' + (currentProject || '默认') + '」的 10 阶段 + 8 问勾选与备注？\n服务端与本机记录都会清空，其它课题不受影响。',
      '清空', true).then(function(ok){
      if (!ok) return;
      stageDone = {};
      stageNotes = {};
      saveStages({});
      renderStages();
    });
  });
  renderStages();
  // 服务端为主：读取当前课题；没有服务端状态时把本地勾选推送上云
  if (!isFile){
    loadPipeline();
    var projSel = document.getElementById('projectSel');
    if (projSel) projSel.addEventListener('change', function(){
      loadPipeline(projSel.value);
    });
    var projNew = document.getElementById('projectNew');
    if (projNew) projNew.addEventListener('click', function(){
      uiPrompt('新建课题', '课题名（与 Obsidian 的 project 字段一致，例如 radar）', '').then(function(name){
        if (!name) return;
        fetch('/api/pipeline', {method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({project: name, stages: {}})})
          .then(function(r){ return r.json(); })
          .then(function(res){
            if (res && res.ok){ currentProject = res.project; loadPipeline(res.project); }
            else uiToast((res && res.error) || '新建失败', 'err');
          }).catch(function(){ uiToast('新建失败：本机服务未响应', 'err'); });
      });
    });
    var projRename = document.getElementById('projectRename');
    if (projRename) projRename.addEventListener('click', function(){
      if (!currentProject) return;
      uiPrompt('重命名课题', '新名称（1–40 字，与 Obsidian 的 project 字段保持一致）', currentProject).then(function(name){
        if (!name || name === currentProject) return;
        opsPost({action:'rename_project', project: currentProject, new_name: name}, function(res){
          uiToast('已重命名为「' + res.project + '」', 'ok');
          loadPipeline(res.project);
        });
      });
    });
    var projDel = document.getElementById('projectDelete');
    if (projDel) projDel.addEventListener('click', function(){
      if (!currentProject) return;
      uiConfirm('删除课题', '将删除课题「' + currentProject + '」的进度与备注。\n删除前自动备份 state.json；至少保留一个课题。', '删除', true).then(function(ok){
        if (!ok) return;
        opsPost({action:'delete_project', project: currentProject}, function(res){
          uiToast('已删除「' + res.project + '」', 'ok');
          loadPipeline(res.current);
        });
      });
    });
    // 首次没有服务端记录时，把浏览器本地勾选迁到当前课题
    fetch('/api/pipeline').then(function(r){ return r.json(); }).then(function(res){
      if (res && !res.error && (!res.stages || !Object.keys(res.stages).length)){
        var local = stageLocal();
        if (Object.keys(local).length){ stageDone = local; saveStages(local); }
      }
    }).catch(function(){});
  }
  // 导航高亮：滚动到哪个区块，顶部对应锚点加 .active
  var navLinks = Array.prototype.slice.call(document.querySelectorAll('nav a[href^="#"]'));
  if ('IntersectionObserver' in window && navLinks.length){
    var linkById = {};
    navLinks.forEach(function(a){
      var id = a.getAttribute('href').slice(1);
      if (document.getElementById(id)) linkById[id] = a;
    });
    var io = new IntersectionObserver(function(entries){
      entries.forEach(function(en){
        if (!en.isIntersecting) return;
        navLinks.forEach(function(a){ a.classList.remove('active'); });
        var a = linkById[en.target.id];
        if (a) a.classList.add('active');
      });
    }, {rootMargin: '-15% 0px -75% 0px'});
    Object.keys(linkById).forEach(function(id){ io.observe(document.getElementById(id)); });
  }
  var badge = document.querySelector('#serviceBadge span');
  var notice = document.getElementById('fileNotice');
  var toolMap = {};
  if (isFile) {
    notice.hidden = false;
    badge.textContent = '静态预览模式';
    document.getElementById('recheck').disabled = true;
    document.getElementById('searchBar').hidden = true;
    var projBar = document.querySelector('.projbar');
    if (projBar) projBar.hidden = true;
    document.querySelectorAll('[data-grid]').forEach(function(g){
      g.textContent = '启动本地服务后在此显示工具卡片。';
    });
    document.getElementById('compassLead').textContent =
      '技能选型罗盘由本地服务从 config.json 读取，启动服务后显示。';
    return;
  }

  function make(tag, cls, text){
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function actionLabel(t){
    if (t.id === 'local-workbench') return '启动服务';
    if (t.id === 'inklet') return '运行示例';
    if (t.kind === 'url') return '打开网页';
    if (t.kind === 'folder') return '打开目录';
    if (t.kind === 'file') return '打开';
    if (t.kind === 'python_script') return '运行';
    return '启动';
  }
  function renderTools(data){
    data.tools.forEach(function(t){
      toolMap[t.id] = t;
      var grid = document.querySelector('[data-grid="' + t.stage + '"]');
      if (!grid) return;
      var card = make('div','card');
      var top = make('div','top');
      top.appendChild(make('h3','',t.name));
      var st = make('span','status','—');
      st.setAttribute('data-status-for', t.id);
      top.appendChild(st);
      card.appendChild(top);
      card.appendChild(make('div','desc',t.desc));
      card.appendChild(make('div','path',t.path));
      var acts = make('div','actions');
      var btn = make('button','primary',actionLabel(t));
      btn.setAttribute('data-id', t.id);
      var cp = make('button','','复制路径');
      cp.setAttribute('data-copy', t.path);
      acts.appendChild(btn); acts.appendChild(cp);
      card.appendChild(acts);
      grid.appendChild(card);
    });
  }
  // 2026-12-04 技能选型罗盘：六类对照 + 验收三问，全部来自 config.json
  function renderCompass(comp){
    if (!comp) return;
    var grid = document.getElementById('compassGrid');
    grid.innerHTML = '';
    (comp.categories || []).forEach(function(c){
      var it = make('div','citem');
      var head = make('div','chead');
      head.appendChild(make('span','cno',c.no));
      head.appendChild(make('h3','',c.name));
      it.appendChild(head);
      it.appendChild(make('div','cart','文章对应：' + (c.article || '')));
      var dl = make('dl','');
      [['卡在哪', c.stuck], ['本机已有', c.local], ['交付物', c.deliver]].forEach(function(pair){
        dl.appendChild(make('dt','',pair[0]));
        dl.appendChild(make('dd','',pair[1] || ''));
      });
      it.appendChild(dl);
      it.appendChild(make('div','cjudge','判据 · ' + (c.judge || '')));
      grid.appendChild(it);
    });
    var ol = document.getElementById('acceptList');
    ol.innerHTML = '';
    (comp.acceptance || []).forEach(function(a){ ol.appendChild(make('li','',a)); });
    document.getElementById('acceptNote').textContent = comp.acceptance_note || '';
    document.getElementById('crossHost').textContent = '跨宿主提醒 · ' + (comp.cross_host || '');
    document.getElementById('compassLead').textContent = comp.principle || '';
  }
  function applyHealth(data){
    var okCount = 0;
    data.tools.forEach(function(t){
      var el = document.querySelector('[data-status-for="' + t.id + '"]');
      if (!el) return;
      if (t.running){
        el.textContent = '● 运行中';
        el.className = 'status run';
      } else {
        el.textContent = t.ok ? '✓ 就绪' : '✗ 缺失';
        el.className = 'status ' + (t.ok ? 'ok' : 'miss');
      }
      if (t.ok) okCount++;
    });
    badge.textContent = '本地服务在线 · ' + okCount + '/' + data.tools.length + ' 就绪';
  }
  // 2026-12-06 今日概况：/api/dashboard 只读聚合雷达、记忆库、技能索引、磁盘
  function fmtClock(ts){
    if (!ts) return '—';
    // 雷达的 updated_at 是 ISO 字符串（2027-01-01T08:13:22），旧版按秒乘 1000 会显示 NaM-NaN；
    // 这里数字仍按秒时间戳处理，字符串交给 Date 解析，非法值回退为 —
    var d = (typeof ts === 'number') ? new Date(ts * 1000) : new Date(ts);
    if (isNaN(d.getTime())) return '—';
    function p(n){ return (n < 10 ? '0' : '') + n; }
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }
  function fmtGB(n){
    if (typeof n !== 'number') return '—';
    return (n / 1073741824).toFixed(1) + ' GB';
  }
  function chip(k, v, extra){
    var c = make('span','chip');
    c.appendChild(make('span','k', k));
    c.appendChild(make('b','', v));
    if (extra) c.appendChild(extra);
    return c;
  }
  function renderPicks(picks, date){
    var box = document.getElementById('picksBox');
    if (!box) return;
    box.innerHTML = '';
    if (!picks || !picks.length){ box.hidden = true; return; }
    box.appendChild(make('h4','','建议先精读 · 雷达 ' + (date || '') +
      ' 批（摘要级抽取，未核全文）'));
    picks.forEach(function(p){
      var row = make('div','pick');
      var a = document.createElement('a');
      a.href = p.url || '#';
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = p.title || '(无标题)';
      row.appendChild(a);
      row.appendChild(make('div','claim','最强断言：' + (p.claim || '-')));
      row.appendChild(make('div','nums','量化证据：' + (p.numbers || '无数字')));
      box.appendChild(row);
    });
    box.hidden = false;
  }
  function renderDashboard(d){
    var bar = document.getElementById('todayBar');
    if (!bar || !d || d.error) return;    bar.innerHTML = '';
    bar.appendChild(make('span','tlabel','今日概况'));
    var r = d.radar;
    if (r){
      var btn = document.createElement('button');
      btn.textContent = '看摘要';
      btn.setAttribute('data-id','radar-digest');
      var cRadar = chip('雷达今日', '+' + (r.today_new || 0) + ' 篇', btn);
      if (r.digest && r.digest.date){
        cRadar.title = '最近一次 ' + r.digest.date + ' ' + (r.digest.run_at || '') +
          '，新增 ' + (r.digest.new_count == null ? '?' : r.digest.new_count) +
          ' 篇；累计去重 ' + r.seen_total + ' 条';
      }
      bar.appendChild(cRadar);
      if (r.updated_at) bar.appendChild(chip('雷达最后运行', fmtClock(r.updated_at)));
    }
    // 2026-12-06：WorkBuddy 定时任务状态（每日 12:00 由任务计划程序唤起 daily_watch.py）
    var w = d.daily_watch;
    if (w){
      var cW = chip('定时巡检', w.summary || (w.health && w.health.status) || '—');
      cW.title = '运行时间 ' + (w.run_at || '?') +
        '；健康 ' + (w.health && w.health.summary ? w.health.summary : '?') +
        '；检索 ' + (w.search ? w.search.status : '?');
      bar.appendChild(cW);
    }
    if (d.memory) bar.appendChild(chip('记忆库', (d.memory.records || 0) + ' 条记录'));
    if (d.skills) bar.appendChild(chip('技能索引', (d.skills.count == null ? '—' : d.skills.count) + ' 项'));
    if (d.disk){
      var cDisk = chip('D 盘剩余', fmtGB(d.disk.free));
      cDisk.title = '已用 ' + fmtGB(d.disk.used) + ' / 共 ' + fmtGB(d.disk.total);
      if (d.disk.total && d.disk.free / d.disk.total < 0.12) cDisk.className = 'chip warn';
      bar.appendChild(cDisk);
    }
    bar.hidden = false;
    renderPicks((r && r.digest && r.digest.picks) || [],
                (r && r.digest) ? r.digest.date : '');
  }
  function loadDashboard(){
    fetch('/api/dashboard').then(function(r){ return r.json(); })
      .then(renderDashboard).catch(function(){});
  }
  function remember(id){    try{
      var arr = JSON.parse(localStorage.getItem('workbench-recent') || '[]');
      arr = [id].concat(arr.filter(function(x){return x !== id;})).slice(0,3);
      localStorage.setItem('workbench-recent', JSON.stringify(arr));
      renderRecent();
    }catch(e){}
  }
  function renderRecent(){
    var bar = document.getElementById('recentBar');
    var ids = [];
    try{ ids = JSON.parse(localStorage.getItem('workbench-recent') || '[]'); }catch(e){}
    bar.innerHTML = '';
    if (!ids.length){ bar.hidden = true; return; }
    bar.hidden = false;
    bar.appendChild(make('b','','最近使用'));
    ids.forEach(function(id){
      var t = toolMap[id];
      var b = make('button','',t ? t.name : id);
      b.setAttribute('data-recent-id', id);
      bar.appendChild(b);
    });
  }
  function doLaunch(id, btn){
    var old = btn ? btn.textContent : '';
    if (btn){ btn.disabled = true; btn.textContent = '启动中…'; }
    fetch('/api/launch', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({id: id})})
      .then(function(r){return r.json();})
      .then(function(res){
        if (res.ok){
          remember(id);
          if (btn) btn.textContent = res.already ? '已运行' : '已启动';
          // 2026-12-03：启动后立即刷新状态，服务类卡片马上显示「运行中」
          fetch('/api/health').then(function(r){return r.json();}).then(applyHealth).catch(function(){});
        } else {
          if (btn) btn.textContent = '失败';
          uiToast(res.error || '启动失败', 'err');
        }
        setTimeout(function(){ if(btn){btn.textContent=old;btn.disabled=false;} }, 1600);
      })
      .catch(function(e){ if(btn){btn.textContent='失败';btn.disabled=false;} uiToast(String(e), 'err'); });
  }
  document.addEventListener('click', function(ev){
    var b = ev.target.closest('button');
    if (!b) return;
    if (b.hasAttribute('data-id')) doLaunch(b.getAttribute('data-id'), b);
    else if (b.hasAttribute('data-recent-id')) doLaunch(b.getAttribute('data-recent-id'), b);
    else if (b.hasAttribute('data-copy')){
      var p = b.getAttribute('data-copy');
      if (navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(p).then(function(){
          var old=b.textContent; b.textContent='已复制';
          setTimeout(function(){b.textContent=old;},1200);
        });
      } else uiToast(p, '');
    }
  });
  document.getElementById('recheck').addEventListener('click', function(){
    fetch('/api/health').then(function(r){return r.json();}).then(applyHealth)
      .catch(function(){ badge.textContent = '服务未响应'; });
  });
  // 2026-12-03（借鉴 gethomepage）：服务状态每 15 秒自动刷新
  setInterval(function(){
    fetch('/api/health').then(function(r){return r.json();}).then(applyHealth).catch(function(){});
  }, 15000);

  // 2026-12-03（借鉴 gethomepage quick search）：工具快速过滤，/ 聚焦
  var searchInput = document.getElementById('toolSearch');
  var searchHint = document.getElementById('searchHint');
  /* 2026-12-25 运行指挥台：渲染函数之间严禁互调，统一由 renderOps 调度 */
  var opsData = null;
  function opsEsc(s){
    return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }
  function renderOpsToday(d){
    var box = document.getElementById('opsToday');
    var upd = document.getElementById('opsUpdated');
    upd.textContent = d && d.generated_at ? '· ' + d.generated_at : '';
    var items = (d && d.today) || [];
    if (!items.length){ box.innerHTML = '<div class="empty">暂无待办数据。</div>'; return; }
    box.innerHTML = items.map(function(it){
      var btn = it.action
        ? '<button data-ops-action="'+opsEsc(it.action)+'" data-ops-title="'+opsEsc(it.title)+'">'+opsEsc(it.action_label || '处理')+'</button>'
        : '';
      return '<div class="ops-item '+opsEsc(it.severity || 'info')+'">'
        + '<div class="ot">'+opsEsc(it.title)+'</div>'
        + '<div class="od">'+opsEsc(it.detail)+'</div>'
        + '<div class="of"><span class="owhen">'+(it.overdue ? '逾期 · ' : '')+opsEsc(it.since || '')+'</span>'+btn+'</div></div>';
    }).join('');
  }
  function renderTelemetry(d){
    var box = document.getElementById('telemetryBox');
    var t = (d && d.telemetry) || {};
    var hist = t.history || [];
    var base = t.baseline || {};
    var last = hist[hist.length - 1] || {};
    var denom = (last.pdf_ok || 0) + (last.pdf_fail || 0);
    var rate = denom > 0 ? Math.round(100 * (last.pdf_ok || 0) / denom) : null;
    var hf = t.health_full || {}, hq = t.health_quick || {};
    var down = (hf.down || []).concat(hf.degraded || []);
    var warns = last.regression_warnings || [];
    var evHist = t.eval_history || [], eb = t.eval_baseline || {};
    var evLast = evHist[evHist.length - 1] || {}, evZ = evLast.zotero || {};
    var kpis = [
      ['最近采集耗时', last.total_duration_s ? (last.total_duration_s / 60).toFixed(1) + ' min' : '—', 'run_id ' + (last.run_id || '尚无记录')],
      ['7 次采集中位数', base.duration_s ? (base.duration_s / 60).toFixed(1) + ' min' : '—', '样本 ' + (base.count || 0) + ' 次'],
      ['最近 PDF 成功率', rate == null ? '—' : rate + '%', (last.pdf_ok || 0) + ' 成功 / ' + (last.pdf_fail || 0) + ' 失败'],
      ['最近隔离', last.quarantined == null ? '—' : last.quarantined, '基线中位数 ' + (base.quarantined == null ? '—' : base.quarantined)],
      ['评估入库耗时', evLast.duration_s ? (evLast.duration_s / 60).toFixed(1) + ' min' : '—', '7 轮中位数 ' + (eb.duration_s ? (eb.duration_s / 60).toFixed(1) + ' min' : '—')],
      ['Zotero 真实新增', evZ.imported == null ? '—' : evZ.imported, '已在库 ' + (evZ.exists || 0) + ' / 失败 ' + (evZ.failed || 0)],
      ['全量体检', down.length ? down.length + ' 项异常' : '全部正常', hf.checked_at || '尚无记录'],
      ['域名冷却 / OA 记忆', Object.keys(t.domain_cooldown || {}).length + ' / ' + (t.oa_hits_count || 0), '冷却与命中记忆条目']
    ];
    var dl0 = (d && d.assets && d.assets.data_layer) || {};
    if (dl0.filter_stats && dl0.filter_stats.raw != null){
      kpis.splice(1, 0, ['最近检索 → 入库',
        (dl0.filter_stats.raw || 0) + ' → ' + ((dl0.outcome && dl0.outcome.fresh) || 0),
        'run_id ' + ((dl0.meta_run && dl0.meta_run.run_id) || '—')]);
    }
    var html = '<div class="kpi-row">' + kpis.map(function(k){
      return '<div class="kpi-box"><div class="kn">'+opsEsc(k[1])+'</div><div class="kl">'+opsEsc(k[0])+' · '+opsEsc(k[2])+'</div></div>';
    }).join('') + '</div>';
    if (hist.length){
      var w = 620, pad = 30, bw = Math.max(8, Math.floor((w - pad * 2) / hist.length) - 5);
      var maxMin = Math.max.apply(null, hist.map(function(x){ return (x.total_duration_s || 0) / 60; }).concat([1]));
      var bars = hist.map(function(x, i){
        var v = (x.total_duration_s || 0) / 60;
        var bh = Math.max(2, Math.round(v / maxMin * 92));
        var x0 = pad + i * (bw + 5), y0 = 118 - bh;
        return '<rect x="'+x0+'" y="'+y0+'" width="'+bw+'" height="'+bh+'" rx="3" fill="var(--accent)" opacity="0.82">'
          + '<title>'+opsEsc(x.run_id || x.base_date || '')+'：'+v.toFixed(1)+' min</title></rect>';
      }).join('');
      var medLine = base.duration_s
        ? '<line x1="'+pad+'" y1="'+(118 - Math.round(base.duration_s / 60 / maxMin * 92))+'" x2="'+(w - 10)+'" y2="'+(118 - Math.round(base.duration_s / 60 / maxMin * 92))+'" stroke="var(--warn)" stroke-width="1" stroke-dasharray="4 3"/><text x="'+(w - 10)+'" y="13" text-anchor="end" font-size="11" fill="var(--warn)">7 次中位数</text>'
        : '';
      html += '<div class="telemetry-panel"><h3>采集耗时趋势（分钟，右端为最近一次）</h3>'
        + '<svg viewBox="0 0 '+w+' 140" role="img" aria-label="采集耗时趋势">'
        + '<line x1="'+pad+'" y1="118" x2="'+(w - 10)+'" y2="118" stroke="var(--line)" stroke-width="1"/>'
        + medLine + bars
        + '<text x="'+pad+'" y="135" font-size="11" fill="var(--muted)">'+opsEsc(hist[0].base_date || hist[0].run_id || '')+'</text>'
        + '<text x="'+(w - 10)+'" y="135" text-anchor="end" font-size="11" fill="var(--muted)">'+opsEsc(last.base_date || last.run_id || '')+'</text>'
        + '</svg></div>';
    } else {
      html += '<div class="telemetry-panel"><div class="empty">尚无采集遥测记录（harvest_metrics.json 尚未生成）。</div></div>';
    }
    if (warns.length){
      html += '<div class="telemetry-panel"><h3>回归预警</h3>' + warns.map(function(m){
        return '<div class="qd">'+opsEsc(m)+'</div>';
      }).join('') + '</div>';
    }
    var deps = hf.status || {}, quick = hq.status || {};
    var badges = Object.keys(deps).map(function(k){
      var v = deps[k], cls = v === 'ok' ? '' : (v === 'unknown' ? ' unk' : ' bad');
      return '<span class="hbadge'+cls+'">'+opsEsc(k)+' '+opsEsc(v)+'</span>';
    }).join('');
    var qbadges = Object.keys(quick).map(function(k){
      var v = quick[k], cls = v === 'ok' ? '' : (v === 'unknown' ? ' unk' : ' bad');
      return '<span class="hbadge'+cls+'">'+opsEsc(k)+' '+opsEsc(v)+'</span>';
    }).join('');
    html += '<div class="telemetry-panel"><h3>依赖体检（全量 / 快速分文件记录）</h3>'
      + '<div class="hitem"><b>全量 7 项 · '+(hf.checked_at || '—')+'</b>'+(badges || '<span class="hbadge unk">尚无记录</span>')+'</div>'
      + '<div class="hitem" style="margin-top:8px"><b>快速 2 项 · '+(hq.checked_at || '—')+'</b>'+(qbadges || '<span class="hbadge unk">尚无记录</span>')+'</div>'
      + '</div>';
    var cd = t.domain_cooldown || {}, cdKeys = Object.keys(cd);
    if (cdKeys.length){
      html += '<div class="telemetry-panel"><h3>域名冷却（影响后续 PDF 下载）</h3>'
        + cdKeys.map(function(h){
          var v = cd[h] || {};
          return '<div class="logline">'+opsEsc(h)+' · 至 '+opsEsc(v.until || '未知')
            + ' · '+opsEsc(v.reason || '')+' · '+(v.hits || 0)+' 次</div>';
        }).join('') + '</div>';
    }
    box.innerHTML = html;
  }
  function renderQuarantine(d){
    var q = (d && d.quarantine) || {};
    var cards = q.cards || [];
    var props = q.proposals || {};
    var pkeys = Object.keys(props);
    document.getElementById('rebar').innerHTML =
      '最近卡片 <b>'+cards.length+'</b> 张 · 复核账本 <b>'+(q.review_count || 0)+'</b> 条 · 候选规则 <b>'+pkeys.length+'</b> 条'
      + (pkeys.length ? '（'+pkeys.map(function(k){ return opsEsc(k)+' ×'+props[k].count; }).join('；')+'）' : '');
    var box = document.getElementById('quarantineList');
    if (!cards.length){ box.innerHTML = '<div class="empty">隔离待核目录为空。</div>'; return; }
    box.innerHTML = cards.slice(0, 12).map(function(c){
      return '<div class="qitem">'
        + '<div class="qt">'+opsEsc(c.title)+'</div>'
        + '<div class="qm">'+opsEsc(c.kind)+' · '+opsEsc(c.mtime)+' · 建议 '+opsEsc(c.suggested_dir || '—')+'</div>'
        + (c.reason ? '<div class="qd">'+opsEsc(c.reason)+'</div>' : '')
        + '<div class="qbtns">'
        + '<button data-qa="move_back" data-card="'+opsEsc(c.id)+'">预览移回</button>'
        + '<button data-qa="keep_quarantined" data-card="'+opsEsc(c.id)+'">预览确认跑题</button>'
        + '</div></div>';
    }).join('');
  }
  function renderAssets(d){
    var box = document.getElementById('assetsBox');
    var a = (d && d.assets) || {}, inv = a.inventory || {}, pipe = a.pipeline || {};
    var stages = pipe.stages || {}, done = 0, total = 0;
    Object.keys(stages).forEach(function(k){ total++; if (stages[k]) done++; });
    var pct = total ? Math.round(100 * done / total) : 0;
    var html = '<div class="kpi-row">' + [
      ['成果清单总数', inv.total || 0, '更新于 ' + (inv.mtime || '—')],
      ['带 PDF 全文', inv.pdf || 0, '全文文本在清单单独标注'],
      ['仅元数据', inv.meta_only || 0, '同题不同 DOI ' + (inv.same_title_multi_doi || 0) + ' 组'],
      ['覆盖主题方向', inv.directions || 0, '近三年口径（2024 起）']
    ].map(function(k){
      return '<div class="kpi-box"><div class="kn">'+opsEsc(k[1])+'</div><div class="kl">'+opsEsc(k[0])+' · '+opsEsc(k[2])+'</div></div>';
    }).join('') + '</div>';
    html += '<div class="telemetry-panel"><h3>课题进度 · '+opsEsc(pipe.project || '默认')+'</h3>'
      + '<div class="prog-row"><span>已勾选 '+done+' / '+total+' 项（含门禁与 X 光检查）</span><b>'+pct+'%</b></div>'
      + '<div class="bar-track"><div class="bar-fill" style="width:'+pct+'%"></div></div>'
      + '<div class="asset-actions">'
      + '<button data-asset="reset">清空当前课题进度</button>'
      + '<button data-asset="export">导出完整 JSON 备份</button>'
      + '</div></div>';
    var bks = a.backups || [];
    html += '<div class="telemetry-panel"><h3>最近自动备份与操作审计</h3>'
      + (bks.length ? bks.map(function(b){
          return '<div class="logline">'+opsEsc(b.name)+' · '+opsEsc(b.mtime)+' · '+b.size+' B</div>';
        }).join('') : '<div class="empty">尚无备份（导入恢复或清空进度时自动生成）。</div>')
      + '</div>';
    var dl = a.data_layer || {}, sq = dl.sqlite || {}, ft = dl.filter_stats || {};
    var tbl = Object.keys(sq.tables || {}).map(function(k){
      return '<span class="hbadge">'+opsEsc(k)+' '+opsEsc(sq.tables[k])+'</span>';
    }).join(' ');
    html += '<div class="telemetry-panel"><h3>P1 数据层与可观测性 · '
      + opsEsc((dl.meta_run && dl.meta_run.run_id) || '尚无轮次') + '</h3>'
      + (dl.error ? '<div class="qd">'+opsEsc(dl.error)+'</div>' : '')
      + '<div class="hitem"><b>SQLite（只读）'+(sq.available ? ' · '+Math.round((sq.size||0)/1024)+' KB' : ' · 不可用')+'</b>'
      + (tbl || '<span class="hbadge unk">尚无表统计</span>')+'</div>';
    var chain = [
      ['原始检索', ft.raw], ['时间窗后', ft.after_window], ['去重后', ft.after_dedup],
      ['Zotero 去重后', ft.after_zotero], ['相关性后', ft.after_relevance],
      ['硬门槛后', ft.after_gate], ['最终入库', ft.after_cap]
    ].filter(function(x){ return x[1] != null; });
    if (chain.length){
      var maxC = Math.max.apply(null, chain.map(function(x){ return x[1]; }).concat([1]));
      html += '<div class="funnel-title">过滤链漏斗（最近一次全量采集）</div>'
        + chain.map(function(x){
          return '<div class="prog-row" style="margin-top:6px"><span>'+opsEsc(x[0])+'</span><b>'+x[1]+'</b></div>'
            + '<div class="bar-track"><div class="bar-fill" style="width:'+Math.round(100*x[1]/maxC)+'%"></div></div>';
        }).join('');
    }
    var src = dl.source_stat || {}, srcMax = Math.max.apply(null, Object.keys(src).map(function(k){ return src[k] || 0; }).concat([1]));
    if (Object.keys(src).length){
      html += '<div class="funnel-title">逐源命中</div>'
        + Object.keys(src).map(function(k){
          return '<div class="prog-row" style="margin-top:6px"><span>'+opsEsc(k)+'</span><b>'+src[k]+'</b></div>'
            + '<div class="bar-track"><div class="bar-fill" style="width:'+Math.round(100*(src[k]||0)/srcMax)+'%"></div></div>';
        }).join('');
    }
    var rev = dl.review || {}, lk = dl.lock || {};
    html += '<div class="logline" style="margin-top:8px">复核账本：'+(rev.total||0)+' 条（已执行 '+(rev.applied||0)+' / 去重 '+(rev.dedup||0)+'）'
      + ' · 运行锁：'+(lk.held ? '运行中（自 '+opsEsc(lk.since || '未知')+'）'
        : (lk.present ? '空闲（上次启动 '+opsEsc(lk.since || '未知')+'）' : '无'))
      + '</div></div>';
    box.innerHTML = html;
  }
  function renderOps(d){
    opsData = d;
    renderOpsToday(d);
    renderTelemetry(d);
    renderQuarantine(d);
    renderAssets(d);
  }
  function refreshOps(){
    fetch('/api/ops').then(function(r){ return r.json(); })
      .then(renderOps).catch(function(){});
  }
  function opsPost(payload, done){
    return fetch('/api/ops/action', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify(payload)})
      .then(function(r){ return r.json(); })
      .then(function(res){
        if (!res.ok){ uiToast('操作未执行：' + (res.error || '未知错误'), 'err'); return; }
        if (done) done(res);
        refreshOps();
      }).catch(function(){ uiToast('本机服务未响应', 'err'); });
  }
  function exportOps(){
    fetch('/api/ops/export').then(function(r){ return r.json(); }).then(function(d){
      var blob = new Blob([JSON.stringify(d, null, 2)], {type:'application/json;charset=utf-8'});
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'workbench_ops_' + (d.generated_at || '').slice(0, 10) + '.json';
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function(){ URL.revokeObjectURL(a.href); }, 1000);
    }).catch(function(){ uiToast('导出失败：本机服务未响应', 'err'); });
  }
  document.getElementById('opsRefresh').addEventListener('click', refreshOps);
  document.getElementById('opsExport').addEventListener('click', exportOps);
  document.getElementById('opsImportBtn').addEventListener('click', function(){
    document.getElementById('opsImportFile').click();
  });
  document.getElementById('opsImportFile').addEventListener('change', function(ev){
    var file = ev.target.files && ev.target.files[0];
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function(){
      var parsed;
      try { parsed = JSON.parse(reader.result); }
      catch (e) { uiToast('不是合法的 JSON 文件', 'err'); return; }
      var st = parsed && parsed.state;
      if (!st || !st.projects || typeof st.projects !== 'object'){
        uiToast('备份中不含课题进度（state.projects）', 'err'); return;
      }
      var names = Object.keys(st.projects);
      uiConfirm('导入恢复课题进度',
        '将恢复 ' + names.length + ' 个课题的勾选进度与备注：' + names.join('、')
        + '\n恢复前会自动备份现有 state.json。确认继续？', '恢复').then(function(ok){
        if (!ok) return;
        opsPost({action:'import_state', state:st}, function(res){
          uiToast('已恢复 ' + res.projects.length + ' 个课题；自动备份：' + (res.backup || '无可备份文件'), 'ok');
          loadPipeline();
        });
      });
    };
    reader.readAsText(file, 'utf-8');
    ev.target.value = '';
  });
  document.addEventListener('click', function(ev){
    var b = ev.target.closest('[data-ops-action]');
    if (b){
      var act = b.getAttribute('data-ops-action');
      if (act === 'flush_pending'){
        uiConfirm('补入 Zotero 失败队列',
          '将调用 daily_watch.py --flush-pending（最多 300 秒），把入库失败队列里的条目补进 Zotero。确认执行？',
          '开始补入').then(function(ok){
          if (!ok) return;
          uiToast('正在补入，请稍候…', '');
          opsPost({action:'flush_pending'}, function(res){
            uiToast('补入结束：' + (res.message || ('退出码 ' + res.rc))
              + (res.tail ? '\n' + res.tail.slice(-300) : ''), res.ok ? 'ok' : 'err');
          });
        });
      } else if (act === 'open_report'){
        uiToast('日报路径见 tasks_state/daily_watch_state.json 的 eval.report 字段', '');
        location.hash = '#telemetry';
      } else if (act === 'goto_telemetry'){
        location.hash = '#telemetry';
      } else if (act === 'goto_quarantine'){
        location.hash = '#quarantine';
      } else if (act === 'goto_assets'){
        location.hash = '#assets';
      }
      return;
    }
    var a = ev.target.closest('[data-asset]');
    if (a){
      var kind = a.getAttribute('data-asset');
      if (kind === 'export'){ exportOps(); }
      else if (kind === 'reset'){
        var proj = (opsData && opsData.assets && opsData.assets.pipeline && opsData.assets.pipeline.project) || '默认';
        uiConfirm('清空课题进度',
          '确认清空课题「' + proj + '」的全部勾选进度与备注？\n清空前会自动备份 state.json（可在下方「最近自动备份」查看）。',
          '清空', true).then(function(ok){
          if (!ok) return;
          opsPost({action:'reset_stages', project:proj}, function(res){
            uiToast('已清空「' + res.project + '」进度；自动备份：' + (res.backup || '无可备份文件'), 'ok');
            loadPipeline(proj);
          });
        });
      }
      return;
    }
    var q = ev.target.closest('[data-qa]');
    if (q){
      var dec = q.getAttribute('data-qa'), cid = q.getAttribute('data-card');
      var label = dec === 'move_back' ? '移回正式目录' : '确认跑题（保留隔离）';
      opsPost({action:'review', card_id:cid, decision:dec, apply:false}, function(res){
        var r = res.record || {};
        uiConfirm('预览：' + label,
          '标题：' + (r.title || '') + '\n建议目录：' + (r.suggested_dir || '—')
          + '\n\n确认执行并写入复核账本？', '确认执行', dec !== 'move_back').then(function(ok){
          if (!ok) return;
          opsPost({action:'review', card_id:cid, decision:dec, apply:true}, function(res2){
            uiToast('已记录：' + ((res2.record || {}).moved_to || '复核账本已追加'), 'ok');
          });
        });
      });
    }
  });

  function applyFilter(){
    var q = (searchInput.value || '').trim().toLowerCase();
    var total = 0, shown = 0;
    document.querySelectorAll('.card, .citem').forEach(function(c){ total++; });
    document.querySelectorAll('.citem').forEach(function(c){
      var hit = !q || c.textContent.toLowerCase().indexOf(q) !== -1;
      c.classList.toggle('hidden', !hit);
    });
    document.querySelectorAll('[data-grid]').forEach(function(grid){
      var any = false;
      grid.querySelectorAll('.card').forEach(function(card){
        var hit = !q || card.textContent.toLowerCase().indexOf(q) !== -1;
        card.classList.toggle('hidden', !hit);
        if (hit) any = true;
      });
      var sec = grid.closest('section');
      if (q) sec.classList.toggle('none', !any);
    });
    document.querySelectorAll('.card, .citem').forEach(function(c){
      if (!c.classList.contains('hidden')) shown++;
    });
    searchHint.hidden = !q || shown > 0;
    if (!q) document.querySelectorAll('section').forEach(function(s){ s.classList.remove('none'); });
  }
  searchInput.addEventListener('input', applyFilter);
  searchInput.addEventListener('keydown', function(ev){
    if (ev.key === 'Escape'){ searchInput.value = ''; applyFilter(); searchInput.blur(); }
  });
  document.addEventListener('keydown', function(ev){
    if (ev.key === '/' && !/input|textarea/i.test(document.activeElement.tagName)){
      ev.preventDefault(); searchInput.focus();
    }
  });
  var offlineRetry = document.getElementById('offlineRetry');
  if (offlineRetry) offlineRetry.addEventListener('click', function(){ location.reload(); });
  // 并行拉取、各自先到先渲染（旧版 Promise.all 要等最慢的 /api/health 才画卡片）
  fetch('/api/tools').then(function(r){ return r.json(); }).then(function(d){
    renderTools(d);
    renderCompass(d.compass);
    renderRecent();
  }).catch(function(){ showOffline(true); });
  fetch('/api/workflow').then(function(r){ return r.json(); }).then(applyWorkflow)
    .catch(function(){});
  fetch('/api/health').then(function(r){ return r.json(); }).then(function(d){
    applyHealth(d);
    showOffline(false);
  }).catch(function(){ badge.textContent = '服务未响应'; showOffline(true); });
  fetch('/api/dashboard').then(function(r){ return r.json(); })
    .then(renderDashboard).catch(function(){});
  fetch('/api/ops').then(function(r){ return r.json(); })
    .then(renderOps).catch(function(){});
  // 2026-12-06：概况每 60 秒刷新一次（雷达是后台落盘的，不必更频繁）
  setInterval(loadDashboard, 60000);
})();
