@echo off
REM deploy roadbook webapp to NAS (run from webapp dir; ASCII only, Chinese paths in _nas_deploy.sh)
setlocal
set SRC=%~dp0
ssh nas "mkdir -p /vol1/docker/roadbook/static"
scp "%SRC%generator.py" "%SRC%server.py" nas:/vol1/docker/roadbook/
scp "%SRC%static\index.html" nas:/vol1/docker/roadbook/static/
scp "%SRC%Dockerfile" "%SRC%docker-compose.yml" nas:/vol1/docker/roadbook/
ssh nas "bash -s" < "%SRC%_nas_deploy.sh"
endlocal
