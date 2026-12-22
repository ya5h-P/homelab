// ---- config ----
// Derived from whatever address the browser used to load this page, so the
// dashboard works the same on LAN IP, Tailscale IP, or a local hostname.
const HOST = window.location.hostname;
const services = [
  { name: "Jellyfin",     port: 8290, path: "/", container: "jellyfin" },
  { name: "Sonarr",       port: 8989, path: "/", container: "sonarr" },
  { name: "Radarr",       port: 7878, path: "/", container: "radarr" },
  { name: "Lidarr",       port: 8686, path: "/", container: "lidarr" },
  { name: "Bazarr",       port: 6767, path: "/", container: "bazarr" },
  { name: "Prowlarr",     port: 9696, path: "/", container: "prowlarr" },
  { name: "qBittorrent",  port: 8080, path: "/", container: "qbittorrent" },
  { name: "FlareSolverr", port: 8191, path: "/", container: "flaresolverr" },
  { name: "Nextcloud",    port: 8090, path: "/", container: "nextcloud-nextcloud-1" },
];
const PING_INTERVAL_MS = 15000;

// Same-origin endpoints proxied by Nginx — no CORS or extra exposed ports.
const FILES_API = "/api/files";
const STATS_ENDPOINT = "/api/stats";
// ----------------

document.getElementById("host-ip").textContent = HOST;

const grid = document.getElementById("grid");
const state = {};

function getCookie(name) {
  const prefix = `${name}=`;
  for (const part of document.cookie.split(";")) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return "";
}

function redirectToLogin() {
  const next = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.replace(`/login?next=${next}`);
}

document.getElementById("logout-btn").addEventListener("click", async () => {
  try {
    await fetch("/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Accept": "application/json",
        "X-CSRF-Token": getCookie("fh_csrf"),
      },
    });
  } finally {
    window.location.replace("/login");
  }
});

function fmtRam(mb) {
  if (mb == null) return "--";
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)}gb` : `${Math.round(mb)}mb`;
}

function fmtUptime(sec) {
  if (sec == null) return "--";
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  return d > 0 ? `${d}d ${h}h` : `${h}h`;
}

function fmtSize(bytes) {
  if (bytes == null) return "";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let val = bytes / 1024;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i += 1;
  }
  return `${val >= 10 ? val.toFixed(0) : val.toFixed(1)} ${units[i]}`;
}

const RING_CIRCUMFERENCE = 263.9;
function setRing(id, percent) {
  const el = document.getElementById(id);
  const pct = Math.max(0, Math.min(100, percent));
  el.style.strokeDashoffset = RING_CIRCUMFERENCE - (pct / 100) * RING_CIRCUMFERENCE;
  el.classList.remove("warn", "hot");
  if (pct >= 85) el.classList.add("hot");
  else if (pct >= 60) el.classList.add("warn");
}

function setMetricText(el, text) {
  el.replaceChildren();
  const b = document.createElement("b");
  b.textContent = text;
  el.appendChild(b);
  el.classList.remove("dim");
}

function resetMetric(el) {
  el.textContent = "--";
  el.classList.add("dim");
}

function buildRow(svc) {
  const id = `svc-${svc.port}`;
  const row = document.createElement("div");
  row.className = "row body";

  const cell = document.createElement("div");
  cell.className = "svc-cell";

  const status = document.createElement("div");
  status.className = "status pending";
  status.id = `${id}-status`;
  const dot = document.createElement("span");
  dot.className = "dot";
  status.appendChild(dot);

  const info = document.createElement("div");
  const nameEl = document.createElement("div");
  nameEl.className = "svc-name";
  nameEl.textContent = svc.name;
  const portEl = document.createElement("div");
  portEl.className = "svc-port";
  portEl.id = `${id}-meta`;
  portEl.textContent = `:${svc.port}`;
  info.append(nameEl, portEl);

  cell.append(status, info);

  const ramEl = document.createElement("div");
  ramEl.className = "metric dim";
  ramEl.id = `${id}-ram`;
  ramEl.textContent = "--";

  const cpuEl = document.createElement("div");
  cpuEl.className = "metric dim";
  cpuEl.id = `${id}-cpu`;
  cpuEl.textContent = "--";

  const link = document.createElement("a");
  link.className = "launch";
  link.href = `http://${HOST}:${svc.port}${svc.path}`;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = "open →";

  row.append(cell, ramEl, cpuEl, link);
  grid.appendChild(row);
  state[svc.port] = { online: null };
}

services.forEach(buildRow);

function setServiceStatus(svc, cls, online, detail, tooltip) {
  const id = `svc-${svc.port}`;
  const statusEl = document.getElementById(`${id}-status`);
  const metaEl = document.getElementById(`${id}-meta`);
  statusEl.className = `status ${cls}`;
  statusEl.title = tooltip || "";
  metaEl.textContent = detail ? `:${svc.port} · ${detail}` : `:${svc.port}`;
  state[svc.port].online = online;
}

function markAllServicesUnknown(reason) {
  services.forEach((svc) => {
    setServiceStatus(svc, "pending", null, reason ? "offline?" : "", reason);
    resetMetric(document.getElementById(`svc-${svc.port}-ram`));
    resetMetric(document.getElementById(`svc-${svc.port}-cpu`));
  });
  updateSummary();
}

function applyContainerStatus(svc, m, dockerOk) {
  const ramEl = document.getElementById(`svc-${svc.port}-ram`);
  const cpuEl = document.getElementById(`svc-${svc.port}-cpu`);

  if (!dockerOk) {
    setServiceStatus(svc, "pending", null, "", "docker-socket-proxy unreachable");
    resetMetric(ramEl);
    resetMetric(cpuEl);
    return;
  }

  if (!m) {
    setServiceStatus(svc, "down", false, "not found", "container not found");
    resetMetric(ramEl);
    resetMetric(cpuEl);
    return;
  }

  const runState = m.state || "unknown";
  const health = m.health;

  if (runState === "running") {
    if (health === "unhealthy") {
      setServiceStatus(svc, "down", false, "unhealthy", "running (unhealthy)");
    } else if (health === "starting") {
      setServiceStatus(svc, "pending", null, "starting", "running (starting)");
    } else {
      const tip = health === "healthy" ? "running (healthy)" : "running";
      setServiceStatus(svc, "ok", true, "", tip);
    }
  } else if (runState === "restarting") {
    setServiceStatus(svc, "pending", false, "restarting", "restarting");
  } else {
    setServiceStatus(svc, "down", false, runState, runState);
  }

  if (m.ram_mb != null) setMetricText(ramEl, fmtRam(m.ram_mb));
  else resetMetric(ramEl);

  if (m.cpu_pct != null) setMetricText(cpuEl, `${m.cpu_pct}%`);
  else resetMetric(cpuEl);
}

async function pullStats() {
  try {
    const res = await fetch(STATS_ENDPOINT, {
      cache: "no-store",
      credentials: "same-origin",
      signal: AbortSignal.timeout(10000),
    });
    if (res.status === 401) {
      redirectToLogin();
      return;
    }
    if (!res.ok) {
      markAllServicesUnknown(`stats-api error (${res.status})`);
      return;
    }
    const data = await res.json();
    const dockerOk = data.docker_ok !== false;
    const portsMap = data.ports || {};
    const containersMap = data.containers || {};

    services.forEach((svc) => {
      const explicitKey = svc.container ? svc.container.toLowerCase() : "";
      const fallbackKey = svc.name.toLowerCase();
      const m =
        (explicitKey && containersMap[explicitKey]) ||
        portsMap[svc.port] ||
        containersMap[fallbackKey];
      applyContainerStatus(svc, m, dockerOk);
    });
    updateSummary();

    if (data.host) {
      const h = data.host;

      if (h.cpu_pct != null) {
        document.getElementById("host-cpu").textContent = `${h.cpu_pct}%`;
        setRing("ring-cpu", h.cpu_pct);
      }

      if (h.ram_pct != null) {
        const ramPct = Math.round(h.ram_pct);
        document.getElementById("host-ram").textContent = `${ramPct}%`;
        setRing("ring-ram", ramPct);
      } else if (h.ram_used_gb != null && h.ram_total_gb) {
        const ramPct = Math.round((h.ram_used_gb / h.ram_total_gb) * 100);
        document.getElementById("host-ram").textContent = `${ramPct}%`;
        setRing("ring-ram", ramPct);
      }

      document.getElementById("host-uptime").textContent = fmtUptime(h.uptime_s);

      const storageEl = document.getElementById("host-storage");
      if (h.storage_used_gb != null && h.storage_total_gb) {
        storageEl.replaceChildren(
          document.createTextNode(`${h.storage_used_gb}`),
          Object.assign(document.createElement("span"), {
            textContent: `/ ${h.storage_total_gb}gb`,
          })
        );
      } else {
        storageEl.textContent = "--";
      }
    }
  } catch (e) {
    markAllServicesUnknown("stats-api unreachable");
  }
}

function updateSummary() {
  const vals = Object.values(state);
  const up = vals.filter((v) => v.online === true).length;
  const down = vals.filter((v) => v.online === false).length;
  document.getElementById("cnt-ok").textContent = up;
  document.getElementById("cnt-total").textContent = services.length;

  const frac = document.getElementById("svc-fraction");
  frac.style.color = down > 0 ? "var(--down)" : "";
}

function pingAll() {
  pullStats();
}

function tickClock() {
  const now = new Date();
  document.getElementById("clock").textContent = now.toLocaleTimeString("en-GB");
}

async function fetchChildren(path) {
  const res = await fetch(`${FILES_API}/list?path=${encodeURIComponent(path)}`, {
    cache: "no-store",
    credentials: "same-origin",
  });
  if (res.status === 401) {
    redirectToLogin();
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error(String(res.status));
  const data = await res.json();
  return data.entries;
}

function makeMessageNode(className, text) {
  const el = document.createElement("div");
  el.className = className;
  el.textContent = text;
  return el;
}

let fbStatusTimer = null;
function setFileStatus(text) {
  const el = document.getElementById("fb-status");
  if (!el) return;
  el.textContent = text;
  if (fbStatusTimer) clearTimeout(fbStatusTimer);
  if (text) {
    fbStatusTimer = setTimeout(() => {
      el.textContent = "";
    }, 4000);
  }
}

async function downloadFile(filePath, fileName) {
  const url = `${FILES_API}/download?path=${encodeURIComponent(filePath)}`;
  try {
    const check = await fetch(url, {
      method: "HEAD",
      cache: "no-store",
      credentials: "same-origin",
    });
    if (check.status === 401) {
      redirectToLogin();
      return;
    }
    if (!check.ok) {
      setFileStatus(`download failed (${check.status})`);
      return;
    }
  } catch (e) {
    setFileStatus("can't reach files-api");
    return;
  }

  const a = document.createElement("a");
  a.href = url;
  a.download = fileName;
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function makeRow(entry, path, prefix, isLast) {
  const connector = isLast ? "└── " : "├── ";
  const isDir = entry.type === "dir";
  const label = isDir ? `${entry.name}/` : entry.name;

  const row = document.createElement("div");
  row.className = "tree-row clickable";

  const prefixSpan = document.createElement("span");
  prefixSpan.className = "tree-prefix";
  prefixSpan.textContent = `${prefix}${connector}`;

  const nameSpan = document.createElement("span");
  nameSpan.className = `tree-name ${isDir ? "dir" : "file"}`;
  nameSpan.textContent = label;

  row.append(prefixSpan, nameSpan);

  if (!isDir && entry.size != null) {
    const sizeSpan = document.createElement("span");
    sizeSpan.className = "tree-size";
    sizeSpan.textContent = fmtSize(entry.size);
    row.appendChild(sizeSpan);
  }

  if (isDir) {
    const childPath = path ? `${path}/${entry.name}` : entry.name;
    const childPrefix = prefix + (isLast ? "    " : "│   ");
    const wrap = document.createElement("div");
    wrap.className = "tree-children";
    wrap.style.display = "none";
    let loaded = false;
    let loading = false;
    let expanded = false;

    row.addEventListener("click", async () => {
      if (loading) return;
      if (!loaded) {
        loading = true;
        wrap.replaceChildren(makeMessageNode("tree-loading", `${childPrefix}loading…`));
        wrap.style.display = "block";
        try {
          const entries = await fetchChildren(childPath);
          renderNodes(wrap, entries, childPath, childPrefix);
          loaded = true;
          expanded = true;
        } catch (e) {
          wrap.replaceChildren(
            makeMessageNode("tree-loading", `${childPrefix}can't reach files-api — click to retry`)
          );
        } finally {
          loading = false;
        }
      } else {
        expanded = !expanded;
        wrap.style.display = expanded ? "block" : "none";
      }
    });

    return [row, wrap];
  }

  row.addEventListener("click", () => {
    const filePath = path ? `${path}/${entry.name}` : entry.name;
    downloadFile(filePath, entry.name);
  });
  return [row, null];
}

function renderNodes(container, entries, path, prefix) {
  container.replaceChildren();
  if (entries.length === 0) {
    container.appendChild(makeMessageNode("tree-empty", `${prefix}(empty)`));
    return;
  }
  entries.forEach((entry, i) => {
    const isLast = i === entries.length - 1;
    const [row, wrap] = makeRow(entry, path, prefix, isLast);
    container.appendChild(row);
    if (wrap) container.appendChild(wrap);
  });
}

let treeLoading = false;
async function initTree() {
  if (treeLoading) return;
  treeLoading = true;
  const refreshBtn = document.getElementById("fb-refresh");
  if (refreshBtn) refreshBtn.disabled = true;

  const root = document.getElementById("fb-tree");
  const rootHeader = document.createElement("div");
  rootHeader.className = "tree-row";
  const dot = document.createElement("span");
  dot.className = "tree-name dir";
  dot.textContent = ".";
  rootHeader.appendChild(dot);

  root.replaceChildren(rootHeader, makeMessageNode("tree-loading", "loading…"));

  try {
    const entries = await fetchChildren("");
    const body = document.createElement("div");
    renderNodes(body, entries, "", "");
    root.replaceChildren(rootHeader.cloneNode(true), body);
  } catch (e) {
    root.replaceChildren(
      makeMessageNode("tree-loading", "can't reach files-api — check it's running")
    );
  } finally {
    treeLoading = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

const fbRefreshBtn = document.getElementById("fb-refresh");
if (fbRefreshBtn) {
  fbRefreshBtn.addEventListener("click", initTree);
}

pingAll();
setInterval(() => {
  if (!document.hidden) pingAll();
}, PING_INTERVAL_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    pingAll();
    tickClock();
  }
});
tickClock();
setInterval(tickClock, 1000);
initTree();
