#!/usr/bin/env python3
"""Compatibility entry point: ``python server.py`` serves MCP Agent Forge over stdio.

v3 moved the server into the ``forge_mcp`` package; this file keeps v2 client
configs that run ``server.py`` working. Prefer ``mcp-agent-forge`` or
``python -m forge_mcp``.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from forge_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
