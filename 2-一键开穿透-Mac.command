#!/bin/bash
cd "$(dirname "$0")"
python3 tunnel.py launch
read -p "按回车键关闭窗口..."
