// Site motion, from the dostal-tools motion kit: the theme spreads from the theme button (it cycles auto,
// light, dark and remembers the choice), the scan preview's counts roll up and its "complete" check draws
// the first time that view is on screen, and the sections below the fold rise into place once. Every effect
// has a still end state and none runs under prefers-reduced-motion or <html data-motion="reduce">. Without
// this script the page shows the same end state and follows the OS theme.
import { themeWipe, odometer, checkmark, drawCheck, whenVisible, reducedMotion } from './motion-kit.js';

const KEY = 'coin-finder-theme';
const root = document.documentElement;
const order = ['auto', 'light', 'dark'];
const mode = () => root.getAttribute('data-theme') || 'auto';

document.querySelectorAll('[data-theme-btn]').forEach((btn) => {
  const label = (m) => {
    const lbl = btn.querySelector('.lbl');
    if (lbl) lbl.textContent = `Theme: ${m}`;
    btn.setAttribute('aria-label', `Colour theme: ${m}. Change theme`);
  };
  label(mode());
  btn.addEventListener('click', (event) => {
    const next = order[(order.indexOf(mode()) + 1) % order.length];
    // apply changes the theme synchronously: the wipe snapshots before and after it.
    themeWipe(() => (next === 'auto' ? root.removeAttribute('data-theme') : root.setAttribute('data-theme', next)), { from: event });
    try { next === 'auto' ? localStorage.removeItem(KEY) : localStorage.setItem(KEY, next); } catch {}
    label(next);
  });
});

const still = reducedMotion();

// Counts in the scan preview: show the start value, roll to the real one once on screen. Screen readers get
// the real value from the start. The preview tab can start hidden, so this waits until it is shown.
document.querySelectorAll('[data-roll-from]').forEach((el) => {
  const to = el.textContent.trim();
  const from = el.getAttribute('data-roll-from');
  if (!still) {
    odometer(el, from, { from });
    el.querySelector('.mk-sr').textContent = to;
  }
  whenVisible(el, () => odometer(el, to), { threshold: 0.6 });
});

document.querySelectorAll('[data-check]').forEach((slot) => {
  const mark = checkmark();
  slot.replaceWith(mark);
  // After the counts beside it have rolled.
  whenVisible(mark, () => setTimeout(() => drawCheck(mark), still ? 0 : 420), { threshold: 0.6 });
});

// Scroll reveal: only what starts below the fold, so nothing on the first screen ever blinks out. Links and buttons never fade (a control at opacity 0 reads as hidden to crawlers and tools); their containers do.
if (!still) {
  const below = [...document.querySelectorAll('#features > *, #workflow > *, #install > *')].filter((el) => !el.matches('a,button,summary,input,select,textarea,[role=tab]') && el.getBoundingClientRect().top > innerHeight);
  below.forEach((el) => el.classList.add('rv-wait'));
  below.forEach((el) => whenVisible(el, () => el.classList.replace('rv-wait', 'rv-in'), { threshold: 0.12 }));
  // Anything still waiting when the page is printed shows at once.
  addEventListener('beforeprint', () => below.forEach((el) => el.classList.remove('rv-wait')));
}
