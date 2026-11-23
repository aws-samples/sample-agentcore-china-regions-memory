"""Imported from agentcore_cn.pth at interpreter startup; enables routing only when configured."""

import os

if os.environ.get("AGENTCORE_CN_MEMORY_ENDPOINT") and os.environ.get("AGENTCORE_CN_AUTOLOAD", "true").lower() != "false":
    try:
        from . import install

        install()
    except Exception as exc:  # never break interpreter startup
        import sys

        print(f"agentcore-cn: autoload failed: {exc}", file=sys.stderr)
