# 用 Codex 提交视频下载

适用于 Windows 源码版。手动下载和 Codex 任务共用「下载」页，退出 Codex 后下载继续。

## 连接 Codex

1. 安装 Codex CLI，按[开发说明](开发说明.md)准备源码环境。在项目目录的 PowerShell 中安装可选依赖。

   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
   ```

2. 双击 `启动.bat`，打开「设置 → MCP」，开启「启用 MCP」。看到「本机服务已就绪」后，点击「复制 Codex 命令」，粘贴到 PowerShell 并执行。
3. 新建 Codex 对话。可用以下样本试下载。

> 用 link_downloader 下载 https://developer.mozilla.org/shared-assets/videos/flower.mp4 到「测试样本」，已有文件就跳过。完成后告诉我文件名和大小。

每次可提交 1 至 10 个获准下载的公开单视频，保存到「设置 → 下载」指定的目录或其下一层子目录。自动下载不使用已登录账号的 Cookie，也不自动上传云盘。需登录或选集时，请在 App 中手动操作。

## 接管任务

- 在「下载」页找到「AI · Codex」。点「接管」保持当前进度，点「暂停」会同时接管。接管后 Codex 只能查询该任务。
- 点「交还 AI」恢复控制权限。暂停中的任务仍需点「继续」或让 Codex 继续。
- 重启下载器后，未完成的下载以暂停状态恢复。解析时中断的任务可点「重试」。

## 设置与权限

MCP 默认关闭。开启后，Codex 通过 stdio 和 Windows 命名管道连接，无需网络端口。同一 Windows 登录会话中能读取配对凭据的程序也能调用接口。

「设置 → MCP」可分别开关以下工具，关闭立即生效。仅允许查看时，保留「查询任务」和「列出任务」。Codex 无法列出或控制手动任务。

| 工具 | 用途 |
| --- | --- |
| `downloads_inspect` | 预览清晰度和估算大小 |
| `downloads_submit` | 提交单个或一批链接，返回任务号 |
| `downloads_get` | 按任务号查询进度、控制人和文件位置 |
| `downloads_list` | 列出最近的 Codex 任务 |
| `downloads_control` | 暂停、继续、重试或取消 |

开启「收到任务时启动应用」后，预览或提交可自动打开下载器。找不到工具时，运行 `codex mcp get link_downloader` 核对注册路径，再新建对话。

## 本机测试

在项目目录运行。测试使用临时配置和本机合成视频，第二条命令需要已注册的 Codex MCP。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 tools\test_agent_downloads.py --capture
.\.venv\Scripts\python.exe -B -X utf8 tools\test_codex_client.py
```
