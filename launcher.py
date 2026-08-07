"""
Desktop launcher: starts the backend server and opens the browser.
Usage: python launcher.py
Then visit http://127.0.0.1:8765
"""
import sys
import webbrowser
import threading
import time
import asyncio
from pathlib import Path

if getattr(sys, 'frozen', False):
    meipass = getattr(sys, "_MEIPASS", None)
    PROJECT_ROOT = Path(str(meipass)) if meipass else Path(__file__).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent
    sys.path.insert(0, str(PROJECT_ROOT / "backend"))


def main():
    if sys.platform.startswith("win"):
        policy_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if policy_cls is not None:
            asyncio.set_event_loop_policy(policy_cls())

    import uvicorn
    from app.main import app

    host = "0.0.0.0"
    port = 8765

    # Open browser after a short delay
    def open_browser():
        time.sleep(1.5)
        webbrowser.open(f"http://{host}:{port}")

    threading.Thread(target=open_browser, daemon=True).start()

    print(f"Starting Dictionary Server at http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
