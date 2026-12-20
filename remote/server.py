"""Setu — job applications sent from the user's own Gmail, driven from an AI chat.

A bridge: the client (claude.ai, ChatGPT, any MCP client) does the research and
the writing; this server owns the parts a model should not be trusted with —
who the user is, how much they have already sent, and the actual send.

This module is only the entry point. The pieces:

    app.py       the FastMCP instance + Google OAuth
    tools.py     the MCP tools the assistant calls
    web.py       public HTTP routes (/health, /api/stats, /api/visit)
    admin.py     the admin panel API (/admin/api/*)
    payments.py  Razorpay checkout (/api/create-order, /api/verify-payment)
    rules.py     the send gates (role, link, plan)
    identity.py  access token -> Google identity
    storage.py   users, sends, visitors (SQLite or Postgres)

Run locally:  python -m remote.server
"""
import inspect

from . import admin, autopilot_tools, payments, tools, web  # noqa: F401  (importing registers their routes/tools)
from . import config
from .app import mcp  # noqa: F401  (re-exported: `from remote.server import mcp` still works)


def main():
    missing = config.missing_settings()
    if missing:
        raise SystemExit(
            f"Missing environment variables: {', '.join(missing)}\n"
            "See remote/README.md for setup."
        )

    run_kwargs = {"transport": "http", "host": config.HOST, "port": config.PORT}
    try:
        sig = inspect.signature(mcp.run)
        if "stateless_http" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            run_kwargs["stateless_http"] = config.STATELESS_HTTP
    except Exception:
        pass

    mcp.run(**run_kwargs)


if __name__ == "__main__":
    main()
