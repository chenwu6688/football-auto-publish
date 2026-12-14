#!/usr/bin/env python3
"""CI 批次入口的冻结检查（12-14 信用分 55 事故）。

冻结中 exit 1（batch.yml params 步骤据此置 skip=true 绿跳过整批），
未冻结 exit 0。本脚本必须在「安装依赖」之前可运行 —— 只用标准库
（解析逻辑在根目录 publish_freeze.py，无 pyyaml 依赖）。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import publish_freeze  # noqa: E402

hit, why = publish_freeze.blocked()
print(("⛔ " if hit else "✅ ") + (why or "未冻结，正常发布"))
sys.exit(1 if hit else 0)
