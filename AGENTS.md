在这个 Windows 项目中，先读 SKILL.md 和 references/schedule.md。用项目根目录的 .venv\Scripts\python.exe -X utf8 运行 Python 命令。用户可以在 Codex 聊天中查看队列、指定项目，并查看成图和回执。
查询队列使用 .\.venv\Scripts\python.exe -X utf8 scripts\repaint_queue.py poll。测试环境在 poll 前加 --env test。poll 仅查询；报告可领取项目与本机可续跑的轮次。旧轮次从 Mac 切换前需核对来源机器的 dispatch、scope 和实际持锁状态。

Windows 正式服项目执行对话使用 gpt-6.2-astra、high。调度器创建新执行对话和唤回已有执行对话时，显式传入 model="gpt-6.2-astra"、thinking="high"。调度对话沿用 xhigh。派单前读取 references/schedule.md。
