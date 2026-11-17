## 1.16.2 — 自动发现系统里已装的 Python（修「装了 3.15 却检测不到」）

### 修了什么问题

有用户装了 Python 3.15，面板却一直显示「未检测到 Python 3.9+」。

原因不是版本判断，而是**根本没找到 python.exe**：3.14 起的新安装器把运行时放在
`%LOCALAPPDATA%\Python\pythoncore-3.15-64\`，这个位置既不在 PATH 里，旧版 `py` 启动器也不会列出它；
另外 `python` 如果只是微软商店的存根，探测同样会失败。

### 新增

- **自动发现系统里已装的 Python**，不再只依赖 PATH 和 py 启动器：
  - 读 `py -0p` 的版本清单（每行末尾的完整路径）；
  - 读注册表 PEP 514（`HKCU` / `HKLM` / 32 位，取 `ExecutablePath`）；
  - 扫常见安装目录：`%LOCALAPPDATA%\Programs\Python\Python3xx`、`%LOCALAPPDATA%\Python\pythoncore-3.x-64`、
    `%LOCALAPPDATA%\Python\bin`、Program Files 下的 Python 目录。
  - 找到的路径直接以绝对路径探测，结果缓存 60 秒，点「重新检测」会重新扫。

### 改进

- 面板 Python 那一行下面多一句人话提示：
  - 检测到 3.15：说明需要 PyMuPDF 2.0+、torch 2.15+ 才有对应安装包，若 pip 报找不到版本就换 3.12 / 3.13；
  - 检测到 3.14：同类轻提示；
  - 没检测到：说明「重装时勾选 Add to PATH，或在安装位置里指定」。
- 候选路径去重，避免同一个解释器被探测多次。

### 建议的版本

- **3.12 最稳**（作者自己在用），3.11 / 3.13 也可以；
- 3.9 / 3.10 不推荐（numpy 2.x、新版 opencv 已不支持 3.9）；
- 3.15 不是不能用，但依赖必须是当天最新的一批，CUDA 版 torch 可能还没跟上。

### 安装

1. 在插件市场更新，或本地 tarball 覆盖安装；
2. 重启 DSH（面板代码要重启才换）；
3. 打开漫画工作台 → 设置 → 点「重新检测」，Python 那行会显示版本和来源。
