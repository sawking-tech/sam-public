/* Полоса монитора: связь, счётчик событий, активная модель, индикатор выключенной истории. */
import {getJson} from './api.js';

export function setConn(ok) {
  document.getElementById('conn-dot').className = ok ? 'sam-live on' : 'sam-live';
  document.getElementById('conn-lbl').textContent = ok ? 'на связи' : 'нет связи';
}

// счётчик событий; мигает на живом событии, не на снимке
export function countEvent(n, live) {
  const counter = document.getElementById('ev-count');
  counter.textContent = n;
  if (live) {
    counter.classList.remove('sam-blink'); void counter.offsetWidth; counter.classList.add('sam-blink');
  }
}

// Лаконичная пилюля активной модели вместо «ведёт: llm» (#66)
export function setMainModel(name, provider, modelId) {
  const el = document.getElementById('main-model');
  if (!el) return;
  if (modelId && (!name || name === 'llm')) {
    el.textContent = modelId;
    el.title = provider ? `Модель: ${provider} / ${modelId}` : `Модель: ${modelId}`;
  } else if (name) {
    el.textContent = name;
    el.title = modelId ? `Ведущий: ${name} (${provider ? provider + ' / ' : ''}${modelId})` : `Ведущий: ${name}`;
  }
}

// Сжатие и диагностика перенесены в /logs и панель настроек — в шапке не шумим
export const COMPRESSION_REFRESH_MS = 60000;
export function setCompression(_c) {}

export function loadHealth() {
  getJson('/health').then(h => {
    setMainModel(h.main_model, h.llm, h.model);
  }).catch(() => {});
}

export function refreshCompression() {
  getJson('/health').then(h => {
    setMainModel(h.main_model, h.llm, h.model);
  }).catch(() => {});
}

// отладка выключает запись истории - это видно всегда, а не только в настройках
export const HISTORY_OFF_POLL_MS = 30000;
export function showHistoryOff(on) { document.getElementById('history-off').hidden = !on; }
export function refreshHistoryOff() {
  getJson('/sam/config').then(c => showHistoryOff(c.debug_mode)).catch(() => {});
}
