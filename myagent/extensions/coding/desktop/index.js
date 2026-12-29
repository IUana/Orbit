import { made } from './made.js';
import { columns } from './tasks.js';

export function register(ui) {
  ui.css('style.css');
  ui.part('tasks', { order: 40, columns });
  ui.part('card', { render: made });
}
