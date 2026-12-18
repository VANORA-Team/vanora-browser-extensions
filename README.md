# Vanora 浏览器扩展

把桌面浏览器的一个标签页共享给本机 Vanora 会话：扩展留在浏览器里执行操作，`bridge/server.py` 以 stdio MCP 服务接入会话，两者之间只经过本机回环 HTTP。桥用 Python 3.10+ 标准库实现，扩展是原生 ES 模块，运行时不依赖任何第三方包。

## 支持矩阵

| 浏览器 | `engine` | 扩展清单 | 加载目录 | 最低内核/浏览器版本 |
| --- | --- | --- | --- | --- |
| Chrome | `chromium` | MV3 | `dist/chromium` | Chromium 122+ |
| Edge | `edge` | MV3 | `dist/edge` 或 `dist/chromium` | Chromium 122+ |
| Brave | `brave` | MV3 | `dist/chromium` | Chromium 122+ |
| Opera | `opera` | MV3 | `dist/chromium` | Chromium 122+ |
| Vivaldi | `vivaldi` | MV3 | `dist/chromium` | Chromium 122+ |
| Firefox | `firefox` | MV2 | `dist/firefox` 或 `dist/vanora-firefox.xpi` | Firefox 140+ |

Safari 不在支持范围：项目没有 Safari 构建目标，桥的 Origin 校验也只接受 `chrome-extension://` 与 `moz-extension://`。

支持矩阵是打包与协议目标，不是兼容性证明；Edge、Brave、Opera、Vivaldi 及 Firefox 衍生版本都必须分别实际运行 smoke，才能声明该二进制已验证。

Firefox 包是 MV2，清单的 `background.page` 指向 `background.html`，由它用 `<script type="module">` 加载 ES 模块；Chromium 包是 MV3，使用 `background.type = "module"` 的 service worker。

`engine` 的取值就是上表第一列：`chromium | edge | brave | opera | vivaldi | firefox`。五个 Chromium 系浏览器共用同一个 MV3 包和 `chrome-extension://` origin，扩展由 UA 中的 `Edg/`、`OPR/`、`Vivaldi/`、Brave 标记及 `moz-extension:` origin 识别；popup 在 window 上下文把识别结果随配对请求交给后台，避免 service worker 中 Brave 标记不可见时误报为 `chromium`。每个浏览器有一个独立的连接槽：Chrome 与 Edge 可以同时配对，调用 `browser` 时用各自的 `engine`；同一 `engine` 再次配对会顶掉旧连接，旧 token 立即失效。

配对码按家族发放，同一家族同时只有一个未兑换的码，该家族的下一次 `pair` 会作废上一个。Chromium 系的码可被该家族任意浏览器兑换，配对后以扩展自报的 `engine` 记录，用 `browsers` 查看实际结果。

## 安装与配对

### 构建

```sh
python3 build.py
```

生成 `dist/chromium`、`dist/edge`、`dist/firefox` 三个可加载目录，以及 `dist/vanora-chromium.zip`、`dist/vanora-edge.zip`、`dist/vanora-firefox.xpi`。`dist/` 已在 `.gitignore` 中忽略，`src/` 或 `manifests/` 改动后需要重新构建。可只构建部分目标，如 `python3 build.py chromium firefox`。

### 加载扩展

- Chromium 系：打开 `chrome://extensions`（Edge 为 `edge://extensions`，Brave、Opera、Vivaldi 为各自的扩展页），开启开发者模式，选择「加载已解压的扩展程序」，指向 `dist/chromium` 或 `dist/edge`。
- Firefox：打开 `about:debugging#/runtime/this-firefox`，选择「临时载入附加组件」，打开 `dist/firefox/manifest.json` 或 `dist/vanora-firefox.xpi`。临时加载在浏览器重启后失效，需要重新加载并配对。

### 注册 MCP 服务

将 [mcp.example.json](mcp.example.json) 的 `browser_use` 条目合并进 Vanora 的 MCP 配置（如 `~/.vanora/mcp.json`），或在 `/mcp user` 中按表中字段添加同名的 stdio 服务：

| 字段 | 值 | 说明 |
| --- | --- | --- |
| `type` | `stdio` | 桥通过标准输入输出与会话通信 |
| `command` | `python3` | 需要 3.10+ |
| `args` | `["/home/miwu/Code/vanora-browser-extensions/bridge/server.py"]` | 必须是绝对路径，移动目录后更新 |
| `exposure` | `deferred` | 非配对工具按需加载 |
| `toolExposure` | `{"pair":"direct"}` | 让 `pair` 首轮即可调用 |

配置后打开新的本地 Vanora 会话。服务名用于工具前缀，示例中为 `browser_use`，对应 `mcp__browser_use__pair`、`mcp__browser_use__browsers` 和 `mcp__browser_use__browser`。每个会话会启动自己的桥进程，会话结束后桥退出并关闭连接。

### 配对

1. 让会话调用 `pair`，传入浏览器对应的 `engine`。返回形如 `12345-0123456789abcdef0123456789abcdef` 的完整配对码。
2. 在浏览器普通窗口打开要共享的 HTTP(S) 页面。无痕标签页、非 HTTP(S) 页面以及 URL 中含用户名或密码的页面不能共享。
3. 点扩展工具栏图标，核对页面，粘贴完整配对码，点「共享此标签页」。图标显示 **ON** 后即可操作。
4. 需要确认时调用 `browsers`。点「停止共享」断开并撤销 token，已打开的标签页保留；关闭弹窗不会中断连接，但重启浏览器或重载扩展后需要重新配对。

配对码 180 秒内有效，且只能兑换一次；过期或已兑换的码返回 403。

## 工具

| 工具 | 参数 | 返回 |
| --- | --- | --- |
| `pair` | `engine` | 配对码文本 |
| `browsers` | 无 | `{"browsers":[{"engine":"chromium"}]}`，只列出已连接的浏览器 |
| `browser` | `engine`、`action` 及该 action 的参数 | 紧凑 JSON 文本；`screenshot` 返回 PNG 图像内容 |

`browser` 的 `action` 必须是下表中的 15 个之一。参数是闭合集合，缺字段或多字段都会返回 `invalid_request`。

| action | 参数（除 `engine`、`action`） | 用途 |
| --- | --- | --- |
| `tabs` | 无 | 列出共享标签页的 `id`、`url`、`title`；正在导航或无法访问的标签页会被跳过 |
| `open` | `url` | 在同一窗口后台打开新标签页并等待加载，返回 `tab` |
| `navigate` | `tab_id`、`url` | 在标签页中打开 URL 并等待加载；URL 与当前相同且不含 `#` 时等价于刷新 |
| `close` | `tab_id` | 关闭共享标签页，之后该 ID 返回 `permission_denied` |
| `reload` | `tab_id` | 刷新并等待加载 |
| `back` | `tab_id` | 页面前退并等待加载 |
| `forward` | `tab_id` | 页面前进并等待加载 |
| `wait` | `tab_id`、`text` | 等待正文出现 `text`，固定最长 20 秒，成功返回 `found: true` |
| `snapshot` | `tab_id` | 返回正文与可操作元素引用 |
| `screenshot` | `tab_id` | 返回该标签页的 PNG 图像 |
| `select` | `tab_id`、`element_ref`、`value` | 按 `option.value` 精确匹配选择 |
| `click` | `tab_id`、`element_ref` | 点击引用的元素 |
| `fill` | `tab_id`、`element_ref`、`text` | 替换输入控件的值 |
| `press` | `tab_id`、`key` | 发送按键或组合键 |
| `scroll` | `tab_id`、`delta_x`、`delta_y` | 按像素滚动视口，正数向右、向下 |

补充说明：

- `tab_id` 是十进制字符串（扩展要求 1–10 位数字），来自 `tabs`、`open` 或导航类 action 的返回；重新配对后共享集合清空，需要重新获取。快照、等待与元素操作只作用于顶层文档（frame 0），不进入 iframe。
- `snapshot` 返回 `snapshot.tab`（`id`、`url`、`title`）、`document`（文档身份）、`url`、`title`、`text` 和 `elements`。`text` 是顶层文档 `body.innerText` 的前 16384 个字符；`elements` 按文档顺序列出可见的链接、按钮、输入、选择、文本域、`summary`、`contenteditable`、带 `role` 或 `tabindex` 的元素，最多 256 个，超出内部预算时提前截断。每项含 `reference`、`role`、`name`，并按需带 `value`、`disabled`、`checked`、`href`。密码、OTP 和信用卡等敏感控件不返回 `value`，只返回 `redacted: true`；普通文本输入仍返回当前值。
- `reference` 形如 `<快照ID>:<序号>`，只在本次快照有效。导航、刷新、前进后退，或标签页 URL、加载状态变化都会作废旧引用；`click`、`fill`、`select` 使用过期引用返回 `target_changed`，需要重新 `snapshot`。
- `wait` 在顶层文档正文中做区分大小写的子串匹配，每 150 ms 探测一次，20 秒内未出现返回 `timed_out`。
- `screenshot` 在 Chromium 上依赖合成器截图，而 Chromium 只为活动标签页稳定提供该能力：截取后台标签页时会把该标签页临时置前，截图完成后恢复原来的活动标签页；已经在活动的标签页不会被切换。Firefox 用 `tabs.captureTab`，不需要切换。
- `select` 按 option 的 `value` 精确匹配；没有该值返回 `invalid_request`，选项被禁用返回 `input_failed`。
- `fill` 替换整个值，对表单控件触发 `input`、`change`；`<input>` 不接受换行，只读或不可编辑控件返回 `input_failed`。支持文本类 input、textarea 和 `contenteditable` 元素。
- `press` 支持 `Enter`、`Backspace`、`Tab`、`Escape`、空格、方向键、`PageUp`/`PageDown`、`Home`/`End`、`Insert`/`Delete` 和单个可见字符，修饰键为 `Shift`、`Ctrl`/`Control`、`Alt`、`Meta`/`Command`/`Cmd`，写法如 `Shift+Tab`、`Ctrl+a`；`Return`、`Esc`、`Space` 是别名，`+` 可用作字面按键。不支持的键或组合返回 `unsupported_action`。Chromium 通过调试协议发送受信任按键；Firefox 只能派发页面键盘事件，要求受信任输入的网站可能忽略。
- 字段上限：`url` 16384 字符（桥按 UTF-8 字节校验），`element_ref` 128 字符，`fill` 文本 16384 字节，`wait` 文本 4096 字节，`value` 4096 字节，`key` 64 字符，`delta_x`/`delta_y` 为 ±100000 的整数。超限返回 `invalid_request`。

## 并发与顺序

- 桥为每个连接最多保留 8 个待处理请求（排队与已派发合计，`MAX_INFLIGHT=8`），第 9 个返回 `busy`。同时最多派发 6 个普通操作和 2 个 `tabs` 控制操作；扩展侧使用相同的 6+2 配额。单个会话同时最多 32 个进行中的 MCP 请求，再多会收到 JSON-RPC 错误。
- 不同标签页的操作并行执行；同一标签页的操作（包括 `wait`）按 MCP 到达顺序一次派发一个，即使先到的操作正因全局配额排队也不能被后来的同标签页操作越过，所以 `snapshot` 返回的引用不会被随后的 `click`、`fill`、`select` 抢跑，`click` 后的 `wait` 也不会读到点击前的页面。被同一标签页阻塞的请求不会阻止其他标签页前进。
- `wait` 也遵守同一标签页顺序，但每连接最多同时派发 2 个，避免长等待饿死 `tabs` 或其他标签页；同一标签页的后续检查会排在它之后。`tabs` 是独立控制操作，`open` 没有现有 `tab_id`，按普通操作配额调度。
- 排队最多等待 60 秒（`QUEUE_SECONDS`）；超时返回 `timed_out`/`not_sent`。请求首次派发后才开始独立的 30 秒执行预算（`CALL_SECONDS`），排队时间不会消耗它；扩展再用 25 秒总预算（`OPERATION_MS`）覆盖扩展内的等待、重试和清理，给桥与 HTTP 留出余量。过期请求不会再派发。桥按请求 `id` 匹配回复，完成顺序不保证；收到 `notifications/cancelled` 时返回 `cancelled`，迟到的 409 回复不会断开其他操作。

## 错误码与 delivery

工具失败时 `isError` 为真，文本内容是 `{"code","message","delivery"}`。

| code | 含义 | delivery |
| --- | --- | --- |
| `invalid_request` | 参数、`engine`、URL、标签页 ID、元素引用、文本或按键不合法；`select` 没有该 value | `not_sent` |
| `permission_denied` | 标签页未共享、无痕或非 HTTP(S)、无法附加调试器 | `not_sent` |
| `target_changed` | 文档或元素已变化、引用过期、页面未确认操作 | 通常 `not_sent`；写操作未确认时为 `unknown` |
| `input_failed` | 控件隐藏、禁用、被遮挡、不可编辑或丢失焦点 | `not_sent`；内容编辑器写入未确认时为 `unknown` |
| `unsupported_action` | 不支持的按键或组合，或页面不认识的操作 | `not_sent` |
| `navigation_failed` | 浏览器未能完成导航、刷新、前进后退或新开标签页 | `unknown`（操作已发出） |
| `timed_out` | `wait` 未等到文本；导航 12 秒未完成；页面注入 20 秒、调试器 attach/命令/detach 10 秒未回应；排队 60 秒、扩展操作 25 秒或桥侧派发后执行 30 秒超时 | `wait` 为 `not_sent`；导航、调试器与已派发的写操作为 `unknown`，其余为 `not_sent` |
| `capture_failed` | 截图为空或超过大小上限 | `not_sent` |
| `busy` | 该浏览器已有 8 个排队或进行中的请求 | `not_sent` |
| `disconnected` | MCP 会话结束、连接被重复配对顶掉或已断开 | 已派发的写操作为 `unknown`，否则 `not_sent` |
| `not_running` | 该 `engine` 未配对或连接已结束 | `not_sent` |
| `cancelled` | 调用被取消，或扩展结束了共享 | 通常 `not_sent`，已派发时为 `unknown` |
| `page_error` | 页面内执行抛出未预期异常，不回传原始异常内容 | 读操作 `not_sent`，写操作 `unknown` |
| `protocol_error` | 浏览器回复格式错误或结果超限 | `unknown` 或 `not_sent` |

`delivery` 只有三个值：`not_sent` 表示操作没有送达，可以安全重试；`unknown` 表示可能已执行，必须先检查页面再决定是否重试；`delivered` 表示已执行。成功结果的 `delivery` 通常为 `delivered`，`tabs`、`snapshot`、`screenshot` 不返回该字段。

扩展的浏览器 API 不能强制取消，外层超时后的底层调用可能仍会结束；写操作因此保守返回 `unknown`。桥在记录当前连接的 `unknown` 结果时会立即撤销该连接，避免同一标签页的后续写操作在退役窗口抢先派发；如果连接已经被新的配对替换，则继续使用新连接。重新配对后先用 `snapshot` 或 `tabs` 确认页面状态，再决定是否重复点击、填写或提交。

## 安全与隐私

- 桥只监听 `127.0.0.1` 的随机端口。每个请求校验 `Host` 必须等于 `127.0.0.1:<端口>`，`Origin` 必须是扩展的 `chrome-extension://` 或 `moz-extension://`（配对时还要求与家族一致），并限制 JSON 类型与消息长度；只开放 `/pair`、`/poll`、`/reply`、`/disconnect`，除配对外的请求都要求 Bearer token。
- 配对码 180 秒有效且只能兑换一次。兑换后返回 32 字节随机 token；「停止共享」、会话结束、重复配对都会撤销旧 token。
- 共享范围是用户在弹窗点选的标签页，以及该连接通过 `open` 打开的标签页，最多 64 个。其他标签页一律 `permission_denied`，无痕窗口不共享，页面只接受不含凭据的 HTTP(S) URL。
- 扩展后台只接受来自自身 `popup.html` 的配对与断开消息，网页内容不能直接发起配对；扩展 CSP 把 `connect-src` 限制为 `http://127.0.0.1:*`。
- Chromium 用 `debugger` API 截图和发送按键，使用期间浏览器会显示调试提示；有其他调试器占用时附加失败，返回 `permission_denied`。每个调试器操作都有 10 秒上限，命令无响应时返回 `timed_out` 而不是一直挂住；截图是只读操作，会自动重试一次。
- Firefox 的 `<all_urls>` 权限（安装时显示为「访问所有网站的数据」）用于在任意站点注入脚本，截图走 `tabs.captureTab`；按键通过页面事件模拟，不是受信任输入。
- 页面文本、URL、普通表单值和截图会经本机桥进入当前 Vanora 会话（敏感控件值已脱敏），并可能随模型请求发送给该会话配置的提供商。共享范围包括已登录网页和本地 HTTP 服务，只共享确实需要的标签页。

## 开发与验证

```sh
python3 build.py                       # 构建 dist/ 与压缩包
python3 -m unittest discover -s tests  # Python 单元、stdio 与打包测试
npm ci && npm test                     # page-agent、actions、session 的 JS 测试
npm run lint                           # ESLint，仅开发期使用
python3 tests/smoke.py                 # 真实浏览器端到端，默认 chromium 与 firefox
python3 tests/smoke.py chromium --idle 60
python3 tests/smoke.py chromium --chromium-binary /usr/bin/google-chrome-stable --idle 2
python3 tests/smoke.py firefox --firefox-binary /usr/bin/zen-browser --idle 2
```

- Python 单元测试覆盖桥的状态机、回环 HTTP、stdio MCP，以及三个构建目标的产物与清单；不需要浏览器。stdio 测试使用自有行缓冲读取响应，避免 `TextIOWrapper` 预读与 `select()` 竞争造成假超时。
- `npm test` 使用 Node 的内置测试运行器和 jsdom，覆盖 page-agent 脱敏/遍历上限、actions 的导航与同标签页顺序、session 的配对和迟到回复；jsdom 没有真实布局，测试会显式提供 `getClientRects`、`checkVisibility`、`innerText` 等 shim。
- `tests/smoke.py [chromium|firefox ...] [--idle N]` 会先运行 `build.py`，再启动本地测试站点、MCP 桥和无头浏览器，检查配对、15 个 action、标签页隔离、失效引用、并行快照/截图、迟到回复与断开。运行哪些引擎就需要 PATH 中对应的 `chromium` / `firefox` 可执行文件，另需 Python 包 `websockets>=15` 与 `Pillow`；`--idle` 是保持空闲的秒数，之后再次检查连接仍可用，默认 35。
- smoke 通过 `tests/bridge_harness.py` 在独立测试子进程里记录 poll/dispatch/reply 事件，等待真实扩展派发 wait 后取消，并确认对应 late reply 收到 409；这只是观测包装，生产桥不加载它，也不会向 stdio MCP 写入额外消息。
- `--chromium-binary PATH` 和 `--firefox-binary PATH` 可显式指定要验证的二进制，例如 Google Chrome 或 Zen；结果只属于实际运行的这个二进制，不能冒充 Edge、Brave、Opera、Vivaldi 或其他浏览器的验证。smoke 串行构建并写入 `dist/`，不要并行运行多个实例。
- 品牌 Google Chrome 137+ 可能忽略 `--load-extension`。smoke 优先通过 `--remote-debugging-pipe` 与 `--enable-unsafe-extension-debugging` 调用 CDP `Extensions.loadUnpacked`，并按返回的 extension ID 选择本项目 worker；较老浏览器不支持该 CDP 方法时回退到命令行加载。这个 opt-in 只用于临时测试 profile。
- `VANORA_SMOKE_CHROMIUM_ARGS` 可按 shell 风格注入额外 Chromium 启动参数。CI 的 e2e步骤针对禁止 `CLONE_NEWPID` 的 hosted runner 设置 `--no-sandbox --disable-dev-shm-usage`，并明确使用 `stable` 而非意外的 `latest` snapshot；这会降低浏览器隔离，只适用于一次性 CI profile，本机默认不禁用沙箱。
- `npm ci`、`npm test` 与 lint 只用于开发期检查（Node 20.19+，CI 用 22），运行桥和扩展不需要 Node。
- CI（`.github/workflows/ci.yml`）分四个 job：Python 3.10 与 3.13 上的单元与打包测试、Node 22 上的 ESLint 与 JS 测试、真实 Chromium 与 Firefox 的端到端测试，以及独立的 `package` 成品 job。各 job 均有超时，同分支的新 run 会取消过期的旧 run；只有前三类测试全部成功后，`package` 才构建并上传成品，避免发布已知失败的构建。
- 成品 artifact 名为 `vanora-browser-extensions-<版本>-unsigned-<12位commit>`，内含 `vanora-chromium.zip`、`vanora-edge.zip`、`vanora-firefox.xpi`、`BUILDINFO.json` 和 `SHA256SUMS`。CI 会实际检查压缩包 CRC、清单版本和必需入口；`BUILDINFO.json` 记录完整 commit、workflow run URL、run attempt 和 `unsigned: true`。这些包未签名，CI 不执行签名或商店上架。
- 在对应 Actions run 的 **Artifacts** 部分下载并解压后，可直接运行 `sha256sum -c SHA256SUMS` 验证下载完整性，并通过 `BUILDINFO.json` 追溯源码与 CI run。浏览器仍按上方的开发者模式或临时加载流程使用。

## 目录结构

```text
src/           扩展源码，构建时平铺复制到各目标目录
manifests/     base.json 加各家族覆盖层
bridge/        server.py：stdio MCP 服务与本机回环 HTTP 桥
tests/         Python 桥/打包测试、Node *.test.js、smoke.py 及其观测用 bridge_harness.py
build.py       构建脚本
dist/          构建产物，已忽略
```

- 清单只有一个来源：`manifests/base.json` 提供公共字段，`chromium.json` 和 `firefox.json` 用 `$extends` 覆盖差异，Edge 复用 `chromium.json`；`build.py` 合并后校验清单入口文件确实存在，并写入 `dist/<target>/manifest.json`。不要手改 `dist/` 里的清单。
- `src/` 的脚本都是 ES 模块。Chromium 用 `background.type = "module"` 的 service worker；Firefox MV2 用 `background.html` 里的 `<script type="module">` 加载同一份 `background.js`。
- `page-agent.js` 导出的函数会被 `scripting.executeScript` 序列化后注入页面，因此必须自包含：不能 `import`，不能引用模块作用域变量，页面参数只能通过函数参数传入。

## 许可证

与 Vanora 相同，采用 [GPL-3.0-or-later](LICENSE)。
