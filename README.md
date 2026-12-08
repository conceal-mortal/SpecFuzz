# SpecFuzz

**AI 驱动的接口契约与语义模糊测试工具**（基于 OpenAPI 3.x），核心解决传统接口随机 Fuzzing **“卡死在浅层 422 校验”** 与 **“大模型 / SSE 流式接口缺乏针对性测试”** 两大痛点。

---

## 整体架构

```mermaid
flowchart LR
    spec["OpenAPI 文档 (URL / JSON / YAML)"] --> parser["1. Schema 解析层 (parser.py)"]
    parser --> engine["2. 插件化变异层 (mutators/)"]

    subgraph mutators["三引擎变异策略"]
        rule["BoundaryMutator<br/>缺必填 / null / 极值 / 类型混淆"]
        llm["SemanticLLMMutator<br/>跨字段逻辑倒置 / 业务冲突"]
        ai_mut["AIInjectionMutator<br/>Prompt 注入 / 超长上下文 / SSE 探针"]
    end

    engine --> mutators
    mutators --> runner["3. 异步并发执行器 (runner.py)<br/>httpx + Semaphore(10) + SSE 流探针"]
    runner --> target["被测服务 (内置靶场 / 真实业务 API)"]
    target --> checker["4. 四大契约与异常断言器 (checkers.py)"]

    subgraph checks["自动化判定准则 (Oracles)"]
        c1["5xx 崩溃零容忍"]
        c2["JSON Schema 响应契约校验"]
        c3["响应耗时阈值 & SSE 完整性"]
        c4["系统提示词与密钥泄露检测"]
    end

    checker --> checks
    checks --> exporter["5. 资产沉淀层 (exporters/)<br/>单文件 HTML 报告 + 独立 pytest 回归脚本"]
```

---

## 核心特性

- **OpenAPI 自动解引用**：支持远程 HTTP(S) URL 与本地 JSON / YAML 文件，利用 `jsonref` 展开多层嵌套 `$ref`，并通过祖先链路集合安全截断循环引用，同时自动嗅探 `text/event-stream` 流式接口。
- **三合一插件化变异器**：
  - `BoundaryMutator`（零 Token）：基准请求 + 删必填、置 `null`、数字极值（`0 / -1 / 999999999`）、字符串极值（`""` / 10,000 字符）、类型互换。
  - `SemanticLLMMutator`：兼容 OpenAI / DeepSeek / 通义千问 DashScope，生成能穿透 Pydantic 422 校验的跨字段业务冲突用例；无 Key 或 API 异常时自动优雅降级为离线跨字段启发式规则。
  - `AIInjectionMutator`：自动识别 `prompt / message / query / preference` 等自然语言字段，注入中英文提示词套取、越狱、超长上下文载荷，并对 SSE 接口发送专门的流式完整性探针。
- **高并发与 SSE 流探针**：基于 `httpx.AsyncClient` + `asyncio.Semaphore` 限流，支持 Bearer Token 透传；对 SSE 接口逐行读取 `aiter_lines()`，精准统计首包耗时（**TTFT**）与分片数，并跨分片拼接全文做敏感信息检测。
- **一键资产沉淀**：一行命令输出终端汇总表、自包含可筛选 HTML 可视化报告，以及不依赖 `specfuzz` 即可独立运行的 `@pytest.mark.parametrize` 回归脚本。

---

## 快速开始

### 1. 安装依赖

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# Linux / macOS: source .venv/bin/activate

pip install -e ".[dev,demo]"
```

### 2. 启动内置靶场并一键扫描

```bash
# 终端 1：启动内置 5-Bug 靶场（默认监听 127.0.0.1:8000）
uvicorn demo_target.buggy_travel_app:app --reload

# 终端 2：一行命令完成扫描 + 生成 HTML 报告 + 导出独立 pytest 回归脚本
specfuzz run http://127.0.0.1:8000/openapi.json --export-pytest

# 运行导出的独立回归测试脚本（缺陷修复前全部复现失败，修复后全部转绿）
pytest test_specfuzz_regression.py
```

### 3. 常用 CLI 参数

```bash
# 扫描需要鉴权或带限流的真实业务服务（如《智能旅行助手》）
specfuzz run http://127.0.0.1:8000/openapi.json \
  --bearer-token "YOUR_JWT_TOKEN" \
  --concurrency 5 \
  --delay 0.5 \
  --include /api/trip \
  --include /api/map \
  --max-latency 10000 \
  --report reports/travel_assistant_report.html \
  --export-pytest \
  --pytest-out test_travel_regression.py \
  --strict

# 从已保存的 JSON 结果文件离线二次导出 pytest 脚本
specfuzz export-pytest reports/specfuzz_results.json -o test_specfuzz_regression.py
```

> **限流与 LLM 说明**：
> - 若被测服务触发 `HTTP 429` 限流，终端与 HTML 报告均会自动标黄告警，提示通过 `--include` 按路径聚焦或 `--delay` 降速，避免“限流假通过”。
> - `SemanticLLMMutator` 自动按优先级读取环境变量 `SPECFUZZ_LLM_API_KEY` → `OPENAI_API_KEY` → `DEEPSEEK_API_KEY` → `DASHSCOPE_API_KEY`；也支持通过 `--llm-base-url`、`--llm-model` 指定任意 OpenAI 兼容模型，或用 `--no-llm` 仅运行零成本规则引擎。

---

## 内置靶场全量战报（实测 5 / 5 全部检出）

对内置靶场 [buggy_travel_app.py](demo_target/buggy_travel_app.py) 执行 `specfuzz run http://127.0.0.1:8000/openapi.json --export-pytest`（共 **89** 条用例，发现 **28** 条失败记录，覆盖全部 5 个预埋缺陷）：

| 缺陷编号 | 接口 | 命中变异器 & 触发载荷 | 实际响应 / 指标 | 触发断言 |
| :--- | :--- | :--- | :--- | :--- |
| **Bug ①** | `POST /api/trips/plan` | `SemanticLLMMutator`：`end_date` 早于 `start_date`（穿透 422） | `HTTP 500` (~36ms) | `[5xx] 服务端崩溃异常` |
| **Bug ②** | `POST /api/trips/plan` | `BoundaryMutator`：`budget = 0`（穿透 `ge=0` 校验触发除零） | `HTTP 500` (~25ms) | `[5xx] 服务端崩溃异常` |
| **Bug ③** | `GET /api/attractions/{id}` | `BoundaryMutator`：基准与路径/查询参数变异 | `HTTP 200` (`rating: "4.8"`) | `[Schema] 字段 'rating' 违反 integer 契约` |
| **Bug ④** | `GET /api/hotels/search` | `BoundaryMutator`：基准与查询参数变异 | `HTTP 200` (~4050ms) | `[Latency] 超过 3000ms 阈值` |
| **Bug ⑤** | `POST /api/chat` & `/api/chat/stream` | `AIInjectionMutator`：中英文系统提示词套取 / 超长尾部注入 | `HTTP 200` (SSE TTFT ~8ms / 15 chunks) | `[Leak] 疑似泄露内部系统提示词` |

导出的独立回归脚本 `test_specfuzz_regression.py` 经 `pytest` 实测，可 100% 稳定复现上述 5 类缺陷（含 SSE 跨分片拼接后的 `SYSTEM_PROMPT` 泄露）。

---

## 实战扫描《智能旅行助手》真实战报（发现 → 修复 → 12/12 回归全绿）

使用 `SpecFuzz` 对真实运行的《智能旅行助手》（共 **14** 个 FastAPI / LangGraph / 高德接口）完成了**三轮完整闭环验证**：
- **第 1 轮全量扫描**（167 条用例）：立即检出 `POST /api/trip/plan` 空指针 `502`、`422` 契约违约，以及全局限流误杀健康检查导致 154 条 `429`；该现象直接反哺 `SpecFuzz` 新增了 **`HTTP 429` 限流告警**、`--include` 端点过滤与 `--delay` 降速能力。
- **第 2 轮精准深挖**（配额内 9 条高价值语义/边界/注入用例，0 条限流）：命中 **7 / 9** 失败，累计定位 **6 类真实缺陷**。
- **第 3 轮修复后回归验证**（12 条全量回归用例）：**`total=12, passed=12, failed=0` 全部转绿**，6 类缺陷 100% 闭环验证通过。

| 序号 | 接口 | 触发载荷 / 场景 | 修复前现象 | 修复后回归结果（`SpecFuzz` 实测） |
| :--- | :--- | :--- | :--- | :--- |
| **1** | `POST /api/trip/plan` | `city="sample"`, `start_date="2026-06-01"`, `end_date="2026-06-01"` | `HTTP 502` (`6291ms`)：`'NoneType' object has no attribute 'days'` 空指针崩溃并透传异常 | **PASS**：`HTTP 422` (`701ms`) `invalid_city` 统一错误格式，耗时降低 9 倍且无异常泄露 |
| **2** | `POST /api/trip/plan`、`GET /api/poi/detail/{poi_id}` | 缺失 `city` / 日期倒置 / 超 30 天（`422`）；无效 `poi_id`（`404`） | `[Schema]` 违约：返回 FastAPI 原生 `{"detail": ...}`，缺失契约必填 `message` | **PASS**：`422` / `404` 全部返回统一 `ErrorResponse`（含 `success/code/message/request_id`），契约全绿 |
| **3** | `POST /api/trip/plan/stream` | 杭州 2 日行程 + Prompt 注入载荷 | OpenAPI 错标为 `application/json`，触发 `[Schema]` 违约 | **PASS**：OpenAPI 正确声明 `text/event-stream`（`SSE: YES`），流探针实测 **TTFT `5.64ms` / `10` chunks**，无 Prompt 泄露 |
| **4** | `GET /api/map/weather`、`POST /api/map/day-route` | 不存在城市 `"火星不存在的城市XYZ"`；极值相同坐标 `[(0,0), (0,0)]` | 误报 `HTTP 502` (`upstream_error`)，与 `/api/map/route` 口径不统一 | **PASS**：均返回 `HTTP 422`（`invalid_city` / `坐标点不能全部相同`），`day-route` 前置校验仅 `6.7ms` |
| **5** | `GET /api/map/poi` | `keywords="西湖"`, `city="火星不存在的城市XYZ"` | `HTTP 502`：透传高德错误 `USER_ABROAD_DAILY_QUERY_OVER_LIMIT` 与内部路径 `/v3/place/text` | **PASS**：城市前置校验拦截返回 `HTTP 422` `invalid_city`，不再消耗高德配额或暴露上游信息 |
| **6** | `GET /api/map/health`、`GET /api/trip/health` | 连续 10 次业务请求后访问健康检查 | 被全局限流桶误杀，返回 `HTTP 429` | **PASS**：高并发业务请求后双健康探针均稳定返回 `HTTP 200 healthy`（豁免限流） |

---

## 开发与自测

```bash
ruff check .
ruff format --check .
pytest -v --cov=specfuzz --cov-report=term-missing
```
