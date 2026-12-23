#!/bin/zsh
set -e

cd "$(dirname "$0")"

if [[ ! -x "./ios-location-lab" ]]; then
  echo
  echo "  未找到 ios-location-lab 可执行文件。"
  echo "  请先完整解压 zip，再从解压后的文件夹启动。"
  echo
  read -r "?  按回车键退出..."
  exit 1
fi

exec ./ios-location-lab
