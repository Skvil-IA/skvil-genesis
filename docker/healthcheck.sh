#!/bin/bash
# Check that OpenClaw gateway is running and responding
curl -sf --max-time 5 http://localhost:3000/health > /dev/null 2>&1 && exit 0
curl -sf --max-time 5 http://localhost:3000/ > /dev/null 2>&1 && exit 0
pgrep -f "openclaw" > /dev/null 2>&1 || exit 1
