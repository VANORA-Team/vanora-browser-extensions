# Vanora 浏览器扩展

把桌面 Chromium 或 Firefox 的一个网页共享给本机 Vanora 会话。两款扩展共用一个 Python 3.10+ 标准库实现的 stdio MCP 服务。一个会话可以同时配对两种浏览器，调用时用 `engine` 指定目标。

## 安装并配对

1. 在本目录运行 `python3 build.py`，生成两个可加载目录和压缩包。
2. **Chromium** 打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择 `dist/chromium`。**Firefox** 打开 `about:debugging#/runtime/this-firefox`，选择「临时载入附加组件」，打开 `dist/firefox/manifest.json` 或 `dist/vanora-firefox.xpi`。Firefox 的临时安装在重启后需要重新加载。
3. 在 Vanora 的 `/mcp user` 中添加名为 `browser_use` 的 stdio 服务，命令填写 `python3`，参数列表填写 `["/home/miwu/Code/vanora-browser-extensions/bridge/server.py"]`。在「More (JSON)」填入 `{"exposure":"deferred","toolExposure":{"pair":"direct"}}`，使配对工具在首轮即可调用。也可以将 [MCP 配置示例](mcp.example.json) 中的服务条目合并到 `~/.vanora/mcp.json`。移动目录后更新脚本的绝对路径。打开新的本地 Vanora 会话。
4. 对 Vanora 说「用 browser_use 配对 Firefox」，或将浏览器名换成 Chromium。待它调用 `mcp__browser_use__pair` 后，在三分钟内复制并使用返回的完整配对码。
5. 在浏览器中打开要共享的普通 HTTP(S) 网页，点工具栏上的「Vanora 浏览器共享」，核对网页，粘贴配对码并点「共享此标签页」。图标出现 **ON** 后即可让 Vanora 操作。例如「列出共享的标签页，然后读取刚才那个页面的标题」。

同一会话中，两款浏览器各用自己的配对码。点「停止共享」即可断开，已打开的标签页保留。Vanora 会话结束后连接也会关闭。

## 可用操作

工具名为 `mcp__browser_use__browser`，每次传入 `engine`（`chromium` 或 `firefox`）以及下表中的参数。

| action | 其他参数 | 结果或用途 |
| --- | --- | --- |
| `tabs` | | 列出共享标签页的 ID、标题和 URL |
| `open` | `url` | 打开新的共享标签页 |
| `navigate` | `tab_id`, `url` | 在指定标签页导航 |
| `close` | `tab_id` | 关闭指定共享标签页 |
| `snapshot` | `tab_id` | 读取页面文本与可操作元素的引用 |
| `click` | `tab_id`, `element_ref` | 点击引用的元素 |
| `fill` | `tab_id`, `element_ref`, `text` | 填写输入控件 |
| `press` | `tab_id`, `key` | 向当前焦点发送支持的按键 |
| `scroll` | `tab_id`, `delta_x`, `delta_y` | 按像素滚动视口 |
| `screenshot` | `tab_id` | 返回指定标签页的 PNG 图像 |

`tab_id` 是字符串。导航、刷新或页面替换元素后，重新获取快照再使用引用。如果写操作返回 `delivery: "unknown"`，重新配对后先用快照确认页面状态，避免重复点击或提交。

点击和填写作用于顶层文档中的网页控件。Firefox 使用页面键盘事件实现按键操作，要求可信键盘输入的网站可能会忽略这些按键。

配对会共享用户点选的标签页及该连接通过 `open` 打开的标签页。页面内容、网址、输入和截图通过本机桥交给当前 Vanora 会话，并可能随模型请求发送给该会话配置的提供商。共享范围包括已登录网页和本地 HTTP 服务。Chromium 用 debugger API 定向操作标签页，使用时可能显示调试提示。桥只在 `127.0.0.1` 的随机端口监听，配对码仅可兑换一次。Firefox 提示的「访问所有网站的数据」权限用于按标签页 ID 截图。[Firefox captureTab 文档](https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/API/tabs/captureTab)

## 验证

桥的单元测试只用 Python 标准库。端到端测试另需 Chromium、Firefox、Python 包 `websockets>=15` 和 `Pillow`。在项目目录中运行以下命令。

```sh
python3 build.py
python3 -m unittest discover -s tests
python3 tests/smoke.py
```

## 许可证

与 Vanora 相同，采用 [GPL-3.0-or-later](LICENSE)。
