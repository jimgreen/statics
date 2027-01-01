# 自动报表开源组件

本目录按“网页定义/查询 + Python 自动生成 + 定时任务”的需求下载了以下 GitHub 项目。默认数据源可以使用 SQLite；商用数据库通过各项目的数据库驱动或 SQLAlchemy 连接 URL 接入。

## 已实现的 Web 门户（`report_portal/`）

`report_portal/` 是在这些组件基础上实现的轻量零重依赖 Web 报表门户，提供完整的“定义 → 定时/人工执行 → 结果浏览 → 多格式导出”闭环：

- **独立职责页面拆分**：按场景拆分为 `/definition`（报表定义，根路径 `/` 自动跳转）、`/results`（运行结果，按 `run_id` 联动）、`/history`（执行历史，按 `report_id` 联动）与 `/runtime-logs`（按天运行日志查看器），共用统一报表侧栏与调度状态。
- **可视化定义与工作台改进**：支持只读 SQL 预览、网格版式设计器（字体/颜色/对齐/边框/合并拆分/区域复制粘贴）、单元格与图元独立数据源（静态值/主查询字段/独立 SQL/统计公式/动态表格/折线柱状饼图）、Excel 风格统计公式（`MAX`/`MIN`/`AVERAGE`/`SUM`/`COUNT`/`INTEGRAL`）、参数化报表（命名参数与默认值）、分区导航/折叠与固定保存栏、时区感知定时计划（仅手动/按间隔/每日指定时间）及 `.report.json` 定义导入导出。
- **大结果浏览、缓存复用与多格式导出**：结果页按页加载明细（支持全量搜索与排序、统计卡片、查询耗时与数据源复用次数、按需加载完整 HTML 预览），历史页支持全量分页、错误详情与“复用参数”；支持异步导出 HTML、带原生图表的 XLSX、CSV 及 Word（DOCX）。
- **结果存储 `data.sqlite3` 与 RTDB 元数据同步**：每次运行结果落盘于独立运行目录的 `data.sqlite3`（含 `result_metadata` 与 `result_rows`，兼容旧 `data.sqlite`/`data.json`）；通过 `report_portal/rtdb_schema.py`（`sync_rtdb_schema`）在同一事务内将 `report.db`（`reports`/`runs`）与 `data.sqlite3` 同步登记为 RTDB 原生结构（`storage_format='native'`，维护 `rtdb_schema_database`/`rtdb_schema_tables`/`rtdb_schema_columns`），可直接由 RTDB 原生只读打开。
- **SQLite WAL 并发保护与按天运行日志**：数据库启用 SQLite **WAL 模式**、`busy_timeout`（30s）与写事务退避重试，避免长查询阻塞保存与调度；内置 `report_portal/runtime_log.py` 按天切分 `.log` 运行日志（默认 **90 天留存**自动清理、捕获调度与公式告警），提供 `/runtime-logs` 页面及 `/api/logs/{files,read,download,config,cleanup}` 接口。

### 启动与验证

默认监听 `http://127.0.0.1:8766`，默认数据库目录可通过 `REPORT_DB_DIR` / `REPORT_DB_PATH` 覆盖，输出目录可通过 `REPORT_OUTPUT_DIR` 覆盖：

```powershell
# 1. 安装可选导出依赖（openpyxl / python-docx / tzdata 等）
python -m pip install -r .\report_portal\requirements.txt

# 2. 推荐：后台脱离终端启动（关闭窗口不退出；前台调试加 -Foreground）
.\report_portal\start.ps1

# 3. 或直接运行入口（支持 --host / --port / --daemon / --foreground）
python .\report_portal\app.py --host 127.0.0.1 --port 8766

# 4. 回归测试（使用临时库，不修改生产数据）
python -m unittest discover -s report_portal/tests -v
python -m unittest report_portal/test_runtime_log.py -v
```

浏览器访问 <http://127.0.0.1:8766>（日志页 `/runtime-logs`）。详细说明见 [report_portal/README.md](report_portal/README.md)。

## 已下载项目

| 目录 | 项目 | 适合的功能 | 许可证 |
|---|---|---|---|
| `seal-report/` | [Ariacom/Seal-Report](https://github.com/ariacom/Seal-Report) | 完整的 Web 报表服务器、报表设计器、SQLite/MySQL/PostgreSQL/SQL Server/Oracle 等数据源、HTML/Excel/PDF、表格/透视表/折线/饼图/柱状图、定时输出 | MIT |
| `redash/` | [getredash/redash](https://github.com/getredash/redash) | Web SQL 查询、结果查询、可视化和仪表盘、定时刷新、Excel/CSV 结果下载、SQLite 和大量商用 SQL 数据源 | BSD 风格许可证 |
| `reportbro-designer/` | [jobsta/reportbro-designer](https://github.com/jobsta/reportbro-designer) | 可嵌入业务系统的浏览器端 PDF/XLSX 模板设计和预览 | AGPL-3.0 |
| `reportbro-lib/` | [jobsta/reportbro-lib](https://github.com/jobsta/reportbro-lib) | Python 3.10+ 按模板生成 PDF/XLSX，支持表格、分页、样式、图片和表达式 | AGPL-3.0 或商业许可 |
| `python-automation/` | [adriasancheza/mysql-report-automation](https://github.com/adriasancheza/mysql-report-automation) | YAML 定义 SQL、参数和格式，使用 SQLAlchemy 从 SQLite/MySQL 等数据库生成格式化 Excel/CSV，由 cron 或 Windows Task Scheduler 定时执行 | MIT |

## 推荐组合

如果优先快速落地，使用 `seal-report/` 作为完整的 Web 报表服务器：它已经覆盖网页报表定义、结果查询、图表、HTML/Excel 输出和调度，SQLite 可直接使用，商用数据库通过 ODBC/原生驱动接入。

如果必须由 Python 控制生成流程，则使用 `redash/` 保存查询、可视化和网页结果，使用 `reportbro-designer/` 保存可视模板，再由 `reportbro-lib/` 或 `python-automation/` 生成 Excel。Python 任务可以通过数据库 URL 读取 SQLite，例如 `sqlite:///D:/data/report.db`；商用数据库只需替换为对应的 SQLAlchemy URL 和驱动。

## 许可证提醒

`reportbro-designer` 和 `reportbro-lib` 的开源许可是 AGPL-3.0；将它们集成到闭源商用系统前，需要评估 AGPL 义务或购买 ReportBro 商业许可。`Seal Report` 和 `python-automation` 是 MIT 许可，更适合直接用于商用项目。各目录中的原始 `LICENSE` 和第三方声明文件优先于本说明。

## 当前下载状态

所有目录均为 GitHub 的浅克隆（`--depth 1`），保留各自的 `origin` 远程地址和当前默认分支；未安装依赖、未连接业务数据库，也未执行生产调度。
