/* The only place that talks to pywebview. Everything else uses this object. */
(() => {
  const UI = window.Silico;
  const handlers = new Set();
  let started = false;
  let pollTimer = null;
  let pollDelay = 220;
  let draining = false;

  function apiReady() {
    const api = window.pywebview && window.pywebview.api;
    // pywebview creates the empty `api` object before finish.js adds the
    // methods and dispatches `pywebviewready`; waiting for the object alone
    // races with that injection.
    return Boolean(api && Object.keys(api).length > 0);
  }

  function ready() {
    return new Promise((resolve, reject) => {
      if (apiReady()) {
        resolve();
        return;
      }
      let settled = false;
      let poll = null;
      const cleanUp = () => {
        clearTimeout(timer);
        clearInterval(poll);
        window.removeEventListener("pywebviewready", done);
      };
      const finish = () => {
        if (settled || !apiReady()) return;
        settled = true;
        cleanUp();
        resolve();
      };
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanUp();
        reject(new Error("桌面桥接没有加载完成，请重新打开 Silico"));
      }, 20_000);
      function done() {
        finish();
      }
      window.addEventListener("pywebviewready", done);
      poll = setInterval(finish, 50);
    });
  }

  function errorOf(error) {
    if (!error) return "未知错误";
    if (typeof error === "string") return error;
    if (error.message) return String(error.message);
    if (error.error) return String(error.error);
    try {
      return JSON.stringify(error);
    } catch (_) {
      return String(error);
    }
  }

  async function invoke(method, ...args) {
    await ready();
    const fn = window.pywebview && window.pywebview.api && window.pywebview.api[method];
    if (typeof fn !== "function") throw new Error(`桥接缺少方法 ${method}`);
    let response;
    try {
      response = await fn(...args);
    } catch (error) {
      throw new Error(errorOf(error));
    }
    if (response && typeof response === "object" && "ok" in response) {
      if (!response.ok) {
        const failure = new Error(response.error || "操作失败");
        failure.kind = response.kind;
        throw failure;
      }
      return response.data;
    }
    return response;
  }

  async function drain() {
    if (draining) return;
    if (!apiReady() || typeof window.pywebview.api.drain_events !== "function") return;
    draining = true;
    try {
      const events = await window.pywebview.api.drain_events();
      if (!Array.isArray(events)) return;
      for (const event of events) {
        for (const handler of handlers) {
          try {
            handler(event);
          } catch (error) {
            console.error("event handler failed", error);
          }
        }
      }
    } catch (_) {
      /* a transient bridge error must not stop the poll loop */
    } finally {
      draining = false;
    }
  }

  function loop() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      await drain();
      loop();
    }, pollDelay);
  }

  function start() {
    if (started) return;
    started = true;
    ready()
      .then(() => loop())
      .catch(() => {});
  }

  function setRate(fast) {
    pollDelay = fast ? 40 : 220;
  }

  function onEvent(handler) {
    handlers.add(handler);
    return () => handlers.delete(handler);
  }

  UI.bridge = {
    branchPreview: (id) => invoke("branch_preview", id),
    bootstrap: () => invoke("bootstrap"),
    chooseWorkspace: (path) => invoke("choose_workspace", path),
    compact: (instructions) => invoke("compact", instructions),
    compactionPreview: () => invoke("compaction_preview"),
    copyImage: (mime, data) => invoke("copy_image", mime, data),
    copyText: (text) => invoke("copy_text", text),
    createSession: (agent, cwd) => invoke("create_session", agent, cwd),
    drain,
    followUp: (text, images) => invoke("follow_up", text, images),
    inputState: (id) => invoke("input_state", id),
    invoke,
    listProjects: (agent) => invoke("list_projects", agent),
    listSessions: (cwd, agent) => invoke("list_sessions", cwd, agent),
    onEvent,
    openExternal: (url) => invoke("open_external", url),
    openSession: (cwd, id) => invoke("open_session", cwd, id),
    saveApiKey: (provider, key) => invoke("save_api_key", provider, key),
    say: (text, skill, images) => invoke("say", text, skill, images),
    setModel: (model) => invoke("set_model", model),
    setRate,
    setThinking: (level) => invoke("set_thinking_level", level),
    start,
    state: () => invoke("state"),
    steer: (text, images) => invoke("steer", text, images),
    switchBranch: (id, summarize, instructions) =>
      invoke("switch_branch", id, summarize, instructions),
    workspace: (path) => invoke("workspace", path),
  };
})();
