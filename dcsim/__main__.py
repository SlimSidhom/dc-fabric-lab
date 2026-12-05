# SPDX-License-Identifier: Apache-2.0
"""python -m dcsim --mode sim|clab --topology topologies/dc-5stage.clab.yml"""
import argparse
import os
from pathlib import Path

import uvicorn

from .app import create_app


def main():
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="DC fabric simulator (containerlab + SR Linux) with a web GUI")
    ap.add_argument("--mode", choices=["sim", "clab"], default=os.environ.get("DCSIM_MODE", "sim"),
                    help="sim = built-in simulator, no containers; clab = drive a real containerlab lab")
    ap.add_argument("--topology", default=os.environ.get("DCSIM_TOPOLOGY", str(root / "topologies" / "dc-5stage.clab.yml")))
    ap.add_argument("--state-dir", default=str(root / "state"))
    ap.add_argument("--host", default=os.environ.get("DCSIM_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DCSIM_PORT", "8080")))
    a = ap.parse_args()
    app = create_app(a.mode, a.topology, a.state_dir)
    print(f"\n  DC fabric simulator ({a.mode}) -> http://{a.host}:{a.port}\n")
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
