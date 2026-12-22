import os
import time
import shutil
import threading
import psutil
import docker
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, jsonify

app = Flask(__name__)

# Path to check for storage stats — mount your actual store dir here (read-only).
STORAGE_PATH = os.environ.get("STORAGE_PATH", "/data")

# stats-api never talks to the real Docker socket. It only talks to
# docker-socket-proxy, which is locked down to read-only container info on an
# isolated internal network. Lazily initialized so startup degrades gracefully
# if the proxy isn't ready yet.
DOCKER_HOST = os.environ.get("DOCKER_HOST", "tcp://docker-socket-proxy:2375")
CACHE_TTL_S = float(os.environ.get("STATS_CACHE_TTL_S", "5"))
_docker_client = None
_docker_lock = threading.Lock()

# Short-lived snapshot cache so concurrent polls don't block ~1s per container
# and psutil.cpu_percent(interval=None) stays meaningful across requests.
_cache_lock = threading.Lock()
_cache_ts = 0.0
_cache_payload = None

# Warm up psutil's internal baseline once at import time so cpu_percent(interval=None)
# returns immediately instead of blocking on every request.
psutil.cpu_percent(interval=None)


def _get_docker_client():
    global _docker_client
    with _docker_lock:
        if _docker_client is None:
            _docker_client = docker.DockerClient(base_url=DOCKER_HOST, timeout=5)
        return _docker_client


def _reset_docker_client():
    global _docker_client
    with _docker_lock:
        if _docker_client is not None:
            try:
                _docker_client.close()
            except Exception:
                pass
            _docker_client = None


def cpu_percent_from_stats(stats: dict) -> float:
    """Standard docker-stats CPU% formula (same one `docker stats` itself uses)."""
    try:
        cpu_delta = stats["cpu_stats"]["cpu_usage"]["total_usage"] - stats["precpu_stats"]["cpu_usage"]["total_usage"]
        system_delta = stats["cpu_stats"]["system_cpu_usage"] - stats["precpu_stats"]["system_cpu_usage"]
        online_cpus = stats["cpu_stats"].get("online_cpus") or len(
            stats["cpu_stats"]["cpu_usage"].get("percpu_usage", [1])
        )
        if system_delta > 0 and cpu_delta > 0:
            return round((cpu_delta / system_delta) * online_cpus * 100, 1)
    except (KeyError, ZeroDivisionError, TypeError):
        pass
    return 0.0


def mem_mb_from_stats(stats: dict) -> int:
    """Match `docker stats` memory usage by subtracting reclaimable page cache."""
    mem = stats.get("memory_stats") or {}
    usage = mem.get("usage", 0)
    mem_details = mem.get("stats") or {}
    # cgroup v2 reports inactive_file; cgroup v1 reports total_inactive_file / cache
    cache = mem_details.get(
        "inactive_file",
        mem_details.get("total_inactive_file", mem_details.get("cache", 0)),
    )
    working_set = max(0, usage - cache)
    return round(working_set / (1024 ** 2))


def published_ports(container) -> list:
    """Extract host-published port numbers from a container's NetworkSettings."""
    ports = []
    port_map = container.attrs.get("NetworkSettings", {}).get("Ports") or {}
    for bindings in port_map.values():
        if not bindings:
            continue
        for b in bindings:
            host_port = b.get("HostPort")
            if host_port:
                ports.append(int(host_port))
    return ports


def _container_health(container) -> str | None:
    """Return Docker healthcheck status ('healthy', 'unhealthy', 'starting') or None."""
    state = container.attrs.get("State") or {}
    health = state.get("Health")
    if isinstance(health, dict):
        return health.get("Status")
    return None


def _container_stats(container):
    """Fetch one container's status/health and (when running) RAM/CPU metrics."""
    attrs = container.attrs or {}
    name = (getattr(container, "name", "") or attrs.get("Name", "")).lstrip("/").lower()
    ports = published_ports(container)
    if not name and not ports:
        return None

    state_info = attrs.get("State") or {}
    run_state = (state_info.get("Status") or getattr(container, "status", "") or "unknown").lower()
    health = _container_health(container)

    metrics = {
        "name": name,
        "state": run_state,
        "health": health,
        "ram_mb": None,
        "cpu_pct": None,
    }

    if run_state == "running":
        try:
            raw = container.stats(stream=False)
            metrics["ram_mb"] = mem_mb_from_stats(raw)
            metrics["cpu_pct"] = cpu_percent_from_stats(raw)
        except Exception:
            pass

    return name, ports, metrics


def _collect_stats() -> dict:
    # --- host-level stats (pid: host in compose lets psutil see the real host) ---
    cpu_pct = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    uptime_s = int(time.time() - psutil.boot_time())

    try:
        du = shutil.disk_usage(STORAGE_PATH)
        storage_used_gb = round((du.total - du.free) / (1024 ** 3), 1)
        storage_total_gb = round(du.total / (1024 ** 3), 1)
    except OSError:
        storage_used_gb = storage_total_gb = None

    host = {
        "cpu_pct": round(cpu_pct, 1),
        "ram_pct": round(vm.percent, 1),
        "ram_used_gb": round(vm.used / (1024 ** 3), 1),
        "ram_total_gb": round(vm.total / (1024 ** 3), 1),
        "storage_used_gb": storage_used_gb,
        "storage_total_gb": storage_total_gb,
        "uptime_s": uptime_s,
    }

    # --- per-container stats, keyed by host-published port AND container name ---
    ports = {}
    containers_map = {}
    docker_ok = True
    try:
        client = _get_docker_client()
        containers = client.containers.list(all=True)
        with ThreadPoolExecutor(max_workers=min(16, max(1, len(containers)))) as pool:
            for result in pool.map(_container_stats, containers):
                if not result:
                    continue
                name, c_ports, metrics = result
                if name:
                    containers_map[name] = metrics
                for p in c_ports:
                    ports[str(p)] = metrics
    except Exception:
        docker_ok = False
        _reset_docker_client()  # recover cleanly if docker-socket-proxy restarts

    return {
        "host": host,
        "docker_ok": docker_ok,
        "ports": ports,
        "containers": containers_map,
    }


@app.route("/api/stats")
def stats():
    global _cache_ts, _cache_payload
    now = time.monotonic()
    with _cache_lock:
        if _cache_payload is not None and (now - _cache_ts) < CACHE_TTL_S:
            return jsonify(_cache_payload)
        payload = _collect_stats()
        _cache_payload = payload
        _cache_ts = time.monotonic()
        return jsonify(payload)


@app.route("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5100)
