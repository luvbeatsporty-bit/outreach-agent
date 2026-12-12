# Outreach Agent — 当前产品

这是一个面向非技术用户的本地 Web App，用于创建和审核外呼 Campaign。常规流程以“先上传”为前提，并设置安全门禁：上传外部调研结果、审核 Lead、将模板固化为持久的 Draft 快照、TEST 仅限已验证的收件人，Production 仍是需显式启用的 fail-closed（失败即关闭）试点。

## 截图

以下截图展示了项目在本地使用时的部分示例。该应用专为本地运行设计，未公开部署。

**首页与入门**

![Project Overview](docs/screenshots/01-project-overview.png)

本地 Home 页面列出设置步骤，并显示当前的安全模式。

**Campaign 设置**

![Campaign Setup](docs/screenshots/02-campaign-setup.png)

Campaign 从目标客户和地理区域设置开始。

**模板库**

![Template Library](docs/screenshots/03-template-library.png)

在生成 Draft 之前，先管理可复用的邮件模板。

**回复监控**

![Reply Monitoring](docs/screenshots/04-reply-monitoring.png)

在本地 Replies 页面中同步、筛选和分类回复。

## 正常启动（无需终端）

在 Finder 中双击：

```text
scripts/Start Outreach Agent.command
```

它会打开本地 Home 页面：`http://127.0.0.1:8787`。

开发者/高级用法等价命令：

```bash
python3 -m app web
# or after installation:
outreach-agent web
```

Home 页面仅绑定 localhost。当前邮件直接使用其真实目标 URL；正常使用不需要公共跟踪服务。

### 连接 Gmail（Google App Password）

当前版本仅支持 Gmail / Google Workspace。从
**Settings → Email Accounts** 通过一个简洁的本地流程连接发件人：

1. 为该账户开启 Google 两步验证。
2. 为此应用创建 Google App Password。
3. 输入 **Gmail address**、**Display name** 和 **Google App Password**。
4. 点击 **Connect Gmail**。

请使用 Google 生成的 App Password，而不是普通的 Google 账户
密码。粘贴时 App Password 中的空格会被接受。凭据在保存为已连接
发件人之前会先通过 Gmail 验证，并且只保存在本机的 Local Secure Storage
中。SQLite 只存储账户元数据和凭据引用，绝不存储原始密码。

该页面不会暴露 SMTP/IMAP 主机或端口。Gmail 专属连接
设置会自动选择。已连接的 Gmail 发件人可通过 **Test Connection** 测试，并可被
选作 Test Recipient 验证的发件人。Test Recipient 和 Production 的安全门禁保持不变；连接
Gmail 不会发送邮件，也不会启用 Production。

如需帮助，应用内的 **How do I get an App Password?** 面板会说明
这四个步骤，无需 OAuth 或 Google Cloud 配置。

#### 可选/未来的 Google OAuth 能力

仓库保留了桌面端 OAuth、PKCE、state 校验、loopback、
refresh 和 XOAUTH2 后端，供未来产品版本使用。当前 Gmail App Password 流程
不需要这些能力，普通 Settings UI 中也将其隐藏。OAuth 元数据在构建时是可选的：
没有 OAuth 元数据的版本仍可正常构建。如果所有者以后提供已安装的/Desktop
OAuth 客户端 JSON，构建流程可以将其打包，但不会打包用户
token、App Password、安全存储内容或 SQLite 文件。

## 地理数据

Campaign 第 1 步使用随项目提供的离线类型化地理注册表，路径为
`app/data/geography_entities.json`。Web App 在运行时不会下载地理数据，
也不会使用 AI Provider 填充选择器。

### 地理数据来源

- **主要数据集：** `amckenna41/iso3166-2` 固定源快照。
- **数据集版本：** `1.8.2`。
- **来源参考：** `https://github.com/amckenna41/iso3166-2`。
- **许可证：** MIT；在包含许可声明的前提下，允许在本 ZIP 中再分发并用于
  商业产品。
- **已验证的源文件归档 SHA-256：**
  `8a19721b1db68c53ebc9cb30ceebe0fe02c1a8afd011664f7ea8d912f0bf7d84`。
- **已验证的地理 JSON SHA-256：**
  `dd85d8e6c72aa1ddaa64e806b3e108a057e514f5fb90fac830bb6e0a64bc8125`。
- **已验证的 LICENSE SHA-256：**
  `3b5d3d72410bc9f9313676069772a17b1103578c6c49f6560748517508a9cb30`。
- **导入时间：** 记录在生成的数据集元数据和
  `app/data/sources/iso3166-2-v1.8.2/PROVENANCE.json` 中。

该包仅随附经过验证的地理 JSON、README、MIT LICENSE，以及
`app/data/sources/iso3166-2-v1.8.2/` 下生成的溯源清单。它
**不会**随包提供、安装、导入或执行上游项目中的代码。

### 覆盖范围与界面行为

在产品 `UN_M49_CN_ALIGNED` 展示策略下，公开 Country Registry
包含 **191** 个选项：

- `LEVEL1_AVAILABLE`：**190**
- `LEVEL1_NOT_APPLICABLE`：**1** — 梵蒂冈城（`VA`），作为没有实际独立公开
  Level-1 选项的城市国家
- `LEVEL1_DATA_MISSING`：**0**
- `LEVEL1_COVERAGE_PERCENT`：在适用 Level-1 选择器的国家中为 **100.0%**
  （全部公开选项中有 **99.5%** 具备已验证的 Level-1 条目）

国家标签来自已验证的细分类型，例如
**States**、**Provinces**、**Departments**、**Prefectures**、**Emirates** 或
**Territories**。如果某国的一级分类确实混合，或没有可靠的用户可见名称，
选择器会使用 **Regions**。Custom Area 仍可用于 Bay Area、Silicon Valley 和
Northern England 等非正式地区；它会被明确标记为未验证。

原始来源代码和名称并不是 UI 的事实来源。导入流程先将其
规范化为 Geography Entity Model，然后才应用展示
策略：

```text
Pinned source ZIP → validate → normalize → display policy
→ geography_entities.json → offline Web selector
```

该策略与原始源数据保持分离。台湾不会被刻意
显示为与国家同级的一级国家选项；`TW` 导入会归一化为 `CN`，并
解析为类型化的 `CN-TW` 实体（`中国台湾 / Taiwan, China`）。`HK` 和 `MO`
仍作为外部/互操作别名，通过同一中国层级解析，
而不是散落在业务代码中的例外。

### 更新流程

仅使用经过审核并固定的 ZIP。更新脚本从 ZIP 中读取数据与溯源
文本，不会执行上游代码：

```bash
python3 scripts/update_geography_data.py \
  --source-zip vendor_sources/iso3166-2_v1.8.2.zip
python3 scripts/update_geography_data.py --report
```

在替换离线数据包之前，脚本会验证源/版本/许可证
元数据、归档/数据/许可证哈希、预期源结构、唯一
细分代码和父级图。随后重新生成
`geography_entities.json`、`geography_coverage_report.json` 以及随包提供的
溯源文件。少量人工策展覆盖仅限于策略归一化和
少量低层级示例；它们不是主要的全局数据库。

## 当前工作流

产品的常规路径是：

```text
External Research
→ Upload Research Results
→ Review Leads / Geography / Qualification
→ Choose or Upload Template
→ Generate Drafts
→ Preview Samples
→ Send TEST to a verified Test Recipient
→ Review
→ Send Campaign through the Production Pilot
→ Sync and classify replies
→ Build Exclusion Lists / Follow-up
→ Analytics
```

调研被有意设计为外部进行、以上传为先。在 **Get Leads** 中，可使用
**Upload Research Results**、**Add Manually** 或 **How to Research Leads**。当前
产品不要求配置搜索 Provider、Tavily、OpenAI，也不要求
自动调研设置。

模板在 **Templates** 中管理。可复用的图片和目标
网站位于 **Advanced / Assets and Destination Websites** 下。
新模板链接会渲染为直接目标 URL。历史 Draft、
已发送消息、重定向和点击记录仍可读取以保持兼容性，但
不用于为新的 Production 就绪性声明提供依据。

## Gmail 与回复同步

当前版本仅支持 Gmail / Google Workspace。从
**Settings → Email Accounts** 使用 Google App Password 连接发件人。**Test Sending** 和
**Retry Reply Sync** 是彼此独立的能力：前者检查发送能力，而
后者执行一次有边界的新 IMAP 接收健康检查，不导入
邮件。Settings 显示权威的接收健康结果，并在 Reply Sync 需要重试时给出安全的
纯语言失败原因。

凭据保留在 Local Secure Storage 中。SQLite 存储账户元数据和
凭据引用，绝不存储原始 App Password。就绪状态重试不会更改
任何凭据。

## Production Pilot 与安全

真实的 Production Bulk Send 仍是一项核心能力，但默认处于禁用状态。
本地 Web App 保留既有的 fail-closed 保护：

- 显式启用 Production Pilot 并审批 Campaign；
- 经过审核、合格且符合条件的收件人，以及最终收件人选择；
- 发件人就绪性、抑制/排除项复查和邮件置信度门禁；
- 按收件人持久化的队列、幂等性、批次/每日/速率限制、暂停/恢复；
- 显式的 `APPROVE PRODUCTION` 和 `SEND PRODUCTION` 确认；
- 仅在服务商接受后进入 `SENT` 状态，并保留持久的本地审计历史。

Production **不**要求点击跟踪、公共跟踪服务器、
跟踪 API Key 或跟踪就绪性。新模板和快照中会保留
直接目标 URL。因此，缺失或不可用的历史跟踪数据
不会阻断当前 Production。

安装、自动化测试、CLI 参数或 Codex 都不会发送任何 Production 或 TEST
邮件。首次真实发送必须由操作者在本地 Web App 中人工审核并
发起。

## 回复与分析

Reply Sync 仅在就绪检查成功后，才会通过既有的有边界、按账户隔离的
架构导入邮件。Production 回复匹配继续使用服务商提供的 Message-ID / 回复头
和既有的 Reply Gate。类别、筛选器、Campaign/日期/搜索视图、自定义规则、排除项
预览/导出以及跟进准备保持可用。Interested 不是
全局抑制；unsubscribe 是全局抑制；invalid mailbox 会屏蔽
该邮箱地址；Not Interested 是 Campaign/跟进排除项。

当前分析仅声明权威的发送、失败、跳过、抑制、
回复、回复率、兴趣、退订、无效邮箱和跟进
指标，不声明新的点击率或独立点击量指标。
如果历史点击记录已经存在，仍可读取。

## 数据保留与保全

可恢复的用户资源遵循 UI 中显示的权威保留策略，该策略显示在
UI 中。历史 Campaign、Template、Draft、回复、抑制、审计、Email Asset、
目标网站、调研、队列、Message-ID 和跟踪记录不会
仅为了简化当前 UI 而被破坏性重写。SQLite 迁移
保持向后兼容，不会重置本地数据库。

## 旧版跟踪兼容性

仓库保留了兼容性代码，用于读取历史重定向/点击
记录并支持旧集成。它不属于常规的当前
工作流，未在当前 Settings 中配置，也不是 Production 门禁。
请勿为当前产品部署或配置公共跟踪服务。

## 验证与打包

自动化测试是封闭的：它们使用 Fake Provider 和内存
凭据。它们不会打开 SMTP、IMAP、飞书、OpenAI、Tavily、公共网络
调研或真实客户邮件连接。

```bash
python3 -m py_compile app/*.py app/integrations/*.py tests/*.py scripts/*.py
python3 -m unittest discover -s tests -q
git diff --check
python3 scripts/build_distribution.py
```

`dist/outreach-agent.zip` 是干净且不含密钥的分发包。构建
会排除 `.env` 变体、SQLite 数据库、本地凭据引用、
客户数据、运行时 token、缓存以及嵌套的 `dist` 输出。
