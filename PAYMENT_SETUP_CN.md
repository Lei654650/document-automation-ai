# Document Automation AI V46 支付配置说明（Lemon Squeezy 主通道）

当前工程已接入 **Lemon Squeezy** 作为优先正式支付通道；Stripe 保留为兼容回退。

支付主链路：

`套餐/点数包 -> Lemon Squeezy Checkout -> Webhook 验签 -> payment_orders -> 钱包 Credits -> 套餐/License 激活`

## 1. 后端环境变量

正式环境至少配置：

```env
PUBLIC_BASE_URL=https://docai365.com
PAYMENT_SUCCESS_URL=https://docai365.com/?payment=success&payment_number={PAYMENT_NUMBER}

LEMON_SQUEEZY_API_KEY=
LEMON_SQUEEZY_STORE_ID=
LEMON_SQUEEZY_WEBHOOK_SECRET=
LEMON_SQUEEZY_TEST_MODE=false

LEMON_SQUEEZY_VARIANT_STARTER_MONTHLY=
LEMON_SQUEEZY_VARIANT_STARTER_YEARLY=
LEMON_SQUEEZY_VARIANT_PROFESSIONAL_MONTHLY=
LEMON_SQUEEZY_VARIANT_PROFESSIONAL_YEARLY=
LEMON_SQUEEZY_VARIANT_BUSINESS_MONTHLY=
LEMON_SQUEEZY_VARIANT_BUSINESS_YEARLY=
LEMON_SQUEEZY_VARIANT_CREDITS_1000=
LEMON_SQUEEZY_VARIANT_CREDITS_5000=
LEMON_SQUEEZY_VARIANT_CREDITS_20000=
```

不要把真实 API Key 或 Webhook Secret 写入工程、Git、截图或聊天记录。

当 `LEMON_SQUEEZY_API_KEY + LEMON_SQUEEZY_STORE_ID` 存在时，后端自动优先使用 Lemon Squeezy；否则才会回退到 Stripe。

## 2. Lemon Squeezy 商品与 Variant

在 Lemon Squeezy 后台为下列项目建立对应 Variant，并把 Variant ID 写入上面的环境变量：

- Starter 月付：USD 19 / month
- Starter 年付：USD 190 / year
- Professional 月付：USD 59 / month
- Professional 年付：USD 590 / year
- Business 月付：USD 149 / month
- Business 年付：USD 1490 / year
- 1,000 DA Credits：USD 15，一次性
- 5,000 DA Credits：USD 59，一次性
- 20,000 DA Credits：USD 199，一次性

工程创建 Checkout 时会使用对应 Variant，同时传入本地套餐价格作为 `custom_price`，并把 `payment_number`、`plan_id`、用户邮箱等写入 Lemon Squeezy custom data，供 Webhook 精确匹配本地订单。

## 3. Webhook

正式回调地址：

```text
https://api.docai365.com/api/payments/lemonsqueezy/webhook
```

至少订阅：

```text
order_created
order_refunded
subscription_created
subscription_updated
subscription_cancelled
subscription_expired
subscription_paused
subscription_unpaused
subscription_resumed
subscription_payment_success
subscription_payment_failed
subscription_payment_recovered
```

Webhook Signing Secret 填入：

```env
LEMON_SQUEEZY_WEBHOOK_SECRET=
```

后端使用原始请求体 + HMAC-SHA256 校验 `X-Signature`，并验证 Store ID、Test/Live 模式以及事件幂等性。

## 4. 入账规则

### 首次订阅付款

- `order_created` / `subscription_created` 只允许第一次入账；
- 套餐 Credits 写入 `subscription_credits`；
- 套餐状态改为 active；
- 创建 License；
- 重复 Webhook 不会重复加 Credits。

### 订阅续费

- 只对 `subscription_payment_success` 且 `billing_reason=renewal` 刷新当期套餐 Credits；
- 同一发票重复发送不会重复入账。

### 取消

- Lemon Squeezy 的 cancelled 状态仍可能处于已付款宽限期；
- 工程保留 License 到 `ends_at`；
- 收到 `subscription_expired` 后才清空套餐 Credits 并将 License 标为 expired。

### 点数包

- 一次性付款成功后累加到 `purchased_credits`；
- 不会改变当前订阅周期；
- 重复事件不会重复充值。

## 5. Test Mode 验收

上线前建议：

```env
LEMON_SQUEEZY_TEST_MODE=true
```

在 Lemon Squeezy Test Mode 中完成：

1. Starter 月付 Checkout；
2. Professional / Business Checkout；
3. 三个 Credits 点数包；
4. Webhook 签名错误必须返回 400；
5. 同一成功事件重发两次，Credits 只能增加一次；
6. 模拟续费，套餐 Credits 正确刷新；
7. 模拟 payment_failed，状态变为 past_due；
8. 模拟 cancelled，License 在 ends_at 前仍有效；
9. 模拟 expired，套餐 Credits 清零且 License 过期。

测试通过后再把：

```env
LEMON_SQUEEZY_TEST_MODE=false
```

并替换为正式商店、正式 Variant、正式 Webhook Secret。

## 6. 快速检查接口

```text
GET /api/payments/config
GET /api/health
GET /api/admin/payment-center
```

`/api/payments/config` 应显示：

```text
provider = lemonsqueezy
configured = true
webhook_configured = true
production_ready = true   （正式模式且所有 Variant 已配置时）
missing_variants = []
```

如果 `missing_variants` 非空，先补齐对应 Variant ID，不要直接上线。

## 7. Stripe 兼容回退

如果没有配置 Lemon Squeezy API Key / Store ID，工程仍可使用旧 Stripe Checkout：

```env
STRIPE_SECRET_KEY=
STRIPE_WEBHOOK_SECRET=
```

Stripe Webhook 地址仍为：

```text
https://api.docai365.com/api/payments/stripe/webhook
```

正式运营建议只启用一个主支付通道，避免同一环境同时维护两套商品价格和 Webhook 配置。
