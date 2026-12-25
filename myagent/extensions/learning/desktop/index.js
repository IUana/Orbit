import { part as goal } from './goal.js';
import { page as kb } from './kb.js';
import { part as profile } from './profile.js';
import { columns } from './tasks.js';

export function register(ui) {
  ui.css('style.css');
  ui.page(kb);
  ui.part('goals', goal);
  ui.part('profile', profile);
  ui.part('tasks', { order: 20, columns });
  ui.part('chips', { order: 10, chips: ['我最近在学什么？', '出一道题考考我'] });
}
