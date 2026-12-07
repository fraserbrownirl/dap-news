(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const screen = el("screen");
  const audio = el("audio");
  let timeline = null;
  let channelData = null;
  let currentLanguage = "en";
  let currentGeneration = null;
  let currentBeat = null;
  let currentStory = null;
  let blocks = {};
  let replay = false;
  let initialized = false;

  const labels = { en: "English", es: "Español", fr: "Français" };

  function fail(message) {
    el("error").hidden = false;
    el("error").textContent = message;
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

  function formatTime(seconds) {
    const whole = Math.max(0, Math.ceil(seconds));
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
  }

  function sync() {
    if (!timeline) return;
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
    if (currentBeat && blocks[currentBeat]) {
      blocks[currentBeat].classList.remove("active");
    }
    if (currentBeat !== beat.id) {
      currentBeat = beat.id;
      if (el("plate").getAttribute("src") !== beat.image) el("plate").src = beat.image;
      const next = timeline.beats[timeline.beats.indexOf(beat) + 1];
      if (next) {
        const preload = new Image();
        preload.src = next.image;
      }
    }
    blocks[beat.id].classList.add("active");
    const block = blocks[beat.id];
    const nextBeat = timeline.beats[timeline.beats.indexOf(beat) + 1];
    const fraction = Math.max(0, Math.min(1, (time - beat.start) / (beat.end - beat.start)));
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
      : replay ? "Replay begins in" : "Edition ends in";
    el("rail").style.setProperty(
      "--progress",
      Math.max(0, Math.min(1, (time - (story.start || 0)) / (currentEnd - (story.start || 0)))),
    );
    el("rail").classList.toggle("soon", remaining <= 5);
  }

  function positionInLanguage(language) {
    if (!timeline) return 0;
    const time = audio.currentTime || 0;
    const oldBeat = beatAt(time);
    const fraction = (time - oldBeat.start) / Math.max(0.001, oldBeat.end - oldBeat.start);
    const target = channelData.channels[language].beats.find((beat) => beat.id === oldBeat.id);
    return target ? target.start + fraction * (target.end - target.start) : 0;
  }

  function selectLanguage(language, position) {
    currentLanguage = language;
    currentGeneration = channelData.generation || "preview";
    replay = Boolean(channelData.replay);
    timeline = channelData.channels[language];
    el("langLabel").textContent = labels[language] || language;
    document.querySelectorAll("#langMenu [data-value]").forEach((option) => {
      option.setAttribute("aria-selected", String(option.dataset.value === language));
    });
    localStorage.setItem("dap:language", language);
    buildReader();
    const shouldPlay = !initialized || !audio.paused;
    audio.src = timeline.beats[0].audio;
    audio.addEventListener("loadedmetadata", function restore() {
      audio.removeEventListener("loadedmetadata", restore);
      if (position > 0 && position < timeline.duration) audio.currentTime = position;
      if (shouldPlay) audio.play().catch(() => {});
      else audio.pause();
    });
    sync();
    if (!initialized) {
      initialized = true;
      requestAnimationFrame(frame);
      audio.play().catch(() => {});
    }
  }

  function frame() {
    sync();
    requestAnimationFrame(frame);
  }

  function install(data) {
    const channels = data.channels || {};
    if (!Object.keys(channels).length) {
      currentGeneration = data.generation || "none";
      el("nextRoom").textContent = "Preparing the first edition…";
      el("remaining").textContent = "—";
      return;
    }
    channelData = data;
    const requested = new URLSearchParams(location.search).get("lang");
    const stored = localStorage.getItem("dap:language");
    const selected = channels[requested] ? requested : channels[stored] ? stored : data.default || "en";
    selectLanguage(selected, data.position || 0);
  }

  el("play").addEventListener("click", () => {
    if (audio.paused) audio.play().catch((error) => fail(error.message));
    else audio.pause();
  });
  audio.addEventListener("play", () => { el("play").textContent = "Pause"; });
  audio.addEventListener("pause", () => { el("play").textContent = "Play"; });
  ["timeupdate", "seeked", "play", "pause", "loadedmetadata"].forEach((event) => {
    audio.addEventListener(event, sync);
  });
  audio.addEventListener("error", () => fail("Narration media could not be loaded."));
  audio.addEventListener("ended", () => {
    replay = true;
    audio.currentTime = 0;
    audio.play().catch(() => {});
  });

  el("sound").addEventListener("click", () => {
    if (audio.paused) {
      audio.muted = false;
      audio.play().catch((error) => fail(error.message));
    } else {
      audio.muted = !audio.muted;
    }
    el("sound").dataset.muted = String(audio.muted);
    el("sound").querySelector("use").setAttribute("href", audio.muted ? "#dap-muted" : "#dap-sound");
    el("sound").setAttribute("aria-label", audio.muted ? "Turn sound on" : "Mute narration");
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
    option.addEventListener("click", () => {
      const language = option.dataset.value;
      const position = positionInLanguage(language);
      closeMenu();
      selectLanguage(language, position);
    });
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeMenu(); });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".languages")) closeMenu();
  });
  window.addEventListener("resize", fit);
  fit();

  function poll() {
    fetch("/api/channel", { cache: "no-store" })
      .then((response) => response.ok ? response.json() : null)
      .then((data) => {
        if (!data?.channels) return;
        const generation = data.generation || "preview";
        if (generation !== currentGeneration) {
          const language = data.channels[currentLanguage] ? currentLanguage : data.default || "en";
          channelData = data;
          selectLanguage(language, data.position || 0);
        }
      })
      .catch(() => {});
  }

  fetch("/api/channel").then((response) => response.json()).then(install).catch((error) => fail(error.message));
  setInterval(poll, 2000);
})();
