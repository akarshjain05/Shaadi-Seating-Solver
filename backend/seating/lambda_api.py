"""Lambda entry point for the HTTP API (API Gateway HTTP API -> this -> Step Functions)."""
from mangum import Mangum

from .api import create_app

app = create_app()
handler = Mangum(app, lifespan="off")
