# Warehouse OCR MVP

第一期本地原型：用户只输入 SO，系统自动生成 Package；支持手机现场实拍或从相册/电脑上传；上传后由本地 PaddleOCR 自动识别，再执行货号规范化、复核、计数并导出逐箱 CSV。当前为 dry-run，不连接或写入 NetSuite。

## 运行

首次安装 OCR 引擎可双击或运行：

```powershell
.\setup-ocr.cmd
```

启动服务：

```powershell
.\run.cmd
```

也可以在允许 PowerShell 脚本的环境中运行：

```powershell
.\run.ps1
```

电脑打开 <http://127.0.0.1:8080>。默认只监听本机回环地址。

如需手机现场实拍，把服务显式开放到局域网后再启动：

```powershell
$env:WAREHOUSE_OCR_HOST='0.0.0.0'; .\run.cmd
```

也可以直接双击 `run-lan.cmd`，等价于上面的命令。

手机与电脑连接同一个内部 Wi-Fi 后，使用电脑局域网 IP 加端口 `8080` 访问；首次启动时 Windows 可能询问是否允许专用网络访问。注意服务走明文 HTTP，登录接口也没有失败次数限制，仅可在可信的内部网络中这样开放。

## 当前可用功能

- 输入 SO 后自动创建连续的 Package 编号；
- Side 1～4 每面上传两张原始照片；
- 手机后置相机现场实拍或相册/文件上传；
- 本地 PaddleOCR 自动处理每张上传照片；
- 以货号文字框为锚点，组合附近文字进行标签模板判断；
- 按所提供的 BarTender 模板支持 XXX、PICC、OPT、MP、AOD及重卡标签；
- 支持品牌与货号同一行或上下分行，并在匹配主数据前移除包装品牌前缀；
- 已登记标签尺寸：小号47.5×50、中号70×60、大号107.5×67.5毫米；
- 管理员可从网页导入完整xlsx货号主数据，旧主数据自动备份；
- 每张照片可手动画定主托盘区域，保存后仅重跑该照片OCR；
- 在托盘区域内检测白色标签，未被首轮识别的标签会组成放大联系表执行二次OCR；
- 过滤画面中尺寸过小的远处货架标签，仅保留前景标签候选；
- 用 `data/skus.txt` 模拟合法货号主数据；
- 根据 `Part No. / Location / Date / Qty` 识别并排除外箱标签；
- 只在主数据唯一匹配且置信度足够时自动确认；
- 人工确认或排除异常结果；
- 按独立标签实例统计箱数；
- SQLite 审计记录；
- 导出与扫描流程一致的逐箱 CSV。

## 数据目录

- `data/skus.txt`：一行一个合法 SKU；
- `data/uploads/`：上传的原始图片；
- `data/warehouse_ocr.sqlite3`：任务、观察结果和审计日志。

若不希望运行数据写在项目目录，可在启动前设置：

```powershell
$env:WAREHOUSE_OCR_DATA='D:\warehouse-ocr-data'
.\run.ps1
```

## 测试

```powershell
& 'C:\Users\<user>\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m unittest discover -s tests -v
```

## 标签检测训练数据

将数据库中的原图、白色标签检测框和 OCR 文字框导出成人工复核队列：

```powershell
.\.venv\Scripts\python.exe scripts\export_training_data.py export
```

直接打开 `data/training-review/review.html` 可在电脑或手机浏览器中查看裁剪图并分类，完成后点击
“下载 review.csv”，用下载的文件替换导出目录中的同名文件。也可以直接编辑 `review.csv`。
只填写 `reviewed_class`；可选值为
`product_label`、`outer_carton_label`、`background_label`、`unclear_label`。
同一实体标签在同一面的两张照片中填写相同的 `entity_id`，用于后续训练跨照片去重。
裁剪预览位于 `data/training-review/crops/`，原图坐标保存在 `manifest.jsonl`。

完成复核后生成 YOLO 数据集（未人工复核的候选不会进入训练集）：

```powershell
.\.venv\Scripts\python.exe scripts\export_training_data.py build
```

输出位于 `data/yolo-labels/`，包括训练/验证图像、标签文件和 `dataset.yaml`。

## 下一步接入

1. 使用历史照片校准前景标签尺寸阈值和标签上下文范围；
2. 标注正常产品标签与外箱标签，后续训练视觉标签检测模型；
3. 用相邻照片几何匹配自动生成 `duplicate_group`；
4. 导入历史 SO/Package/Side 图片与扫描枪汇总；
5. 建立 SO 级盲测报告和 60 秒性能基准。
