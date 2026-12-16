/* Клиент каркаса SAM для страницы приложения: панели и хранилище через postMessage-мост.

   <script src="/static/shell/app-client.js"></script>
   SAMApp.openPanel({title: "Настройки", path: "settings.html"})   // страница приложения в панели
   SAMApp.openPanel({title: "Подсказка", html: "<p>...</p>"})        // разметка в панели (в своём фрейме)
   SAMApp.closePanel()
   await SAMApp.settings.get()                                       // настройки приложения
   await SAMApp.state.get() / await SAMApp.state.set(obj)            // JSON-состояние (до 1 МБ)
   await SAMApp.data.list()                                          // список файлов sam-data
   await SAMApp.data.get(path)                                       // {bytes: ArrayBuffer, contentType}
   await SAMApp.data.put(path, stringOrBytesOrBlob)                  // сохранить текст или бинарь (до 10 МБ)
   await SAMApp.data.delete(path)                                    // удалить файл

   В браузерном CSP-sandbox (origin = null) прямой fetch() к шлюзу блокируется CORS и SameSite=Strict;
   мост передаёт запросы родительскому app_view.html, который same-origin со шлюзом. */
(function () {
  const inShell = window.parent && window.parent !== window;
  let seq = 0;
  const pending = new Map();

  function send(msg, transfer) {
    if (inShell) window.parent.postMessage(msg, "*", transfer || []);
  }

  if (inShell) {
    window.addEventListener("message", (e) => {
      if (e.source !== window.parent) return;
      const d = e.data;
      if (!d || d.type !== "sam:rpc:result" || !pending.has(d.id)) return;
      const { resolve, reject } = pending.get(d.id);
      pending.delete(d.id);
      if (d.ok) resolve(d.value);
      else reject(new Error(d.error || "SAMApp RPC error"));
    });
  }

  function rpc(op, payload, transfer) {
    if (!inShell) return Promise.reject(new Error("SAMApp: страница открыта вне каркаса SAM"));
    const id = ++seq;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      send({ type: "sam:rpc", id, op, payload: payload || {} }, transfer);
    });
  }

  async function toBuffer(data) {
    if (data instanceof ArrayBuffer) return data;
    if (ArrayBuffer.isView(data)) return data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
    if (typeof Blob !== "undefined" && data instanceof Blob) return await data.arrayBuffer();
    if (typeof data === "string") return new TextEncoder().encode(data).buffer;
    return new TextEncoder().encode(JSON.stringify(data)).buffer;
  }

  window.SAMApp = {
    inShell,
    openPanel(opts) {
      const o = opts || {};
      send({ type: "sam:openPanel", title: o.title || "", path: o.path, html: o.html });
    },
    closePanel() { send({ type: "sam:closePanel" }); },
    settings: {
      get: () => rpc("settings.get"),
    },
    state: {
      get: () => rpc("state.get"),
      set: (value) => rpc("state.set", { value }),
    },
    data: {
      list: () => rpc("data.list"),
      get: (path) => rpc("data.get", { path }),
      put: async (path, data) => {
        const buf = await toBuffer(data);
        return rpc("data.put", { path, bytes: buf }, [buf]);
      },
      delete: (path) => rpc("data.delete", { path }),
    },
  };
})();
