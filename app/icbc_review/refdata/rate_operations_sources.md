# 运营余额表的银行名称字典

匹配先从本地 `rate_institution_legal.jsonl` 和 `rate_inst_alias.jsonl` 取得法人全名、正式简称和口语简称，保留一对多候选。具体支行全名也通过 `rate_institution_branch.jsonl` 核对。补充公开对照随 `rate_operations_files.PUBLIC_ALIASES` 发布，运行时离线使用。

| 名称对照 | 来源及使用范围 |
|---|---|
| 工行、中行、农行、建行、交行 | 苏州市政府附件 4 的银行分类表逐项列出简称；深圳市福田区政府资料列出五家银行名称。[苏州市政府](https://www.suzhou.gov.cn/szsrmzf/zfbgswj/201211/0WA4KRY81IC9KL5PAF4Q4ETIDTONBKB3.shtml) · [福田区政府](https://www.szft.gov.cn/bmxx_qt/gsl/xqjj/jrcs/content/post_4201467.html) |
| 浦发银行、兴业银行、中信银行、光大银行 | 中国货币网披露的评级报告第 5–6 页列简称、注释和发行人全称；系统重要性银行名单用于核对公开称谓。[中国货币网](https://www.chinamoney.com.cn/dqs/cm-s-notice-query/fileDownLoad.do?contentId=3234268&mode=save&priority=0) · [辽宁省地方金融管理局转载名单](https://jrjg.ln.gov.cn/lnsdfjrjddlj/ywzq/yxybx/2026022614471054721/index.shtml) |
| 法人全名 | 金融监管总局《银行业金融机构法人名单》，统计截至 2025-06-30。[名单](https://big5.nfra.gov.cn/chinese/docfile/2025/86c58b1ad810422c8fa6c6d0107f1626.pdf) |

法人前缀可按字典扩展，保留城市、一级分行、具体支行后缀。例如“工行北京分行长安支行”归为“中国工商银行北京分行长安支行”。只写到分行、多支行或法人歧义均保留投资品原文并列为识别问题。函侧取账户开户行，函的落款机构另列。余额分组使用原投组代码、识别后的具体支行、币种和利率，保留表名、原行号及原单元格。公开对照只用于名称归一，账户和余额关系取业务资料。

