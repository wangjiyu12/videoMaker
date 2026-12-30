# -*- coding: utf-8 -*-
"""videoMaker 单集流水线（v2）：按 episode.json 状态机出片 → 抽帧质检 → 批准/重抽 → 自动剪辑成片。

用法（在 F:\\videoMaker 下）:
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json status
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json run                 # 跑所有未完成镜头（按顺序）
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json run --shot s02 [--force] [--refresh-keyframe]
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json qc s02              # 只对最新 take 重新抽帧
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json approve s02 [--take 1]
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json reject s02 [--take 1] [--note "脸崩了"]
  python pipeline\\episode.py projects\\pilot_linwan\\episode.json assemble [--allow-drafts]

镜头状态: planned → draft(待审) → approved(过审) → (assemble 出成片)
每次 run 生成新 take：shots/<镜号>_t<序号>.mp4，自动抽帧到 frames/<镜号>_t<序号>/，远端自动清理。
镜头模式: A=Flux.2 关键帧(多参考锁角色) + H3 首帧  B=H3 Ref2VA 参考图出演  C=上一镜尾帧做首帧
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

import comfy

PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.path.join(PIPELINE_DIR, "bin", "ffmpeg.exe")
FONT_SRC = r"C:\Windows\Fonts\msyh.ttc"
FONT_NAME = "Microsoft YaHei"


# ---------------------------------------------------------------- manifest
class Episode:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.dir = os.path.dirname(self.path)
        self.name = os.path.basename(self.dir)
        with open(self.path, encoding="utf-8") as f:
            self.data = json.load(f)
        self.data.setdefault("format", {})
        self._dirty_shots = set()
        self._dirty_top = set()
        fmt = self.data["format"]
        fmt.setdefault("width", 768)
        fmt.setdefault("height", 1344)
        fmt.setdefault("fps", 24)
        fmt.setdefault("out_width", 1080)
        fmt.setdefault("out_height", 1920)

    def mark_shot(self, sid):
        self._dirty_shots.add(sid)

    def mark_top(self, *keys):
        self._dirty_top.update(keys)

    def save(self):
        """只回写本次命令改动的镜头/顶层字段，保留其它进程（例如生成期间的人工 approve）的改动。"""
        fresh = None
        if os.path.isfile(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    fresh = json.load(f)
            except Exception:  # noqa: BLE001
                fresh = None
        if isinstance(fresh, dict) and isinstance(fresh.get("shots"), list):
            by_id = {s.get("id"): s for s in fresh["shots"] if isinstance(s, dict)}
            for sid in self._dirty_shots:
                for i, s in enumerate(fresh["shots"]):
                    if s.get("id") == sid:
                        by_id[sid] = json.loads(json.dumps(self.shot(sid), ensure_ascii=False))
                        fresh["shots"][i] = by_id[sid]
                        break
            for k in self._dirty_top:
                fresh[k] = self.data.get(k)
            merged = fresh
        else:
            merged = self.data
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        self.data = merged
        self._dirty_shots.clear()
        self._dirty_top.clear()

    @property
    def fmt(self):
        return self.data["format"]

    @property
    def shots(self):
        return self.data["shots"]

    def shot(self, sid):
        for s in self.shots:
            if s["id"] == sid:
                return s
        raise KeyError("没有这个镜头: " + sid)

    def char(self, cid):
        for c in self.data.get("characters", []):
            if c["id"] == cid:
                return c
        raise KeyError("没有这个角色: " + cid)

    def abs(self, p):
        return p if os.path.isabs(p) else os.path.join(self.dir, p)

    def rel(self, p):
        return os.path.relpath(os.path.abspath(p), self.dir).replace("\\", "/")

    def shot_char_ids(self, shot):
        """镜头绑定的出场角色 id。shot.characters 为空时兜底：按提示词里出现的角色名自动绑定，
        避免「提示词写了参考图中的某某，但生成时一张参考图都没带」。"""
        known = {c["id"] for c in self.data.get("characters", [])}
        ids = [cid for cid in (shot.get("characters") or []) if cid in known]
        if ids:
            return ids
        text = "%s\n%s" % (shot.get("video_prompt") or "", shot.get("keyframe_prompt") or "")
        out = []
        for c in self.data.get("characters", []):
            name = (c.get("name") or "").strip()
            if name and name in text and c["id"] not in out:
                out.append(c["id"])
        if out:
            print("[warn] %s 未勾选出场角色，已按提示词里的角色名自动绑定: %s" % (
                shot.get("id", "?"), "、".join(self.char(cid).get("name", cid) for cid in out)), flush=True)
        return out

    def char_ref_images(self, shot):
        """按镜头出场角色取参考图：front → side → full → 其他视图。"""
        out = []
        for cid in self.shot_char_ids(shot):
            c = self.char(cid)
            views = c.get("views") or {}
            for key in ("front", "side", "full", "back"):
                p = views.get(key)
                if p and os.path.isfile(self.abs(p)):
                    ap = self.abs(p)
                    if ap not in out:
                        out.append(ap)
        return out[:9]

    def char_ref_audios(self, shot):
        out = []
        for cid in self.shot_char_ids(shot):
            p = self.char(cid).get("voice_ref")
            if p and os.path.isfile(self.abs(p)):
                out.append(self.abs(p))
        return out[:3]

    def approved_take(self, shot):
        for t in reversed(shot.get("takes", [])):
            if t.get("verdict") == "approved" and os.path.isfile(self.abs(t["file"])):
                return t
        return None

    def prev_shot(self, shot):
        ids = [s["id"] for s in self.shots]
        i = ids.index(shot["id"])
        return self.shots[i - 1] if i > 0 else None


# ---------------------------------------------------------------- generation helpers
def _extract_frames(video_path, indices, out_dir, prefix="videoMaker/qc"):
    """上传视频到 ComfyUI → ImageFromBatch 抽帧下载 → 自动清理远端（含上传的 input）。"""
    name, in_entry = comfy.upload_file(video_path, ctype="video/mp4")
    g, node_map = comfy.frames_graph(name, indices, prefix=prefix)
    pid = comfy.submit(g)
    item, elapsed = comfy.wait(pid, timeout_s=900)
    os.makedirs(out_dir, exist_ok=True)
    out_files = []
    out_entries = []
    for nid, idx in node_map.items():
        imgs = item.get("outputs", {}).get(nid, {}).get("images", [])
        if not imgs:
            continue
        f = imgs[0]
        out = os.path.join(out_dir, "frame_%03d.png" % idx)
        size = comfy.download(f["filename"], f.get("subfolder", ""), f.get("type", "output"), out)
        if not (os.path.isfile(out) and size > 0 and os.path.getsize(out) == size):
            raise RuntimeError("抽帧下载校验失败，未清理远端: " + out)
        out_files.append(out)
        out_entries.append({"filename": f["filename"], "subfolder": f.get("subfolder", ""), "type": f.get("type", "output")})
    for fn, sub, typ in comfy.collect_outputs(item):
        if typ != "output":
            continue
        e = {"filename": fn, "subfolder": sub, "type": typ}
        if e not in out_entries:
            out_entries.append(e)
    comfy.finish_cleanup(out_entries + [in_entry])
    return out_files


def _qc_indices(frames):
    raw = [0, int(frames * 0.33), int(frames * 0.66), frames - 1]
    out = []
    for i in raw:
        if 0 <= i < frames and i not in out:
            out.append(i)
    return out


def _gen_keyframe(ep, shot, refresh=False):
    """模式 A：Flux.2 竖屏关键帧（带角色参考图锁人）。返回关键帧绝对路径。"""
    kf_rel = shot.get("keyframe") or ("keyframes/%s_kf.png" % shot["id"])
    kf_abs = ep.abs(kf_rel)
    if os.path.isfile(kf_abs) and not refresh:
        print("[keyframe] 已存在，复用: " + kf_rel, flush=True)
        return kf_abs
    prompt = shot.get("keyframe_prompt") or shot.get("video_prompt", "")
    refs, entries = [], []
    for p in ep.char_ref_images(shot):
        name, e = comfy.upload_image(p)
        refs.append(name)
        entries.append(e)
    if not refs and "参考图" in prompt:
        print("[warn] 关键帧 %s 提示词写了“参考图”，但没带到任何角色定妆图——请检查角色是否上传了定妆图、镜头是否勾选了出场角色" % shot["id"], flush=True)
    seed = int(shot.get("seed", 42)) + 500
    print("[keyframe] Flux.2 生成 %s（参考图 %d 张，%dx%d，seed=%d）…" % (
        shot["id"], len(refs), ep.fmt["width"], ep.fmt["height"], seed), flush=True)
    g = comfy.flux2_t2i(prompt, width=ep.fmt["width"], height=ep.fmt["height"], seed=seed, steps=8,
                        prefix="videoMaker/%s_%s_kf" % (ep.name, shot["id"]), ref_images=refs)
    elapsed = comfy._run(lambda: comfy.submit(g), kf_abs, 1800, input_entries=entries)
    shot["keyframe"] = ep.rel(kf_abs)
    print("[keyframe] 完成 %.1fs -> %s" % (elapsed, shot["keyframe"]), flush=True)
    return kf_abs


def _gen_video(ep, shot, take_no, first_frame=None, last_frame=None):
    """按 shot.mode 生成一条 take。返回 (耗时, 输出绝对路径, seed)。"""
    mode = shot.get("mode", "B").upper()
    frames = int(shot.get("frames", 124))
    seed = int(shot.get("seed", 42)) + (take_no - 1) * 111
    out_rel = "shots/%s_t%d.mp4" % (shot["id"], take_no)
    out_abs = ep.abs(out_rel)
    if os.path.exists(out_abs):
        raise RuntimeError("take 文件已存在，拒绝覆盖: " + out_rel)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    prefix = "videoMaker/%s_%s_t%d" % (ep.name, shot["id"], take_no)
    prompt = shot["video_prompt"]
    w, h = ep.fmt["width"], ep.fmt["height"]

    if mode in ("A", "C"):
        if not first_frame:
            raise RuntimeError("模式 %s 需要首帧（A 用关键帧，C 用上一镜尾帧）" % mode)
        inputs = []
        ff_name, e = comfy.upload_image(first_frame); inputs.append(e)
        lf_name = None
        if last_frame:
            lf_name, e = comfy.upload_image(last_frame); inputs.append(e)
        print("[video] %s 模式 %s · FL2V 8步 Turbo · %dx%d · %d帧 · seed=%d …" % (
            shot["id"], mode, w, h, frames, seed), flush=True)
        g = comfy.h3_i2v(prompt, first_frame=ff_name, last_frame=lf_name, width=w, height=h, frames=frames,
                         seed=seed, steps=8, turbo=True, sampler="euler", prefix=prefix)
        elapsed = comfy._run(lambda: comfy.submit(g), out_abs, 3600, input_entries=inputs)
    elif mode == "B":
        refs, auds, inputs = [], [], []
        for p in ep.char_ref_images(shot):
            name, e = comfy.upload_image(p)
            refs.append(name); inputs.append(e)
        for p in ep.char_ref_audios(shot):
            ctype = "audio/wav" if p.lower().endswith(".wav") else "audio/mpeg"
            name, e = comfy.upload_file(p, ctype=ctype)
            auds.append(name); inputs.append(e)
        print("[video] %s 模式 B · Ref2VA 4步 Turbo · 参考图%d 参考音%d · %dx%d · %d帧 · seed=%d …" % (
            shot["id"], len(refs), len(auds), w, h, frames, seed), flush=True)
        if not refs:
            print("[warn] %s 本次没有任何参考图%s——视频只会按文字提示词自由发挥，不会像定妆图里的角色" % (
                shot["id"], "（提示词里出现了“参考图”）" if "参考图" in prompt else ""), flush=True)
        g = comfy.h3_ref2v(prompt, ref_images=refs, ref_audios=auds, width=w, height=h, frames=frames,
                           seed=seed, steps=4, turbo=True, sampler="euler", prefix=prefix)
        elapsed = comfy._run(lambda: comfy.submit(g), out_abs, 3600, input_entries=inputs)
    else:
        raise ValueError("未知镜头模式: " + mode)
    return elapsed, out_abs, seed


def _make_prev_last_frame(ep, shot):
    """模式 C：取上一镜已批准 take 的最后一帧，作为本镜首帧。"""
    prev = ep.prev_shot(shot)
    if prev is None:
        raise RuntimeError("模式 C 需要上一镜")
    take = ep.approved_take(prev)
    if not take:
        raise RuntimeError("模式 C 需要上一镜 %s 先 approved" % prev["id"])
    frames = int(prev.get("frames", 124))
    kf_abs = ep.abs("keyframes/%s_from_%s_last.png" % (shot["id"], prev["id"]))
    out_dir = os.path.dirname(kf_abs)
    tmp_dir = os.path.join(out_dir, "_tmp_%s_last" % shot["id"])
    files = _extract_frames(ep.abs(take["file"]), [frames - 1], tmp_dir)
    if not files:
        raise RuntimeError("取上一镜尾帧失败")
    os.replace(files[0], kf_abs)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    print("[chain] 上一镜 %s 尾帧 -> %s" % (prev["id"], ep.rel(kf_abs)), flush=True)
    return kf_abs


def run_shot(ep, shot, force=False, refresh_keyframe=False):
    sid = shot["id"]
    if shot.get("status") in ("approved", "final") and not force:
        print("[skip] %s 已是 %s" % (sid, shot["status"]), flush=True)
        return
    mode = shot.get("mode", "B").upper()
    take_no = len(shot.get("takes", [])) + 1
    first = last = None
    t0 = time.time()
    if mode == "A":
        first = _gen_keyframe(ep, shot, refresh=refresh_keyframe)
    elif mode == "C":
        first = _make_prev_last_frame(ep, shot)
        if shot.get("keyframe_prompt"):
            last = _gen_keyframe(ep, {**shot, "keyframe": "keyframes/%s_last_kf.png" % sid})
    elapsed, out_abs, seed = _gen_video(ep, shot, take_no, first_frame=first, last_frame=last)
    frames = int(shot.get("frames", 124))
    qc_rel = "frames/%s_t%d" % (sid, take_no)
    print("[qc] 抽帧质检 %s …" % qc_rel, flush=True)
    try:
        _extract_frames(out_abs, _qc_indices(frames), ep.abs(qc_rel), prefix="videoMaker/%s_%s_qc" % (ep.name, sid))
        qc_ok = True
    except Exception as e:  # noqa: BLE001
        print("[qc] 抽帧失败（视频已保存）: %s" % e, flush=True)
        qc_ok = False
    take = {"n": take_no, "file": ep.rel(out_abs), "seed": seed, "mode": mode,
            "elapsed": round(elapsed, 1), "total": round(time.time() - t0, 1),
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "verdict": "pending"}
    if qc_ok:
        take["frames"] = qc_rel
    shot.setdefault("takes", []).append(take)
    shot["status"] = "draft"
    ep.mark_shot(sid)
    ep.save()
    print("[done] %s take %d: %s（%.1fs，seed=%d）——请审片后 approve/reject" % (sid, take_no, take["file"], elapsed, seed), flush=True)


# ---------------------------------------------------------------- commands
def cmd_status(ep, _args):
    print("== %s ==  %dx%d @%dfps → %dx%d" % (ep.data.get("title", ep.name),
          ep.fmt["width"], ep.fmt["height"], ep.fmt["fps"], ep.fmt["out_width"], ep.fmt["out_height"]))
    print("%-5s %-5s %-9s %-6s %-24s %s" % ("id", "mode", "status", "takes", "approved", "note"))
    for s in ep.shots:
        t = ep.approved_take(s)
        note = ""
        if s.get("takes"):
            last = s["takes"][-1]
            note = "last take %d: %s (%ss)" % (last.get("n", len(s["takes"])), last.get("verdict"), last.get("elapsed", "?"))
        print("%-5s %-5s %-9s %-6d %-24s %s" % (s["id"], s.get("mode", "?"), s.get("status", "planned"),
              len(s.get("takes", [])), t["file"] if t else "-", note))
    ready = sum(1 for s in ep.shots if s.get("status") in ("approved", "final"))
    print("已过审 %d / %d 镜；总生成耗时 %.1f 分钟" % (
        ready, len(ep.shots), sum(t.get("elapsed", 0) for s in ep.shots for t in s.get("takes", [])) / 60))


def cmd_run(ep, args):
    targets = [ep.shot(args.shot)] if args.shot else ep.shots
    for s in targets:
        run_shot(ep, s, force=args.force, refresh_keyframe=args.refresh_keyframe)


def cmd_qc(ep, args):
    s = ep.shot(args.shot)
    if not s.get("takes"):
        raise RuntimeError("该镜头还没有 take")
    take = s["takes"][-1]
    qc_rel = "frames/%s_t%d" % (s["id"], take.get("n", len(s["takes"])))
    files = _extract_frames(ep.abs(take["file"]), _qc_indices(int(s.get("frames", 124))), ep.abs(qc_rel),
                            prefix="videoMaker/%s_%s_qc" % (ep.name, s["id"]))
    take["frames"] = qc_rel
    ep.mark_shot(s["id"])
    ep.save()
    print("\n".join(files))


def cmd_approve(ep, args):
    s = ep.shot(args.shot)
    takes = s.get("takes", [])
    if not takes:
        raise RuntimeError("该镜头还没有 take")
    idx = (args.take - 1) if args.take else len(takes) - 1
    if idx < 0 or idx >= len(takes):
        raise RuntimeError("take 序号超出范围")
    for i, t in enumerate(takes):
        t["verdict"] = "approved" if i == idx else "rejected"
    s["status"] = "approved"
    s["approved_take"] = takes[idx].get("n", idx + 1)
    if args.note:
        takes[idx]["note"] = args.note
    ep.mark_shot(s["id"])
    ep.save()
    print("已批准 %s take %d -> %s" % (s["id"], takes[idx].get("n", idx + 1), takes[idx]["file"]))


def cmd_reject(ep, args):
    s = ep.shot(args.shot)
    takes = s.get("takes", [])
    if not takes:
        raise RuntimeError("该镜头还没有 take")
    idx = (args.take - 1) if args.take else len(takes) - 1
    takes[idx]["verdict"] = "rejected"
    if args.note:
        takes[idx]["note"] = args.note
    # 若之前批准的正是这条，则回到 planned
    if s.get("status") == "approved" and s.get("approved_take") == takes[idx].get("n", idx + 1):
        s["status"] = "planned"
        s.pop("approved_take", None)
    elif s.get("status") == "draft":
        pass
    ep.mark_shot(s["id"])
    ep.save()
    print("已驳回 %s take %d%s" % (s["id"], takes[idx].get("n", idx + 1), ("：" + args.note) if args.note else ""))


def _ffmpeg():
    if os.path.isfile(FFMPEG):
        return FFMPEG
    p = shutil.which("ffmpeg")
    if p:
        return p
    raise RuntimeError("找不到 ffmpeg：期望 %s 或 PATH" % FFMPEG)


def _ass_time(t):
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t - h * 3600 - m * 60
    return "%d:%02d:%05.2f" % (h, m, s)


def _wrap_cn(text, width=14):
    text = text.strip().replace("\r", "")
    if len(text) <= width:
        return text
    lines, cur = [], ""
    for ch in text:
        cur += ch
        if len(cur) >= width and ch in "，。！？、；：,.!?;: ":
            lines.append(cur.strip())
            cur = ""
    if cur.strip():
        lines.append(cur.strip())
    return "\\N".join(lines) if lines else text


def _build_ass(ep, rows, path):
    w, h = ep.fmt["out_width"], ep.fmt["out_height"]
    font_size = 64 if h >= 1920 else 48
    margin_v = 300 if h >= 1920 else 180
    margin_h = 80
    head = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: %d" % w,
        "PlayResY: %d" % h,
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,%s,%d,&H00FFFFFF,&H000000FF,&H00141414,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,%d,%d,%d,1" % (
            FONT_NAME, font_size, margin_h, margin_h, margin_v),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    t = 0.0
    for subtitle, dur in rows:
        text = (subtitle or "").strip()
        if text:
            text = text.replace("{", "").replace("}", "")
            head.append("Dialogue: 0,%s,%s,Default,,0,0,0,,%s" % (_ass_time(t), _ass_time(t + dur), _wrap_cn(text)))
        t += dur
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(head) + "\n")


def cmd_assemble(ep, args):
    clips, rows, missing = [], [], []
    for s in ep.shots:
        take = ep.approved_take(s)
        if take is None and args.allow_drafts and s.get("takes"):
            take = s["takes"][-1]
        if take is None:
            missing.append(s["id"])
            continue
        clips.append((s, ep.abs(take["file"])))
        rows.append((s.get("subtitle", ""), int(s.get("frames", 124)) / float(ep.fmt["fps"])))
    if missing:
        raise RuntimeError("这些镜头还没有批准的 take：%s（先 run + approve，或加 --allow-drafts 用最新 take）" % ", ".join(missing))

    final_dir = ep.abs("final")
    build_dir = os.path.join(final_dir, "_build")
    fonts_dir = os.path.join(build_dir, "fonts")
    os.makedirs(fonts_dir, exist_ok=True)
    if os.path.isfile(FONT_SRC):
        shutil.copy(FONT_SRC, os.path.join(fonts_dir, "msyh.ttc"))
    ass_name = "episode.ass"
    _build_ass(ep, rows, os.path.join(build_dir, ass_name))

    W, H, fps = ep.fmt["out_width"], ep.fmt["out_height"], ep.fmt["fps"]
    out_name = (args.out or (ep.name + "_final.mp4"))
    out_abs = out_name if os.path.isabs(out_name) else os.path.join(final_dir, out_name)
    parts = []
    for i in range(len(clips)):
        parts.append("[%d:v]scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=%d[v%d];" % (i, W, H, W, H, fps, i))
        parts.append("[%d:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a%d];" % (i, i))
    cat = "".join("[v%d][a%d]" % (i, i) for i in range(len(clips)))
    fc = "".join(parts) + "%sconcat=n=%d:v=1:a=1[vc][ac];[vc]ass=%s:fontsdir=fonts[vout];[ac]loudnorm=I=-14:TP=-1.5:LRA=11[aout]" % (cat, len(clips), ass_name)

    cmd = [_ffmpeg(), "-y", "-hide_banner", "-loglevel", "warning"]
    for _, c in clips:
        cmd += ["-i", c]
    cmd += ["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(fps),
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", out_abs]
    print("[assemble] %d 个镜头 → %s" % (len(clips), out_abs), flush=True)
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=build_dir, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg 失败:\n" + (proc.stderr or "")[-2500:])
    if not (os.path.isfile(out_abs) and os.path.getsize(out_abs) > 0):
        raise RuntimeError("成片未生成: " + out_abs)
    total = sum(d for _, d in rows)
    print("[assemble] 完成 %.1fs，时长 %.2fs，%.2f MB -> %s" % (
        time.time() - t0, total, os.path.getsize(out_abs) / 1024 / 1024, out_abs), flush=True)
    shutil.copy(os.path.join(build_dir, ass_name), os.path.join(final_dir, "subtitles.ass"))
    ep.data["final"] = {"file": ep.rel(out_abs), "duration": round(total, 2),
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "clips": [ep.rel(c) for _, c in clips]}
    for s in ep.shots:
        if ep.approved_take(s):
            s["status"] = "final"
            ep.mark_shot(s["id"])
    ep.mark_top("final")
    ep.save()


def _ff_path(p):
    """ffmpeg 滤镜里引用 Windows 路径：正斜杠 + 冒号转义。"""
    return os.path.abspath(p).replace("\\", "/").replace(":", "\\:")


def cmd_cover(ep, args):
    """从某镜的质检帧生成 1080×1920 竖屏封面（标题 + 副标题）。"""
    import glob
    shot = ep.shot(args.shot) if args.shot else ep.shots[-1]
    takes = shot.get("takes", [])
    if not takes:
        raise RuntimeError("该镜头还没有 take")
    take = ep.approved_take(shot) or takes[-1]
    fr_rel = take.get("frames") or "frames/%s_t%d" % (shot["id"], take.get("n", len(takes)))
    files = sorted(glob.glob(os.path.join(ep.abs(fr_rel), "frame_*.png")))
    if not files:
        raise RuntimeError("找不到质检帧，请先运行 qc " + shot["id"])
    src = files[args.frame] if args.frame is not None else files[-1]
    final_dir = ep.abs("final")
    build = os.path.join(final_dir, "_build")
    os.makedirs(build, exist_ok=True)
    title = (args.title or ep.data.get("title") or ep.name).strip()
    tag = (args.tagline or "").strip()
    title_txt = os.path.join(build, "cover_title.txt")
    tag_txt = os.path.join(build, "cover_tag.txt")
    with open(title_txt, "w", encoding="utf-8") as f:
        f.write(title)
    with open(tag_txt, "w", encoding="utf-8") as f:
        f.write(tag)
    W, H = ep.fmt["out_width"], ep.fmt["out_height"]
    fs_title = int(H * 0.088)
    fs_tag = int(H * 0.023)
    bold = r"C:\Windows\Fonts\msyhbd.ttc"
    regular = r"C:\Windows\Fonts\msyh.ttc"
    font_b = bold if os.path.isfile(bold) else regular
    vf = ("scale=%d:%d:flags=lanczos,"
          "drawbox=x=0:y=%d:w=%d:h=%d:color=black@0.42:t=fill,"
          "drawtext=fontfile='%s':textfile='%s':fontcolor=white:fontsize=%d:x=(w-text_w)/2:y=%d") % (
        W, H, int(H * 0.615), W, int(H * 0.385), _ff_path(font_b), _ff_path(title_txt), fs_title, int(H * 0.682))
    if tag:
        vf += ",drawtext=fontfile='%s':textfile='%s':fontcolor=white@0.9:fontsize=%d:x=(w-text_w)/2:y=%d" % (
            _ff_path(regular), _ff_path(tag_txt), fs_tag, int(H * 0.8125))
    out_abs = os.path.join(final_dir, args.out or "cover.jpg")
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vf", vf, "-frames:v", "1", "-q:v", "2", out_abs]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not os.path.isfile(out_abs):
        raise RuntimeError("封面生成失败:\n" + (proc.stderr or "")[-1500:])
    print("[cover] %s -> %s" % (ep.rel(src), out_abs), flush=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="videoMaker 单集流水线")
    p.add_argument("episode", help="episode.json 路径（如 projects\\pilot_linwan\\episode.json）")
    sub = p.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("status", help="查看镜头状态表")
    st.set_defaults(func=cmd_status)

    rn = sub.add_parser("run", help="生成未完成镜头（或指定镜头）")
    rn.add_argument("--shot", help="只跑某个镜头，如 s02")
    rn.add_argument("--force", action="store_true", help="已过审也重新生成一版 take")
    rn.add_argument("--refresh-keyframe", action="store_true", help="模式 A 重新生成关键帧")
    rn.set_defaults(func=cmd_run)

    qc = sub.add_parser("qc", help="对某镜头最新 take 重新抽帧")
    qc.add_argument("shot")
    qc.set_defaults(func=cmd_qc)

    ap = sub.add_parser("approve", help="批准某镜头某条 take")
    ap.add_argument("shot")
    ap.add_argument("--take", type=int, default=None, help="take 序号（默认最新）")
    ap.add_argument("--note", default="")
    ap.set_defaults(func=cmd_approve)

    rj = sub.add_parser("reject", help="驳回某镜头某条 take")
    rj.add_argument("shot")
    rj.add_argument("--take", type=int, default=None, help="take 序号（默认最新）")
    rj.add_argument("--note", default="")
    rj.set_defaults(func=cmd_reject)

    cv = sub.add_parser("cover", help="用某镜质检帧生成竖屏封面 final/cover.jpg")
    cv.add_argument("--shot", default=None, help="取哪一镜的质检帧（默认最后一镜）")
    cv.add_argument("--frame", type=int, default=None, help="质检帧序号（0 起，默认最后一张）")
    cv.add_argument("--title", default=None, help="封面大标题（默认 episode title）")
    cv.add_argument("--tagline", default="", help="封面副标题")
    cv.add_argument("--out", default=None, help="输出文件名（默认 cover.jpg）")
    cv.set_defaults(func=cmd_cover)

    asm = sub.add_parser("assemble", help="拼接已批准的 take → 成片 MP4（字幕/响度/竖屏 1080×1920）")
    asm.add_argument("--allow-drafts", action="store_true", help="允许用未过审的最新 take 先粗剪预览")
    asm.add_argument("--out", default=None, help="输出文件名（默认 <项目名>_final.mp4，落在 final/）")
    asm.set_defaults(func=cmd_assemble)

    args = p.parse_args()
    ep = Episode(args.episode)
    args.func(ep, args)


if __name__ == "__main__":
    main()