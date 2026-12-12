(() => {
  const storageKey = "hsa-theme";
  const themes = ["system", "light", "dark"];
  const savedTheme = localStorage.getItem(storageKey);
  let currentTheme = themes.includes(savedTheme) ? savedTheme : "system";

  function applyTheme(theme) {
    currentTheme = theme;
    document.documentElement.dataset.theme = theme;

    const button = document.getElementById("theme-toggle");
    if (button) {
      const nextTheme = themes[(themes.indexOf(theme) + 1) % themes.length];
      button.textContent = `Theme: ${theme[0].toUpperCase()}${theme.slice(1)}`;
      button.setAttribute(
        "aria-label",
        `Theme is ${theme}. Activate to switch to ${nextTheme}.`,
      );
      button.title = `Switch to ${nextTheme} theme`;
    }
  }

  applyTheme(currentTheme);
  document.addEventListener("DOMContentLoaded", () => {
    const button = document.getElementById("theme-toggle");
    if (!button) return;

    applyTheme(currentTheme);
    button.addEventListener("click", () => {
      const nextTheme = themes[(themes.indexOf(currentTheme) + 1) % themes.length];
      applyTheme(nextTheme);
      if (nextTheme === "system") {
        localStorage.removeItem(storageKey);
      } else {
        localStorage.setItem(storageKey, nextTheme);
      }
    });
  });
})();
