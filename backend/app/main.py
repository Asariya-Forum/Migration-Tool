
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings, log_path
from app.core.database import Base, engine
from app.core.logging_config import setup_logging
from app.models.db_models import MigrationJobRecord
from app.api.routes import router

# Initialise file logging before anything else touches the loggers.
setup_logging(log_path(), settings.log_level)

Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="AsariyaForum Digital Library API",
    version="1.0.0"
)

# CORS configuration
allowed_origins = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

# Also include origins configured in settings
if settings.cors_origins:
    allowed_origins.extend(
        origin.strip()
        for origin in settings.cors_origins.split(",")
        if origin.strip()
    )

# Remove duplicate origins
allowed_origins = list(set(allowed_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api/v1")
