"""
Desktop launcher: starts the backend server and opens the browser.
Usage: python launcher.py
Then visit http://127.0.0.1:8765
"""
import sys
import webbrowser
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "backend"))


def main():
    import uvicorn
    from app.main import app

    host = "127.0.0.1"
    port = 8765

    # Open browser after a short delay
    def open_browser():
        time.sleep(1.5)
        webbrowser.open(f"http://{host}:{port}")

    threading.Thread(target=open_browser, daemon=True).start()

    print(f"Starting Dictionary Review Server at http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
