"""Vercel Python Serverless Function entrypoint for NITH Attendance Tracker."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server


class handler(server.Handler):
    def do_GET(self) -> None:
        server.ensure_init()
        super().do_GET()

    def do_POST(self) -> None:
        server.ensure_init()
        super().do_POST()

    def do_DELETE(self) -> None:
        server.ensure_init()
        super().do_DELETE()
