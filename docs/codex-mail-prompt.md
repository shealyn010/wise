在 D:\PythonProject\muse-clone 的 step3 分支上，按 docs/handoff-mail.md 末尾「Next: push on arrival (IMAP IDLE) + multiple mailboxes」完成 Part A（IMAP IDLE 实时推送）和 Part B（多邮箱）。先读 README 的安全模型和 docs/handoff-mail.md 全文。
规则：每个 Part 单独提交；`uv run pytest -q` 必须全绿才提交；只用标准库 imaplib，不安装任何包；不要填写或伪造任何授权码/密码；不要 push，不要切换或修改其他分支；不要停止或启动用户正在运行的 Wisp 桌面端。
最后用中文简短报告：每个 Part 的提交号、测试数量、没能验证的地方（真实邮箱登录需要用户自己的授权码）。
