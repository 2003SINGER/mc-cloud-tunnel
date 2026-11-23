#!/bin/bash
cd "$(dirname "$0")"
python3 tunnel.py down
read -p "按回车键关闭窗口..."
