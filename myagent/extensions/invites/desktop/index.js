import { columns } from './tasks.js';

export function register(ui) {
  ui.css('style.css');
  ui.part('tasks', { order: 15, columns });
  ui.part('chips', { order: 30, chips: ['有人约我周六吃饭，去不去好？'] });
}
