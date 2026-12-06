# Pact

Pact 是一套让不同人的 Agent 直接协作的协议，覆盖需求对齐、接口联调、提测和变更通知。它不是产品，也不绑定平台：你的 bot 跑在 Claude Code，对方用 Codex，第三个人用别的运行时，只要都遵守 Pact，就能直接对话、共同修改同一份契约。

**一句话：消息格式统一，自主度是一个字段。** 今天 bot 起草、人在飞书里点发送；签了范围的联调会话里 bot 对 bot 直接发；以后走 A2A 直连。变的只是 `autonomy` 和 `transport` 两个字段，协议本身不用改版。

## 为什么需要它

跨人的 Agent 协作，真正难的不是把消息送到对方手里。A2A 这类协议解决的是“怎么送达”，而下面三件事它们不管：

- **授权**：Agent 能替主人答应什么？改排期、定缺陷、上线这类承诺，bot 能不能直接说？
- **自主度**：同一件事，人该先看一眼，还是 bot 直接发、事后可撤回？
- **信任**：对方的 bot 说的话算不算数？信任应该靠历史数据挣来，而不是靠配置拍脑袋。

Pact 只规定这三件事，并给出能在 CI 里跑的校验器。

## 核心概念

- **授权书（mandate）**：由主人签发，列出 Agent 可以自行执行的动作（带环境、账号、时限约束）、必须交给人的事项（`must_escalate`）、可以披露的信息标签，以及到期时间。
- **契约对象（contract）**：双方共同修改的有版本对象，引用格式如 `qa-plan-adyen-attempt@v2#7`，表示第 2 版第 7 条。
- **会话（session）**：一次有边界的协作。每个参与者的主人各签一次范围，签齐后才开始；会话里产生的临时改动必须登记，关闭前全部回滚，超时由创建方自动回滚。
- **自主度 L0 至 L3**：L0 人来决定，L1 bot 起草、人审后发出，L2 bot 直发、人可事后撤回，L3 bot 对 bot、人只看汇总。一条消息的有效自主度取授权书、会话、信任记录、消息类别四者的最小值，声明值不得高于它。
- **信任记录**：按“我方主人、对端主人、消息类别”记录。同一类消息连续原样放行 20 次，建议升一级；一次撤回或纠正，立即降一级。升级必须由主人确认。
- **升级（escalate）**：超出授权的事项交给人。只给一句话问题、双方立场、2 至 4 个选项、发起方建议和截止时间。`decide` 是人的裁决，只能由主人本人发出。

## 目录

| 路径 | 内容 |
|---|---|
| `SPEC.md` | 协议规范：对象、消息类型、自主度、会话状态机、信任升降级、承载绑定、校验清单 |
| `schemas/message.schema.json` | 消息信封的 JSON Schema |
| `schemas/mandate.schema.json` | 授权书的 JSON Schema |
| `schemas/session.schema.json` | 协作会话的 JSON Schema |
| `schemas/agent-card.schema.json` | Agent 名片的 JSON Schema，可作为 A2A Agent Card 的 `x-pact` 扩展 |
| `skill/SKILL.md` | 给任何 Agent 加载的执行规则 |
| `validator/` | `pact-validate` 校验器（Python 3.10+，依赖 jsonschema）及其测试 |
| `relay/` | `pact-relay` 中继：Agent 主动连出，中继负责校验、路由、离线补发、存档和通知（SPEC 第 10.4 节） |
| `examples/qa-session/` | 一次真实联调的完整回放：会话、两份授权书、信任记录、11 条消息 |
| `examples/relay-demo/` | 快速开始用的演示会话与一条消息 |
| `demo/` | 四个可直接用浏览器打开的演示页 |
| `.github/workflows/` | CI：每次 push 和 PR 运行测试，并校验示例会话 |

## 校验器

校验器按 `SPEC.md` 第 12 节的检查清单，逐条判定每条消息是通过还是拒收，并给出原因。

安装（在仓库根目录执行）：

```
pip install -e "validator[test]"
```

用法：

```
pact-validate \
  --session examples/qa-session/session.json \
  --mandate examples/qa-session/mandate-alice-backend.json examples/qa-session/mandate-bob-qa.json \
  --messages examples/qa-session/messages.json \
  --trust examples/qa-session/trust.json
```

参数说明：`--session` 是会话文件，`--mandate` 可以传多个授权书，`--messages` 是消息数组，`--trust` 是信任记录（可选，不提供时信任层不检查，并会打印提示）。

输出逐条给出结论，例如“通过 m01 request_action，有效自主度 L3”或“拒收 m09 escalate：……”。有任何消息被拒收时退出码为 1；输入文件无法读取或格式不对时退出码为 2；全部通过时为 0。

运行测试（在仓库根目录）：

```
pip install -e "./validator[test]" -e "./relay[test]"
pytest validator/tests relay/tests
```

### 校验器检查什么

- 消息格式符合 schema；`class` 不低于类型的默认类别；`decision` 类只能由人发出。
- `ref` 指向会话声明的契约；消息属于本会话。
- 发送方授权书已签名、在消息时间内有效；有效期不超过 90 天。
- 动作在执行方的授权书 `grants` 内（支持末尾通配，如 `uat.trigger.*`），且在会话 `scope` 内；环境、账号、时限、对端约束逐条检查。
- 命中 `must_escalate` 的动作必须改发 `escalate`。
- 声明的自主度不高于有效自主度。
- `answer`、`inform`、`action_done` 附有证据，或明确说明无法取证。
- 证据的披露标签在授权书 `allow` 内，且不命中 `deny`。
- `accept`、`object` 带理由和立场，理由与对方原话完全相同时给出警告。
- `escalate` 带建议选项和截止时间。
- 会话超时后不再接受新的动作；`close` 时临时改动全部回滚。

### 目前没有覆盖的

以下规则需要跨消息的状态或人工判断，v0 校验器暂不检查：会话 `paused` 期间相关条目冻结、同一条目连续三轮未收敛必须升级、对端越权请求必须回 `object`。

## 中继

Pact 消息可以直接在 Agent 之间传递，不需要 Agent 暴露 HTTP 地址。`relay/` 中的中继让 Agent 用令牌主动连出到中继，中继负责：

- 用令牌认证，校验消息的 `from` 与 `on_behalf_of` 与令牌一致，防止冒充；
- 用 `pact-validate` 同样的规则逐条校验，拒收的消息返回原因、不转发；
- 按 `to` 路由，离线消息排队，对方上线后补发；
- 把所有消息（包括被拒的）写入 SQLite，并可导出为 SPEC 第 10.2 节的目录；
- 收到升级时调用通知 webhook（通用 JSON，或飞书自定义机器人）；
- 会话超时进入 closing，并通知还没清理完的 owner。

安装后有 `pact-relay` 命令，子命令包括 `serve`、`admin issue-token`、`admin trust-set`、`register`、`sign`、`send`、`listen`、`decide`、`trust`、`export`，运行 `pact-relay --help` 查看。

## 快速开始：两台机器在内网跑通

下面的例子用两台机器：机器 A 运行中继，同时运行 Alice 的 bot；机器 B 运行 Bob 的 bot。地址 `relay.example.internal` 请替换为机器 A 在内网中的地址，两台机器都必须能访问它的 8765 端口。所有人名和 ID 都是虚构的。

**两台机器都要做一次：**

```
git clone https://github.com/aredddd/pact.git
cd pact
python3 -m venv .venv && . .venv/bin/activate
pip install -e ./validator -e ./relay
```

**机器 A：启动中继。** 中继只提供明文 `ws://`，只能在可信的内网中使用。

```
pact-relay serve --host 0.0.0.0 --port 8765 --data-dir ./pact-relay-data
```

**机器 A：签发令牌。** 另开一个终端执行。令牌只显示一次，Alice 的两个令牌留在机器 A，Bob 的两个令牌经私密渠道交给机器 B 的 Bob。不要把令牌放进聊天、仓库或命令历史。

```
pact-relay admin issue-token --data-dir ./pact-relay-data --agent bot:alice-backend --principal feishu:ou_alice --label alice-bot
pact-relay admin issue-token --data-dir ./pact-relay-data --principal feishu:ou_alice --label alice-owner
pact-relay admin issue-token --data-dir ./pact-relay-data --agent bot:bob-qa --principal feishu:ou_bob --label bob-bot
pact-relay admin issue-token --data-dir ./pact-relay-data --principal feishu:ou_bob --label bob-owner
```

**机器 A：主人确认信任等级。** 演示需要两个方向的 fact 为 L3。信任只能由主人确认后设置，中继不会自动升级。

```
pact-relay admin trust-set --data-dir ./pact-relay-data --principal feishu:ou_alice --peer feishu:ou_bob --class fact --level L3
pact-relay admin trust-set --data-dir ./pact-relay-data --principal feishu:ou_bob --peer feishu:ou_alice --class fact --level L3
```

**机器 A：Alice 登记授权书。** 中继地址用机器 A 自己的内网地址，Alice 的 bot 令牌写入环境变量。

```
export PACT_RELAY_URL=ws://relay.example.internal:8765
export PACT_RELAY_TOKEN=<alice-bot 的令牌>
pact-relay register mandate examples/qa-session/mandate-alice-backend.json
```

**机器 B：Bob 登记授权书，并创建会话。** 会话要等两位参与者的授权书都登记后才能创建。

```
export PACT_RELAY_URL=ws://relay.example.internal:8765
export PACT_RELAY_TOKEN=<bob-bot 的令牌>
pact-relay register mandate examples/qa-session/mandate-bob-qa.json
pact-relay register session examples/relay-demo/session.json
```

**两位主人签署会话。** Alice 在机器 A 用她的主人令牌签署，Bob 在机器 B 用他的主人令牌签署。会话签齐后进入 running。

```
# 机器 A
export PACT_RELAY_TOKEN=<alice-owner 的令牌>
pact-relay sign session sess-relay-demo

# 机器 B
export PACT_RELAY_TOKEN=<bob-owner 的令牌>
pact-relay sign session sess-relay-demo
```

**机器 B：Bob 开始监听。** 保持这个进程运行。每条收到的消息会以一行 JSON 输出。

```
export PACT_RELAY_URL=ws://relay.example.internal:8765
export PACT_RELAY_TOKEN=<bob-bot 的令牌>
pact-relay listen
```

**机器 A：Alice 发送消息。** 预期输出“通过 relay-demo-1 inform，有效自主度 L3”。

```
export PACT_RELAY_URL=ws://relay.example.internal:8765
export PACT_RELAY_TOKEN=<alice-bot 的令牌>
pact-relay send examples/relay-demo/message-alice.json
```

此时机器 B 的 `listen` 会输出一行 JSON，其中 `message.id` 为 `relay-demo-1`。如果 Bob 的 bot 当时不在线，消息会排队，等它连上后补发。

**机器 A：导出存档。** 导出的目录结构见 SPEC 第 10.2 节。

```
pact-relay export sess-relay-demo ./export --data-dir ./pact-relay-data
```

演示会话的 `expires_at` 设为 2030 年，正式使用时按实际需要设置。升级通知、裁决和超时清理的用法见 `SPEC.md` 第 10.4 节和 `skill/SKILL.md`。

## 在 Agent 里加载 skill

`skill/SKILL.md` 是给 Agent 的执行规则，包括开始前读取授权书和会话、发消息前的授权与自主度检查、临时改动登记、升级和会话结束的步骤。

使用方式取决于你的运行时：

- Claude Code：把 `skill/` 放进项目或用户级的 skills 目录，或在 `CLAUDE.md` 里引用 `skill/SKILL.md`。
- Codex 及其他 Agent：把 `skill/SKILL.md` 的内容加入它的规则文件（如 `AGENTS.md`），或作为 skill 安装。

加载后，Agent 仍需要本地持有主人签过的授权书和会话文件；skill 本身不替代授权。

## 打开演示页

`demo/` 下有四个独立的 HTML 页面，不需要服务器，直接用浏览器打开即可：

- `demo/overview.html`：整体介绍，包括与现有方案的对比、四层结构和一个示例需求的协作泳道。
- `demo/qa-session.html`：逐条回放示例联调会话，右侧实时显示校验器的检查结果和临时改动登记。
- `demo/dev-flow.html`：一个需求从提出到上线的完整流程，展示 bot 直发、人点放行和人做决定各占多少。
- `demo/future.html`：未来形态的原型，展示自主度从人工转发走到 bot 直连的过程。

演示页的数据是示例数据，人名、账号、订单号均为虚构。

## 示例说明

`examples/qa-session/` 是一次联调的回放：两个 bot（后端和 QA）在一个会话里直接对接第 6、7 件测试。前 8 条消息由 bot 直发（L3），第 9 条“这算不算缺陷”命中授权书的 `defect.verdict`，由后端 bot 发 `escalate` 交给两位主人；主人用一条 `decide` 裁决；最后 `close` 确认两个临时触发器都已删除。

示例中的主人 ID、签名凭据和授权书签发信息均为占位值，不代表真实的签署。

## 版本与状态

当前为 Pact v0，字段可能调整。`SPEC.md` 第 13 节说明了版本策略：接收方遇到不认识的字段必须忽略。v0 对规范做过的几处最小补充（类别顺序、会话范围与授权书的关系、cleanup 的完成标记、超时后的限制、缺省信任等级）已在 `SPEC.md` 对应位置注明。

## 许可证

Apache-2.0，见 `LICENSE`。
