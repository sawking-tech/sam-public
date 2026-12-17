/* Полоса монитора: связь, счётчик событий, активная модель, выключенные модули, CortexSup, сжатие (только при работе/ошибке). */
import {getJson} from './api.js';
import {compressionHeader} from './blocks/compression.js';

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

// Пилюля выключенных фичефлагами модулей из /health (#64, #66)
export function setDisabledModules(list) {
  const el = document.getElementById('disabled-mods');
  if (!el) return;
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  const shown = items.slice(0, 3).join(', ') + (items.length > 3 ? ` +${items.length - 3}` : '');
  el.textContent = `выкл: ${shown}`;
  el.title = `Выключены в настройках: ${items.join(', ')}`;
  el.hidden = false;
}

// Статус автономного надзора CortexSup: в норме (green) не шумит, показывается при сбое/восстановлении (#66)
export function setRecoveryState(rec) {
  const el = document.getElementById('cortex-sup');
  if (!el || !rec || !rec.state) return;
  const st = String(rec.state).toLowerCase();
  if (st === 'green' || st === 'stopped') {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.textContent = `CortexSup: ${st}`;
  el.className = st === 'halted' ? 'status-pill bad' : 'status-pill warn';
  el.title = rec.reason || `CortexSup state: ${st}`;
}

// Сжатие в шапке: в норме скрыто (без простыни «сжатий ещё не было»), показывается при активном сжатии или ошибке (#66)
export const COMPRESSION_REFRESH_MS = 60000;
export function setCompression(c) {
  const el = document.getElementById('compression');
  if (!el || !c) return;
  const head = compressionHeader(c);
  const sessions = Object.values(c.sessions || {});
  const running = sessions.some(s => s.running_s != null);
  const bad = head.cls === 't-red';
  el.title = head.title;
  if (!running && !bad) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  el.hidden = false;
  el.textContent = bad ? 'сжатие: ошибка' : 'сжатие…';
  el.className = bad ? 'status-pill bad' : 'status-pill warn';
}

export function loadHealth() {
  getJson('/health').then(h => {
    setMainModel(h.main_model, h.llm, h.model);
    setDisabledModules(h.disabled_modules);
    setCompression(h.compression);
  }).catch(() => {});
  getJson('/sam/stand/recovery').then(setRecoveryState).catch(() => {});
}

export function refreshCompression() {
  getJson('/health').then(h => {
    setDisabledModules(h.disabled_modules);
    setCompression(h.compression);
  }).catch(() => {});
  getJson('/sam/stand/recovery').then(setRecoveryState).catch(() => {});
}

// отладка выключает запись истории - это видно всегда, а не только в настройках
export const HISTORY_OFF_POLL_MS = 30000;
export function showHistoryOff(on) { document.getElementById('history-off').hidden = !on; }
export function refreshHistoryOff() {
  getJson('/sam/config').then(c => showHistoryOff(c.debug_mode)).catch(() => {});
}
