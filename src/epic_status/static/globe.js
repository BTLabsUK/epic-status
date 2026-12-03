/* The globe on the Market page: what 1 EPIC costs, pinned where each currency is used.
 *
 * A dotted sphere on a 2D canvas, turning slowly, with a few small labels at a time. The
 * labels are DOM (flag, code, price) so they take the page's type and theme; the canvas
 * carries only dots, pins and leaders. Nothing here is needed to read the page: the same
 * prices are in the server-rendered list inside the mount and in the tables below it, so
 * with no script, no canvas or no data the mount simply stays as the server sent it.
 *
 * Data: /static/globe.json (land mask and one place per currency, built by
 * tools/build_globe_data.py), the small flags in /static/flags-small/ (built by
 * tools/build_globe_flags.py) and the signed rates file the page's own API publishes.
 * Prices already in the document (`data-code` + `data-rate`) are used first, so the first
 * label does not wait for a request.
 *
 * It is decoration, so it is built to cost little and to give up quietly:
 * - it draws at most 30 frames a second, and nothing at all while the tab is hidden, the
 *   globe is scrolled out of view or it is paused: no frame callback and no timer is left
 *   running, and the rates file is not fetched either;
 * - the rates file is asked for by one request at a time, with a time limit, and after a
 *   failure the wait doubles (up to 16 minutes); a file that does not hold prices is ignored;
 * - anything that goes wrong for good (no data, no stylesheet, an error three times in a
 *   row) takes the globe out again and leaves the server-rendered list in its place.
 *
 * The page opens the mount as `is-pending`: an empty disc holds the globe's place (see
 * globe.css). The globe has until that wait's CSS animation ends to be drawn; after it
 * the list is shown and stays, so the panel changes once at most. Anything that makes the
 * globe give up earlier drops `is-pending` at once, so the list never waits for nothing.
 */
(function () {
  'use strict';

  var mount = document.querySelector('[data-rates-globe]');
  if (!mount) return;
  if (!window.requestAnimationFrame || !window.fetch || !window.TextDecoder) {
    mount.classList.remove('is-pending');
    return;
  }

  var DATA_URL = mount.getAttribute('data-globe-src') || '/static/globe.json';
  var RATES_URL = mount.getAttribute('data-rates-src') || '/api/v1/rates/latest.json';
  var FLAGS_URL = mount.getAttribute('data-flags-src') || '/static/flags-small/';

  var RAD = Math.PI / 180;
  var TILT = 16 * RAD; // latitude at the centre of the disc
  var SIN_T = Math.sin(TILT), COS_T = Math.cos(TILT);
  var SPEED = 2.4; // degrees of longitude per second
  var FRAME_GAP_MS = 26; // rest after a frame: the next lands 33 ms on, 30 frames a second
  var LIFE_MS = 5200; // how long one label stays
  var GAP_MS = 1100; // pause between two labels appearing
  var REST_MS = 70000; // a currency is not shown again before this
  var REFRESH_MS = 60000; // the rates file changes once a minute
  var REFRESH_MAX_MS = 16 * 60000; // the longest wait between two tries after failures
  var FETCH_MS = 10000; // a request that has not answered by then is dropped
  var MAX_FAULTS = 3; // errors in a row before the globe is taken out
  var MARGIN = 16; // canvas beyond the disc: room for a leader and a landing ring

  var reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  var stage, canvas, ctx, layer, button, caption;
  var dots = null; // Float32Array: sin(lat), cos(lat), sin(lon), cos(lon) per land dot
  var spots = null; // Float32Array: z, x, y per land dot, for the frame being drawn
  var places = [];
  var rates = {};
  var tags = []; // labels on screen
  var colours = {};
  var w = 0, h = 0, R = 0, cx = 0, cy = 0, dpr = 1;
  var ox = 0, oy = 0, cw = 0, ch = 0; // the canvas: a box around the disc, in stage pixels
  var capW = 0, capH = 0; // the corner the caption takes
  var lon0 = 0; // longitude at the centre of the disc, radians
  var alive = true, playing = !reduced, onScreen = true, dragging = false;
  var raf = 0, rest = 0, last = 0, lastSpawn = 0;
  var refreshTimer = 0, refreshing = false, refreshedAt = 0, failures = 0;
  var flagFails = 0, flagsOff = false;
  var faults = 0, warned = false;
  var undo = []; // what teardown has to take back
  var graceTimer = 0;

  /* ---------------------------------------------------------------- safety */

  // Drawing and fetching happen only while someone can see the globe.
  function awake() {
    return alive && onScreen && !document.hidden;
  }

  function warn(e) {
    if (warned) return;
    warned = true;
    if (window.console && console.warn) console.warn('Rates globe:', e);
  }

  function halt() {
    if (raf) window.cancelAnimationFrame(raf);
    window.clearTimeout(rest);
    raf = rest = 0;
  }

  // Take the globe out and leave the mount as the server sent it.
  function teardown() {
    alive = false;
    halt();
    window.clearTimeout(refreshTimer);
    refreshTimer = 0;
    for (var i = 0; i < undo.length; i++) {
      try { undo[i](); } catch (e) { /* nothing more to do about it */ }
    }
    undo = [];
    tags = [];
    window.clearTimeout(graceTimer);
    if (stage && stage.parentNode) stage.parentNode.removeChild(stage);
    mount.classList.remove('is-globe', 'is-pending');
  }

  // How long the page still holds the globe's place: what is left of the wait animation
  // (globe.css). No animation running means the wait is over, or never started because
  // the stylesheet is missing; either way the list is what shows.
  function graceLeft() {
    if (!mount.classList.contains('is-pending')) return 0;
    var total = parseFloat(getComputedStyle(mount).animationDuration) * 1000 || 3000;
    if (!mount.getAnimations) return Math.max(0, total - performance.now());
    var running = mount.getAnimations();
    for (var i = 0; i < running.length; i++) {
      if (/^rg-pending-(panel|frame)$/.test(running[i].animationName)) return Math.max(0, total - (running[i].currentTime || 0));
    }
    return 0;
  }

  // One line in the console for the first error, none after it. Only a frame that draws
  // clears the count, so a globe that keeps failing is gone within three tries.
  function fault(e) {
    warn(e);
    if (++faults >= MAX_FAULTS) teardown();
  }

  // Every callback the page or the browser calls goes through here.
  function guard(fn) {
    return function () {
      if (!alive) return;
      try {
        fn.apply(this, arguments);
      } catch (e) {
        fault(e);
      }
    };
  }

  /* ------------------------------------------------------------------ data */

  function seedFromDocument() {
    var rows = document.querySelectorAll('[data-code][data-rate]');
    for (var i = 0; i < rows.length; i++) {
      var v = parseFloat(rows[i].getAttribute('data-rate'));
      if (v > 0 && isFinite(v)) rates[rows[i].getAttribute('data-code').toLowerCase()] = v;
    }
  }

  function getJson(url) {
    var stop = window.AbortController ? new AbortController() : null;
    var timer = stop ? window.setTimeout(function () { stop.abort(); }, FETCH_MS) : 0;
    function done() { window.clearTimeout(timer); }
    var req = fetch(url, { credentials: 'omit', signal: stop ? stop.signal : undefined }).then(function (r) {
      if (!r.ok) throw new Error(url + ': ' + r.status);
      return r.json();
    });
    req.then(done, done);
    return req;
  }

  function priced() {
    for (var i = 0; i < places.length; i++) if (rates[places[i].code] > 0) return true;
    return false;
  }

  // Take the prices of a rates document; false when it holds none that can be shown.
  function takeRates(doc) {
    var src = doc && doc.rates, next = {}, n = 0;
    if (!src || typeof src !== 'object') return false;
    for (var i = 0; i < places.length; i++) {
      var v = src[places[i].code];
      if (typeof v === 'number' && isFinite(v) && v > 0) { next[places[i].code] = v; n++; }
    }
    if (!n) return false;
    rates = next;
    return true;
  }

  // The rates file is a DSSE envelope: the document is base64 JSON in `payload`. One
  // request at a time; whatever happens, what is shown stays and the next try is set.
  function refreshRates() {
    if (refreshing || !alive) return null;
    refreshing = true;
    window.clearTimeout(refreshTimer);
    refreshTimer = 0;
    return getJson(RATES_URL).then(function (envelope) {
      var bytes = Uint8Array.from(atob(envelope.payload), function (c) { return c.charCodeAt(0); });
      if (!takeRates(JSON.parse(new TextDecoder().decode(bytes)))) throw new Error('no prices');
      failures = 0;
      for (var i = 0; i < tags.length; i++) setValue(tags[i]);
    }).catch(function () {
      failures++;
    }).then(function () {
      refreshing = false;
      refreshedAt = performance.now();
      schedule();
    });
  }

  // The next look at the rates file: a minute after the last, longer after failures, at
  // once when the reader comes back to a globe whose prices are older than that.
  function schedule() {
    window.clearTimeout(refreshTimer);
    refreshTimer = 0;
    if (!stage || refreshing || !awake()) return;
    var wait = Math.min(REFRESH_MS * Math.pow(2, failures), REFRESH_MAX_MS);
    refreshTimer = window.setTimeout(refreshRates, Math.max(0, refreshedAt + wait - performance.now()));
  }

  function unpack(data) {
    var step = data && data.step;
    if (!(step >= 1 && step <= 10) || typeof data.land !== 'string' || !Array.isArray(data.places)) {
      throw new Error('globe data');
    }
    var bytes = atob(data.land);
    var rows = Math.round(180 / step), k = 0, out = [];
    for (var i = 0; i < rows; i++) {
      var lat = (-90 + (i + 0.5) * step) * RAD;
      var n = Math.max(1, Math.round(360 / step * Math.cos(lat)));
      for (var j = 0; j < n; j++, k++) {
        if (bytes.charCodeAt(k >> 3) & (1 << (k & 7))) {
          var lon = (-180 + (j + 0.5) * 360 / n) * RAD;
          out.push(Math.sin(lat), Math.cos(lat), Math.sin(lon), Math.cos(lon));
        }
      }
    }
    for (var m = 0; m < data.places.length; m++) {
      var p = data.places[m];
      if (!Array.isArray(p) || typeof p[0] !== 'string' || !/^[a-z0-9-]+$/.test(p[1]) ||
          typeof p[2] !== 'number' || typeof p[3] !== 'number') continue;
      places.push({
        code: p[0], flag: p[1], digits: p[4] >= 0 && p[4] <= 8 ? Math.floor(p[4]) : 2, popular: p[5] === 1,
        sinLat: Math.sin(p[2] * RAD), cosLat: Math.cos(p[2] * RAD), lon: p[3] * RAD,
        shownAt: -REST_MS, skipUntil: 0, noFlag: false
      });
    }
    if (!out.length || !places.length) throw new Error('globe data');
    dots = new Float32Array(out);
    spots = new Float32Array(out.length / 4 * 3);
  }

  /* ------------------------------------------------------------ projection */

  // Orthographic. Returns z (towards the reader, > 0 when on the near side) and leaves
  // the disc coordinates in px, py.
  var px = 0, py = 0;
  function project(sinLat, cosLat, sinDl, cosDl) {
    px = cx + R * cosLat * sinDl;
    py = cy - R * (COS_T * sinLat - SIN_T * cosLat * cosDl);
    return SIN_T * sinLat + COS_T * cosLat * cosDl;
  }

  function projectPlace(p) {
    var dl = p.lon - lon0;
    return project(p.sinLat, p.cosLat, Math.sin(dl), Math.cos(dl));
  }

  /* ---------------------------------------------------------------- labels */

  function formatPrice(v, digits) {
    var d = digits;
    if (v < 1) d = Math.min(8, Math.max(digits, Math.ceil(-Math.log(v) / Math.LN10) + 3));
    else if (v >= 10000) d = 0;
    return v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function setValue(tag) {
    var v = rates[tag.place.code];
    if (v > 0) tag.value.textContent = formatPrice(v, tag.place.digits);
  }

  function makeTag(place) {
    var el = document.createElement('div');
    el.className = 'rg-tag';
    el.setAttribute('translate', 'no'); // codes and figures, not words
    var flag = null;
    if (!flagsOff && !place.noFlag) {
      // The box only; the file is asked for once the label has a place (showFlag).
      flag = document.createElement('img');
      flag.className = 'rg-flag';
      flag.alt = '';
      flag.width = 16;
      flag.height = 12;
      flag.decoding = 'async';
      el.appendChild(flag);
    }
    var code = document.createElement('span');
    code.className = 'rg-code';
    code.textContent = place.code.toUpperCase();
    var value = document.createElement('span');
    value.className = 'rg-val';
    el.appendChild(code);
    el.appendChild(value);
    var tag = { place: place, el: el, flag: flag, value: value, born: 0, until: 0, left: false, up: true, tw: 0, th: 0, x: 0, y: 0 };
    setValue(tag);
    return tag;
  }

  // A flag that does not load leaves its label without one. Three in a row and no more
  // flags are asked for: the folder is not there.
  function showFlag(tag) {
    var img = tag.flag;
    if (!img) return;
    img.onload = function () { flagFails = 0; };
    img.onerror = function () {
      tag.place.noFlag = true;
      if (++flagFails >= 3) flagsOff = true;
      if (img.parentNode) img.parentNode.removeChild(img);
      tag.flag = null;
      if (tag.el.parentNode) tag.tw = tag.el.offsetWidth;
    };
    img.src = FLAGS_URL + tag.place.flag + '.png';
  }

  // Where a label sits for a pin at (x, y): off to one side, a short leader between.
  function tagBox(tag, x, y) {
    var dx = 12, dy = 12;
    tag.x = tag.left ? x - dx - tag.tw : x + dx;
    tag.y = tag.up ? y - dy - tag.th : y + dy;
  }

  function fits(tag) {
    if (tag.x < 2 || tag.y < 2 || tag.x + tag.tw > w - 2 || tag.y + tag.th > h - 2) return false;
    // Keep the corners with the caption and the pause button free.
    if (tag.x < capW + 8 && tag.y < capH + 6) return false;
    if (tag.x + tag.tw > w - 48 && tag.y + tag.th > h - 48) return false;
    for (var i = 0; i < tags.length; i++) {
      var o = tags[i];
      if (tag.x < o.x + o.tw + 8 && o.x < tag.x + tag.tw + 8 && tag.y < o.y + o.th + 6 && o.y < tag.y + tag.th + 6) return false;
    }
    return true;
  }

  function place(tag) {
    tag.el.style.transform = 'translate3d(' + Math.round(tag.x) + 'px,' + Math.round(tag.y) + 'px,0)';
  }

  function spawn(now, still) {
    var max = w < 420 ? 3 : 4;
    if (tags.length >= max) return false;
    // In motion, pins appear left of centre and ride towards it; standing still, anywhere
    // comfortably on the near side will do.
    var pool = [];
    for (var i = 0; i < places.length; i++) {
      var p = places[i];
      if (!(rates[p.code] > 0) || now - p.shownAt < REST_MS || now < p.skipUntil) continue;
      var z = projectPlace(p);
      var side = (px - cx) / R;
      if (z < 0.4 || (still ? Math.abs(side) > 0.8 : side < -0.8 || side > 0.5)) continue;
      pool.push(p);
      if (p.popular) pool.push(p, p, p, p, p);
    }
    for (var tries = 0; tries < 4 && pool.length; tries++) {
      var pick = pool[Math.floor(Math.random() * pool.length)];
      var tag = makeTag(pick);
      layer.appendChild(tag.el);
      tag.tw = tag.el.offsetWidth;
      tag.th = tag.el.offsetHeight;
      projectPlace(pick);
      // Prefer pointing away from the centre of the disc, then the other three corners.
      var left = px < cx, up = py < cy + R * 0.25;
      var corners = [[left, up], [left, !up], [!left, up], [!left, !up]];
      for (var c = 0; c < 4; c++) {
        tag.left = corners[c][0];
        tag.up = corners[c][1];
        tagBox(tag, px, py);
        if (fits(tag)) {
          tag.born = now;
          tag.until = still ? Infinity : now + LIFE_MS;
          pick.shownAt = now;
          place(tag);
          showFlag(tag);
          tag.el.offsetWidth; // so the fade starts from the hidden state
          tag.el.classList.add('is-on');
          tags.push(tag);
          return true;
        }
      }
      // No room beside this pin for now; leave it alone for a while.
      layer.removeChild(tag.el);
      pick.skipUntil = now + 4000;
      pool = pool.filter(function (q) { return q !== pick; });
    }
    return false;
  }

  function retire(tag) {
    tag.el.classList.remove('is-on');
    var el = tag.el;
    window.setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 400);
  }

  function clearTags() {
    for (var i = 0; i < tags.length; i++) retire(tags[i]);
    tags = [];
  }

  /* --------------------------------------------------------------- drawing */

  function readColours() {
    var s = getComputedStyle(stage);
    colours = {
      dot: s.getPropertyValue('--rg-dot').trim() || '#8a8a8a',
      rim: s.getPropertyValue('--rg-rim').trim() || '#33333d',
      disc: s.getPropertyValue('--rg-disc').trim() || '#131318',
      pin: s.getPropertyValue('--rg-pin').trim() || '#f6d471',
      lead: s.getPropertyValue('--rg-lead').trim() || '#8a8a8a'
    };
  }

  function resize() {
    var box = stage.getBoundingClientRect();
    if (!box.width || !box.height) return;
    w = box.width;
    h = box.height;
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    R = Math.max(40, Math.min(h / 2 - 10, w * 0.4));
    cx = w / 2;
    cy = h / 2;
    // The canvas covers the disc and a margin, not the whole stage: fewer pixels a frame.
    ox = Math.max(0, Math.floor(cx - R - MARGIN));
    oy = Math.max(0, Math.floor(cy - R - MARGIN));
    cw = Math.min(Math.ceil(w), Math.ceil(cx + R + MARGIN)) - ox;
    ch = Math.min(Math.ceil(h), Math.ceil(cy + R + MARGIN)) - oy;
    canvas.width = Math.round(cw * dpr);
    canvas.height = Math.round(ch * dpr);
    canvas.style.left = ox + 'px';
    canvas.style.top = oy + 'px';
    canvas.style.width = cw + 'px';
    canvas.style.height = ch + 'px';
    capW = caption.offsetLeft + caption.offsetWidth;
    capH = caption.offsetTop + caption.offsetHeight;
    if (reduced || !playing) { clearTags(); fillStill(); }
    draw(performance.now());
  }

  function draw(now) {
    if (!dots || !cw) return;
    ctx.setTransform(dpr, 0, 0, dpr, -ox * dpr, -oy * dpr);
    ctx.clearRect(ox, oy, cw, ch);

    ctx.beginPath();
    ctx.arc(cx, cy, R, 0, 2 * Math.PI);
    ctx.fillStyle = colours.disc;
    ctx.fill();
    ctx.lineWidth = 1;
    ctx.strokeStyle = colours.rim;
    ctx.stroke();

    // Land. Each dot is projected once, then drawn in three passes so dots fade towards
    // the limb without a state change per dot.
    var sin0 = Math.sin(lon0), cos0 = Math.cos(lon0);
    var size = R < 120 ? 1.5 : 1.8, half = size / 2;
    var i, j;
    for (i = 0, j = 0; i < dots.length; i += 4, j += 3) {
      var sinDl = dots[i + 2] * cos0 - dots[i + 3] * sin0;
      var cosDl = dots[i + 3] * cos0 + dots[i + 2] * sin0;
      var z = SIN_T * dots[i] + COS_T * dots[i + 1] * cosDl;
      spots[j] = z;
      if (z >= 0.02) {
        spots[j + 1] = cx + R * dots[i + 1] * sinDl - half;
        spots[j + 2] = cy - R * (COS_T * dots[i] - SIN_T * dots[i + 1] * cosDl) - half;
      }
    }
    ctx.fillStyle = colours.dot;
    for (var pass = 0; pass < 3; pass++) {
      var lo = pass === 0 ? 0.02 : pass === 1 ? 0.3 : 0.6, hi = pass === 0 ? 0.3 : pass === 1 ? 0.6 : 2;
      ctx.globalAlpha = pass === 0 ? 0.3 : pass === 1 ? 0.6 : 0.9;
      ctx.beginPath();
      for (j = 0; j < spots.length; j += 3) {
        if (spots[j] >= lo && spots[j] < hi) ctx.rect(spots[j + 1], spots[j + 2], size, size);
      }
      ctx.fill();
    }

    // Pins and leaders for the labels on screen.
    for (var t = 0; t < tags.length; t++) {
      var tag = tags[t];
      var zz = projectPlace(tag.place);
      var age = now - tag.born;
      var fade = Math.max(0, Math.min(1, age / 200, (tag.until - now) / 200, (zz - 0.12) * 6));
      tagBox(tag, px, py);
      place(tag);
      ctx.globalAlpha = fade * 0.55;
      ctx.beginPath();
      ctx.moveTo(px, py);
      ctx.lineTo(tag.left ? tag.x + tag.tw : tag.x, tag.up ? tag.y + tag.th : tag.y);
      ctx.strokeStyle = colours.lead;
      ctx.stroke();
      ctx.globalAlpha = fade;
      ctx.beginPath();
      ctx.arc(px, py, 2.5, 0, 2 * Math.PI);
      ctx.fillStyle = colours.pin;
      ctx.fill();
      // One ring as the pin lands.
      if (!reduced && age < 700) {
        var k = age / 700;
        ctx.globalAlpha = fade * (1 - k) * 0.7;
        ctx.beginPath();
        ctx.arc(px, py, 3 + 8 * k, 0, 2 * Math.PI);
        ctx.strokeStyle = colours.pin;
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;
  }

  /* ------------------------------------------------------------------ loop */

  function step(now, dt) {
    if (!dragging) lon0 -= SPEED * RAD * Math.min(dt, 100) / 1000;

    for (var i = tags.length - 1; i >= 0; i--) {
      var tag = tags[i];
      var gone = now >= tag.until || projectPlace(tag.place) < 0.12;
      if (!gone) {
        tagBox(tag, px, py);
        gone = tag.x < 0 || tag.y < 0 || tag.x + tag.tw > w || tag.y + tag.th > h ||
          (tag.x < capW && tag.y < capH);
      }
      if (gone) { retire(tag); tags.splice(i, 1); }
    }
    if (!dragging && now - lastSpawn > GAP_MS) {
      // A miss (nothing in view, or no room) waits a little before looking again.
      lastSpawn = spawn(now, false) ? now : now - GAP_MS + 400;
    }
    draw(now);
  }

  // One frame, then a rest, then the next frame the screen offers. Nothing is asked of the
  // browser between frames, and nothing at all once the globe is paused or out of sight.
  function frame(now) {
    raf = 0;
    if (!playing || !awake()) return;
    var dt = now - last;
    last = now;
    try {
      step(now, dt);
      faults = 0;
    } catch (e) {
      fault(e);
    }
    if (playing && awake()) rest = window.setTimeout(next, FRAME_GAP_MS);
  }

  function next() {
    rest = 0;
    if (playing && awake()) raf = window.requestAnimationFrame(frame);
  }

  function run() {
    if (raf || rest || !playing || !awake() || !dots) return;
    last = performance.now();
    raf = window.requestAnimationFrame(frame);
  }

  // The tab was hidden or shown, or the globe scrolled out of or into view.
  function wake() {
    if (awake()) run();
    else halt();
    schedule();
  }

  // Standing still (reduced motion, or paused): a fixed handful of labels, live values.
  function fillStill() {
    var now = performance.now();
    for (var i = 0; i < places.length; i++) { places[i].shownAt = -REST_MS; places[i].skipUntil = 0; }
    while (spawn(now, true)) { /* until the disc is comfortably full */ }
    for (var t = 0; t < tags.length; t++) tags[t].born = now - 1000;
  }

  function setPlaying(on) {
    playing = on;
    button.setAttribute('aria-label', on ? 'Pause the globe' : 'Play the globe');
    button.classList.toggle('is-paused', !on);
    if (on) {
      for (var i = 0; i < tags.length; i++) tags[i].until = performance.now() + 1500 + i * 700;
      lastSpawn = performance.now();
      run();
    } else {
      halt();
      for (var j = 0; j < tags.length; j++) tags[j].until = Infinity;
      draw(performance.now());
    }
  }

  /* ----------------------------------------------------------------- setup */

  var NS = 'http://www.w3.org/2000/svg';

  // The Epic Cash mark, as one path.
  var EPIC = 'M57.9 16.5C58.6 16.1 58.6 15.2 57.9 14.8L51.6 11.1C51.3 11 50.9 11 50.6 11.1L46.2 13.6L54.6 18.5L57.9 16.5Z' +
    'M19 29.9L19 37.4C19 38.2 19.8 38.6 20.5 38.3L53.1 19.3L44.8 14.5L19.5 29.1C19.2 29.2 19 29.6 19 29.9Z' +
    'M25.3 48.3L31.9 52.1C32.2 52.3 32.6 52.3 32.9 52.1L57.9 37.7L57.9 27.7L25.3 46.6C24.6 47 24.6 47.9 25.3 48.3Z' +
    'M63.7 34.4C64 34.2 64.2 33.9 64.2 33.5L64.2 25.7C64.2 24.9 63.4 24.5 62.7 24.8L59.4 26.8L59.4 36.9L63.7 34.4Z' +
    'M32 74L32.1 74L41.3 68.7L64.1 55.5L64.1 44.8L59.4 47.6L57.9 48.4L40.4 58.5L32 63.3L9.2 50.2L9.2 23.8L35.1 8.9' +
    'L36.5 8.1L41.3 5.3L32 0L0 18.5L0 55.5L32 74Z';

  // What the labels are prices of: the mark and "1 EPIC =" in the corner.
  function legend() {
    var el = document.createElement('div');
    el.className = 'rg-cap';
    el.setAttribute('aria-hidden', 'true'); // the page's own heading says it to a screen reader
    el.setAttribute('translate', 'no');
    var svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('class', 'rg-epic');
    svg.setAttribute('viewBox', '0 0 64.2 74');
    svg.setAttribute('width', '13');
    svg.setAttribute('height', '15');
    var mark = document.createElementNS(NS, 'path');
    mark.setAttribute('d', EPIC);
    svg.appendChild(mark);
    var text = document.createElement('span');
    text.textContent = '1 EPIC =';
    el.appendChild(svg);
    el.appendChild(text);
    return el;
  }

  function icon() {
    var svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 12 12');
    svg.setAttribute('width', '12');
    svg.setAttribute('height', '12');
    svg.setAttribute('aria-hidden', 'true');
    var pause = document.createElementNS(NS, 'path');
    pause.setAttribute('class', 'rg-i-pause');
    pause.setAttribute('d', 'M2.5 1.5h2.5v9H2.5zM7 1.5h2.5v9H7z');
    var play = document.createElementNS(NS, 'path');
    play.setAttribute('class', 'rg-i-play');
    play.setAttribute('d', 'M3 1.5l7 4.5-7 4.5z');
    svg.appendChild(pause);
    svg.appendChild(play);
    return svg;
  }

  function listen(target, type, fn) {
    var guarded = guard(fn);
    target.addEventListener(type, guarded);
    undo.push(function () { target.removeEventListener(type, guarded); });
  }

  function observe(Observer, fn, target, options) {
    var o = new Observer(guard(fn));
    o.observe(target, options);
    undo.push(function () { o.disconnect(); });
  }

  // False when there is nothing to draw on, or the globe's stylesheet did not arrive.
  function build() {
    canvas = document.createElement('canvas');
    ctx = canvas.getContext ? canvas.getContext('2d') : null;
    if (!ctx) return false;
    stage = document.createElement('div');
    stage.className = 'rg';
    canvas.className = 'rg-canvas';
    canvas.setAttribute('aria-hidden', 'true');
    layer = document.createElement('div');
    layer.className = 'rg-tags';
    layer.setAttribute('aria-hidden', 'true');
    caption = legend();
    button = document.createElement('button');
    button.type = 'button';
    button.className = 'rg-toggle';
    button.appendChild(icon());
    stage.appendChild(canvas);
    stage.appendChild(caption);
    stage.appendChild(layer);
    stage.appendChild(button);
    mount.appendChild(stage);
    // One style change: the wait ends and the globe takes its place in the same frame.
    window.clearTimeout(graceTimer);
    mount.classList.remove('is-pending');
    mount.classList.add('is-globe');
    if (getComputedStyle(stage).position !== 'relative') return false;

    listen(button, 'click', function () { setPlaying(!playing); });
    // The keyboard's way to turn it: left and right arrows while the button has focus.
    listen(button, 'keydown', function (e) {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      lon0 += (e.key === 'ArrowLeft' ? -12 : 12) * RAD;
      if (!playing || !awake()) { clearTags(); fillStill(); }
      draw(performance.now());
    });

    // Drag sideways to turn it. Vertical drags stay with the page (touch-action: pan-y).
    var startX = 0, startLon = 0;
    listen(canvas, 'pointerdown', function (e) {
      if (e.button) return;
      dragging = true;
      startX = e.clientX;
      startLon = lon0;
      canvas.setPointerCapture(e.pointerId);
      stage.classList.add('is-dragging');
    });
    listen(canvas, 'pointermove', function (e) {
      if (!dragging) return;
      lon0 = startLon - (e.clientX - startX) / R;
      if (!playing || !awake()) { clearTags(); draw(performance.now()); }
    });
    function release() {
      if (!dragging) return;
      dragging = false;
      stage.classList.remove('is-dragging');
      lastSpawn = performance.now() - GAP_MS + 300;
      if (!playing) { fillStill(); draw(performance.now()); }
    }
    listen(canvas, 'pointerup', release);
    listen(canvas, 'pointercancel', release);

    if (window.ResizeObserver) observe(ResizeObserver, resize, stage);
    else listen(window, 'resize', resize);

    if (window.IntersectionObserver) {
      observe(IntersectionObserver, function (entries) {
        onScreen = entries[entries.length - 1].isIntersecting;
        wake();
      }, stage);
    }
    listen(document, 'visibilitychange', wake);

    // The theme switch changes the tokens the canvas was painted with.
    if (window.MutationObserver) {
      observe(MutationObserver, function () { readColours(); draw(performance.now()); },
        document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }
    return true;
  }

  function start() {
    if (!alive) return;
    if (!build()) { teardown(); return; }
    readColours();
    // Open on the reader's own part of the world, a little left of centre.
    lon0 = (-new Date().getTimezoneOffset() / 4 + 22) * RAD;
    resize();
    setPlaying(playing);
    if (!playing) { fillStill(); draw(performance.now()); }
    // A currency the page did not price: ask as soon as the globe is in view, not in a minute.
    refreshedAt = performance.now();
    for (var i = 0; i < places.length; i++) {
      if (!(rates[places[i].code] > 0)) { refreshedAt -= REFRESH_MS; break; }
    }
    schedule();
  }

  try {
    // Too late is the same as failed: once the wait is over the list stays.
    var left = graceLeft();
    if (!left) { teardown(); return; }
    graceTimer = window.setTimeout(teardown, left);
    mount.addEventListener('animationend', function (e) {
      if (e.target === mount && /^rg-pending-(panel|frame)$/.test(e.animationName)) teardown();
    });
    seedFromDocument();
    getJson(DATA_URL).then(function (data) {
      unpack(data);
      // The page usually carries the prices. Where it carries none, ask before building.
      return priced() ? null : refreshRates();
    }).then(function () {
      if (priced()) start();
      else teardown(); // no prices, no globe: the server-rendered list stays
    }).catch(function (e) {
      warn(e);
      teardown();
    });
  } catch (e) {
    warn(e);
    teardown();
  }
})();
