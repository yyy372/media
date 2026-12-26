#!/bin/bash
cd "$(dirname "$0")"
if pkill -f "[.]venv/bin/python app.py"; then
  echo "stopped"
else
  echo "not running"
fi
