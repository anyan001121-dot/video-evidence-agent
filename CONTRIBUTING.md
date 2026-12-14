# Contributing

先运行 README 中的离线演示，阅读 `docs/architecture.md`。提交变更时说明触发场景、修改后的行为和验证方式。修复任务恢复、预算、证据绑定时，需要覆盖对应故障或反例。

```bash
ruff check .
ruff format --check .
pytest -q
video-evidence demo
video-evidence evaluate
```

模型测试默认不访问付费服务。真实推理实验使用自己的密钥和授权素材，明确注明模型版本、样本数、成本与评测范围。不要在日志或仓库中包含完整私人 Prompt、视频、转录与密钥。
