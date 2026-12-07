# MoviePilot 插件开发约定

开发或维护插件时，必须先阅读 `docs/Plugin_Development.md`，并以该 V3 指南及当前
MoviePilot 宿主代码和测试为准；V2 兼容实现以 V2 宿主 SDK 与官方仓库既有实现为准。

## 目录与索引

- V2 兼容插件同时维护两份布局，源码必须完全一致（tests/v1 内有校验用例）：
  - `plugins.v2/<id_lower>/` + `package.v2.json` 条目（版本化索引，V2.15.6 优先读取）
  - `plugins/<id_lower>/` + `package.json` 条目，声明 `"v2": true`；有 V3 副本时
    再声明 `"v3": false`（经典回退索引，兼容旧 V2 宿主）
- V3 专用插件放在 `plugins.v3/<id_lower>/`，索引写入 `package.v3.json`。
- 插件类名、目录名和索引 ID 必须保持对应，例如 `MoviePilotAppPush` 对应 `moviepilotapppush/`。
- 插件版本、对应索引版本和 `history` 顶部版本必须一致；同一插件同时有 V2/V3 时，
  V3 主版本为 V2 主版本 + 1。

## 代码约定

- V3 新代码优先使用 `app.sdk` 稳定入口，不新增 `app.core`、`app.helper`、`app.utils`
  等旧路径依赖；V2 兼容实现按其宿主 SDK 使用 `app.core.event`、`app.log`、
  `app.utils.http` 等入口。
- 配置、插件数据和资源必须使用基类接口或插件数据目录，不写入源码目录。
- 初始化必须可重复，停用和重载必须释放后台资源。

## 测试与提交

- 经典 `plugins/` 实现的测试放 `tests/v1/<id_lower>/`，V3 实现放
  `tests/v3/<id_lower>/`，测试导入必须走生产命名空间 `app.plugins.<plugin_id>`。
- 提交前运行该插件的对应代测试与版本门禁（`package.json`、`package.v2.json`、
  `package.v3.json` 一并校验）。

## 配置页排版约定

- 渠道、类型等互斥字段必须切换后即时显示对应项：Web 配置页用组件 props 的 `v-show` 表达式
  （如 `"v-show": "channel === 'huawei'"`）；App 端自定义渲染器必须按当前选择条件渲染字段，
  不允许所有渠道字段同时堆在同一版面。
- 文件上传字段使用 `VFileInput` 搭配 `onUpdate:modelValue` 表达式，把文件内容读入文本字段；
  表单 model 中不得保存 File 对象，避免配置序列化失败；App 端不支持文件上传时至少提供粘贴输入。

- 推送 extras 字段固定为：`page`（固定 system-message）、`title`、`text`（≤300 字）、
  `msgtype`（NotificationType 名称）、`channel`、`source`、`userid`、`ts`（秒）；`type` 为
  兼容旧版别名，值与 `msgtype` 一致。这些字段统一放在华为
  `payload.notification.clickAction.data` 里——现在只有官方推送一条链路，不再有第二套载体。

## 固定契约（不可随意变更）

- 插件 ID 固定为 `MoviePilotAppPush`，目录保持 `moviepilotapppush`，V2/V3 双布局。
- 测试接口固定为 `GET /api/v1/plugin/MoviePilotAppPush/run`；参数 `title`/`text`
  可选（覆盖配置里的测试内容）；响应固定为 `{code, msg}`，成功时 `code` 为 0。
  旧的 `apikey` 参数仍被接受但**不再校验**（接口本身要求登录态）。
- 设备绑定接口固定为 `POST /device/bind`、`POST /device/unbind`、`POST /device/notify`、
  `GET /device/list`、`GET /device/remove?device_id=`，均声明 `auth: "bear"`，路径前缀
  `/api/v1/plugin/MoviePilotAppPush`；绑定用户身份取自宿主令牌，不读请求体里的用户字段。
- 插件数据键固定为 `install_identity`（install_id / install_secret）与 `bound_devices`
  （device_id / push_token / name / user_id / user_name / notify_enabled / status 等）。
- 历史消息回执：插件用 `POST <内置中转地址>/v1/messages/status/` 批量查送达状态，
  Header 与推送一致（`Authorization: Bearer <install_secret>` + `X-Install-Id`），
  请求体 `{install_id, ids: [...]}`（≤50 个），响应 `{code, items: {"<msg_id>": {status, label, level, ...}}}`。
  网关按 `install_id` 过滤，**只能查到自己发的消息**，别人的 msg_id 一律不返回；插件不得在页面/日志里
  输出 install_secret。插件侧缓存键为 `push_receipts`（msg_id → status/label/at，只留最近 60 条）。
- 配置字段固定为 `enabled`、`channel`、`apikey`、`token`、`appkey`、`mastersecret`、`appid`、
  `project_id`、`service_account_json`、`huawei_category`、`msgtypes`、`testtitle`、`testtext`、`onlyonce`。
- 配置页只渲染四项：`enabled`、`msgtypes`、`testtitle`、`testtext`。Push Key 已移除（从未生效）；
  渠道与凭据字段保留在存储中以兼容旧配置，但不得再出现在表单里。推送统一走内置中转，
  **更新日志、README、设置页文案一律不得出现中转域名**。
- 界面与历史消息里的渠道名统一写「官方推送」（`channel=huawei` 的历史记录写「华为」），
  不得再出现「极光」字样——极光渠道早已移除，显示出来只会误导用户。
- **`channel` 一律忽略**：`init_plugin` 里固定为 `gateway`，不得再按配置值分流到 jpush/huawei。
  历史直连代码可保留为死方法（测试直接调用），但主流程不得进入；否则老站点会继续拿本地
  服务账号直连华为，出现 `80200001` 认证错误。
- 任何影响以上 ID、接口路径/参数/响应或配置字段的变更，必须先同步通知 App 侧（mp-v2），
  并在本文件与插件 README 中同步更新契约说明。
