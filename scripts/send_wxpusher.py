#!/usr/bin/env python3
"""Send WxPusher notification. Args: apptoken uid title body

2026-12-09：统一走 wxpusher_notify —— 旧版只 print HTTP 200，
code=1001「appToken不正确」被当成发送成功，heartbeat/ratio-tuner 的告警
被服务端静默拒收了两周。现在判 code、分类、留证，但退出码恒 0（解耦）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wxpusher_notify  # noqa: E402

if len(sys.argv) < 5:
    print("Usage: send_wxpusher.py <apptoken> <uid> <title> <body>")
    sys.exit(1)

result = wxpusher_notify.send(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
print(f"推送结果: {result['kind']} (HTTP {result.get('http_status')} "
      f"code={result.get('code')} msg={result.get('msg')})")
sys.exit(0)  # 推送失败不影响心跳/调参主任务
