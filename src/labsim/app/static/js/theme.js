// Light or dark theme. The choice is stored in this browser; until the user picks one, the app
// follows the system setting. index.html sets data-theme before the first paint (no flash);
// this module owns the button and tells the 3D view when the theme changes.

const KEY = 'labsim.theme';
const system = window.matchMedia('(prefers-color-scheme: dark)');

function stored() {
  try {
    const value = localStorage.getItem(KEY);
    return value === 'dark' || value === 'light' ? value : null;
  } catch {
    return null; // storage blocked: follow the system
  }
}

export function currentTheme() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}

function apply(theme, button) {
  document.documentElement.dataset.theme = theme;
  if (button) {
    const next = theme === 'dark' ? 'light' : 'dark';
    button.textContent = theme === 'dark' ? '☀' : '☾';
    button.title = `Switch to the ${next} theme`;
    button.setAttribute('aria-label', button.title);
  }
  window.dispatchEvent(new CustomEvent('labsim:theme', { detail: theme }));
}

// Wires the header button; onChange(theme) runs now and on every change.
export function initTheme(button, onChange) {
  window.addEventListener('labsim:theme', (e) => onChange?.(e.detail));
  apply(stored() || (system.matches ? 'dark' : 'light'), button);
  system.addEventListener('change', (e) => {
    if (!stored()) apply(e.matches ? 'dark' : 'light', button);
  });
  button?.addEventListener('click', () => {
    const theme = currentTheme() === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem(KEY, theme); } catch { /* not remembered, still applied */ }
    apply(theme, button);
  });
}
