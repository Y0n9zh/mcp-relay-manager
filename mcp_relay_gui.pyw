#!/usr/bin/env pythonw
"""Double-click entry point for the MCP Relay Manager.

Windows opens a ``.pyw`` file with ``pythonw.exe``, which has no console window,
so the GUI starts silently. The real code lives in ``mcp_relay_gui.py`` next to
this file, which keeps the module importable for tests and the CLI usable.

Any startup failure would otherwise vanish without a trace, so it is written to
``startup-error.log`` and shown in a message box.
"""

import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def report(message: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("MCP Relay Manager 启动失败", message)
        root.destroy()
    except Exception:  # noqa: BLE001 - the dialog is best effort
        pass


def main() -> int:
    try:
        from mcp_relay_gui import main as gui_main

        return gui_main()
    except Exception:  # noqa: BLE001 - never fail silently
        detail = traceback.format_exc()
        try:
            with open(os.path.join(HERE, "startup-error.log"), "a", encoding="utf-8") as handle:
                handle.write(detail + "\n")
        except OSError:
            pass
        report(detail)
        return 1


if __name__ == "__main__":
    sys.exit(main())
