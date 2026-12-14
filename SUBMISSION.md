# Keepstack 测评交付说明

## 1. 项目环境与启动

项目使用 Python 后端、FastAPI、SQLite 和原生 HTML/CSS/JavaScript 前端。

推荐使用 Python 3.12。当前验证环境为：

- Conda 环境：`myenv`
- Python：3.12.16
- Python 解释器：`D:\Tool\Anaconda\envs\myenv\python.exe`
- AI 和 OCR 基础验证配置：`KEEPSTACK_AI_ENABLED=false`、`KEEPSTACK_OCR_ENABLED=false`

按 README 配置依赖并启动：

```powershell
uv pip install -e ".[dev]"
$env:KEEPSTACK_AI_ENABLED="false"
$env:KEEPSTACK_OCR_ENABLED="false"
uv run --no-sync python -m keepstack seed
uv run --no-sync python -m keepstack
```

也可以在已安装项目依赖的 Python 环境中执行：

```powershell
python -m keepstack seed
python -m keepstack
```

默认服务地址为 `http://localhost:8000`，演示账号为 `admin` / `admin`。Seed 会生成 24 个素材和 3 个集合。正式数据使用前应通过 `KEEPSTACK_DATA_DIR` 指向独立数据目录，避免覆盖已有数据。

## 2. 已完成功能

### 组合筛选

- 保留旧版单值 `tag` 参数。
- `include_tag` 支持重复 Query 参数；多个包含标签采用 AND，素材必须同时拥有这些标签。
- `exclude_tag` 支持重复 Query 参数；多个排除标签采用 OR 排除，命中任意一个标签的素材都会被排除。
- 标签名称会按现有规则去空白并小写规范化，重复标签去重。
- 关键词、集合、媒体类型和标签条件之间采用 AND。
- 查询层使用 `EXISTS` / `NOT EXISTS`，避免关联查询造成素材重复。
- 列表和导出始终只返回 `active` 素材，客户端不能通过 `status` 查询其他状态。

### 排序与分页

保留以下排序：

- `newest`：`created_at DESC, id DESC`
- `oldest`：`created_at ASC, id ASC`
- `name`：`title ASC, id ASC`
- `largest`：`size DESC, id DESC`

`id` 作为稳定的次级排序键。关键词只限制匹配结果，不覆盖用户选择的排序。列表接口使用 `limit` 和 `offset` 分页，并返回匹配总数；筛选或排序变化时前端回到第一页。

### CSV 导出

接口为 `GET /api/assets/export`，使用现有 Bearer Token 鉴权，并注册在动态 UUID 路由之前。导出复用列表查询条件和排序，但不使用列表的 `limit`、`offset`，因此会导出全部匹配的 active 素材。

CSV 字段顺序固定为：

```text
uuid,title,description,filename,media_type,tags,created_at
```

标签通过批量查询读取素材的全部标签，并按 `t.name ASC` 排序后使用 `, ` 拼接。无标签时输出空字符串，空结果仍输出表头。

CSV 使用 Python 标准库 `csv.writer`，响应包含 UTF-8 BOM，能够正确处理中文、逗号、双引号、换行和空值。输出前对字段进行公式注入防护：跳过前导空白、BOM、ASCII/Unicode 控制或格式字符后，如果首个有效字符为 `=`, `+`, `-` 或 `@`，则仅在导出值前添加单引号，不修改数据库原始数据。

## 3. 前端实现

前端使用现有原生 JavaScript 请求封装和 `localStorage` 中的 Bearer Token。列表和 CSV 导出共用筛选参数构造逻辑；CSV 使用 `fetch`、Authorization 请求头和 Blob 下载，优先读取服务端 `Content-Disposition` 文件名。

前端支持：

- 多个包含标签和排除标签的选择、删除及清除；
- 关键词、集合、媒体类型和排序组合；
- 上一页、下一页、当前页、每页数量和匹配总数；
- 加载、空结果、请求失败和导出失败状态；
- `AbortController` 与请求序号，避免旧请求覆盖新筛选结果；
- 登录请求明确使用 `POST`，请求体字段为 `username` 和 `password`。

## 4. 测试

完整测试命令：

```powershell
python -m pytest -q -rs -p no:cacheprovider
```

实际结果：

```text
33 passed, 2 skipped, 3 warnings
```

两个跳过项为本地可选工具未安装：

- 本地 vision model 未安装；
- tesseract binary 未安装。

JavaScript 语法检查：

```powershell
node --check web/app.js
```

结果通过。`git diff --check` 结果通过。测试还覆盖了组合标签、active 状态、四种排序、稳定排序、分页、列表与 CSV 一致性、CSV 全量导出、完整标签、特殊字符、UTF-8 BOM、公式注入防护、鉴权和路由匹配。

## 5. 已知限制

- vision model 和 Tesseract 不属于本次基础功能验证的必要依赖，因此对应两个测试在当前环境跳过。
- 测试运行仍有 3 个依赖或框架弃用警告；本次未修改无关的生命周期代码或依赖版本。
- 导出是一次性生成完整 CSV；数据量非常大时需要关注内存和响应时间。
- 页面为原生前端实现，未引入前端框架或组件库。
