你在 D:\PythonProject\muse-clone（分支 step3）继续开发 Wisp。

先完整读 docs/handoff-boss-browser.md，再读 docs/engineering-notes.md 第 38 节。从交接文档第 1 项开始，按顺序做到第 8 项，每完成一项就在交接文档里打勾。第 9 项需要用户登录 Boss，做不了就在交接文档里写清楚做到哪、卡在哪。

交接文档里"必须遵守的边界"一条都不能违反：
- 只读，不提供点击或输入；
- 不做任何反检测，不碰验证码；
- 只访问用户在白名单里加过的网站；
- 遇到验证就停下并通知用户；
- 不给 HR 发任何消息。

完成后全量测试必须通过（.venv\Scripts\python -m pytest -q，以及 node --test tests/js/*.mjs tests/js/*.cjs），然后 git commit 到 step3，不要 push。最后用中文简要总结：改了什么、测试结果、第 9 项的状态。
