# AgyCircuit 安装与上手指南（Windows）

[返回首页](../README.md)

这是一款 **Antigravity 桌面 App 插件**，在 Windows PowerShell 里安装，在 Antigravity 桌面 App 里使用。

> **前置准备（开始前请先确认）**：使用多账号 WSL 执行槽位前，**必须先在 Windows 上安装好 WSL 2 和 Ubuntu**（可在 PowerShell 执行 `wsl -l -v` 确认已有 Ubuntu 且 `VERSION` 为 `2`；未安装时请用管理员 PowerShell 运行 `wsl --install -d Ubuntu`，按提示重启并完成首次 Linux 用户初始化；已经装好的无需重装）。此外还需安装 **Antigravity 桌面 App（含 `agy` CLI）** 与 **Python 3.10+**。

## 第 1 步：在 Windows 打开 PowerShell

按 **Win** 键，输入 **PowerShell**，点「打开」。安装插件不用选「以管理员身份运行」，也不要在 Ubuntu 或 Antigravity 聊天框里粘贴下面的命令。

依次执行：

```powershell
Get-Command agy
python --version
```

- 第一行能找到 `agy`，就可以继续。找不到时，按 [Antigravity 官方快速开始](https://antigravity.google/docs/getting-started/) 安装 CLI，关掉当前 PowerShell，再开一个新窗口重试。
- 第二行应显示 **Python 3.10 或更新版本**。找不到 `python` 或跳转到 Microsoft Store 时，先从 [Python 官网](https://www.python.org/downloads/windows/) 安装 Windows 版，并把 Python 加入 PATH。关掉 PowerShell 重开，再检查版本。仅 `py` 命令可用还不够，插件启动时会调用 `python`。

## 第 2 步：复制一行安装

```powershell
agy plugin install https://github.com/drink-water1/AgyCircuit
```

等命令执行完，再确认：

```powershell
agy plugin list
```

列表中看到 **`agycircuit`** 就说明插件已安装。桌面里显示的名字是 **AgyCircuit**。如果提示同 ID 已存在，不要卸载或覆盖别的插件，先看下方「更新」。

## 第 3 步：在 Antigravity 打开看板

1. 打开 **Antigravity 桌面 App**，进入 **Customizations → Installed**。
2. 找到 **AgyCircuit**，确认它已启用。列表没有更新时，先等正在跑的任务结束，再完全退出并重新打开 Antigravity。
3. 打开你要处理的本地项目，新建一个本机对话，发送：**打开 AgyCircuit 看板**。
4. 看到节点看板和「流程」「终端」「额度」区域即进入了插件；不要在 PowerShell 里找图形看板。

## 第 4 步：需要 WSL 执行槽位时再做

先在 Windows PowerShell 运行：

```powershell
wsl -l -v
```

如果已经有 Ubuntu，且末列 `VERSION` 是 `2`，直接跳到创建槽位。`Stopped` 不表示未安装。还没装 WSL 时，再用**管理员 PowerShell** 运行 `wsl --install -d Ubuntu`，按提示重启；首次打开 Ubuntu 时按提示创建 Linux 用户。详见 [Microsoft 的 WSL 安装说明](https://learn.microsoft.com/windows/wsl/install)。

回到看板：

1. 进入 **额度 → ＋ 新建 WSL AGY**。
2. 选择现有 Ubuntu 发行版，填一个好辨认的显示名，例如「开发 1」，也可选填 Linux 用户名，留空就自动分配。创建后可随时改显示名，Linux 用户名保持不变。插件会在已有发行版里为槽位建立独立 Linux 用户，不会重装 Ubuntu。
3. 按新槽位的界面提示打开登录，在该槽位里登录自己的账号。已登录的其他账号不会自动迁过来。
4. 登录后回额度页刷新，再试着把一个只读任务交给它。

## 第 5 步：跑一次最小流程

用一个不含凭据的临时项目，从发起会话打开看板。第一个节点只读 README，最后一个节点复核摘要。检查「动态」里有没有实时输出，最后确认结果回到发起会话。第一次不用开 Obsidian；它在齿轮设置里按项目启用，默认不读写。

## iPad 与手机触屏操作

触屏操作适用于能显示该看板的宿主视图。插件和 CLI 仍运行在 Windows 电脑上。

- **画布**  在空白处拖动来平移，双指捏合缩放。长按节点约半秒打开菜单。运行中的流程隐藏创建和删除操作。
- **移动端模式**  纯触屏移动设备默认开启并收起侧栏，点右上角「⋯」可打开项目导航、设置或退出移动端模式（桌面端默认保持常驻侧栏，也可随时在「⋯」中手动切换）。选择会保存在当前视图的本地存储中。
- **终端**  点「全屏」让终端占满插件面板。点「退出全屏」返回。打开会话后可用底部的键盘、Esc、Tab、Alt+M 和方向键操作当前标签。

## 查看长对话

在内嵌终端向上翻看历史输出时，右下角会出现「回到底部」。点一下就能跳到当前标签的最新输出。这个按钮只滚动终端，不向 CLI 发送按键。

## 分享截图或报告前

流程报告、终端输出和本地缓存可能含有项目路径、账号邮箱、任务原文或命令输出。提交问题时请只附复现所需的片段，先遮住私人信息。不要上传整个插件数据目录、账号登记文件、数据库、登录凭据或额度缓存。

新版只在内存中使用本地服务的连接令牌。旧版本生成的额度快照可能仍有连接信息，请勿作为附件分享。仅在相应槽位刷新并重写缓存时才会清除旧字段。

## 卡住了怎么处理

| 现象 | 怎么处理 |
| --- | --- |
| `agy` 或 `python` 找不到 | 回第 1 步检查。安装或改 PATH 后，要重新打开 PowerShell。 |
| `Repository not found` 或 404 | 检查是不是这个仓库地址。若仓库未公开，安装者要有读取权限；不要把令牌粘进 URL。 |
| `plugin.json` 找不到 | Git 或 ZIP 安装时，切进解压或克隆出来、直接含 `plugin.json` 的第一层目录。 |
| PowerShell 已列出插件，但 App 找不到 | 先确认用的是同一个 Windows 用户，插件已启用；任务结束后重开 App。 |
| 额度页看不到 Ubuntu | 在 Windows PowerShell 执行 `wsl -l -v`，确认 Ubuntu 存在且 `VERSION` 是 `2`。 |
| `Access is denied` | 先结束该插件的任务并退出 Antigravity，再试一次。仍失败时用下面的手动安装，不要为了装插件随意提权。 |

## 备选安装和更新

**下载 ZIP：** 在 GitHub 选 **Code → Download ZIP**，解压一次。在文件资源管理器打开直接含 `plugin.json` 的文件夹，在地址栏输入 `powershell` 后回车，依次执行：

```powershell
agy plugin validate . --strict
agy plugin install .
```

**用 Git 下载：** 在空目录运行以下命令，再按上面的两行校验和安装：

```powershell
git clone --branch main --single-branch https://github.com/drink-water1/AgyCircuit.git
cd AgyCircuit
```

**手动安装**  将插件放在 `$env:USERPROFILE\.gemini\config\plugins\agycircuit`，目录内应直接看到 `plugin.json`、`scripts` 和 `ui`。

## 从旧版本升级

1. 等任务结束，关闭终端并停用旧插件。退出连接该看板的宿主后，备份 `$env:USERPROFILE\.gemini\config\plugin_data` 中对应的完整目录，包含数据库旁的附属文件。请将备份放在仓库外。
2. 按上面的步骤安装 AgyCircuit。插件 ID 是 `agycircuit`，不要同时启用旧插件。手动配置 MCP 的用户需将启动脚本改为新插件内的 `scripts/start.py`，服务器别名可保留。工具名前缀改为 `agycircuit_`，请同步更新本地技能和自定义脚本。
3. 重启宿主，从原会话重新打开看板，核对流程列表、WSL 显示名和登录状态，再开始任务。旧页面需重新打开。免审批开关和上次选中的执行账号需重新确认。

新版优先使用 `plugin_data\agycircuit`。若该目录尚无数据库、账号表、WSL 配置或项目上下文，且旧目录 `plugin_data\agy-c4-test` 有这些数据，会继续在旧目录内读写。请保留该目录。两边都有数据时不会自动合并。更早的 `plugin_data\agy-circuit` 独立保留。

旧流程中已下线的执行环境需要重新选择账号。插件不会启动或删除旧容器。需要回退时先退出宿主、停用新插件，再恢复备份并重新启用原插件和对应的 MCP 配置。

## Gemini 自动继续（可选）

默认关闭。在 Windows 用户目录下的 `.gemini/config/agycircuit-session.json` 设置 `{"geminiAutoProceed":true}`，重新打开看板并启动新的 CLI 进程。将值改为 `false` 可关闭。已启动的进程保留启动时的设置。

启用后，Gemini 执行节点和 AGY 新建或续接的内嵌、外部会话自动接受工作区编辑，产物、命令、联网和 MCP 工具可自动继续。只在可信项目中使用。未指定模型的 AGY 入口也使用这组设置，进程启动后切换模型不会重置权限。登录、显式 plan、只读任务及其他执行器不应用此规则。CLI 显式 ask/deny 限制仍有效，插件不改写全局 settings.json。
