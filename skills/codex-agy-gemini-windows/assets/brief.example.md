## 演示 A · 列表计数
实现一个纯函数 view(total, items, previous, offline)，返回 {total, groups, hint}。total 是本次返回的记录数，previous 是上次已知总数，两者均可为 null。items 是已分组的数组，groups 取数组长度。未知总数返回 null。hint 在线时为空字符串，离线时为“离线”。仅使用合成数据。
- view(9, ['A','B','C','D','E'], null, false) 应返回 {total:9, groups:5, hint:""}。
- 9 条记录合成 5 组时，点进详情或切换筛选不能把总数改成 5。换成 12 条同样成立。
- 在线本次缺总数，上次是 12，也要显示未知。明确返回 0 就显示 0。
- 离线可沿用已知总数并标记离线。没有缓存就保持未知。
请返回单个可读的 JavaScript 函数、可复现的输入与预期输出、未验证事项。禁止联网、读取真实数据、部署或调用外部服务。
