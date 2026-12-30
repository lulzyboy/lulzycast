/* Lulzycast web subtitles: shows a channel's OBS subtitles on an HLS player.
 *
 *   <script src="https://YOUR-LULZYCAST-SERVER/subtitles/lulzycast-subtitles.js"></script>
 *   ...after hls.attachMedia(video):
 *   LulzycastSubtitles.attach(video, hls, { channel: "music" });
 *
 * The lines go into the <video> as a normal subtitle track, so they show in fullscreen
 * and the browser's CC menu turns them on and off. They are timed from the clock times
 * in the HLS playlist (#EXT-X-PROGRAM-DATE-TIME), so they stay right however far
 * behind live the viewer is. Without hls.js (Safari playing HLS itself) pass null for
 * hls: Safari gives the same clock through video.getStartDate().
 *
 * Options:
 *   channel  the Lulzycast channel id; default: from the stream URL, the folder name
 *            without its last "_part" (".../music_1080/index.m3u8" -> "music")
 *   base     where the .json files are; default: where this script came from
 *   label    the track's name in the CC menu (default "Subtitles")
 *   language default "en"
 *   show     false (default): off until picked in the CC menu; true: on from the start
 *   delay    extra seconds, + later, - earlier (default 0; the server has its own)
 */
(function () {
  "use strict";
  var me = document.currentScript && document.currentScript.src;
  var BASE = me ? me.replace(/[^/]*([?#].*)?$/, "") : "/subtitles/";
  var POLL = 5000;          // ms between fetches of the channel's file
  var STALE = 150;          // s: no upload this long before the picture (OBS closed) -> nothing

  function guessChannel(url) {
    var m = /\/([A-Za-z0-9_]+)\/[^/]*$/.exec(String(url || "").split(/[?#]/)[0]);
    return m ? m[1].replace(/_[A-Za-z0-9]+$/, "") : "";
  }

  function addStyle() {
    if (document.getElementById("lulzycast-subtitles-style")) return;
    var s = document.createElement("style");
    s.id = "lulzycast-subtitles-style";
    s.textContent = "video::cue{background:rgba(0,0,0,.75);color:#fff;" +
      "font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;line-height:1.25}";
    document.head.appendChild(s);
  }

  // clock time (unix seconds) of video.currentTime 0, or null while not known yet
  function zeroClock(video, hls) {
    if (hls && hls.playingDate && video.currentTime > 0)
      return hls.playingDate.getTime() / 1000 - video.currentTime;
    if (!hls && typeof video.getStartDate === "function") {
      var d = video.getStartDate();
      if (d && !isNaN(d.getTime()) && d.getTime() > 0) return d.getTime() / 1000;
    }
    return null;
  }

  function attach(video, hls, opts) {
    opts = opts || {};
    if (video._lulzycastSubs) video._lulzycastSubs.stop();
    var channel = opts.channel || guessChannel(hls && hls.url ? hls.url : video.currentSrc || video.src);
    if (!channel) { console.warn("lulzycast subtitles: no channel id"); return { stop: function () {} }; }
    var url = (opts.base || BASE).replace(/\/?$/, "/") + encodeURIComponent(channel) + ".json";
    var extra = Number(opts.delay) || 0;
    addStyle();

    // one track per <video>, kept when the stream changes (tracks can't be removed)
    var track = video._lulzycastTrack;
    if (!track) {
      track = video._lulzycastTrack = video.addTextTrack("subtitles", opts.label || "Subtitles", opts.language || "en");
      track.mode = opts.show === true ? "showing" : "hidden";   // off until picked in the CC menu
    }
    var Cue = window.VTTCue || window.TextTrackCue;
    var data = null, built = "", stopped = false, timer = null;

    function clear() {
      var c = track.cues;
      if (c) for (var i = c.length - 1; i >= 0; i--) track.removeCue(c[i]);
    }

    function build() {
      var zero = zeroClock(video, hls);
      if (zero === null || !data) return;
      // by the stream's clock, not the viewer's (which can be off)
      var fresh = zero + video.currentTime - (data.updated || 0) < STALE;
      // rebuild only when something moved: new data, or the clock mapping by > 0.25 s
      var key = (fresh ? data.updated : "stale") + "|" + Math.round(zero * 4);
      if (key === built) return;
      built = key;
      clear();
      if (!fresh) return;
      var items = data.items || [];
      for (var i = 0; i < items.length; i++) {
        // item i is on from its "from" until the next one's
        var it = items[i], from = (it.from || it.start) + extra;
        var until = i + 1 < items.length ? (items[i + 1].from || items[i + 1].start) + extra : Infinity;
        for (var j = 0; j < (it.cues || []).length; j++) {
          var q = it.cues[j];
          var a = Math.max(it.start + extra + q[0], from), b = Math.min(it.start + extra + q[1], until);
          if (b <= a) continue;
          try { track.addCue(new Cue(a - zero, b - zero, q[2])); } catch (e) { /* old browser */ }
        }
      }
    }

    function poll() {
      if (stopped) return;
      fetch(url, { cache: "no-store" }).then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) { if (!stopped) { data = d; build(); } })
        .catch(function () {})
        .then(function () { if (!stopped) timer = setTimeout(poll, POLL); });
    }

    function onTime() { build(); }
    video.addEventListener("playing", onTime);
    video.addEventListener("seeked", onTime);
    var tick = setInterval(build, 2000);
    poll();

    var handle = {
      channel: channel,
      stop: function () {
        stopped = true; clearTimeout(timer); clearInterval(tick);
        video.removeEventListener("playing", onTime); video.removeEventListener("seeked", onTime);
        clear(); if (video._lulzycastSubs === handle) video._lulzycastSubs = null;
      }
    };
    video._lulzycastSubs = handle;
    return handle;
  }

  window.LulzycastSubtitles = { attach: attach, guessChannel: guessChannel };
})();
