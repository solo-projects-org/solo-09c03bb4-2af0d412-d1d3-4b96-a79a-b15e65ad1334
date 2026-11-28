#!/usr/bin/env bash
# 端到端试跑：读数补录/更正 + 装车单整批替换 + 轮对走行公里/待核查询。
# 用法: BASE=http://localhost:8000 bash scripts/demo.sh
set -u
BASE="${BASE:-http://localhost:8000}"
PY="$(command -v python3 || true)"

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
# 发请求并美化输出: method path [json-body]
req() {
  local method="$1" path="$2" body="${3:-}"
  printf '\n--> %s %s\n' "$method" "$path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -X "$method" "$BASE$path"
  fi | { [ -n "$PY" ] && "$PY" -m json.tool 2>/dev/null || cat; }
  echo
}

say "0. 健康检查"
req GET /health

say "1. 补机车累计公里读数（装车 4 个时刻）"
# 用 | 作分隔符，避免时间戳里的冒号被 shell 参数展开误切
for pair in "2026-01-01T08:00:00Z|1000" "2026-01-03T08:00:00Z|1520.5" \
            "2026-01-05T08:00:00Z|1520.5" "2026-01-07T08:00:00Z|1700"; do
  ts="${pair%%|*}"; km="${pair##*|}"
  req PUT /readings "{\"locomotive\":\"DF4-1001\",\"read_at\":\"$ts\",\"km\":$km}"
done

say "2. 装车单整批替换（轮对 WS-777 两段，首尾相接 T3；WS-888 一段在另一轮位）"
req PUT /orders/batch '{
  "orders": [
    {"order_no":"MO-1001","locomotive":"DF4-1001","wheel_pos":"L1","wheelset_id":"WS-777",
     "loaded_at":"2026-01-01T08:00:00Z","unloaded_at":"2026-01-03T08:00:00Z"},
    {"order_no":"MO-1002","locomotive":"DF4-1001","wheel_pos":"L1","wheelset_id":"WS-777",
     "loaded_at":"2026-01-03T08:00:00Z","unloaded_at":"2026-01-07T08:00:00Z"},
    {"order_no":"MO-1003","locomotive":"DF4-1001","wheel_pos":"R1","wheelset_id":"WS-888",
     "loaded_at":"2026-01-02T00:00:00Z","unloaded_at":"2026-01-06T00:00:00Z"}
  ]
}'

say "3. 查轮对 WS-777 历次装车（520.5 + 179.5 = 700 km，无待核）"
req GET /wheelsets/WS-777/history

say "4. 更正装车时刻读数（T1: 1000 -> 1100），无需重扫装车单（合计变为 600）"
req PUT /readings '{"locomotive":"DF4-1001","read_at":"2026-01-01T08:00:00Z","km":1100}'
req GET /wheelsets/WS-777/history

say "5. 卸车端读数缺失 -> 列出缺哪端，该单不计公里"
req PUT /orders/batch '{
  "orders": [
    {"order_no":"MO-1001","locomotive":"DF4-1001","wheel_pos":"L1","wheelset_id":"WS-777",
     "loaded_at":"2026-01-01T08:00:00Z","unloaded_at":"2026-01-09T08:00:00Z"}
  ]
}'
req GET /wheelsets/WS-777/history

say "6. 表值倒退 -> 列为 km_regression，负差值照常计入"
req PUT /readings '{"locomotive":"DF4-1001","read_at":"2026-01-09T08:00:00Z","km":1050}'
req GET /wheelsets/WS-777/history

say "7. 重叠台账被拒（409），原台账不动，继续供数"
req PUT /orders/batch '{
  "orders": [
    {"order_no":"MO-2001","locomotive":"DF4-1001","wheel_pos":"L1","wheelset_id":"WS-777",
     "loaded_at":"2026-01-01T08:00:00Z","unloaded_at":"2026-01-05T08:00:00Z"},
    {"order_no":"MO-2002","locomotive":"DF4-1001","wheel_pos":"L1","wheelset_id":"WS-777",
     "loaded_at":"2026-01-03T08:00:00Z","unloaded_at":"2026-01-08T08:00:00Z"}
  ]
}'
req GET /wheelsets/WS-777/history

say "完成。"
