// The Articles page's one script: the "Prevent prune" tick saves itself when
// changed, and asks first before letting a story be pruned again. Without it the
// tick still works through its Save button, just without the question.
"use strict";

document.addEventListener("change", (event) => {
  const box = event.target;
  if (!(box instanceof HTMLInputElement) || !box.matches("input[data-keep]")) return;
  if (!box.checked && !window.confirm(
    "Let this story be pruned again? It will be deleted with the next prune once it is old enough.")) {
    box.checked = true;
    return;
  }
  box.form.requestSubmit();
});
