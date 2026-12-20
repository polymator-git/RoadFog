#!/bin/sh
set -e
python fetch_data.py
exec "$@"
