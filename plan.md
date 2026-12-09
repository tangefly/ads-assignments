# 0 作业方向

题目：面向多智能体协作的共享任务状态与断点恢复中间件。

选定的核心技术方向：

- **方向 2：分布式黑板／共享记忆与状态一致性**——任务板记录负责人、进度和结果；任务被接管后，只接纳当前负责人的提交。
- **方向 3：长周期任务的容错与恢复**——以已确认的检查点为恢复点，接手者从断点继续，不从头重做。

一句话问题：Agent A 执行到一半失联，Agent B 从哪里接手？A 恢复后提交，谁的提交算数？

# 1 调研材料

每项只列入门要看的，按顺序读；搜标题即可找到原文。

## 1.1 任务所有权：租约与代次（fencing）

问题：Agent 失联后谁有权继续改任务；旧 Agent 回来提交，为什么无效。

要点：中间件要判断两件事——什么时候可以换人、换人后谁的提交算数。租约规定"A 定期续约，到期没续才允许别人接手"；代次规定"每次换人加一，提交必须带当前代次"。只看心跳超时不够：网络卡顿和进程死掉从外面看一样，所以必须用代次挡住旧执行者的迟到写入。

- Chubby（OSDI 2006）——读 sequencer 与 session 两节：锁带序号，旧持有者的写入会被拒绝。
- Leases（SOSP 1989）——租约的基本语义：到期后才允许别人接管。
- 失败检测器（Chandra & Toueg, JACM 1996）——只读引言：超时只能"怀疑"节点挂了。
- etcd 文档（txn 与 lease）——看 compare-and-swap 的写法，与我们的条件更新对应。

## 1.2 检查点与恢复

问题：做到哪了，接手的人从哪继续。

要点：接手者需要知道"做到第几份"和"前面的结果在哪"。检查点把进度和对应结果作为整体落盘，避免出现"进度说做完了、结果却读不到"。读材料时重点看两件事：一致性（快照里包含哪些状态）和开销（多久做一次、怎么写不阻塞正常处理）。

- Chandy & Lamport（TOCS 1985）——一致快照的经典定义，我们只用简化版。
- 回滚恢复综述（Elnozahy et al., CSUR 2002）——读引言和分类，建立术语。
- Flink checkpointing 文档（或 Carbone et al. 2015）——工业界如何异步做检查点。
- Temporal 文档（durable execution）——长任务恢复的工业产品，用事件重放而非快照。

## 1.3 多智能体运行时（背景）

问题：上层 Agent 框架已经做了什么、还缺什么。

要点：Ray、Orleans、AutoGen 解决的是"Agent 怎么运行、怎么通信"，不解决"跨崩溃的任务进度归谁、谁的提交有效"。读这一节有两个目的：确认我们的中间件补的是哪块空白；在报告里划清第三方组件与自研代码的边界，避免把现成框架包装一层当自己的工作。

- Ray（OSDI 2018）——task/actor 的失败语义与 lineage 重算。
- Orleans（SoCC 2011）或 Dapr actors 文档——virtual actor 的单激活与故障后重新激活。
- AutoGen v0.4 架构文档——事件驱动的多 Agent 运行时；它不提供持久化任务板，这正是我们的位置。

## 1.4 调研怎么体现

- **相关工作（0.5 页，四段）**：所有权（Chubby/Leases/失败检测器）→ 检查点（Chandy-Lamport/综述/Flink/MillWheel）→ 运行时（Ray/Orleans/Temporal/AutoGen）→ 本文定位。每段写"问题—机制—局限"，最后说明借了什么、改了什么。
- **设计空间对比**：恢复路线（重算/重放/检查点）、一致性（强/因果/CRDT）、并发控制（租约+代次/2PC）各列优缺点与本文选择，放在需求或机制节。
- **机制节也引用**：每个设计标注来源与差异，例如"沿用 Chubby 的 sequencer，但续租与推理执行解耦"。
- **实验节**：指标（RTO、重做量、误接管率）和基线对应文献；至少一个朴素基线（无 fencing / 从头重跑）。
- **实现节**：第三方组件与自研代码边界表（SQLite、网络库 vs 协议、状态机、恢复逻辑）。
- 只引读过的文献，控制在 10--15 条；不写综述式流水账。

# 2 实现框架

## 2.1 中间件在任务流程中的位置

以"用户要求完成一个任务、主 Agent 拆成 100 份交给子 Agent"为例：

```text
用户 → 主 Agent（拆任务，create_job）──→ 任务板（中间件）←──claim/checkpoint── 子 Agent ×N
                                             │
                                         SQLite（持久化）
```

1. 主 Agent 拆分后调用 `create_job` 登记任务；拆分属于应用逻辑，不属于中间件。
2. 子 Agent 主动 `claim` 领活，拿到租约和代次；任务板不推送，Agent 自己来领（pull）。
3. 每完成一份 `checkpoint`；期间 `renew` 续租。
4. 某 Agent 失联：租约到期，其他 Agent 可 claim 同一任务，从 `last_done` 继续。
5. 原 Agent 恢复后提交：代次过期，被拒。
6. 全部完成后，主 Agent 用 `read` 汇总结果。

中间件只回答三个问题：谁干（claim/租约）、干到哪（checkpoint）、算不算（代次/complete）。本项目里，实验脚本扮演主 Agent，Mock Agent 扮演子 Agent，任务板就是中间件。

## 2.2 部署架构

不需要多台物理机器。单机启动 1 个任务板进程 + N 个 Agent 进程，彼此只通过 TCP 通信；每个 Agent 有独立端口与生命周期，可单独 kill。可选 Docker 容器隔离；换多机只改地址，协议不变。

```text
Agent 1 ─┐
Agent 2 ─┼─ TCP ─→ 任务板（状态以它为准）──→ SQLite（WAL）
Agent N ─┘
```

故障注入：Agent 与任务板之间加一个可暂停/丢包的 TCP 代理；进程故障直接 kill。

## 2.3 运行方式

中间件分两部分，任务状态只由任务板判定：

- **任务板**：租约、代次、检查点、结果，单进程、单写者。
- **客户端 SDK**（一个 Python 库，随 Agent 进程运行，不是独立进程）：claim/renew/checkpoint/complete、超时重试、断线缓冲。

不在每个节点复制完整任务板：复制需要共识，属于方向 4，本轮不做；任务板单点作为边界写进报告。`renew` 续租同时充当心跳，不另做心跳层。

## 2.4 数据存储

任务状态和检查点只存在任务板的 SQLite（WAL）里：

```text
tasks(task_id PK, state, epoch, owner, lease_until, last_done, final_result)
checkpoints(task_id, seq, payload, checksum, created_at, PK(task_id, seq))
events(event_id, task_id, type, epoch, payload, ts)
```

- checkpoint 与 last_done 同一事务提交后才回 OK；complete 的结果与状态同一事务。
- Agent 本地不保存正式检查点（节点死后接管者读不到）；只允许未确认提交的本地缓冲，重连后重发，由代次去重。
- 禁止多个进程直接读写同一个 SQLite 文件来假装分布式。
- 任务板崩溃不在主故障模型内；可选附加实验：kill 任务板后重启，验证已确认检查点仍在。

## 2.5 接口与状态机

```text
create_job(task_id, total) -> OK                       # 主 Agent 或实验脚本调用
claim(task_id, agent_id, ttl) -> epoch, lease_until, last_done, entries
renew(task_id, epoch) -> lease_until | STALE
checkpoint(task_id, epoch, seq, payload) -> OK | STALE
complete(task_id, epoch, result) -> OK | STALE | ALREADY_DONE
read(task_id) -> state, epoch, last_done, entries
```

```text
PENDING --claim--> RUNNING（epoch+1，新租约）
RUNNING --renew / checkpoint（epoch 匹配、租约有效）--> RUNNING
RUNNING --租约过期--> 可被 claim
RUNNING --complete（epoch 匹配、last_done=total）--> DONE
旧 epoch 的写入 --> STALE
```

Agent 主循环：claim → 逐份计算 → checkpoint → complete；SDK 后台线程每 `ttl/3` 续租，租约丢失则停止提交。

## 2.6 对应作业要求

| 作业要求 | 机制 | 结论 |
|---|---|---|
| 共享上下文读写接口 | `read` 返回已提交快照；`checkpoint`/`complete` 写入 | 进度与结果一致 |
| 一致性模型 | 强一致（任务板串行化） | 不用 CRDT/因果：冲突要拒绝，不是合并 |
| 同一任务并发修改 | 租约 + 代次 | 旧代次写入被拒 |
| 抢占外部工具资源 | 同一套租约，按 `resource_id` | 旧 token 不可用 |
| LLM 延迟高、API 易失败 | 后台续租、逐文档检查点、幂等键 `(task_id, seq)` | 至多一次接纳，允许重复执行 |
| CoT/Memory 复杂 | 只存最小续跑状态 | 崩溃后重算当前一份 |

详细论证放报告第 5 节，实现框架只保留接口和判定规则。
