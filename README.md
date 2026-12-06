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
| `examples/qa-session/` | 一次真实联调的完整回放：会话、两份授权书、信任记录、11 条消息 |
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

运行测试：

```
cd validator && pytest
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
