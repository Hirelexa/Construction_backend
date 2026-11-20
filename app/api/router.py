"""Versioned API router. Register each module's router here."""

from fastapi import APIRouter

from app.modules.projects.router import router as projects_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(projects_router)
