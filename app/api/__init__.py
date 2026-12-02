"""HTTP 路由包：会话、附件上传和看图分析（docs/web-migration.md 6.1）。

路由模块各自导出 router，由 app/main.py 的 create_app 注册。
本包不包含 SSE 对话、沙箱和任务路由，这些在后续工作中添加。
"""
