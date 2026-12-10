你在 D:\PythonProject\muse-clone（分支 step3）继续开发 Wisp。

先读 docs/handoff-browser-extension.md（本轮任务），再读 docs/handoff-boss-browser.md 里"必须遵守的边界"、docs/handoff-boss-browser-2.md，以及 docs/engineering-notes.md 第 38–40 节。

按交接文档 3 做：
1. 做一个只读的 Wisp 浏览器扩展：只能"开标签页、读文字、关标签页"，加上配对；
2. Wisp 读取页面时按顺序尝试：扩展 → Playwright → 前台模式；
3. 修好"发消息后要先压缩对话、卡三分半才开始回复"的问题。

边界一条都不能违反：
- 不做反检测，不碰验证码；
- 不点沟通、投递、发送等按钮，不给 HR 发消息；
- 网站只能由用户添加和授权；
- 扩展不读 cookie、密码、浏览记录。

全量测试通过后（.venv\Scripts\python -m pytest -q，以及 node --test tests/js/*.mjs tests/js/*.cjs），git commit 到 step3，不要 push。

最后用中文总结：
- 改了什么；
- 测试结果；
- 用户要做的安装和配对步骤；
- 哪些需要用户在场实测。
