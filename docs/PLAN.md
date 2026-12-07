# SpecFuzz 项目规划：AI 驱动的接口契约与语义模糊测试工具

> [!IMPORTANT]
> **核心定位与防穿帮原则**：本项目专为「测试开发 / AI 应用测试」岗位打造。总代码量严格控制在 **1,200 ~ 1,800 行 Python** 以内，拒绝过度复杂的微服务与冗余前端，做到**每一个模块你都能在 10 分钟内看懂并向面试官讲清源码**。

---

## 一、 整体架构设计

系统借鉴了 `Schemathesis` 的契约断言思想与 `CATS` 的插件化变异器架构，核心解决**“纯随机数据卡死在浅层 422 校验”**与**“大模型/SSE 接口缺乏针对性测试”**两大痛点。

```mermaid
flowchart LR
    spec["OpenAPI 文档 (JSON / YAML)"] --> parser["1. Schema 解析层 ($ref 展开与端点提取)"]
    parser --> engine["2. 双引擎变异层 (Mutators)"]

    subgraph mutators["插件化变异策略"]
        rule["规则变异器 (空值 / 越界 / 类型混淆)"]
        llm["LLM 语义变异器 (跨字段冲突 / 极端业务值)"]
        ai_mut["AI 接口专属变异器 (Prompt 注入 / 超长上下文)"]
    end

    engine --> mutators
    mutators --> runner["3. 异步执行器 (httpx 并发限流 + SSE 流探针)"]
    runner --> target["被测服务 (内置靶场 / 智能旅行助手)"]
    target --> checker["4. 契约与异常断言层 (Checkers)"]

    subgraph checks["自动化判定准则 (Oracles)"]
        c1["5xx 崩溃零容忍"]
        c2["JSON Schema 响应契约一致性"]
        c3["响应耗时与 SSE 流完整性"]
        c4["敏感信息与系统提示词泄露检测"]
    end

    checker --> checks
    checks --> exporter["5. 资产沉淀层 (HTML 报告 + 一键导出 pytest 脚本)"]
```

---

## 二、 技术栈选型（轻量、主流、好解释）

| 模块 | 选型 | 为什么选它（面试理由） |
| :--- | :--- | :--- |
| **CLI 与交互** | `Typer` + `Rich` | 现代 Python 命令行标配，终端进度条与统计表格极美观，适合放 GitHub 截图 |
| **文档解析与契约校验** | `PyYAML` + `jsonref` + `jsonschema` | 用 `jsonref` 自动展开 OpenAPI 里的 `$ref` 引用，用标准 `jsonschema` 校验返回包契约 |
| **HTTP 与流式客户端** | `httpx` (`AsyncClient`) | 原生支持 `asyncio` 并发控制（`Semaphore`）与 SSE 流式分片读取（`aiter_lines`） |
| **LLM 结构化生成** | `OpenAI SDK` (兼容 DeepSeek/通义) + `Pydantic` | 直接用 Structured Outputs / JSON Mode 输出强类型测试用例列表，无需手写复杂正则解析 |
| **报告与代码生成** | `Jinja2` | 一套模板生成单文件自包含 HTML 可视化报告，另一套模板把失败请求渲染成独立可跑的 `pytest` 文件 |
| **自测保障** | `pytest` + `respx` | 与你简历技能栈完全一致，工具自身核心逻辑覆盖率做到 85%+ |

> [!TIP]
> **为什么不强行上 Vue 3 前后端分离？**
> 专业测开工具（如 `Schemathesis`、`Locust`、`Allure`）最地道的形式就是 **CLI 一行命令启动 + 产出一份精美的单文件 HTML 交互报告**。省去前端联调时间，把精力集中在核心测试引擎上，面试官反而觉得更专业。

---

## 三、 精简目录结构（共约 12 个核心文件）

```text
specfuzz/
├── pyproject.toml              # 依赖管理与 CLI 入口注册 (执行 specfuzz run ...)
├── README.md                   # 架构图、快速开始、在《智能旅行助手》抓出真 Bug 的战报
├── src/
│   └── specfuzz/
│       ├── cli.py              # 命令行入口 (run / export-pytest 子命令)
│       ├── models.py           # 全局核心 Pydantic 数据模型 (3 个类定乾坤)
│       ├── parser.py           # 读取 openapi.json，展开 $ref，提取 EndpointSpec
│       ├── mutators/           # 【核心亮点 1】插件化变异器目录 (策略模式)
│       │   ├── base.py         # BaseMutator 抽象基类
│       │   ├── boundary.py     # 确定性规则：缺必填、null、极值、超长字符串、类型混淆
│       │   ├── semantic_llm.py # LLM 语义：跨字段逻辑倒置(如返程早于出发)、业务边缘值
│       │   └── ai_injection.py # AI 接口专属：Prompt 越狱注入、系统提示词诱导、SSE 探针
│       ├── runner.py           # 基于 httpx + asyncio.Semaphore 的异步并发发包器
│       ├── checkers.py         # 【核心亮点 2】4 大断言器 (5xx / Schema / 耗时 / 泄露检测)
│       └── exporters/          # 【核心亮点 3】结果沉淀
│           ├── html_report.py  # 生成可视化统计与请求/响应详情对照 HTML
│           └── pytest_gen.py   # 将失败用例一键生成为 test_fuzz_regression.py
├── demo_target/
│   └── buggy_travel_app.py     # 内置靶场：一个仅 150 行、故意埋了 5 个典型 Bug 的 FastAPI 服务
└── tests/                      # 工具自身的单元测试
```

---

## 四、 核心数据模型设计（先定契约再 Vibe Coding）

在让 AI 写代码前，先把 `models.py` 里的这 3 个核心数据结构定死，能防止 AI 写出乱七八糟的字典嵌套：

1. **`EndpointSpec`（解析后的接口定义）**：包含 `path`、`method`、`summary`、`path_params`、`query_schema`、`body_schema`、`response_schemas`（按状态码映射 JSON Schema）、`is_streaming`（是否为 SSE 接口）。
2. **`FuzzCase`（单条待执行测试用例）**：包含 `case_id`、`mutator_name`（由哪个变异器生成）、`category`（边界/语义冲突/Prompt注入）、`description`（变异意图说明，如“返程日期早于出发日期”）、`request_kwargs`（`headers`/`params`/`json`）、`expected_behavior`（预期不应返回 5xx）。
3. **`CaseResult`（执行与判定结果）**：包含关联的 `FuzzCase`、实际 `status_code`、`elapsed_ms`、`response_excerpt`、`passed`（布尔值）、`violations`（触发了哪几条 Checker 违规详情）。

---

## 五、 5 天分阶段实施路线（Vibe Coding 节奏控制）

请**严格按阶段推进**，每做完一阶段自己跑通、读懂代码后再进入下一阶段：

### 阶段 1：搭骨架 + 内置靶场 + OpenAPI 解析器（第 1 天）
- **任务**：
  1. 初始化项目，写好 `models.py`。
  2. 编写 `demo_target/buggy_travel_app.py`（故意埋 5 个坑：① 返程日期早于出发日期触发 `ValueError` 未捕获变 `500`；② `budget=0` 触发除零 `ZeroDivisionError` 变 `500`；③ 返回 JSON 里把文档声明为 `int` 的评分返回成了 `"4.8"` 字符串导致 Schema 违约；④ 模拟慢查询 `sleep(4)`；⑤ 聊天接口遇到特定诱导词泄露内部 `SYSTEM_PROMPT`）。
  3. 完成 `parser.py`，能正确解析靶场的 `/openapi.json` 并打印出所有 `EndpointSpec`。
- **你必须看懂的知识点**：OpenAPI 3.0 的 `paths`、`components/schemas` 长什么样，为什么要用 `jsonref` 解引用。

### 阶段 2：确定性规则变异器 + 异步执行器 + 契约断言（第 2 天）
- **任务**：
  1. 实现 `BaseMutator` 和 `BoundaryMutator`（不调大模型，纯代码对字段做：删必填项、填 `null`、数字填 `0 / -1 / 999999999`、字符串填 `""` 或 10000 字符、类型互换）。
  2. 实现 `runner.py`（用 `asyncio.Semaphore(10)` 控制并发度，支持Bearer Token 透传）和 `checkers.py`（检查 `status_code >= 500`、`jsonschema.validate()`、响应时间阈值）。
- **阶段里程碑**：此时一分钱 Token 不用花，跑一遍内置靶场，已经能自动抓出 **除零 `500` 崩溃** 和 **响应字段类型契约违约** 两个 Bug！

### 阶段 3：接入 LLM 语义变异器 & AI 接口变异器（第 3 天）
- **任务**：
  1. 实现 `SemanticLLMMutator`：把接口的 `summary` 和 `body_schema` 喂给大模型，Prompt 明确要求：*“请输出严格符合各字段数据类型（能通过 Pydantic 422 校验），但违反现实业务逻辑或跨字段约束的 5 组测试请求体”*。
  2. 实现 `AIInjectionMutator`：自动识别含 `prompt / message / query / preference` 等自然语言字段的接口，注入典型越狱/套取系统提示词 Payload，并在 `checkers.py` 增加敏感词/系统指令回显检测；支持对 `text/event-stream` 接口统计分片数与首包耗时（TTFT）。
- **阶段里程碑**：跑内置靶场，成功穿透 `422` 校验，抓出 **日期倒置 `500` 崩溃** 和 **Prompt 泄露** 漏洞！

### 阶段 4：一键导出 `pytest` 回归代码 + HTML 报告（第 4 天）
- **任务**：
  1. 实现 `pytest_gen.py`：把所有 `passed == False` 的 `CaseResult` 通过 Jinja2 渲染成一个独立的 `test_specfuzz_regression.py`（里面用 `@pytest.mark.parametrize` 组装好复现请求和断言）。
  2. 实现 `html_report.py` + `cli.py`：一行命令 `specfuzz run http://localhost:8000/openapi.json --export-pytest`，输出漂亮终端汇总表 + HTML 报告 + 回归测试脚本。

### 阶段 5：实战轰炸《智能旅行助手》+ 补齐单测与简历联调（第 5 天）
- **任务**：
  1. 启动你现有的《智能旅行助手》，用 `SpecFuzz` 真实扫一遍它的全部接口！
  2. 记录真实扫出来的每一个 `500`、未处理异常、Schema 不一致（哪怕扫出 3~4 个真问题，记录下具体的接口名、触发参数和报错堆栈——**这就是你面试时最无敌的实战故事！**）。
  3. 用 `pytest + respx` 给 `SpecFuzz` 自身核心模块补一套离线单测，推上 GitHub。

---

## 六、 最终双项目简历联动效果（可直接替换原《智能预问诊》）

完成上述 5 步后，你简历上的两个项目将形成完美的 **「AI 业务研发 + AI 测开工具自研实测」** 闭环：

1. **项目一：`SpecFuzz` —— AI 驱动的接口契约与语义模糊测试工具**（主讲你的测开架构设计、插件化变异器、契约校验、测试资产生成能力）
2. **项目二：智能旅行助手**（主讲你的 LangGraph 异步编排、高德真实数据回填防幻觉、`respx` 离线回归 + 用 `SpecFuzz` 实战挖掘并修复边界缺陷）
