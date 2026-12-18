/* SAM Context Inspector (#86, ADR-MEM-004): CodeMirror 6 + IDE Inlays + GitHub MergeView.
 * Pure canonical 1:1 model prompt in CM6 EditorState (readOnly with live caret, no editable:false).
 */
import {
  Decoration,
  EditorState,
  EditorView,
  GutterMarker,
  MergeView,
  StateEffect,
  StateField,
  WidgetType,
  closeSearchPanel,
  codeFolding,
  defaultKeymap,
  drawSelection,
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
  unfoldEffect,
  unifiedMergeView,
} from "/static/vendor/cm6.bundle.js";

const AUTO_COLLAPSE_KEYS = new Set(["1a_identity", "1b_rules", "1c_household", "1d_infra", "1e_tools"]);
const MANUAL_ONLY_SECTIONS = new Set(["4_thread"]);
const BUCKET_LABELS = {
  3: "Архив сводок",
  2: "Сжатые сводки",
  1: "Первичные сводки",
  0: "Живой тред",
};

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
  hiddenSeq: null,
  hiddenPage: 1,
  hiddenPageSize: 10,
  hiddenResponse: null,
  hiddenLoading: false,
  hiddenError: null,
  pendingConfirm: null,
  ws: null,
  reconnectTimer: null,
};

let editorView = null;
let lastFocusEl = null;
let inspectorPanelNode = null;
let inspectorHomeParent = null;
let isOpeningNativePanel = false;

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

function mkFoldTriangleSvg(open, size = 12) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 12 12");
  svg.setAttribute("fill", "currentColor");
  svg.setAttribute("aria-hidden", "true");
  svg.style.display = "block";
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", open ? "M2 4 L6 9 L10 4 Z" : "M4 2 L9 6 L4 10 Z");
  svg.appendChild(path);
  return svg;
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
function parseSectionSpansAndLines(nonEmptySections, docText, serverSpans) {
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
  const serverSpanMap = new Map((serverSpans || []).map((sp) => [sp.key, sp]));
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
    const firstLineTrimmed = (firstLn ? firstLn.text : "").trim();
    const hasXmlHeader = /^<[a-zA-Z][a-zA-Z0-9_:-]*(?:\s+[^>]*)?\/?>$/.test(firstLineTrimmed);
    const secFoldFrom = hasXmlHeader ? (firstLn ? firstLn.to : startChar) : firstLn ? firstLn.from : startChar;
    const secFoldTo = lastLn ? lastLn.to : endChar;
    const secFoldable = hasXmlHeader ? endLine1 > startLine1 : secFoldTo > secFoldFrom;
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
      hasXmlHeader,
      blockId: `sec:${sec.key}`,
      parentId: null,
      foldFrom: secFoldFrom,
      foldTo: secFoldTo,
      foldable: secFoldable,
    });
  }

  return { lineOffsets, sections };
}

function parseThreadSubBlocksFromSpans(sec, turnSpans, lineOffsets, itemById, summaryItems, usedSummaryIndices, subBlocks, lineToSubBlock) {
  for (const sp of turnSpans) {
    const startLine1 = sec.startLine1 + Number(sp.start_line);
    const rawEndLine1 = sec.startLine1 + Number(sp.end_line);
    const firstLn = lineOffsets[startLine1 - 1];
    if (!firstLn) continue;
    const endLine1 = Math.min(sec.endLine1, Math.max(startLine1, rawEndLine1));
    const matchedEntry = sp.item_id !== null && sp.item_id !== undefined ? itemById.get(String(sp.item_id)) : null;
    const bucketLevel = Number(sp.compression_level ?? (matchedEntry && matchedEntry.level) ?? 0);
    const isSummary = Boolean(sp.is_summary || (matchedEntry && matchedEntry.item && matchedEntry.item.is_summary));
    const threadItem = matchedEntry
      ? {
          ...matchedEntry.item,
          is_summary: isSummary,
          protected_tail: Boolean(sp.protected_tail ?? matchedEntry.item.protected_tail),
        }
      : {
          id: sp.item_id || `line-${startLine1}`,
          role: sp.role || (isSummary ? "summary" : "user"),
          compression_level: bucketLevel,
          is_summary: isSummary,
          protected_tail: Boolean(sp.protected_tail),
          chars: Number(sp.chars || 0),
        };
    if (isSummary && threadItem.id) {
      const sumIdx = summaryItems.findIndex((entry, idx) => !usedSummaryIndices.has(idx) && String(entry.item.id) === String(threadItem.id));
      if (sumIdx !== -1) usedSummaryIndices.add(sumIdx);
    }
    const sub = {
      kind: isSummary ? "summary" : "msg",
      blockId: `msg:${threadItem.id}`,
      sectionKey: sec.key,
      startLine1,
      endLine1,
      from: firstLn.from,
      slot: null,
      isNextEvict: false,
      threadItem,
      bucketLevel,
    };
    finishSubBlock(sub, endLine1, lineOffsets, subBlocks, lineToSubBlock);
  }
}

function parseSubBlocks(sections, lineOffsets, slotMap, evictNextId, buckets, threadMeta = {}) {
  const b0Items = [];
  const summaryItems = [];
  const allThreadItems = [];
  const itemById = new Map();
  for (const b of buckets || []) {
    for (const it of b.items || []) {
      const entry = { item: it, level: b.level };
      allThreadItems.push(entry);
      if (it.id !== null && it.id !== undefined) {
        itemById.set(String(it.id), entry);
      }
      if (b.level === 0 && !it.is_summary) b0Items.push({ item: it, level: 0 });
      else summaryItems.push(entry);
    }
  }

  const subBlocks = [];
  const lineToSection = new Map();
  const lineToSubBlock = new Map();
  let b0Cursor = 0;
  let sumCursor = 0;
  const usedSummaryIndices = new Set();
  const turnSpans = Array.isArray(threadMeta.turn_spans) ? threadMeta.turn_spans : [];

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
      if (turnSpans.length) {
        parseThreadSubBlocksFromSpans(sec, turnSpans, lineOffsets, itemById, summaryItems, usedSummaryIndices, subBlocks, lineToSubBlock);
      } else {
        let curSub = null;
        const hasSummarySec = sections.some((other) => other.key === "3_summaries");
        const nonSumFallback = allThreadItems.filter((x) => !x.item.is_summary);
        let totalRoleLines = 0;
        for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
          const ln = lineOffsets[ln1 - 1];
          if (ln && /^\[(user|assistant|system|summary|tool)\]\s/.test(ln.text)) totalRoleLines += 1;
        }
        let seenRoleLines = 0;

        for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
          const ln = lineOffsets[ln1 - 1];
          if (!ln) continue;
          const tm = /^\[(user|assistant|system|summary|tool)\]\s/.exec(ln.text);
          if (tm) {
            if (curSub) finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
            const remainingRoleLines = totalRoleLines - seenRoleLines;
            seenRoleLines += 1;
            const sm = /^\[(?:user|assistant|system|summary|tool)\]\s*\[Сводка B(\d+)\b/.exec(ln.text);
            const remainingB0 = Math.max(0, b0Items.length - b0Cursor);
            const hasUnusedSummary = summaryItems.some((_, idx) => !usedSummaryIndices.has(idx));
            const expectSummaryByCount = !hasSummarySec && hasUnusedSummary && remainingRoleLines > remainingB0;

            if (sm || tm[1] === "summary" || expectSummaryByCount) {
              const targetLvl = sm ? Number(sm[1]) : null;
              let sumIdx =
                targetLvl !== null
                  ? summaryItems.findIndex((entry, idx) => !usedSummaryIndices.has(idx) && Number(entry.level) === targetLvl)
                  : -1;
              if (sumIdx === -1) {
                sumIdx = summaryItems.findIndex((_, idx) => !usedSummaryIndices.has(idx));
              }
              let sumItem;
              let lvl = targetLvl !== null ? targetLvl : 1;
              if (sumIdx !== -1) {
                usedSummaryIndices.add(sumIdx);
                lvl = targetLvl !== null ? targetLvl : Number(summaryItems[sumIdx].level ?? summaryItems[sumIdx].item.compression_level ?? 1);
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
                item: { id: `line-${ln1}`, role: tm[1], compression_level: 0, is_summary: false, protected_tail: false },
                level: 0,
              };
              b0Cursor += 1;
              const lvl = Number(matched.level ?? matched.item.compression_level ?? 0);
              curSub = {
                kind: matched.item.is_summary ? "summary" : "msg",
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
      }
    } else if (isSummarySec) {
      let curSub = null;
      for (let ln1 = sec.startLine1; ln1 <= sec.endLine1; ln1++) {
        const ln = lineOffsets[ln1 - 1];
        if (!ln) continue;
        const trimmed = ln.text.trim();
        const isBoundary = !trimmed || /^<\/?summaries\b[^>]*>$/.test(trimmed) || /^---\s*$/.test(trimmed);
        if (isBoundary) {
          if (curSub && (/^---\s*$/.test(trimmed) || /^<\/summaries\b/.test(trimmed))) {
            finishSubBlock(curSub, ln1 - 1, lineOffsets, subBlocks, lineToSubBlock);
            curSub = null;
          }
          continue;
        }
        if (!curSub) {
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
              bucketLevel: Number(matched.level ?? matched.item.compression_level ?? 0),
            };
          }
        }
      }
      if (curSub) finishSubBlock(curSub, sec.endLine1, lineOffsets, subBlocks, lineToSubBlock);
    }
  }

  return { subBlocks, lineToSection, lineToSubBlock };
}

function resolveKvBreakPos(kv, docText, lineOffsets) {
  let breakLine1 = null;
  let breakChar = null;
  let breakCol = null;
  if (kv.mode === "break" && kv.break_char !== null && kv.break_char !== undefined) {
    breakChar = Math.max(0, Math.min(docText.length, Number(kv.break_char)));
    breakCol = Number(kv.break_col ?? 0);
    for (let i = lineOffsets.length - 1; i >= 0; i--) {
      if (lineOffsets[i].from <= breakChar) {
        breakLine1 = lineOffsets[i].number;
        break;
      }
    }
    if (breakLine1 === null && lineOffsets.length) breakLine1 = 1;
  }
  return { breakChar, breakLine1, breakCol };
}

function buildBucketGroups(subBlocks, buckets, lineOffsets) {
  const bucketMetaByLevel = new Map();
  for (const b of buckets || []) {
    bucketMetaByLevel.set(Number(b.level), b);
  }
  const bucketGroups = [];
  const lineToBucket = new Map();
  const threadSubs = subBlocks.filter((sub) => sub.sectionKey === "4_thread");
  const levelRunCounts = new Map();
  const rawGroups = [];
  for (const sub of threadSubs) {
    const lvl = Math.min(3, Math.max(0, Number(sub.bucketLevel ?? 0)));
    const prev = rawGroups.length ? rawGroups[rawGroups.length - 1] : null;
    if (prev && prev.level === lvl) {
      prev.subs.push(sub);
    } else {
      const runIdx = levelRunCounts.get(lvl) || 0;
      levelRunCounts.set(lvl, runIdx + 1);
      rawGroups.push({ level: lvl, runIdx, subs: [sub] });
    }
  }
  for (const grp of rawGroups) {
    const firstSub = grp.subs[0];
    const lastSub = grp.subs[grp.subs.length - 1];
    const firstLn = lineOffsets[firstSub.startLine1 - 1];
    const lastLn = lineOffsets[lastSub.endLine1 - 1];
    const blockId = grp.runIdx === 0 ? `bkt:4_thread:B${grp.level}` : `bkt:4_thread:B${grp.level}:${grp.runIdx}`;
    const bMeta = bucketMetaByLevel.get(grp.level) || null;
    const totalChars = grp.subs.reduce((acc, s) => acc + Number((s.threadItem && s.threadItem.chars) || Math.max(0, s.to - s.from)), 0);
    const singleRun = (levelRunCounts.get(grp.level) || 1) === 1;
    const totalTokens =
      singleRun && bMeta && bMeta.tokens !== undefined
        ? Number(bMeta.tokens)
        : Math.max(1, Math.round(totalChars / 4));
    const foldFrom = firstLn ? firstLn.from : firstSub.from;
    const foldTo = lastLn ? lastLn.to : lastSub.to;
    const bucketObj = {
      blockId,
      parentId: "sec:4_thread",
      sectionKey: "4_thread",
      level: grp.level,
      label: (bMeta && bMeta.label) || BUCKET_LABELS[grp.level] || `Бакет B${grp.level}`,
      overflow: Boolean(bMeta && bMeta.overflow),
      msgCount: grp.subs.length,
      tokens: totalTokens,
      chars: totalChars,
      startLine1: firstSub.startLine1,
      endLine1: lastSub.endLine1,
      lineCount: lastSub.endLine1 - firstSub.startLine1 + 1,
      foldFrom,
      foldTo,
      foldable: foldTo > foldFrom,
    };
    bucketGroups.push(bucketObj);
    for (let ln1 = bucketObj.startLine1; ln1 <= bucketObj.endLine1; ln1++) {
      lineToBucket.set(ln1, bucketObj);
    }
    for (const s of grp.subs) {
      s.parentId = blockId;
    }
  }
  for (const sub of subBlocks) {
    if (!sub.parentId) {
      sub.parentId = `sec:${sub.sectionKey}`;
    }
  }
  return { bucketGroups, lineToBucket };
}

function buildFoldIndex(sections, bucketGroups, subBlocks) {
  const foldBlocks = [];
  const foldBlockById = new Map();
  const foldByStartLine = new Map();
  const hiddenFoldRanges = new Set();

  for (const sec of sections) {
    if (!sec.foldable) continue;
    const entry = {
      blockId: sec.blockId,
      parentId: null,
      foldFrom: sec.foldFrom,
      foldTo: sec.foldTo,
      startLine1: sec.startLine1,
      kind: "section",
      isSection: true,
    };
    foldBlocks.push(entry);
    foldBlockById.set(entry.blockId, entry);
    if (sec.hasXmlHeader) {
      foldByStartLine.set(sec.startLine1, entry);
    }
    hiddenFoldRanges.add(`${entry.foldFrom}:${entry.foldTo}`);
  }
  for (const bkt of bucketGroups) {
    if (!bkt.foldable) continue;
    const entry = {
      blockId: bkt.blockId,
      parentId: bkt.parentId,
      foldFrom: bkt.foldFrom,
      foldTo: bkt.foldTo,
      startLine1: bkt.startLine1,
      kind: "bucket",
      isSection: false,
    };
    foldBlocks.push(entry);
    foldBlockById.set(entry.blockId, entry);
    hiddenFoldRanges.add(`${entry.foldFrom}:${entry.foldTo}`);
  }
  for (const sub of subBlocks) {
    if (!sub.foldable) continue;
    const entry = {
      blockId: sub.blockId,
      parentId: sub.parentId,
      foldFrom: sub.foldFrom,
      foldTo: sub.foldTo,
      startLine1: sub.startLine1,
      kind: "sub",
      isSection: false,
    };
    foldBlocks.push(entry);
    foldBlockById.set(entry.blockId, entry);
    if (!foldByStartLine.has(sub.startLine1)) {
      foldByStartLine.set(sub.startLine1, entry);
    }
  }
  // Fallback foldGutter target: bucket if its first sub-block is not foldable, then non-XML section
  for (const bkt of bucketGroups) {
    if (bkt.foldable && !foldByStartLine.has(bkt.startLine1)) {
      const entry = foldBlockById.get(bkt.blockId);
      if (entry) foldByStartLine.set(bkt.startLine1, entry);
    }
  }
  for (const sec of sections) {
    if (sec.foldable && !foldByStartLine.has(sec.startLine1)) {
      const entry = foldBlockById.get(sec.blockId);
      if (entry) foldByStartLine.set(sec.startLine1, entry);
    }
  }

  return { foldBlocks, foldBlockById, foldByStartLine, hiddenFoldRanges };
}

function buildFrameMeta(payload) {
  const frame = (payload && payload.frame) || {};
  const nonEmptySections = (frame.sections || []).filter((s) => Boolean(s && s.content));
  const docText = nonEmptySections.map((s) => s.content).join("\n");

  const board = frame.board || {};
  const slotMap = new Map((board.all_slots || []).map((s) => [s.id, s]));
  const evictNextId = board.evict_next_id || null;
  const threadMeta = frame.thread || {};
  const buckets = threadMeta.buckets || [];

  const { lineOffsets, sections } = parseSectionSpansAndLines(nonEmptySections, docText, frame.section_spans);
  const { subBlocks, lineToSection, lineToSubBlock } = parseSubBlocks(sections, lineOffsets, slotMap, evictNextId, buckets, threadMeta);
  const { bucketGroups, lineToBucket } = buildBucketGroups(subBlocks, buckets, lineOffsets);
  const { foldBlocks, foldBlockById, foldByStartLine, hiddenFoldRanges } = buildFoldIndex(sections, bucketGroups, subBlocks);

  const kv = frame.kv_diff || { mode: "no_baseline" };
  const { breakChar, breakLine1, breakCol } = resolveKvBreakPos(kv, docText, lineOffsets);
  const dupLineNums = analyzeDuplicates(subBlocks, lineOffsets, lineToSubBlock, lineToSection);

  return {
    docText,
    lineCount: lineOffsets.length,
    sections,
    bucketGroups,
    subBlocks,
    lineToSection,
    lineToBucket,
    lineToSubBlock,
    foldBlocks,
    foldBlockById,
    foldByStartLine,
    hiddenFoldRanges,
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
  let foldFrom = firstLn ? firstLn.to : sub.from;
  if (firstLn && firstLn.text.length > 140) {
    const lastSpace = firstLn.text.lastIndexOf(" ", 120);
    const cutOffset = lastSpace > 0 ? lastSpace : 120;
    foldFrom = firstLn.from + cutOffset;
  }
  sub.foldFrom = foldFrom;
  sub.foldTo = lastLn ? lastLn.to : sub.to;
  sub.foldable = sub.foldTo > sub.foldFrom;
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
  constructor(sec, kv, folded, ghostBlocks, asBlock = false) {
    super();
    this.sec = sec;
    this.kv = kv;
    this.folded = folded;
    this.ghostBlocks = Array.isArray(ghostBlocks) ? ghostBlocks : [];
    this.asBlock = Boolean(asBlock);
  }

  eq(other) {
    const ghA = this.ghostBlocks.length;
    const ghB = (other && other.ghostBlocks ? other.ghostBlocks : []).length;
    const kvA = this.kv || {};
    const kvB = (other && other.kv) || {};
    return (
      other instanceof SectionInlayWidget &&
      other.sec.key === this.sec.key &&
      other.sec.label === this.sec.label &&
      other.sec.hasXmlHeader === this.sec.hasXmlHeader &&
      other.sec.tokens === this.sec.tokens &&
      other.sec.chars === this.sec.chars &&
      other.sec.lineCount === this.sec.lineCount &&
      other.sec.startChar === this.sec.startChar &&
      other.sec.endChar === this.sec.endChar &&
      other.folded === this.folded &&
      other.asBlock === this.asBlock &&
      kvB.mode === kvA.mode &&
      kvB.hit_pct === kvA.hit_pct &&
      kvB.matched_chars === kvA.matched_chars &&
      kvB.break_section === kvA.break_section &&
      kvB.break_line === kvA.break_line &&
      (this.sec.key !== "4_thread" || ghA === ghB)
    );
  }

  toDOM() {
    const s = this.sec;
    const kv = this.kv || { mode: "no_baseline" };
    const isBreakSec = kv.mode === "break" && kv.break_section === s.key;
    const hoverTitle = s.foldable
      ? `${s.label} · ${this.folded ? "Развернуть секцию (Space)" : "Свернуть секцию (Space)"}`
      : s.label;
    const bindFoldHandlers = (attrs) => {
      if (!s.foldable) return attrs;
      attrs.onMousedown = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
      };
      attrs.onClick = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        toggleFoldById(s.blockId);
      };
      return attrs;
    };

    const badgeAttrs = bindFoldHandlers({
      class: `cm-inlay cm-inlay-sec${s.hasXmlHeader ? " is-xml-inline" : " is-block-inner"}${this.folded ? " is-folded" : ""}${s.foldable ? " is-clickable" : ""}${isBreakSec ? ` has-break kv-tier-${kvTier(kv)}` : ""}`,
      "data-sec": s.key,
      title: hoverTitle,
    });
    const root = el("span", badgeAttrs);

    if (s.foldable && this.asBlock) {
      root.append(el("span", { class: "cm-inlay-chev", "aria-hidden": "true" }, mkFoldTriangleSvg(!this.folded, 10)));
    }
    root.append(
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

    if (s.key === "4_thread" && this.ghostBlocks.length > 0) {
      const tipLines = this.ghostBlocks
        .slice(0, 6)
        .map((it) => `${it.status || "hidden"} ${it.role || "?"}:${String(it.id || "").slice(0, 10)} (${it.reason || "скрыто"})`);
      root.append(
        el(
          "button",
          {
            type: "button",
            class: "cm-badge-ignored",
            tabindex: "-1",
            title: `${tipLines.join("\n")}\n\nКлик: открыть вкладку Скрыто [2]`,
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
          `⊘ скрыто: ${this.ghostBlocks.length}`
        )
      );
    }

    if (s.hasXmlHeader) {
      return root;
    }

    const xmlTagName = s.key === "4_thread" ? "thread" : s.key.replace(/^\d+[a-z]?_/, "");
    const tagZoneCls = s.key === "4_thread" ? "tok-zone-thread" : "tok-zone-sys";
    const tagEl = el(
      "span",
      bindFoldHandlers({
        class: `cm-inlay-tag tok-zone-tag ${tagZoneCls}${s.foldable ? " is-clickable" : ""}`,
        title: hoverTitle,
      }),
      `<${xmlTagName}>`
    );

    if (this.asBlock) {
      return el("div", { class: `cm-sec-block-head reg-${s.key}` }, tagEl, root);
    }
    return el("span", { class: `cm-inlay-inline-head reg-${s.key}${this.folded ? " is-folded" : ""}` }, tagEl, root);
  }

  ignoreEvent() {
    return true;
  }
}

class BucketInlayWidget extends WidgetType {
  constructor(bkt, folded, asBlock = false) {
    super();
    this.bkt = bkt;
    this.folded = folded;
    this.asBlock = Boolean(asBlock);
  }

  eq(other) {
    return (
      other instanceof BucketInlayWidget &&
      other.bkt.blockId === this.bkt.blockId &&
      other.bkt.level === this.bkt.level &&
      other.bkt.msgCount === this.bkt.msgCount &&
      other.bkt.tokens === this.bkt.tokens &&
      other.bkt.lineCount === this.bkt.lineCount &&
      other.bkt.overflow === this.bkt.overflow &&
      other.folded === this.folded &&
      other.asBlock === this.asBlock
    );
  }

  toDOM() {
    const b = this.bkt;
    const hoverTitle = b.foldable
      ? `${b.label || `B${b.level}`} · ${this.folded ? `Развернуть бакет B${b.level}` : `Свернуть бакет B${b.level}`}`
      : b.label || `B${b.level}`;
    const bindFoldHandlers = (attrs) => {
      if (!b.foldable) return attrs;
      attrs.onMousedown = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
      };
      attrs.onClick = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        toggleFoldById(b.blockId);
      };
      return attrs;
    };

    const tagEl = el(
      "span",
      bindFoldHandlers({
        class: `cm-inlay-tag tok-zone-tag tok-bkt-tag bkt-b${b.level}${b.foldable ? " is-clickable" : ""}`,
        title: hoverTitle,
      }),
      `<B${b.level}>`
    );

    const root = el(
      "span",
      bindFoldHandlers({
        class: `cm-inlay cm-inlay-bkt bkt-b${b.level}${this.asBlock ? " is-block-inner" : ""}${this.folded ? " is-folded" : ""}${b.foldable ? " is-clickable" : ""}${b.overflow ? " is-overflow" : ""}`,
        "data-bkt": b.blockId,
        title: hoverTitle,
      })
    );
    if (b.foldable && this.asBlock) {
      root.append(el("span", { class: "cm-inlay-chev", "aria-hidden": "true" }, mkFoldTriangleSvg(!this.folded, 10)));
    }
    root.append(
      el(
        "span",
        { class: "cm-inlay-stats" },
        `${b.msgCount} сообщ · ${fmtNum(b.tokens)} ток · ${b.lineCount} стр${this.folded ? " · свёрнуто" : ""}`
      )
    );
    if (b.overflow) {
      root.append(el("span", { class: "cm-inlay-chip alarm" }, "overflow"));
    }
    if (this.asBlock) {
      return el("div", { class: `cm-bkt-block-head reg-4_thread bkt-b${b.level}` }, tagEl, root);
    }
    return el("span", { class: `cm-inlay-inline-head bkt-b${b.level}${this.folded ? " is-folded" : ""}` }, tagEl, root);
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
      if (sub.sectionKey !== "4_thread" && sub.bucketLevel !== null && sub.bucketLevel !== undefined) {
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
    return el("div", { class: "cm-ghost-wrap" }, box);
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
    if (pos >= from && pos <= to) {
      found = { from, to };
      return false;
    }
  });
  return found;
}

function collectFoldedHierarchy(meta, isRangeFolded) {
  const foldedSectionKeys = new Set();
  const foldedBucketIds = new Set();
  const bktStartMap = new Map();

  // Disambiguate when 4_thread has a single bucket covering the exact same range
  for (const sec of meta.sections) {
    if (!sec.foldable || !isRangeFolded(sec.foldFrom, sec.foldTo)) continue;
    const ownedByChildBucket = (meta.bucketGroups || []).some(
      (b) => b.sectionKey === sec.key && b.foldFrom === sec.foldFrom && b.foldTo === sec.foldTo && state.foldedBlocks.has(b.blockId)
    );
    if (state.foldedBlocks.has(sec.blockId) || !ownedByChildBucket) {
      foldedSectionKeys.add(sec.key);
    }
  }
  for (const bkt of meta.bucketGroups || []) {
    if (foldedSectionKeys.has(bkt.sectionKey)) continue;
    const bktFolded = bkt.foldable && isRangeFolded(bkt.foldFrom, bkt.foldTo);
    if (bktFolded) foldedBucketIds.add(bkt.blockId);
    bktStartMap.set(bkt.startLine1, { bkt, bktFolded });
  }

  return { foldedSectionKeys, foldedBucketIds, bktStartMap };
}

function pushSectionAndBlockDecorations(decos, editorState, doc, meta, foldState, isRangeFolded) {
  const { foldedSectionKeys, foldedBucketIds, bktStartMap } = foldState;

  // Section inlay header + line tints + top/bottom borders
  for (const sec of meta.sections) {
    if (sec.startLine1 < 1 || sec.startLine1 > doc.lines) continue;
    const firstLn = doc.line(sec.startLine1);
    const secFolded = foldedSectionKeys.has(sec.key);
    const useSecBlockHead = !sec.hasXmlHeader && !secFolded;
    const widgetPos = sec.hasXmlHeader ? firstLn.to : firstLn.from;
    decos.push(
      Decoration.widget({
        widget: new SectionInlayWidget(sec, meta.kv, secFolded, meta.ghostBlocks, useSecBlockHead),
        side: useSecBlockHead ? -10 : -1,
        block: useSecBlockHead,
      }).range(widgetPos)
    );

    const endLn1 = Math.min(doc.lines, sec.endLine1);
    for (let ln1 = sec.startLine1; ln1 <= endLn1; ln1++) {
      const ln = doc.line(ln1);
      const clsParts = ["cm-sec-line", `reg-${sec.key}`];
      if (ln1 === sec.startLine1) {
        if (useSecBlockHead) {
          clsParts.push("cm-sec-after-block-head");
        } else {
          clsParts.push("cm-sec-first");
          if (sec.hasXmlHeader) clsParts.push("cm-sec-xml");
          if (secFolded) clsParts.push("cm-sec-folded");
        }
      }
      if (ln1 === endLn1) clsParts.push("cm-sec-last");
      if (ln.text.trim() === "") clsParts.push("cm-blank-line");
      const bktStart = !secFolded ? bktStartMap.get(ln1) : null;
      const bktOfLine = !secFolded && meta.lineToBucket ? meta.lineToBucket.get(ln1) : null;
      if (bktStart) {
        clsParts.push(`bkt-b${bktStart.bkt.level}`);
        if (bktStart.bktFolded) {
          clsParts.push("cm-bkt-first", "cm-bkt-folded");
        }
      }
      if (sec.key === "4_thread" && bktOfLine) {
        clsParts.push("cm-bkt-line");
        if (!bktStart) clsParts.push(`bkt-b${bktOfLine.level}`);
      }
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
            if (!bktStart) clsParts.push(`bkt-b${bktLvl}`);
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

  // Bucket inlays inside 4_thread (block header when expanded, 1-line inline when folded; hidden if 4_thread is folded)
  for (const bkt of meta.bucketGroups || []) {
    if (foldedSectionKeys.has(bkt.sectionKey)) continue;
    if (bkt.startLine1 < 1 || bkt.startLine1 > doc.lines) continue;
    const ln = doc.line(bkt.startLine1);
    const bktFolded = foldedBucketIds.has(bkt.blockId);
    const useBktBlockHead = !bktFolded;
    decos.push(
      Decoration.widget({
        widget: new BucketInlayWidget(bkt, bktFolded, useBktBlockHead),
        side: useBktBlockHead ? -4 : -1,
        block: useBktBlockHead,
      }).range(ln.from)
    );
  }

  // Sub-block inline inlays at the start of header lines (hidden if parent section or bucket is folded)
  for (const sub of meta.subBlocks) {
    if (foldedSectionKeys.has(sub.sectionKey)) continue;
    if (sub.parentId && foldedBucketIds.has(sub.parentId)) continue;
    if (sub.startLine1 < 1 || sub.startLine1 > doc.lines) continue;
    const ln = doc.line(sub.startLine1);
    if (isPosFolded(editorState, ln.from)) continue;
    const subFolded = sub.foldable && isRangeFolded(sub.foldFrom, sub.foldTo);
    decos.push(
      Decoration.widget({
        widget: new SubBlockInlayWidget(sub, subFolded),
        side: -1,
      }).range(ln.from)
    );
  }
}

function pushKvBreakDecorations(decos, editorState, doc, meta) {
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
      return;
    }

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
      return;
    }

    decos.push(Decoration.line({ class: `cm-kv-break-line kv-tier-${tier}` }).range(bLine.from));
    const bLineSec = meta.lineToSection ? meta.lineToSection.get(bLine.number) : null;
    const isXmlHeaderLine = Boolean(bLineSec && bLineSec.hasXmlHeader && bLine.number === bLineSec.startLine1);
    const skipCharDiff = bPos === 0 || isXmlHeaderLine;
    if (!skipCharDiff) {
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
    }
    decos.push(
      Decoration.widget({
        widget: new KvRulerWidget(`${prefix} · ${tokStats} · C${col1}`, tier, baseTitle, false),
        side: -1,
      }).range(bLine.from)
    );
    return;
  }

  if (kv.mode === "full_hit" && doc.length > 0) {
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
}

function pushGhostDecorations(decos, editorState, doc, meta, foldedSectionKeys, foldedBucketIds) {
  const ghosts = meta.ghostBlocks || [];
  const sec4 = (meta.sections || []).find((s) => s.key === "4_thread");
  if (!ghosts.length || doc.lines <= 0 || !sec4 || foldedSectionKeys.has("4_thread")) return;

  const subByThreadId = new Map();
  for (const sub of meta.subBlocks || []) {
    if (sub.sectionKey === "4_thread" && sub.threadItem && sub.threadItem.id) {
      subByThreadId.set(String(sub.threadItem.id), sub);
    }
  }
  for (const g of ghosts) {
    const beforeSub = g.anchor_before_id ? subByThreadId.get(String(g.anchor_before_id)) : null;
    const afterSub = g.anchor_after_id ? subByThreadId.get(String(g.anchor_after_id)) : null;
    let anchorLine1 = null;
    let pos = null;
    let side = 2;
    if (beforeSub && beforeSub.startLine1 >= sec4.startLine1 && beforeSub.startLine1 <= sec4.endLine1 && beforeSub.startLine1 <= doc.lines) {
      anchorLine1 = beforeSub.startLine1;
      pos = doc.line(anchorLine1).from;
      side = -2;
    } else if (afterSub && afterSub.endLine1 >= sec4.startLine1 && afterSub.endLine1 <= sec4.endLine1 && afterSub.endLine1 <= doc.lines) {
      anchorLine1 = afterSub.endLine1;
      pos = doc.line(anchorLine1).to;
      side = 2;
    } else if (sec4.endLine1 >= 1 && sec4.endLine1 <= doc.lines) {
      anchorLine1 = sec4.endLine1;
      pos = doc.line(anchorLine1).to;
      side = 2;
    } else {
      continue;
    }
    const anchorBkt = anchorLine1 !== null && meta.lineToBucket ? meta.lineToBucket.get(anchorLine1) : null;
    const gLvl = Math.min(3, Math.max(0, Number(g.compression_level ?? 0)));
    const sameLevelAsAnchor = anchorBkt ? anchorBkt.level === gLvl : true;
    // Place deleted/hidden ghosts from a higher bucket level before the bucket header (side -6)
    // while staying strictly below the <thread> block header (side -10).
    if (beforeSub && anchorBkt && anchorLine1 === anchorBkt.startLine1 && !sameLevelAsAnchor) {
      side = -6;
    }
    const targetBkt = sameLevelAsAnchor ? anchorBkt : (meta.bucketGroups || []).find((b) => b.level === gLvl) || null;
    if (targetBkt && foldedBucketIds.has(targetBkt.blockId)) continue;
    if (pos === null) continue;
    const foldedAtPos = side !== -6 ? isPosFolded(editorState, pos) : null;
    const isEndOfVisibleSubFold = Boolean(
      foldedAtPos &&
        side === 2 &&
        foldedAtPos.to === pos &&
        !(meta.hiddenFoldRanges && meta.hiddenFoldRanges.has(`${foldedAtPos.from}:${foldedAtPos.to}`))
    );
    if (foldedAtPos && !isEndOfVisibleSubFold) continue;
    decos.push(Decoration.widget({ widget: new GhostBlockWidget(g), side, block: true }).range(pos));
  }
}

function computeExpandedBucketMidLines(editorState, meta) {
  const midMap = new Map();
  if (!meta || !editorState.doc.lines) return midMap;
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

  const { foldedSectionKeys, foldedBucketIds } = collectFoldedHierarchy(meta, isRangeFolded);
  for (const bkt of meta.bucketGroups || []) {
    if (foldedSectionKeys.has(bkt.sectionKey) || foldedBucketIds.has(bkt.blockId)) continue;
    if (bkt.endLine1 <= bkt.startLine1) continue;
    const maxLn = Math.min(doc.lines, bkt.endLine1);
    const minLn = Math.max(1, bkt.startLine1);
    if (maxLn <= minLn) continue;
    const idealMid = Math.floor((minLn + maxLn) / 2);

    const candidates = [idealMid];
    const maxDelta = Math.max(idealMid - minLn, maxLn - idealMid);
    for (let d = 1; d <= maxDelta; d++) {
      if (idealMid + d <= maxLn) candidates.push(idealMid + d);
      if (idealMid - d >= minLn) candidates.push(idealMid - d);
    }

    let chosen = null;
    for (const ln1 of candidates) {
      if (ln1 <= minLn) continue;
      if (isPosFolded(editorState, doc.line(ln1).from)) continue;
      if (!meta.foldByStartLine || !meta.foldByStartLine.has(ln1)) {
        chosen = { level: bkt.level, hasFoldArrow: false };
        midMap.set(ln1, chosen);
        break;
      }
    }
    if (!chosen) {
      for (const ln1 of candidates) {
        if (isPosFolded(editorState, doc.line(ln1).from)) continue;
        chosen = { level: bkt.level, hasFoldArrow: Boolean(meta.foldByStartLine && meta.foldByStartLine.has(ln1)) };
        midMap.set(ln1, chosen);
        break;
      }
    }
  }
  return midMap;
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

  const foldState = collectFoldedHierarchy(meta, isRangeFolded);
  pushSectionAndBlockDecorations(decos, editorState, doc, meta, foldState, isRangeFolded);
  pushKvBreakDecorations(decos, editorState, doc, meta);
  pushGhostDecorations(decos, editorState, doc, meta, foldState.foldedSectionKeys, foldState.foldedBucketIds);

  return Decoration.set(decos, true);
}

const frameMetaField = StateField.define({
  create() {
    return { meta: null, decos: Decoration.none, bktMidLevels: new Map() };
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
      bktMidLevels: computeExpandedBucketMidLines(tr.state, nextMeta),
    };
  },
  provide: (f) => EditorView.decorations.from(f, (v) => v.decos),
});

function buildActiveSubDecorations(editorState) {
  const fVal = editorState.field(frameMetaField, false);
  const meta = fVal && fVal.meta;
  if (!meta || !editorState.doc.lines) return Decoration.none;
  const head = Math.max(0, Math.min(editorState.doc.length, editorState.selection.main.head));
  const curLine1 = editorState.doc.lineAt(head).number;
  const sub = meta.lineToSubBlock && meta.lineToSubBlock.get(curLine1);
  if (!sub) return Decoration.none;
  const startLn = Math.max(1, sub.startLine1);
  const endLn = Math.min(editorState.doc.lines, sub.endLine1);
  if (startLn > endLn) return Decoration.none;
  const decos = [];
  for (let ln1 = startLn; ln1 <= endLn; ln1++) {
    const ln = editorState.doc.line(ln1);
    decos.push(Decoration.line({ class: "cm-sub-active" }).range(ln.from));
  }
  return Decoration.set(decos, true);
}

const activeSubBlockField = StateField.define({
  create() {
    return Decoration.none;
  },
  update(val, tr) {
    const metaChanged = tr.effects.some(
      (ef) => ef.is(setFrameMetaEffect) || ef.is(foldEffect) || ef.is(unfoldEffect)
    );
    if (!tr.selection && !tr.docChanged && !metaChanged) return val;
    return buildActiveSubDecorations(tr.state);
  },
  provide: (f) => EditorView.decorations.from(f),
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
  lineMarkerChange(update) {
    return update.transactions.some((tr) =>
      tr.effects.some((ef) => ef.is(setFrameMetaEffect) || ef.is(foldEffect) || ef.is(unfoldEffect))
    );
  },
  initialSpacer() {
    return KV_MARKERS.none;
  },
});

class BktGutterMarker extends GutterMarker {
  constructor(level, hasFoldArrow) {
    super();
    this.level = level;
    this.hasFoldArrow = Boolean(hasFoldArrow);
  }

  eq(other) {
    return other instanceof BktGutterMarker && other.level === this.level && other.hasFoldArrow === this.hasFoldArrow;
  }

  toDOM() {
    return el(
      "span",
      {
        class: `cm-bkt-gutter-tag bkt-b${this.level}${this.hasFoldArrow ? " has-fold-arrow" : ""}`,
        "aria-hidden": "true",
      },
      `B${this.level}`
    );
  }
}

const BKT_GUTTER_MARKERS = {
  "0:0": new BktGutterMarker(0, false),
  "1:0": new BktGutterMarker(1, false),
  "2:0": new BktGutterMarker(2, false),
  "3:0": new BktGutterMarker(3, false),
  "0:1": new BktGutterMarker(0, true),
  "1:1": new BktGutterMarker(1, true),
  "2:1": new BktGutterMarker(2, true),
  "3:1": new BktGutterMarker(3, true),
};

const bktGutterExtension = gutter({
  class: "cm-bkt-gutter",
  lineMarker(view, line) {
    const fVal = view.state.field(frameMetaField, false);
    const midLevels = fVal && fVal.bktMidLevels;
    if (!midLevels || !midLevels.size) return null;
    const lineNum1 = view.state.doc.lineAt(line.from).number;
    const info = midLevels.get(lineNum1);
    if (!info) return null;
    return BKT_GUTTER_MARKERS[`${info.level}:${info.hasFoldArrow ? 1 : 0}`] || null;
  },
  lineMarkerChange(update) {
    return update.transactions.some((tr) =>
      tr.effects.some((ef) => ef.is(setFrameMetaEffect) || ef.is(foldEffect) || ef.is(unfoldEffect))
    );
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

function hasFoldedAncestor(blockId, meta) {
  if (!meta || !blockId) return false;
  let cur = meta.foldBlockById.get(blockId);
  const seen = new Set();
  while (cur && cur.parentId) {
    if (seen.has(cur.parentId)) break;
    seen.add(cur.parentId);
    if (state.foldedBlocks.has(cur.parentId)) return true;
    cur = meta.foldBlockById.get(cur.parentId);
  }
  return false;
}

function syncFoldedBlocksFromEditor(editorState, meta) {
  if (!meta || state.isSyncingFolds) return false;
  const folds = foldedRanges(editorState);
  const activeRanges = new Set();
  folds.between(0, editorState.doc.length, (from, to) => {
    activeRanges.add(`${from}:${to}`);
  });
  const justUnfolded = new Set();
  let needsRestoreChildren = false;
  for (const blk of meta.foldBlocks) {
    if (hasFoldedAncestor(blk.blockId, meta)) {
      continue;
    }
    let ancId = blk.parentId;
    let underJustUnfolded = false;
    while (ancId) {
      if (justUnfolded.has(ancId)) {
        underJustUnfolded = true;
        break;
      }
      const anc = meta.foldBlockById.get(ancId);
      ancId = anc ? anc.parentId : null;
    }
    if (underJustUnfolded) {
      if (state.foldedBlocks.has(blk.blockId) && !activeRanges.has(`${blk.foldFrom}:${blk.foldTo}`)) {
        needsRestoreChildren = true;
      }
      continue;
    }

    const isNowFolded = activeRanges.has(`${blk.foldFrom}:${blk.foldTo}`);
    const wasFolded = state.foldedBlocks.has(blk.blockId);
    if (blk.kind === "section" && !wasFolded && isNowFolded) {
      const secKey = blk.blockId.slice(4);
      const ownedByChildBucket = (meta.bucketGroups || []).some(
        (b) => b.sectionKey === secKey && b.foldFrom === blk.foldFrom && b.foldTo === blk.foldTo && state.foldedBlocks.has(b.blockId)
      );
      if (ownedByChildBucket) continue;
    }
    if (isNowFolded) {
      state.foldedBlocks.add(blk.blockId);
    } else {
      state.foldedBlocks.delete(blk.blockId);
      if (wasFolded) {
        justUnfolded.add(blk.blockId);
      }
    }
  }
  return needsRestoreChildren;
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

    const rawRanges = [];
    for (const blk of state.meta.foldBlocks) {
      if (
        state.foldedBlocks.has(blk.blockId) &&
        !hasFoldedAncestor(blk.blockId, state.meta) &&
        blk.foldTo > blk.foldFrom
      ) {
        rawRanges.push({ from: blk.foldFrom, to: blk.foldTo });
      }
    }
    rawRanges.sort((a, b) => a.from - b.from || b.to - a.to);

    const dedupedRanges = [];
    let maxTo = -1;
    for (const r of rawRanges) {
      if (r.from < maxTo) continue;
      if (dedupedRanges.length && dedupedRanges[dedupedRanges.length - 1].from === r.from) continue;
      dedupedRanges.push(r);
      maxTo = r.to;
    }

    const foldEffects = dedupedRanges.map((r) => foldEffect.of(r));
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
  if (state.foldedBlocks.has(blockId)) {
    state.foldedBlocks.delete(blockId);
  } else {
    state.foldedBlocks.add(blockId);
  }
  applySavedFoldsToEditor();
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
    const matchedBlk =
      state.meta.foldBlocks.find(
        (b) => b.foldFrom === foldedHere.from && b.foldTo === foldedHere.to && state.foldedBlocks.has(b.blockId)
      ) ||
      state.meta.foldBlocks.find((b) => b.foldFrom === foldedHere.from && b.foldTo === foldedHere.to);
    if (matchedBlk) {
      toggleFoldById(matchedBlk.blockId);
      return true;
    }
    editorView.dispatch({ effects: unfoldEffect.of(foldedHere) });
    const restoreChildren = syncFoldedBlocksFromEditor(editorView.state, state.meta);
    if (restoreChildren) queueMicrotask(() => applySavedFoldsToEditor());
    editorView.requestMeasure();
    return true;
  }

  // Prefer sub-block -> bucket -> section
  const sub = state.meta.lineToSubBlock.get(line.number);
  if (sub && sub.foldable) {
    toggleFoldById(sub.blockId);
    return true;
  }
  const bkt = state.meta.lineToBucket && state.meta.lineToBucket.get(line.number);
  if (bkt && bkt.foldable) {
    toggleFoldById(bkt.blockId);
    return true;
  }
  const sec = state.meta.lineToSection.get(line.number);
  if (sec && sec.foldable) {
    toggleFoldById(sec.blockId);
    return true;
  }
  return false;
}

function toggleFoldAllSections() {
  if (!editorView || !state.meta) return;
  const targetIds = [];
  for (const sec of state.meta.sections) {
    if (sec.foldable && !MANUAL_ONLY_SECTIONS.has(sec.key)) {
      targetIds.push(sec.blockId);
    }
  }
  for (const bkt of state.meta.bucketGroups || []) {
    if (bkt.foldable) {
      targetIds.push(bkt.blockId);
    }
  }
  if (!targetIds.length) return;
  const anyFolded = targetIds.some((id) => state.foldedBlocks.has(id));
  if (anyFolded) {
    for (const id of targetIds) state.foldedBlocks.delete(id);
  } else {
    for (const id of targetIds) state.foldedBlocks.add(id);
  }
  applySavedFoldsToEditor();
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
  let changed = false;
  for (const blk of state.meta.foldBlocks) {
    if (state.foldedBlocks.has(blk.blockId) && pos >= blk.foldFrom && pos <= blk.foldTo) {
      state.foldedBlocks.delete(blk.blockId);
      changed = true;
    }
  }
  if (changed) {
    applySavedFoldsToEditor();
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
function createReadOnlyEditorBaseExts() {
  return [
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
}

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
    kvGutterExtension,
    drawSelection(),
    highlightActiveLine(),
    highlightActiveLineGutter(),
    customKeymap,
    ...createReadOnlyEditorBaseExts(),
    foldGutter({
      markerDOM(open) {
        return el("span", { class: "cm-fold-icon", title: open ? "Свернуть (Space)" : "Развернуть (Space)" }, mkFoldTriangleSvg(open, 12));
      },
    }),
    bktGutterExtension,
    codeFolding({
      preparePlaceholder(editorState, range) {
        const meta = state.meta;
        if (meta && meta.hiddenFoldRanges && meta.hiddenFoldRanges.has(`${range.from}:${range.to}`)) {
          return "hidden";
        }
        const fromLn = editorState.doc.lineAt(Math.min(range.from, editorState.doc.length)).number;
        const toLn = editorState.doc.lineAt(Math.min(range.to, editorState.doc.length)).number;
        return String(Math.max(0, toLn - fromLn));
      },
      placeholderDOM(view, onclick, prepared) {
        if (prepared === "hidden") {
          return el("span", { class: "cm-foldPlaceholder-sec", "aria-hidden": "true" });
        }
        const cnt = Number(prepared || 0);
        const label = cnt > 0 ? `… (${cnt} стр, свёрнуто)` : "… (свёрнуто)";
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
    activeSubBlockField,
    EditorView.updateListener.of((update) => {
      if (update.transactions.some((tr) => tr.effects.some((ef) => ef.is(foldEffect) || ef.is(unfoldEffect)))) {
        const restoreChildren = syncFoldedBlocksFromEditor(update.state, state.meta);
        if (restoreChildren) {
          queueMicrotask(() => applySavedFoldsToEditor());
        }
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
      if (MANUAL_ONLY_SECTIONS.has(sec.key)) continue;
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
  resetHiddenState();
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
  kvBadge.className = "ctx-pill ctx-pill-mono ctx-bar-kv";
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

function buildCompareLabelsBar(data, sideBySide) {
  const rawBefore = String(data.before_label || "база").trim();
  const rawAfter = String(data.after_label || "кадр").trim();
  const beforeLabelText = /^До\b/i.test(rawBefore) ? `− ${rawBefore}` : `− До: ${rawBefore}`;
  const afterLabelText = /^После\b/i.test(rawAfter) ? `+ ${rawAfter}` : `+ После: ${rawAfter}`;

  const labelsBar = el("div", { class: `ctx-compare-labels ${sideBySide ? "side" : "unified"}` });
  labelsBar.append(
    el("span", { class: "ctx-compare-label before" }, beforeLabelText),
    el("span", { class: "ctx-compare-label after" }, afterLabelText)
  );
  return labelsBar;
}

function mountCompareEditor(host, beforeText, afterText, labelsBar, sideBySide, collapseCfg) {
  const sharedExts = createReadOnlyEditorBaseExts();
  if (sideBySide) {
    const mv = new MergeView({
      a: { doc: beforeText, extensions: sharedExts },
      b: { doc: afterText, extensions: sharedExts },
      parent: host,
      gutter: true,
      highlightChanges: true,
      collapseUnchanged: collapseCfg,
    });
    if (mv.dom) {
      mv.dom.prepend(labelsBar);
    } else {
      host.prepend(labelsBar);
    }
    state.compareInstance = mv;
    return (getChunks(mv.b.state) && getChunks(mv.b.state).chunks) || mv.chunks || [];
  }

  host.append(labelsBar);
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
  return (ch && ch.chunks) || [];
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
  const labelsBar = buildCompareLabelsBar(data, sideBySide);
  const chunks = mountCompareEditor(host, beforeText, afterText, labelsBar, sideBySide, collapseCfg);

  if (statsEl) {
    statsEl.textContent = formatCompareStats(chunks, beforeText, afterText);
  }
}

async function loadAndRenderCompare(seq, silent) {
  const reqSession = state.session;
  const reqSeq = seq !== undefined && seq !== null && Number(seq) > 0 ? Number(seq) : null;
  state.compareSeq = reqSeq;
  renderCompareSelect();
  const qs = new URLSearchParams({ session: reqSession });
  if (reqSeq !== null) qs.set("seq", String(reqSeq));
  try {
    const data = await apiJson(`/sam/context/compare?${qs.toString()}`);
    if (state.session !== reqSession || state.compareSeq !== reqSeq) return;
    state.compareData = data;
    if (state.compareOpen) renderCompareView();
  } catch (err) {
    if (!silent && state.session === reqSession && state.compareSeq === reqSeq) {
      toast(`Ошибка сравнения До/После: ${err.message}`, "error");
    }
  }
}

function setCompareOpen(open, seq) {
  state.compareOpen = Boolean(open);
  const docWrap = $("ctx-doc-wrap");
  const cmpWrap = $("ctx-compare-wrap");
  const caretBar = $("ctx-caret-bar");
  const cmpBtn = $("btn-compare");
  if (docWrap) docWrap.hidden = state.compareOpen;
  if (cmpWrap) cmpWrap.hidden = !state.compareOpen;
  if (caretBar) caretBar.hidden = state.compareOpen;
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
function getInspectorPanelNode() {
  return inspectorPanelNode || $("ctx-panel-root");
}

function panelEl(id) {
  const direct = $(id);
  if (direct) return direct;
  const root = getInspectorPanelNode();
  return root ? root.querySelector(`#${id}`) : null;
}

function parkInspectorPanelNode() {
  const node = getInspectorPanelNode();
  if (!node) return;
  node.hidden = true;
  if (inspectorHomeParent && node.parentNode !== inspectorHomeParent) {
    inspectorHomeParent.append(node);
  }
}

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
  const panelRoot = getInspectorPanelNode();
  if (!panelRoot) return;
  if (window.SAMShell && window.SAMShell.enabled) {
    if (wantOpen) {
      if (isDrawerOpen() && panelRoot.parentNode && panelRoot.parentNode.id === "side-body") {
        panelRoot.hidden = false;
        renderDrawer();
        syncDrawerToggleBtn();
        return;
      }
      panelRoot.hidden = false;
      panelRoot.classList.remove("is-fallback");
      isOpeningNativePanel = true;
      try {
        window.SAMShell.openPanel({
          title: "Инспектор контекста",
          node: panelRoot,
          onClose: () => {
            if (isOpeningNativePanel) return;
            state.drawerOpen = false;
            parkInspectorPanelNode();
            syncDrawerToggleBtn();
          },
        });
      } finally {
        isOpeningNativePanel = false;
      }
      state.drawerOpen = true;
      panelRoot.hidden = false;
      renderDrawer();
      if (typeof window.setNav === "function" && !document.body.classList.contains("wide")) {
        window.setNav(true);
      }
      syncDrawerToggleBtn();
    } else {
      state.drawerOpen = false;
      window.SAMShell.closePanel();
      parkInspectorPanelNode();
      if (typeof window.setNav === "function") {
        window.setNav(false);
      }
      syncDrawerToggleBtn();
    }
    return;
  }
  state.drawerOpen = wantOpen;
  if (inspectorHomeParent && panelRoot.parentNode !== inspectorHomeParent) {
    inspectorHomeParent.append(panelRoot);
  }
  panelRoot.classList.add("is-fallback");
  panelRoot.hidden = !state.drawerOpen;
  if (state.drawerOpen) renderDrawer();
  syncDrawerToggleBtn();
}

function initNativeShellPanel() {
  const panelRoot = $("ctx-panel-root");
  if (!panelRoot) return;
  inspectorPanelNode = panelRoot;
  inspectorHomeParent = panelRoot.parentNode;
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
        parkInspectorPanelNode();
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
    const panelRoot = getInspectorPanelNode();
    const btn = (panelRoot || document).querySelector(`.ctx-tab[data-tab="${tabName}"]`);
    if (btn) btn.focus();
  }
}

function renderDrawer() {
  const p = state.payload;
  const panelRoot = getInspectorPanelNode();
  if (!p || !panelRoot) return;
  const frame = p.frame || {};
  const board = frame.board || {};
  const thread = frame.thread || {};
  const trail = p.trail || {};
  const currentGhosts = Array.isArray(frame.ghost_blocks) ? frame.ghost_blocks : [];

  const budgetEl = panelEl("board-budget-text");
  const shieldEl = panelEl("shield-meta");
  const droppedCntEl = panelEl("dropped-count");
  const trailCntEl = panelEl("trail-count");
  if (budgetEl) budgetEl.textContent = `доска ${fmtNum(board.total_chars || 0)}/${fmtNum(board.max_chars || 0)} зн`;
  if (shieldEl) shieldEl.textContent = `Last N: ${thread.keep_recent ?? 6}`;
  if (droppedCntEl) droppedCntEl.textContent = String(currentGhosts.length);
  if (trailCntEl) trailCntEl.textContent = String((trail.steps || []).length);

  const strip = panelEl("buckets-bars");
  if (strip) {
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
  }

  panelRoot.querySelectorAll(".ctx-tab").forEach((btn) => {
    const active = btn.dataset.tab === state.activeTab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  const tabMot = panelEl("tab-motivation");
  const tabDrop = panelEl("tab-dropped");
  const tabTrail = panelEl("tab-trail");
  if (tabMot) tabMot.hidden = state.activeTab !== "motivation";
  if (tabDrop) tabDrop.hidden = state.activeTab !== "dropped";
  if (tabTrail) tabTrail.hidden = state.activeTab !== "trail";

  renderMotivationTab(frame);
  renderDroppedTab(frame, trail);
  renderTrailTab(trail);
}

function renderMotivationTab(frame) {
  const host = panelEl("tab-motivation");
  if (!host) return;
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

async function loadHiddenSnapshot(seq, page = 1) {
  const reqSession = state.session;
  const reqSeq = Number(seq);
  const reqPage = Math.max(1, Number(page) || 1);
  state.hiddenSeq = reqSeq;
  state.hiddenPage = reqPage;
  state.hiddenLoading = true;
  state.hiddenError = null;
  renderDrawer();
  try {
    const qs = new URLSearchParams({
      session: reqSession,
      seq: String(reqSeq),
      page: String(reqPage),
      page_size: String(state.hiddenPageSize),
    });
    const data = await apiJson(`/sam/context/hidden?${qs.toString()}`);
    if (
      state.session === reqSession &&
      state.hiddenSeq !== null &&
      Number(state.hiddenSeq) === reqSeq &&
      data.session_id === reqSession
    ) {
      state.hiddenResponse = data;
      state.hiddenPage = Number(data.page || reqPage);
      state.hiddenError = null;
    }
  } catch (err) {
    if (state.session === reqSession && state.hiddenSeq !== null && Number(state.hiddenSeq) === reqSeq) {
      state.hiddenError = (err && err.message) || "ошибка загрузки";
    }
    toast(`Ошибка загрузки скрытых #${seq}: ${err.message}`, "error");
  } finally {
    if (state.session === reqSession && state.hiddenSeq !== null && Number(state.hiddenSeq) === reqSeq) {
      state.hiddenLoading = false;
    }
    renderDrawer();
  }
}

function resetHiddenState() {
  state.hiddenSeq = null;
  state.hiddenPage = 1;
  state.hiddenResponse = null;
  state.hiddenLoading = false;
  state.hiddenError = null;
}

function resolveHiddenTabView(currentItems) {
  if (state.hiddenSeq === null) {
    const total = currentItems.length;
    const totalPages = Math.max(1, Math.ceil(total / state.hiddenPageSize));
    const page = Math.min(Math.max(1, state.hiddenPage), totalPages);
    state.hiddenPage = page;
    const items = currentItems.slice((page - 1) * state.hiddenPageSize, page * state.hiddenPageSize);
    return { kind: "ready", items, total, page, totalPages };
  }
  if (state.hiddenLoading) {
    return { kind: "loading" };
  }
  if (state.hiddenError) {
    return { kind: "error", message: `Ошибка загрузки снимка #${state.hiddenSeq}: ${state.hiddenError}` };
  }
  const resp = state.hiddenResponse;
  if (resp && Number(resp.seq) === Number(state.hiddenSeq) && resp.session_id === state.session) {
    const items = Array.isArray(resp.items) ? resp.items : [];
    const total = Number(resp.total ?? items.length);
    const page = Math.max(1, Number(resp.page || state.hiddenPage));
    const totalPages = Math.max(1, Number(resp.total_pages || Math.ceil(total / state.hiddenPageSize)));
    return { kind: "ready", items, total, page, totalPages };
  }
  return { kind: "unloaded", message: `Данные снимка #${state.hiddenSeq} ещё не загружены` };
}

function renderHiddenNotice(host, title, btnLabel, onRetry, onReset) {
  host.append(
    el(
      "div",
      { class: "ctx-box" },
      el("div", { class: "ctx-meta" }, title),
      el(
        "div",
        { class: "ctx-inline-tools" },
        el("button", { type: "button", class: "ctx-btn ctx-btn-xs ctx-btn-ice", onClick: onRetry }, btnLabel),
        el("button", { type: "button", class: "ctx-btn ctx-btn-xs", onClick: onReset }, "Текущий снимок")
      )
    )
  );
}

function renderHiddenItemsList(items) {
  const list = el("div", { class: "ctx-hidden-list" });
  for (const it of items) {
    const isIgnored = it.status === "ignored";
    const statusLabel = isIgnored ? "⊘ скрыто" : it.status === "archived" ? "📦 архив" : "✕ удалено";
    const reasonText =
      it.reason === "manual_inspector"
        ? "вручную"
        : it.ref_source === "last_llm_request"
        ? "прошлый ход"
        : it.reason || "скрыто";
    const fullPreview = String(it.preview || it.content || "").trim();
    const metaRow = el(
      "div",
      { class: "ctx-hidden-meta" },
      el("span", { class: `cm-ghost-badge ${isIgnored ? "is-ignored" : "is-deleted"}` }, statusLabel),
      el("span", { class: "cm-inlay-pin" }, `B${Number(it.compression_level ?? 0)}`),
      it.id ? el("span", { class: "cm-inlay-id" }, String(it.id).slice(0, 10)) : null,
      el("span", { class: "cm-inlay-meta" }, `[${it.role || "msg"}]`),
      el("span", { class: "cm-inlay-stats" }, reasonText),
      el("span", { class: "cm-inlay-stats" }, `${fmtNum(it.chars || 0)} зн`)
    );
    if (it.can_restore && state.hiddenSeq === null && it.id) {
      metaRow.append(
        el(
          "button",
          {
            type: "button",
            class: "cm-ghost-restore",
            title: "Вернуть блок в контекст треда",
            onClick: () => runThreadAction("unignore", { session_id: state.session, ids: [it.id] }),
          },
          "Вернуть"
        )
      );
    }
    list.append(
      el(
        "div",
        { class: `ctx-hidden-row ${isIgnored ? "is-ignored" : "is-deleted"}` },
        metaRow,
        el("div", { class: "ctx-hidden-preview", title: fullPreview }, fullPreview || "(без текста)")
      )
    );
  }
  return list;
}

function renderHiddenPager(page, totalPages) {
  const goPage = (nextPage) => {
    const clamped = Math.min(totalPages, Math.max(1, nextPage));
    if (state.hiddenSeq === null) {
      state.hiddenPage = clamped;
      renderDrawer();
    } else {
      loadHiddenSnapshot(state.hiddenSeq, clamped);
    }
  };
  return el(
    "div",
    { class: "ctx-hidden-pager" },
    el(
      "button",
      {
        type: "button",
        class: "ctx-btn ctx-btn-xs",
        disabled: page <= 1,
        onClick: () => goPage(page - 1),
      },
      "← Пред"
    ),
    el("span", { class: "ctx-meta mono" }, `Стр ${page} из ${totalPages}`),
    el(
      "button",
      {
        type: "button",
        class: "ctx-btn ctx-btn-xs",
        disabled: page >= totalPages,
        onClick: () => goPage(page + 1),
      },
      "След →"
    )
  );
}

function renderDroppedTab(frame, trail) {
  const host = panelEl("tab-dropped");
  if (!host) return;
  host.textContent = "";

  const currentItems = Array.isArray(frame.ghost_blocks)
    ? frame.ghost_blocks
    : Array.isArray(frame.dropped && frame.dropped.snapshot_hidden)
    ? frame.dropped.snapshot_hidden
    : [];
  const steps = (trail && trail.steps) || [];

  const resetToLive = () => {
    resetHiddenState();
    renderDrawer();
  };

  const sel = el("select", {
    class: "filter-sel mono-inp",
    "aria-label": "Снимок для просмотра скрытых блоков",
    onChange: (ev) => {
      const val = ev.target.value;
      if (val === "live") {
        resetToLive();
      } else {
        loadHiddenSnapshot(Number(val), 1);
      }
    },
  });
  const liveOpt = el("option", { value: "live" }, `Текущий снимок (${currentItems.length})`);
  if (state.hiddenSeq === null) liveOpt.selected = true;
  sel.append(liveOpt);
  for (const s of steps) {
    const hc = s.hidden_count ?? 0;
    const opt = el("option", { value: String(s.seq) }, `#${s.seq} · ${s.action} (${hc})`);
    if (state.hiddenSeq !== null && Number(state.hiddenSeq) === Number(s.seq)) opt.selected = true;
    sel.append(opt);
  }
  host.append(el("div", { class: "ctx-hidden-bar" }, sel));

  const view = resolveHiddenTabView(currentItems);
  if (view.kind === "loading") {
    host.append(el("div", { class: "ctx-empty" }, `Загрузка снимка #${state.hiddenSeq}…`));
    return;
  }
  if (view.kind === "error") {
    renderHiddenNotice(host, view.message, "Повторить", () => loadHiddenSnapshot(state.hiddenSeq, state.hiddenPage), resetToLive);
    return;
  }
  if (view.kind === "unloaded") {
    renderHiddenNotice(host, view.message, "Загрузить", () => loadHiddenSnapshot(state.hiddenSeq, state.hiddenPage), resetToLive);
    return;
  }

  if (!view.items.length) {
    host.append(
      el(
        "div",
        { class: "ctx-empty" },
        state.hiddenSeq === null ? "Нет скрытых или удалённых блоков в текущем снимке" : `В снимке #${state.hiddenSeq} нет скрытых блоков`
      )
    );
    return;
  }

  host.append(renderHiddenItemsList(view.items));
  if (view.totalPages > 1) {
    host.append(renderHiddenPager(view.page, view.totalPages));
  }
}

function renderTrailTab(trail) {
  const host = panelEl("tab-trail");
  if (!host) return;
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
    resetHiddenState();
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

const FOOT_ACTIONS = {
  "caret-up": () => {
    if (!state.compareOpen) {
      moveCaretLines(-1);
      focusEditor();
    }
  },
  "caret-down": () => {
    if (!state.compareOpen) {
      moveCaretLines(1);
      focusEditor();
    }
  },
  "fold-caret": () => {
    if (!state.compareOpen) {
      toggleFoldAtCaret();
      focusEditor();
    }
  },
  "sec-prev": () => {
    if (!state.compareOpen) jumpToSectionStep(-1);
  },
  "sec-next": () => {
    if (!state.compareOpen) jumpToSectionStep(1);
  },
  "kv-break": () => {
    jumpToKvBreak();
  },
  "fold-all": () => {
    if (!state.compareOpen) toggleFoldAllSections();
  },
  edit: () => {
    const ctx = getContextAtCaret();
    if (ctx && ctx.slot) openSlotModal(ctx.slot);
    else if (ctx && ctx.threadItem && ctx.threadItem.is_summary) openSummaryModal(ctx.threadItem);
    else toast("Поставь каретку на слот или сводку для правки", "warn");
  },
  "raw-text": () => {
    openRawSliceModal(getContextAtCaret());
  },
  compare: () => {
    setCompareOpen(!state.compareOpen);
  },
  search: () => {
    if (state.compareOpen && state.compareInstance) {
      const targetView = state.compareInstance.b || state.compareInstance;
      if (targetView) openSearchPanel(targetView);
    } else if (editorView) {
      focusEditor();
      openSearchPanel(editorView);
    }
  },
  inspector: () => {
    setDrawerOpen(!isDrawerOpen());
  },
  session: () => {
    const sel = $("session-select");
    if (sel) sel.focus();
  },
};

function wireFooterActions() {
  const kbdHint = $("ctx-kbd-hint");
  if (!kbdHint) return;
  kbdHint.addEventListener("mousedown", (ev) => {
    if (ev.target instanceof Element && ev.target.closest("button[data-foot-action]")) {
      ev.preventDefault();
    }
  });
  kbdHint.addEventListener("click", (ev) => {
    const btn = ev.target instanceof Element ? ev.target.closest("button[data-foot-action]") : null;
    if (!btn) return;
    const handler = FOOT_ACTIONS[btn.dataset.footAction];
    if (handler) handler();
  });
}

function handleModalKeydown(ev, backdrop) {
  if (ev.key === "Escape") {
    ev.preventDefault();
    ev.stopPropagation();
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
}

function handleSingleKeyShortcut(ev, ctx) {
  const key = ev.key;
  if (key === "/") {
    ev.preventDefault();
    if (editorView && editorView.hasFocus && !state.compareOpen) openSearchPanel(editorView);
    else $("session-select").focus();
  } else if (key === "]" || key === "[") {
    if (!state.compareOpen) {
      ev.preventDefault();
      jumpToSectionStep(key === "]" ? 1 : -1);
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
  } else if (key === "1" || key === "2" || key === "3") {
    ev.preventDefault();
    activateTab(key === "1" ? "motivation" : key === "2" ? "dropped" : "trail", true);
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
}

function handleGlobalKeydown(ev, clearMenu) {
  const backdrop = $("ctx-modal-backdrop");
  if (backdrop && !backdrop.hidden) {
    handleModalKeydown(ev, backdrop);
    return;
  }

  if (state.pendingConfirm) {
    if (ev.key === "y" || ev.key === "Y" || ev.key === "Enter") {
      ev.preventDefault();
      acceptConfirm();
    } else if (ev.key === "n" || ev.key === "N" || ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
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

  if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && (ev.key === "f" || ev.key === "F")) {
    if (!state.compareOpen && editorView) {
      ev.preventDefault();
      focusEditor();
      openSearchPanel(editorView);
    }
    return;
  }

  if (ev.defaultPrevented || ev.ctrlKey || ev.metaKey || ev.altKey || isTypingTarget(ev.target)) return;
  const t = ev.target;
  if (t instanceof Element && t.closest("button, a, summary, [role='button'], [role='menuitem'], [role='tab']") && (ev.key === " " || ev.key === "Enter")) {
    return;
  }

  handleSingleKeyShortcut(ev, getContextAtCaret());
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
  wireFooterActions();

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
      ev.stopPropagation();
      setClearMenuOpen(false, true);
    }
  });
  document.addEventListener("click", (ev) => {
    if (!clearMenu.hidden && !clearMenu.contains(ev.target) && !clearBtn.contains(ev.target)) {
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

  document.addEventListener("keydown", (ev) => handleGlobalKeydown(ev, clearMenu));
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
