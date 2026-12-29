#!/bin/sh
set -eu
case "${1:-}" in
    authorize) exec python authorize.py ;;
    test)
        if [ ! -d tests ]; then
            echo "Build the test image first with docker build --target tests -t opus-test ." >&2
            exit 2
        fi
        exec python -m pytest -q
        ;;
    *) exec python opus_sync.py "$@" ;;
esac
