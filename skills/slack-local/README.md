# slack-local

用本机 Slack 桌面应用的登录会话读写 Slack：读消息和话题、发消息、回复话题、编辑、撤回、加表情回应。
**不需要 Slack CLI、token，也不用创建 Slack 应用或找管理员审批**——能做什么，取决于你自己在 Slack 里的权限。

- 仅支持 **macOS**，且已安装 Slack 桌面应用并处于登录状态
- 纯 Python 3 标准库实现，没有第三方依赖
- 标准的 Skill 形态（`SKILL.md`，只用 `name` / `description` 两个 frontmatter 字段），不绑定任何 agent

## 工作原理

每次运行时，脚本从 Slack 桌面应用的本机数据里取回你已登录的会话：

1. 用 macOS 钥匙串里的「Slack Safe Storage」密钥，解密桌面应用的会话 Cookie；
2. 从桌面应用的本地存储里读出已登录的工作区及其令牌；
3. 拿它们直接调用 Slack Web API。

**凭据只在内存里使用**：不写文件、不打印、不出现在命令行参数里。落到本地的只有一份「ID → 显示名」的名字缓存
（`~/.config/slack-local/cache/`），用来按 `#频道名`、`@用户名` 查找，不含任何凭据。

第一次运行时 macOS 可能弹出访问钥匙串的授权窗口，点「允许」即可。

## 快速开始

```bash
git clone https://github.com/huyikai/skills.git
cd skills/skills/slack-local

python3 scripts/slack_local.py whoami        # 确认身份，列出桌面应用里已登录的工作区
python3 scripts/slack_local.py sync          # 把用户和频道的名字同步到本地（约一两分钟，只做一次）
python3 scripts/slack_local.py read "<消息链接>"
python3 scripts/slack_local.py send --channel "#频道名" --text "消息内容"
```

各命令的参数、输出格式，以及发消息前该怎么确认，见 [SKILL.md](SKILL.md)。

| 命令 | 作用 |
|---|---|
| `whoami` | 确认当前身份，列出已登录的工作区和本地缓存状态 |
| `sync` | 把用户和频道的名字同步到本地缓存，之后读取和按名字查找更快 |
| `read <消息链接>` | 读取一条消息及其话题回复 |
| `history --channel <目标>` | 查看频道历史，支持 `--limit`、`--since`、`--until` |
| `send --channel <目标> --text <内容>` | 发消息；加 `--thread-ts` 作为话题回复 |
| `edit <消息链接> --text <内容>` | 编辑自己发的消息 |
| `delete <消息链接>` | 删除消息 |
| `react <消息链接> --emoji <名称>` | 加表情回应，加 `--remove` 取消 |

`--channel` 接受频道 ID、`#频道名`、`@用户名`、`me`（自己的私聊）或该频道里任意一条消息的链接。
所有命令都支持 `--json` 输出 Slack 的原始数据。

## 配置

不配置也能用。工作区按这个顺序确定：`--workspace`（或环境变量 `SLACK_LOCAL_WORKSPACE`）> 消息链接里的域名 >
`~/.config/slack-local/config.json` 里的 `default_workspace` > 桌面应用里唯一登录的那个工作区。
登录了多个工作区又没指定时，脚本会报错并列出它们，不会替你猜。

想设一个默认工作区：

```bash
mkdir -p ~/.config/slack-local
cp config.example.json ~/.config/slack-local/config.json   # 把 your-workspace 换成 <工作区>.slack.com 里的那一段
```

配置和缓存都在 `~/.config/slack-local/` 下，不在 skill 目录里，重新安装或更新 skill 不会丢。
缓存目录可以随时删除，删了重新 `sync` 即可。

## 作为 Skill 使用

放入任意 agent 的 skills 目录（如 `~/.agents/skills/`、`~/.zcode/skills/` 或 `~/.claude/skills/`）即可被发现；
也可以在仓库根目录执行 `./scripts/install.sh install slack-local`。

## License

[MIT](LICENSE)
