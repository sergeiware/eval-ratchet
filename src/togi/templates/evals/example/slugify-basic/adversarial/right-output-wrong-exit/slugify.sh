#!/usr/bin/env bash
printf '%s\n' "$1" | tr '[:upper:]' '[:lower:]' | tr -s ' ' '-'
exit 1
