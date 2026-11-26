# 配置快照因果发布台

面向应用配置发布员与事故值班员。配置键的版本可能要求不同的解码器，客户端只承诺自己支持的能力，也可以将当前在用的某个键固定在一个版本。发布的是带完整依赖闭包的应用配置快照。计费样例有定价、解码器和告警三个键，以及三种客户端状态。

## 运行

Python 3.11+，业务运行依赖仅为标准库及随 Python 提供的 SQLite。直接从项目根目录运行。

```sh
python -B -m causaldesk --db demo.sqlite demo
python -B -m causaldesk --db demo.sqlite audit
python -B -m unittest discover -s tests -v
```

`init` 可显式创建空库。`demo` 有预期拒绝并打印每条命令的结构化结果。`audit` 在新临时库中从原始命令重建业务表与接受或拒绝的结果，逐表比较并检查输入摘要。重复相同收据 ID 与内容会返回原结果。如果条件改变后要重新尝试一条被拒绝的命令，则使用新的收据 ID。独立进程的写入由 SQLite 序列化。

## 值班入口

| 命令组 | 操作与结果 | 持久对象 |
| --- | --- | --- |
| `catalog` | `register` 封存键修订，`seal` 解依赖并封存快照，`retire` 撤销修订的新激活资格 | 修订、依赖边、快照 |
| `rollout` | `enroll` 更新能力声明，`pin` 固定或解除一个在用键，`open` / `offer` / `ack` 执行发布，`cancel` / `close` 回收待确认席位 | 客户端、钉住记录、发布波、投递凭据 |
| `rollback` | `mandate` 录入回滚章程，`plan` 计算风险及证据栅栏，`apply` 原子切换获批客户端 | 章程、计划、回滚回执 |

在同一个新库依次运行 `run fixtures/catalog.json`、`run fixtures/rollout.json`、`run fixtures/rollback.json` 可逐段观察样例。给命令组执行 `inspect` 则返回其业务表。单项写操作接受 `--id` 和 `--input`，输入文件为 fixture 中对应命令的 `args` 对象。例如将 `{"key":"codec","rev":4,"payload":{"decoder":"scalar"},"requires":{},"features":[]}` 保存为 `revision.json` 后运行：

```sh
python -B -m causaldesk --db operations.sqlite catalog register --id codec4 --input revision.json
python -B -m causaldesk --db operations.sqlite catalog inspect
```

`run` 接受 `[{"id":"…","op":"catalog.register","args":{…}}]`。一次命令失败会回滚其业务状态，收据仍保存。批次按单条命令提交。CLI 单项业务拒绝返回 1，输入或审计错误返回 2。

## 一致性与撤销

- 依赖区间是含端点的修订号范围。同一个键只能选一个修订。求解器优先选候选最少的键，按较新修订尝试，在传递依赖区间冲突或选中环时回溯。样例中最新定价需要新版解码器，告警要求旧解码器，混合快照选用兼容旧定价。
- 发布波按给定顺序挑能力及钉住约束都满足的快照。回执绑定清单摘要、客户端声明版次及激活代际。一个客户端的成功激活立即作废它的其他待确认投递。成功确认的席位占用波次容量，取消的投递释放席位。
- 回滚计划重算目标快照资格和所有在用客户端的状态。整组一致章程要求在同一事务中收敛。事故隔离章程可以移动兼容者并保留仍安全的钉住客户端。撤销依赖会使旧计划或待确认投递失效。解除钉住后重新签发计划，才能使原来被挡住的客户端收敛。

授权角色与 `now` 由合成业务输入提供。撤销记录禁止再激活该修订，已激活状态保留以供回滚裁定。CLI 仅模拟配置控制面，不向真实客户端分发。区间求解面向小型应用清单，搜索最坏为指数级。时间使用同一个逻辑时钟单位，值班输入需提供可信当前值。源码和测试可以直接运行，无需构建或安装。
