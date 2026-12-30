# videoMaker · 本地 AI 短剧出片流水线（v2）

> 竖屏 AI 短剧，单集 1–3 分钟，全自动直出 MP4，声音走 MiniMax H3 原生音频直出。
> 算力：远程 ComfyUI `http://192.168.92.13:8188`（1× RTX 4090 24GB，134GB 内存）。
> 设计文档见 [`DESIGN.md`](DESIGN.md)；第一支 30 秒样片：`projects/pilot_linwan/final/pilot_linwan_final.mp4`。

## 1. 当前状态（2026-12-26 夜间）

- [x] `pipeline/comfy.py`：Flux.2 文生图 / 多参考图编辑（`--ref`）、H3 首帧/首尾帧（`i2v`）、H3 参考图驱动（`ref2v`）、抽帧（`frames`）、远端清理（`cleanup`）
- [x] `pipeline/episode.py`：按 `episode.json` 状态机跑单集 —— `status / run / qc / approve / reject / assemble`
- [x] `pipeline/bin/ffmpeg.exe`：ffmpeg 9.0.2（libass / freetype / libx264 / loudnorm 全带），本机已装好
- [x] **图形控制台 Studio**：`启动工作台.bat` 一键打开 → http://127.0.0.1:8765/ —— 点按钮生成/通过/驳回/抽帧/剪辑/封面，实时日志与质检大图，不用敲命令
- [x] **30 秒 pilot 成片**：`projects/pilot_linwan/final/pilot_linwan_final.mp4`（1080×1920 / 24fps / 31.0s / 22.5MB / -14 LUFS，硬字幕 + 封面 `cover.jpg`）
- [ ] 2K 再生成（Open-H3 Regenerate）API 工作流（精修档，不阻塞出片）
- [ ] 多角色对手戏 + 参考音色（`voice_ref`）实战验证
- [x] **LLM 自动写分镜**：`pipeline/llm.py`（本地 Ollama `qwen3.8:27b` @ 192.168.92.13:11434，JSON Schema 强约束输出）+ `pipeline/storyboard.py`（短剧导演提示词，按「故事设定 + 本集剧情 + 出场角色/定妆图」一次吐出 3–12 镜完整分镜）
- [x] **故事 → 集 层级**：项目下拉按故事分组；新建时可「续写已有故事（自动继承角色/定妆图，集数+1）」或「开一个新故事」；AI 分镜草稿进编辑器可逐项手改后再保存

## 2. pilot 实测数据（4090，串行）

| 环节 | 参数 | 实测耗时 |
| :--- | :--- | :--- |
| Flux.2 关键帧（`--ref` 锁角色） | 768×1344，8 步 Turbo，1 张参考图 | 227–230s / 张（每次都含模型切换加载） |
| H3 FL2V 首帧/首尾帧（模式 A/C） | 768×1344，124 帧 5.17s，8 步 Turbo，int8 VAE | 239–287s（冷/切换后） |
| H3 Ref2VA（模式 B） | 768×1344，124 帧，4 步 Turbo，1 张参考图 | **127s 热** / 203–230s 冷 |
| 抽帧 QC（4 帧） | LoadVideo→ImageFromBatch | ≈3s |
| 自动剪辑成片 | 6 镜 → 1080×1920 + ASS 字幕 + loudnorm | 13.6s |
| **pilot 6 镜总生成耗时** | s01–s06（其中 s03 重抽 1 次） | **26.2 分钟** |

补充：Open-H3 2K 再生成约 6.4 分钟/5s 镜头（尚未接入流水线）。成片响度扫描：integrated -14.3 LUFS / true peak -3.1 dBTP。
结论：60–90 秒单集（14–20 镜）草稿全流程约 **1–2 小时**；先全片草稿跑通，再只精修 3–5 个关键镜头。

## 2.5 图形界面 Studio（日常使用推荐，不用敲命令）

双击 `F:\videoMaker\启动工作台.bat`（等价于 `python pipeline\studio_server.py`），浏览器自动打开 `http://127.0.0.1:8765/`。

> 注意：`pipeline\studio_ui.html` 是控制台的页面文件，**不能直接双击 / 用 file:// 打开**（拿不到后端数据）。直接打开时会先尝试自动跳到 `http://127.0.0.1:8765/`，服务没起就显示三步引导页（告诉你该点哪个 bat）。

**布局（三栏片场工作台，自动适配窄窗口）**

- **顶栏**：品牌 → 剧集下拉 → `+ 新建剧集` → ComfyUI 在线状态（显存 / 队列）→ `编辑分镜` → `生成未完成（n）` → `出成片`；下方进度条：画幅、总时长、角色、已通过镜数、累计生成耗时、成片徽标。
- **左栏 · 镜头**：竖向镜头列表（窄屏自动变横向滑动条），每行缩略图 + 镜号 + 模式徽标（A 关键帧驱动 / B 参考驱动 / C 首尾衔接）+ 状态徽标（待生成 / 待审 / 已通过 / 已成片）+ 时长与 take 数；正在生成的镜头带转圈。
- **中栏 · 镜头详情**：视频预览（可切 take，带首帧海报）、TAKE 标签、字幕 / 出场 / 时长 / 本条参数（seed、耗时、结论）、关键帧缩略图、视频提示词与关键帧提示词；4 帧质检图点击放大；TAKE 表逐条 `通过 / 驳回`（驳回弹窗填原因）。按钮：`生成这一镜 / 再生成一版`、`重出关键帧`（A 模式）、`重新抽帧`。
- **右栏**：`成片`（播放、下载成片 / 封面、重新剪辑；未成片时给`剪辑成片`和`粗剪预览`）、`封面`（大标题 / 副标题 / 取哪一镜哪一帧 → 生成，缩略图点击放大）、`运行日志`（实时滚动，显示任务名 / 起止 / 成功失败）。
- 键盘 `← / ↑`、`→ / ↓` 切镜头，`Esc` 关弹窗 / 大图；同一时间只跑一个任务（运行中相关按钮置灰并有提示）；所有生成/驳回/成片等重要动作有确认弹窗；任务由本机 python 执行，关掉浏览器不影响生成。

**新建剧集 / 编辑分镜（弹窗编辑器）**

- 顶栏 `+ 新建剧集`（或地址后加 `#new`）：填 `剧名` + `项目目录名`（中文/字母/数字/_/-，落盘 `projects\<名字>\`，同名会被拒绝）→ 默认带 1 个角色 + 1 个镜头，点 `+ 添加角色` / `+ 添加镜头` 增删。
- **角色**：角色名 + 外观锁定词（年龄/发型/脸型/服装/气质）+ 定妆图 —— `Flux.2 生成定妆图`（首次会自动保存项目，Flux.2 出 768×1344 正面半身，约 4 分钟，完成后预览自动刷新、写回 `views.front`）或 `上传定妆图`（png/jpg/webp ≤15MB，存 `assets/characters/<cid>_front.*`）。
- **镜头**：模式 A/B/C、时长（5.2 / 8.0 / 10.8 / 13.7 / 15.0 秒 · 124~362 帧 @24fps）、字幕、景别、运镜、出场角色（勾选）、关键帧提示词（仅 A 模式显示）、视频提示词；提示词右侧有 `＋ 补"无字幕 / 无水印"约束` 一键补全。改动已有剧集保存时不会丢失已有 take / 成片记录；任务运行中禁止保存。
- 顶栏 `编辑分镜`（或 `#edit`）复用同一编辑器修改当前剧集；有任务在跑时不能进编辑器。

**接口（studio_server.py，标准库）**：`GET /api/projects`、`/api/episode?p=`、`/api/raw?p=`、`/api/server`、`/api/job?p=`、`/api/llm`、`/api/storyboard_result?job=`、`/media/<项目>/<路径>`（Range）；`POST /api/action`（run / approve / reject / qc / assemble / cover / char_flux2 / storyboard）、`/api/project/save`（新建或保存并规整校验）、`/api/llm/models`（拉取模型列表）、`/api/llm/config`（保存模型提供商）、`/api/upload`（角色定妆图）。
端口冲突：`python pipeline\studio_server.py --port 9000 --no-browser`。
涉及文件：`pipeline/studio_server.py`、`pipeline/studio_ui.html`（单文件前端，无外网依赖）、`pipeline/llm.py` + `pipeline/llm_config.json`、`pipeline/storyboard.py`；界面截图 `docs/studio_v4_main.png`（顶栏模型状态钮）、`docs/studio_v4_llm_default.png`、`docs/studio_v4_llm_filled.png`（模型设置弹窗）、`docs/studio_v4_wizard_llm.png`，以及 `docs/studio_v3_*.png`。

### 2.5.1 新建剧集向导：故事 → 每集 · AI 自动分镜

点顶栏 `+ 新建剧集`（或地址后加 `#new`），弹窗顶部有两个模式按钮：

- **续写已有故事**：下拉选一个已有故事（或填新故事名）→ 自动带出它的设定与风格，角色与定妆图**自动继承**，集数自动 = 该故事最大集号 + 1；填一句本集剧情（brief）、镜头数（3–12，默认 5–6）、标题（留空由 AI 起）、项目目录名（自动生成 `故事名_epNN`）。
- **＋开一个新故事**：填故事名 / 故事设定（世界观、人物、主线）/ 风格基调，其余同上；角色由 AI 新创，无定妆图继承。

填好后三个出口：`✦ AI 生成分镜 →`（后台调大模型出草稿进编辑器，生成中弹窗有计时与流式进度；耗时取决于所选模型，本地 Ollama CPU 推理时 5 镜约 5–6 分钟）、`跳过 AI，手动写分镜`、`取消`。

- **AI 分镜做了什么**（`pipeline/storyboard.py`，提示词内置 13 条短剧硬规则）：3 秒钩子、首镜不能用 C、A/B/C 模式合理配比（C 首尾衔接需接上一镜尾帧，连续最多 2 个 C）、短剧景别/运镜术语、字幕 ≤14 字、视频提示词 100–120 字（画面 + 人物用参考图 + 中文引号台词 + 话音 + 环境音 + 配乐 + 运镜 + 结尾固定「画面干净，无字幕、无任何文字、无水印。」）、A 模式关键帧提示词 50–70 字、角色 look 35–55 字（续写时沿用已有角色 id/外观，新角色新增）。输出经 JSON Schema 强约束，再由 `build_episode()` 兜底规整（帧数映射、字幕清洗、结尾句去重等）。
- **草稿可改后再存**：生成的草稿直接进「编辑分镜」弹窗（标题头显示「AI 分镜草稿 · 可改后保存」），角色 look、定妆图生成/上传、每镜字幕/景别/运镜/提示词随便改，点保存才真正落盘。保存时若为续写，会把来源剧集的角色定妆图文件复制进新项目目录。
- **大模型设置（自定义模型提供商）**：顶栏右侧 `模型：<模型名>` 状态钮（或地址后加 `#llm`，或在新建向导底部点「更换模型 / 去配置模型 →」）打开「模型设置」弹窗：
  1. 选接口类型：`OpenAI 兼容（自定义）`（默认，适用内网 vLLM / SGLang / LM Studio / 通义千问 / DeepSeek / Kimi / 智谱 / 硅基流动 / OpenAI 等）或 `Ollama 原生`；
  2. 填 **接口地址 Base URL**（OpenAI 兼容填到 `/v1` 为止，如 `http://192.168.92.13:8000/v1`；只填 `http://主机:端口` 会自动补 `/v1`；误粘 `/chat/completions` 会自动去掉）和 **API Key**（密码框，可点「显示」；已保存的 Key 不会回显，留空 = 不改，换服务商地址时旧 Key 不会带过去）；
  3. 点 **`⟳ 拉取模型列表`** → 程序请求 `GET {base}/models`，把模型列进下拉框并默认选好一个（优先名字含 qwen / deepseek / glm / kimi / gpt / claude / llama / chat 的，自动排除 embed / rerank / whisper 等非对话模型）；拉不到列表可点「手动填写模型名」；
  4. 点 **`保存并测试`** → 写入 `pipeline/llm_config.json`（backend / url / key / model / num_predict，Ollama 另有 num_ctx 与 think=false），并立即探测连通性；失败会在弹窗里显示原因（401 Key 错、404 路径不对、连不上等），已保存但连不上时会明确提示。保存成功后 AI 分镜马上用新模型，顶栏状态钮同步更新。
  - 行为约定：配了 url 就**只认这个地址**，地址暂时不可达也不会自动切回 Ollama；没配 url 时才自动发现局域网 Ollama。调用 OpenAI 兼容接口时，若服务不支持 `response_format=json_object`（HTTP 400）会自动改纯提示词模式重试；流式 SSE 与非流式整包 JSON 回复都兼容。
  - **深度思考型模型（如 hy4.1-flash / DeepSeek-R1 / Qwen3 思考版）**：思考过程也占 `max_tokens`，思考文字在网关里可能放在 `delta.reasoning`（vLLM）、`delta.reasoning_content` 或 `delta.thinking`，日志里显示为「模型思考中… N 字 / Xs」。实测某网关在 `response_format=json_object`（受约束解码）下会一直思考、始终不开始写正文直到 `finish_reason=length`，且思考约 2.5 万字（≈6500 tokens）才出正文 → `llm.chat()` 一旦发现「只有思考没有正文且被长度截断」，会**自动去掉 json 约束并把 max_tokens 提到 4 倍（至少 8192）重试**，仍截断再翻倍（上限 65536），成功后在本进程内记住该模型需要的预算与「不要 json 约束」，后续请求直接用足预算；仍写不出正文时报错会明确提示去「模型」设置调大「最大输出 tokens」或换非思考模型。
  - 真实测试（2026-12-27，用户自建网关 `http://ai4.shbaoneng.com:44704/v1` 模型 `hy4.1-flash`）：配置 3 镜，第 1 次 4000 tokens + json 约束 → 思考 6684 字被截断（0 正文）；自动去约束提到 16000 → 约 77–85s 成功出稿（思考 2.1–2.5 万字 + 正文约 1000 字），《雨夜旧手机·第1集 别回头》s01 B/s02 B/s03 C，经 Studio `/api/action storyboard` 与 `storyboard.py` CLI 两条路径都验证通过。
  - 后端接口：`GET /api/llm`（状态，含 configured / has_key / num_predict，不回传 Key）、`POST /api/llm/models {backend,url,key?|use_saved_key}`、`POST /api/llm/config {backend,url,key?,model,num_predict,num_ctx}`。
  - 命令行等价：`python pipeline\llm.py models --url http://x/v1 --key sk-xx`、`python pipeline\llm.py set --url http://x/v1 --key sk-xx --model qwen3-max`、`python pipeline\llm.py status`。环境变量 `VIDEOMAKER_LLM_URL/MODEL/KEY/BACKEND` 优先级高于配置文件。
  - 排查：Ollama 必须 `think:false`（qwen3 思考模式在 CPU 上会让正文几乎吐不出来）；`keep_alive=10m`，10 分钟内连续生成第二集不用重新加载模型。
  - 真实测试（2026-12-27）：用本地 mock 的 OpenAI 兼容服务完整走了一遍「拉取模型列表（4 个，自动补 /v1）→ 401 / 连接失败报错 → 保存并测试 → 顶栏与向导状态更新 → AI 分镜 4 镜出稿（0.1s）」，并验证了 SSE 流式、非流式整包、400 去掉 response_format 回退、同主机换模型保留 Key、换主机不带走旧 Key；测试后已恢复为原 Ollama 配置。
- 调试用地址：`#newstory` 直达「开一个新故事」模式，`#llm` 直达「模型设置」，`#proj:<项目目录名>` 直达某集，`#proj:<项目目录名>/edit` 直达该集分镜编辑器。
- 真实测试（2026-12-27 凌晨，RTX 4090 机上的 Ollama `qwen3.8:27b` CPU 推理）：
  - **已有故事续写**《林晚归来》第2集《年会对峙》5 镜 326s → 保存并继承第1集林晚定妆图；新角色顾总/继母在编辑器里各点一次 Flux.2 生成定妆图（约 2.5–3 分钟/张）。
  - **开一个新故事**《深夜便利店》第1集《牛奶与影子》5 镜 304s（角色：许知夏、神秘男人；镜头 A/B/B/B/C）→ 保存 → 两个角色生成定妆图 → 生成 s01 草稿：Flux.2 关键帧 193.6s + H3 视频 299.4s，自动抽 4 帧质检，远端自动清理 3 次全部成功（`deleted=2/2/5`、`history_deleted=1`）。成片在 `projects/深夜便利店_ep01/shots/s01_t1.mp4`（待审）。
  - 实测结论：定妆图必须用「静态 look + 定妆照包装词（纯色浅灰影棚背景、正面半身）」——look 里如果带“此刻狼狈 / 手指颤抖”这类情绪动作词，Flux.2 会把血渍、痉挛手画进定妆照；`SYSTEM_PROMPT` 已明令 look 只写静态长相衣着。
  - 已知画面瑕疵：便利店/办公室等场景里的招牌、包装、标签会被 Flux.2/H3 画出近似汉字的乱码（如牛奶瓶、货架招牌）；`SYSTEM_PROMPT` 已提示“背景货架或陈设略虚化、避开带文字特写”。审片看到就驳回重抽或改用更干净的场景描述。
  - 修复：中文项目名（如 `深夜便利店_ep01`）下 `/media/...` 之前 404（服务端没对 URL 路径做 percent-decode），已修；`#proj:<中文目录名>` 直达项目、`#proj:<目录名>/edit` 直达编辑器（hash 也会解码中文）。

## 3. 流水线怎么用（一集 = 一个 episode.json）

```
F:\videoMaker\projects\<项目>\episode.json     ← 唯一事实来源：角色 + 镜头表 + take/状态/耗时
python pipeline\episode.py projects\<项目>\episode.json status            # 看状态表
python pipeline\episode.py projects\<项目>\episode.json run               # 按顺序生成所有未完成镜头（自动抽帧 QC）
python pipeline\episode.py projects\<项目>\episode.json run --shot s03    # 只跑某镜
python pipeline\episode.py projects\<项目>\episode.json approve s03 --take 2 --note "…"
python pipeline\episode.py projects\<项目>\episode.json reject s03 --note "脸崩了"     # 下次 run 自动出新 take（seed+111）
python pipeline\episode.py projects\<项目>\episode.json assemble          # 全部 approved 后出成片 final/<项目>_final.mp4
python pipeline\episode.py projects\<项目>\episode.json assemble --allow-drafts   # 用最新 take 先粗剪预览
```

- `approve` 可以在下一镜 `run` 进行中执行：状态回写按镜头合并，不会互相覆盖。
- 每次 `run`：生成 `shots/<镜号>_t<n>.mp4`，自动抽 4 帧到 `frames/<镜号>_t<n>/`，写入 take（seed / 耗时 / 时间）；**不会覆盖旧 take**。
- `assemble`：只取每镜被 `approved` 的 take → 缩放/pad 1080×1920 → concat → ASS 硬字幕（微软雅黑 64px，底部安全区）→ loudnorm -14 LUFS → H.264 + AAC 48k + faststart，同时写出 `final/subtitles.ass`。

### 镜头数据（episode.json）

```jsonc
{
  "title": "剧名",
  "format": {"width": 768, "height": 1344, "fps": 24, "out_width": 1080, "out_height": 1920},
  "characters": [
    {"id": "c1", "name": "林晚", "look": "固定外观锁定词",
     "views": {"front": "assets/characters/c1_front.png"},   // 可加 side / full / back
     "voice_ref": ""}                                         // 可选：参考音 wav/mp3（Ref2VA 锁音色）
  ],
  "shots": [
    {"id": "s01", "mode": "B", "frames": 124, "seed": 42,
     "characters": ["c1"], "shot_size": "近景", "camera": "缓慢推近",
     "keyframe_prompt": "（模式 A 用：Flux.2 首帧描述）",
     "video_prompt": "画面+动作+台词（点名角色，中文引号写原句）+话音+环境音+配乐+运镜。画面干净，无字幕、无任何文字、无水印。",
     "subtitle": "字幕一行（≤14字自动不换行，超了按标点折行）",
     "status": "planned", "takes": []}
  ]
}
```

- **模式 A**：Flux.2 关键帧（自动带该镜出场角色的 `views` 做 ReferenceLatent 参考）→ H3 FL2V 首帧。构图/服装/场景精确可控。
- **模式 B**：H3 Ref2VA 直接参考角色图（+`voice_ref` 参考音）出演，不依赖关键帧。对手戏、大动作、音色统一。
- **模式 C**：自动取**上一镜已 approved take 的最后一帧**作为本镜首帧（要求上一镜先 approve），保证衔接。
- **写 prompt 的硬经验**：H3 偶尔会在画面底部烧出乱码字幕/水印 —— 所有 `video_prompt` 结尾都加一句“画面干净，无字幕、无任何文字、无水印。”；出现即 `reject` 重抽（pilot s03 第一次就踩到，加了这句后重抽干净）。

## 4. 目录规范

```
F:\videoMaker\
├─ pipeline\
│  ├─ comfy.py            底层 ComfyUI 客户端（flux2 / i2v / ref2v / frames / cleanup / status）
│  ├─ episode.py          单集流水线（status / run / qc / approve / reject / assemble）
│  ├─ bin\ffmpeg.exe      ffmpeg 9.0.2（本机自带，不依赖 PATH）
│  └─ cleanup_token.txt   清理服务令牌
└─ projects\<项目>\
   ├─ episode.json        角色 + 镜头 + take + 状态 + final 记录
   ├─ assets\characters\  角色圣经（多视图 + 可选参考音）
   ├─ keyframes\          关键帧（A 模式）/ 衔接帧（C 模式）
   ├─ shots\              <镜号>_t<n>.mp4
   ├─ frames\             <镜号>_t<n>/frame_*.png（QC 抽帧）
   └─ final\              <项目>_final.mp4 + subtitles.ass + cover.jpg
```

## 5. 服务器资产与模型（已核对）

| 模块 | 模型 | 用途 |
| :--- | :--- | :--- |
| 图像 | `flux2_dev_fp8mixed` + `mistral_3_small_flux2_fp8` + `Flux_2-Turbo-LoRA_comfyui` + `full_encoder_small_decoder` | 角色定妆、关键帧（支持 `--ref` 多参考图） |
| 视频+音频（首尾帧） | `minimax_h3_fl2va_pruned_int8_convrot` + `qwen3vl_32b_minimax_h3_nvfp4_awq` + `minimax_h3_video_vae_int8_convrot` + `minimax_h3_audio_vae_fp32` + `minimax_h3_fl2v_turbo_8step_v1.0` | 模式 A / C，8 步 Turbo，可选 SigmaShift(12/3) |
| 视频+音频（参考驱动） | `minimax_h3_ref2va_pruned_int8_convrot` + `minimax_h3_ref2v_turbo_4step_v0.1` | 模式 B，≤9 参考图 / ≤3 参考音频，4 步 Turbo |
| 2K 精修（待接） | `open_h3_regenerate_2k_lora` 等 | 768 草稿 → 2K 再生成，约 6.4 min/5s |

缺失（不阻塞）：本地 TTS / 声音克隆、换脸 / 口型修复、ControlNet、补帧。

## 6. 远端资产自动清理

ComfyUI 官方 API 不能删文件，同机清理服务 `http://192.168.92.13:8190`（`POST /delete`，Header `X-Cleanup-Token`，支持 `dry_run`，删文件同步清 history）。

- 令牌：环境变量 `COMFY_CLEANUP_TOKEN` 或 `pipeline/cleanup_token.txt`。
- 每次任务（flux2 关键帧 / i2v / ref2v / frames 抽帧）在「下载到本地 + 大小校验通过」之后自动调用：删除本次 output + 本次上传到 `input/pipeline/` 的素材。
- 下载/校验失败不清理；要保留远端加 `--keep-remote`（comfy.py 子命令）。
- 手动：`python pipeline\comfy.py cleanup --entry "pipeline/xxx.png:input" --dry-run`
- 验证：pilot 全部跑完后服务器 `/history` 只剩用户自己的旧记录 `96974e2e…`，无残留。

## 7. 底层命令示例（comfy.py）

```powershell
python F:\videoMaker\pipeline\comfy.py status
python F:\videoMaker\pipeline\comfy.py flux2 --prompt "…" --width 768 --height 1344 --seed 42 --out F:\…\char.png [--ref F:\…\c1_front.png]
python F:\videoMaker\pipeline\comfy.py i2v --prompt "…" --first-frame F:\…\kf.png --width 768 --height 1344 --frames 124 --seed 42 --out F:\…\shot.mp4 [--last-frame …]
python F:\videoMaker\pipeline\comfy.py ref2v --prompt "…" --ref-image F:\…\c1_front.png --width 768 --height 1344 --frames 124 --seed 42 --out F:\…\shot.mp4 [--ref-audio …] [--ref-image-size match|max]
python F:\videoMaker\pipeline\comfy.py frames --video F:\…\shot.mp4 --indices 0,40,80,120 --out-dir F:\…\frames
```

## 8. 已知限制

- 该 ComfyUI 实例只暴露 1 张 4090，全部串行；模型在 Flux↔H3 之间切换会各花约 2 分钟加载（所以 `episode.py run` 建议按镜头顺序一次跑完，避免反复切换）。
- H3 原生中文对白的音色/口型稳定性需逐镜听看片验收（pilot 抽帧口型在动、画面不崩；未做人工听审）。
- 字幕目前按整镜时长铺满（5.17s/镜）；需要精确对白起止时，后续可按字数估时或在剪辑阶段微调。
- 服务器 `image_flux2_文生图` 存盘工作流里文本编码器写的是 bf16 文件名（盘上是 fp8），`comfy.py` 不依赖它，直接用 fp8 名称。