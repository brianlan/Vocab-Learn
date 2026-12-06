"use strict";
(() => {
  const speech = window.speechSynthesis;
  const locales = {English: "en-US", Spanish: "es-ES"};
  let current = null;
  let watchdog = 0;
  let statusElement = null;

  function report(message, diagnostic) {
    if (statusElement) {
      statusElement.textContent = message;
      if (diagnostic) statusElement.setAttribute("data-pronunciation-diagnostic", diagnostic);
      else statusElement.removeAttribute("data-pronunciation-diagnostic");
    }
    if (diagnostic) console.debug("pronunciation:", diagnostic);
  }

  function clearWatchdog() {
    window.clearTimeout(watchdog);
    watchdog = 0;
  }

  function stop() {
    clearWatchdog();
    current = null;
    speech?.cancel?.();
  }

  // Voice discovery is async on mobile; a fault here must not break click handling.
  try {
    speech?.getVoices?.();
    speech?.addEventListener?.("voiceschanged", () => speech.getVoices());
  } catch (_) {}

  function play(button) {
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
    // A paused engine swallows new utterances until it is resumed.
    if (speech.paused === true) speech.resume?.();
    clearWatchdog();
    const busy = Boolean(speech.speaking || speech.pending);
    if (current || busy) speech.cancel?.();
    current = null;

    const utterance = new SpeechSynthesisUtterance(button.dataset.pronounce);
    const voices = speech.getVoices();
    const wanted = locale.toLowerCase();
    const language = wanted.split("-")[0];
    const tag = item => item.lang.replace("_", "-").toLowerCase();
    const matching = voices.filter(item => tag(item) === wanted || tag(item).split("-")[0] === language);
    // Prefer an offline device voice; cloud voices may fail without a network.
    const voice = matching.find(item => item.localService === true)
      ?? matching.find(item => item.localService !== false)
      ?? matching[0];
    if (voice) {
      utterance.voice = voice;
      utterance.lang = voice.lang;
    } else {
      // Mobile browsers often list no matching voice yet still speak via utterance.lang.
      utterance.lang = locale;
    }
    utterance.onstart = () => {
      if (current !== utterance) return;
      clearWatchdog();
    };
    utterance.onend = () => {
      if (current !== utterance) return;
      current = null;
      clearWatchdog();
    };
    utterance.onerror = event => {
      if (current !== utterance) return;
      current = null;
      clearWatchdog();
      if (event.error === "canceled" || event.error === "interrupted") return; // deliberate stop()
      report(`Pronunciation failed (${event.error}).`, `onerror:${event.error} voices:${voices.length}`);
    };
    report("");
    current = utterance;
    watchdog = window.setTimeout(() => {
      if (current !== utterance) return;
      current = null;
      report("Pronunciation did not start.", `silent-start voices:${voices.length}`);
    }, 1200);
    const speak = () => {
      if (current !== utterance) return;
      speech.speak(utterance);
    };
    // Stay synchronous for the common click; only yield when interrupting active speech.
    if (busy) window.setTimeout(speak);
    else speak();
  }

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-pronounce]");
    if (!button) return;
    try {
      play(button);
    } catch (error) {
      current = null;
      clearWatchdog();
      report(`Pronunciation failed: ${error}`, "exception");
    }
  });
  window.addEventListener("pagehide", stop);
})();
