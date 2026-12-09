你在 D:\PythonProject\muse-clone（分支 step3）继续开发 Wisp。

先读 docs/handoff-boss-browser-2.md，再读 docs/handoff-boss-browser.md 里"必须遵守的边界"，然后读 docs/engineering-notes.md 第 38、39 节和"补"那一节。

工作区里有 Claude 还没提交的改动，测试是全过的。保留这些改动，和你这一轮的工作一起提交。

按交接文档 2 的第 1–6 条逐条修，每修完一条打一个勾。边界一条都不能违反：
- 不做任何反检测，不碰验证码；
- 不点沟通、投递、发送这类按钮，不给 HR 发消息；
- 网站只能由用户添加。

全量测试通过（.venv\Scripts\python -m pytest -q，以及 node --test tests/js/*.mjs tests/js/*.cjs）后，git commit 到 step3，不要 push。最后用中文总结：改了什么、测试结果、哪些需要用户在场才能实测。
