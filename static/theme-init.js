// Pre-paint theme init: resolve saved pref or system scheme before CSS paint.
try {
  var t = localStorage.getItem("hive-watch-theme");
  if (t === "dark" || t === "light") {
    document.documentElement.dataset.theme = t;
  } else {
    document.documentElement.dataset.theme =
      window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
} catch (e) { /* fall back to base dark tokens */ }
