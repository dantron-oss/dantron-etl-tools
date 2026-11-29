// Light or dark. A page follows the system setting until the reader presses the sun/moon button in its
// top bar; the choice is then kept in this browser for every page of the viewer. Runs in the head, so
// a page is drawn in the chosen theme from the start rather than flashing the other one first.
(() => {
  const KEY = 'dantron-theme';
  const root = document.documentElement;
  try {
    const kept = localStorage.getItem(KEY);
    if (kept === 'light' || kept === 'dark') root.dataset.theme = kept;
  } catch (err) { /* storage refused: follow the system */ }

  document.addEventListener('click', e => {
    if (!e.target.closest('.themetoggle')) return;
    const now = root.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    const next = now === 'dark' ? 'light' : 'dark';
    root.dataset.theme = next;
    try { localStorage.setItem(KEY, next); } catch (err) { /* kept for this page only */ }
  });
})();
