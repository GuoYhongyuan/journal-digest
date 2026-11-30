(() => {
  const storageKey = 'journal-digest-theme';
  const themes = new Set(['editorial', 'soft-ui', 'glassmorphism', 'neo-brutalist-playful']);
  const root = document.documentElement;
  let picker;
  let theme = 'editorial';

  function apply(value) {
    theme = themes.has(value) ? value : 'editorial';
    root.dataset.theme = theme;
    if (picker && picker.value !== theme) picker.value = theme;
  }

  function restore() {
    try {
      apply(window.localStorage.getItem(storageKey));
    } catch {
      apply(theme);
    }
  }

  restore();
  document.addEventListener('DOMContentLoaded', () => {
    picker = document.getElementById('journal-theme');
    if (!picker) return;
    picker.value = theme;
    picker.closest('label').hidden = false;
    picker.addEventListener('change', () => {
      apply(picker.value);
      try {
        window.localStorage.setItem(storageKey, theme);
      } catch {
        // A blocked storage setting still permits switching on the current page.
      }
    });
  });
  window.addEventListener('pageshow', restore);
  window.addEventListener('storage', event => {
    if (event.key === storageKey || event.key === null) restore();
  });
})();
