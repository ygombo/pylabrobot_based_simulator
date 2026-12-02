"""Run the labsim web app: python -m labsim.app [--port 8000] [--data-dir data]"""

import argparse
from pathlib import Path

import uvicorn

from labsim.app.server import DEFAULT_DATA_DIR, create_app


def main(argv=None) -> None:
  parser = argparse.ArgumentParser(description="labsim digital twin web app")
  parser.add_argument("--host", default="127.0.0.1")
  parser.add_argument("--port", type=int, default=8000)
  parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR,
                      help="where layouts and custom definitions are stored (default: ./data)")
  args = parser.parse_args(argv)
  print(f"labsim: data in {args.data_dir.resolve()}; open http://{args.host}:{args.port}/")
  uvicorn.run(create_app(args.data_dir), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
  main()
