#!/bin/bash
set -eu
cd "$(dirname "$0")"
python3 -m py_compile app.py data.py calc.py
python3 -m pytest tests -q
