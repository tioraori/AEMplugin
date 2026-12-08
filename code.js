figma.showUI(__html__, { width: 1200, height: 700, themeColors: true });

var DIMS = {
  '1:1':  { w: 1080, h: 1080 },
  '4:3':  { w: 1440, h: 1080 },
  '16:9': { w: 1920, h: 1080 },
  '8:9':  { w: 1080, h: 1215 },
  '9:16': { w: 1080, h: 1920 },
  // Parallax Teaser breakpoint presets — checked by dimension proximity,
  // so they won't be accidentally snapped to a standard ratio.
  'PT-XL': { w: 3680, h: 4000 },
  'PT-M':  { w: 2878, h: 3500 },
  'PT-S':  { w: 1534, h: 2500 },
  'PT-XS': { w:  747, h: 2510 },
};

var CELL_GAP = 60;
var ROW_GAP  = 60;
var SEC_GAP  = 120;
var PADDING  = 80;
var HEADER_H = 140; // vertical space above image rows for ratio column labels

var RATIO_ORDER = ['1:1', '4:3', '16:9', '8:9', '9:16'];
var VALID_TYPES = ['FRAME', 'RECTANGLE', 'COMPONENT', 'INSTANCE', 'GROUP', 'VECTOR', 'ELLIPSE'];

function hasImageFill(node) {
  if (!node.fills || node.fills === figma.mixed) return false;
  return node.fills.some(function(f) { return f.type === 'IMAGE' && f.visible !== false; });
}

function getImageHash(node) {
  if (!node.fills || node.fills === figma.mixed) return null;
  var fill = node.fills.find(function(f) { return f.type === 'IMAGE'; });
  return fill ? fill.imageHash : null;
}

function hasVideoFill(node) {
  if (!node.fills || node.fills === figma.mixed) return false;
  return node.fills.some(function(f) { return f.type === 'VIDEO' && f.visible !== false; });
}

// True when the node has rounded corners. Exports here square them on a clone, but a Figma render
// link (what the AEM push hands to AEM) shows the frame as it is in the file.
function hasRoundedCorners(node) {
  if (node.cornerRadius === figma.mixed) return true;
  if (typeof node.cornerRadius === 'number' && node.cornerRadius > 0) return true;
  return ['topLeftRadius', 'topRightRadius', 'bottomLeftRadius', 'bottomRightRadius'].some(function(k) {
    return typeof node[k] === 'number' && node[k] > 0;
  });
}

function getVideoHash(node) {
  if (!node.fills || node.fills === figma.mixed) return null;
  var fill = node.fills.find(function(f) { return f.type === 'VIDEO'; });
  return fill ? fill.videoHash : null;
}

// Build an active ratio list that includes custom ratios and registers their DIMS.
function buildRatioList(customRatios) {
  var list = RATIO_ORDER.slice();
  if (customRatios && customRatios.length) {
    customRatios.forEach(function(r) {
      if (list.indexOf(r) < 0) {
        list.push(r);
        var parts = r.split(':');
        var rw = parseFloat(parts[0]);
        var rh = parseFloat(parts[1]);
        if (rw > 0 && rh > 0) {
          DIMS[r] = { w: Math.round(1080 * (rw / rh) / 2) * 2, h: 1080 };
        }
      }
    });
  }
  return list;
}

function gcd(a, b) { return b === 0 ? a : gcd(b, a % b); }

// Return the simplest small-integer ratio string (e.g. "3:2") that
// approximates the given width/height within 2%. Falls back to GCD of
// the raw pixel dimensions if no clean fraction is close enough.
function toNiceRatio(nw, nh) {
  var r = nw / nh;
  var bestNum = 1, bestDen = 1, bestDiff = Infinity;
  for (var den = 1; den <= 32; den++) {
    var num = Math.round(r * den);
    if (num < 1) continue;
    var diff = Math.abs(r - num / den);
    if (diff < bestDiff) { bestDiff = diff; bestNum = num; bestDen = den; }
  }
  if (bestDiff < 0.02) {
    var d = gcd(bestNum, bestDen);
    return (bestNum / d) + ':' + (bestDen / d);
  }
  var w = Math.round(nw), h = Math.round(nh);
  var d = gcd(w, h);
  return (w / d) + ':' + (h / d);
}

// Named presets whose dimensions are close to standard ratios and would be
// wrongly snapped without an explicit dimension-proximity check.
var NAMED_PRESETS = ['PT-XL', 'PT-M', 'PT-S', 'PT-XS'];

function detectRatio(node, ratioList) {
  var nw = node.width, nh = node.height;

  // Check named presets first by matching both dimensions within 15%,
  // so e.g. PT-XL (3680×4000) is never snapped to 1:1.
  for (var p = 0; p < NAMED_PRESETS.length; p++) {
    var key = NAMED_PRESETS[p];
    var pd  = DIMS[key];
    if (pd && Math.abs(nw - pd.w) / pd.w < 0.15 && Math.abs(nh - pd.h) / pd.h < 0.15) {
      return key;
    }
  }

  var r = nw / nh;
  ratioList = ratioList || RATIO_ORDER;
  var TOL = 0.10;
  for (var i = 0; i < ratioList.length; i++) {
    var parts = ratioList[i].split(':');
    var rw = parseFloat(parts[0]);
    var rh = parseFloat(parts[1]);
    if (rw > 0 && rh > 0 && Math.abs(r - rw / rh) < TOL) return ratioList[i];
  }
  // No exact match — keep the actual ratio as its own column, but size
  // the cell using the nearest standard ratio as a scale guide so the
  // cell height/width stays consistent with the rest of the grid.
  var closest = ratioList[0];
  var closestDiff = Infinity;
  for (var si = 0; si < ratioList.length; si++) {
    var parts = ratioList[si].split(':');
    var rw = parseFloat(parts[0]);
    var rh = parseFloat(parts[1]);
    if (rw > 0 && rh > 0) {
      var diff = Math.abs(r - rw / rh);
      if (diff < closestDiff) { closestDiff = diff; closest = ratioList[si]; }
    }
  }
  // Derive a clean small-integer ratio string for the actual dimensions.
  var rStr = toNiceRatio(nw, nh);
  if (!DIMS[rStr]) {
    // Size the custom cell by anchoring on the guide's dominant axis.
    var guide = DIMS[closest] || { w: 1080, h: 1080 };
    var cw, ch;
    if (r >= 1) {
      // Landscape or square: anchor on guide height, derive width from actual ratio.
      ch = guide.h;
      cw = Math.round(guide.h * r);
    } else {
      // Portrait: anchor on guide width, derive height from actual ratio.
      cw = guide.w;
      ch = Math.round(guide.w / r);
    }
    DIMS[rStr] = { w: cw, h: ch };
  }
  return rStr;
}

function cellW(ratio) { return DIMS[ratio] ? DIMS[ratio].w : 1080; }
function cellH(ratio) { return DIMS[ratio] ? DIMS[ratio].h : 1080; }

// Walk up the parent chain to find the topmost component/instance ancestor name.
// Catches both local COMPONENT masters and library INSTANCE placements.
// Falls back to the node's own name if nothing is found.
// Canonical component names shown as suggestions in the UI.
// If the cleaned Figma name starts with one of these (handles plurals /
// variant suffixes like "Content-Tiles" → "Content-Tile"), the canonical
// suggestion is used as the component name in filenames and frames.
var COMPONENT_SUGGESTIONS = [
  'Hero', 'Parallax-Teaser', 'Carousel', 'Editorial-Media',
  'Basic-Teaser', 'Editorial-Teaser', 'Content-Tile'
];

function getComponentName(node) {
  var compName = null;
  var topNode  = node;
  var n = node.parent;
  while (n && n.type !== 'PAGE') {
    topNode = n;
    if (n.type === 'COMPONENT' || n.type === 'COMPONENT_SET' || n.type === 'INSTANCE') {
      compName = n.name; // keep overwriting — ends up with the topmost one
    }
    n = n.parent;
  }
  // If no component/instance found at all, use the topmost frame (direct child of PAGE)
  var raw = (compName || topNode.name || node.name).trim();
  var name = raw.split(/[\/\\|]/)[0].trim().replace(/\s+/g, '-');
  name = name
    .replace(/^\.(FA|UK)-/i, '')  // leading .FA- or .UK- (dot-prefixed locale)
    .replace(/^(FA|UK)-/i, '')    // leading FA- or UK-
    .replace(/-UK$/i, '')         // trailing -UK
    .replace(/[-\s]*1er[-\s]+XL[-\s]+1440[-\s]*px/gi, '') // size suffix
    .replace(/-+$/, '');          // clean trailing dashes

  // Match against canonical suggestions (exact, plural, or variant suffix).
  var nameLower = name.toLowerCase();
  for (var si = 0; si < COMPONENT_SUGGESTIONS.length; si++) {
    var s = COMPONENT_SUGGESTIONS[si];
    var sLower = s.toLowerCase();
    if (nameLower === sLower ||
        nameLower.startsWith(sLower + '-') ||
        nameLower.startsWith(sLower + 's')) {
      return s;
    }
  }
  return name;
}

function getAbsolutePosition(node) {
  var x = 0, y = 0, n = node;
  while (n) {
    x += n.x || 0;
    y += n.y || 0;
    n = n.parent && n.parent.type !== 'PAGE' ? n.parent : null;
  }
  return { x: x, y: y };
}

function selectionBounds() {
  var sel = figma.currentPage.selection;
  if (!sel || sel.length === 0) return null;
  var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (var i = 0; i < sel.length; i++) {
    var p = getAbsolutePosition(sel[i]);
    minX = Math.min(minX, p.x);
    minY = Math.min(minY, p.y);
    maxX = Math.max(maxX, p.x + sel[i].width);
    maxY = Math.max(maxY, p.y + sel[i].height);
  }
  return { minX: minX, minY: minY, maxX: maxX, maxY: maxY };
}

function buildGroups(nodes, ratioList) {
  ratioList = ratioList || RATIO_ORDER;
  var positioned = nodes.map(function(n) {
    var pos = getAbsolutePosition(n);
    return { node: n, x: pos.x, y: pos.y };
  });
  positioned.sort(function(a, b) {
    if (Math.abs(a.y - b.y) > 100) return a.y - b.y;
    return a.x - b.x;
  });
  nodes = positioned.map(function(p) { return p.node; });

  var groups = [];
  var groupIndex = {};

  var PT_LABELS = { 'PT-XL': 'XL', 'PT-M': 'M', 'PT-S': 'S', 'PT-XS': 'XS' };

  for (var i = 0; i < nodes.length; i++) {
    var n = nodes[i];
    var hash     = getImageHash(n);
    var ratio    = detectRatio(n, ratioList);
    var compName = getComponentName(n);

    // PT-* frames always use "Parallax-Teaser" as the section name — the size
    // is already captured in the ratio key (PT-XL, PT-M …), so all breakpoints
    // of the same image share one group and generate as one row with 4 columns.
    var autoName = PT_LABELS[ratio] ? 'Parallax-Teaser' : compName;

    var item = {
      id: n.id,
      name: n.name,
      w: Math.round(n.width),
      h: Math.round(n.height),
      ratio: ratio,
      hasImage: hasImageFill(n),
      hasVideo: hasVideoFill(n),
      imageHash: hash,
    };

    // Key by hash+name so same image under different components stays separate.
    // PT-* frames without a direct image fill share a key by section name so
    // all 4 breakpoint sizes land in one group. Other hashless frames stay
    // separate (keyed by node ID).
    var groupKey = hash
      ? (hash + '||' + autoName)
      : (PT_LABELS[ratio] ? autoName : n.id);

    if (groupIndex[groupKey] !== undefined) {
      groups[groupIndex[groupKey]].items.push(item);
    } else {
      groupIndex[groupKey] = groups.length;
      groups.push({ items: [item], sectionName: autoName, autoNames: [autoName] });
    }
  }

  for (var g = 0; g < groups.length; g++) {
    groups[g].items.sort(function(a, b) {
      return ratioList.indexOf(a.ratio) - ratioList.indexOf(b.ratio);
    });
  }

  return groups;
}

function computeLayout(activeRatios) {
  activeRatios = activeRatios || RATIO_ORDER;
  var fullRowW = 0;
  for (var r = 0; r < activeRatios.length; r++) fullRowW += cellW(activeRatios[r]);
  fullRowW += (activeRatios.length - 1) * CELL_GAP;

  var MAX_ROW_H = 0;
  for (var r = 0; r < activeRatios.length; r++) {
    if (cellH(activeRatios[r]) > MAX_ROW_H) MAX_ROW_H = cellH(activeRatios[r]);
  }

  var IMG_GROUP_W = fullRowW + 2 * PADDING;
  var WRAP_W      = IMG_GROUP_W + 2 * SEC_GAP;
  return { fullRowW: fullRowW, MAX_ROW_H: MAX_ROW_H, IMG_GROUP_W: IMG_GROUP_W, WRAP_W: WRAP_W, activeRatios: activeRatios };
}

function ratioToName(r) { return r.replace(/:/g, '-'); }

function buildFrameName(model, page, component, letter, ratio, index) {
  var parts = [model, page, component, ratioToName(ratio), String(index)];
  return parts.filter(function(p) { return p && p.trim(); }).join('-');
}

async function placeImage(cell, cw, ch, matchItem, model, page, component, letter, ratio, index) {
  var node = figma.getNodeById(matchItem.id);
  if (!node) return false;

  figma.ui.postMessage({ type: 'status', text: 'Placing "' + node.name + '"…' });
  try {
    var scaleX = cw / node.width;
    var scaleY = ch / node.height;
    var exportScale = Math.min(Math.max(Math.ceil(Math.max(scaleX, scaleY)), 1), 4);

    var clone = node.clone();
    figma.currentPage.appendChild(clone);
    if (typeof clone.cornerRadius !== 'undefined') clone.cornerRadius = 0;
    if (typeof clone.topLeftRadius !== 'undefined') {
      clone.topLeftRadius = 0; clone.topRightRadius = 0;
      clone.bottomLeftRadius = 0; clone.bottomRightRadius = 0;
    }
    var bytes = await clone.exportAsync({ format: 'PNG', constraint: { type: 'SCALE', value: exportScale } });
    clone.remove();

    var imgRect = figma.createRectangle();
    cell.appendChild(imgRect);
    imgRect.name = buildFrameName(model, page, component, letter, ratio, index);
    imgRect.resize(cw, ch);
    imgRect.x = 0;
    imgRect.y = 0;
    imgRect.cornerRadius = 0;
    imgRect.fills = [{ type: 'IMAGE', imageHash: figma.createImage(bytes).hash, scaleMode: 'FILL' }];
    return true;
  } catch (err) {
    cell.fills = [{ type: 'SOLID', color: { r: 0.3, g: 0.3, b: 0.3 } }];
    return false;
  }
}

// Shared scan helper: builds groups, optionally merges with existing, generates thumbnails.
async function doScan(nodes, ratioList, existingGroups) {
  var groups = buildGroups(nodes, ratioList);

  if (existingGroups && existingGroups.length > 0) {
    // Key existing groups by hash+sectionName so same image under a different
    // component name is treated as a distinct group.
    var existingKeys = {};
    existingGroups.forEach(function(g) {
      g.items.forEach(function(item) {
        if (item.imageHash) existingKeys[item.imageHash + '||' + (g.sectionName || '')] = true;
      });
    });
    var newOnly = groups.filter(function(g) {
      return !g.items.every(function(item) {
        return item.imageHash && existingKeys[item.imageHash + '||' + (g.sectionName || '')];
      });
    });
    groups = existingGroups.concat(newOnly);
  }

  for (var g = 0; g < groups.length; g++) {
    if (groups[g].thumbnail) continue;
    var previewNode = figma.getNodeById(groups[g].items[0].id);
    if (previewNode) {
      try {
        var thumbBytes = await previewNode.exportAsync({ format: 'PNG', constraint: { type: 'WIDTH', value: 120 } });
        var binary = '';
        for (var b = 0; b < thumbBytes.length; b++) binary += String.fromCharCode(thumbBytes[b]);
        groups[g].thumbnail = 'data:image/png;base64,' + btoa(binary);
      } catch (e) {
        groups[g].thumbnail = null;
      }
    }
  }

  return groups;
}

// ── Startup ───────────────────────────────────────────────────────────────────
// The AEM push asks Figma's REST API to render frames, which needs this file's key and the person's
// Figma access token. figma.fileKey needs "enablePrivatePluginApi" in manifest.json; if it's missing,
// a file link the person pasted is kept in this file's plugin data instead.
(async function sendAemSetup() {
  var fileKey = '';
  try { fileKey = figma.fileKey || figma.root.getPluginData('figmaFileKey') || ''; } catch (e) {}
  var token = '';
  try { token = (await figma.clientStorage.getAsync('figmaToken')) || ''; } catch (e) {}
  figma.ui.postMessage({ type: 'aem-setup', fileKey: fileKey, figmaToken: token });
})();

figma.clientStorage.getAsync('prefs').then(async function(prefs) {
  if (prefs) figma.ui.postMessage({ type: 'prefs', model: prefs.model || '', page: prefs.page || '' });

  // Auto-scan if frames are already selected when the plugin opens.
  var selection = figma.currentPage.selection;
  if (selection && selection.length > 0) {
    var valid = selection.filter(function(n) { return VALID_TYPES.includes(n.type); });
    if (valid.length > 0) {
      var groups = await doScan(valid, RATIO_ORDER, null);
      figma.ui.postMessage({ type: 'groups', groups: groups, autoScanned: true });
      try { await figma.clientStorage.setAsync('groups', groups); } catch(e) {}
      return;
    }
  }

  // No selection — restore last session's groups from storage.
  try {
    var saved = await figma.clientStorage.getAsync('groups');
    if (saved && saved.length > 0) {
      figma.ui.postMessage({ type: 'groups', groups: saved, restored: true });
    }
  } catch(e) {}
}).catch(function() {});

figma.ui.onmessage = async function(msg) {

  // ── AEM PUSH SETUP ──────────────────────────────────────────────────────────
  // The Figma access token stays in this person's local plugin storage (not in the file).
  if (msg.type === 'save-figma-token') {
    if (msg.token) await figma.clientStorage.setAsync('figmaToken', String(msg.token));
    else await figma.clientStorage.deleteAsync('figmaToken');
    return;
  }
  if (msg.type === 'save-file-key') {
    try { figma.root.setPluginData('figmaFileKey', String(msg.fileKey || '')); } catch (e) {}
    return;
  }

  // ── SAVE PREFS ──────────────────────────────────────────────────────────────
  if (msg.type === 'save-prefs') {
    figma.clientStorage.setAsync('prefs', { model: msg.model || '', page: msg.page || '' }).catch(function() {});
    return;
  }

  // ── LOCATE GROUP ─────────────────────────────────────────────────────────────
  if (msg.type === 'locate-group') {
    var nodes = (msg.nodeIds || []).map(function(id) { return figma.getNodeById(id); }).filter(Boolean);
    if (nodes.length > 0) {
      figma.currentPage.selection = nodes;
      figma.viewport.scrollAndZoomIntoView(nodes);
    }
    return;
  }

  // ── SCAN ────────────────────────────────────────────────────────────────────
  if (msg.type === 'scan') {
    var selection = figma.currentPage.selection;
    if (selection.length === 0) {
      figma.ui.postMessage({ type: 'error', text: 'Select at least one image container first.' });
      return;
    }
    var valid = selection.filter(function(n) { return VALID_TYPES.includes(n.type); });
    if (valid.length === 0) {
      figma.ui.postMessage({ type: 'error', text: 'No valid image containers in selection.' });
      return;
    }

    var ratioList = buildRatioList(msg.customRatios);
    var groups = await doScan(valid, ratioList, msg.existingGroups || null);

    figma.ui.postMessage({ type: 'groups', groups: groups });
    try { await figma.clientStorage.setAsync('groups', groups); } catch(e) {}
    return;
  }

  // ── GENERATE ────────────────────────────────────────────────────────────────
  if (msg.type === 'generate') {
    var groups = msg.groups;
    var model  = msg.model || '';
    var page   = msg.page  || '';
    if (!groups || groups.length === 0) return;

    var allRatios = buildRatioList(msg.customRatios);
    var bounds = selectionBounds();
    figma.ui.postMessage({ type: 'status', text: 'Building layout…' });

    // Collect every ratio that appears in the scanned items, including any
    // auto-detected non-standard ones (e.g. 32:9 from a Parallax Teaser).
    var itemRatios = [];
    groups.forEach(function(g) {
      g.items.forEach(function(item) {
        if (itemRatios.indexOf(item.ratio) === -1) itemRatios.push(item.ratio);
      });
    });
    itemRatios.forEach(function(r) {
      if (allRatios.indexOf(r) === -1) allRatios.push(r);
    });

    var activeRatios = allRatios.filter(function(ratio) {
      return groups.some(function(g) {
        return g.items.some(function(item) { return item.ratio === ratio; });
      });
    });
    if (activeRatios.length === 0) activeRatios = allRatios;

    // Sort widest-first so columns read left-to-right landscape → portrait.
    function ratioVal(s) {
      var p = s.split(':');
      var v = parseFloat(p[0]) / parseFloat(p[1]);
      if (isNaN(v) && DIMS[s]) v = DIMS[s].w / DIMS[s].h;
      return isNaN(v) ? 1 : v;
    }
    activeRatios.sort(function(a, b) { return ratioVal(b) - ratioVal(a); });

    var layout      = computeLayout(activeRatios);
    var fullRowW    = layout.fullRowW;
    var MAX_ROW_H   = layout.MAX_ROW_H;
    var IMG_GROUP_W = layout.IMG_GROUP_W;
    var WRAP_W      = layout.WRAP_W;
    var IMG_GROUP_X = (WRAP_W - IMG_GROUP_W) / 2;

    var sectionOrder = [];
    var sectionMap   = {};
    for (var g = 0; g < groups.length; g++) {
      var sec = groups[g].sectionName || 'Untitled';
      if (!sectionMap[sec]) { sectionMap[sec] = []; sectionOrder.push(sec); }
      sectionMap[sec].push(groups[g]);
    }

    await figma.loadFontAsync({ family: 'Inter', style: 'Semi Bold' });
    await figma.loadFontAsync({ family: 'Inter', style: 'Regular' });

    var wrapper = figma.createFrame();
    wrapper.name = [model, page].filter(function(p) { return p && p.trim(); }).join('-') || 'Asset Spec';
    wrapper.layoutMode = 'NONE';
    wrapper.resize(WRAP_W, 100000);
    wrapper.fills = [{ type: 'SOLID', color: { r: 43/255, g: 43/255, b: 43/255 } }];
    wrapper.cornerRadius = 0;
    wrapper.clipsContent = false;

    if (bounds) {
      wrapper.x = Math.round(bounds.maxX + 200);
      wrapper.y = Math.round(bounds.minY);
    } else {
      var vb = figma.viewport.bounds;
      wrapper.x = Math.round(vb.x + vb.width * 0.05);
      wrapper.y = Math.round(vb.y + vb.height * 0.05);
    }

    figma.currentPage.appendChild(wrapper);

    var curY = PADDING;
    var rowFrameIds   = {};
    var usedRatiosSet = {};
    var globalGroupIdx = 0;

    // Precompute x-offsets for each ratio column (relative to the PADDING left origin).
    var colOffsets = [];
    var ox = 0;
    for (var r = 0; r < activeRatios.length; r++) {
      colOffsets.push(ox);
      ox += cellW(activeRatios[r]) + CELL_GAP;
    }

    for (var s = 0; s < sectionOrder.length; s++) {
      var secName   = sectionOrder[s];
      var secGroups = sectionMap[secName];
      var numRows   = secGroups.length;
      var imgGroupH = PADDING + HEADER_H + numRows * MAX_ROW_H + (numRows - 1) * ROW_GAP + PADDING;

      var imgGroup = figma.createFrame();
      wrapper.appendChild(imgGroup);
      imgGroup.name = 'Image Group';
      imgGroup.layoutMode = 'NONE';
      imgGroup.resize(IMG_GROUP_W, imgGroupH);
      imgGroup.x = IMG_GROUP_X;
      imgGroup.y = curY;
      imgGroup.fills = [{ type: 'SOLID', color: { r: 0.17, g: 0.17, b: 0.17 } }];
      imgGroup.cornerRadius = 0;
      imgGroup.clipsContent = true;

      // Section name label at top of the image group
      var secLabel = figma.createText();
      imgGroup.appendChild(secLabel);
      secLabel.fontName = { family: 'Inter', style: 'Semi Bold' };
      secLabel.fontSize = 56;
      secLabel.characters = secName;
      secLabel.fills = [{ type: 'SOLID', color: { r: 1, g: 1, b: 1 } }];
      secLabel.x = PADDING;
      secLabel.y = 20;

      // Column ratio headers — one label per active column
      for (var r = 0; r < activeRatios.length; r++) {
        var hdrLabel = figma.createText();
        imgGroup.appendChild(hdrLabel);
        hdrLabel.fontName = { family: 'Inter', style: 'Regular' };
        hdrLabel.fontSize = 44;
        hdrLabel.characters = activeRatios[r];
        hdrLabel.fills = [{ type: 'SOLID', color: { r: 0.5, g: 0.5, b: 0.5 } }];
        hdrLabel.x = PADDING + colOffsets[r];
        hdrLabel.y = 96;
      }

      var rowY = PADDING + HEADER_H;
      var instanceCounter = {};

      for (var g = 0; g < secGroups.length; g++) {
        var group     = secGroups[g];
        var component = group.sectionName || 'Component';
        var letter    = String.fromCharCode(65 + g);

        var rowFrame = figma.createFrame();
        imgGroup.appendChild(rowFrame);
        rowFrame.name = 'Row-' + letter;
        rowFrame.layoutMode = 'NONE';
        rowFrame.resize(fullRowW, MAX_ROW_H);
        rowFrame.x = PADDING;
        rowFrame.y = rowY;
        rowFrame.fills = [];
        rowFrame.cornerRadius = 0;

        rowFrameIds[globalGroupIdx] = rowFrame.id;
        globalGroupIdx++;

        var slotX = 0;
        for (var r = 0; r < activeRatios.length; r++) {
          var ratio = activeRatios[r];
          var cw = cellW(ratio);
          var ch = cellH(ratio);

          if (!instanceCounter[ratio]) instanceCounter[ratio] = 1;
          var instanceIndex = instanceCounter[ratio]++;

          var matchItem = null;
          for (var k = 0; k < group.items.length; k++) {
            if (group.items[k].ratio === ratio) { matchItem = group.items[k]; break; }
          }

          if (!matchItem) {
            slotX += cw + CELL_GAP;
            continue;
          }

          var cell = figma.createFrame();
          rowFrame.appendChild(cell);
          cell.name = buildFrameName(model, page, component, letter, ratio, instanceIndex);
          cell.resize(cw, ch);
          cell.x = slotX;
          cell.y = 0;
          cell.cornerRadius = 0;
          cell.clipsContent = true;
          cell.fills = [];

          var placed = await placeImage(cell, cw, ch, matchItem, model, page, component, letter, ratio, instanceIndex);
          if (placed) usedRatiosSet[ratio] = true;

          slotX += cw + CELL_GAP;
        }

        rowY += MAX_ROW_H + ROW_GAP;
      }

      curY += imgGroupH + (s < sectionOrder.length - 1 ? SEC_GAP : 0);
    }

    wrapper.clipsContent = true;
    wrapper.resize(WRAP_W, curY + PADDING);
    figma.currentPage.selection = [wrapper];
    figma.viewport.scrollAndZoomIntoView([wrapper]);

    // Bundle all node creations into a single undo step.
    figma.commitUndo();

    var usedRatios = activeRatios.filter(function(r) { return usedRatiosSet[r]; });
    figma.ui.postMessage({ type: 'done', count: groups.length, rowFrameIds: rowFrameIds, usedRatios: usedRatios });
    return;
  }

  // ── REGENERATE GROUP ────────────────────────────────────────────────────────
  if (msg.type === 'regenerate-group') {
    var rowNode = figma.getNodeById(msg.rowFrameId);
    if (!rowNode) {
      figma.ui.postMessage({ type: 'error', text: 'Row frame not found — run Generate again first.' });
      return;
    }

    var group      = msg.group;
    var model      = msg.model || '';
    var page       = msg.page  || '';
    var letter     = rowNode.name.replace('Row-', '') || 'A';
    var component  = group.sectionName || 'Component';
    var regenRatios = msg.usedRatios && msg.usedRatios.length ? msg.usedRatios : RATIO_ORDER;
    buildRatioList(msg.customRatios); // ensure DIMS populated for custom ratios

    while (rowNode.children.length > 0) rowNode.children[0].remove();

    var slotX = 0;
    for (var r = 0; r < regenRatios.length; r++) {
      var ratio = regenRatios[r];
      var cw = cellW(ratio);
      var ch = cellH(ratio);

      var matchItem = null;
      for (var k = 0; k < group.items.length; k++) {
        if (group.items[k].ratio === ratio) { matchItem = group.items[k]; break; }
      }

      if (!matchItem) { slotX += cw + CELL_GAP; continue; }

      var cell = figma.createFrame();
      rowNode.appendChild(cell);
      cell.name = buildFrameName(model, page, component, letter, ratio, 1);
      cell.resize(cw, ch);
      cell.x = slotX;
      cell.y = 0;
      cell.cornerRadius = 0;
      cell.clipsContent = true;
      cell.fills = [];

      await placeImage(cell, cw, ch, matchItem, model, page, component, letter, ratio, 1);
      slotX += cw + CELL_GAP;
    }

    figma.commitUndo();
    figma.ui.postMessage({ type: 'regenerate-done', rowFrameId: msg.rowFrameId });
    return;
  }

  // ── EXPORT SEND ─────────────────────────────────────────────────────────────
  // ── DIRECT EXPORT (scan without generate) ──────────────────────────────────
  // Exports original scanned nodes using node IDs from groups, same quality
  // as the generate flow (clone to page, zero corners, scale from DIMS).
  if (msg.type === 'export-send-direct') {
    var directItems = msg.items || [];
    var dModel = msg.model || '';
    var dPage  = msg.page  || '';

    if (directItems.length === 0) {
      figma.ui.postMessage({ type: 'export-error', text: 'No scanned assets to export.' });
      return;
    }

    figma.ui.postMessage({ type: 'export-start', total: directItems.length });

    for (var di = 0; di < directItems.length; di++) {
      var dItem = directItems[di];
      var dNode = figma.getNodeById(dItem.nodeId);
      var dName = buildFrameName(dModel, dPage, dItem.component, dItem.letter, dItem.ratio, dItem.index);
      figma.ui.postMessage({ type: 'export-progress', name: dName });

      if (!dNode) {
        figma.ui.postMessage({ type: 'export-item-error', name: dName, error: 'Node no longer exists on canvas' });
        continue;
      }

      if (dItem.isVideo) {
        var vHash = getVideoHash(dNode);
        var vSent = false;
        if (vHash) {
          try {
            var vImg = figma.getImageByHash(vHash);
            if (vImg) {
              var vBytes = await vImg.getBytesAsync();
              if (vBytes && vBytes.length > 100) {
                var vBin = '';
                for (var vb = 0; vb < vBytes.length; vb++) vBin += String.fromCharCode(vBytes[vb]);
                figma.ui.postMessage({
                  type: 'export-item',
                  cellName: dName,
                  pngBase64: btoa(vBin),
                  origKB: Math.round(vBytes.length / 1024),
                  assetType: 'video',
                  nodeId: dNode.id,
                  scale: 1,
                });
                vSent = true;
              }
            }
          } catch(ve) {}
        }
        if (!vSent) {
          figma.ui.postMessage({ type: 'export-video-placeholder', name: dName, nodeId: dNode.id });
        }
      } else {
        var dClone = null;
        try {
          var tw = cellW(dItem.ratio), th = cellH(dItem.ratio);
          var dScale = Math.min(Math.max(Math.ceil(Math.max(tw / dNode.width, th / dNode.height)), 1), 4);

          dClone = dNode.clone();
          figma.currentPage.appendChild(dClone);
          if (typeof dClone.cornerRadius !== 'undefined') dClone.cornerRadius = 0;
          if (typeof dClone.topLeftRadius !== 'undefined') dClone.topLeftRadius = 0;
          if (typeof dClone.topRightRadius !== 'undefined') dClone.topRightRadius = 0;
          if (typeof dClone.bottomLeftRadius !== 'undefined') dClone.bottomLeftRadius = 0;
          if (typeof dClone.bottomRightRadius !== 'undefined') dClone.bottomRightRadius = 0;

          var dBytes = await dClone.exportAsync({ format: 'PNG', constraint: { type: 'SCALE', value: dScale } });
          dClone.remove(); dClone = null;

          var dBin = '';
          for (var db = 0; db < dBytes.length; db++) dBin += String.fromCharCode(dBytes[db]);
          figma.ui.postMessage({ type: 'export-item', cellName: dName, pngBase64: btoa(dBin), origKB: Math.round(dBytes.length / 1024),
                                 nodeId: dNode.id, scale: dScale, rounded: hasRoundedCorners(dNode) });
        } catch (dErr) {
          try { if (dClone) { dClone.remove(); dClone = null; } } catch (e2) {}
          figma.ui.postMessage({ type: 'export-item-error', name: dName, error: dErr.message || 'export failed' });
        }
      }
    }

    figma.ui.postMessage({ type: 'export-complete' });
    return;
  }

  if (msg.type === 'export-send') {
    var rowFrameIdsMap = msg.rowFrameIds || {};
    var exportScale    = msg.exportScale || 1;
    var ids = Object.keys(rowFrameIdsMap);

    if (ids.length === 0) {
      figma.ui.postMessage({ type: 'export-error', text: 'No generated layout found — run Generate first.' });
      return;
    }

    var cells = [];
    for (var i = 0; i < ids.length; i++) {
      var rfNode = figma.getNodeById(rowFrameIdsMap[ids[i]]);
      if (!rfNode) continue;
      for (var c = 0; c < rfNode.children.length; c++) {
        var cellNode = rfNode.children[c];
        if (!cellNode.children || cellNode.children.length === 0) continue;
        for (var ci = 0; ci < cellNode.children.length; ci++) {
          var child = cellNode.children[ci];
          if (child.fills && child.fills !== figma.mixed &&
              child.fills.some(function(f) { return f.type === 'IMAGE'; })) {
            cells.push({ node: child, name: child.name });
            break;
          }
        }
      }
    }

    if (cells.length === 0) {
      figma.ui.postMessage({ type: 'export-error', text: 'No image cells found in the generated layout.' });
      return;
    }

    figma.ui.postMessage({ type: 'export-start', total: cells.length });

    for (var i = 0; i < cells.length; i++) {
      var cellItem = cells[i];
      figma.ui.postMessage({ type: 'export-progress', name: cellItem.name });
      try {
        var bytes = await cellItem.node.exportAsync({ format: 'PNG', constraint: { type: 'SCALE', value: exportScale } });
        var binary = '';
        for (var b = 0; b < bytes.length; b++) binary += String.fromCharCode(bytes[b]);
        figma.ui.postMessage({
          type: 'export-item',
          cellName: cellItem.name,
          pngBase64: btoa(binary),
          origKB: Math.round(bytes.length / 1024),
          nodeId: cellItem.node.id,
          scale: exportScale,
          rounded: hasRoundedCorners(cellItem.node),
        });
      } catch (err) {
        figma.ui.postMessage({ type: 'export-item-error', name: cellItem.name, error: err.message || 'export failed' });
      }
    }

    figma.ui.postMessage({ type: 'export-complete' });
    return;
  }

  // ── SCAN FOR EXPORT ────────────────────────────────────────────────────────
  // Walk the current selection for image-fill nodes and export each as PNG
  // using the same quality/crop/naming rules as the Generate flow:
  //   • clone onto the page (removes parent clipping)
  //   • zero all corner radii on the clone
  //   • compute exportScale the same way placeImage does (target DIMS vs node size)
  //   • name with buildFrameName(model, page, component, letter, ratio, 1)
  if (msg.type === 'scan-for-export') {
    var selection = figma.currentPage.selection;
    if (selection.length === 0) {
      figma.ui.postMessage({ type: 'scan-export-error', text: 'Select at least one frame first.' });
      return;
    }

    var model = msg.model || '';
    var page  = msg.page  || '';
    var ratioList = buildRatioList(msg.customRatios);

    // assetNodes entries: { node, assetType: 'image'|'video' }
    var assetNodes = [];
    var seen = {};

    function walkForAssets(node, depth) {
      if (depth > 8 || seen[node.id]) return;
      seen[node.id] = true;
      if (hasImageFill(node)) {
        assetNodes.push({ node: node, assetType: 'image' });
        return;
      }
      if (hasVideoFill(node)) {
        assetNodes.push({ node: node, assetType: 'video' });
        return;
      }
      if ('children' in node) {
        for (var i = 0; i < node.children.length; i++) {
          walkForAssets(node.children[i], depth + 1);
        }
      }
    }

    for (var i = 0; i < selection.length; i++) {
      var sel = selection[i];
      if (hasImageFill(sel)) {
        if (!seen[sel.id]) { seen[sel.id] = true; assetNodes.push({ node: sel, assetType: 'image' }); }
      } else if (hasVideoFill(sel)) {
        if (!seen[sel.id]) { seen[sel.id] = true; assetNodes.push({ node: sel, assetType: 'video' }); }
      } else if ('children' in sel) {
        for (var j = 0; j < sel.children.length; j++) {
          walkForAssets(sel.children[j], 0);
        }
      }
    }

    // No fills found — fall back to exporting each selected frame directly as image
    if (assetNodes.length === 0) {
      var valid = selection.filter(function(n) { return VALID_TYPES.includes(n.type); });
      if (valid.length === 0) {
        figma.ui.postMessage({ type: 'scan-export-error', text: 'No image or video assets found in selection.' });
        return;
      }
      assetNodes = valid.map(function(n) { return { node: n, assetType: 'image' }; });
    }

    figma.ui.postMessage({ type: 'scan-export-start', total: assetNodes.length });

    for (var i = 0; i < assetNodes.length; i++) {
      var entry     = assetNodes[i];
      var n         = entry.node;
      var assetType = entry.assetType;
      var letter    = String.fromCharCode(65 + i);
      var component = getComponentName(n);
      var ratio     = detectRatio(n, ratioList);
      var frameName = buildFrameName(model, page, component, letter, ratio, 1);

      figma.ui.postMessage({ type: 'scan-export-progress', name: frameName, index: i + 1, total: assetNodes.length });
      var scanClone = null;
      try {
        if (assetType === 'video') {
          var vHash = getVideoHash(n);
          var vSent = false;
          if (vHash) {
            try {
              var vImg = figma.getImageByHash(vHash);
              if (vImg) {
                var vBytes = await vImg.getBytesAsync();
                if (vBytes && vBytes.length > 100) {
                  var vBin = '';
                  for (var vb = 0; vb < vBytes.length; vb++) vBin += String.fromCharCode(vBytes[vb]);
                  figma.ui.postMessage({
                    type: 'scan-export-item',
                    name: frameName,
                    pngBase64: btoa(vBin),
                    origBytes: vBytes.length,
                    assetType: 'video',
                    nodeId: n.id,
                    scale: 1,
                    width: Math.round(n.width),
                    height: Math.round(n.height),
                  });
                  vSent = true;
                }
              }
            } catch(ve) {}
          }
          if (!vSent) {
            figma.ui.postMessage({
              type: 'scan-export-item',
              name: frameName,
              pngBase64: '',
              origBytes: 0,
              assetType: 'video_placeholder',
              nodeId: n.id,
              videoHash: vHash || '',
              width: Math.round(n.width),
              height: Math.round(n.height),
            });
          }
        } else {
          // Image — clone onto page (removes parent clipping), then export PNG.
          var targetW     = cellW(ratio);
          var targetH     = cellH(ratio);
          var exportScale = Math.min(Math.max(Math.ceil(Math.max(targetW / n.width, targetH / n.height)), 1), 4);

          scanClone = n.clone();
          figma.currentPage.appendChild(scanClone);
          if (typeof scanClone.cornerRadius !== 'undefined') scanClone.cornerRadius = 0;
          if (typeof scanClone.topLeftRadius !== 'undefined') {
            scanClone.topLeftRadius = 0; scanClone.topRightRadius = 0;
            scanClone.bottomLeftRadius = 0; scanClone.bottomRightRadius = 0;
          }

          var bytes = await scanClone.exportAsync({ format: 'PNG', constraint: { type: 'SCALE', value: exportScale } });
          scanClone.remove(); scanClone = null;

          var binary = '';
          for (var b = 0; b < bytes.length; b++) binary += String.fromCharCode(bytes[b]);
          figma.ui.postMessage({
            type: 'scan-export-item',
            name: frameName,
            pngBase64: btoa(binary),
            origBytes: bytes.length,
            assetType: 'image',
            nodeId: n.id,
            scale: exportScale,
            rounded: hasRoundedCorners(n),
            width: Math.round(n.width),
            height: Math.round(n.height),
          });
        }
      } catch(err) {
        try { if (scanClone) { scanClone.remove(); scanClone = null; } } catch(e2) {}
        figma.ui.postMessage({ type: 'scan-export-item-error', name: frameName, error: err.message || 'export failed' });
      }
    }

    figma.ui.postMessage({ type: 'scan-export-complete', total: assetNodes.length });
    return;
  }

  if (msg.type === 'close') figma.closePlugin();
};
