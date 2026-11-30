<p align="center">
  <img src="./logo.png" width="128" alt="Ebbinghaus Cache Logo" />
</p>

# 艾宾浩斯缓存记忆 (`astrbot_plugin_ebbinghaus_cache`)

一个面向 **AstrBot** 的轻量级上下文管理与 **KV Prefix Cache（前缀缓存）** 优化插件。

把**艾宾浩斯遗忘曲线**与大模型前缀缓存特性结合：用「按逻辑自然天批量淡忘」替代传统「每轮滑掉 1 轮」的固定窗口，再配合历史 base64 图片降级，既让对话 AI 像真人一样自然淡忘几天前的琐碎闲聊，又让白天一整天的上下文前缀纹丝不动，显著提升缓存命中率、降低 token 费用。

---

## 为什么传统滑动窗口会打崩前缀缓存？

大模型（如 DeepSeek、Claude、Gemini、OpenAI 等）的 Prefix Cache 要求**请求前缀从第 1 个字符起完全一致**才能命中。

很多用户会设置 `max_turns: 200` + `trim_turns: 1` 来控制历史长度，结果达到 200 轮上限后：
- 你每多发 **1 句话**，系统就从对话历史**最开头丢弃 1 轮**；
- 历史开头**轮轮都在向前挪位**，导致后面整段几万～十几万 token 的历史前缀**次次失效**，缓存命中率可能从 50%+ 暴跌到 10%~15%！

同时，如果启用了生图/改图等工具，AstrBot 会把生成的 base64 图片（单张动辄一两百万字符）直接塞进历史上下文，导致单次请求体积和 token 费用飙升。

---

## 本插件怎么解决？

### 1. 艾宾浩斯按天批量淡忘（`enable_day_trim`）
- **贴合遗忘曲线拐点**：默认保留最近 **`3` 个自然天**（含当天，覆盖约 2~3 天完整对话原文；更早的重要事件交给独立长期记忆插件处理）。
- **凌晨睡眠切日（`day_cutoff_hour: 4`）**：默认凌晨 **4:00** 作为新一天分界，模拟人类睡眠整理记忆。熬夜聊到凌晨 1、2 点不会在零点突然截断缓存；睡醒后发第一句时，一次性把过期那天批量淡忘。
- **全天前缀稳定**：切日后那一整天内无论再聊多少句，本插件不再修改历史开头（直接 `no-op`），最大限度保住 Prefix Cache。
- **多日未聊防失忆保底（`min_keep_turns: 40`）**：就算隔了好多天没聊天，也会至少留住最近 N 轮对话，避免上下文变成空白。
- **安全边界对齐**：裁剪点严格对齐干净的用户发言起点，绝不切在工具回注图片消息或 `assistant(tool_calls)` 与 `tool` 结果之间。

### 2. 历史图片 base64 瘦身（`enable_image_trim`）
- 默认保留最近 **`1` 张**历史图片原图（可调或设为 `0`），将更早消息里的 `data:image/...` base64 替换为简短文字说明（默认 `[图片已存档: 路径]`，也可切换固定 `[图片]`）。
- 原图仍保存在本地磁盘，不影响后续改图工具引用，同时避免旧图长期滞留上下文白烧 token。

---

## 安装与推荐配置

1. 将本文件夹放入 AstrBot 的 `data/plugins/astrbot_plugin_ebbinghaus_cache/`，在 AstrBot WebUI 重启加载。
2. **必须开启时间戳注入**：在 AstrBot 配置 → `平台与消息 / AI 能力` 中确认开启 **「注入当前时间（`datetime_system_prompt: true`）」**（插件通过消息中的 `Current datetime: YYYY-MM-DD HH:MM` 识别逻辑日期；未开启时本插件自动安全跳过日期裁剪，不影响正常对话）。
3. **调高 AstrBot 内置轮数兜底**：在 AstrBot WebUI `配置文件 → AI → 高级 → 上下文管理策略` 中建议设置为：
   - `压缩前最多保留对话轮数 (max_turns)`：`300`（作为连续高强度对话的防爆费天花板）
   - `轮次超限时一次丢弃轮数 (trim_turns)`：`80`（即使偶发撞到天花板也按批丢弃，不要设为 `1`）

---

## 配置项说明（`_conf_schema.json`）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enable_day_trim` | `true` | 启用艾宾浩斯按天遗忘 |
| `keep_days` | `3` | 短期清晰记忆保留天数（按逻辑自然天计，范围 1~30） |
| `day_cutoff_hour` | `4` | 每日切日时刻（0~23，默认凌晨 4 点） |
| `min_keep_turns` | `40` | 最低保底保留轮数（0 表示不保底） |
| `enable_image_trim` | `true` | 启用历史图片 base64 瘦身 |
| `keep_recent_images` | `1` | 保留最近几张历史图片原图（0 表示旧图全降级） |
| `image_placeholder_mode` | `"path"` | `"path"` 为 `[图片已存档: 路径]`；`"fixed"` 为 `[图片]` |

---

## 如何确认已生效

重启 AstrBot 后，在 WebUI「数据与日志」中可以看到加载日志：

```text
[EbbinghausCache] loaded: day_trim=True keep_days=3 cutoff_hour=4 min_keep_turns=40 image_trim=True keep_recent_images=1 placeholder_mode=path
```

每天跨过设定的切日时刻并收到第一条新消息时，会看到一次淡忘日志：

```text
[EbbinghausCache] day_trim dropped=... remaining=... (keep_days=3, cutoff_hour=4)
```

当天后续对话中历史前缀不再被改动，日志保持静默，缓存命中率会稳定维持在高位。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
