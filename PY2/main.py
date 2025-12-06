import os
import time
import signal
import logging
import sys
import re, traceback
#import getpass
from pathlib import Path
from typing import Dict, Any
from logging.handlers import RotatingFileHandler

import yaml          
import psycopg     

WHITELIST = {"host", "port", "dbname", "sslmode", "connect_timeout", "application_name"}

RUNNING = True

class MaxLvlF(logging.Filter):
    def __init__(self, exclusive_max:int):
        super().__init__(); self.max = exclusive_max
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.max

def short_reason(exc: Exception) -> str:
    s = str(exc).lower()
    if "authentication failed" in s or "подлинности" in s: return "auth_failed"
    if "connection refused" in s: return "conn_refused"
    if "timeout" in s or "timed out" in s: return "timeout"
    return exc.__class__.__name__

def redact_text(s: str) -> str:
    if not s: return s
    s = re.sub(r'(?i)(password\s*[:=]\s*)([^,\s]+)', r'\1REDACTED', s)
    s = re.sub(r'(?i)(token\s*[:=]\s*)([^,\s]+)', r'\1REDACTED', s)
    s = re.sub(r'[A-Fa-f0-9]{32,}', '[HEX_REDACTED]', s)
    return s if len(s) < 1000 else s[:1000] + '...[truncated]'

def setup_logging() -> logging.Logger:
    logger = logging.getLogger("pinger")

    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)      
    logger.propagate = False            

    logging.Formatter.converter = time.gmtime
    datefmt = "%Y-%m-%dT%H:%M:%S"
    console_fmt = "%(asctime)s.%(msecs)03dZ %(levelname)s %(message)s"
    file_fmt    = "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s %(message)s"
    console_f = logging.Formatter(console_fmt, datefmt=datefmt)
    file_f    = logging.Formatter(file_fmt,    datefmt=datefmt)

    h_out = logging.StreamHandler(stream=sys.stdout)
    h_out.setLevel(logging.INFO)
    h_out.addFilter(MaxLvlF(logging.WARNING))
    h_out.setFormatter(console_f)
    logger.addHandler(h_out)

    h_err = logging.StreamHandler(stream=sys.stderr)
    h_err.setLevel(logging.WARNING)
    h_err.setFormatter(console_f)
    logger.addHandler(h_err)

    log_file = os.getenv("PINGER_LOG_FILE", "").strip()
    if log_file:
        try:
            p = Path(log_file)
            if p.is_dir():
                p = p / "pinger.log"
            p.parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(str(p), maxBytes=1_000_000, backupCount=5, encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(file_f)
            logger.addHandler(fh)
        except Exception as e:

            logger.warning(f"File logging disabled: {e}")

    return logger

def load_config(cfg_path: str | Path) -> Dict[str, Any]:
  
    p = Path(cfg_path)
    if not p.exists():
        raise FileNotFoundError(f"config file not found: {p}")

    if p.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    
    else:
        raise ValueError("config must be .yaml/.yml")

    out: Dict[str, Any] = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        if k in WHITELIST:
            if k in {"port", "connect_timeout"}:
                out[k] = int(v)
            else:
                out[k] = v
            #out[k] = int(v) if k == "port" else v
    return out

def is_typical_version(v: str) -> bool:
    return isinstance(v, str) and v.startswith("PostgreSQL ")

def o_o(logger: logging.Logger, base_cfg: Dict[str, Any]) -> None:
    user = os.getenv("DB_USER", "")
    pwd = os.getenv("DB_PASSWORD", "")
    if not user or not pwd:
        logger.error("no user no password, bye! err")
        return

    conn_kwargs: Dict[str, Any] = dict(base_cfg)
    conn_kwargs["user"] = user
    conn_kwargs["password"] = pwd

    conn_kwargs.setdefault("connect_timeout", 5)
    
    try:
        with psycopg.connect(**conn_kwargs) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = 2000;")
                cur.execute("SELECT version();")
                #cur.execute("SELECT 'My CustomDB 1.0' AS version;")
                row = cur.fetchone()
                version = row[0] if row else None

        if version is None:
            logger.info("Atypical")
        elif is_typical_version(version):
            logger.info(f"OK: {version}")
        else:
            logger.info(f"Atypical v response: {version}")
    except Exception as e:
        logger.error(f"FAIL: {short_reason(e)}")
        logger.debug("DETAIL: %s", redact_text(str(e)))
        logger.debug("TRACE:\n%s", redact_text(traceback.format_exc()))

def pinterval() -> int:
    g = os.getenv("PINGER_INTERVAL", "").strip()
    if g:
        try:
            v = int(g)
            return max(1, v)
        except ValueError:
            pass
    return 300

def signals():
    def st(signum, frame):
        global RUNNING
        RUNNING = False
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, st)


def main() -> int:
    logger = setup_logging()
    signals()

    cfg_path = os.getenv("PINGER_CONFIG_PATH") or str(Path(__file__).with_name("config.yaml"))
    try:
        base_cfg = load_config(cfg_path)
    except Exception as e:
        logger.error(f"Config error: {e}")
        return 2

    interval = pinterval()
    logger.info(f"Started ping. Interval: {interval}s; target DB: {base_cfg.get('host')}:{base_cfg.get('port')} dbname={base_cfg.get('dbname')}")

    while RUNNING:
        start = time.time()
        o_o(logger, base_cfg)
        elapsed = time.time() - start
        sleep_left = max(0.0, interval - elapsed)
        end_time = time.time() + sleep_left
        while RUNNING and time.time() < end_time:
            time.sleep(min(0.5, end_time - time.time()))

    logger.info("Pinger stopped.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
