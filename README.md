# SpecFuzz

AI 驱动的接口契约与语义模糊测试工具（基于 OpenAPI 3.x）。

## 项目进度

- [x] **阶段 1**：项目骨架、核心数据模型（`models.py`）、内置靶场（`demo_target/buggy_travel_app.py`）、OpenAPI 解析器（`parser.py`）
- [x] **阶段 2**：确定性规则变异器（`mutators/base.py`、`mutators/boundary.py`）、异步并发执行器（`runner.py`）、契约断言器（`checkers.py`）
- [ ] **阶段 3**：LLM 语义变异器 & AI 接口注入变异器
- [ ] **阶段 4**：HTML 报告、pytest 回归脚本导出 & CLI
- [ ] **阶段 5**：实战压测与覆盖率补齐

## 快速开始（阶段 1 & 阶段 2 验证）

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev,demo]"

# 2. 启动内置靶场（默认监听 127.0.0.1:8000）
uvicorn demo_target.buggy_travel_app:app --reload

# 3. 阶段 1：解析靶场 OpenAPI 文档并打印 EndpointSpec
python -m specfuzz.parser http://127.0.0.1:8000/openapi.json

# 4. 阶段 2：零 Token 消耗运行规则模糊测试（自动抓出除零 500、Schema 违约、慢查询）
python -m specfuzz.runner http://127.0.0.1:8000

# 5. 运行单元测试与代码检查
ruff check .
pytest -v
```
