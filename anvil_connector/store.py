"""Local settings and secrets for the Anvil Quant app.

Everything stays on this computer. Exchange keys are encrypted with a key file that only
this user account can read; they are never sent to Anvil Quant.
"""
import hashlib
import json
import os
import platform
import stat
import subprocess
import time
import uuid
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

APP_DIR = Path(os.environ.get("ANVIL_HOME") or (Path.home() / ".anvil-quant"))

# Fixed sizing, the same for every customer (no settings to choose): the app trades with up to
# TRADING_FUND_PCT of the exchange balance, at up to MAX_LEVERAGE, and the strategy decides each trade's
# size and leverage inside that. To risk less, keep less money in the exchange account the app uses.
TRADING_FUND_PCT = 25.0
MAX_LEVERAGE = 16
DAILY_LOSS_PCT = 15.0         # loss guard: today's loss limit, % of the balance the app counts (see guard.py)
MAX_LOSS_PCT = 25.0           # loss guard: overall loss limit, % of the balance when the app started trading
USE_STOPS = True              # the strategy's protective stop is always placed on the exchange
JOIN_LATE_MINUTES = 15        # after being offline, join a trade the bot opened this recently...
JOIN_LATE_MAX_MOVE_PCT = 0.6  # ...if price has moved less than this since the bot's entry

DEFAULTS = {
    "server": "https://anvilquant.com",
    "licence_key": "",
    "exchange": {"id": "", "paper": True, "testnet": False, "confirmed_platform": "", "platform_confirmed_at": 0},
    "paused": False,
}


def _private(path: Path):
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _ensure_dir():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(APP_DIR, stat.S_IRWXU)
    except OSError:
        pass


def _fernet() -> Fernet:
    _ensure_dir()
    kf = APP_DIR / ".secret.key"
    if not kf.exists():
        kf.write_bytes(Fernet.generate_key())
        _private(kf)
    return Fernet(kf.read_bytes())


def _deep_merge(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        out[k] = _deep_merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


class Store:
    def __init__(self):
        _ensure_dir()
        self.cfg_path = APP_DIR / "settings.json"
        self.sec_path = APP_DIR / "exchange.keys"
        self.state_path = APP_DIR / "positions.json"
        saved = self._read_json(self.cfg_path, {})
        # settings from older versions (share of balance, leverage, limits...) are ignored: sizing is fixed
        for k in ("risk", "strategies"):
            saved.pop(k, None)
        self.cfg = _deep_merge(DEFAULTS, saved)
        self.state = self._read_json(self.state_path, {"positions": {}, "seen": [], "day": "", "day_start_equity": None})

    @staticmethod
    def _read_json(path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def save(self):
        tmp = self.cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, indent=2), encoding="utf-8")
        tmp.replace(self.cfg_path)
        _private(self.cfg_path)

    def save_state(self):
        self.state["seen"] = self.state.get("seen", [])[-500:]
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)
        _private(self.state_path)

    # exchange keys, encrypted at rest
    def set_secrets(self, api_key: str, secret: str, password: str = ""):
        blob = json.dumps({"apiKey": api_key.strip(), "secret": secret.strip(), "password": password.strip()}).encode()
        self.sec_path.write_bytes(_fernet().encrypt(blob))
        _private(self.sec_path)

    def get_secrets(self):
        try:
            return json.loads(_fernet().decrypt(self.sec_path.read_bytes()))
        except (FileNotFoundError, InvalidToken, ValueError):
            return None

    def clear_secrets(self):
        try:
            self.sec_path.unlink()
        except FileNotFoundError:
            pass


def allocation_pct(cfg=None) -> float:
    """The share of the balance the app may trade with. Fixed: there is no setting for it."""
    return TRADING_FUND_PCT


def leverage_cap(cfg=None) -> int:
    """The most leverage the app uses. Fixed: the strategy decides each trade's leverage up to this."""
    return MAX_LEVERAGE


def device_id() -> str:
    """A stable id for this computer, so one licence runs on one machine at a time."""
    _ensure_dir()
    f = APP_DIR / ".install-id"
    if not f.exists():
        f.write_text(uuid.uuid4().hex, encoding="utf-8")
        _private(f)
    install = f.read_text(encoding="utf-8").strip()
    machine = ""
    try:
        if os.environ.get("ANVIL_HOSTED") == "1":
            # cloud hosts rebuild the machine on every deploy; the id kept on the data disk is the identity
            machine = "cloud"
        elif platform.system() == "Linux":
            for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                if os.path.exists(p):
                    machine = open(p, encoding="utf-8").read().strip()
                    break
        elif platform.system() == "Darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True, timeout=5).stdout
            machine = next((l.split('"')[-2] for l in out.splitlines() if "IOPlatformUUID" in l), "")
        elif platform.system() == "Windows":
            import winreg  # type: ignore
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
            machine = winreg.QueryValueEx(k, "MachineGuid")[0]
    except Exception:
        machine = ""
    return hashlib.sha256(f"anvil:{machine}:{install}".encode()).hexdigest()[:40]


def device_name() -> str:
    if os.environ.get("ANVIL_HOSTED") == "1":
        host = "Render" if os.environ.get("RENDER") else "Railway" if os.environ.get("RAILWAY_ENVIRONMENT") else "cloud host"
        return f"Cloud server ({host})"
    return f"{platform.node() or 'Computer'} ({platform.system()})"[:60]


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())
