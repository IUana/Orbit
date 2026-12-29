import { part as goal } from './goal.js';
import { page as kb } from './kb.js';
import { render as paper } from './paper.js';
import { part as profile } from './profile.js';
import { columns } from './tasks.js';

export function register(ui) {
  ui.css('style.css');
  ui.page(kb);
  ui.part('goals', goal);
  ui.part('profile', profile);
  ui.part('paper', { order: 200, render: paper });
  ui.part('tasks', { order: 20, columns });
  ui.part('chips', { order: 10, chips: ['我最近在学什么？', '出一道题考考我'] });
}
