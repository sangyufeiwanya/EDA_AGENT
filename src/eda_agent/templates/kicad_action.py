"""KiCad 10 PCB Editor menu entry. Runs in KiCad's embedded Python."""

import json
import subprocess
from pathlib import Path

import pcbnew
import wx


class EDAAgentAction(pcbnew.ActionPlugin):
    def defaults(self):
        self.name = "EDA Agent"
        self.category = "Design and verification"
        self.description = "Run schematic design, review, ERC and PCB generation"
        self.show_toolbar_button = False  # The IPC plugin provides the toolbar button.

    def Run(self):
        plugin_dir = Path(__file__).resolve().parents[3] / "plugins" / "local.eda-agent.workflow"
        try:
            manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            action = manifest["actions"][0]
            command = [str(plugin_dir / action["entrypoint"]), *action["args"]]
            board = pcbnew.GetBoard()
            board_path = board.GetFileName() if board else ""
            if board_path:
                command.extend(("--board", board_path))
            subprocess.Popen(command, cwd=plugin_dir, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, ValueError, KeyError, IndexError) as error:
            wx.MessageBox(str(error), "EDA Agent", wx.OK | wx.ICON_ERROR)


EDAAgentAction().register()
