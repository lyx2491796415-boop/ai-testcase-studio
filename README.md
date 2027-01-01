# 测例工坊（AI Testcase Studio）

把一段功能需求变成可编辑、可导出的测试用例，并支持执行批次、缺陷跟踪与测试报告。

## 功能

- 输入需求，调用通义千问生成测试用例（未配置 Key 时可走 mock）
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

复制 `.env.example` 为 `.env`，填入 `DASHSCOPE_API_KEY`。未配置时设置 `AI_TESTCASE_MOCK=1` 走 mock 生成。

## 运行

```bash
python app.py
```

访问 http://127.0.0.1:5000 。

## 测试

```bash
python -m pytest -q
```

浏览器测试（Playwright）在未安装浏览器时本地自动跳过，CI 环境（`CI=1`）必须运行。