/* Framework map — interactive 2-D star chart of the PDT plan lifecycle.
 *
 * The data comes from graph.json, which scripts/generate_framework_map.py
 * extracts from the backend's own source of truth.  Nothing here is
 * hand-written about the workflow itself.
 */
(function () {
  'use strict';

  var GRAPH_URL = 'graph.json';
  var REPO_BLOB = 'https://github.com/YongmaoLuo/Product-Development-Team/blob/main/';

  var KIND_LABEL = {
    main: '主流程',
    verification: '验证',
    dedicated: '专用'
  };

  var REDUCE_MOTION = window.matchMedia
    ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
    : false;

  var state = {
    graph: null,
    cy: null,
    mode: 'macro',        // 'macro' | 'group'
    groupId: null,
    selected: null,
    layoutName: 'fcose',
    phaseById: {},
    groupById: {},
    matches: []
  };

  /* ------------------------------------------------------------------ */
  /* small helpers                                                       */
  /* ------------------------------------------------------------------ */

  function $(id) { return document.getElementById(id); }

  function esc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  /* `code` spans in the annotations become real <code> elements. */
  function markup(text) {
    return esc(text).replace(/`([^`]+)`/g, function (_, code) {
      return '<code>' + code + '</code>';
    });
  }

  function groupColor(groupId) {
    var group = state.groupById[groupId];
    return group ? group.color : '#64748b';
  }

  function phaseNodeId(phaseId) { return 'p:' + phaseId; }
  function groupNodeId(groupId) { return 'g:' + groupId; }

  /* ------------------------------------------------------------------ */
  /* star field                                                          */
  /* ------------------------------------------------------------------ */

  function drawStars() {
    var canvas = $('stars');
    if (!canvas || !canvas.getContext) { return; }
    var ctx = canvas.getContext('2d');
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = window.innerWidth;
    var h = window.innerHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    var count = Math.max(60, Math.round((w * h) / 7000));
    for (var i = 0; i < count; i++) {
      var x = Math.random() * w;
      var y = Math.random() * h;
      var r = Math.random() * 1.1 + 0.25;
      var alpha = Math.random() * 0.55 + 0.12;
      ctx.fillStyle = 'rgba(226,232,240,' + alpha.toFixed(3) + ')';
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
    }
    /* a handful of brighter anchors so the field is not uniform */
    for (var j = 0; j < 26; j++) {
      var bx = Math.random() * w;
      var by = Math.random() * h;
      var grad = ctx.createRadialGradient(bx, by, 0, bx, by, 9);
      grad.addColorStop(0, 'rgba(186,230,253,0.55)');
      grad.addColorStop(1, 'rgba(186,230,253,0)');
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(bx, by, 9, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  /* ------------------------------------------------------------------ */
  /* cytoscape style                                                     */
  /* ------------------------------------------------------------------ */

  var STYLE = [
    {
      selector: 'node',
      style: {
        'label': 'data(label)',
        'font-size': 12,
        'color': '#e2e8f0',
        'text-valign': 'center',
        'text-halign': 'center',
        'text-wrap': 'wrap',
        'text-max-width': 118,
        'background-color': '#0b1224',
        'border-width': 2,
        'border-color': '#334155',
        'border-style': 'solid',
        /* Cytoscape.js has no `shadow-*` style property; the node glow is
         * drawn with the `underlay-*` halo, which follows the node shape. */
        'underlay-color': 'data(color)',
        'underlay-padding': 10,
        'underlay-opacity': 0.22,
        'underlay-shape': 'round-rectangle',
        'underlay-corner-radius': 14,
        'transition-property': 'opacity, border-width, border-color',
        'transition-duration': '160ms'
      }
    },
    {
      selector: 'node.kind-group',
      style: {
        'shape': 'round-rectangle',
        'width': 138,
        'height': 64,
        'font-size': 17,
        'font-weight': 700,
        'text-max-width': 120,
        'border-width': 3,
        'border-color': 'data(color)',
        'underlay-padding': 16,
        'underlay-opacity': 0.4,
        'underlay-corner-radius': 20
      }
    },
    {
      selector: 'node.kind-phase',
      style: {
        'shape': 'round-rectangle',
        'width': 92,
        'height': 44,
        'font-size': 12,
        'border-width': 2,
        'border-color': 'data(color)',
        'underlay-padding': 9,
        'underlay-opacity': 0.3,
        'underlay-corner-radius': 12,
        'label': ''
      }
    },
    {
      selector: 'node.kind-phase.show-label',
      style: { 'label': 'data(label)' }
    },
    {
      /* a terminal phase wears a second ring: the ellipse's own border plus
       * the halo drawn just outside it. */
      selector: 'node.kind-phase.is-terminal',
      style: {
        'shape': 'ellipse',
        'width': 104,
        'height': 54,
        'border-width': 3,
        'underlay-padding': 9,
        'underlay-opacity': 0.5,
        'underlay-shape': 'ellipse'
      }
    },
    {
      selector: 'node.kind-phase.is-alias',
      style: { 'border-style': 'dashed' }
    },
    {
      selector: 'node.hot',
      style: {
        'border-width': 4,
        'underlay-opacity': 0.62,
        'underlay-padding': 13
      }
    },
    {
      selector: 'node.match',
      style: { 'border-width': 4, 'border-color': '#fde68a' }
    },
    {
      selector: 'edge',
      style: {
        'width': 1.6,
        'curve-style': 'bezier',
        'line-color': '#334155',
        'target-arrow-shape': 'triangle',
        'target-arrow-color': '#334155',
        'arrow-scale': 0.8,
        'label': '',
        'font-size': 10,
        'color': '#cbd5f5',
        'text-background-color': '#0b1224',
        'text-background-opacity': 0.85,
        'text-background-padding': '2px',
        'transition-property': 'opacity',
        'transition-duration': '160ms'
      }
    },
    {
      selector: 'edge.k-main',
      style: {
        'width': 1.7,
        'line-color': 'data(color)',
        'target-arrow-color': 'data(color)'
      }
    },
    {
      selector: 'edge.k-verification',
      style: {
        'width': 1.1,
        'line-color': '#a78bfa',
        'target-arrow-color': '#a78bfa'
      }
    },
    {
      selector: 'edge.k-dedicated',
      style: {
        'width': 1.5,
        'line-style': 'dashed',
        'line-color': '#fbbf24',
        'target-arrow-color': '#fbbf24'
      }
    },
    {
      selector: 'edge.k-dedicated.show-label',
      style: { 'label': 'data(label)' }
    },
    {
      selector: 'edge.k-group',
      style: {
        'width': 'data(width)',
        'line-color': '#2b3a55',
        'target-arrow-color': '#2b3a55',
        'arrow-scale': 0.9
      }
    },
    {
      selector: '.dim',
      style: { 'opacity': 0.12 }
    }
  ];

  /* ------------------------------------------------------------------ */
  /* loading                                                             */
  /* ------------------------------------------------------------------ */

  function showFatal(message) {
    var box = $('fatal');
    $('fatal-detail').textContent = message;
    box.hidden = false;
  }

  function loadGraph(onOk, onFail) {
    var url;
    try {
      url = new URL(GRAPH_URL, window.location.href).href;
    } catch (e) {
      url = GRAPH_URL;
    }
    var xhr = new XMLHttpRequest();
    xhr.open('GET', url, true);
    xhr.onload = function () {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          onOk(JSON.parse(xhr.responseText));
        } catch (err) {
          onFail('GET ' + url + ' -> HTTP ' + xhr.status + '，响应不是合法 JSON：' + err.message);
        }
      } else {
        onFail('GET ' + url + ' -> HTTP ' + xhr.status + ' ' + xhr.statusText);
      }
    };
    xhr.onerror = function () {
      onFail('GET ' + url + ' -> 网络错误（请求没有到达服务器）');
    };
    try {
      xhr.send();
    } catch (err) {
      onFail('GET ' + url + ' -> 请求发送失败：' + err.message);
    }
  }

  /* ------------------------------------------------------------------ */
  /* element construction                                                */
  /* ------------------------------------------------------------------ */

  function buildMacroElements() {
    var graph = state.graph;
    var elements = [];
    graph.groups.forEach(function (group) {
      elements.push({
        data: {
          id: groupNodeId(group.id),
          kind: 'group',
          gid: group.id,
          label: group.label,
          desc: group.desc,
          color: group.color,
          count: groupPhaseCount(group.id)
        },
        classes: 'kind-group'
      });
    });
    graph.group_edges.forEach(function (edge) {
      elements.push({
        data: {
          id: 'ge:' + edge.source + '>' + edge.target,
          source: groupNodeId(edge.source),
          target: groupNodeId(edge.target),
          kind: 'group-edge',
          count: edge.count,
          width: Math.min(7, 1 + edge.count * 0.7),
          label: edge.source + ' → ' + edge.target + '（' + edge.count + ' 条相位边）'
        },
        classes: 'k-group'
      });
    });
    return elements;
  }

  function groupPhaseCount(groupId) {
    return state.graph.phases.filter(function (p) { return p.group === groupId; }).length;
  }

  function buildGroupElements(groupId) {
    var graph = state.graph;
    var elements = [];
    var inGroup = {};

    graph.phases.forEach(function (phase) {
      if (phase.group !== groupId) { return; }
      inGroup[phase.id] = true;
      var label = phase.label;
      if (phase.alias_of) { label = label + '\n别名'; }
      elements.push({
        data: {
          id: phaseNodeId(phase.id),
          kind: 'phase',
          pid: phase.id,
          label: label,
          name: phase.label,
          desc: phase.desc,
          color: groupColor(groupId),
          terminal: phase.terminal,
          creation: phase.creation,
          aliasOf: phase.alias_of,
          file: phase.file,
          line: phase.line
        },
        classes: 'kind-phase '
          + (phase.terminal ? 'is-terminal ' : '')
          + (phase.alias_of ? 'is-alias' : '')
      });
    });

    graph.edges.forEach(function (edge) {
      if (!inGroup[edge.source] || !inGroup[edge.target]) { return; }
      var kinds = edge.kinds || ['main'];
      var classes = ['k-' + kinds[0]];
      if (kinds.indexOf('dedicated') >= 0) { classes.push('k-dedicated'); }
      if (kinds.indexOf('verification') >= 0) { classes.push('has-verification'); }
      elements.push({
        data: {
          id: 'e:' + edge.source + '>' + edge.target,
          source: phaseNodeId(edge.source),
          target: phaseNodeId(edge.target),
          kind: 'phase-edge',
          kinds: kinds,
          color: groupColor(groupId),
          label: '专用边'
        },
        classes: classes.join(' ')
      });
    });

    return elements;
  }

  /* ------------------------------------------------------------------ */
  /* rendering                                                           */
  /* ------------------------------------------------------------------ */

  function render(elements, onReady) {
    var cy = state.cy;
    cy.elements().remove();
    cy.add(elements);
    runLayout(onReady);
    applySemanticZoom();
  }

  function runLayout(onReady) {
    var cy = state.cy;
    var animate = !REDUCE_MOTION;
    var done = false;
    function finish() {
      if (done) { return; }
      done = true;
      applySemanticZoom();
      if (typeof onReady === 'function') { onReady(); }
    }
    var opts = {
      name: state.layoutName,
      animate: animate,
      animationDuration: 620,
      animationEasing: 'ease-in-out',
      fit: true,
      padding: 70,
      /* fcose needs a scattered starting position: with `randomize: false`
       * every node starts at the origin and the layout degenerates into a
       * straight line. */
      randomize: true
    };
    if (state.layoutName === 'fcose') {
      opts.quality = 'default';
      opts.idealEdgeLength = 110;
      opts.nodeRepulsion = 6500;
      opts.nodeOverlap = 24;
      opts.gravity = 0.3;
      opts.numIter = 1200;
      opts.nodeDimensionsIncludeLabels = true;
    } else {
      opts.idealEdgeLength = 110;
      opts.nodeOverlap = 24;
      opts.gravity = 0.3;
    }
    var layout;
    try {
      layout = cy.layout(opts);
    } catch (err) {
      state.layoutName = 'cose';
      layout = cy.layout({
        name: 'cose', animate: animate, fit: true, padding: 70, randomize: true
      });
    }
    cy.one('layoutstop', finish);
    try {
      layout.run();
    } catch (err) {
      /* the bundled layout failed too — keep the nodes where they are */
      finish();
    }
  }

  function renderMacro(onReady) {
    state.mode = 'macro';
    state.groupId = null;
    state.selected = null;
    hidePanel();
    render(buildMacroElements(), onReady);
    updateBreadcrumb();
    updateSearchHint();
  }

  function renderGroup(groupId, onReady) {
    state.mode = 'group';
    state.groupId = groupId;
    render(buildGroupElements(groupId), onReady);
    updateBreadcrumb();
    updateSearchHint();
  }

  function enterGroup(groupId) {
    if (state.mode === 'group' && state.groupId === groupId) { return; }
    renderGroup(groupId, function () {
      var node = state.cy.getElementById(phaseNodeId(state.selected));
      if (node.length) { focusNode(node); }
    });
  }

  function goMacro() {
    if (state.mode === 'macro') { return; }
    renderMacro();
  }

  /* ------------------------------------------------------------------ */
  /* semantic zoom                                                       */
  /* ------------------------------------------------------------------ */

  function applySemanticZoom() {
    var cy = state.cy;
    if (!cy) { return; }
    var zoom = cy.zoom();
    var showPhaseLabels = state.mode === 'group' && zoom >= 0.6;
    var showDedicatedLabels = state.mode === 'group' && zoom >= 0.9;
    cy.nodes('.kind-phase').toggleClass('show-label', showPhaseLabels);
    cy.edges('.k-dedicated').toggleClass('show-label', showDedicatedLabels);
  }

  /* ------------------------------------------------------------------ */
  /* panel                                                               */
  /* ------------------------------------------------------------------ */

  function hidePanel() {
    var panel = $('panel');
    panel.hidden = true;
    panel.innerHTML = '';
  }

  function focusNode(node) {
    var cy = state.cy;
    /* cap the zoom: a one-node group would otherwise be blown up to the
     * point where the node fills the whole canvas. */
    var targetZoom = Math.min(1.4, Math.max(cy.zoom(), 1.05));
    if (REDUCE_MOTION) {
      cy.center(node);
      cy.zoom(targetZoom);
    } else {
      cy.animate({
        center: { eles: node },
        zoom: targetZoom,
        duration: 420,
        easing: 'ease-in-out'
      });
    }
  }

  function renderPanel(phase) {
    var panel = $('panel');
    var graph = state.graph;
    var group = state.groupById[phase.group];

    var html = '';
    html += '<h2>' + esc(phase.label) + '</h2>';
    html += '<div class="pid">' + esc(phase.id) + '</div>';

    html += '<div class="badges">';
    html += '<span class="badge group" style="color:' + esc(group.color) + '">' + esc(group.label) + '组</span>';
    if (phase.terminal) { html += '<span class="badge terminal">终态</span>'; }
    if (phase.creation) { html += '<span class="badge creation">创建相位</span>'; }
    if (phase.alias_of) {
      html += '<span class="badge alias">别名 · ' + esc(phase.alias_of) + '</span>';
    }
    html += '</div>';

    html += '<section><h3>语义</h3><p>' + (phase.desc ? markup(phase.desc) : '（暂无说明）') + '</p></section>';

    var href = REPO_BLOB + phase.file + '#L' + phase.line;
    html += '<section><h3>定义位置</h3><p><a href="' + esc(href) + '" target="_blank" rel="noopener">'
      + esc(phase.file) + ':' + esc(phase.line) + '</a></p></section>';

    var incoming = [];
    var outgoing = [];
    graph.edges.forEach(function (edge) {
      if (edge.target === phase.id) { incoming.push(edge); }
      if (edge.source === phase.id) { outgoing.push(edge); }
    });

    html += '<section><h3>入边（' + incoming.length + '）</h3>';
    html += edgeList(incoming, phase.id, 'source');
    html += '</section>';

    html += '<section><h3>出边（' + outgoing.length + '）</h3>';
    html += edgeList(outgoing, phase.id, 'target');
    html += '</section>';

    var facts = graph.group_facts[phase.group] || [];
    html += '<section><h3>' + esc(group.label) + '组的事实</h3><div class="chips">';
    if (!facts.length) {
      html += '<span class="empty">（这一组没有提取到事实）</span>';
    }
    facts.forEach(function (fact) {
      html += '<span class="chip">' + esc(fact.label) + '：<b>' + esc(fact.value) + '</b></span>';
    });
    html += '</div></section>';

    panel.innerHTML = html;
    panel.hidden = false;
    panel.scrollTop = 0;

    var links = panel.querySelectorAll('[data-goto]');
    for (var i = 0; i < links.length; i++) {
      links[i].addEventListener('click', onEdgeLinkClick);
    }
  }

  function edgeList(edges, phaseId, side) {
    if (!edges.length) {
      return '<div class="empty">（没有' + (side === 'source' ? '入' : '出') + '边）</div>';
    }
    var html = '<ul class="elist">';
    edges.forEach(function (edge) {
      var otherId = side === 'source' ? edge.source : edge.target;
      var other = state.phaseById[otherId];
      if (!other) { return; }
      var kindText = (edge.kinds || []).map(function (k) {
        return KIND_LABEL[k] || k;
      }).join(' + ');
      var cross = other.group === state.phaseById[phaseId].group
        ? ''
        : '<span class="cross">→ ' + esc(state.groupById[other.group].label) + '组</span>';
      html += '<li data-goto="' + esc(otherId) + '">'
        + '<span>' + esc(other.label) + '</span>'
        + '<span class="kind">' + esc(kindText) + '</span>'
        + '<span class="pid">' + esc(otherId) + '</span>'
        + cross
        + '</li>';
    });
    html += '</ul>';
    return html;
  }

  function onEdgeLinkClick(event) {
    var id = event.currentTarget.getAttribute('data-goto');
    var phase = state.phaseById[id];
    if (!phase) { return; }
    if (phase.group !== state.groupId) {
      state.selected = id;
      renderGroup(phase.group, function () {
        var node = state.cy.getElementById(phaseNodeId(id));
        if (node.length) { focusNode(node); }
      });
      renderPanel(phase);
    } else {
      var node = state.cy.getElementById(phaseNodeId(id));
      if (node.length) { focusNode(node); }
      state.selected = id;
      renderPanel(phase);
    }
  }

  function selectPhase(phaseId) {
    var phase = state.phaseById[phaseId];
    if (!phase) { return; }
    state.selected = phaseId;
    renderPanel(phase);
  }

  /* ------------------------------------------------------------------ */
  /* breadcrumb                                                          */
  /* ------------------------------------------------------------------ */

  function updateBreadcrumb() {
    var bc = $('breadcrumb');
    if (state.mode === 'macro') {
      bc.innerHTML = '<button type="button" class="crumb current" data-level="global">全局</button>';
      return;
    }
    var group = state.groupById[state.groupId];
    bc.innerHTML = '<button type="button" class="crumb" data-level="global">全局</button>'
      + '<span class="crumb-sep">/</span>'
      + '<span class="crumb current">' + esc(group.label) + '</span>';
  }

  /* ------------------------------------------------------------------ */
  /* search                                                              */
  /* ------------------------------------------------------------------ */

  function computeMatches(query) {
    var q = query.trim().toLowerCase();
    if (!q) { return []; }
    return state.graph.phases.filter(function (phase) {
      return phase.id.toLowerCase().indexOf(q) >= 0
        || String(phase.label).toLowerCase().indexOf(q) >= 0;
    });
  }

  function applySearch() {
    var query = $('search').value;
    var matches = computeMatches(query);
    state.matches = matches;
    updateSearchHint();
    var cy = state.cy;
    if (!cy) { return; }
    cy.elements().removeClass('match');
    if (!query.trim()) {
      cy.elements().removeClass('dim');
      return;
    }
    var matched = cy.collection();
    matches.forEach(function (phase) {
      matched = matched.merge(cy.getElementById(phaseNodeId(phase.id)));
    });
    if (matched.length) {
      cy.elements().difference(matched).addClass('dim');
      matched.removeClass('dim').addClass('match');
    }
  }

  function updateSearchHint() {
    var query = $('search').value;
    var hint = $('search-hint');
    if (!query.trim()) {
      hint.textContent = state.graph
        ? state.graph.stats.phase_count + ' 个相位'
        : '';
      return;
    }
    hint.textContent = state.matches.length + ' / '
      + (state.graph ? state.graph.stats.phase_count : 0);
  }

  function jumpToFirstMatch() {
    if (!state.matches.length) { return; }
    var phase = state.matches[0];
    if (state.mode !== 'group' || state.groupId !== phase.group) {
      state.selected = phase.id;
      renderGroup(phase.group, function () {
        var node = state.cy.getElementById(phaseNodeId(phase.id));
        if (node.length) { focusNode(node); }
      });
    } else {
      var node = state.cy.getElementById(phaseNodeId(phase.id));
      if (node.length) { focusNode(node); }
    }
    selectPhase(phase.id);
  }

  /* ------------------------------------------------------------------ */
  /* tooltip                                                             */
  /* ------------------------------------------------------------------ */

  function showTooltip(event, node) {
    var tip = $('tooltip');
    var desc = node.data('desc');
    var label = node.data('label');
    var kind = node.data('kind');
    var extra = '';
    if (kind === 'group') {
      extra = '<b>' + esc(label) + '组</b>' + (desc ? esc(desc) : '');
    } else {
      extra = '<b>' + esc(label) + '</b>' + (desc ? esc(desc) : esc(node.data('pid')));
    }
    tip.innerHTML = extra;
    tip.hidden = false;
    moveTooltip(event);
  }

  function moveTooltip(event) {
    var tip = $('tooltip');
    var pad = 14;
    var x = event.renderedPosition.x + pad;
    var y = event.renderedPosition.y + pad;
    var box = tip.getBoundingClientRect();
    if (x + box.width > window.innerWidth - 8) { x = event.renderedPosition.x - box.width - pad; }
    if (y + box.height > window.innerHeight - 8) { y = event.renderedPosition.y - box.height - pad; }
    tip.style.left = Math.max(8, x) + 'px';
    tip.style.top = Math.max(8, y) + 'px';
  }

  function hideTooltip() {
    $('tooltip').hidden = true;
  }

  /* ------------------------------------------------------------------ */
  /* wiring                                                              */
  /* ------------------------------------------------------------------ */

  function bindCytoscape() {
    var cy = state.cy;

    cy.on('tap', 'node', function (event) {
      var node = event.target;
      if (node.data('kind') === 'group') {
        enterGroup(node.data('gid'));
      } else if (node.data('kind') === 'phase') {
        selectPhase(node.data('pid'));
      }
    });

    cy.on('mouseover', 'node', function (event) {
      var node = event.target;
      var keep = node.union(node.neighborhood());
      cy.elements().difference(keep).addClass('dim');
      node.addClass('hot');
      showTooltip(event, node);
    });

    cy.on('mousemove', 'node', function (event) {
      moveTooltip(event);
    });

    cy.on('mouseout', 'node', function () {
      cy.elements().removeClass('dim hot');
      hideTooltip();
    });

    cy.on('zoom', function () { applySemanticZoom(); });

    cy.on('mouseover', 'edge', function (event) {
      var edge = event.target;
      var keep = edge.union(edge.source()).union(edge.target());
      cy.elements().difference(keep).addClass('dim');
      var tip = $('tooltip');
      tip.innerHTML = '<b>' + esc(edge.data('label') || '相位边') + '</b>';
      tip.hidden = false;
      moveTooltip(event);
    });

    cy.on('mouseout', 'edge', function () {
      cy.elements().removeClass('dim');
      hideTooltip();
    });

    /* Cytoscape only emits `mouseout` for moves *inside* its container, so
     * leaving the canvas altogether needs its own cleanup. */
    $('cy').addEventListener('mouseleave', function () {
      cy.elements().removeClass('dim hot');
      hideTooltip();
    });
  }

  function bindDom() {
    $('breadcrumb').addEventListener('click', function (event) {
      var target = event.target;
      if (target && target.getAttribute && target.getAttribute('data-level') === 'global') {
        goMacro();
      }
    });

    var search = $('search');
    search.addEventListener('input', applySearch);
    search.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        jumpToFirstMatch();
      } else if (event.key === 'Escape') {
        search.value = '';
        applySearch();
        search.blur();
      }
    });

    document.addEventListener('keydown', function (event) {
      if (event.key === '/' && document.activeElement !== search) {
        event.preventDefault();
        search.focus();
        search.select();
        return;
      }
      if (event.key === 'Escape') {
        if (document.activeElement === search) {
          search.blur();
        } else if (state.mode === 'group') {
          goMacro();
        }
      }
    });

    var resizeTimer = null;
    window.addEventListener('resize', function () {
      if (resizeTimer) { window.clearTimeout(resizeTimer); }
      resizeTimer = window.setTimeout(function () {
        drawStars();
        if (state.cy) { state.cy.resize(); }
      }, 120);
    });
  }

  function renderStats() {
    var stats = state.graph.stats;
    var hash = (state.graph.source_hash['plan_state.py'] || '').slice(0, 8);
    $('stats').textContent = stats.phase_count + ' phases / ' + stats.edge_count
      + ' edges · generated from ' + hash;
  }

  function init(graph) {
    state.graph = graph;
    graph.groups.forEach(function (group) { state.groupById[group.id] = group; });
    graph.phases.forEach(function (phase) { state.phaseById[phase.id] = phase; });

    if (typeof window.cytoscape !== 'function') {
      showFatal('cytoscape.js 没有加载：检查 vendor/cytoscape.min.js 是否随页面一起发布。');
      return;
    }
    state.layoutName = (typeof window.cytoscapeFcose !== 'undefined') ? 'fcose' : 'cose';

    state.cy = cytoscape({
      container: $('cy'),
      elements: [],
      style: STYLE,
      minZoom: 0.05,
      maxZoom: 2.5,
      wheelSensitivity: 0.22,
      layout: { name: 'preset' }
    });

    /* A small handle for the console and for the browser smoke test. */
    window.frameworkMap = {
      state: state,
      cy: function () { return state.cy; }
    };

    bindCytoscape();
    renderStats();
    renderMacro();
  }

  function start() {
    drawStars();
    bindDom();
    loadGraph(init, showFatal);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
