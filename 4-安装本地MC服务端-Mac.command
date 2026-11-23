#!/bin/bash
cd "$(dirname "$0")"
python3 setup_mc_server.py
read -p "按回车键关闭窗口..."
