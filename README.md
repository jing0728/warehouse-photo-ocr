# Warehouse Photo OCR · 照片盘货与标签识别系统

面向仓库托盘拍照盘货的本地原型：以 SO、Package 和 Side 组织照片，利用本机 OCR 识别产品标签与货号，经主数据匹配和人工复核后统计箱数并导出 CSV。

## 功能

- 手机现场拍照、相册或电脑文件上传，按包裹和四个侧面管理照片。
- PaddleOCR 标签文字识别、货号规范化、合法 SKU 匹配及置信度筛选。
- 托盘区域手动框选、前景白色标签检测、漏识标签放大后二次 OCR。
- 区分产品标签、外箱标签及背景候选，人工确认或排除识别异常。
- 管理员导入 Excel 主数据、逐箱 CSV 导出、SQLite 活动审计。
- 提供 NetSuite SO 候选货号的只读查询与后台同步代码，需要自行配置登录环境。
- 导出人工复核队列及 YOLO 标签检测训练数据。

## 技术栈

Python 本地 HTTP 服务、SQLite、PaddleOCR / PaddlePaddle、HTML/JavaScript；OCR 扩展依赖见 `requirements-ocr.txt`，包括 HEIF 和条码解码支持。

## Windows 启动

安装可用的 Python 后，在项目根目录运行：

```powershell
.\setup-ocr.cmd
.\run.cmd
```

浏览器打开 http://127.0.0.1:8080 。首次安装需要下载依赖，OCR 模型缓存不包含在仓库内。

手机使用时可运行 `run-lan.cmd`，并从同一可信局域网访问电脑 IP 的 8080 端口。局域网模式使用 HTTP，当前登录接口缺少失败次数限制，不适合直接开放到公网。

可在启动前通过 `WAREHOUSE_OCR_DATA` 设置数据目录；通过 `WAREHOUSE_OCR_HOST` 设置监听地址。

## 目录与数据

| 路径 | 用途 |
| --- | --- |
| `app/server.py`、`app/index.html` | 本地服务和操作页面 |
| `app/ocr_engine.py`、`label_detector.py` | OCR 与标签检测 |
| `app/core.py`、`master_data.py` | 任务、统计及主数据 |
| `app/netsuite_readonly.py` | SO 候选项只读集成 |
| `scripts/` | 回归、审计及训练数据工具 |
| `tests/` | 自动化测试 |
| `docs/USAGE.md` | 原有详细使用说明 |

运行数据默认写入 `data/`，包含照片、SKU 主数据、本地数据库和审计信息，已由 `.gitignore` 排除。

## 测试与训练数据

```powershell
python -m unittest discover -s tests -v
.venv\Scripts\python.exe scripts\export_training_data.py export
.venv\Scripts\python.exe scripts\export_training_data.py build
```

训练数据需要先采集照片并完成导出候选的人工复核。本次发布整理未重新执行完整测试，也未附带真实训练数据或模型效果指标。

## 脱敏版边界

不包含原始仓库照片、用户数据库、会话、审计记录、主数据、识别结果或模型缓存。NetSuite 账号及本机路径均为占位值；使用集成功能前需自行配置。原有说明中部分阶段性描述可能早于当前代码，现有只读同步实现以代码为准。详见 [脱敏说明](脱敏说明.md)。

仓库未附开源许可证，使用和再分发请先确认授权。
