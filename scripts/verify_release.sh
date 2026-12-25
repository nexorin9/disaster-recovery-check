#!/usr/bin/env bash
# 发布前可重复验证（task 16）：建虚拟环境 → 装依赖 → 跑金标准回归 → 跑一次样例批次 → 打印结论表前 3 行。
#
# 环境自适应：
# * Git Bash / Windows 本机：`python` 直接可用；
# * WSL：自动回退到 /mnt/c 下的 Windows python.exe（WSL 自带 python3 无 ensurepip 且看不到 Windows 依赖）；
# * 解释器选择以「能导入核心依赖」为准；虚拟环境用 --system-site-packages，
#   ensurepip 不可用时降级 --without-pip 并以导入校验代替 pip 安装（离线模式显式报缺，不静默跳过）。
# PyMySQL 仅真实连 MySQL 时需要：缺失只告警，不阻断核心链路验证。
#
# 用法：bash scripts/verify_release.sh   （工作目录不限，脚本自行定位项目根）
set -uo pipefail
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8

echo "== 0/5 选择解释器（以能导入核心依赖为准） =="
CANDIDATES=()
[ -n "${PYTHON:-}" ] && CANDIDATES+=("$PYTHON")
for c in python python3 py; do command -v "$c" >/dev/null 2>&1 && CANDIDATES+=("$c"); done
for p in /mnt/c/Users/*/AppData/Local/Programs/Python/Python3*/python.exe; do
  [ -x "$p" ] && CANDIDATES+=("$p")
done
PY=""
for c in "${CANDIDATES[@]}"; do
  if "$c" -c "import PySide6, httpx, openpyxl, pypdf, sqlparse, pytest" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "未找到可导入核心依赖的解释器（离线且依赖缺失）——发布验证失败"
  exit 1
fi
echo "使用解释器：$PY（$("$PY" --version 2>&1)）"

echo "== 1/5 建虚拟环境（.venv，system-site-packages 以支持离线校验） =="
if [ ! -x ".venv/Scripts/python.exe" ] && [ ! -x ".venv/bin/python" ]; then
  "$PY" -m venv --system-site-packages .venv 2>/dev/null \
    || "$PY" -m venv --system-site-packages --without-pip .venv \
    || { echo "建虚拟环境失败"; exit 1; }
fi
VENV_PY=""
for vp in .venv/Scripts/python.exe .venv/bin/python; do
  [ -x "$vp" ] && VENV_PY="$vp" && break
done
[ -z "$VENV_PY" ] && { echo "虚拟环境解释器不可用"; exit 1; }

echo "== 2/5 依赖校验 / 安装（离线环境显式报缺，不静默跳过） =="
if "$VENV_PY" -c "import PySide6, httpx, openpyxl, pypdf, sqlparse, pytest, pytestqt" >/dev/null 2>&1; then
  echo "核心依赖已满足（离线校验模式，跳过 pip 安装）"
else
  "$VENV_PY" -m pip install --timeout 10 --retries 1 -r requirements.txt \
    || { echo "依赖安装失败且无网络可用——发布验证失败"; exit 1; }
fi
"$VENV_PY" -c "import psycopg" 2>/dev/null || echo "  告警：psycopg 不可导入（PG 连通性验证需要）"
"$VENV_PY" -c "import pymysql" 2>/dev/null || echo "  告警：PyMySQL 不可导入（仅真实连 MySQL 时需要；doctor 会列缺项）"

echo "== 3/5 金标准回归（夹具防篡改 + 判定内核三数门槛） =="
"$VENV_PY" -m pytest tests/gold/test_gold_schema.py tests/test_verify_gold.py -q -p no:cacheprovider \
  || { echo "金标准回归失败"; exit 1; }

echo "== 4/5 跑一次样例批次（out/verdicts.csv + out/summary.json） =="
rm -rf out
"$VENV_PY" -m drcheck.cli batch --sample tests/samples --out out/ \
  || { echo "样例批次失败"; exit 1; }

echo "== 5/5 结论表前 3 行 =="
head -3 out/verdicts.csv
echo "（全文件 $(wc -l < out/verdicts.csv) 行：表头 + 3 条判定）"

echo "== 发布前验证完成：退出码 0 =="
