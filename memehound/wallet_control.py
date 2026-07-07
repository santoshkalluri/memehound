"""Not part of the public version: wallet control through a private integration."""
from . import cielo_telegram_bot

DEFAULT_GMGN_ANDROID_RUN_ROOT = "data/gmgn-android"
_GONE = {"ok": False, "status": "removed", "error": "not available in the public version"}


def default_cielo_session():
    return "data/telegram-cielo.session"


def gmgn_x_status_line(*args, **kwargs):
    return "", False


def run_gmgn_android_control(*args, **kwargs):
    return dict(_GONE)


async def run_cielo_control(*args, **kwargs):
    return dict(_GONE)
