# -*- coding: utf-8 -*-
"""从 prompts/gateway_pro 生成 macOS 版提示词到 prompts/mac。

用法：python scripts/build_mac_prompt.py
生成：prompts/mac/system.md（含 {{streaming}}/{{push_to_talk}}/{{ask_first}} 标记，由运行时展开）、
      prompts/mac/tools.toml、prompts/mac/notes.toml
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "prompts" / "gateway_pro"
DST = ROOT / "prompts" / "mac"


def strip_not_admin_blocks(text: str) -> str:
    # 去掉 {{not_admin}}...{{/not_admin}} 块
    return re.sub(r"\{\{not_admin\}\}.*?\{\{/not_admin\}\}\n?", "", text, flags=re.S)


def adapt_windows_to_mac(text: str) -> str:
    # 常见快捷键替换
    text = text.replace("win+up", "ctrl+cmd+f")
    text = text.replace("win+r", "cmd+space")
    text = text.replace("alt+f4", "cmd+w")
    text = text.replace("ctrl+end", "cmd+down")
    text = text.replace("ctrl+l", "cmd+l")
    text = text.replace("ctrl+f", "cmd+f")
    text = text.replace("ctrl+s", "cmd+s")
    text = text.replace("ctrl+home", "cmd+up")
    text = text.replace('"keys":"ctrl"', '"keys":"cmd"')
    text = text.replace("按住 Ctrl", "按住 Command")
    text = text.replace("ctrl+", "cmd+")
    text = text.replace("alt+", "option+")
    text = text.replace("这台 Windows 电脑", "这台 macOS 电脑")
    text = text.replace("Windows 电脑", "macOS 电脑")
    text = text.replace("（若前文附带 `[Win焦点]`，标明了当前真实激活窗口与已开窗口）", "（若前文附带窗口焦点提示，标明了当前真实激活窗口）")
    text = text.replace(
        "像人那样打开程序：按 win、打名字、回车，一次做完。名字用这台电脑的开始菜单里的叫法。",
        "打开程序：名字用这台 Mac 上应用的名字（会自动用 open -a 启动）。",
    )
    text = text.replace("名字用这台电脑的开始菜单里的叫法", "名字用这台 Mac 上应用的名字")
    text = text.replace("从开始菜单打开一个程序。", "打开一个程序。")
    text = text.replace("程序在这台电脑的开始菜单里的叫法。", "程序在这台 Mac 上应用的名字。")
    text = text.replace("开始菜单", "聚焦搜索")
    return text


def main() -> None:
    DST.mkdir(parents=True, exist_ok=True)
    sys_md = (SRC / "system.md").read_text(encoding="utf-8")
    sys_md = strip_not_admin_blocks(sys_md)
    sys_md = adapt_windows_to_mac(sys_md)
    extra = (
        "\n# macOS 环境\n"
        "- 这台机器是 macOS。常用快捷键：cmd+l 聚焦浏览器地址栏、cmd+space 打开聚焦搜索、cmd+tab 切换应用、"
        "cmd+w 关闭窗口、cmd+q 退出应用、cmd+shift+g 在访达里“前往文件夹”、ctrl+cmd+f 全屏。\n"
        "- 触控板手势不可用，滚动、拖拽、右键都用 act 步骤表达。\n"
    )
    sys_md = sys_md.replace("\n# 动手\n", extra + "\n# 动手\n", 1)
    (DST / "system.md").write_text(sys_md, encoding="utf-8")

    tools = (SRC / "tools.toml").read_text(encoding="utf-8")
    tools = adapt_windows_to_mac(tools)
    (DST / "tools.toml").write_text(tools, encoding="utf-8")

    notes = (SRC / "notes.toml").read_text(encoding="utf-8")
    mac_notes = """

# ---- macOS 应用笔记（bundle id / 进程名匹配） ----
[apps."com.apple.finder"]
match = ["finder"]
note = "访达：cmd+shift+g 前往文件夹；cmd+shift+a 应用程序；cmd+delete 移到废纸篓；cmd+2 列表视图，cmd+1 图标视图，cmd+3 分栏视图。新建文件夹 cmd+shift+n。"

[apps."com.apple.Safari"]
match = ["safari", "com.apple.safari"]
note = "Safari：cmd+l 地址栏；cmd+t 新标签；cmd+w 关标签；cmd+r 刷新；cmd+[ 后退；cmd+] 前进；cmd+shift+[ 切换标签。"

[apps."com.google.Chrome"]
match = ["chrome", "com.google.chrome"]
note = "Chrome：cmd+l 地址栏；cmd+t 新标签；cmd+w 关标签；cmd+r 刷新；cmd+shift+t 恢复关闭的标签；cmd+option+i 开发者工具。"

[apps."com.apple.TextEdit"]
match = ["textedit", "com.apple.textedit"]
note = "文本编辑：cmd+n 新文稿，cmd+shift+t 切换纯文本/富文本，cmd+s 保存，cmd+f 查找。"

[apps."com.apple.Terminal"]
match = ["terminal", "com.apple.terminal"]
note = "终端：cmd+c 复制（需要先选中），cmd+v 粘贴，cmd+k 清屏，cmd+t 新标签；打字前确保窗口已聚焦。"
"""
    # 原 notes.toml 是 key = "..." 的扁平格式，追加的 [apps.*] 段不会被旧解析器使用，但读取无害
    (DST / "notes.toml").write_text(notes + mac_notes, encoding="utf-8")
    print("written", DST)


if __name__ == "__main__":
    main()
