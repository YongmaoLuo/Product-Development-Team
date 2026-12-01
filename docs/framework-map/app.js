/* Framework map — interactive 2-D star chart of the PDT plan lifecycle.
 *
 * The data comes from graph.json, which scripts/generate_framework_map.py
 * extracts from the backend's own source of truth.  Nothing here is
 * hand-written about the workflow itself.
 *
 * One view.  The map draws the journey of the thirteen stages: the
 * automatic flow as solid lines, and the moves an operator makes by hand
 * as dashed lines (hidden by default — the 「手动操作」 switch brings them
 * back).  Clicking a stage opens a detail card *next to it*: the card
 * never covers the stage it describes and never leaves the canvas.  It
 * carries the stage's phases, its facts, the workflows that belong to it
 * and the concurrency rows it owns; its 「展开阶段」 button opens the stage
 * itself, and the breadcrumb 「全局」 comes back.
 */
(function () {
  'use strict';

  var GRAPH_URL = 'graph.json';
  var REPO_BLOB = 'https://github.com/YongmaoLuo/Product-Development-Team/blob/main/';

  /* The stage cards are the obstacles an edge has to walk around, and
   * their size is a style property -- so the size lives here once and
   * both the style and the router read it. */
  var CARD_WIDTH = 152;
  var CARD_HEIGHT = 62;
  var START_WIDTH = 176;
  var START_HEIGHT = 66;

  /* One colour for every edge in the map.  The direction is carried by
   * the arrow, the meaning by the route. */
  var EDGE_COLOR = '#94a3b8';

  /* How close an edge may come to a card it does not connect to.  The
   * cards are rounded, and cytoscape clips the edge to the rounded shape,
   * so the margin also covers the corner the router cannot see. */
  var ROUTE_MARGIN = 22;

  /* The border of a card is part of what the reader sees, so the router
   * measures the card the way it is painted. */
  var STAGE_BORDER = 3;
  var START_BORDER = 4;

  /* The two edges that close the iteration loop.  They are the two halves
   * of one ring: one runs above the pair of cards, the other below it,
   * and they share the same span so that the ring reads as a ring and
   * not as a lens. */
  var LOOP_ARCS = {
    'execution>verification': 'up',
    'verification>execution': 'down'
  };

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
    mode: 'macro',       // 'macro' | 'stage'
    stageId: null,
    /* The drill-down history: one entry per level the reader went
     * through, oldest first.  Every element describes a view -- {mode:
     * 'macro'} or {mode: 'stage', stageId: ...}.  「← 返回上一级」 pops
     * the top of it, so a third or fourth level only has to push its own
     * description: the button and goBack() never change. */
    navStack: [],
    selected: null,
    /* The map has one view.  The detail card is the only thing that opens
     * on top of it: it hangs next to the stage that was clicked, and it
     * holds that stage's phases and its run facts. */
    detailStage: null,   // the stage whose detail card is open
    detailKind: null,    // 'stage' | 'global'
    layoutName: 'fcose',
    /* the switch in the top bar: the map draws the automatic flow (the
     * solid lines) and hides the moves an operator makes by hand; the
     * 「手动操作」 switch brings the dashed lines back. */
    showManual: false,
    /* the stages whose edges are on screen right now.  Empty means "no
     * focus", i.e. the default view. */
    focus: {},
    /* a pinned focus survives the pointer leaving the card. */
    focusPinned: false,
    phaseById: {},
    stageById: {},
    structuralById: {},
    workflowById: {},
    /* the routes of the macro edges, worked out once (the layout is a
     * preset, so they never change) */
    macroRouting: null,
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

  function stageColor(stageId) {
    var stage = state.stageById[stageId];
    return stage ? stage.color : '#64748b';
  }

  function phaseNodeId(phaseId) { return 'p:' + phaseId; }
  function stageNodeId(stageId) { return 's:' + stageId; }
  function structuralNodeId(nodeId) { return 'x:' + nodeId; }
  function ghostNodeId(endpointId) { return 'g:' + endpointId; }

  function nodeLabelFor(id) {
    var bare = id;
    if (id.indexOf('p:') === 0) { bare = id.slice(2); }
    else if (id.indexOf('x:') === 0) { bare = id.slice(2); }
    else if (id.indexOf('s:') === 0) { bare = id.slice(2); }
    if (state.phaseById[bare]) { return state.phaseById[bare].label; }
    if (state.structuralById[bare]) { return state.structuralById[bare].label; }
    if (state.stageById[bare]) { return state.stageById[bare].label; }
    return id;
  }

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
      /* the two regions of the journey: the one-off preparation and the
       * iteration loop.  They are drawn *under* the cards, they take no
       * clicks and they carry no edges. */
      selector: 'node.kind-bg',
      style: {
        'shape': 'round-rectangle',
        'width': 'data(width)',
        'height': 'data(height)',
        'background-color': 'rgba(148,163,184,0.05)',
        'border-width': 1,
        'border-style': 'solid',
        'border-color': 'rgba(148,163,184,0.22)',
        'label': 'data(label)',
        /* the macro view is zoomed out, so the region label is set big
         * enough to still be readable at that zoom */
        'font-size': 22,
        'font-weight': 600,
        'color': '#93a5bd',
        'text-wrap': 'none',
        'text-valign': 'top',
        'text-margin-y': 9,
        'text-background-opacity': 0,
        'underlay-opacity': 0,
        'events': 'no',
        'z-index': 0
      }
    },
    {
      /* The iteration loop is a zone of its own: the tint is a little
       * stronger, so the ring inside it reads as the loop. */
      selector: 'node.kind-bg.is-loop',
      style: {
        'background-color': 'rgba(148,163,184,0.09)',
        'border-color': 'rgba(148,163,184,0.3)'
      }
    },
    {
      /* the thirteen stages of the macro journey */
      selector: 'node.kind-stage',
      style: {
        'shape': 'round-rectangle',
        'z-index': 2,
        'width': CARD_WIDTH,
        'height': CARD_HEIGHT,
        'font-size': 15,
        'font-weight': 700,
        'text-max-width': 140,
        'border-width': 3,
        'border-color': 'data(color)',
        'underlay-padding': 16,
        'underlay-opacity': 0.4,
        'underlay-corner-radius': 20
      }
    },
    {
      /* the entry point wears a capsule and a green halo */
      selector: 'node.kind-stage.is-start',
      style: {
        'shape': 'round-hexagon',
        'width': START_WIDTH,
        'height': START_HEIGHT,
        'border-width': 4,
        'underlay-padding': 24,
        'underlay-opacity': 0.72,
        'underlay-shape': 'round-hexagon'
      }
    },
    {
      selector: 'node.kind-stage.is-branch',
      style: {
        'border-style': 'dashed'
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
      /* a structural node — the inside of 执行 / 验证 */
      selector: 'node.kind-structural',
      style: {
        'shape': 'round-rectangle',
        'width': 132,
        'height': 48,
        'font-size': 12,
        'border-width': 2,
        'border-style': 'dashed',
        'border-color': 'data(color)',
        'underlay-padding': 11,
        'underlay-opacity': 0.34,
        'underlay-corner-radius': 14,
        'label': ''
      }
    },
    {
      selector: 'node.kind-structural.show-label',
      style: { 'label': 'data(label)' }
    },
    {
      /* the stub standing in for an endpoint outside the opened stage */
      selector: 'node.kind-ghost',
      style: {
        'shape': 'round-rectangle',
        'width': 96,
        'height': 38,
        'font-size': 11,
        'border-width': 1,
        'border-style': 'solid',
        'border-color': '#64748b',
        'color': '#94a3b8',
        'background-color': '#0b1224',
        'underlay-opacity': 0.05,
        'label': 'data(label)'
      }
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
        /* One line style for the whole map.  The meaning of an edge
         * lives in its route and in its arrow, never in its colour: a
         * dashed edge reads as "a different kind of thing", and the map
         * has enough kinds already. */
        'line-style': 'solid',
        'line-color': EDGE_COLOR,
        'target-arrow-shape': 'triangle',
        'target-arrow-color': EDGE_COLOR,
        'arrow-scale': 0.9,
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
      /* The macro edges are routed by the router below: the line leaves
       * its card at an anchor on the border and enters the next one at
       * an anchor of its own, and the control points describe the curve
       * that runs between the two.  The anchors are handed to cytoscape
       * as percentages of the node box, so the arrow lands exactly
       * where the router put it -- visible, and not behind the card. */
      selector: 'edge.kind-stage-edge',
      style: {
        'curve-style': 'unbundled-bezier',
        'edge-distances': function (ele) {
          return ele.data('edgeDistances') || 'endpoints';
        },
        'source-endpoint': function (ele) {
          return ele.data('srcEndpoint') || 'outside-to-node';
        },
        'target-endpoint': function (ele) {
          return ele.data('tgtEndpoint') || 'outside-to-node';
        },
        'control-point-distances': function (ele) {
          return ele.data('cpDistances') || [0, 0];
        },
        'control-point-weights': function (ele) {
          return ele.data('cpWeights') || [0.5, 0.5];
        }
      }
    },
    {
      /* A move a person triggers by hand is drawn dashed.  The relation
       * is real, and the difference between "the machine did it" and
       * "somebody did it" is the one thing the line style says. */
      selector: 'edge.kind-stage-edge.role-manual',
      style: {
        'line-style': 'dashed'
      }
    },
    {
      selector: 'edge.k-dedicated.show-label',
      style: { 'label': 'data(label)' }
    },
    {
      /* a macro edge that speaks up: a curated door or a dedicated branch */
      selector: 'edge.kind-stage-edge.show-label',
      style: {
        'label': 'data(label)',
        'font-size': 11,
        'color': '#cbd5f5'
      }
    },
    {
      /* A label in the middle of a long edge would land on the cards the
       * edge jumps over, so it sits right next to where the edge leaves
       * its source instead.  It follows the same zoom gate as every
       * other edge label -- otherwise the gate would be a lie. */
      selector: 'edge.kind-stage-edge.show-label.label-at-source',
      style: {
        'label': '',
        'source-label': 'data(label)',
        'source-text-offset': 30,
        'source-text-rotation': 'autorotate',
        'font-size': 11,
        'color': '#cbd5f5'
      }
    },
    {
      selector: 'edge.kind-structural-edge.show-label',
      style: { 'label': 'data(label)' }
    },
    {
      /* A stub to a stage that is not on screen: same colour, but it is
       * only a reminder, so it stays quiet. */
      selector: 'edge.kind-ghost-edge',
      style: {
        'opacity': 0.5,
        'arrow-scale': 0.8
      }
    },
    {
      /* hovering a node lifts the edges that belong to it */
      selector: 'edge.kind-stage-edge.hot-edge, edge.kind-phase-edge.hot-edge, edge.kind-structural-edge.hot-edge, edge.kind-ghost-edge.hot-edge',
      style: {
        'opacity': 1,
        'width': 2.6,
        'z-index': 30
      }
    },
    {
      selector: '.dim',
      style: { 'opacity': 0.12 }
    },
    {
      /* ... and pushes the rest of the edges further back.  This rule
       * has to come *after* `.dim`: a dimmed edge carries both classes,
       * and the later rule is the one that wins. */
      selector: 'edge.kind-stage-edge.faded, edge.kind-phase-edge.faded, edge.kind-structural-edge.faded, edge.kind-ghost-edge.faded',
      style: { 'opacity': 0.06 }
    },
    {
      /* The default view draws the main chain and nothing else.  The
       * other transitions are not gone -- hovering the stage they belong
       * to brings them back.  This rule has to come after `.hot-edge`,
       * so a hidden edge can never be brightened by accident. */
      selector: 'edge.kind-stage-edge.is-off',
      style: {
        'opacity': 0,
        'events': 'no'
      }
    },
    {
      /* The edges that are on screen but are not the ones the reader
       * asked about: they step back, they do not disappear. */
      selector: 'edge.kind-stage-edge.is-muted',
      style: {
        'opacity': 0.22,
        'events': 'yes'
      }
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

  function stageSummary(stageId) {
    var phaseCount = state.graph.phases.filter(function (p) { return p.stage === stageId; }).length;
    var structCount = state.graph.structural_nodes.filter(function (n) { return n.stage === stageId; }).length;
    var bits = phaseCount + ' 相位';
    if (structCount) { bits += ' · ' + structCount + ' 结构'; }
    return bits;
  }

  /* ------------------------------------------------------------------ */
  /* macro routing -- the edges go around the cards, not through them     */
  /* ------------------------------------------------------------------ */

  /* The macro layout is a preset, so the geometry of every edge is known
   * before anything is drawn.  That is what makes the routes computable.
   *
   * Two rules the picture has to obey, and they are the reason the
   * router exists at all:
   *
   *   1. A line may not run through a card.  It has to leave the card at
   *      a point of its border the reader can see, and the arrow has to
   *      sit there -- not behind the card, not peeking out of a corner.
   *   2. Two lines may not tangle.  Edges that share a card leave it at
   *      different points and travel in different lanes.
   *
   * So the router works with *anchors* -- the points on the card borders
   * where a line starts and ends -- and with the curve cytoscape really
   * draws between those anchors, not with the control points (which are
   * only a description of that curve).
   *
   * Cytoscape draws an unbundled-bezier edge as two quadratic segments
   * (the midpoint scheme): ``start -> cp0 -> mid -> cp1 -> end``.  Both
   * control points sit on the line between the two anchors, pushed
   * sideways by their distance.  Everything the router checks -- cards,
   * crossings, lanes -- is checked on that curve. */

  function cardRect(stage) {
    var isStart = stage.id === 'start';
    var border = isStart ? START_BORDER : STAGE_BORDER;
    /* Cytoscape's outer box is the shape plus its border, and that is
     * the box the reader sees -- and the box the anchors are measured
     * against. */
    return {
      x: stage.x,
      y: stage.y,
      hw: ((isStart ? START_WIDTH : CARD_WIDTH) + border) / 2,
      hh: ((isStart ? START_HEIGHT : CARD_HEIGHT) + border) / 2
    };
  }

  /* Every side of a card offers a few lanes.  Two lines that share a
   * card leave it at different points of that side, so their arrowheads
   * do not sit on top of each other and the two lines do not read as
   * one line.  The router may use any of the free lanes -- which one is
   * decided by the geometry, not by the order the edges happen to come
   * in. */
  var LANE_COUNT = { top: 5, bottom: 5, left: 4, right: 4 };
  var LANE_SPACING = { top: 30, bottom: 30, left: 24, right: 24 };

  /* The direction a line leaves the card when it uses that side. */
  var SIDE_NORMAL = {
    top: { x: 0, y: -1 },
    right: { x: 1, y: 0 },
    bottom: { x: 0, y: 1 },
    left: { x: -1, y: 0 }
  };

  var SIDES = ['top', 'right', 'bottom', 'left'];

  function laneOffsets(side) {
    var n = LANE_COUNT[side];
    var out = [];
    for (var i = 0; i < n; i++) { out.push((i - (n - 1) / 2) * LANE_SPACING[side]); }
    return out;
  }

  /* Where the line meets the card: a point on its border. */
  function anchorPoint(rect, side, offset) {
    if (side === 'top') { return { x: rect.x + offset, y: rect.y - rect.hh }; }
    if (side === 'bottom') { return { x: rect.x + offset, y: rect.y + rect.hh }; }
    if (side === 'left') { return { x: rect.x - rect.hw, y: rect.y + offset }; }
    return { x: rect.x + rect.hw, y: rect.y + offset };
  }

  /* The same anchor in the language cytoscape reads: a percentage of the
   * node box, measured from its centre.  This is what puts the arrow
   * exactly on the border the router picked. */
  function anchorEndpoint(rect, point) {
    var px = (point.x - rect.x) / (2 * rect.hw) * 100;
    var py = (point.y - rect.y) / (2 * rect.hh) * 100;
    return Math.round(px * 10) / 10 + '% ' + Math.round(py * 10) / 10 + '%';
  }

  /* The two control points of the curve cytoscape draws between two
   * anchors: the point at ``weight`` along the anchor line, pushed
   * ``distance`` sideways.  This is cytoscape's own formula for an
   * unbundled bezier, so the router and the renderer agree on where the
   * line goes. */
  function controlPoints(a, b, weight0, weight1, distance) {
    var dx = b.x - a.x;
    var dy = b.y - a.y;
    var len = Math.sqrt(dx * dx + dy * dy) || 1;
    var nx = -dy / len;
    var ny = dx / len;
    return [
      { x: a.x + dx * weight0 + nx * distance, y: a.y + dy * weight0 + ny * distance },
      { x: a.x + dx * weight1 + nx * distance, y: a.y + dy * weight1 + ny * distance }
    ];
  }

  /* ... and the same thing the other way round: the two numbers
   * cytoscape reads (how far along the anchor line, how far sideways).
   * The weights are kept apart so the curve stays smooth in the middle
   * and so the first control point stays clear of the arrowheads. */
  function controlPointParams(a, b, point) {
    var dx = b.x - a.x;
    var dy = b.y - a.y;
    var len = Math.sqrt(dx * dx + dy * dy) || 1;
    var ux = dx / len;
    var uy = dy / len;
    var px = point.x - a.x;
    var py = point.y - a.y;
    return {
      weight: (px * ux + py * uy) / len,
      distance: px * -uy + py * ux
    };
  }

  function curveWeights(len) {
    var w0 = Math.max(0.28, Math.min(0.45, 0.5 - 30 / len));
    return { w0: w0, w1: 1 - w0 };
  }

  /* One quadratic segment, sampled. */
  function quadSegment(p0, c, p2, samples) {
    var out = [];
    var n = samples || 14;
    for (var i = 0; i <= n; i++) {
      var t = i / n;
      var mt = 1 - t;
      out.push({
        x: mt * mt * p0.x + 2 * mt * t * c.x + t * t * p2.x,
        y: mt * mt * p0.y + 2 * mt * t * c.y + t * t * p2.y
      });
    }
    return out;
  }

  /* The curve cytoscape draws: two quadratic segments, joined in the
   * middle of the two control points.
   *
   * The line starts exactly on the source anchor, and it stops a couple
   * of pixels short of the target anchor -- that is where the arrowhead
   * takes over, and the tip of the arrow sits exactly on the anchor. */
  var ARROW_GAP = 2.9;

  function drawnCurve(a, cp0, cp1, b) {
    var mid = { x: (cp0.x + cp1.x) / 2, y: (cp0.y + cp1.y) / 2 };
    var dx = cp1.x - b.x;
    var dy = cp1.y - b.y;
    var len = Math.sqrt(dx * dx + dy * dy) || 1;
    var end = { x: b.x + dx / len * ARROW_GAP, y: b.y + dy / len * ARROW_GAP };
    return quadSegment(a, cp0, mid, 24).concat(quadSegment(mid, cp1, end, 24));
  }

  /* A coarser copy of the curve, for the checks that only ask "do these
   * two lines come near each other". */
  function coarseCurve(curve) {
    var out = [];
    for (var i = 0; i < curve.length; i += 5) { out.push(curve[i]); }
    var last = curve[curve.length - 1];
    if (out[out.length - 1] !== last) { out.push(last); }
    return out;
  }

  function pathLength(points) {
    var total = 0;
    for (var i = 1; i < points.length; i++) {
      var dx = points[i].x - points[i - 1].x;
      var dy = points[i].y - points[i - 1].y;
      total += Math.sqrt(dx * dx + dy * dy);
    }
    return total;
  }

  /* How well two sides face each other: the outward normal of the
   * source side should point at the target card, and the other way
   * round.  Two is a perfect match. */
  function facingScore(source, target, srcSide, tgtSide) {
    var dx = target.x - source.x;
    var dy = target.y - source.y;
    var len = Math.sqrt(dx * dx + dy * dy) || 1;
    var ux = dx / len;
    var uy = dy / len;
    var sn = SIDE_NORMAL[srcSide];
    var tn = SIDE_NORMAL[tgtSide];
    return sn.x * ux + sn.y * uy + tn.x * -ux + tn.y * -uy;
  }

  /* Every route the router is allowed to try for one pair of sides: how
   * far the curve bows away from the straight line between the two
   * anchors.  The bow is given as an absolute direction ("over the
   * pair", "under the pair"), so it does not depend on which way the
   * line happens to run. */
  function routeCandidates(source, target, srcSide, srcLane, tgtSide, tgtLane) {
    var s = cardRect(source);
    var t = cardRect(target);
    var out = [];
    var a = anchorPoint(s, srcSide, laneOffsets(srcSide)[srcLane]);
    var b = anchorPoint(t, tgtSide, laneOffsets(tgtSide)[tgtLane]);
    var dx = b.x - a.x;
    var dy = b.y - a.y;
    var len = Math.sqrt(dx * dx + dy * dy);
    if (len < 90) { return out; }
    var perpY = dx / len;
    var loopArc = LOOP_ARCS[source.id + '>' + target.id];
    var bows;
    if (loopArc) {
      /* The loop is not a choice: the two edges have to close into a
       * ring, one over the pair and one under it. */
      bows = [70, 120, 180, 250].map(function (amount) {
        return { dir: loopArc, amount: amount };
      });
    } else {
      bows = [0, 45, 100, 170, 250].reduce(function (all, amount) {
        all.push({ dir: 'up', amount: amount });
        all.push({ dir: 'down', amount: amount });
        return all;
      }, []);
    }
    bows.forEach(function (bow) {
      var sign = bow.dir === 'up' ? (perpY < 0 ? 1 : -1) : (perpY < 0 ? -1 : 1);
      var weights = curveWeights(len);
      var cps = controlPoints(a, b, weights.w0, weights.w1, bow.amount * sign);
      var curve = drawnCurve(a, cps[0], cps[1], b);
      out.push({
        srcSide: srcSide,
        tgtSide: tgtSide,
        srcLane: srcLane,
        tgtLane: tgtLane,
        src: a,
        tgt: b,
        cps: cps,
        curve: curve,
        coarse: coarseCurve(curve),
        length: pathLength(curve),
        bow: bow.amount,
        facing: facingScore(source, target, srcSide, tgtSide)
      });
    });
    return out;
  }

  /* One half of the iteration loop.  Both halves share one span -- the
   * same offset on both cards -- and one bow, so the two arcs are mirror
   * images of each other: a ring, not a lens. */
  function loopArcCandidates(source, target, dir, lane, bow) {
    var s = cardRect(source);
    var t = cardRect(target);
    var side = dir === 'up' ? 'top' : 'bottom';
    var offset = laneOffsets(side)[lane];
    var a = anchorPoint(s, side, offset);
    var b = anchorPoint(t, side, offset);
    var dx = b.x - a.x;
    var dy = b.y - a.y;
    var len = Math.sqrt(dx * dx + dy * dy);
    if (len < 60) { return []; }
    var weights = curveWeights(len);
    var perpY = dx / len;
    var sign = dir === 'up' ? (perpY < 0 ? 1 : -1) : (perpY < 0 ? -1 : 1);
    var cps = controlPoints(a, b, weights.w0, weights.w1, bow * sign);
    var curve = drawnCurve(a, cps[0], cps[1], b);
    return [{
      srcSide: side,
      tgtSide: side,
      srcLane: lane,
      tgtLane: lane,
      src: a,
      tgt: b,
      cps: cps,
      curve: curve,
      coarse: coarseCurve(curve),
      length: pathLength(curve),
      bow: bow,
      facing: facingScore(source, target, side, side)
    }];
  }

  /* The corridors: the empty bands between the rows and outside the
   * columns.  A long edge travels along one of them instead of cutting
   * through the cards -- that is the "outer lane" the long jumps use. */
  function corridorLines(graph) {
    var rows = {};
    graph.stages.forEach(function (stage) {
      if (stage.macro_row < 0) { return; }
      (rows[stage.y] = rows[stage.y] || []).push(stage);
    });
    var ys = Object.keys(rows).map(Number).sort(function (a, b) { return a - b; });
    var minX = Infinity;
    var maxX = -Infinity;
    graph.stages.forEach(function (stage) {
      if (stage.macro_row < 0) { return; }
      minX = Math.min(minX, stage.x);
      maxX = Math.max(maxX, stage.x);
    });
    var horizontal = [];
    ys.forEach(function (y, i) {
      /* above the first row, in every band between two rows, and below
       * the last one */
      horizontal.push(i === 0
        ? { y: y - 150, horizontal: true }
        : { y: (ys[i - 1] + y) / 2, horizontal: true });
    });
    horizontal.push({ y: ys[ys.length - 1] + 150, horizontal: true });
    var vertical = [
      { x: minX - 150, vertical: true },
      { x: maxX + 150, vertical: true }
    ];
    return { horizontal: horizontal, vertical: vertical };
  }

  /* Every corridor carries a few lanes, so two lines that travel along
   * the same corridor run beside each other instead of on top of each
   * other. */
  var CORRIDOR_LANES = [-44, 0, 44];

  /* A route that travels along a corridor: the line leaves the source
   * card at a point of its border, runs along the corridor, and enters
   * the target card at a point of its border.  Both control points sit
   * on the corridor, so the curve dips down to it and comes back up --
   * that is how a long edge gets around the cards in between. */
  function corridorCandidates(source, target, corridor, laneOff, plan, edge, thorough) {
    var s = cardRect(source);
    var t = cardRect(target);
    var srcSide;
    var tgtSide;
    if (corridor.horizontal) {
      srcSide = corridor.y < s.y - s.hh ? 'top' : 'bottom';
      tgtSide = corridor.y < t.y - t.hh ? 'top' : 'bottom';
    } else {
      srcSide = corridor.x < s.x - s.hw ? 'left' : 'right';
      tgtSide = corridor.x < t.x - t.hw ? 'left' : 'right';
    }
    var sf = plan.free(edge.source, srcSide);
    var tf = plan.free(edge.target, tgtSide);
    /* the greedy pass only looks at the first two lanes of each side; the
     * thorough pass looks at all of them */
    if (!thorough) {
      sf = sf.slice(0, 2);
      tf = tf.slice(0, 2);
    }
    var out = [];
    sf.forEach(function (srcLane) {
      tf.forEach(function (tgtLane) {
        var a = anchorPoint(s, srcSide, laneOffsets(srcSide)[srcLane]);
        var b = anchorPoint(t, tgtSide, laneOffsets(tgtSide)[tgtLane]);
        var span = corridor.horizontal ? b.x - a.x : b.y - a.y;
        /* a corridor that does not lead from one card to the other is
         * no route at all */
        if (Math.abs(span) < 70) { return; }
        var dir = span >= 0 ? 1 : -1;
        var runIn = Math.max(40, Math.min(140, Math.abs(span) * 0.2));
        var cp0;
        var cp1;
        if (corridor.horizontal) {
          var y = corridor.y + laneOff;
          cp0 = { x: a.x + dir * runIn, y: y };
          cp1 = { x: b.x - dir * runIn, y: y };
        } else {
          var x = corridor.x + laneOff;
          cp0 = { x: x, y: a.y + dir * runIn };
          cp1 = { x: x, y: b.y - dir * runIn };
        }
        var curve = drawnCurve(a, cp0, cp1, b);
        out.push({
          srcSide: srcSide,
          tgtSide: tgtSide,
          srcLane: srcLane,
          tgtLane: tgtLane,
          src: a,
          tgt: b,
          cps: [cp0, cp1],
          curve: curve,
          coarse: coarseCurve(curve),
          length: pathLength(curve),
          bow: 0,
          /* a corridor route is a detour on purpose: it is not scored
           * against the straight line -- it is scored against the cards,
           * the other lines and how far it goes out of its way */
          facing: 2,
          /* how much further the detour goes than the straight line
           * between the two anchors */
          detour: pathLength(curve) - Math.sqrt(
            Math.pow(b.x - a.x, 2) + Math.pow(b.y - a.y, 2)
          )
        });
      });
    });
    return out;
  }

  function insideCard(point, rect, margin) {
    return Math.abs(point.x - rect.x) <= rect.hw + margin
      && Math.abs(point.y - rect.y) <= rect.hh + margin;
  }

  /* The line may not run through a card.  The check runs on the curve
   * that is really drawn -- the sampled quadratic chain -- not on the
   * control points, which are only a description of it. */
  function routeHitsObstacle(curve, obstacles) {
    for (var i = 0; i < curve.length; i++) {
      for (var j = 0; j < obstacles.length; j++) {
        if (insideCard(curve[i], obstacles[j].rect, obstacles[j].margin)) { return true; }
      }
    }
    return false;
  }

  /* Two routes cross when their sampled paths cross. */
  function segmentsCross(a, b, c, d) {
    function side(p, q, r) {
      var v = (q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x);
      if (v > 0) { return 1; }
      if (v < 0) { return -1; }
      return 0;
    }
    var s1 = side(a, b, c);
    var s2 = side(a, b, d);
    var s3 = side(c, d, a);
    var s4 = side(c, d, b);
    return s1 * s2 < 0 && s3 * s4 < 0;
  }

  function nearPoint(a, b) {
    var dx = a.x - b.x;
    var dy = a.y - b.y;
    return dx * dx + dy * dy < 64;
  }

  /* How close two curves come to each other.  Two lines that run side by
   * side are not tangled, but two lines that lie on top of each other
   * are -- and a line that ends where another one ends draws its
   * arrowhead on top of the other's. */
  function curveDistance(a, b) {
    var best = Infinity;
    for (var i = 0; i < a.length; i++) {
      for (var j = 0; j < b.length; j++) {
        var dx = a[i].x - b[j].x;
        var dy = a[i].y - b[j].y;
        var d = dx * dx + dy * dy;
        if (d < best) { best = d; }
      }
    }
    return Math.sqrt(best);
  }

  /* Two edges conflict when they cross -- or when they would draw their
   * arrowheads on top of each other. */
  function routesConflict(candidate, other) {
    var a = candidate.coarse;
    var b = other.coarse;
    for (var i = 1; i < a.length; i++) {
      for (var j = 1; j < b.length; j++) {
        if (segmentsCross(a[i - 1], a[i], b[j - 1], b[j])) { return true; }
      }
    }
    var ae = candidate.curve[candidate.curve.length - 1];
    var as = candidate.curve[0];
    var be = other.curve[other.curve.length - 1];
    var bs = other.curve[0];
    if (nearPoint(ae, be)) { return true; }
    if (nearPoint(ae, bs)) { return true; }
    if (nearPoint(as, bs)) { return true; }
    if (nearPoint(as, be)) { return true; }
    return false;
  }

  /* How near two lines may run before they read as one line. */
  var NEAR_PX = 26;
  var NEAR_WEIGHT = 2000;

  /* What a detour costs: a line that walks out of its way pays for every
   * pixel it walks.  Without it a line that has to squeeze through a tight
   * band -- over a row of cards, between two rows -- looks cheaper than one
   * that walks around through the empty space, and the picture ends up with
   * lines running through the gaps that the reader cannot follow. */
  var DETOUR_WEIGHT = 2;

  /* Pick the route that misses every card and tangles with as few of the
   * already-routed edges as possible.  A card is worth more than a
   * crossing, a crossing is worth more than a line that runs too close
   * to another one, and the shape of the route is worth more than its
   * length. */
  function pickRoute(candidates, obstacles, routed) {
    var best = null;
    var bestScore = Infinity;
    for (var i = 0; i < candidates.length; i++) {
      var cand = candidates[i];
      var hits = routeHitsObstacle(cand.curve, obstacles) ? 1 : 0;
      var crossings = 0;
      var gap = 0;
      for (var j = 0; j < routed.length; j++) {
        var other = routed[j];
        if (routesConflict(cand, other)) { crossings++; continue; }
        var d = curveDistance(cand.coarse, other.coarse);
        if (d < NEAR_PX) { gap += (NEAR_PX - d) * NEAR_WEIGHT; }
      }
      var rank = (2 - cand.facing) * 10 + cand.bow / 40;
      /* the detour a corridor route makes is charged for the distance it
       * goes out of its way */
      var detour = (cand.detour || 0) * DETOUR_WEIGHT;
      var score = hits * 10000000 + crossings * 1000000 + gap
        + rank * 100 + cand.length / 10 + detour;
      if (score < bestScore) {
        bestScore = score;
        best = cand;
        best.score = score;
      }
    }
    return best;
  }

  /* Which lanes of a card are still free. */
  function lanePlan() {
    var used = {};
    function key(stageId, side) { return stageId + '|' + side; }
    return {
      free: function (stageId, side) {
        var taken = used[key(stageId, side)] || {};
        var out = [];
        for (var i = 0; i < LANE_COUNT[side]; i++) {
          if (!taken[i]) { out.push(i); }
        }
        return out;
      },
      take: function (stageId, side, lane) {
        var k = key(stageId, side);
        used[k] = used[k] || {};
        used[k][lane] = true;
      },
      release: function (stageId, side, lane) {
        var taken = used[key(stageId, side)];
        if (taken) { delete taken[lane]; }
      }
    };
  }

  /* ------------------------------------------------------------------ */
  /* the journey -- which edges are the main chain                          */
  /* ------------------------------------------------------------------ */

  /* The layout walks the journey in three rows: the first row reads left
   * to right, the second one right to left -- that is the Z -- and the
   * third one reads left to right again.  The branch lane below the
   * picture is not part of the journey.  The generator owns the same
   * contract (``MACRO_ROWS`` / ``MACRO_ROW_DIRECTION`` in
   * ``scripts/generate_framework_map.py``). */
  function journeyOrder(stages) {
    var rows = {};
    stages.forEach(function (stage) {
      var row = stage.macro_row;
      if (row < 0) { return; }
      (rows[row] = rows[row] || []).push(stage);
    });
    var indices = Object.keys(rows).map(Number).sort(function (a, b) { return a - b; });
    var order = [];
    indices.forEach(function (row) {
      var list = rows[row].slice().sort(function (a, b) { return a.x - b.x; });
      /* the rows snake: an odd row is read from right to left */
      if (row % 2 === 1) { list.reverse(); }
      order = order.concat(list);
    });
    return order;
  }

  /* The spine of the journey: the steps forward, the two edges that close
   * the iteration loop, and the dedicated PRD -> tasks branch.
   *
   * The spine is not a filter -- every edge the map knows is drawn.  It is
   * the order in which the router lays the lines down: the spine first,
   * so that every other line has to keep away from it. */
  var SPINE_EDGES = {
    'prd>tasks': true
  };

  function isSpine(edge, journeyIndex) {
    if (SPINE_EDGES[edge.source + '>' + edge.target]) { return true; }
    /* the loop closes on itself, so it is part of the spine even though
     * one of its two edges walks backwards */
    if (edge.role === 'loop') { return true; }
    var a = journeyIndex[edge.source];
    var b = journeyIndex[edge.target];
    if (a === undefined || b === undefined) { return false; }
    /* only the steps forward: a way back is not a step of the journey */
    return b === a + 1;
  }

  /* Route every macro edge.
   *
   * For every edge the router looks at two things: which sides of the two
   * cards the line uses, and which of the free lanes of those sides it
   * takes.  The lanes matter as much as the sides: two lines that end at
   * the same card have to arrive at different points of its border, and
   * which point each of them gets is a question of geometry, not of the
   * order the edges happen to come in.
   *
   * The order the lines are laid down in is the order of how much room
   * they need:
   *
   *   1. the iteration loop -- the two halves of the ring are laid down
   *      together, so that they are one ring and not two loose arcs;
   *   2. the spine -- the steps of the journey, which every other line
   *      has to keep away from;
   *   3. the jumps -- the long ones first, because the further a line
   *      has to travel, the more room it needs;
   *   4. the operator's own moves, which are drawn dashed and hidden
   *      until the reader asks for them.
   *
   * A line that ends up crossing another one is looked at again by the
   * repair pass: it is given the line it crosses as a hard constraint
   * and has to find a way round it. */
  function routeMacroEdges(graph) {
    /* The layout is a preset, so the routes are the same every time the
     * map is drawn.  They are worked out once and then reused. */
    if (state.macroRouting) { return state.macroRouting; }
    var journeyIndex = {};
    journeyOrder(graph.stages).forEach(function (stage, index) {
      journeyIndex[stage.id] = index;
    });

    var routes = {};
    var plan = lanePlan();
    var obstacles = graph.stages.map(function (stage) {
      return { id: stage.id, rect: cardRect(stage), margin: ROUTE_MARGIN };
    });
    var corridors = corridorLines(graph);

    function edgeObstacles(edge) {
      return obstacles.map(function (obstacle) {
        var margin = obstacle.margin;
        /* the two cards the edge connects to may be touched -- that is
         * where the line starts -- but not entered */
        if (obstacle.id === edge.source || obstacle.id === edge.target) { margin = -1; }
        return { rect: obstacle.rect, margin: margin };
      });
    }

    function toRoute(edge, best) {
      var source = state.stageById[edge.source];
      var target = state.stageById[edge.target];
      var params = best.cps.map(function (point) {
        return controlPointParams(best.src, best.tgt, point);
      });
      return {
        kind: 'anchor',
        cpDistances: params.map(function (p) { return Math.round(p.distance * 100) / 100; }),
        cpWeights: params.map(function (p) { return Math.round(p.weight * 1000) / 1000; }),
        sourceEndpoint: anchorEndpoint(cardRect(source), best.src),
        targetEndpoint: anchorEndpoint(cardRect(target), best.tgt),
        curve: best.curve,
        coarse: best.coarse,
        srcSide: best.srcSide,
        srcLane: best.srcLane,
        tgtSide: best.tgtSide,
        tgtLane: best.tgtLane
      };
    }

    /* The two halves of the iteration loop.  They are laid down together
     * and they share one span and one bow, so that the ring reads as a
     * ring: one arc above the pair of cards, one arc below it, and the
     * two of them never cross. */
    function routeLoopPair(constraints) {
      var up = null;
      var down = null;
      graph.stage_edges.forEach(function (edge) {
        var arc = LOOP_ARCS[edge.source + '>' + edge.target];
        if (arc === 'up') { up = edge; }
        if (arc === 'down') { down = edge; }
      });
      if (!up || !down) { return null; }
      var source = state.stageById[up.source];
      var target = state.stageById[up.target];
      if (!source || !target) { return null; }
      var best = null;
      for (var lane = 0; lane < LANE_COUNT.top; lane++) {
        for (var bow = 60; bow <= 180; bow += 40) {
          var upCands = loopArcCandidates(source, target, 'up', lane, bow);
          var downCands = loopArcCandidates(target, source, 'down', lane, bow);
          if (!upCands.length || !downCands.length) { continue; }
          var upBest = pickRoute(upCands, edgeObstacles(up), constraints);
          var downBest = pickRoute(downCands, edgeObstacles(down), constraints);
          if (!upBest || !downBest) { continue; }
          var score = upBest.score + downBest.score;
          if (!best || score < best.score) {
            best = { score: score, lane: lane, up: upBest, down: downBest };
          }
        }
      }
      if (!best) { return null; }
      plan.take(up.source, 'top', best.lane);
      plan.take(up.target, 'top', best.lane);
      plan.take(down.source, 'bottom', best.lane);
      plan.take(down.target, 'bottom', best.lane);
      return {
        up: { edge: up, route: toRoute(up, best.up) },
        down: { edge: down, route: toRoute(down, best.down) }
      };
    }

    function routeEdge(edge, constraints, thorough) {
      var source = state.stageById[edge.source];
      var target = state.stageById[edge.target];
      if (!source || !target) { return null; }
      var obs = edgeObstacles(edge);
      var best = null;

      /* First the sides: which pair of sides can carry this line at
       * all?  The first free lane of each side stands in for the side
       * while this is decided. */
      var sidePairs = [];
      SIDES.forEach(function (srcSide) {
        var sf = plan.free(edge.source, srcSide);
        if (!sf.length) { return; }
        SIDES.forEach(function (tgtSide) {
          var tf = plan.free(edge.target, tgtSide);
          if (!tf.length) { return; }
          if (thorough) {
            /* Every combination of free lanes on this pair of sides.
             * The greedy pass cannot afford this -- it is a hundred
             * times as many curves -- but the repair pass can, and the
             * repair pass is the one that has to find the way round a
             * line it cannot avoid. */
            sf.forEach(function (srcLane) {
              tf.forEach(function (tgtLane) {
                var cands = routeCandidates(source, target, srcSide, srcLane,
                  tgtSide, tgtLane);
                var cand = pickRoute(cands, obs, constraints);
                if (cand && (!best || cand.score < best.score)) { best = cand; }
              });
            });
            return;
          }
          var cands = routeCandidates(source, target, srcSide, sf[0], tgtSide, tf[0]);
          var cand = pickRoute(cands, obs, constraints);
          if (cand) {
            cand.srcFree = sf;
            cand.tgtFree = tf;
            sidePairs.push(cand);
          }
        });
      });

      /* Then the lanes: the three best side pairs get every combination of
       * free lanes, and the one that ends up best wins. */
      if (!thorough) {
        sidePairs.sort(function (a, b) { return a.score - b.score; });
        sidePairs.slice(0, 3).forEach(function (pair) {
          pair.srcFree.forEach(function (srcLane) {
            pair.tgtFree.forEach(function (tgtLane) {
              var cands = routeCandidates(source, target, pair.srcSide, srcLane,
                pair.tgtSide, tgtLane);
              var cand = pickRoute(cands, obs, constraints);
              if (cand && (!best || cand.score < best.score)) { best = cand; }
            });
          });
        });
        if (!best) { best = sidePairs[0]; }
      }

      /* And the corridors: a line that has to get past a card column
       * travels along one of the empty bands instead of cutting through
       * the picture. */
      var corridorBest = null;
      corridors.horizontal.forEach(function (corridor) {
        CORRIDOR_LANES.forEach(function (laneOff) {
          var cands = corridorCandidates(source, target, corridor, laneOff, plan, edge, thorough);
          var cand = pickRoute(cands, obs, constraints);
          if (cand && (!corridorBest || cand.score < corridorBest.score)) {
            corridorBest = cand;
          }
        });
      });
      corridors.vertical.forEach(function (corridor) {
        CORRIDOR_LANES.forEach(function (laneOff) {
          var cands = corridorCandidates(source, target, corridor, laneOff, plan, edge, thorough);
          var cand = pickRoute(cands, obs, constraints);
          if (cand && (!corridorBest || cand.score < corridorBest.score)) {
            corridorBest = cand;
          }
        });
      });
      if (corridorBest && (!best || corridorBest.score < best.score)) { best = corridorBest; }
      if (!best) { return null; }

      plan.take(edge.source, best.srcSide, best.srcLane);
      plan.take(edge.target, best.tgtSide, best.tgtLane);
      return toRoute(edge, best);
    }

    /* The lines are laid down in the order of how much room they need:
     * the spine of the journey first, then the two halves of the
     * iteration loop, then the jumps -- the long ones first -- and the
     * operator's own moves last. */
    var entries = [];
    var order = routingOrder(graph, journeyIndex);

    function constraintsBefore(index) {
      return entries.slice(0, index).map(function (entry) { return entry.route; });
    }

    order.forEach(function (edge) {
      if (LOOP_ARCS[edge.source + '>' + edge.target]) { return; }
      var route = routeEdge(edge, constraintsBefore(entries.length));
      entries.push({ edge: edge, route: route });
    });

    /* The two halves of the iteration loop are laid down together, so
     * that they are one ring and not two loose arcs. */
    var loopPair = routeLoopPair(constraintsBefore(entries.length));
    if (loopPair) {
      entries.push({ edge: loopPair.up.edge, route: loopPair.up.route });
      entries.push({ edge: loopPair.down.edge, route: loopPair.down.route });
    }

    /* A line that ends up crossing another one is looked at again: it is
     * given the lines it crosses as hard constraints and has to find a
     * way round them. */
    repairCrossings(entries, order);

    /* A line that ends up crossing another one is looked at again: it is
     * given the lines it crosses as hard constraints and has to find a
     * way round them.  The new route is only kept when it does not make
     * the picture worse.
     *
     * Both lines of the crossing are tried, and both are looked for with
     * the thorough search -- every side, every lane and every corridor.
     * The greedy pass has to settle for the first good enough curve; the
     * repair pass may take the one that actually gets round. */
    function repairCrossings(entries) {
      var visible = entries.filter(function (entry) {
        return entry.route && entry.edge.role !== 'manual';
      });
      for (var pass = 0; pass < 6; pass++) {
        var pairs = crossingPairs(visible);
        if (!pairs.length) { return; }
        var improved = false;
        pairs.forEach(function (pair) {
          if (repairOne(pair.first) || repairOne(pair.second)) { improved = true; }
        });
        if (!improved) { return; }
      }

      /* One line is given a fresh route: its lanes are given back so
       * that it can be routed afresh, and the new route is only kept
       * when the picture as a whole ends up with fewer crossings. */
      function repairOne(entry) {
        var index = visible.indexOf(entry);
        if (index < 0) { return false; }
        var old = entry.route;
        /* give the lanes back, so the line can be routed afresh */
        plan.release(entry.edge.source, old.srcSide, old.srcLane);
        plan.release(entry.edge.target, old.tgtSide, old.tgtLane);
        var before = crossingPairs(visible).length;
        var fresh = routeEdge(entry.edge, constraintsOf(visible, index), true);
        if (fresh) {
          entry.route = fresh;
          var after = crossingPairs(visible).length;
          if (after < before) { return true; }
        }
        /* the old route is kept: give its lanes back */
        plan.release(entry.edge.source, fresh ? fresh.srcSide : old.srcSide,
          fresh ? fresh.srcLane : old.srcLane);
        plan.release(entry.edge.target, fresh ? fresh.tgtSide : old.tgtSide,
          fresh ? fresh.tgtLane : old.tgtLane);
        plan.take(entry.edge.source, old.srcSide, old.srcLane);
        plan.take(entry.edge.target, old.tgtSide, old.tgtLane);
        entry.route = old;
        return false;
      }
    }

    entries.forEach(function (entry) {
      if (!entry.route) { return; }
      routes[entry.edge.source + '>' + entry.edge.target] = entry.route;
    });

    state.macroRouting = { routes: routes, journeyIndex: journeyIndex };
    return state.macroRouting;
  }

  function constraintsOf(visible, index) {
    var out = [];
    for (var i = 0; i < visible.length; i++) {
      if (i === index) { continue; }
      out.push(visible[i].route);
    }
    return out;
  }

  /* The pairs of lines that cross each other. */
  function crossingPairs(visible) {
    var pairs = [];
    for (var i = 0; i < visible.length; i++) {
      for (var j = i + 1; j < visible.length; j++) {
        if (!visible[i].route || !visible[j].route) { continue; }
        if (routesConflict(visible[i].route, visible[j].route)) {
          pairs.push({ first: visible[i], second: visible[j] });
        }
      }
    }
    return pairs;
  }

  /* The order the lines are laid down in: the spine of the journey, then
   * the jumps -- the long ones first -- and the operator's own moves last.
   * The two halves of the iteration loop are not in the list: they are
   * laid down together. */
  function routingOrder(graph, journeyIndex) {
    var spine = [];
    var jumps = [];
    var manual = [];
    graph.stage_edges.forEach(function (edge) {
      if (edge.role === 'loop') { return; }
      if (edge.role === 'manual') { manual.push(edge); return; }
      if (isSpine(edge, journeyIndex)) { spine.push(edge); return; }
      jumps.push(edge);
    });
    spine.sort(function (a, b) {
      return (journeyIndex[a.source] || 0) - (journeyIndex[b.source] || 0);
    });
    /* the further a line has to travel, the more room it needs */
    jumps.sort(function (a, b) { return jumpDistance(b) - jumpDistance(a); });
    return spine.concat(jumps, manual);
  }

  function jumpDistance(edge) {
    var source = state.stageById[edge.source];
    var target = state.stageById[edge.target];
    if (!source || !target) { return 0; }
    var dx = target.x - source.x;
    var dy = target.y - source.y;
    return Math.sqrt(dx * dx + dy * dy);
  }

  /* The two regions of the journey: everything before the loop happens
   * once, the loop may run for many rounds. */
  function macroRegions(graph) {
    var regions = [
      {
        id: 'bg:prep',
        label: '准备阶段（一次性）',
        stages: ['start', 'interview', 'prd', 'arch', 'test', 'tasks', 'plan_review', 'queue'],
        padX: 34,
        padY: 42
      },
      {
        id: 'bg:loop',
        label: '迭代循环 · 可多轮（执行 ⇄ 验证）',
        stages: ['execution', 'verification'],
        /* the ring reaches above and below the two cards, and the label
         * needs its own room above the ring */
        padX: 40,
        padY: 240
      }
    ];
    return regions.map(function (region) {
      var picked = graph.stages.filter(function (stage) {
        return region.stages.indexOf(stage.id) >= 0;
      });
      var xs = picked.map(function (stage) { return stage.x; });
      var ys = picked.map(function (stage) { return stage.y; });
      var minX = Math.min.apply(null, xs);
      var maxX = Math.max.apply(null, xs);
      var minY = Math.min.apply(null, ys);
      var maxY = Math.max.apply(null, ys);
      return {
        id: region.id,
        label: region.label,
        x: (minX + maxX) / 2,
        y: (minY + maxY) / 2,
        width: (maxX - minX) + CARD_WIDTH + 2 * region.padX,
        height: (maxY - minY) + CARD_HEIGHT + 2 * region.padY
      };
    });
  }

  function buildMacroElements() {
    var graph = state.graph;
    var elements = [];
    var stageOrder = graph.stages.map(function (stage) { return stage.id; });
    /* The routes and the journey are computed once: the router needs the
     * journey to know which edges are the main chain, and it routes the
     * main chain first so that every other edge keeps away from it. */
    var routing = routeMacroEdges(graph);
    macroRegions(graph).forEach(function (region) {
      elements.push({
        data: {
          id: region.id,
          kind: 'bg',
          label: region.label,
          color: '#64748b',
          x: region.x,
          y: region.y,
          width: region.width,
          height: region.height
        },
        classes: 'kind-bg' + (region.id === 'bg:loop' ? ' is-loop' : '')
      });
    });
    graph.stages.forEach(function (stage) {
      elements.push({
        data: {
          id: stageNodeId(stage.id),
          kind: 'stage',
          sid: stage.id,
          label: stage.label + '\n' + stageSummary(stage.id),
          desc: stage.desc,
          color: stage.color,
          x: stage.x,
          y: stage.y
        },
        classes: 'kind-stage'
          + (stage.id === 'start' ? ' is-start' : '')
          + (stage.kind === 'branch' ? ' is-branch' : '')
      });
    });
    graph.stage_edges.forEach(function (edge) {
      var kinds = edge.kinds || ['main'];
      var role = edge.role || 'forward';
      var dedicated = kinds.indexOf('dedicated') >= 0;
      var classes = ['kind-stage-edge', 'role-' + role];
      if (dedicated) { classes.push('k-dedicated'); }
      if (edge.source === 'start') { classes.push('k-entry'); }
      var label = edge.label || (dedicated ? '验证分支' : '');
      /* A label in the middle of a long edge would land on the cards the
       * edge jumps over, so a label that spans more than one stage sits
       * right next to where the edge leaves its source instead. */
      var span = stageOrder.indexOf(edge.target) - stageOrder.indexOf(edge.source);
      /* The route is computed from the preset layout: an edge that jumps
       * over a stage is drawn as a lane that misses the cards in between. */
      var route = routing.routes[edge.source + '>' + edge.target];
      /* The spine is the order the router works in, not a filter: the
       * manual moves are dashed and stay hidden until the reader asks for
       * them with the 「手动操作」 switch. */
      var spine = isSpine(edge, routing.journeyIndex);
      var classes2 = classes.slice();
      if (label && span > 1) {
        classes2.push('label-at-source');
      }
      if (role === 'manual') { classes2.push('is-manual'); }
      elements.push({
        data: {
          id: 'se:' + edge.source + '>' + edge.target,
          source: stageNodeId(edge.source),
          target: stageNodeId(edge.target),
          kind: 'stage-edge',
          kinds: kinds,
          role: role,
          sid: edge.source,
          tid: edge.target,
          spine: spine,
          routed: !!route,
          routeKind: route ? route.kind : 'straight',
          /* The anchors: the points of the card borders where the line
           * starts and where the arrow lands.  Cytoscape reads them as
           * percentages of the node box, so the arrow sits exactly on
           * the border the router picked. */
          edgeDistances: route ? 'endpoints' : 'intersection',
          srcEndpoint: route ? route.sourceEndpoint : 'outside-to-node',
          tgtEndpoint: route ? route.targetEndpoint : 'outside-to-node',
          cpDistances: route ? route.cpDistances : [0, 0],
          cpWeights: route ? route.cpWeights : [0.5, 0.5],
          label: label,
          /* The curated doors (完整流程 / 快速通道) always speak up. */
          curated: !!edge.label,
          tooltip: edge.desc || edge.label
            || (edge.source + ' → ' + edge.target + '（' + edge.count + ' 条相位边）'),
          count: edge.count
        },
        classes: classes2.join(' ')
      });
    });
    return elements;
  }

  function buildStageElements(stageId) {
    var graph = state.graph;
    var elements = [];
    var inStage = {};

    graph.phases.forEach(function (phase) {
      if (phase.stage !== stageId) { return; }
      inStage[phase.id] = true;
      var label = phase.label;
      if (phase.alias_of && label.indexOf('别名') < 0) { label = label + '\n别名'; }
      elements.push({
        data: {
          id: phaseNodeId(phase.id),
          kind: 'phase',
          pid: phase.id,
          label: label,
          name: phase.label,
          productLabel: phase.product_label,
          desc: phase.desc,
          color: stageColor(stageId),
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

    graph.structural_nodes.forEach(function (node) {
      if (node.stage !== stageId) { return; }
      inStage[node.id] = true;
      elements.push({
        data: {
          id: structuralNodeId(node.id),
          kind: 'structural',
          xid: node.id,
          label: node.label,
          name: node.label,
          desc: node.desc,
          color: stageColor(stageId),
          file: node.file,
          line: node.line
        },
        classes: 'kind-structural'
      });
    });

    graph.edges.forEach(function (edge) {
      if (!inStage[edge.source] || !inStage[edge.target]) { return; }
      var kinds = edge.kinds || ['main'];
      var classes = ['kind-phase-edge', 'k-' + kinds[0]];
      if (kinds.indexOf('dedicated') >= 0) { classes.push('k-dedicated'); }
      if (kinds.indexOf('verification') >= 0) { classes.push('has-verification'); }
      elements.push({
        data: {
          id: 'e:' + edge.source + '>' + edge.target,
          source: phaseNodeId(edge.source),
          target: phaseNodeId(edge.target),
          kind: 'phase-edge',
          kinds: kinds,
          color: stageColor(stageId),
          label: '专用边'
        },
        classes: classes.join(' ')
      });
    });

    /* Structural edges: both ends inside the stage are drawn; an edge that
     * leaves the stage gets a dimmed stub so the reader sees where it
     * goes without pretending the other stage is on screen. */
    var ghosts = {};
    graph.structural_edges.forEach(function (edge) {
      var sourceIn = inStage[edge.source];
      var targetIn = inStage[edge.target];
      if (sourceIn && targetIn) {
        elements.push({
          data: {
            id: 'xe:' + edge.source + '>' + edge.target,
            source: sourceIn ? nodeRef(edge.source) : ghostNodeId(edge.source),
            target: targetIn ? nodeRef(edge.target) : ghostNodeId(edge.target),
            kind: 'structural-edge',
            color: stageColor(stageId),
            label: edge.label || ''
          },
          classes: 'kind-structural-edge'
        });
        return;
      }
      if (sourceIn || targetIn) {
        var outside = sourceIn ? edge.target : edge.source;
        if (!ghosts[outside]) {
          ghosts[outside] = true;
          elements.push({
            data: {
              id: ghostNodeId(outside),
              kind: 'ghost',
              label: nodeLabelFor(outside) + '（跨阶段）',
              color: '#64748b'
            },
            classes: 'kind-ghost'
          });
        }
        elements.push({
          data: {
            id: 'xe:' + edge.source + '>' + edge.target,
            source: sourceIn ? nodeRef(edge.source) : ghostNodeId(edge.source),
            target: sourceIn ? ghostNodeId(edge.target) : nodeRef(edge.target),
            kind: 'ghost-edge',
            color: '#64748b',
            label: edge.label || ''
          },
          classes: 'kind-ghost-edge'
        });
      }
    });

    return elements;
  }

  function nodeRef(id) {
    if (id.indexOf('exec-') === 0 || id.indexOf('ver-') === 0) {
      return structuralNodeId(id);
    }
    return phaseNodeId(id);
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

  /* One layout for every opened stage: 执行 and 验证 are laid out by the
   * same algorithm with the same parameters, so the two pictures can be
   * read side by side. */
  function stageLayoutOptions() {
    var opts = {
      name: state.layoutName,
      animate: !REDUCE_MOTION,
      animationDuration: 620,
      animationEasing: 'ease-in-out',
      fit: true,
      padding: 70,
      /* fcose needs a scattered starting position: with `randomize: false`
       * every node starts at the origin and the layout degenerates into
       * a straight line. */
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
    return opts;
  }

  function runLayout(onReady) {
    var cy = state.cy;
    var animate = !REDUCE_MOTION;
    var done = false;
    function finish() {
      if (done) { return; }
      done = true;
      applySemanticZoom();
      refit();
      if (typeof onReady === 'function') { onReady(); }
    }
    var opts;
    if (state.mode === 'macro') {
      /* The macro journey is a *preset* layout: thirteen stages on one
       * row, left to right, with the branch stage on the side row.  A
       * force layout would scramble the journey order — which is the
       * one thing this view exists to show. */
      opts = {
        name: 'preset',
        positions: function (node) {
          return { x: node.data('x') || 0, y: node.data('y') || 0 };
        },
        fit: true,
        padding: 60,
        animate: false
      };
      state.lastLayout = { name: opts.name, options: opts };
      cy.one('layoutstop', finish);
      try {
        cy.layout(opts).run();
      } catch (err) {
        finish();
      }
      return;
    }
    opts = stageLayoutOptions();
    state.lastLayout = { name: opts.name, options: opts };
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
    state.stageId = null;
    state.selected = null;
    state.focus = {};
    state.focusPinned = false;
    /* the global map is the bottom of the stack: going back to it ends
     * the drill-down, whatever levels were below it */
    state.navStack = [];
    hidePanel();
    render(buildMacroElements(), onReady);
    applyEdgeVisibility();
    updateBreadcrumb();
    updateSearchHint();
    updateLegend();
  }

  function renderStage(stageId, onReady) {
    state.mode = 'stage';
    state.stageId = stageId;
    state.focus = {};
    state.focusPinned = false;
    render(buildStageElements(stageId), onReady);
    updateBreadcrumb();
    updateSearchHint();
    updateLegend();
  }

  /* What the reader is looking at right now, as one stack entry. */
  function currentView() {
    if (state.mode === 'stage' && state.stageId) {
      return { mode: 'stage', stageId: state.stageId };
    }
    return { mode: 'macro' };
  }

  /* The one way into a deeper level.  Whatever view we are leaving goes
   * on the stack, so 「← 返回上一级」 can come back to it.  A level that
   * goes one deeper only has to call this: goBack() stays the same.
   *
   * Two calls that mean different things:
   *   - without onReady: "open this stage" (the 展开阶段 button, a tap on
   *     a stage node).  Tapping the stage we are already in does
   *     nothing, so the reader keeps the view they had.
   *   - with onReady: "go to this node" (a link to a phase or a
   *     structural node in another stage).  The view is redrawn even if
   *     the stage is the current one, because the node has to be
   *     focused.  Either way the stack only grows when the stage
   *     changes -- the same stage is never pushed twice. */
  function enterStage(stageId, onReady) {
    var sameStage = state.mode === 'stage' && state.stageId === stageId;
    if (sameStage && !onReady) { return; }
    if (!sameStage) { state.navStack.push(currentView()); }
    renderStage(stageId, function () {
      if (onReady) {
        onReady();
        return;
      }
      var node = state.cy.getElementById(stageNodeId(stageId));
      if (node.length) { focusNode(node); }
    });
  }

  /* The one way back up.  Pop the top of the stack and show it; if the
   * stack is empty (or its top is the global map) we are back at the
   * global map.  This works the same for the second level, the third
   * level and any level after that: each of them pushed its own
   * description when it was entered. */
  function goBack() {
    var prev = state.navStack.pop();
    if (!prev || prev.mode === 'macro') {
      goMacro();
      return;
    }
    renderStage(prev.stageId, function () {
      var node = state.cy.getElementById(stageNodeId(prev.stageId));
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

  /* The macro edges only speak up when the reader zooms in: a curated
   * door (完整流程 / 快速通道) always, a dedicated branch (验证分支)
   * from zoom 0.8 on. */
  function applySemanticZoom() {
    var cy = state.cy;
    if (!cy) { return; }
    var zoom = cy.zoom();
    var showPhaseLabels = state.mode === 'stage' && zoom >= 0.6;
    var showStructuralLabels = state.mode === 'stage' && zoom >= 0.62;
    var showDedicatedLabels = zoom >= 0.8;
    cy.nodes('.kind-phase').toggleClass('show-label', showPhaseLabels);
    cy.nodes('.kind-structural').toggleClass('show-label', showStructuralLabels);
    cy.edges('.kind-phase-edge.k-dedicated').toggleClass('show-label', showDedicatedLabels);
    cy.edges('.kind-structural-edge').toggleClass('show-label', zoom >= 0.85);
    refreshEdgeLabels();
  }

  /* An edge speaks up when it carries a curated name, or -- for the
   * dedicated branch -- when the reader has zoomed in far enough. */
  function edgeLabelVisible(edge, zoom) {
    if (edge.data('curated')) { return true; }
    return zoom >= 0.8 && edge.hasClass('k-dedicated');
  }

  function refreshEdgeLabels() {
    var cy = state.cy;
    if (!cy) { return; }
    var zoom = cy.zoom();
    cy.edges('.kind-stage-edge').each(function (edge) {
      edge.toggleClass('show-label', edgeLabelVisible(edge, zoom));
    });
  }

  /* ------------------------------------------------------------------ */
  /* the focus mode -- one stage at a time                                  */
  /* ------------------------------------------------------------------ */

  /* Which edges are on screen depends on the state: the map draws the
   * automatic flow, and the switch in the top bar brings the operator's
   * own moves (the dashed lines) back. */
  function applyEdgeVisibility() {
    var cy = state.cy;
    if (!cy) { return; }
    var focused = Object.keys(state.focus).length > 0;
    cy.edges('.kind-stage-edge').each(function (edge) {
      var manual = edge.data('role') === 'manual';
      var incident = !!state.focus[edge.data('sid')]
        || !!state.focus[edge.data('tid')];
      /* A move an operator makes by hand is a real transition, but it is
       * not a step of the flow -- so it is drawn dashed and stays hidden
       * until the reader asks for it with the 「手动操作」 switch. */
      var visible = state.mode !== 'macro' || !manual || state.showManual;
      edge.toggleClass('is-off', !visible);
      edge.toggleClass('is-muted', focused && visible && !incident);
    });
    refreshEdgeLabels();
  }

  function setFocus(stageIds, pinned) {
    state.focus = {};
    (stageIds || []).forEach(function (id) {
      if (id) { state.focus[id] = true; }
    });
    state.focusPinned = !!pinned;
    applyEdgeVisibility();
    updateLegend();
  }

  function clearFocus() {
    state.focus = {};
    state.focusPinned = false;
    applyEdgeVisibility();
    updateLegend();
  }

  /* ------------------------------------------------------------------ */
  /* panel                                                               */
  /* ------------------------------------------------------------------ */

  function hidePanel() {
    var panel = $('panel');
    panel.hidden = true;
    panel.innerHTML = '';
  }

  /* The detail panel sits on top of the canvas, so the graph has to be
   * fitted into what is left of it — otherwise the right-hand nodes of a
   * stage end up underneath the panel that is describing them. */
  function panelReserved() {
    var panel = $('panel');
    if (!panel || panel.hidden) { return 0; }
    return panel.offsetWidth || 0;
  }

  function refit() {
    var cy = state.cy;
    if (!cy || !cy.elements().length) { return; }
    /* The edges that are hidden are still on the canvas -- they are only
     * invisible -- and their routes reach far outside the picture, so the
     * fit is computed from what the reader can actually see. */
    var visible = cy.collection();
    cy.nodes('.kind-stage, .kind-bg').forEach(function (node) {
      visible = visible.merge(node);
    });
    cy.edges('.kind-stage-edge').forEach(function (edge) {
      if (!edge.hasClass('is-off')) { visible = visible.merge(edge); }
    });
    var bb = visible.length ? visible.boundingBox() : cy.elements().boundingBox();
    if (!bb || !bb.w || !bb.h) { return; }
    /* Cytoscape's own ``fit`` only knows a single symmetric padding, so
     * the reserved strip for the panel is computed here: the graph is
     * fitted into what is left of the canvas, not under the panel. */
    var pad = 70;
    var reserved = panelReserved();
    var availW = Math.max(200, cy.width() - reserved - pad);
    var availH = Math.max(200, cy.height() - 2 * pad);
    var zoom = Math.min(availW / bb.w, availH / bb.h);
    zoom = Math.max(cy.minZoom(), Math.min(cy.maxZoom(), zoom));
    var cx = (bb.x1 + bb.x2) / 2;
    var cyy = (bb.y1 + bb.y2) / 2;
    cy.zoom(zoom);
    cy.pan({
      x: (cy.width() - reserved) / 2 - cx * zoom,
      y: cy.height() / 2 - cyy * zoom
    });
  }

  function showPanel(html) {
    var panel = $('panel');
    var wasHidden = panel.hidden;
    panel.innerHTML = html;
    panel.hidden = false;
    panel.scrollTop = 0;
    if (wasHidden) { refit(); }
  }

  function focusNode(node) {
    var cy = state.cy;
    /* cap the zoom: a one-node stage would otherwise be blown up to the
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

  function renderPhasePanel(phase) {
    var panel = $('panel');
    var graph = state.graph;
    var stage = state.stageById[phase.stage];

    var html = '';
    html += '<h2>' + esc(phase.label) + '</h2>';
    if (phase.product_label && phase.product_label !== phase.label) {
      html += '<div class="sub-label">产品标签：' + esc(phase.product_label) + '</div>';
    }
    html += '<div class="pid">' + esc(phase.id) + '</div>';

    html += '<div class="badges">';
    html += '<span class="badge group" style="color:' + esc(stage.color) + '">'
      + esc(stage.label) + '</span>';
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

    var facts = graph.stage_facts[phase.stage] || [];
    html += '<section><h3>' + esc(stage.label) + '的事实</h3><div class="chips">';
    if (!facts.length) {
      html += '<span class="empty">（这一阶段没有提取到事实）</span>';
    }
    facts.forEach(function (fact) {
      html += '<span class="chip">' + esc(fact.label) + '：<b>' + esc(fact.value) + '</b></span>';
    });
    html += '</div></section>';

    showPanel(html);

    var links = panel.querySelectorAll('[data-goto]');
    for (var i = 0; i < links.length; i++) {
      links[i].addEventListener('click', onEdgeLinkClick);
    }
  }

  /* ------------------------------------------------------------------ */
  /* the detail card -- it opens next to the stage that was clicked      */
  /* ------------------------------------------------------------------ */

  /* The stage a workflow belongs to.  The generator writes it down; when
   * it does not, the target is resolved through the phase and structural
   * node tables instead. */
  function workflowStage(workflow) {
    if (workflow.stage) { return workflow.stage; }
    var phase = state.phaseById[workflow.target];
    if (phase) { return phase.stage; }
    var structural = state.structuralById[workflow.target];
    if (structural) { return structural.stage; }
    return state.stageById[workflow.target] ? workflow.target : null;
  }

  function workflowsForStage(stageId) {
    return (state.graph.workflows || []).filter(function (workflow) {
      return workflowStage(workflow) === stageId;
    });
  }

  /* The concurrency ledger is a set of global facts: every row says how
   * many agents one scope may run.  Which stage owns a row is decided by
   * the workflow that carries the same name -- the ledger's rows are
   * named after the flow they belong to (``scheduler`` is the scheduling
   * flow, ``repair`` the repair flow, and so on). */
  function concurrencyStage(row) {
    var workflows = state.graph.workflows || [];
    var i;
    for (i = 0; i < workflows.length; i++) {
      if (workflows[i].id === row.id) { return workflowStage(workflows[i]); }
    }
    for (i = 0; i < workflows.length; i++) {
      if (workflows[i].id.indexOf(row.id) === 0) {
        return workflowStage(workflows[i]);
      }
    }
    return null;
  }

  function concurrencyForStage(stageId) {
    return (state.graph.facts.concurrency || []).filter(function (row) {
      return concurrencyStage(row) === stageId;
    });
  }

  /* The target of a workflow is an id -- a stage, a phase or a
   * structural node -- and the reader wants the *name* of that place,
   * not its id: 「queue」 reads like a name, 「排队 / 调度」 does not.
   * The id is not lost: it stays in the tooltip, because that is what
   * the reader needs when they want to look the place up. */
  function workflowTargetLabel(target) {
    var stage = state.stageById[target];
    if (stage) { return stage.label; }
    var phase = state.phaseById[target];
    if (phase) { return phase.label; }
    var structural = state.structuralById[target];
    if (structural) { return structural.label; }
    return target;
  }

  function workflowListHtml(workflows, full) {
    if (!workflows.length) {
      return '<div class="empty">（没有工作流）</div>';
    }
    var html = '<ul class="elist">';
    workflows.forEach(function (workflow) {
      html += '<li class="wf-row" data-workflow="' + esc(workflow.id) + '">'
        + '<span class="wf-name">' + esc(workflow.name) + '</span>'
        + '<span class="pid" title="' + esc(workflow.target) + '">'
        + esc(workflowTargetLabel(workflow.target)) + '</span>'
        + '<button type="button" class="wf-locate" data-locate="' + esc(workflow.target) + '">定位</button>'
        + (full ? '<span class="wf-desc">' + esc(workflow.desc) + '</span>' : '')
        + '</li>';
    });
    html += '</ul>';
    return html;
  }

  function concurrencyHtml(rows, full) {
    if (!rows.length) {
      return '<div class="empty">（没有并发事实）</div>';
    }
    var html = '<ul class="elist">';
    rows.forEach(function (row) {
      html += '<li class="ledger-row" data-scope="' + esc(row.id) + '">'
        + '<span class="scope">' + esc(row.scope) + '</span>'
        + '<span class="num">' + esc(row.agents_display) + '</span>'
        + '<span class="wnote">' + esc(row.agents_note) + '</span>'
        + '</li>';
      if (!full) { return; }
      if (row.limits && row.limits.length) {
        html += '<ul class="limits">';
        row.limits.forEach(function (limit) {
          var link = REPO_BLOB + limit.source.file + '#L' + limit.source.line;
          html += '<li><b>' + esc(limit.value) + '</b> ' + esc(limit.unit)
            + ' · ' + esc(limit.label)
            + ' <a class="src" href="' + esc(link) + '" target="_blank" rel="noopener">'
            + esc(limit.source.file) + ':' + esc(limit.source.line) + '</a></li>';
        });
        html += '</ul>';
      }
      if (row.note) { html += '<div class="wnote dim">' + esc(row.note) + '</div>'; }
    });
    html += '</ul>';
    return html;
  }

  function hideDetail() {
    state.detailStage = null;
    state.detailKind = null;
    var el = $('detail');
    if (!el) { return; }
    el.hidden = true;
    el.innerHTML = '';
  }

  /* The card hangs *next to* the stage it describes: it never covers the
   * stage that was clicked, and it never leaves the canvas. */
  function positionDetail(el, anchorNode) {
    var host = $('cy');
    if (!host) { return; }
    var box = el.getBoundingClientRect();
    var hostBox = host.getBoundingClientRect();
    var w = box.width;
    var h = box.height;
    var left;
    var top;
    if (anchorNode && anchorNode.length) {
      var bb = anchorNode.renderedBoundingBox();
      if (bb.x2 + 16 + w <= hostBox.width - 8) {
        left = bb.x2 + 16;
      } else if (bb.x1 - 16 - w >= 8) {
        left = bb.x1 - 16 - w;
      } else {
        left = bb.x1 - w - 16;
      }
      top = bb.y1 - 10;
    } else {
      left = (hostBox.width - w) / 2;
      top = 64;
    }
    left = Math.max(8, Math.min(left, hostBox.width - w - 8));
    top = Math.max(8, Math.min(top, hostBox.height - h - 8));
    el.style.left = Math.round(left) + 'px';
    el.style.top = Math.round(top) + 'px';
  }

  function openDetail(html, anchorNode, kind, stageId) {
    var el = $('detail');
    if (!el) { return; }
    el.innerHTML = html;
    el.hidden = false;
    state.detailKind = kind;
    state.detailStage = stageId || null;
    positionDetail(el, anchorNode);
    wireDetail(el);
  }

  function wireDetail(el) {
    var close = el.querySelectorAll('[data-detail-close]');
    var i;
    for (i = 0; i < close.length; i++) {
      close[i].addEventListener('click', hideDetail);
    }
    var open = el.querySelectorAll('[data-open-stage]');
    for (i = 0; i < open.length; i++) {
      open[i].addEventListener('click', onOpenStageClick);
    }
    var phases = el.querySelectorAll('[data-goto-phase]');
    for (i = 0; i < phases.length; i++) {
      phases[i].addEventListener('click', onPanelPhaseClick);
    }
    var locate = el.querySelectorAll('[data-locate]');
    for (i = 0; i < locate.length; i++) {
      locate[i].addEventListener('click', onLocateClick);
    }
  }

  function detailHead(title, color) {
    return '<header class="detail-head">'
      + '<span class="dot" style="background:' + esc(color || '#94a3b8') + '"></span>'
      + '<h2>' + esc(title) + '</h2>'
      + '<button type="button" class="detail-close" data-detail-close="1"'
      + ' aria-label="收起详情">×</button>'
      + '</header>';
  }

  /* The detail of one stage: what it is, which phases it runs through,
   * what the code says about it, which workflows belong to it and how
   * many agents it may run at the same time. */
  function stageDetailHtml(stage) {
    var graph = state.graph;
    var phaseIds = stage.phases || [];
    var html = detailHead(stage.label, stage.color);

    html += '<p class="detail-desc">' + (stage.desc ? markup(stage.desc) : '（暂无说明）') + '</p>';

    html += '<section><h3>相位序列（' + phaseIds.length + '）</h3>';
    if (!phaseIds.length) {
      html += '<div class="empty">（这一阶段没有相位）</div>';
    } else {
      html += '<ol class="sequence">';
      phaseIds.forEach(function (id) {
        var phase = state.phaseById[id];
        if (!phase) { return; }
        var name = esc(phase.label);
        if (phase.product_label && phase.product_label !== phase.label) {
          name += '<span class="alt">（' + esc(phase.product_label) + '）</span>';
        }
        html += '<li data-goto-phase="' + esc(id) + '"><span>' + name + '</span>'
          + '<span class="pid">' + esc(id) + '</span></li>';
      });
      html += '</ol>';
    }
    html += '</section>';

    var facts = graph.stage_facts[stage.id] || [];
    html += '<section><h3>阶段事实</h3><div class="chips">';
    if (!facts.length) {
      html += '<span class="empty">（这一阶段没有提取到事实）</span>';
    }
    facts.forEach(function (fact) {
      html += '<span class="chip">' + esc(fact.label) + '：<b>' + esc(fact.value) + '</b></span>';
    });
    html += '</div></section>';

    var workflows = workflowsForStage(stage.id);
    html += '<section><h3>相关工作流（' + workflows.length + '）</h3>'
      + workflowListHtml(workflows, false) + '</section>';

    var rows = concurrencyForStage(stage.id);
    html += '<section><h3>并发事实（' + rows.length + '）</h3>'
      + concurrencyHtml(rows, false) + '</section>';

    html += '<div class="stage-actions">'
      + '<button type="button" class="stage-open" data-open-stage="' + esc(stage.id) + '">'
      + '展开阶段：相位与结构节点</button></div>';
    return html;
  }

  /* The overview of the whole map: every workflow and every row of the
   * concurrency ledger, in one place. */
  function globalDetailHtml() {
    var graph = state.graph;
    var html = detailHead('全局概况', '#7dd3fc');
    html += '<p class="detail-desc">'
      + '这张表回答两个问题：<b>一共有多少条工作流程</b>，'
      + '<b>同一时刻最多有多少个 Agent 在跑</b>。'
      + '数字全部来自 graph.json 的 <code>facts</code>，而 facts 是从代码里读出来的。'
      + '</p>';
    html += '<section><h3>工作流程清单（' + graph.workflows.length + ' 条）</h3>'
      + workflowListHtml(graph.workflows, true) + '</section>';
    html += '<section><h3>并行 Agent 盘点（'
      + graph.facts.concurrency.length + ' 行）</h3>'
      + concurrencyHtml(graph.facts.concurrency, true) + '</section>';
    return html;
  }

  /* Clicking a stage opens its detail card next to it; clicking the same
   * stage again closes it, and clicking another one moves it. */
  function toggleStageDetail(stageId, node) {
    if (state.detailKind === 'stage' && state.detailStage === stageId) {
      hideDetail();
      return;
    }
    var stage = state.stageById[stageId];
    if (!stage) { return; }
    state.selected = stageId;
    openDetail(stageDetailHtml(stage), node, 'stage', stageId);
  }

  function openGlobalDetail() {
    openDetail(globalDetailHtml(), null, 'global', null);
  }

  function renderStagePanel(stage) {
    var panel = $('panel');
    var graph = state.graph;
    var phaseCount = graph.phases.filter(function (p) { return p.stage === stage.id; }).length;
    var structCount = graph.structural_nodes.filter(function (n) { return n.stage === stage.id; }).length;

    var html = '';
    html += '<h2>' + esc(stage.label) + '</h2>';
    html += '<div class="pid">' + esc(stage.id) + '</div>';
    html += '<div class="badges">';
    html += '<span class="badge group" style="color:' + esc(stage.color) + '">阶段</span>';
    html += '<span class="badge">' + phaseCount + ' 相位</span>';
    if (structCount) { html += '<span class="badge">' + structCount + ' 结构节点</span>'; }
    html += '</div>';
    /* The card focuses the stage first, so the way into the stage itself
     * is a button and not a second click on the card. */
    html += '<div class="stage-actions">'
      + '<button type="button" class="stage-open" data-open-stage="' + esc(stage.id) + '">'
      + '展开阶段：相位与结构节点</button></div>';
    html += '<section><h3>语义</h3><p>' + (stage.desc ? markup(stage.desc) : '（暂无说明）') + '</p></section>';

    /* The ways back are real -- they are operator actions, not steps of
     * the flow -- so the map draws them as dashed lines and keeps them out
     * of the way until the reader asks for them. */
    html += '<section><h3>回退与停止</h3><p>'
      + '失败或停止的计划可由操作者重跑或重新入队；'
      + '对已批准文档追加决策点，会让该文档回到自己的 review（仍在同一阶段内）。'
      + '这些是手动操作，图上画成虚线，默认隐藏——右上角的「手动操作」可以把它们打开。'
      + '</p></section>';

    var facts = graph.stage_facts[stage.id] || [];
    html += '<section><h3>这一阶段的事实</h3><div class="chips">';
    if (!facts.length) {
      html += '<span class="empty">（这一阶段没有提取到事实）</span>';
    }
    facts.forEach(function (fact) {
      html += '<span class="chip">' + esc(fact.label) + '：<b>' + esc(fact.value) + '</b></span>';
    });
    html += '</div></section>';

    html += '<section><h3>相位（' + phaseCount + '）</h3><ul class="elist">';
    graph.phases.forEach(function (phase) {
      if (phase.stage !== stage.id) { return; }
      html += '<li data-goto-phase="' + esc(phase.id) + '">'
        + '<span>' + esc(phase.label) + '</span>'
        + '<span class="pid">' + esc(phase.id) + '</span>'
        + '</li>';
    });
    html += '</ul></section>';

    if (structCount) {
      html += '<section><h3>结构节点（' + structCount + '）</h3><ul class="elist">';
      graph.structural_nodes.forEach(function (node) {
        if (node.stage !== stage.id) { return; }
        html += '<li data-goto-structural="' + esc(node.id) + '">'
          + '<span>' + esc(node.label) + '</span>'
          + '<span class="pid">' + esc(node.id) + '</span>'
          + '</li>';
      });
      html += '</ul></section>';
    }

    showPanel(html);

    var openButtons = panel.querySelectorAll('[data-open-stage]');
    for (var k = 0; k < openButtons.length; k++) {
      openButtons[k].addEventListener('click', onOpenStageClick);
    }
    var phaseLinks = panel.querySelectorAll('[data-goto-phase]');
    for (var i = 0; i < phaseLinks.length; i++) {
      phaseLinks[i].addEventListener('click', onPanelPhaseClick);
    }
    var structLinks = panel.querySelectorAll('[data-goto-structural]');
    for (var j = 0; j < structLinks.length; j++) {
      structLinks[j].addEventListener('click', onPanelStructuralClick);
    }
  }

  function onOpenStageClick(event) {
    var id = event.currentTarget.getAttribute('data-open-stage');
    if (!id) { return; }
    enterStage(id);
    selectStage(id);
  }

  function renderStructuralPanel(node) {
    var panel = $('panel');
    var graph = state.graph;
    var stage = state.stageById[node.stage];

    var html = '';
    html += '<h2>' + esc(node.label) + '</h2>';
    html += '<div class="pid">' + esc(node.id) + '</div>';
    html += '<div class="badges">';
    html += '<span class="badge group" style="color:' + esc(stage.color) + '">'
      + esc(stage.label) + ' · 结构节点</span>';
    html += '</div>';

    html += '<section><h3>语义</h3><p>' + (node.desc ? markup(node.desc) : '（暂无说明）') + '</p></section>';

    var href = REPO_BLOB + node.file + '#L' + node.line;
    html += '<section><h3>定义位置</h3><p><a href="' + esc(href) + '" target="_blank" rel="noopener">'
      + esc(node.file) + ':' + esc(node.line) + '</a></p></section>';

    if (node.facts && node.facts.length) {
      html += '<section><h3>事实</h3><div class="chips">';
      node.facts.forEach(function (fact) {
        html += '<span class="chip">' + esc(fact.label) + '：<b>' + esc(fact.value) + '</b></span>';
      });
      html += '</div></section>';
    }

    var incoming = [];
    var outgoing = [];
    graph.structural_edges.forEach(function (edge) {
      if (edge.target === node.id) { incoming.push(edge); }
      if (edge.source === node.id) { outgoing.push(edge); }
    });
    html += '<section><h3>入边（' + incoming.length + '）</h3>' + structuralEdgeList(incoming, 'target') + '</section>';
    html += '<section><h3>出边（' + outgoing.length + '）</h3>' + structuralEdgeList(outgoing, 'source') + '</section>';

    showPanel(html);
  }

  function structuralEdgeList(edges, side) {
    if (!edges.length) {
      return '<div class="empty">（没有边）</div>';
    }
    var html = '<ul class="elist">';
    edges.forEach(function (edge) {
      var otherId = side === 'source' ? edge.target : edge.source;
      html += '<li><span>' + esc(nodeLabelFor(otherId)) + '</span>'
        + '<span class="kind">结构</span>'
        + '<span class="pid">' + esc(otherId) + '</span></li>';
    });
    html += '</ul>';
    return html;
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
      var cross = other.stage === state.phaseById[phaseId].stage
        ? ''
        : '<span class="cross">→ ' + esc(state.stageById[other.stage].label) + '</span>';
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
    if (phase.stage !== state.stageId) {
      state.selected = id;
      enterStage(phase.stage, function () {
        var node = state.cy.getElementById(phaseNodeId(id));
        if (node.length) { focusNode(node); }
      });
      renderPhasePanel(phase);
    } else {
      var node = state.cy.getElementById(phaseNodeId(id));
      if (node.length) { focusNode(node); }
      state.selected = id;
      renderPhasePanel(phase);
    }
  }

  function onPanelPhaseClick(event) {
    var id = event.currentTarget.getAttribute('data-goto-phase');
    var phase = state.phaseById[id];
    if (!phase) { return; }
    state.selected = id;
    if (state.mode !== 'stage' || state.stageId !== phase.stage) {
      enterStage(phase.stage, function () {
        var node = state.cy.getElementById(phaseNodeId(id));
        if (node.length) { focusNode(node); }
      });
    } else {
      var node = state.cy.getElementById(phaseNodeId(id));
      if (node.length) { focusNode(node); }
    }
    renderPhasePanel(phase);
  }

  function onPanelStructuralClick(event) {
    var id = event.currentTarget.getAttribute('data-goto-structural');
    var node = state.structuralById[id];
    if (!node) { return; }
    state.selected = id;
    if (state.mode !== 'stage' || state.stageId !== node.stage) {
      enterStage(node.stage, function () {
        var el = state.cy.getElementById(structuralNodeId(id));
        if (el.length) { focusNode(el); }
      });
    } else {
      var el = state.cy.getElementById(structuralNodeId(id));
      if (el.length) { focusNode(el); }
    }
    renderStructuralPanel(node);
  }

  function selectPhase(phaseId) {
    var phase = state.phaseById[phaseId];
    if (!phase) { return; }
    state.selected = phaseId;
    renderPhasePanel(phase);
  }

  function selectStructural(nodeId) {
    var node = state.structuralById[nodeId];
    if (!node) { return; }
    state.selected = nodeId;
    renderStructuralPanel(node);
  }

  function selectStage(stageId) {
    var stage = state.stageById[stageId];
    if (!stage) { return; }
    state.selected = stageId;
    renderStagePanel(stage);
  }

  /* ------------------------------------------------------------------ */
  /* locating a thing                                                     */
  /* ------------------------------------------------------------------ */

  function onLocateClick(event) {
    event.preventDefault();
    var target = event.currentTarget.getAttribute('data-locate');
    locate(target);
  }

  /* Jump to a node and show it.  A stage target opens the macro view and
   * the stage's detail card; a phase or structural target opens the stage
   * that owns it. */
  function locate(target) {
    hideDetail();
    if (state.stageById[target]) {
      if (state.mode !== 'macro') { renderMacro(); }
      var node = state.cy.getElementById(stageNodeId(target));
      if (node.length) { focusNode(node); }
      state.selected = target;
      openDetail(stageDetailHtml(state.stageById[target]), node, 'stage', target);
      return;
    }
    var phase = state.phaseById[target];
    if (phase) {
      state.selected = target;
      enterStage(phase.stage, function () {
        var el = state.cy.getElementById(phaseNodeId(target));
        if (el.length) { focusNode(el); }
      });
      renderPhasePanel(phase);
      return;
    }
    var structural = state.structuralById[target];
    if (structural) {
      state.selected = target;
      enterStage(structural.stage, function () {
        var el = state.cy.getElementById(structuralNodeId(target));
        if (el.length) { focusNode(el); }
      });
      renderStructuralPanel(structural);
    }
  }

  /* ------------------------------------------------------------------ */
  /* breadcrumb                                                          */
  /* ------------------------------------------------------------------ */

  function updateBreadcrumb() {
    var bc = $('breadcrumb');
    if (state.mode === 'macro') {
      bc.innerHTML = '<span class="crumb current">全局</span>';
      return;
    }
    var stage = state.stageById[state.stageId];
    /* The breadcrumb says where you are; it is not a control.  The one
     * control is 「← 返回上一级」: it goes back one level, whatever that
     * level is -- the global map now, another stage once there is a
     * third level.  A deeper level only has to push its own view onto
     * the stack; this button and goBack() do not change. */
    bc.innerHTML = '<span class="crumb">全局</span>'
      + '<span class="crumb-sep">/</span>'
      + '<span class="crumb current">' + esc(stage ? stage.label : '') + '</span>'
      + '<button type="button" class="crumb back-up" data-nav="back"'
      + ' title="返回上一级">← 返回上一级</button>';
  }

  /* ------------------------------------------------------------------ */
  /* search                                                              */
  /* ------------------------------------------------------------------ */

  function computeMatches(query) {
    var q = query.trim().toLowerCase();
    if (!q) { return []; }
    var hits = [];
    function add(kind, id, label, extra) {
      if (String(label).toLowerCase().indexOf(q) >= 0
        || String(id).toLowerCase().indexOf(q) >= 0
        || String(extra || '').toLowerCase().indexOf(q) >= 0) {
        hits.push({ kind: kind, id: id, label: label });
      }
    }
    state.graph.stages.forEach(function (stage) {
      add('stage', stage.id, stage.label, stage.desc);
    });
    state.graph.phases.forEach(function (phase) {
      add('phase', phase.id, phase.label, phase.desc);
    });
    state.graph.structural_nodes.forEach(function (node) {
      add('structural', node.id, node.label, node.desc);
    });
    state.graph.workflows.forEach(function (workflow) {
      add('workflow', workflow.id, workflow.name, workflow.desc);
    });
    return hits;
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
    matches.forEach(function (hit) {
      var el = null;
      if (hit.kind === 'stage') { el = cy.getElementById(stageNodeId(hit.id)); }
      else if (hit.kind === 'phase') { el = cy.getElementById(phaseNodeId(hit.id)); }
      else if (hit.kind === 'structural') { el = cy.getElementById(structuralNodeId(hit.id)); }
      if (el && el.length) { matched = matched.merge(el); }
    });
    if (matched.length) {
      cy.elements().difference(matched).addClass('dim');
      matched.removeClass('dim').addClass('match');
    }
  }

  function totalSearchable() {
    if (!state.graph) { return 0; }
    return state.graph.stages.length + state.graph.phases.length
      + state.graph.structural_nodes.length + state.graph.workflows.length;
  }

  function updateSearchHint() {
    var query = $('search').value;
    var hint = $('search-hint');
    if (!query.trim()) {
      hint.textContent = state.graph
        ? state.graph.stats.stage_count + ' 阶段 / ' + state.graph.stats.phase_count + ' 相位'
        : '';
      return;
    }
    hint.textContent = state.matches.length + ' / ' + totalSearchable();
  }

  function jumpToFirstMatch() {
    if (!state.matches.length) { return; }
    var hit = state.matches[0];
    if (hit.kind === 'workflow') {
      /* the workflows live in the global overview; open it and scroll to
       * the one that was found */
      openGlobalDetail();
      var item = document.querySelector('#detail [data-workflow="' + hit.id + '"]');
      if (item && item.scrollIntoView) { item.scrollIntoView({ block: 'center' }); }
      return;
    }
    if (hit.kind === 'stage') { locate(hit.id); return; }
    if (hit.kind === 'phase') {
      var phase = state.phaseById[hit.id];
      if (!phase) { return; }
      state.selected = hit.id;
      enterStage(phase.stage, function () {
        var el = state.cy.getElementById(phaseNodeId(hit.id));
        if (el.length) { focusNode(el); }
      });
      renderPhasePanel(phase);
      return;
    }
    selectStructural(hit.id);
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
    if (kind === 'stage') {
      extra = '<b>' + esc(label) + '</b>' + (desc ? esc(desc) : '');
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
      var kind = node.data('kind');
      if (kind === 'stage') {
        var sid = node.data('sid');
        if (state.mode === 'macro') {
          /* In the macro view a click opens the stage's detail card next
           * to the card: the same stage again closes it, another stage
           * moves it.  The card's 「展开阶段」 button is the way into the
           * stage itself. */
          toggleStageDetail(sid, node);
          return;
        }
        enterStage(sid);
        selectStage(sid);
      } else if (kind === 'phase') {
        selectPhase(node.data('pid'));
      } else if (kind === 'structural') {
        selectStructural(node.data('xid'));
      }
    });

    /* A tap on the empty canvas closes the detail card. */
    cy.on('tap', function (event) {
      if (event.target === cy) { hideDetail(); }
    });

    cy.on('mouseover', 'node', function (event) {
      var node = event.target;
      if (node.data('kind') === 'bg') { return; }
      var macro = state.mode === 'macro';
      /* The focus mode: hovering a stage brings back every edge that
       * belongs to it -- the jumps and the ways back included. */
      if (macro && node.data('kind') === 'stage' && !state.focusPinned) {
        setFocus([node.data('sid')], false);
      }
      var keep = node.union(node.neighborhood());
      /* The macro view keeps its shape -- only the edges step back. */
      if (!macro) {
        cy.elements().difference(keep).addClass('dim');
      }
      node.addClass('hot');
      /* The edges of this node come forward, the rest of the map goes
       * further back -- one glance tells which way the node connects. */
      var edges = node.connectedEdges();
      edges.addClass('hot-edge');
      cy.edges().difference(edges).addClass('faded');
      showTooltip(event, node);
    });

    cy.on('mousemove', 'node', function (event) {
      moveTooltip(event);
    });

    cy.on('mouseout', 'node', function (event) {
      /* The pointer may have moved onto one of the stage's own edges --
       * then the focus stays where it is. */
      var related = event.relatedTarget;
      if (related && related.isEdge && related.isEdge()
        && state.focus[related.data('sid')]) {
        return;
      }
      cy.elements().removeClass('dim hot hot-edge faded');
      if (!state.focusPinned) { clearFocus(); }
      hideTooltip();
    });

    cy.on('zoom', function () { applySemanticZoom(); });

    cy.on('mouseover', 'edge', function (event) {
      var edge = event.target;
      /* Hovering an edge of the macro map focuses the two stages it
       * joins: their other edges come with it. */
      if (state.mode === 'macro' && edge.hasClass('kind-stage-edge')
        && !state.focusPinned) {
        setFocus([edge.data('sid'), edge.data('tid')], false);
      }
      var keep = edge.union(edge.source()).union(edge.target());
      if (state.mode !== 'macro') {
        cy.elements().difference(keep).addClass('dim');
      }
      var tip = $('tooltip');
      tip.innerHTML = '<b>' + esc(edge.data('tooltip') || edge.data('label') || '相位边') + '</b>';
      tip.hidden = false;
      moveTooltip(event);
    });

    cy.on('mouseout', 'edge', function () {
      cy.elements().removeClass('dim');
      if (!state.focusPinned) { clearFocus(); }
      hideTooltip();
    });

    /* Cytoscape only emits `mouseout` for moves *inside* its container, so
     * leaving the canvas altogether needs its own cleanup. */
    $('cy').addEventListener('mouseleave', function () {
      cy.elements().removeClass('dim hot hot-edge faded');
      if (!state.focusPinned) { clearFocus(); }
      hideTooltip();
    });
  }

  function bindDom() {
    $('breadcrumb').addEventListener('click', function (event) {
      var target = event.target;
      /* The breadcrumb itself is not a control -- it only says where the
       * reader is.  The single way back is the 「← 返回上一级」 button
       * next to it. */
      if (target && target.getAttribute && target.getAttribute('data-nav') === 'back') {
        goBack();
        clearFocus();
        hideDetail();
      }
    });

    /* The switch in the top bar: 「手动操作」 is *off* by default -- the
     * map draws the automatic flow -- and pressing it adds the moves an
     * operator makes by hand (the dashed lines). */
    var manual = $('toggle-manual');
    if (manual) {
      manual.addEventListener('click', function () {
        state.showManual = !state.showManual;
        manual.setAttribute('aria-pressed', state.showManual ? 'true' : 'false');
        if (state.showManual) { manual.classList.add('current'); }
        else { manual.classList.remove('current'); }
        applyEdgeVisibility();
        updateLegend();
      });
    }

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
        } else if (state.detailKind) {
          hideDetail();
        } else if (state.mode === 'stage') {
          /* the keyboard shortcut means the same thing as the button:
           * go back one level */
          goBack();
        } else if (state.focusPinned) {
          clearFocus();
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

  /* ------------------------------------------------------------------ */
  /* legend                                                              */
  /* ------------------------------------------------------------------ */

  /* The map draws one kind of line for the moves the machine makes and
   * another kind for the moves a person makes.  Everything else the
   * route may take -- a step forward, a jump over a stage, a lap of the
   * iteration loop -- is an automatic move, and all of them are solid. */
  var LEGEND_ITEMS = [
    { kind: 'solid', text: '实线＝自动流转（顺推 / 跳级 / 迭代循环）' },
    { kind: 'dashed', text: '虚线＝手动操作（停止 / 归档 / 重跑 / 重新入队 / 退回评审）' }
  ];

  /* Every edge of the map wears the same colour, so the legend draws the
   * line style instead of colours: one solid line and one dashed line,
   * both with the same arrow. */
  function legendSwatch(item) {
    var stroke = EDGE_COLOR;
    var head = '<path d="M0 0 L-5 -3 L-5 3 Z" fill="' + stroke + '"/>';
    var dash = item.kind === 'dashed' ? ' stroke-dasharray="5 3"' : '';
    return '<svg class="sw" viewBox="0 0 32 20" width="32" height="20" aria-hidden="true">'
      + '<path d="M2 10 H25" stroke="' + stroke + '" stroke-width="1.6" fill="none"' + dash + '/>'
      + '<g transform="translate(27 10)">' + head + '</g></svg>';
  }

  function renderLegend() {
    var box = $('legend');
    if (!box) { return; }
    var html = '<h2>边的走法</h2><ul>';
    LEGEND_ITEMS.forEach(function (item) {
      html += '<li>' + legendSwatch(item) + esc(item.text) + '</li>';
    });
    html += '</ul>';
    html += '<div class="note" id="legend-note"></div>';
    html += '<div class="note">点阶段＝就地展开详情（再点收起，点空白收起）</div>';
    html += '<div class="note">悬停任一阶段＝它的关联边高亮</div>';
    html += '<div class="note">全图边只有一种颜色，方向靠箭头</div>';
    html += '<div class="note">线不压在节点上，也不互相缠绕：线从卡片边缘可见处出入</div>';
    html += '<button type="button" class="legend-more" data-global-detail="1">'
      + '全局概况：' + state.graph.workflows.length + ' 条工作流 · 并发盘点</button>';
    box.innerHTML = html;
    var more = box.querySelectorAll('[data-global-detail]');
    for (var i = 0; i < more.length; i++) {
      more[i].addEventListener('click', openGlobalDetail);
    }
    updateLegend();
  }

  /* The legend explains the *macro* edge roles.  Inside a stage the edges
   * mean something else, so the legend steps aside.  The note says what
   * the picture on screen is showing right now. */
  function updateLegend() {
    var box = $('legend');
    if (!box) { return; }
    box.hidden = state.mode !== 'macro';
    if (state.mode !== 'macro') { return; }
    var note = $('legend-note');
    if (!note) { return; }
    if (state.showManual) {
      note.textContent = '手动操作：已打开——自动流转（实线）＋手动操作（虚线）';
    } else if (Object.keys(state.focus).length) {
      note.textContent = '聚焦：该阶段的关联边高亮，其余退到后面';
    } else {
      note.textContent = '默认：只画自动流转（实线）——手动操作（虚线）默认隐藏';
    }
  }

  function renderStats() {
    var stats = state.graph.stats;
    var hash = (state.graph.source_hash['plan_state.py'] || '').slice(0, 8);
    $('stats').textContent = stats.stage_count + ' stages / ' + stats.phase_count
      + ' phases / ' + stats.structural_node_count + ' structural nodes / '
      + stats.workflow_count + ' workflows / ' + stats.edge_count
      + ' edges · generated from ' + hash;
  }

  function init(graph) {
    state.graph = graph;
    graph.stages.forEach(function (stage) { state.stageById[stage.id] = stage; });
    graph.phases.forEach(function (phase) { state.phaseById[phase.id] = phase; });
    graph.structural_nodes.forEach(function (node) { state.structuralById[node.id] = node; });
    graph.workflows.forEach(function (workflow) { state.workflowById[workflow.id] = workflow; });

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
      cy: function () { return state.cy; },
      locate: locate,
      setFocus: setFocus,
      clearFocus: clearFocus,
      setShowManual: function (on) {
        state.showManual = !!on;
        applyEdgeVisibility();
        updateLegend();
      },
      openDetail: openDetail,
      hideDetail: hideDetail,
      openGlobalDetail: openGlobalDetail,
      lastLayout: function () { return state.lastLayout; },
      layoutOptions: stageLayoutOptions
    };

    bindCytoscape();
    renderStats();
    renderLegend();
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
