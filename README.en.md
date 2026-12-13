# AgyCircuit

[简体中文](README.md)

AgyCircuit is a visual workflow board for Antigravity on Windows. Assign tasks to local CLI sessions, connect dependencies, review outputs and return a consolidated report to the conversation that started the workflow.

![Example workflow with a final review](docs/images/workflow.png)

## Get started

Install Antigravity Desktop, its `agy` CLI and Python 3.10 or newer. Run these commands in PowerShell.

```powershell
agy plugin install https://github.com/drink-water1/AgyCircuit
agy plugin list
```

Enable **AgyCircuit** under **Customizations → Installed**, open a local project and ask the app to open the AgyCircuit board. For a first run, ask one agent to summarize the README and another to verify the summary without editing files. Review the draft before starting it. Keep the originating view connected for report delivery.

Additional accounts use Ubuntu on WSL 2. Choose a display name and optionally a Linux username. Sign in through the official CLI in each account. On a touch display, pinch to zoom, hold a node for actions and use the terminal toolbar for navigation.

## Upgrading

Stop the old plugin and close its hosts before backing up the entire plugin data folder. The new ID is `agycircuit`. The plugin reuses existing `agy-c4-test` data in place when there is no current data. Keep that directory. Never run both versions against the same database. Custom MCP clients should launch `scripts/start.py` and use the `agycircuit_` tool prefix.

[Installation guide (Chinese)](docs/GUIDE.md) · [Privacy](SECURITY.md) · [Contributing](CONTRIBUTING.md)

Original code and documentation are licensed under [GPL-3.0-only](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md).

If you find AgyCircuit helpful, feel free to give the repository a Star ⭐!
