# HYPE Monitor 项目常驻开发规则

本项目致力于构建 Hyperliquid (`HYPE`) 代币供需与资金面单文件轻量级 HTML 监控看板（`index.html`），核心呈现“买盘吸收（协议回购 + ETF 净流入）”与“潜在抛压（巨鲸解质押 + 实际解锁抛压）”的动态博弈。

所有在本项目下执行的规划、代码生成、修改与审查任务，必须严格遵守以下常驻契约。

---

## 1. 数据源契约（`<data_sources>`）

1. **唯一事实来源（Source of Truth）**
   - 所有图表、表格与 KPI 指标必须严格绑定至代码中的 `DATA_PAYLOAD` 对象。
   - 架构上需支持两种数据注入方式：
     - 公开免 API-Key 接口拉取（如 Hyperliquid Public Node / DefiLlama）；
     - 本地 JSON 注入（含内置 `MOCK_DATA` 或导入 `evals/*.json` 测试样本）。
2. **数据缺失与降级处理**
   - 当某一数据源（例如 ETF 每日净流入尚未更新、休市或接口超时）返回 `null`、`undefined` 或空数组 `[]` 时：
     - **严禁**中断整个页面渲染或抛出未捕获异常；
     - **严禁**用 `0` 值伪造真实数据（也不得把 `null` 当作 `0` 参与移动平均或转化率计算）；
     - **必须**在对应模块展示明确占位状态：`Data Pending / Unavailable`；
     - **必须**在顶部净供需总览（KPI）中自动标注 `不含缺失项：<缺失数据源名称>`。

### `DATA_PAYLOAD` 标准字段契约

为保证 `index.html` 内置 `MOCK_DATA`、外部实盘脚本与 `evals/*.json` 回归测试样本完全一致，统一采用以下顶层结构（各外部数据源拆分为独立字段，便于单源降级）：

| 字段路径 | 类型 | 单位 / 说明 | 缺失降级行为 |
| :--- | :--- | :--- | :--- |
| `meta.asOf` | `string` (ISO-8601) | 数据快照时间 | 显示 `Data Pending / Unavailable` |
| `meta.source` | `string` | 数据来源说明 | 显示 `Unknown Source` |
| `meta.currency` | `string` | 计价币种，默认 `"USD"` | 默认 `"USD"` |
| `meta.totalSupplyHype` | `number \| null` | HYPE 总供给（枚） | 占比显示 `Data Pending / Unavailable` |
| `meta.circulatingSupplyHype` | `number \| null` | 当前实际流通币数（枚） | 模块 5 顶部流通量降级 |
| `market` | `object \| null` | `{ priceUsd, priceChange24hPct, openInterestUsd, fundingRate8hPct, volume24hUsd }`（各子字段允许 `null`） | 模块 7 对应指标逐项显示 `Data Pending / Unavailable` |
| `buybacks30d` | `Array \| null` | 近 30 日每日回购：`{ date, hypeAmount, usdValue, avgPriceUsd }`（单日值可为 `null`） | 模块 2 降级；单日 `null` 在 7D MA 中跳过 |
| `etfFlows` | `Array \| null` | 近 30 日 ETF 净流向：`{ date, netFlowUsd, netFlowHype }`（休市日可为 `null`，整源超时可为 `null`/`[]`） | 模块 3 降级；KPI 标注不含 ETF |
| `protocolRevenue30d` | `Array \| null` | 近 30 日协议手续费收入：`{ date, feeRevenueUsd }` | 模块 6 降级；转化率避免 `NaN`/`Infinity` |
| `unstaking` | `object \| null` | `{ schedule7d: Array<{ date, hypeAmount, usdValue, whaleCount }>, whales: Array<{ address, amountHype, unlockTimestamp, label }> }` | 模块 4 降级；KPI 标注不含解质押 |
| `unlocksMonthly6m` | `Array \| null` | 近 6 个月解锁跟踪：`{ month, nominalUnlockHype, claimedHype, estimatedSellHype, avgPriceUsd }` | 模块 5 降级；KPI 标注不含解锁抛压 |

---

## 2. 计算剥离规范（`<computation_rules>`）

- **严禁心算或硬编码指标**：禁止在 HTML 文本、图表配置或注释中写死任何衍生指标结果。
- **纯函数集中计算**：所有衍生指标必须封装在独立纯函数模块 `calcTokenomicsMetrics(rawData)` 中实时计算，包括但不限于：
  - 30 日累计回购（HYPE / USD）及 7 日移动平均序列（7D MA，自动跳过 `null` 项）；
  - 30 日 ETF 累计净流向（HYPE / USD）；
  - 30 日协议总收入与隐含回购转化率（`buybackUsd / feeRevenueUsd * 100`，带除零保护）；
  - 未来 7 日巨鲸解质押总量（HYPE / USD）及单笔到期倒计时；
  - 月度实际领取率（`claimedHype / nominalUnlockHype * 100`，`nominalUnlockHype <= 0` 或缺失时返回 `null`，禁止出现 `NaN` / `Infinity`）；
  - 30 日净供需差额 / 净通缩量（HYPE 与 USD 双口径）与买盘对抛压覆盖率（`%`，带除零保护）；
  - `missingSources` 缺失数据源清单（用于 KPI 提示“不含缺失项”）；
  - 综合预警结果（级别、总分、各因子得分与触发原因）。
- **开箱即用**：`index.html` 中必须内置一份结构完整的 `MOCK_DATA`（含最近 30 天日级数据与近 6 个月解锁数据），双击即可预览完整交互，且只需替换数据源函数即可接入实盘或切换 `evals/*.json` 样本。

---

## 3. 供需失衡预警权衡（`<alert_tradeoffs>`）

看板顶部的“供需失衡预警引擎”必须设计为 **三级预警（正常 `NORMAL` / 观察 `WATCH` / 高危 `CRITICAL`）的多因子加权模型**，严禁使用单一指标一刀切阈值：

- **误报代价（False Positive）**：如果仅因单日名义解锁数字大、或单笔未确认抛售的巨鲸解质押就频繁触发高危红灯，会导致使用者产生“狼来了”效应、过早平仓或增加不必要的对冲摩擦成本。
- **漏报代价（False Negative）**：如果对“ETF 连续净流出 + 巨鲸集中解质押到期 + 实际领取率飙升 + 回购覆盖率跌破 100%”的多重共振视而不见，会导致使用者在流动性拐点承受重大回撤。

**实现约束**：
1. 必须在代码注释中清晰写明多因子触发条件、各因子权重与三级切换逻辑；
2. 单个因子异动（例如仅名义解锁大但实际领取率低、或仅单笔解质押）最多升至 `WATCH`，不得单独触发 `CRITICAL`；
3. 当多项抛压与买盘衰减因子形成共振时（如覆盖率跌破 100% + ETF 连续净流出 + 实际领取率飙升 + 巨鲸集中到期），必须稳定触发 `CRITICAL`；
4. 当部分数据源缺失时，对应因子不得按极端恶化或 `0` 值计分，应降级剔除并在界面提示置信度受缺失项影响。

---

## 4. 看板 7 大核心模块约定

1. **KPI 净供需总览**：30 日净通缩量（HYPE / USD 双口径）、买盘对抛压覆盖率（%）、综合风险状态灯及缺失项提示。
2. **30 日 HYPE 回购监控**：柱状图 + 7 日移动平均折线，支持一键切换 HYPE / USD 维度。
3. **HYPE ETF 净流入/流出**：正负双向柱状图（净流入绿、净流出红），展示每日净额与 30 日累计净流向。
4. **巨鲸解质押监控**：按解质押冷却期到期日排列的未来 7 日每日释放柱状/面积图 + 大额地址明细表（缩略地址、数量、预计可流通倒计时）。
5. **解锁与实际抛压跟踪**：月度分组对比柱状图（名义解锁 vs 实际已领取 vs 估算市场抛压）+ 顶部实际流通币数及占总供给比例。
6. **协议收入与回购转化**：近 30 日协议手续费收入趋势 + 隐含回购转化率。
7. **盘口与衍生品辅助条**：紧凑展示当前 HYPE 价格、OI（持仓量）、资金费率（Funding Rate）。
