# 项目文件说明

## 必要文件（运行 / 开发所需）

| 文件 | 用途 | 来源 |
|---|---|---|
| `main.py` | 程序主入口，全部逻辑 | 项目源码 |
| `main.spec` | PyInstaller 打包配置（直接打包不需此文件） | 项目源码 |
| `requirements.txt` | Python 依赖列表 | 项目源码 |
| `.env.example` | `.env` 模板，供参考 | 项目源码 |
| `.env` | App ID、App Secret、默认清单 GUID | **自建**，不上传 GitHub |
| `external_users.json` | 外部人员 ID → 姓名映射 | **自建**，按需填写 |
| `LICENSE` | MIT 协议文本 | 项目源码 |

**运行只需要**：`main.exe`（或 `main.py`） + `.env` + `external_users.json`（可选）

## 生成文件（自动创建，可删除）

### `output/` — 导出结果（人看）

| 文件 | 说明 |
|---|---|
| `{清单}_{分组}_{时间戳}.xlsx` | 导出表格，每次运行生成一个 |
| `{清单}_{分组}_{时间戳}.txt` | 对应操作日志，记录本次导出摘要 |
| `~$*.xlsx` | Excel 临时锁定文件，关闭 Excel 后可删除 |

### `output/.state/` — 内部状态（机器读）

| 文件 | 说明 |
|---|---|
| `.token_cache` | OAuth 登录凭证，删掉下次需重新浏览器登录 |
| `.manifest_{清单GUID}` | 增量导出记录，删掉则增量模式检测不到历史任务 |
| `.progress_{清单GUID}_{分组GUID}` | 断点续传进度，删掉则下次无法续传 |
| `lark.log` | SDK 底层请求日志，仅排查 API 问题时有用 |

**安全删除**：整个 `output/` 删掉不影响程序运行，只是丢失导出记录和登录凭证。

## 开发相关（不上传到用户包）

| 文件 / 目录 | 说明 | 是否可删 |
|---|---|---|
| `.venv/` | Python 虚拟环境 | 可重建 |
| `build/` | PyInstaller 构建中间文件 | 可删 |
| `dist/` | PyInstaller 打包输出（含 main.exe） | 可删 |
| `__pycache__/` | Python 字节码缓存 | 可删 |
| `.git/` | 本地 Git 仓库 | 勿删 |
| `.github/` | GitHub Actions CI 配置 | 仅仓库需要 |
| `.claude/` | Claude Code 会话记录 | 可删 |
| `.gitignore` | Git 忽略规则 | 仅仓库需要 |

## 快速清理

```bash
# 只删输出结果和状态（保留程序运行能力）
rm -rf output/

# 删掉构建产物和缓存（开发环境）
rm -rf build dist __pycache__ .venv

# 完全重置（只留源码，适合打包发布前）
rm -rf output/ build/ dist/ __pycache__/ .venv/ .claude/
```
