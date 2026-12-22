import os
from datetime import datetime
from flask import Flask, request, jsonify, send_file, abort, make_response

# Root directory that's browsable. Mounted read-only in the container at /data,
# pointing at your actual store on the host via the compose volume.
ROOT = os.path.realpath(os.environ.get("BROWSE_ROOT", "/data"))

app = Flask(__name__)


def _is_within_root(path: str) -> bool:
    try:
        return os.path.commonpath([ROOT, path]) == ROOT
    except ValueError:
        return False


def safe_path(rel_path: str) -> str:
    """Resolve a user-supplied relative path against ROOT, rejecting path
    traversal, symlinks escaping ROOT, and hidden dotfiles/directories."""
    if not rel_path:
        return ROOT
    if "\x00" in rel_path or "\\" in rel_path:
        abort(403)

    parts = [p for p in rel_path.split("/") if p]
    for part in parts:
        if part.startswith("."):
            abort(403)

    candidate = os.path.join(ROOT, *parts)
    real = os.path.realpath(candidate)
    if not _is_within_root(real):
        abort(403)
    return real


@app.route("/api/files/list")
def list_dir():
    rel = request.args.get("path", "")
    full = safe_path(rel)
    if not os.path.isdir(full):
        abort(404)

    entries = []
    with os.scandir(full) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            # Never expose symlinks pointing outside ROOT.
            if entry.is_symlink() and not _is_within_root(os.path.realpath(entry.path)):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            is_dir = entry.is_dir()
            entries.append({
                "name": entry.name,
                "type": "dir" if is_dir else "file",
                "size": None if is_dir else stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })

    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    return jsonify({"path": rel.strip("/"), "entries": entries})


@app.route("/api/files/download")
def download():
    rel = request.args.get("path", "")
    full = safe_path(rel)
    if not os.path.isfile(full):
        abort(404)
    resp = make_response(send_file(full, as_attachment=True))
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "sandbox"
    return resp


@app.route("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=9800)
