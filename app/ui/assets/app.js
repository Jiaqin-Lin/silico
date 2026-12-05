/* The desktop page. Rendering is string templates + event delegation; all
   state that matters lives on the Python side and arrives as snapshots. */
(() => {
  const U = window.Silico.util;
  const bridge = window.Silico.bridge;
  const { escapeHtml, attr, icon } = U;

  const $ = (id) => document.getElementById(id);
  const el = {
    bootScreen: $("boot-screen"),
    bootMessage: $("boot-message"),
    bootRetry: $("boot-retry"),
    agentScreen: $("agent-screen"),
    agentGrid: $("agent-grid"),
    agentsBack: $("agents-back"),
    shell: $("shell"),
    sidebarAgent: $("sidebar-agent"),
    sidebarAgentDot: $("sidebar-agent-dot"),
    projectList: $("project-list"),
    agentSwitch: $("agent-switch"),
    backToAgents: $("back-to-agents"),
    brandBtn: $("brand-btn"),
    chatBreadcrumb: $("chat-breadcrumb"),
    chatTitle: $("chat-title"),
    compactBtn: $("compact-btn"),
    contextRingWrap: $("context-ring-wrap"),
    contextRing: $("context-ring"),
    contextTip: $("context-tip"),
    runBanner: $("run-banner"),
    runLabel: $("run-label"),
    compactionProgress: $("compaction-progress"),
    compactionLabel: $("compaction-label"),
    transcript: $("transcript"),
    messageList: $("message-list"),
    emptyState: $("empty-state"),
    emptyAddWorkspace: $("empty-add-workspace"),
    streamLive: $("stream-live"),
    liveName: $("live-name"),
    liveThinking: $("live-thinking"),
    liveText: $("live-text"),
    queueStrip: $("queue-strip"),
    attachmentStrip: $("attachment-strip"),
    composer: $("composer"),
    input: $("composer-input"),
    addWorkspace: $("add-workspace"),
    attachBtn: $("attach-btn"),
    skillBtn: $("skill-btn"),
    activeSkill: $("active-skill"),
    modelBtn: $("model-btn"),
    modelLabel: $("model-label"),
    thinkingBtn: $("thinking-btn"),
    thinkingLabel: $("thinking-label"),
    followupBtn: $("followup-btn"),
    sendBtn: $("send-btn"),
    sendLabel: $("send-label"),
    keyHint: $("key-hint"),
    sendHint: $("send-hint"),
    composerMode: $("composer-mode"),
    fileInput: $("file-input"),
    edgeBtn: $("edge-btn"),
    edgeCount: $("edge-count"),
    drawerLayer: $("drawer-layer"),
    drawerScrim: $("drawer-scrim"),
    drawer: $("drawer"),
    drawerClose: $("drawer-close"),
    drawerCount: $("drawer-count"),
    entryList: $("entry-list"),
    modalLayer: $("modal-layer"),
    modalScrim: $("modal-scrim"),
    modal: $("modal"),
    popupLayer: $("popup-layer"),
    toastLayer: $("toast-layer"),
    lightbox: $("lightbox"),
    lightboxImg: $("lightbox-img"),
    lightboxClose: $("lightbox-close"),
    settingsFab: $("settings-fab"),
    chatSettings: $("chat-settings"),
    keyBanner: $("key-banner"),
    keyBannerText: $("key-banner-text"),
    keyBannerBtn: $("key-banner-btn"),
  };

  const state = {
    screen: "boot",
    agents: [],
    models: [],
    providers: [],
    keyStoreError: null,
    thinkingLevels: [],
    agent: null,
    project: null,
    projects: [],
    snapshot: null,
    session: null,
    running: false,
    starting: false,
    queuing: false,
    compacting: false,
    activeTool: null,
    attachments: [],
    activeSkill: null,
    queues: new Map(),
    expanded: new Set(),
    live: null,
    drawerOpen: false,
    modalOpen: false,
    popup: null,
    refreshTimer: null,
    refreshing: false,
    refreshAgain: false,
    queueTimer: null,
    initialized: false,
  };

  const LS = {
    read(key, fallback) {
      try {
        const raw = window.localStorage.getItem(key);
        return raw == null ? fallback : JSON.parse(raw);
      } catch (_) {
        return fallback;
      }
    },
    write(key, value) {
      try {
        window.localStorage.setItem(key, JSON.stringify(value));
      } catch (_) {
        /* private mode is allowed to reject persistence */
      }
    },
  };

  /* ---------- boot ---------- */

  async function boot() {
    if (!state.initialized) {
      U.hydrateIcons(document);
      bindEvents();
      bridge.onEvent(handleEvent);
      bridge.start();
      state.initialized = true;
    }
    el.bootRetry.hidden = true;
    el.bootMessage.classList.remove("error");
    el.bootMessage.textContent = "正在准备本地运行时…";
    try {
      const data = await bridge.bootstrap();
      applyBootstrap(data);
      if (!state.agents.length) throw new Error("这个版本里没有可用的智能体");
      renderAgents();
      showScreen("agents");
    } catch (error) {
      el.bootMessage.classList.add("error");
      el.bootMessage.textContent = `${error.message || error}\n\n请检查 providers.yaml、models.yaml，然后点重试。`;
      el.bootRetry.hidden = false;
    }
  }

  function applyBootstrap(data) {
    state.agents = data.agents || [];
    if (Array.isArray(data.models)) state.models = data.models;
    if (Array.isArray(data.providers)) state.providers = data.providers;
    state.keyStoreError = data.key_store_error || null;
    state.thinkingLevels = data.thinking_levels || state.thinkingLevels;
    renderKeyBanner();
  }

  function showScreen(name) {
    state.screen = name;
    el.bootScreen.hidden = name !== "boot";
    el.agentScreen.hidden = name !== "agents";
    el.shell.hidden = name !== "chat";
    el.edgeBtn.hidden = name !== "chat" || !state.session;
    el.settingsFab.hidden = name === "chat" || name === "boot";
    if (name === "agents") {
      el.agentsBack.hidden = !state.session;
      renderAgents();
    }
    if (name === "chat") {
      renderHeader();
      renderProjects();
      syncEmptyState();
      syncComposer();
    }
  }

  function renderKeyBanner() {
    if (!el.keyBanner) return;
    const providers = state.providers || [];
    const models = state.models || [];
    if (!providers.length) {
      el.keyBanner.hidden = true;
      return;
    }
    const usable = models.filter((model) => model.available !== false);
    if (usable.length) {
      el.keyBanner.hidden = true;
      return;
    }
    const configured = providers.filter((provider) => provider.configured).length;
    el.keyBannerText.textContent = configured
      ? "当前模型还没有对应的 API Key，配置后才能发送"
      : "还没有配置 API Key · 填入后才能使用模型";
    el.keyBanner.hidden = false;
  }

  function modelAvailable(model) {
    if (!model) return false;
    if (!state.models.length) return true;
    const found = state.models.find((item) => item.model === model);
    return found ? found.available !== false : true;
  }

  function anyModelAvailable() {
    return !state.models.length || state.models.some((model) => model.available !== false);
  }

  function renderAgents() {
    el.agentGrid.innerHTML = state.agents
      .map((agent) => {
        const hue = U.agentHue(agent.id);
        return `<button class="agent-card" data-agent-id="${attr(agent.id)}" style="--hue:${hue}">
          <div class="agent-topline">
            <span class="agent-icon">${escapeHtml(U.agentInitial(agent.name))}</span>
            <span class="agent-arrow">${icon("arrow-right", 16)}</span>
          </div>
          <div>
            <div class="agent-name">${escapeHtml(agent.name)}</div>
            <div class="agent-desc">${escapeHtml(agent.description || "没有描述")}</div>
          </div>
        </button>`;
      })
      .join("");
    renderKeyBanner();
  }

  function chooseAgent(agentId) {
    const agent = state.agents.find((item) => item.id === agentId);
    if (!agent) return;
    state.agent = agent;
    LS.write("silico.agent", agent.id);
    clearAgentDependent();
    showScreen("chat");
    restoreAgent().catch((error) => toast(error.message || error, "error"));
  }

  function clearAgentDependent() {
    state.snapshot = null;
    state.session = null;
    state.project = null;
    state.projects = [];
    state.queues.clear();
    state.live = null;
    resetComposer();
    renderProjects();
    renderQueueStrip();
    renderMessages();
    renderRing();
    renderLive();
    syncEmptyState();
  }

  async function restoreAgent() {
    if (!state.agent) return;
    await refreshProjects();
    const last = lastSessionFor(state.agent.id);
    if (last) {
      const group = state.projects.find((item) => item.path === last.cwd);
      const found = group && group.sessions.some((item) => item.id === last.id);
      if (found) {
        await openSession(last.cwd, last.id);
        return;
      }
    }
    /* Landing in the newest conversation keeps the picker to one click;
       starting a fresh one stays an explicit + action. */
    const recent = state.projects.find((group) => group.sessions.length);
    if (recent) {
      await openSession(recent.path, recent.sessions[0].id);
      return;
    }
    el.input.focus();
  }

  /* ---------- projects ---------- */

  async function refreshProjects() {
    if (!state.agent) return;
    let groups = [];
    try {
      groups = await bridge.listProjects(state.agent.id);
    } catch (_) {
      /* the remembered workspaces still render when discovery fails */
    }
    mergeProjects(Array.isArray(groups) ? groups : []);
    renderProjects();
    syncEmptyState();
  }

  function mergeProjects(groups) {
    const incoming = new Map(groups.map((group) => [group.path, group]));
    const next = [];
    for (const group of state.projects) {
      const fresh = incoming.get(group.path);
      if (fresh) {
        next.push(fresh);
        incoming.delete(group.path);
      } else {
        next.push(group);
      }
    }
    next.unshift(...incoming.values());
    const additions = [];
    for (const path of rememberedWorkspaces()) {
      if (next.some((group) => group.path === path)) continue;
      additions.push({ path, name: workspaceName(path), sessions: [] });
    }
    next.unshift(...additions);
    state.projects = next;
    mergeCurrentSession();
  }

  function mergeCurrentSession() {
    if (!state.session) return;
    const path = state.session.cwd;
    let group = state.projects.find((item) => item.path === path);
    if (!group) {
      group = { path, name: workspaceName(path), sessions: [] };
      state.projects.unshift(group);
    }
    const existing = group.sessions.find((item) => item.id === state.session.id);
    if (existing) {
      existing.title = state.session.title || existing.title;
      existing.updated_at = state.session.updated_at || existing.updated_at;
    } else {
      group.sessions = [
        {
          id: state.session.id,
          agent: state.session.agent,
          cwd: state.session.cwd,
          title: state.session.title || "新对话",
          created_at: state.session.created_at,
          updated_at: state.session.updated_at,
        },
        ...group.sessions,
      ];
    }
    state.project = path;
  }

  function renderProjects() {
    if (!state.agent) {
      el.projectList.innerHTML = "";
      return;
    }
    if (!state.projects.length) {
      el.projectList.innerHTML = `<div class="session-empty">还没有工作目录。<br />点输入框上方的 + 添加一个。</div>`;
      return;
    }
    el.projectList.innerHTML = state.projects
      .map((group) => {
        const sessions = Array.isArray(group.sessions) ? group.sessions : [];
        const activeGroup = state.session
          ? state.session.cwd === group.path
          : state.project === group.path;
        const rows = sessions.length
          ? sessions.map((session) => sessionRow(session, group)).join("")
          : `<div class="project-empty">还没有对话</div>`;
        return `<section class="project-group ${activeGroup ? "is-active" : ""}" data-project-path="${attr(group.path)}">
          <div class="project-head">
            <button class="project-open" data-project-open="${attr(group.path)}" title="${attr(group.path)}">
              <span class="icon-slot tiny">${icon("folder", 12)}</span>
              <span class="project-name">${escapeHtml(group.name || workspaceName(group.path))}</span>
            </button>
            <button class="project-new" data-project-new="${attr(group.path)}" title="在这个目录新开对话">${icon("plus", 12)}</button>
          </div>
          <div class="project-sessions">${rows}</div>
        </section>`;
      })
      .join("");
    enhanceSessionMarquees();
  }

  function sessionRow(session, group) {
    const active = state.session && session.id === state.session.id;
    const title = escapeHtml(session.title || "新对话");
    const full = attr(session.title || "新对话");
    return `<button class="session-item ${active ? "active" : ""}" data-session-id="${attr(session.id)}" data-project-path="${attr(group.path)}" title="${full}">
      <span class="session-title"><span class="session-title-inner">
        <span class="session-title-copy">${title}</span><span class="session-title-copy" aria-hidden="true">${title}</span>
      </span></span>
      <span class="session-time">${U.timeAgo(session.updated_at)}</span>
    </button>`;
  }

  function enhanceSessionMarquees() {
    el.projectList.querySelectorAll(".session-item").forEach((item) => {
      const title = item.querySelector(".session-title");
      const copy = item.querySelector(".session-title-copy");
      if (!title || !copy) return;
      if (copy.scrollWidth - 44 > title.clientWidth) {
        item.classList.add("marquee");
        const seconds = Math.max(5, Math.min(16, copy.scrollWidth / 34));
        item.style.setProperty("--marquee-duration", `${seconds.toFixed(1)}s`);
      }
      if (item.classList.contains("active")) {
        requestAnimationFrame(() => item.scrollIntoView({ block: "nearest" }));
      }
    });
  }

  function workspaceName(path) {
    const trimmed = String(path || "").replace(/[\\/]+$/, "");
    const parts = trimmed.split(/[\\/]/);
    return parts[parts.length - 1] || trimmed || "工作目录";
  }

  function rememberedWorkspaces() {
    const recent = LS.read("silico.workspaces", []);
    if (!Array.isArray(recent)) return [];
    return recent.filter((item) => typeof item === "string" && item);
  }

  function rememberWorkspace(path) {
    LS.write("silico.workspace", path);
    const next = [path, ...rememberedWorkspaces().filter((item) => item !== path)].slice(0, 8);
    LS.write("silico.workspaces", next);
  }

  function lastSessionFor(agentId) {
    const map = LS.read("silico.lastSessions", {});
    if (!map || typeof map !== "object" || Array.isArray(map)) return null;
    const value = map[agentId];
    if (!value || typeof value.cwd !== "string" || typeof value.id !== "string") return null;
    return value;
  }

  function rememberLastSession(session) {
    if (!session || !session.id || !session.cwd) return;
    const agent = session.agent || (state.agent && state.agent.id);
    if (!agent) return;
    const map = LS.read("silico.lastSessions", {});
    const next = map && typeof map === "object" && !Array.isArray(map) ? { ...map } : {};
    next[agent] = { cwd: session.cwd, id: session.id };
    LS.write("silico.lastSessions", next);
  }

  /* ---------- sessions ---------- */

  async function openSession(path, sessionId, keepDraft = false) {
    if (state.running || state.starting) {
      toast("这一轮还在运行，结束后再切换会话", "info");
      return;
    }
    try {
      const snapshot = await bridge.openSession(path, sessionId);
      rememberWorkspace(path);
      applySnapshot(snapshot, { scroll: true, resetComposer: !keepDraft });
      await refreshProjects();
    } catch (error) {
      toast(error.message || error, "error");
    }
  }

  async function createSessionIn(path, keepDraft = false) {
    if (!state.agent) return;
    if (state.running || state.starting) {
      toast("这一轮还在运行，结束后再新开对话", "info");
      return;
    }
    try {
      const snapshot = await bridge.createSession(state.agent.id, path);
      rememberWorkspace(path);
      applySnapshot(snapshot, { scroll: true, resetComposer: !keepDraft });
      await refreshProjects();
      el.input.focus();
    } catch (error) {
      toast(error.message || error, "error");
    }
  }

  async function enterProject(path) {
    await refreshProjects();
    if (state.session && state.session.cwd === path) {
      el.input.focus();
      return;
    }
    const group = state.projects.find((item) => item.path === path);
    const latest = group && group.sessions.length ? group.sessions[0] : null;
    /* Adding a workspace is a detour on the way to asking; the draft typed
       before the picker opened is still the message the user meant to send. */
    if (latest) {
      await openSession(path, latest.id, true);
    } else {
      await createSessionIn(path, true);
    }
  }

  function newSession() {
    const path =
      (state.session && state.session.cwd) ||
      state.project ||
      (state.projects[0] && state.projects[0].path);
    if (!path) {
      openAddWorkspace();
      return;
    }
    if (state.running || state.starting) {
      toast("这一轮还在运行，结束后再新开对话", "info");
      return;
    }
    if (state.session && state.session.cwd === path && state.snapshot && !state.snapshot.entries.length) {
      toast("当前已经是新会话", "info");
      el.input.focus();
      return;
    }
    createSessionIn(path);
  }

  function switchAgent() {
    if (state.running || state.starting) {
      toast("这一轮还在运行，结束后再切换智能体", "info");
      return;
    }
    showScreen("agents");
  }

  /* ---------- add workspace ---------- */

  function openAddWorkspace() {
    if (!state.agent) return;
    if (state.running || state.starting) {
      toast("这一轮还在运行，结束后再添加工作目录", "info");
      return;
    }
    const recent = rememberedWorkspaces();
    const last = LS.read("silico.workspace", "");
    const initial = typeof last === "string" ? last : "";
    const chips = recent
      .map(
        (path) => `<button type="button" class="recent-chip" data-workspace="${attr(path)}" title="${attr(path)}">
          ${icon("clock", 11)}<span>${escapeHtml(U.shortPath(path))}</span>
        </button>`,
      )
      .join("");
    openModal(
      `<div class="modal-head">
        <div>
          <div class="modal-kicker">工作目录</div>
          <h2 class="modal-title">添加一个工作目录</h2>
          <p class="modal-sub">会话、文件和工具都以这个目录为根。添加后会出现在左侧的项目列表里；不会复制或移动任何文件。</p>
        </div>
        <button class="icon-btn modal-close" data-close-modal="1" title="关闭">${icon("close", 16)}</button>
      </div>
      <div class="modal-body">
        <label class="field-label" for="add-workspace-input">目录</label>
        <div class="workspace-path-row">
          <input id="add-workspace-input" class="path-input" type="text" spellcheck="false" autocomplete="off"
            placeholder="/Users/you/Documents/project" value="${attr(initial)}" />
          <button id="add-workspace-browse" class="secondary-btn" type="button">浏览…</button>
        </div>
        <div id="add-workspace-recent" class="recent-workspaces">${chips}</div>
        <div id="add-workspace-hint" class="workspace-hint"></div>
      </div>
      <div class="modal-foot">
        <button class="secondary-btn" data-close-modal="1">取消</button>
        <button id="add-workspace-submit" class="primary-btn">添加并进入 ${icon("arrow-right", 14)}</button>
      </div>`,
    );
    const input = $("add-workspace-input");
    const hint = $("add-workspace-hint");
    const button = $("add-workspace-submit");
    const run = () => addWorkspace(input, hint, button);
    button.addEventListener("click", run);
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      run();
    });
    $("add-workspace-browse").addEventListener("click", async () => {
      try {
        const chosen = await bridge.chooseWorkspace(
          input.value.trim() || LS.read("silico.workspace", "") || "",
        );
        if (!chosen) return;
        input.value = chosen;
        hint.className = "workspace-hint";
        hint.textContent = "";
        input.focus();
      } catch (error) {
        hint.className = "workspace-hint error";
        hint.textContent = error.message || String(error);
      }
    });
    $("add-workspace-recent").addEventListener("click", (event) => {
      const chip = event.target.closest("[data-workspace]");
      if (!chip) return;
      input.value = chip.dataset.workspace;
      input.focus();
    });
    setTimeout(() => {
      input.focus();
      input.select();
    }, 60);
  }

  async function addWorkspace(input, hint, button) {
    if (button.disabled) return;
    const path = input.value.trim();
    if (!path) {
      hint.className = "workspace-hint error";
      hint.textContent = "工作目录路径不能为空";
      input.focus();
      return;
    }
    const label = button.innerHTML;
    button.disabled = true;
    button.innerHTML = `<span class="spinner"></span> 正在检查`;
    hint.className = "workspace-hint ok";
    hint.textContent = "正在检查目录…";
    try {
      const info = await bridge.workspace(path);
      rememberWorkspace(info.path);
      closeModal();
      await enterProject(info.path);
    } catch (error) {
      hint.className = "workspace-hint error";
      hint.textContent = error.message || String(error);
      button.disabled = false;
      button.innerHTML = label;
    }
  }

  function syncEmptyState() {
    if (!el.emptyAddWorkspace) return;
    el.emptyAddWorkspace.hidden = Boolean(state.session || state.project);
  }

  /* ---------- snapshots ---------- */

  function applySnapshot(snapshot, options = {}) {
    const previousId = state.session && state.session.id;
    const sameSession = Boolean(previousId && snapshot && snapshot.session && previousId === snapshot.session.id);
    const previousCount = state.snapshot && state.snapshot.messages ? state.snapshot.messages.length : 0;
    const nearBottom = isNearBottom();
    const previousTop = el.transcript.scrollTop;

    state.snapshot = snapshot;
    state.session = snapshot.session;
    state.running = Boolean(snapshot.running);
    document.body.classList.toggle("is-running", state.running);
    if (!state.agent) {
      state.agent =
        state.agents.find((item) => item.id === snapshot.session.agent) || {
          id: snapshot.session.agent,
          name: snapshot.session.agent,
          description: "",
        };
    }
    state.project = snapshot.session.cwd;
    rememberLastSession(state.session);
    if (snapshot.models && snapshot.models.length) state.models = snapshot.models;
    if (!state.thinkingLevels.length) {
      state.thinkingLevels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
    }

    if (!sameSession) {
      state.expanded.clear();
      state.live = null;
      state.queues.clear();
      if (options.resetComposer) resetComposer();
    }
    if (state.activeSkill && !snapshot.skills.some((skill) => skill.name === state.activeSkill)) {
      state.activeSkill = null;
    }

    mergeCurrentSession();
    renderHeader();
    renderProjects();
    syncEmptyState();
    renderMessages({ nearBottom, previousTop, forceBottom: options.scroll });
    renderRing();
    syncComposer();
    renderQueueStrip();
    renderLive();
    updateEdgeCount();
    updateRunBanner();
    bridge.setRate(state.running || state.compacting);
    if (sameSession && nearBottom && snapshot.messages && snapshot.messages.length > previousCount) {
      scrollToBottom(false);
    }
    if (!sameSession && options.scroll) {
      U.nextFrame(() => scrollToBottom(false));
    }
  }

  function renderHeader() {
    const agent = state.agent || { name: "Silico", id: "silico" };
    const hue = U.agentHue(agent.id);
    const title = (state.session && state.session.title) || "新对话";
    el.chatTitle.textContent = title;
    el.chatTitle.title = title === "新对话" ? "" : title;
    const path = (state.session && state.session.cwd) || state.project || "";
    const label = path ? workspaceName(path) : "未选择工作目录";
    el.chatBreadcrumb.innerHTML = `<span class="accent">${escapeHtml(agent.name)}</span><span>·</span><span title="${attr(path)}">${escapeHtml(label)}</span>`;
    el.sidebarAgent.textContent = agent.name;
    el.sidebarAgentDot.style.setProperty("--hue", hue);
    el.liveName.textContent = agent.name;
    const avatar = el.streamLive.querySelector(".agent-avatar");
    if (avatar) {
      avatar.style.setProperty("--hue", hue);
      avatar.textContent = U.agentInitial(agent.name);
    }
  }

  function renderRing() {
    const context = state.snapshot && state.snapshot.context;
    const tokens = context ? Number(context.tokens) || 0 : 0;
    const windowSize = context && context.window ? Number(context.window) : null;
    const percent = windowSize ? Math.min(1, tokens / windowSize) : 0;
    const radius = 10;
    const circumference = 2 * Math.PI * radius;
    const dash = circumference * percent;
    const klass = percent >= 0.9 ? "danger" : percent >= 0.72 ? "warn" : "";
    el.contextRing.innerHTML = `<svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true">
      <circle class="ring-track" cx="13" cy="13" r="${radius}" fill="none" stroke-width="2.4"></circle>
      <circle class="ring-fill ${klass}" cx="13" cy="13" r="${radius}" fill="none" stroke-width="2.4"
        stroke-linecap="round" stroke-dasharray="${circumference.toFixed(2)}"
        stroke-dashoffset="${(circumference - dash).toFixed(2)}"
        transform="rotate(-90 13 13)"></circle>
    </svg>`;
    const usage = context ? context.usage || {} : {};
    const totalInput =
      (Number(usage.input_tokens) || 0) +
      (Number(usage.cache_read_tokens) || 0) +
      (Number(usage.cache_write_tokens) || 0);
    const rows = [
      `<div class="tip-head">上下文窗口</div>`,
      `<div class="tip-row"><span>已用</span><span>${U.formatTokens(tokens)}${windowSize ? ` / ${U.formatTokens(windowSize)}` : ""}</span></div>`,
      `<div class="tip-row"><span>占比</span><span>${windowSize ? U.formatPercent(tokens / windowSize) : "未设置窗口"}</span></div>`,
      `<div class="tip-row"><span>预留回复</span><span>${U.formatTokens(context ? context.reserve_tokens : 0)}</span></div>`,
      `<div class="tip-row"><span>累计输入</span><span>${U.formatTokens(totalInput)}</span></div>`,
      `<div class="tip-row"><span>累计输出</span><span>${U.formatTokens(usage.output_tokens || 0)}</span></div>`,
    ];
    if (usage.cache_read_tokens) {
      rows.push(
        `<div class="tip-row"><span>缓存读取</span><span>${U.formatTokens(usage.cache_read_tokens)}</span></div>`,
      );
    }
    if (usage.cache_write_tokens) {
      rows.push(
        `<div class="tip-row"><span>缓存写入</span><span>${U.formatTokens(usage.cache_write_tokens)}</span></div>`,
      );
    }
    if (context && context.cache_hit_rate != null) {
      rows.push(
        `<div class="tip-row"><span>缓存命中</span><span>${U.formatPercent(context.cache_hit_rate)}</span></div>`,
      );
    }
    if (usage.cost_usd != null) {
      rows.push(`<div class="tip-row"><span>累计成本</span><span>$${Number(usage.cost_usd).toFixed(4)}</span></div>`);
    }
    el.contextTip.innerHTML = rows.join("");
    el.contextRingWrap.dataset.tip = windowSize
      ? `上下文 ${U.formatPercent(tokens / windowSize)}`
      : `${U.formatTokens(tokens)} tokens`;
  }

  function renderMessages({ nearBottom = true, previousTop = 0, forceBottom = false } = {}) {
    const messages = state.snapshot && state.snapshot.messages ? state.snapshot.messages : [];
    el.messageList.innerHTML = messages.map(renderMessage).join("");
    enhanceMarkdown(el.messageList);
    el.emptyState.hidden = messages.length > 0 || Boolean(state.live);
    if (forceBottom) {
      scrollToBottom(false);
    } else if (nearBottom) {
      scrollToBottom(false);
    } else {
      el.transcript.scrollTop = previousTop;
    }
    updateEdgeCount();
  }

  function renderMessage(message) {
    if (message.kind === "user") return renderUserMessage(message);
    if (message.kind === "assistant") return renderAssistantMessage(message);
    if (message.kind === "compaction") return renderCompaction(message);
    if (message.kind === "branch_summary") return renderBranchSummary(message);
    if (message.kind === "notice") return renderNotice(message);
    return "";
  }

  function renderUserMessage(message) {
    return `<article class="message message-user" id="msg-${attr(message.id)}" data-message-id="${attr(message.id)}">
      <div class="bubble">
        ${message.skill ? skillChip(message.skill) : ""}
        ${message.text ? `<div class="user-text">${escapeHtml(message.text)}</div>` : ""}
        ${renderImages(message.images)}
      </div>
      <div class="meta-row">
        <span>${U.clockTime(message.timestamp)}</span>
        ${message.copy_text ? copyButton(message.id, "复制") : ""}
      </div>
    </article>`;
  }

  function renderAssistantMessage(message) {
    const agent = state.agent || { name: "Silico", id: "silico" };
    const hue = U.agentHue(agent.id);
    const thinking = message.thinking
      ? `<details class="thinking" data-detail-key="${attr(`${message.id}:thinking`)}" ${openAttr(message.id, "thinking")}>
          <summary>${icon("chevron-right", 12, "chev")}${icon("brain", 12)}<span>思考</span><span>${U.formatChars(message.thinking.length)}</span></summary>
          <div class="thinking-text md">${message.thinking_html || escapeHtml(message.thinking)}</div>
        </details>`
      : "";
    const body = message.text ? `<div class="md">${message.html || escapeHtml(message.text)}</div>` : "";
    const tools = message.tool_calls.length
      ? `<div class="tool-stack">${message.tool_calls.map((call) => renderToolCall(message, call)).join("")}</div>`
      : "";
    const loaded = message.loaded_skills.length
      ? `<div class="loaded-skills"><span class="loaded-label">已加载技能</span>${message.loaded_skills
          .map((name) => skillChip(name, true))
          .join("")}</div>`
      : "";
    const error = message.error_message
      ? `<div class="error-card">${icon("alert", 14)}<div>${escapeHtml(message.error_message)}</div></div>`
      : "";
    const empty =
      !message.text && !message.thinking && !message.tool_calls.length && !message.error_message
        ? `<div class="tool-pending">模型没有返回内容</div>`
        : "";
    const tags = [];
    if (message.stop_reason === "error") tags.push(`<span class="status-tag error">请求失败</span>`);
    else if (message.stop_reason === "aborted") tags.push(`<span class="status-tag">已中止</span>`);
    else if (message.stop_reason === "length") tags.push(`<span class="status-tag warn">输出被截断</span>`);
    const usage = message.usage || {};
    const cacheTotal =
      (Number(usage.input_tokens) || 0) +
      (Number(usage.cache_read_tokens) || 0) +
      (Number(usage.cache_write_tokens) || 0);
    const cacheHit =
      message.cache_hit_rate != null && (usage.cache_read_tokens || usage.cache_write_tokens)
        ? `<span class="meta-dot">·</span><span title="缓存命中率 ${U.formatPercent(message.cache_hit_rate)}（${U.formatTokens(usage.cache_read_tokens || 0)} / ${U.formatTokens(cacheTotal)} tokens）">缓存命中 ${U.formatPercent(message.cache_hit_rate)}</span>`
        : "";
    const meta = [
      `<span>${U.clockTime(message.timestamp)}</span>`,
      message.model ? `<span class="meta-dot">·</span><span title="${attr(message.model)}">${escapeHtml(U.modelId(message.model))}</span>` : "",
      usage.total_tokens ? `<span class="meta-dot">·</span><span>${U.formatTokens(usage.total_tokens)} tokens</span>` : "",
      cacheHit,
      message.duration_ms ? `<span class="meta-dot">·</span><span>${U.formatDuration(message.duration_ms)}</span>` : "",
      message.copy_text ? copyButton(message.id, "复制") : "",
    ]
      .filter(Boolean)
      .join("");
    return `<article class="message message-assistant" id="msg-${attr(message.id)}" data-message-id="${attr(message.id)}">
      <div class="assistant-head">
        <span class="agent-avatar" style="--hue:${hue}">${escapeHtml(U.agentInitial(agent.name))}</span>
        <span class="assistant-name">${escapeHtml(agent.name)}</span>
        ${message.model ? `<span class="model-tag" title="${attr(message.model)}">${escapeHtml(U.modelId(message.model))}</span>` : ""}
        ${tags.join("")}
      </div>
      <div class="bubble assistant-bubble">
        ${thinking}
        ${body}
        ${tools}
        ${error}
        ${loaded}
        ${empty}
      </div>
      <div class="meta-row">${meta}</div>
    </article>`;
  }

  function renderToolCall(message, call) {
    const key = `${message.id}:${call.id}:tool`;
    const open = state.expanded.has(key) ? "open" : "";
    const status = toolStatus(call);
    const mark =
      status === "ok"
        ? icon("check", 13)
        : status === "error"
          ? icon("alert", 13)
          : status === "running"
            ? '<span class="spinner"></span>'
            : icon("clock", 13);
    const time =
      call.result && call.result.duration_ms
        ? U.formatDuration(call.result.duration_ms)
        : status === "running"
          ? "运行中"
          : "";
    const skill = call.skill ? `<span class="skill-inline">技能 ${escapeHtml(call.skill)}</span>` : "";
    return `<details class="tool-call" data-detail-key="${attr(key)}" data-tool-id="${attr(call.id)}" data-status="${status}" ${open}>
      <summary>
        <span class="tool-status">${mark}</span>
        <span class="tool-name">${escapeHtml(call.name)}</span>
        <span class="tool-args">${escapeHtml(toolSummary(call))}</span>
        ${skill}
        <span class="tool-time">${time}</span>
        <span class="tool-chevron">${icon("chevron-right", 12)}</span>
      </summary>
      <div class="tool-body">${renderToolBody(message, call)}</div>
    </details>`;
  }

  function toolStatus(call) {
    if (call.result) return call.result.is_error ? "error" : "ok";
    return state.running ? "running" : "waiting";
  }

  function toolSummary(call) {
    if (call.arguments_error) return "参数不合法";
    if (call.display) {
      const path = U.shortPath(call.display.path) || "文件";
      if (call.display.kind === "edit") {
        const count = call.display.blocks.length;
        return `${path} · ${count} 处修改`;
      }
      if (call.display.kind === "write") return `${path} · ${call.display.total_lines} 行`;
      if (call.display.kind === "read") return path;
    }
    const args = call.arguments || {};
    const entry = Object.entries(args).find(
      ([, value]) => typeof value === "string" || typeof value === "number",
    );
    if (!entry) return Object.keys(args).slice(0, 2).join(", ");
    return `${entry[0]}: ${U.collapse(String(entry[1]), 54)}`;
  }

  function renderToolBody(message, call) {
    if (call.arguments_error) {
      return `<div class="error-card">${icon("alert", 14)}<div>参数不合法：${escapeHtml(call.arguments_error)}</div></div>`;
    }
    const display = call.display;
    const result = call.result;
    if (display) {
      let html = renderToolDisplay(message, call, display);
      if (result && result.is_error) {
        html += `<div class="tool-label">错误 <span class="error-label">失败</span></div><pre class="is-error">${escapeHtml(result.content || "（无错误信息）")}</pre>`;
      }
      if (result && result.images && result.images.length) {
        html += `<div class="tool-label">图片</div>${renderImages(result.images)}`;
      }
      if (!result) {
        html += `<div class="tool-pending"><span class="spinner"></span> 等待工具结果…</div>`;
      }
      return html;
    }
    const args = safeJson(call.arguments);
    let html = `<div class="tool-label">参数</div><pre class="code-block">${escapeHtml(args)}</pre>`;
    if (result) {
      html += `<div class="tool-label">结果 ${result.is_error ? `<span class="error-label">失败</span>` : ""}</div>
        <pre class="is-error-override ${result.is_error ? "is-error" : ""}">${escapeHtml(result.content || "（无输出）")}</pre>`;
      if (result.images && result.images.length) {
        html += `<div class="tool-label">图片</div>${renderImages(result.images)}`;
      }
      if (result.details != null) {
        html += `<details class="tool-details"><summary>详情</summary><pre>${escapeHtml(safeJson(result.details))}</pre></details>`;
      }
    } else {
      html += `<div class="tool-pending"><span class="spinner"></span> 等待工具结果…</div>`;
    }
    return html;
  }

  function renderToolDisplay(message, call, display) {
    if (display.kind === "read") return renderReadDisplay(message, call, display);
    if (display.kind === "write") return renderWriteDisplay(message, call, display);
    if (display.kind === "edit") return renderEditDisplay(message, call, display);
    return "";
  }

  function readNotice(display) {
    const notice = display.notice || "";
    const shown = /^Showing lines (\d+)-(\d+) of (\d+)/.exec(notice);
    if (shown) {
      const next = Number(shown[2]) + 1;
      return `已显示第 ${shown[1]}-${shown[2]} 行，共 ${shown[3]} 行；用 offset=${next} 继续读取。`;
    }
    const more = /^(\d+) more lines in file\. Use offset=(\d+)/.exec(notice);
    if (more) return `还有 ${more[1]} 行；用 offset=${more[2]} 继续读取。`;
    const tooLong = /^Line (\d+) is ([^,]+), exceeds/.exec(notice);
    if (tooLong) return `第 ${tooLong[1]} 行有 ${tooLong[2]}，超过单行上限。`;
    return notice;
  }

  function renderReadDisplay(message, call, display) {
    const key = `${message.id}:${call.id}:read`;
    const total = /of (\d+)/.exec(display.notice || "");
    const hasLines = (display.lines || []).length > 0;
    const label = hasLines
      ? total
        ? `共 ${total[1]} 行`
        : `${display.total_lines} 行`
      : "读取提示";
    const stats = hasLines ? `从第 ${display.start_line} 行 · ${label}` : label;
    return `<div class="file-block">
      <div class="file-head">${icon("file", 13)}<span class="file-path" title="${attr(display.path)}">${escapeHtml(U.shortPath(display.path))}</span>
        <span class="file-stats">${stats}</span></div>
      ${hasLines ? numberedLines(display.lines, display.start_line, display.total_lines, display.omitted, key) : ""}
      ${display.notice ? `<div class="code-notice">${escapeHtml(readNotice(display))}</div>` : ""}
    </div>`;
  }

  function renderWriteDisplay(message, call, display) {
    const key = `${message.id}:${call.id}:write`;
    return `<div class="file-block">
      <div class="file-head">${icon("file-plus", 13)}<span class="file-path" title="${attr(display.path)}">${escapeHtml(U.shortPath(display.path))}</span>
        <span class="file-stats">写入 · ${display.total_lines} 行</span></div>
      ${numberedLines(display.lines, 1, display.total_lines, display.omitted, key)}
    </div>`;
  }

  function renderEditDisplay(message, call, display) {
    const blocks = display.blocks || [];
    const head = `<div class="file-head">${icon("pencil", 13)}<span class="file-path" title="${attr(display.path)}">${escapeHtml(U.shortPath(display.path))}</span>
      <span class="file-stats"><span class="diff-stat add">+${display.added}</span> <span class="diff-stat del">−${display.removed}</span></span></div>`;
    if (!blocks.length) {
      return `<div class="file-block">${head}<div class="code-notice">没有可展示的文本替换。</div></div>`;
    }
    const rendered = blocks
      .map((block, index) => {
        const key = `${message.id}:${call.id}:diff:${index}`;
        const clamped = block.rows.length > 14;
        const label = `展开全部 ${block.rows.length} 行`;
        return `<div class="diff-block">
          <div class="diff-head">片段 ${index + 1}
            <span class="diff-stat"><span class="add">+${block.added}</span> <span class="del">−${block.removed}</span></span>
          </div>
          <div class="code-lines-wrap">
            <div class="diff-rows ${clamped ? "is-clamped" : ""}" data-code-key="${attr(key)}" title="行号相对于这个片段">
              ${block.rows.map(renderDiffRow).join("")}
            </div>
            ${clamped ? `<button class="code-expand" data-expand="${attr(key)}" data-label="${attr(label)}">${label}</button>` : ""}
            ${block.omitted ? `<div class="code-notice">另有 ${block.omitted} 行未展开。</div>` : ""}
          </div>
        </div>`;
      })
      .join("");
    return `<div class="file-block">${head}${rendered}</div>`;
  }

  function renderDiffRow(row) {
    const kind = row.kind === "del" ? "is-del" : row.kind === "add" ? "is-add" : "is-context";
    const sign = row.kind === "del" ? "-" : row.kind === "add" ? "+" : " ";
    return `<div class="diff-row ${kind}">
      <span class="ln">${row.old == null ? "" : row.old}</span>
      <span class="ln">${row.new == null ? "" : row.new}</span>
      <span class="sign">${sign}</span>
      <span class="lc">${escapeHtml(row.text) || " "}</span>
    </div>`;
  }

  function numberedLines(lines, startLine, totalLines, omitted, key) {
    const rows = lines || [];
    if (!rows.length) return `<div class="code-notice">（没有内容）</div>`;
    const clamped = rows.length > 18;
    const label = clamped ? `展开全部 ${totalLines} 行` : "";
    const body = rows
      .map(
        (text, index) =>
          `<div class="code-line"><span class="ln">${startLine + index}</span><span class="lc">${escapeHtml(text) || " "}</span></div>`,
      )
      .join("");
    return `<div class="code-lines-wrap">
      <div class="code-lines ${clamped ? "is-clamped" : ""}" data-code-key="${attr(key)}">${body}</div>
      ${clamped ? `<button class="code-expand" data-expand="${attr(key)}" data-label="${attr(label)}">${label}</button>` : ""}
      ${omitted ? `<div class="code-notice">内容过长，界面只展示前 ${rows.length} 行；另有 ${omitted} 行未写入卡片。</div>` : ""}
    </div>`;
  }

  function renderCompaction(message) {
    const reasons = { manual: "手动", threshold: "阈值触发", overflow: "溢出恢复" };
    const before = Number(message.tokens_before) || 0;
    const after = message.tokens_after == null ? before : Number(message.tokens_after);
    const ratio = before > 0 ? Math.max(0.02, Math.min(1, after / before)) : 1;
    const key = `${message.id}:summary`;
    const open = state.expanded.has(key) ? "open" : "";
    return `<article class="event-card compaction-card" id="msg-${attr(message.id)}" data-message-id="${attr(message.id)}">
      <div class="event-head">
        <span class="event-icon">${icon("archive", 13)}</span>
        <span class="event-title">上下文压缩</span>
        <span class="badge accent">${reasons[message.reason] || "压缩"}</span>
        <span class="event-time">${U.clockTime(message.timestamp)}</span>
      </div>
      <div class="compact-meter">
        <div class="compact-track" title="${U.formatTokens(after)} / ${U.formatTokens(before)}"><span style="width:${(ratio * 100).toFixed(1)}%"></span></div>
        <div class="compact-numbers"><span>${U.formatTokens(before)} tokens</span><span>保留 ${U.formatTokens(after)} tokens</span></div>
      </div>
      <details class="event-details" data-detail-key="${attr(key)}" ${open}>
        <summary>${icon("chevron-right", 11)} 查看摘要</summary>
        <div class="md">${message.html || ""}</div>
      </details>
      ${renderFileChips(message)}
      <div class="meta-row"><button class="copy-btn" data-copy-message="${attr(message.id)}">${icon("copy", 12)} 复制摘要</button></div>
    </article>`;
  }

  function renderBranchSummary(message) {
    const key = `${message.id}:summary`;
    const open = state.expanded.has(key) ? "open" : "";
    return `<article class="event-card branch-card" id="msg-${attr(message.id)}" data-message-id="${attr(message.id)}">
      <div class="event-head">
        <span class="event-icon">${icon("branch", 13)}</span>
        <span class="event-title">分支摘要</span>
        <span class="badge">从旧分支带回</span>
        <span class="event-time">${U.clockTime(message.timestamp)}</span>
      </div>
      <div class="code-notice">${escapeHtml(U.collapse(message.summary, 220))}</div>
      <details class="event-details" data-detail-key="${attr(key)}" ${open}>
        <summary>${icon("chevron-right", 11)} 查看摘要</summary>
        <div class="md">${message.html || ""}</div>
      </details>
      ${renderFileChips(message)}
      <div class="meta-row"><button class="copy-btn" data-copy-message="${attr(message.id)}">${icon("copy", 12)} 复制摘要</button></div>
    </article>`;
  }

  function renderFileChips(message) {
    const read = message.read_files || [];
    const modified = message.modified_files || [];
    if (!read.length && !modified.length) return "";
    const chips = [
      ...read.slice(0, 6).map((path) => `<span class="file-chip" title="${attr(path)}">读 ${escapeHtml(U.shortPath(path))}</span>`),
      ...modified.slice(0, 6).map((path) => `<span class="file-chip" title="${attr(path)}">改 ${escapeHtml(U.shortPath(path))}</span>`),
    ];
    return `<div class="file-chips">${chips.join("")}</div>`;
  }

  function renderNotice(message) {
    return `<div class="notice-row" id="msg-${attr(message.id)}" data-message-id="${attr(message.id)}">${escapeHtml(message.text)}</div>`;
  }

  function renderImages(images) {
    if (!images || !images.length) return "";
    return `<div class="image-grid">${images
      .map(
        (image, index) => `<div class="image-thumb" data-lightbox="${index}" title="点击查看">
          <img src="${attr(`data:${image.mime_type};base64,${image.data}`)}" alt="图片 ${index + 1}" loading="lazy" />
          <button class="image-copy" data-copy-image="1" title="复制图片">${icon("copy", 11)}</button>
        </div>`,
      )
      .join("")}</div>`;
  }

  function skillChip(name, loaded = false) {
    return `<span class="skill-chip" title="${loaded ? "此轮对话已加载的技能" : "用户选择的技能"}">${icon("sparkle", 10)}${escapeHtml(name)}</span>`;
  }

  function copyButton(messageId, label) {
    return `<button class="copy-btn" data-copy-message="${attr(messageId)}">${icon("copy", 12)} ${escapeHtml(label)}</button>`;
  }

  function openAttr(messageId, part) {
    return state.expanded.has(`${messageId}:${part}`) ? "open" : "";
  }

  function safeJson(value) {
    try {
      return JSON.stringify(value, null, 2);
    } catch (_) {
      return String(value);
    }
  }

  function enhanceMarkdown(root) {
    root.querySelectorAll(".md pre").forEach((pre) => {
      if (pre.dataset.enhanced === "1") return;
      pre.dataset.enhanced = "1";
      const button = document.createElement("button");
      button.className = "code-copy";
      button.innerHTML = `${icon("copy", 11)} 复制`;
      pre.appendChild(button);
    });
    root.querySelectorAll(".md table").forEach((table) => {
      if (table.parentElement && table.parentElement.classList.contains("table-scroll")) return;
      const wrap = document.createElement("div");
      wrap.className = "table-scroll";
      table.replaceWith(wrap);
      wrap.appendChild(table);
    });
  }

  /* ---------- live ---------- */

  function renderLive() {
    if (!state.live) {
      el.streamLive.hidden = true;
      el.emptyState.hidden = (state.snapshot && state.snapshot.messages.length > 0) || false;
      return;
    }
    el.streamLive.hidden = false;
    el.emptyState.hidden = true;
    el.liveText.textContent = state.live.text || "";
    el.liveThinking.textContent = state.live.thinking || "";
    el.liveThinking.hidden = !state.live.thinking;
    if (isNearBottom()) scrollToBottom(false);
  }

  function scrollToBottom(smooth) {
    U.nextFrame(() => {
      el.transcript.scrollTo({
        top: el.transcript.scrollHeight,
        behavior: smooth ? "smooth" : "auto",
      });
    });
  }

  function isNearBottom() {
    return el.transcript.scrollHeight - el.transcript.scrollTop - el.transcript.clientHeight < 140;
  }

  /* ---------- composer ---------- */

  function syncComposer() {
    const hasInput = el.input.value.trim().length > 0 || state.attachments.length > 0;
    const busy = state.starting || state.queuing;
    const running = state.running;
    const currentUsable = !state.snapshot || modelAvailable(state.snapshot.model);
    const anyUsable = anyModelAvailable();

    el.sendBtn.disabled = busy || !hasInput || !currentUsable;
    el.sendLabel.textContent = running ? "插话" : "发送";
    el.followupBtn.hidden = !running;
    el.followupBtn.disabled = !state.session || busy || !hasInput || !currentUsable;
    el.keyHint.textContent = running ? "Enter 插话 · ⌘Enter 跟进" : "";
    if (el.sendHint) {
      el.sendHint.textContent = !currentUsable
        ? "先在设置里填写当前模型的 API Key"
        : running
          ? "Enter 插话 · ⌘Enter 跟进 · Shift+Enter 换行"
          : "Enter 发送 · Shift+Enter 换行";
    }
    el.composerMode.textContent = !currentUsable
      ? "未配置 API Key"
      : state.compacting
        ? "正在压缩上下文"
        : running
          ? "运行中 · 可插话"
          : !state.session
            ? "未选择工作目录"
            : "";
    el.composerMode.hidden = !el.composerMode.textContent;
    el.input.placeholder = !currentUsable
      ? "先打开设置填写当前模型的 API Key"
      : running
        ? "说点什么插进当前这一轮；Enter 插话，⌘Enter 跟进"
        : !state.session
          ? "先添加一个工作目录，或者从左侧选一个对话"
          : "问点什么";
    el.modelBtn.disabled = !state.session || running || busy || !anyUsable;
    el.thinkingBtn.disabled = !state.session || running || busy;
    el.skillBtn.disabled = !state.session || running || busy || !(state.snapshot && state.snapshot.skills.length);
    el.attachBtn.disabled = !state.session || busy;
    el.compactBtn.disabled = !state.session || running || busy;
    el.addWorkspace.disabled = running || busy;
    el.backToAgents.disabled = running || busy;
    el.agentSwitch.disabled = running || busy;

    el.modelLabel.textContent = state.snapshot && state.snapshot.model ? U.modelId(state.snapshot.model) : "模型";
    el.modelBtn.title = state.snapshot && state.snapshot.model ? state.snapshot.model : "切换模型";
    const level = state.snapshot ? state.snapshot.thinking_level : null;
    el.thinkingLabel.textContent = U.reasoningLabel(level);
    el.thinkingBtn.title = `推理强度：${U.reasoningLabel(level)}`;
    renderActiveSkill();
  }

  function resetComposer() {
    el.input.value = "";
    state.attachments = [];
    state.activeSkill = null;
    renderAttachments();
    autoResize();
    closePopup();
    syncComposer();
  }

  function autoResize() {
    el.input.style.height = "auto";
    const height = Math.min(220, Math.max(44, el.input.scrollHeight));
    el.input.style.height = `${height}px`;
    el.input.style.overflowY = el.input.scrollHeight > 220 ? "auto" : "hidden";
  }

  function renderActiveSkill() {
    if (!state.activeSkill) {
      el.activeSkill.hidden = true;
      el.activeSkill.innerHTML = "";
      return;
    }
    el.activeSkill.hidden = false;
    el.activeSkill.innerHTML = `${icon("sparkle", 11)}<span>${escapeHtml(state.activeSkill)}</span><button data-clear-skill="1" title="取消技能">${icon("close", 10)}</button>`;
  }

  function renderAttachments() {
    el.attachmentStrip.hidden = state.attachments.length === 0;
    el.attachmentStrip.innerHTML = state.attachments
      .map(
        (image, index) => `<div class="attachment" title="${attr(image.name || "图片")}">
          <img src="${attr(image.preview)}" alt="${attr(image.name || "图片")}" />
          <button class="attachment-remove" data-remove-attachment="${index}" title="移除">${icon("close", 10)}</button>
        </div>`,
      )
      .join("");
  }

  async function addFiles(fileList) {
    const files = Array.from(fileList || []).filter((file) => file && String(file.type).startsWith("image/"));
    if (!files.length) return;
    if (state.attachments.length + files.length > 6) {
      toast("最多一次带 6 张图片", "info");
    }
    for (const file of files.slice(0, Math.max(0, 6 - state.attachments.length))) {
      if (file.size > 12 * 1024 * 1024) {
        toast(`${file.name || "图片"} 太大（超过 12MB），没有添加`, "error");
        continue;
      }
      try {
        const dataUrl = await U.fileToDataUrl(file);
        const split = U.splitDataUrl(dataUrl);
        if (!split) continue;
        state.attachments.push({
          name: file.name,
          mime_type: split.mime_type,
          data: split.data,
          preview: dataUrl,
        });
      } catch (error) {
        toast(error.message || "读取图片失败", "error");
      }
    }
    renderAttachments();
    syncComposer();
  }

  async function submit(kind) {
    if (state.starting || state.queuing) return;
    if (!state.session) {
      openAddWorkspace();
      return;
    }
    const text = el.input.value;
    const skill = state.activeSkill;
    const images = state.attachments.map((image) => ({
      mime_type: image.mime_type,
      data: image.data,
    }));
    if (!text.trim() && !images.length && !skill) return;
    if (!state.running && state.snapshot && !modelAvailable(state.snapshot.model)) {
      toast("当前模型还没有配置 API Key，先打开设置填写", "info");
      openSettings();
      return;
    }
    if (state.running && skill) {
      toast("运行中不能加载技能；等这一轮结束再选技能", "info");
      return;
    }
    const draft = {
      raw: text,
      images: state.attachments.slice(),
      skill: state.activeSkill,
    };
    clearComposerDraft();
    try {
      if (state.running && kind === "followup") {
        state.queuing = true;
        syncComposer();
        const queued = await bridge.followUp(text, images);
        addQueueItem(queued.id, "follow_up", text || "（图片）");
        return;
      }
      if (state.running) {
        state.queuing = true;
        syncComposer();
        const queued = await bridge.steer(text, images);
        addQueueItem(queued.id, "steering", text || "（图片）");
        return;
      }

      state.starting = true;
      state.running = true;
      state.queues.clear();
      renderQueueStrip();
      syncComposer();
      updateRunBanner();
      bridge.setRate(true);
      const pending = bridge.say(text, skill, images);
      setTimeout(() => {
        if (state.starting) {
          state.starting = false;
          syncComposer();
        }
      }, 700);
      const result = await pending;
      state.running = false;
      state.starting = false;
      state.live = null;
      renderLive();
      applySnapshot(result.state);
      pollQueues();
    } catch (error) {
      state.running = false;
      state.starting = false;
      state.queuing = false;
      restoreDraft(draft);
      syncComposer();
      updateRunBanner();
      bridge.setRate(false);
      toast(error.message || error, "error");
    } finally {
      state.starting = false;
      state.queuing = false;
      syncComposer();
      updateRunBanner();
    }
  }

  function clearComposerDraft() {
    el.input.value = "";
    state.attachments = [];
    state.activeSkill = null;
    renderAttachments();
    autoResize();
    closePopup();
    syncComposer();
  }

  function restoreDraft(draft) {
    if (el.input.value || state.attachments.length) return;
    el.input.value = draft.raw || "";
    state.attachments = draft.images || [];
    state.activeSkill = draft.skill || null;
    renderAttachments();
    autoResize();
    syncComposer();
  }

  /* ---------- queues ---------- */

  function addQueueItem(id, kind, text) {
    state.queues.set(id, { id, kind, text, status: "queued", reason: null, removeTimer: null });
    renderQueueStrip();
    scheduleQueuePoll();
  }

  function renderQueueStrip() {
    if (!state.queues.size) {
      el.queueStrip.hidden = true;
      el.queueStrip.innerHTML = "";
      return;
    }
    const labels = {
      queued: "排队中",
      placed: "已送达",
      done: "已读",
      unanswered: "未送达",
    };
    const reasons = {
      aborted: "运行中止",
      max_steps: "达到步数上限",
      error: "运行失败",
      run_ended: "运行已结束",
    };
    el.queueStrip.hidden = false;
    el.queueStrip.innerHTML = Array.from(state.queues.values())
      .map((item) => `<span class="queue-item" data-status="${attr(item.status)}" title="${attr(reasons[item.reason] || labels[item.status] || "")}">
        <span class="status-dot"></span>
        <span class="queue-kind">${item.kind === "steering" ? "插话" : "跟进"}</span>
        <span class="queue-text">${escapeHtml(U.collapse(item.text, 34))}</span>
        <span class="queue-kind">${labels[item.status] || ""}${item.reason ? ` · ${reasons[item.reason] || item.reason}` : ""}</span>
        <button class="queue-dismiss" data-dismiss-queue="${attr(item.id)}" title="移除">${icon("close", 10)}</button>
      </span>`)
      .join("");
  }

  function scheduleQueuePoll() {
    if (state.queueTimer) return;
    state.queueTimer = setInterval(pollQueues, 900);
  }

  async function pollQueues() {
    if (!state.queues.size) {
      if (state.queueTimer) clearInterval(state.queueTimer);
      state.queueTimer = null;
      return;
    }
    let changed = false;
    for (const [id, item] of Array.from(state.queues.entries())) {
      try {
        const value = await bridge.inputState(id);
        if (item.status !== value.status || item.reason !== value.reason) changed = true;
        item.status = value.status;
        item.reason = value.reason;
        if (value.status === "done" && !item.removeTimer) {
          item.removeTimer = setTimeout(() => {
            state.queues.delete(id);
            renderQueueStrip();
          }, 3200);
        }
      } catch (_) {
        state.queues.delete(id);
        changed = true;
      }
    }
    if (!state.running && state.queues.size) {
      /* one final poll after the run settles the queue */
    }
    if (changed) renderQueueStrip();
  }

  /* ---------- events ---------- */

  function handleEvent(event) {
    if (!state.session || event.session_id !== state.session.id) return;
    bridge.setRate(true);
    if (event.type === "agent_start") {
      setRunning(true);
      return;
    }
    if (event.type === "agent_end") {
      state.live = null;
      state.activeTool = null;
      renderLive();
      setRunning(false);
      scheduleRefresh(0);
      pollQueues();
      bridge.setRate(state.compacting);
      return;
    }
    if (event.type === "message_start") {
      const message = event.event.message;
      if (message.role === "assistant") {
        state.live = { text: "", thinking: "", model: message.model };
        renderLive();
      } else {
        scheduleRefresh(50);
      }
      return;
    }
    if (event.type === "message_update") {
      const message = event.event.message;
      if (!state.live) state.live = { text: "", thinking: "", model: message.model };
      state.live.text = message.text || "";
      state.live.thinking = message.thinking || "";
      renderLive();
      return;
    }
    if (event.type === "message_end") {
      if (event.event.message.role === "assistant") {
        state.live = null;
        renderLive();
      }
      scheduleRefresh(60);
      return;
    }
    if (event.type === "tool_execution_start") {
      state.activeTool = event.event.tool_name;
      setToolStatus(event.event.tool_call_id, "running");
      updateRunBanner();
      scheduleRefresh(50);
      return;
    }
    if (event.type === "tool_execution_end") {
      state.activeTool = null;
      setToolStatus(
        event.event.tool_call_id,
        event.event.is_error ? "error" : "ok",
        event.event.duration_ms,
      );
      updateRunBanner();
      scheduleRefresh(50);
      return;
    }
    if (event.type === "turn_end") {
      scheduleRefresh(60);
      return;
    }
    if (event.type === "compaction_start") {
      state.compacting = true;
      updateRunBanner();
      bridge.setRate(true);
      return;
    }
    if (event.type === "compaction_end") {
      state.compacting = false;
      updateRunBanner();
      bridge.setRate(state.running);
      const notice = event.notice || {};
      if (notice.error) {
        toast(`压缩失败：${notice.error}`, "error");
      } else {
        toast(
          `上下文已压缩 ${U.formatTokens(notice.tokens_before)} → ${U.formatTokens(notice.tokens_after)} tokens`,
          "success",
        );
      }
      scheduleRefresh(0);
    }
  }

  function setRunning(running) {
    state.running = running;
    if (!running) state.starting = false;
    document.body.classList.toggle("is-running", running);
    bridge.setRate(running || state.compacting);
    updateRunBanner();
    syncComposer();
  }

  function scheduleRefresh(delay = 80) {
    clearTimeout(state.refreshTimer);
    state.refreshTimer = setTimeout(runRefresh, delay);
  }

  async function runRefresh() {
    if (!state.session) return;
    if (state.refreshing) {
      state.refreshAgain = true;
      return;
    }
    state.refreshing = true;
    try {
      const snapshot = await bridge.state();
      applySnapshot(snapshot);
    } catch (_) {
      /* a transient refresh failure is retried by the next event */
    } finally {
      state.refreshing = false;
      if (state.refreshAgain) {
        state.refreshAgain = false;
        scheduleRefresh(60);
      }
    }
  }

  function setToolStatus(id, status, duration) {
    document.querySelectorAll("[data-tool-id]").forEach((node) => {
      if (node.dataset.toolId !== id) return;
      node.dataset.status = status;
      const mark = node.querySelector(".tool-status");
      if (mark) {
        mark.innerHTML =
          status === "ok"
            ? icon("check", 13)
            : status === "error"
              ? icon("alert", 13)
              : '<span class="spinner"></span>';
      }
      if (duration) {
        const time = node.querySelector(".tool-time");
        if (time) time.textContent = U.formatDuration(duration);
      }
    });
  }

  function updateRunBanner() {
    const show = state.running || state.compacting || Boolean(state.live);
    el.runBanner.hidden = !show;
    el.runBanner.classList.toggle("is-compacting", state.compacting);
    el.compactionProgress.hidden = !state.compacting;
    if (state.compacting) {
      el.runLabel.textContent = "正在压缩上下文";
      el.compactionLabel.textContent = "正在压缩上下文…";
      return;
    }
    if (state.activeTool) {
      el.runLabel.textContent = `正在运行 ${state.activeTool}`;
    } else if (state.live) {
      el.runLabel.textContent = "正在生成回答";
    } else {
      el.runLabel.textContent = "Silico 正在工作";
    }
  }

  function updateEdgeCount() {
    const count = state.snapshot ? state.snapshot.entries.length : 0;
    el.edgeCount.textContent = count ? String(count) : "";
    el.edgeBtn.title = `条目 · ${count} 条 (⌘B)`;
    if (state.screen === "chat") el.edgeBtn.hidden = !state.session;
  }

  /* ---------- drawer ---------- */

  function openDrawer() {
    if (!state.session) return;
    renderDrawer();
    el.drawerLayer.hidden = false;
    state.drawerOpen = true;
    requestAnimationFrame(() => el.drawerLayer.classList.add("open"));
    setTimeout(() => el.drawerClose.focus(), 40);
  }

  function closeDrawer() {
    if (!state.drawerOpen) return;
    state.drawerOpen = false;
    el.drawerLayer.classList.remove("open");
    setTimeout(() => {
      if (!state.drawerOpen) el.drawerLayer.hidden = true;
    }, 270);
  }

  function renderDrawer() {
    const rows = state.snapshot ? state.snapshot.entries : [];
    el.drawerCount.textContent = String(rows.length);
    if (!rows.length) {
      el.entryList.innerHTML = `<div class="session-empty">还没有条目。发出第一条消息之后，这里会长出一棵树。</div>`;
      return;
    }
    el.entryList.innerHTML = rows
      .map((row) => {
        const iconName = entryIcon(row);
        const leaf = row.is_leaf ? `<span class="entry-leaf">当前</span>` : "";
        const branchDisabled = state.running || state.starting;
        const branch = row.can_branch && !row.is_leaf
          ? `<button class="entry-branch" data-branch-id="${attr(row.id)}" title="${branchDisabled ? "这一轮结束后才能分叉" : "从这里分叉"}" ${branchDisabled ? "disabled" : ""}>${icon("plus", 12)}</button>`
          : "";
        return `<div class="entry-row ${row.is_leaf ? "is-leaf" : ""}" role="button" tabindex="0"
          data-entry-id="${attr(row.id)}" data-type="${attr(row.type)}" data-role="${attr(row.role || "")}"
          title="${attr(row.branch_hint || row.preview || row.title)}">
          <span class="entry-glyph">${icon(iconName, 12)}</span>
          <span class="entry-body">
            <span class="entry-type">${escapeHtml(row.title)}<span class="entry-time">${U.clockTime(row.timestamp)}</span></span>
            <span class="entry-preview">${escapeHtml(row.preview || "（空）")}</span>
          </span>
          ${leaf}${branch}
        </div>`;
      })
      .join("");
  }

  function entryIcon(row) {
    if (row.type === "compaction") return "archive";
    if (row.type === "branch_summary") return "branch";
    if (row.type === "model_change") return "layers";
    if (row.type === "thinking_level_change") return "brain";
    if (row.type === "session_info") return "pencil";
    if (row.type === "context_edit") return "archive";
    if (row.role === "user") return "user";
    if (row.role === "toolResult") return "tool";
    return "sparkle";
  }

  function scrollToEntry(entryId) {
    closeDrawer();
    let node = document.getElementById(`msg-${entryId}`);
    if (!node && state.snapshot) {
      const index = state.snapshot.entries.findIndex((entry) => entry.id === entryId);
      for (let cursor = index; cursor >= 0; cursor -= 1) {
        const id = state.snapshot.entries[cursor].id;
        node = document.getElementById(`msg-${id}`);
        if (node) break;
      }
    }
    if (!node) return;
    node.scrollIntoView({ behavior: "smooth", block: "center" });
    node.classList.remove("flash");
    requestAnimationFrame(() => {
      node.classList.add("flash");
      setTimeout(() => node.classList.remove("flash"), 1000);
    });
  }

  /* ---------- branch modal ---------- */

  async function openBranch(entryId) {
    if (state.running || state.starting) {
      toast("运行中不能创建分叉", "info");
      return;
    }
    const row = state.snapshot && state.snapshot.entries.find((entry) => entry.id === entryId);
    try {
      const preview = await bridge.branchPreview(entryId);
      const target = row ? row.preview || row.title : entryId;
      const summaryRows = (preview.entries || []).map(
        (entry) => `<div class="branch-summary-item">
          <span class="bs-type">${escapeHtml(entry.title)}</span>
          <span class="bs-text">${escapeHtml(entry.preview || "（空）")}</span>
        </div>`,
      );
      const summaryList = summaryRows.length
        ? `<div class="branch-summary-list">${summaryRows.join("")}${preview.hidden ? `<div class="branch-summary-more">以及更早的 ${preview.hidden} 条记录</div>` : ""}</div>`
        : "";
      openModal(
        `<div class="modal-head">
          <div>
            <div class="modal-kicker">会话分叉</div>
            <h2 class="modal-title">从这里分叉</h2>
            <p class="modal-sub">切换后，下一句话会从这条回复之后接着开始，在输入框里正常发送。原来的分支不会删除，仍然留在文件里。</p>
          </div>
          <button class="icon-btn modal-close" data-close-modal="1" title="关闭">${icon("close", 16)}</button>
        </div>
        <div class="modal-body">
          <div class="branch-target">
            <div class="target-label">分叉点</div>
            <div class="target-text">${escapeHtml(preview.at_head ? "当前分支末尾" : target)}</div>
          </div>
          <label class="toggle-row ${preview.can_summarize ? "" : "disabled"}" id="branch-summary-row">
            <input type="checkbox" id="branch-summary" ${preview.can_summarize ? "" : "disabled"} />
            <span class="toggle"></span>
            <span class="toggle-copy">
              <span class="toggle-title">把离开的分支压缩成摘要</span>
              <span class="toggle-desc">${
                preview.can_summarize
                  ? `将摘要 ${preview.count} 条记录（约 ${U.formatTokens(preview.tokens)} tokens），带进新分支。`
                  : preview.at_head
                    ? "这里已经是分支末尾，没有可摘要的内容。"
                    : "这个条目不满足分叉条件。"
              }</span>
            </span>
          </label>
          ${summaryList}
          <div id="branch-error" class="modal-note warn" hidden></div>
        </div>
        <div class="modal-foot">
          <button class="secondary-btn" data-close-modal="1">取消</button>
          <button id="branch-submit" class="primary-btn" ${preview.branchable ? "" : "disabled"}>切换到这个分支 ${icon("arrow-right", 14)}</button>
        </div>`,
        { wide: true },
      );
      const button = $("branch-submit");
      const checkbox = $("branch-summary");
      const error = $("branch-error");
      if (!preview.branchable) {
        error.hidden = false;
        error.textContent = "这个条目不是分叉点：只能从一条说完的 AI 回复处分叉。";
      }
      if (!checkbox) return;
      button.addEventListener("click", () => submitBranch(entryId, checkbox, button, error));
    } catch (error) {
      toast(error.message || error, "error");
    }
  }

  async function submitBranch(entryId, checkbox, button, errorNode) {
    button.disabled = true;
    button.innerHTML = `<span class="spin-inline"></span> 正在切换`;
    errorNode.hidden = true;
    try {
      const result = await bridge.switchBranch(
        entryId,
        Boolean(checkbox && checkbox.checked),
        null,
      );
      closeModal();
      applySnapshot(result.state);
      closeDrawer();
      scrollToBottom(true);
      el.input.focus();
      if (result.summary_error) {
        toast(`已切换到这个分支，但摘要失败：${result.summary_error}`, "error");
      } else if (result.summary_entry_id) {
        toast("已切换到这个分支，并带上了分支摘要", "success");
      } else {
        toast("已切换到这个分支", "success");
      }
    } catch (error) {
      errorNode.hidden = false;
      errorNode.textContent = error.message || String(error);
      button.disabled = false;
      button.innerHTML = `切换到这个分支 ${icon("arrow-right", 14)}`;
    }
  }

  /* ---------- compaction ---------- */

  function openCompactionModal() {
    if (!state.snapshot || state.running) return;
    if (!modelAvailable(state.snapshot.model)) {
      toast("当前模型还没有配置 API Key，先打开设置填写", "info");
      openSettings();
      return;
    }
    const preview = state.snapshot.compaction;
    if (!preview) {
      toast("现在还没有可以压缩的内容，再多聊几轮试试", "info");
      return;
    }
    const context = state.snapshot.context || {};
    openModal(
      `<div class="modal-head">
        <div>
          <div class="modal-kicker">上下文压缩</div>
          <h2 class="modal-title">压缩较早的上下文？</h2>
          <p class="modal-sub">把这些轮次换成一份结构化摘要，最近的内容保留原文。摘要会写进会话文件。</p>
        </div>
        <button class="icon-btn modal-close" data-close-modal="1" title="关闭">${icon("close", 16)}</button>
      </div>
      <div class="modal-body">
        <div class="compact-stats">
          <div class="stat-box"><div class="stat-label">将被摘要</div><div class="stat-value">${preview.messages} <small>条消息</small></div></div>
          <div class="stat-box"><div class="stat-label">当前上下文</div><div class="stat-value">${U.formatTokens(preview.tokens_before)} <small>tokens</small></div></div>
          <div class="stat-box"><div class="stat-label">保留最近</div><div class="stat-value">${U.formatTokens(preview.keep_recent_tokens)} <small>tokens</small></div></div>
          <div class="stat-box"><div class="stat-label">窗口占用</div><div class="stat-value">${context.window ? U.formatPercent(preview.tokens_before / context.window) : "—"}</div></div>
        </div>
        <div class="field">
          <div class="field-label-row"><label for="compact-instructions">附加要求（可选）</label><span class="field-hint">告诉摘要该重点保留什么</span></div>
          <textarea id="compact-instructions" class="textarea" placeholder="例如：保留所有文件路径和还没解决的问题。"></textarea>
        </div>
        <div class="modal-note">压缩会调用一次模型。原来的消息不会被删除，只在模型上下文里折叠。</div>
        <div id="compact-error" class="modal-note warn" hidden></div>
      </div>
      <div class="modal-foot">
        <button class="secondary-btn" data-close-modal="1">取消</button>
        <button id="compact-submit" class="primary-btn">开始压缩 ${icon("archive", 14)}</button>
      </div>`,
    );
    const input = $("compact-instructions");
    const button = $("compact-submit");
    const error = $("compact-error");
    setTimeout(() => input && input.focus(), 40);
    button.addEventListener("click", async () => {
      const instructions = input.value.trim() || null;
      button.disabled = true;
      button.innerHTML = `<span class="spin-inline"></span> 正在压缩`;
      error.hidden = true;
      state.compacting = true;
      updateRunBanner();
      bridge.setRate(true);
      try {
        const result = await bridge.compact(instructions);
        state.compacting = false;
        closeModal();
        applySnapshot(result.state);
        /* The compaction_end event already reports the before/after numbers. */
      } catch (err) {
        state.compacting = false;
        updateRunBanner();
        error.hidden = false;
        error.textContent = err.message || String(err);
        button.disabled = false;
        button.innerHTML = `开始压缩 ${icon("archive", 14)}`;
      } finally {
        bridge.setRate(state.running);
        updateRunBanner();
        syncComposer();
      }
    });
  }

  /* ---------- menus and skills ---------- */

  function closePopup() {
    state.popup = null;
    el.popupLayer.hidden = true;
    el.popupLayer.innerHTML = "";
  }

  function positionPopup(node, anchorRect, width) {
    const margin = 10;
    const rect = node.getBoundingClientRect();
    const left = U.clamp(anchorRect.left, margin, Math.max(margin, window.innerWidth - width - margin));
    let top = anchorRect.top - rect.height - 8;
    if (top < margin) {
      top = Math.min(window.innerHeight - rect.height - margin, anchorRect.bottom + 8);
    }
    node.style.left = `${left}px`;
    node.style.top = `${Math.max(margin, top)}px`;
  }

  function openMenu(anchor, label, items, onPick) {
    closePopup();
    const currentIndex = Math.max(0, items.findIndex((item) => item.current));
    state.popup = { kind: "menu", items, activeIndex: currentIndex, onPick };
    const node = document.createElement("div");
    node.className = "menu";
    node.innerHTML = `<div class="menu-label">${escapeHtml(label)}</div>${items
      .map((item, index) => menuItem(item, index))
      .join("")}`;
    el.popupLayer.hidden = false;
    el.popupLayer.appendChild(node);
    node.style.left = "-9999px";
    node.style.top = "-9999px";
    const anchorRect = anchor.getBoundingClientRect();
    requestAnimationFrame(() => positionPopup(node, anchorRect, 270));
    node.querySelectorAll(".menu-item").forEach((item) => {
      item.addEventListener("click", () => {
        const selected = items[Number(item.dataset.index)];
        if (!selected || selected.disabled) return;
        closePopup();
        onPick(selected.value);
      });
      item.addEventListener("mousemove", () => {
        state.popup.activeIndex = Number(item.dataset.index);
        updateMenuActive();
      });
    });
  }

  function menuItem(item, index) {
    return `<button class="menu-item ${item.current ? "current" : ""} ${item.disabled ? "disabled" : ""}" data-index="${index}" ${item.disabled ? "disabled" : ""}>
      <span class="menu-check">${item.current ? icon("check", 12) : ""}</span>
      <span class="menu-main">
        <span class="menu-name">${escapeHtml(item.label)}</span>
        ${item.sub ? `<span class="menu-sub">${escapeHtml(item.sub)}</span>` : ""}
      </span>
    </button>`;
  }

  function updateMenuActive() {
    if (!state.popup || state.popup.kind !== "menu") return;
    el.popupLayer.querySelectorAll(".menu-item").forEach((item) => {
      item.classList.toggle("active", Number(item.dataset.index) === state.popup.activeIndex);
    });
  }

  function openSkillMenu(anchor) {
    closePopup();
    const skills = state.snapshot ? state.snapshot.skills : [];
    state.popup = {
      kind: "skills",
      query: "",
      items: filterSkills(""),
      activeIndex: 0,
      anchorRect: anchor.getBoundingClientRect(),
    };
    el.popupLayer.hidden = false;
    el.popupLayer.innerHTML = renderSkillPopup();
    const node = el.popupLayer.querySelector(".skill-popup");
    node.style.left = "-9999px";
    node.style.top = "-9999px";
    requestAnimationFrame(() => positionPopup(node, state.popup.anchorRect, 430));
    bindSkillPopupEvents();
    const search = node.querySelector("#skill-search");
    if (search) setTimeout(() => search.focus(), 20);
    if (!skills.length) {
      /* the empty state is rendered in the popup body */
    }
  }

  function renderSkillPopup() {
    const popup = state.popup;
    const query = popup.query || "";
    const items = popup.items;
    return `<div class="skill-popup">
      <div class="skill-popup-head">
        ${icon("sparkle", 13)}
        <span>选择技能</span>
        <span class="query">${query ? escapeHtml(query) : ""}</span>
        <span style="margin-left:auto">${items.length} 个</span>
      </div>
      <div style="padding:7px 8px 0"><input id="skill-search" class="path-input" style="height:30px" placeholder="搜索技能…" autocomplete="off" spellcheck="false" /></div>
      <div class="skill-popup-list" id="skill-list">${renderSkillList()}</div>
      <div class="skill-popup-foot"><span><kbd>↑</kbd><kbd>↓</kbd> 选择</span><span><kbd>Enter</kbd> 选中</span><span><kbd>Esc</kbd> 关闭</span></div>
    </div>`;
  }

  function renderSkillList() {
    const popup = state.popup;
    if (!popup) return "";
    if (!popup.items.length) {
      return `<div class="skill-empty">${state.snapshot && state.snapshot.skills.length ? "没有匹配的技能" : "这个智能体没有可用技能"}</div>`;
    }
    return popup.items
      .map(
        (skill, index) => `<button class="skill-row ${index === popup.activeIndex ? "active" : ""}" data-skill-name="${attr(skill.name)}" data-skill-index="${index}">
          <span class="skill-glyph">${icon("sparkle", 12)}</span>
          <span class="skill-body">
            <span class="skill-name">${escapeHtml(skill.name)} ${skill.model_invocable ? "" : '<span class="skill-badge">手动</span>'}</span>
            <span class="skill-desc">${escapeHtml(skill.description)}</span>
          </span>
        </button>`,
      )
      .join("");
  }

  function bindSkillPopupEvents() {
    bindSkillListEvents();
    const search = el.popupLayer.querySelector("#skill-search");
    if (!search) return;
    search.addEventListener("input", () => {
      if (!state.popup) return;
      state.popup.query = search.value;
      state.popup.items = filterSkills(search.value);
      state.popup.activeIndex = 0;
      const list = el.popupLayer.querySelector("#skill-list");
      if (list) list.innerHTML = renderSkillList();
    });
    search.addEventListener("keydown", handleSkillPopupKeydown);
  }

  function bindSkillListEvents() {
    const list = el.popupLayer.querySelector("#skill-list");
    if (!list || list.dataset.bound === "1") return;
    list.dataset.bound = "1";
    list.addEventListener("click", (event) => {
      const row = event.target.closest(".skill-row");
      if (row) selectSkill(row.dataset.skillName);
    });
    list.addEventListener("mousemove", (event) => {
      const row = event.target.closest(".skill-row");
      if (!row || !state.popup) return;
      state.popup.activeIndex = Number(row.dataset.skillIndex);
      updateSkillActive();
    });
  }

  function handleSkillPopupKeydown(event) {
    if (!state.popup || state.popup.kind !== "skills") return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const items = state.popup.items;
      if (!items.length) return;
      state.popup.activeIndex =
        (state.popup.activeIndex + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      updateSkillActive();
      return;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      const item = state.popup.items[state.popup.activeIndex];
      if (item) selectSkill(item.name);
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closePopup();
    }
  }

  function updateSkillActive() {
    if (!state.popup) return;
    el.popupLayer.querySelectorAll(".skill-row").forEach((row) => {
      const active = Number(row.dataset.skillIndex) === state.popup.activeIndex;
      row.classList.toggle("active", active);
      if (active) row.scrollIntoView({ block: "nearest" });
    });
  }

  function filterSkills(query) {
    const skills = state.snapshot ? state.snapshot.skills : [];
    const value = String(query || "").trim().toLowerCase();
    if (!value) return skills.slice();
    return skills
      .filter(
        (skill) =>
          skill.name.toLowerCase().includes(value) ||
          String(skill.description || "").toLowerCase().includes(value),
      )
      .sort((left, right) => {
        const leftName = left.name.toLowerCase();
        const rightName = right.name.toLowerCase();
        const leftScore = leftName.startsWith(value) ? 0 : leftName.includes(value) ? 1 : 2;
        const rightScore = rightName.startsWith(value) ? 0 : rightName.includes(value) ? 1 : 2;
        return leftScore - rightScore || left.name.localeCompare(right.name);
      });
  }

  function selectSkill(name) {
    if (!state.popup) return;
    state.activeSkill = name;
    closePopup();
    renderActiveSkill();
    syncComposer();
    el.input.focus();
  }

  /* ---------- model / thinking menus ---------- */

  function openModelMenu() {
    if (!state.snapshot || state.running) return;
    const models = state.models.length
      ? state.models
      : [
          {
            model: state.snapshot.model,
            provider: U.providerName(state.snapshot.model),
            model_id: U.modelId(state.snapshot.model),
            accepts_images: null,
            available: true,
          },
        ];
    const items = models.map((model) => ({
      value: model.model,
      label: model.model_id || model.model,
      sub: [
        model.provider,
        model.accepts_images ? "支持图片" : model.accepts_images === false ? "纯文本" : "",
        model.available === false ? "未配置 API Key" : "",
      ]
        .filter(Boolean)
        .join(" · "),
      current: model.model === state.snapshot.model,
      disabled: !state.models.length || model.available === false,
    }));
    openMenu(el.modelBtn, "模型", items, async (value) => {
      try {
        const snapshot = await bridge.setModel(value);
        applySnapshot(snapshot);
        toast(`模型已切换为 ${U.modelId(value)}`, "success");
      } catch (error) {
        toast(error.message || error, "error");
      }
    });
  }

  function openThinkingMenu() {
    if (!state.snapshot || state.running) return;
    const levels = state.thinkingLevels.length
      ? state.thinkingLevels
      : ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
    const current = state.snapshot.thinking_level;
    const items = levels.map((level) => ({
      value: level,
      label: U.reasoningLabel(level),
      sub: level === "off" ? "不请求思考" : level,
      current: level === current,
    }));
    openMenu(el.thinkingBtn, "推理强度", items, async (value) => {
      try {
        const snapshot = await bridge.setThinking(value);
        applySnapshot(snapshot);
        toast(`推理强度已切换为 ${U.reasoningLabel(value)}`, "success");
      } catch (error) {
        toast(error.message || error, "error");
      }
    });
  }

  /* ---------- API key settings ---------- */

  function providerLabel(name) {
    const labels = { openai: "OpenAI", anthropic: "Anthropic", deepseek: "DeepSeek" };
    return labels[name] || String(name || "");
  }

  function providerStatus(provider) {
    if (!provider.requires_key) return "无需 Key";
    if (!provider.configured) return "未配置";
    return `已配置${provider.key_hint ? ` · ${provider.key_hint}` : ""}`;
  }

  function renderSettings() {
    const providers = state.providers || [];
    const models = state.models || [];
    const locked = state.running;
    const providerRows = providers.length
      ? providers
          .map((provider) => {
            const configured = provider.configured;
            const canClear = configured;
            const controls = provider.requires_key
              ? `<div class="provider-controls">
                  <input class="path-input" type="password" data-key-provider="${attr(provider.name)}"
                    placeholder="${attr(
                      configured
                        ? "已保存，输入新 Key 可替换"
                        : `粘贴 ${providerLabel(provider.name)} API Key`,
                    )}" autocomplete="off" spellcheck="false" ${locked ? "disabled" : ""} />
                  <button class="primary-btn" data-save-key="${attr(provider.name)}" ${locked ? "disabled" : ""}>保存</button>
                  ${canClear ? `<button class="ghost-btn" data-clear-key="${attr(provider.name)}" ${locked ? "disabled" : ""}>清除</button>` : ""}
                </div>`
              : `<div class="provider-controls"><span class="provider-status ok">本地服务，不需要 Key</span></div>`;
            return `<div class="provider-row">
              <div class="provider-head">
                <span class="provider-name">${escapeHtml(providerLabel(provider.name))}</span>
                <span class="provider-status ${configured || !provider.requires_key ? "ok" : ""}">${escapeHtml(providerStatus(provider))}</span>
              </div>
              ${provider.base_url ? `<div class="provider-base" title="${attr(provider.base_url)}">${escapeHtml(provider.base_url)}</div>` : ""}
              ${controls}
            </div>`;
          })
          .join("")
      : `<div class="settings-note">providers.yaml 里还没有可配置的 Provider。</div>`;
    const accessRows = models.length
      ? models
          .map(
            (model) => `<div class="access-row ${model.available === false ? "muted" : ""}">
              <span>${escapeHtml(U.modelId(model.model))}</span>
              <span class="access-provider">${escapeHtml(providerLabel(model.provider))}</span>
              <span class="access-state ${model.available === false ? "warn" : "ok"}">${model.available === false ? "未配置 Key" : "可用"}</span>
            </div>`,
          )
          .join("")
      : `<div class="settings-note">models.yaml 里还没有模型。</div>`;
    const error = state.keyStoreError
      ? `<div class="settings-note warn">${escapeHtml(state.keyStoreError)}。保存一次 Key 会替换这个文件。</div>`
      : "";
    const runningNote = locked
      ? `<div class="settings-note">这一轮还在运行，结束后才能修改 API Key。</div>`
      : "";
    return `<div class="modal-head">
      <div>
        <div class="modal-kicker">设置</div>
        <h2 class="modal-title">API Key</h2>
        <p class="modal-sub">Key 只保存在这台电脑的 <code>~/.silico/provider-keys.json</code>，不会写进会话文件，也不会随仓库提交。页面只显示掩码；同一个 Provider 下的模型共用一把 Key。</p>
      </div>
      <button class="icon-btn modal-close" data-close-modal="1" title="关闭">${icon("close", 16)}</button>
    </div>
    <div class="modal-body">
      ${error}
      ${runningNote}
      <div class="provider-list">${providerRows}</div>
      <div class="settings-models">
        <div class="settings-models-title">模型可用性</div>
        <div class="access-list">${accessRows}</div>
      </div>
    </div>
    <div class="modal-foot">
      <button class="secondary-btn" data-close-modal="1">关闭</button>
    </div>`;
  }

  function openSettings() {
    openModal(renderSettings(), { wide: true });
    el.modal.querySelectorAll("[data-save-key]").forEach((button) => {
      button.addEventListener("click", () => {
        const provider = button.dataset.saveKey;
        const input = [...el.modal.querySelectorAll("[data-key-provider]")].find(
          (node) => node.dataset.keyProvider === provider,
        );
        saveProviderKey(provider, input, button);
      });
    });
    el.modal.querySelectorAll("[data-clear-key]").forEach((button) => {
      button.addEventListener("click", () => {
        const provider = button.dataset.clearKey;
        saveProviderKey(provider, null, button, "");
      });
    });
    el.modal.querySelectorAll("[data-key-provider]").forEach((input) => {
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        const provider = input.dataset.keyProvider;
        const button = [...el.modal.querySelectorAll("[data-save-key]")].find(
          (node) => node.dataset.saveKey === provider,
        );
        saveProviderKey(provider, input, button);
      });
    });
  }

  async function saveProviderKey(provider, input, button, explicitValue = null) {
    if (state.running) {
      toast("这一轮还在运行，结束后再修改 API Key", "info");
      return;
    }
    const value = explicitValue == null ? String(input ? input.value : "").trim() : explicitValue;
    if (explicitValue == null && !value) {
      toast("先填入 API Key", "info");
      if (input) input.focus();
      return;
    }
    if (button) {
      button.disabled = true;
      button.textContent = value ? "保存中…" : "清除中…";
    }
    try {
      const data = await bridge.saveApiKey(provider, value);
      applyBootstrap(data.bootstrap);
      if (data.state) applySnapshot(data.state);
      else {
        renderProjects();
        syncComposer();
      }
      openSettings();
      toast(value ? `${providerLabel(provider)} API Key 已保存` : "本机保存的 Key 已清除", "success");
    } catch (error) {
      toast(error.message || error, "error");
      if (button) {
        button.disabled = false;
        button.textContent = value ? "保存" : "清除";
      }
    }
  }

  /* ---------- modal, toast, lightbox ---------- */

  function openModal(html, options = {}) {
    closePopup();
    el.modal.className = `modal ${options.wide ? "wide" : ""}`;
    el.modal.innerHTML = html;
    el.modalLayer.hidden = false;
    state.modalOpen = true;
    el.modal.querySelectorAll("[data-close-modal]").forEach((node) => {
      node.addEventListener("click", closeModal);
    });
    const first = el.modal.querySelector("textarea, input, button.primary-btn");
    if (first) setTimeout(() => first.focus(), 50);
  }

  function closeModal() {
    if (!state.modalOpen) return;
    state.modalOpen = false;
    el.modalLayer.hidden = true;
    el.modal.innerHTML = "";
  }

  function toast(message, type = "info", timeout = 4200) {
    const node = document.createElement("div");
    node.className = `toast ${type}`;
    const glyph = type === "error" ? "alert" : type === "success" ? "check" : "info";
    node.innerHTML = `${icon(glyph, 14)}<span>${escapeHtml(String(message))}</span><button class="toast-close" title="关闭">${icon("close", 11)}</button>`;
    el.toastLayer.appendChild(node);
    while (el.toastLayer.children.length > 4) el.toastLayer.firstElementChild.remove();
    const remove = () => {
      if (!node.isConnected) return;
      node.style.opacity = "0";
      node.style.transform = "translateY(-4px)";
      setTimeout(() => node.remove(), 180);
    };
    node.querySelector(".toast-close").addEventListener("click", remove);
    setTimeout(remove, type === "error" ? Math.max(timeout, 7000) : timeout);
  }

  function openLightbox(src) {
    el.lightboxImg.src = src;
    el.lightbox.hidden = false;
  }

  function closeLightbox() {
    el.lightbox.hidden = true;
    el.lightboxImg.removeAttribute("src");
  }

  /* ---------- copy / expand ---------- */

  async function copyMessage(messageId, button) {
    const message =
      state.snapshot &&
      state.snapshot.messages.find((item) => item.id === messageId);
    const text = message ? message.copy_text || "" : "";
    if (!text) return;
    if (await U.copyText(text)) {
      flashCopyButton(button, "已复制");
    } else {
      toast("复制失败", "error");
    }
  }

  function flashCopyButton(button, label) {
    if (!button) return;
    const original = button.innerHTML;
    button.classList.add("copied");
    button.innerHTML = `${icon("check", 12)} ${escapeHtml(label)}`;
    setTimeout(() => {
      button.classList.remove("copied");
      button.innerHTML = original;
    }, 1200);
  }

  async function copyCode(button) {
    const pre = button.closest("pre");
    if (!pre) return;
    const code = pre.querySelector("code");
    const text = (code ? code.textContent : pre.textContent) || "";
    if (await U.copyText(text)) flashCopyButton(button, "已复制");
    else toast("复制失败", "error");
  }

  async function copyImage(button) {
    const thumb = button.closest(".image-thumb");
    const img = thumb && thumb.querySelector("img");
    if (!img) return;
    if (await U.copyImageFromSrc(img.src)) {
      toast("图片已复制", "success", 1800);
    } else {
      toast("复制图片失败", "error");
    }
  }

  function toggleCode(button) {
    const wrap = button.closest(".code-lines-wrap");
    const block = wrap && wrap.querySelector(".code-lines, .diff-rows");
    if (!block) return;
    const clamped = block.classList.toggle("is-clamped");
    button.textContent = clamped ? button.dataset.label || "展开" : "折叠";
  }

  /* ---------- events ---------- */

  function bindEvents() {
    el.bootRetry.addEventListener("click", boot);

    el.agentGrid.addEventListener("click", (event) => {
      const card = event.target.closest("[data-agent-id]");
      if (card) chooseAgent(card.dataset.agentId);
    });
    el.agentsBack.addEventListener("click", () => showScreen("chat"));

    el.brandBtn.addEventListener("click", switchAgent);
    el.agentSwitch.addEventListener("click", switchAgent);
    el.backToAgents.addEventListener("click", switchAgent);
    el.addWorkspace.addEventListener("click", openAddWorkspace);
    el.emptyAddWorkspace.addEventListener("click", openAddWorkspace);

    el.projectList.addEventListener("click", (event) => {
      const newButton = event.target.closest("[data-project-new]");
      if (newButton) {
        event.stopPropagation();
        createSessionIn(newButton.dataset.projectNew);
        return;
      }
      const openButton = event.target.closest("[data-project-open]");
      if (openButton) {
        const group = state.projects.find((item) => item.path === openButton.dataset.projectOpen);
        if (group && group.sessions.length) openSession(group.path, group.sessions[0].id);
        else createSessionIn(openButton.dataset.projectOpen);
        return;
      }
      const item = event.target.closest("[data-session-id]");
      if (item) openSession(item.dataset.projectPath, item.dataset.sessionId);
    });

    el.compactBtn.addEventListener("click", openCompactionModal);
    el.settingsFab.addEventListener("click", openSettings);
    el.chatSettings.addEventListener("click", openSettings);
    el.keyBannerBtn.addEventListener("click", openSettings);
    el.edgeBtn.addEventListener("click", () => (state.drawerOpen ? closeDrawer() : openDrawer()));
    el.drawerClose.addEventListener("click", closeDrawer);
    el.drawerScrim.addEventListener("click", closeDrawer);

    el.entryList.addEventListener("click", (event) => {
      const branch = event.target.closest("[data-branch-id]");
      if (branch) {
        event.stopPropagation();
        openBranch(branch.dataset.branchId);
        return;
      }
      const row = event.target.closest("[data-entry-id]");
      if (row) scrollToEntry(row.dataset.entryId);
    });
    el.entryList.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const row = event.target.closest("[data-entry-id]");
      if (row) {
        event.preventDefault();
        scrollToEntry(row.dataset.entryId);
      }
    });

    el.modalScrim.addEventListener("click", closeModal);
    el.lightboxClose.addEventListener("click", closeLightbox);
    el.lightbox.addEventListener("click", (event) => {
      if (event.target === el.lightbox || event.target === el.lightboxImg) closeLightbox();
    });

    el.input.addEventListener("input", () => {
      autoResize();
      syncComposer();
    });
    el.input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && state.running) {
        event.preventDefault();
        submit("followup");
        return;
      }
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        submit(state.running ? "steer" : "send");
      }
    });
    el.input.addEventListener("paste", (event) => {
      const items = Array.from(event.clipboardData ? event.clipboardData.items : []);
      const files = items
        .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
        .map((item) => item.getAsFile())
        .filter(Boolean);
      if (files.length) {
        event.preventDefault();
        addFiles(files);
      }
    });
    el.input.addEventListener("blur", () => {
      /* the skill popup is closed by outside mousedown, not blur: clicking
         a skill must not dismiss it first */
    });

    el.attachBtn.addEventListener("click", () => el.fileInput.click());
    el.fileInput.addEventListener("change", async () => {
      await addFiles(el.fileInput.files);
      el.fileInput.value = "";
    });
    el.skillBtn.addEventListener("click", () => openSkillMenu(el.skillBtn));
    el.modelBtn.addEventListener("click", openModelMenu);
    el.thinkingBtn.addEventListener("click", openThinkingMenu);
    el.sendBtn.addEventListener("click", () => submit(state.running ? "steer" : "send"));
    el.followupBtn.addEventListener("click", () => submit("followup"));

    el.activeSkill.addEventListener("click", (event) => {
      if (event.target.closest("[data-clear-skill]")) {
        state.activeSkill = null;
        renderActiveSkill();
        syncComposer();
        el.input.focus();
      }
    });

    el.composer.addEventListener("dragover", (event) => {
      if (!event.dataTransfer) return;
      const hasImage = Array.from(event.dataTransfer.items || []).some(
        (item) => item.kind === "file" && item.type.startsWith("image/"),
      );
      if (!hasImage) return;
      event.preventDefault();
      el.composer.classList.add("drag-over");
    });
    el.composer.addEventListener("dragleave", () => el.composer.classList.remove("drag-over"));
    el.composer.addEventListener("drop", (event) => {
      if (!event.dataTransfer) return;
      const files = Array.from(event.dataTransfer.files || []).filter((file) =>
        String(file.type).startsWith("image/"),
      );
      if (!files.length) return;
      event.preventDefault();
      el.composer.classList.remove("drag-over");
      addFiles(files);
    });

    document.addEventListener("click", (event) => {
      const copy = event.target.closest("[data-copy-message]");
      if (copy) {
        copyMessage(copy.dataset.copyMessage, copy);
        return;
      }
      const code = event.target.closest(".code-copy");
      if (code) {
        copyCode(code);
        return;
      }
      const imageCopy = event.target.closest("[data-copy-image]");
      if (imageCopy) {
        event.stopPropagation();
        copyImage(imageCopy);
        return;
      }
      const expand = event.target.closest("[data-expand]");
      if (expand) {
        toggleCode(expand);
        return;
      }
      const remove = event.target.closest("[data-remove-attachment]");
      if (remove) {
        state.attachments.splice(Number(remove.dataset.removeAttachment), 1);
        renderAttachments();
        syncComposer();
        return;
      }
      const dismiss = event.target.closest("[data-dismiss-queue]");
      if (dismiss) {
        state.queues.delete(dismiss.dataset.dismissQueue);
        renderQueueStrip();
        return;
      }
      const thumb = event.target.closest(".image-thumb");
      if (thumb) {
        const img = thumb.querySelector("img");
        if (img) openLightbox(img.src);
        return;
      }
      const link = event.target.closest(".md a");
      if (link) {
        event.preventDefault();
        bridge.openExternal(link.href).catch((error) => toast(error.message || error, "error"));
        return;
      }
    });

    document.addEventListener("toggle", (event) => {
      const node = event.target;
      if (!(node instanceof HTMLDetailsElement)) return;
      const key = node.dataset.detailKey;
      if (!key) return;
      if (node.open) state.expanded.add(key);
      else state.expanded.delete(key);
    }, true);

    document.addEventListener("mousedown", (event) => {
      if (!state.popup) return;
      if (el.popupLayer.contains(event.target)) return;
      if (event.target.closest("#skill-btn, #model-btn, #thinking-btn")) return;
      closePopup();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (state.popup) {
          closePopup();
          return;
        }
        if (state.modalOpen) {
          closeModal();
          return;
        }
        if (state.drawerOpen) {
          closeDrawer();
          return;
        }
        if (!el.lightbox.hidden) closeLightbox();
        return;
      }
      const meta = event.metaKey || event.ctrlKey;
      if (meta && event.key.toLowerCase() === "b") {
        event.preventDefault();
        if (state.screen === "chat" && state.session) {
          state.drawerOpen ? closeDrawer() : openDrawer();
        }
        return;
      }
      if (meta && event.key.toLowerCase() === "n") {
        event.preventDefault();
        if (state.screen === "chat") newSession();
        return;
      }
      if (!state.popup || state.popup.kind !== "menu") return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const items = state.popup.items;
        if (!items.length) return;
        const step = event.key === "ArrowDown" ? 1 : -1;
        let index = (state.popup.activeIndex + step + items.length) % items.length;
        for (let tries = 0; tries < items.length && items[index].disabled; tries += 1) {
          index = (index + step + items.length) % items.length;
        }
        state.popup.activeIndex = index;
        updateMenuActive();
        return;
      }
      if (event.key === "Enter") {
        event.preventDefault();
        const item = state.popup.items[state.popup.activeIndex];
        const onPick = state.popup.onPick;
        if (item && !item.disabled) {
          closePopup();
          if (onPick) onPick(item.value);
        }
      }
    });

    window.addEventListener("resize", () => {
      if (state.popup) closePopup();
    });
    el.transcript.addEventListener("scroll", () => {
      if (state.popup) closePopup();
    }, { passive: true });
  }

  /* ---------- start ---------- */

  boot();
})();
