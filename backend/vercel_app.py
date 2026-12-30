"""Entry point for Vercel.

If the app cannot start, Vercel shows a blank "function crashed" page and
the reason is only in its logs. This answers with the reason instead.
"""

import logging
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load():
    try:
        from backend.main import app as patta
        return patta
    except Exception as exc:
        logging.getLogger("patta").error("could not start:\n%s", traceback.format_exc())
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        reason = f"{type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"

        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def failed(request):
            return JSONResponse({"ok": False, "error": reason}, status_code=500)

        return Starlette(routes=[Route("/{path:path}", failed, methods=["GET", "POST"])])


app = load()
