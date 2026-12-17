"""Local dev server:  cd backend && uvicorn seating.local:app --port 8000"""
from pathlib import Path

from .api import create_app

app = create_app(frontend_dir=str(Path(__file__).resolve().parents[2] / "frontend"))
