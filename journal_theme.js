(() => {
  const storageKey = 'journal-digest-theme';
  const themes = new Set(['editorial', 'soft-ui', 'glassmorphism', 'neo-brutalist-playful']);
  const root = document.documentElement;
  let picker;
  let group;
  let buttons = [];
  let theme = 'editorial';

  function syncControls() {
    if (picker && picker.value !== theme) picker.value = theme;
    for (const button of buttons) {
      button.setAttribute('aria-pressed', String(button.dataset.themeChoice === theme));
    }
  }

  function apply(value) {
    theme = themes.has(value) ? value : 'editorial';
    root.dataset.theme = theme;
    syncControls();
  }

  function persist(value) {
    apply(value);
    try {
      window.localStorage.setItem(storageKey, theme);
    } catch {
      // A blocked storage setting still permits switching on the current page.
    }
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
    group = document.querySelector('[data-theme-picker]');
    if (group) {
      buttons = Array.from(group.querySelectorAll('button[data-theme-choice]'));
      group.hidden = false;
      for (const button of buttons) {
        button.addEventListener('click', () => persist(button.dataset.themeChoice));
      }
      syncControls();
    }
    picker = document.getElementById('journal-theme');
    if (picker) {
      picker.value = theme;
      picker.closest('label').hidden = false;
      picker.addEventListener('change', () => persist(picker.value));
    }
  });
  window.addEventListener('pageshow', restore);
  window.addEventListener('storage', event => {
    if (event.key === storageKey || event.key === null) restore();
  });
})();
