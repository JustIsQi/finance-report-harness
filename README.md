# Finance Report Harness

从本地上市公司定期报告中抽取供应链、产能和经营数据。支持 PDF、HTML 和内联 XBRL，输出 JSON，保留原文证据、页码或表格定位以及抽取状态。

## 安装与检查

需要 Python 3.11 或更新版本。在项目根目录执行以下命令。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
cp -n .env.example .env
finance-report check --data-dir ~/Downloads/datas
```

`check` 只检查本地文件路径、可读性和索引中提供的 SHA-256，不请求模型，也不验证抽取质量。未指定目录时按 `--data-dir`、`DATA_DIR`、`~/Downloads/datas` 的顺序选择。也可用 `python -m finance_report_harness` 替代 `finance-report`。

## 输入目录

优先使用目录根部的 `INDEX.json`。顶层为包含 `filings` 数组的对象，也支持直接提供数组。每项对应一份原件。

| 字段 | 用途 |
| --- | --- |
| `source_file` | 必填。相对于输入根目录或 `company_dir` 的 PDF、HTML、HTM 或 XHTML 文件路径 |
| `company_dir` | 相对于输入根目录的公司子目录 |
| `source_sha256` | 可选。提供时会在抽取前校验 |
| `market`, `stock_code`, `issuer_name` | 市场（A、HK、US）、代码和发行人名称 |
| `form_type`, `report_period_end` | 报告类型和报告期末日，日期采用 YYYY-MM-DD |
| `release_date` | 如有提供，跳过 2021-01-01 之前发布的报告。缺失时请自行确保输入符合日期范围 |
| `industry_group`, `doc_id` | 行业提示和本地选择标识。传给模型的文档标识由原件摘要生成 |

不要使用绝对路径、上级目录引用或指向目录外部的链接。无索引时递归读取所有支持的原件，无法自动补全公司和报告期元数据。建议为批量任务提供索引。美股原件同目录下以原件文件名主干加 `_ex21` 或 `_ex8` 命名的附表可以参与子公司解析。无需下载其他数据或连接数据库。

## 模型与抽取

在当前工作目录的 `.env` 中设置 `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY` 和 `DEEPSEEK_MODEL`。三项都没有默认值，进程环境优先。填写兼容 OpenAI 的 API 根地址，程序会追加 `/chat/completions`。远程地址须使用 HTTPS。本机回环服务可使用 HTTP。模型需支持工具调用，处理 PDF 截图还需支持图像输入。

**隐私与费用**　运行 `extract` 会向指定模型发送报告片段、表格、必要的公司信息和可能的页面截图，并可能产生费用。请确认材料适合交给所选服务处理。只需检查本地输入时使用 `check`。

```sh
finance-report extract --limit 1 --graph supply
finance-report extract --data-dir ~/Downloads/datas --graph all --output results
```

- `--graph` 可选 `supply`（供应链）、`capacity`（产能）、`oversea`（经营）或 `all`（默认）。
- `--select` 精确匹配索引中的 `doc_id`、`stock_code` 或 `source_file`。`--limit` 限制文档数。`--passes` 设置每份文档的抽取轮数，默认 1，增大轮数会增加模型用量。
- 可选的 `ENABLE_CIP_STAGE_B=1` 启用在建工程跨期余额核对。`SOURCE_EXTRACTOR_SUBSESSION_WORKERS` 控制单文档内并发，默认 1。

## 结果

每份原件的每个抽取模块生成一个 JSON 文件。默认写入 `results/`。相同路径、内容和模块再次运行会替换之前的结果，可用 `--output` 分开保存。查看 `compiler_data` 获取结构化结果，使用 `committed_facts` 和 `evidence_refs` 回查证据。`status=completed` 表示流程已完成，事实仍需按用途复核。未完成的结果应单独检查，命令返回非零退出码。

输入文件、输出、模型缓存和本地配置应保留在项目源码之外。仓库仅提供空白配置模板，不含报告和标注数据。
