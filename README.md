# Ozon Seller Monitor V2.0

多店铺 Ozon Seller API 订单监控网站。FastAPI 后端 + SQLite 数据库 + 中文网页后台。

## 功能
- 多个 Ozon 店铺统一管理
- Ozon API Key 使用 Fernet 加密后存储
- 后台每 60 秒轮询同步
- FBO / FBS 订单分开统计
- 订单搜索、状态筛选、履约方式筛选
- 销售额估算、商品销量排行榜
- 取消订单与待处理状态提醒
- 店铺同步状态和错误日志

## 部署到 Railway（无需在 Windows 电脑安装 Python）
1. 解压 `ozon-seller-monitor-v2.zip`。
2. 将文件夹中的全部文件上传到一个**私有 GitHub 仓库**。
3. 登录 Railway，选择 New Project → Deploy from GitHub Repo，连接该私有仓库。
4. 在 Railway 项目中添加一个 Volume，挂载路径填写 `/data`。
5. 在 Railway 服务的 Variables 中配置以下变量：
   - `ADMIN_USER`：网站登录用户名，例如 `owner`
   - `ADMIN_PASSWORD`：设置足够长的唯一密码
   - `FERNET_KEY`：可不设置；程序会在 `/data/fernet.key` 自动生成并持久保存（推荐挂载 Volume）。如自行设置，必须长期保持不变。
   - `DATABASE_PATH`：`/data/ozon_monitor.db`
6. Railway 使用项目内 Dockerfile 自动构建。部署成功后，在 Settings → Networking → Generate Domain 生成网站域名。
7. 用浏览器打开域名，输入 `ADMIN_USER` 和 `ADMIN_PASSWORD` 登录，再在「店铺管理」中逐个添加 Ozon Client ID 与 API Key。

**重要：** 必须挂载 Railway Volume 到 `/data`，数据库和自动生成的 `fernet.key` 都保存在该目录。删除 Volume 或丢失密钥后，之前加密保存的 Ozon API Key 将无法解密。服务保持单个运行副本，以免多个实例重复执行同步任务。

## 安全
- Ozon API 凭证只提交给后端，不会放进浏览器代码。
- API Key 在数据库中使用 Fernet 加密。
- 使用 HTTPS、强管理员密码和私有 GitHub 仓库。
- 当前版本适合单店主/小团队私有使用。公开 SaaS 还需增加用户体系、CSRF 防护、审计日志和租户隔离。

## Ozon API 接口版本
根据 Ozon 2026-06-01 的开发者公告，建议使用 `/v3/posting/fbo/list`、`/v4/posting/fbs/unfulfilled/list` 和 `/v4/posting/fbs/list`；旧版列表接口于 2026-08-01 停用。上线前仍应以官方 Seller API 文档中的最新请求字段和响应结构为准。

## 重要限制
- 每 60 秒同步是目标轮询周期，实际成功频率受 Ozon API 限流、可用性、账号权限和店铺数量影响。
- 销售额按订单商品 `price × quantity` 估算，是商品订单金额，不等于扣除佣金、物流和其他费用后的结算金额。精确财务对账需要另接财务交易/结算接口。
- 异常提醒目前覆盖取消订单和常见待处理状态；真正的超时发货 SLA 需要结合店铺时区、截单时间和物流要求进一步配置。
- SQLite 适合轻量使用；店铺量和数据规模增大后建议迁移 PostgreSQL，并使用分布式调度锁。
