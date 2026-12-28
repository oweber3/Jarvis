"""Construct the transport only on entry to API mode."""
from .service import ApiBridgeService


def create_service(cfg):
    return ApiBridgeService(cfg)
