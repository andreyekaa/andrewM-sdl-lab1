import sys
import getpass
from pathlib import Path
from typing import Dict, Any

import yaml          
import psycopg     

WHITELIST = {"host", "port", "dbname", "sslmode", "connect_timeout", "application_name"}

def load_config(cfg_path: str | Path) -> Dict[str, Any]:
  
    p = Path(cfg_path)
    if not p.exists():
        raise FileNotFoundError(f"config file not found: {p}")

    if p.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    
    else:
        raise ValueError("config must be .yaml/.yml or .json")

    out: Dict[str, Any] = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        if k in WHITELIST:
            out[k] = int(v) if k == "port" else v
    return out


def main() -> int:
    cfg_file = Path(__file__).with_name("config.yaml")
    base = load_config(cfg_file)

    user = input("DB user: ").strip()
    pwd = getpass.getpass("DB password: ")

    conn_kwargs: Dict[str, Any] = dict(base)
    conn_kwargs["user"] = user
    conn_kwargs["password"] = pwd

    try:
        with psycopg.connect(**conn_kwargs) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version();")
                version_row = cur.fetchone()
                print("PostgreSQL version:", version_row[0])
        return 0
    except Exception as e:
        print("Connection/query error:", e, file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
