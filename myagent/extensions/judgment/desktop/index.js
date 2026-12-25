import { messageButton, page } from './page.js';

export function register(ui) {
  ui.css('style.css');
  ui.page(page);
  ui.part('message', { button: messageButton });
}
