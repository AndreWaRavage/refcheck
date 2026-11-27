# refcheck

参考文献元数据补全与撤稿引用检出。判断"一篇论文引用的文献里，有多少已经被撤稿"。

问题不在判断，在于**大多数参考文献根本解析不出 DOI**——没有 DOI 就无法机械核查。
Crossref 上相当比例的 `reference` 条目只有一串自由文本（`unstructured`），
文献管理软件对这种条目做 DOI 查询失败就跳过，于是撤稿引用长期漏检。

本项目把这一环拆成两级：先把自由文本还原成 `(title, authors, year)`，
再以 **author-augmented 检索式**向 Crossref 取候选并消歧，最后查撤稿状态。

零依赖，Python 3.11+ 标准库即可运行。

---

## 为什么需要作者字段

同一个标题在 Crossref 里往往对应多个实体：原文、书评（`peer-review`）、
数据集、会议重印版。仅用标题检索，相关性排序会把它们混在一起。

实测（`10.1038/s41586-020-2649-2` 的参考文献表）：

```
仅标题   "Array programming with NumPy"
         → 10.14293/s2199-...  类型 peer-review  标题 Review of "Array programming with NumPy"
         → 相似度 0.728，错配

加作者   "Array programming with NumPy Harris Millman van der Walt 2020"
         → 10.1038/s41586-020-2649-2  类型 journal-article
         → 相似度 1.000，命中原文
```

所以抽取器的质量直接决定下游可解性。这也是本项目把 LLM 用在**抽取**而不是**检索**上的原因：
检索交给 Crossref，抽取和消歧交给模型。

---

## 评测设计：不需要人工标注

评测集自动构建，金标准来自出版社自己 deposit 的 DOI 字段：

1. 取一篇论文在 Crossref 上的 `reference` 列表
2. 只保留**带 DOI 字段**的条目 → 这些 DOI 就是金标准（truth）
3. 把 DOI 字段屏蔽，只把 `unstructured` 文本喂给管道
4. 管道还原出的 DOI 与 truth 比对

文本里本身就含 DOI 的条目会被剔除（属于平凡可解，会虚高命中率）。

这条设计的好处是：**任何人在任何机器上跑同一个命令，得到同一组数字**，
且金标准与被测管道完全独立。

## 消融梯度

同一套下游检索器，只换抽取器：

| 配置 | 抽取方式 | 需要 API |
|---|---|---|
| `B1_regex_doi` | 正则从文本抓 DOI，抓不到放弃 | 否 |
| `B2_regex_triplet` | 正则抽 标题/作者/年份 → Crossref 检索 | 否 |
| `B3_llm_triplet` | LLM 抽 标题/作者/年份 → Crossref 检索（低置信度再 LLM 消歧） | 是 |

B2 → B3 的差值，就是"用 LLM 做抽取"的净增益。B1 是现实现状（文献管理软件的行为）。

---

## 用法

先把 API key 放到 `pilot/.key`（单行，已在 `.gitignore` 里）：

```powershell
# PowerShell
"sk-你的key" | Out-File -Encoding ascii -NoNewline .key
```

或者设环境变量 `MOONSHOT_API_KEY`（CMD 用 `set`，PowerShell 用 `$env:`）。
API 入口和模型名会自动探测，不用手动填。

```bash
# 自检：key → 域名 → 模型 → 一次真实调用
python refcheck.py selfcheck

# 看账号里有哪些模型
python refcheck.py models

# 查询单条 DOI 的撤稿状态
python refcheck.py doi 10.1038/s41586-020-2649-2

# 扫描一篇论文的全部参考文献（需要 API key）
python refcheck.py scan 10.1038/s41586-020-2649-2 --out out/cases.jsonl

# 只跑 baseline，不需要 key
python refcheck.py scan 10.1038/s41586-020-2649-2 --out out/base.jsonl --no-llm

# 自动消融评测（B1/B2，不需要 key）
python refcheck.py ablate 10.1038/s41586-020-2649-2 10.1371/journal.pone.0000308 --no-llm

# 加上 B3（需要 key）
python refcheck.py ablate 10.1038/s41586-020-2649-2 10.1371/journal.pone.0000308

# 估 token 与额度
python refcheck.py estimate --papers 20000 --refs 40
```

Windows CMD 下设置环境变量用 `set NAME=value`，PowerShell 用 `$env:NAME="value"`。

---

## 结果

见 `RESULTS.md`。原始输出在 `ablate_8papers.json`。

---

## 局限

- **只看 Crossref 有 deposit 的条目**：很多老论文和部分出版社不存参考文献表，
  这类论文进不了评测集，所以覆盖率数字只适用于"有 deposit"的子集。
- **撤稿判定依赖 Crossref `update-to` / `relation` 字段**：部分撤稿只登记在
  Retraction Watch 数据库里而没有回写 Crossref，需要叠加那个来源。
- **标题相似度阈值是启发式的**（0.92 直取 / 0.55 以上交给消歧）：阈值敏感性
  还未做系统扫描，是下一阶段的实验内容。
- **不判断引用语境**：本工具只回答"引了撤稿论文没有"，不回答"引用时是否已作废其结论"。
  后者需要读正文段落，属于第二阶段。

## License

MIT
