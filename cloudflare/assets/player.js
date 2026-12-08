(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const screen = el("screen");
  const audio = el("audio");
  const labels = { en: "English", es: "Español", fr: "Français" };
  let timeline = null;
  let channelData = null;
  let currentLanguage = "en";
  let currentGeneration = null;
  let currentBeat = null;
  let currentStory = null;
  let blocks = {};
  let initialized = false;
  let playIntent = true;
  let loadToken = 0;
  let needsRecovery = false;
  let connectionError = false;
  let pollFailures = 0;
  let pollTimer = null;
  let polling = false;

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

  function editionLabel() {
    if (!channelData) return "Preparing";
    if (!channelData.editionAt) return channelData.replay ? "Replay" : "Live";
    const moment = new Date(channelData.editionAt);
    const suffix = Number.isNaN(moment.getTime()) ? "" : ` · ${moment.toLocaleString()}`;
    return `${channelData.replay ? "Replay" : "Live"}${suffix}`;
  }

  function updateAirState() {
    el("airState").textContent = editionLabel();
    el("airState").dataset.replay = String(Boolean(channelData?.replay));
  }

  function updateControls() {
    el("play").textContent = audio.paused ? "Play" : "Pause";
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
    for (const beat of timeline.beats) {
      const paragraph = document.createElement("p");
      paragraph.textContent = beat.text;
      el("track").appendChild(paragraph);
      blocks[beat.id] = paragraph;
    }
  }

  function sync() {
    if (!timeline?.beats.length) return;
    const time = audio.currentTime || 0;
    const beat = beatAt(time);
    const story = beat.story || timeline;
    const storyId = story.story_id || timeline.story_id;
    if (storyId !== currentStory) {
      currentStory = storyId;
      el("room").textContent = `${story.room || "desk"} newsroom`;
      el("headline").textContent = story.headline;
      el("source").href = story.url;
      el("byline").textContent = byline(story.url);
      el("storyText").textContent = timeline.beats
        .filter((item) => (item.story?.story_id || timeline.story_id) === storyId)
        .map((item) => item.text)
        .join(" ");
    }
    if (currentBeat && blocks[currentBeat]) blocks[currentBeat].classList.remove("active");
    if (currentBeat !== beat.id) {
      currentBeat = beat.id;
      if (el("plate").getAttribute("src") !== beat.image) el("plate").src = beat.image;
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
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const y = el("reader").clientHeight * 0.4 - (reduced ? block.offsetTop : target);
    el("track").style.transform = `translateY(${y}px)`;

    const stories = timeline.stories || [story];
    const nextStory = stories.find((item) => item.start > time + 0.1);
    const currentEnd = story.end || timeline.duration;
    const remaining = (nextStory?.start || timeline.duration) - time;
    el("remaining").textContent = formatTime(remaining);
    el("nextRoom").textContent = nextStory
      ? nextStory.room !== story.room
        ? `${nextStory.room} newsroom next in`
        : "Next report in"
      : channelData?.replay ? "Replay begins in" : "Edition ends in";
    const storyStart = story.start || 0;
    el("rail").style.setProperty(
      "--progress",
      Math.max(0, Math.min(1, (time - storyStart) / Math.max(0.001, currentEnd - storyStart))),
    );
    el("rail").classList.toggle("soon", remaining <= 5);
    updateAirState();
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
        if (position > 0) element.currentTime = Math.min(position, Math.max(0, element.duration - 0.01));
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

      channelData = data;
      currentLanguage = language;
      currentGeneration = data.generation || "preview";
      timeline = target;
      el("langLabel").textContent = labels[language] || language;
      document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
        option.setAttribute("aria-selected", String(option.dataset.value === language));
      });
      try { localStorage.setItem("dap:language", language); } catch {}
      updateLanguageMenu(data.channels);
      buildReader();
      updateAirState();
      await loadMetadata(audio, target.beats[0].audio, position);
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
        currentGeneration = previous.data.generation;
        timeline = previous.data.channels[previous.language];
        el("langLabel").textContent = labels[previous.language] || previous.language;
        document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
          option.setAttribute("aria-selected", String(option.dataset.value === previous.language));
        });
        buildReader();
        try {
          await loadMetadata(audio, previous.source, previous.position);
          if (previous.shouldPlay) await audio.play();
        } catch (rollbackError) {
          needsRecovery = true;
          fail(`Narration reconnect failed: ${rollbackError.message}`, true);
          return false;
        }
      } else {
        needsRecovery = true;
      }
      fail(`Could not load ${labels[language] || language}. ${error.message}`);
      updateAirState();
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

  function schedulePoll(delay = 2000) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, delay);
  }

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const status = await fetchChannel(true);
      pollFailures = 0;
      if (status.generation !== currentGeneration || needsRecovery) {
        const data = await fetchChannel();
        const language = data.channels[currentLanguage] ? currentLanguage : data.default || "en";
        await selectLanguage(language, data.position || 0, data);
      } else if (channelData) {
        channelData = { ...channelData, ...status, channels: channelData.channels };
        updateAirState();
      }
      if (connectionError) clearError();
    } catch (error) {
      pollFailures += 1;
      fail(`Channel connection interrupted. Reconnecting… ${error.message}`, true);
    } finally {
      polling = false;
      schedulePoll(Math.min(30000, 2000 * (2 ** Math.min(pollFailures, 4))));
    }
  }

  async function resumeLive() {
    playIntent = true;
    try {
      const data = await fetchChannel();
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
    closeMenu();
    try { await selectLanguage(language, position); } finally { button.disabled = false; }
  }

  el("play").addEventListener("click", () => {
    if (audio.paused) resumeLive();
    else {
      playIntent = false;
      audio.pause();
    }
  });
  audio.addEventListener("play", () => { playIntent = true; clearError(); updateControls(); });
  audio.addEventListener("pause", updateControls);
  ["timeupdate", "seeked", "play", "pause", "loadedmetadata"].forEach((event) => {
    audio.addEventListener(event, sync);
  });
  audio.addEventListener("error", () => {
    needsRecovery = true;
    fail("Narration media was interrupted. Reconnecting…", true);
    schedulePoll(0);
  });
  audio.addEventListener("ended", () => {
    if (channelData) channelData.replay = true;
    updateAirState();
    audio.currentTime = 0;
    if (playIntent) audio.play().catch(() => fail("Press Play to continue the replay."));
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

  function closeMenu() {
    el("langMenu").hidden = true;
    el("langBtn").setAttribute("aria-expanded", "false");
    screen.classList.remove("langopen");
  }
  el("langBtn").addEventListener("click", () => {
    const opening = el("langMenu").hidden;
    el("langMenu").hidden = !opening;
    el("langBtn").setAttribute("aria-expanded", String(opening));
    screen.classList.toggle("langopen", opening);
  });
  document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
    option.addEventListener("click", () => chooseLanguage(option.dataset.value));
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeMenu(); });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".languages")) closeMenu();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && initialized) {
      if (playIntent && audio.paused) resumeLive();
      else poll();
    }
  });
  window.addEventListener("resize", fit);
  fit();
  updateControls();
  requestAnimationFrame(function frame() {
    sync();
    requestAnimationFrame(frame);
  });
  fetchChannel().then(async (data) => {
    if (!Object.keys(data.channels || {}).length) {
      channelData = data;
      currentGeneration = data.generation || "none";
      el("nextRoom").textContent = "Preparing the first edition…";
      el("remaining").textContent = "—";
      updateAirState();
      return;
    }
    channelData = data;
    updateLanguageMenu(data.channels);
    const requested = new URLSearchParams(location.search).get("lang");
    let stored = null;
    try { stored = localStorage.getItem("dap:language"); } catch {}
    const selected = data.channels[requested] ? requested : data.channels[stored] ? stored : data.default || "en";
    await selectLanguage(selected, data.position || 0);
  }).catch((error) => fail(error.message, true)).finally(() => schedulePoll());
})();
