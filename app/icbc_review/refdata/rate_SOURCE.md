# 利率机构种子来源

本服务随附三份离线机构及别名种子。下表给出来源文件名、行数及文件摘要。

| 本包文件 | 原文件 | 行数 | SHA256 |
| --- | --- | --- | --- |
| rate_institution_legal.jsonl | dim_institution_legal.jsonl | 4582 | abb6566993dc6ad1d3269a9a6c77592fa11a559bba4111e06de29ae6945f9953 |
| rate_institution_branch.jsonl | dim_institution_branch.jsonl | 4197 | 9c457c5c4788f4910e885ac63e6eaf8cdfa0a54cffe762402dbeb1966cbcb748 |
| rate_inst_alias.jsonl | dim_inst_alias.jsonl | 4536 | 92d5c716c0f2eb280a7f3f1833eb140822a66d8ba6d2f9538d103809c9359885 |

机构行结构 `[id,name,level,parent_id,legal_id,type,province,rating]`；别名行 `[alias,id,type]`。分行种子仅覆盖以“分行”结尾的条目，不覆盖所有支行；未知支行保留全名并进入人工复核，不折叠至总行。人工新增仅写本模块数据库。

原项目 SOURCE.md 声明上游为 [wzshiming/bankcn](https://github.com/wzshiming/bankcn) 的公开 CNAPS 联行号衍生数据，不含南银业务或客户资料。该原说明的别名4535条为旧值，本次以实际4536条及上述摘要为准。

本次核对上游 [LICENSE](https://raw.githubusercontent.com/wzshiming/bankcn/master/LICENSE) 为 Unlicense，允许复制、修改和分发，附同目录 `rate_LICENSE.txt`。这一来源核对不声称机构覆盖完整、信息实时或银行身份已由业务方确认；本包静态匹配有歧义时仍需人工复核。
