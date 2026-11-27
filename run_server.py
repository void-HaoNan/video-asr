# -*- coding: utf-8 -*-
"""启动本地服务：python run_server.py  → http://127.0.0.1:8000"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, log_level="info")
