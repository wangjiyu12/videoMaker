# -*- coding: utf-8 -*-
"""videoMaker · 大模型（LLM）客户端（仅标准库）

后端支持：
  1) OpenAI 兼容 /v1/chat/completions（自定义模型提供商：内网 vLLM / 硅基流动 / 通义 / DeepSeek 等，填 URL + API Key）
  2) Ollama 原生 /api/chat（如 http://192.168.92.13:11434，模型 qwen3.8:27b）

推荐在 Studio 顶栏「模型设置」里图形化配置：填 URL、Key → 拉取模型列表 → 选模型 → 保存并测试。
配置写入 pipeline/llm_config.json：
  {backend: "openai" | "ollama", url: "http://host:port/v1", key: "sk-...", model: "...", num_ctx: 8192, num_predict: 4096, think: false}

配置优先级：环境变量 > pipeline/llm_config.json > 自动发现（仅在没配 url 时做，并写回缓存）
  VIDEOMAKER_LLM_BACKEND = ollama | openai
  VIDEOMAKER_LLM_URL     = http://192.168.92.13:11434
  VIDEOMAKER_LLM_MODEL   = qwen3.8:27b
  VIDEOMAKER_LLM_KEY     = （openai 后端用）
  VIDEOMAKER_LLM_CTX     = 8192      num_ctx
  VIDEOMAKER_LLM_NUMPRED = 4096      最大输出 token

CLI:
  python pipeline\\llm.py status                       # 探测当前配置 / 可用后端
  python pipeline\\llm.py models --url http://x/v1 --key sk-xx   # 拉取模型列表
  python pipeline\\llm.py set --url http://x/v1 --key sk-xx --model qwen3-max   # 写入配置
  python pipeline\\llm.py ask "你好"                    # 试聊一句
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PIPELINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PIPELINE)
CONFIG_PATH = os.path.join(PIPELINE, "llm_config.json")
COMFY_SERVER = os.environ.get("COMFY_SERVER", "http://192.168.92.13:8188").rstrip("/")
_COMFY_HOST = COMFY_SERVER.split("//", 1)[-1].split(":", 1)[0].split("/", 1)[0]

DEFAULTS = {"backend": "ollama", "url": "", "model": "", "key": "", "num_ctx": 8192, "num_predict": 4096}

_BAD_MODEL_HINTS = ("embed", "rerank")


def _log(msg):
    print("[llm] " + msg, flush=True)


def _norm_url(url, backend="openai"):
    """规整 Base URL：去空白/尾斜杠；OpenAI 兼容模式去掉误粘的 /chat/completions；
    只填了 协议://主机:端口 没带路径时补 /v1（最常见情况）。"""
    url = (url or "").strip().rstrip("/")
    if backend == "openai":
        for suf in ("/chat/completions", "/completions"):
            if url.endswith(suf):
                url = url[:-len(suf)].rstrip("/")
        try:
            p = urllib.parse.urlparse(url)
            if p.scheme in ("http", "https") and p.netloc and p.path in ("", "/"):
                url += "/v1"
        except ValueError:
            pass
    return url


def _to_text(v):
    """content 可能是字符串，也可能是 [{type:text,text:...}] 数组。"""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "".join((p.get("text") or "") if isinstance(p, dict) else str(p) for p in v)
    return ""


def _err_text(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode("utf-8", "replace").strip()[:300]
        except Exception:  # noqa: BLE001
            body = ""
        return ("HTTP %s %s" % (e.code, body)).strip()
    return "%s: %s" % (type(e).__name__, str(e)[:200])


def _http_json(url, payload=None, headers=None, timeout=20):
    data = None
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---------------------------------------------------------------- config / discovery
def load_config():
    cfg = dict(DEFAULTS)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update({k: v for k, v in json.load(f).items() if v is not None})
        except Exception:  # noqa: BLE001
            pass
    env = os.environ
    if env.get("VIDEOMAKER_LLM_BACKEND"):
        cfg["backend"] = env["VIDEOMAKER_LLM_BACKEND"].strip().lower()
    if env.get("VIDEOMAKER_LLM_URL"):
        cfg["url"] = env["VIDEOMAKER_LLM_URL"].strip()
    if env.get("VIDEOMAKER_LLM_MODEL"):
        cfg["model"] = env["VIDEOMAKER_LLM_MODEL"].strip()
    if env.get("VIDEOMAKER_LLM_KEY"):
        cfg["key"] = env["VIDEOMAKER_LLM_KEY"].strip()
    elif env.get("LLM_API_KEY") and not cfg.get("key"):
        cfg["key"] = env["LLM_API_KEY"].strip()
    for k, envk in (("num_ctx", "VIDEOMAKER_LLM_CTX"), ("num_predict", "VIDEOMAKER_LLM_NUMPRED")):
        if env.get(envk):
            try:
                cfg[k] = int(env[envk])
            except ValueError:
                pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _pick_model(models, prefer=""):
    names = [m for m in models if not any(h in m.lower() for h in _BAD_MODEL_HINTS)]
    if prefer and prefer in models:
        return prefer
    # 优先 qwen 系带明确参数量的指令模型（排除 oblit 之类实验变体）
    cand = [m for m in names if "qwen" in m.lower() and "oblit" not in m.lower()]
    if cand:
        return cand[0]
    if names:
        return names[0]
    return models[0] if models else ""


def detect(force=False, save=True):
    """返回 {ok, backend, url, model, models, detail, error, configured, has_key}"""
    cfg = load_config()
    url = (cfg.get("url") or "").strip()
    if url:
        # 用户已显式配置了地址：只验证它，绝不再自动切到别的服务（避免把用户配置覆盖成 Ollama）
        st = _probe(cfg.get("backend", "ollama"), url, cfg.get("key", ""), cfg.get("model", ""))
        st["configured"] = True
        st["has_key"] = bool(cfg.get("key"))
        return st
    # 没配 url 时才做自动发现
    ollama_cands = []
    for h in (_COMFY_HOST, "127.0.0.1"):
        if h and ("http://%s:11434" % h) not in ollama_cands:
            ollama_cands.append("http://%s:11434" % h)
    for backend, urls in (("ollama", ollama_cands),):
        for u in urls:
            s = _probe(backend, u, cfg.get("key", ""), cfg.get("model", ""))
            if s["ok"]:
                new_cfg = dict(cfg)
                new_cfg.update({"backend": s["backend"], "url": s["url"], "model": s["model"]})
                if save and (new_cfg != cfg):
                    save_config(new_cfg)
                _log("已自动发现本地大模型: %s @ %s（模型 %s）" % (s["backend"], s["url"], s["model"]))
                s["configured"] = False
                s["has_key"] = bool(cfg.get("key"))
                return s
    return {"ok": False, "backend": cfg.get("backend", "ollama"), "url": "", "model": cfg.get("model", ""),
            "models": [], "detail": "", "configured": False, "has_key": bool(cfg.get("key")),
            "error": "还没有配置大模型：点「模型设置」填接口地址与 API Key（或编辑 pipeline/llm_config.json）"}


def _parse_model_list(res):
    data = None
    if isinstance(res, dict):
        data = res.get("data") if res.get("data") is not None else res.get("models")
    elif isinstance(res, list):
        data = res
    models = []
    for m in (data or []):
        if isinstance(m, str):
            models.append(m)
        elif isinstance(m, dict):
            models.append(m.get("id") or m.get("name") or m.get("model") or "")
    return sorted(set(m for m in models if m))


def list_models(backend="openai", url="", key="", timeout=12):
    """拉取模型列表（Studio「拉取模型列表」按钮用）。返回 {ok, backend, url, models, detail, error}"""
    backend = (backend or "openai").strip().lower()
    url = _norm_url(url, backend)
    out = {"ok": False, "backend": backend, "url": url, "models": [], "detail": "", "error": ""}
    if not url:
        out["error"] = "请先填接口地址，如 http://192.168.92.13:8000/v1"
        return out
    if not url.startswith(("http://", "https://")):
        out["error"] = "接口地址需以 http:// 或 https:// 开头"
        return out
    try:
        if backend == "ollama":
            tags = _http_json(url + "/api/tags", timeout=timeout)
            out["models"] = sorted(set(m.get("name", "") for m in (tags.get("models") or []) if m.get("name")))
            out["detail"] = "Ollama 原生接口"
            out["ok"] = True
            if not out["models"]:
                out["ok"] = False
                out["error"] = "Ollama 里还没有已安装的模型"
            return out
        hdr = {"Authorization": "Bearer " + key} if key else {}
        cands = [url]
        if not urllib.parse.urlparse(url).path.rstrip("/").endswith("/v1"):
            cands.append(url + "/v1")
        last = None
        for cand in cands:
            try:
                res = _http_json(cand + "/models", headers=hdr, timeout=timeout)
                out["models"] = _parse_model_list(res)
                out["url"] = cand
                out["detail"] = "OpenAI 兼容接口"
                out["ok"] = bool(out["models"])
                if not out["models"]:
                    out["error"] = "接口能连上，但返回的模型列表是空的（可能这个 Key 没有可用模型权限）"
                return out
            except urllib.error.HTTPError as he:
                last = he
                if he.code in (404, 400, 405):
                    continue  # 可能少了 /v1 前缀，换下一个候选地址
                break
            except Exception as e:  # noqa: BLE001
                last = e
                break
        if isinstance(last, urllib.error.HTTPError):
            if last.code == 401:
                out["error"] = "HTTP 401：API Key 无效或没填对"
            elif last.code == 403:
                out["error"] = "HTTP 403：这个 Key 没有权限访问模型列表"
            elif last.code == 404:
                out["error"] = "HTTP 404：地址路径不对（OpenAI 兼容接口一般填到 /v1 为止，如 http://主机:端口/v1）"
            else:
                out["error"] = _err_text(last)
        elif last is not None:
            out["error"] = "连不上接口：" + _err_text(last)
        return out
    except Exception as e:  # noqa: BLE001
        out["error"] = "连不上接口：" + _err_text(e)
        return out


def _probe(backend, url, key, prefer_model):
    url = _norm_url(url, backend)
    out = {"ok": False, "backend": backend, "url": url, "model": prefer_model, "models": [], "detail": "", "error": ""}
    if not url:
        out["error"] = "未配置地址"
        return out
    try:
        if backend == "ollama":
            tags = _http_json(url + "/api/tags", timeout=4)
            models = [m.get("name", "") for m in (tags.get("models") or []) if m.get("name")]
            out["models"] = models
            if not models:
                out["error"] = "Ollama 无已安装模型"
                return out
            out["model"] = _pick_model(models, prefer_model)
            out["ok"] = bool(out["model"])
            try:
                ver = _http_json(url + "/api/version", timeout=4)
                out["detail"] = "Ollama " + str(ver.get("version", ""))
            except Exception:  # noqa: BLE001
                pass
        else:
            hdr = {"Authorization": "Bearer " + key} if key else {}
            res = _http_json(url + "/models", headers=hdr, timeout=6)
            models = _parse_model_list(res)
            out["models"] = models
            out["model"] = _pick_model(models, prefer_model) if models else (prefer_model or "")
            out["ok"] = bool(out["model"])
            out["detail"] = "OpenAI 兼容"
            if not out["model"]:
                out["error"] = "接口可达但没有模型"
        return out
    except urllib.error.HTTPError as e:
        out["error"] = "HTTP %s" % e.code
        if e.code == 401:
            out["error"] += "（API Key 无效或没填）"
        elif e.code == 404:
            out["error"] += "（地址路径不对，OpenAI 兼容一般填到 /v1 为止）"
        return out
    except Exception as e:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
        return out


# ---------------------------------------------------------------- chat
def _strip_think(text):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I)
    text = re.sub(r"^\s*<think>.*", "", text, flags=re.S | re.I) if "<think>" in text else text
    return text.strip()


def extract_json(text):
    """从模型输出里抠出第一个完整 JSON 对象（容忍 ```json 围栏 / 前后废话 / 尾逗号）。"""
    text = _strip_think(text or "")
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start < 0:
        raise ValueError("模型输出里没有 JSON")
    depth, in_str, esc, end = 0, False, False, -1
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        raise ValueError("JSON 不完整（可能被 max token 截断）")
    raw = text[start:end + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        fixed = re.sub(r",\s*([}\]])", r"\1", raw)
        return json.loads(fixed)


def _stream_lines(resp, extract):
    """逐行读 NDJSON/SSE，extract(obj) 返回 (正文增量, 思考增量, done)。期间定期打印进度。"""
    parts, think_len, done, last_log = [], 0, False, time.time()
    t0 = time.time()
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
            if line == "[DONE]":
                break
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        piece, think, done = extract(obj)
        if piece:
            parts.append(piece)
        if think:
            think_len += len(think)
        if time.time() - last_log > 15:
            last_log = time.time()
            if parts:
                _log("生成中… 已 %d 字 / %.0fs" % (sum(len(p) for p in parts), time.time() - t0))
            elif think_len:
                _log("模型思考中… %d 字 / %.0fs" % (think_len, time.time() - t0))
            else:
                _log("模型加载 / 读提示词中… %.0fs" % (time.time() - t0))
        if done:
            break
    if think_len and not parts:
        _log("提示：模型只输出了思考过程（%d 字），没有正文" % think_len)
    return "".join(parts)


_THINK_BUDGET = {}   # (url, model) -> 思考模型实测需要的 max_tokens（进程内记住，后续直接给足，不再先撞墙）
_NO_RF = set()       # (url, model) -> 深度思考型模型：不送 response_format=json_object（开了 json 约束会把预算全耗在思考上）
_THINKY = set()      # (url, model) -> 该模型回复里带过思考字段（reasoning / reasoning_content / thinking）


def _read_openai_stream(resp, log_every=15):
    """读 OpenAI 兼容回复：标准 SSE 流（data: {...}）与非流式整包 JSON 都兼容；期间定期打印进度。
    返回 (正文, meta)：meta = {"finish": 结束原因, "think_len": 思考字数, "chunks": 收到块数}。
    “思考模型”的思考文字位置各家不同：vLLM 网关多为 delta.reasoning，DeepSeek/Qwen 等为 delta.reasoning_content，
    另有 delta.thinking —— 这里都只当“思考进度”，不进正文。"""
    parts, think_len, last_log, t0, buf = [], 0, time.time(), time.time(), ""
    meta = {"finish": "", "think_len": 0, "chunks": 0}

    def _think_of(d):
        if not isinstance(d, dict):
            return ""
        for k in ("reasoning_content", "reasoning", "thinking"):
            t = _to_text(d.get(k))
            if t:
                return t
        return ""

    def _ext(o):
        ch = (o.get("choices") or [{}])[0] or {}
        msg = ch.get("message") or {}
        delta = ch.get("delta") or {}
        piece = _to_text(delta.get("content")) or _to_text(msg.get("content"))
        th = _think_of(delta) or _think_of(msg)
        fr = str(ch.get("finish_reason") or "")
        return piece, th, fr, bool(msg)

    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
            if line == "[DONE]":
                break
        obj = None
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            buf += line  # 非流式整包 JSON 可能被拆成多行：攒起来再试
            try:
                obj = json.loads(buf)
                buf = ""
            except json.JSONDecodeError:
                obj = None
        if isinstance(obj, dict) and obj.get("error") and not obj.get("choices"):
            raise RuntimeError("模型服务返回错误: %s" % str(obj.get("error"))[:200])
        if not isinstance(obj, dict):
            continue
        piece, think, fr, is_msg = _ext(obj)
        meta["chunks"] += 1
        if fr:
            meta["finish"] = fr
        if piece:
            parts.append(piece)
        if think:
            think_len += len(think)
            meta["think_len"] = think_len
        if time.time() - last_log > log_every:
            last_log = time.time()
            if parts:
                _log("生成中… 已 %d 字 / %.0fs" % (sum(len(p) for p in parts), time.time() - t0))
            elif think_len:
                _log("模型思考中… %d 字 / %.0fs" % (think_len, time.time() - t0))
            else:
                _log("模型处理中… %.0fs" % (time.time() - t0))
        if meta["finish"] or is_msg:
            break

    if think_len and not parts:
        if meta["finish"] == "length":
            _log("提示：模型把输出预算全用在思考上（思考 %d 字）就被截断了，还没开始写正文" % think_len)
        else:
            _log("提示：模型只输出了思考过程（%d 字），没有正文" % think_len)
    return "".join(parts), meta


def chat(messages, fmt=None, temperature=0.45, num_ctx=None, num_predict=None, timeout=1800, cfg=None, retry=1):
    """messages: [{role, content}]；fmt: None | "json" | JSON Schema dict。返回模型文本（流式，日志带进度）。"""
    cfg = cfg or load_config()
    if not cfg.get("url"):
        st = detect()
        if not st["ok"]:
            raise RuntimeError(st["error"])
        cfg = load_config() if os.path.isfile(CONFIG_PATH) else dict(cfg, url=st["url"], model=st["model"], backend=st["backend"])
    backend, url, model = (cfg.get("backend") or "ollama").strip().lower(), _norm_url(cfg.get("url", ""), cfg.get("backend") or "ollama"), cfg.get("model")
    nctx = int(num_ctx or cfg.get("num_ctx") or 8192)
    npred = int(num_predict or cfg.get("num_predict") or 4096)
    keep_alive = str(cfg.get("keep_alive") or "10m")
    last_err = None
    for attempt in range(retry + 1):
        t0 = time.time()
        try:
            if backend == "ollama":
                payload = {"model": model, "messages": messages, "stream": True, "keep_alive": keep_alive,
                           "options": {"temperature": temperature, "num_ctx": nctx, "num_predict": npred}}
                if fmt is not None:
                    payload["format"] = fmt
                if cfg.get("think") is False:
                    payload["think"] = False

                def _ext(o):
                    msg = o.get("message") or {}
                    return (msg.get("content") or ""), (msg.get("thinking") or ""), bool(o.get("done"))

                def _post(pl):
                    req = urllib.request.Request(url + "/api/chat", data=json.dumps(pl, ensure_ascii=False).encode("utf-8"),
                                                 headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        return _stream_lines(resp, _ext)

                try:
                    content = _post(payload)
                except urllib.error.HTTPError as he:
                    if he.code == 400 and "think" in payload:
                        # 该模型不支持 think 开关：去掉再试
                        payload.pop("think", None)
                        content = _post(payload)
                    else:
                        raise
                if not content.strip():
                    # 极少数模型把内容放在 thinking 字段：用非流式再取一次
                    try:
                        res2 = _http_json(url + "/api/chat", payload=dict(payload, stream=False), timeout=timeout)
                        content = (res2.get("message") or {}).get("thinking") or (res2.get("message") or {}).get("content") or ""
                    except Exception:  # noqa: BLE001
                        pass
                _log("Ollama %s 输出 %d 字，耗时 %.1fs" % (model, len(content), time.time() - t0))
                return _strip_think(content)
            else:
                tkey = (url, model)
                payload = {"model": model, "messages": messages, "temperature": temperature, "stream": True,
                           "max_tokens": max(npred, int(_THINK_BUDGET.get(tkey) or 0))}
                if fmt is not None and tkey not in _NO_RF and tkey not in _THINKY:
                    payload["response_format"] = {"type": "json_object"}
                hdr = {"Authorization": "Bearer " + cfg.get("key", "")} if cfg.get("key") else {}

                def _post(pl):
                    req = urllib.request.Request(url + "/chat/completions", data=json.dumps(pl, ensure_ascii=False).encode("utf-8"),
                                                 headers=dict(hdr, **{"Content-Type": "application/json; charset=utf-8"}), method="POST")
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        return _read_openai_stream(resp)

                try:
                    content, meta = _post(payload)
                except urllib.error.HTTPError as he:
                    if he.code == 400 and "response_format" in payload:
                        # 该模型/网关不支持 response_format=json_object：去掉再试（提示词里已要求只输出 JSON）
                        _log("该服务不支持 response_format=json_object（HTTP 400），改纯提示词模式重试")
                        payload.pop("response_format", None)
                        _NO_RF.add(tkey)
                        content, meta = _post(payload)
                    else:
                        raise
                # 思考型模型（如 hy4.1-flash / DeepSeek-R1 / Qwen3 思考版）：思考过程也占 max_tokens；且不少网关在
                # response_format=json_object（受约束解码）下会一直思考、始终不开始写正文，直到 finish_reason=length。
                # 处理：先去掉 json 约束并把预算加大重试，仍被截断就继续加大预算；成功后记住该模型需要的预算与设置。
                bump = 0
                while (not content.strip()) and meta.get("finish") == "length" and bump < 3 and payload["max_tokens"] < 65536:
                    cur = payload["max_tokens"]
                    new_n = min(65536, max(cur * 4, 8192)) if bump == 0 else min(65536, cur * 2)
                    bump += 1
                    if "response_format" in payload:
                        payload.pop("response_format", None)
                        _NO_RF.add(tkey)
                        _log("该模型是深度思考型，开了 response_format=json_object 后思考了 %d 字仍没开始写正文（预算 max_tokens=%d 被截断）；"
                             "去掉 json 约束、把预算提高到 %d 用纯提示词模式重试…" % (meta.get("think_len") or 0, cur, new_n))
                    else:
                        _log("该模型是深度思考型：思考了 %d 字就把 max_tokens=%d 用完了、还没开始写正文；自动提高到 %d 重试（第 %d 次）…"
                             % (meta.get("think_len") or 0, cur, new_n, bump))
                    payload["max_tokens"] = new_n
                    content, meta = _post(payload)
                if meta.get("think_len"):
                    _THINKY.add(tkey)
                if content.strip() and payload["max_tokens"] > npred:
                    if _THINK_BUDGET.get(tkey) != payload["max_tokens"]:
                        _log("已记住：模型 %s 需要 max_tokens≥%d（本进程后续请求直接用足预算）" % (model, payload["max_tokens"]))
                    _THINK_BUDGET[tkey] = payload["max_tokens"]
                if not content.strip():
                    if meta.get("think_len"):
                        raise RuntimeError("模型把 max_tokens=%d 全用在思考上（思考 %d 字，finish=%s），没有写出正文；"
                                           "请到「模型」设置把「最大输出 tokens」调大，或换非思考模型"
                                           % (payload["max_tokens"], meta.get("think_len"), meta.get("finish") or "?"))
                    raise RuntimeError("模型返回了空内容（finish=%s）" % (meta.get("finish") or "?"))
                _log("OpenAI兼容 %s 输出 %d 字符%s，耗时 %.1fs" % (
                    model, len(content),
                    ("（另含思考 %d 字）" % meta["think_len"]) if meta.get("think_len") else "",
                    time.time() - t0))
                return _strip_think(content)
        except Exception as e:  # noqa: BLE001
            last_err = e
            _log("调用失败（第 %d 次）: %s" % (attempt + 1, _err_text(e)))
            if attempt < retry:
                time.sleep(2)
    raise RuntimeError("大模型调用失败: %s" % _err_text(last_err))


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="videoMaker 大模型客户端")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    a = sub.add_parser("ask")
    a.add_argument("prompt")
    a.add_argument("--url"); a.add_argument("--key"); a.add_argument("--model")
    a.add_argument("--backend", default=None)
    m = sub.add_parser("models", help="拉取某个服务商的模型列表")
    m.add_argument("--backend", default="openai")
    m.add_argument("--url", required=True)
    m.add_argument("--key", default="")
    s = sub.add_parser("set", help="写入 pipeline/llm_config.json")
    s.add_argument("--backend", default="openai", choices=["openai", "ollama"])
    s.add_argument("--url", required=True)
    s.add_argument("--key", default="")
    s.add_argument("--model", required=True)
    s.add_argument("--num-ctx", type=int, default=8192)
    s.add_argument("--num-predict", type=int, default=4096)
    args = ap.parse_args()
    if args.cmd == "status":
        st = detect(force=True)
        st["has_key"] = bool(st.get("has_key") or load_config().get("key"))
        print(json.dumps(st, ensure_ascii=False, indent=2))
    elif args.cmd == "models":
        print(json.dumps(list_models(args.backend, args.url, args.key), ensure_ascii=False, indent=2))
    elif args.cmd == "set":
        cfg = load_config()
        cfg.update({"backend": args.backend, "url": _norm_url(args.url, args.backend), "key": args.key,
                    "model": args.model, "num_ctx": args.num_ctx, "num_predict": args.num_predict})
        save_config(cfg)
        st = detect(force=True, save=False)
        print(json.dumps({"saved": True, "config": CONFIG_PATH, "status": st}, ensure_ascii=False, indent=2))
    elif args.cmd == "ask":
        cfg = load_config()
        if args.url:
            cfg.update({"backend": args.backend or "openai", "url": _norm_url(args.url, args.backend or "openai"),
                        "key": args.key or "", "model": args.model or ""})
        elif args.backend:
            cfg["backend"] = args.backend
        t0 = time.time()
        out = chat([{"role": "user", "content": args.prompt}], cfg=cfg)
        print(out)
        print("(%.1fs)" % (time.time() - t0))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()