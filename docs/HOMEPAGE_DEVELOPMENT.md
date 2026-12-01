# 网站首页开发副本

## 基线

- 源码来自 `DAI_V46.0.1_LEMON_SQUEEZY_PAYMENT.zip`。没有覆盖原压缩包，也没有叠加另一个同名目录的后续改动。
- 开发副本不复制真实 `.env`、数据库、上传文件、处理结果、依赖目录和旧构建产物。前端使用原锁文件重新安装依赖。
- 此轮仅构建、预览前端；未启动后端、连接生产 API、修改支付或部署线上。

## 此轮改动

- `frontend/src/App.jsx`：只调整 `Home` 及新增组件导入。首页补越南语步骤、套餐描述、周期、比较表和 FAQ。套餐金额、付费入口及账号流程不变。
- `frontend/src/components/home/DeliveryShowcase.jsx`：在现有首页展示中越双语 Excel 模拟样表、Excel / Word / 文字 PDF 的交付说明，以及在线上传和本地定制处理的区别。
- `frontend/src/assets/qa_demo_zh_vi.png`：只使用人为构造的演示数据，不含客户资料。

## 本地验证

在 `frontend` 目录：

```powershell
npm.cmd ci --ignore-scripts --no-audit --no-fund
npm.cmd run build
python -m http.server 5817 --bind 127.0.0.1 --directory dist
```

最后一条只提供静态页面。在 `http://127.0.0.1:5817/` 可验证界面；登录、上传、订单和结算不在本次预览范围内。

首页初版验证：Vite 构建通过；中、英、越切换后样表区和 FAQ 文案正确更新；样表跳转与 FAQ 展开可用；越南语月付和年付显示正确；320、375、390 像素窄屏未出现页面横向溢出。初版未改后端应用、后端测试和前端依赖锁文件。

后续的网页功能改动和 E 盘样本验证见 [工作区功能验证](WORKSPACE_VALIDATION.md)。
