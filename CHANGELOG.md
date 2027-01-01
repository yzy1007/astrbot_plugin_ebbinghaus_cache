# 更新日志 (Changelog)

## v0.3.3 (2027-01-01)
- **工具回执语义压缩**：替换旧的「前 300 字预览壳」`_compact_tool_text`。新 `smart_compact_tool_text` 对合法 JSON / 围栏 JSON / 内嵌 JSON 输出合法紧凑 JSON，白名单保留 `state/status/effect/ok/success/code/reason/error/detail/message/status_summary/next_step/action/result/summary/prompt_text/text/audio_state/audio_transcript/path/package/step/done/finished` 等关键字段，剔除 `elements/nodes/ui_tree/tree/raw/_images/payload` 等大噪声（`prompt_text` 行级优先保留“可点”节点），附 `_trimmed_by` / `_orig_chars`；非 JSON 保留关键行 + 头 180 / 尾 120 字符，且不切在 Unicode 转义序列中间；输出严格不超过字符预算、幂等
- **按工具分档预算**：`phone_step`（或 `phone.step`）800 字符，`image_edit` / `image_generate` 400 字符，`watch_video` / `bili` 等长文本 800 字符，其余工具使用 `max_tool_result_chars`（默认值 300 → **600**，范围 100~4000）；在 `trim_old_tool_results` 中通过 `tool_call_id` 反查前面最近 assistant 的 `tool_calls` 取工具名，工具名也可来自 tool 消息自带的 `name`
- **多模态工具回执**：`content` 为 str 或 list 时只压 `type=="text"` 的 part，图片等其它 part 原样保留；支持对象形态 tool 消息
- **轮起点谓词拆分（修复恒 True bug）**：新增 `_is_real_user_turn_start`（role=user、非 `_no_save`、非 `_turn_continuation`、文本不以 `[Image from tool ` / `Stop output.` / `[SYSTEM NOTICE` 开头、且带可解析 `Current datetime`），用于跨日切点、`trim_contexts_by_ebbinghaus_days` 切分与 `min_keep_turns` 轮计数；`is_clean_user_turn_start` 保留为 `previous_days_contexts` 的保守日边界（无时间普通用户仍算边界，不猜测日期）
- **`previous_days_contexts` 边界修正**：从最后一个旧逻辑日真实用户轮之后，找第一条保守用户轮起点作为边界；昨日尾部的 `_turn_continuation` 续写、`Stop output.` / `[SYSTEM NOTICE` 与 tool 回执全部纳入，今天一次压干净；边界若落在 `role=="tool"` 上则顺延到该 tool 组结束
- **`min_keep_turns` 按真实用户轮保底**：不再用「消息条数 ×2」估算；切点只落在真实用户轮起点上；若切点前一条是 `role=="tool"`（异常工具组中间）则放弃本次裁剪，保证零孤儿 tool 消息
- **所有 trim 统一跳过 `_no_save`**：`trim_old_thinking`、`trim_old_tool_results`、`trim_base64_images` 跳过 `_no_save` 消息（dict/对象）以及 content 中 `_no_save` 为 True 的 part，与 `TrimArchive` 保护区一致
- **`enable_think_trim` 与 `trim_only_on_day_change` 解耦**：`on_agent_done` 只检查 `enable_think_trim`，关闭跨日清理时仍清最终回复的未加密思考（归档 reason 仍为 `final_think`，归档失败 fail-closed）；保持 `think: ""` blank 模式与加密签名跳过；末尾不是最终 assistant 时不会误清更早的已发送 assistant
- **缺时间限频告警**：历史里存在用户消息却解析不到 `Current datetime`（或 `previous_days_contexts` 返回 None）时，每会话每逻辑日最多打印一次 WARN 提示检查 `datetime_system_prompt`；不裁剪、不置 guard（fail-safe），`_no_save` 预设-only 历史与关闭全部裁剪时不告警
- **跨日 guard 签名**加入预算规则版本常量 `_TOOL_BUDGET_RULES_VERSION`，预算规则升级后同一逻辑日也能重新裁剪
- `_conf_schema.json`：`max_tool_result_chars` 默认 600，补充各 int 项的 min/max 与语义压缩/think 保护/最终思考解耦文案；`metadata.yaml` 版本 0.3.3 与描述同步；`README.md` 更新语义压缩、think 保护、3 天保留与归档说明
- 测试：由 38 个扩充到 58 个；更新 test_15（语义字段 `_orig_chars`/`effect` 断言）、test_19（翻转解耦断言：`trim_only_on_day_change=false` 时 `on_agent_done` 仍清最终 think）、test_37（默认 600）；新增 test_40~59 覆盖语义压缩/分档预算/`_no_save`/真实轮起点与边界/`min_keep_turns`/缺时间告警/解耦与归档失败/部分归档失败/schema 一致/持久化模拟/guard 版本

## v0.3.2 (2026-12-22)
- 修复按天裁剪误删人格预设对话（`begin_dialogs`）的问题：AstrBot 4.30.5 注入在上下文开头的 `_no_save` 预设消息（如通过 `personas.begin_dialogs` 注入的多条人格预设对话）原先会被当成旧历史删除、下一轮又被重新注入，导致连续两轮前缀变化；现在开头连续的 `role=="system"` 或 `_no_save is True` 消息统一进入保护区，`first_non_system` 与保底轮数回退都不会切进保护区
- 新增可选的**裁剪前归档**（`enable_trim_archive`，默认关闭）：在按天删除、图片降级、思考清空、工具回执精简之前，先把原始消息追加写入本地 JSONL（只增不减）；被归档消息中的 base64 图片可按 `archive_images` 解码保存到 `images/` 并把归档内 URL 替换为相对路径；`archive_keep_days` 默认 0 永久保留；同一逻辑日同一消息 sha256 去重
- 归档采用 fail-closed：创建目录、写图片、写 JSONL 任一步失败都会抛出 `ArchiveError` 并跳过该类裁剪，绝不“归档失败还照删”；hook 层每类裁剪独立兜底，互不影响，也不影响本轮请求
- 支持 `archive_dir` 自定义归档目录；留空时优先使用 AstrBot 插件数据目录的 `archive` 子目录，不可用时回退到 `data/plugin_data/astrbot_plugin_ebbinghaus_cache/archive`
- 说明：关闭思考裁剪（`enable_think_trim=false`）由配置文件决定，本版本未修改任何既有默认值（`keep_days`/`day_cutoff_hour`/`min_keep_turns`/`enable_tool_trim`/`enable_image_trim` 等保持 0.3.1 行为）；历史图片占位路径正则未在本次范围内

## v0.3.1 (2026-12-03)
- 修复 0.3.0 每轮扫描并改写旧历史可能削弱前缀缓存的问题：新增 `trim_only_on_day_change`（默认开启），旧思考草稿与工具回执只在跨逻辑日时集中清理，白天不再反复修改旧内容
- 最终回复的未加密思考草稿改在公开的 `on_agent_done` 钩子中、写回历史前清空；这部分内容尚未进入后续请求，不必等跨日再删。异常/报错完成路径不处理旧 assistant，可见 reasoning 不变
- 跨日清理按会话与逻辑日做每日门控；覆盖“当前 prompt 尚未进 contexts”的首次请求。无时间戳或日期不明的消息保守跳过，不猜测为旧历史
- 修正单条多图场景下 `keep_recent_images` 的计数：按实际图片张数而不是含图消息数保留；带时间戳的工具图片不再被当成干净用户轮次边界
- 旧版 AstrBot 若没有 `on_agent_done` 过滤器则自动降级为跨日清理，不因钩子缺失而加载失败
- 保留 3 天原话、按天淡忘和历史图片瘦身的原有行为；关闭新开关可恢复 0.3.0 的每轮全量清理
- 文档改用“等效原价 Token”评估费用，避免把总 token 下降或单次命中率下降误读成真实省钱/涨价

## v0.3.0 (2026-12-03)
- 新增 **历史思考草稿瘦身（`enable_think_trim`）**：自动清空已结束旧轮次的思考过程（`think` / `reasoning_content`），保留空字段兼容 DeepSeek / MiMo 等推理模型，并自动跳过加密思维签名，不破坏前缀缓存
- 新增 **历史超长工具回执精简（`enable_tool_trim`、`max_tool_result_chars`）**：自动把已结束旧轮次中超过上限（默认 300 字）的 `tool` 原始返回压成简短摘要，合法 JSON 回执保持合法 JSON 格式
- 升级 `README.md`，补充历史构成分析、多日实测对比数据与工具精简省费建议

## v0.2.1 (2026-12-02)
- 优化文档与插件简介措辞，补充多日连续运行后的真实缓存命中率对比数据（日均命中率 75%+，单轮 86%–99.6%）
- 完善 `metadata.yaml` 说明与版本号对齐，便于通过 AstrBot 插件市场自动接收更新

## v0.2.0 (2026-12-01)
- 新增启动时只读体检 AstrBot 主配置，自动在日志中提醒未开时间注入、`trim_turns=1` 或 `skills_like` 等常见毁缓存设置
- 兼容 Docker 等容器环境：自动读取 AstrBot 配置的 `timezone` 对齐凌晨切日时刻
- 裁剪时自动保护开头的 `system` 消息，避免与其他插件冲突
- 优化单条消息含多张图片时的路径逐张配对逻辑
- 插件配置支持在 WebUI 保存后即时生效，无需重启
- 补全 `README.md` 安装指南、避坑说明与 FAQ，并新增插件图标 `logo.png`

## v0.1.0 (2026-11-30)
- 首个版本发布：实现艾宾浩斯按逻辑自然天（默认 3 天、凌晨 4 点切日、40 轮保底）批量淡忘旧对话
- 内置历史图片 base64 瘦身功能，保留最近 N 张原图并将旧图降级为轻量文字占位
