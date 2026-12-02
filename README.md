<p align="center">
  <img src="./logo.png" width="128" alt="Ebbinghaus Cache Logo" />
</p>

# 艾宾浩斯缓存记忆 (`astrbot_plugin_ebbinghaus_cache`)

一个面向 **AstrBot** 的轻量级上下文管理与 **大模型前缀缓存（KV Prefix Cache）** 优化插件。

针对社区 [AstrBot #10847](https://github.com/AstrBotDevs/AstrBot/issues/10847) 提到的无状态滑动窗口频繁破坏 DeepSeek 等前缀缓存的痛点，本插件把**艾宾浩斯遗忘曲线**与大模型前缀缓存特性结合：用「按逻辑自然天凌晨批量淡忘」替代「每轮滑掉 1 轮」，再配合历史 base64 图片瘦身与启动配置体检，既让 AI 像真人一样自然淡忘几天前的琐碎闲聊，又让白天一整天的上下文前缀纹丝不动。

---

## 实测效果参考（DeepSeek 长对话场景）

在同一套 ~200 轮对话历史下（开启前 vs 启用本插件及推荐配置后的多日真实统计）：

| 对比方案 | 连续对话单轮命中率 | 日均命中率 | 单次等效原价输入（按缓存 1~2 折折算） |
|---|---:|---:|---:|
| 内置滑动窗口（`max_turns: 200`, `trim_turns: 1`） | 4% ~ 18% | **13% ~ 18%** | 约 **9.5 万** Token / 次 |
| 仅启用本插件（按 3 天凌晨切日 + 图片瘦身） | 80% ~ 99.8% | **51.4%** | 约 **6.5 万** Token / 次 |
| **本插件 + 推荐配置（`tool_schema_mode: full` 等）** | **86% ~ 99.6%** | **75%+** | **约 5.0 ~ 5.9 万** Token / 次（省近一半） |

> 相比不限制历史（单次 30 万+、等效原价约 15 万/次），综合费用可降低约 **60% ~ 67%**。

---

## 核心功能

### 1. 艾宾浩斯按天批量淡忘（`enable_day_trim`）
- **贴合遗忘曲线拐点**：默认保留最近 **`3` 个自然天**（含当天，覆盖约 2~3 天完整对话原文；更早的重要事件可交给独立长期记忆插件处理）。
- **凌晨睡眠切日（`day_cutoff_hour: 4`）**：默认凌晨 **4:00** 作为新一天分界，模拟人类睡眠巩固记忆。熬夜聊到凌晨 1、2 点不会在零点突然截断缓存；睡醒后发第一句时，一次性把过期那天批量淡忘。
- **全天前缀稳定**：切日后那一整天内无论再聊多少句，本插件不再修改历史开头（直接 `no-op`），最大限度保住 Prefix Cache。
- **多日未聊防失忆保底（`min_keep_turns: 40`）**：就算隔了几天没聊天，也会至少留住最近 N 轮对话，避免上下文变成空白。
- **自动对齐时区 & 保护系统消息**：自动读取 AstrBot 配置中的 `timezone`（兼容 Docker 默认 UTC 环境），裁剪时自动跳过开头的 `system` 消息，并严格对齐干净的用户发言起点，绝不切在工具回注图片或 `tool_calls` 中间。

### 2. 历史图片 base64 瘦身（`enable_image_trim`）
- 默认保留最近 **`1` 张**历史图片原图（可调或设为 `0`），将更早消息里的 `data:image/...` base64 替换为简短文字说明（默认 `[图片已存档: 路径]`，也可切换固定 `[图片]`），支持单条多图精确配对路径。
- 原图仍保存在本地磁盘，不影响后续改图工具引用，同时避免旧图长期滞留上下文白烧 token。

### 3. 配置免重启生效 & 启动自检提醒
- 在 AstrBot WebUI 修改插件配置并保存后，下一条消息立即生效，无需重启。
- 插件启动时只读检查主配置，若发现未开时间注入、`trim_turns=1` 或 `skills_like` 等常见毁缓存配置，会在日志中友好提醒（只提示、绝不擅自修改用户配置）。

---

## 安装方式

- **方式一（推荐）：在 AstrBot WebUI 直接安装**
  打开 AstrBot 面板 → **插件** → **安装插件**，粘贴仓库链接：
  ```text
  https://github.com/yzy1007/astrbot_plugin_ebbinghaus_cache
  ```
- **方式二：手动安装**
  下载本仓库放入 AstrBot 的 `data/plugins/astrbot_plugin_ebbinghaus_cache/`，在 WebUI 重启加载。

---

## 推荐配合配置 & 避坑指南

1. **开启时间戳注入**：在 AstrBot 配置 → `平台与消息 / AI 能力` 中确认开启 **「注入当前时间（`datetime_system_prompt: true`）」**（插件据此识别每轮对话的逻辑日期；未开启时本插件自动安全跳过日期裁剪）。
2. **调高内置轮数兜底**：在 AstrBot WebUI `配置文件 → AI → 高级 → 上下文管理策略` 中建议设置为：
   - `压缩前最多保留对话轮数 (max_turns)`：`300`（作为连续高强度对话的防爆费天花板）
   - `轮次超限时一次丢弃轮数 (trim_turns)`：`80`（即使偶发撞到天花板也按批丢弃，不要设为 `1`）
3. **长对话下工具调用模式建议设为 `full`**：
   - `skills_like`（两阶段）在长对话 + 有前缀缓存时，每次调工具第二步都会更换工具 Schema 导致整段历史缓存失效，往往“省了小钱、亏了大钱”；切为 `full` 既更快又更省钱。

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

## 常见问题（FAQ）

- **Q：把几天前的原话划掉，AI 会不会彻底失忆？**
  A：不会。短期窗口负责保留最近 2~3 天的一字不差原话与语气；更早的重要事件、约定与偏好建议交给长期记忆插件或知识库负责，两者分工协作反而最像真人记忆。
- **Q：我没有装生图插件，能单独用按天遗忘吗？**
  A：完全可以。两个功能互相独立，可以在插件配置里分别开关。
- **Q：我是用 Docker 部署的，容器时间是 UTC，凌晨 4 点会不会算错？**
  A：不会。插件会优先读取 AstrBot 主配置里的 `timezone`（如 `Asia/Shanghai`），与 AstrBot 注入时间戳保持同一时区。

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
