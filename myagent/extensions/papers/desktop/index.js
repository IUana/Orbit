import { page as labels } from './labels.js';
import { page as reading } from './reading.js';

export function register(ui) {
  ui.css('style.css');
  ui.page(reading);
  ui.page(labels);
}
