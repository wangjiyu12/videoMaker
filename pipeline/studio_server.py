# -*- coding: utf-8 -*-
"""videoMaker Studio · 本地片场控制台（单文件后端，仅标准库）

启动:
  python pipeline\\studio_server.py            # 打开 http://127.0.0.1:8765
  python pipeline\\studio_server.py --port 9000 --no-browser

职责：把 episode.py / comfy.py 的能力包成 HTTP API 给 studio_ui.html 用。
  GET  /                  前端页面
  GET  /api/ping          探活（file:// 打开时用于自动跳转）
  GET  /api/projects      剧集列表
  GET  /api/episode?p=    剧集视图（含媒体 URL、take、质检帧）
  GET  /api/raw?p=        剧集原始 manifest（编辑器用）
  GET  /api/server        ComfyUI 状态
  GET  /api/job?p=        当前/最近任务与日志
  GET  /api/llm           大模型状态（当前提供商 / 模型 / 是否已配置 Key）
  GET  /api/storyboard_result?job=  AI 分镜草稿结果
  GET  /media/<proj>/<rel> 媒体文件（支持 Range）
  POST /api/action        run / approve / reject / qc / assemble / cover / char_flux2 / storyboard
  POST /api/project/save  新建或保存剧集（校验并规整 episode）
  POST /api/llm/models    拉取某个模型服务商的模型列表（OpenAI 兼容 / Ollama）
  POST /api/llm/config    保存自定义模型提供商（URL / Key / 模型）并测试连通
  POST /api/upload        上传角色定妆图
"""
import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import llm as _llm  # noqa: E402
except Exception:  # noqa: BLE001
    _llm = None
_LLM_CACHE = {"ts": 0.0, "st": None}

PIPELINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PIPELINE)
PROJECTS = os.path.join(ROOT, "projects")
EPISODE_PY = os.path.join(PIPELINE, "episode.py")
COMFY_PY = os.path.join(PIPELINE, "comfy.py")
UI_HTML = os.path.join(PIPELINE, "studio_ui.html")
COMFY_SERVER = os.environ.get("COMFY_SERVER", "http://192.168.92.13:8188").rstrip("/")
NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]{1,40}$")

_JOB_LOCK = threading.Lock()
_JOBS = {}
_CURRENT = {"id": None}
_JOB_START_LOCK = threading.Lock()


# ---------------------------------------------------------------- helpers
def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _safe_project(rel):
    rel = (rel or "").strip().replace("\\", "/").strip("/")
    parts = rel.split("/")
    if len(parts) != 2 or parts[0] != "projects" or ".." in parts[1] or not parts[1]:
        raise ValueError("非法项目路径")
    d = os.path.join(PROJECTS, parts[1])
    if not os.path.isfile(os.path.join(d, "episode.json")):
        raise FileNotFoundError("项目不存在: " + rel)
    return parts[1], d


def _ensure_project_dirs(pdir):
    for sub in ("assets/characters", "keyframes", "shots", "frames", "final"):
        os.makedirs(os.path.join(pdir, sub), exist_ok=True)


# ---------------------------------------------------------------- episode view
def _media_url(project_name, rel_path, mtime):
    return "/media/%s/%s?v=%d" % (urllib.parse.quote(project_name), urllib.parse.quote(rel_path.replace("\\", "/")), int(mtime))


def _list_projects():
    out = []
    if not os.path.isdir(PROJECTS):
        return out
    for name in sorted(os.listdir(PROJECTS)):
        pj = os.path.join(PROJECTS, name, "episode.json")
        if not os.path.isfile(pj):
            continue
        try:
            d = _read_json(pj)
        except Exception:  # noqa: BLE001
            continue
        shots = d.get("shots", [])
        approved = sum(1 for s in shots if s.get("status") in ("approved", "final"))
        out.append({"id": name, "rel": "projects/" + name, "title": d.get("title") or name,
                    "series": str(d.get("series") or d.get("title") or name).strip(),
                    "episode_no": int(d.get("episode_no") or 1),
                    "episode_title": str(d.get("episode_title") or "").strip(),
                    "shots": len(shots), "approved": approved,
                    "final": bool((d.get("final") or {}).get("file")),
                    "ts": os.path.getmtime(pj)})
    out.sort(key=lambda x: (x["series"], x["episode_no"]))
    return out


def _take_view(project_name, pdir, shot, take):
    rel = (take.get("file") or "").replace("\\", "/")
    ap = os.path.join(pdir, rel)
    exists = os.path.isfile(ap)
    v = {"n": take.get("n", 0), "file": rel, "seed": take.get("seed"), "elapsed": take.get("elapsed"),
         "ts": take.get("ts"), "verdict": take.get("verdict"), "note": take.get("note", ""),
         "mode": take.get("mode"), "exists": exists,
         "url": _media_url(project_name, rel, os.path.getmtime(ap)) if exists else None, "frames": []}
    fr_rel = take.get("frames") or ("frames/%s_t%d" % (shot["id"], take.get("n", 0)))
    fdir = os.path.join(pdir, fr_rel)
    if os.path.isdir(fdir):
        for fn in sorted(os.listdir(fdir)):
            if fn.lower().endswith(".png"):
                fp = os.path.join(fdir, fn)
                v["frames"].append({"name": fn, "url": _media_url(project_name, fr_rel + "/" + fn, os.path.getmtime(fp))})
    return v


def _episode_view(rel):
    name, pdir = _safe_project(rel)
    d = _read_json(os.path.join(pdir, "episode.json"))
    shots = []
    for s in d.get("shots", []):
        approved = next((t for t in reversed(s.get("takes", [])) if t.get("verdict") == "approved"), None)
        takes = [_take_view(name, pdir, s, t) for t in s.get("takes", [])]
        kf = s.get("keyframe")
        kf_url = None
        if kf and os.path.isfile(os.path.join(pdir, kf)):
            kf_url = _media_url(name, kf, os.path.getmtime(os.path.join(pdir, kf)))
        shots.append({
            "id": s["id"], "mode": s.get("mode", "B"), "status": s.get("status", "planned"),
            "frames": s.get("frames", 124), "seed": s.get("seed", 42),
            "shot_size": s.get("shot_size", ""), "camera": s.get("camera", ""),
            "characters": s.get("characters", []), "subtitle": s.get("subtitle", ""),
            "video_prompt": s.get("video_prompt", ""), "keyframe_prompt": s.get("keyframe_prompt", ""),
            "keyframe_url": kf_url, "takes": takes, "approved_take": approved.get("n") if approved else None,
            "latest_take": takes[-1] if takes else None,
        })
    chars = []
    for c in d.get("characters", []):
        ap = os.path.join(pdir, c.get("views", {}).get("front", "")) if c.get("views", {}).get("front") else None
        chars.append({"id": c["id"], "name": c.get("name", c["id"]), "look": c.get("look", ""),
                      "role": c.get("role", ""),
                      "front_url": _media_url(name, c["views"]["front"], os.path.getmtime(ap)) if ap and os.path.isfile(ap) else None,
                      "has_voice": bool(c.get("voice_ref"))})
    final = d.get("final") or {}
    final_url = None
    fp = os.path.join(pdir, final.get("file", "")) if final.get("file") else None
    if fp and os.path.isfile(fp):
        final_url = _media_url(name, final["file"], os.path.getmtime(fp))
    cp = os.path.join(pdir, "final", "cover.jpg")
    cover_url = _media_url(name, "final/cover.jpg", os.path.getmtime(cp)) if os.path.isfile(cp) else None
    elapsed = sum((t.get("elapsed") or 0) for s in shots for t in s.get("takes", []))
    return {"id": name, "rel": "projects/" + name, "title": d.get("title") or name,
            "series": str(d.get("series") or "").strip(),
            "episode_no": int(d.get("episode_no") or 1),
            "episode_title": str(d.get("episode_title") or "").strip(),
            "story": d.get("story") or {},
            "logline": d.get("logline") or "", "hook": d.get("hook") or "",
            "format": d.get("format", {}), "characters": chars, "shots": shots,
            "final": {"url": final_url, "file": final.get("file"), "duration": final.get("duration"),
                      "ts": final.get("ts")} if final_url else None,
            "cover_url": cover_url, "total_elapsed": round(elapsed, 1),
            "approved_count": sum(1 for s in shots if s["status"] in ("approved", "final")),
            "shot_count": len(shots)}


# ---------------------------------------------------------------- manifest normalize
def _norm_episode(d):
    if not isinstance(d, dict):
        raise ValueError("episode 必须是 JSON 对象")
    out = {"title": str(d.get("title") or "").strip() or "未命名剧集"}
    try:
        ep_no = max(1, int(d.get("episode_no") or 1))
    except Exception:  # noqa: BLE001
        ep_no = 1
    out["series"] = str(d.get("series") or "").strip()
    out["episode_no"] = ep_no
    out["episode_title"] = str(d.get("episode_title") or "").strip()
    story = d.get("story") if isinstance(d.get("story"), dict) else {}
    out["story"] = {"premise": str(story.get("premise") or "").strip(), "style": str(story.get("style") or "").strip()}
    for k in ("logline", "hook"):
        if d.get(k):
            out[k] = str(d.get(k)).strip()
    fmt = d.get("format") or {}
    fmt_out = {}
    for k, dv in (("width", 768), ("height", 1344), ("fps", 24), ("out_width", 1080), ("out_height", 1920)):
        try:
            fmt_out[k] = int(fmt.get(k, dv))
        except Exception:  # noqa: BLE001
            fmt_out[k] = dv
    out["format"] = fmt_out
    chars, cids = [], set()
    for i, c in enumerate(d.get("characters") or [], 1):
        if not isinstance(c, dict):
            continue
        cid = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(c.get("id") or "c%d" % i)).strip("_") or ("c%d" % i)
        while cid in cids:
            cid += "_"
        cids.add(cid)
        views = {}
        for k, v in (c.get("views") or {}).items():
            if isinstance(v, str) and v and ".." not in v:
                views[k] = v.replace("\\", "/").lstrip("/")
        chars.append({"id": cid, "name": str(c.get("name") or cid).strip() or cid,
                      "look": str(c.get("look") or "").strip(), "views": views,
                      "voice_ref": str(c.get("voice_ref") or "").strip(),
                      "role": str(c.get("role") or "").strip()})
    if not chars:
        raise ValueError("至少需要 1 个角色")
    out["characters"] = chars
    shots, sids = [], set()
    for i, s in enumerate(d.get("shots") or [], 1):
        if not isinstance(s, dict):
            continue
        sid = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(s.get("id") or "s%02d" % i)).strip("_") or ("s%02d" % i)
        while sid in sids:
            sid += "_"
        sids.add(sid)
        mode = str(s.get("mode") or "B").upper()
        if mode not in ("A", "B", "C"):
            mode = "B"
        try:
            frames = int(s.get("frames") or 124)
        except Exception:  # noqa: BLE001
            frames = 124
        frames = max(5, min(3600, frames))
        try:
            seed = int(s.get("seed") or 42)
        except Exception:  # noqa: BLE001
            seed = 42
        takes = s.get("takes") if isinstance(s.get("takes"), list) else []
        status = s.get("status") if s.get("status") in ("planned", "draft", "approved", "final") else (
            "draft" if takes else "planned")
        item = {"id": sid, "mode": mode, "frames": frames, "seed": seed,
                "characters": [str(x) for x in (s.get("characters") or []) if str(x) in cids],
                "shot_size": str(s.get("shot_size") or "").strip(),
                "camera": str(s.get("camera") or "").strip(),
                "keyframe_prompt": str(s.get("keyframe_prompt") or "").strip(),
                "video_prompt": str(s.get("video_prompt") or "").strip(),
                "subtitle": str(s.get("subtitle") or "").strip(),
                "status": status, "takes": takes}
        if s.get("keyframe"):
            item["keyframe"] = str(s["keyframe"])
        if s.get("approved_take"):
            item["approved_take"] = s["approved_take"]
        if not item["characters"]:
            # 兜底：分镜没勾出场角色，但提示词点名了某个角色 → 自动绑定，保证生成时带上定妆参考图
            text = item["video_prompt"] + "\n" + item["keyframe_prompt"]
            item["characters"] = [c["id"] for c in chars if c.get("name") and c["name"] in text]
        shots.append(item)
    if not shots:
        raise ValueError("至少需要 1 个镜头")
    out["shots"] = shots
    return out


# ---------------------------------------------------------------- jobs
def _job_public(job):
    return {"id": job["id"], "project": job["project"], "kind": job["kind"], "label": job["label"],
            "running": job["running"], "exit_code": job["exit_code"], "started": job["started"],
            "finished_at": job["finished_at"], "meta": job.get("meta"), "log": job["log"][-250:]}


def _apply_after(job):
    after = job.get("after")
    if not after:
        return
    try:
        if after.get("type") == "char_front":
            name, pdir = _safe_project(job["project"])
            ep_path = os.path.join(pdir, "episode.json")
            d = _read_json(ep_path)
            for c in d.get("characters", []):
                if c.get("id") == after["cid"]:
                    c.setdefault("views", {})["front"] = after["rel"]
                    _write_json(ep_path, d)
                    break
    except Exception as e:  # noqa: BLE001
        job["log"].append("[studio] 回写 manifest 失败: %s" % e)


def _run_job(job_id, cmd):
    job = _JOBS[job_id]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
        for line in proc.stdout:
            job["log"].append(line.rstrip("\n"))
            if len(job["log"]) > 800:
                del job["log"][:len(job["log"]) - 800]
            job["updated"] = time.time()
        rc = proc.wait()
    except Exception as e:  # noqa: BLE001
        job["log"].append("[studio] 启动失败: %s" % e)
        rc = -1
    if rc == 0:
        _apply_after(job)
    in_abs = (job.get("meta") or {}).get("in_abs")
    if in_abs and os.path.isfile(in_abs):
        try:
            os.remove(in_abs)
        except OSError:
            pass
    with _JOB_LOCK:
        job["running"] = False
        job["exit_code"] = rc
        job["finished_at"] = time.strftime("%H:%M:%S")
        job["updated"] = time.time()
        if _CURRENT.get("id") == job_id:
            _CURRENT["id"] = None


def _start_job(project_rel, kind, label, script, args, after=None, meta=None):
    proj_dir = os.path.dirname(os.path.join(ROOT, project_rel, "episode.json"))
    with _JOB_START_LOCK:
        cur = _CURRENT.get("id")
        if cur and _JOBS.get(cur, {}).get("running"):
            return None, "已有任务在跑：%s，请等它结束" % _JOBS[cur]["label"]
        jid = "%s_%d" % (kind, int(time.time() * 1000))
        cmd = [sys.executable, os.path.join(PIPELINE, script)] + [str(a) for a in args]
        job = {"id": jid, "project": project_rel, "kind": kind, "label": label, "running": True,
               "exit_code": None, "started": time.strftime("%H:%M:%S"), "finished_at": None,
               "log": ["$ %s %s" % (os.path.basename(script), " ".join(str(a) for a in args))],
               "updated": time.time(), "after": after, "meta": meta or {}}
        _JOBS[jid] = job
        if len(_JOBS) > 40:
            for k in sorted(_JOBS, key=lambda x: _JOBS[x]["updated"])[:10]:
                if k != jid and not _JOBS[k]["running"]:
                    _JOBS.pop(k, None)
        _CURRENT["id"] = jid
        threading.Thread(target=_run_job, args=(jid, cmd), daemon=True).start()
        return jid, None


def _project_job_running(rel):
    cur = _CURRENT.get("id")
    j = _JOBS.get(cur or "")
    return bool(j and j.get("running") and j.get("project") == rel)


# ---------------------------------------------------------------- LLM status / 配置
def _llm_status():
    if _llm is None:
        return {"ok": False, "error": "pipeline/llm.py 缺失"}
    if _LLM_CACHE["st"] and time.time() - _LLM_CACHE["ts"] < 15:
        return _LLM_CACHE["st"]
    st = _llm.detect()
    st = dict(st)
    cfg = _llm.load_config()
    st["num_ctx"] = cfg.get("num_ctx")
    st["num_predict"] = cfg.get("num_predict")
    st["env_override"] = bool(os.environ.get("VIDEOMAKER_LLM_URL") or os.environ.get("VIDEOMAKER_LLM_BACKEND"))
    _LLM_CACHE.update(ts=time.time(), st=st)
    return st


def _llm_req_key(b, url=""):
    """请求里的 key：None/缺省 = 沿用已保存的 key（仅当还是同一个服务地址时），字符串 = 用这个（可为空串）。"""
    if _llm is None:
        return ""
    if "key" in b and b.get("key") is not None:
        return str(b.get("key") or "").strip()
    if b.get("use_saved_key"):
        cfg = _llm.load_config()
        saved_host = urllib.parse.urlparse(cfg.get("url", "") or "").netloc
        new_host = urllib.parse.urlparse(url or "").netloc
        if saved_host and saved_host == new_host:
            return (cfg.get("key") or "").strip()
    return ""


def _llm_pull_models(b):
    if _llm is None:
        raise ValueError("pipeline/llm.py 缺失")
    url = str(b.get("url") or "")
    return _llm.list_models(str(b.get("backend") or "openai"), url, _llm_req_key(b, url))


def _llm_save_config(b):
    """保存自定义模型提供商配置到 pipeline/llm_config.json 并立刻探测一次。"""
    if _llm is None:
        raise ValueError("pipeline/llm.py 缺失")
    backend = str(b.get("backend") or "openai").strip().lower()
    if backend not in ("openai", "ollama"):
        raise ValueError("接口类型只能是 openai（OpenAI 兼容）或 ollama")
    url = _llm._norm_url(str(b.get("url") or "").strip(), backend)
    if not url.startswith(("http://", "https://")):
        raise ValueError("接口地址需以 http:// 或 https:// 开头")
    model = str(b.get("model") or "").strip()
    if not model:
        raise ValueError("请先点「拉取模型列表」并选择一个模型")
    cfg = _llm.load_config()
    old_host = urllib.parse.urlparse(cfg.get("url", "") or "").netloc
    new_host = urllib.parse.urlparse(url).netloc
    cfg.update({"backend": backend, "url": url, "model": model})
    if "key" in b and b.get("key") is not None:
        cfg["key"] = str(b.get("key") or "").strip()
    elif old_host != new_host:
        cfg["key"] = ""      # 换了服务商（地址不是同一台主机）：旧 Key 不带过去，避免把 Key 发给别的服务
    for k, dflt, lo, hi in (("num_ctx", 8192, 1024, 131072), ("num_predict", 4096, 256, 65536)):
        try:
            cfg[k] = max(lo, min(hi, int(b.get(k) if b.get(k) not in (None, "") else dflt)))
        except (TypeError, ValueError):
            pass
    if backend == "openai":
        cfg.pop("think", None)      # think 开关只对 Ollama 有效
    else:
        cfg.setdefault("think", False)
    _llm.save_config(cfg)
    _LLM_CACHE.update(ts=0, st=None)
    st = _llm.detect(force=True, save=False)
    st["saved"] = True
    st["has_key"] = bool(cfg.get("key"))
    st["env_override"] = bool(os.environ.get("VIDEOMAKER_LLM_URL") or os.environ.get("VIDEOMAKER_LLM_BACKEND"))
    _LLM_CACHE.update(ts=time.time(), st={k: v for k, v in st.items() if k not in ("saved", "env_override")})
    return st


# ---------------------------------------------------------------- ComfyUI status
def _comfy_status():
    res = {"online": False, "url": COMFY_SERVER}
    try:
        with urllib.request.urlopen(COMFY_SERVER + "/system_stats", timeout=2.5) as r:
            st = json.loads(r.read())
        d = (st.get("devices") or [{}])[0]
        res.update({"online": True, "name": d.get("name", ""),
                    "vram_free": d.get("vram_free"), "vram_total": d.get("vram_total")})
        with urllib.request.urlopen(COMFY_SERVER + "/queue", timeout=2.5) as r:
            q = json.loads(r.read())
        res["running"] = len(q.get("queue_running", []))
        res["pending"] = len(q.get("queue_pending", []))
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)[:120]
    return res


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "videoMakerStudio/2.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > 60 * 1024 * 1024:
            raise ValueError("请求体过大")
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _serve_media(self, project_name, rel_path):
        pdir = os.path.join(PROJECTS, project_name)
        ap = os.path.abspath(os.path.join(pdir, urllib.parse.unquote(rel_path)))
        if not ap.startswith(os.path.abspath(pdir) + os.sep) or not os.path.isfile(ap):
            return self._send(404, {"error": "not found"})
        size = os.path.getsize(ap)
        ctype = mimetypes.guess_type(ap)[0] or "application/octet-stream"
        if ap.lower().endswith(".mp4"):
            ctype = "video/mp4"
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        try:
            with open(ap, "rb") as f:
                f.seek(start)
                remain = length
                while remain > 0:
                    chunk = f.read(min(262144, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---- GET
    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        path, qs = urllib.parse.unquote(u.path), urllib.parse.parse_qs(u.query)  # 中文项目名 / 文件名要先解码
        try:
            if path in ("/", "/index.html"):
                with open(UI_HTML, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/ping":
                return self._send(200, {"ok": True, "app": "videoMaker-studio"})
            if path == "/api/projects":
                return self._send(200, {"projects": _list_projects()})
            if path == "/api/episode":
                return self._send(200, _episode_view((qs.get("p") or [""])[0]))
            if path == "/api/raw":
                name, pdir = _safe_project((qs.get("p") or [""])[0])
                return self._send(200, {"p": "projects/" + name, "episode": _read_json(os.path.join(pdir, "episode.json"))})
            if path == "/api/server":
                return self._send(200, _comfy_status())
            if path == "/api/llm":
                return self._send(200, _llm_status())
            if path == "/api/storyboard_result":
                jid = (qs.get("job") or [""])[0]
                job = _JOBS.get(jid)
                if not job:
                    return self._send(404, {"ok": False, "error": "任务不存在（可能已过期）"})
                if job["running"]:
                    return self._send(200, {"ok": False, "error": "还在生成中"})
                out_path = (job.get("meta") or {}).get("out_abs")
                if job.get("exit_code") != 0 or not out_path or not os.path.isfile(out_path):
                    return self._send(200, {"ok": False, "error": "生成失败，看日志"})
                try:
                    with open(out_path, encoding="utf-8") as f:
                        res = json.load(f)
                except Exception as e:  # noqa: BLE001
                    return self._send(200, {"ok": False, "error": "读取结果失败: %s" % e})
                return self._send(200, res)
            if path == "/api/job":
                rel = (qs.get("p") or [""])[0]
                with _JOB_LOCK:
                    cur = _JOBS.get(_CURRENT.get("id") or "")
                    latest = None
                    for j in sorted(_JOBS.values(), key=lambda x: x["updated"]):
                        if j["project"] == rel:
                            latest = j
                    latest = dict(latest) if latest else None
                    cur = dict(cur) if cur else None
                running = _job_public(cur) if (cur and cur["running"] and cur["project"] == rel) else None
                return self._send(200, {"running": running, "latest": _job_public(latest) if latest else None})
            if path.startswith("/media/"):
                rest = path[len("/media/"):]
                if "/" not in rest:
                    return self._send(404, {"error": "bad media path"})
                name, relp = rest.split("/", 1)
                return self._serve_media(name, relp)
            return self._send(404, {"error": "no route"})
        except FileNotFoundError as e:
            return self._send(404, {"error": str(e)})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    # ---- POST
    def do_POST(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        try:
            b = self._body()
            if u.path == "/api/action":
                return self._handle_action(b)
            if u.path == "/api/project/save":
                return self._handle_save(b)
            if u.path == "/api/llm/models":
                return self._send(200, _llm_pull_models(b))
            if u.path == "/api/llm/config":
                return self._send(200, _llm_save_config(b))
            if u.path == "/api/upload":
                return self._handle_upload(b)
            return self._send(404, {"error": "no route"})
        except ValueError as e:
            return self._send(400, {"ok": False, "error": str(e)})
        except FileNotFoundError as e:
            return self._send(404, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

    def _handle_action(self, b):
        rel = b.get("p", "")
        action = b.get("action", "")
        if action == "storyboard":
            return self._handle_storyboard(b)
        shot = b.get("shot")
        name, pdir = _safe_project(rel)
        ep_path = os.path.join(pdir, "episode.json")
        if action == "run":
            args = [ep_path, "run"]
            if shot:
                args += ["--shot", shot]
            if b.get("force"):
                args.append("--force")
            if b.get("refresh_keyframe"):
                args.append("--refresh-keyframe")
            jid, err = _start_job(rel, "run", ("生成 %s" % shot) if shot else "生成全部未完成镜头", "episode.py", args)
        elif action == "approve":
            args = [ep_path, "approve", shot]
            if b.get("take"):
                args += ["--take", str(int(b["take"]))]
            if b.get("note"):
                args += ["--note", str(b["note"])]
            jid, err = _start_job(rel, "approve", "通过 %s" % shot, "episode.py", args)
        elif action == "reject":
            args = [ep_path, "reject", shot]
            if b.get("take"):
                args += ["--take", str(int(b["take"]))]
            if b.get("note"):
                args += ["--note", str(b["note"])]
            jid, err = _start_job(rel, "reject", "驳回 %s" % shot, "episode.py", args)
        elif action == "qc":
            jid, err = _start_job(rel, "qc", "抽帧 %s" % shot, "episode.py", [ep_path, "qc", shot])
        elif action == "assemble":
            args = [ep_path, "assemble"]
            if b.get("allow_drafts"):
                args.append("--allow-drafts")
            jid, err = _start_job(rel, "assemble", "剪辑成片", "episode.py", args)
        elif action == "cover":
            args = [ep_path, "cover"]
            if shot:
                args += ["--shot", shot]
            if b.get("frame") is not None and b.get("frame") != "":
                args += ["--frame", str(int(b["frame"]))]
            if b.get("title"):
                args += ["--title", str(b["title"])]
            if b.get("tagline"):
                args += ["--tagline", str(b["tagline"])]
            jid, err = _start_job(rel, "cover", "生成封面", "episode.py", args)
        elif action == "char_flux2":
            cid = str(b.get("cid") or "")
            prompt = str(b.get("prompt") or "").strip()
            if not re.match(r"^[A-Za-z0-9_\-]+$", cid):
                raise ValueError("非法角色 id")
            if not prompt:
                raise ValueError("缺少定妆描述")
            rel_media = "assets/characters/%s_front.png" % cid
            out_abs = os.path.join(pdir, rel_media)
            args = ["flux2", "--prompt", prompt, "--width", "768", "--height", "1344", "--seed", "42",
                    "--out", out_abs, "--prefix", "videoMaker/%s_%s_front" % (name, cid)]
            ref_abs = ""
            if b.get("use_ref"):
                # 以角色当前定妆图为参考图（Flux.2 ReferenceLatent）：锁住脸，只按新提示词换服装/造型
                try:
                    ep_meta = _read_json(ep_path)
                except Exception:  # noqa: BLE001
                    ep_meta = {}
                ch = next((x for x in (ep_meta.get("characters") or []) if x.get("id") == cid), None)
                rel_ref = str(((ch or {}).get("views") or {}).get("front") or "")
                cand = os.path.normpath(os.path.join(pdir, rel_ref)) if rel_ref else ""
                if cand and cand.startswith(os.path.normpath(pdir) + os.sep) and os.path.isfile(cand):
                    ref_abs = cand
                    args += ["--ref", ref_abs]
            jid, err = _start_job(rel, "char_flux2", ("按参考图换装 %s" if ref_abs else "生成定妆图 %s") % cid,
                                  "comfy.py", args,
                                  after={"type": "char_front", "cid": cid, "rel": rel_media},
                                  meta={"cid": cid, "rel": rel_media, "use_ref": bool(ref_abs)})
        else:
            raise ValueError("未知动作: " + action)
        if err:
            return self._send(409, {"ok": False, "error": err})
        return self._send(200, {"ok": True, "job_id": jid})

    def _handle_storyboard(self, b):
        rel = str(b.get("p") or "").strip().replace("\\", "/").strip("/")
        if not (rel.startswith("projects/") and rel.count("/") == 1 and NAME_RE.match(rel.split("/", 1)[1])):
            raise ValueError("请先填写本集的项目目录名（中文 / 字母 / 数字 / _ / -）")
        name = rel.split("/", 1)[1]
        if os.path.isfile(os.path.join(PROJECTS, name, "episode.json")):
            return self._send(409, {"ok": False, "error": "已存在同名剧集 projects/%s，换个项目目录名" % name})
        existing_chars = []
        inherit_from = str(b.get("inherit_from") or "").strip()
        if inherit_from:
            sname, sdir = _safe_project(inherit_from)
            sd = _read_json(os.path.join(sdir, "episode.json"))
            existing_chars = [{"id": c.get("id"), "name": c.get("name"), "look": c.get("look", ""),
                               "role": c.get("role") or "角色", "views": c.get("views") or {},
                               "voice_ref": c.get("voice_ref", "")} for c in sd.get("characters", [])]
        series = str(b.get("series") or "").strip()
        if not series:
            raise ValueError("请填写故事名")
        try:
            ep_no = max(1, int(b.get("episode_no") or 1))
            n_shots = max(2, min(24, int(b.get("shots") or 6)))
        except (TypeError, ValueError):
            raise ValueError("集数或镜头数不是数字")
        payload = {"series": series, "premise": str(b.get("premise") or "").strip(),
                   "style": str(b.get("style") or "").strip(), "episode_no": ep_no,
                   "episode_title": str(b.get("episode_title") or "").strip(),
                   "brief": str(b.get("brief") or "").strip(), "shots": n_shots,
                   "existing_chars": existing_chars}
        tmpdir = os.path.join(ROOT, "tmp")
        os.makedirs(tmpdir, exist_ok=True)
        stamp = "%d" % int(time.time() * 1000)
        in_abs = os.path.join(tmpdir, "sb_in_%s.json" % stamp)
        out_abs = os.path.join(tmpdir, "sb_out_%s.json" % stamp)
        with open(in_abs, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        jid, err = _start_job(rel, "storyboard", "AI 生成分镜（%d 镜）" % n_shots, "storyboard.py",
                              ["--input", in_abs, "--out", out_abs],
                              meta={"out_abs": out_abs, "in_abs": in_abs, "inherit_from": inherit_from, "shots": n_shots})
        if err:
            return self._send(409, {"ok": False, "error": err})
        return self._send(200, {"ok": True, "job_id": jid})

    def _handle_save(self, b):
        rel = str(b.get("p") or "").strip().replace("\\", "/").strip("/")
        create = bool(b.get("create"))
        episode = b.get("episode")
        if not rel.startswith("projects/") or rel.count("/") != 1:
            raise ValueError("缺少项目目录名")
        name = rel.split("/", 1)[1]
        if not NAME_RE.match(name):
            raise ValueError("项目目录名只能用中文、字母、数字、_ 和 -（1–40 字）")
        pdir = os.path.join(PROJECTS, name)
        ep_path = os.path.join(pdir, "episode.json")
        exists = os.path.isfile(ep_path)
        if exists and create:
            return self._send(409, {"ok": False, "error": "已存在同名剧集：projects/%s，换个项目目录名，或直接在列表里编辑它" % name})
        if exists:
            if _project_job_running(rel):
                return self._send(409, {"ok": False, "error": "有任务在跑，等结束再保存"})
            old = _read_json(ep_path)
        elif not create:
            raise FileNotFoundError("项目不存在: " + rel)
        else:
            old = None
        clean = _norm_episode(episode)
        if old:
            for k in ("final",):
                if old.get(k):
                    clean[k] = old[k]
        os.makedirs(pdir, exist_ok=True)
        _ensure_project_dirs(pdir)
        inherit_from = str(b.get("inherit_from") or "").strip()
        if not exists and inherit_from:
            try:
                _sname, sdir = _safe_project(inherit_from)
            except Exception:  # noqa: BLE001
                sdir = None
            if sdir and os.path.abspath(sdir) != os.path.abspath(pdir):
                for c in clean["characters"]:
                    for _k, relp in (c.get("views") or {}).items():
                        if ".." in relp:
                            continue
                        src = os.path.join(sdir, relp)
                        dst = os.path.join(pdir, relp)
                        if os.path.isfile(src) and not os.path.exists(dst):
                            os.makedirs(os.path.dirname(dst), exist_ok=True)
                            shutil.copyfile(src, dst)
        _write_json(ep_path, clean)
        return self._send(200, {"ok": True, "p": rel, "created": not exists, "episode": clean})

    def _handle_upload(self, b):
        rel = str(b.get("p") or "")
        name, pdir = _safe_project(rel)
        cid = str(b.get("cid") or "")
        if not re.match(r"^[A-Za-z0-9_\-]+$", cid):
            raise ValueError("非法角色 id")
        data = str(b.get("data") or "")
        m = re.match(r"^data:image/(png|jpeg|jpg|webp);base64,(.+)$", data, re.S)
        if not m:
            raise ValueError("只支持 png / jpg / webp 图片")
        ext = "jpg" if m.group(1) in ("jpeg", "jpg") else m.group(1)
        raw = base64.b64decode(m.group(2))
        if len(raw) > 15 * 1024 * 1024:
            raise ValueError("图片超过 15MB")
        cdir = os.path.join(pdir, "assets", "characters")
        os.makedirs(cdir, exist_ok=True)
        for old in os.listdir(cdir):
            if old.startswith(cid + "_front."):
                try:
                    os.remove(os.path.join(cdir, old))
                except OSError:
                    pass
        rel_media = "assets/characters/%s_front.%s" % (cid, ext)
        with open(os.path.join(pdir, rel_media), "wb") as f:
            f.write(raw)
        ep_path = os.path.join(pdir, "episode.json")
        d = _read_json(ep_path)
        for c in d.get("characters", []):
            if c.get("id") == cid:
                c.setdefault("views", {})["front"] = rel_media
                _write_json(ep_path, d)
                break
        return self._send(200, {"ok": True, "rel": rel_media})


def main():
    ap = argparse.ArgumentParser(description="videoMaker Studio 本地控制台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    url = "http://%s:%d/" % (args.host, args.port)
    print("videoMaker Studio 已启动: %s" % url)
    print("（关闭本窗口 / Ctrl+C 停止控制台；生成任务由本机 python 执行，关掉浏览器不影响）")
    if not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(0.6), webbrowser.open(url)), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()