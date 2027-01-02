/* stream-server UI.
 *
 * Every piece of text that came from a filename or a third-party API is put
 * into the DOM with textContent, never innerHTML, so nothing in a release
 * name can become markup.
 *
 * ES5-level syntax, classic script, no build step.
 */
(function () {
  'use strict';

  var SAVE_EVERY_MS = 5000;
  var HIDE_CONTROLS_MS = 4000;
  var SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
  var DELAYS = [-2000, -1500, -1000, -750, -500, -250, 0, 250, 500, 750, 1000, 1500, 2000];

  /* The Fire TV shell loads this page with ?tv=1. Everything behind this
   * flag would be wrong in a browser, where there is a pointer, a window to
   * make fullscreen, and no remote. */
  var TV = /[?&]tv=1/.test(location.search);

  var state = {
    lib: null,
    tab: 'home',
    route: { name: 'home' },
    player: null,
    modal: false,
    statusTimer: null,
    /* Which player control owns the panel that is currently showing, so
     * that pressing that control again closes it. */
    panel: null
  };

  /* ---------------- helpers ---------------- */

  function $(id) { return document.getElementById(id); }

  function el(tag, attrs, kids) {
    var node = document.createElement(tag);
    if (attrs) {
      for (var key in attrs) {
        if (!Object.prototype.hasOwnProperty.call(attrs, key)) { continue; }
        var value = attrs[key];
        if (value === null || value === undefined || value === false) { continue; }
        if (key === 'text') { node.textContent = String(value); }
        else if (key === 'cls') { node.className = String(value); }
        else if (key === 'on') {
          for (var evt in value) {
            if (Object.prototype.hasOwnProperty.call(value, evt)) {
              node.addEventListener(evt, value[evt], false);
            }
          }
        } else { node.setAttribute(key, String(value)); }
      }
    }
    if (kids) {
      for (var i = 0; i < kids.length; i++) {
        if (kids[i]) { node.appendChild(kids[i]); }
      }
    }
    return node;
  }

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || 'GET', headers: {} };
    if (options.body) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).then(function (response) {
      if (!response.ok && response.status !== 202) {
        return response.json().catch(function () { return {}; })
          .then(function (data) {
            throw new Error(data.error || ('HTTP ' + response.status));
          });
      }
      return response.json();
    });
  }

  function fmtTime(seconds) {
    seconds = Math.max(0, Math.floor(seconds || 0));
    var h = Math.floor(seconds / 3600);
    var m = Math.floor((seconds % 3600) / 60);
    var s = seconds % 60;
    var mm = (h > 0 && m < 10) ? '0' + m : String(m);
    var ss = s < 10 ? '0' + s : String(s);
    return (h > 0 ? h + ':' : '') + mm + ':' + ss;
  }

  var toastTimer = null;
  function toast(message, ms) {
    var box = $('toast');
    box.textContent = message;
    box.classList.remove('hidden');
    if (toastTimer) { clearTimeout(toastTimer); }
    toastTimer = setTimeout(function () { box.classList.add('hidden'); }, ms || 3200);
  }

  function posterURL(item, fallbackTitle) {
    if (item && item.poster) {
      return '/poster/' + encodeURIComponent(item.poster);
    }
    var label = fallbackTitle || (item && item.title) || '?';
    var kind = (item && item.kind) || 'movie';
    return '/placeholder?t=' + encodeURIComponent(label) + '&k=' + encodeURIComponent(kind);
  }

  var STATUS_TEXT = {
    ready: 'Ready',
    processing: 'Processing',
    queued: 'Queued',
    may_not_play: 'Unsupported',
    failed: 'Failed',
    source: 'Not processed'
  };

  /* Plain names for the formats the server flags. A raw ffprobe codec id
   * tells a viewer nothing, and "mpeg4" is actively misleading: it reads like
   * a modern format and is in fact the 2003 DivX/XviD one that no browser
   * will decode. */
  var CODEC_NAMES = {
    mpeg4: 'XviD / DivX',
    msmpeg4v1: 'old DivX', msmpeg4v2: 'old DivX', msmpeg4v3: 'DivX 3',
    hevc: 'HEVC, also called H.265', av1: 'AV1', vp9: 'VP9', vc1: 'VC-1',
    mpeg1video: 'MPEG-1', mpeg2video: 'MPEG-2, the DVD format',
    h263: 'H.263', flv1: 'Flash video', svq3: 'Sorenson',
    rv40: 'RealVideo', wmv1: 'Windows Media', wmv2: 'Windows Media',
    wmv3: 'Windows Media', dvvideo: 'DV', theora: 'Theora'
  };

  function codecName(vcodec) {
    if (!vcodec) { return ''; }
    return CODEC_NAMES[String(vcodec).toLowerCase()] || String(vcodec).toUpperCase();
  }

  function knownUnplayable(item) {
    var key = item && item.vcodec ? String(item.vcodec).toLowerCase() : '';
    return Object.prototype.hasOwnProperty.call(CODEC_NAMES, key);
  }

  /* Shown when the file is flagged but has not actually failed yet: some of
   * these do play on some devices, so it is a warning, not a verdict. */
  function unsupportedWarning(item) {
    var name = codecName(item && item.vcodec);
    return 'This video is ' + (name || 'in an unusual format')
      + ', which many devices cannot play. If it does not start, you need a'
      + ' copy encoded in H.264.';
  }

  /* Shown once playback has genuinely failed. */
  function unsupportedError(item) {
    var name = codecName(item && item.vcodec);
    return 'This video cannot be played here: it is '
      + (name || 'in a format this device does not support')
      + '. Nothing is wrong with the file and nothing can fix it from this'
      + ' end - the device has no way to decode it. You need a copy of this'
      + ' episode encoded in H.264.';
  }

  function badge(status) {
    if (!status || status === 'ready') { return null; }
    return el('span', { cls: 'badge ' + status, text: STATUS_TEXT[status] || status });
  }

  /* ---------------- tiles and rails ---------------- */

  function artBox(item, title, progressPercent) {
    var kids = [
      el('img', { src: posterURL(item, title), alt: '', loading: 'lazy' }),
      badge(item.status)
    ];
    if (progressPercent > 0) {
      kids.push(el('div', { cls: 'resume' }, [
        el('span', { style: 'width:' + Math.min(100, progressPercent) + '%' })
      ]));
    }
    return el('div', { cls: 'art' }, kids);
  }

  function tile(item, opts) {
    opts = opts || {};
    var title = opts.title || item.title || item.filename || 'Untitled';
    var node = el('button', {
      cls: 'tile', 'data-nav': '', tabindex: '0', type: 'button',
      'aria-label': title + (item.status && item.status !== 'ready'
        ? ' - ' + (STATUS_TEXT[item.status] || item.status) : ''),
      on: { click: opts.onClick }
    }, [
      artBox(item, title, opts.percent),
      el('div', { cls: 'label', text: title }),
      opts.sub ? el('div', { cls: 'sub', text: opts.sub }) : null
    ]);
    return node;
  }

  /* Horizontal rails, vertical sections: left and right travel inside a
   * category and up and down jump between them, which is far fewer presses
   * on a D-pad than a reflowing grid. */
  function rail(children) {
    return el('div', { cls: 'rail' }, children);
  }

  function band(children) {
    return el('div', { cls: 'band' }, children);
  }

  function grid(children) {
    return band([el('div', { cls: 'grid' }, children)]);
  }

  function rowHead(title) {
    return el('div', { cls: 'rowhead band' }, [el('h2', { text: title })]);
  }

  function pill(label, opts) {
    opts = opts || {};
    return el('button', {
      cls: 'pill' + (opts.go ? ' go' : ''),
      'data-nav': '', tabindex: '0', type: 'button', text: label,
      on: { click: opts.onClick }
    });
  }

  /* ---------------- library lookups ---------------- */

  function continueEntries() {
    return (state.lib && state.lib['continue']) || [];
  }

  /* vid -> how far through it you are, for the hairline under episode rows. */
  function progressByVid() {
    var map = {};
    var list = continueEntries();
    for (var i = 0; i < list.length; i++) { map[list[i].vid] = list[i]; }
    return map;
  }

  function seriesByTitle(title) {
    var list = (state.lib && state.lib.series) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].title === title) { return list[i]; }
    }
    return null;
  }

  function playable(episode) {
    return episode.status === 'ready' || episode.status === 'may_not_play';
  }

  /* A flat list of every episode in broadcast order, which is what "what
   * comes after this one" needs. */
  function flatEpisodes(series) {
    var out = [];
    for (var i = 0; i < series.seasons.length; i++) {
      var season = series.seasons[i];
      for (var j = 0; j < season.episodes.length; j++) {
        out.push({ season: season.season, episode: season.episodes[j] });
      }
    }
    return out;
  }

  function findEpisode(series, vid) {
    var all = flatEpisodes(series);
    for (var i = 0; i < all.length; i++) {
      if (all[i].episode.vid === vid) { return all[i]; }
    }
    return null;
  }

  function episodesAfter(series, vid, count) {
    var all = flatEpisodes(series);
    var start = -1;
    for (var i = 0; i < all.length; i++) {
      if (all[i].episode.vid === vid) { start = i; break; }
    }
    if (start === -1) { return []; }
    var out = [];
    for (var j = start + 1; j < all.length && out.length < count; j++) {
      if (playable(all[j].episode)) { out.push(all[j]); }
    }
    return out;
  }

  function firstPlayable(series) {
    var all = flatEpisodes(series);
    for (var i = 0; i < all.length; i++) {
      if (playable(all[i].episode)) { return all[i]; }
    }
    return all.length ? all[0] : null;
  }

  function epTag(seasonNumber, episode) {
    var s = 'S' + (seasonNumber < 10 ? '0' : '') + seasonNumber;
    var n = episode.episode === null || episode.episode === undefined
      ? '?' : episode.episode;
    var e = 'E' + (n !== '?' && n < 10 ? '0' : '') + n;
    return s + e + (episode.episode_end ? '-' + episode.episode_end : '');
  }

  function epName(episode) {
    return episode.episode_title
      || ('Episode ' + (episode.episode === null ? '?' : episode.episode));
  }

  function runtime(seconds) {
    var mins = Math.round(Math.max(0, seconds || 0) / 60);
    if (!mins) { return ''; }
    if (mins < 60) { return mins + ' min'; }
    var h = Math.floor(mins / 60);
    var m = mins % 60;
    return h + ' hr' + (m ? ' ' + m + ' min' : '');
  }

  function minutesLeft(seconds) {
    var remaining = Math.max(0, Math.round(seconds));
    if (remaining < 60) { return 'Under a minute left'; }
    return Math.round(remaining / 60) + ' min left';
  }

  /* ---------------- hero ----------------
   * The poster is the only art the metadata APIs give us, so it does double
   * duty: a blurred, scrimmed copy becomes the backdrop and the crisp copy
   * sits in front of it. Both are <img> elements rather than a CSS
   * background-image, so a filename can never escape into a style
   * attribute. */
  function hero(opts) {
    var art = posterURL(opts.item, opts.title);
    var text = [];
    /* Says what the billboard is, so the show filling the home screen reads
     * as the thing being carried on rather than as the name of the page. */
    if (opts.lead) { text.push(el('div', { cls: 'hero-lead', text: opts.lead })); }
    text.push(el('h1', { cls: 'hero-title', text: opts.title }));

    if (opts.where) { text.push(el('div', { cls: 'hero-where', text: opts.where })); }
    if (opts.episode) { text.push(el('div', { cls: 'hero-ep', text: opts.episode })); }
    if (opts.blurb) { text.push(el('p', { cls: 'hero-blurb', text: opts.blurb })); }

    if (opts.percent > 0) {
      text.push(el('div', { cls: 'hero-progress' }, [
        el('div', { cls: 'hero-bar' }, [
          el('span', { style: 'width:' + Math.min(100, Math.round(opts.percent)) + '%' })
        ]),
        opts.left ? el('div', { cls: 'hero-left', text: opts.left }) : null
      ]));
    }
    if (opts.actions && opts.actions.length) {
      text.push(el('div', { cls: 'hero-acts' }, opts.actions));
    }

    return el('section', { cls: 'hero' }, [
      el('div', { cls: 'hero-back' }, [el('img', { src: art, alt: '' })]),
      el('div', { cls: 'hero-scrim' }),
      el('div', { cls: 'hero-inner' }, [
        el('div', { cls: 'hero-art' }, [el('img', { src: art, alt: '' })]),
        el('div', { cls: 'hero-text' }, text)
      ])
    ]);
  }

  /* ---------------- views ---------------- */

  function setView(nodes, focusFirst) {
    var view = $('view');
    while (view.firstChild) { view.removeChild(view.firstChild); }
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i]) { view.appendChild(nodes[i]); }
    }
    window.scrollTo(0, 0);
    if (focusFirst !== false) {
      setTimeout(function () { window.Nav.focusFirst(view); }, 30);
    }
  }

  function setTab(name) {
    state.tab = name;
    var tabs = document.querySelectorAll('#tabs .tab');
    for (var i = 0; i < tabs.length; i++) {
      var isActive = tabs[i].getAttribute('data-tab') === name;
      tabs[i].classList.toggle('active', isActive);
    }
  }

  function seriesTile(series) {
    return tile(series, {
      title: series.title,
      sub: series.season_count + (series.season_count === 1 ? ' season' : ' seasons')
        + ', ' + series.episode_count + ' episodes',
      onClick: function () { location.hash = '#/series/' + encodeURIComponent(series.key); }
    });
  }

  function movieTile(movie) {
    return tile(movie, {
      title: movie.title,
      sub: movie.year ? String(movie.year) : '',
      onClick: function () { location.hash = '#/play/' + movie.vid; }
    });
  }

  function unsortedTile(item) {
    return tile(item, {
      title: item.title || item.filename,
      sub: 'Name it or play it',
      onClick: function () { location.hash = '#/fix/' + item.vid; }
    });
  }

  function episodeCard(seasonNumber, episode, percent) {
    return el('button', {
      cls: 'epcard', 'data-nav': '', tabindex: '0', type: 'button',
      'aria-label': epTag(seasonNumber, episode) + ' ' + epName(episode),
      on: { click: function () { location.hash = '#/play/' + episode.vid; } }
    }, [
      el('div', { cls: 'num', text: 'Season ' + seasonNumber + ', Episode '
        + (episode.episode === null ? '?' : episode.episode) }),
      el('div', { cls: 'name', text: epName(episode) }),
      badge(episode.status),
      el('div', { cls: 'dur', text: episode.duration
        ? (percent > 0 ? minutesLeft(episode.duration * (1 - percent / 100))
                       : runtime(episode.duration))
        : '' })
    ]);
  }

  /* The home screen is built around carrying on, not browsing: with a
   * library this size the hero is the episode you are part-way through, and
   * the first thing the remote lands on is the button that resumes it. */
  function renderHome() {
    setTab('home');
    document.title = 'PI Stream';
    var lib = state.lib;
    var nodes = [];
    var resuming = continueEntries().length ? continueEntries()[0] : null;
    var heroShow = null;

    if (resuming) {
      var show = resuming.kind === 'series' ? seriesByTitle(resuming.title) : null;
      var found = show ? findEpisode(show, resuming.vid) : null;
      var acts = [pill('Resume', {
        go: true,
        onClick: function () { location.hash = '#/play/' + resuming.vid; }
      })];
      if (show) {
        acts.push(pill('All episodes', {
          onClick: function () {
            location.hash = '#/series/' + encodeURIComponent(show.key);
          }
        }));
      }
      nodes.push(hero({
        item: resuming,
        lead: 'Continue watching',
        title: resuming.title,
        where: found
          ? 'Season ' + found.season + ', Episode '
            + (found.episode.episode === null ? '?' : found.episode.episode)
          : resuming.subtitle || '',
        episode: found ? epName(found.episode) : '',
        blurb: show ? show.overview : '',
        percent: resuming.percent,
        left: minutesLeft((resuming.duration || 0) - (resuming.position || 0)),
        actions: acts
      }));
      heroShow = show;

      /* What follows the episode you stopped on is the most useful thing on
       * this screen, so it sits directly under the hero. */
      if (show) {
        var upcoming = episodesAfter(show, resuming.vid, 12);
        if (upcoming.length) {
          nodes.push(rowHead('Next up'));
          nodes.push(rail(upcoming.map(function (entry) {
            return episodeCard(entry.season, entry.episode, 0);
          })));
        }
      }
    } else if (lib.series.length || lib.movies.length) {
      var featured = lib.series.length ? lib.series[0] : lib.movies[0];
      var start = lib.series.length ? firstPlayable(featured) : null;
      var openings = [];
      if (start) {
        openings.push(pill('Play', {
          go: true,
          onClick: function () { location.hash = '#/play/' + start.episode.vid; }
        }));
        openings.push(pill('All episodes', {
          onClick: function () {
            location.hash = '#/series/' + encodeURIComponent(featured.key);
          }
        }));
      } else {
        openings.push(pill('Play', {
          go: true,
          onClick: function () { location.hash = '#/play/' + featured.vid; }
        }));
      }
      nodes.push(hero({
        item: featured,
        lead: lib.series.length ? 'Start watching' : 'In your library',
        title: featured.title,
        where: lib.series.length
          ? featured.season_count
            + (featured.season_count === 1 ? ' season, ' : ' seasons, ')
            + featured.episode_count + ' episodes'
          : (featured.year ? String(featured.year) : ''),
        episode: start ? epName(start.episode) : '',
        blurb: featured.overview,
        actions: openings
      }));
      heroShow = lib.series.length ? featured : null;
    }

    /* A rail holding one tile of the thing already filling the hero is just
     * the hero again, so each of these appears only when it adds something. */
    var resting = continueEntries().filter(function (entry) {
      return !resuming || entry.vid !== resuming.vid;
    });
    if (resting.length) {
      nodes.push(rowHead('Continue watching'));
      nodes.push(rail(resting.map(function (entry) {
        return tile(entry, {
          title: entry.title,
          sub: entry.subtitle || '',
          percent: entry.percent,
          onClick: function () { location.hash = '#/play/' + entry.vid; }
        });
      })));
    }

    var otherSeries = lib.series.filter(function (s) { return s !== heroShow; });
    if (otherSeries.length) {
      nodes.push(rowHead(heroShow ? 'More series' : 'Series'));
      nodes.push(rail(otherSeries.slice(0, 24).map(seriesTile)));
    }
    if (lib.movies.length) {
      nodes.push(rowHead('Movies'));
      nodes.push(rail(lib.movies.slice(0, 24).map(movieTile)));
    }
    if (lib.unsorted.length) {
      nodes.push(rowHead('Needs a name'));
      nodes.push(rail(lib.unsorted.slice(0, 12).map(unsortedTile)));
    }

    if (!nodes.length) {
      nodes.push(band([el('div', {
        cls: 'empty',
        text: 'Nothing here yet. Finished downloads are picked up'
            + ' automatically and appear on this screen.'
      })]));
    }
    setView(nodes);
  }

  function renderAll(kind) {
    setTab(kind);
    var lib = state.lib;
    var nodes = [];
    if (kind === 'series') {
      document.title = 'Series';
      nodes.push(rowHead('Series'));
      nodes.push(lib.series.length
        ? grid(lib.series.map(seriesTile))
        : band([el('div', { cls: 'empty', text: 'No series yet.' })]));
    } else if (kind === 'movies') {
      document.title = 'Movies';
      nodes.push(rowHead('Movies'));
      nodes.push(lib.movies.length
        ? grid(lib.movies.map(movieTile))
        : band([el('div', { cls: 'empty', text: 'No movies yet.' })]));
    } else {
      document.title = 'Unsorted';
      nodes.push(rowHead('Needs a name'));
      nodes.push(band([el('div', {
        cls: 'hintlist',
        text: 'These files could not be named from their filename or folder. '
            + 'Open one to search for the right title, or just play it.'
      })]));
      nodes.push(lib.unsorted.length
        ? grid(lib.unsorted.map(unsortedTile))
        : band([el('div', { cls: 'empty', text: 'Everything has a name.' })]));
    }
    setView(nodes);
  }

  /* ---------------- deleting ---------------- */

  /* Cancel is created first and focused first on purpose: on a remote, Enter
   * is the key people press to dismiss things, and this dialog is the only
   * place in the UI where that would destroy a file. */
  function confirmDelete(heading, message, actionLabel, onConfirm) {
    var modal = $('modal');
    while (modal.firstChild) { modal.removeChild(modal.firstChild); }

    var cancel = el('button', {
      cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button', text: 'Cancel',
      on: { click: closeModal }
    });
    var confirm = el('button', {
      cls: 'ctl danger', 'data-nav': '', tabindex: '0', type: 'button',
      text: actionLabel,
      on: { click: function () { closeModal(); onConfirm(); } }
    });

    modal.appendChild(el('div', { cls: 'box' }, [
      el('h3', { text: heading }),
      el('div', { cls: 'msg' }, message),
      el('div', { cls: 'acts' }, [cancel, confirm])
    ]));
    modal.classList.remove('hidden');
    state.modal = true;
    window.Nav.trap(modal);
    setTimeout(function () { cancel.focus(); }, 30);
  }

  function closeModal() {
    var modal = $('modal');
    modal.classList.add('hidden');
    while (modal.firstChild) { modal.removeChild(modal.firstChild); }
    state.modal = false;
    window.Nav.trap(null);
  }

  function deleteVids(vids, what) {
    toast('Deleting ' + what + '\u2026', 4000);
    api('/api/delete', { method: 'POST', body: { vids: vids } })
      .then(function (result) {
        toast('Deleted ' + what + ' \u2014 ' + result.files + ' file'
          + (result.files === 1 ? '' : 's') + ', ' + result.freed_text + ' freed', 6000);
        refresh();
      })
      .catch(function (err) { toast('Could not delete: ' + err.message, 6000); });
  }

  /* The wording spells out that the file goes, not just the listing: the
   * library copy is usually the only copy left once the original has been
   * cleaned up. */
  function askDeleteEpisode(episode, label) {
    confirmDelete('Delete this episode?', [
      el('span', { text: 'This permanently deletes every copy of ' }),
      el('strong', { text: label }),
      el('span', { text: ' \u2014 the video file, any older copy of the same '
        + 'episode, its subtitles and your saved position. It cannot be undone, '
        + 'and there is nothing to re-download it from.' })
    ], 'Delete episode', function () {
      deleteVids([episode.vid], label);
    });
  }

  function askDeleteSeason(series, season) {
    var vids = season.episodes.map(function (episode) { return episode.vid; });
    var name = series.title + ' season ' + season.season;
    confirmDelete('Delete this whole season?', [
      el('span', { text: 'This permanently deletes all ' }),
      el('strong', { text: vids.length + ' episode' + (vids.length === 1 ? '' : 's') }),
      el('span', { text: ' of ' }),
      el('strong', { text: name }),
      el('span', { text: '. Every copy of every episode goes, not just the '
        + 'listing. It cannot be undone.' })
    ], 'Delete ' + vids.length + ' episodes', function () {
      deleteVids(vids, name);
    });
  }

  function askDeleteSeries(series) {
    var vids = [];
    series.seasons.forEach(function (season) {
      season.episodes.forEach(function (episode) { vids.push(episode.vid); });
    });
    confirmDelete('Delete the entire series?', [
      el('span', { text: 'This permanently deletes all ' }),
      el('strong', { text: vids.length + ' episode' + (vids.length === 1 ? '' : 's') }),
      el('span', { text: ' of ' }),
      el('strong', { text: series.title }),
      el('span', { text: ' across every season. The video files go, not just the '
        + 'listing. It cannot be undone.' })
    ], 'Delete all ' + vids.length + ' episodes', function () {
      deleteVids(vids, series.title);
    });
  }

  function renderSeries(key) {
    setTab('series');
    var series = null;
    for (var i = 0; i < state.lib.series.length; i++) {
      if (state.lib.series[i].key === key) { series = state.lib.series[i]; break; }
    }
    if (!series) { location.hash = '#/series'; return; }
    document.title = series.title;

    var seen = progressByVid();
    var seasonIndex = 0;
    var listHost = el('div', { cls: 'band' });

    function drawSeason() {
      while (listHost.firstChild) { listHost.removeChild(listHost.firstChild); }
      var season = series.seasons[seasonIndex];
      if (!season) { return; }
      for (var i = 0; i < season.episodes.length; i++) {
        (function (episode) {
          var tag = epTag(season.season, episode);
          var progress = seen[episode.vid];
          var item = el('button', {
            cls: 'epitem', 'data-nav': '', tabindex: '0', type: 'button',
            on: { click: function () { location.hash = '#/play/' + episode.vid; } }
          }, [
            el('span', { cls: 'num', text: tag }),
            el('span', { cls: 'name', text: epName(episode) }),
            badge(episode.status),
            el('span', {
              cls: 'dur',
              text: progress && episode.duration
                ? minutesLeft(episode.duration - progress.position)
                : (episode.duration ? runtime(episode.duration) : '')
            }),
            progress && progress.percent > 0
              ? el('span', { cls: 'seen' }, [
                  el('span', { style: 'width:' + Math.min(100, Math.round(progress.percent)) + '%' })
                ])
              : null
          ]);

          listHost.appendChild(el('div', { cls: 'eprow' }, [
            item,
            el('button', {
              cls: 'btn del', 'data-nav': '', tabindex: '0', type: 'button',
              text: 'Delete', title: 'Delete ' + tag,
              on: {
                click: function () {
                  askDeleteEpisode(episode, series.title + ' ' + tag);
                }
              }
            })
          ]));
        }(season.episodes[i]));
      }
    }

    var seasonButtons = series.seasons.map(function (season, index) {
      return el('button', {
        cls: 'season' + (index === 0 ? ' active' : ''),
        'data-nav': '', tabindex: '0', type: 'button',
        text: 'Season ' + season.season,
        on: {
          click: function (event) {
            seasonIndex = index;
            var all = event.target.parentNode.childNodes;
            for (var j = 0; j < all.length; j++) {
              if (all[j].classList) { all[j].classList.remove('active'); }
            }
            event.target.classList.add('active');
            drawSeason();
          }
        }
      });
    });

    drawSeason();

    /* Kept out of the season bar's own row so that arrowing along the seasons
     * never lands on a delete button by accident. */
    var dangerRow = el('div', { cls: 'dangerrow band' }, [
      el('button', {
        cls: 'btn del', 'data-nav': '', tabindex: '0', type: 'button',
        text: 'Delete this season',
        on: {
          click: function () {
            askDeleteSeason(series, series.seasons[seasonIndex]);
          }
        }
      }),
      el('button', {
        cls: 'btn del', 'data-nav': '', tabindex: '0', type: 'button',
        text: 'Delete whole series',
        on: { click: function () { askDeleteSeries(series); } }
      })
    ]);

    /* Whichever episode of this series you are furthest into is what the
     * hero offers, so the page opens on the same one press that home does. */
    var inProgress = null;
    var entries = continueEntries();
    for (var e = 0; e < entries.length && !inProgress; e++) {
      if (findEpisode(series, entries[e].vid)) { inProgress = entries[e]; }
    }
    var resumeAt = inProgress ? findEpisode(series, inProgress.vid) : firstPlayable(series);

    var heroActions = [];
    if (resumeAt) {
      heroActions.push(pill(inProgress ? 'Resume' : 'Play', {
        go: true,
        onClick: function () { location.hash = '#/play/' + resumeAt.episode.vid; }
      }));
    }
    heroActions.push(pill('Back', {
      onClick: function () { location.hash = '#/'; }
    }));

    setView([
      hero({
        item: series,
        title: series.title,
        where: [
          series.year ? String(series.year) : '',
          series.season_count + (series.season_count === 1 ? ' season' : ' seasons'),
          series.episode_count + ' episodes'
        ].filter(Boolean).join(', '),
        episode: resumeAt
          ? epTag(resumeAt.season, resumeAt.episode) + '\u00a0\u00a0\u00a0' + epName(resumeAt.episode)
          : '',
        blurb: series.overview,
        percent: inProgress ? inProgress.percent : 0,
        left: inProgress
          ? minutesLeft((inProgress.duration || 0) - (inProgress.position || 0))
          : '',
        actions: heroActions
      }),
      el('div', { cls: 'seasonbar band' }, seasonButtons),
      listHost,
      dangerRow
    ]);
  }

  function renderFix(vid) {
    api('/api/title/' + vid).then(function (item) {
      document.title = 'Name this file';

      var kindSelect = el('select', { 'data-nav': '', tabindex: '0' }, [
        el('option', { value: 'series', text: 'Series episode' }),
        el('option', { value: 'movie', text: 'Movie' })
      ]);
      kindSelect.value = item.kind === 'series' ? 'series' : 'movie';

      var titleInput = el('input', {
        type: 'text', 'data-nav': '', tabindex: '0',
        placeholder: 'Title', value: item.title || ''
      });
      var yearInput = el('input', {
        type: 'number', 'data-nav': '', tabindex: '0',
        placeholder: 'Year', value: item.year || ''
      });
      var seasonInput = el('input', {
        type: 'number', 'data-nav': '', tabindex: '0',
        placeholder: 'Season', value: item.season || ''
      });
      var episodeInput = el('input', {
        type: 'number', 'data-nav': '', tabindex: '0',
        placeholder: 'Episode', value: item.episode || ''
      });

      var resultsHost = el('div', { cls: 'hintlist' });

      function search() {
        var term = titleInput.value.trim();
        if (!term) { return; }
        resultsHost.textContent = 'Searching\u2026';
        api('/api/search?kind=' + encodeURIComponent(kindSelect.value)
            + '&q=' + encodeURIComponent(term))
          .then(function (data) {
            while (resultsHost.firstChild) { resultsHost.removeChild(resultsHost.firstChild); }
            if (data.note) { resultsHost.appendChild(el('div', { text: data.note })); }
            if (!data.results.length) {
              resultsHost.appendChild(el('div', { text: 'No match found.' }));
              return;
            }
            data.results.forEach(function (result) {
              resultsHost.appendChild(el('button', {
                cls: 'btn', 'data-nav': '', tabindex: '0', type: 'button',
                text: 'Use "' + result.title + '"' + (result.year ? ' (' + result.year + ')' : ''),
                on: {
                  click: function () {
                    titleInput.value = result.title;
                    if (result.year) { yearInput.value = result.year; }
                    toast('Title set to ' + result.title);
                  }
                }
              }));
            });
          })
          .catch(function (err) { resultsHost.textContent = 'Search failed: ' + err.message; });
      }

      function save() {
        var fields = { kind: kindSelect.value, title: titleInput.value.trim() };
        if (fields.kind === 'series') { fields.series_title = fields.title; }
        if (yearInput.value) { fields.year = yearInput.value; }
        if (seasonInput.value) { fields.season = seasonInput.value; }
        if (episodeInput.value) { fields.episode = episodeInput.value; }
        api('/api/override', { method: 'POST', body: { vid: vid, fields: fields } })
          .then(function () {
            toast('Saved. Rebuilding the library\u2026');
            return refresh();
          })
          .then(function () { location.hash = '#/'; })
          .catch(function (err) { toast('Could not save: ' + err.message); });
      }

      var candidates = [];
      if (item.filename) {
        candidates.push(el('div', { text: 'File: ' + item.filename }));
      }
      if (item.reasons && item.reasons.length) {
        candidates.push(el('div', { text: 'Why: ' + item.reasons.join('; ') }));
      }

      setView([
        rowHead('Name this file'),
        band([el('div', { cls: 'hintlist' }, candidates)]),
        band([el('div', { cls: 'fixform' }, [
          el('label', { text: 'Type' }), kindSelect,
          el('label', { text: 'Title' }), titleInput,
          el('div', { cls: 'row' }, [
            el('div', {}, [el('label', { text: 'Year' }), yearInput]),
            el('div', {}, [el('label', { text: 'Season' }), seasonInput]),
            el('div', {}, [el('label', { text: 'Episode' }), episodeInput])
          ]),
          el('div', { cls: 'actions' }, [
            el('button', {
              cls: 'btn', 'data-nav': '', tabindex: '0', type: 'button',
              text: 'Search online', on: { click: search }
            }),
            el('button', {
              cls: 'btn primary', 'data-nav': '', tabindex: '0', type: 'button',
              text: 'Save', on: { click: save }
            }),
            el('button', {
              cls: 'btn', 'data-nav': '', tabindex: '0', type: 'button',
              text: 'Play anyway',
              on: { click: function () { location.hash = '#/play/' + vid; } }
            }),
            el('button', {
              cls: 'btn', 'data-nav': '', tabindex: '0', type: 'button',
              text: 'Back', on: { click: function () { location.hash = '#/unsorted'; } }
            })
          ]),
          resultsHost
        ])])
      ]);
    }).catch(function (err) {
      setView([band([el('div', {
        cls: 'empty', text: 'Could not load this file: ' + err.message
      })])]);
    });
  }

  /* ---------------- player ---------------- */

  function openPlayer(vid) {
    var section = $('player');
    var panel = $('panel');

    /* Going straight from one episode to another keeps route.name === 'play',
     * so render() does not close the old player.  Do it here or the previous
     * video's tracks, timers and cues all leak into this one. */
    if (state.player) { closePlayer(); }

    var player = {
      vid: vid,
      item: null,
      speedIndex: SPEEDS.indexOf(1),
      saveTimer: null,
      hideTimer: null,
      resumeAt: 0,
      trackEls: null,
      pendingDelay: null,
      subsData: null,
      subsPoll: null,
      subsSearch: null,
      next: null,
      subOffsetMs: 0,
      driftWarned: false,
      upNextTimer: null,
      upNextLeft: 0,
      upNextShown: false,
      upNextDismissed: false,
      wakeLock: null
    };
    state.player = player;

    section.classList.remove('hidden');
    section.setAttribute('aria-hidden', 'false');
    panel.classList.add('hidden');
    $('spinner').classList.remove('hidden');
    $('btn-next').classList.add('hidden');
    $('ctl-show').textContent = '';
    $('ctl-title').textContent = '';
    /* The library is still in the document behind the player, and without
     * this the arrow keys walk straight into it: focus ends up on a tile
     * nobody can see while the video plays, and Enter opens it. */
    window.Nav.trap(section);
    $('topdeck').classList.remove('faded');

    api('/api/title/' + vid).then(function (item) {
      /* On a slow link this can land after the viewer has already moved to
       * another episode; dropping it keeps the wrong video from starting. */
      if (state.player !== player) { return null; }
      player.item = item;
      player.next = item.next || null;
      player.subOffsetMs = item.sub_offset_ms || 0;
      document.title = item.title || 'Playing';
      /* The series is context and the episode is the thing being watched, so
       * they are two lines at two sizes rather than one run-on string. */
      var show = '';
      var heading = item.title || item.filename;
      if (item.kind === 'series' && item.episode !== null && item.episode !== undefined) {
        show = item.title || '';
        heading = 'S' + (item.season < 10 ? '0' : '') + item.season
          + 'E' + (item.episode < 10 ? '0' : '') + item.episode;
        if (item.episode_title) { heading += '\u00a0\u00a0\u00b7\u00a0\u00a0' + item.episode_title; }
      }
      $('ctl-show').textContent = show;
      $('ctl-title').textContent = heading;
      showNextButton(player);

      if (item.status === 'may_not_play') {
        toast(unsupportedWarning(item), 7000);
      } else if (item.status === 'processing' || item.status === 'queued') {
        toast('Still processing - playback may fail.', 5000);
      }

      /* Warm the subtitle cache while the video is still loading, so pressing
       * Subtitles later is instant rather than starting the work then. */
      api('/api/subs/' + vid).then(function (data) {
        if (state.player === player) { player.subsData = data; }
      }).catch(function () { /* the panel will try again on demand */ });

      return api('/api/progress');
    }).then(function (progress) {
      if (!progress || state.player !== player) { return; }
      var saved = progress[vid];
      if (saved && saved.position > 30 && !saved.finished) {
        player.resumeAt = saved.position;
      }
      startPlayback(player);
    }).catch(function (err) {
      if (state.player !== player) { return; }
      $('spinner').classList.add('hidden');
      toast('Could not open: ' + err.message, 5000);
    });

    showControls();
  }

  function startPlayback(player) {
    if (state.player !== player) { return; }
    var video = $('video');
    video.src = '/video/' + player.vid + '?t=' + Date.now();
    video.playbackRate = SPEEDS[player.speedIndex];
    if ('preservesPitch' in video) { video.preservesPitch = true; }
    video.load();

    video.onloadedmetadata = function () {
      $('spinner').classList.add('hidden');
      if (player.resumeAt > 0 && player.resumeAt < video.duration - 5) {
        video.currentTime = player.resumeAt;
        toast('Resumed at ' + fmtTime(player.resumeAt));
        player.resumeAt = 0;
      }
      updateSeek();
      var attempt = video.play();
      if (attempt && attempt.catch) {
        attempt.catch(function () {
          /* Autoplay can be refused; the Play button still works. */
          updatePlayButton();
        });
      }
    };

    video.onerror = function () {
      $('spinner').classList.add('hidden');
      var item = player.item;
      /* An episode remuxed before its codec was on the flag list still says
       * "ready", so go by the codec as well as the status. */
      if (item && (item.status === 'may_not_play' || knownUnplayable(item))) {
        toast(unsupportedError(item), 10000);
      } else {
        toast('This video would not play. If it has only just finished'
          + ' processing, give it a moment and try again.', 7000);
      }
    };

    video.ontimeupdate = function () {
      updateSeek();
      checkUpNext(player);
    };
    video.onplay = function () {
      updatePlayButton();
      scheduleHide();
      acquireWakeLock(player);
    };
    video.onpause = function () {
      updatePlayButton();
      showControls();
      releaseWakeLock(player);
    };
    video.onwaiting = function () { $('spinner').classList.remove('hidden'); };
    video.onplaying = function () { $('spinner').classList.add('hidden'); };
    video.onended = function () {
      saveProgress(true);
      showControls();
      releaseWakeLock(player);
      showUpNext(player, true);
    };

    if (player.saveTimer) { clearInterval(player.saveTimer); }
    player.saveTimer = setInterval(function () { saveProgress(false); }, SAVE_EVERY_MS);
  }

  /* ---------------- up next ----------------
   * Shown in the last half minute so credits can be skipped, and counted
   * down once the episode actually ends.  "Stay here" settles it for this
   * episode only, so it does not come back a second later. */
  var UPNEXT_WINDOW_S = 30;
  var UPNEXT_COUNT_S = 10;

  function nextLabel(next) {
    var tag = '';
    if (next.season !== null && next.season !== undefined
        && next.episode !== null && next.episode !== undefined) {
      tag = 'S' + (next.season < 10 ? '0' : '') + next.season
        + 'E' + (next.episode < 10 ? '0' : '') + next.episode;
    }
    var parts = [];
    if (tag) { parts.push(tag); }
    if (next.episode_title) { parts.push(next.episode_title); }
    return parts.length ? parts.join('\u00a0\u00a0\u00a0') : (next.title || 'Next episode');
  }

  /* The next episode is worth a press at any point, not only in the last
   * half minute: "I have seen enough of this one" is a normal thing to feel.
   * The control disappears entirely when there is nothing after this. */
  function showNextButton(player) {
    var button = $('btn-next');
    if (player && player.next) {
      button.classList.remove('hidden');
      button.title = 'Next: ' + nextLabel(player.next);
    } else {
      button.classList.add('hidden');
    }
  }

  function hideUpNext(player) {
    if (player && player.upNextTimer) {
      clearInterval(player.upNextTimer);
      player.upNextTimer = null;
    }
    if (player) { player.upNextShown = false; }
    var box = $('upnext');
    box.classList.add('hidden');
    box.setAttribute('aria-hidden', 'true');
    $('upnext-bar').classList.remove('counting');
    $('ghostbar').classList.add('hidden');
  }

  /* Which series an episode belongs to, for the way back out. */
  function seriesKeyForVid(vid) {
    if (!state.lib || !state.lib.series) { return null; }
    for (var i = 0; i < state.lib.series.length; i++) {
      var series = state.lib.series[i];
      for (var j = 0; j < series.seasons.length; j++) {
        var episodes = series.seasons[j].episodes;
        for (var k = 0; k < episodes.length; k++) {
          if (episodes[k].vid === vid) { return series.key; }
        }
      }
    }
    return null;
  }

  /* Back out of the player to where the episode lives, rather than stepping
   * back down the episodes already watched. */
  function leavePlayer() {
    var player = state.player;
    var key = player ? seriesKeyForVid(player.vid) : null;
    var target = key ? '#/series/' + encodeURIComponent(key) : '#/';
    if (location.hash === target) { render(); return; }
    location.replace(target);
  }

  function goToNext(player) {
    if (!player || !player.next) { return; }
    var vid = player.next.vid;
    hideUpNext(player);
    /* Replaced, not pushed: running through a season should not build a
     * stack of episodes for Back to walk back down one at a time. */
    location.replace('#/play/' + vid);
  }

  function showUpNext(player, counting) {
    if (!player || !player.next || player.upNextDismissed) { return; }
    if (player.upNextShown && !counting) { return; }

    var next = player.next;
    var playable = next.status !== 'may_not_play';
    $('upnext-title').textContent = nextLabel(next);

    var label = $('upnext-label');
    var playBtn = $('upnext-play');
    var stopBtn = $('upnext-stop');
    playBtn.onclick = function () { goToNext(player); };
    stopBtn.onclick = function () {
      player.upNextDismissed = true;
      hideUpNext(player);
    };

    var box = $('upnext');
    box.classList.remove('hidden');
    box.setAttribute('aria-hidden', 'false');
    player.upNextShown = true;

    if (player.upNextTimer) {
      clearInterval(player.upNextTimer);
      player.upNextTimer = null;
    }

    /* Never start something known not to play on its own: that looks like a
     * crash rather than a choice.  Offer it instead. */
    var bar = $('upnext-bar');
    var barFill = bar.firstChild;
    if (!counting || !playable) {
      label.textContent = playable ? 'Up next' : 'Up next, may not play';
      bar.classList.remove('counting');
      barFill.style.transition = 'none';
      barFill.style.transform = 'scaleX(1)';
      return;
    }

    player.upNextLeft = UPNEXT_COUNT_S;
    label.textContent = 'Up next in ' + player.upNextLeft + 's';
    /* The bar empties a second at a time alongside the number, so the
     * countdown can be read at a glance from across a room. */
    bar.classList.add('counting');
    barFill.style.transition = 'none';
    barFill.style.transform = 'scaleX(1)';
    /* On a remote Enter has to land on something: once the video is over
     * there is nothing else worth pressing. */
    try { playBtn.focus(); } catch (e) { /* ignore */ }
    player.upNextTimer = setInterval(function () {
      if (state.player !== player) { return; }
      player.upNextLeft -= 1;
      if (player.upNextLeft <= 0) {
        goToNext(player);
        return;
      }
      label.textContent = 'Up next in ' + player.upNextLeft + 's';
      barFill.style.transition = 'transform 1s linear';
      barFill.style.transform = 'scaleX(' + (player.upNextLeft / UPNEXT_COUNT_S) + ')';
    }, 1000);
  }

  function checkUpNext(player) {
    if (!player || !player.next || player.upNextDismissed) { return; }
    var video = $('video');
    var duration = video.duration;
    if (!duration || isNaN(duration)) { return; }
    var left = duration - video.currentTime;
    if (left <= UPNEXT_WINDOW_S && left > 0) {
      showUpNext(player, false);
    } else if (player.upNextShown && !player.upNextTimer) {
      hideUpNext(player);          /* seeked back out of the window */
    }
  }

  /* ---------------- keeping the screen awake ----------------
   * A Fire TV stick sleeps on its own timer, and a browser playing video is
   * not obviously "in use" to it the way a native app is.  The Screen Wake
   * Lock API is the only lever a page has.  It is dropped whenever the tab
   * is hidden, so it has to be taken again on the way back. */
  function acquireWakeLock(player) {
    if (!navigator.wakeLock || !player || player.wakeLock) { return; }
    try {
      navigator.wakeLock.request('screen').then(function (lock) {
        if (state.player !== player) {
          try { lock.release(); } catch (e) { /* ignore */ }
          return;
        }
        player.wakeLock = lock;
        lock.addEventListener('release', function () {
          if (state.player === player) { player.wakeLock = null; }
        });
      }).catch(function () { /* refused: nothing else to try */ });
    } catch (e) { /* not supported */ }
  }

  function releaseWakeLock(player) {
    if (!player || !player.wakeLock) { return; }
    try { player.wakeLock.release(); } catch (e) { /* ignore */ }
    player.wakeLock = null;
  }

  document.addEventListener('visibilitychange', function () {
    var player = state.player;
    if (!player) { return; }
    if (document.visibilityState === 'visible' && !$('video').paused) {
      acquireWakeLock(player);
    }
  });

  function closePlayer() {
    var player = state.player;
    var video = $('video');
    if (player) {
      saveProgress(false);
      if (player.saveTimer) { clearInterval(player.saveTimer); }
      if (player.hideTimer) { clearTimeout(player.hideTimer); }
      if (player.subsPoll) { clearTimeout(player.subsPoll); }
    }
    video.onloadedmetadata = null;
    video.onerror = null;
    video.ontimeupdate = null;
    video.onplay = null;
    video.onpause = null;
    video.onwaiting = null;
    video.onplaying = null;
    video.onended = null;

    hideUpNext(player);
    releaseWakeLock(player);

    try { video.pause(); } catch (e) { /* ignore */ }
    /* Silence any showing cues before the elements go, otherwise the last
     * rendered caption can stay painted over the next video. */
    hideAllTracks();
    while (video.firstChild) { video.removeChild(video.firstChild); }
    video.removeAttribute('src');
    try { video.load(); } catch (e) { /* ignore */ }
    $('player').classList.add('hidden');
    $('player').setAttribute('aria-hidden', 'true');
    $('panel').classList.add('hidden');
    $('btn-next').classList.add('hidden');
    $('seekbar').classList.remove('scrubbing');
    $('ghostbar').classList.add('hidden');
    $('seekcue').classList.add('hidden');
    $('topdeck').classList.remove('faded');
    window.Nav.trap(null);
    lastControl = null;
    state.panel = null;
    state.player = null;
  }

  function saveProgress(force) {
    var player = state.player;
    var video = $('video');
    if (!player || !video.duration || isNaN(video.duration)) { return; }
    if (!force && video.paused) { return; }
    api('/api/progress', {
      method: 'POST',
      body: {
        vid: player.vid,
        position: video.currentTime,
        duration: video.duration
      }
    }).catch(function () { /* a dropped save is not worth bothering anyone about */ });
  }

  function updateSeek() {
    var video = $('video');
    var duration = video.duration;
    var known = duration && !isNaN(duration);
    var fraction = known ? (video.currentTime / duration) : 0;
    $('seekfill').style.width = (fraction * 100) + '%';
    $('seekknob').style.left = (fraction * 100) + '%';
    $('time-now').textContent = fmtTime(video.currentTime);
    /* Time remaining, not total: "how long until this is over" is the
     * question anyone actually has mid-episode. */
    $('time-left').textContent = known
      ? '\u2212' + fmtTime(Math.max(0, duration - video.currentTime))
      : '--:--';
    $('seekbar').setAttribute('aria-valuenow', String(Math.round(fraction * 100)));

    /* How much has arrived, drawn behind the played part. */
    var buffered = 0;
    try {
      if (known && video.buffered && video.buffered.length) {
        for (var i = 0; i < video.buffered.length; i++) {
          if (video.buffered.start(i) <= video.currentTime
              && video.buffered.end(i) >= video.currentTime) {
            buffered = video.buffered.end(i) / duration;
          }
        }
      }
    } catch (e) { /* buffered throws on some states; the bar can wait */ }
    $('seekbuf').style.width = (Math.max(fraction, buffered) * 100) + '%';
  }

  function updatePlayButton() {
    var paused = $('video').paused;
    var button = $('btn-play');
    button.classList.toggle('playing', !paused);
    button.setAttribute('aria-label', paused ? 'Play' : 'Pause');
  }

  var lastPointerWake = 0;

  function onPointerActivity() {
    /* mousemove fires constantly; throttle it so we are not touching the DOM
     * dozens of times a second on a Pi-served page. */
    var now = Date.now();
    if (now - lastPointerWake < 150) { return; }
    lastPointerWake = now;
    if (state.player) { showControls(); }
  }

  /* Which control the viewer was last on, so that bringing the deck back
   * puts them where they left off instead of at the start of the row. */
  var lastControl = null;

  /* The chrome is two decks, top and bottom, that come and go together. */
  function deckContains(node) {
    return $('controls').contains(node) || $('topdeck').contains(node);
  }

  function focusInControls() {
    var active = document.activeElement;
    return !!(active && active !== document.body && deckContains(active));
  }

  function setDeckFaded(faded) {
    $('controls').classList.toggle('faded', faded);
    $('topdeck').classList.toggle('faded', faded);
    $('player').classList.toggle('idle', faded);
  }

  function showControls() {
    setDeckFaded(false);
    $('ghostbar').classList.add('hidden');
    /* A deck nobody is standing on cannot be driven by a remote: the first
     * arrow press would otherwise set off from whatever the page focused
     * last, which after opening a video is a tile behind the player. */
    if (!focusInControls() && !upNextHasFocus()) {
      var target = (lastControl && deckContains(lastControl)
        && !lastControl.classList.contains('hidden'))
        ? lastControl : $('btn-play');
      try { target.focus(); } catch (e) { /* ignore */ }
    }
    scheduleHide();
  }

  function upNextHasFocus() {
    var active = document.activeElement;
    return !!(active && $('upnext').contains(active)
      && !$('upnext').classList.contains('hidden'));
  }

  /* Letting go of focus on the way out is what stops a button coming back
   * still wearing its ring, and what lets Enter mean "pause" again. */
  function dropControlFocus() {
    if (!focusInControls()) { return; }
    lastControl = document.activeElement;
    try { lastControl.blur(); } catch (e) { /* ignore */ }
  }

  function hideControls() {
    var player = state.player;
    if (player && player.hideTimer) { clearTimeout(player.hideTimer); }
    panelClose();
    dropControlFocus();
    setDeckFaded(true);
  }

  /* While the controls are hidden the remote drives the video directly, so
   * every press needs to say on screen what it just did. */
  var seekCueTimer = null;
  function showSeekCue(text) {
    var cue = $('seekcue');
    cue.textContent = text;
    cue.classList.remove('hidden');

    /* The cue says how far the press went; the line says where that left
     * you in the episode, which the hidden deck would otherwise take away. */
    var video = $('video');
    var ghost = $('ghostbar');
    if (video.duration && !isNaN(video.duration)) {
      ghost.firstChild.style.width =
        ((video.currentTime / video.duration) * 100) + '%';
      ghost.classList.remove('hidden');
    }

    if (seekCueTimer) { clearTimeout(seekCueTimer); }
    seekCueTimer = setTimeout(function () {
      cue.classList.add('hidden');
      ghost.classList.add('hidden');
    }, 1400);
  }

  function scheduleHide() {
    var player = state.player;
    if (!player) { return; }
    if (player.hideTimer) { clearTimeout(player.hideTimer); }
    var video = $('video');
    if (video.paused) { return; }
    player.hideTimer = setTimeout(function () {
      if (!$('panel').classList.contains('hidden')) { return; }
      dropControlFocus();
      setDeckFaded(true);
    }, HIDE_CONTROLS_MS);
  }

  function seekBy(seconds, quietly) {
    var video = $('video');
    if (!video.duration || isNaN(video.duration)) { return; }
    video.currentTime = Math.max(0, Math.min(video.duration - 1, video.currentTime + seconds));
    updateSeek();
    if (!quietly) { showControls(); }
  }

  function togglePlay() {
    var video = $('video');
    if (video.paused) { video.play(); } else { video.pause(); }
    showControls();
  }

  function panelOpen(title, nodes, note) {
    var panel = $('panel');
    while (panel.firstChild) { panel.removeChild(panel.firstChild); }
    panel.appendChild(el('h3', { text: title }));
    panel.appendChild(el('div', { cls: 'opts' }, nodes));
    if (note) { panel.appendChild(el('div', { cls: 'note', text: note })); }
    panel.classList.remove('hidden');
    showControls();
    setTimeout(function () { window.Nav.focusFirst(panel); }, 30);
  }

  var PANEL_OWNERS = { speed: 'btn-speed', subs: 'btn-subs', audio: 'btn-audio' };

  function panelClose() {
    var panel = $('panel');
    var hadFocus = panel.contains(document.activeElement);
    var owner = PANEL_OWNERS[state.panel];
    panel.classList.add('hidden');
    state.panel = null;
    /* Closing a panel must not drop focus into nowhere, or the next arrow
     * press has to guess where it was. Go back to the button that opened
     * it, which is also where the eye already is. */
    if (hadFocus && owner && state.player
        && !$('topdeck').classList.contains('faded')) {
      try { $(owner).focus(); } catch (e) { /* ignore */ }
    }
    scheduleHide();
  }

  /* A control that opens a panel should also shut it. Pressing Subtitles
   * twice is how anyone expects to change their mind, and on a remote there
   * is no click-outside to fall back on.
   *
   * The owner is recorded before the panel opens rather than after, because
   * the subtitles panel fetches before it draws and a second press during
   * that wait has to count. Pressing a different control switches panels
   * instead of closing, which is what "Subtitles, no, Audio" should do. */
  function panelToggle(owner, open) {
    return function () {
      if (state.panel === owner) {
        panelClose();
        return;
      }
      state.panel = owner;
      open();
    };
  }

  function openSpeedPanel() {
    var player = state.player;
    var video = $('video');
    var buttons = SPEEDS.map(function (speed, index) {
      return el('button', {
        cls: 'ctl' + (index === player.speedIndex ? ' on' : ''),
        'aria-pressed': index === player.speedIndex ? 'true' : 'false',
        'data-nav': '', tabindex: '0', type: 'button',
        text: speed.toFixed(2).replace(/0$/, '').replace(/\.$/, '') + '\u00d7',
        on: {
          click: function () {
            player.speedIndex = index;
            video.playbackRate = speed;
            $('btn-speed').textContent = speed + '\u00d7';
            panelClose();
            toast('Speed ' + speed + '\u00d7');
          }
        }
      });
    });
    panelOpen('Playback speed', buttons);
  }

  function openSubsPanel() {
    var player = state.player;
    if (!player) { return; }

    /* Show whatever is already known straight away, then refresh. */
    if (player.subsData) {
      renderSubsPanel(player.subsData);
      if (!player.subsData.pending) { return; }
    } else {
      panelOpen('Subtitles', [
        el('button', {
          cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button',
          text: 'Looking\u2026', disabled: 'disabled'
        })
      ]);
    }

    api('/api/subs/' + player.vid).then(function (data) {
      if (state.player !== player) { return; }
      player.subsData = data;
      if (state.panel === 'subs') { renderSubsPanel(data); }
      if (data.pending) { pollSubs(player, 0); }
    }).catch(function (err) {
      toast('Could not load subtitles: ' + err.message);
    });
  }

  function pollSubs(player, attempt) {
    if (player.subsPoll) { clearTimeout(player.subsPoll); }
    if (attempt > 20 || state.player !== player) { return; }
    player.subsPoll = setTimeout(function () {
      if (state.player !== player) { return; }
      api('/api/subs/' + player.vid).then(function (data) {
        if (state.player !== player) { return; }
        player.subsData = data;
        if (state.panel === 'subs' && !$('panel').classList.contains('hidden')) {
          renderSubsPanel(data);
        }
        if (data.pending) { pollSubs(player, attempt + 1); }
        else if (player.subsSearch) { reportSearch(player); }
        else if (!data.tracks.length) { toast('No subtitles found for this title.'); }
      }).catch(function () { pollSubs(player, attempt + 1); });
    }, 2000);
  }

  function renderSubsPanel(data) {
    var player = state.player;
    var video = $('video');
    if (!player) { return; }
    var nodes = [];

    /* Which one is on has to be visible, or the list is a row of identical
     * buttons and the only way to find out is to press one. */
    var current = activeTrackId();
    nodes.push(el('button', {
      cls: 'ctl' + (current ? '' : ' on'), 'data-nav': '', tabindex: '0',
      type: 'button', text: 'Off',
      'aria-pressed': current ? 'false' : 'true',
      on: {
        click: function () {
          hideAllTracks();
          panelClose();
          toast('Subtitles off');
        }
      }
    }));

    data.tracks.forEach(function (track, index) {
      nodes.push(el('button', {
        cls: 'ctl' + (current === track.id ? ' on' : ''),
        'data-nav': '', tabindex: '0', type: 'button',
        text: trackLabel(track, index),
        'aria-pressed': current === track.id ? 'true' : 'false',
        on: {
          click: function () {
            showTrack(track);
            panelClose();
            toast('Subtitles: ' + trackLabel(track, index));
          }
        }
      }));
    });

    if (data.pending) {
      nodes.push(el('button', {
        cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button',
        text: 'Searching\u2026', disabled: 'disabled'
      }));
    } else if (data.subliminal) {
      nodes.push(el('button', {
        cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button',
        text: data.tracks.length ? 'Find more\u2026' : 'Search online\u2026',
        on: { click: function () { openSubsSearchPanel(data); } }
      }));
    }

    /* Sync sits with the subtitle list because that is where you are when
     * you notice it is out, and it stays usable with the panel open so the
     * effect can be seen while adjusting. */
    if (data.tracks.length) {
      nodes.push(el('button', {
        cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button',
        text: 'Sync: ' + offsetLabel(player.subOffsetMs || 0),
        on: { click: function () { openSubSyncPanel(); } }
      }));
    }

    panelOpen('Subtitles', nodes, subsNote(data));
  }

  function offsetLabel(ms) {
    if (!ms) { return 'on time'; }
    var sign = ms > 0 ? '+' : '\u2212';
    return sign + (Math.abs(ms) / 1000).toFixed(1) + 's';
  }

  /* Positive means the subtitles were appearing too early and have been held
   * back; negative brings them forward.  Worded as what you see rather than
   * what the number does, because "delay" reads both ways to most people. */
  function openSubSyncPanel() {
    var player = state.player;
    if (!player) { return; }
    var steps = [-5000, -1000, -500, 500, 1000, 5000];
    var nodes = [];

    steps.forEach(function (step) {
      var secs = (Math.abs(step) / 1000).toFixed(step % 1000 ? 1 : 0);
      nodes.push(el('button', {
        cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button',
        text: (step > 0 ? 'Later ' : 'Earlier ') + secs + 's',
        on: {
          click: function () {
            var next = (player.subOffsetMs || 0) + step;
            if (next > 120000) { next = 120000; }
            if (next < -120000) { next = -120000; }
            applySubOffset(player, next);
            openSubSyncPanel();
          }
        }
      }));
    });

    nodes.push(el('button', {
      cls: 'ctl primary', 'data-nav': '', tabindex: '0', type: 'button',
      text: 'Reset to on time',
      on: {
        click: function () {
          applySubOffset(player, 0);
          openSubSyncPanel();
        }
      }
    }));

    nodes.push(el('button', {
      cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button', text: 'Back',
      on: { click: function () { openSubsPanel(); } }
    }));

    panelOpen('Subtitle sync', nodes,
              'Now: ' + offsetLabel(player.subOffsetMs || 0)
              + '.  Later means the text waits longer before showing.');
  }

  function trackLabel(track, index) {
    var label = track.label || ('Track ' + (index + 1));
    var where = { external: 'file', embedded: 'in video', subliminal: 'downloaded' };
    var origin = where[track.origin];
    /* Some sources already name themselves in the label the server sends,
     * and saying it twice is how "ENG (downloaded) (downloaded)" happens. */
    if (!origin || label.toLowerCase().indexOf('(' + origin) !== -1) { return label; }
    return label + '  (' + origin + ')';
  }

  function subsNote(data) {
    var parts = [];
    if (data.skipped && data.skipped.length) {
      parts.push(data.skipped.length + ' track(s) skipped: '
        + data.skipped.map(function (s) { return s.reason || s.codec; }).join('; '));
    }
    if (!data.pending && !data.tracks.length && !data.subliminal) {
      parts.push('No embedded track and no subtitle file beside the video. '
        + 'subliminal is not installed, so there is nothing to download with.');
    }
    return parts.join(' ');
  }

  /* Second level: pick a language and a source, then search. */
  function openSubsSearchPanel(data) {
    var player = state.player;
    var languages = data.languages && data.languages.length
      ? data.languages : [data.default_language || 'en'];
    var providers = data.providers || [];

    if (player.subsLanguage === undefined || languages.indexOf(player.subsLanguage) === -1) {
      player.subsLanguage = data.default_language || languages[0];
    }
    if (player.subsProvider === undefined) { player.subsProvider = ''; }

    function draw() {
      var nodes = [];

      nodes.push(el('div', { cls: 'panelrow', text: 'Language' }));
      languages.forEach(function (code) {
        nodes.push(el('button', {
          cls: 'ctl' + (code === player.subsLanguage ? ' on' : ''),
          'aria-pressed': code === player.subsLanguage ? 'true' : 'false',
          'data-nav': '', tabindex: '0', type: 'button', text: code,
          on: {
            click: function () { player.subsLanguage = code; draw(); }
          }
        }));
      });

      if (providers.length) {
        nodes.push(el('div', { cls: 'panelrow', text: 'Source' }));
        nodes.push(el('button', {
          cls: 'ctl' + (player.subsProvider === '' ? ' on' : ''),
          'aria-pressed': player.subsProvider === '' ? 'true' : 'false',
          'data-nav': '', tabindex: '0', type: 'button', text: 'Best match',
          on: { click: function () { player.subsProvider = ''; draw(); } }
        }));
        providers.forEach(function (name) {
          nodes.push(el('button', {
            cls: 'ctl' + (name === player.subsProvider ? ' on' : ''),
            'aria-pressed': name === player.subsProvider ? 'true' : 'false',
            'data-nav': '', tabindex: '0', type: 'button', text: name,
            on: { click: function () { player.subsProvider = name; draw(); } }
          }));
        });
      }

      nodes.push(el('div', { cls: 'panelrow' }));
      nodes.push(el('button', {
        cls: 'ctl primary', 'data-nav': '', tabindex: '0', type: 'button',
        text: 'Search ' + player.subsLanguage
          + (player.subsProvider ? ' on ' + player.subsProvider : ''),
        on: { click: function () { runSubsSearch(data); } }
      }));
      nodes.push(el('button', {
        cls: 'ctl', 'data-nav': '', tabindex: '0', type: 'button', text: 'Back',
        on: { click: function () { renderSubsPanel(player.subsData || data); } }
      }));

      panelOpen('Find subtitles', nodes,
        'Each language and source combination is only searched once. '
        + 'Results are added to the list, so you can try several and pick.');
    }

    draw();
  }

  /* A search that came back with nothing new has to say so. Counting tracks
   * before and after is the only way to tell: a title that already had a
   * subtitle still has one when the chosen source draws a blank, and
   * without this the panel simply sat there looking unchanged. */
  function reportSearch(player) {
    var search = player.subsSearch;
    if (!search) { return; }
    player.subsSearch = null;
    var now = ((player.subsData && player.subsData.tracks) || []).length;
    if (now > search.before) { return; }
    toast(search.provider
      ? search.provider + ' had no ' + search.language
        + ' subtitles for this episode.'
      : 'No ' + search.language + ' subtitles found for this episode.', 5000);
  }

  function runSubsSearch(data) {
    var player = state.player;
    var body = { vid: player.vid, language: player.subsLanguage };
    if (player.subsProvider) { body.providers = [player.subsProvider]; }
    player.subsSearch = {
      before: ((player.subsData && player.subsData.tracks) || data.tracks || []).length,
      provider: player.subsProvider || '',
      language: body.language
    };

    var waiting = {
      tracks: (player.subsData && player.subsData.tracks) || data.tracks || [],
      skipped: data.skipped || [], pending: true,
      subliminal: true, providers: data.providers, languages: data.languages,
      default_language: data.default_language
    };
    player.subsData = waiting;
    renderSubsPanel(waiting);

    api('/api/subs/fetch', { method: 'POST', body: body })
      .then(function (result) {
        if (state.player !== player) { return; }
        player.subsData = result;
        if (state.panel === 'subs' && !$('panel').classList.contains('hidden')) {
          renderSubsPanel(result);
        }
        if (result.pending) { pollSubs(player, 0); }
        else { reportSearch(player); }
      })
      .catch(function (err) {
        player.subsSearch = null;
        toast('Could not search: ' + err.message);
      });
  }

  /* The id of the subtitle track currently showing, or '' for none. */
  function activeTrackId() {
    var player = state.player;
    if (!player || !player.trackEls) { return ''; }
    for (var id in player.trackEls) {
      if (!Object.prototype.hasOwnProperty.call(player.trackEls, id)) { continue; }
      var node = player.trackEls[id];
      if (node && node.track && node.track.mode === 'showing') { return id; }
    }
    return '';
  }

  function hideAllTracks() {
    var video = $('video');
    var list = video.textTracks;
    if (!list) { return; }
    for (var i = 0; i < list.length; i++) {
      try { list[i].mode = 'disabled'; } catch (e) { /* ignore */ }
    }
  }

  /* One <track> element per subtitle id, created once and reused.  Keyed by
   * id rather than counted, so a subtitle downloaded mid-playback still gets
   * an element, and so indices can never drift out of step with the list. */
  function trackElementFor(track) {
    var player = state.player;
    if (!player) { return null; }
    if (!player.trackEls) { player.trackEls = {}; }
    if (player.trackEls[track.id]) { return player.trackEls[track.id]; }
    var node = el('track', {
      kind: 'subtitles',
      label: track.label || 'Subtitles',
      srclang: (track.language || 'en').slice(0, 2),
      src: '/sub/' + player.vid + '/' + encodeURIComponent(track.id) + '.vtt'
    });
    $('video').appendChild(node);
    player.trackEls[track.id] = node;
    return node;
  }

  /* ---------------- subtitle timing ----------------
   * Shifting cues in the player rather than rewriting the file: it is
   * instant, costs no disk, and a subtitle that is out by a second should
   * not need a minute of Pi CPU to put right.  Each element remembers the
   * shift already applied to it, because cues load asynchronously and a
   * track shown later must not be shifted twice - or not at all. */
  function shiftCues(node, delta) {
    if (!delta || !node || !node.track) { return false; }
    var cues = node.track.cues;
    if (!cues || !cues.length) { return false; }
    for (var i = 0; i < cues.length; i++) {
      var cue = cues[i];
      var start = cue.startTime + delta;
      var end = cue.endTime + delta;
      if (start < 0) { start = 0; }
      if (end < start) { end = start; }
      try {
        /* Order matters: a cue may never have start after end, not even for
         * the instant between the two assignments. */
        if (delta > 0) { cue.endTime = end; cue.startTime = start; }
        else { cue.startTime = start; cue.endTime = end; }
      } catch (e) { /* this engine will not have it; nothing to undo */ }
    }
    return true;
  }

  function syncTrackOffset(node) {
    var player = state.player;
    if (!player || !node) { return; }
    var want = (player.subOffsetMs || 0) / 1000;
    var have = node._offsetApplied || 0;
    if (Math.abs(want - have) < 0.001) { return; }
    if (shiftCues(node, want - have)) { node._offsetApplied = want; }
  }

  function applySubOffset(player, offsetMs) {
    if (!player) { return; }
    player.subOffsetMs = offsetMs;
    var els = player.trackEls || {};
    Object.keys(els).forEach(function (id) { syncTrackOffset(els[id]); });
    api('/api/sub-offset', {
      method: 'POST',
      body: { vid: player.vid, offset_ms: offsetMs }
    }).catch(function () { /* the shift already applied; saving is a bonus */ });
  }

  /* A subtitle written for a different frame rate does not sit at a constant
   * offset - it slides, and no single shift can fix it.  The giveaway is the
   * last cue landing a long way from the end of the video, in proportion. */
  function checkSubDrift(player, node) {
    if (!player || player.driftWarned || !node || !node.track) { return; }
    var cues = node.track.cues;
    var duration = $('video').duration;
    if (!cues || !cues.length || !duration || isNaN(duration)) { return; }
    var last = cues[cues.length - 1].endTime - (node._offsetApplied || 0);
    if (last < duration * 0.5) { return; }   /* partial subtitles, not drift */
    var ratio = duration / last;
    if (ratio > 1.02 || ratio < 0.98) {
      player.driftWarned = true;
      var pct = Math.abs(Math.round((ratio - 1) * 1000) / 10);
      toast('These subtitles look timed for a different release (about '
        + pct + '% off over the episode). If they start right but slip '
        + 'further as it goes on, Sync cannot fix it - it shifts everything '
        + 'by the same amount. Try another file from the Subtitles list.',
        11000);
    }
  }

  function showTrack(track) {
    var player = state.player;
    var node = trackElementFor(track);
    if (!node) { return; }
    hideAllTracks();
    /* The TextTrack object is usually there as soon as the element is in the
     * DOM, but not on every engine - retry briefly rather than silently
     * failing to turn the subtitle on. */
    var attempts = 0;
    (function enable() {
      if (!state.player || state.player !== player) { return; }
      if (node.track) {
        hideAllTracks();
        node.track.mode = 'showing';
        /* Cues arrive after the mode is set, so the shift has to wait for
         * them rather than being applied the instant the track exists. */
        var tries = 0;
        (function settle() {
          if (!state.player || state.player !== player) { return; }
          syncTrackOffset(node);
          checkSubDrift(player, node);
          var cues = node.track && node.track.cues;
          if ((!cues || !cues.length) && tries++ < 25) {
            setTimeout(settle, 120);
          }
        }());
        return;
      }
      if (attempts++ < 20) { setTimeout(enable, 100); }
    }());
  }

  function openAudioPanel() {
    var player = state.player;
    var item = player.item || {};
    var tracks = item.audio_tracks || [];
    var currentTrack = item.audio_track || 0;
    var currentDelay = item.audio_delay_ms || 0;
    var nodes = [];

    /* Only worth showing when there is something to choose between. */
    if (tracks.length > 1) {
      nodes.push(el('div', { cls: 'panelrow', text: 'Audio track' }));
      tracks.forEach(function (track) {
        nodes.push(el('button', {
          cls: 'ctl' + (track.track === currentTrack ? ' on' : ''),
          'aria-pressed': track.track === currentTrack ? 'true' : 'false',
          'data-nav': '', tabindex: '0', type: 'button',
          text: (track.track + 1) + '. ' + track.label,
          on: { click: function () { applyAudioTrack(track); } }
        }));
      });
    }

    nodes.push(el('div', { cls: 'panelrow', text: 'Sync' }));
    DELAYS.forEach(function (ms) {
      nodes.push(el('button', {
        cls: 'ctl' + (ms === currentDelay ? ' on' : ''),
        'aria-pressed': ms === currentDelay ? 'true' : 'false',
        'data-nav': '', tabindex: '0', type: 'button',
        text: ms === 0 ? 'In sync' : (ms > 0 ? '+' : '') + (ms / 1000) + 's',
        on: { click: function () { applyAudioDelay(ms); } }
      }));
    });

    var note = 'Positive delays the audio, negative pulls it earlier. Your '
      + 'place in the episode is kept and the video is never re-encoded.';
    if (tracks.length > 1) {
      note = 'This episode has ' + tracks.length + ' audio tracks. Switching '
        + 'builds a copy that plays the one you pick, which takes a moment. '
        + note;
    }
    panelOpen('Audio', nodes, note);
  }

  function applyAudioDelay(ms) {
    applyAudioChange(
      '/api/audio-delay', { vid: state.player.vid, ms: ms },
      function (item) { return (item.audio_delay_ms || 0) === ms; },
      ms === 0 ? 'Removing the audio delay\u2026'
        : 'Preparing a copy with ' + (ms / 1000) + 's delay\u2026',
      ms === 0 ? 'Audio back in sync' : 'Audio delay ' + (ms / 1000) + 's applied');
  }

  function applyAudioTrack(track) {
    applyAudioChange(
      '/api/audio-track', { vid: state.player.vid, track: track.track },
      function (item) { return (item.audio_track || 0) === track.track; },
      'Switching to ' + track.label + '\u2026',
      'Now playing ' + track.label);
  }

  /* Both audio changes work the same way: ask the server for a copy, wait for
   * the record to say it is ready, then reload the same URL at the same
   * position.  They share one variant file on the server, so they also share
   * this. */
  function applyAudioChange(path, body, matches, pending, settled) {
    var player = state.player;
    var video = $('video');
    var position = video.currentTime;
    var wasPlaying = !video.paused;
    panelClose();
    toast(pending, 6000);

    api(path, { method: 'POST', body: body })
      .then(function () {
        waitForVariant(player, matches, position, wasPlaying, settled, 0);
      })
      .catch(function (err) { toast('Could not apply: ' + err.message, 5000); });
  }

  function waitForVariant(player, matches, position, wasPlaying, settled, attempts) {
    /* The viewer can move to another episode while a variant is building;
     * reloading then would drop them back into the one they left. */
    if (state.player !== player) { return; }
    if (attempts > 240) {
      toast('This is taking longer than expected; it will apply once ready.', 6000);
      return;
    }

    function retry() {
      waitForVariant(player, matches, position, wasPlaying, settled, attempts + 1);
    }

    api('/api/title/' + player.vid).then(function (item) {
      if (state.player !== player) { return; }
      if (!matches(item)) { setTimeout(retry, 2000); return; }
      player.item = item;
      var video = $('video');
      $('spinner').classList.remove('hidden');
      video.src = '/video/' + player.vid + '?t=' + Date.now();
      video.load();
      video.onloadedmetadata = function () {
        $('spinner').classList.add('hidden');
        video.currentTime = Math.min(position, (video.duration || position) - 1);
        updateSeek();
        if (wasPlaying) { video.play(); }
        toast(settled);
      };
    }).catch(function () { setTimeout(retry, 2000); });
  }

  function toggleFullscreen() {
    var target = $('player');
    var doc = document;
    var isFull = doc.fullscreenElement || doc.webkitFullscreenElement;
    try {
      if (isFull) {
        if (doc.exitFullscreen) { doc.exitFullscreen(); }
        else if (doc.webkitExitFullscreen) { doc.webkitExitFullscreen(); }
      } else {
        if (target.requestFullscreen) { target.requestFullscreen(); }
        else if (target.webkitRequestFullscreen) { target.webkitRequestFullscreen(); }
        else if ($('video').webkitEnterFullscreen) { $('video').webkitEnterFullscreen(); }
        else { toast('This browser will not go fullscreen from a page.'); }
      }
    } catch (e) {
      toast('Fullscreen was refused by the browser.');
    }
    showControls();
  }

  /* ---------------- routing ---------------- */

  function parseHash() {
    var hash = location.hash.replace(/^#\/?/, '');
    var parts = hash.split('/');
    var head = parts[0] || 'home';
    if (head === 'series' && parts[1]) {
      return { name: 'series-detail', key: decodeURIComponent(parts[1]) };
    }
    if (head === 'play' && parts[1]) { return { name: 'play', vid: parts[1] }; }
    if (head === 'fix' && parts[1]) { return { name: 'fix', vid: parts[1] }; }
    if (head === 'series' || head === 'movies' || head === 'unsorted') {
      return { name: head };
    }
    return { name: 'home' };
  }

  function render() {
    var route = parseHash();
    state.route = route;

    if (route.name !== 'play' && state.player) { closePlayer(); }

    if (!state.lib && route.name !== 'play' && route.name !== 'fix') {
      setView([band([el('div', { cls: 'empty', text: 'Loading\u2026' })])], false);
      return;
    }

    if (route.name === 'play') { openPlayer(route.vid); return; }
    if (route.name === 'fix') { renderFix(route.vid); return; }
    if (route.name === 'series-detail') { renderSeries(route.key); return; }
    if (route.name === 'home') { renderHome(); return; }
    renderAll(route.name);
  }

  function refresh() {
    return api('/api/library').then(function (data) {
      state.lib = data;
      if (state.route.name !== 'play') { render(); }
      return data;
    }).catch(function (err) {
      setView([band([el('div', {
        cls: 'empty', text: 'Cannot reach the server: ' + err.message
      })])], false);
    });
  }

  function pollStatus() {
    api('/api/status').then(function (status) {
      var bits = [];
      if (status.current) {
        bits.push(status.current.stage + ': ' + status.current.file);
      } else if (status.pending) {
        bits.push(status.pending + ' file(s) queued');
      }
      bits.push(status.free_human + ' free');
      if (status.dry_run) { bits.push('dry run'); }
      $('statusline').textContent = bits.join('  \u00b7  ');

      /* Pick up newly processed titles without a manual reload. */
      if (status.current && !state.lib) { return; }
      if (status.pending === 0 && state.pendingSeen) {
        state.pendingSeen = false;
        refresh();
      }
      if (status.pending > 0) { state.pendingSeen = true; }
    }).catch(function () {
      $('statusline').textContent = 'server unreachable';
    });
  }

  /* ---------------- wiring ---------------- */

  function init() {
    if (TV) {
      document.body.classList.add('tv');
      /* Left and right seek now, so the bar is a read-out and must not be a
       * stop on the way between the buttons and the rest of the controls. */
      var bar = $('seekbar');
      bar.removeAttribute('data-nav');
      bar.removeAttribute('tabindex');
    }

    $('btn-play').addEventListener('click', togglePlay);
    $('btn-back10').addEventListener('click', function () { seekBy(-10); });
    $('btn-fwd10').addEventListener('click', function () { seekBy(30); });
    $('btn-speed').addEventListener('click', panelToggle('speed', openSpeedPanel));
    $('btn-subs').addEventListener('click', panelToggle('subs', openSubsPanel));
    $('btn-audio').addEventListener('click', panelToggle('audio', openAudioPanel));
    $('btn-next').addEventListener('click', function () { goToNext(state.player); });
    $('btn-full').addEventListener('click', toggleFullscreen);
    $('btn-close').addEventListener('click', leavePlayer);

    /* The seek bar keeps left/right for itself.  stopPropagation() is enough
     * because nav.js listens on document in the bubble phase. */
    $('seekbar').addEventListener('keydown', function (event) {
      var key = event.key;
      var code = event.keyCode || event.which;
      if (key === 'ArrowLeft' || key === 'Left' || code === 37) {
        seekBy(-10); event.stopPropagation(); event.preventDefault();
      } else if (key === 'ArrowRight' || key === 'Right' || code === 39) {
        seekBy(30); event.stopPropagation(); event.preventDefault();
      } else if (key === 'Enter' || code === 13) {
        togglePlay(); event.stopPropagation(); event.preventDefault();
      }
    }, false);

    /* Any sign of life wakes the controls: mouse, touch or remote. */
    var playerEl = $('player');
    playerEl.addEventListener('mousemove', onPointerActivity, false);
    playerEl.addEventListener('mousedown', onPointerActivity, false);
    playerEl.addEventListener('wheel', onPointerActivity, false);
    playerEl.addEventListener('touchstart', onPointerActivity, false);
    playerEl.addEventListener('touchmove', onPointerActivity, false);

    /* Clicking the picture itself toggles playback, as a player should. */
    $('video').addEventListener('click', function () {
      if (!$('controls').classList.contains('faded')) { togglePlay(); }
      showControls();
    }, false);

    /* Click to jump, hold to scrub. The fill's smoothing transition is off
     * while dragging so the bar tracks the pointer instead of chasing it. */
    var bar = $('seekbar');
    function seekToPointer(clientX) {
      var video = $('video');
      if (!video.duration || isNaN(video.duration)) { return; }
      var rect = bar.getBoundingClientRect();
      var fraction = (clientX - rect.left) / rect.width;
      video.currentTime = Math.max(0, Math.min(1, fraction)) * video.duration;
      updateSeek();
    }
    bar.addEventListener('mousedown', function (event) {
      bar.classList.add('scrubbing');
      seekToPointer(event.clientX);
      event.preventDefault();
    }, false);
    document.addEventListener('mousemove', function (event) {
      if (!bar.classList.contains('scrubbing')) { return; }
      seekToPointer(event.clientX);
      showControls();
    }, false);
    document.addEventListener('mouseup', function () {
      bar.classList.remove('scrubbing');
    }, false);

    var tabs = document.querySelectorAll('#tabs .tab');
    for (var i = 0; i < tabs.length; i++) {
      (function (button) {
        button.addEventListener('click', function () {
          var name = button.getAttribute('data-tab');
          location.hash = (name === 'home') ? '#/' : '#/' + name;
        });
      }(tabs[i]));
    }

    window.Nav.onKey = function (action) {
      if (state.modal) { return false; }
      if (!state.player) { return false; }

      var panelShowing = !$('panel').classList.contains('hidden');
      var controlsHidden = $('controls').classList.contains('faded');

      /* On the remote the video itself is the thing being operated, so with
       * the controls out of the way the D-pad drives playback rather than
       * moving a focus ring around. A panel on screen owns the keys instead:
       * arrowing through subtitle options must not scrub the video. */
      if (TV && !panelShowing) {
        if (controlsHidden) {
          if (action === 'enter') {
            togglePlay();
            showSeekCue($('video').paused ? 'Paused' : 'Playing');
            return true;
          }
          if (action === 'left') {
            seekBy(-10, true);
            showSeekCue('\u2039\u2039\u00a010s\u00a0\u00a0\u00a0'
              + fmtTime($('video').currentTime));
            return true;
          }
          if (action === 'right') {
            seekBy(30, true);
            showSeekCue('30s\u00a0\u203a\u203a\u00a0\u00a0\u00a0'
              + fmtTime($('video').currentTime));
            return true;
          }
          if (action === 'down') { showControls(); return true; }
          /* Up with nothing showing: stay out of the way. */
          if (action === 'up') { return true; }
          return false;
        }
        /* Up is "go up", and at the top of the chrome that means out of the
         * way. One rule, and it never traps focus in the top deck. */
        if (action === 'up') {
          if (window.Nav.move('up')) { scheduleHide(); return true; }
          hideControls();
          return true;
        }
      }

      /* Any other key wakes the controls up. */
      showControls();
      if (action === 'enter' && document.activeElement === document.body) {
        togglePlay();
        return true;
      }
      return false;
    };

    window.Nav.onBack = function () {
      if (state.modal) { closeModal(); return true; }
      if (state.player && !$('panel').classList.contains('hidden')) {
        panelClose();
        return true;
      }
      if (state.player) { leavePlayer(); return true; }
      if (location.hash && location.hash !== '#/' && location.hash !== '#') {
        history.back();
        return true;
      }
      return false;
    };

    window.addEventListener('hashchange', render, false);
    window.addEventListener('beforeunload', function () {
      if (state.player) { saveProgress(true); }
    }, false);

    document.addEventListener('visibilitychange', function () {
      if (document.hidden && state.player) { saveProgress(true); }
    }, false);

    render();
    refresh();
    pollStatus();
    state.statusTimer = setInterval(pollStatus, 5000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, false);
  } else {
    init();
  }
}());
