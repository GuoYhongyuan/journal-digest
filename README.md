# 期刊周报 · Journal Digest

在本机自动追踪学术期刊发文。按期刊浏览最近 7 天和 21 天的记录，也可以跨刊搜索题名、作者和 DOI。

- 采集题名、作者、摘要、发表日期和开放获取状态。发表日期待核的记录单独展示。
- 支持中文与英文期刊。可调整期刊顺序，配置公开官网或 RSS 来源，并手动采集。
- 每周生成可在浏览器打开的 HTML 周报，历史期次有固定入口。
- 标记待精读或隐藏文章，按期刊筛选待精读清单并导出 CSV。
- 四种桌面主题可切换。可以在 Chrome 中用网页翻译阅读英文题录和摘要。

## Windows 快速开始

1. 安装 Python 3.11 或更新版本。推荐使用已验证的 Python 3.13。阅读器快捷入口需要 Chrome。
2. 下载本仓库的 ZIP 并解压，或用 Git 克隆仓库。在该目录打开 PowerShell，运行下列命令安装依赖。

   ```powershell
   .\setup.ps1
   ```

   如果 Python 没有加入 PATH，可用 `-PythonPath` 指定 `python.exe`，例如 `.\setup.ps1 -PythonPath 'C:\Python313\python.exe'`。

3. 双击 `open_journal_report_in_chrome.cmd`。默认入口是 [127.0.0.1:8767](http://127.0.0.1:8767/)。在「管理期刊」中可调整监测名录并立即采集。首次打开时使用内置期刊名录，文章和周报会随采集生成。

如果希望手动启动服务并使用其他浏览器，可运行下列命令，然后打开服务地址。用 Ctrl+C 停止该终端中的服务。

```powershell
.\.venv\Scripts\python.exe -B .\journal_report_chrome.py
```

## 定时采集

Windows 使用中国标准时间时，可以给当前登录用户安装计划任务。

```powershell
.\setup.ps1 -Schedule
```

日采集在北京时间 18:30 运行，正式周报在周日 19:00 发布，覆盖截至周六的最近七个完整自然日。阅读服务也可以随 Windows 登录启动。电脑需在计划时间可用并保持登录。睡眠唤醒取决于 Windows 电源设置。手动运行采集或出报可用下列命令。

```powershell
.\.venv\Scripts\python.exe -B .\journal_weekly.py collect
.\.venv\Scripts\python.exe -B .\journal_weekly.py weekly
```

## 数据与来源

运行数据写入本机 `周报运行/`。期刊名录、采集缓存、阅读标记和 HTML 周报各自保存。复制给其他人时，可以从此仓库重新安装。自用换机时，可另存期刊名录、采集库、标记库与报告。运行中的 SQLite 数据库适合用 SQLite 备份功能复制。

采集使用 Crossref、OpenAlex、Europe PMC、出版商公开页面和 RSS，以及 NBER 官方工作论文元数据。中文刊名辅助目录记录了对应的来源链接。数据覆盖、摘要和 OA 可用性取决于来源。日常阅读和定时采集无需模型 API。

浏览器须在运行工具的电脑上访问本地地址。公开分享可使用生成的 HTML 周报，并按各来源的使用条款处理文章内容。

## 许可

项目代码和自有文档按 MIT 许可发布。期刊、文章、摘要及第三方元数据的权利和使用条款由各来源决定。[MIT License](LICENSE)
