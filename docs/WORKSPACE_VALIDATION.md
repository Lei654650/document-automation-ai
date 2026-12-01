# 工作区与交付质量验证 · 2026-12-01

验证对象是 `DAI_V46.0.1_LEMON_SQUEEZY_PAYMENT.zip` 的开发副本。E 盘旧版目录只用作样本来源，原件未修改、未外发。

本轮验收报告保存在 `.runtime/quality-acceptance-20261201c/acceptance.json`，使用本机 `qwen2.5:7b`（Ollama，`http://127.0.0.1:11434/v1`）和临时中越英 Tesseract 语言包。测试使用临时账户、临时测试点数和临时存储，支付订单数为 0；复测前后 E 盘原件 SHA-256 一致。

## 真实译文质量

用真实本地模型完成中越 Excel/Word 和中英 PPT/PDF 任务。下列内容取自交付件，不是离线占位译文：

| 任务 | 原文 | 交付译文 | 结果 |
|---|---|---|---|
| Excel 中越 | 在 30 天内完成 3 项验收检查。 | Trong 30 ngày hoàn thành 3 lần kiểm tra nghiệm thu. | 通过 |
| Excel 中越 | 采购 2 台伺服电机，每台 12,500,000 VND，合计 25,000,000 VND。 | Mua 2 chiếc mô tơ servo, mỗi chiếc 12,500,000 VND, tổng cộng 25,000,000 VND. | 通过 |
| Word 中越 | 安全门未关闭时，禁止启动设备。 | Khi cửa an toàn chưa được đóng, không được khởi động thiết bị. | 通过 |
| Word 中越 | 供方须于 2026-12-15 前提交报告，报告编号 QAR-042。 | Cung ứng phải nộp báo cáo trước 2026-12-15, báo cáo số QAR-042. | 通过 |
| Word 中越 | 中文：设备编号 EQ-001，验收标准包含精度、节拍、安全联锁与追溯。 | mã thiết bị EQ-001, tiêu chuẩn nghiệm thu bao gồm độ chính xác, nhịp sản xuất, liên động an toàn và truy xuất nguồn gốc. | 通过 |
| PPT 中英 | 到货后 10 个工作日内完成验收；未通过验收不得投入生产。 | Completion of inspection within 10 working days after arrival; production shall not commence if it fails the inspection. | 通过 |
| PPT 中英 | 1. KPI 1-1: OEE 70% \| 中文说明 \| Mô tả tiếng Việt | 1. KPI 1-1: OEE 70% \| Chinese explanation \| Vietnamese description | 通过 |
| PDF 中英 | 额定压力为 0.60 MPa，允许压降不得超过 0.03 MPa。 | Rated pressure is 0.60 MPa, and the allowable pressure drop must not exceed 0.03 MPa. | 通过 |

验收逐项核对数量、单位、金额、ISO 日期、设备编号和否定/禁止语气。`翻译完整性检查` 会拒绝数字仍在但单位配错、日期被改写、编号丢失或目标语言仍残留中文的输出。Excel 批次失败、超时或漏项时阻止交付，不再原样输出未翻译内容。

本地 7B 模型会把 `安全联锁`、`追溯` 等术语留成 `liên锁`、`truy溯`。本轮在发送模型前先确定性翻译这些自动化术语，并把 `中文说明 / Mô tả tiếng Việt` 这类双语标签作为受保护 token，模型无法再改写。输出中的全角句读也会按目标语言规范为越南语/英语标点。

## 本地 OCR

DAI 使用本机 Tesseract 5.4.0。系统目录仍只有 `eng`；`chi_sim` 和 `vie` 通过 `TESSDATA_PREFIX` 指向临时语言包，仅用于本次验收。生产环境需要单独安装对应语言包并重启服务。

先整页识别；整页置信度偏低时，改用逐行文本带识别。清晰扫描件的精确记录从 32/45 提升到 44/45。平均置信度低于 65，或低置信度行占比达到 65% 且平均值低于 70 时，判为不可靠并阻止交付。

| 输入 | 结果 |
|---|---|
| 清晰扫描 05（无旋转、无模糊） | 交付 DOCX，45 条记录中 44 条精确匹配，保留原图 |
| 旋转/模糊扫描 01、02、04、06 | 明确拒绝交付，提示重新扫描或核对原图 |
| 阴影重、模糊 2 的扫描 03 | 未识别到文字，拒绝交付 |
| 多页扫描 PDF | 4 页均不可靠，整份 PDF 阻止交付，未生成空件或乱码件 |
| 合成中文扫描 | 3/3 行通过，平均置信度 92.1 |
| 合成越南语扫描 | 3/3 行通过，平均置信度 95.1 |
| 合成中越英混合扫描 | 8/8 行通过，平均置信度 93.9 |

E 盘的退化扫描件本身已经丢失大量笔画，现有 Tesseract 和 RapidOCR 都无法可靠恢复。产品现在的行为是**拒绝并保留原图/原件**，而不是交付看似完整、实际错误的文件。这类样本的正式处理建议重新扫描。

## 交付闭环

使用真实 FastAPI、SQLite 任务队列和交付接口，验证「分析 → 提交确认后的方案 → 处理 → 查询状态 → 单文件下载 / ZIP 下载」。Office 一批走普通上传，OCR 一批走分片上传。测试中 ZIP 与单文件下载逐字节一致，任务状态与实际交付数一致。

| E 盘样本 | 结构验证 |
|---|---|
| 复杂 BOM Excel | 4 个工作表；译文写回原单元格。2,880 个公式（含缓存）、4 个表格、4 项验证规则、4 项基础条件格式及 8 个扩展节点保持不变。 |
| 长设备采购合同 Word | 119 个正文段落、22 个表格、页眉页脚和显式分页符保留；未添加多余的空白页眉页脚部件。 |
| 40 页自动化方案 PPT | 40 页、120 个形状的顺序、坐标、尺寸和表格结构一致。 |

E 盘这三个 Office 实件的结构验证使用离线占位译文；本轮另用合成 Excel/Word/PPT 走真实本地模型，验证了译文内容、双语写回和结构。E 盘实件本身尚未逐句人工校对外文。

## Office 原生检查

用本机 Microsoft Office 以只读方式打开本轮合成交付件：

| 文件 | 原生打开结果 |
|---|---|
| Word `02_acceptance_vi_vi.docx` | 1 页、4 段、1 张图片；页眉和页脚文字保留；重排后无异常。 |
| Excel `01_acceptance_vi_vi.xlsx` | 1 个工作表、8×4 使用区域；1 个公式，计算显示 `25000000`；无 `#` 错误单元格；图片保留；`C2` 显示 `12,500,000 VND`。 |
| PowerPoint `03_acceptance_en_en.pptx` | 2 页、4 个形状；无文本溢出形状；`KPI 1-1`、`OEE 70%`、中英双语标签均在。 |

E 盘长合同和 40 页方案的完整原生分页/溢出仍需人工逐页过目；本轮原生检查覆盖的是真实译文验收件。

## 回归结果

| 检查 | 结果 |
|---|---|
| 后端选定回归 | 83 项通过，4 项跳过；跳过项依赖未随包提供的旧版 OCR/客户验收样本。 |
| E 盘交付闭环 | Office 3 个交付件；单文件、跟踪结果和 ZIP 逐字节一致。清晰扫描 05 交付，5 张退化图片和 4 页扫描 PDF 均被拒绝；原件 SHA-256 不变。 |
| 工作区流程 | 8 份输入展开为 10 份文档；ZIP 预检 3 份；分片上传字节一致；空工作簿返回 400；80 页 PDF 拆成 2 + 78 页。 |
| 翻译与 OCR 专项 | 覆盖数值/单位/日期/编号完整性、混合语言拒绝、批次失败拦截、OCR 质量门禁、标签保护和本地标点规范。 |
| 前端 | `npm.cmd test` 8 项通过；`npm.cmd run build` 成功，1590 个模块完成构建。 |
| 网页闭环 | 文件替换必须重新分析；ZIP 授权过期问题已修复；保存窗口不可用时回退浏览器下载。 |
| 支付与原件 | 支付订单数为 0；E 盘样本 SHA-256 前后一致。 |

## 尚未完成

- 未在 WPS/Office 原生界面逐页检查 E 盘长合同和 40 页方案译文变长后的换行、溢出、分页和页眉页脚；本轮只对合成验收件做了原生打开检查。
- 译文质量由数量、单位、日期、编号、关键术语和否定语气自动校验，不等于全文人工审校。专业术语和长句仍建议客户抽检。
- 本轮未连接生产支付、未发送真实邮件、未部署；`backend/.env` 不参与测试，也未复制或公开。
- E 盘退化扫描件仍无法达到可交付质量，这是输入质量限制，不应通过放宽门禁来掩盖。

## 复测

在项目根目录，使用已安装后端依赖的 Python：

```powershell
python -B scripts/check_workspace_flow.py --fixtures "E:\Downloads\DocumentAutomationAI_V44_Payment_Complete_e592291f_FINAL\DocumentAutomationAI_V44_Payment_Complete\Enterprise_Test_Suite"
python -B scripts/check_delivery_flow.py --fixtures "E:\Downloads\DocumentAutomationAI_V44_Payment_Complete_e592291f_FINAL\DocumentAutomationAI_V44_Payment_Complete\Enterprise_Test_Suite"
```

真实翻译与 OCR 质量验收需要已运行的本地 Ollama、已安装的 Tesseract 以及临时语言包：

```powershell
python -B -u scripts/check_quality_acceptance.py `
  --fixtures "E:\Downloads\DocumentAutomationAI_V44_Payment_Complete_e592291f_FINAL\DocumentAutomationAI_V44_Payment_Complete\Enterprise_Test_Suite" `
  --tessdata "$env:TEMP\dai-qa-tessdata-4.1.0" `
  --scratch "$env:TEMP" `
  --output ".runtime\quality-acceptance-<日期>"
```

以上脚本都在进程内调用接口，阻止对外网络连接，使用临时存储和测试用户，不启动监听服务器。E 盘样本只读，临时输出用完后清理。

在 `frontend` 目录，运行 `npm.cmd test` 和 `npm.cmd run build`。浏览器实测可在项目根目录执行 `python -B scripts/check_delivery_flow.py --serve 5823`；临时服务只绑定 `127.0.0.1`，每次运行创建独立存储，最多运行 10 分钟。不要在该测试服务上传客户文件。

本轮未接生产服务、未触发支付、未部署。
