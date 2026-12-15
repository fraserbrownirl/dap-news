(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const screen = el("screen");
  const audio = el("audio");
  const labels = {
    en: "English",
    es: "Español",
    fr: "Français",
    de: "Deutsch",
    it: "Italiano",
    pt: "Português",
    nl: "Nederlands",
    pl: "Polski",
    ru: "Русский",
    uk: "Українська",
    tr: "Türkçe",
    ar: "العربية",
    hi: "हिन्दी",
    ja: "日本語",
    ko: "한국어",
    id: "Bahasa Indonesia",
    vi: "Tiếng Việt",
    el: "Ελληνικά",
    cs: "Čeština",
    da: "Dansk",
    sv: "Svenska",
    fi: "Suomi",
    hu: "Magyar",
    ro: "Română",
    bg: "Български",
    hr: "Hrvatski",
    sk: "Slovenčina",
    sl: "Slovenščina",
    et: "Eesti",
    lt: "Lietuvių",
    lv: "Latviešu",
    zh: "中文",
    sw: "Kiswahili",
    he: "עברית",
    no: "Norsk",
    ms: "Bahasa Melayu",
  };
  const RTL_LANGUAGES = new Set(["ar", "he"]);
  let timeline = null;
  let channelData = null;
  let currentLanguage = "en";
  let currentGeneration = null;
  let currentBeat = null;
  let currentStory = null;
  let currentSourceKey = null;
  let blocks = {};
  let initialized = false;
  let playIntent = true;
  let loadToken = 0;
  let switching = false;
  let needsRecovery = false;
  let connectionError = false;
  let pollFailures = 0;
  let pollTimer = null;
  let polling = false;
  let frameId = 0;
  let metricsGeneration;
  let nextEdition = null;
  let activeTransition = null;
  let prefetchedGeneration = null;
  let channelStats = null;
  let lastEditionSavedUsd = 0;
  let clipSettled = false;
  const BEAT_CLIP_RATE = 0.65;

  function fail(message, reconnecting = false) {
    connectionError = reconnecting;
    el("error").hidden = false;
    el("error").textContent = message;
  }

  function clearError() {
    connectionError = false;
    el("error").hidden = true;
    el("error").textContent = "";
  }

  function fit() {
    screen.classList.toggle("phone", window.innerWidth <= 600);
  }

  function beatAt(time) {
    for (const beat of timeline.beats) {
      if (time >= beat.start && time < beat.end) return beat;
    }
    return time < timeline.beats[0].start
      ? timeline.beats[0]
      : timeline.beats[timeline.beats.length - 1];
  }

  function byline(url) {
    try {
      const parsed = new URL(url);
      const first = parsed.pathname.split("/").filter(Boolean)[0];
      return first ? `@${first}` : parsed.hostname;
    } catch {
      return "Original report";
    }
  }

  function formatTime(seconds) {
    const whole = Math.max(0, Math.ceil(seconds));
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
  }

  function roomTitle(room) {
    const name = room || "desk";
    return `${name.charAt(0).toUpperCase()}${name.slice(1)}`;
  }

  function setNext(next) {
    nextEdition = next?.room
      ? { room: next.room, deadline: performance.now() + Math.max(0, Number(next.in) || 0) * 1000 }
      : null;
    renderNextUp();
  }

  function renderNextUp() {
    const panel = el("nextUp");
    if (!nextEdition) {
      panel.hidden = true;
      return;
    }
    const seconds = Math.max(0, (nextEdition.deadline - performance.now()) / 1000);
    const minutes = Math.ceil(seconds / 60);
    const unit = screen.classList.contains("phone") ? "min" : minutes === 1 ? "minute" : "minutes";
    const when = seconds < 60 ? "in under a minute" : `in ${minutes} ${unit}`;
    if (el("nextUpRoom").textContent !== roomTitle(nextEdition.room)) el("nextUpRoom").textContent = roomTitle(nextEdition.room);
    if (el("nextUpIn").textContent !== when) el("nextUpIn").textContent = when;
    panel.hidden = false;
  }

  function postLink(url) {
    let parsed;
    try { parsed = new URL(url); } catch { return { href: url, newTab: true, x: false }; }
    const host = parsed.hostname.replace(/^(www|mobile)\./, "");
    if (host !== "x.com" && host !== "twitter.com") return { href: url, newTab: true, x: false };
    const path = `${parsed.pathname}${parsed.search}`;
    const web = `https://x.com${path}`;
    const agent = navigator.userAgent || "";
    // Android: Chrome's intent URL opens the X app, falling back to the web post when it is not installed.
    if (/Android/i.test(agent)) {
      return {
        href: `intent://x.com${path}#Intent;scheme=https;package=com.twitter.android;S.browser_fallback_url=${encodeURIComponent(web)};end`,
        newTab: false,
        x: true,
      };
    }
    // iOS: a same-tab tap on an x.com universal link hands off to the X app; new tabs tend to stay in Safari.
    if (/iPhone|iPad|iPod/.test(agent) || (/Macintosh/.test(agent) && navigator.maxTouchPoints > 1)) {
      return { href: web, newTab: false, x: true };
    }
    return { href: web, newTab: true, x: true };
  }

  function reducedMotion() {
    return matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function settlePlate() {
    el("plate").classList.remove("entering");
  }

  function hideClip() {
    const clip = el("plateVideo");
    clipSettled = false;
    if (!clip) return;
    clip.pause();
    clip.classList.remove("settled", "paused");
    clip.hidden = true;
    if (clip.getAttribute("src")) {
      clip.removeAttribute("src");
      clip.load();
    }
  }

  function settleClip() {
    const clip = el("plateVideo");
    if (!clip || clip.hidden || activeTransition) return;
    clipSettled = true;
    clip.classList.add("settled");
    clip.classList.toggle("paused", audio.paused);
  }

  function syncClipPlayback() {
    const clip = el("plateVideo");
    if (!clip || clip.hidden || !clip.getAttribute("src")) return;
    if (activeTransition) {
      if (playIntent) clip.play().catch(() => {});
      else clip.pause();
      return;
    }
    if (clipSettled) {
      clip.classList.toggle("paused", audio.paused);
      return;
    }
    if (audio.paused) clip.pause();
    else clip.play().catch(() => {});
  }

  function showImage(
    src,
    caption,
    videoSrc = null,
    { loop = false, seekTo = null, playbackRate = BEAT_CLIP_RATE } = {},
  ) {
    const plate = el("plate");
    plate.alt = caption || "";
    const previous = plate.getAttribute("src");
    if (src && previous !== src) {
      if (previous && !reducedMotion()) {
        el("platePrev").src = previous;
        plate.classList.add("entering");
      }
      plate.src = src;
    }
    const clip = el("plateVideo");
    if (!clip) return;
    if (videoSrc && !reducedMotion()) {
      clip.loop = loop;
      clip.poster = src || "";
      const changed = clip.getAttribute("src") !== videoSrc;
      if (changed) {
        clipSettled = false;
        clip.classList.remove("settled", "paused");
        clip.defaultPlaybackRate = playbackRate;
        clip.playbackRate = playbackRate;
        clip.src = videoSrc;
        clip.load();
        if (playbackRate === BEAT_CLIP_RATE) {
          const tuneRate = () => {
            if (Number.isFinite(clip.duration) && clip.duration >= 4.5) {
              clip.defaultPlaybackRate = 0.92;
              clip.playbackRate = 0.92;
            }
          };
          if (clip.readyState >= 1) tuneRate();
          else clip.addEventListener("loadedmetadata", tuneRate, { once: true });
        }
      } else {
        clip.playbackRate = playbackRate;
      }
      if (typeof seekTo === "number" && seekTo > 0) {
        const applySeek = () => {
          const max = Number.isFinite(clip.duration) && clip.duration > 0 ? Math.max(0, clip.duration - 0.05) : seekTo;
          try { clip.currentTime = Math.min(seekTo, max); } catch {}
        };
        if (clip.readyState >= 1) applySeek();
        else clip.addEventListener("loadedmetadata", applySeek, { once: true });
      }
      clip.hidden = false;
      syncClipPlayback();
    } else {
      hideClip();
    }
  }

  function applyTransition(transition) {
    if (!transition?.active) {
      if (!activeTransition) return;
      activeTransition = null;
      clipSettled = false;
      currentBeat = null;
      return;
    }
    const wasActive = Boolean(activeTransition);
    activeTransition = transition;
    if (!audio.paused) audio.pause();
    el("roomName").textContent = roomTitle(transition.to);
    el("headline").textContent = `Moving to ${roomTitle(transition.to)}`;
    el("nextRoom").textContent = `${roomTitle(transition.to)} newsroom next in`;
    el("remaining").textContent = formatTime(transition.remaining || 0);
    const clip = el("plateVideo");
    const needSeek = !wasActive || !clip || clip.getAttribute("src") !== transition.video;
    showImage(
      transition.still || "",
      `Moving to ${roomTitle(transition.to)}`,
      transition.video || null,
      { loop: false, seekTo: needSeek ? (transition.position || 0) : null, playbackRate: 1 },
    );
    if (transition.generation && prefetchedGeneration !== transition.generation) {
      prefetchedGeneration = transition.generation;
      fetch(`/api/channel?generation=${encodeURIComponent(transition.generation)}`).catch(() => {});
    }
  }

  // Conservative published public cloud API list prices (USD) for nominal cost-saving estimates.
  const CLOUD_RATES = {
    ttsPer1kChars: 0.20,  // ElevenLabs Multilingual API (~$0.18-$0.30 / 1K chars)
    videoPerClip: 0.25,   // Commercial I2V API (Runway / Kling / Luma ~$0.25-$0.50 / clip)
    imagePerStill: 0.04,  // FLUX Pro / OpenAI image API (~$0.04 / image)
    llmInputPer1M: 3.00,  // Frontier LLM (~$3 / 1M input tokens)
    llmOutputPer1M: 15.0, // Frontier LLM (~$15 / 1M output tokens)
  };

  function formatDurationCompact(seconds) {
    const total = Math.max(0, Math.round(seconds || 0));
    const hours = Math.floor(total / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hours > 0) return `${hours}h ${mins}m`;
    if (mins > 0) return `${mins}m ${secs ? `${secs}s` : ""}`.trim();
    return `${secs}s`;
  }

  function formatCompactCount(value) {
    if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
    if (value >= 10_000) return `${Math.round(value / 1000)}K`;
    if (value >= 1_000) return `${(value / 1000).toFixed(1)}K`;
    return value.toLocaleString();
  }

  function formatUsd(amount) {
    if (!Number.isFinite(amount) || amount <= 0) return "$0";
    if (amount >= 10) return `$${Math.round(amount).toLocaleString()}`;
    if (amount >= 0.05) return `$${amount.toFixed(2)}`;
    return "<$0.05";
  }

  function updateMetrics(data) {
    if (!data?.channels || data.generation === metricsGeneration) return;
    metricsGeneration = data.generation;
    const languages = Object.keys(data.channels);
    const source = data.channels[data.default] ? data.default : languages[0];
    const images = new Set();
    const videos = new Set();
    let totalAudioSeconds = 0;
    let voicedChars = 0;
    let sourceChars = 0;
    let translatedChars = 0;
    for (const language of languages) {
      const channel = data.channels[language];
      totalAudioSeconds += Number(channel?.duration) || 0;
      for (const beat of channel?.beats || []) {
        const chars = String(beat.text || "").trim().length;
        voicedChars += chars;
        if (language === source) sourceChars += chars;
        else translatedChars += chars;
        if (beat.image) images.add(beat.image);
        if (beat.video) videos.add(beat.video);
      }
    }
    const ttsCost = (voicedChars / 1000) * CLOUD_RATES.ttsPer1kChars;
    const llmOutTokens = (sourceChars + translatedChars) / 4;
    const llmInTokens = (sourceChars * 3 + translatedChars * 1.5) / 4;
    const llmCost = (llmInTokens / 1e6) * CLOUD_RATES.llmInputPer1M
      + (llmOutTokens / 1e6) * CLOUD_RATES.llmOutputPer1M;
    const imageCost = images.size * CLOUD_RATES.imagePerStill;
    const videoCost = videos.size * CLOUD_RATES.videoPerClip;
    const totalSaved = ttsCost + llmCost + imageCost + videoCost;
    lastEditionSavedUsd = totalSaved;

    const targetLangs = Math.max(0, languages.length - 1);
    el("metricVoiced").textContent = formatDurationCompact(totalAudioSeconds);
    el("metricVoiced").title = `${voicedChars.toLocaleString()} characters voiced across ${languages.length} languages`;
    el("metricTranslated").textContent = targetLangs > 0 ? `${formatCompactCount(translatedChars)} ch` : "0";
    el("metricTranslated").title = `${translatedChars.toLocaleString()} characters translated into ${targetLangs} languages`;
    el("metricImages").textContent = images.size.toLocaleString();
    if (el("metricVideos")) el("metricVideos").textContent = videos.size.toLocaleString();
    if (el("metricVoicedCloud")) el("metricVoicedCloud").textContent = `vs ~${formatUsd(ttsCost)} cloud`;
    if (el("metricTranslatedCloud")) el("metricTranslatedCloud").textContent = `vs ~${formatUsd(llmCost)} cloud`;
    if (el("metricImagesCloud")) el("metricImagesCloud").textContent = `vs ~${formatUsd(imageCost)} cloud`;
    if (el("metricVideosCloud")) el("metricVideosCloud").textContent = `vs ~${formatUsd(videoCost)} cloud`;
    if (data.stats) channelStats = data.stats;
    renderSavedBadge(languages.length, images.size, videos.size, ttsCost, llmCost, imageCost, videoCost);
  }

  function renderSavedBadge(langCount = 0, imageCount = 0, videoCount = 0, ttsCost = 0, llmCost = 0, imageCost = 0, videoCost = 0) {
    const badge = el("metricSaved");
    if (!badge) return;
    if (channelStats && Number(channelStats.totalSavedUsd) > 0) {
      const totalStr = formatUsd(channelStats.totalSavedUsd);
      const dayStr = formatUsd(channelStats.last24hSavedUsd || 0);
      badge.textContent = `~${totalStr} saved (${dayStr} / 24h)`;
      badge.title = `Cumulative nominal cloud API cost avoided across ${channelStats.editions || 1} editions (~${dayStr} in last 24h; this edition ~${formatUsd(lastEditionSavedUsd)}). Benchmarks: ElevenLabs $0.20/1K chars, commercial I2V $0.25/clip, FLUX Pro $0.04/still, Frontier LLM $3/$15 per 1M tokens.`;
      return;
    }
    badge.textContent = `$0 API · ~${formatUsd(lastEditionSavedUsd)} est. saved`;
    if (langCount) {
      badge.title = `This edition (${langCount} langs, ${imageCount} stills, ${videoCount} video clips): est. ~${formatUsd(ttsCost)} TTS (ElevenLabs $0.20/1K ch) + ~${formatUsd(llmCost)} LLM ($3/$15 per 1M tok) + ~${formatUsd(imageCost)} stills ($0.04/img) + ~${formatUsd(videoCost)} video ($0.25/clip).`;
    }
  }

  function updateControls() {
    el("play").querySelector("use").setAttribute("href", audio.paused ? "#dap-play" : "#dap-pause");
    el("play").title = audio.paused ? "Play" : "Pause";
    el("play").setAttribute("aria-label", audio.paused ? "Play narration" : "Pause narration");
    el("sound").dataset.muted = String(audio.muted);
    el("sound").querySelector("use").setAttribute("href", audio.muted ? "#dap-muted" : "#dap-sound");
    el("sound").setAttribute("aria-label", audio.muted ? "Turn sound on" : "Mute narration");
  }

  function updateLanguageMenu(channels) {
    document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
      option.hidden = !channels[option.dataset.value];
    });
    for (const language of Object.keys(channels)) {
      if (document.querySelector(`#langMenu [data-value="${language}"]`)) continue;
      const option = document.createElement("li");
      option.dataset.value = language;
      option.setAttribute("role", "option");
      option.setAttribute("tabindex", "-1");
      option.textContent = labels[language] || language;
      el("langMenu").appendChild(option);
      option.addEventListener("click", () => chooseLanguage(language));
    }
  }

  function buildReader() {
    el("track").textContent = "";
    blocks = {};
    currentBeat = null;
    currentStory = null;
    currentSourceKey = null;
    for (const beat of timeline.beats) {
      const paragraph = document.createElement("p");
      paragraph.textContent = beat.text;
      el("track").appendChild(paragraph);
      blocks[beat.id] = paragraph;
    }
  }

  function updateSourceLink(url, author) {
    const key = `${url || ""}\x1f${author || ""}`;
    if (key === currentSourceKey) return;
    currentSourceKey = key;
    const sourceEl = el("source");
    if (!url) {
      sourceEl.removeAttribute("href");
      el("byline").textContent = author || "";
      return;
    }
    const link = postLink(url);
    const label = author || byline(url);
    sourceEl.href = link.href;
    if (link.newTab) sourceEl.target = "_blank";
    else sourceEl.removeAttribute("target");
    sourceEl.setAttribute("aria-label", `Open the original post by ${label}`);
    sourceEl.title = `Open the original post by ${label}`;
    el("byline").textContent = label;
    sourceEl.querySelector("use").setAttribute("href", link.x ? "#dap-x" : "#dap-source");
  }

  function sync() {
    if (activeTransition || !timeline?.beats.length) return;
    const time = audio.currentTime || 0;
    const beat = beatAt(time);
    const story = beat.story || timeline;
    const storyId = story.story_id || timeline.story_id;
    if (storyId !== currentStory) {
      currentStory = storyId;
      el("roomName").textContent = roomTitle(story.room);
      el("headline").textContent = story.headline;
      const head = el("headline").parentElement;
      head.classList.remove("arrive");
      void head.offsetWidth;
      head.classList.add("arrive");
      el("storyText").textContent = timeline.beats
        .filter((item) => (item.story?.story_id || timeline.story_id) === storyId)
        .map((item) => item.text)
        .join(" ");
    }
    updateSourceLink(beat.url || story.url, beat.author || "");
    if (currentBeat && blocks[currentBeat]) blocks[currentBeat].classList.remove("active");
    if (currentBeat !== beat.id) {
      currentBeat = beat.id;
      showImage(beat.image, story.caption, beat.video || null);
      const next = timeline.beats[timeline.beats.indexOf(beat) + 1];
      if (next) {
        const preload = new Image();
        preload.src = next.image;
      }
    }
    const block = blocks[beat.id];
    block.classList.add("active");
    const nextBeat = timeline.beats[timeline.beats.indexOf(beat) + 1];
    const fraction = Math.max(0, Math.min(1, (time - beat.start) / Math.max(0.001, beat.end - beat.start)));
    const distance = nextBeat
      ? blocks[nextBeat.id].offsetTop - block.offsetTop
      : Math.min(80, block.offsetHeight);
    const target = block.offsetTop + distance * fraction;
    const y = el("reader").clientHeight * 0.4 - (reducedMotion() ? block.offsetTop : target);
    el("track").style.transform = `translateY(${y}px)`;

    const stories = timeline.stories || [story];
    const nextStory = stories.find((item) => item.start > time + 0.1);
    const currentEnd = story.end || timeline.duration;
    const remaining = (nextStory?.start || timeline.duration) - time;
    el("remaining").textContent = formatTime(remaining);
    const upcomingRoom = nextStory ? nextStory.room : nextEdition?.room;
    el("nextRoom").textContent = upcomingRoom && upcomingRoom !== story.room
      ? `${roomTitle(upcomingRoom)} newsroom next in`
      : "Next report in";
    const storyStart = story.start || 0;
    el("rail").style.setProperty(
      "--progress",
      Math.max(0, Math.min(1, (time - storyStart) / Math.max(0.001, currentEnd - storyStart))),
    );
    el("rail").classList.toggle("soon", remaining <= 5);
    renderNextUp();
  }

  function positionInLanguage(language) {
    if (!timeline || !channelData.channels[language]) return 0;
    const time = audio.currentTime || 0;
    const oldBeat = beatAt(time);
    const fraction = (time - oldBeat.start) / Math.max(0.001, oldBeat.end - oldBeat.start);
    const target = channelData.channels[language].beats.find((beat) => beat.id === oldBeat.id);
    return target ? target.start + fraction * (target.end - target.start) : 0;
  }

  function loadMetadata(element, url, position = 0) {
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => finish(new Error("Narration media timed out")), 15000);
      const loaded = () => finish();
      const seek = () => {
        if (position > 0 && Number.isFinite(element.duration) && element.duration > 0) {
          const wrapped = position >= element.duration ? position % element.duration : position;
          element.currentTime = Math.min(wrapped, Math.max(0, element.duration - 0.01));
        }
      };
      const failed = () => finish(new Error("Narration media could not be loaded"));
      function finish(error) {
        clearTimeout(timeout);
        element.removeEventListener("loadedmetadata", loaded);
        element.removeEventListener("loadedmetadata", seek);
        element.removeEventListener("error", failed);
        if (error) reject(error);
        else resolve();
      }
      element.addEventListener("loadedmetadata", seek);
      element.addEventListener("loadedmetadata", loaded);
      element.addEventListener("error", failed);
      element.src = url;
      element.load();
    });
  }

  async function selectLanguage(language, position, data = channelData) {
    const target = data?.channels?.[language];
    if (!target?.beats?.length) {
      fail("That language is not available for this edition.");
      return false;
    }
    const token = ++loadToken;
    const previous = timeline ? {
      data: channelData,
      language: currentLanguage,
      source: audio.currentSrc || audio.src,
      position: audio.currentTime || 0,
      shouldPlay: playIntent,
    } : null;
    try {
      const probe = document.createElement("audio");
      await loadMetadata(probe, target.beats[0].audio);
      probe.removeAttribute("src");
      probe.load();
      if (token !== loadToken) return false;

      applyTransition(null);
      channelData = data;
      setNext(data.next);
      currentLanguage = language;
      currentGeneration = data.generation || "preview";
      timeline = target;
      updateLanguageMenu(data.channels);
      el("langLabel").textContent = labels[language] || language;
      const textDir = RTL_LANGUAGES.has(language) ? "rtl" : "ltr";
      ["reader", "headline", "storyText"].forEach((id) => {
        const node = el(id);
        if (node) {
          node.dir = textDir;
          node.lang = language;
        }
      });
      document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
        option.setAttribute("aria-selected", String(option.dataset.value === language));
      });
      try { localStorage.setItem("dap:language", language); } catch {}
      updateMetrics(data);
      buildReader();
      switching = true;
      try {
        await loadMetadata(audio, target.beats[0].audio, position);
      } finally {
        switching = false;
      }
      if (token !== loadToken) return false;
      if (playIntent) {
        try {
          await audio.play();
          clearError();
        } catch {
          fail("Press Play to start narration.");
        }
      } else {
        audio.pause();
      }
      initialized = true;
      needsRecovery = false;
      updateControls();
      sync();
      return true;
    } catch (error) {
      if (token !== loadToken) return false;
      if (previous) {
        channelData = previous.data;
        currentLanguage = previous.language;
        currentGeneration = previous.data.generation || "preview";
        timeline = previous.data.channels[previous.language];
        el("langLabel").textContent = labels[previous.language] || previous.language;
        document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
          option.setAttribute("aria-selected", String(option.dataset.value === previous.language));
        });
        buildReader();
        switching = true;
        try {
          await loadMetadata(audio, previous.source, previous.position);
          if (previous.shouldPlay) await audio.play();
        } catch (rollbackError) {
          needsRecovery = true;
          fail(`Narration reconnect failed: ${rollbackError.message}`, true);
          return false;
        } finally {
          switching = false;
        }
      } else {
        needsRecovery = true;
      }
      fail(`Could not load ${labels[language] || language}. ${error.message}`);
      updateControls();
      sync();
      return false;
    }
  }

  async function fetchChannel(statusOnly = false) {
    const response = await fetch(`/api/channel${statusOnly ? "?view=status" : ""}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`Channel status returned ${response.status}`);
    const data = await response.json();
    if (!statusOnly && !data.channels) throw new Error("Channel descriptor is missing languages");
    return data;
  }

  // A published generation never changes, so its descriptor is fetched once,
  // cacheably, from R2; the coordinator only answers the small status poll.
  async function withDescriptor(status) {
    if (!status.languages?.length) return { ...status, channels: {} };
    const response = await fetch(`/api/channel?generation=${encodeURIComponent(status.generation)}`);
    if (!response.ok) throw new Error(`Channel descriptor returned ${response.status}`);
    const descriptor = await response.json();
    if (!descriptor.channels) throw new Error("Channel descriptor is missing languages");
    return { ...status, channels: descriptor.channels, default: descriptor.default || status.default };
  }

  async function loadChannel() {
    return withDescriptor(await fetchChannel(true));
  }

  // Status only reveals a new generation or the next edition, and handoffs are
  // announced ahead in `next.in`, so a slow, jittered poll is enough; extra
  // polls land just after a scheduled handoff and when the edition loops.
  const POLL_MS = 30000;
  const spread = (ms) => Math.round(ms * (0.8 + Math.random() * 0.4));
  const soon = () => 500 + Math.round(Math.random() * 2500);

  function schedulePoll(delay = spread(POLL_MS)) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, delay);
  }

  async function poll() {
    if (polling) return;
    if (document.hidden && audio.paused && !needsRecovery && !activeTransition) {
      schedulePoll();
      return;
    }
    polling = true;
    let delay = spread(POLL_MS);
    try {
      const status = await fetchChannel(true);
      pollFailures = 0;
      if (status.stats) {
      channelStats = status.stats;
      renderSavedBadge();
    }
    setNext(status.next);
      if (status.transition?.active) {
        applyTransition(status.transition);
        delay = Math.min(delay, Math.max(200, Math.round((status.transition.remaining || 0) * 1000) + 150));
      } else {
        if (activeTransition) applyTransition(null);
        if (status.next) {
          const nextDue = typeof status.next.transitionIn === "number" && status.next.transitionIn > 0
            ? status.next.transitionIn
            : status.next.in;
          delay = Math.min(delay, nextDue * 1000 + soon());
        }
        if (needsRecovery || status.generation !== currentGeneration) {
          // Recovery asks the coordinator for the authoritative (possibly emergency) media.
          const data = needsRecovery ? await fetchChannel() : await withDescriptor(status);
          const language = data.channels[currentLanguage] ? currentLanguage : data.default || "en";
          await selectLanguage(language, data.position || 0, data);
        } else if (channelData) {
          channelData = { ...channelData, ...status, channels: channelData.channels };
        }
      }
      if (connectionError) clearError();
    } catch (error) {
      pollFailures += 1;
      fail(`Channel connection interrupted. Reconnecting… ${error.message}`, true);
    } finally {
      polling = false;
      schedulePoll(pollFailures ? Math.min(30000, 2000 * (2 ** Math.min(pollFailures, 4))) : delay);
    }
  }

  async function resumeLive() {
    playIntent = true;
    try {
      const data = await loadChannel();
      if (!Object.keys(data.channels || {}).length) {
        el("nextRoom").textContent = "Preparing the first edition…";
        el("remaining").textContent = "—";
        return;
      }
      const language = data.channels[currentLanguage] ? currentLanguage : data.default || "en";
      await selectLanguage(language, data.position || 0, data);
    } catch (error) {
      fail(`Cannot resume yet: ${error.message}`, true);
    }
  }

  async function chooseLanguage(language) {
    const position = positionInLanguage(language);
    const button = el("langBtn");
    button.disabled = true;
    const keyboard = el("langMenu").contains(document.activeElement);
    closeMenu();
    try { await selectLanguage(language, position); } finally {
      button.disabled = false;
      if (keyboard) button.focus();
    }
  }

  el("play").addEventListener("click", () => {
    if (audio.paused) resumeLive();
    else {
      playIntent = false;
      audio.pause();
    }
  });
  function startLoop() {
    if (frameId || audio.paused || document.hidden) return;
    frameId = requestAnimationFrame(function frame() {
      frameId = 0;
      sync();
      if (!audio.paused && !document.hidden) startLoop();
    });
  }

  function stopLoop() {
    if (!frameId) return;
    if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(frameId);
    frameId = 0;
  }

  audio.addEventListener("play", () => { playIntent = true; clearError(); updateControls(); startLoop(); syncClipPlayback(); });
  audio.addEventListener("pause", () => { stopLoop(); updateControls(); syncClipPlayback(); });
  ["timeupdate", "seeked", "play", "pause", "loadedmetadata"].forEach((event) => {
    audio.addEventListener(event, sync);
  });
  audio.addEventListener("error", () => {
    if (switching) return;
    needsRecovery = true;
    fail("Narration media was interrupted. Reconnecting…", true);
    schedulePoll(0);
  });
  audio.addEventListener("ended", () => {
    // The edition boundary is when a pending edition takes over.
    schedulePoll(soon());
    audio.currentTime = 0;
    if (playIntent) audio.play().catch(() => fail("Press Play to continue."));
  });

  el("sound").addEventListener("click", () => {
    if (audio.paused) {
      audio.muted = false;
      resumeLive();
    } else {
      audio.muted = !audio.muted;
    }
    updateControls();
  });

  function menuOptions() {
    return [...document.querySelectorAll("#langMenu [data-value]")].filter((option) => !option.hidden);
  }

  function closeMenu(restoreFocus = false) {
    const wasOpen = !el("langMenu").hidden;
    el("langMenu").hidden = true;
    el("langBtn").setAttribute("aria-expanded", "false");
    screen.classList.remove("langopen");
    if (wasOpen && restoreFocus) el("langBtn").focus();
  }

  function openMenu(focusOption = false) {
    el("langMenu").hidden = false;
    el("langBtn").setAttribute("aria-expanded", "true");
    screen.classList.add("langopen");
    if (!focusOption) return;
    const options = menuOptions();
    (options.find((option) => option.getAttribute("aria-selected") === "true") || options[0])?.focus();
  }

  el("langBtn").addEventListener("click", (event) => {
    if (el("langMenu").hidden) openMenu(event.detail === 0);
    else closeMenu();
  });
  el("langBtn").addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    openMenu(true);
  });
  el("langMenu").addEventListener("keydown", (event) => {
    const options = menuOptions();
    const index = options.indexOf(document.activeElement);
    const moves = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: options.length - 1 };
    if (event.key in moves) {
      event.preventDefault();
      options[(moves[event.key] + options.length) % options.length]?.focus();
    } else if ((event.key === "Enter" || event.key === " ") && index >= 0) {
      event.preventDefault();
      chooseLanguage(options[index].dataset.value);
    } else if (event.key === "Tab") {
      closeMenu();
    }
  });
  document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
    option.addEventListener("click", () => chooseLanguage(option.dataset.value));
  });
  el("plate").addEventListener("load", () => requestAnimationFrame(settlePlate));
  el("plate").addEventListener("error", settlePlate);
  el("plateVideo")?.addEventListener("ended", settleClip);
  el("plateVideo")?.addEventListener("error", hideClip);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeMenu(true); });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".languages")) closeMenu();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopLoop();
    } else if (initialized) {
      if (playIntent && audio.paused) resumeLive();
      else {
        if (!audio.paused) startLoop();
        poll();
      }
    }
  });
  window.addEventListener("resize", () => { fit(); sync(); });
  fit();
  updateControls();
  loadChannel().then(async (data) => {
    if (!Object.keys(data.channels || {}).length) {
      channelData = data;
      currentGeneration = data.generation || "none";
      el("nextRoom").textContent = "Preparing the first edition…";
      el("remaining").textContent = "—";
      return;
    }
    channelData = data;
    setNext(data.next);
    updateLanguageMenu(data.channels);
    const requested = new URLSearchParams(location.search).get("lang");
    let stored = null;
    try { stored = localStorage.getItem("dap:language"); } catch {}
    const selected = data.channels[requested] ? requested : data.channels[stored] ? stored : data.default || "en";
    if (data.transition?.active) {
      currentGeneration = data.generation || "preview";
      currentLanguage = selected;
      timeline = data.channels[selected];
      initialized = true;
      applyTransition(data.transition);
      schedulePoll(Math.max(200, Math.round((data.transition.remaining || 0) * 1000) + 150));
      return;
    }
    await selectLanguage(selected, data.position || 0);
  }).catch((error) => fail(error.message, true)).finally(() => {
    if (!pollTimer) schedulePoll();
  });
})();
