# scripts/analysis —— 可复现的一次性分析脚本

这里放**有复现价值的分析脚本**（不是生产管线的一部分）。它们从 `docs/reports/` 里被引用，
所以必须放在**已入库的路径**下——此前它们在 gitignore 的 `.planning/` 里，导致
`docs/runbooks/ops-knowledge-base.md` 的引用是断链。

## 脚本清单

| 脚本 | 用途 | 被谁引用 |
|---|---|---|
| `pack_db.py <code>` | 通用财务数据包生成器：给定股票代码，输出标准财务包（锚点 / TTM / 年度 / 单季差分 / 资产负债 / 现金流 / 分品类 / 分红 / 估值分位） | `reports/206` 的二次意见 PACK 构建；`KB §54 I-GRABCHECK` |
| `ah_premium.py` | A/H 溢价分解：股息税率（25% 盈亏线）、税后股息率、流动性（A/H 成交额倍数）、交易成本、价值陷阱检验 | `reports/207` |

## 用法

```bash
# 财务包（只读库；库被占用会自动重试 8 次）
PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/analysis/pack_db.py 601169

# A/H 溢价分解（需要 hk_price_daily / hk_dividends / price_daily_raw 都是最新的）
PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/analysis/ah_premium.py
```

## 已知注意事项

1. **`ah_premium.py` 的 TTM DPS 必须跨 A/H 两张表取并集**——`hk_dividends` 会漏掉只在 A 股除息的派息
   （福耀 2026-09-24 派 1.00 港表就没有，真值 2.20 而非 1.20）。脚本当前只查 `hk_dividends`，
   **用之前请先补 A 股 `dividends` 勾稽**（见 `KB §55 I-DPS12M`）。
2. **送转要复权**：东鹏 2026-05-05 是「10 转 3 + 派 2.50」，正确 TTM DPS = `2.50/1.3 + 3.00 = 4.923`。
3. **H 成交额是港币**，与 A 股人民币成交额直接相比会低估约 17.5%——脚本已折算，但改动时别忘。
4. **`hk_price_daily` 是前复权序列**（腾讯 `hkfqkline` 端点），`price_daily_raw` 是**不复权**。
   当日比值不受影响，但跨除权日比较不可比。
5. `ah_premium.py` 的**因果推断部分（溢价 vs 营收增速）已在 2026-12-04 复审中被撤回**
   （Spearman ρ=+0.357、n=7、p=0.444），见 `reports/207` 顶部的撤回区块。脚本只输出数据，不输出结论。
