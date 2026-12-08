# 源码与接口审查记录

检查日期：2026-12-05。

Shelved: https://github.com/ashot/shelved
固定检查提交：6476de37c94589a8ab869b36c5a3cda0d31c93ce
许可证：MIT，Copyright (c) 2026 Ashot Petrosian；原文完整保存在 SHELVED-LICENSE.txt。

检查了 src/x/parse.ts、src/types.ts、src/db.ts、src/sync.ts 和 README。参考其长文本优先、实体链接展开、引用原文独立存储、原始响应保留、幂等 upsert、FTS5 与任务状态设计。Python 实现独立编写，没有直接复制其私有接口客户端、Cookie 读取或查询 ID 发现代码。为保留来源及潜在派生部分的许可要求，附带完整 MIT 许可。

Shelved 使用 X 私有 GraphQL 和会话 Cookie。本项目没有采用该路径。其增量遇到重复页提前结束的思路不适用于我们保守保留全部可见收藏的策略；本项目收藏全分页去重，转发使用官方 since_id。不会根据不完整采集推断上游删除。

官方接口参考：

- https://docs.x.com/x-api/users/get-bookmarks ：OAuth 用户授权、bookmark.read / tweet.read / users.read、数字用户 ID、pagination_token。
- https://docs.x.com/x-api/users/get-posts ：/2/users/{id}/tweets、since_id、pagination_token。
- https://docs.x.com/x-api/posts/bookmarks/introduction
- https://api-docs.deepseek.com/guides/json_mode/ ：chat/completions、JSON 输出与非空内容检查。
- https://docs.bigmodel.cn/api-reference/模型-api/对话补全 ：Bearer 认证、chat/completions、多模态消息。

本次获取的 X 文档使用 post.fields / referenced_posts / note_post 字段；为旧 API 部署保留 X_FIELD_DIALECT=tweets 显式配置，不自动尝试另一接口。两个返回字段版本都可离线导入。当前账号真实接口字段、套餐和模型名称必须通过用户授权后的调用确认。
