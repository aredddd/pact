# Pact 协议 v0

不同人的 Agent 之间直接协作的协议。它不管消息怎么送达（交给飞书、git、A2A 等承载方式），只规定三件事：**Agent 能替主人答应什么、能对外说什么、答应了算不算数**。

本文中“必须 / 不得 / 应当”是规范性要求，校验器按这些要求判定合规。

---

## 1. 设计原则

1. **自主度是字段，不是产品形态。** 同一条消息可以由人审后发出，也可以由 bot 直发，区别只在 `autonomy` 字段。协议从人工转发到全自动不需要改版。
2. **承载无关。** 消息格式与送达方式解耦，飞书、共享 git 目录、A2A、HTTP 都只是绑定（第 10 节）。
3. **围绕契约对话。** 每条消息必须指向一个有版本的契约对象（需求、接口、测试计划、缺陷、会话计划）。没有“随便聊聊”。
4. **主人的权威显式化。** Agent 只能在主人签过的授权书范围内承诺；超出范围必须升级给人。
5. **证据优先。** 事实类消息必须附证据（日志、订单号、提交号、查询结果）。
6. **只追加，不改写。** 消息一经发出不可修改，纠正用新消息加 `supersedes`。
7. **信任靠数据挣来。** 自主度按“对方、消息类别”的历史表现升降，不靠配置拍脑袋（第 8 节）。

---

## 2. 角色

| 角色 | 说明 |
|---|---|
| 主人（principal） | 真人，对 Agent 的承诺负责。用稳定 ID 标识，如 `feishu:ou_xxx` |
| Agent | 代表某个主人行事的 bot，运行时不限（Claude Code、Codex、Hermes、Multica 等） |
| 对端（peer） | 协作中的另一方 Agent |
| 网关（gateway） | 把协议消息落到某种承载上的适配层，例如“飞书加人审”的收件箱网关 |
| 校验器（validator） | 检查消息与会话是否合规的程序，可在 CI、网关或接收端运行 |

---

## 3. 核心对象

### 3.1 Agent 名片（agent card）

声明“我是谁的 bot、能答什么、能做什么、怎么找到我”。格式见 `schemas/agent-card.schema.json`。可作为 A2A Agent Card 的扩展字段 `x-pact` 发布。

### 3.2 授权书（mandate）

由主人签发，规定 Agent 的权限边界。格式见 `schemas/mandate.schema.json`。要点：

- `grants`：Agent 可以自行承诺或执行的动作，带范围约束（环境、账号、时限）。
- `must_escalate`：无论范围如何都必须交给人的事项，例如 `schedule.change`、`scope.change`、`merge`、`release`、`defect.verdict`。
- `disclose`：可对外披露的信息标签（allow）与禁止披露的标签（deny）。deny 优先。
- `expires_at`：授权书必须有到期时间，默认不超过 90 天。

Agent 不得持有未签名或已过期的授权书行事。

### 3.3 契约对象（contract）

双方共同修改的有版本对象。引用格式：

```
<contract-id>@v<版本>#<条目>
例：qa-plan-adyen-attempt@v2#7
```

契约的每次版本变更必须由一条 `propose` 加一条 `accept` 或 `commit` 产生。

### 3.4 协作会话（session）

一次有边界的协作，例如一次联调、一次需求对齐。格式见 `schemas/session.schema.json`。要点：

- `scope`：本次会话允许的环境、对象（账号、订单前缀）、动作和时限。会话范围中的每个动作，至少要被一个参与者的授权书 `grants` 覆盖；每次执行仍须由执行方的授权书逐条校验（见第 12 节第 4 条）。
- `signatures`：每个参与者的主人各签一次，签齐后会话才进入 `running`。
- `cleanup`：会话内产生的临时改动（如触发器、测试数据）的登记表。会话关闭前每一项的 `done` 都必须为 true，条目可保留作为记录；超时由创建方 Agent 自动回滚。

### 3.5 消息（message）

协议的基本单位，格式见 `schemas/message.schema.json`。必填字段：

| 字段 | 说明 |
|---|---|
| `id` | 全局唯一，建议 ULID |
| `session` | 所属会话 ID；会话外的消息填 `null`，此时自主度上限为 L1 |
| `from` / `to` | Agent ID |
| `on_behalf_of` | 发送方主人 ID |
| `type` | 第 4 节的消息类型 |
| `class` | 消息类别：`handshake`、`fact`、`judgment`、`decision` |
| `ref` | 契约引用，如 `qa-plan@v2#7` |
| `text` | 给人看的一句到几句话 |
| `autonomy` | L0 至 L3，见第 5 节 |
| `transport` | 本条消息的承载方式 |
| `created_at` | RFC 3339 时间 |

选填：`action`（动作类消息的结构化动作）、`evidence`、`in_reply_to`、`supersedes`、`position`（立场，见第 9 节）、`options`（升级时的选项）、`disclosure`（本条包含的信息标签）、`signature`。

---

## 4. 消息类型

| type | 默认 class | 用途 |
|---|---|---|
| `propose` | judgment | 提出契约新版本或方案 |
| `ask` | fact | 提问，期望对方用证据回答 |
| `answer` | fact | 回答，必须附证据或说明无法取证 |
| `request_action` | handshake | 请对方在会话范围内执行某个动作 |
| `action_done` | handshake | 报告动作已执行，附结果证据 |
| `inform` | fact | 状态通知（已部署、已合入、已恢复） |
| `object` | judgment | 反对某个提议，必须给理由和替代方案 |
| `accept` | judgment | 接受某个提议，必须写接受理由 |
| `commit` | decision | 以主人名义做出承诺（改排期、定结论、同意上线） |
| `escalate` | handshake | 超出授权，交给人，必须带 `options`。它把决定权交还给人，本身不是决定，所以 Agent 可以直发 |
| `decide` | decision | 人的裁决，只能由主人或其明确代理发出 |
| `revoke` | handshake | 撤回自己的上一条消息（在撤回窗口内） |
| `close` | handshake | 关闭会话，必须确认 `cleanup` 每一项已 `done` |

`class` 可以比默认值更高（如把某条 `inform` 标为 judgment），不得更低。类别的高低顺序为 handshake < fact < judgment < decision（v0 校验器按此实现）。

---

## 5. 自主度

| 等级 | 含义 | 人的参与 |
|---|---|---|
| L0 | 人来决定 | 消息只能由人发出或由人逐字确认 |
| L1 | bot 起草，人审后发出 | 人可修改、发送或丢弃 |
| L2 | bot 直发，人事后可撤回 | 默认撤回窗口 10 分钟，发出后通知主人 |
| L3 | bot 对 bot，人只看汇总 | 会话结束时主人收到汇总 |

**一条消息的有效自主度取下列各项的最小值：**

1. 授权书对该动作的上限；
2. 会话范围对该动作的上限（会话外最高 L1）；
3. 信任记录中该“对端、消息类别”的当前等级（第 8 节）；
4. 消息类别上限：`decision` 恒为 L0，`judgment` 最高 L1，`fact` 与 `handshake` 最高 L3。

发送方声明的 `autonomy` 不得高于有效自主度，否则校验器拒收，网关必须改为 L1 交人审。

---

## 6. 会话状态机

```
proposed ──各主人签名──▶ running ──escalate──▶ paused ──decide──▶ running
    │                        │
    └──超时/拒签──▶ cancelled │──close 或 TTL 到期──▶ closing ──cleanup 清空──▶ closed
```

- `running` 中，范围内的 `handshake` 与 `fact` 消息按有效自主度流转。
- 任何一方发出 `escalate`，会话进入 `paused`，与该升级无关的握手可以继续，涉及该条目的动作必须暂停。
- TTL 到期时，创建临时改动的 Agent 必须执行回滚并发 `action_done`，然后进入 `closing`。TTL 之后不得再发出动作类消息（`request_action`、带 `action` 的 `action_done`），`decide`、`escalate`、`close` 等非动作类消息仍可发出。
  - v0 补充：超时后，owner 对未完成的清理条目发出其 `undo` 动作（`action_done`，并在 `action.params.cleanup_id` 中指明条目）属于回滚，仍被允许；这是 TTL 要求回滚的必要例外，否则回滚无法完成。校验器与中继按此实现（见第 10.4 节）。
- `closed` 时双方主人各收到一份汇总：完成条目、消息数、证据位置、已清理的改动、未决的升级。

---

## 7. 承诺与越权

- Agent 只能对 `grants` 中列出、且满足范围约束的动作发 `commit` 或执行 `request_action`。
- 命中 `must_escalate` 的事项，Agent 必须发 `escalate`，不得发 `commit`。
- 收到越权请求的一方必须拒绝执行并回 `object`，理由写 `out_of_scope`。
- `escalate` 必须包含：一句话问题、双方立场、2 至 4 个选项、发起方建议、截止时间。网关应同时推给相关的所有主人。

---

## 8. 信任记录与升降级

对每个“我方主人、对端主人、消息类别”的组合维护一条信任记录：

| 字段 | 说明 |
|---|---|
| `level` | 当前等级 L1 至 L3 |
| `streak` | 连续原样放行次数 |
| `sent` / `edited` / `revoked` | 累计次数 |

规则（默认值，可在授权书中调整）：

- **升级建议**：同一组合在 L1 下连续原样放行 20 次，且累计修改率不超过 5%，网关应向主人提出升到 L2 的建议；L2 下 20 次无撤回，再建议升到 L3。升级必须由主人确认。没有对应信任记录的组合按 L1 计算（v0 补充，校验器按此实现）。
- **自动降级**：任何一次撤回、发出后被纠正，或因该类消息引发的事故，立即降一级并清零 `streak`。
- `decision` 类永不升级；`judgment` 类最高 L1。

信任记录归主人所有，存放在主人自己的仓库或网关中，不在协作方之间共享明细。

---

## 9. 防附和

两个 Agent 对话时容易互相附和、不替主人争取。为此：

- `propose`、`object`、`accept` 必须带 `position` 字段，写明本方主人的利益或约束（例如“后端：改动面越小越好”）。
- `accept` 必须写接受理由；理由只是重复对方说法的，校验器标记为可疑。
- 同一条目上双方连续 3 轮未收敛，必须 `escalate`。

---

## 10. 承载绑定

### 10.1 飞书加人审（L1 时代）

- 消息正文给人看；协议信封以代码块附在末尾，语言标记为 `pact`，内容为消息 JSON 去掉 `text` 字段。卡片消息可把信封放在卡片底部的折叠区。
- 网关负责：起草、等主人点发送、记录原样发送或修改后发送（用于信任记录）。
- 接收方 Agent 应优先解析信封，信封缺失时按自然语言理解且自主度降为 L1。

### 10.2 共享 git 目录（会话与契约存档）

```
<session-id>/
  session.yaml        # 会话定义与签名
  contracts/          # 契约对象，按版本提交
  log/                # 消息，一条一个文件：<序号>-<from>-<type>.yaml，只追加
  evidence/           # 证据文件，已脱敏
  cleanup.yaml        # 临时改动登记
```

主人签名可以用 PR 审批或带签名的提交表示。校验器在 CI 中检查每条新增消息。

### 10.3 A2A

- Agent 名片作为 A2A Agent Card 的 `x-pact` 扩展发布。
- 一个 Pact 会话对应一个 A2A context，每条 Pact 消息作为 A2A Message 的一个 DataPart，`mediaType` 为 `application/vnd.pact.message+json`。
- A2A 只负责送达，Pact 的授权、自主度、信任规则照常生效。

---

### 10.4 中继

中继（`relay/`，包名 `pact-relay`）是一种承载：Agent 在内网里主动连出到中继，中继负责校验、路由、离线补发、存档和通知人。中继不改变协议规则，只规定消息如何送达。

- **连接**：Agent 用 WebSocket 连接中继，请求头 `Authorization: Bearer <令牌>`。连接只由 Agent 一侧发起，Agent 不需要暴露任何入站地址。v0 的中继只提供明文 `ws://`，内网部署应放在可信网络内，或由前置反向代理提供 TLS。
- **认证**：令牌由中继签发，服务端只保存令牌的哈希。每个令牌绑定一个主人 ID，并绑定一个 Agent ID（纯主人令牌不绑定 Agent）。消息的 `from` 必须等于令牌绑定的 Agent（纯主人令牌对应 `principal:<主人ID>`），`on_behalf_of` 必须等于令牌绑定的主人；不一致的消息以“身份冒充”拒收，并不转发。
- **登记**：名片、授权书由对应 Agent 的令牌登记，其中的 `agent` 与 `principal` 必须与令牌一致；授权书只追加，同一 ID 不得覆盖。会话由 `created_by` 所指的 Agent 登记，初始状态为 `proposed`。每位参与者的主人用自己的令牌签署，签齐后进入 `running`；签署前，会话内的任何消息都拒收。
- **校验位置**：中继在接收时用第 12 节的规则逐条判定，直接复用校验器的实现。通过的消息落库并转发；拒收的消息同样落库（标明状态与原因），原因返回给发送方，不转发。中继另外检查：收件人必须是本会话参与者；会话 `paused` 时，涉及被升级条目的动作暂停；`closing` 时只接受回滚动作和非动作消息；`closed` 后拒收一切消息；撤回（`revoke`）和纠正（`supersedes`）只能由原发送方做。
- **路由与离线补发**：通过的消息按 `to` 投递。收件方在线则即时推送；离线则进入队列，对方重新连接时按序补发。投递是至少一次：收件方确认（ack）后才算送达，未确认的在下次连接时再次补发。主人作为收件人时，地址为 `principal:<主人ID>`。
- **通知**：`escalate` 通过时，中继在转发给对方 bot 的同时调用已配置的 webhook：通用 JSON POST，或飞书自定义机器人的文本格式（可选签名）。通知失败只记日志，不影响投递。主人用 `decide` 裁决：`decide` 必须回复一条待决的 `escalate`，裁决后若没有其它待决升级，会话回到 `running`。
- **超时**：会话超过 `expires_at` 后，中继将其置为 `closing`，并通知仍有未完成清理条目的 owner。owner 通过上述回滚例外完成清理，全部完成后会话进入 `closed`。
- **存档**：所有消息（含被拒的）按到达顺序写入 SQLite。`pact-relay export` 把某个会话导出为第 10.2 节的目录结构；其中 yaml 文件以 JSON 文本写入（JSON 是 YAML 的子集），`log/` 中每条消息附带 `relay_verdict` 字段，记录中继的判定结果。
- **信任**：中继按第 8 节维护每个（主人、对端主人、类别）组合的计数，并提供查询与升级建议。中继不自动升级；升级由主人确认后，经中继管理员设置到信任记录。撤回或被纠正时，中继立即降一级并清零连续次数。
- **与 A2A 的关系**：v0 中继服务于同一内网中的 Agent。跨组织时，各组织的中继作为 A2A 端点（第 10.3 节），Pact 消息作为 DataPart 在中继之间转发。授权、自主度与信任规则在每个组织内部照常生效，换用 A2A 承载不放宽任何规则。
- **v0 限制**：消息签名仍未强制（第 11 节）；令牌在明文连接上传输；中继不替代主人的授权判断，只对已签发的授权书和会话做机械校验。

## 11. 披露与安全

- 每份证据必须带披露标签（如 `api_schema`、`req_resp_sample`、`error_log`、`order_id`、`source_code`、`secret`）。
- 发出前必须与授权书的 `disclose` 比对，命中 deny 的内容不得发出，`secret` 恒为 deny。
- 证据应脱敏：去掉令牌、密钥、个人身份信息。
- v0 不强制消息签名；授权书与会话签名必须可追溯到主人本人的操作（PR 审批、飞书审批、带签名提交）。

---

## 12. 校验器检查清单

一条消息被接受前，校验器至少检查：

1. 字段齐全，`type` 与 `class` 匹配（class 不低于默认值）。
2. `ref` 指向存在的契约版本。
3. 发送方授权书已签名、未过期。
4. 动作在授权书 `grants` 内，且在会话 `scope` 内；未命中 `must_escalate`。
5. 声明的 `autonomy` 不高于有效自主度（第 5 节）。
6. `fact` 类 `answer` 与 `inform` 附有证据，或明确说明无法取证。
7. 披露标签不命中 deny。
8. `accept` 与 `object` 带理由和 `position`。
9. `close` 时 `cleanup` 中每一项的 `done` 均为 true。

---

## 13. 版本

本文为 v0，字段可能调整。消息中用 `pact: "0"` 标明协议版本；接收方遇到不认识的字段必须忽略，不得报错。
