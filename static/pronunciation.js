"use strict";
(() => {
  const speech = window.speechSynthesis;
  const locales = {English: "en-US", Spanish: "es-ES"};
  let current = null;
  let watchdog = 0;
  let attempt = 0;  // bumped by every new click and deliberate stop; stale callbacks bow out
  let statusElement = null;
  let statusButton = null;

  function status() {
    // Polling can replace the review back; resolve the live span on every report.
    if (statusElement?.isConnected) return statusElement;
    statusElement = statusButton?.closest("p")?.querySelector("[data-pronunciation-status]")
      ?? document.querySelector("[data-pronunciation-status]");
    return statusElement;
  }

  function report(message, diagnostic) {
    const target = status();
    if (target) {
      target.textContent = message;
      if (diagnostic) target.setAttribute("data-pronunciation-diagnostic", diagnostic);
      else target.removeAttribute("data-pronunciation-diagnostic");
    }
    if (diagnostic) console.debug("pronunciation:", diagnostic);
  }

  function clearWatchdog() {
    window.clearTimeout(watchdog);
    watchdog = 0;
  }

  function fail(mine, error) {
    if (attempt !== mine) return;
    current = null;
    clearWatchdog();
    report(`Pronunciation failed: ${error}`, "exception");
  }

  function stop() {
    attempt++;
    clearWatchdog();
    current = null;
    // An idle page hide must not wake the engine.
    if (speech && (speech.speaking || speech.pending)) speech.cancel?.();
  }

  // Voice discovery is async on mobile; one fault must not skip the rest of setup.
  try {
    speech?.getVoices?.();
  } catch (_) {}
  try {
    speech?.addEventListener?.("voiceschanged", () => {
      try { speech.getVoices(); } catch (_) {}
    });
  } catch (_) {}

  function play(button) {
    attempt++;
    const mine = attempt;
    statusButton = button;
    statusElement = button.closest("p")?.querySelector("[data-pronunciation-status]")
      ?? document.querySelector("[data-pronunciation-status]");
    if (!speech || !window.SpeechSynthesisUtterance) {
      report("Speech synthesis is not available in this browser.", "speech-api-missing");
      return;
    }
    const locale = locales[button.dataset.pronounceLanguage];
    if (!locale) {
      report("No pronunciation voice for this language.", "language-unsupported");
      return;
    }
    try {
      engage(mine, button, locale);
    } catch (error) {
      fail(mine, error);
    }
  }

  function engage(mine, button, locale) {
    // A paused engine swallows new utterances until it is resumed.
    if (speech.paused === true) speech.resume?.();
    clearWatchdog();
    const busy = Boolean(speech.speaking || speech.pending);
    if (current || busy) speech.cancel?.();  // the prior attempt is already invalidated
    current = null;

    const utterance = new SpeechSynthesisUtterance(button.dataset.pronounce);
    const voices = speech.getVoices();
    const wanted = locale.toLowerCase();
    const language = wanted.split("-")[0];
    const tag = item => item.lang.replace("_", "-").toLowerCase();
    const exact = item => tag(item) === wanted;
    const matching = voices.filter(item => exact(item) || tag(item).split("-")[0] === language);
    // Prefer an offline device voice, then the exact locale within that tier.
    const rank = item =>
      (item.localService === true ? 2 : item.localService !== false ? 1 : 0) * 2 + (exact(item) ? 1 : 0);
    const voice = matching.reduce((best, item) => !best || rank(item) > rank(best) ? item : best, null);
    if (voice) {
      utterance.voice = voice;
    }
    utterance.lang = locale;  // normalized even when the chosen voice carries its own tag
    utterance.onstart = () => {
      if (attempt !== mine) return;  // superseded by a newer click or a deliberate stop
      clearWatchdog();
      current = utterance;  // a late start reclaims the slot so onend still retires it
      report("");  // a late start clears its own timeout message
    };
    utterance.onend = () => {
      if (attempt !== mine) return;
      current = null;
      clearWatchdog();
    };
    utterance.onerror = event => {
      if (attempt !== mine) return;
      current = null;
      clearWatchdog();
      if (event.error === "canceled" || event.error === "interrupted") return;  // deliberate stop()
      report(`Pronunciation failed (${event.error}).`, `onerror:${event.error} voices:${voices.length}`);
    };
    report("");
    current = utterance;
    watchdog = window.setTimeout(() => {
      if (attempt !== mine) return;
      current = null;
      report("Pronunciation did not start.", `silent-start voices:${voices.length}`);
    }, 1200);
    const speak = () => {
      if (attempt !== mine) return;
      try {
        speech.speak(utterance);
      } catch (error) {
        fail(mine, error);
      }
    };
    // Stay synchronous for the common click; only yield when interrupting active speech.
    if (busy) window.setTimeout(speak);
    else speak();
  }

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-pronounce]");
    if (button) play(button);
  });
  window.addEventListener("pagehide", stop);
})();
