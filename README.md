# HYPE Monitor

Hyperliquid (`HYPE`) 代币供需与资金面单文件轻量级监控看板，核心呈现 **买盘吸收（协议回购 + 美国现货 ETF 净流入）** 与 **潜在抛压（巨鲸解质押 + 实际解锁抛压）** 的动态博弈。

## 核心特性

- **零依赖开箱即用**：前端为单文件 [`index.html`](./index.html)，后端抓取与本地服务均仅使用 Python 3 标准库（无需第三方依赖或 API Key）。
- **7 大核心监控模块**：
  1. **KPI 净供需总览**：30 日净通缩量（HYPE / USD 双口径）、买盘对抛压覆盖率（%）、多因子三级风险预警灯（`NORMAL` / `WATCH` / `CRITICAL`）及缺失源提示。
  2. **30 日 HYPE 回购监控**：每日回购柱状图 + 7 日移动平均（7D MA）折线，支持 HYPE / USD 一键切换。
  3. **HYPE ETF 净流入/流出**：正负双向柱状图（净流入绿、净流出红），展示每日净额与 30 日累计净流向。
  4. **巨鲸解质押监控**：未来 7 日冷却期到期释放分布 + 大额地址明细与到期倒计时。
  5. **解锁与实际抛压跟踪**：近 6 个月名义解锁 vs 实际已领取 vs 估算市场抛压对比，及实际流通币数占比。
  6. **协议收入与回购转化**：近 30 日协议手续费收入趋势与隐含回购转化率。
  7. **盘口与衍生品辅助条**：HYPE 实时价格、24h 涨跌幅、OI（未平仓合约）与 8h 资金费率。
- **严格降级与计算剥离**：所有衍生指标由纯函数 `calcTokenomicsMetrics(rawData)` 实时计算；当任意数据源缺失或超时时，对应模块降级展示 `Data Pending / Unavailable`，绝不伪造 `0` 值。

## 快速开始

### 方式一：本地实时看板（推荐）

使用内置 Python 标准库服务启动，自动提供静态页面与 `/api/live` 实时数据刷新接口：

```bash
python3 server.py
```

默认监听 `http://localhost:8765/index.html`（可通过 `python3 server.py <port>` 指定端口）：
- `GET /api/live`：返回本地缓存的 `live_data.json`（若不存在则自动拉取）。
- `GET /api/live?refresh=1`：实时调用 `fetch_live_data.py` 刷新所有公开数据源并更新 `live_data.json`。

### 方式二：单独更新实时数据

```bash
python3 fetch_live_data.py
```

### 方式三：直接打开静态预览

直接双击或在浏览器打开 [`index.html`](./index.html)，内置完整 `MOCK_DATA`，同时支持导入 `evals/*.json` 回归样本进行边界与压力测试。

## 公开数据源（免 API Key）

- **Hyperliquid Public Node** (`api.hyperliquid.xyz/info`)：现货/永续价格、OI、资金费率、24h 成交量、总供给及日线 K 线。
- **DefiLlama** (`api.llama.fi` / `defillama.com/unlocks/hyperliquid`)：30 日协议手续费收入、Assistance Fund 回购额、月度解锁分布与流通量。
- **CryptoETF.today Open MCP** (`mcp.cryptoetf.today/mcp`)：美国现货 HYPE ETF 每日净流向与持仓。
- **Hypurrscan Public API** (`api.hypurrscan.io`)：未来 7 日解质押队列与链上地址标签。

## 项目结构

```text
.
├── index.html              # 单文件前端监控看板（含纯函数指标计算与内置 MOCK_DATA）
├── server.py               # 零依赖本地 HTTP 服务与 /api/live 接口
├── fetch_live_data.py      # 免 API-Key 多源实时数据抓取脚本
├── live_data.json          # 最近一次抓取的实盘数据快照
├── evals/                  # 回归测试样本（正常对照、缺失降级、极端失衡）
│   ├── control.json
│   ├── boundary_missing.json
│   └── edge_extreme.json
├── AGENTS.md               # 项目开发规则与数据/预警契约
└── .agents/                # 项目内 QA 审计 Skill 配置
```
