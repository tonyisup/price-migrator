// Price picker: filter the price lists as you type. Works without it (all prices stay visible).
document.addEventListener("input", function (event) {
  var box = event.target;
  if (!box.matches || !box.matches("input[data-filter]")) return;
  var list = document.getElementById(box.getAttribute("data-filter"));
  if (!list) return;
  var words = box.value.toLowerCase().split(/\s+/).filter(Boolean);
  list.querySelectorAll("[data-search]").forEach(function (row) {
    var text = row.getAttribute("data-search");
    row.hidden = !words.every(function (w) { return text.indexOf(w) !== -1; });
  });
  list.querySelectorAll(".price-group").forEach(function (group) {
    group.hidden = !group.querySelector("[data-search]:not([hidden])");
  });
});
