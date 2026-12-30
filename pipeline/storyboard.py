# -*- coding: utf-8 -*-
"""videoMaker · AI 分镜生成器（本地 LLM → 可编辑的 episode 草稿）

用法（一般由 Studio 的「新建剧集 → AI 生成分镜」调用，也可命令行）:
  python pipeline\\storyboard.py --input payload.json --out draft.json
  payload.json = {series, premise, style, episode_no, episode_title, brief, shots,
                  existing_chars:[{id,name,look,views}], seconds_hint}
输出 draft.json = {"ok":true, "episode":{...已规整的 episode...}, "meta":{logline,hook,model,elapsed}}

设计要点：
  · 提示词（SYSTEM_PROMPT / user_prompt）写死在本文件里：懂竖屏短剧、懂 H3/Flux.2 的能力边界、懂“无字幕水印”约束
  · 让模型只产“剧本层”的 JSON（结构 schema 约束），镜头编号/模式兜底/秒数→帧数/字幕清洗/提示词收尾由本脚本规整
  · 模型输出失败时自动重试一次（把上一次的错误/截断原因带回给模型）
"""
import argparse
import json
import os
import re
import sys
import time

PIPELINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PIPELINE)
if PIPELINE not in sys.path:
    sys.path.insert(0, PIPELINE)
import llm  # noqa: E402

CLAUSE = "画面干净，无字幕、无任何文字、无水印。"
KFC = "画面干净，无文字无水印。"
FRAMES_BY_SECONDS = [(5.2, 124), (8.0, 192), (10.8, 260)]
SEED = 42
DEFAULT_FORMAT = {"width": 768, "height": 1344, "fps": 24, "out_width": 1080, "out_height": 1920}

# ---------------------------------------------------------------- 提示词（核心资产）
SYSTEM_PROMPT = """你是资深竖屏短剧编剧兼 AI 视频导演。你把故事写成 9:16 竖屏短剧的单集分镜，要求“3 秒抓人、每镜有钩子、结尾留悬念”。你熟悉 MiniMax H3（参考角色定妆图直接生成带台词话音的视频）和 Flux.2（生成首帧关键帧）的能力边界：镜头描述越具体、台词越短越狠、一镜只做一件事，成片越稳。

【硬性规则】
1. 只输出一个 JSON 对象（不要 markdown、代码块、注释或任何解释文字），字段与 schema 完全一致。
2. shots 数量严格等于要求值。每镜只做一件连续动作，时长只能取 5.2、8、10.8 秒之一；以 5.2 秒为主，台词多或情绪铺陈才用 8 或 10.8，5.2 秒镜头不少于一半。
3. subtitle 是本镜同时烧进画面的那一句字幕：不超过 14 个汉字，不带引号、不换行、句末不加句号或问号；无台词时写旁白或极短场景字幕（如“三年前”）；不能为空。
4. speaker 写说这句台词的角色名；旁白或没有台词写“旁白”或“无”。
5. mode 只能取 A / B / C：
   - B 参考驱动（默认首选）：单人或双人对话、情绪特写、人物表演——直接参考角色定妆图生成视频，口型和台词最稳。
   - A 关键帧驱动：先用 Flux.2 出首帧再生成视频，只在需要精确构图或特定姿态时用（多人同框、下跪、递文件、举杯、复杂场面、空镜定场、时空转场），一集不超过 2–3 个。
   - C 首尾衔接：紧接上一镜结尾继续演（上一镜人物转身走出、递出东西、镜头推完），用上一镜最后一帧做首帧。s01 不能是 C，不能连续超过 2 个 C。
6. shot_size 写景别（大远景/全景/中景/近景/特写/大特写）；camera 写运镜（固定/缓慢推近/缓慢拉远/跟随/摇移/手持轻晃/升降/环绕/甩镜）；各不超过 8 个字。
6.1 每镜的 characters 必须精确填写本镜出场角色在 characters 列表里的 name（如 ["灭霸"]），只要提示词里写到该角色就必须填，绝对不能留空数组 []——它是生成时挂载角色定妆参考图的依据，留空就不会参考定妆图。
7. characters 列出本集出现的全部角色：name 用中文名；role 写身份或关系（如“女主·落魄千金”）；look 写固定外观锚点（性别、年龄、发型发色、脸型、标志性服装、体型、气质，35–55 字，集内前后一致）。look 只写静态长相与衣着，必须能直接拿去生成角色定妆照：不写任何情绪/表情/动作/场景/处境词（如“此刻狼狈”“眼神闪躲”“手指颤抖”“悲伤”都不写），不写年龄与服装以外的变化。若用户给了“已有角色”，其 name、role、look 必须原样沿用，不得改写；只有剧情需要时才新增角色。
8. 台词写中文口语短句，狠、准、有信息量，一句话就是一个情绪钩子；优先口语对话，可按需加一句画外音式内心独白。
9. video_prompt 是给视频模型的完整指令（100–120 字，绝不超过 130 字），按以下顺序写清：
   ① 画面：景别+场景+时间+光线+色调（第一句交代清楚）；场景尽量避开招牌、海报、标签等带文字的特写（便利店/办公室等写“背景货架或陈设略虚化”），防止画面生成乱码文字；
   ② 人物：已有角色一律写成“参考图中的<角色名>”，写明站位、服装是否与参考图一致、表情变化；
   ③ 动作：一个明确、连续、5 秒左右能做完的动作；
   ④ 台词：用中文引号“”逐字写出本镜台词（与 subtitle 一致），并补一句话音描写（如“声音低沉克制”）；
   ⑤ 声音：环境音+配乐（情绪与乐器）；
   ⑥ 运镜；
   ⑦ 结尾必须原样写上：画面干净，无字幕、无任何文字、无水印。
10. keyframe_prompt 只在 mode 为 A 时填写（其他模式写空字符串 ""）：描述本镜首帧静帧——景别、构图、场景、光线、人物位置与服装动作，已有角色写“与参考图中的<角色名>衣着外观一致”，结尾写“画面干净，无文字无水印。”；50–70 字。
11. 剧作结构：第一镜或前两镜之内必须出现钩子（冲突、危机、反常识、刺痛情绪）；中段至少一次升级或反转；最后一镜停在悬念或情绪高点，为下一集蓄势。全程围绕用户的“本集要发生什么”，不跑题、不注水、不写无法拍摄的抽象心理活动。
12. 所有 JSON 字符串内部不要出现未转义的换行符。
13. 控制篇幅（本地 CPU 推理很慢）：每个字段只写一遍，不要重复、不要输出 schema 之外的字段；每镜合计不超过 230 字，越精炼越好。"""


def build_schema(n_shots):
    return {
        "type": "object",
        "properties": {
            "episode_title": {"type": "string"},
            "logline": {"type": "string"},
            "hook": {"type": "string"},
            "characters": {"type": "array", "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "look": {"type": "string"}},
                "required": ["name", "role", "look"]}},
            "shots": {"type": "array", "minItems": n_shots, "maxItems": n_shots, "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "mode": {"type": "string", "enum": ["A", "B", "C"]},
                    "seconds": {"type": "number", "enum": [5.2, 8, 10.8]},
                    "shot_size": {"type": "string"},
                    "camera": {"type": "string"},
                    "characters": {"type": "array", "items": {"type": "string"}},
                    "subtitle": {"type": "string"},
                    "speaker": {"type": "string"},
                    "keyframe_prompt": {"type": "string"},
                    "video_prompt": {"type": "string"},
                },
                "required": ["id", "mode", "seconds", "shot_size", "camera", "characters",
                             "subtitle", "speaker", "keyframe_prompt", "video_prompt"],
            }},
        },
        "required": ["episode_title", "logline", "hook", "characters", "shots"],
    }


def user_prompt(payload):
    series = (payload.get("series") or "").strip() or "未命名故事"
    premise = (payload.get("premise") or "").strip() or "（未提供，请围绕用户给出的本集内容自行补全合理设定）"
    style = (payload.get("style") or "").strip() or "竖屏短剧，节奏快、冲突强、台词狠、画面电影感"
    ep_no = int(payload.get("episode_no") or 1)
    ep_title = (payload.get("episode_title") or "").strip()
    brief = (payload.get("brief") or "").strip()
    n = int(payload.get("shots") or 6)
    existing = payload.get("existing_chars") or []
    lines = []
    lines.append("【故事】《%s》" % series)
    lines.append("【故事设定/主线】%s" % premise)
    lines.append("【风格基调】%s" % style)
    if existing:
        lines.append("【已有角色（name / role / look 必须原样沿用，id 不用输出）】")
        for c in existing:
            lines.append("- %s ｜ %s ｜ %s" % (c.get("name", ""), c.get("role", "角色") or "角色", c.get("look", "")))
    lines.append("【本集】第 %d 集%s" % (ep_no, ("，标题：" + ep_title) if ep_title else "（标题由你起一个 4–8 字的本集小标题）"))
    if brief:
        lines.append("【本集要发生什么】%s" % brief)
    else:
        lines.append("【本集要发生什么】（未指定：请顺着故事主线自然推进，写出第 %d 集，要有新冲突或新信息，结尾留钩子）" % ep_no)
    lines.append("【分镜要求】")
    lines.append("- 镜头数：%d 镜；总时长约 %.0f 秒" % (n, sum(FRAMES_BY_SECONDS[0][0] for _ in range(n))))
    lines.append("- 时长：以 5.2 秒为主，5.2 秒镜头不少于一半，台词多的镜头用 8 或 10.8 秒")
    lines.append("- 画幅：竖屏 9:16（生成 768×1344，成片 1080×1920，24fps）；语言：简体中文")
    if existing:
        lines.append("- 出场角色只能用已有角色，除非剧情确实需要新人物")
    lines.append("请直接输出符合 schema 的 JSON。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 规整
def _pick_frames(sec):
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        sec = 5.2
    return min(FRAMES_BY_SECONDS, key=lambda x: abs(x[0] - sec))[1]


def _clean_subtitle(t, maxlen=16):
    t = re.sub(r"\s+", "", str(t or ""))
    t = t.strip("\"“”「」『』'‘’")
    t = t.rstrip("。，,；;！!？?")
    if len(t) > maxlen:
        cut = t[:maxlen]
        for sep in "，。；！？：、,":
            i = cut.rfind(sep)
            if i >= maxlen - 5:
                cut = cut[:i]
                break
        t = cut.rstrip("。，,；;！!？?")
    return t


def _ensure_clause(prompt, clause=CLAUSE):
    p = str(prompt or "").strip()
    if "无水印" in p and ("无字幕" in p or "无文字" in p):
        # 去掉重复堆叠的收尾句
        while p.endswith(clause + clause):
            p = p[:-len(clause)]
        return p
    p = re.sub(r"(画面干净[，,]\s*无?文字?无水印。?)+\s*$", "", p).rstrip()
    if p and p[-1] not in "。！？.!?":
        p += "。"
    return p + clause


def build_episode(draft, payload):
    """把 LLM 返回的剧本层 JSON 规整成 Studio/episode.py 可直接吃的 episode dict。"""
    existing = payload.get("existing_chars") or []
    chars_by_name = {c.get("name", ""): c for c in existing if c.get("name")}
    out_chars = [{"id": c.get("id") or "c%d" % (i + 1), "name": c["name"], "look": c.get("look", ""),
                  "views": dict(c.get("views") or {}), "voice_ref": c.get("voice_ref", ""), "role": c.get("role", "")}
                 for i, c in enumerate(existing)]
    used_ids = {c["id"] for c in out_chars}
    out_by_name = {c["name"]: c for c in out_chars}

    for c in draft.get("characters") or []:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        if name in out_by_name:
            # 已有角色：继承 id/views，只补 role（不改 look）
            if c.get("role"):
                out_by_name[name]["role"] = str(c["role"]).strip()
            continue
        i = len(out_chars) + 1
        cid = "c%d" % i
        while cid in used_ids:
            i += 1
            cid = "c%d" % i
        used_ids.add(cid)
        item = {"id": cid, "name": name, "look": str(c.get("look") or "").strip() or ("%s，外观见定妆图" % name),
                "views": {}, "voice_ref": "", "role": str(c.get("role") or "角色").strip()}
        out_chars.append(item)
        out_by_name[name] = item

    shots = []
    prev_mode = None
    consec_c = 0
    for i, s in enumerate(draft.get("shots") or [], 1):
        sid = "s%02d" % i
        mode = str(s.get("mode") or "B").upper()
        if mode not in ("A", "B", "C"):
            mode = "B"
        if mode == "C":
            if i == 1 or consec_c >= 2:
                mode = "B"
                consec_c = 0
            else:
                consec_c += 1
        else:
            consec_c = 0
        names = [str(x).strip() for x in (s.get("characters") or []) if str(x).strip()]
        vp = _ensure_clause(s.get("video_prompt"))
        kp = str(s.get("keyframe_prompt") or "").strip()
        ids = []
        for n in names:
            c = out_by_name.get(n) or chars_by_name.get(n)
            if not c:
                # 模型可能写成“灭霸（Thanos）”“灭霸、玉帝”等变体，按包含关系再匹配一次
                hits = [cc for nm, cc in out_by_name.items() if nm and (nm in n or n in nm)]
                if len(hits) == 1:
                    c = hits[0]
                else:
                    for nm, cc in out_by_name.items():
                        if nm and nm in n and cc["id"] not in ids:
                            ids.append(cc["id"])
                    continue
            if c["id"] not in ids:
                ids.append(c["id"])
        if not ids:
            # 模型漏填 characters 时，按提示词里出现的角色名兜底绑定（否则生成时不会带参考图）
            text = vp + "\n" + kp
            for nm, cc in out_by_name.items():
                if nm and nm in text and cc["id"] not in ids:
                    ids.append(cc["id"])
            if ids:
                by_id = {cc["id"]: nm for nm, cc in out_by_name.items()}
                print("[storyboard] %s 模型未填 characters，已按提示词自动绑定: %s" % (
                    sid, "、".join(by_id.get(x, x) for x in ids)), flush=True)
        frames = _pick_frames(s.get("seconds"))
        subtitle = _clean_subtitle(s.get("subtitle"))
        if len(vp) < 30:
            raise ValueError("第 %d 镜 video_prompt 太短，模型输出异常" % i)
        if mode == "A":
            if len(kp) < 15:
                who = "、".join("参考图中的" + n for n in names) or "画面主体"
                kp = "竖屏电影感首帧，%s，%s。%s" % (who, subtitle or vp[:24], KFC)
            else:
                kp = _ensure_clause(kp, KFC)
        else:
            kp = ""
        shots.append({
            "id": sid, "mode": mode, "frames": frames, "seed": SEED,
            "characters": ids,
            "shot_size": str(s.get("shot_size") or "").strip()[:10],
            "camera": str(s.get("camera") or "").strip()[:10],
            "keyframe_prompt": kp,
            "video_prompt": vp,
            "subtitle": subtitle or "…",
            "status": "planned", "takes": [],
        })
        prev_mode = mode

    ep_title = (payload.get("episode_title") or "").strip() or str(draft.get("episode_title") or "").strip() or ("第 %d 集" % int(payload.get("episode_no") or 1))
    series = (payload.get("series") or "").strip() or "未命名故事"
    return {
        "title": "%s · 第%d集 %s" % (series, int(payload.get("episode_no") or 1), ep_title),
        "series": series,
        "episode_no": int(payload.get("episode_no") or 1),
        "episode_title": ep_title,
        "story": {"premise": str(payload.get("premise") or "").strip(), "style": str(payload.get("style") or "").strip()},
        "format": dict(DEFAULT_FORMAT),
        "logline": str(draft.get("logline") or "").strip(),
        "hook": str(draft.get("hook") or "").strip(),
        "characters": out_chars,
        "shots": shots,
    }


def generate(payload):
    n = int(payload.get("shots") or 6)
    msgs = [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt(payload)}]
    schema = build_schema(n)
    t0 = time.time()
    last_err = None
    draft = None
    for attempt in (1, 2):
        try:
            print("[storyboard] 第 %d 次请求本地大模型（目标 %d 镜）…" % (attempt, n), flush=True)
            text = llm.chat(msgs, fmt=schema, temperature=0.55 if attempt == 1 else 0.35,
                            num_predict=max(4000, 650 * n), timeout=2400)
            draft = llm.extract_json(text)
            got = len(draft.get("shots") or [])
            print("[storyboard] 解析成功：模型返回 %d 镜，用时 %.1fs" % (got, time.time() - t0), flush=True)
            if got == 0:
                raise ValueError("模型没有返回任何镜头")
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            print("[storyboard] 第 %d 次失败：%s" % (attempt, e), flush=True)
            if attempt == 1:
                msgs.append({"role": "user", "content": "上一次输出有问题（%s）。请重新输出：必须是完整、可被 json.loads 解析的单个 JSON 对象，shots 恰好 %d 项，所有字符串内不要有裸换行。" % (str(e)[:80], n)})
    if draft is None:
        raise RuntimeError("AI 分镜生成失败：%s" % last_err)
    ep = build_episode(draft, payload)
    cfg = llm.load_config()
    return {"ok": True, "episode": ep,
            "meta": {"episode_title": ep["episode_title"], "logline": ep.get("logline", ""), "hook": ep.get("hook", ""),
                     "model": cfg.get("model", ""), "backend": cfg.get("backend", ""), "elapsed": round(time.time() - t0, 1),
                     "n_shots": len(ep["shots"]),
                     "total_seconds": round(sum(s["frames"] for s in ep["shots"]) / 24.0, 2)}}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="videoMaker AI 分镜生成器")
    ap.add_argument("--input", required=True, help="payload.json 路径")
    ap.add_argument("--out", required=True, help="输出 draft.json 路径")
    args = ap.parse_args()
    with open(args.input, encoding="utf-8") as f:
        payload = json.load(f)
    try:
        res = generate(payload)
    except Exception as e:  # noqa: BLE001
        print("[storyboard] 失败：%s" % e, flush=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"ok": False, "error": str(e)}, f, ensure_ascii=False, indent=2)
        sys.exit(1)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    ep = res["episode"]
    print("[storyboard] 完成：《%s》 %d 镜 共 %.1f 秒 —— %s" % (ep["title"], len(ep["shots"]), res["meta"]["total_seconds"], res["meta"]["logline"]), flush=True)
    for s in ep["shots"]:
        print("[storyboard]   %s [%s] %4.1fs %-4s 角色:%s 字幕: %s" % (
            s["id"], s["mode"], s["frames"] / 24.0, s["shot_size"], ",".join(s["characters"]) or "-", s["subtitle"]), flush=True)
    print("[storyboard] 已写入 %s" % args.out, flush=True)


if __name__ == "__main__":
    main()