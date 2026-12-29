# 写一个 Orbit 扩展

一个扩展是一个目录，里面两个文件：

- `extension.toml`：清单。写名字、说明、命令。Orbit 不运行代码就能读它。
- `__init__.py`：一个 `register(orbit)` 函数，登记扩展能做的事。

`water/` 是完整的例子：一个工具、一个命令、晚间消息里的一段。

## 试一下

把例子拷进数据目录（`PA_HOME`，默认是 `~/.myagent-personal`；`/ext` 的最后一行会写出确切位置）：

```powershell
Copy-Item -Recurse examples/extensions/water "$HOME/.myagent-personal/extensions/water"
```

然后在 Orbit 里：

1. 发 `/ext enable water`，看清单和提醒，照着它给的确认码再发一次。
2. 发 `/喝水 300`，或者直接说“我刚喝了一杯水，300 毫升”。
3. 发 `/ext disable water` 关掉。数据还在，再开就能接着记。

不用重启。改了扩展的文件，它会在下次启动时停用，等你重新确认。

## `orbit` 能做什么

| 方法 | 作用 |
|---|---|
| `orbit.action(Action(...))` | 一份定义，同时是模型工具和斜杠命令 |
| `orbit.tool(Tool(...))` | 只给模型用的工具 |
| `orbit.command("/名字", handler)` | 只给用户用的命令，`async handler(arg, channel)` 返回回复 |
| `orbit.card("种类", handler)` | 卡片按钮，`handler(value)` 返回 `{"text": "…"}` |
| `orbit.on("事件", fn)` | 在某个时机被问一次，见下表 |
| `orbit.occasion("键", "叫法", "什么话归这里", chat=True)` | 多一种用户能定规则的场合，比如“记账”。`chat=False, words="required"` 的由你自己执行：取条目时过一遍 `rules.allowed(orbit.store, "键", 条目)` |
| `orbit.job("id", fn, kind="daily", at="09:00")` | 定时任务，到点跑 `fn()`；`kind` 还有 `weekly`（加 `days=[0]`，0 是周一）、`every`（加 `minutes`） |
| `orbit.run_aside(coro, "名字")` | 很久的后台活，和对话各跑各的。网关关了会被取消，进度自己存、起来后自己接着做；做完用 `orbit.bring(卡片, 文字, to)` 送给用户，`to` 是开始时记下的 `orbit.asked_from()` |
| `orbit.request(("消息名",), handler)` | 本机渠道的页面请求，`handler(msg)` 返回一个 dict；要联网的加 `slow=True` |

常用的事件：

| 事件 | 什么时候问、返回什么 |
|---|---|
| `morning` / `evening` | 早报和晚间消息：返回一段 Markdown，没有就返回 `None`。要带按钮就返回 `Section(文字, [卡片元素])` |
| `agenda` | 早报“今日日程与待办”里的几行：`[Markdown]` |
| `plan` | 今天可以做的事：`[{"kind", "title", "detail", "ref_id"}]`，早报按空闲时间挑前几件 |
| `urgent` | 24 小时内的急事：`[{"text", "source", "sent"}]`。每天最多替你发一条，真的发出去了才调 `sent()` |
| `home` | 桌面端首页摘要：`[{"space": "life", "icon", "text", "page"}]` |
| `recall` | 用户每说一句话：返回要一起带给模型的一段 |
| `plain` | 用户每说一句话：这句话办的事用不着长期记忆就返回 `True`，这一轮不带。拿不准就别返回 |
| `turn_end` | 一轮对话结束（`turn.text`、`turn.reply`、`turn.error`） |
| `startup` | 网关起来以后在后台跑一次 |

全部事件和方法写在 `myagent/personal/ext.py` 的 `EVENTS` 和 `ExtensionAPI` 里。标了“可以 async”的事件，处理函数才能写成 `async`。

这些可以直接用：

- `orbit.store`：数据库，`kv_get` / `kv_set` 最省事。
- `orbit.clock`：用户时区的时间。
- `orbit.data`：自己的数据目录，要写文件就写这里，别写扩展目录。
- `orbit.llm`：主模型；`orbit.quarantine_llm`：读网页、邮件这类外部原文只能用它。
- `await orbit.tell(文字, "来源")`：用户要的结果办好了，发给用户。
- `orbit.spawn(协程, "名字")`：放到后台跑。
- `from myagent.personal import cards`：`cards.preview(...)` 拼一张带确认按钮的卡片，用 `await orbit.show_card(卡片, 文字)` 发。

## 几条规则

- 命令要先写进清单的 `[commands]`，否则加载不了。名字不能和已有的重复。
- `read_only=True` 的工具直接执行；其他工具每次都要用户确认，本地扩展不能自己放宽。
- 程序可能随时被强行结束，重启后会接着做没做完的事。本地扩展的写操作如果断在一半，会先问用户，不会自己重做。时间长的工具可以用 `orbit.save_step(键=值)` 存下进度，重启后同一步再执行时用 `orbit.saved_step()` 取回来。
- 某个事件处理出错，只少这个扩展的那一份，别的照常。
- 早报和晚间的段落排在自带的后面，几个本地扩展之间可以用 `on(..., order=120)` 排先后。
- 用户能手动改的配置文件写进清单的 `[files]`（保存后会重新加载这个扩展）或 `[live_files]`（每次用都重新读），设置页里就能编辑。
- 要用另一个扩展，在清单里写 `requires = ["名字"]`，只能导入它的 `api` 模块。
- 登记渠道（`orbit.channel`）、在设置页加设置项、带桌面端脚本，只限自带扩展。
- 本地扩展的代码和你同权限，能读到你的记忆和密钥。只启用你看过、信得过的代码。
