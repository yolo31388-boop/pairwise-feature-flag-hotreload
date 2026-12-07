"""web/ 浏览器运行时资产的静态契约检查。

真实浏览器行为由 ``web/tests/run_browser_test.sh``（Headless Chrome）验证；
这里在 pytest 内保证 JS 资产齐全且六项修复的关键机制都在运行时代码中落地，
并在有 Node 可用时做 ``node --check`` 语法校验。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "web"

JS_FILES = [
    WEB / "embed-channel.js",
    WEB / "parent.js",
    WEB / "embed.js",
    WEB / "tests" / "browser-test.js",
]

HTML_FILES = [
    WEB / "parent.html",
    WEB / "embed.html",
    WEB / "tests" / "browser-test.html",
    WEB / "styles.css",
    WEB / "tests" / "run_browser_test.sh",
]

# 六项修复在 embed-channel.js 中必须出现的机制标记。
MECHANISM_MARKERS = [
    # 协议六类消息
    'READY: "EMBED:READY"',
    'CONFIG: "EMBED:CONFIG"',
    'CONFIG_ACK: "EMBED:CONFIG_ACK"',
    'HEIGHT_UPDATE: "EMBED:HEIGHT_UPDATE"',
    'ROUTE_CHANGE: "EMBED:ROUTE_CHANGE"',
    'AUTH_STATE: "EMBED:AUTH_STATE"',
    # 修复 1：握手缓存 + 重发
    "pendingConfig",
    "_onConfigAck",
    "RETRANSMIT_TICKS",
    # 修复 2：白名单 + 来源校验 + 禁用 '*' targetOrigin 的安全约定
    "OriginWhitelist",
    "normalizeOrigin",
    "source_mismatch",
    "origin_not_allowed",
    # 修复 3：最新覆盖
    "LatestSlot",
    "requestAnimationFrame",
    # 修复 4：高度变更阈值 + ResizeObserver + 父页撑高
    "HeightTracker",
    "ResizeObserver",
    "iframe.style.height",
    # 修复 5：独立会话 + Cookie 拦截
    "PartitionedSession",
    "CookieGate",
    "thirdPartyBlocked",
    # 修复 6：路由变化通知
    "Router",
    "navigate",
]


@pytest.mark.parametrize("path", JS_FILES + HTML_FILES)
def test_web_asset_exists_and_nonempty(path: Path):
    assert path.is_file(), f"缺少 web 资产: {path}"
    assert path.stat().st_size > 100, f"资产内容过小: {path}"


def test_channel_js_implements_all_six_fixes():
    text = (WEB / "embed-channel.js").read_text(encoding="utf-8")
    missing = [marker for marker in MECHANISM_MARKERS if marker not in text]
    assert not missing, f"embed-channel.js 缺少机制标记: {missing}"
    # 安全红线：所有通道级发送都传显式白名单来源；底层 sink 仅在调用方
    # 完全未给 targetOrigin 时才回退 "*"（通道类方法不会走到该分支）。
    assert "targetWindow.postMessage(env, targetOrigin || \"*\")" in text
    assert "this.post(this.iframe.contentWindow, this.childOrigin, TYPES.CONFIG" in text
    assert "self.post(global.parent, self.parentOrigin, TYPES.ROUTE_CHANGE" in text
    assert "this.post(global.parent, this.parentOrigin, TYPES.READY" in text
    # 不允许出现直接以 "*" 为 targetOrigin 的通道发送。
    assert '.postMessage(env, "*")' not in text


def test_demo_pages_wire_channel():
    parent_html = (WEB / "parent.html").read_text(encoding="utf-8")
    embed_html = (WEB / "embed.html").read_text(encoding="utf-8")
    assert "embed-channel.js" in parent_html and "parent.js" in parent_html
    assert "embed-channel.js" in embed_html and "embed.js" in embed_html
    parent_js = (WEB / "parent.js").read_text(encoding="utf-8")
    embed_js = (WEB / "embed.js").read_text(encoding="utf-8")
    assert "new EC.ParentChannel" in parent_js
    assert "new EC.ChildChannel" in embed_js
    # 父页必须在挂载监听器之后才设置 iframe.src（消除 READY 竞态）。
    assert parent_js.index("new EC.ParentChannel") < parent_js.index("iframe.src =")


def _node_check() -> tuple[str | None, str | None]:
    """返回 (node 可执行文件, 调用方式)；优先 WSL node，其次 Windows node.exe。"""
    node = shutil.which("node")
    if node:
        return node, "wsl"
    win_node = "/mnt/c/Program Files/nodejs/node.exe"
    if Path(win_node).is_file():
        return win_node, "win"
    return None, None


def test_js_syntax_check_with_node():
    node, kind = _node_check()
    if node is None:
        pytest.skip("环境中没有 Node，跳过 JS 语法检查（浏览器测试会实际加载）")
    import tempfile

    with tempfile.TemporaryDirectory(prefix="embed-jscheck-") as tmp:
        tmp_path = Path(tmp)
        for src in JS_FILES:
            if kind == "win":
                # Windows node 不认识 WSL 路径：复制到 /mnt/c 下的临时目录再检查。
                win_tmp = Path("/mnt/c/Users/Public/embed-check/jscheck-pytest")
                win_tmp.mkdir(parents=True, exist_ok=True)
                dst = win_tmp / src.name
                dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
                proc = subprocess.run(
                    [node, "--check", f"C:\\Users\\Public\\embed-check\\jscheck-pytest\\{src.name}"],
                    capture_output=True, text=True, timeout=60,
                )
            else:
                proc = subprocess.run(
                    [node, "--check", str(src)],
                    capture_output=True, text=True, timeout=60,
                )
            assert proc.returncode == 0, (
                f"node --check 失败: {src.name}\n{proc.stderr or proc.stdout}"
            )
