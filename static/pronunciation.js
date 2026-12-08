"use strict";
(() => {
  const player = document.querySelector("#clip-player");
  if (!player) return;
  let attempt = 0, active = false;
  const report = message => {
    const status = document.querySelector("[data-pronunciation-status]");
    if (status) status.textContent = message;
  };
  function fail(mine, error) {
    if (mine !== attempt || !active || error?.name === "AbortError") return;
    active = false;
    report("Pronunciation failed to play.");
  }
  function stop() {
    attempt++;
    active = false;
    player.pause();
  }
  player.addEventListener("error", () => fail(attempt, {name: "MediaError"}));
  player.addEventListener("ended", () => { active = false; });
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-play]");
    if (!button) return;
    const mine = ++attempt;
    active = true;
    report("");
    if (player.dataset.src !== button.dataset.src) {
      player.dataset.src = button.dataset.src;
      player.src = button.dataset.src;
    } else if (player.error) player.load();
    try { player.currentTime = 0; } catch (_) { /* A loading source starts from its beginning. */ }
    try {
      const request = player.play();
      if (request) request.catch(error => fail(mine, error));
    } catch (error) { fail(mine, error); }
  });
  window.addEventListener("pagehide", stop);
})();
