from fastapi import APIRouter
import subprocess

router = APIRouter()

_enabled = False


def _set_sleep(disable: bool):
    """disable=True → sudo pmset -a disablesleep 1 (prevent all sleep incl. lid)
       disable=False → sudo pmset -a disablesleep 0 (restore normal)"""
    val = "1" if disable else "0"
    subprocess.run(
        ["sudo", "/usr/bin/pmset", "-a", "disablesleep", val],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _get_sleep_disabled() -> bool:
    """Read current SleepDisabled from pmset -g."""
    try:
        out = subprocess.run(
            ["/usr/bin/pmset", "-g"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        for line in out.splitlines():
            if "SleepDisabled" in line:
                return line.strip().split()[-1] == "1"
    except Exception:
        pass
    return False


@router.get("/status")
async def get_status():
    global _enabled
    _enabled = _get_sleep_disabled()
    return {"enabled": _enabled}


@router.get("/toggle")
async def toggle(enabled: str):
    global _enabled
    want = enabled.lower() == "true"
    if want != _enabled:
        _set_sleep(want)
        _enabled = want
    return {"enabled": _enabled}
