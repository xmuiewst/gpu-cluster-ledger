"use strict";

(() => {
  const root = document.documentElement;
  const key = "gpu-ledger-theme";
  const stored = localStorage.getItem(key);
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  let mode = stored === "light" || stored === "dark" || stored === "auto" ? stored : "auto";

  function resolvedTheme() {
    return mode === "auto" ? (systemTheme.matches ? "dark" : "light") : mode;
  }

  function apply() {
    const theme = resolvedTheme();
    root.dataset.theme = theme;
    root.dataset.themeMode = mode;
    const select = document.getElementById("theme-mode");
    if (select) {
      select.value = mode;
      select.title = `显示模式：${select.options[select.selectedIndex].textContent}`;
    }
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", theme === "dark" ? "#071c18" : "#122c29");
    window.dispatchEvent(new CustomEvent("ledger-theme-change", { detail: theme }));
  }

  apply();
  document.addEventListener("DOMContentLoaded", () => {
    const select = document.getElementById("theme-mode");
    select?.addEventListener("change", () => {
      mode = select.value;
      localStorage.setItem(key, mode);
      apply();
    });
    apply();
  });
  const followSystem = () => { if (mode === "auto") apply(); };
  if (systemTheme.addEventListener) systemTheme.addEventListener("change", followSystem);
  else systemTheme.addListener(followSystem);
})();
