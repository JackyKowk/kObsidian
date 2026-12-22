# 贡献指南

感谢你对 kObsidian 的兴趣！以下是参与贡献的约定。

## 提交 Issue

- **缺陷反馈**：使用 Issue 模板填写环境、复现步骤、预期与实际结果、相关日志（脱敏后）。
- **功能建议**：说明使用场景、目标用户、期望行为与替代方案。
- 提交前请先搜索已有 Issue，避免重复。

## 开发流程

1. Fork 本仓库并克隆到本地。
2. 创建特性分支：`git checkout -b feat/your-idea`。
3. 安装依赖：

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

4. 编写代码与对应测试。
5. 跑通单元测试：

   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
   ```

6. 提交并推送分支，发起 Pull Request，说明改动动机、实现要点与测试情况。

## 代码约定

- Python 代码遵循 PEP 8；公开函数/模块保留中文 docstring。
- 不提交任何本地私密信息：真实路径、口令、API Key、内部地址、个人数据。
  配置样例只写进 `config.example.yaml`，本地 `config.yaml` 与 `data/` 已被忽略。
- 新增外部调用、新权限点、新写入路径时，同步更新 `docs/` 下对应文档。
- 不引入未在 `requirements.txt` 中声明的运行时依赖。

## 提交信息

建议使用约定式前缀：

- `feat:` 新功能
- `fix:` 缺陷修复
- `docs:` 文档变更
- `refactor:` 重构
- `test:` 测试补充
- `chore:` 构建/杂项

## 行为准则

参与本项目即同意遵守 [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md)。
