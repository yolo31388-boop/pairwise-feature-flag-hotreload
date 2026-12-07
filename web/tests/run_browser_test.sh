#!/usr/bin/env bash
# 在真实 Headless Chrome/Edge 中运行 web/tests/browser-test.html，
# 验证 embed-channel 六项修复的真实 postMessage 运行时行为。
#
# 做法：用 WSL 的 python3 在 web/ 目录起静态服务器（绑定 0.0.0.0，
# WSL2 localhost 转发让 Windows 侧 Chrome 能访问 127.0.0.1），
# 再调用 Windows 版 Chrome 的 --headless --dump-dom，
# 从导出的 DOM 里解析 EMBED_TEST_DONE_* 标记与 PASS/FAIL 行。
#
# 用法： bash run_browser_test.sh [port]
set -u

PORT="${1:-8141}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEB_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DOM_OUT="/tmp/embed-browser-dom-${PORT}.html"
SERVER_LOG="/tmp/embed-http-${PORT}.log"
PROFILE_WIN='C:\Users\Public\embed-check\profile-bt-'"${PORT}"

CHROME=""
for candidate in \
  "/mnt/c/Program Files/Google/Chrome/Application/chrome.exe" \
  "/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe" \
  "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe" \
  "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe"; do
  if [ -x "$candidate" ]; then CHROME="$candidate"; break; fi
done

if [ -z "$CHROME" ]; then
  echo "SKIP: 未找到 Windows Chrome/Edge（WSL 互操作不可用）"
  exit 2
fi

echo "== web dir: $WEB_DIR"
echo "== browser: $CHROME"
echo "== port: $PORT"

# 清理可能占用端口的旧服务器（仅清理本脚本端口的 python http.server）。
pkill -f "http.server ${PORT} " 2>/dev/null || true
sleep 1

( cd "$WEB_DIR" && nohup python3 -m http.server "$PORT" --bind 0.0.0.0 >"$SERVER_LOG" 2>&1 & )
SERVER_PID=""
for _ in $(seq 1 30); do
  if curl -sf -o /dev/null "http://127.0.0.1:${PORT}/tests/browser-test.html"; then
    break
  fi
  sleep 0.5
done

if ! curl -sf -o /dev/null "http://127.0.0.1:${PORT}/tests/browser-test.html"; then
  echo "FAIL: 静态服务器未就绪，见 $SERVER_LOG"
  cat "$SERVER_LOG" || true
  pkill -f "http.server ${PORT} " 2>/dev/null || true
  exit 1
fi

echo "== running headless browser tests (virtual-time-budget=25000) =="
"$CHROME" \
  --headless=new \
  --disable-gpu \
  --no-sandbox \
  --no-first-run \
  --no-default-browser-check \
  --disable-extensions \
  --disable-background-networking \
  --disable-sync \
  --user-data-dir="$PROFILE_WIN" \
  --window-size=1280,1100 \
  --virtual-time-budget=25000 \
  --dump-dom \
  "http://127.0.0.1:${PORT}/tests/browser-test.html" >"$DOM_OUT" 2>/tmp/embed-chrome-${PORT}.err
CHROME_RC=$?

pkill -f "http.server ${PORT} " 2>/dev/null || true

echo "---- 测试结果行 ----"
grep -oE '(PASS|FAIL) \| [^<]*' "$DOM_OUT" | sed 's/<[^>]*>//g' || true
echo "--------------------"

TITLE="$(grep -oE '<title>[^<]*</title>' "$DOM_OUT" | head -1 | sed -E 's#</?title>##g')"
RESULT_ATTR="$(grep -oE 'data-embed-result="(pass|fail)"' "$DOM_OUT" | head -1)"
FAIL_LINES="$(grep -c 'class="fail"' "$DOM_OUT" || true)"
PASS_LINES="$(grep -c 'class="pass"' "$DOM_OUT" || true)"

echo "title=$TITLE"
echo "result-attr=$RESULT_ATTR pass-spans=$PASS_LINES fail-spans=$FAIL_LINES chrome-rc=$CHROME_RC"
echo "dom dump: $DOM_OUT"
[ -s /tmp/embed-chrome-${PORT}.err ] && tail -5 /tmp/embed-chrome-${PORT}.err || true

if [ "$TITLE" = "EMBED_TEST_DONE_PASS" ] && [ "$RESULT_ATTR" = 'data-embed-result="pass"' ] && [ "$FAIL_LINES" -eq 0 ]; then
  echo "BROWSER TESTS PASS ($PASS_LINES checks)"
  exit 0
fi

echo "BROWSER TESTS FAILED"
exit 1
