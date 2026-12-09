# 面向多智能体协作的共享任务状态与断点恢复中间件

本仓库是《高级分布式系统》课程大作业的代码部分。它实现一个任务板中间件：主 Agent 把一批工作登记成一个任务，多个子 Agent 通过 TCP 向任务板领取任务；任务板用租约和代次确定当前负责人，用逐份检查点记录已确认的进度。子 Agent 失联后，租约到期，其他子 Agent 可以接管并从已确认的位置继续；原 Agent 恢复后，旧代次的写入会被拒绝。

代码不依赖真实 LLM。Mock Agent 用随机睡眠模拟推理延迟，用确定性摘要代表每份文档的处理结果，因此故障注入可以重复执行，结果也可以逐份校验。需要接入真实模型时，替换 Mock Agent 的 `process` 回调即可，任务板的状态机、租约和检查点逻辑不需要改变。

## 1. 系统结构

```text
用户 / 实验脚本（主 Agent）
        │ create_job
        ▼
  任务板（单进程，状态以它为准）── SQLite（WAL）
        ▲  claim / renew / checkpoint / complete
        │
  子 Agent ×N（Mock Agent 或真实 Agent）
```

主 Agent 只负责把用户请求拆成 `total` 份并调用 `create_job`，执行期间不派活，也不维护子 Agent 的心跳。子 Agent 主动调用 `claim` 领活，任务板返回当前代次、租约截止时间、已确认的 `last_done` 和这些单元的结果；子 Agent 处理完后逐份 `checkpoint`，全部完成后 `complete`；主 Agent 最后 `read` 汇总。

这里采用主从式任务分解，但把“派活和存活判断”下沉到任务板。若主 Agent 逐个指定子 Agent 并监控其存活，它就必须自己处理“网络慢还是进程已经死了”的问题，任务板会退化为结果存储；拉取式结构把这个问题交给租约，主 Agent 在执行期不再是协调的单点。子 Agent 之间是对称的，谁先领取谁执行。

任务板的判定是唯一的。子 Agent 失联时，租约到期后其他子 Agent 可以领取；旧子 Agent 恢复后，因为代次已经增加，它的 `renew`、`checkpoint` 和 `complete` 都会得到 `STALE`。

## 2. 快速开始

Python 3.10 及以上；运行时只用标准库，测试需要 pytest。本机已在 `/home/tanger/miniconda3/envs/board` 中安装了 pytest，后续命令以该解释器为例。

```bash
# 全部测试
/home/tanger/miniconda3/envs/board/bin/python -m pytest

# kill 后接管；同时运行 checkpoint 与 restart 两种恢复方式
/home/tanger/miniconda3/envs/board/bin/python -m experiments.failover --mode both

# 暂停、接管、旧代次提交
/home/tanger/miniconda3/envs/board/bin/python -m experiments.stale_submit
```

`Makefile` 提供同样的入口，默认使用 `python3`，可以覆盖：

```bash
make test PYTHON=/home/tanger/miniconda3/envs/board/bin/python
make failover PYTHON=/home/tanger/miniconda3/envs/board/bin/python
make stale PYTHON=/home/tanger/miniconda3/envs/board/bin/python
```

如果需要把包安装到其他环境，可以执行 `pip install -e .`；测试依赖用 `pip install -e ".[dev]"`。

## 3. 目录与职责

| 路径 | 职责 |
|---|---|
| `agentboard/errors.py` | 错误码；区分任务板已判定的 `BoardError` 和未得到判定的 `TransportError` |
| `agentboard/protocol.py` | 4 字节大端长度前缀加 UTF-8 JSON 的帧格式与帧长上限 |
| `agentboard/store.py` | SQLite 连接、schema、`BEGIN IMMEDIATE` 事务边界 |
| `agentboard/board.py` | 任务状态机：领取、续租、检查点、完成、读取，以及租约、代次、序号的判定 |
| `agentboard/server.py` | 多线程 TCP 服务端，按白名单分发 RPC；独立进程入口 |
| `agentboard/client.py` | SDK 传输层：长连接、重连、退避重试；不重试语义错误 |
| `agentboard/worker.py` | SDK 执行循环：领取、后台续租、顺序处理、检查点、完成 |
| `experiments/workload.py` | 确定性的 Mock 工作负载与最终摘要 |
| `experiments/mock_agent.py` | Mock Agent 进程，输出逐行 JSON 事件 |
| `experiments/common.py` | 启动任务板、拉起 Agent、等待、指标与结果校验 |
| `experiments/failover.py` | kill 后接管；checkpoint 与 restart 两种恢复方式 |
| `experiments/stale_submit.py` | 暂停、接管、旧代次写入、恢复旧 Agent |
| `tests/` | 协议、任务板、检查点、服务端/客户端、Worker 的测试 |

`agentboard/` 是中间件本身；`experiments/` 是使用 SDK 的应用层和实验脚手架。报告里说明自研代码边界时，可以按这个划分列出：租约、代次、检查点、恢复和协议在 `agentboard/`，Mock Agent 和测量脚本不在中间件内。

## 4. 关键机制

### 4.1 租约与代次

`claim` 在任务未完成、且当前租约不存在或已过期时，把代次加一，写入负责人、租约截止时间和 TTL。若同一 Agent 在租约有效期内重复调用 `claim`，任务板返回原来的代次和剩余租约，不递增代次；这是为了让“请求已执行但响应丢失”后的重试不会作废自己刚拿到的租约。另一个 Agent 在租约有效期内领取会得到 `LEASE_HELD`。

`renew` 要求状态为 `RUNNING`、代次匹配、租约未过期。截止时间一过，即使代次仍然匹配，续租也返回 `STALE`。原因不是旧负责人一定已经被替换，而是其他 Agent 从这一刻起可以合法领取；如果任务板接受续租，就可能出现两个都认为自己持有租约的负责人。把过期视为不可逆的失去授权，比“再宽限一次”更安全。

只使用租约不够。网络卡顿和进程退出从任务板外部看是一样的；如果只看续租是否及时，任务板会在超时后让别人接管，但旧进程可能仍然活着并在之后提交。代次在每次换人时递增，所有写操作都必须带当前代次；旧进程的写入在判定阶段就被拒绝。租约回答“什么时候可以换人”，代次回答“换人之后谁的提交算数”。

`claim` 的判定顺序是：任务已完成时返回 `ALREADY_DONE`；租约有效且负责人相同，返回原来的代次与租约；租约有效但负责人不同，返回 `LEASE_HELD`；其余情况分配新代次并写入新租约。租约过期不会立刻把状态改回 `PENDING`，而是保留 `RUNNING` 和旧负责人，等下一次 `claim` 发现截止时间已过时再覆盖。这样不需要后台清扫线程，过期判定是惰性的，依据仍然是任务板的时钟。

### 4.2 检查点与断点恢复

`checkpoints` 表以 `(task_id, seq)` 为主键，`seq` 从 1 开始，保存应用自定义的 JSON 结果和它的 SHA-256。`tasks.last_done` 表示已经提交的连续前缀长度。插入检查点行和推进 `last_done` 在同一个 SQLite 事务里完成，因此 `last_done` 不会指向一个不存在的结果；接手者读到 `last_done` 时，前 `last_done` 份文档的结果都已经可读。

`checkpoint` 只接受两种序号：`seq == last_done + 1` 时插入新行并推进进度；`seq <= last_done` 时视为重试，比较 payload 的校验和，相同返回 OK，不同返回 `CONFLICT`。大于 `last_done + 1` 的序号返回 `SEQ_GAP`。要求连续提交把 `last_done` 保持成完整前缀，接手者从下一个位置继续即可，不需要维护缺失位图；代价是同一任务上的检查点不能乱序或并行提交，这与逐份处理文档的负载相符。

Worker 领取任务时，`claim` 返回 `entries`，即 1 到 `last_done` 的 payload。Worker 从 `last_done + 1` 开始处理；对于需要前序结果的 Agent，这些条目就是接手后继续工作所需的共享上下文。中间件不解释 payload 的内容，只负责把它和进度一起持久化。

检查点写在每份单元完成之后。若进程在检查点之前退出，这一份会被接手者重做；若在检查点之后退出，这一份不会重做。这个顺序决定了“最多重做当前一份”的上界。检查点间隔越短，故障后的重做量越小，但写入次数和事务开销越大；报告讨论节可以用实验里的 `redo_docs` 和完成时间来讨论这个权衡。

### 4.3 完成与唯一最终结果

`complete` 先检查任务是否已经是 `DONE`；如果是，返回 `ALREADY_DONE` 和已经保存的最终结果，不覆盖它。这个检查放在代次检查之前，使“响应丢失后的重试”和“另一个 Agent 已经完成”都落到同一个安全结果：第一个成功的完成操作胜出，之后任何完成请求都不能替换最终结果。

任务仍是 `RUNNING` 时，`complete` 依次检查代次与租约、`last_done == total`，然后在同一个事务里写入 `final_result`、把状态改为 `DONE`、清除租约。完成后 `claim` 返回 `ALREADY_DONE`，`renew` 和 `checkpoint` 返回 `STALE`。这样“最终结果只接纳一个”不是靠调用方自觉，而是由状态转换和事务保证。

### 4.4 幂等重试

客户端在连接断开、超时或帧错误时重试；任务板返回的 `BoardError` 不重试，因为它是一次已经作出的判定。重试之所以安全，是因为每个会改变状态的操作都有幂等语义：

| 操作 | 幂等键或判定 |
|---|---|
| `create_job` | 相同 `task_id` 和 `total` 返回当前状态；不同 `total` 返回 `CONFLICT` |
| `claim` | 同一负责人且租约有效时返回同一代次与租约 |
| `renew` | 同一代次和有效租约；重复续租只会把截止时间继续往后延长 |
| `checkpoint` | `(task_id, seq)`；相同 payload 返回 OK，不同 payload 返回 `CONFLICT` |
| `complete` | 任务已是 `DONE` 时返回 `ALREADY_DONE` 和已保存结果 |
| `read` | 只读 |

请求编号只用于把响应和请求配对，以及在响应编号不匹配时发现连接失步；它不承担去重职责。去重由操作自身的语义完成，因此重试在断线、重连甚至服务端重启之后仍然有效，不需要一份会随进程消失的请求缓存。

### 4.5 Worker 的执行顺序

Worker 领取成功后启动后台续租线程，按 `ttl/3` 的间隔调用 `renew`；主线程按顺序处理单元，每完成一个单元就同步提交检查点，只有收到 OK 才进入下一个。续租使用独立的 `BoardClient` 连接，原因是主线程可能正阻塞在一次检查点请求上；如果两者共用连接和客户端锁，续租会被排在检查点后面，长请求可能让租约在等待中过期。

主线程在每个单元开始前和提交检查点前检查 `lease_lost`。续租收到 `STALE` 时，后台线程置位该事件；主线程放弃当前单元并返回 `STALE`，不再向任务板写入。全部单元提交后，Worker 调用 `finalize` 计算最终结果并调用 `complete`；`ALREADY_DONE` 视为成功结束，`STALE` 返回租约丢失，`INCOMPLETE` 作为错误上报。

Worker 不自动重新领取已经丢失的任务。是否重新排队是上层调度策略；把重新领取放进 Worker 会让“旧执行者停止”和“新执行者接管”的边界变得模糊，也会让故障实验更难解释。Mock Agent 在租约丢失后直接退出，由实验脚本决定是否再启动新的 Agent。

## 5. 故障场景与实测

### 5.1 kill 后接管

`experiments/failover.py` 创建包含 `total` 份文档的任务，启动 Agent A；任务板确认 `last_done` 达到 `kill_after` 后，脚本等待 A 的日志出现下一份单元的 `work_started` 事件，然后发送 `SIGKILL`。这个时点位于上一份检查点之后、当前份检查点之前，因此当前份的计算会丢失，接手者必须重做。A 的租约到期后，Agent B 领取任务，从领取结果中的 `last_done + 1` 继续。

默认参数是 `total=20`、`kill_after=6`、`ttl=1500ms`、单元处理延迟 80–200ms、`seed=0`。一次运行的输出如下：

```text
mode        recovery_ms  redo_docs  completion_ms  complete_events  verified
checkpoint         1545          1           4549                1      True
restart            1542          7           5207                1      True
```

`recovery_ms` 是从杀死 A 到 B 的 `CLAIM` 事件的毫秒数，主要由剩余租约和领取轮询间隔决定，这一次约为一个 TTL。`redo_docs` 统计 `work_started` 事件在同一 `seq` 上被重复发起的次数，因此包含被杀死时尚未完成、也没有写出 `processed` 事件的那一份。checkpoint 模式只重做丢失的当前一份；restart 模式让 B 从第 1 份开始重放，重做了 A 已经开始过的 7 份，完成时间也更长。两种模式的最终结果都通过逐份摘要校验，事件表里都只有一个 `COMPLETE`。

checkpoint 模式的 `redo_docs` 上界是 1，因为 Agent 一次只处理一份，检查点在每份之后提交；A 被杀死时最多只有一份既没有提交、又已经开始处理。restart 模式的 `redo_docs` 取决于 A 在死亡前已经开始的份数，通常等于 `kill_after` 加上正在处理的那一份。这两个数字可以直接用来比较恢复策略。

### 5.2 暂停后的旧代次提交

`experiments/stale_submit.py` 启动 Agent A，等 A 提交 `pause_after` 个检查点后用 `SIGSTOP` 暂停。A 的续租线程随之停止，租约到期。脚本轮询 `read` 直到 `lease_valid` 为 false，然后用探针 Agent 领取任务，代次从 1 变为 2。在接手者继续执行期间，用旧代次分别调用 `renew`、`checkpoint` 和 `complete`，三者都应返回 `STALE`；这些拒绝会写入 `REJECT_STALE` 事件。随后启动 Agent B（与探针同一 `agent_id`，因此领取是幂等的）从当前 `last_done` 继续，直到完成。

B 完成后，脚本再用旧代次调用 `complete`，此时任务已经是 `DONE`，返回 `ALREADY_DONE`，最终结果仍然是 B 写入的那一个。最后脚本向 A 发送 `SIGCONT`；A 的主线程或续租线程发现代次已经过期，Worker 返回 `STALE`，进程以退出码 3 结束，不再提交。

默认参数是 `total=12`、`pause_after=4`、`ttl=1200ms`、单元处理延迟 80–180ms、`seed=1`。一次运行的关键字段如下：

```text
old_epoch=1  new_epoch=2  takeover_delay_ms=1077
stale_write_codes={"renew": "STALE", "checkpoint": "STALE", "complete": "STALE"}
after_done_code=ALREADY_DONE  stale_rejects=3  complete_events=1  verified=True
agent_a_after_resume: status=exited, returncode=3, outcome.status=stale
agent_b: returncode=0, outcome.status=done
```

`takeover_delay_ms` 是从暂停到探针领取的时间，包含剩余租约和轮询间隔。三笔旧代次写入都发生在任务仍为 `RUNNING` 时，因此各留下一条 `REJECT_STALE`；A 恢复时任务已经 `DONE`，它的尝试只会得到 `STALE` 或 `ALREADY_DONE`，不会改变最终结果。

### 5.3 运行方式与指标

两个脚本都把结果整理成 JSON 打印到标准输出，包含参数、时间戳、事件计数、每个 Agent 的退出状态和结果校验。脚本在等待超时、校验失败或必要的错误码不匹配时返回非零退出码，并在退出前终止仍存活的 Agent、关闭任务板。随机种子固定时，各单元的处理延迟可复现；租约和进程调度仍会带来少量毫秒级差异。

自动化实验把任务板托管在编排进程的线程里，因为编排器需要直接读取事件表并在结束时干净地关闭数据库。被测试的 Agent 仍然是独立子进程，`kill` 和 `SIGSTOP` 是真实的进程故障。服务端本身可以用独立进程启动：

```bash
python -m agentboard.server --db build/board.db --port 7100
```

手工演示时，先启动服务端，再用 `BoardClient` 创建任务，然后分别启动两个 Mock Agent。第一个 Agent 运行期间执行 `kill -9`，第二个 Agent 会在租约到期后领取并继续；最后用 `read` 查看状态和结果。Mock Agent 的标准输出是逐行 JSON，可以直接看到领取、`work_started`、检查点、续租和最终状态。

## 6. 测试

`tests/` 覆盖以下内容：

- 协议帧的往返、分片读取、超长帧、非法 JSON 和连接关闭。
- 创建任务的幂等与冲突；领取、同 Agent 重复领取、他人持有租约、租约过期后的接管。
- 续租的延长与过期边界；旧代次续租、检查点和完成被拒绝。
- 检查点的连续前缀、重复 payload、冲突 payload、序号跳跃；检查点与 `last_done` 的一致性。
- 完成的 `INCOMPLETE`、`ALREADY_DONE`、完成后领取和写入被拒绝。
- 多线程同时领取同一个任务时恰好一个成功；关闭并重新打开数据库后状态和检查点仍在。
- 真实 TCP 上的客户端/服务端往返和错误码传递。
- Worker 的正常完成、处理期间续租保持租约有效、`resume=False` 的重放路径和已完成任务的处理。

单元测试使用可注入的假时钟推进租约时间，避免依赖真实睡眠；服务端、客户端和 Worker 的集成测试在临时端口上启动真实服务端。当前共 32 个测试，在 `board` 环境中全部通过。

## 7. 第三方组件与自研代码边界

运行时只使用 Python 标准库：`socket` 提供 TCP，`sqlite3` 提供事务和持久化，`threading` 提供服务端连接处理与 Worker 续租线程，`hashlib` 提供 payload 校验和，`json` 提供协议与持久化编码。没有使用 Kafka、Redis、Ray、AutoGen 或 Dapr，也没有把某个现成框架包装成中间件。

SQLite 在这里提供的是单机事务和已提交数据的持久化，不是分布式复制或共识。租约与代次的判定、检查点的连续性、条件更新、恢复位置的计算、Worker 的续租与停止逻辑、TCP 帧协议、客户端重试和错误语义都在 `agentboard/` 中实现。`experiments/` 只负责模拟工作负载、注入故障和测量，不属于中间件的自研机制。

## 8. 已知限制

任务板是单个进程，没有复制或共识。它提供所有状态转换的唯一判定点，因此实现简单、判定明确；代价是任务板本身是单点。报告应把可用性边界写清楚：已确认的检查点依靠 SQLite WAL 和 `synchronous=FULL` 持久化，任务板重启后可以读取，但这不是高可用方案。

任务板崩溃不在主要故障模型内。实验只注入 Agent 崩溃和暂停；如果任务板在租约有效期内重启，租约仍按墙钟时间判断，过期后新的领取会递增代次。这个行为可以扩展成“杀掉任务板并重启”的附加实验，但当前没有实现。

旧代次拦截针对协作式 Agent，不针对恶意节点。代次是递增整数，知道当前值的进程就可以提交；本项目假设 Agent 不会伪造当前代次。若要防止恶意写入，可以在领取时返回随机租约令牌，并在后续写入中校验；当前版本没有这个令牌。

外部工具资源的租约没有实现。任务板已经用 `(owner, epoch, lease_until)` 表达“谁在什么时候有写权限”，同样的判定可以迁移到按 `resource_id` 组织的资源表；首版聚焦任务状态与断点恢复，不在代码中留下未使用的资源接口。报告不应把这一项写成已经实现。

可暂停、可丢包的 TCP 代理没有实现。`SIGSTOP`/`SIGCONT` 已经能制造“进程还活着但无法续租”的状态，这是租约要处理的情形；TCP 代理会增加丢包和乱序维度，但当前协议建立在 TCP 的有序可靠传输之上，这部分属于传输层假设。

`claim` 和 `read` 一次返回全部已提交的 entries，单条 payload 和整个响应受帧长上限约束，没有分页。这个限制适合百份量级的文档任务；如果单个任务的中间结果很大，需要增加分段读取接口。

Worker 的续租线程运行在同一个 Python 进程里。Mock Agent 的处理以睡眠为主，不会长期占用 GIL；如果真实处理是长时间纯 CPU 计算，续租线程可能被延迟，租约在极端情况下会在处理期间过期，当前一份结果会被丢弃并由接手者重做。I/O 密集的 LLM 调用不受这个问题影响，因为等待网络时 GIL 会释放。

Worker 在租约丢失后结束本次运行，不自动重新领取任务。重新领取属于上层调度策略，当前由实验脚本决定是否启动新的 Agent。

`resume=False` 的从头重跑基线依赖 Mock 结果的确定性：同一 `(task_id, seq)` 重算出的 payload 必须相同，重复检查点才能通过校验和比较。真实 LLM 任务的两次输出可能不同，因此这个模式只用于测量重复计算量，不是生产环境的恢复路径。

## 9. 与报告的对应

报告第 5 节“关键机制设计”对应 `agentboard/board.py` 中 `claim`、`renew`、`checkpoint`、`complete` 的判定顺序，以及检查点行与 `last_done` 同事务提交的写法。第 6 节“系统实现”按本文件第 3 节的目录划分说明自研代码与实验脚手架的边界，并给出 `checkpoint` 中条件更新的代码片段。第 7 节“实验与评估”可以使用 `failover` 与 `stale_submit` 输出的 `recovery_ms`、`redo_docs`、`takeover_delay_ms`、`stale_write_codes`、`stale_rejects` 和 `complete_events`。第 8 节“讨论与局限性”可以直接使用第 8 节列出的单任务板、非恶意 Agent、无分页、无资源租约和 Worker 不自动重新领取等边界。

`report/main_cn.tex` 的第 3--6 章已经按本仓库的实现写入，包括需求与设计空间、系统架构与时序图、租约与检查点机制，以及模块划分、协议、条件更新和 Worker 恢复流程。第 1、2、7--9 章以及附录仍是提纲，后续再补。
