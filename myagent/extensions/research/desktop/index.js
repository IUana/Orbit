import { render } from './fit.js';
import { part } from './goal.js';

export function register(ui) {
  ui.css('style.css');
  ui.part('goals', part);
  ui.part('paper', { render });
}
