/* Spatial focus for a TV remote.
 *
 * Arrow keys move focus to the geometrically nearest element in that
 * direction, Enter activates, Back/Escape goes up a level.  A widget that
 * wants the arrow keys for itself (the seek bar) just calls
 * stopPropagation() in its own keydown handler, because this listener sits on
 * document in the bubble phase.
 *
 * ES5-level syntax on purpose: the Silk build on Vega OS is an unknown, and
 * this file must never be the thing that fails to parse.
 */
(function (global) {
  'use strict';

  var Nav = {};

  /* Fire TV remotes and desktop keyboards do not agree on what they send, so
   * both key names and legacy keyCodes are accepted.  /selftest prints what a
   * given device actually produces. */
  var KEYS = {
    left:  { names: ['ArrowLeft', 'Left'], codes: [37] },
    right: { names: ['ArrowRight', 'Right'], codes: [39] },
    up:    { names: ['ArrowUp', 'Up'], codes: [38] },
    down:  { names: ['ArrowDown', 'Down'], codes: [40] },
    enter: { names: ['Enter', 'Select', ' ', 'Spacebar'], codes: [13, 32, 13] },
    back:  { names: ['Escape', 'Esc', 'Backspace', 'BrowserBack', 'GoBack'], codes: [27, 8, 461, 166] }
  };

  function classify(event) {
    var key = event.key;
    var code = event.keyCode || event.which;
    for (var name in KEYS) {
      if (!Object.prototype.hasOwnProperty.call(KEYS, name)) { continue; }
      var def = KEYS[name];
      if (key && def.names.indexOf(key) !== -1) { return name; }
      if (code && def.codes.indexOf(code) !== -1) { return name; }
    }
    return null;
  }

  function isVisible(el) {
    if (el.disabled) { return false; }
    var rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) { return false; }
    /* A faded-out control still occupies its box, so the rect alone would
       happily hand focus to a button nobody can see. */
    if (global.getComputedStyle
        && global.getComputedStyle(el).visibility === 'hidden') { return false; }
    /* offsetParent is null for display:none and for fixed elements; the
     * rect check above already rules out the hidden ones. */
    var node = el;
    while (node && node !== document.body) {
      if (node.classList && node.classList.contains('hidden')) { return false; }
      node = node.parentNode;
    }
    return true;
  }

  /* While a dialog is trapped, nothing outside it can be reached. Without
     this, an arrow key walks focus to whatever sits behind the dialog and
     Enter then acts on it - which for a delete confirmation is the one
     mistake that cannot be taken back. */
  var trapRoot = null;

  Nav.trap = function (element) {
    trapRoot = element || null;
  };

  function scopeRoot() {
    if (trapRoot && document.contains(trapRoot)) { return trapRoot; }
    trapRoot = null;
    return document;
  }

  function candidates() {
    var all = scopeRoot().querySelectorAll('[data-nav]');
    var out = [];
    for (var i = 0; i < all.length; i++) {
      if (isVisible(all[i])) { out.push(all[i]); }
    }
    return out;
  }

  function indexOf(list, el) {
    for (var i = 0; i < list.length; i++) { if (list[i] === el) { return i; } }
    return -1;
  }

  /* Find the nearest ancestor that actually scrolls sideways, which on this
   * page means a rail. */
  function horizontalScroller(el) {
    var node = el.parentNode;
    while (node && node !== document.body && node.scrollWidth !== undefined) {
      if (node.scrollWidth > node.clientWidth + 4) { return node; }
      node = node.parentNode;
    }
    return null;
  }

  /* Bring `el` into view. The page scrolls vertically; a rail the element
   * sits inside scrolls horizontally. Without the horizontal half, arrowing
   * right along a rail walks focus straight off the edge of the screen and
   * the viewer loses the cursor. */
  function scrollTo(el) {
    if (!el.getBoundingClientRect) { return; }

    /* Sideways first: moving the rail changes the element's own rect, so the
     * vertical check has to run on the settled position. */
    var rail = horizontalScroller(el);
    if (rail) {
      var box = rail.getBoundingClientRect();
      var item = el.getBoundingClientRect();
      /* Park the focused tile at the rail's own inset rather than hard
       * against the edge, so travel along a rail looks the same every
       * press. */
      var pad = 40;
      if (global.getComputedStyle) {
        var inset = parseFloat(global.getComputedStyle(rail).paddingLeft);
        if (!isNaN(inset)) { pad = inset; }
      }
      if (item.left < box.left + pad) {
        rail.scrollLeft -= (box.left + pad) - item.left;
      } else if (item.right > box.right - pad) {
        rail.scrollLeft += item.right - (box.right - pad);
      }
    }

    var rect = el.getBoundingClientRect();
    var margin = 110;
    if (rect.top < margin) {
      global.scrollBy(0, rect.top - margin);
    } else if (rect.bottom > global.innerHeight - margin) {
      global.scrollBy(0, rect.bottom - global.innerHeight + margin);
    }
  }

  /* How far apart two spans are on one axis: zero while they overlap.
   * Comparing spans rather than centres is what lets a full-width row be
   * "below" a narrow button sitting above it. Centres would put the middle of
   * a 1700px episode row hundreds of pixels away from the season pill that
   * launched the press, and a small, far-off button that happened to line up
   * would win instead - which is how the whole episode list became
   * unreachable by remote. */
  function spanGap(aMin, aMax, bMin, bMax) {
    if (aMax < bMin) { return bMin - aMax; }
    if (bMax < aMin) { return aMin - bMax; }
    return 0;
  }

  /* Pick the nearest element strictly in `dir`.  Distance along the axis of
   * travel counts once; drift across it counts more, which is what makes grid
   * movement feel predictable.  Candidates that overlap the cursor are
   * told apart by their leading edges instead, so a column of rows that all
   * start at the same inset travels straight down however wide each row is. */
  function move(dir) {
    var items = candidates();
    if (!items.length) { return false; }

    var current = document.activeElement;
    if (!current || indexOf(items, current) === -1) {
      items[0].focus();
      scrollTo(items[0]);
      return true;
    }

    var from = current.getBoundingClientRect();
    var fromX = from.left + from.width / 2;
    var fromY = from.top + from.height / 2;
    var best = null;
    var bestScore = Infinity;
    var slack = 4;

    for (var i = 0; i < items.length; i++) {
      var el = items[i];
      if (el === current) { continue; }
      var r = el.getBoundingClientRect();
      var cx = r.left + r.width / 2;
      var cy = r.top + r.height / 2;
      var along, across, drift;

      if (dir === 'right') {
        if (r.left < from.right - slack) { continue; }
        along = r.left - from.right;
        across = spanGap(from.top, from.bottom, r.top, r.bottom);
        drift = across ? Math.abs(cy - fromY) : Math.abs(r.top - from.top);
      } else if (dir === 'left') {
        if (r.right > from.left + slack) { continue; }
        along = from.left - r.right;
        across = spanGap(from.top, from.bottom, r.top, r.bottom);
        drift = across ? Math.abs(cy - fromY) : Math.abs(r.top - from.top);
      } else if (dir === 'down') {
        if (r.top < from.bottom - slack) { continue; }
        along = r.top - from.bottom;
        across = spanGap(from.left, from.right, r.left, r.right);
        drift = across ? Math.abs(cx - fromX) : Math.abs(r.left - from.left);
      } else {
        if (r.bottom > from.top + slack) { continue; }
        along = from.top - r.bottom;
        across = spanGap(from.left, from.right, r.left, r.right);
        drift = across ? Math.abs(cx - fromX) : Math.abs(r.left - from.left);
      }

      if (along < 0) { along = 0; }
      var score = along + across * 1.7 + drift * 0.08;
      if (score < bestScore) { bestScore = score; best = el; }
    }

    if (best) {
      best.focus();
      scrollTo(best);
      return true;
    }
    return false;
  }

  Nav.move = move;

  Nav.focusFirst = function (root) {
    var scope = root || document;
    var all = scope.querySelectorAll('[data-nav]');
    for (var i = 0; i < all.length; i++) {
      if (isVisible(all[i])) { all[i].focus(); scrollTo(all[i]); return all[i]; }
    }
    return null;
  };

  /* app.js installs a handler here; returning true means "handled". */
  Nav.onBack = null;
  Nav.onKey = null;

  document.addEventListener('keydown', function (event) {
    if (event.defaultPrevented) { return; }

    var target = event.target;
    var tag = target && target.tagName ? target.tagName.toUpperCase() : '';
    var typing = (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT');

    var action = classify(event);
    if (!action) { return; }

    if (Nav.onKey && Nav.onKey(action, event) === true) {
      event.preventDefault();
      return;
    }

    if (typing && action !== 'back') {
      return;   /* let text fields have the arrow keys */
    }

    if (action === 'back') {
      if (Nav.onBack && Nav.onBack() === true) {
        event.preventDefault();
      }
      return;
    }

    if (action === 'enter') {
      if (document.activeElement && document.activeElement.click) {
        document.activeElement.click();
        event.preventDefault();
      }
      return;
    }

    if (move(action)) {
      event.preventDefault();
    }
  }, false);

  /* Mouse and touch still work; this just keeps the focus ring in step. */
  document.addEventListener('click', function (event) {
    var el = event.target;
    while (el && el !== document.body) {
      if (el.hasAttribute && el.hasAttribute('data-nav')) {
        if (el.focus) { el.focus(); }
        return;
      }
      el = el.parentNode;
    }
  }, true);

  global.Nav = Nav;
}(window));
