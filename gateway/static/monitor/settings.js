/* Вкладка «Настройки» панели: self_config SAM + согласование с фичефлагами (/sam/features, #64, #66). */
import {JSON_POST} from './api.js';
import {showHistoryOff} from './status.js';

const SETTING_LABELS = {
  voice_speed: 'Скорость голоса', voice_pitch: 'Высота голоса', voice_volume: 'Громкость голоса',
  persona_warmth: 'Теплота тона', tts_enabled: 'Озвучивать ответы', tts_announce_chat: 'Озвучивать ответы из монитора',
  plan_critic_enabled: 'Проверять план агента', response_critic_enabled: 'Проверять ответ перед отдачей',
  debug_mode: 'Отладка: не сохранять историю', voice_gender: 'Род речи',
};
const CHOICE_LABELS = {female: 'женский', male: 'мужской'};
const RANGE_STEP = 0.05;
const RANGE_DIGITS = 2;
const CONFIRM_ON = {debug_mode: 'Разговоры перестанут сохраняться в историю, пока режим включён. Включить?'};

// Какие настройки self_config зависят от инфраструктурных зависимостей config/features.json
const SETTING_DEP = {
  tts_enabled: ['tts', 'voice'],
  tts_announce_chat: ['tts', 'voice'],
  voice_speed: ['tts', 'voice'],
  voice_pitch: ['tts', 'voice'],
  voice_volume: ['tts', 'voice'],
};

const el = (tag, attrs, ...kids) => {
  const n = document.createElement(tag);
  Object.entries(attrs || {}).forEach(([a, x]) => n.setAttribute(a, x)); n.append(...kids); return n;
};

function disabledByDep(settingKey, depsByKey) {
  const req = SETTING_DEP[settingKey];
  if (!req || !depsByKey) return null;
  for (const depKey of req) {
    const dep = depsByKey[depKey];
    if (dep && !dep.enabled) return `dep:${depKey} (${dep.source || 'off'})`;
  }
  return null;
}

function settingField(k, v, schema, depsByKey) {
  const label = SETTING_LABELS[k] || k;
  const key = el('span', {class: 'sam-key'}, k);
  const blockedBy = disabledByDep(k, depsByKey);
  const hint = blockedBy ? el('span', {class: 'sam-flag-hint'}, `выключено флагом ${blockedBy}`) : null;

  if (typeof v === 'boolean') {
    const box = el('input', {type: 'checkbox', role: 'switch', 'aria-label': label});
    box.checked = blockedBy ? false : v;
    if (blockedBy) box.disabled = true;
    box.onchange = () => {
      if (CONFIRM_ON[k] && box.checked && !confirm(CONFIRM_ON[k])) { box.checked = false; return; }
      tuneSetting(k, box.checked);
    };
    const left = el('span', {}, label, ' ', key);
    if (hint) left.append(hint);
    return el('div', {class: blockedBy ? 'sam-switch is-disabled' : 'sam-switch', title: blockedBy || k}, left, box);
  }
  const head = el('span', {class: 'sam-label'}, el('span', {}, label), key);
  const choices = (schema.choices || {})[k];
  if (choices) {
    const sel = el('select', {'aria-label': label}, ...choices.map(c => el('option', {value: c}, CHOICE_LABELS[c] || c)));
    sel.value = v;
    if (blockedBy) sel.disabled = true;
    sel.onchange = () => tuneSetting(k, sel.value);
    const wrap = el('label', {class: blockedBy ? 'sam-field is-disabled' : 'sam-field'}, head, sel);
    if (hint) wrap.append(hint);
    return wrap;
  }
  const lim = (schema.limits || {})[k];
  if (lim && typeof v === 'number') {
    const range = el('input', {type: 'range', min: lim[0], max: lim[1], step: RANGE_STEP, 'aria-label': label});
    range.value = v;
    if (blockedBy) range.disabled = true;
    const out = el('output', {class: 'sam-num'}, Number(v).toFixed(RANGE_DIGITS));
    range.oninput = () => { out.textContent = Number(range.value).toFixed(RANGE_DIGITS); };
    range.onchange = () => tuneSetting(k, parseFloat(range.value));
    const wrap = el('label', {class: blockedBy ? 'sam-field is-disabled' : 'sam-field'}, head, el('span', {class: 'sam-range'}, range, out));
    if (hint) wrap.append(hint);
    return wrap;
  }
  const inp = el('input', {type: typeof v === 'number' ? 'number' : 'text', 'aria-label': label});
  inp.value = v;
  if (blockedBy) inp.disabled = true;
  inp.onchange = () => tuneSetting(k, typeof v === 'number' ? parseFloat(inp.value) : inp.value);
  return el('label', {class: blockedBy ? 'sam-field is-disabled' : 'sam-field'}, head, inp);
}

function flagsSummaryBlock(snap) {
  if (!snap || (!snap.dependencies && !snap.features)) return null;
  const box = el('div', {style: 'margin-top:14px;padding-top:12px;border-top:1px solid var(--line)'});
  box.append(el('div', {style: 'font-size:12px;font-weight:600;color:var(--muted);margin-bottom:6px'}, 'Модули и флаги (config/features.json)'));
  const items = [
    ...(snap.dependencies || []).map(d => ({key: `dep:${d.key}`, enabled: d.enabled, source: d.source})),
    ...(snap.features || []).filter(f => ['sandbox', 'apps', 'workflows', 'dream'].includes(f.key))
      .map(f => ({key: f.key, enabled: f.enabled, source: f.source})),
  ];
  for (const it of items) {
    const dot = el('span', {class: it.enabled ? 'sam-flag-dot' : 'sam-flag-dot off'});
    const left = el('span', {}, dot, el('span', {class: 'sam-key'}, it.key));
    const right = el('span', {class: 'sam-key', style: 'color:var(--muted)'}, it.enabled ? 'on' : `off · ${it.source}`);
    box.append(el('div', {class: 'sam-flag-row'}, left, right));
  }
  return box;
}

export function loadSettings() {
  Promise.all([
    fetch('/sam/config').then(r => r.json()),
    fetch('/sam/config/schema').then(r => r.json()).catch(() => ({})),
    fetch('/sam/features').then(r => (r.ok ? r.json() : null)).catch(() => null),
  ]).then(([cfg, schema, featSnap]) => {
    showHistoryOff(cfg.debug_mode);
    const depsByKey = {};
    for (const d of (featSnap && featSnap.dependencies) || []) depsByKey[d.key] = d;
    const entries = Object.entries(cfg).sort(([, a], [, b]) => (typeof a === 'boolean') - (typeof b === 'boolean'));
    const nodes = entries.map(([k, v]) => settingField(k, v, schema, depsByKey));
    const summary = flagsSummaryBlock(featSnap);
    if (summary) nodes.push(summary);
    document.getElementById('settings-list').replaceChildren(...nodes);
  });
}

function tuneSetting(key, value) {
  fetch('/sam/config/tune', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({key, value}),
  }).then(r => r.json()).then(d => {
    if (!d.ok) console.warn('tune failed:', d.error);
    if (d.config) showHistoryOff(d.config.debug_mode);
  });
}

export function resetSettings() {
  if (!confirm('Сбросить все настройки SAM к значениям по умолчанию?')) return;
  fetch('/sam/config/reset', JSON_POST)
    .then(() => loadSettings());
}
