# -*- coding: utf-8 -*-
"""videoMaker 本地 ComfyUI 出片客户端（192.168.92.13:8188）

子命令:
  status  查看队列/显存
  flux2   文生图（Flux.2 dev + Turbo LoRA，竖屏角色定妆/关键帧）
  i2v     图生视频+原生音频（MiniMax H3 FL2VA + Turbo 8步 LoRA，首帧/首尾帧）
  frames  从视频抽帧（QC 看片用）
  cleanup 手动调用远端清理服务删除指定文件（支持 --dry-run）

远端清理：
  生成完成且文件已下载到本地并校验大小后，自动调用 ComfyUI 同机的清理服务
  （默认 http://192.168.92.13:8190 POST /delete）删除服务器上的 output 文件
  以及本次上传到 input/pipeline/ 的参考素材；服务器历史记录同步清除。
  令牌来源：环境变量 COMFY_CLEANUP_TOKEN，或同目录下的 cleanup_token.txt。
  不想清理时加 --keep-remote。

示例:
  python comfy.py status
  python comfy.py flux2 --prompt "..." --width 768 --height 1344 --seed 42 --out F:\\videoMaker\\projects\\p0_smoke\\images\\char_v1.png
  python comfy.py i2v --first-frame F:\\videoMaker\\projects\\p0_smoke\\images\\char_v1.png --prompt "..." --width 768 --height 1344 --frames 124 --seed 42 --out F:\\videoMaker\\projects\\p0_smoke\\videos\\shot01.mp4
  python comfy.py cleanup --entry "videoMaker/h3_00001_.mp4:output" --dry-run
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SERVER = os.environ.get("COMFY_SERVER", "http://192.168.92.13:8188").rstrip("/")
CLIENT_ID = "videoMaker-pipeline"

# 远端清理服务（部署在 ComfyUI 同机，见 README「远端资产清理」）
CLEANUP_SERVER = os.environ.get("COMFY_CLEANUP_SERVER", "http://192.168.92.13:8190").rstrip("/")
INPUT_SUBFOLDER = os.environ.get("COMFY_INPUT_SUBFOLDER", "pipeline")  # 上传参考素材放这个白名单子目录，才能被清理
_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleanup_token.txt")


def _cleanup_token():
    tok = os.environ.get("COMFY_CLEANUP_TOKEN", "").strip()
    if tok:
        return tok
    if os.path.isfile(_TOKEN_FILE):
        with open(_TOKEN_FILE, encoding="utf-8-sig") as f:
            return f.read().strip()
    return ""


def cleanup_remote(entries, dry_run=False):
    """调用清理服务 POST /delete。entries: [{"filename","subfolder","type"}]。失败返回 None。"""
    tok = _cleanup_token()
    if not tok:
        print("[cleanup] 未配置令牌（环境变量 COMFY_CLEANUP_TOKEN 或 pipeline/cleanup_token.txt），本次未清理远端。", flush=True)
        return None
    data = json.dumps({"files": entries, "dry_run": dry_run}).encode("utf-8")
    req = urllib.request.Request(CLEANUP_SERVER + "/delete", data=data,
                                 headers={"Content-Type": "application/json", "X-Cleanup-Token": tok})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"[cleanup] 清理服务 HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[cleanup] 清理服务调用失败: {e}", flush=True)
    return None


def finish_cleanup(entries, dry_run=False):
    """清理本次任务留在远端的文件，打印结果；返回响应或 None。"""
    entries = [e for e in entries if e]
    if not entries:
        return None
    res = cleanup_remote(entries, dry_run=dry_run)
    if res is None:
        print("[cleanup] 远端文件未清理，请稍后手动执行: python comfy.py cleanup --entry \"<subfolder>/<filename>:<type>\"", flush=True)
        return None
    deleted = res.get("deleted", [])
    missing = res.get("missing", [])
    rejected = res.get("rejected", [])
    hist = res.get("history_deleted", [])
    print(f"[cleanup] 远端清理完成: deleted={len(deleted)} missing={len(missing)} rejected={len(rejected)} history_deleted={len(hist)} dry_run={res.get('dry_run')}", flush=True)
    for m in missing:
        print("[cleanup] 远端已不存在:", m, flush=True)
    for r in rejected:
        print("[cleanup] 被拒:", json.dumps(r, ensure_ascii=False), flush=True)
    return res


# ---------------------------------------------------------------- HTTP helpers
def _request(url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} {url}\n{body[:3000]}") from None


def get_json(path):
    return json.loads(_request(SERVER + path))


def post_json(path, payload):
    data = json.dumps(payload).encode("utf-8")
    return json.loads(_request(SERVER + path, data=data, headers={"Content-Type": "application/json"}))


def _upload(path, ctype="application/octet-stream"):
    """上传到 ComfyUI input/<INPUT_SUBFOLDER>/，文件名加唯一前缀避免并发重名。
    返回 (LoadImage/LoadVideo 用的名字, 清理条目)。"""
    boundary = "----videoMaker" + uuid.uuid4().hex
    orig = os.path.basename(path)
    upload_name = f"vm_{uuid.uuid4().hex[:8]}_{orig}"
    with open(path, "rb") as f:
        content = f.read()
    chunks = []
    for name, value in (("overwrite", "true"), ("type", "input"), ("subfolder", INPUT_SUBFOLDER)):
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{upload_name}\"\r\n"
        f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    res = json.loads(_request(SERVER + "/upload/image", data=b"".join(chunks),
                              headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}))
    sub = res.get("subfolder") or ""
    node_name = f"{sub}/{res['name']}" if sub else res["name"]
    entry = {"filename": res["name"], "subfolder": sub, "type": "input"}
    return node_name, entry


def upload_image(path):
    """上传图片到 input 白名单子目录，返回 (LoadImage 可用的名字, 清理条目)。"""
    ctype = "image/png" if path.lower().endswith(".png") else "image/jpeg"
    return _upload(path, ctype=ctype)


def upload_file(path, ctype="application/octet-stream"):
    """上传任意文件（如 mp4）到 input 白名单子目录，返回 (名字, 清理条目)。"""
    return _upload(path, ctype=ctype)


def submit(graph):
    res = post_json("/prompt", {"prompt": graph, "client_id": CLIENT_ID})
    if res.get("error"):
        raise RuntimeError("提交被拒: " + json.dumps(res, ensure_ascii=False)[:3000])
    return res["prompt_id"]


def wait(pid, timeout_s=3600, poll_s=3):
    """等待任务结束，返回 (history_item, elapsed_seconds)。"""
    t0 = time.time()
    while True:
        hist = get_json(f"/history/{pid}")
        if hist and pid in hist:
            item = hist[pid]
            status = item.get("status", {})
            elapsed = time.time() - t0
            if status.get("status_str") == "error":
                raise RuntimeError("执行失败:\n" + json.dumps(status.get("messages", []), ensure_ascii=False)[:3000])
            if status.get("completed"):
                return item, elapsed
        if time.time() - t0 > timeout_s:
            raise TimeoutError(f"等待超时 ({timeout_s}s): {pid}")
        time.sleep(poll_s)


def download(filename, subfolder, type_, out_path):
    q = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": type_})
    data = _request(f"{SERVER}/view?{q}", timeout=600)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(data)
    return len(data)


def collect_outputs(item):
    """从 history item 里取出输出文件 (filename, subfolder, type)。"""
    files = []
    for node_out in item.get("outputs", {}).values():
        for key in ("images", "videos", "audio", "files"):
            for f in node_out.get(key, []) or []:
                if isinstance(f, dict) and f.get("filename"):
                    files.append((f["filename"], f.get("subfolder", ""), f.get("type", "output")))
    return files


# ---------------------------------------------------------------- workflows
FLUX2_VAE = "full_encoder_small_decoder.safetensors"
FLUX2_CLIP = "mistral_3_small_flux2_fp8.safetensors"
FLUX2_UNET = "flux2_dev_fp8mixed.safetensors"
FLUX2_TURBO = "Flux_2-Turbo-LoRA_comfyui.safetensors"
H3_CLIP = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
H3_AUDIO_VAE = "minimax_h3_audio_vae_fp32.safetensors"
H3_VIDEO_VAE_INT8 = "minimax_h3_video_vae_int8_convrot.safetensors"
H3_FL2V_TURBO = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
H3_REF2V_TURBO = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"


def flux2_t2i(prompt, width=768, height=1344, seed=42, steps=8, guidance=4.0,
              prefix="videoMaker/flux2", batch_size=1, ref_images=None, turbo=True):
    """Flux.2 dev fp8 (+ Turbo LoRA) 文生图 / 多参考图编辑。
    ref_images: ComfyUI input 名列表；非空时用 ReferenceLatent 串联锁主体/锁角色。"""
    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {"unet_name": FLUX2_UNET, "weight_dtype": "default"}}
    model_ref = ["1", 0]
    if turbo:
        g["2"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": FLUX2_TURBO, "strength_model": 1.0}}
        model_ref = ["2", 0]
    g["3"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": FLUX2_CLIP, "type": "flux2", "device": "default"}}
    g["4"] = {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["3", 0]}}
    g["5"] = {"class_type": "FluxGuidance", "inputs": {"conditioning": ["4", 0], "guidance": guidance}}
    g["12"] = {"class_type": "VAELoader", "inputs": {"vae_name": FLUX2_VAE}}
    cond_ref = ["5", 0]
    for i, name in enumerate(ref_images or []):
        nid = str(40 + i)
        g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
        g[str(50 + i)] = {"class_type": "VAEEncode", "inputs": {"pixels": [nid, 0], "vae": ["12", 0]}}
        g[str(60 + i)] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": cond_ref, "latent": [str(50 + i), 0]}}
        cond_ref = [str(60 + i), 0]
    g["6"] = {"class_type": "BasicGuider", "inputs": {"model": model_ref, "conditioning": cond_ref}}
    g["7"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["8"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    g["9"] = {"class_type": "Flux2Scheduler", "inputs": {"steps": steps, "width": width, "height": height}}
    g["10"] = {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": width, "height": height, "batch_size": batch_size}}
    g["11"] = {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["7", 0], "guider": ["6", 0], "sampler": ["8", 0], "sigmas": ["9", 0], "latent_image": ["10", 0]}}
    g["13"] = {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["12", 0]}}
    g["14"] = {"class_type": "SaveImage", "inputs": {"images": ["13", 0], "filename_prefix": prefix}}
    return g


def h3_i2v(prompt, first_frame=None, last_frame=None, width=768, height=1344, frames=124,
           seed=42, steps=8, turbo=True, sampler="euler", prefix="videoMaker/h3",
           video_vae=H3_VIDEO_VAE_INT8, denoise=1.0, shift_video=None, shift_audio=None):
    """MiniMax H3 FL2VA 图生视频（首帧/首尾帧）+ 原生音频。first_frame/last_frame 传 ComfyUI input 名。"""
    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {"unet_name": "minimax_h3_fl2va_pruned_int8_convrot.safetensors", "weight_dtype": "default"}}
    model_ref = ["1", 0]
    if turbo:
        g["2"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": H3_FL2V_TURBO, "strength_model": 1.0}}
        model_ref = ["2", 0]
    if shift_video or shift_audio:
        g["2b"] = {"class_type": "MiniMaxH3SigmaShift", "inputs": {"model": model_ref, "shift_video": shift_video or 12.0, "shift_audio": shift_audio or 3.0}}
        model_ref = ["2b", 0]
    g["3"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": H3_CLIP, "type": "minimax", "device": "default"}}
    g["4"] = {"class_type": "VAELoader", "inputs": {"vae_name": video_vae}}
    g["5"] = {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}}
    i2v = {"class_type": "MiniMaxH3ImageToVideo", "inputs": {"clip": ["3", 0], "vae": ["4", 0], "prompt": prompt, "width": width, "height": height, "length": frames}}
    if first_frame:
        g["6"] = {"class_type": "LoadImage", "inputs": {"image": first_frame}}
        i2v["inputs"]["first_frame"] = ["6", 0]
    if last_frame:
        g["6b"] = {"class_type": "LoadImage", "inputs": {"image": last_frame}}
        i2v["inputs"]["last_frame"] = ["6b", 0]
    g["7"] = i2v
    g["8"] = {"class_type": "BasicGuider", "inputs": {"model": model_ref, "conditioning": ["7", 0]}}
    g["9"] = {"class_type": "BasicScheduler", "inputs": {"model": model_ref, "scheduler": "simple", "steps": steps, "denoise": denoise}}
    g["10"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["11"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": sampler}}
    g["12"] = {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["10", 0], "guider": ["8", 0], "sampler": ["11", 0], "sigmas": ["9", 0], "latent_image": ["7", 1]}}
    g["13"] = {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["4", 0]}}
    g["14"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["12", 0], "vae": ["5", 0]}}
    g["15"] = {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "audio": ["14", 0], "fps": 24}}
    g["16"] = {"class_type": "SaveVideo", "inputs": {"video": ["15", 0], "filename_prefix": prefix, "format": "mp4", "codec": "auto"}}
    return g


def h3_ref2v(prompt, ref_images=None, ref_audios=None, width=768, height=1344, frames=124,
             seed=42, steps=4, turbo=True, sampler="euler", prefix="videoMaker/h3ref",
             video_vae=H3_VIDEO_VAE_INT8, shift_video=12.0, shift_audio=3.0,
             ref_image_size="match"):
    """MiniMax H3 Ref2VA：多参考图（最多9张）+ 参考音频（最多3段）直接出演 + 原生音频。
    ref_images/ref_audios 传 ComfyUI input 名；autogrow 键名为 ref_images.ref_image_N / ref_audios.ref_audio_N。"""
    g = {}
    g["1"] = {"class_type": "UNETLoader", "inputs": {"unet_name": "minimax_h3_ref2va_pruned_int8_convrot.safetensors", "weight_dtype": "default"}}
    model_ref = ["1", 0]
    if turbo:
        g["2"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": H3_REF2V_TURBO, "strength_model": 1.0}}
        model_ref = ["2", 0]
    if shift_video or shift_audio:
        g["2b"] = {"class_type": "MiniMaxH3SigmaShift", "inputs": {"model": model_ref, "shift_video": shift_video, "shift_audio": shift_audio}}
        model_ref = ["2b", 0]
    g["3"] = {"class_type": "CLIPLoader", "inputs": {"clip_name": H3_CLIP, "type": "minimax", "device": "default"}}
    g["4"] = {"class_type": "VAELoader", "inputs": {"vae_name": video_vae}}
    g["5"] = {"class_type": "VAELoader", "inputs": {"vae_name": H3_AUDIO_VAE}}
    r2v = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": {
        "clip": ["3", 0], "vae": ["4", 0], "audio_vae": ["5", 0], "prompt": prompt,
        "width": width, "height": height, "length": frames, "ref_image_size": ref_image_size}}
    g["7"] = r2v
    for i, name in enumerate(ref_images or []):
        nid = str(20 + i)
        g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
        r2v["inputs"][f"ref_images.ref_image_{i}"] = [nid, 0]
    for i, name in enumerate(ref_audios or []):
        nid = str(40 + i)
        g[nid] = {"class_type": "LoadAudio", "inputs": {"audio": name}}
        r2v["inputs"][f"ref_audios.ref_audio_{i}"] = [nid, 0]
    g["8"] = {"class_type": "BasicGuider", "inputs": {"model": model_ref, "conditioning": ["7", 0]}}
    g["9"] = {"class_type": "BasicScheduler", "inputs": {"model": model_ref, "scheduler": "simple", "steps": steps, "denoise": 1.0}}
    g["10"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}}
    g["11"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": sampler}}
    g["12"] = {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["10", 0], "guider": ["8", 0], "sampler": ["11", 0], "sigmas": ["9", 0], "latent_image": ["7", 1]}}
    g["13"] = {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["4", 0]}}
    g["14"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["12", 0], "vae": ["5", 0]}}
    g["15"] = {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "audio": ["14", 0], "fps": 24}}
    g["16"] = {"class_type": "SaveVideo", "inputs": {"video": ["15", 0], "filename_prefix": prefix, "format": "mp4", "codec": "auto"}}
    return g


def frames_graph(video_name, indices, prefix="videoMaker/frame"):
    """LoadVideo -> GetVideoComponents -> ImageFromBatch 抽帧存 PNG。返回 (graph, {node_id: index})。"""
    g = {"1": {"class_type": "LoadVideo", "inputs": {"file": video_name}},
         "2": {"class_type": "GetVideoComponents", "inputs": {"video": ["1", 0]}}}
    node_map = {}
    for k, idx in enumerate(indices):
        nid = str(100 + k)
        g[nid] = {"class_type": "ImageFromBatch", "inputs": {"image": ["2", 0], "batch_index": idx, "length": 1}}
        g[str(200 + k)] = {"class_type": "SaveImage", "inputs": {"images": [nid, 0], "filename_prefix": f"{prefix}_{idx:03d}"}}
        node_map[str(200 + k)] = idx
    return g, node_map


# ---------------------------------------------------------------- commands
def cmd_status(_args):
    stats = get_json("/system_stats")
    devs = stats.get("devices", [])
    for d in devs:
        print(f"GPU {d.get('name')} 显存 {(d.get('vram_free', 0) / 2**30):.1f}/{d.get('vram_total', 0) / 2**30:.1f} GB 可用")
    q = get_json("/queue")
    print(f"队列: 运行 {len(q.get('queue_running', []))} / 等待 {len(q.get('queue_pending', []))}")


def _run(submit_fn, out_path, timeout_s, input_entries=None, keep_remote=False):
    pid = submit_fn()
    print(f"已提交 prompt_id={pid}，等待完成…", flush=True)
    item, elapsed = wait(pid, timeout_s=timeout_s)
    files = [f for f in collect_outputs(item) if f[2] == "output"]  # 只清理本次产出；history 里可能夹带 input 条目
    if not files:
        raise RuntimeError("任务完成但没有输出文件: " + json.dumps(item.get("outputs", {}), ensure_ascii=False)[:1000])
    filename, subfolder, type_ = files[-1]
    size = download(filename, subfolder, type_, out_path)
    if not (os.path.isfile(out_path) and size > 0 and os.path.getsize(out_path) == size):
        raise RuntimeError(f"本地文件校验失败，未清理远端: {out_path}")
    print(f"完成: {elapsed:.1f}s -> {out_path} ({size / 1024 / 1024:.2f} MB)", flush=True)
    if keep_remote:
        print("[cleanup] 已指定 --keep-remote，保留远端文件。", flush=True)
    else:
        entries = [{"filename": f[0], "subfolder": f[1], "type": f[2]} for f in files] + list(input_entries or [])
        finish_cleanup(entries)
    return elapsed


def cmd_flux2(args):
    inputs, refs = [], []
    for p in (args.ref or []):
        name, e = upload_image(p)
        refs.append(name); inputs.append(e)
    g = flux2_t2i(args.prompt, width=args.width, height=args.height, seed=args.seed, steps=args.steps,
                  prefix=args.prefix, ref_images=refs, turbo=not args.no_turbo)
    _run(lambda: submit(g), args.out, args.timeout, input_entries=inputs, keep_remote=args.keep_remote)


def cmd_i2v(args):
    inputs = []
    ff = lf = None
    if args.first_frame:
        ff, e = upload_image(args.first_frame); inputs.append(e)
    if args.last_frame:
        lf, e = upload_image(args.last_frame); inputs.append(e)
    g = h3_i2v(args.prompt, first_frame=ff, last_frame=lf, width=args.width, height=args.height, frames=args.frames,
               seed=args.seed, steps=args.steps, turbo=not args.no_turbo, sampler=args.sampler, prefix=args.prefix,
               shift_video=args.shift_video, shift_audio=args.shift_audio)
    _run(lambda: submit(g), args.out, args.timeout, input_entries=inputs, keep_remote=args.keep_remote)


def cmd_ref2v(args):
    inputs, refs, auds = [], [], []
    for p in (args.ref_image or []):
        name, e = upload_image(p)
        refs.append(name); inputs.append(e)
    for p in (args.ref_audio or []):
        ctype = "audio/wav" if p.lower().endswith(".wav") else "audio/mpeg"
        name, e = upload_file(p, ctype=ctype)
        auds.append(name); inputs.append(e)
    g = h3_ref2v(args.prompt, ref_images=refs, ref_audios=auds, width=args.width, height=args.height,
                 frames=args.frames, seed=args.seed, steps=args.steps, turbo=not args.no_turbo,
                 sampler=args.sampler, prefix=args.prefix, ref_image_size=args.ref_image_size)
    _run(lambda: submit(g), args.out, args.timeout, input_entries=inputs, keep_remote=args.keep_remote)


def cmd_frames(args):
    name, in_entry = upload_file(args.video, ctype="video/mp4")
    indices = [int(x) for x in args.indices.split(",") if x.strip() != ""]
    g, node_map = frames_graph(name, indices, prefix=args.prefix)
    pid = submit(g)
    item, elapsed = wait(pid, timeout_s=args.timeout)
    os.makedirs(args.out_dir, exist_ok=True)
    out_entries = []
    for nid, idx in node_map.items():
        imgs = item.get("outputs", {}).get(nid, {}).get("images", [])
        if not imgs:
            continue
        f = imgs[0]
        out_entries.append({"filename": f["filename"], "subfolder": f.get("subfolder", ""), "type": f.get("type", "output")})
        out = os.path.join(args.out_dir, f"frame_{idx:03d}.png")
        download(f["filename"], f.get("subfolder", ""), f.get("type", "output"), out)
        if not (os.path.isfile(out) and os.path.getsize(out) > 0):
            raise RuntimeError(f"抽帧下载校验失败，未清理远端: {out}")
        print(f"frame {idx} -> {out}", flush=True)
    # 不在 outputs 里的其他产物也一并收集（仅 output；history 里的 input 条目由 in_entry 统一处理）
    for fn, sub, typ in collect_outputs(item):
        if typ != "output":
            continue
        e = {"filename": fn, "subfolder": sub, "type": typ}
        if e not in out_entries:
            out_entries.append(e)
    print(f"抽帧完成: {elapsed:.1f}s", flush=True)
    if args.keep_remote:
        print("[cleanup] 已指定 --keep-remote，保留远端文件。", flush=True)
    else:
        finish_cleanup(out_entries + [in_entry])


def _parse_entry(text):
    """'subfolder/filename.ext:output' 或 'filename.ext:input' -> 清理条目 dict"""
    if ":" in text:
        path, typ = text.rsplit(":", 1)
    else:
        path, typ = text, "output"
    if "/" in path:
        sub, fn = path.rsplit("/", 1)
    else:
        sub, fn = "", path
    return {"filename": fn, "subfolder": sub, "type": typ}


def cmd_cleanup(args):
    entries = [_parse_entry(e) for e in args.entry]
    res = cleanup_remote(entries, dry_run=args.dry_run)
    if res is None:
        sys.exit(1)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def main():
    p = argparse.ArgumentParser(description="videoMaker ComfyUI 出片客户端")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(func=cmd_status)

    f = sub.add_parser("flux2", help="Flux.2 文生图")
    f.add_argument("--prompt", required=True)
    f.add_argument("--width", type=int, default=768)
    f.add_argument("--height", type=int, default=1344)
    f.add_argument("--seed", type=int, default=42)
    f.add_argument("--steps", type=int, default=8)
    f.add_argument("--prefix", default="videoMaker/flux2")
    f.add_argument("--ref", action="append", help="参考图路径（可重复，最多9张）：锁角色/服装/产品")
    f.add_argument("--no-turbo", action="store_true")
    f.add_argument("--out", required=True)
    f.add_argument("--timeout", type=int, default=1800)
    f.add_argument("--keep-remote", action="store_true", help="生成后不删除远端文件")
    f.set_defaults(func=cmd_flux2)

    v = sub.add_parser("i2v", help="MiniMax H3 图生视频（首帧/首尾帧，带原生音频）")
    v.add_argument("--prompt", required=True)
    v.add_argument("--first-frame")
    v.add_argument("--last-frame")
    v.add_argument("--width", type=int, default=768)
    v.add_argument("--height", type=int, default=1344)
    v.add_argument("--frames", type=int, default=124, help="24fps 帧数，17k+5：124=5.2s, 192=8s, 362=15s")
    v.add_argument("--seed", type=int, default=42)
    v.add_argument("--steps", type=int, default=8)
    v.add_argument("--sampler", default="euler")
    v.add_argument("--no-turbo", action="store_true")
    v.add_argument("--shift-video", type=float, default=None, help="SigmaShift：默认不启用")
    v.add_argument("--shift-audio", type=float, default=None)
    v.add_argument("--prefix", default="videoMaker/h3")
    v.add_argument("--out", required=True)
    v.add_argument("--timeout", type=int, default=3600)
    v.add_argument("--keep-remote", action="store_true", help="生成后不删除远端文件")
    v.set_defaults(func=cmd_i2v)

    r2 = sub.add_parser("ref2v", help="MiniMax H3 参考图+参考音直接出演（Ref2VA，带原生音频）")
    r2.add_argument("--prompt", required=True)
    r2.add_argument("--ref-image", action="append", help="参考图路径，可重复（最多9张）")
    r2.add_argument("--ref-audio", action="append", help="参考音频路径，可重复（最多3段）：锁音色/配乐参考")
    r2.add_argument("--width", type=int, default=768)
    r2.add_argument("--height", type=int, default=1344)
    r2.add_argument("--frames", type=int, default=124, help="24fps 帧数，17k+5：124=5.2s, 192=8s, 362=15s")
    r2.add_argument("--seed", type=int, default=42)
    r2.add_argument("--steps", type=int, default=4, help="Turbo 4 步 LoRA 默认 4 步")
    r2.add_argument("--sampler", default="euler")
    r2.add_argument("--ref-image-size", default="match", choices=["match", "max"],
                    help="match=参考图缩到与成片同像素面积；max=2048 短边（更像但慢数倍）")
    r2.add_argument("--no-turbo", action="store_true")
    r2.add_argument("--prefix", default="videoMaker/h3ref")
    r2.add_argument("--out", required=True)
    r2.add_argument("--timeout", type=int, default=3600)
    r2.add_argument("--keep-remote", action="store_true", help="生成后不删除远端文件")
    r2.set_defaults(func=cmd_ref2v)

    fr = sub.add_parser("frames", help="从视频抽帧（QC 看片用）")
    fr.add_argument("--video", required=True, help="本地视频路径（会先上传到 ComfyUI input）")
    fr.add_argument("--indices", default="0,40,80,120")
    fr.add_argument("--out-dir", required=True)
    fr.add_argument("--prefix", default="videoMaker/frame")
    fr.add_argument("--timeout", type=int, default=600)
    fr.add_argument("--keep-remote", action="store_true", help="抽帧后不删除远端文件")
    fr.set_defaults(func=cmd_frames)

    cl = sub.add_parser("cleanup", help="手动调用远端清理服务删除指定文件（支持 --dry-run）")
    cl.add_argument("--entry", action="append", required=True,
                    help="格式: subfolder/filename.ext:type（type=output|input），可重复传多个")
    cl.add_argument("--dry-run", action="store_true", help="只校验不真正删除")
    cl.set_defaults(func=cmd_cleanup)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()