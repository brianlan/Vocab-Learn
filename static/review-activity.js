// Progress review heatmap: one Tab stop; hover, touch and arrow keys inspect exact days.
(function () {
  var box = document.getElementById("review-activity");
  if (!box) return;
  var cells = Array.prototype.slice.call(box.querySelectorAll(".activity-cell:not(.activity-off)"));
  var tip = document.querySelector(".activity-tip");
  if (!cells.length || !tip) return;
  var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var current = cells.length - 1;
  function announce(cell) {
    var parts = cell.getAttribute("data-date").split("-");
    var count = cell.getAttribute("data-count");
    tip.textContent = months[parts[1] - 1] + " " + parseInt(parts[2], 10) + ", " + parts[0] + " — " +
      (count === "0" ? "no scored reviews" : count + (count === "1" ? " scored review" : " scored reviews"));
  }
  function inspect(cell, scroll) {
    current = cells.indexOf(cell);
    cells.forEach(function (other) { other.classList.remove("is-active"); });
    cell.classList.add("is-active");
    announce(cell);
    if (scroll) cell.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  function move(offset) {
    inspect(cells[Math.min(cells.length - 1, Math.max(0, current + offset))], true);
  }
  box.addEventListener("keydown", function (event) {
    var step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, Home: -cells.length, End: cells.length }[event.key];
    if (step === undefined) return;
    event.preventDefault();
    move(step);
  });
  box.addEventListener("mouseover", function (event) {
    var cell = event.target.closest(".activity-cell:not(.activity-off)");
    if (cell) inspect(cell, false);
  });
  box.addEventListener("click", function (event) {
    var cell = event.target.closest(".activity-cell:not(.activity-off)");
    if (cell) inspect(cell, true);
  });
  // Month labels carry their week placement in data attributes; CSP forbids inline style attributes.
  document.querySelectorAll(".activity-months span").forEach(function (label) {
    label.style.gridRow = "1";
    label.style.gridColumn = label.getAttribute("data-start") + " / span " + label.getAttribute("data-span");
  });
  // Open with today visible on the right when the year overflows; no-op when it fits.
  box.scrollLeft = box.scrollWidth;
  inspect(cells[current], false);
})();
