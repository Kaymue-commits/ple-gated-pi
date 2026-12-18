"""Checkpoint helper: atomic JSON checkpoint with sha256 of saved deliverables."""
import hashlib, json, os, tempfile, time


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def save(path, stage, deliverables, session=None, extra=None):
    state = {"stage": stage, "time": time.time(), "session": session, "deliverables": []}
    for d in deliverables:
        e = dict(d)
        p = d.get("path")
        if p and os.path.isfile(p):
            e["sha256"] = _sha(p)
            e["size"] = os.path.getsize(p)
        state["deliverables"].append(e)
    if extra:
        state.update(extra)
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".ckpt_")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    return state


def load(path):
    try:
        with open(path) as f:
            st = json.load(f)
        return st if isinstance(st, dict) and "stage" in st else None
    except Exception:
        return None
