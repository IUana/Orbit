import { part as profile } from './profile.js';
import { columns } from './tasks.js';

export function register(ui) {
  ui.css('style.css');
  ui.part('profile', profile);
  ui.part('tasks', { order: 10, columns });
  ui.part('chips', { order: 20, chips: ['帮我记一笔：午饭 35', '明天上午 9 点提醒我取快递'] });
}
