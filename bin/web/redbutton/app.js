// Lulzycast red button (HbbTV 1.1.1 / CE-HTML, plain ES3: runs on old TV browsers).
// Hidden until RED is pressed (only RED is taken from the TV meanwhile); then the
// channel's teletext pages full screen. Digits: page number, up/down: next/previous
// page, left/right: subpages, colour keys: the page's links, OK: reveal, BACK: close.
var KEY = {
  RED: window.VK_RED || 403, GREEN: window.VK_GREEN || 404, YELLOW: window.VK_YELLOW || 405,
  BLUE: window.VK_BLUE || 406, UP: window.VK_UP || 38, DOWN: window.VK_DOWN || 40,
  LEFT: window.VK_LEFT || 37, RIGHT: window.VK_RIGHT || 39, ENTER: window.VK_ENTER || 13,
  BACK: window.VK_BACK || 461
};
// In a desktop browser (no coloured buttons) for testing: R G Y B, Esc = back.
var TESTKEY = { 82: KEY.RED, 71: KEY.GREEN, 89: KEY.YELLOW, 66: KEY.BLUE, 27: KEY.BACK };
var MASK_RED = 0x1, MASK_ALL = 0x1 | 0x2 | 0x4 | 0x8 | 0x10 | 0x100;
var rb = { app: null, ch: "", pages: [], cur: 100, sub: 0, data: null, entry: "", open: false,
           rotate: null, refresh: null, reveal: false };

function $(id) { return document.getElementById(id); }

function setKeys(mask) {
  try { rb.app.privateData.keyset.setValue(mask); } catch (e) {}
}

function get(url, ok, fail) {
  var x = new XMLHttpRequest();
  x.onreadystatechange = function () {
    if (x.readyState !== 4) return;
    if (x.status === 200 || (x.status === 0 && x.responseText)) {
      var d;
      try { d = window.JSON ? JSON.parse(x.responseText) : eval("(" + x.responseText + ")"); }
      catch (e) { if (fail) fail(); return; }
      ok(d);
    } else if (fail) { fail(); }
  };
  x.open("GET", url + "?t=" + new Date().getTime(), true);
  x.send(null);
}

function pad3(n) { n = String(n); while (n.length < 3) n = "0" + n; return n; }

function clock() {
  var d = new Date(), h = d.getHours(), m = d.getMinutes(), s = d.getSeconds();
  var t = (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
  var sp = $("tt").getElementsByTagName("span");
  for (var i = 0; i < sp.length; i++) if (sp[i].className === "clk") sp[i].innerHTML = t;
}

function headerNumber(text, entering) {
  // the first cells of the header row show the page number (or the digits being typed)
  var row = $("tt").firstChild;
  if (!row) return;
  var ems = row.getElementsByTagName("em");
  for (var i = 1; i < 4 && i < ems.length; i++) {
    ems[i].innerHTML = text.charAt(i - 1) || "-";
    ems[i].className = entering ? "ent" : "";
  }
}

function draw() {
  var d = rb.data;
  $("msg").innerHTML = "";
  if (!d || !d.sub || !d.sub.length) return;
  if (rb.sub >= d.sub.length) rb.sub = 0;
  $("tt").innerHTML = d.sub[rb.sub];
  $("scr").className = rb.reveal ? "rev" : "";
  clock();
  if (rb.entry) headerNumber(rb.entry, true);
}

function show(n, keepSub) {
  rb.cur = n;
  if (!keepSub) rb.sub = 0;
  get(rb.ch + "/" + n + ".json", function (d) {
    if (rb.cur !== n) return;
    rb.data = d;
    draw();
  }, function () {
    if (rb.cur !== n) return;
    rb.data = null;
    $("tt").innerHTML = "";
    $("msg").innerHTML = "Page " + n + " is not available";
  });
}

function step(dir) {
  var p = rb.pages, i;
  if (!p.length) return;
  for (i = 0; i < p.length; i++) if (p[i] >= rb.cur) break;
  if (dir > 0) i = (i < p.length && p[i] === rb.cur) ? i + 1 : i;
  else i = i - 1;
  if (i >= p.length) i = 0;
  if (i < 0) i = p.length - 1;
  show(p[i]);
}

function colourKey(k) {
  var links = (rb.data && rb.data.links) || [];
  if (links[k]) { show(links[k]); return; }
  if (k === 0) step(-1);                       // no links on this page: red/green = previous/next,
  else if (k === 1) step(1);                   // yellow = next hundred, blue = index (first page)
  else if (k === 2) show(rb.cur < 800 ? Math.floor(rb.cur / 100) * 100 + 100 : 100);
  else show(rb.first || 100);
}

function openText() {
  rb.open = true;
  setKeys(MASK_ALL);
  $("prompt").style.display = "none";
  $("scr").style.display = "block";
  get(rb.ch + "/index.json", function (d) {
    rb.pages = d.pages || [];
    rb.first = d.first || 100;
    show(rb.first);
  }, function () { $("msg").innerHTML = "Text is not available right now"; });
  rb.rotate = setInterval(function () {
    if (rb.data && rb.data.sub && rb.data.sub.length > 1 && !rb.entry) { rb.sub++; draw(); }
  }, 10000);
  rb.refresh = setInterval(function () {
    get(rb.ch + "/index.json", function (d) { rb.pages = d.pages || rb.pages; });
    if (!rb.entry) show(rb.cur, true);
  }, 30000);
  rb.tick = setInterval(clock, 1000);
}

function closeText() {
  rb.open = false;
  clearInterval(rb.rotate); clearInterval(rb.refresh); clearInterval(rb.tick);
  rb.entry = "";
  $("scr").style.display = "none";
  $("tt").innerHTML = "";
  setKeys(MASK_RED);
}

function onKey(e) {
  var k = TESTKEY[e.keyCode] || e.keyCode, used = true;
  if (!rb.open) {
    if (k === KEY.RED) openText(); else used = false;
  } else if (k >= 48 && k <= 57) {
    if (!(rb.entry === "" && (k === 48 || k === 57))) {   // pages 100-899
      rb.entry += String(k - 48);
      if (rb.entry.length === 3) { var n = parseInt(rb.entry, 10); rb.entry = ""; show(n); }
      else headerNumber(rb.entry, true);
    }
  } else if (k === KEY.UP) { step(1); }
  else if (k === KEY.DOWN) { step(-1); }
  else if (k === KEY.RIGHT) { if (rb.data && rb.data.sub) { rb.sub = (rb.sub + 1) % rb.data.sub.length; draw(); } }
  else if (k === KEY.LEFT) { if (rb.data && rb.data.sub) { rb.sub = (rb.sub + rb.data.sub.length - 1) % rb.data.sub.length; draw(); } }
  else if (k === KEY.RED) { colourKey(0); }
  else if (k === KEY.GREEN) { colourKey(1); }
  else if (k === KEY.YELLOW) { colourKey(2); }
  else if (k === KEY.BLUE) { colourKey(3); }
  else if (k === KEY.ENTER) { rb.reveal = !rb.reveal; draw(); }
  else if (k === KEY.BACK) { closeText(); }
  else used = false;
  if (used) { if (e.preventDefault) e.preventDefault(); return false; }
  return true;
}

function rbStart() {
  var q = String(window.location.search || "").replace(/^\?/, "").split("&");
  for (var i = 0; i < q.length; i++) if (q[i].indexOf("ch=") === 0) rb.ch = decodeURIComponent(q[i].substring(3));
  if (!rb.ch) rb.ch = String(window.location.hash || "").replace(/^#/, "");
  try {
    rb.app = $("appmgr").getOwnerApplication(document);
    rb.app.show();
  } catch (e) {}
  setKeys(MASK_RED);
  document.onkeydown = onKey;
  $("prompt").style.display = "block";
  setTimeout(function () { $("prompt").style.display = "none"; }, 10000);
}
