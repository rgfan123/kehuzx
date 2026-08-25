@echo off
chcp 65001 >nul
title 客户订单中心 - MCP 服务
cd /d "%~dp0backend"

echo ============================================
echo   客户订单中心 MCP 服务
echo   地址: http://0.0.0.0:9100/mcp
echo   按 Ctrl+C 可停止服务
echo ============================================
echo.

set MCP_WRITE_ENABLED=1

python -m app.mcp_server

echo.
echo 服务已停止。
pause
