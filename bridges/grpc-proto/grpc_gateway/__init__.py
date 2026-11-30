"""Standalone Gateway setup API for CLI and external code-generation callers."""

from .config import create_config
from .setup import build, configure, env_check, generate, inspect, run, simulate, test, validate
from .demo import demo

__all__ = ["build", "configure", "create_config", "demo", "env_check", "generate", "inspect", "run", "simulate", "test", "validate"]
