# AgyCircuit

[English](README.en.md) · [升级指南](docs/GUIDE.md#从旧版本升级)

**把一个任务排成看得见的多 Agent 工作流。**

AgyCircuit 是 Antigravity 桌面 App 的可视化编排插件。把分工和依赖放在同一张看板上，跟踪执行与验收，最后在发起任务的会话里收报告。

[安装](#安装) · [跑第一个流程](#跑第一个流程) · [完整使用指南](docs/GUIDE.md)

![AgyCircuit 看板：从发起会话到执行与验收](docs/images/workflow.png)

*AgyCircuit 看板的实际界面，图中任务、耗时和报告回传状态均为示例。*

## 安装

**前置条件：** Windows、Antigravity 桌面 App、`agy` 命令和 Python 3.10+。使用 WSL 执行槽位前，先装好 **WSL 2 和 Ubuntu**。在 Windows PowerShell 运行 `wsl -l -v`，确认 Ubuntu 的 `VERSION` 是 `2`；没装可按[安装指南](docs/GUIDE.md)配置。

在 Windows PowerShell 运行：

```powershell
agy plugin install https://github.com/drink-water1/AgyCircuit
```

回到 **Antigravity → Customizations → Installed**，确认 **AgyCircuit** 已启用。图形看板在桌面 App 里打开，不在 PowerShell 里。

## 跑第一个流程

1. **发起任务。** 在一个本地项目的新对话输入：「用 AgyCircuit 检查项目的 README：先检查安装步骤，再由独立节点复核，最后把报告发回这个会话。只读，不改文件。」
2. **确认分工。** 看板打开后，确认发起会话在第一个节点、复核节点等待检查完成，再选择可用的执行槽位并启动。
3. **查看报告。** 在「动态」看输出和记录；最后回到发起会话查看验收结果。

[完整安装与使用指南](docs/GUIDE.md)包含 WSL 槽位配置、Obsidian 项目上下文和常见报错。

## 触屏使用

双指缩放画布，长按节点打开菜单。终端支持面板全屏、快捷键和一键回到底部。移动端模式下，从「⋯」进入项目导航和设置。[查看触屏操作](docs/GUIDE.md#ipad-与手机触屏操作)

## 参与项目

[贡献指南](CONTRIBUTING.md) · [隐私与安全反馈](SECURITY.md) · [更新记录](CHANGELOG.md)

## 许可证

AgyCircuit 的原创代码和文档采用 [GPL-3.0-only](LICENSE)，仅限 GPL 第 3 版，不包括后续版本。第三方组件保留各自的条款，见[第三方声明](THIRD_PARTY_NOTICES.md)。

如果觉得 AgyCircuit 对你有帮助，欢迎顺手点个 Star ⭐ 支持一下！
