# Autovisor

Autovisor 使用 Playwright 操作智慧树网页，支持智慧共享课、翻转课和融合共享课的自动播放、续播与课时切换。由 **OyamaMeek** 维护。

[下载 Windows x64 发行包](https://github.com/OyamaMeek/Autovisor/releases/latest) · [macOS 源码运行](#三macos-源码运行)

## 3.19 系列新增功能

- **智慧树学号登录**。填写学号、密码和学校全称即可登录，也支持手机号登录和浏览器手动登录。 [配置学号登录](#学号登录)
- **DeepSeek 课中答题**。填入自己的 API Key，可处理普通课中题和融合共享课练习中的文本单选、多选和判断题。融合练习完成后会提交并续播。 [配置 DeepSeek](#deepseek-api-自动答题)
- **独立的作业考试模式**。通过 `--answer-exam` 启动，按顺序打开未提交作业，保留已有选项并逐题保存文本客观题。答完的作业会自动暂存，考试由用户手动打开。核对答案后自行交卷。 [启动作业考试模式](#作业考试答题模式)
- **本地答案记录**。校验通过的 DeepSeek 答案会连同题目和选项追加到运行目录的 `.autovisor/deepseek-answers.md`，便于查阅。
- **课程播放默认设置**。新配置默认以 1.5 倍速静音播放，单门课程不限时，已有配置中的显式设置优先。

Windows x64 发行包由 GitHub Actions 构建并验证。

## 一、其他功能

- 自动处理播放弹窗并实时更新学习进度。
- 支持习惯分、可选的登录滑块验证，以及 Windows 隐藏浏览器窗口运行。
- 启动时检查更新，支持按日夜调整背景色，完成章节时显示运行时长。

## 二、Windows 发行版运行

1. 请确保系统为 Windows 10 及以上.

2. 发行版文件夹内自带 **config.ini** (可能没显示 `.ini` 后缀名), 使用 **文本编辑器** 打开.

3. 根据文件内的注释, 填写配置文件:

   - 默认启动系统自带的 Edge 浏览器;
   - 文件里的 **EXE_PATH 项** 用于自定义浏览器路径, 需要精确到**浏览器可执行文件的位置**, 可以保持默认不填;
   - 不知道浏览器的安装路径? 见下方 **五、常见问题**.
   - 启用自动答题需要填写自己的 API Key。 [DeepSeek API 自动答题](#deepseek-api-自动答题)
   - 确认 **保存修改** 后再退出.

   <p align="left"><img src="resources/markdown/config_detail.png" width="600" alt="config.ini 配置说明"></p>

4. 注意事项

   - **`config.ini` 配置项不需要加引号.**

   - **如果需要修改下载镜像源, 请编辑 `data/mirrors.json`**

5. 运行 **Autovisor.exe**, 会自动打开浏览器, 进入网课界面后就能自动刷课了!

   (如果未设置 **enableAutoCaptcha=True**, 则需要**手动完成**登录时的滑块验证)

**发行版目录说明:**

- `resources/`: 图片、脚本等程序资源.
- `packages/`: 自动下载的 NumPy、OpenCV 等运行时依赖.
- `data/`: 登录 Cookies 和镜像源配置.

## 三、macOS 源码运行

需要 macOS 11 (Big Sur) 及以上 (Apple Silicon / Intel 均可) 和系统 Chrome浏览器. 先复制模板并填写配置:

```bash
cp config.macos.ini.example config.macos.ini
```

打开 `config.macos.ini`, 填入课程链接 (账号密码可留空, 用浏览器手动登录), 然后运行:

```bash
./run_macos.sh
```

首次运行会自动部署环境 (安装 `uv`、依赖和必要的浏览器), 之后直接启动. 环境或配置变化时会自动重新部署, 也可用 `./run_macos.sh --setup` 强制重建.

## 登录与答题配置

### 五个账号与独立课程列表

`config.ini`（macOS 使用 `config.macos.ini`）预留 1 到 5 号账号。每组用 `active = 1` 启用，`active = 0` 停用。默认只启用 1 号。保存并重新启动后，程序按编号依次运行所有启用的账号。

例如，启用 2 号账号时，在下面两段中填写它的登录信息和课程播放页链接。若只想运行 2 号，把其他四组的 `active` 都设为 `0`。

```ini
[user-account:2]
active = 1
username =
password =
school =

[course-url:2]
URL1 =
URL2 =
URL3 =
URL4 =
URL5 =
```

每个账号只读取同编号的课程列表，空行会跳过。超过五门可继续添加 `URL6`、`URL7` 等。图形工具编辑第一个启用账号的登录信息和第一条课程链接，其余内容直接在配置文件中填写。

各组独立保存 Cookie，首次使用编号账号时需要重新登录。请保持 `attachExistingChrome = False`。手动登录时请核对当前编号，使用 `--import-cookies` 时只启用目标账号。播放设置和 DeepSeek 配置由所有账号共用。旧版单账号和别名配置仍可使用。

### 学号登录

在当前账号段中，将 `username` 填为学号，并填写 `password` 和 `school`。`school` 填智慧树登录页下拉列表中显示的学校全称。使用图形配置工具时，填写 **手机号或学号**、**密码** 和 **学校全称**。

`school` 留空时，`username` 填手机号。账号或密码留空时，在浏览器中手动登录。

### DeepSeek API 自动答题

在 DeepSeek 开放平台创建自己的 API Key。打开 `config.ini`（macOS 使用 `config.macos.ini`），将 Key 填入 `[deepseek]` 的 `api_key` 并保存。旧配置可以直接追加这一段。使用图形配置工具时，可在 **DeepSeek API Key** 输入框填写并保存。 [创建 API Key](https://platform.deepseek.com/api_keys)

```ini
[deepseek]
api_key =
```

填写后启动 Autovisor。程序会把题干和可见选项发送给 DeepSeek 的 `deepseek-flash`，校验返回的选项编号后作答。融合练习完成后会提交并恢复播放。支持文本单选、多选和判断题，每题请求上限为 120 秒，费用从用户的 DeepSeek 账户扣除。 [DeepSeek 模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

每次收到通过校验的答案后，程序会把时间、题目、选项和答案追加到项目目录（打包版为可执行文件所在目录）的 `.autovisor/deepseek-answers.md`。首次保存时自动创建文件。写入失败时会显示警告，已校验的答案仍可用于作答。

Key 留空、API 请求失败或答案无效时，程序会保留题目并等待手动作答。`studywisdomh5` 新版弹题、`hike` 课程和图片题仍需手动处理。

### 作业考试答题模式

填写自己的 DeepSeek API Key 后，根据运行方式启动。

- macOS 源码运行 `./run_macos.sh --answer-exam`
- Windows 发行版在 PowerShell 中运行 `./Autovisor.exe --answer-exam`
- 其他源码运行方式使用 `uv run python Autovisor.py --answer-exam`

在程序打开的在线学堂中选择课程，进入 **作业考试 → 未提交**。程序按列表顺序打开可作答的作业，当前作业窗口关闭后才打开下一份。同一轮运行中每份作业只自动打开一次。考试试卷由你手动打开。

试卷首题在 15 秒内未加载时，程序会刷新当前试卷一次。程序从当前题开始填写没有选择的文本单选、多选和判断题，通过页面原有的 **下一题** 与 **保存** 逐题保存。等待 DeepSeek 期间题目或选项发生变化时，程序会重新读取同一份试卷的当前题，保留已有勾选，连续变化时最多自动重试三次。

作业页面显示完成率为 100% 时，程序会点击 **暂存作业** 并确认。遇到主观题、无法读取的内容、平台验证或作答出错时，请在浏览器处理当前作业，再关闭窗口继续下一份。请核对答案后自行交卷。

## 四、发行版下载

Windows x64 用户请在发布页下载 `Autovisor-<版本>-windows-amd64.zip`，完整解压后运行 `Autovisor.exe`。macOS 用户可下载同一发布页的源码压缩包，按上文的 macOS 步骤启动。 [GitHub Releases](https://github.com/OyamaMeek/Autovisor/releases)

## 五、常见问题

1. 解压后没有 `Autovisor.exe` / 提示缺少依赖文件?

   - 多为杀毒软件误杀: 加入信任区后重新解压; 也请确认下载的是 Releases 里的发行包, 而不是源码.

2. 第一次启动很久没反应 / 依赖下载失败?

   - 首次会检查并下载运行时依赖 (numpy、opencv-python), 等后台日志跑完即可; 下载失败会自动换用 `data/mirrors.json` 里的下一个镜像.
   - 报 `ModuleNotFoundError` / `ImportError: numpy...` 时, 删掉 `packages/` 目录重新运行.

3. 提示 **未填写有效课程链接** / 一直**等待登录完成** ?

   - 在与账号编号一致的课程段（如 `[course-url:1]`）填写能直接看到视频的**课程播放页**地址。
   - 登录页改版导致的等待已在最新版修复, 请先升级到最新发行版.

4. 登录时还是要手动过滑块?

   - 只有 `enableAutoCaptcha = True` 才会自动过滑块, 否则需要手动完成.

5. 只出现命令行窗口, 没有浏览器界面?

   - 命令行是程序后台, 可以查看运行状态; 浏览器加载需要时间, 后台没异常退出就不必担心. 报错通常是浏览器路径配置有误.
   - 找浏览器路径: 打开浏览器, 地址栏输入 `chrome://version`, 其中的"可执行文件目录"就是.

   <p align="left"><img src="resources/markdown/broswer_version.png" width="720" alt="Chrome 可执行文件目录"></p>

6. 看不到浏览器窗口 / 想后台刷课 / 报 `MoveWindow 无效的窗口句柄`?

   - 最小化会让浏览器暂停渲染, 进度不增加, 也会影响弹题检测. 想后台刷课请用 `enableHideWindow = True`, 程序会把窗口移出屏幕.
   - 若报窗口句柄错误, 改回 `enableHideWindow = False`.

7. 卡在加载播放页 / 不会自动跳下一课 / 新版页面刷不了课?

   - 这类基本都是**页面结构还没适配**, 不是配置问题. 目前支持: 智慧共享课、翻转课、融合共享课.

   - 智慧树新版 **AI 课程** (带 AI 角标的课程) 尚未适配, 表现就是识别不到课时、停在加载中或单个视频无限循环; 需要等待适配

     欢迎附上课程链接和日志提 issue.

8. 弹题关不掉 / 程序卡住?

   - 弹题随时可能出现, 而检测不是实时的, 所以无法完全消除; 页面长时间无响应时, 先确认浏览器没有被最小化.

9. 遇到 PPT、PDF 等没有视频的章节会卡住?

   - 目前只处理视频课时, 非视频章节需要手动切到有视频的课时.

## 已知问题

- **长时间挂机**有概率弹出人机验证, 程序检测到后会暂停操作, 直到手动验证完成;
- 浏览器窗口若**最小化**可能导致视频播放进度不增加;
- 若出现其他异常崩溃, 请提交 issue 并附上报错信息.

## 开发与发布

测试命令为 `uv run --locked python -m unittest discover -s tests -v`。设置 `AUTOVISOR_TEST_BROWSER=1` 可运行真实 Chrome 和本地 HTTP 服务的答题测试。设置 `AUTOVISOR_TEST_DEEPSEEK=1` 和 `DEEPSEEK_API_KEY` 可另外测试一次真实 DeepSeek 请求，测试题为 `1 + 1`。

每次推送到 `main`，GitHub Actions 都会运行测试、构建并验证 Windows x64 ZIP，通过后将 ZIP 发布到 GitHub Releases。发布工作流自动递增 `3.19.x` 的修订号，并为该次推送创建同名标签和发行说明。

## 写在最后

觉得体验还不错? 请留下你宝贵的 Star ⭐, 并分享给更多有需要的人!

**声明：本程序只可用于学习和研究计算机原理, 请于 24h 内删除所有存档！**
