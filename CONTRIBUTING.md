# 贡献指南

- 功能建议和普通问题请用 GitHub Issues；说明你想解决什么，或给出能重现问题的最短步骤。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。
- 改动请从独立分支发 Pull Request。说明行为变化、测试结果，以及是否改变 API 调用次数、OAuth 权限或数据迁移行为。
- 测试请使用虚构帖子和模拟 API 响应。不要提交 `.env`、密钥、Cookie、真实收藏、日志原件、备份或数据库。

在独立 Python 虚拟环境中运行：

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
docker compose config --quiet
```
