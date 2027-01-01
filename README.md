<p align="center">
  <img src="./logo.png" width="128" alt="Ebbinghaus Cache Logo" />
</p>

# 艾宾浩斯缓存记忆 (`astrbot_plugin_ebbinghaus_cache`)

一个面向 **AstrBot** 的轻量级上下文管理与 **大模型前缀缓存（Prompt Caching）** 优化插件。

针对社区 [AstrBot #10847](https://github.com/AstrBotDevs/AstrBot/issues/10847) 提到的滑动窗口频繁破坏 DeepSeek 等前缀缓存的痛点，本插件把**艾宾浩斯遗忘曲线**与大模型前缀缓存特性结合：用「**按自然天凌晨批量淡忘**」把历史改写压缩到每天最多一次、且集中在没人聊天的凌晨，再配合「**清理历史思考草稿 + 语义精简超长工具回执 + 历史图片 base64 瘦身**」把对话历史里 60%–90% 的“隐形废料”干掉——**既让 AI 完整记住最近 2–3 天的真实聊天原话，又能把每天的 token 账单砍下一大截！**

---

## 为什么长对话那么烧 Token？

真实长对话（约 3 天、500+ 条消息）里，真正浪费钱的往往是两件事：

1. **前缀缓存被滑动窗口打碎**：开启 `max_turns: 200` + `trim_turns: 1` 后，一满上限每多发 1 句就从开头删 1 轮，历史开头轮轮变样，前缀缓存命中率直接从 80%+ 暴跌到 10%–15%。
2. **历史里 80%–90% 都是“没人看的隐形废料”**：
   - **旧轮次的思考草稿（`think` / `reasoning_content`）**：很多推理模型（如 DeepSeek）的官方接口文档明确建议历史轮次不必回传思考过程，但默认会被原封不动存进历史、反复重读 3 天，轻松占掉历史字数的 **30%+**；
   - **旧工具返回的超大 JSON 回执（`role: "tool"`）**：生图、查记忆、手机操作等工具动辄返回几千字技术回执，早用完了却还霸占 **30%+** 历史字数；
   - **历史 base64 图片**：单张生图动辄 150–200 万字符，留在历史里会导致请求体积与视觉 token 飙升。

---

## 实测效果参考（DeepSeek 长对话场景）

在连续多日真实长对话中（约 200 轮上下文、含工具调用与生图）：

| 对比阶段 | 连续对话单轮命中率 | 日均命中率 | 单次输入体量 / 等效原价估算 |
|---|---:|---:|---|
| 原始不截断（单次 30 万+） | 偶发 94% | 约 50% | 单次 约 32 万（约 **15 万** 等效原价/次） |
| 内置滑窗（`max_turns: 200`, `trim_turns: 1`） | 4%–18% | **13%–18%** | 单次 约 11 万（约 **9.5 万** 等效原价/次） |
| **本插件按 3 天凌晨切日 + 推荐配置 `full`** | **86%–99.6%** | **75%+** | 单次 约 12 万（约 **5.0–5.9 万** 等效原价/次） |
| **v0.3.0 再开启思考草稿 + 工具回执瘦身** | **86%–99.6%** | **75%+** | 历史隐形废料再砍 **约 60%+**，单次降至 **约 8 万** 级别 |

> **v0.3.1 缓存稳定性修复**：最终回复的未加密思考草稿在 `on_agent_done` 中、写回历史前清空；其余旧思考与工具回执默认只在跨逻辑日时集中清理，白天不再反复改写旧历史。任何删除旧内容的操作都会使对应前缀失效，因此不再承诺“完全不破坏缓存”；按天淡忘后的第一次重算属于预期行为。

> **v0.3.3 语义与边界修复**：工具回执从“前 300 字壳截断”升级为**语义压缩**（保留 `state`/`effect`/`status_summary`/`prompt_text` 等关键字段，严格不超过字符预算）；跨日轮起点与保底轮数改为按真实带时间戳用户轮计；所有裁剪跳过 `_no_save` 保护区；`enable_think_trim` 与 `trim_only_on_day_change` 解耦（关闭跨日清理时，最终回复的思考仍在落库前清空）；历史缺时间时每会话每日提示一次并安全跳过按日裁剪。

---

## 核心能力（均可独立开关）

### 1. 艾宾浩斯按天批量淡忘（`enable_day_trim`）
- **贴合遗忘曲线拐点**：默认保留最近 **`3` 个自然天**（含当天，覆盖约 2–3 天完整对话原文；更早的重要记忆交给独立长期记忆插件处理）。
- **凌晨睡眠切日（`day_cutoff_hour: 4`）**：默认凌晨 **4:00** 作为新一天分界，模拟睡眠巩固记忆。熬夜聊到凌晨 1、2 点不会在零点断缓存；睡醒发第一句时一次性淡忘最老那天，**按天删除本身不在同一天反复改写前缀**（图片按保留窗口降级、system/工具定义变化等其他因素仍可能改变前缀）。
- **久未聊天防失忆保底（`min_keep_turns: 40`）**：哪怕隔了几天没聊，也会至少保留最近 N 个**真实用户轮次**；轮数按带 `Current datetime` 的普通用户发言计数，`_turn_continuation` 续写、工具回注图片、`Stop output.` / `[SYSTEM NOTICE` 提示都不算一轮。设为 0 则不保底。
- **切点安全**：跨日切点只落在真实用户轮起点上；若切点前一条仍是 `tool`（异常工具组中间）则放弃本次裁剪，绝不留下孤儿 `tool` 消息或悬空 `tool_calls`。
- **自动对齐时区 & 保护系统消息/人格预设**：自动读取 AstrBot 配置中的 `timezone`（兼容 Docker 默认 UTC 环境），裁剪时自动跳过开头连续的 `system` 消息以及 AstrBot 注入的 `_no_save` 人格预设对话（`begin_dialogs`）。

### 2. 历史思考草稿瘦身（`enable_think_trim`）
- **落库前清最终思考**：`on_agent_done` 只清理刚结束的最终 assistant 回复的未加密思考，不扫描旧历史；该行为只受 `enable_think_trim` 控制，**不再**被 `trim_only_on_day_change` 连坐。若末尾不是最终 assistant（如报错/中止/接续 user），不会误清更早的已发送 assistant。
- **跨日清旧思考**：其余旧轮次的思考只在跨逻辑日时集中清理（`trim_only_on_day_change=true`，每会话每逻辑日最多一次）；关闭跨日模式后每轮请求都会扫描全部历史。
- **只保留真正说出口的话，保留空字段兼容推理模型**：清空为 `think: ""` / `reasoning_content: ""`（满足 DeepSeek V4 / MiMo 等要求历史保留 `reasoning_content` 键的接口规范，不报 400）；若检测到加密思维签名（`encrypted` 非空，如部分 Claude / Gemini 场景）则自动跳过。`_no_save` 消息与 content 中 `_no_save` 为 True 的 part 一律跳过。
- **原文可追溯**：开启裁剪前归档后，清空前的原始思考会写入归档；归档失败则跳过本次思考裁剪（fail-closed）。

### 3. 历史超长工具回执语义精简（`enable_tool_trim`）
- 默认只在跨逻辑日时，把此前超过字符预算的 `role: "tool"` 原始返回压缩为**语义摘要**；当天内不反复修改旧回执。
- **保留“成败与下一步”**：白名单保留 `state`/`status`/`effect`/`ok`/`success`/`code`/`reason`/`error`/`detail`/`message`/`status_summary`/`next_step`/`action`/`result`/`summary`/`prompt_text`/`text`/`audio_state`/`audio_transcript`/`path`/`package`/`step`/`done`/`finished` 等字段，剔除 `elements`/`nodes`/`ui_tree`/`tree`/`raw`/`_images`/`payload` 等大噪声；`prompt_text` 行级优先保留“可点”节点。
- **按工具分档预算**：`phone_step`（或 `phone.step`）**800** 字符；`image_edit` / `image_generate` **400** 字符；`watch_video` / `bili` 等长文本 **800** 字符；其余工具使用 `max_tool_result_chars`（默认 **600**，范围 100–4000）。预算严格生效，输出不超过预算。
- **JSON 与纯文本都安全**：合法 JSON / 围栏 JSON / 内嵌 JSON 的输出仍是合法紧凑 JSON（附 `_trimmed_by` / `_orig_chars`）；非 JSON 保留关键行与头 180 / 尾 120 字符，且不会切在 Unicode 转义序列中间。已带压缩标记的回执幂等跳过，不会二次膨胀。
- **多模态安全**：`content` 为 list 时只压缩 `type=="text"` 的 part，图片等其它 part 原样保留；`_no_save` 消息与 part 一律跳过。工具名通过 `tool_call_id` 反查前面最近 assistant 的 `tool_calls` 获得，`tool_calls` 参数本身不压缩。

### 4. 历史图片 base64 瘦身（`enable_image_trim`）
- 默认保留最近 **`1` 张**历史图片原图（可调或设为 `0`），把更早消息里的 `data:image/...` base64 降级为简短文字占位（支持 `[图片已存档: 路径]` 或固定 `[图片]`，支持单条多图逐张配对路径）；`_no_save` 保护区与 part 不改动。
- 注意：降级后的占位不再包含 base64，有效历史里的原图需要靠**裁剪前归档**（`archive_images=true`）或工具图片目录保留。

### 5. 配置免重启生效 & 自检提醒
- WebUI 修改配置并保存后，下一条消息立即生效，无需重启。
- 插件启动时只读体检 AstrBot 主配置，若发现未开时间注入、`trim_turns=1` 或 `skills_like` 等常见毁缓存设置，会在日志中友好提醒（只提示，绝不修改你的配置）。
- 运行期若历史里有用户消息却解析不到任何 `Current datetime`（例如平台未注入时间），按日裁剪与跨日思考/工具清理会安全跳过，并且**每个会话每个逻辑日最多打印一次** warning 提醒检查 `datetime_system_prompt`，不会刷屏、不会误删无时间内容。

### 6. 裁剪前归档（`enable_trim_archive`，默认关闭）
- 开启后，在按天删除、图片降级、思考清空、工具回执精简之前，先把原始消息追加写入 `<archive_dir>/<逻辑日>.jsonl`（只增不减），每行包含 `schema`、`archived_at`、`logical_date`、`reason`、`scope`、`sha256`、`message`、`images`；同一逻辑日同一消息 sha256 只写一次。
- 归档消息中的 base64 图片在 `archive_images=true` 时会解码保存为 `images/<sha256>.<ext>`，并把归档内的 URL 替换为相对路径；关闭时不解码，仅记为 `[image not archived]`。`archive_keep_days` 默认 `0`（永久保留）。
- **fail-closed**：创建目录、写图片或写 JSONL 任一步失败都会跳过该类裁剪并记录 warning，绝不“归档失败还照删”；不会修改被裁剪消息的内容（除裁剪本身原有的修改）。各类裁剪独立兜底：例如按天删除成功但工具回执归档失败时，当天回执保持原样并在下一请求重试。

---

## 安装方式

- **方式一（推荐）：AstrBot 插件市场 / 粘贴链接安装**
  打开 AstrBot 面板 → **插件** → 在插件市场搜索 **「艾宾浩斯缓存记忆」**，或点击 **安装插件** 粘贴仓库链接：
  ```text
  https://github.com/yzy1007/astrbot_plugin_ebbinghaus_cache
  ```
- **方式二：手动安装**
  下载本仓库放入 AstrBot 的 `data/plugins/astrbot_plugin_ebbinghaus_cache/`，重启加载即可。

---

## 推荐配合配置 & 避坑指南

1. **开启时间戳注入**：在 AstrBot 配置中确认开启 **「注入当前时间（`datetime_system_prompt: true`）」**（插件据此识别每轮对话的逻辑日期；未开启时自动安全跳过按天裁剪并打印一次提示）。
2. **调高内置轮数兜底**：在 AstrBot WebUI `配置文件 → AI → 高级 → 上下文管理策略` 中建议设置为：
   - `压缩前最多保留对话轮数 (max_turns)`：`300`（作为连续高强度对话的防爆费天花板）
   - `轮次超限时一次丢弃轮数 (trim_turns)`：`80`（即使偶发撞上限也按批丢弃，不要设为 `1`）
3. **长对话下工具调用模式建议设为 `full`**：
   - `skills_like`（两阶段）在长对话 + 有缓存计费时，每次调工具第二步都会更换工具表导致整段历史缓存失效，反而“省小钱亏大钱”；切为 `full` 更快更省钱。
4. **顺手关掉长期不用的大型工具插件**：
   - 挂在模型上的每一个工具描述每次都会计入输入 token；平时不用的游戏/外接工具暂时禁用，往往还能再额外省下 5,000–10,000 token/次。

---

## 配置项说明（`_conf_schema.json`）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enable_day_trim` | `true` | 启用艾宾浩斯按天遗忘 |
| `keep_days` | `3` | 短期清晰记忆保留天数（按逻辑自然天计，范围 1–30） |
| `day_cutoff_hour` | `4` | 每日切日时刻（0–23，默认凌晨 4 点） |
| `min_keep_turns` | `40` | 最低保底保留轮数（按真实带时间戳用户轮计，0 表示不保底，范围 0–500） |
| `enable_image_trim` | `true` | 启用历史图片 base64 瘦身 |
| `keep_recent_images` | `1` | 保留最近几张历史图片原图（0 表示旧图全降级，范围 0–20） |
| `image_placeholder_mode` | `"path"` | `"path"` 为 `[图片已存档: 路径]`；`"fixed"` 为 `[图片]` |
| `enable_think_trim` | `true` | 最终思考落库前清理 + 跨日清旧思考（归档保留原文；跳过加密签名与 `_no_save`） |
| `enable_tool_trim` | `true` | 跨日语义精简超长工具回执（保留关键状态字段，严格不超过预算） |
| `trim_only_on_day_change` | `true` | 旧思考与工具回执只在跨日时集中清理；最终思考清理不受此项影响；关闭后每轮全量扫描（不推荐） |
| `max_tool_result_chars` | `600` | 未列名工具的历史回执字符上限（100–4000）；手机 800 / 生图 400 / 长文本 800 固定分档 |
| `enable_trim_archive` | `false` | 启用裁剪前归档（只增不减、fail-closed；默认关闭） |
| `archive_dir` | `""` | 归档目录；留空自动使用插件数据目录下的 `archive` |
| `archive_images` | `true` | 归档时解码保存 base64 图片到 `images/` |
| `archive_keep_days` | `0` | 归档保留天数；`0` 永久保留（0–3650） |

---

## 常见问题（FAQ）

- **Q：把几天前的原话划掉，AI 会不会彻底失忆？**
  A：不会。短期窗口保留最近 2–3 天一字不差的原话与语气；更早的重要事件、约定与偏好交给长期记忆插件或知识库负责，两者分工协作反而最像真人记忆。
- **Q：清掉旧思考草稿和旧工具回执，会影响 AI 记住刚才聊了什么吗？**
  A：不会。AI 真正说出口的每一句话、你发的每一句话都原封不动保留着；被清掉的只是几天前的内心打草稿过程。旧工具回执也不再是“只剩前 300 字空壳”，而是保留 `state`/`effect`/`status_summary`/`reason`/`prompt_text` 等关键状态的语义摘要，模型仍能判断操作成败与下一步。
- **Q：为什么总 token 降了，单次缓存命中率反而可能下降？**
  A：命中率是比例，分母变小后，即使未缓存 token 的绝对量没变，百分比也会下降。评估费用请看：**等效原价 token = 未缓存 token + 缓存命中 token × 缓存价格比例**。供应端缓存到期、system/工具定义变化也会降低命中，不能全部归因于历史瘦身。
- **Q：按天淡忘后的第一次调用命中率为 0%，是不是故障？**
  A：不一定。删除旧原话后，这部分前缀不可能继续命中；它属于每天一次的计划内重算。应观察全天平均命中率和等效原价 token，而不是单次峰值。
- **Q：隔了一两个小时再聊，第一条总是 0% 命中，是插件失效了吗？**
  A：不是。供应端的前缀缓存有存活时间（百炼 / DeepSeek 约 1 小时），超时后缓存自动过期，下一次请求必然从零重算，这发生在任何插件介入之前，与历史是否被裁剪无关。典型表现是「0% 之后紧接着一条立刻回到 78%」——说明前缀本身完好，只是缓存过期了。实测分桶数据：停顿超过 60 分钟的调用平均命中仅 1.4%，停顿 10 分钟以内的平均命中约 60%。**这是作息决定的，不是配置能修的**；如需降低这部分开销，只能缩短两次对话的间隔。
- **Q：怎么判断命中率低是插件的锅，还是别的原因？**
  A：按顺序排除三类原因：① 停顿过久导致缓存过期（看前后两条的命中率是否「0% → 立刻恢复」）；② `system` 指令或工具定义发生变化（它们位于请求最开头，一变则整条前缀作废，插件无法干预）；③ 按天淡忘产生的计划内重算（每天至多一次）。排除后剩下的才是历史瘦身本身的影响。
- **Q：日志里出现 `no parseable Current datetime in history`，怎么办？**
  A：说明该会话历史里没有任何 `Current datetime` 时间戳，按日淡忘与跨日思考/工具清理会安全跳过（不会误删无时间内容）。请检查 AstrBot 的「注入当前时间（`datetime_system_prompt`）」是否开启，或该平台是否正常注入时间；同一种会话同一逻辑日只会提示一次。
- **Q：开启思考裁剪（`enable_think_trim`）但关闭跨日清理（`trim_only_on_day_change=false`）时，最终回复的思考还会清吗？**
  A：会。最终回复的思考在落库前清空只受 `enable_think_trim` 控制；`trim_only_on_day_change` 只决定旧轮次的思考与工具回执是否等待跨日集中处理。关闭跨日清理后每轮请求都会扫描全部历史，AstrBot 4.30.5 会把插件修改持久化，可能逐轮改写已缓存前缀，因此不推荐。

- **Q：我是用 Docker 部署的，容器时间是 UTC，凌晨 4 点会不会算错？**
  A：不会。插件会优先读取 AstrBot 主配置里的 `timezone`（如 `Asia/Shanghai`），与 AstrBot 注入时间戳保持同一时区。

---

## 如何确认已生效

重启 AstrBot 后，在 WebUI「数据与日志」中可以看到加载日志：

```text
[EbbinghausCache] loaded v0.3.3: day_trim=True keep_days=3 cutoff_hour=4 min_keep_turns=40 image_trim=True keep_recent_images=1 placeholder_mode=path think_trim=True tool_trim=True day_scoped_trim=True max_tool_chars=600 trim_archive=False archive_dir= archive_images=True archive_keep_days=0
```

触发按天淡忘或瘦身时，也会输出清晰的统计日志（如 `day_trim` / `think_trim` / `tool_trim` / `image_trim` / `final_think_trim`）。`final_think_trim` 只处理刚完成的最终回复，不扫描旧历史。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
