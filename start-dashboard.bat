@echo off
cd /d d:\AntiGravProj\engWithAIclips
start "" http://localhost:8765
python -m uvicorn dashboard.server:app --host 127.0.0.1 --port 8765
