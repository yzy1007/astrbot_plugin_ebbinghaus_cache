# 更新日志 (Changelog)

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
