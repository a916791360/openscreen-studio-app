#!/bin/bash
set -euo pipefail

APP_NAME="OpenScreen Studio.app"
TARGET_APP=""

if [ -d "/Applications/${APP_NAME}" ]; then
  TARGET_APP="/Applications/${APP_NAME}"
elif [ -d "${HOME}/Applications/${APP_NAME}" ]; then
  TARGET_APP="${HOME}/Applications/${APP_NAME}"
fi

echo "=================================================="
echo "  OpenScreen Studio · macOS 首次启动修复工具"
echo "=================================================="
echo ""

if [ -z "${TARGET_APP}" ]; then
  echo "未在「应用程序」文件夹中找到 ${APP_NAME}。"
  echo ""
  echo "请先将安装包里的 OpenScreen Studio 拖入 Applications 文件夹，"
  echo "然后再重新运行本脚本（若系统拦截脚本，请右键本文件 -> 打开）。"
  echo ""
  read -r -p "按回车键关闭窗口..."
  exit 1
fi

echo "检测到应用：${TARGET_APP}"
echo "正在移除系统下载隔离标记 (com.apple.quarantine)..."

if xattr -cr "${TARGET_APP}"; then
  echo "修复完成，正在启动 OpenScreen Studio..."
  open -a "${TARGET_APP}"
  sleep 1
else
  echo ""
  echo "移除隔离标记失败，可能需要管理员权限。可手动在终端执行："
  echo "  sudo xattr -cr \"${TARGET_APP}\""
  echo ""
  read -r -p "按回车键关闭窗口..."
  exit 1
fi
