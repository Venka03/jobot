#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python="${PYTHON:-python3}"
"$python" -c 'import sys; sys.exit("Python 3.11+ is required") if sys.version_info < (3, 11) else None'
"$python" -m venv .venv
.venv/bin/python -m pip install -e '.[dev,browser]'
[ -e .env ] || cp .env.example .env
[ -e personal/profile.json ] || cp personal/profile.example.json personal/profile.json
[ -e personal/documents.json ] || cp personal/documents.example.json personal/documents.json
[ -e personal/cv/base.tex ] || cp personal/cv/base.example.tex personal/cv/base.tex
.venv/bin/python -m jobbot doctor
