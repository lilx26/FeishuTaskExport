# 飞书应用所需权限

运行本程序前，请在飞书开放平台为应用开通以下权限（均为**用户身份**权限）。

## 权限清单

| 权限 scope | 用途 | 对应 API |
|---|---|---|
| `task:tasklist:read` | 查看任务清单 | `GET /open-apis/task/v2/tasklists/:tasklist_guid/tasks` |
| `task:task:read` | 查看任务详情 | `GET /open-apis/task/v2/tasks/:task_guid` |
| `task:section:read` | 查看自定义分组名称 | `GET /open-apis/task/v2/sections/:section_guid` |
| `task:custom_field:read` | 查看自定义字段值 | 任务详情的 custom_fields 字段 |
| `task:comment:read` | 查看任务评论 | `GET /open-apis/task/v2/comments` |
| `task:attachment:read` | 查看任务附件 | `GET /open-apis/task/v2/attachments` |
| `contact:contact.base:readonly` | 获取用户姓名（创建人/负责人/自定义人员字段） | `GET /open-apis/contact/v3/users/:user_id` |
| `drive:drive:readonly`（可选） | 解析文件下载链接（附件、描述中图片） | `POST /open-apis/drive/v1/medias/batch_get_tmp_download_url` |

> **来源**：以上 scope 均从 [飞书开放平台官方文档](https://open.feishu.cn/document/task-v2/) 和实际应用权限管理页面交叉验证得出。

## 可选（缺失不影响程序运行，对应列为空或显示 ID）

| 缺失权限 | 影响 |
|---|---|
| `task:comment:read` | "评论"列为空 |
| `task:attachment:read` | "附件"列为空 |
| `contact:contact.base:readonly` | "创建人"/"负责人"/自定义人员字段显示用户 ID（ou_xxx）；可通过 `external_users.json` 手动映射 |
| `drive:drive:readonly` | 附件链接为空，描述/评论中的图片 token 无法解析为下载链接 |

## 外部联系人

`contact:contact.base:readonly` 只能查询**当前租户内**的用户。如果任务中包含不在公司通讯录中的外部联系人，Contact API 无法获取其姓名。解决方案：

1. **推荐**：在 `main.exe` 同级目录创建 `external_users.json` 手动映射 ID → 姓名
2. 由管理员在飞书管理后台将外部人员加入通讯录

## OIDC 配置

1. 飞书开放平台 → 安全设置 → 重定向 URL 添加：`https://open.feishu.cn/app/{你的 APP_ID}/safe`
2. 确保应用已发布（开发测试阶段需添加测试人员）

## 鉴权说明

程序使用 `user_access_token` 调用 API，权限范围与授权用户一致。用户必须对目标任务清单中的任务具有访问权限（如：经办人、关注人或创建人）。

## 开通步骤

1. 打开 [飞书开放平台](https://open.feishu.cn/app/)
2. 进入你的应用 → **权限管理**
3. 搜索以上 scope，点击开通
4. 发布新版本生效
