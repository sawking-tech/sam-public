/* SAM Context Inspector (#86, ADR-MEM-004): CodeMirror 6 + IDE Inlays + GitHub MergeView.
 * Pure canonical 1:1 model prompt in CM6 EditorState (readOnly with live caret, no editable:false).
 */
import {
  Compartment,
  Decoration,
  EditorState,
  EditorView,
  GutterMarker,
  MergeView,
  RangeSetBuilder,
  StateEffect,
  StateField,
  WidgetType,
  closeSearchPanel,
  codeFolding,
  defaultKeymap,
  drawSelection,
  foldAll,
  foldEffect,
  foldGutter,
  foldService,
  foldedRanges,
  getChunks,
  gutter,
  highlightActiveLine,
  highlightActiveLineGutter,
  highlightSelectionMatches,
  keymap,
  lineNumbers,
  openSearchPanel,
  search,
  searchKeymap,
  unfoldAll,
  unfoldEffect,
  unifiedMergeView,
} from "/static/vendor/cm6.bundle.js";

const AUTO_COLLAPSE_KEYS = new Set(["1a_identity", "1b_rules", "1c_household", "1d_infra", "1e_tools"]);

const SETTING_META = [
  { key: "context_window_tokens", label: "Окно контекста (токены)", min: 2048, max: 2000000, step: 1024 },
  { key: "context_history_limit", label: "Глубина треда (записей)", min: 10, max: 200, step: 1 },
  { key: "context_keep_recent", label: "Щит хвоста Last N (реплик)", min: 2, max: 50, step: 1 },
  { key: "context_b0_pct", label: "Доля живого треда B0 (%)", min: 10, max: 60, step: 1 },
  { key: "context_b3_max", label: "Архив сводок B3 (макс. записей)", min: 1, max: 20, step: 1 },
  { key: "context_evict_pct", label: "Процент сброса при переполнении (%)", min: 20, max: 90, step: 5 },
  { key: "context_trail_depth", label: "Глубина шлейфа дельт", min: 1, max: 50, step: 1 },
  { key: "context_prefix_refresh_kv_pct", label: "Порог обновления префикса по KV-кэшу (%)", min: 0, max: 100, step: 5 },
];

const SESSION_STORAGE_KEY = "sam.context.session";
const params = new URLSearchParams(location.search);
function readInitialSession() {
  const fromUrl = (params.get("session") || "").trim();
  if (fromUrl) return fromUrl;
  try {
    const saved = (localStorage.getItem(SESSION_STORAGE_KEY) || "").trim();
    if (saved) return saved;
  } catch (_) {}
  return "default";
}
const state = {
  session: readInitialSession(),
  sessions: [],
  payload: null,
  meta: null,
  foldedBlocks: new Set(Array.from(AUTO_COLLAPSE_KEYS, (k) => `sec:${k}`)),
  hasRenderedOnce: false,
  isSyncingFolds: false,
  drawerOpen: false,
  activeTab: "motivation",
  selectedDiffSeq: null,
  selectedDiff: null,
  compareOpen: false,
  compareSeq: null, // null => live vs baseline
  compareData: null,
  compareInstance: null,
  pendingConfirm: null,
  ws: null,
  reconnectTimer: null,
};

let editorView = null;
let lastFocusEl = null;

function $(id) {
  return document.getElementById(id);
}

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids) {
    if (kid === null || kid === undefined || kid === false) continue;
    node.append(kid);
  }
  return node;
}

function mkBtn(opts, ico, label, kbd) {
  const kids = [];
  if (ico) kids.push(el("span", { class: "ctx-btn-ico", "aria-hidden": "true" }, ico));
  kids.push(el("span", { class: "ctx-btn-lbl" }, label));
  if (kbd) kids.push(el("kbd", { class: "ctx-btn-kbd" }, kbd));
  return el(
    "button",
    {
      type: "button",
      "aria-label": label,
      title: kbd ? `${label} (${kbd})` : label,
      ...opts,
    },
    ...kids
  );
}

function pill(text, cls) {
  return el("span", { class: `ctx-pill ${cls || ""}` }, text);
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString("ru-RU");
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mm = String(d.getUTCMinutes()).padStart(2, "0");
  return `${hh}:${mm}Z`;
}

function slotMarkerText(slot) {
  if (!slot) return "";
  const parts = [];
  const hhmm = fmtTime(slot.updated_at);
  if (hhmm) parts.push(`@${hhmm}`);
  if ((slot.revision || 1) > 1) {
    parts.push(`v${slot.revision}`);
    if (slot.updated_by) parts.push(`edited:${slot.updated_by}`);
  }
  return parts.join(" ");
}

function toast(text, kind) {
  const box = $("ctx-toasts");
  if (!box) return;
  const item = el("div", { class: `ctx-toast ${kind || ""}` }, text);
  box.append(item);
  setTimeout(() => item.remove(), 4200);
}

async function apiJson(url, opts) {
  const res = await fetch(url, {
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...((opts && opts.headers) || {}) },
    ...opts,
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_) {
    data = { detail: text };
  }
  if (!res.ok) {
    throw new Error((data && (data.detail || data.error)) || `HTTP ${res.status}`);
  }
  return data;
}

async function apiText(url) {
  const res = await fetch(url, { cache: "no-store" });
  const text = await res.text();
  if (!res.ok) {
    throw new Error(text || `HTTP ${res.status}`);
  }
  return {
    text,
    totalChars: res.headers.get("X-SAM-Total-Chars") || String(text.length),
    truncated: res.headers.get("X-SAM-Truncated") === "true",
  };
}

function syncUrl(push = false) {
  const next = new URL(location.href);
  next.searchParams.set("session", state.session);
  const nextHref = next.toString();
  if (push && nextHref !== location.href) {
    history.pushState({ session: state.session }, "", nextHref);
  } else {
    history.replaceState({ session: state.session }, "", nextHref);
  }
  try {
    localStorage.setItem(SESSION_STORAGE_KEY, state.session);
  } catch (_) {}
}

function setWsBadge(mode, label) {
  const badge = $("ws-badge");
  const txt = $("ws-label");
  if (badge) badge.setAttribute("data-state", mode);
  if (txt) txt.textContent = label;
}

function focusEditor() {
  if (editorView) editorView.focus();
}

function baselineLabel(kv) {
  if (!kv || kv.mode === "no_baseline") return "нет базы";
  if (kv.baseline_source === "last_llm_request") return `LLM-запрос #${kv.baseline_seq || 0}`;
  if (kv.baseline_source === "prev_snapshot") return `снимок #${kv.baseline_seq || 0}`;
  if (kv.baseline_source === "last_snapshot") return `снимок #${kv.baseline_seq || 0}`;
  return "прошлый кадр";
}

/* ── Parsing canonical 1:1 document metadata without mutating text ── */
function buildFrameMeta(payload) {
  const frame = (payload && payload.frame) || {};
  const rawSections = frame.sections || [];
  const nonEmptySections = rawSections.filter((s) => Boolean(s && s.content));
  const docText = nonEmptySections.map((s) => s.content).join("\n");

  const board = frame.board || {};
  const slotMap = new Map((board.all_slots || []).map((s) => [s.id, s]));
  const evictNextId = board.evict_next_id || null;

  const buckets = (frame.thread && frame.thread.buckets) || [];
  const b0Items = [];
  const summaryItems = [];
  for (const b of buckets) {
    for (const it of b.items || []) {
      if (b.level === 0 && !it.is_summary) b0Items.push({ item: it, level: 0 });
      else summaryItems.push({ item: it, level: b.level });
    }
  }
  const allThreadItems = [];
  for (const b of buckets) {
    for (const it of b.items || []) {
      allThreadItems.push({ item: it, level: b.level });
    }
  }

  const lines = docText ? docText.split("\n") : [];
  const lineOffsets = [];
  let off = 0;
  for (let i = 0; i < lines.length; i++) {
    const start = off;
    const end = off + lines[i].length;
    lineOffsets.push({ number: i + 1, from: start, to: end, text: lines[i] });
    off = end + 1;
  }

  // Compute exact char/line spans matching build_canonical_prompt
  const serverSpanMap = new Map((frame.section_spans || []).map((sp) => [sp.key, sp]));
  const sections = [];
  let cursorChar = 0;
  let cursorLine0 = 0;
  for (const sec of nonEmptySections) {
    const srv = serverSpanMap.get(sec.key);
    if (sections.length > 0) {
      cursorChar += 1;
      cursorLine0 += 1;
    }
    const secLines = sec.content.split("\n");
    const lineCount = secLines.length;
    const startChar = srv ? Number(srv.start_char) : cursorChar;
    const endChar = srv ? Number(srv.end_char) : cursorChar + sec.content.length;
    const startLine0 = srv ? Number(srv.start_line) : cursorLine0;
    const endLine0 = srv ? Number(srv.end_line) : cursorLine0 + lineCount - 1;
    cursorChar = endChar;
    cursorLine0 = endLine0;

    const startLine1 = startLine0 + 1;
    const endLine1 = endLine0 + 1;
    const firstLn = lineOffsets[startLine0];
    const lastLn = lineOffsets[endLine0];
    sections.push({
      key: sec.key,
      label: sec.label || sec.key,
      cacheable: Boolean(sec.cacheable),
      tokens: Number(sec.tokens || 0),
      chars: Number(sec.chars || sec.content.length),
      lineCount,
      startChar,
      endChar,
      startLine1,
      endLine1,
      blockId: `sec:${sec.key}`,
      foldFrom: firstLn ? firstLn.to : startChar,
      foldTo: lastLn ? lastLn.to : endChar,
      foldable: endLine1 > startLine1,
    });
  }

  // Parse sub-blocks (WorkingBoard slots, thread messages, summaries)
  const subBlocks = [];
  const lineToSection = new Map();
  const lineToSubBlock = new Map();
  let b0Cursor = 0;
  let sumCursor = 0;
  const usedSummaryIndices = new Set();

  for (const sec of sections) {
    for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
      lineToSection.set(ln1, sec);
    }

    const isBoardSec = sec.key === "2_pinned" || sec.key === "5_board_blobs" || sec.key === "6b_pinned_bottom";
    const isThreadSec = sec.key === "4_thread";
    const isSummarySec = sec.key === "3_summaries";

    if (isBoardSec) {
      let curSub = null;
      for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
        const ln = lineOffsets[ln1 - 1];
        if (!ln) continue;
        const m = /^### \[(PIN_TOP|PIN_BOTTOM|BLOB):([^\s\]\(]+)/.exec(ln.text);
        if (m) {
          if (curSub) finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
          const slotId = m[2];
          const slot = slotMap.get(slotId) || {
            id: slotId,
            pin_zone: m[1] === "PIN_TOP" ? "top" : m[1] === "PIN_BOTTOM" ? "bottom" : "",
          };
          curSub = {
            kind: "slot",
            blockId: `slot:${slot.id}`,
            sectionKey: sec.key,
            startLine1: ln1,
            endLine1: ln1,
            from: ln.from,
            slot,
            isNextEvict: Boolean(!slot.pinned && evictNextId === slot.id),
            threadItem: null,
            bucketLevel: null,
          };
        } else if (
          curSub &&
          (/^---\s*$/.test(ln.text) ||
            ln.text.startsWith("L1 WorkingBoard (") ||
            ln.text === "</working_board>" ||
            ln.text === "</pinned_bottom>")
        ) {
          finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
          curSub = null;
        }
      }
      if (curSub) finishSubBlock(curSub, sec.endLine1, lineOffsets, subBlocks, lineToSubBlock);
    } else if (isThreadSec) {
      let curSub = null;
      const nonSumFallback = allThreadItems.filter((x) => !x.item.is_summary);
      for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
        const ln = lineOffsets[ln1 - 1];
        if (!ln) continue;
        const tm = /^\[(user|assistant|system|summary|tool)\]\s/.exec(ln.text);
        if (tm) {
          if (curSub) finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
          const sm = /^\[(?:user|assistant|system|summary|tool)\]\s*\[Сводка B(\d+)\b/.exec(ln.text);
          if (sm) {
            const lvl = Number(sm[1]);
            let sumIdx = summaryItems.findIndex((entry, idx) => !usedSummaryIndices.has(idx) && Number(entry.level) === lvl);
            if (sumIdx === -1) {
              sumIdx = summaryItems.findIndex((_, idx) => !usedSummaryIndices.has(idx));
            }
            let sumItem;
            if (sumIdx !== -1) {
              usedSummaryIndices.add(sumIdx);
              sumItem = { ...summaryItems[sumIdx].item, is_summary: true, protected_tail: false };
            } else {
              sumItem = { id: `sum-line-${ln1}`, role: tm[1], compression_level: lvl, is_summary: true, protected_tail: false };
            }
            curSub = {
              kind: "summary",
              blockId: `msg:${sumItem.id}`,
              sectionKey: sec.key,
              startLine1: ln1,
              endLine1: ln1,
              from: ln.from,
              slot: null,
              isNextEvict: false,
              threadItem: sumItem,
              bucketLevel: lvl,
            };
          } else {
            const pool = b0Items.length ? b0Items : nonSumFallback.length ? nonSumFallback : allThreadItems;
            const matched = pool[b0Cursor] || {
              item: { id: `line-${ln1}`, role: tm[1], compression_level: 0, is_summary: tm[1] === "summary", protected_tail: false },
              level: 0,
            };
            b0Cursor += 1;
            const lvl = Number(matched.level ?? matched.item.compression_level ?? 0);
            curSub = {
              kind: "msg",
              blockId: `msg:${matched.item.id}`,
              sectionKey: sec.key,
              startLine1: ln1,
              endLine1: ln1,
              from: ln.from,
              slot: null,
              isNextEvict: false,
              threadItem: matched.item,
              bucketLevel: lvl,
            };
          }
        }
      }
      if (curSub) finishSubBlock(curSub, sec.endLine1, lineOffsets, subBlocks, lineToSubBlock);
    } else if (isSummarySec) {
      let curSub = null;
      for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
        const ln = lineOffsets[ln1 - 1];
        if (!ln) continue;
        const sm = /^\[Сводка B(\d+)\]/.exec(ln.text);
        if (sm) {
          if (curSub) finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
          while (usedSummaryIndices.has(sumCursor) && sumCursor < summaryItems.length) sumCursor += 1;
          const matched = summaryItems[sumCursor] || null;
          if (matched) usedSummaryIndices.add(sumCursor);
          sumCursor += 1;
          if (matched) {
            curSub = {
              kind: "summary",
              blockId: `msg:${matched.item.id}`,
              sectionKey: sec.key,
              startLine1: ln1,
              endLine1: ln1,
              from: ln.from,
              slot: null,
              isNextEvict: false,
              threadItem: { ...matched.item, is_summary: true, protected_tail: false },
              bucketLevel: Number(sm[1] ?? matched.level ?? 0),
            };
          }
        } else if (curSub && /^---\s*$/.test(ln.text)) {
          finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
          curSub = null;
        }
      }
      if (curSub) finishSubBlock(curSub, sec.endLine1, lineOffsets, subBlocks, lineToSubBlock);
    }
  }

  // KV states per line (1-based)
  const kv = frame.kv_diff || { mode: "no_baseline" };
  let breakLine1 = null;
  let breakChar = null;
  let breakCol = null;
  if (kv.mode === "break" && kv.break_char !== null && kv.break_char !== undefined) {
    breakChar = Math.max(0, Math.min(docText.length, Number(kv.break_char)));
    breakCol = Number(kv.break_col ?? 0);
    // Find 1-based line at breakChar
    for (let i = lineOffsets.length - 1; i >= 0; i--) {
      if (lineOffsets[i].from <= breakChar) {
        breakLine1 = lineOffsets[i].number;
        break;
      }
    }
    if (breakLine1 === null && lineOffsets.length) breakLine1 = 1;
  }

  const foldBlocks = [];
  const foldBlockById = new Map();
  const foldByStartLine = new Map();
  for (const sec of sections) {
    if (sec.foldable) {
      const entry = { blockId: sec.blockId, foldFrom: sec.foldFrom, foldTo: sec.foldTo, startLine1: sec.startLine1, isSection: true };
      foldBlocks.push(entry);
      foldBlockById.set(entry.blockId, entry);
      foldByStartLine.set(sec.startLine1, entry);
    }
  }
  for (const sub of subBlocks) {
    if (sub.foldable) {
      const entry = { blockId: sub.blockId, foldFrom: sub.foldFrom, foldTo: sub.foldTo, startLine1: sub.startLine1, isSection: false };
      foldBlocks.push(entry);
      foldBlockById.set(entry.blockId, entry);
      if (!foldByStartLine.has(sub.startLine1)) {
        foldByStartLine.set(sub.startLine1, entry);
      }
    }
  }

  const dupLineNums = analyzeDuplicates(subBlocks, lineOffsets, lineToSubBlock, lineToSection);

  return {
    docText,
    lineCount: lines.length,
    sections,
    subBlocks,
    lineToSection,
    lineToSubBlock,
    foldBlocks,
    foldBlockById,
    foldByStartLine,
    kv,
    dropped: frame.dropped || {},
    ghostBlocks: Array.isArray(frame.ghost_blocks) ? frame.ghost_blocks : [],
    dupLineNums,
    breakChar,
    breakLine1,
    breakCol,
  };
}

function normalizeDupText(text) {
  return String(text || "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

function analyzeDuplicates(subBlocks, lineOffsets, lineToSubBlock, lineToSection) {
  const normCounts = new Map();
  const pinBodies = [];

  for (const sub of subBlocks) {
    sub.dupInfo = null;
    const rawLines = [];
    const bodyStartLn = sub.kind === "slot" && sub.endLine1 > sub.startLine1 ? sub.startLine1 + 1 : sub.startLine1;
    for (let ln1 = bodyStartLn; ln1 <= sub.endLine1; ln1++) {
      const ln = lineOffsets[ln1 - 1];
      if (!ln) continue;
      let txt = ln.text;
      if (ln1 === sub.startLine1 && sub.kind !== "slot") {
        txt = txt.replace(/^\[(?:user|assistant|system|summary|tool)\]\s*/i, "").replace(/^\[Сводка B\d+\]\s*/, "");
      }
      rawLines.push(txt);
    }
    const normBody = normalizeDupText(rawLines.join("\n"));
    sub._normBody = normBody;
    if (normBody.length >= 40) {
      normCounts.set(normBody, (normCounts.get(normBody) || 0) + 1);
      if (sub.slot && (sub.slot.pin_zone === "top" || sub.slot.pin_zone === "bottom")) {
        pinBodies.push({ id: sub.slot.id, normBody });
      }
    }
  }

  for (const sub of subBlocks) {
    const normBody = sub._normBody || "";
    if (normBody.length < 40) continue;
    let matchedPin = null;
    for (const pin of pinBodies) {
      if (sub.slot && sub.slot.id === pin.id) continue;
      if (normBody.includes(pin.normBody)) {
        matchedPin = pin.id;
        break;
      }
    }
    const count = normCounts.get(normBody) || 0;
    if (matchedPin) {
      sub.dupInfo = { kind: "pin", pinId: matchedPin, count: Math.max(2, count) };
    } else if (count >= 2) {
      sub.dupInfo = { kind: "dup", pinId: null, count };
    }
  }

  const lineOwners = new Map();
  for (const ln of lineOffsets) {
    const normLn = normalizeDupText(ln.text);
    if (normLn.length < 70) continue;
    const sub = lineToSubBlock.get(ln.number);
    const sec = lineToSection.get(ln.number);
    const owner = (sub && sub.blockId) || (sec && sec.blockId) || "doc";
    let set = lineOwners.get(normLn);
    if (!set) {
      set = new Set();
      lineOwners.set(normLn, set);
    }
    set.add(owner);
  }

  const dupLineNums = new Set();
  for (const ln of lineOffsets) {
    const normLn = normalizeDupText(ln.text);
    if (normLn.length < 70) continue;
    const owners = lineOwners.get(normLn);
    if (owners && owners.size >= 2) dupLineNums.add(ln.number);
  }
  return dupLineNums;
}

function finishSubBlock(sub, rawEndLine1, lineOffsets, subBlocks, lineToSubBlock) {
  let endLn1 = rawEndLine1;
  while (endLn1 > sub.startLine1 && lineOffsets[endLn1 - 1] && lineOffsets[endLn1 - 1].text === "") {
    endLn1 -= 1;
  }
  const firstLn = lineOffsets[sub.startLine1 - 1];
  const lastLn = lineOffsets[endLn1 - 1];
  sub.endLine1 = endLn1;
  sub.to = lastLn ? lastLn.to : sub.from;
  sub.foldFrom = firstLn ? firstLn.to : sub.from;
  sub.foldTo = lastLn ? lastLn.to : sub.to;
  sub.foldable = endLn1 > sub.startLine1;
  subBlocks.push(sub);
  for (let ln1 = sub.startLine1; ln1 <= sub.endLine1; ln1++) {
    lineToSubBlock.set(ln1, sub);
  }
}

/* ── CodeMirror 6 Extensions: Inlays, KV-BREAK, Syntax, KV Gutter, Folding ── */
const setFrameMetaEffect = StateEffect.define();

function kvTier(kv) {
  if (!kv || kv.mode === "no_baseline") return "none";
  if (kv.mode === "full_hit" || Number(kv.hit_pct || 0) > 80) return "good";
  if (Number(kv.hit_pct || 0) > 50) return "warn";
  return "bad";
}

class SectionInlayWidget extends WidgetType {
  constructor(sec, kv, folded, dropped) {
    super();
    this.sec = sec;
    this.kv = kv;
    this.folded = folded;
    this.dropped = dropped || {};
  }

  eq(other) {
    const ignA = (this.dropped.ignored || []).length;
    const ignB = ((other.dropped && other.dropped.ignored) || []).length;
    const archA = (this.dropped.archived_recent || []).length;
    const archB = ((other.dropped && other.dropped.archived_recent) || []).length;
    const kvA = this.kv || {};
    const kvB = (other && other.kv) || {};
    return (
      other instanceof SectionInlayWidget &&
      other.sec.key === this.sec.key &&
      other.sec.tokens === this.sec.tokens &&
      other.sec.chars === this.sec.chars &&
      other.sec.lineCount === this.sec.lineCount &&
      other.sec.startChar === this.sec.startChar &&
      other.sec.endChar === this.sec.endChar &&
      other.folded === this.folded &&
      kvB.mode === kvA.mode &&
      kvB.hit_pct === kvA.hit_pct &&
      kvB.matched_chars === kvA.matched_chars &&
      kvB.break_section === kvA.break_section &&
      kvB.break_line === kvA.break_line &&
      (this.sec.key !== "4_thread" || (ignA === ignB && archA === archB))
    );
  }

  toDOM() {
    const s = this.sec;
    const kv = this.kv || { mode: "no_baseline" };
    const isBreakSec = kv.mode === "break" && kv.break_section === s.key;
    const root = el("span", {
      class: `cm-inlay cm-inlay-sec${isBreakSec ? ` has-break kv-tier-${kvTier(kv)}` : ""}`,
      "data-sec": s.key,
    });

    if (s.foldable) {
      root.append(
        el(
          "button",
          {
            type: "button",
            class: "cm-inlay-fold",
            tabindex: "-1",
            title: this.folded ? "Развернуть секцию (Space)" : "Свернуть секцию (Space)",
            onMousedown: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
            },
            onClick: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
              toggleFoldById(s.blockId);
            },
          },
          this.folded ? "▸" : "▾"
        )
      );
    }
    root.append(
      el("span", { class: "cm-inlay-title" }, s.label),
      el(
        "span",
        { class: "cm-inlay-stats" },
        `${fmtNum(s.tokens)} ток · ${fmtNum(s.chars)} зн · ${s.lineCount} стр${this.folded ? " · свёрнуто" : ""}`
      )
    );

    if (kv.mode === "full_hit") {
      root.append(el("span", { class: "cm-inlay-chip good" }, "KV 100%"));
    } else if (kv.mode === "break") {
      const matchedChars = Number(kv.matched_chars || 0);
      if (s.endChar <= matchedChars) {
        root.append(el("span", { class: "cm-inlay-chip good" }, "KV 100%"));
      } else if (s.startChar < matchedChars && matchedChars < s.endChar) {
        const secPct = Math.round(((matchedChars - s.startChar) / Math.max(1, s.endChar - s.startChar)) * 100);
        const tier = kvTier(kv);
        root.append(el("span", { class: `cm-inlay-chip ${tier}` }, `KV ${secPct}%`));
        if (isBreakSec) {
          root.append(el("span", { class: `cm-inlay-chip ${tier}` }, `L${kv.break_line || 1}`));
        }
      } else {
        root.append(el("span", { class: "cm-inlay-chip miss" }, "мимо"));
      }
    }

    if (s.key === "4_thread") {
      const ignored = this.dropped.ignored || [];
      const archived = this.dropped.archived_recent || [];
      if (ignored.length || archived.length) {
        const badgeParts = [];
        if (ignored.length) badgeParts.push(`скрыто: ${ignored.length}`);
        if (archived.length) badgeParts.push(`архив: ${archived.length}`);
        const tipLines = [
          ...ignored.slice(0, 6).map((it) => `ignored ${it.role || "?"}:${String(it.id || "").slice(0, 10)} (${it.reason || "ignore"})`),
          ...archived.slice(0, 6).map((a) => `archived ${a.role || "?"}:${String(a.id || "").slice(0, 10)} (${a.reason || "archived"})`),
        ];
        root.append(
          el(
            "button",
            {
              type: "button",
              class: "cm-badge-ignored",
              tabindex: "-1",
              title: `${tipLines.join("\n")}\n\nКлик: открыть вкладку Скрытые [2]`,
              onMousedown: (ev) => {
                ev.preventDefault();
                ev.stopPropagation();
              },
              onClick: (ev) => {
                ev.preventDefault();
                ev.stopPropagation();
                activateTab("dropped", true);
              },
            },
            `⊘ ${badgeParts.join(" · ")}`
          )
        );
      }
    }
    return root;
  }

  ignoreEvent() {
    return true;
  }
}

class SubBlockInlayWidget extends WidgetType {
  constructor(sub, folded) {
    super();
    this.sub = sub;
    this.folded = folded;
  }

  eq(other) {
    if (!(other instanceof SubBlockInlayWidget)) return false;
    if (other.sub.blockId !== this.sub.blockId || other.folded !== this.folded || other.sub.isNextEvict !== this.sub.isNextEvict) {
      return false;
    }
    const dA = this.sub.dupInfo;
    const dB = other.sub.dupInfo;
    if ((dA && dA.kind) !== (dB && dB.kind) || (dA && dA.pinId) !== (dB && dB.pinId) || (dA && dA.count) !== (dB && dB.count)) {
      return false;
    }
    if (this.sub.slot && other.sub.slot) {
      return (
        this.sub.slot.pin_zone === other.sub.slot.pin_zone &&
        this.sub.slot.ttl_turns === other.sub.slot.ttl_turns &&
        this.sub.slot.revision === other.sub.slot.revision &&
        this.sub.slot.chars === other.sub.slot.chars
      );
    }
    if (this.sub.threadItem && other.sub.threadItem) {
      return (
        this.sub.bucketLevel === other.sub.bucketLevel &&
        this.sub.threadItem.protected_tail === other.sub.threadItem.protected_tail &&
        this.sub.threadItem.chars === other.sub.threadItem.chars
      );
    }
    return true;
  }

  toDOM() {
    const sub = this.sub;
    const box = el("span", { class: `cm-inlay cm-inlay-sub${sub.dupInfo ? " is-dup" : ""}` });
    if (sub.foldable) {
      box.append(
        el(
          "button",
          {
            type: "button",
            class: "cm-inlay-fold-inline",
            tabindex: "-1",
            title: this.folded ? "Развернуть блок" : "Свернуть блок",
            onMousedown: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
            },
            onClick: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
              toggleFoldById(sub.blockId);
            },
          },
          this.folded ? "▸" : "▾"
        )
      );
    }

    if (sub.slot) {
      const sl = sub.slot;
      if (sl.pin_zone === "top") {
        box.append(el("span", { class: "cm-inlay-pin pin-top" }, "PIN_TOP"));
      } else if (sl.pin_zone === "bottom") {
        box.append(el("span", { class: "cm-inlay-pin pin-bot" }, "PIN_BOTTOM"));
      } else {
        box.append(el("span", { class: "cm-inlay-pin pin-blob" }, "BLOB"));
      }
      box.append(el("span", { class: "cm-inlay-id" }, sl.id));

      if (sl.ttl_turns !== null && sl.ttl_turns !== undefined) {
        box.append(el("span", { class: "cm-inlay-chip amber" }, `ttl=${sl.ttl_turns}`));
      }
      const mk = slotMarkerText(sl);
      if (mk) box.append(el("span", { class: "cm-inlay-meta" }, mk));
      if (sub.isNextEvict) box.append(el("span", { class: "cm-inlay-chip alarm" }, "след. FIFO"));
      if (sl.chars !== undefined) {
        box.append(el("span", { class: "cm-inlay-stats" }, `${fmtNum(sl.chars)} зн`));
      }
    } else if (sub.threadItem) {
      const it = sub.threadItem;
      const roleKey = it.is_summary ? "summary" : it.role || "msg";
      if (sub.bucketLevel !== null && sub.bucketLevel !== undefined) {
        const bktLvl = Math.min(3, Math.max(0, Number(sub.bucketLevel)));
        box.append(el("span", { class: `cm-inlay-pin role-${roleKey} bkt-b${bktLvl}` }, `B${bktLvl}`));
      }
      if (it.id && !String(it.id).startsWith("line-") && !String(it.id).startsWith("sum-line-")) {
        box.append(el("span", { class: "cm-inlay-id" }, String(it.id).slice(0, 12)));
      }
      if (it.protected_tail && !it.is_summary) box.append(el("span", { class: "cm-inlay-chip ice" }, "Last N"));
      if (it.chars) box.append(el("span", { class: "cm-inlay-stats" }, `${fmtNum(it.chars)} зн`));
    }

    if (sub.dupInfo) {
      const d = sub.dupInfo;
      box.append(
        el(
          "span",
          { class: "cm-badge-dup", title: d.kind === "pin" ? `Текст совпадает с закреплённым слотом ${d.pinId}` : `Дубликат текста (${d.count}x)` },
          d.kind === "pin" ? `♻ копия PIN:${d.pinId}` : `♻ повтор ×${d.count}`
        )
      );
    }

    if (this.folded) box.append(el("span", { class: "cm-inlay-stats" }, "свёрнуто"));
    return box;
  }

  ignoreEvent() {
    return true;
  }
}

class GhostBlockWidget extends WidgetType {
  constructor(ghost) {
    super();
    this.g = ghost;
  }

  eq(other) {
    return (
      other instanceof GhostBlockWidget &&
      other.g.id === this.g.id &&
      other.g.status === this.g.status &&
      other.g.reason === this.g.reason &&
      other.g.preview === this.g.preview &&
      other.g.can_restore === this.g.can_restore
    );
  }

  toDOM() {
    const g = this.g;
    const isIgnored = g.status === "ignored";
    const statusLabel = isIgnored ? "⊘ СКРЫТО" : "✕ УДАЛЕНО";
    const reasonText =
      g.reason === "manual_inspector"
        ? "скрыто вручную"
        : g.ref_source === "last_llm_request"
        ? "было в прошлом ходе"
        : g.reason || "удалено";
    const box = el("div", { class: `cm-ghost-block is-${isIgnored ? "ignored" : "deleted"}`, role: "note" });
    const head = el("div", { class: "cm-ghost-head" });
    head.append(
      el("span", { class: `cm-ghost-badge ${isIgnored ? "is-ignored" : "is-deleted"}` }, statusLabel),
      el("span", { class: "cm-inlay-pin" }, `B${Number(g.compression_level || 0)}`),
      el("span", { class: "cm-inlay-id" }, String(g.id || "").slice(0, 12)),
      el("span", { class: "cm-inlay-meta" }, `[${g.role || "msg"}]`),
      el("span", { class: "cm-inlay-meta" }, reasonText),
      el("span", { class: "cm-inlay-stats" }, `${fmtNum(g.chars || 0)} зн`)
    );
    if (g.can_restore) {
      head.append(
        el(
          "button",
          {
            type: "button",
            class: "cm-ghost-restore",
            title: "Вернуть блок в контекст треда",
            onMousedown: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
            },
            onClick: (ev) => {
              ev.preventDefault();
              ev.stopPropagation();
              runThreadAction("unignore", { session_id: state.session, ids: [g.id] });
            },
          },
          "Вернуть"
        )
      );
    }
    const prev = (g.preview || "").trim();
    box.append(
      head,
      el("div", { class: "cm-ghost-preview", title: prev }, prev || "(пустой вызов / без текста)")
    );
    return box;
  }

  ignoreEvent() {
    return true;
  }
}

class KvBreakInlineCharWidget extends WidgetType {
  constructor(title) {
    super();
    this.title = title;
  }

  eq(other) {
    return other instanceof KvBreakInlineCharWidget && other.title === this.title;
  }

  toDOM() {
    return el("span", { class: "tok-kv-diff", title: this.title }, "⏎");
  }
}

class KvRulerWidget extends WidgetType {
  constructor(text, tier, titleText, clickable) {
    super();
    this.text = text;
    this.tier = tier || "bad";
    this.titleText = titleText || text;
    this.clickable = !!clickable;
  }

  eq(other) {
    return (
      other instanceof KvRulerWidget &&
      other.text === this.text &&
      other.tier === this.tier &&
      other.titleText === this.titleText &&
      other.clickable === this.clickable
    );
  }

  toDOM() {
    const cls = `ctx-kv-ruler cm-kv-ruler kv-tier-${this.tier}${this.clickable ? " is-clickable" : ""}`;
    const attrs = { class: cls, role: "note", title: this.titleText };
    if (this.clickable) {
      attrs.onMousedown = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
      };
      attrs.onClick = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        jumpToKvBreak();
      };
    }
    return el("span", attrs, el("span", { class: "ctx-kv-ruler-txt" }, this.text));
  }

  ignoreEvent() {
    return true;
  }
}

function isPosFolded(editorState, pos) {
  const folds = foldedRanges(editorState);
  let found = null;
  folds.between(pos, pos, (from, to) => {
    if (pos > from && pos <= to) {
      found = { from, to };
      return false;
    }
  });
  return found;
}

function buildStructuralDecorations(editorState, meta) {
  if (!meta) return Decoration.none;
  const decos = [];
  const doc = editorState.doc;
  const folds = foldedRanges(editorState);

  function isRangeFolded(foldFrom, foldTo) {
    let yes = false;
    folds.between(foldFrom, foldFrom, (from, to) => {
      if (from === foldFrom && to === foldTo) {
        yes = true;
        return false;
      }
    });
    return yes;
  }

  // Section line tints + top/bottom borders + section inlay header
  for (const sec of meta.sections) {
    if (sec.startLine1 < 1 || sec.startLine1 > doc.lines) continue;
    const firstLn = doc.line(sec.startLine1);
    const secFolded = sec.foldable && isRangeFolded(sec.foldFrom, sec.foldTo);
    decos.push(
      Decoration.widget({
        widget: new SectionInlayWidget(sec, meta.kv, secFolded, meta.dropped),
        side: -1,
      }).range(firstLn.from)
    );

    const endLn1 = Math.min(doc.lines, sec.endLine1);
    let prevThreadBucket = null;
    for (let ln1 = sec.startLine1; ln1 <= endLn1; ln1++) {
      const ln = doc.line(ln1);
      const clsParts = ["cm-sec-line", `reg-${sec.key}`];
      if (ln1 === sec.startLine1) clsParts.push("cm-sec-first");
      if (ln1 === endLn1) clsParts.push("cm-sec-last");
      if (ln.text.trim() === "") clsParts.push("cm-blank-line");
      const sub = meta.lineToSubBlock.get(ln1);
      if (sub) {
        clsParts.push("cm-sub-line");
        if (sub.slot) {
          clsParts.push(sub.slot.pin_zone === "top" ? "sub-pin-top" : sub.slot.pin_zone === "bottom" ? "sub-pin-bot" : "sub-blob");
        } else if (sub.threadItem) {
          const rk = sub.threadItem.is_summary ? "summary" : sub.threadItem.role || "msg";
          clsParts.push(`sub-${rk}`);
          if (sub.threadItem.protected_tail && !sub.threadItem.is_summary) clsParts.push("is-tail");
          if (sec.key === "4_thread" && sub.bucketLevel !== null && sub.bucketLevel !== undefined) {
            const bktLvl = Math.min(3, Math.max(0, Number(sub.bucketLevel)));
            clsParts.push(`bkt-b${bktLvl}`);
            if (ln1 === sub.startLine1) {
              if (prevThreadBucket !== null && bktLvl !== prevThreadBucket) {
                clsParts.push("cm-bucket-first");
              }
              prevThreadBucket = bktLvl;
            }
          }
        }
        if (ln1 === sub.startLine1) clsParts.push("cm-sub-first");
        if (ln1 === sub.endLine1) clsParts.push("cm-sub-last");
        if (sub.dupInfo) clsParts.push("cm-sub-dup");
      }
      if (meta.dupLineNums && meta.dupLineNums.has(ln1)) clsParts.push("cm-line-dup");
      decos.push(Decoration.line({ class: clsParts.join(" ") }).range(ln.from));
    }
  }

  // Sub-block inline inlays at the start of header lines
  for (const sub of meta.subBlocks) {
    if (sub.startLine1 < 1 || sub.startLine1 > doc.lines) continue;
    const ln = doc.line(sub.startLine1);
    const subFolded = sub.foldable && isRangeFolded(sub.foldFrom, sub.foldTo);
    decos.push(
      Decoration.widget({
        widget: new SubBlockInlayWidget(sub, subFolded),
        side: -1,
      }).range(ln.from)
    );
  }

  // Dynamic 1:1 KV cache boundary line, tier badge and character diff marks (no block widgets)
  const kv = meta.kv || { mode: "no_baseline" };
  const tier = kvTier(kv);
  if (kv.mode === "break" && doc.length > 0) {
    const col1 = Number(kv.break_col ?? 0) + 1;
    const pct = kv.hit_pct ?? 0;
    const src = baselineLabel(kv);
    const secName = kv.break_section || "?";
    const lnNum = kv.break_line || 1;
    const tokStats = `${fmtNum(kv.matched_tokens)}/${fmtNum(kv.total_tokens || kv.matched_tokens)} ток`;
    const prefix = tier === "good" ? `✓ KV ${pct}%` : tier === "warn" ? `⚡ KV ${pct}%` : `⚡ KV-BREAK ${pct}%`;
    const baseTitle = `${prefix} · ${fmtNum(kv.matched_chars)} зн (${tokStats}) · ${secName} L${lnNum}:C${col1} vs ${src}`;

    if (kv.break_at_end || meta.breakChar === null || meta.breakChar >= doc.length) {
      const endFolded = isPosFolded(editorState, doc.length);
      const targetLine = endFolded ? doc.lineAt(endFolded.from) : doc.line(doc.lines);
      decos.push(Decoration.line({ class: `cm-kv-break-line kv-tier-${tier}` }).range(targetLine.from));
      decos.push(
        Decoration.widget({
          widget: new KvRulerWidget(
            endFolded ? `${prefix} · внутри [b]` : `${prefix} · ${tokStats} · хвост`,
            tier,
            `${baseTitle} · хвост изменён/укорочен`,
            !!endFolded
          ),
          side: -1,
        }).range(targetLine.from)
      );
    } else {
      const bPos = Math.max(0, Math.min(doc.length, meta.breakChar));
      const bLine = doc.lineAt(bPos);
      const foldedCover = isPosFolded(editorState, bPos);
      if (foldedCover) {
        const coverLine = doc.lineAt(foldedCover.from);
        decos.push(Decoration.line({ class: `cm-kv-break-line kv-tier-${tier}` }).range(coverLine.from));
        decos.push(
          Decoration.widget({
            widget: new KvRulerWidget(`${prefix} · внутри [b]`, tier, `${baseTitle} · внутри свёрнутого блока`, true),
            side: -1,
          }).range(coverLine.from)
        );
      } else {
        decos.push(Decoration.line({ class: `cm-kv-break-line kv-tier-${tier}` }).range(bLine.from));
        if (bPos > bLine.from) {
          decos.push(Decoration.mark({ class: "tok-kv-match" }).range(bLine.from, bPos));
        }
        if (bPos < bLine.to) {
          decos.push(
            Decoration.mark({
              class: "tok-kv-diff",
              attributes: { title: `Расхождение 1-в-1 в позиции ${col1}` },
            }).range(bPos, bPos + 1)
          );
          if (bPos + 1 < bLine.to) {
            decos.push(Decoration.mark({ class: "tok-kv-after" }).range(bPos + 1, bLine.to));
          }
        } else {
          decos.push(
            Decoration.widget({
              widget: new KvBreakInlineCharWidget("Расхождение в переносе/хвосте строки"),
              side: 1,
            }).range(bLine.to)
          );
        }
        decos.push(
          Decoration.widget({
            widget: new KvRulerWidget(`${prefix} · ${tokStats} · C${col1}`, tier, baseTitle, false),
            side: -1,
          }).range(bLine.from)
        );
      }
    }
  } else if (kv.mode === "full_hit" && doc.length > 0) {
    const endFolded = isPosFolded(editorState, doc.length);
    const targetLine = endFolded ? doc.lineAt(endFolded.from) : doc.line(doc.lines);
    const tokStats = `${fmtNum(kv.matched_tokens)}/${fmtNum(kv.total_tokens || kv.matched_tokens)} ток`;
    decos.push(Decoration.line({ class: "cm-kv-full-line kv-tier-good" }).range(targetLine.from));
    decos.push(
      Decoration.widget({
        widget: new KvRulerWidget(
          `✓ KV 100% · ${tokStats}`,
          "good",
          `KV-HIT 100% · ${fmtNum(kv.matched_chars)} зн (${tokStats}) vs ${baselineLabel(kv)}`,
          false
        ),
        side: -1,
      }).range(targetLine.from)
    );
  }

  // Ghost blocks for hidden/deleted items from previous turn or manual actions
  const ghosts = meta.ghostBlocks || [];
  if (ghosts.length && doc.lines > 0) {
    const subByThreadId = new Map();
    for (const sub of meta.subBlocks || []) {
      if (sub.threadItem && sub.threadItem.id) {
        subByThreadId.set(String(sub.threadItem.id), sub);
      }
    }
    const sec4 = (meta.sections || []).find((s) => s.key === "4_thread");
    for (const g of ghosts) {
      const beforeSub = g.anchor_before_id ? subByThreadId.get(String(g.anchor_before_id)) : null;
      const afterSub = g.anchor_after_id ? subByThreadId.get(String(g.anchor_after_id)) : null;
      let pos = null;
      let side = 2;
      if (beforeSub && beforeSub.startLine1 >= 1 && beforeSub.startLine1 <= doc.lines) {
        pos = doc.line(beforeSub.startLine1).from;
        side = -2;
      } else if (afterSub && afterSub.endLine1 >= 1 && afterSub.endLine1 <= doc.lines) {
        pos = doc.line(afterSub.endLine1).to;
        side = 2;
      } else if (sec4 && sec4.endLine1 >= 1 && sec4.endLine1 <= doc.lines) {
        pos = doc.line(sec4.endLine1).to;
        side = 2;
      } else {
        pos = doc.line(doc.lines).to;
        side = 2;
      }
      if (pos === null || isPosFolded(editorState, pos)) continue;
      decos.push(Decoration.widget({ widget: new GhostBlockWidget(g), side, block: true }).range(pos));
    }
  }

  return Decoration.set(decos, true);
}

const frameMetaField = StateField.define({
  create() {
    return { meta: null, decos: Decoration.none };
  },
  update(val, tr) {
    let nextMeta = val.meta;
    let needsRebuild = tr.docChanged;
    for (const ef of tr.effects) {
      if (ef.is(setFrameMetaEffect)) {
        nextMeta = ef.value;
        needsRebuild = true;
      } else if (ef.is(foldEffect) || ef.is(unfoldEffect)) {
        needsRebuild = true;
      }
    }
    if (!needsRebuild) return val;
    return {
      meta: nextMeta,
      decos: buildStructuralDecorations(tr.state, nextMeta),
    };
  },
  provide: (f) => EditorView.decorations.from(f, (v) => v.decos),
});

/* ── Fast Viewport Syntax Highlighting Plugin (12.5px) ── */
function pushMark(decos, from, to, cls) {
  if (to > from) {
    decos.push(Decoration.mark({ class: cls }).range(from, to));
  }
}

function classifyZoneTag(tagText) {
  const inner = tagText.replace(/^<\/?\s*/, "").split(/[\s>/]/)[0].toLowerCase();
  if (inner === "working_board") return "tok-zone-tag tok-zone-board";
  if (inner === "context_pinned" || inner === "pinned_top" || inner === "pinned") return "tok-zone-tag tok-zone-pin";
  if (inner.includes("summar")) return "tok-zone-tag tok-zone-sum";
  if (inner === "context_ephemeral" || inner === "pin_bottom" || inner === "pinned_bottom") return "tok-zone-tag tok-zone-ephem";
  if (inner === "tool_activity" || inner === "tool" || inner === "tools") return "tok-zone-tag tok-zone-tool";
  if (inner.includes("memory") || inner.includes("assoc")) return "tok-zone-tag tok-zone-mem";
  return "tok-zone-tag tok-zone-sys";
}

function highlightLineTokens(line, decos) {
  const txt = line.text;
  const base = line.from;
  if (!txt) return;

  // Special whole-line patterns first
  const slotM = /^(### \[)(PIN_TOP|PIN_BOTTOM|BLOB):([^\s\]@]+)(.*?)(\])$/.exec(txt);
  if (slotM) {
    const zoneTag = slotM[2];
    const zoneCls = zoneTag === "PIN_TOP" ? "tok-slot-top" : zoneTag === "PIN_BOTTOM" ? "tok-slot-bot" : "tok-slot-blob";
    let p = 0;
    pushMark(decos, base, base + slotM[1].length, "tok-heading");
    p += slotM[1].length;
    pushMark(decos, base + p, base + p + zoneTag.length, `${zoneCls} tok-slot-pin tok-ref`);
    p += zoneTag.length + 1; // skip ':'
    pushMark(decos, base + p, base + p + slotM[3].length, `tok-slot-id ${zoneCls}`);
    p += slotM[3].length;
    const tailStr = slotM[4];
    const metaRe = /@\d{2}:\d{2}Z(?:\s+v\d+(?:\s+edited:[^\s\]]+)?)?|\(ttl=\d+\)/g;
    let last = 0;
    let mm;
    while ((mm = metaRe.exec(tailStr)) !== null) {
      if (mm.index > last) pushMark(decos, base + p + last, base + p + mm.index, "tok-muted");
      pushMark(decos, base + p + mm.index, base + p + mm.index + mm[0].length, "tok-meta");
      last = mm.index + mm[0].length;
    }
    if (last < tailStr.length) pushMark(decos, base + p + last, base + p + tailStr.length, "tok-muted");
    pushMark(decos, base + p + tailStr.length, line.to, "tok-heading");
    return;
  }

  if (/^---+$/.test(txt)) {
    pushMark(decos, base, line.to, "tok-divider");
    return;
  }

  if (/^<(?:omitted|unavailable|fallback):[^>]+>$/.test(txt)) {
    pushMark(decos, base, line.to, "tok-zone-tag tok-zone-sys");
    return;
  }

  if (/^#{1,6}\s/.test(txt)) {
    pushMark(decos, base, line.to, "tok-heading");
    return;
  }

  let bodyStart = 0;
  const roleM = /^(\[(user|assistant|system|summary|tool)\])/.exec(txt);
  if (roleM) {
    const roleKey = roleM[2];
    const roleCls = roleKey === "summary" ? "tok-role-summary" : `tok-role tok-role-${roleKey}`;
    pushMark(decos, base, base + roleM[1].length, roleCls);
    bodyStart = roleM[1].length;
  } else {
    const sumM = /^(\[Сводка B\d+\])/.exec(txt);
    if (sumM) {
      pushMark(decos, base, base + sumM[1].length, "tok-role-summary");
      bodyStart = sumM[1].length;
    } else {
      const bulM = /^(\s*(?:[-*•]|\d+\.)\s)/.exec(txt);
      if (bulM) {
        pushMark(decos, base, base + bulM[1].length, "tok-bullet");
        bodyStart = bulM[1].length;
      }
    }
  }

  const sub = txt.slice(bodyStart);
  const offset = base + bodyStart;

  // Inline regexes (non-overlapping priority order via matched spans)
  const taken = [];
  const addSpan = (s, e, cls) => {
    if (e <= s) return;
    for (const [ts, te] of taken) {
      if (s < te && e > ts) return;
    }
    taken.push([s, e]);
    pushMark(decos, offset + s, offset + e, cls);
  };

  let m;
  // 1. Ignored past tool call stub
  const ignRe = /итог этого прошлого вызова в истории не сохранён[^\n\]]*|\[?omitted_tool_result\]?/gi;
  while ((m = ignRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-ignored");

  // 2. Redaction / truncation / summary masks (before XML tags so <masked...> gets .tok-mask)
  const maskRe = /\[(?:SECRET|masked|MASKED|REDACTED|truncated|опущено|итог\b|свёрнутый вывод\b)[^\n\]]*\]|<masked[^\n>]*>/gi;
  while ((m = maskRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-mask");

  // 3. Semantic AI zone / XML tags
  const tagRe = /<\/?[a-zA-Z][a-zA-Z0-9_:-]*(?:\s+[^>\n]{0,120})?>/g;
  while ((m = tagRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, classifyZoneTag(m[0]));

  // 4. URLs, backtick links, file paths
  const urlRe = /https?:\/\/[^\s<>"'`)\]]+/g;
  while ((m = urlRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-link");

  const tickRe = /`[^`\n]{1,120}`/g;
  while ((m = tickRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-link");

  const pathRe = /(?:[a-zA-Z0-9_.-]+\/)+[a-zA-Z0-9_.-]+\.[a-zA-Z0-9]{1,8}/g;
  while ((m = pathRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-link");

  // 5. Semantic IDs & refs (PIN_TOP/PIN_BOTTOM, blob:..., slot:..., ADR-..., SAM-..., #123)
  const refRe = /\b(?:PIN_TOP|PIN_BOTTOM)\b|\b(?:blob|slot):[a-zA-Z0-9_.:-]+|\bADR-[A-Z0-9-]+\b|\bSAM-\d+\b|(?<![a-zA-Z0-9_])#\d{2,5}\b/g;
  while ((m = refRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-ref");

  // 6. UTC timestamps / revisions
  const metaRe = /@\d{2}:\d{2}Z(?:\s+v\d+(?:\s+edited:[^\s\]]+)?)?/g;
  while ((m = metaRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-meta");

  // 7. Double-quoted strings
  const strRe = /"[^"\n]{1,120}"/g;
  while ((m = strRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-str");

  // 8. Key prefixes (strict ASCII keys & explicit uppercase/caps labels only — no arbitrary Russian prose words)
  const keyEqRe = /(?:^|[\s(\[,])([a-zA-Z_][a-zA-Z0-9_.-]{1,28})(?==)/g;
  while ((m = keyEqRe.exec(sub)) !== null) {
    const kStart = m.index + m[0].length - m[1].length;
    addSpan(kStart, kStart + m[1].length, "tok-key");
  }
  const lineKeyRe = /^([a-zA-Z_][a-zA-Z0-9_.-]{1,24})(?=:\s)/g;
  while ((m = lineKeyRe.exec(sub)) !== null) {
    addSpan(m.index, m.index + m[1].length, "tok-key");
  }
  const capsLabelRe = /(?:^|\s)(ВАЖНО|ИТОГО|ПРИМЕЧАНИЕ|TODO|FIXME|NOTE|WARNING|ERROR|INFO)(?=:)/g;
  while ((m = capsLabelRe.exec(sub)) !== null) {
    const cStart = m.index + m[0].length - m[1].length;
    addSpan(cStart, cStart + m[1].length, "tok-key");
  }

  // 9. Numbers / percentages
  const numRe = /\b\d+(?:[.,]\d+)?%?\b/g;
  while ((m = numRe.exec(sub)) !== null) addSpan(m.index, m.index + m[0].length, "tok-num");
}

// Compute syntax decorations cleanly via EditorView.decorations.of(view => ...) using viewport ranges!
const syntaxHighlightExtension = EditorView.decorations.of((view) => {
  const decos = [];
  const seenLines = new Set();
  for (const { from, to } of view.visibleRanges) {
    let pos = from;
    while (pos <= to) {
      const line = view.state.doc.lineAt(pos);
      if (!seenLines.has(line.number)) {
        seenLines.add(line.number);
        highlightLineTokens(line, decos);
      }
      if (line.to >= to) break;
      pos = line.to + 1;
    }
  }
  return Decoration.set(decos, true);
});

/* ── Custom KV Gutter ── */
class KvGutterMarker extends GutterMarker {
  constructor(kind) {
    super();
    this.kind = kind;
  }

  eq(other) {
    return other instanceof KvGutterMarker && other.kind === this.kind;
  }

  toDOM() {
    return el("span", { class: `cm-kv-bar kv-${this.kind}` });
  }
}

const KV_MARKERS = {
  hit: new KvGutterMarker("hit"),
  miss: new KvGutterMarker("miss"),
  "break-good": new KvGutterMarker("break-good"),
  "break-warn": new KvGutterMarker("break-warn"),
  "break-bad": new KvGutterMarker("break-bad"),
  none: new KvGutterMarker("none"),
};

function getLineKvState(meta, lineNum1) {
  if (!meta || !meta.kv) return "none";
  const kv = meta.kv;
  if (kv.mode === "no_baseline") return "none";
  if (kv.mode === "full_hit") return "hit";
  if (kv.mode !== "break") return "none";
  if (kv.break_at_end) return "hit";
  if (meta.breakLine1 === null) return "none";
  if (lineNum1 < meta.breakLine1) return "hit";
  if (lineNum1 === meta.breakLine1) return `break-${kvTier(kv)}`;
  return "miss";
}

const kvGutterExtension = gutter({
  class: "cm-kv-gutter",
  lineMarker(view, line) {
    const fVal = view.state.field(frameMetaField, false);
    const meta = fVal ? fVal.meta : null;
    const lineNum1 = view.state.doc.lineAt(line.from).number;
    const st = getLineKvState(meta, lineNum1);
    return KV_MARKERS[st] || KV_MARKERS.none;
  },
  initialSpacer() {
    return KV_MARKERS.none;
  },
});

/* ── Fold Service & Fold Persistence ── */
const contextFoldService = foldService.of((editorState, lineStart) => {
  const fVal = editorState.field(frameMetaField, false);
  const meta = fVal ? fVal.meta : null;
  if (!meta) return null;
  const lineNum1 = editorState.doc.lineAt(lineStart).number;
  const entry = meta.foldByStartLine.get(lineNum1);
  if (!entry || entry.foldTo <= entry.foldFrom) return null;
  return { from: entry.foldFrom, to: entry.foldTo };
});

function syncFoldedBlocksFromEditor(editorState, meta) {
  if (!meta || state.isSyncingFolds) return;
  const folds = foldedRanges(editorState);
  const activeRanges = new Set();
  folds.between(0, editorState.doc.length, (from, to) => {
    activeRanges.add(`${from}:${to}`);
  });
  for (const blk of meta.foldBlocks) {
    if (activeRanges.has(`${blk.foldFrom}:${blk.foldTo}`)) {
      state.foldedBlocks.add(blk.blockId);
    } else {
      state.foldedBlocks.delete(blk.blockId);
    }
  }
}

function applySavedFoldsToEditor() {
  if (!editorView || !state.meta) return;
  state.isSyncingFolds = true;
  try {
    const currentFolds = [];
    foldedRanges(editorView.state).between(0, editorView.state.doc.length, (from, to) => {
      currentFolds.push({ from, to });
    });
    const unfoldEffects = currentFolds.map((r) => unfoldEffect.of(r));

    const foldEffects = [];
    const seenFrom = new Set();
    for (const blk of state.meta.foldBlocks) {
      if (state.foldedBlocks.has(blk.blockId) && !seenFrom.has(blk.foldFrom)) {
        seenFrom.add(blk.foldFrom);
        foldEffects.push(foldEffect.of({ from: blk.foldFrom, to: blk.foldTo }));
      }
    }
    const allEffects = [...unfoldEffects, ...foldEffects];
    if (allEffects.length) {
      editorView.dispatch({ effects: allEffects });
      editorView.requestMeasure();
    }
  } finally {
    state.isSyncingFolds = false;
  }
}

function toggleFoldById(blockId) {
  if (!editorView || !state.meta || !blockId) return;
  const blk = state.meta.foldBlockById.get(blockId);
  if (!blk) return;

  const folds = foldedRanges(editorView.state);
  let existing = null;
  folds.between(blk.foldFrom, blk.foldTo, (from, to) => {
    if (from === blk.foldFrom && to === blk.foldTo) {
      existing = { from, to };
      return false;
    }
  });

  if (existing) {
    state.foldedBlocks.delete(blockId);
    editorView.dispatch({ effects: unfoldEffect.of(existing) });
  } else {
    state.foldedBlocks.add(blockId);
    editorView.dispatch({ effects: foldEffect.of({ from: blk.foldFrom, to: blk.foldTo }) });
  }
  editorView.requestMeasure();
  focusEditor();
}

function toggleFoldAtCaret() {
  if (!editorView || !state.meta) return false;
  const head = editorView.state.selection.main.head;
  const line = editorView.state.doc.lineAt(head);
  const folds = foldedRanges(editorView.state);

  // Check if current line is folded (at its foldFrom) or inside a folded range
  let foldedHere = null;
  folds.between(line.from, line.to, (from, to) => {
    foldedHere = { from, to };
    return false;
  });
  if (foldedHere) {
    editorView.dispatch({ effects: unfoldEffect.of(foldedHere) });
    syncFoldedBlocksFromEditor(editorView.state, state.meta);
    editorView.requestMeasure();
    return true;
  }

  // Prefer sub-block if cursor is on its header or inside it, otherwise section
  const sub = state.meta.lineToSubBlock.get(line.number);
  if (sub && sub.foldable && (line.number === sub.startLine1 || !state.meta.lineToSection.get(line.number)?.foldable)) {
    toggleFoldById(sub.blockId);
    return true;
  }
  const sec = state.meta.lineToSection.get(line.number);
  if (sub && sub.foldable) {
    toggleFoldById(sub.blockId);
    return true;
  }
  if (sec && sec.foldable) {
    toggleFoldById(sec.blockId);
    return true;
  }
  return false;
}

function toggleFoldAllSections() {
  if (!editorView || !state.meta) return;
  const sections = state.meta.sections.filter((s) => s.foldable);
  if (!sections.length) return;
  const folds = foldedRanges(editorView.state);
  let hasAnyFold = false;
  folds.between(0, editorView.state.doc.length, () => {
    hasAnyFold = true;
    return false;
  });

  if (hasAnyFold) {
    unfoldAll(editorView);
    state.foldedBlocks.clear();
  } else {
    foldAll(editorView);
    syncFoldedBlocksFromEditor(editorView.state, state.meta);
  }
  editorView.requestMeasure();
  focusEditor();
}

function jumpToSectionStep(dir) {
  if (!editorView || !state.meta || !state.meta.sections.length) return;
  const head = editorView.state.selection.main.head;
  const curLine1 = editorView.state.doc.lineAt(head).number;
  const secs = state.meta.sections;
  let target = null;
  if (dir > 0) {
    target = secs.find((s) => s.startLine1 > curLine1) || null;
  } else {
    for (let i = secs.length - 1; i >= 0; i--) {
      if (secs[i].startLine1 < curLine1) {
        target = secs[i];
        break;
      }
    }
  }
  if (!target) return;
  const pos = editorView.state.doc.line(target.startLine1).from;
  editorView.dispatch({
    selection: { anchor: pos },
    effects: EditorView.scrollIntoView(pos, { y: "start", yMargin: 28 }),
  });
  focusEditor();
}

function unfoldContainingPos(pos) {
  if (!editorView || !state.meta) return;
  const folds = foldedRanges(editorView.state);
  const toUnfold = [];
  folds.between(0, editorView.state.doc.length, (from, to) => {
    if (pos >= from && pos <= to) {
      toUnfold.push({ from, to });
    }
  });
  if (toUnfold.length) {
    editorView.dispatch({ effects: toUnfold.map((r) => unfoldEffect.of(r)) });
    syncFoldedBlocksFromEditor(editorView.state, state.meta);
  }
}

function jumpToKvBreak() {
  if (state.compareOpen) setCompareOpen(false);
  if (!editorView || !state.meta) return;
  const kv = state.meta.kv || {};
  if (kv.mode === "break") {
    const pos = Math.max(0, Math.min(editorView.state.doc.length, state.meta.breakChar ?? editorView.state.doc.length));
    unfoldContainingPos(pos);
    editorView.dispatch({
      selection: { anchor: pos },
      effects: EditorView.scrollIntoView(pos, { y: "center" }),
    });
    focusEditor();
    return;
  }
  if (kv.mode === "full_hit") {
    const pos = editorView.state.doc.length;
    editorView.dispatch({
      selection: { anchor: pos },
      effects: EditorView.scrollIntoView(pos, { y: "center" }),
    });
    toast("KV-HIT 100% — весь префикс совпадает с базой");
    focusEditor();
    return;
  }
  toast("Точка KV-BREAK не найдена (нет базового снимка)", "warn");
}

function jumpToSlot(slotId) {
  if (!slotId || !editorView || !state.meta) return;
  if (state.compareOpen) setCompareOpen(false);
  const sub = state.meta.subBlocks.find((b) => b.slot && b.slot.id === slotId);
  if (!sub) {
    toast(`Слот ${slotId} не найден в тексте кадра`, "warn");
    return;
  }
  unfoldContainingPos(sub.from);
  editorView.dispatch({
    selection: { anchor: sub.from },
    effects: EditorView.scrollIntoView(sub.from, { y: "center" }),
  });
  if (window.innerWidth <= 900) setDrawerOpen(false);
  focusEditor();
}

function getContextAtCaret() {
  if (!editorView || !state.meta) return null;
  const doc = editorView.state.doc;
  const head = Math.max(0, Math.min(doc.length, editorView.state.selection.main.head));
  const line = doc.lineAt(head);
  const sec = state.meta.lineToSection.get(line.number) || null;
  const sub = state.meta.lineToSubBlock.get(line.number) || null;
  const isBreakLine = state.meta.kv && state.meta.kv.mode === "break" && state.meta.breakLine1 === line.number;
  return {
    head,
    line,
    totalLines: doc.lines,
    col: head - line.from + 1,
    sectionKey: sec ? sec.key : "",
    section: sec,
    subBlock: sub,
    blockId: sub ? sub.blockId : sec ? sec.blockId : "",
    subBlockId: sub ? sub.blockId : "",
    slot: sub ? sub.slot : null,
    threadItem: sub ? sub.threadItem : null,
    bucketLevel: sub ? sub.bucketLevel : null,
    breakCol: isBreakLine ? state.meta.breakCol : null,
  };
}

function moveCaretLines(deltaLines) {
  if (!editorView) return;
  const doc = editorView.state.doc;
  const head = editorView.state.selection.main.head;
  const curLine = doc.lineAt(head);
  const col = head - curLine.from;
  const nextNum = Math.max(1, Math.min(doc.lines, curLine.number + deltaLines));
  const nextLine = doc.line(nextNum);
  const nextPos = Math.min(nextLine.to, nextLine.from + col);
  editorView.dispatch({
    selection: { anchor: nextPos },
    effects: EditorView.scrollIntoView(nextPos, { y: "nearest" }),
  });
}

/* ── Editor initialization & sync ── */
function createContextEditor(host) {
  const customKeymap = keymap.of([
    {
      key: "/",
      run: (view) => {
        openSearchPanel(view);
        return true;
      },
    },
    {
      key: "Space",
      run: () => toggleFoldAtCaret(),
    },
    {
      key: "Enter",
      run: () => toggleFoldAtCaret(),
    },
    {
      key: "j",
      run: () => {
        moveCaretLines(1);
        return true;
      },
    },
    {
      key: "k",
      run: () => {
        moveCaretLines(-1);
        return true;
      },
    },
  ]);

  const extensions = [
    EditorState.readOnly.of(true),
    EditorView.contentAttributes.of({ draggable: "false" }),
    EditorView.domEventHandlers({
      dragstart(ev) {
        ev.preventDefault();
        return true;
      },
      mousedown(ev, view) {
        if (ev.button !== 0 || ev.detail !== 1 || ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return false;
        const sel = view.state.selection.main;
        if (sel.empty) return false;
        const pos = view.posAtCoords({ x: ev.clientX, y: ev.clientY });
        if (pos !== null && pos >= sel.from && pos <= sel.to) {
          view.dispatch({ selection: { anchor: pos } });
        }
        return false;
      },
    }),
    EditorView.lineWrapping,
    drawSelection(),
    highlightActiveLine(),
    highlightActiveLineGutter(),
    kvGutterExtension,
    lineNumbers(),
    foldGutter({
      markerDOM(open) {
        return el("span", { class: "cm-fold-icon", title: open ? "Свернуть (Space)" : "Развернуть (Space)" }, open ? "▾" : "▸");
      },
    }),
    codeFolding({
      placeholderDOM(view, onclick, range) {
        let label = "… (свёрнуто)";
        if (range && range.from !== undefined && range.to !== undefined) {
          const fromLn = view.state.doc.lineAt(range.from).number;
          const toLn = view.state.doc.lineAt(range.to).number;
          const cnt = Math.max(1, toLn - fromLn);
          label = `… (${cnt} стр, свёрнуто)`;
        }
        const span = el(
          "span",
          {
            class: "cm-foldPlaceholder",
            title: "Развернуть (Space)",
            role: "button",
            tabindex: "-1",
          },
          label
        );
        span.addEventListener("click", onclick);
        return span;
      },
    }),
    contextFoldService,
    frameMetaField,
    syntaxHighlightExtension,
    search({ top: true }),
    highlightSelectionMatches(),
    customKeymap,
    keymap.of([...searchKeymap, ...defaultKeymap]),
    EditorView.updateListener.of((update) => {
      if (update.transactions.some((tr) => tr.effects.some((ef) => ef.is(foldEffect) || ef.is(unfoldEffect)))) {
        syncFoldedBlocksFromEditor(update.state, state.meta);
      }
      if (update.selectionSet || update.docChanged) {
        renderCaretBar();
      }
    }),
  ];

  editorView = new EditorView({
    state: EditorState.create({ doc: "", extensions }),
    parent: host,
  });
}

function updateContextEditor() {
  if (!editorView || !state.meta) return;
  const meta = state.meta;
  const curDoc = editorView.state.doc.toString();

  if (curDoc === meta.docText) {
    editorView.dispatch({ effects: setFrameMetaEffect.of(meta) });
    if (!state.hasRenderedOnce && meta.docText) {
      state.hasRenderedOnce = true;
      applySavedFoldsToEditor();
    }
    editorView.requestMeasure();
    renderCaretBar();
    return;
  }

  // Capture existing user folds before replacing document text
  if (state.hasRenderedOnce) {
    const prevField = editorView.state.field(frameMetaField, false);
    if (prevField && prevField.meta) {
      syncFoldedBlocksFromEditor(editorView.state, prevField.meta);
    }
  }

  const prevSel = editorView.state.selection.main;
  const anchor = Math.max(0, Math.min(meta.docText.length, prevSel.anchor));
  const head = Math.max(0, Math.min(meta.docText.length, prevSel.head));

  state.isSyncingFolds = true;
  try {
    editorView.dispatch({
      changes: { from: 0, to: curDoc.length, insert: meta.docText },
      selection: { anchor, head },
      effects: setFrameMetaEffect.of(meta),
    });
  } finally {
    state.isSyncingFolds = false;
  }

  state.hasRenderedOnce = true;
  applySavedFoldsToEditor();
  editorView.requestMeasure();
  renderCaretBar();
}

/* ── Sessions & Data Loading ── */
async function loadSessions() {
  try {
    const data = await apiJson("/sam/context/sessions");
    state.sessions = data.sessions || [];
    renderSessionSelect();
  } catch (err) {
    toast(`Не удалось загрузить сессии: ${err.message}`, "error");
  }
}

function renderSessionSelect() {
  const sel = $("session-select");
  if (!sel) return;
  sel.textContent = "";
  const ids = new Set(state.sessions.map((s) => s.id));
  if (!ids.has(state.session)) {
    state.sessions.unshift({ id: state.session, count: 0 });
  }
  for (const s of state.sessions) {
    const msgCnt = s.count ?? s.message_count ?? 0;
    const cnt = msgCnt ? ` (${msgCnt})` : "";
    const opt = el("option", { value: s.id }, `${s.id}${cnt}`);
    if (s.id === state.session) opt.selected = true;
    sel.append(opt);
  }
}

async function loadFrame(silent) {
  try {
    const data = await apiJson(`/sam/context/frame?session=${encodeURIComponent(state.session)}`);
    applyFramePayload(data);
  } catch (err) {
    if (!silent) toast(`Ошибка загрузки кадра: ${err.message}`, "error");
  }
}

function applyFramePayload(data) {
  state.payload = data;
  state.meta = buildFrameMeta(data);

  // Auto-collapse very large (>300 lines) sections only the very first time they appear in this session view
  if (!state.hasRenderedOnce) {
    for (const sec of state.meta.sections) {
      if (AUTO_COLLAPSE_KEYS.has(sec.key) || sec.lineCount > 300) {
        state.foldedBlocks.add(sec.blockId);
      }
    }
  }

  renderToolbar();
  updateContextEditor();
  renderDrawer();
  renderCompareSelect();
  if (state.compareOpen && state.compareSeq === null) {
    loadAndRenderCompare(null, true);
  }
  loadSessions();
}

function connectWs() {
  if (state.ws) {
    try {
      state.ws.close();
    } catch (_) {}
    state.ws = null;
  }
  clearTimeout(state.reconnectTimer);
  setWsBadge("connecting", "WS…");
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/context?session=${encodeURIComponent(state.session)}`);
  state.ws = ws;

  ws.onopen = () => {
    setWsBadge("open", "WS живой");
    if (window.SAMShell) window.SAMShell.setStatus(`сессия: ${state.session}`);
  };
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "context_frame" && msg.frame) {
        applyFramePayload(msg);
      }
    } catch (_) {}
  };
  ws.onerror = () => {
    setWsBadge("error", "WS сбой");
  };
  ws.onclose = () => {
    if (state.ws === ws) {
      setWsBadge("connecting", "WS повтор");
      state.reconnectTimer = setTimeout(connectWs, 2200);
    }
  };
}

function switchSession(sid, opts = {}) {
  const clean = (sid || "default").trim() || "default";
  state.session = clean;
  const sel = $("session-select");
  if (sel && sel.value !== clean) sel.value = clean;
  state.selectedDiffSeq = null;
  state.selectedDiff = null;
  state.compareSeq = null;
  state.compareData = null;
  state.hasRenderedOnce = false;
  state.foldedBlocks = new Set(Array.from(AUTO_COLLAPSE_KEYS, (k) => `sec:${k}`));
  syncUrl(opts.pushHistory !== false);
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify({ type: "subscribe", session: clean }));
  } else {
    connectWs();
  }
  loadFrame(false);
  if (state.compareOpen) loadAndRenderCompare(null, false);
}

/* ── Toolbar & Caret Action Bar ── */
function renderToolbar() {
  const p = state.payload;
  if (!p) return;
  const frame = p.frame || {};
  const totals = frame.totals || {};
  const kv = frame.kv_diff || {};

  const restoredBadge = $("restored-badge");
  restoredBadge.hidden = !p.restored_from_snapshot;
  if (kv.mode === "no_baseline") {
    restoredBadge.textContent = "без базы";
    restoredBadge.title = "Сохранённого базового кадра для KV-сравнения ещё нет";
  } else {
    restoredBadge.textContent = "снимок";
    restoredBadge.title = "Контекст восстановлен из SQLite-снимка прошлого запуска";
  }

  const kvBadge = $("kv-status-badge");
  const tier = kvTier(kv);
  kvBadge.className = "ctx-pill ctx-pill-mono";
  if (kv.mode === "full_hit") {
    kvBadge.textContent = `KV 100% · ${fmtNum(kv.matched_chars)} зн`;
    kvBadge.classList.add("ctx-pill-good");
  } else if (kv.mode === "break") {
    kvBadge.textContent = `KV ${kv.hit_pct ?? 0}% · L${kv.break_line || 1}`;
    kvBadge.classList.add(tier === "good" ? "ctx-pill-good" : tier === "warn" ? "ctx-pill-amber" : "ctx-pill-alarm");
  } else {
    kvBadge.textContent = "KV: нет базы";
    kvBadge.title = totals.prefix_hash ? `Префикс ${totals.prefix_hash} (нет базового кадра для KV-сравнения)` : "";
  }

  const totalTok = totals.total_tokens || 0;
  const limitTok = totals.window_limit_tokens || 32000;
  const usedPct = Math.min(100, Number(totals.used_pct || 0));
  $("tokens-text").textContent = `${fmtNum(totalTok)} / ${fmtNum(limitTok)} ток (${usedPct}%)`;

  const prefixBtn = $("btn-prefix-refresh");
  if (prefixBtn) {
    const pf = frame.prefix_freeze || {};
    prefixBtn.hidden = !pf.stale;
    if (pf.stale) {
      prefixBtn.title = `Префикс ${pf.frozen_hash || "?"} заморожен; ожидает обновление ${pf.live_hash || "?"} (окно KV <= ${pf.threshold_pct ?? 50}% или клик)`;
    }
  }

  const fill = $("tokens-fill");
  fill.style.width = `${usedPct}%`;
  fill.setAttribute("data-level", usedPct >= 85 ? "hot" : usedPct >= 65 ? "warn" : "ok");
  if (window.SAMShell) window.SAMShell.setStatus(`сессия: ${p.session_id} · ${fmtNum(totalTok)} ток`);
}

function renderCaretBar() {
  const loc = $("caret-loc");
  const acts = $("caret-actions");
  if (!loc || !acts) return;

  const ctx = getContextAtCaret();
  if (!ctx || !state.meta || !state.meta.docText) {
    loc.textContent = "Стр 0/0 · пусто";
    acts.textContent = "";
    return;
  }

  const parts = [`Стр ${ctx.line.number}/${ctx.totalLines}:${ctx.col}`];
  if (ctx.sectionKey) parts.push(ctx.sectionKey);
  if (ctx.slot) {
    parts.push(`слот:${ctx.slot.id}`);
    const mk = slotMarkerText(ctx.slot);
    if (mk) parts.push(mk);
  } else if (ctx.threadItem) {
    parts.push(`${ctx.threadItem.role || "msg"}:${String(ctx.threadItem.id).slice(0, 10)}`);
    if (ctx.bucketLevel !== null && ctx.bucketLevel !== undefined) parts.push(`B${ctx.bucketLevel}`);
    if (ctx.threadItem.protected_tail) parts.push("Last N");
  }
  if (ctx.breakCol !== null && ctx.breakCol !== undefined) {
    parts.push(`KV-BREAK стлб:${ctx.breakCol + 1}`);
  }
  loc.textContent = parts.join(" · ");

  acts.textContent = "";
  const targetFoldId =
    (ctx.subBlock && ctx.subBlock.foldable && ctx.subBlock.blockId) ||
    (ctx.section && ctx.section.foldable && ctx.section.blockId) ||
    "";
  if (targetFoldId) {
    acts.append(
      mkBtn(
        {
          class: "ctx-btn ctx-btn-xs",
          onClick: () => toggleFoldById(targetFoldId),
        },
        "📂",
        "Свернуть",
        "Space"
      )
    );
  }

  if (ctx.slot) {
    const sl = ctx.slot;
    acts.append(
      ...[
        mkBtn({ class: "ctx-btn ctx-btn-xs", onClick: () => openSlotModal(sl) }, "✏️", "Править", "m"),
        sl.pin_zone !== "top"
          ? mkBtn(
              {
                class: "ctx-btn ctx-btn-xs ctx-btn-ice",
                onClick: () =>
                  requestConfirm(
                    `Закрепить слот ${sl.id} в PIN_TOP (сбросит KV-кэш префикса)?`,
                    () => runBoardAction("pin_top", { session_id: state.session, slot_id: sl.id }, true)
                  ),
              },
              "📌",
              "PIN_TOP",
              "t"
            )
          : null,
        sl.pin_zone !== "bottom"
          ? mkBtn(
              {
                class: "ctx-btn ctx-btn-xs",
                onClick: () =>
                  requestConfirm(
                    `Закрепить слот ${sl.id} в PIN_BOTTOM (ttl=3)?`,
                    () => runBoardAction("pin_bottom", { session_id: state.session, slot_id: sl.id, ttl_turns: 3 })
                  ),
              },
              "📍",
              "PIN_BOTTOM",
              "p"
            )
          : null,
        sl.pinned
          ? mkBtn(
              {
                class: "ctx-btn ctx-btn-xs ctx-btn-amber",
                onClick: () =>
                  requestConfirm(
                    `Открепить ${sl.id} и перенести в голову blobs?`,
                    () => runBoardAction("unpin", { session_id: state.session, slot_id: sl.id }, sl.pin_zone === "top")
                  ),
              },
              "🔓",
              "Открепить",
              "u"
            )
          : null,
        mkBtn(
          {
            class: "ctx-btn ctx-btn-xs ctx-btn-alarm",
            onClick: () =>
              requestConfirm(
                `Удалить слот ${sl.id} из WorkingBoard?`,
                () => runBoardAction("drop", { session_id: state.session, slot_id: sl.id }, sl.pin_zone === "top")
              ),
          },
          "🗑️",
          "Удалить",
          "d"
        ),
      ].filter(Boolean)
    );
  } else if (ctx.threadItem) {
    const it = ctx.threadItem;
    acts.append(
      ...[
        it.is_summary ? mkBtn({ class: "ctx-btn ctx-btn-xs ctx-btn-ice", onClick: () => openSummaryModal(it) }, "✏️", "Править", "m") : null,
        mkBtn({ class: "ctx-btn ctx-btn-xs", onClick: () => openExtractModal(it) }, "📋", "В доску", "x"),
        mkBtn(
          {
            class: "ctx-btn ctx-btn-xs ctx-btn-amber",
            onClick: () =>
              requestConfirm(
                `Скрыть (ignore) сообщение ${String(it.id).slice(0, 12)}?`,
                () => runThreadAction("ignore", { session_id: state.session, ids: [it.id], reason: "manual_inspector" })
              ),
          },
          "🙈",
          "Скрыть",
          "i"
        ),
        mkBtn(
          {
            class: "ctx-btn ctx-btn-xs ctx-btn-alarm",
            onClick: () =>
              requestConfirm(
                `Удалить сообщение ${String(it.id).slice(0, 12)} из треда?`,
                () => runThreadAction("delete_ids", { session_id: state.session, ids: [it.id] })
              ),
          },
          "🗑️",
          "Удалить",
          "d"
        ),
      ].filter(Boolean)
    );
  }

  if (ctx.sectionKey || ctx.slot || ctx.threadItem) {
    acts.append(
      mkBtn(
        {
          class: "ctx-btn ctx-btn-xs",
          title: "Открыть чистый текстовый срез (/sam/context/text) (r)",
          onClick: () => openRawSliceModal(ctx),
        },
        "📄",
        "Чистый текст",
        "r"
      )
    );
  }
  acts.append(
    mkBtn({ class: "ctx-btn ctx-btn-xs ctx-btn-amber", onClick: jumpToKvBreak }, "⚡", "KV-BREAK", "b"),
    mkBtn({ class: "ctx-btn ctx-btn-xs", onClick: toggleFoldAllSections }, "↕️", "Все секции", "z")
  );
}

/* ── Confirmation Bar ── */
function requestConfirm(message, onConfirm) {
  state.pendingConfirm = { message, onConfirm };
  $("ctx-confirm-text").textContent = `⚠ ${message}`;
  $("ctx-kbd-hint").hidden = true;
  $("ctx-confirm-bar").hidden = false;
  $("btn-confirm-yes").focus();
}

function clearConfirm(restoreFocus) {
  state.pendingConfirm = null;
  $("ctx-confirm-bar").hidden = true;
  $("ctx-kbd-hint").hidden = false;
  if (restoreFocus) focusEditor();
}

async function acceptConfirm() {
  if (!state.pendingConfirm) return;
  const fn = state.pendingConfirm.onConfirm;
  clearConfirm(true);
  await fn();
}

/* ── Before/After MergeView Compare Mode ── */
function destroyCompareInstance() {
  if (state.compareInstance) {
    try {
      state.compareInstance.destroy();
    } catch (_) {}
    state.compareInstance = null;
  }
  const host = $("ctx-compare-host");
  if (host) host.textContent = "";
}

function renderCompareSelect() {
  const sel = $("compare-select");
  if (!sel) return;
  const trail = (state.payload && state.payload.trail) || {};
  const steps = trail.steps || [];
  sel.textContent = "";

  const liveOpt = el("option", { value: "live" }, "Live кадр vs базовый снимок");
  if (state.compareSeq === null) liveOpt.selected = true;
  sel.append(liveOpt);

  for (const s of steps) {
    const sum = s.summary ? ` — ${s.summary.slice(0, 36)}` : "";
    const opt = el("option", { value: String(s.seq) }, `#${s.seq} · ${s.actor} · ${s.action}${sum}`);
    if (Number(state.compareSeq) === Number(s.seq)) opt.selected = true;
    sel.append(opt);
  }
}

function formatCompareStats(chunks, beforeText, afterText) {
  if (!chunks || !chunks.length) {
    return "Без отличий (100% совпадение)";
  }
  let addedLines = 0;
  let removedLines = 0;
  for (const c of chunks) {
    const aSlice = beforeText.slice(c.fromA, c.toA);
    const bSlice = afterText.slice(c.fromB, c.toB);
    if (aSlice.length) removedLines += aSlice.split("\n").filter((x, idx, arr) => idx < arr.length - 1 || x !== "").length || 1;
    if (bSlice.length) addedLines += bSlice.split("\n").filter((x, idx, arr) => idx < arr.length - 1 || x !== "").length || 1;
  }
  return `${chunks.length} изм. · +${addedLines} -${removedLines} стр`;
}

function renderCompareView() {
  const host = $("ctx-compare-host");
  const statsEl = $("compare-stats");
  if (!host) return;
  destroyCompareInstance();

  const data = state.compareData;
  if (!data) {
    if (statsEl) statsEl.textContent = "Загрузка…";
    return;
  }

  const beforeText = data.before_text || "";
  const afterText = data.after_text || "";
  const collapse = Boolean($("compare-collapse") && $("compare-collapse").checked);
  const collapseCfg = collapse ? { margin: 3, minSize: 4 } : undefined;
  const sideBySide = window.innerWidth >= 860;

  const labelsBar = el("div", { class: `ctx-compare-labels ${sideBySide ? "side" : "unified"}` });
  labelsBar.append(
    el("span", { class: "ctx-compare-label before" }, `− До: ${data.before_label || "база"}`),
    el("span", { class: "ctx-compare-label after" }, `+ После: ${data.after_label || "кадр"}`)
  );
  host.append(labelsBar);

  const sharedExts = [
    EditorState.readOnly.of(true),
    EditorView.contentAttributes.of({ draggable: "false" }),
    EditorView.domEventHandlers({
      dragstart(ev) {
        ev.preventDefault();
        return true;
      },
      mousedown(ev, view) {
        if (ev.button !== 0 || ev.detail !== 1 || ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return false;
        const sel = view.state.selection.main;
        if (sel.empty) return false;
        const pos = view.posAtCoords({ x: ev.clientX, y: ev.clientY });
        if (pos !== null && pos >= sel.from && pos <= sel.to) {
          view.dispatch({ selection: { anchor: pos } });
        }
        return false;
      },
    }),
    EditorView.lineWrapping,
    lineNumbers(),
    syntaxHighlightExtension,
    search({ top: true }),
    highlightSelectionMatches(),
    keymap.of([...searchKeymap, ...defaultKeymap]),
  ];

  let chunks = [];
  if (sideBySide) {
    const mv = new MergeView({
      a: { doc: beforeText, extensions: sharedExts },
      b: { doc: afterText, extensions: sharedExts },
      parent: host,
      gutter: true,
      highlightChanges: true,
      collapseUnchanged: collapseCfg,
    });
    state.compareInstance = mv;
    chunks = (getChunks(mv.b.state) && getChunks(mv.b.state).chunks) || mv.chunks || [];
  } else {
    const uv = new EditorView({
      state: EditorState.create({
        doc: afterText,
        extensions: [
          ...sharedExts,
          unifiedMergeView({
            original: beforeText,
            gutter: true,
            highlightChanges: true,
            mergeControls: false,
            collapseUnchanged: collapseCfg,
          }),
        ],
      }),
      parent: host,
    });
    state.compareInstance = uv;
    const ch = getChunks(uv.state);
    chunks = (ch && ch.chunks) || [];
  }

  if (statsEl) {
    statsEl.textContent = formatCompareStats(chunks, beforeText, afterText);
  }
}

async function loadAndRenderCompare(seq, silent) {
  state.compareSeq = seq !== undefined && seq !== null && Number(seq) > 0 ? Number(seq) : null;
  renderCompareSelect();
  const qs = new URLSearchParams({ session: state.session });
  if (state.compareSeq !== null) qs.set("seq", String(state.compareSeq));
  try {
    state.compareData = await apiJson(`/sam/context/compare?${qs.toString()}`);
    if (state.compareOpen) renderCompareView();
  } catch (err) {
    if (!silent) toast(`Ошибка сравнения До/После: ${err.message}`, "error");
  }
}

function setCompareOpen(open, seq) {
  state.compareOpen = Boolean(open);
  const docWrap = $("ctx-doc-wrap");
  const cmpWrap = $("ctx-compare-wrap");
  const cmpBtn = $("btn-compare");
  if (docWrap) docWrap.hidden = state.compareOpen;
  if (cmpWrap) cmpWrap.hidden = !state.compareOpen;
  if (cmpBtn) {
    cmpBtn.setAttribute("aria-pressed", state.compareOpen ? "true" : "false");
    cmpBtn.classList.toggle("ctx-btn-ice", state.compareOpen);
  }

  if (state.compareOpen) {
    if (window.innerWidth <= 900 && isDrawerOpen()) setDrawerOpen(false);
    const targetSeq = seq !== undefined ? seq : state.compareSeq;
    loadAndRenderCompare(targetSeq, false);
    requestAnimationFrame(() => {
      const sel = $("compare-select");
      if (sel) sel.focus();
    });
  } else {
    destroyCompareInstance();
    focusEditor();
  }
}

/* ── Side Inspector Panel (SAMShell sidebar or fallback) ── */
function isNativePanelOpen() {
  return document.body.classList.contains("nav-open") || document.body.classList.contains("wide");
}

function isDrawerOpen() {
  if (window.SAMShell && window.SAMShell.enabled) {
    return Boolean(state.drawerOpen && isNativePanelOpen());
  }
  return Boolean(state.drawerOpen);
}

function syncDrawerToggleBtn() {
  const open = isDrawerOpen();
  const btn = $("btn-toggle-drawer");
  if (btn) {
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    btn.classList.toggle("ctx-btn-ice", open);
  }
  const shellBtn = $("shell-insp-btn");
  if (shellBtn) {
    shellBtn.setAttribute("aria-expanded", open ? "true" : "false");
    shellBtn.classList.toggle("is-active", open);
  }
}

function setDrawerOpen(open) {
  const wantOpen = Boolean(open);
  const panelRoot = $("ctx-panel-root");
  if (window.SAMShell && window.SAMShell.enabled) {
    if (wantOpen) {
      if (panelRoot) {
        panelRoot.hidden = false;
        panelRoot.classList.remove("is-fallback");
      }
      state.drawerOpen = true;
      window.SAMShell.openPanel({
        title: "Инспектор контекста",
        node: panelRoot,
        onClose: () => {
          state.drawerOpen = false;
          syncDrawerToggleBtn();
        },
      });
      if (typeof window.setNav === "function" && !document.body.classList.contains("wide")) {
        window.setNav(true);
      }
      syncDrawerToggleBtn();
    } else {
      state.drawerOpen = false;
      window.SAMShell.closePanel();
      if (typeof window.setNav === "function") {
        window.setNav(false);
      }
      syncDrawerToggleBtn();
    }
    return;
  }
  state.drawerOpen = wantOpen;
  if (panelRoot) {
    panelRoot.classList.add("is-fallback");
    panelRoot.hidden = !state.drawerOpen;
  }
  syncDrawerToggleBtn();
}

function initNativeShellPanel() {
  const panelRoot = $("ctx-panel-root");
  if (!panelRoot) return;
  if (window.SAMShell && window.SAMShell.enabled) {
    panelRoot.hidden = true;
    panelRoot.classList.remove("is-fallback");
    if (typeof window.SAMShell.setTools === "function") {
      const shellInspBtn = el(
        "button",
        {
          id: "shell-insp-btn",
          type: "button",
          class: "ctx-shell-insp-btn",
          title: "Инспектор контекста (\\)",
          "aria-label": "Инспектор контекста",
          "aria-expanded": "false",
          onClick: () => setDrawerOpen(!isDrawerOpen()),
        },
        "🔍"
      );
      window.SAMShell.setTools(shellInspBtn);
    }
    const obs = new MutationObserver(() => {
      if (!isNativePanelOpen() && state.drawerOpen) {
        state.drawerOpen = false;
        window.SAMShell.closePanel();
      }
      syncDrawerToggleBtn();
    });
    obs.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    syncDrawerToggleBtn();
  } else {
    panelRoot.classList.add("is-fallback");
    panelRoot.hidden = !state.drawerOpen;
    syncDrawerToggleBtn();
  }
}

function activateTab(tabName, moveFocus) {
  state.activeTab = tabName;
  if (!isDrawerOpen()) setDrawerOpen(true);
  renderDrawer();
  if (moveFocus) {
    const btn = document.querySelector(`.ctx-tab[data-tab="${tabName}"]`);
    if (btn) btn.focus();
  }
}

function renderDrawer() {
  const p = state.payload;
  if (!p) return;
  const frame = p.frame || {};
  const board = frame.board || {};
  const thread = frame.thread || {};
  const dropped = frame.dropped || {};
  const trail = p.trail || {};

  $("board-budget-text").textContent = `доска ${fmtNum(board.total_chars || 0)}/${fmtNum(board.max_chars || 0)} зн`;
  $("shield-meta").textContent = `Last N: ${thread.keep_recent ?? 6}`;
  $("dropped-count").textContent = String((dropped.ignored || []).length + (dropped.archived_recent || []).length);
  $("trail-count").textContent = String((trail.steps || []).length);

  const strip = $("buckets-bars");
  strip.textContent = "";
  for (const b of thread.buckets || []) {
    strip.append(
      el(
        "div",
        { class: `ctx-bucket-chip ${b.overflow ? "overflow" : ""}` },
        el("span", { class: "ctx-bucket-title" }, `B${b.level}`),
        el("span", { class: "ctx-bucket-stat mono" }, `${b.msgs}/${b.max_msgs} · ${fmtNum(b.tokens)}т`)
      )
    );
  }

  document.querySelectorAll(".ctx-tab").forEach((btn) => {
    const active = btn.dataset.tab === state.activeTab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  $("tab-motivation").hidden = state.activeTab !== "motivation";
  $("tab-dropped").hidden = state.activeTab !== "dropped";
  $("tab-trail").hidden = state.activeTab !== "trail";

  renderMotivationTab(frame);
  renderDroppedTab(dropped);
  renderTrailTab(trail);
}

function renderMotivationTab(frame) {
  const host = $("tab-motivation");
  host.textContent = "";
  const mot = frame.motivation || {};
  const board = frame.board || {};
  const kv = frame.kv_diff || {};

  if (kv.mode === "break") {
    host.append(
      el(
        "div",
        { class: "ctx-box" },
        el("h3", {}, `KV-BREAK @ ${kv.break_section}:L${kv.break_line}:C${(kv.break_col || 0) + 1}`),
        el("pre", { class: "ctx-pre ctx-diff-removed" }, `- был: ${kv.prev_line_preview || "(пусто)"}`),
        el("pre", { class: "ctx-pre ctx-diff-added" }, `+ стал: ${kv.curr_line_preview || "(пусто)"}`)
      )
    );
  }

  const pinsBox = el("div", { class: "ctx-box" }, el("h3", {}, "Активные пины (клик -> к строке)"));
  const pins = [...(board.pin_top || []), ...(board.pin_bottom || [])];
  if (!pins.length) {
    pinsBox.append(el("div", { class: "ctx-empty" }, "Нет закреплённых слотов"));
  } else {
    for (const s of pins) {
      const marker = slotMarkerText(s);
      pinsBox.append(
        el(
          "div",
          { class: "ctx-item-top" },
          el(
            "button",
            { type: "button", class: "ctx-link-btn mono", onClick: () => jumpToSlot(s.id) },
            `${s.pin_zone === "top" ? "TOP" : "BOT"}:${s.id}${marker ? " " + marker : ""}${s.ttl_turns ? ` ttl=${s.ttl_turns}` : ""}`
          ),
          el(
            "button",
            {
              type: "button",
              class: "ctx-btn ctx-btn-xs ctx-btn-amber",
              onClick: () =>
                requestConfirm(`Открепить ${s.id} в blobs?`, () =>
                  runBoardAction("unpin", { session_id: state.session, slot_id: s.id }, s.pin_zone === "top")
                ),
            },
            "Открепить"
          )
        )
      );
    }
  }

  host.append(
    pinsBox,
    el("div", { class: "ctx-box" }, el("h3", {}, "Давление и [7] контекст хода"), el("pre", { class: "ctx-pre" }, mot.turn_context || mot.pressure_line || "(пусто)")),
    el("div", { class: "ctx-box" }, el("h3", {}, "[6] Ассоциации"), el("pre", { class: "ctx-pre" }, mot.associations || "(нет)"))
  );

  const thBox = el("div", { class: "ctx-box" }, el("h3", {}, "Последние мысли / вызовы"));
  const thoughts = mot.latest_thoughts || [];
  if (!thoughts.length) {
    thBox.append(el("div", { class: "ctx-empty" }, "Записей пока нет"));
  } else {
    for (const t of thoughts) thBox.append(el("pre", { class: "ctx-pre" }, `[${t.role}] ${t.preview || t.content}`));
  }
  host.append(thBox);
}

function renderDroppedTab(dropped) {
  const host = $("tab-dropped");
  host.textContent = "";

  const ignBox = el("div", { class: "ctx-box" }, el("h3", {}, `Игнорируемые (${(dropped.ignored || []).length})`));
  if (!(dropped.ignored || []).length) {
    ignBox.append(el("div", { class: "ctx-empty" }, "Нет скрытых записей"));
  } else {
    for (const it of dropped.ignored) {
      ignBox.append(
        el(
          "div",
          { class: "ctx-msg" },
          el(
            "div",
            { class: "ctx-item-top" },
            el("span", { class: "mono" }, `${it.role || "?"} · ${it.reason || "ignore"}`),
            el(
              "button",
              {
                type: "button",
                class: "ctx-btn ctx-btn-xs ctx-btn-ice",
                onClick: () => runThreadAction("unignore", { session_id: state.session, ids: [it.id] }),
              },
              "Вернуть"
            )
          ),
          el("p", { class: "ctx-item-text" }, it.preview || it.content || "")
        )
      );
    }
  }

  const archBox = el("div", { class: "ctx-box" }, el("h3", {}, `Архив (${(dropped.archived_recent || []).length})`));
  if (!(dropped.archived_recent || []).length) {
    archBox.append(el("div", { class: "ctx-empty" }, "Архив пуст"));
  } else {
    for (const a of dropped.archived_recent) {
      archBox.append(
        el(
          "div",
          { class: "ctx-msg" },
          el("div", { class: "ctx-item-top" }, el("span", { class: "mono" }, `${a.role || "?"} · ${a.reason || "архив"}`), el("span", { class: "ctx-meta mono" }, `${a.chars} зн`)),
          el("p", { class: "ctx-item-text" }, a.preview || a.content || "")
        )
      );
    }
  }

  host.append(ignBox, archBox);
}

function renderTrailTab(trail) {
  const host = $("tab-trail");
  host.textContent = "";
  host.append(
    el(
      "div",
      { class: "ctx-box" },
      el("h3", {}, "Base + дельты"),
      el(
        "div",
        { class: "ctx-meta mono" },
        trail.has_base
          ? `Base #${trail.base_seq} · шлейф ${(trail.steps || []).length}/${trail.max_deltas || 10}`
          : "Снимок появится после хода или правки"
      )
    )
  );

  const stepsBox = el("div", { class: "ctx-stack" });
  for (const s of trail.steps || []) {
    const cnt = s.counts || {};
    stepsBox.append(
      el(
        "div",
        { class: `ctx-trail-item ${state.selectedDiffSeq === s.seq ? "active" : ""}` },
        el(
          "div",
          { class: "ctx-item-top" },
          el(
            "button",
            {
              type: "button",
              class: "ctx-trail-main mono",
              onClick: () => loadDiffStep(s.seq),
            },
            `#${s.seq} · ${s.actor} · ${s.action}`
          ),
          el(
            "div",
            { class: "ctx-trail-badges" },
            s.prefix_changed ? pill("KV-reset", "ctx-pill-alarm") : pill(`+${cnt.added || 0} -${cnt.removed || 0} ~${cnt.modified || 0}`, "ctx-pill-mono"),
            el(
              "button",
              {
                type: "button",
                class: "ctx-btn ctx-btn-xs ctx-btn-ice",
                title: `Открыть MergeView До/После для шага #${s.seq}`,
                onClick: (ev) => {
                  ev.stopPropagation();
                  setCompareOpen(true, s.seq);
                },
              },
              "До/После [v]"
            )
          )
        ),
        s.summary ? el("span", { class: "ctx-meta" }, s.summary) : null
      )
    );
  }
  host.append(stepsBox);

  if (state.selectedDiff) host.append(renderDiffBox(state.selectedDiff));
}

function renderDiffBox(step) {
  const d = step.delta || {};
  const box = el("div", { class: "ctx-box" }, el("h3", {}, `Дельта #${step.seq} (${step.action})`));
  const lines = [];
  const board = d.board || {};
  for (const s of board.added || []) lines.push({ cls: "ctx-diff-added", text: `+ slot [${s.id}] (${s.pin_zone || "blobs"})` });
  for (const s of board.removed || []) lines.push({ cls: "ctx-diff-removed", text: `- slot [${s.id}] (${s.pin_zone || "blobs"})` });
  for (const s of board.modified || []) lines.push({ cls: "ctx-diff-mod", text: `~ slot [${s.id}]: ${s.from_zone || "blobs"} -> ${s.to_zone || "blobs"} (${s.from_chars}->${s.to_chars} ch)` });
  const thr = d.thread || {};
  for (const m of thr.added || []) lines.push({ cls: "ctx-diff-added", text: `+ thread [${m.role}] ${String(m.id).slice(0, 12)}` });
  for (const m of thr.removed || []) lines.push({ cls: "ctx-diff-removed", text: `- thread [${m.role}] ${String(m.id).slice(0, 12)}` });
  for (const m of thr.modified || []) lines.push({ cls: "ctx-diff-mod", text: `~ thread ${String(m.id).slice(0, 12)} (${m.from_chars}->${m.to_chars} ch)` });
  for (const [k, v] of Object.entries(d.settings || {})) lines.push({ cls: "ctx-diff-mod", text: `~ ${k}: ${v.from} -> ${v.to}` });
  if (d.prefix_changed) lines.push({ cls: "ctx-diff-removed", text: `! KV-prefix: ${d.prefix_hash_from} -> ${d.prefix_hash_to}` });
  if (!lines.length) lines.push({ cls: "", text: "Без структурных отличий" });
  for (const ln of lines) box.append(el("div", { class: `mono ${ln.cls}` }, ln.text));
  return box;
}

async function loadDiffStep(seq) {
  state.selectedDiffSeq = seq;
  try {
    state.selectedDiff = await apiJson(`/sam/context/diff?session=${encodeURIComponent(state.session)}&seq=${seq}`);
    renderDrawer();
  } catch (err) {
    toast(`Не удалось загрузить diff #${seq}: ${err.message}`, "error");
  }
}

/* ── Board / Thread / Clear Mutations ── */
async function runBoardAction(action, body, warnPrefix) {
  try {
    const data = await apiJson(`/sam/context/board/${action}`, { method: "POST", body: JSON.stringify(body) });
    applyFramePayload(data);
    if (data.kv_cache_warning || warnPrefix) {
      toast(`${data.detail || action} (предупреждение: KV-кэш верхнего префикса сброшен)`, "warn");
    } else {
      toast(data.detail || action);
    }
  } catch (err) {
    toast(`Ошибка доски (${action}): ${err.message}`, "error");
  }
}

async function runThreadAction(action, body) {
  try {
    const data = await apiJson(`/sam/context/thread/${action}`, { method: "POST", body: JSON.stringify(body) });
    applyFramePayload(data);
    toast(data.detail || action, data.kv_cache_warning ? "warn" : "");
  } catch (err) {
    toast(`Ошибка треда (${action}): ${err.message}`, "error");
  }
}

async function runClear(mode) {
  setClearMenuOpen(false, false);
  try {
    const data = await apiJson("/sam/context/clear", {
      method: "POST",
      body: JSON.stringify({ session_id: state.session, mode }),
    });
    state.selectedDiffSeq = null;
    state.selectedDiff = null;
    applyFramePayload(data);
    toast(`/clear ${mode} выполнен`, mode === "all" || mode === "soft" ? "warn" : "");
  } catch (err) {
    toast(`Ошибка /clear ${mode}: ${err.message}`, "error");
  }
}

/* ── Modals ── */
function openModal(title, builder) {
  lastFocusEl = document.activeElement;
  $("ctx-modal-title").textContent = title;
  const body = $("ctx-modal-body");
  body.textContent = "";
  builder(body, closeModal);
  $("ctx-modal-backdrop").hidden = false;
  requestAnimationFrame(() => {
    const target = body.querySelector("input:not([disabled]), textarea:not([disabled]), select:not([disabled]), button:not([disabled])") || $("ctx-modal-close");
    if (target && typeof target.focus === "function") target.focus();
  });
}

function closeModal() {
  $("ctx-modal-backdrop").hidden = true;
  if (lastFocusEl && typeof lastFocusEl.focus === "function" && lastFocusEl.isConnected) {
    lastFocusEl.focus();
  } else {
    focusEditor();
  }
  lastFocusEl = null;
}

async function openRawSliceModal(ctx) {
  const query = new URLSearchParams({ session: state.session });
  if (ctx && ctx.slot) query.set("block", ctx.slot.id);
  else if (ctx && ctx.threadItem) query.set("block", ctx.threadItem.id);
  else if (ctx && ctx.sectionKey) query.set("section", ctx.sectionKey);
  else query.set("toc", "1");

  const url = `/sam/context/text?${query.toString()}`;
  try {
    const slice = await apiText(url);
    openModal(`Чистый текст (${slice.totalChars} зн)`, (body, done) => {
      const pre = el("textarea", { class: "ctx-textarea", readonly: true }, slice.text);
      body.append(
        el("div", { class: "ctx-meta mono" }, `GET ${url}${slice.truncated ? " · обрезано по лимиту" : ""}`),
        pre,
        el(
          "div",
          { class: "ctx-modal-foot" },
          el("button", { type: "button", class: "ctx-btn", onClick: done }, "Закрыть"),
          el(
            "button",
            {
              type: "button",
              class: "ctx-btn ctx-btn-ice",
              onClick: async () => {
                try {
                  await navigator.clipboard.writeText(slice.text);
                  toast("Срез скопирован");
                } catch (_) {
                  pre.select();
                  toast("Выдели текст и нажми Ctrl+C");
                }
              },
            },
            "Копировать"
          )
        )
      );
    });
  } catch (err) {
    toast(`Ошибка raw-среза: ${err.message}`, "error");
  }
}

function openSlotModal(slot) {
  const isEdit = Boolean(slot);
  openModal(isEdit ? `Слот ${slot.id}` : "Новый слот WorkingBoard", (body, done) => {
    const idInp = el("input", { class: "filter-inp mono-inp", value: slot ? slot.id : "", disabled: isEdit, placeholder: "plan / error_500 / spec" });
    const zoneSel = el(
      "select",
      { class: "filter-sel" },
      el("option", { value: "" }, "Blobs (очередь FIFO)"),
      el("option", { value: "top" }, "PIN_TOP (верхний кэшируемый префикс)"),
      el("option", { value: "bottom" }, "PIN_BOTTOM (горячий фокус внизу)")
    );
    zoneSel.value = slot ? slot.pin_zone || "" : "";
    const ttlInp = el("input", { class: "filter-inp mono-inp", type: "number", min: "1", value: slot && slot.ttl_turns ? String(slot.ttl_turns) : "", placeholder: "Только для PIN_BOTTOM" });
    const contentInp = el("textarea", { class: "ctx-textarea" }, slot ? slot.content || "" : "");

    body.append(
      el("div", { class: "ctx-warn-banner" }, "Правка PIN_TOP сдвигает реальный KV-BREAK вверх в 2_pinned."),
      el("div", { class: "ctx-form-row" }, el("label", {}, "ID слота"), idInp),
      el(
        "div",
        { class: "ctx-form-grid" },
        el("div", { class: "ctx-form-row" }, el("label", {}, "Зона"), zoneSel),
        el("div", { class: "ctx-form-row" }, el("label", {}, "TTL (ходов)"), ttlInp)
      ),
      el("div", { class: "ctx-form-row" }, el("label", {}, "Содержимое"), contentInp),
      el(
        "div",
        { class: "ctx-modal-foot" },
        el("button", { type: "button", class: "ctx-btn", onClick: done }, "Отмена"),
        el(
          "button",
          {
            type: "button",
            class: "ctx-btn ctx-btn-ice",
            onClick: async () => {
              const sid = idInp.value.trim();
              if (!sid) {
                toast("Укажи ID слота", "warn");
                idInp.focus();
                return;
              }
              const z = zoneSel.value;
              const ttlRaw = ttlInp.value.trim();
              await runBoardAction(
                "put",
                {
                  session_id: state.session,
                  slot_id: sid,
                  content: contentInp.value,
                  zone: z,
                  ttl_turns: z === "bottom" && ttlRaw ? Number(ttlRaw) : null,
                },
                z === "top"
              );
              done();
            },
          },
          "Сохранить"
        )
      )
    );
  });
}

function openSummaryModal(item) {
  openModal("Редактировать сводку в треде", (body, done) => {
    const contentInp = el("textarea", { class: "ctx-textarea" }, item.content || "");
    body.append(
      el("div", { class: "ctx-warn-banner" }, "Исправление сводки меняет 4_thread и сдвигает KV-BREAK от этой строки."),
      el("div", { class: "ctx-form-row" }, el("label", {}, `Сводка ${item.id}`), contentInp),
      el(
        "div",
        { class: "ctx-modal-foot" },
        el("button", { type: "button", class: "ctx-btn", onClick: done }, "Отмена"),
        el(
          "button",
          {
            type: "button",
            class: "ctx-btn ctx-btn-ice",
            onClick: async () => {
              await runThreadAction("edit_summary", { session_id: state.session, doc_id: item.id, content: contentInp.value });
              done();
            },
          },
          "Сохранить"
        )
      )
    );
  });
}

function openExtractModal(item) {
  openModal("Перенести запись треда в WorkingBoard", (body, done) => {
    const slotId = el("input", { class: "filter-inp mono-inp", value: `note_${String(item.id).slice(0, 8)}` });
    const zoneSel = el(
      "select",
      { class: "filter-sel" },
      el("option", { value: "bottom" }, "PIN_BOTTOM (ttl=3)"),
      el("option", { value: "" }, "Blobs"),
      el("option", { value: "top" }, "PIN_TOP")
    );
    const ignoreChk = el("input", { type: "checkbox", checked: true });
    const contentInp = el("textarea", { class: "ctx-textarea" }, item.content || "");

    body.append(
      el("div", { class: "ctx-form-grid" }, el("div", { class: "ctx-form-row" }, el("label", {}, "ID слота"), slotId), el("div", { class: "ctx-form-row" }, el("label", {}, "Зона"), zoneSel)),
      el("label", { class: "ctx-inline-tools" }, ignoreChk, "Скрыть оригинал в треде (ignore)"),
      el("div", { class: "ctx-form-row" }, el("label", {}, "Текст в слоте"), contentInp),
      el(
        "div",
        { class: "ctx-modal-foot" },
        el("button", { type: "button", class: "ctx-btn", onClick: done }, "Отмена"),
        el(
          "button",
          {
            type: "button",
            class: "ctx-btn ctx-btn-ice",
            onClick: async () => {
              const sid = slotId.value.trim();
              if (!sid) {
                toast("Укажи ID слота", "warn");
                slotId.focus();
                return;
              }
              await runThreadAction("extract_to_board", {
                session_id: state.session,
                doc_id: item.id,
                slot_id: sid,
                pin_zone: zoneSel.value,
                ttl_turns: zoneSel.value === "bottom" ? 3 : null,
                content: contentInp.value,
                ignore_source: ignoreChk.checked,
              });
              done();
            },
          },
          "Перенести"
        )
      )
    );
  });
}

function openSettingsModal() {
  const cur = (state.payload && state.payload.settings) || {};
  openModal("Живые настройки контекста и сжатия", (body, done) => {
    const inputs = {};
    const grid = el("div", { class: "ctx-form-grid" });
    for (const m of SETTING_META) {
      const inp = el("input", {
        class: "filter-inp mono-inp",
        type: "number",
        min: String(m.min),
        max: String(m.max),
        step: String(m.step),
        value: String(cur[m.key] ?? ""),
      });
      inputs[m.key] = inp;
      grid.append(el("div", { class: "ctx-form-row" }, el("label", {}, m.label), inp));
    }
    body.append(
      el("div", { class: "ctx-warn-banner" }, "Применяются сразу в SelfConfig и пересчитывают бакеты B3..B0 и Last N без рестарта."),
      grid,
      el(
        "div",
        { class: "ctx-modal-foot" },
        el("button", { type: "button", class: "ctx-btn", onClick: done }, "Закрыть"),
        el(
          "button",
          {
            type: "button",
            class: "ctx-btn ctx-btn-ice",
            onClick: async () => {
              const values = {};
              for (const m of SETTING_META) values[m.key] = Number(inputs[m.key].value);
              try {
                const data = await apiJson("/sam/context/settings", {
                  method: "POST",
                  body: JSON.stringify({ session_id: state.session, values }),
                });
                applyFramePayload(data);
                toast("Настройки контекста применены", "warn");
                done();
              } catch (err) {
                toast(`Ошибка настроек: ${err.message}`, "error");
              }
            },
          },
          "Применить"
        )
      )
    );
  });
}

function setClearMenuOpen(open, restoreFocus) {
  const clearBtn = $("btn-clear-menu");
  const clearMenu = $("clear-menu");
  clearMenu.hidden = !open;
  clearBtn.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    const firstItem = clearMenu.querySelector("button[data-clear-mode]");
    if (firstItem) firstItem.focus();
  } else if (restoreFocus) {
    clearBtn.focus();
  }
}

/* ── Keyboard Guard & Wiring ── */
function isTypingTarget(target) {
  if (!target || !(target instanceof Element)) return false;
  if (target.closest(".cm-search")) return true;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  // CM6 contenteditable is readOnly; only ignore non-CM6 contenteditable fields
  if (target.isContentEditable && !target.closest(".cm-editor")) return true;
  return false;
}

function wireUi() {
  $("session-select").addEventListener("change", (ev) => switchSession(ev.target.value));
  $("new-session-btn").addEventListener("click", () => {
    openModal("Открыть сессию по ID", (body, done) => {
      const inp = el("input", { class: "filter-inp mono-inp", value: state.session, placeholder: "default / voice / inspector-smoke" });
      body.append(
        el("div", { class: "ctx-form-row" }, el("label", {}, "Session ID"), inp),
        el(
          "div",
          { class: "ctx-modal-foot" },
          el("button", { type: "button", class: "ctx-btn", onClick: done }, "Отмена"),
          el(
            "button",
            {
              type: "button",
              class: "ctx-btn ctx-btn-ice",
              onClick: () => {
                switchSession(inp.value);
                done();
              },
            },
            "Открыть"
          )
        )
      );
    });
  });

  $("btn-new-slot").addEventListener("click", () => openSlotModal(null));
  $("btn-compress").addEventListener("click", () =>
    requestConfirm("Запустить сжатие треда (B0 -> B1..B3)?", () => runThreadAction("compress", { session_id: state.session, force: false }))
  );
  $("btn-settings").addEventListener("click", openSettingsModal);
  const prefixBtn = $("btn-prefix-refresh");
  if (prefixBtn) {
    prefixBtn.addEventListener("click", () =>
      requestConfirm("Разморозить и применить свежий статический префикс (1a..1e, сбросит KV-кэш)?", async () => {
        try {
          const data = await apiJson("/sam/context/prefix/refresh", {
            method: "POST",
            body: JSON.stringify({ session_id: state.session }),
          });
          applyFramePayload(data);
          toast("Статический префикс обновлён", "warn");
        } catch (err) {
          toast(`Ошибка обновления префикса: ${err.message}`, "error");
        }
      })
    );
  }
  $("btn-toggle-drawer").addEventListener("click", () => setDrawerOpen(!isDrawerOpen()));

  $("btn-compare").addEventListener("click", () => setCompareOpen(!state.compareOpen));
  $("btn-compare-close").addEventListener("click", () => setCompareOpen(false));
  $("compare-select").addEventListener("change", (ev) => {
    const val = ev.target.value;
    loadAndRenderCompare(val === "live" ? null : Number(val), false);
  });
  $("compare-collapse").addEventListener("change", () => {
    if (state.compareOpen) renderCompareView();
  });

  let resizeTimer = null;
  let lastSideBySide = window.innerWidth >= 860;
  window.addEventListener("resize", () => {
    if (!state.compareOpen) {
      lastSideBySide = window.innerWidth >= 860;
      return;
    }
    const nextSide = window.innerWidth >= 860;
    if (nextSide === lastSideBySide) return;
    lastSideBySide = nextSide;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (state.compareOpen) renderCompareView();
    }, 120);
  });

  $("btn-confirm-yes").addEventListener("click", acceptConfirm);
  $("btn-confirm-no").addEventListener("click", () => clearConfirm(true));

  const clearBtn = $("btn-clear-menu");
  const clearMenu = $("clear-menu");
  clearBtn.addEventListener("click", () => setClearMenuOpen(clearMenu.hidden, false));
  clearMenu.querySelectorAll("button[data-clear-mode]").forEach((b) => {
    b.addEventListener("click", () => {
      const mode = b.dataset.clearMode;
      setClearMenuOpen(false, false);
      requestConfirm(`Выполнить /clear ${mode} для сессии ${state.session}?`, () => runClear(mode));
    });
  });
  clearMenu.addEventListener("keydown", (ev) => {
    const items = Array.from(clearMenu.querySelectorAll("button[data-clear-mode]"));
    if (!items.length) return;
    const idx = items.indexOf(document.activeElement);
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      items[(idx + 1 + items.length) % items.length].focus();
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      items[(idx - 1 + items.length) % items.length].focus();
    } else if (ev.key === "Home") {
      ev.preventDefault();
      items[0].focus();
    } else if (ev.key === "End") {
      ev.preventDefault();
      items[items.length - 1].focus();
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      setClearMenuOpen(false, true);
    }
  });
  document.addEventListener("click", (ev) => {
    if (!clearMenu.hidden && !clearMenu.contains(ev.target) && ev.target !== clearBtn) {
      setClearMenuOpen(false, false);
    }
  });

  const tabs = Array.from(document.querySelectorAll(".ctx-tab"));
  tabs.forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => activateTab(tabBtn.dataset.tab, false));
  });
  const tabList = document.querySelector(".ctx-tabs");
  if (tabList) {
    tabList.addEventListener("keydown", (ev) => {
      if (!tabs.length) return;
      const idx = tabs.indexOf(document.activeElement);
      if (idx === -1) return;
      if (ev.key === "ArrowRight") {
        ev.preventDefault();
        activateTab(tabs[(idx + 1) % tabs.length].dataset.tab, true);
      } else if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        activateTab(tabs[(idx - 1 + tabs.length) % tabs.length].dataset.tab, true);
      } else if (ev.key === "Home") {
        ev.preventDefault();
        activateTab(tabs[0].dataset.tab, true);
      } else if (ev.key === "End") {
        ev.preventDefault();
        activateTab(tabs[tabs.length - 1].dataset.tab, true);
      }
    });
  }

  $("ctx-modal-close").addEventListener("click", closeModal);
  $("ctx-modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("ctx-modal-backdrop")) closeModal();
  });

  document.addEventListener("keydown", (ev) => {
    const backdrop = $("ctx-modal-backdrop");
    const modalOpen = backdrop && !backdrop.hidden;
    if (modalOpen) {
      if (ev.key === "Escape") {
        ev.preventDefault();
        closeModal();
        return;
      }
      if (ev.key === "Tab") {
        const modal = backdrop.querySelector(".ctx-modal");
        const focusables = modal
          ? Array.from(modal.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'))
          : [];
        if (focusables.length) {
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          if (ev.shiftKey && document.activeElement === first) {
            ev.preventDefault();
            last.focus();
          } else if (!ev.shiftKey && document.activeElement === last) {
            ev.preventDefault();
            first.focus();
          }
        }
        return;
      }
      const isInputEnter = ev.key === "Enter" && ev.target && ev.target.tagName === "INPUT" && ev.target.type !== "checkbox";
      if (((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") || isInputEnter) {
        const primaryBtn = $("ctx-modal-body").querySelector(".ctx-btn-ice:not([disabled])");
        if (primaryBtn) {
          ev.preventDefault();
          primaryBtn.click();
        }
      }
      return;
    }

    if (state.pendingConfirm) {
      if (ev.key === "y" || ev.key === "Y" || ev.key === "Enter") {
        ev.preventDefault();
        acceptConfirm();
      } else if (ev.key === "n" || ev.key === "N" || ev.key === "Escape") {
        ev.preventDefault();
        clearConfirm(true);
      }
      return;
    }

    if (ev.key === "Escape") {
      if (!clearMenu.hidden) {
        ev.preventDefault();
        ev.stopPropagation();
        setClearMenuOpen(false, true);
        return;
      }
      const searchEl = document.querySelector("#ctx-doc .cm-search");
      if (searchEl && editorView) {
        ev.preventDefault();
        ev.stopPropagation();
        closeSearchPanel(editorView);
        focusEditor();
        return;
      }
      if (state.compareOpen) {
        ev.preventDefault();
        ev.stopPropagation();
        setCompareOpen(false);
        return;
      }
      if (document.body.classList.contains("nav-open") || (!(window.SAMShell && window.SAMShell.enabled) && isDrawerOpen())) {
        ev.preventDefault();
        setDrawerOpen(false);
        focusEditor();
        return;
      }
      focusEditor();
      return;
    }

    // Ctrl+F / Cmd+F opens CM6 search panel when not inside compare editor
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && (ev.key === "f" || ev.key === "F")) {
      if (!state.compareOpen && editorView) {
        ev.preventDefault();
        focusEditor();
        openSearchPanel(editorView);
      }
      return;
    }

    if (ev.defaultPrevented) return;
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (isTypingTarget(ev.target)) return;

    const key = ev.key;
    const t = ev.target;
    if (t instanceof Element && t.closest("button, a, summary, [role='button'], [role='menuitem'], [role='tab']") && (key === " " || key === "Enter")) {
      return;
    }

    const ctx = getContextAtCaret();
    if (key === "/") {
      if (editorView && editorView.hasFocus && !state.compareOpen) {
        ev.preventDefault();
        openSearchPanel(editorView);
      } else {
        ev.preventDefault();
        $("session-select").focus();
      }
    } else if (key === "]") {
      if (!state.compareOpen) {
        ev.preventDefault();
        jumpToSectionStep(1);
      }
    } else if (key === "[") {
      if (!state.compareOpen) {
        ev.preventDefault();
        jumpToSectionStep(-1);
      }
    } else if (key === "b" || key === "B") {
      ev.preventDefault();
      jumpToKvBreak();
    } else if (key === "z" || key === "Z" || key === "e" || key === "E") {
      if (!state.compareOpen) {
        ev.preventDefault();
        toggleFoldAllSections();
      }
    } else if (key === " " || key === "Enter") {
      if (!state.compareOpen) {
        ev.preventDefault();
        toggleFoldAtCaret();
      }
    } else if (key === "v" || key === "V") {
      ev.preventDefault();
      setCompareOpen(!state.compareOpen);
    } else if (key === "r" || key === "R") {
      ev.preventDefault();
      openRawSliceModal(ctx);
    } else if (key === "\\" || ev.code === "Backslash" || key === "0") {
      ev.preventDefault();
      setDrawerOpen(!isDrawerOpen());
    } else if (key === "1") {
      ev.preventDefault();
      activateTab("motivation", true);
    } else if (key === "2") {
      ev.preventDefault();
      activateTab("dropped", true);
    } else if (key === "3") {
      ev.preventDefault();
      activateTab("trail", true);
    } else if (key === "n" || key === "N") {
      ev.preventDefault();
      openSlotModal(null);
    } else if (key === "s" || key === "S") {
      ev.preventDefault();
      openSettingsModal();
    } else if (key === "c" || key === "C") {
      ev.preventDefault();
      requestConfirm("Запустить сжатие треда (B0 -> B1..B3)?", () => runThreadAction("compress", { session_id: state.session, force: false }));
    } else if (key === "m" || key === "M") {
      if (ctx && ctx.slot) {
        ev.preventDefault();
        openSlotModal(ctx.slot);
      } else if (ctx && ctx.threadItem && ctx.threadItem.is_summary) {
        ev.preventDefault();
        openSummaryModal(ctx.threadItem);
      }
    } else if (key === "t" || key === "T") {
      if (ctx && ctx.slot && ctx.slot.pin_zone !== "top") {
        ev.preventDefault();
        requestConfirm(
          `Закрепить слот ${ctx.slot.id} в PIN_TOP (сбросит KV-кэш префикса)?`,
          () => runBoardAction("pin_top", { session_id: state.session, slot_id: ctx.slot.id }, true)
        );
      }
    } else if (key === "p" || key === "P") {
      if (ctx && ctx.slot && ctx.slot.pin_zone !== "bottom") {
        ev.preventDefault();
        requestConfirm(
          `Закрепить слот ${ctx.slot.id} в PIN_BOTTOM (ttl=3)?`,
          () => runBoardAction("pin_bottom", { session_id: state.session, slot_id: ctx.slot.id, ttl_turns: 3 })
        );
      }
    } else if (key === "u" || key === "U") {
      if (ctx && ctx.slot && ctx.slot.pinned) {
        ev.preventDefault();
        requestConfirm(
          `Открепить ${ctx.slot.id} и перенести в голову blobs?`,
          () => runBoardAction("unpin", { session_id: state.session, slot_id: ctx.slot.id }, ctx.slot.pin_zone === "top")
        );
      }
    } else if (key === "i" || key === "I") {
      if (ctx && ctx.threadItem) {
        ev.preventDefault();
        requestConfirm(
          `Скрыть (ignore) сообщение ${String(ctx.threadItem.id).slice(0, 12)}?`,
          () => runThreadAction("ignore", { session_id: state.session, ids: [ctx.threadItem.id], reason: "manual_inspector" })
        );
      }
    } else if (key === "x" || key === "X") {
      if (ctx && ctx.threadItem) {
        ev.preventDefault();
        openExtractModal(ctx.threadItem);
      }
    } else if (key === "d" || key === "D") {
      if (ctx && ctx.slot) {
        ev.preventDefault();
        requestConfirm(
          `Удалить слот ${ctx.slot.id} из WorkingBoard?`,
          () => runBoardAction("drop", { session_id: state.session, slot_id: ctx.slot.id }, ctx.slot.pin_zone === "top")
        );
      } else if (ctx && ctx.threadItem) {
        ev.preventDefault();
        requestConfirm(
          `Удалить сообщение ${String(ctx.threadItem.id).slice(0, 12)} из треда?`,
          () => runThreadAction("delete_ids", { session_id: state.session, ids: [ctx.threadItem.id] })
        );
      }
    }
  });
}

function bootContextPage() {
  initNativeShellPanel();
  const docHost = $("ctx-doc");
  if (docHost) createContextEditor(docHost);
  wireUi();
  window.addEventListener("popstate", () => {
    const target = (new URLSearchParams(location.search).get("session") || "").trim() || readInitialSession();
    if (target !== state.session) switchSession(target, { pushHistory: false });
  });
  syncUrl(false);
  loadSessions();
  loadFrame(false);
  connectWs();
  requestAnimationFrame(focusEditor);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bootContextPage);
} else {
  bootContextPage();
}
