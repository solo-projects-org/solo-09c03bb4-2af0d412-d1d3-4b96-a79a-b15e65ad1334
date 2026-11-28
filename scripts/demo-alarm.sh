#!/usr/bin/env bash
# 告警反查试跑：告警表值落在换装前后的情形。
# 用法: BASE=http://localhost:8000 bash scripts/demo-alarm.sh
# 说明: 脚本会整批替换装车单台账（PUT /orders/batch 是整批替换语义），
#       故先把三台机车的读数与装车单一次备齐，再做反查。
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

# 读数:
#  DF4-3003: 06-01 20000, 06-02 20500, 06-03 21000（每天 500 km）
#  DF4-4004: 06-01 30000, 06-03 31000（48h 共 1000 km）
#  DF4-5005: 06-01 10000, 06-02 12400（24h 走满 2400 km，等于 100 km/h）
readings() {
  local loco="$1"; shift
  for pair in "$@"; do
    local ts="${pair%%|*}" km="${pair##*|}"
    req PUT /readings \
      "{\"locomotive\":\"$loco\",\"read_at\":\"$ts\",\"km\":$km}"
  done
}

# 每台机车在 06-02 00:00 换一次轮对（前一单卸、后一单装，首尾相接）。
order_pair() {
  local loco="$1" no_a="$2" ws_a="$3" no_b="$4" ws_b="$5" end="$6"
  cat <<JSON
    {"order_no":"$no_a","locomotive":"$loco","wheel_pos":"L1",
     "wheelset_id":"$ws_a","loaded_at":"2026-06-01T00:00:00Z",
     "unloaded_at":"2026-06-02T00:00:00Z"},
    {"order_no":"$no_b","locomotive":"$loco","wheel_pos":"L1",
     "wheelset_id":"$ws_b","loaded_at":"2026-06-02T00:00:00Z",
     "unloaded_at":"$end"}
JSON
}

trace() {
  local loco="$1" alarm="$2" speed="$3" from="$4" to="$5"
  req POST /alarms/trace "{
    \"locomotive\":\"$loco\",\"alarm_km\":$alarm,\"max_speed_kmh\":$speed,
    \"from_read_at\":\"$from\",\"to_read_at\":\"$to\"
  }"
}

say "0. 健康检查"
req GET /health

say "1. 补读数（每台机车分开，均为已有读数，可作查询范围端点）"
readings DF4-3003 "2026-06-01T00:00:00Z|20000" \
                  "2026-06-02T00:00:00Z|20500" \
                  "2026-06-03T00:00:00Z|21000"
readings DF4-4004 "2026-06-01T00:00:00Z|30000" \
                  "2026-06-03T00:00:00Z|31000"
readings DF4-5005 "2026-06-01T00:00:00Z|10000" \
                  "2026-06-02T00:00:00Z|12400"

say "2. 装车单整批替换：三台机车都在 06-02 00:00 换轮对"
req PUT /orders/batch "{
  \"orders\": [
$(order_pair DF4-3003 MO-3001 WS-AAA MO-3002 WS-BBB 2026-06-03T00:00:00Z),
$(order_pair DF4-4004 MO-4001 WS-CCC MO-4002 WS-DDD 2026-06-03T00:00:00Z),
$(order_pair DF4-5005 MO-5001 WS-EEE MO-5002 WS-FFF 2026-06-03T00:00:00Z)
  ]
}"

say "3. DF4-3003 告警 20250（换装前）：候选时段落在 WS-AAA 装车期内 -> 必查"
trace DF4-3003 20250 100 2026-06-01T00:00:00Z 2026-06-03T00:00:00Z

say "4. DF4-3003 告警 20750（换装后）：候选时段落在 WS-BBB 装车期内 -> 必查"
trace DF4-3003 20750 100 2026-06-01T00:00:00Z 2026-06-03T00:00:00Z

say "5. DF4-3003 告警 20500（恰为 06-02 读数、也是换装时刻的表值）：
    单调不降且允许停车 -> 候选 [06-01 05:00, 06-02 19:00] 横跨换装点。
    前单命中片段在 06-02 00:00 被卸车截断（end_exclusive=true），
    后单从换装点起算；两轮对各只覆盖一段 -> 均为 possible"
trace DF4-3003 20500 100 2026-06-01T00:00:00Z 2026-06-03T00:00:00Z

say "6. DF4-4004 告警 30400（换装前后都可能）：候选时段跨换装点 -> 均 possible"
trace DF4-4004 30400 100 2026-06-01T00:00:00Z 2026-06-03T00:00:00Z

say "7. DF4-3003 限速压到 10 km/h：500 km/24h 需 20.8 km/h，区段待核；
    06-02 00:00 的实测值仍作为单点候选命中（但有待核区段 -> possible）"
trace DF4-3003 20500 10 2026-06-01T00:00:00Z 2026-06-03T00:00:00Z

say "8. DF4-5005 告警 12400（24h 恰好走满 2400 km）：
    最早/最晚都落在 06-02 00:00 -> 单点候选（start == end）；
    换装时刻装车含起点、卸车不含终点 -> 只命中 WS-FFF"
trace DF4-5005 12400 100 2026-06-01T00:00:00Z 2026-06-02T00:00:00Z

say "9. 范围端点不是已有读数 -> 422"
trace DF4-3003 20250 100 2026-06-01T00:00:00Z 2026-06-02T12:00:00Z

say "完成。"
