# 容器临时卷压力与驱逐责任庭

这是一个离线 Python 3.11+、SQLite 的节点临时存储控制面模拟器。它处理临时卷归属、节点磁盘压力和驱逐损失责任；不连接 Kubernetes，也不处理镜像缓存或永久卷。

## 运行

无需安装第三方依赖。在仓库根目录运行：

```bash
python -m cloudcourt demo --db demo.sqlite
python -m cloudcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

首次打开数据库时自动创建业务表。`replay` 从不可变事件重新执行所有命令并逐表比对，输出决策数量、差异和验证结果。相同 `event_id` 与相同内容幂等；相同 ID 的不同内容返回 `event_identity_conflict`。

三个入口可分别运行正常或失败样例：

```bash
python -m cloudcourt volume --db volume.sqlite --fixture fixtures/volume-normal.json
python -m cloudcourt volume --db volume-failure.sqlite --fixture fixtures/volume-failure.json
python -m cloudcourt pressure --db pressure.sqlite --fixture fixtures/pressure-normal.json
python -m cloudcourt pressure --db pressure-failure.sqlite --fixture fixtures/pressure-failure.json
python -m cloudcourt eviction --db eviction.sqlite --fixture fixtures/eviction-normal.json
python -m cloudcourt eviction --db eviction-failure.sqlite --fixture fixtures/eviction-failure.json
```

每份 fixture 内含建立前置状态所需的跨子系统命令，可以从空数据库单独运行。`volume` 保存 Pod UID、租户配额、卷承诺和独立采样；`pressure` 结合已确认用量、磁盘代际、持续低水位和实际回收回执；`eviction` 根据当前压力及租户保障选择卷，只有执行回执才释放卷并形成损失责任。

`python -m cloudcourt report --db demo.sqlite` 查看事件和裁决。所有时间均为 fixture 中的逻辑时刻，决策使用已持久化的对象身份与代际。

## 应用临时工作区的层合成

`workspace` 可把同一当前卷的应用工作区输入合成为可读的离线视图。人工输入整个层序，层内原始编辑顺序不变。目录隐藏会移除更低层的整棵对应子树。`workspace read` 冷查真实物化字节。`op=auto` 会自动从基底、各层有序编辑与授权策略中选择一个唯一全序：先满足必留内容与必缺路径，再最大化实际可读的备选件数和授权者列出的逐项优先命中，同一命中集合取字典序最小的层 ID 序列。只有真实物化并读回核对过承诺字节与缺失路径后才在同一事务内持久发布，失败不留下部分视图。

```bash
python -B -m cloudcourt.workspace_probe
```

复现两种授权视图、不可兑现的稀疏拼贴、三层文件/目录互换重建及卷换代。
