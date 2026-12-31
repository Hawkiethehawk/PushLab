/**
 * PushLab v2 — 5-Step Wizard WebUI (Pure Vanilla ES Module, Zero Build Step)
 *
 * Security notes:
 * - All dynamic text is rendered exclusively via textContent / safe DOM builders.
 * - No HTML string injection APIs are used anywhere.
 * - All URLs assigned to href/src are validated against safe schemes.
 */

const DIST_COLORS = [
  "#2563eb",
  "#059669",
  "#d97706",
  "#7c3aed",
  "#db2777",
  "#0891b2",
  "#dc2626",
  "#4f46e5",
  "#0f766e",
  "#ca8a04",
];

const SPEC_ORDER = ["exact_160", "exact_265", "exact_625", "exact_500"];
const SPEC_LABELS = {
  exact_160: "01 · 970×160 横幅窄条",
  exact_265: "02 · 970×265 中宽横幅",
  exact_625: "03 · 970×625 主视觉",
  exact_500: "04 · 975×500 派生宽图",
};

const STYLE_LABELS = {
  japanese_cel: "日系赛璐璐",
  korean_manhwa: "韩漫",
  american_pop: "美式波普",
  modern_flat: "现代扁平插画",
  clay_paper: "黏土纸艺",
  watercolor_storybook: "水彩绘本",
  natural_lifestyle_photo: "自然生活摄影",
  miniature_3d: "精致 3D 微缩景观",
  neon_arcade: "霓虹街机",
  retro_pixel: "复古像素",
};

const POOL_STATUS_META = {
  active: { label: "启用中", cls: "badge-ok" },
  archived: { label: "已归档", cls: "badge-subtle" },
  delisted: { label: "已下架", cls: "badge-danger" },
};

const PROVIDER_HEALTH_META = {
  ok: { label: "健康可用", cls: "badge-ok" },
  missing_credentials: { label: "缺少凭据", cls: "badge-warn" },
  probe_pending: { label: "待探活", cls: "badge-warn" },
  unreachable: { label: "不可达", cls: "badge-danger" },
  error: { label: "异常", cls: "badge-danger" },
};

const THEME_STORAGE_KEY = "pushlab2.theme";

const state = {
  currentStep: 1,
  themeMode: "auto", // auto | light | dark
  health: null,

  // Step 1
  categories: [],
  categoryYamlSource: "",
  categoryLoadedAt: "",
  categoryFilter: "all",
  categorySearch: "",
  selectedCategoryId: "",

  // Step 2
  pools: [],
  selectedPoolId: "",
  selectedAppIds: new Set(),
  snapshot: null,

  // Step 3
  language: "EN",
  setCount: 12,
  liveRatio: 0.65,
  copyView: "all",
  batches: [],
  currentBatch: null,

  // Step 4
  providers: [],
  selectedProviderId: "",
  providerOverlayMap: {}, // provider_id -> boolean (default false)
  confirmGate0: false,
  manualPromptReview: false,
  dispatching: false,
  sseSource: null,
  sseStatus: "idle",
  sseLogs: [],
  sseProgress: { completed: 0, total: 0 },

  // Step 5
  mediaMode: "delivered",
  lightbox: {
    open: false,
    items: [],
    index: 0,
    actualSize: false,
  },
};

// ---------------------------------------------------------------------------
// Safe DOM & Utility Helpers
// ---------------------------------------------------------------------------

function el(tag, attrs = null, children = []) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "className") {
        node.className = String(value);
      } else if (key === "text") {
        node.textContent = String(value);
      } else if (key === "dataset" && typeof value === "object") {
        for (const [dk, dv] of Object.entries(value)) {
          if (dv !== undefined && dv !== null) {
            node.dataset[dk] = String(dv);
          }
        }
      } else if (key === "style" && typeof value === "object") {
        for (const [sk, sv] of Object.entries(value)) {
          if (sv !== undefined && sv !== null) {
            node.style[sk] = String(sv);
          }
        }
      } else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (value === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(value));
      }
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === undefined || child === null || child === false) continue;
    if (typeof child === "string" || typeof child === "number") {
      node.appendChild(document.createTextNode(String(child)));
    } else if (child instanceof Node) {
      node.appendChild(child);
    }
  }
  return node;
}

function clearNode(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function safeUrl(raw) {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return trimmed;
  if (trimmed.startsWith("data:image/")) return trimmed;
  try {
    const parsed = new URL(trimmed, window.location.origin);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.href;
    }
  } catch {
    return "";
  }
  return "";
}

function safeHex(hex, fallback = "#1d4ed8") {
  if (typeof hex !== "string") return fallback;
  const trimmed = hex.trim();
  return /^#[0-9a-fA-F]{3,8}$/.test(trimmed) ? trimmed : fallback;
}

function shortHash(value, len = 12) {
  if (!value || typeof value !== "string") return "—";
  return value.length <= len ? value : `${value.slice(0, len)}…`;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function extractEmojis(text) {
  if (typeof text !== "string" || !text) return [];
  const matches = text.match(/\p{Extended_Pictographic}(?:\uFE0F|\u200D\p{Extended_Pictographic})*/gu);
  return matches ? [...new Set(matches)] : [];
}

function showToast(message, kind = "info") {
  const root = document.getElementById("toast-root");
  if (!root) return;
  const toast = el("div", { className: "toast", dataset: { kind }, text: message });
  root.appendChild(toast);
  window.setTimeout(() => {
    toast.remove();
  }, 4200);
}

async function apiFetch(path, options = {}) {
  const init = {
    method: options.method || "GET",
    headers: { Accept: "application/json", ...(options.headers || {}) },
  };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const resp = await fetch(path, init);
  const contentType = resp.headers.get("content-type") || "";
  let payload = null;
  if (contentType.includes("application/json")) {
    payload = await resp.json();
  } else {
    const text = await resp.text();
    payload = text ? { message: text } : {};
  }
  if (!resp.ok) {
    const detail = payload?.detail || payload?.error || payload?.message || `HTTP ${resp.status}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return payload;
}

function getSelectedCategory() {
  return state.categories.find((c) => c.category_id === state.selectedCategoryId) || null;
}

function getSelectedProvider() {
  return state.providers.find((p) => p.provider_id === state.selectedProviderId) || null;
}

// ---------------------------------------------------------------------------
// Theme Management
// ---------------------------------------------------------------------------

function applyTheme(mode) {
  state.themeMode = mode;
  const root = document.documentElement;
  if (mode === "light" || mode === "dark") {
    root.setAttribute("data-theme", mode);
  } else {
    root.removeAttribute("data-theme");
  }
  try {
    localStorage.setItem(THEME_STORAGE_KEY, mode);
  } catch {
    // ignore storage errors
  }
  const label = document.getElementById("theme-toggle-label");
  if (label) {
    label.textContent = mode === "light" ? "亮色主题" : mode === "dark" ? "暗色主题" : "自动主题";
  }
}

function initTheme() {
  let saved = "auto";
  try {
    const val = localStorage.getItem(THEME_STORAGE_KEY);
    if (val === "light" || val === "dark" || val === "auto") saved = val;
  } catch {
    saved = "auto";
  }
  applyTheme(saved);
  const btn = document.getElementById("theme-toggle-btn");
  if (btn) {
    btn.addEventListener("click", () => {
      const order = ["auto", "light", "dark"];
      const next = order[(order.indexOf(state.themeMode) + 1) % order.length];
      applyTheme(next);
    });
  }
}

// ---------------------------------------------------------------------------
// Navigation & Context Bar
// ---------------------------------------------------------------------------

function updateContextBar() {
  const cat = getSelectedCategory();
  const catEl = document.getElementById("ctx-category");
  if (catEl) {
    catEl.textContent = cat
      ? `${cat.display_name} (${cat.monetization_mode === "reward" ? "网赚" : "常规"})`
      : "未选择";
  }
  const snapEl = document.getElementById("ctx-snapshot");
  if (snapEl) {
    snapEl.textContent = state.snapshot?.snapshot_hash
      ? shortHash(state.snapshot.snapshot_hash, 10)
      : "未冻结";
  }
  const batchEl = document.getElementById("ctx-batch");
  if (batchEl) {
    const b = state.currentBatch;
    batchEl.textContent = b?.batch_id
      ? `${shortHash(b.batch_id, 14)} · ${b.language_code || state.language} · ${(b.intents || []).length || b.set_count || 0}套`
      : "未生成";
  }
  const provEl = document.getElementById("ctx-provider");
  if (provEl) {
    const p = getSelectedProvider();
    provEl.textContent = p ? `${p.display_name} (${p.provider_id})` : "未选择";
  }

  // Update step descriptions
  const d1 = document.getElementById("step-desc-1");
  if (d1) d1.textContent = cat ? cat.display_name : "常规 / 网赚";
  const d2 = document.getElementById("step-desc-2");
  if (d2) d2.textContent = state.snapshot?.snapshot_hash ? "已冻结快照" : "四要素与快照";
  const d3 = document.getElementById("step-desc-3");
  if (d3) d3.textContent = state.currentBatch?.batch_id ? `${(state.currentBatch.intents || []).length} 套就绪` : "10–20 套多样性";
  const d4 = document.getElementById("step-desc-4");
  if (d4) d4.textContent = state.selectedProviderId || "四引擎与 Gate 0";

  // Done indicators
  const doneMap = {
    1: Boolean(cat),
    2: Boolean(state.snapshot?.snapshot_hash),
    3: Boolean(state.currentBatch?.batch_id),
    4: Boolean(state.selectedProviderId && state.confirmGate0),
    5: Boolean(extractBatchSets(state.currentBatch).some((s) => (s.assets || []).length > 0)),
  };
  document.querySelectorAll(".step-btn").forEach((btn) => {
    const step = Number(btn.dataset.step);
    btn.classList.toggle("done", Boolean(doneMap[step]) && step !== state.currentStep);
  });
}

function goToStep(step) {
  const num = Math.max(1, Math.min(5, Number(step) || 1));
  state.currentStep = num;
  document.querySelectorAll(".step-panel").forEach((panel) => {
    panel.classList.toggle("hidden", Number(panel.dataset.panel) !== num);
  });
  document.querySelectorAll(".step-btn").forEach((btn) => {
    const active = Number(btn.dataset.step) === num;
    btn.classList.toggle("active", active);
    if (active) btn.setAttribute("aria-current", "step");
    else btn.removeAttribute("aria-current");
  });
  updateContextBar();
  if (num === 2 && state.selectedCategoryId && state.pools.length === 0) {
    loadPools();
  }
  if (num === 3) {
    loadBatchesList();
  }
  if (num === 4) {
    if (state.providers.length === 0) loadProviders();
    renderGate0Banner();
    connectSse();
  }
  if (num === 5) {
    renderDeliveryView();
  }
}

// ---------------------------------------------------------------------------
// Health Check
// ---------------------------------------------------------------------------

async function checkHealth() {
  const pill = document.getElementById("health-pill");
  const text = document.getElementById("health-pill-text");
  try {
    const data = await apiFetch("/api/health");
    state.health = data;
    if (pill) pill.dataset.state = "ok";
    const ver = data.version ? `v${data.version}` : "在线";
    if (text) text.textContent = `服务正常 · ${ver}`;
  } catch (err) {
    if (pill) pill.dataset.state = "error";
    if (text) text.textContent = "服务未连接";
    console.warn("health check failed:", err.message);
  }
}

// ---------------------------------------------------------------------------
// Step 1: Categories
// ---------------------------------------------------------------------------

async function loadCategories(reload = false) {
  const btn = document.getElementById("btn-reload-categories");
  if (btn) btn.disabled = true;
  try {
    const url = reload ? "/api/categories?reload=true" : "/api/categories";
    const data = await apiFetch(url);
    state.categories = Array.isArray(data) ? data : data.categories || [];
    state.categoryYamlSource = data.yaml_source || data.source_dir || data.source || "config/categories/*.yaml";
    state.categoryLoadedAt = data.loaded_at || new Date().toLocaleTimeString();
    renderCategories();
    if (reload) showToast(`已热重载 ${state.categories.length} 个品类配置`, "ok");
  } catch (err) {
    showToast(`加载品类失败：${err.message}`, "error");
    const groups = document.getElementById("category-groups");
    if (groups) {
      clearNode(groups);
      groups.appendChild(el("div", { className: "empty-state", text: `无法加载品类列表：${err.message}` }));
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderCategories() {
  const srcBadge = document.getElementById("category-yaml-source");
  if (srcBadge) {
    srcBadge.textContent = `YAML 来源：${state.categoryYamlSource || "config/categories/*.yaml"}`;
  }

  const all = state.categories;
  const regularAll = all.filter((c) => c.monetization_mode !== "reward");
  const rewardAll = all.filter((c) => c.monetization_mode === "reward");

  const kpiRow = document.getElementById("category-kpi-row");
  if (kpiRow) {
    clearNode(kpiRow);
    const selected = getSelectedCategory();
    const tiles = [
      ["品类总数", String(all.length), "来自声明式 YAML"],
      ["常规品类", String(regularAll.length), "monetization_mode=regular"],
      ["网赚品类", String(rewardAll.length), "monetization_mode=reward"],
      ["当前选中", selected ? selected.display_name : "未选择", selected ? selected.category_id : "点击卡片选择"],
    ];
    for (const [label, value, sub] of tiles) {
      kpiRow.appendChild(
        el("div", { className: "kpi-tile" }, [
          el("div", { className: "kpi-label", text: label }),
          el("div", { className: "kpi-value", text: value }),
          el("div", { className: "kpi-sub mono", text: sub }),
        ])
      );
    }
  }

  const q = state.categorySearch.trim().toLowerCase();
  const matches = (cat) => {
    if (state.categoryFilter === "regular" && cat.monetization_mode === "reward") return false;
    if (state.categoryFilter === "reward" && cat.monetization_mode !== "reward") return false;
    if (!q) return true;
    const hay = [
      cat.category_id,
      cat.display_name,
      cat.description,
      cat.family,
      ...(cat.scenes || []).map((s) => `${s.scene_id} ${s.label || ""}`),
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  };

  const regular = regularAll.filter(matches);
  const reward = rewardAll.filter(matches);

  const container = document.getElementById("category-groups");
  if (!container) return;
  clearNode(container);

  const buildGroup = (title, badgeText, badgeCls, items) => {
    if (items.length === 0) return null;
    const grid = el("div", { className: "category-grid" });
    for (const cat of items) {
      const selected = cat.category_id === state.selectedCategoryId;
      const isReward = cat.monetization_mode === "reward";
      const sceneCount = Array.isArray(cat.scenes) ? cat.scenes.length : Number(cat.scene_count || 0);
      const swatchHex = safeHex(cat.brand_cta_hex, "#1d4ed8");
      const dualLabel =
        cat.dual_world_mode === "high_contrast_screen_vs_ambient" ? "高反差双世界" : "统一世界";

      const styleChips = (cat.allowed_styles || []).slice(0, 6).map((sid) =>
        el("span", { className: "chip", text: STYLE_LABELS[sid] || sid })
      );
      if ((cat.allowed_styles || []).length > 6) {
        styleChips.push(el("span", { className: "chip", text: `+${cat.allowed_styles.length - 6}` }));
      }

      const card = el(
        "button",
        {
          type: "button",
          className: `cat-card${selected ? " selected" : ""}`,
          onClick: () => selectCategory(cat.category_id),
        },
        [
          el("div", { className: "cat-card-top" }, [
            el("div", {}, [
              el("div", { className: "cat-name", text: cat.display_name || cat.category_id }),
              el("div", { className: "cat-id mono", text: cat.category_id }),
            ]),
            el("span", {
              className: `badge ${isReward ? "badge-reward" : "badge-accent"}`,
              text: isReward ? "网赚" : "常规",
            }),
          ]),
          el("p", { className: "cat-desc", text: cat.description || "—" }),
          el("div", { className: "cat-meta-row" }, [
            el("span", { className: "swatch-pill mono", title: `brand_cta_hex: ${swatchHex}` }, [
              el("span", { className: "swatch-dot", style: { backgroundColor: swatchHex } }),
              swatchHex,
            ]),
            el("span", { className: "badge badge-subtle", text: `${dualLabel}` }),
            el("span", { className: "badge badge-subtle", text: `场景 ${sceneCount}` }),
            cat.is_game ? el("span", { className: "badge badge-subtle", text: "游戏" }) : null,
            cat.allow_cash_emoji ? el("span", { className: "badge badge-reward", text: "💰 允许Emoji" }) : null,
          ]),
          el("div", { className: "chip-list" }, styleChips),
        ]
      );
      grid.appendChild(card);
    }

    return el("section", {}, [
      el("div", { className: "group-header" }, [
        el("h3", { text: title }),
        el("span", { className: `badge ${badgeCls}`, text: badgeText }),
        el("span", { className: "badge badge-subtle", text: `${items.length} 个` }),
      ]),
      grid,
    ]);
  };

  const g1 = buildGroup("常规品类", "regular", "badge-accent", regular);
  const g2 = buildGroup("网赚品类", "reward", "badge-reward", reward);
  if (g1) container.appendChild(g1);
  if (g2) container.appendChild(g2);
  if (!g1 && !g2) {
    container.appendChild(el("div", { className: "empty-state", text: "没有匹配当前筛选条件的品类。" }));
  }

  const nextBtn = document.getElementById("btn-step1-next");
  const hint = document.getElementById("step1-footer-hint");
  const sel = getSelectedCategory();
  if (nextBtn) nextBtn.disabled = !sel;
  if (hint) {
    hint.textContent = sel
      ? `已选择「${sel.display_name}」(${sel.category_id}) · dual_world_mode=${sel.dual_world_mode || "unified"}`
      : "请先选择一个品类以进入参考池锚定。";
  }
  updateContextBar();
}

function selectCategory(categoryId) {
  if (state.selectedCategoryId !== categoryId) {
    state.selectedCategoryId = categoryId;
    state.pools = [];
    state.selectedPoolId = "";
    state.selectedAppIds = new Set();
    state.snapshot = null;
  }
  renderCategories();
}

// ---------------------------------------------------------------------------
// Step 2: Reference Pools & Snapshot
// ---------------------------------------------------------------------------

async function loadPools() {
  const cat = getSelectedCategory();
  const container = document.getElementById("pool-list-container");
  const freezeBtn = document.getElementById("btn-freeze-snapshot");
  if (!cat) {
    if (container) {
      clearNode(container);
      container.appendChild(el("div", { className: "empty-state", text: "请先在 Step 1 选择一个品类。" }));
    }
    if (freezeBtn) freezeBtn.disabled = true;
    return;
  }

  if (container) {
    clearNode(container);
    container.appendChild(el("div", { className: "empty-state", text: "正在加载参考池…" }));
  }

  try {
    const data = await apiFetch(`/api/pools?category_id=${encodeURIComponent(cat.category_id)}`);
    state.pools = normalizePools(data, cat);
    if (!state.selectedPoolId && state.pools.length > 0) {
      state.selectedPoolId = state.pools[0].pool_id;
      const firstApps = state.pools[0].apps || [];
      state.selectedAppIds = new Set(
        firstApps.filter((a) => (a.status || "active") === "active").slice(0, 6).map((a) => a.app_id)
      );
    }
    if (data.latest_snapshot) {
      state.snapshot = data.latest_snapshot;
    }
    renderPools();
  } catch (err) {
    showToast(`加载参考池失败：${err.message}`, "error");
    if (container) {
      clearNode(container);
      container.appendChild(el("div", { className: "empty-state", text: `参考池加载失败：${err.message}` }));
    }
  }
}

function normalizePools(data, cat) {
  if (Array.isArray(data)) return data;
  if (Array.isArray(data.pools)) return data.pools;
  if (Array.isArray(data.apps)) {
    return [
      {
        pool_id: data.pool_id || `pool_${cat.category_id}`,
        name: data.name || `${cat.display_name} 默认参考池`,
        category_id: cat.category_id,
        monetization_mode: data.monetization_mode || cat.monetization_mode,
        apps: data.apps,
      },
    ];
  }
  return [];
}

function extractFourElements(app) {
  const bindings = app.metadata?.element_bindings || app.element_bindings || {};
  const ev = app.evidence || {};
  const pick = (key, fallbackKey) => {
    const b = bindings[key];
    if (typeof b === "string" && b.trim()) return b.trim();
    if (b && typeof b === "object") {
      const val = b.value || b.description || "";
      if (String(val).trim()) return String(val).trim();
    }
    return String(ev[fallbackKey] || "—");
  };
  return [
    ["background", pick("background", "visual_motif")],
    ["hero", pick("hero", "proof_point")],
    ["cta", pick("cta", "action_cue")],
    ["copy", pick("copy", "hook")],
  ];
}

function extractAppThumbnails(app) {
  const raw = [];
  const pushVal = (v) => {
    if (typeof v === "string" && v.trim()) raw.push(v.trim());
    else if (Array.isArray(v)) v.forEach(pushVal);
  };
  pushVal(app.thumbnails);
  pushVal(app.thumbnail_urls);
  pushVal(app.master_reference_paths);
  pushVal(app.metadata?.thumbnail_urls);
  pushVal(app.metadata?.master_reference_paths);
  pushVal(app.metadata?.screenshot_paths);
  return [...new Set(raw)].slice(0, 4);
}

function resolveThumbSrc(pathOrUrl) {
  if (!pathOrUrl) return "";
  if (pathOrUrl.startsWith("http://") || pathOrUrl.startsWith("https://") || pathOrUrl.startsWith("/") || pathOrUrl.startsWith("data:image/")) {
    return safeUrl(pathOrUrl);
  }
  return safeUrl(`/api/reference-media?path=${encodeURIComponent(pathOrUrl)}`);
}

function renderPools() {
  const banner = document.getElementById("snapshot-status-banner");
  if (banner) {
    clearNode(banner);
    if (state.snapshot?.snapshot_hash) {
      banner.className = "banner banner-ok";
      banner.appendChild(
        el("div", {}, [
          el("strong", { text: "参考池快照已冻结 · " }),
          el("span", { className: "mono", text: `snapshot_hash: ${state.snapshot.snapshot_hash}` }),
        ])
      );
      banner.appendChild(
        el("button", {
          type: "button",
          className: "btn btn-secondary btn-sm",
          text: "复制 Hash",
          onClick: () => copyText(state.snapshot.snapshot_hash, "已复制 snapshot_hash"),
        })
      );
    } else {
      banner.className = "banner hidden";
    }
  }

  const container = document.getElementById("pool-list-container");
  const freezeBtn = document.getElementById("btn-freeze-snapshot");
  if (!container) return;
  clearNode(container);

  if (state.pools.length === 0) {
    container.appendChild(el("div", { className: "empty-state", text: "当前品类暂无已入池的参考应用。" }));
    if (freezeBtn) freezeBtn.disabled = true;
    updateContextBar();
    return;
  }

  for (const pool of state.pools) {
    const apps = pool.apps || [];
    const activePool = pool.pool_id === state.selectedPoolId;
    const card = el("div", { className: "pool-card" }, [
      el("div", { className: "pool-card-header" }, [
        el("div", {}, [
          el("div", { className: "panel-actions" }, [
            el("strong", { text: pool.name || pool.pool_id }),
            el("span", { className: "badge badge-subtle mono", text: pool.pool_id }),
            el("span", {
              className: `badge ${pool.monetization_mode === "reward" ? "badge-reward" : "badge-accent"}`,
              text: pool.monetization_mode === "reward" ? "网赚" : "常规",
            }),
          ]),
          el("div", { className: "footer-hint", text: `共 ${apps.length} 个参考应用 · 已选 ${activePool ? state.selectedAppIds.size : 0} 个` }),
        ]),
        el("button", {
          type: "button",
          className: `btn btn-sm ${activePool ? "btn-primary" : "btn-secondary"}`,
          text: activePool ? "当前锚定池" : "设为当前池",
          onClick: () => {
            state.selectedPoolId = pool.pool_id;
            state.selectedAppIds = new Set(
              apps.filter((a) => (a.status || "active") === "active").slice(0, 6).map((a) => a.app_id)
            );
            renderPools();
          },
        }),
      ]),
    ]);

    const grid = el("div", { className: "pool-app-grid" });
    for (const app of apps) {
      const statusKey = String(app.status || "active").toLowerCase();
      const sm = POOL_STATUS_META[statusKey] || { label: statusKey, cls: "badge-subtle" };
      const checked = activePool && state.selectedAppIds.has(app.app_id);

      const checkbox = el("input", {
        type: "checkbox",
        checked,
        "aria-label": `选择 ${app.title || app.app_id}`,
        onChange: (e) => {
          if (!activePool) {
            state.selectedPoolId = pool.pool_id;
            state.selectedAppIds = new Set();
          }
          if (e.target.checked) state.selectedAppIds.add(app.app_id);
          else state.selectedAppIds.delete(app.app_id);
          renderPools();
        },
      });

      const evidenceCells = extractFourElements(app).map(([k, v]) =>
        el("div", { className: "evidence-cell" }, [
          el("div", { className: "evidence-key", text: k }),
          el("div", { className: "evidence-val", text: v }),
        ])
      );

      const thumbs = extractAppThumbnails(app);
      const thumbStrip =
        thumbs.length > 0
          ? el(
              "div",
              { className: "thumb-strip" },
              thumbs.map((t) => {
                const src = resolveThumbSrc(t);
                const box = el("div", { className: "thumb-box" });
                if (src) {
                  const img = el("img", { src, alt: `${app.title || app.app_id} 缩略图`, loading: "lazy" });
                  img.addEventListener("error", () => {
                    clearNode(box);
                    box.textContent = "未缓存";
                  });
                  box.appendChild(img);
                } else {
                  box.textContent = "无路径";
                }
                return box;
              })
            )
          : null;

      grid.appendChild(
        el("article", { className: "pool-app-card" }, [
          el("div", { className: "pool-app-top" }, [
            el("label", { className: "check-row" }, [
              checkbox,
              el("div", {}, [
                el("div", { style: { fontWeight: "700" }, text: app.title || app.app_id }),
                el("div", {
                  className: "cat-id mono",
                  text: app.package_name || app.app_id,
                }),
              ]),
            ]),
            el("span", { className: `badge ${sm.cls}`, text: sm.label }),
          ]),
          el("div", { className: "evidence-grid" }, evidenceCells),
          thumbStrip,
        ])
      );
    }

    card.appendChild(grid);
    container.appendChild(card);
  }

  if (freezeBtn) {
    freezeBtn.disabled = !state.selectedPoolId || state.selectedAppIds.size === 0;
  }
  updateContextBar();
}

async function freezeSnapshot() {
  const cat = getSelectedCategory();
  if (!cat || !state.selectedPoolId) return;
  const btn = document.getElementById("btn-freeze-snapshot");
  if (btn) btn.disabled = true;
  try {
    const payload = await apiFetch("/api/pools/snapshot", {
      method: "POST",
      body: {
        category_id: cat.category_id,
        pool_id: state.selectedPoolId,
        app_ids: Array.from(state.selectedAppIds),
        language_code: state.language,
      },
    });
    state.snapshot = payload.snapshot || payload;
    showToast(`快照已冻结：${shortHash(state.snapshot.snapshot_hash, 12)}`, "ok");
    renderPools();
  } catch (err) {
    showToast(`冻结快照失败：${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Step 3: Stage 3 Planning, Diversity Dashboard & Copy Cards
// ---------------------------------------------------------------------------

async function loadBatchesList() {
  const sel = document.getElementById("history-batch-select");
  if (!sel) return;
  try {
    const data = await apiFetch("/api/batches");
    const list = Array.isArray(data) ? data : data.batches || [];
    state.batches = list;
    clearNode(sel);
    sel.appendChild(el("option", { value: "", text: list.length ? "加载历史批次…" : "暂无历史批次" }));
    for (const item of list) {
      const label = `${item.batch_id} · ${item.category_id || ""} · ${item.language_code || ""} (${item.set_count || "?"}套)`;
      sel.appendChild(el("option", { value: item.batch_id, text: label }));
    }
  } catch (err) {
    console.warn("load batches failed:", err.message);
  }
}

async function loadBatchDetail(batchId) {
  if (!batchId) return;
  try {
    const data = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}`);
    state.currentBatch = normalizeBatch(data);
    renderBatchDashboard();
    renderGate0Banner();
    renderDeliveryView();
    updateContextBar();
    showToast(`已加载批次 ${shortHash(batchId, 14)}`, "ok");
  } catch (err) {
    showToast(`加载批次失败：${err.message}`, "error");
  }
}

function normalizeBatch(raw) {
  if (!raw || typeof raw !== "object") return null;
  const batchObj = raw.batch && typeof raw.batch === "object" ? { ...raw.batch, ...raw } : raw;
  return batchObj;
}

async function planBatch() {
  const cat = getSelectedCategory();
  if (!cat) {
    showToast("请先在 Step 1 选择一个品类", "warn");
    goToStep(1);
    return;
  }
  const btn = document.getElementById("btn-plan-batch");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "规划中…";
  }
  try {
    const data = await apiFetch("/api/batches/plan", {
      method: "POST",
      body: {
        category_id: cat.category_id,
        language_code: state.language,
        set_count: state.setCount,
        live_ratio: state.liveRatio,
        snapshot_id: state.snapshot?.snapshot_id || undefined,
        pool_id: state.selectedPoolId || undefined,
      },
    });
    state.currentBatch = normalizeBatch(data);
    showToast(`已生成 ${(state.currentBatch.intents || []).length || state.setCount} 套 CreativeIntent`, "ok");
    renderBatchDashboard();
    renderGate0Banner();
    updateContextBar();
    loadBatchesList();
  } catch (err) {
    showToast(`批次规划失败：${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "生成灵感与创意批次";
    }
  }
}

function computeDiversityStats(batch) {
  const intents = batch.intents || [];
  const report = batch.diversity_report || batch.diversity || {};

  const styleCounts = {};
  const modeCounts = {};
  const styleScenes = new Set();
  for (const intent of intents) {
    const sid = intent.style_id || intent.diversity_signature?.style_id || "unknown";
    styleCounts[sid] = (styleCounts[sid] || 0) + 1;
    const mode =
      intent.subject_mode ||
      intent.diversity_signature?.subject_mode ||
      (sid === "natural_lifestyle_photo" ? "live" : "stylized");
    modeCounts[mode] = (modeCounts[mode] || 0) + 1;
    const sceneKey = intent.scene_id || intent.diversity_signature?.scene_hash || intent.pillar_trace?.pillar_id || "";
    styleScenes.add(`${sid}::${sceneKey}`);
  }

  return {
    total: intents.length || batch.set_count || 0,
    passed: report.passed !== undefined ? Boolean(report.passed) : true,
    styleCounts: report.style_distribution || styleCounts,
    modeCounts: report.subject_mode_distribution || modeCounts,
    uniqueStyleScene: report.unique_style_scene_count ?? styleScenes.size,
    minHamming: report.min_pairwise_hamming ?? "—",
    maxJaccard:
      report.max_headline_jaccard !== undefined ? Number(report.max_headline_jaccard).toFixed(2) : "—",
    cooldownHits: report.cooldown_hits ?? 0,
    repairs: report.repairs || batch.auto_repairs || [],
    roundsUsed: report.rounds_used ?? 0,
  };
}

function renderDistBar(barEl, legendEl, countsMap, labelLookup) {
  clearNode(barEl);
  clearNode(legendEl);
  const entries = Object.entries(countsMap || {}).filter(([, v]) => Number(v) > 0);
  const total = entries.reduce((sum, [, v]) => sum + Number(v), 0);
  if (total === 0) {
    legendEl.appendChild(el("span", { className: "footer-hint", text: "暂无统计数据" }));
    return;
  }
  entries.sort((a, b) => Number(b[1]) - Number(a[1]));
  entries.forEach(([key, count], idx) => {
    const pct = (Number(count) / total) * 100;
    const color = DIST_COLORS[idx % DIST_COLORS.length];
    barEl.appendChild(
      el("div", {
        className: "dist-seg",
        title: `${labelLookup(key)}: ${count} (${pct.toFixed(0)}%)`,
        style: { width: `${pct}%`, backgroundColor: color },
      })
    );
    legendEl.appendChild(
      el("span", { className: "legend-item" }, [
        el("span", { className: "legend-dot", style: { backgroundColor: color } }),
        `${labelLookup(key)} · ${count} (${pct.toFixed(0)}%)`,
      ])
    );
  });
}

function renderBatchDashboard() {
  const batch = state.currentBatch;
  const dash = document.getElementById("diversity-dashboard");
  const intentsSec = document.getElementById("batch-intents-section");
  const empty = document.getElementById("step3-empty-state");

  if (!batch) {
    dash?.classList.add("hidden");
    intentsSec?.classList.add("hidden");
    empty?.classList.remove("hidden");
    return;
  }

  dash?.classList.remove("hidden");
  intentsSec?.classList.remove("hidden");
  empty?.classList.add("hidden");

  const stats = computeDiversityStats(batch);
  const lintBadge = document.getElementById("diversity-lint-badge");
  if (lintBadge) {
    lintBadge.className = `badge ${stats.passed ? "badge-ok" : "badge-warn"}`;
    lintBadge.textContent = stats.passed
      ? `L1 通过 · ${stats.roundsUsed} 轮修复`
      : `含待复核项 · ${stats.roundsUsed} 轮修复`;
  }

  const kpiRow = document.getElementById("diversity-kpi-row");
  if (kpiRow) {
    clearNode(kpiRow);
    const liveCount = stats.modeCounts.live || stats.modeCounts.real || 0;
    const actualRatio = stats.total > 0 ? (liveCount / stats.total).toFixed(2) : "—";
    const items = [
      ["唯一 (风格, 场景)", `${stats.uniqueStyleScene} / ${stats.total}`, "批次内组合去重"],
      ["最小汉明距离", String(stats.minHamming), "目标 ≥ 4"],
      ["最大标题 Jaccard", String(stats.maxJaccard), "目标 ≤ 0.35"],
      ["实拍主体比例", String(actualRatio), `配置 live_ratio=${batch.live_ratio ?? state.liveRatio}`],
      ["冷却命中", String(stats.cooldownHits), "历史窗口防撞车"],
    ];
    for (const [label, val, sub] of items) {
      kpiRow.appendChild(
        el("div", { className: "kpi-tile" }, [
          el("div", { className: "kpi-label", text: label }),
          el("div", { className: "kpi-value mono", text: val }),
          el("div", { className: "kpi-sub", text: sub }),
        ])
      );
    }
  }

  const styleBar = document.getElementById("style-dist-bar");
  const styleLegend = document.getElementById("style-dist-legend");
  if (styleBar && styleLegend) {
    renderDistBar(styleBar, styleLegend, stats.styleCounts, (k) => STYLE_LABELS[k] || k);
  }

  const modeBar = document.getElementById("subject-mode-bar");
  const modeLegend = document.getElementById("subject-mode-legend");
  if (modeBar && modeLegend) {
    const modeLabel = (k) =>
      k === "live" || k === "real" ? "实拍 / Live" : k === "stylized" ? "插画 / 风格化" : k;
    renderDistBar(modeBar, modeLegend, stats.modeCounts, modeLabel);
  }

  const repairBadge = document.getElementById("repair-count-badge");
  const repairBox = document.getElementById("repair-log-container");
  if (repairBadge) repairBadge.textContent = `${stats.repairs.length} 条`;
  if (repairBox) {
    clearNode(repairBox);
    if (stats.repairs.length === 0) {
      repairBox.appendChild(el("div", { className: "footer-hint", text: "0 轮自动修复，首轮规划已直接通过 L1 检查。" }));
    } else {
      const list = el("div", { className: "repair-list" });
      for (const rec of stats.repairs) {
        list.appendChild(
          el("div", { className: "repair-item" }, [
            el("div", { className: "repair-head" }, [
              el("span", { className: "badge badge-accent mono", text: `R${rec.round_index ?? 1}` }),
              el("span", { className: "badge badge-subtle mono", text: rec.rule_id || "auto_repair" }),
              el("span", { className: "badge badge-subtle mono", text: rec.spec_key || "batch" }),
              el("span", { text: rec.reason || "" }),
            ]),
            el("div", { className: "repair-diff" }, [
              el("span", { text: rec.before_excerpt || "—" }),
              el("span", { text: "→" }),
              el("span", { text: rec.after_excerpt || "—" }),
            ]),
          ])
        );
      }
      repairBox.appendChild(list);
    }
  }

  renderIntentCards();
}

function renderIntentCards() {
  const batch = state.currentBatch;
  const metaPill = document.getElementById("batch-meta-pill");
  const container = document.getElementById("intents-container");
  if (!batch || !container) return;

  const intents = batch.intents || [];
  if (metaPill) {
    metaPill.textContent = `batch_id=${batch.batch_id || "—"} · ${intents.length} 套`;
  }

  clearNode(container);
  for (const intent of intents) {
    const idxLabel = `#${String(intent.set_index || 1).padStart(2, "0")}`;
    const styleName = STYLE_LABELS[intent.style_id] || intent.style_id || "—";
    const copy906 = intent.copy_906 || {};
    const pushes = intent.copy_pushes || [];
    const emojis906 = extractEmojis(`${copy906.headline || ""} ${copy906.subheadline || ""} ${copy906.cta_label || ""}`);

    const children = [
      el("div", { className: "intent-top" }, [
        el("div", { className: "panel-actions" }, [
          el("span", { className: "badge badge-accent mono", text: idxLabel }),
          el("span", { className: "badge badge-subtle", text: styleName }),
        ]),
        el("span", { className: "badge badge-subtle mono", text: intent.pillar_trace?.pillar_id || intent.scene_id || "" }),
      ]),
    ];

    if (state.copyView === "all" || state.copyView === "906") {
      const bgHex = safeHex(intent.cta_bg_hex, "#1e40af");
      const textHex = safeHex(intent.cta_text_hex, "#ffffff");
      children.push(
        el("div", { className: "copy906-box" }, [
          el("div", { className: "evidence-key", text: "906 · 主视觉文案与 CTA" }),
          el("div", { className: "copy906-headline", text: copy906.headline || "—" }),
          copy906.subheadline ? el("div", { className: "copy906-sub", text: copy906.subheadline }) : null,
          el("div", { className: "cta-preview-row" }, [
            el("span", {
              className: "cta-preview-pill",
              style: { backgroundColor: bgHex, color: textHex },
              text: copy906.cta_label || "Open Now",
            }),
            el("span", {
              className: "badge badge-subtle mono",
              text: `${intent.cta_shape_id || "pill"} · ${intent.cta_material_id || "matte"}`,
            }),
          ]),
          emojis906.length > 0
            ? el("div", { className: "footer-hint", text: `Emoji 预览：${emojis906.join(" ")}` })
            : null,
        ])
      );
    }

    if (state.copyView === "all" || state.copyView === "901_903") {
      const pushList = el("div", { className: "push-list" });
      for (const item of pushes) {
        const emos = extractEmojis(`${item.title || ""} ${item.body || ""}`);
        pushList.appendChild(
          el("div", { className: "push-item" }, [
            el("div", { className: "push-head" }, [
              el("span", { className: "badge badge-subtle mono", text: item.channel || "901" }),
              item.pillar_id ? el("span", { className: "badge badge-subtle", text: item.pillar_id }) : null,
              emos.length > 0 ? el("span", { className: "footer-hint", text: emos.join(" ") }) : null,
            ]),
            el("div", { className: "push-title", text: item.title || "—" }),
            el("div", { className: "push-body", text: item.body || "—" }),
          ])
        );
      }
      if (pushes.length === 0) {
        pushList.appendChild(el("div", { className: "footer-hint", text: "无 901–903 文本推送文案。" }));
      }
      children.push(pushList);
    }

    container.appendChild(el("article", { className: "intent-card" }, children));
  }
}

// ---------------------------------------------------------------------------
// Step 4: Providers, Gate 0 & SSE Stream
// ---------------------------------------------------------------------------

async function loadProviders() {
  try {
    const data = await apiFetch("/api/providers");
    state.providers = Array.isArray(data) ? data : data.providers || [];
    for (const p of state.providers) {
      if (state.providerOverlayMap[p.provider_id] === undefined) {
        state.providerOverlayMap[p.provider_id] = false; // default OFF
      }
    }
    if (!state.selectedProviderId && state.providers.length > 0) {
      state.selectedProviderId = state.providers[0].provider_id;
    }
    renderProviders();
    renderGate0Banner();
    updateContextBar();
  } catch (err) {
    showToast(`加载生图引擎失败：${err.message}`, "error");
    const grid = document.getElementById("provider-grid");
    if (grid) {
      clearNode(grid);
      grid.appendChild(el("div", { className: "empty-state", text: `无法加载引擎列表：${err.message}` }));
    }
  }
}

async function probeProvider(providerId) {
  try {
    const report = await apiFetch(`/api/providers/${encodeURIComponent(providerId)}/probe`, {
      method: "POST",
    });
    state.providers = state.providers.map((p) =>
      p.provider_id === providerId
        ? { ...p, health: report.health || report, status: report.status || report.health?.status }
        : p
    );
    renderProviders();
    showToast(`已探活 ${providerId}：${report.status || report.health?.status || "完成"}`, report.healthy ? "ok" : "warn");
  } catch (err) {
    showToast(`探活 ${providerId} 失败：${err.message}`, "error");
  }
}

function renderProviders() {
  const grid = document.getElementById("provider-grid");
  if (!grid) return;
  clearNode(grid);

  if (state.providers.length === 0) {
    grid.appendChild(el("div", { className: "empty-state", text: "未检测到已配置的 Provider。" }));
    return;
  }

  for (const p of state.providers) {
    const selected = p.provider_id === state.selectedProviderId;
    const hStatus = p.health?.status || p.status || (p.healthy ? "ok" : "probe_pending");
    const hm = PROVIDER_HEALTH_META[hStatus] || { label: hStatus, cls: "badge-subtle" };
    const overlayOn = Boolean(state.providerOverlayMap[p.provider_id]);

    const card = el(
      "article",
      {
        className: `provider-card${selected ? " selected" : ""}`,
        tabindex: "0",
        role: "radio",
        "aria-checked": String(selected),
        onClick: () => {
          state.selectedProviderId = p.provider_id;
          renderProviders();
          renderGate0Banner();
          updateContextBar();
        },
        onKeydown: (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            state.selectedProviderId = p.provider_id;
            renderProviders();
            renderGate0Banner();
            updateContextBar();
          }
        },
      },
      [
        el("div", { className: "provider-top" }, [
          el("div", {}, [
            el("div", { className: "provider-name", text: p.display_name || p.provider_id }),
            el("div", { className: "provider-model mono", text: `${p.provider_id} · ${p.model_name || ""}` }),
          ]),
          el("span", { className: `badge ${hm.cls}`, text: hm.label }),
        ]),
        el("div", { className: "provider-specs" }, [
          el("div", { className: "spec-kv" }, [
            el("div", { className: "spec-k", text: "geometry_mode" }),
            el("div", { className: "spec-v mono", text: p.geometry_mode || "—" }),
          ]),
          el("div", { className: "spec-kv" }, [
            el("div", { className: "spec-k", text: "execution_topology" }),
            el("div", { className: "spec-v mono", text: p.execution_topology || "—" }),
          ]),
          el("div", { className: "spec-kv" }, [
            el("div", { className: "spec-k", text: "max_calls_per_set" }),
            el("div", { className: "spec-v mono", text: `${p.max_calls_per_set ?? 4} POST/套` }),
          ]),
          el("div", { className: "spec-kv" }, [
            el("div", { className: "spec-k", text: "custom_dimensions" }),
            el("div", { className: "spec-v", text: p.supports_custom_dimensions ? "支持自定义" : "固定尺寸" }),
          ]),
        ]),
        el("div", { className: "provider-footer" }, [
          el(
            "label",
            {
              className: "check-inline",
              onClick: (e) => e.stopPropagation(),
            },
            [
              el("input", {
                type: "checkbox",
                checked: overlayOn,
                onChange: (e) => {
                  state.providerOverlayMap[p.provider_id] = e.target.checked;
                },
              }),
              "overlay_cta（默认关）",
            ]
          ),
          el("button", {
            type: "button",
            className: "btn btn-secondary btn-sm",
            text: "探活",
            onClick: (e) => {
              e.stopPropagation();
              probeProvider(p.provider_id);
            },
          }),
        ]),
      ]
    );
    grid.appendChild(card);
  }
}

function renderGate0Banner() {
  const card = document.getElementById("gate0-banner");
  const riskBadge = document.getElementById("gate0-risk-badge");
  const budgetVal = document.getElementById("gate0-budget-value");
  const grid = document.getElementById("gate0-summary-grid");
  const reasonsEl = document.getElementById("gate0-reasons");
  const startBtn = document.getElementById("btn-start-generation");
  const statusText = document.getElementById("dispatch-status-text");

  const batch = state.currentBatch;
  const prov = getSelectedProvider();
  const cat = getSelectedCategory();
  const gate0 = batch?.gate0 || {};
  const setCount = (batch?.intents || []).length || batch?.set_count || state.setCount;
  const maxPerSet = prov?.max_calls_per_set ?? 4;
  const estCalls = gate0.estimated_calls ?? setCount * maxPerSet;
  const riskTier = gate0.risk_tier || (estCalls >= 48 ? "high" : estCalls >= 24 ? "medium" : "low");

  if (card) card.classList.toggle("approved", state.confirmGate0 && Boolean(batch && prov));
  if (riskBadge) {
    riskBadge.className = `badge ${state.confirmGate0 ? "badge-ok" : riskTier === "high" ? "badge-danger" : "badge-warn"}`;
    riskBadge.textContent = state.confirmGate0 ? "Gate 0 已勾选确认" : `Gate 0 · ${riskTier.toUpperCase()} 风险`;
  }
  if (budgetVal) {
    budgetVal.textContent = prov && batch ? `≤ ${estCalls} POST` : "—";
  }

  if (grid) {
    clearNode(grid);
    const kvs = [
      ["范围 (品类 × 语言)", `${cat?.category_id || batch?.category_id || "—"} × ${batch?.language_code || state.language}`],
      ["目标引擎", prov ? `${prov.display_name} (${prov.provider_id})` : "未选择"],
      ["套系数量", `${setCount} 套`],
      ["单套上限", `${maxPerSet} POST / 套`],
    ];
    for (const [k, v] of kvs) {
      grid.appendChild(
        el("div", { className: "spec-kv" }, [
          el("div", { className: "spec-k", text: k }),
          el("div", { className: "spec-v mono", text: v }),
        ])
      );
    }
  }

  if (reasonsEl) {
    clearNode(reasonsEl);
    const reasons = gate0.reasons || [
      "外发调用将先写入 dispatch_ledger 幂等占位，超时标记 uncertain，严禁自动重放。",
      "可选 CTA 叠字（overlay_cta）与人工 Prompt 审阅默认均为关闭。",
    ];
    for (const r of reasons) {
      reasonsEl.appendChild(el("li", { text: r }));
    }
  }

  const ready = Boolean(batch?.batch_id && prov && state.confirmGate0 && !state.dispatching);
  if (startBtn) startBtn.disabled = !ready;
  if (statusText) {
    if (state.dispatching) statusText.textContent = "正在派发中，请留意下方 SSE 日志…";
    else if (!batch?.batch_id) statusText.textContent = "请先在 Step 3 生成或加载一个批次。";
    else if (!prov) statusText.textContent = "请选择一个生图引擎。";
    else if (!state.confirmGate0) statusText.textContent = "请勾选 Gate 0 确认框后方可开始派发。";
    else statusText.textContent = `就绪：将向 ${prov.provider_id} 派发最多 ${estCalls} 次 POST。`;
  }
}

async function startGeneration() {
  const batch = state.currentBatch;
  const prov = getSelectedProvider();
  if (!batch?.batch_id || !prov || !state.confirmGate0) return;

  state.dispatching = true;
  renderGate0Banner();
  connectSse();
  appendSseLog("info", "dispatch", `发起生图任务：batch=${batch.batch_id}, provider=${prov.provider_id}`);

  try {
    const resp = await apiFetch(`/api/batches/${encodeURIComponent(batch.batch_id)}/generate`, {
      method: "POST",
      body: {
        provider_id: prov.provider_id,
        confirm_gate0: state.confirmGate0,
        overlay_cta: Boolean(state.providerOverlayMap[prov.provider_id]),
        manual_prompt_review: state.manualPromptReview,
      },
    });
    if (resp.batch) {
      state.currentBatch = normalizeBatch(resp.batch);
    } else if (resp.sets || resp.delivery) {
      state.currentBatch = normalizeBatch({ ...state.currentBatch, ...resp });
    }
    showToast(resp.message || "生图派发请求已提交", "ok");
    appendSseLog("ok", "dispatch", resp.message || `任务已响应，状态：${resp.status || "accepted"}`);
    renderDeliveryView();
  } catch (err) {
    showToast(`派发失败：${err.message}`, "error");
    appendSseLog("error", "dispatch", err.message);
  } finally {
    state.dispatching = false;
    renderGate0Banner();
  }
}

function connectSse() {
  if (state.sseSource && state.sseSource.readyState !== EventSource.CLOSED) return;
  const statusPill = document.getElementById("sse-status-pill");
  const setStatus = (label, cls) => {
    if (statusPill) {
      statusPill.className = `badge ${cls}`;
      statusPill.textContent = label;
    }
  };
  setStatus("连接中…", "badge-subtle");
  try {
    const es = new EventSource("/api/events");
    state.sseSource = es;

    es.onopen = () => {
      state.sseStatus = "open";
      setStatus("已连接", "badge-ok");
    };

    es.onmessage = (evt) => {
      handleSseEvent("message", evt.data);
    };

    for (const evtName of ["progress", "stage", "asset", "done", "error", "log", "heartbeat"]) {
      es.addEventListener(evtName, (evt) => {
        if (evtName === "heartbeat") return;
        handleSseEvent(evtName, evt.data);
      });
    }

    es.onerror = () => {
      state.sseStatus = "reconnecting";
      setStatus("重连中…", "badge-warn");
    };
  } catch (err) {
    setStatus("不支持 SSE", "badge-danger");
    appendSseLog("error", "sse", err.message);
  }
}

function handleSseEvent(eventType, rawData) {
  let payload = null;
  try {
    payload = JSON.parse(rawData);
  } catch {
    payload = { message: rawData };
  }
  const level =
    payload.level || (eventType === "error" ? "error" : eventType === "done" ? "ok" : "info");
  const message = payload.message || payload.summary || rawData;
  appendSseLog(level, payload.event || eventType, message);

  if (Number.isFinite(payload.completed) && Number.isFinite(payload.total) && payload.total > 0) {
    const pct = Math.max(0, Math.min(100, Math.round((payload.completed / payload.total) * 100)));
    const fill = document.getElementById("sse-progress-fill");
    if (fill) fill.style.width = `${pct}%`;
  }
  if (eventType === "done" && state.currentBatch?.batch_id) {
    loadBatchDetail(state.currentBatch.batch_id);
  }
}

function appendSseLog(level, type, message) {
  const box = document.getElementById("sse-log");
  if (!box) return;
  const line = el("div", { className: "log-line", dataset: { level } }, [
    el("span", { className: "log-time", text: new Date().toLocaleTimeString() }),
    el("span", { className: "log-type", text: String(type || "event") }),
    el("span", { className: "log-msg", text: String(message || "") }),
  ]);
  box.appendChild(line);
  while (box.children.length > 300) {
    box.removeChild(box.firstChild);
  }
  const auto = document.getElementById("chk-sse-autoscroll");
  if (!auto || auto.checked) {
    box.scrollTop = box.scrollHeight;
  }
}

// ---------------------------------------------------------------------------
// Step 5: 1:1 Gallery, Observations, Clusters & Export
// ---------------------------------------------------------------------------

function extractBatchSets(batch) {
  if (!batch) return [];
  if (Array.isArray(batch.sets) && batch.sets.length > 0) return batch.sets;
  if (Array.isArray(batch.delivery?.sets) && batch.delivery.sets.length > 0) return batch.delivery.sets;
  return [];
}

function resolveAssetUrl(asset, batchId, mode) {
  if (!asset) return "";
  if (mode === "raw") {
    if (asset.raw_url) return safeUrl(asset.raw_url);
    if (asset.raw_path && batchId) {
      return safeUrl(`/api/media/${encodeURIComponent(batchId)}?path=${encodeURIComponent(asset.raw_path)}&mode=raw`);
    }
  }
  if (asset.url) return safeUrl(asset.url);
  if (asset.delivered_url) return safeUrl(asset.delivered_url);
  if (asset.file_path && batchId) {
    const fileName = asset.file_path.split(/[\\/]/).pop();
    if (asset.media_path) return safeUrl(`/api/media/${encodeURIComponent(batchId)}/${asset.media_path}`);
    if (fileName) return safeUrl(`/api/media/${encodeURIComponent(batchId)}/${encodeURIComponent(fileName)}`);
  }
  return "";
}

function renderDeliveryView() {
  const batch = state.currentBatch;
  const exportLinks = document.getElementById("export-links-group");
  const exportMeta = document.getElementById("export-meta-text");
  const clusterBanner = document.getElementById("similarity-alert-banner");
  const gallery = document.getElementById("gallery-container");

  if (exportLinks) {
    clearNode(exportLinks);
    const manifest = batch?.manifest || batch?.delivery?.manifest || null;
    const bid = batch?.batch_id || "";
    const links = [
      { key: "preview.html", label: "preview.html", fallback: bid ? `/api/media/${encodeURIComponent(bid)}/preview.html` : "" },
      { key: "文案库.xlsx", label: "文案库.xlsx", fallback: bid ? `/api/media/${encodeURIComponent(bid)}/${encodeURIComponent("文案库.xlsx")}` : "" },
      { key: "export_manifest.json", label: "export_manifest.json", fallback: bid ? `/api/media/${encodeURIComponent(bid)}/export_manifest.json` : "" },
    ];
    for (const item of links) {
      const matchedFile = (manifest?.files || []).find((f) => String(f).endsWith(item.key));
      const href = matchedFile && bid
        ? safeUrl(`/api/media/${encodeURIComponent(bid)}/${encodeURIComponent(item.key)}`)
        : safeUrl(item.fallback);
      if (manifest && href) {
        exportLinks.appendChild(
          el("a", {
            className: "btn btn-secondary btn-sm",
            href,
            target: "_blank",
            rel: "noopener noreferrer",
            text: `打开 ${item.label}`,
          })
        );
      } else {
        exportLinks.appendChild(
          el("span", { className: "badge badge-subtle", text: `${item.label}（待导出）` })
        );
      }
    }
    if (exportMeta) {
      exportMeta.textContent = manifest?.manifest_hash
        ? `manifest_hash=${shortHash(manifest.manifest_hash, 14)} · 导出目录：${manifest.export_dir || "—"}`
        : "导出后可直接打开或下载 preview.html、文案库.xlsx 与 export_manifest.json。";
    }
  }

  // Similarity cluster banner (non-blocking)
  const clusters = batch?.similarity_clusters || batch?.delivery?.similarity_clusters || [];
  if (clusterBanner) {
    clearNode(clusterBanner);
    if (Array.isArray(clusters) && clusters.length > 0) {
      clusterBanner.className = "banner banner-warn";
      const summary = clusters
        .map((c, i) => `簇#${i + 1}: [${(c.set_indices || c.intent_ids || []).join(", ")}]`)
        .join(" · ");
      clusterBanner.appendChild(
        el("div", {}, [
          el("span", { className: "badge badge-warn", text: `相似簇告警 · ${clusters.length} 组 (blocking=false)` }),
          " ",
          summary,
        ])
      );
    } else {
      clusterBanner.className = "banner banner-warn hidden";
    }
  }

  if (!gallery) return;
  clearNode(gallery);

  const sets = extractBatchSets(batch);
  if (sets.length === 0) {
    gallery.appendChild(
      el("div", { className: "empty-state", text: "尚无已完成的批次成图。请在 Step 4 派发或从 Step 3 加载历史批次。" })
    );
    return;
  }

  // Flatten lightbox items list
  const lbItems = [];
  for (const s of sets) {
    const assetMap = new Map((s.assets || []).map((a) => [a.spec_key, a]));
    const setCard = el("article", { className: "gallery-set-card" });
    const head = el("div", { className: "gallery-set-head" }, [
      el("div", { className: "panel-actions" }, [
        el("strong", { text: `套系 ${s.set_index ? `#${String(s.set_index).padStart(2, "0")}` : s.intent_id}` }),
        el("span", { className: "badge badge-subtle mono", text: s.provider_id || state.selectedProviderId || "—" }),
      ]),
      el("span", {
        className: `badge ${s.all_blocking_ok === false ? "badge-danger" : "badge-ok"}`,
        text: s.all_blocking_ok === false ? "存在物理阻塞项" : "物理完整性通过",
      }),
    ]);
    setCard.appendChild(head);

    const specGrid = el("div", { className: "spec-grid" });
    for (const specKey of SPEC_ORDER) {
      const asset = assetMap.get(specKey) || null;
      const deliveredUrl = resolveAssetUrl(asset, batch.batch_id, "delivered");
      const rawUrl = resolveAssetUrl(asset, batch.batch_id, "raw");
      const activeUrl = state.mediaMode === "raw" ? rawUrl || deliveredUrl : deliveredUrl || rawUrl;

      const obsList = (asset?.observations || []).filter(Boolean);
      const lbIdx = lbItems.length;
      if (asset) {
        lbItems.push({
          title: `${s.intent_id} · ${SPEC_LABELS[specKey] || specKey}`,
          specKey,
          deliveredUrl,
          rawUrl,
          width: asset.width,
          height: asset.height,
          fileSizeBytes: asset.file_size_bytes,
          sha256: asset.sha256,
          observations: obsList,
        });
      }

      const frame = el("div", {
        className: "spec-aspect-frame",
        dataset: { spec: specKey },
        title: asset ? "点击进入 1:1 原始像素灯箱" : "暂无成图",
        onClick: () => {
          if (asset) openLightbox(lbItems, lbIdx);
        },
      });
      if (activeUrl) {
        const img = el("img", { src: activeUrl, alt: `${s.intent_id} ${specKey}`, loading: "lazy" });
        img.addEventListener("error", () => {
          clearNode(frame);
          frame.appendChild(el("span", { className: "footer-hint", text: "图片暂不可读" }));
        });
        frame.appendChild(img);
      } else {
        frame.appendChild(el("span", { className: "footer-hint", text: "待生成" }));
      }

      const obsRow = el("div", { className: "obs-list" });
      if (obsList.length === 0 && asset) {
        obsRow.appendChild(el("span", { className: "badge badge-subtle", text: "无异常观察" }));
      }
      for (const obs of obsList) {
        const cls = obs.blocking
          ? "badge-danger"
          : obs.severity === "warn" || !obs.passed
          ? "badge-warn"
          : "badge-ok";
        const valText = obs.metric_value !== null && obs.metric_value !== undefined ? `=${obs.metric_value}` : "";
        obsRow.appendChild(
          el("span", {
            className: `badge ${cls}`,
            title: obs.message || "",
            text: `${obs.check_id}${valText} · ${obs.blocking ? "blocking=true" : "blocking=false"}`,
          })
        );
      }

      specGrid.appendChild(
        el("div", { className: "spec-tile" }, [
          el("div", { className: "spec-tile-head" }, [
            el("span", { style: { fontWeight: "600" }, text: SPEC_LABELS[specKey] || specKey }),
            el("span", {
              className: "mono footer-hint",
              text: asset ? `${asset.width}×${asset.height} · ${formatBytes(asset.file_size_bytes)}` : "—",
            }),
          ]),
          frame,
          obsRow,
        ])
      );
    }

    setCard.appendChild(specGrid);
    gallery.appendChild(setCard);
  }
}

async function exportBundle() {
  const batch = state.currentBatch;
  if (!batch?.batch_id) {
    showToast("请先选择或生成一个批次", "warn");
    return;
  }
  const btn = document.getElementById("btn-export-bundle");
  if (btn) btn.disabled = true;
  try {
    const resp = await apiFetch(`/api/batches/${encodeURIComponent(batch.batch_id)}/export`, {
      method: "POST",
    });
    const manifest = resp.manifest || resp;
    state.currentBatch = { ...state.currentBatch, manifest };
    renderDeliveryView();
    showToast("交付包已生成", "ok");
  } catch (err) {
    showToast(`导出失败：${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Lightbox
// ---------------------------------------------------------------------------

function openLightbox(items, index) {
  state.lightbox = { open: true, items, index, actualSize: false };
  renderLightbox();
  document.getElementById("lightbox")?.classList.remove("hidden");
}

function closeLightbox() {
  state.lightbox.open = false;
  document.getElementById("lightbox")?.classList.add("hidden");
}

function renderLightbox() {
  const { items, index, actualSize } = state.lightbox;
  const item = items[index];
  if (!item) return;

  const title = document.getElementById("lightbox-title");
  const subtitle = document.getElementById("lightbox-subtitle");
  const img = document.getElementById("lightbox-img");
  const zoomBtn = document.getElementById("btn-lb-zoom");
  const meta = document.getElementById("lightbox-meta");

  if (title) title.textContent = item.title;
  if (subtitle) {
    subtitle.textContent = `${item.width}×${item.height} · ${formatBytes(item.fileSizeBytes)} · sha256=${shortHash(item.sha256, 12)}`;
  }

  const src =
    state.mediaMode === "raw"
      ? item.rawUrl || item.deliveredUrl
      : item.deliveredUrl || item.rawUrl;
  if (img) {
    img.src = src || "";
    img.alt = item.title;
    img.className = `lightbox-img ${actualSize ? "actual" : "fit"}`;
  }
  if (zoomBtn) {
    zoomBtn.textContent = actualSize ? "自适应窗口" : "1:1 原始像素";
  }

  document.querySelectorAll("[data-lb-mode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.lbMode === state.mediaMode);
  });

  if (meta) {
    clearNode(meta);
    if (!item.observations || item.observations.length === 0) {
      meta.appendChild(el("span", { className: "badge badge-subtle", text: "无像素异常观察" }));
    } else {
      for (const obs of item.observations) {
        meta.appendChild(
          el("span", {
            className: `badge ${obs.blocking ? "badge-danger" : obs.passed ? "badge-ok" : "badge-warn"}`,
            text: `${obs.check_id}: ${obs.message || (obs.passed ? "通过" : "提示")} (${obs.blocking ? "blocking=true" : "blocking=false"})`,
          })
        );
      }
    }
  }
}

async function copyText(text, successMsg) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg || "已复制", "ok");
  } catch {
    showToast("浏览器未授权剪贴板访问", "warn");
  }
}

// ---------------------------------------------------------------------------
// Wire Events & Bootstrap
// ---------------------------------------------------------------------------

function bindEvents() {
  // Stepper clicks
  document.querySelectorAll(".step-btn").forEach((btn) => {
    btn.addEventListener("click", () => goToStep(Number(btn.dataset.step)));
  });
  document.querySelectorAll("[data-goto-step]").forEach((btn) => {
    btn.addEventListener("click", () => goToStep(Number(btn.dataset.gotoStep)));
  });

  // Step 1
  document.getElementById("btn-reload-categories")?.addEventListener("click", () => loadCategories(true));
  document.getElementById("category-search")?.addEventListener("input", (e) => {
    state.categorySearch = e.target.value || "";
    renderCategories();
  });
  document.querySelectorAll("[data-cat-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.categoryFilter = btn.dataset.catFilter;
      document.querySelectorAll("[data-cat-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderCategories();
    });
  });
  document.getElementById("btn-step1-next")?.addEventListener("click", () => goToStep(2));

  // Step 2
  document.getElementById("btn-refresh-pools")?.addEventListener("click", loadPools);
  document.getElementById("btn-freeze-snapshot")?.addEventListener("click", freezeSnapshot);
  document.getElementById("btn-step2-next")?.addEventListener("click", () => goToStep(3));

  // Step 3
  document.querySelectorAll("#plan-language-group [data-lang]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.language = btn.dataset.lang;
      const hidden = document.getElementById("plan-language");
      if (hidden) hidden.value = state.language;
      document.querySelectorAll("#plan-language-group [data-lang]").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  const syncSetCount = (val) => {
    const n = Math.max(10, Math.min(20, Math.round(Number(val) || 12)));
    state.setCount = n;
    const r = document.getElementById("plan-set-count-range");
    const num = document.getElementById("plan-set-count");
    if (r) r.value = String(n);
    if (num) num.value = String(n);
  };
  document.getElementById("plan-set-count-range")?.addEventListener("input", (e) => syncSetCount(e.target.value));
  document.getElementById("plan-set-count")?.addEventListener("change", (e) => syncSetCount(e.target.value));

  const syncLiveRatio = (val) => {
    const n = Math.max(0, Math.min(1, Math.round((Number(val) || 0) * 100) / 100));
    state.liveRatio = n;
    const r = document.getElementById("plan-live-ratio-range");
    const num = document.getElementById("plan-live-ratio");
    if (r) r.value = String(n);
    if (num) num.value = String(n);
  };
  document.getElementById("plan-live-ratio-range")?.addEventListener("input", (e) => syncLiveRatio(e.target.value));
  document.getElementById("plan-live-ratio")?.addEventListener("change", (e) => syncLiveRatio(e.target.value));

  document.getElementById("btn-plan-batch")?.addEventListener("click", planBatch);
  document.getElementById("btn-refresh-batches")?.addEventListener("click", loadBatchesList);
  document.getElementById("history-batch-select")?.addEventListener("change", (e) => {
    if (e.target.value) loadBatchDetail(e.target.value);
  });

  document.querySelectorAll("[data-copy-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.copyView = btn.dataset.copyView;
      document.querySelectorAll("[data-copy-view]").forEach((b) => b.classList.toggle("active", b === btn));
      renderIntentCards();
    });
  });
  document.getElementById("btn-step3-next")?.addEventListener("click", () => goToStep(4));

  // Step 4
  document.getElementById("btn-refresh-providers")?.addEventListener("click", loadProviders);
  document.getElementById("chk-confirm-gate0")?.addEventListener("change", (e) => {
    state.confirmGate0 = e.target.checked;
    renderGate0Banner();
    updateContextBar();
  });
  document.getElementById("chk-manual-prompt-review")?.addEventListener("change", (e) => {
    state.manualPromptReview = e.target.checked;
  });
  document.getElementById("btn-start-generation")?.addEventListener("click", startGeneration);
  document.getElementById("btn-sse-reconnect")?.addEventListener("click", () => {
    if (state.sseSource) {
      state.sseSource.close();
      state.sseSource = null;
    }
    connectSse();
  });
  document.getElementById("btn-sse-clear")?.addEventListener("click", () => {
    const box = document.getElementById("sse-log");
    if (box) clearNode(box);
  });
  document.getElementById("btn-step4-next")?.addEventListener("click", () => goToStep(5));

  // Step 5
  document.querySelectorAll("[data-media-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.mediaMode = btn.dataset.mediaMode;
      document.querySelectorAll("[data-media-mode]").forEach((b) => b.classList.toggle("active", b === btn));
      renderDeliveryView();
    });
  });
  document.getElementById("btn-refresh-delivery")?.addEventListener("click", () => {
    if (state.currentBatch?.batch_id) loadBatchDetail(state.currentBatch.batch_id);
  });
  document.getElementById("btn-export-bundle")?.addEventListener("click", exportBundle);

  // Lightbox
  document.getElementById("btn-lb-close")?.addEventListener("click", closeLightbox);
  document.querySelectorAll("[data-lightbox-close]").forEach((elNode) => {
    elNode.addEventListener("click", closeLightbox);
  });
  document.getElementById("btn-lb-zoom")?.addEventListener("click", () => {
    state.lightbox.actualSize = !state.lightbox.actualSize;
    renderLightbox();
  });
  document.getElementById("lightbox-img")?.addEventListener("click", () => {
    state.lightbox.actualSize = !state.lightbox.actualSize;
    renderLightbox();
  });
  document.getElementById("btn-lb-prev")?.addEventListener("click", () => {
    if (state.lightbox.items.length === 0) return;
    state.lightbox.index = (state.lightbox.index - 1 + state.lightbox.items.length) % state.lightbox.items.length;
    renderLightbox();
  });
  document.getElementById("btn-lb-next")?.addEventListener("click", () => {
    if (state.lightbox.items.length === 0) return;
    state.lightbox.index = (state.lightbox.index + 1) % state.lightbox.items.length;
    renderLightbox();
  });
  document.querySelectorAll("[data-lb-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.mediaMode = btn.dataset.lbMode;
      document.querySelectorAll("[data-media-mode]").forEach((b) => b.classList.toggle("active", b.dataset.mediaMode === state.mediaMode));
      renderLightbox();
      renderDeliveryView();
    });
  });

  window.addEventListener("keydown", (e) => {
    if (!state.lightbox.open) return;
    if (e.key === "Escape") closeLightbox();
    else if (e.key === "ArrowLeft" && state.lightbox.items.length > 0) {
      state.lightbox.index = (state.lightbox.index - 1 + state.lightbox.items.length) % state.lightbox.items.length;
      renderLightbox();
    } else if (e.key === "ArrowRight" && state.lightbox.items.length > 0) {
      state.lightbox.index = (state.lightbox.index + 1) % state.lightbox.items.length;
      renderLightbox();
    }
  });
}

async function bootstrap() {
  initTheme();
  bindEvents();
  updateContextBar();
  await Promise.allSettled([checkHealth(), loadCategories(false)]);
}

bootstrap();
