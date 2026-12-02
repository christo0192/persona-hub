/* Applies the look remembered in this browser (Dark or Bold) before the app renders. */
(function () {
  var look = "dark";
  try {
    var saved = window.localStorage.getItem("persona-hub:look");
    if (saved === "bold" || saved === "dark") look = saved;
  } catch (e) {
    /* storage blocked: keep the default */
  }
  document.documentElement.setAttribute("data-finish", look);
})();
