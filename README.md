# 期刊周报 · Journal Digest

在本机自动追踪学术期刊发文。按期刊浏览最近 7 天和 21 天的记录，也可以跨刊搜索题名、作者和 DOI。

- 采集题名、作者、摘要、发表日期和开放获取状态。发表日期待核的记录单独展示。
- 支持中文与英文期刊。可调整期刊顺序，配置公开官网或 RSS 来源，并手动采集。
- 每周生成可在浏览器打开的 HTML 周报，历史期次有固定入口。
- 标记待精读或隐藏文章，按期刊筛选待精读清单并导出 CSV。
- 四种桌面主题可切换。可以在 Chrome 中用网页翻译阅读英文题录和摘要。

## Windows 快速开始

1. 安装 Python 3.11 或更新版本。推荐使用已验证的 Python 3.13。阅读器快捷入口需要 Chrome。
2. 从 [GitHub Releases](https://github.com/GuoYhongyuan/journal-digest/releases/latest) 下载 Windows ZIP，解压到你选定的安装目录。开发者也可以使用 Git 克隆仓库。在该目录打开 PowerShell，运行下列命令安装依赖。

   ```powershell
   .\setup.ps1
   ```

   如果 Python 没有加入 PATH，可用 `-PythonPath` 指定 `python.exe`，例如 `.\setup.ps1 -PythonPath 'C:\Python313\python.exe'`。

3. 双击 `open_journal_report_in_chrome.cmd`，打开 [期刊周报](http://127.0.0.1:8767/)。首次打开时使用内置期刊名录。已有文章会立即显示，新结果在后台分批入库。在「管理期刊」中可调整顺序、查看补查队列和立即采集。

安装包包含 Python 源码和 Windows 启动脚本。每台电脑通过 `setup.ps1` 创建自己的虚拟环境。

如果希望手动启动服务并使用其他浏览器，可运行下列命令，然后打开服务地址。用 Ctrl+C 停止该终端中的服务。

```powershell
.\.venv\Scripts\python.exe -B .\journal_report_chrome.py
```

打开「近期发文」会触发低速后台更新。首批约在 12 秒后开始，同一轮期刊间隔约 5 秒，每个来源的请求也有间隔。多开标签页会共享同一轮更新。首页会显示进度，点击「加载新结果」可以更新当前页面。手动采集完成时有单独的加载入口。单刊筛选会保存在网址里，切换同一期刊的日期范围会继续使用这些筛选。需要只读浏览时，启动阅读服务时可加 `--no-auto-refresh`。

## 定时采集

Windows 使用中国标准时间时，可以给当前登录用户安装计划任务。

```powershell
.\setup.ps1 -Schedule
```

日采集在北京时间 18:30 运行，正式周报在周日 19:00 开始生成，覆盖截至周六的最近七个完整自然日。阅读服务可随 Windows 登录启动。电脑需在计划时间可用并保持登录，睡眠唤醒取决于 Windows 电源设置。打开近期发文时，后台也会尝试补查一个到期或部分缺失的周报。手动运行采集或出报可用下列命令。

```powershell
.\.venv\Scripts\python.exe -B .\journal_weekly.py collect
.\.venv\Scripts\python.exe -B .\journal_weekly.py weekly
```

## 数据与来源

运行数据写入本机 `周报运行/`，包括期刊名录、采集记录、阅读标记和 HTML 周报。

采集使用 Crossref、OpenAlex、Europe PMC、出版商公开页面和 RSS，以及 NBER 官方工作论文元数据。中文刊名辅助目录记录了对应的来源链接。数据覆盖、摘要和 OA 可用性取决于来源。日常阅读和定时采集无需模型 API。

晚间日采集会沿用最近两小时内查成功的来源，定时详情会显示这些来源原先的检查时间。遇到限流时，系统会记录对应服务的恢复时间，其他服务仍可继续。后台更新会显示下次补查时间，并在到期后继续检查受影响的来源。OpenAlex 可以选用免费账户的 API key，通过运行进程的 `OPENALEX_API_KEY` 环境变量提供。钥匙由本机保管。[OpenAlex 认证说明](https://help.openalex.org/api/authentication/)

Crossref 的 DOI 登记日期可帮助发现发表日期尚不明确的文章。这些记录会进入待核区，取得发表日期后按对应日期归入近期发文。[Crossref 日期筛选口径](https://www.crossref.org/documentation/retrieve-metadata/rest-api/rest-api-filters/)

浏览器须在运行工具的电脑上访问本地地址。公开分享可使用生成的 HTML 周报，并按各来源的使用条款处理文章内容。

## 备份、升级与迁移

等待采集和出报完成后，可备份期刊名录、文献库、阅读标记、周报和手动采集记录。该命令使用 SQLite 的备份接口，并为文件生成 SHA-256 校验值。下列示例中的目标目录需尚未创建。

```powershell
.\.venv\Scripts\python.exe -B .\journal_backup.py backup --backup-dir 'D:\JournalDigestBackup'
.\.venv\Scripts\python.exe -B .\journal_backup.py restore --backup-dir 'D:\JournalDigestBackup' --state-dir 'D:\JournalDigestRestored'
```

就地升级时，先完成备份并停止旧阅读服务，随后将新版 ZIP 中的程序文件解压到原安装目录，运行 `setup.ps1` 更新依赖，再打开阅读器。此前启用了计划任务的安装，可以运行 `setup.ps1 -Schedule` 更新任务参数。换机时，在新安装目录将备份恢复到 `周报运行` 后再启用计划任务。也可以用 `--state-dir`、`--port` 和 `--no-auto-refresh` 在另一端口打开恢复副本进行检查。

给别人全新安装时，可以直接分享发行版 ZIP。迁移自己的历史数据时，另行传输备份文件夹。已配置的来源密钥在新电脑上单独设置。

## 验证

Windows 的 Python 3.11 和 3.13 使用合成来源数据运行测试。已安装依赖的开发环境也可通过 `python -B -m unittest discover -s tests -v` 执行。

中文期刊目录内含来源说明。维护者可运行 `python -B scripts/verify_cn_directory.py --output catalog-review.json`，联网生成候选目录。审核候选与现有目录的差异后再采用。版本改动见 [更新日志](CHANGELOG.md)。

## 许可

项目代码和自有文档按 MIT 许可发布。期刊、文章、摘要及第三方元数据的权利和使用条款由各来源决定。[MIT License](LICENSE)
