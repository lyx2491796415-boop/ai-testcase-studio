# 测例工坊（AI Testcase Studio）

[![Tests](https://github.com/lyx2491796415-boop/ai-testcase-studio/actions/workflows/test.yml/badge.svg)](https://github.com/lyx2491796415-boop/ai-testcase-studio/actions/workflows/test.yml)

把一段功能需求变成可编辑、可导出的测试用例，并支持执行批次、缺陷跟踪与测试报告。

## 功能

- 输入需求，调用通义千问生成测试用例（显式设置 `AI_TESTCASE_MOCK=1` 时走 mock）
- 用例复核、编辑、导出 CSV、整单导入
- 创建执行批次、录入通过/失败/阻塞结果
- 失败用例登记缺陷，复测通过后关闭
- 测试报告与通过率趋势

## 安装

```bash
python -m pip install -r requirements-dev.txt
python -m playwright install chromium
```

`requirements-dev.txt` 包含运行依赖与测试依赖（pytest、playwright）；只部署不跑测试装 `requirements.txt` 即可。

## 配置

复制 `.env.example` 为 `.env`，填入 `DASHSCOPE_API_KEY`。

未配置 Key 时必须显式设置 `AI_TESTCASE_MOCK=1` 才走 mock 生成；什么都不配时生成用例会返回 400。

## 运行

```bash
python app.py
```

访问 http://127.0.0.1:5000 。`python app.py` 默认不开调试模式；本地调试时用 `FLASK_DEBUG=1 python app.py` 开启。

开发时换端口：

```bash
flask --app 'app:create_app()' run --port 5003
```

`flask` 命令仅用于开发调试；生产环境应把 `app:create_app()` 交给 WSGI 服务器（如 gunicorn、waitress）托管。

## Docker 部署

```bash
docker build -t testcase-studio .
docker run -d --name testcase-studio -p 8000:8000 \
  -v "$PWD/instance:/app/instance" \
  -e DASHSCOPE_API_KEY=你的Key \
  -e FLASK_SECRET_KEY=一串随机字符 \
  -e APP_USERNAME=admin \
  -e APP_PASSWORD=你的登录密码 \
  testcase-studio
```

访问 http://127.0.0.1:8000 。`instance` 卷保存 SQLite 数据库；`APP_PASSWORD` 不传（或为空）时开放访问，传了即启用单用户登录门禁。登出：浏览器访问 `/logout`。

安全提示：Windows 本地部署时，自动生成的 `instance/secret_key` 受系统权限模型限制（可能对同机其他用户可读），建议显式设置 `FLASK_SECRET_KEY`；Linux/Docker 下文件权限为 0o600。容器以单 worker 多线程运行，保证登录限频与会话吊销的进程内状态跨请求一致。

## 测试

```bash
python -m pytest -q
```

浏览器测试（Playwright）：缺少 playwright 包或浏览器时，本地会跳过；设 `CI=1` 时，两种情况都会直接报错（CI 必须运行浏览器测试）。
CI：每次推送到 main（或提交 PR），GitHub Actions 自动安装依赖与 Chromium 并跑全量测试，状态见上方徽章。

## MCP 接入

项目自带 MCP Server（`mcp_server.py`），可在支持 MCP 的 AI 客户端（Claude Desktop、Cursor 等）里直接调用：生成用例、列项目、查用例明细、查缺陷、拿执行报告。

```json
{
  "mcpServers": {
    "testcase-studio": {
      "command": "python",
      "args": ["/绝对路径/ai-testcase-studio/mcp_server.py"]
    }
  }
}
```

数据默认与网页版共用同一 SQLite；可用环境变量 `MCP_DATABASE` 指向独立副本。生成工具按 `.env` 的 `DASHSCOPE_API_KEY` 调用百炼，或设 `AI_TESTCASE_MOCK=1` 走 mock。
注意：网页的登录门禁管不到 MCP——MCP 是本机进程，能启动它的人本就能直接读数据库。HTTPS 部署时设 `SESSION_COOKIE_SECURE=1` 打开会话 Cookie 的 Secure 标记。
