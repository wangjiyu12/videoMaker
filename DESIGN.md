# videoMaker v2 · 竖屏 AI 短剧出片流水线设计

> 目标：用本地 ComfyUI（1×4090 24GB）的 Flux.2 + MiniMax H3 原生能力，把"一句话/一个剧本"变成一条 1–3 分钟的竖屏短剧 MP4；中间每个环节可断点、可回看、可返修。
> 原则：能用本地模型原生能力解决的，不加外部依赖；能先出草稿再精修的，不一步到位烧算力。

---

## 1. 旧控制台（试水版）的问题

| 环节 | 试水版做法 | 问题 |
| :--- | :--- | :--- |
| 画幅/清晰度 | 关键帧 864×480、视频 768×512 横屏 | 竖屏短剧平台（9:16）不适用；短边 480 太糊 |
| 采样 | 全程 20 步、fp16 VAE、无 Turbo | 单镜耗时数倍，单集等不起 |
| 角色一致性 | 全剧只有 1 张正面半身定妆图，单参考 | 缺背面/侧面/表情/全身；换场景/换角度易走形 |
| 声音 | 未用参考音频；只用 H3 随机音色 | 跨镜头音色不统一；无配音风格控制 |
| 分镜模型 | 只有 keyframe_prompt / video_prompt / subtitle，无景别/运镜/时长/音效 | H3 的"画面+台词+音效+配乐一镜同出"没被用足 |
| 镜头模式 | 全部"关键帧 → 图生视频" | 不擅长人物大动作/对手戏；无法做镜头衔接 |
| 质检 | 无（出完直接拼） | 抽卡不可控，坏镜头混进成片 |
| 剪辑 | concat + 字幕按整镜 5s 硬铺 | 字幕比台词长/短、无响度归一、无封面、无片头 |
| 工程 | 线性脚本，无镜头级状态 | 跑一半失败要从头再来；无法单独重跑某镜 |

## 2. v2 设计原则

1. **镜头是基本单位**：一集 = 若干镜头记录（manifest），每个镜头独立状态机、独立可重跑、独立可换 take。
2. **参考锁人**：角色一致性靠"角色圣经 + H3 参考图（Ref2VA）"；关键帧精确构图靠"Flux.2 多参考图编辑 → H3 首帧/首尾帧"。
3. **音画同出**：台词、语气、环境音、配乐都写进 H3 的同一条 prompt（一镜一个声音 block），不后期配旁白。
4. **先草稿后精修**：草稿档（Turbo 低步、768 短边）跑通全片 → 质检通过 → 只对关键镜头 2K 再生成。
5. **门禁与留痕**：每镜自动抽帧接触表 + 记录 prompt/seed/耗时/模型；坏镜头重抽只换 seed；生成完自动清理远端。

## 3. 架构（六层）

```
① 资产层  角色圣经（多视图定妆 + 外观锁定词 + 参考音）· 场景/道具参考
② 剧本层  剧本 → 分镜表（镜号/时长/景别/运镜/画面/台词/音效/配乐/出场角色/生成模式）
③ 生成层  A 关键帧驱动 | B 参考驱动(Ref2VA) | C 首尾帧衔接  + 草稿/精修两档
④ 质检层  自动抽帧接触表 → 审片（一致/口型/穿帮）→ 通过 / 换 seed 重抽 / 改 prompt
⑤ 成片层  ffmpeg：1080×1920、镜头拼接、SRT 字幕、响度归一、封面
⑥ 运维层  manifest 状态机、断点续跑、远端自动清理、耗时/算力统计
```

## 4. 数据模型（每集一个 `episode.json`）

```jsonc
{
  "title": "剧名",
  "series": "故事名", "episode_no": 2, "episode_title": "本集标题",   // 故事 → 集 层级（同一 story 的多个项目共用 series）
  "story": {"premise": "整部剧的世界观/主线", "style": "风格基调"},
  "logline": "一句话梗概", "hook": "本集钩子",
  "format": {"width": 768, "height": 1344, "fps": 24, "out_width": 1080, "out_height": 1920},
  "characters": [
    {"id": "c1", "name": "林晚", "role": "女主·资本操盘手", "look": "锁脸用固定外观词",
     "views": {"front": "assets/characters/c1_front.png", "side": "...", "full": "..."},
     "voice_ref": "assets/characters/c1_voice.wav"}       // 可选：参考音
  ],
  "shots": [
    {"id": "s01", "duration": 5.2, "frames": 124,
     "mode": "B",                                          // A 关键帧驱动 / B 参考驱动 / C 首尾帧
     "shot_size": "特写", "camera": "缓慢推近",
     "characters": ["c1"],
     "keyframe_prompt": "...",                              // A/C 用
     "video_prompt": "画面+动作+台词（点名角色）+话音+环境音+配乐+运镜",  // H3 一镜 block
     "subtitle": "台词/旁白一行",
     "audio": {"ambient": "...", "music": "...", "sfx": "..."},
     "quality": "draft",                                    // draft | final(2K)
     "status": "planned",                                   // planned→keyframe→draft→qc→approved→final
     "takes": [{"file": "shots/s01_t1.mp4", "seed": 2026, "elapsed": 210, "verdict": "approved"}]}
  ]
}
```

**故事 → 集**：一个故事 = 同一 `series` 下按 `episode_no` 排序的若干项目目录（如 `projects/pilot_linwan` 第1集、`projects/pilot_linwan_ep02` 第2集；新故事如 `projects/深夜便利店_ep01`）。续写时向导取该故事集号最大的一集作为「继承来源」：角色（id、name、role、look、views 定妆图）、story 设定自动带入，新角色只写新增。保存时后端把来源定妆图文件复制进新项目。

## 5. 镜头生成策略

### 5.1 三种模式（按镜头内容选）

| 模式 | 链路 | 适合 |
| :--- | :--- | :--- |
| **A 关键帧驱动** | Flux.2（多参考锁角色，竖屏 768×1344 或 1080×1920）→ H3 FL2V 首帧 | 构图/服装/场景要精确控制；角色站着说台词 |
| **B 参考驱动** | H3 Ref2VA：1–9 张参考图（角色圣经）+ 0–3 段参考音 → 视频+音频 | 对手戏、走位、大动作、需要音色统一 |
| **C 首尾帧衔接** | 上一镜尾帧（或指定图）→ 下一镜首帧，H3 FL2V 首尾帧 | 镜头间连贯转场、同场景连续动作 |

### 5.2 两档质量

| 档 | 参数 | 单镜耗时参考（4090） | 用途 |
| :--- | :--- | :--- | :--- |
| 草稿 draft | 768×1344（9:16）、124 帧（5.2s）、FL2V Turbo 8 步 / Ref2V Turbo 4 步、euler+simple、SigmaShift 12/3、int8 VAE | 热 1.5–5 分钟 | 全片先跑通、审片 |
| 精修 final | 草稿过审后 Open-H3 Regenerate 2K（约 6.4 分钟/5s）或 Flux.2 重出 1080×1920 关键帧 | 6–8 分钟 | 关键镜头/片头/封面 |

### 5.3 加速栈（已核实服务器可用）

- Flux.2：`Flux_2-Turbo-LoRA_comfyui.safetensors`，8 步、euler。
- H3 FL2V：`minimax_h3_fl2v_turbo_8step_v1.0` + `MiniMaxH3SigmaShift(shift_video=12, shift_audio=3)` + int8 VAE。
- H3 Ref2V：`minimax_h3_ref2v_turbo_4step_v0.1`，4 步 + SigmaShift + int8 VAE。
- `comfy.py` 已支持：`flux2 [--ref ...]`、`i2v [--first-frame/--last-frame/--shift-video/--shift-audio]`、`ref2v [--ref-image ... --ref-audio ...]`、`frames`、`cleanup`。

## 6. 角色一致性四件套

1. **外观锁定词**：每个角色一段固定描述（年龄/发型/脸型/服装/气质），全剧复用不改写。
2. **角色圣经多视图**：Flux.2 以首张定妆图为参考，补出 侧面 / 全身 / 表情（怒/笑/惊）3–4 张，存 `assets/characters/`。
3. **分镜锁人**：
   - 模式 A：Flux.2 `--ref` 传角色正面（+侧面）生成关键帧；
   - 模式 B：Ref2VA `--ref-image` 传 1–3 张角色视图（可加参考音 `--ref-audio` 锁音色）。
4. **跨镜衔接**：模式 C 用上一镜尾帧做下一镜首帧，保证同一场景不跳景/不换装。

## 7. 声音与字幕

- 对白写进 `video_prompt`：「角色名 + 情绪/语速 + 说：'台词原句'」；同一镜只放 1–2 句短台词（5 秒约 12–20 字），避免口型赶不上。
- 环境音/配乐/音效同句写明（H3 输出 24fps + 立体声）。
- 字幕：`subtitle` 一行 ≤ 18 字；SRT 时间轴由镜头起止时间推导（后期可按台词字数微调）。
- 成片响度：ffmpeg `loudnorm I=-14:TP=-1.5`。

## 8. 质检门（每镜必过）

1. 抽帧接触表（`frames`：首/1/4/1/2/3/4/尾 5 帧）＋ 看视频听声音。
2. 检查项：脸/服装是否一致、手/道具是否穿帮、口型是否对上、台词是否清晰、运镜是否抖。
3. 处置：合格 → `approved`；轻微问题 → 同 prompt 换 seed 重抽（记新 take）；人物走形 → 换模式（A↔B）或换参考图；台词不对 → 改 prompt 重抽。
4. 抽帧留在 `frames/`，最终成片不带远端任何东西（远端已自动清理）。

## 9. 成片剪辑（ffmpeg，本机 需装 ffmpeg）

```
镜头(768×1344) → 缩放/pad 到 1080×1920 → concat → 烧 SRT 字幕（微软雅黑，安全区）→ loudnorm → H.264 + AAC + faststart
```
可选项：片头 3 秒钩子（首镜直接上冲突）、转场（硬切/0.2s 黑场）、封面图（Flux.2 出 1080×1920 标题图）、字幕样式。

## 10. 目录规范

```
F:\videoMaker\
├─ pipeline\
│  ├─ comfy.py            本地 ComfyUI 客户端（flux2 / i2v / ref2v / frames / cleanup）
│  ├─ episode.py          单集状态机（run / qc / approve / reject / assemble / cover / status）
│  ├─ bin\ffmpeg.exe      ffmpeg 9.0.2（自带，不依赖 PATH）
│  └─ cleanup_token.txt   清理服务令牌
├─ projects\<剧名>\
│  ├─ episode.json        分镜/角色/镜头状态（唯一事实来源）
│  ├─ assets\characters\  角色圣经（多视图 + 参考音）
│  ├─ keyframes\          关键帧
│  ├─ shots\              单镜视频 take
│  ├─ frames\             抽帧接触表
│  └─ final\              episode.mp4 + 封面 + subtitles.srt
└─ DESIGN.md / README.md
```
命名：`s01_t1.mp4`（镜号_take 号）、`c1_front.png`。

## 11. 产能预算（1×4090，串行）

| 项 | 单次 |
| :--- | :--- |
| Flux.2 关键帧 768×1344 8 步 | 冷 3–4 分钟 / 热 40–90 秒 |
| H3 FL2V/Ref2V 草稿 5.2s | 冷 4–5 分钟 / 热 1.5–2.5 分钟 |
| H3 2K 精修 5s | ≈ 6.4 分钟 |

一集 60–90 秒 ≈ 14–20 个镜头 ≈ 草稿 1–2 小时；3 分钟 ≈ 35–40 镜 ≈ 2–3 小时。策略：**先全片草稿跑通，再精修 3–5 个关键镜头**。

## 12. 路线图（2026-12-26 夜间更新）

- **P1 ✅** `comfy.py`：flux2 `--ref` 多参考、`ref2v`（参考图/参考音）、`i2v`（首帧/首尾帧）、`frames`、`cleanup`；1×4090 实测全部通过。
- **P2 ✅** `pipeline/episode.py` 状态机（status / run / qc / approve / reject / assemble / cover），manifest 按镜头合并写回（生成期间可同时 approve）。
- **P3 ✅** `pipeline/bin/ffmpeg.exe`（9.0.2，libass/loudnorm）+ `assemble`：1080×1920、ASS 硬字幕、-14 LUFS、faststart；`cover` 封面。
- **P3 ✅ pilot 成片**：《林晚归来》6 镜 31.0s，B/A/B/C/A/B 模式混排，生成耗时 26.2 分钟，`projects/pilot_linwan/final/`。
- **P4 ⏳** 2K 精修（Open-H3 Regenerate API 工作流）、多角色对手戏资产流程、参考音色。
- **P4 ✅ 故事 → 集 + AI 自动分镜**（2026-12-27 凌晨）：`llm.py`（Ollama/OpenAI 兼容客户端、自动发现、流式进度、JSON 提取）、`storyboard.py`（短剧导演 System Prompt + JSON Schema 强约束 + 兜底规整）、Studio 新建向导（续写已有故事 / 开新故事 / 手动 / AI 生成 → 草稿进编辑器手改 → 保存继承定妆图）。

### AI 分镜设计要点

- **模型接入是「可插拔」的**：Studio 顶栏「模型设置」= 自定义 OpenAI 兼容提供商（Base URL + API Key + 拉取 `/models` 列表 + 选模型）或 Ollama 原生，写 `pipeline/llm_config.json`；`llm.py` 一个 `chat()` 屏蔽两种协议差异（OpenAI 侧兼容 SSE 流式 / 非流式整包 / 不支持 `response_format` 时自动回退纯提示词；Ollama 侧 `think:false` + JSON Schema）。配置了 URL 就不再做自动发现，绝不会悄悄换回别的服务。

- **为什么用 JSON Schema 而不是自由文本**：本地 `qwen3.8:27b` 在 CPU 上生成慢（约 4–6 字/秒），格式错一次重来代价太大；Ollama `format` 直接约束成 `{title, logline, hook, characters[], shots[]}` 结构，字段长度与枚举（mode A/B/C、时长档、景别、运镜）写进 schema，一次成稿。
- **为什么 `think:false`**：qwen3 思考模式在 CPU 上只输出思考不输出正文，几分钟拿不到结果；关掉后正文直出。
- **提示词即导演规范**：`SYSTEM_PROMPT` 把短剧经验写成硬规则（3 秒钩子、首镜非 C、C 需接上一镜尾帧且连续 ≤2、字幕 ≤14 字、视频提示词 100–120 字含画面/人物/台词/话音/环境音/配乐/运镜/固定收尾句、A 模式关键帧提示词 50–70 字、角色 look 35–55 字、每镜 ≤230 字控制篇幅）。
- **代码兜底**：`build_episode()` 负责时长→帧数映射、s01 降级、字幕清洗、结尾句补全与去重、已有角色 id/look/views 沿用、新旧角色 name→id 匹配——LLM 抖动不会写坏 manifest。
- **不锁定用户**：AI 只产出草稿进编辑器，保存由用户点；每项都可手改。
- **已知限制**：CPU 推理 5 镜约 5–6 分钟（若 Ollama 能用 GPU 会快数倍，取决于 192.168.92.13 的 Ollama 是否 CUDA 版）；模型不产出定妆图，新增角色仍需在编辑器点 `Flux.2 生成定妆图`（约 4 分钟/个）或上传。

### pilot 复盘（新经验已回写 README）

- H3 Ref2VA 会在画面底部偶尔烧出乱码字幕 → prompt 统一加“画面干净，无字幕、无任何文字、无水印。”，出现即 reject 重抽。
- 模式 C 首尾帧衔接有效：s03 尾帧直接做 s04 首帧，同一场景不跳景。
- Flux↔H3 切换每次 ~2 分钟加载：整集一次 `run` 比逐镜穿插省时；人工审片可与下一镜生成并行（manifest 已做合并）。

## 13. 风险 / 已知限制

- 单卡 4090 串行，任何重试都直接加时长；靠"草稿先行 + 镜头级重跑"控制返工。
- H3 原生中文对白的口型与音色稳定性需逐镜看片验收；对白过长会赶口型 → 拆镜。
- 2K 再生成节点链路尚未接通，属于 P4 优化项，不阻塞成片。
- 本地无 TTS/声音克隆：跨镜音色一致依赖模型自身 + 参考音（Ref2VA）。