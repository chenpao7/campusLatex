# Campus LaTeX：无 Docker 的论文协作环境

Campus LaTeX 是面向小型、互信论文团队的自托管安装包。它在专用 Ubuntu 服务器上直接运行 Overleaf CEP、MongoDB、Redis 和 Nginx，并安装 XeLaTeX 与中文字体。**不需要 Docker 或 Compose 运行时；联网安装仍会下载 Docker Hub 上的发行镜像层。**

> 适用于预览和小范围试用。已报告完成 13 个依赖归档的校验和隔离解包，并在已有实例验证了双人编辑、PDF 预览、中文编译、匿名访问限制和源码恢复；尚未在另一台全新服务器验证完整安装。这里另外检查了交付 ZIP 的完整性，未执行安装。

## 论文编辑 Agent：`campus-latex-editor`

`campus-latex-editor/` 是面向已部署 Campus LaTeX 的论文编辑 skill，通过操作者已有的 SSH 访问已有项目，不只修复编译错误，也可做英文润色、内容改写、术语统一和参考文献/格式整理。

安全机制：
- 首次修改前调用 Overleaf 官方导出脚本生成项目基线快照（复用原 `backup` 机制，单项目 ZIP + 本地 `dpkg` 包清单）；
- 在本地 Git 工作区编辑；启动时询问并配置自动提交间隔（默认 10 分钟，`0` 为仅手动），也支持每个里程碑手动 `commit`；
- 修改经 `stage` → 远程隔离 `compile` 验证 → `apply` 增量同步回 Overleaf 项目 → 重新导出线上项目复编确认；
- `apply` 会先获取服务端项目级 Agent lease（禁止两个 Agent 同时写；TTL 自动过期），再拉取线上最新 manifest，只提交 Agent 自己修改过的文件，并对每个文件做冲突校验；若协作者改过同一文件、重名或删除了 Agent 要改的文件，整个 `apply` 在写入前中止并列出冲突；`rollback` 同样只回滚 Agent 自己的路径，默认保留协作者新增文件；
- `rollback --to <commit|baseline>` 一键恢复源码并重新验证，远端原始备份 ZIP 保留为独立兜底；
- 支持容器更换与 SSH 端口动态变化：每次使用操作者提供的最新端口连接，本地 Git 工作区按项目 ID 保存，端口变化不丢失历史；
- 教师账号仅可访问服务器 `/workspace/tex/` 工作目录，其他 `/workspace` 目录仅 root/服务账号可访问。

把 `campus-latex-editor-skill.zip` 发给对方，解压后让 Agent 读取 `campus-latex-editor/SKILL.md`；详细说明见 `campus-latex-editor/references/workflow.md`。连接命令通过 `--ssh` 或 `CAMPUS_LATEX_EDITOR_SSH` 提供，不把密码、私钥或激活链接写入仓库。

## 交给 Agent：先选角色

Skill 第一步固定问「你这次是老师，还是学生？」等对方明确选择后，才进入对应流程；不会根据链接或提示自行猜身份。

把 **`campus-latex-skill.zip`** 发给对方。解压后请对方的 Agent 读取 `campus-latex/SKILL.md`，或在支持 Agent Skills 的工具里导入整个 `campus-latex/` 目录。安装包在 Skill 内，不用另找文件。

- **老师｜打开学生已有项目**：只读 [老师接入指南](campus-latex/references/teacher.md)，用学生邀请的独立账号看论文，不需要部署或 sudo。默认部署需要 SSH 转发；如果只是看一眼，学生也可以直接发 PDF。
- **学生｜自己搭建并分享**：读 [学生搭建指南](campus-latex/references/student.md)，在获授权的服务器预检、安装、建项目，再邀请老师的账号。

给老师的 Agent：`请按老师流程打开学生已经分享给我的项目，只查看，不安装服务、不改论文。`

给学生的 Agent：`请按学生流程预检我指定的服务器，经我确认再安装，随后教我创建项目和给老师只读权限。`

## 手动安装

前提：新的专用 Ubuntu 22.04 x86_64 服务器、AVX、Python 3、APT 和管理员权限。建议至少 10 GiB 内存、20 GiB 可用磁盘；确认数据目录位于持久存储。不要在已有 Overleaf 或承载其他服务的机器上试装。本安装器不用于升级。

从 `campus-latex/assets/Campus-LaTeX-Installer.zip` 解压出 `install-overleaf.py` 和 `INSTALL.md`，把它们放到服务器上。在该目录执行：

```bash
python3 install-overleaf.py check
sudo /usr/bin/python3 install-overleaf.py install
```

默认数据目录优先为 `/workspace/cep-paper`，否则是 `/srv/cep-paper`。如果默认位置不持久，用 `--data /mnt/persistent/cep-paper`，并给 `check` 和 `install` 传入同一个路径；该绝对路径必须尚不存在、无空格、不是软链接。脚本会新增系统依赖、服务账号、应用目录与链接；安装前请先阅读随包的 `INSTALL.md` 和脚本。

**服务器不能访问 Docker Hub？** 在有 Python 3 和 curl 的联网电脑先运行 `python3 install-overleaf.py fetch --cache cep-cache`，把脚本和缓存传到服务器。用 `python3 install-overleaf.py verify --cache ./cep-cache` 验证，再在获准后执行 `sudo /usr/bin/python3 install-overleaf.py install --cache ./cep-cache`。**目标机仍需可用的 Ubuntu APT 源，不是完全离线安装。**

## 连接、激活和协作

在每位协作者自己的电脑上运行：

```bash
ssh -NT -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:18445:127.0.0.1:18443 -p PORT USER@HOST
```

替换 `PORT`、`USER` 和 `HOST`。首次连接核对服务器 SSH 主机指纹；使用有转发权限的普通 SSH 账号，不共享 root 或 SSH 私钥。保持连接打开，然后使用各自的一次性激活链接设置密码。激活链接由自己的服务器生成，每人只收自己的链接。登录页为本机 [127.0.0.1:18445/login](http://127.0.0.1:18445/login)，不是其他人可直接访问的公网地址。

登录后创建项目，通过 **Share** 邀请另一个账号。中文论文可在项目设置中选择 XeLaTeX。默认禁止公开注册。

## 验收与维护

- 新安装先用临时项目验证两个账号可同时编辑、PDF 可生成、中文编译正常、未登录无法访问项目，并手动导出一个备份。不用真实论文做首轮测试。
- 脚本没有配置开机自启。重启且原安装目录和数据目录仍在时，管理员执行 `sudo /usr/bin/python3 install-overleaf.py start`。
- 运行期间约每 24 小时导出论文源码；也可运行 `sudo /usr/bin/python3 install-overleaf.py backup`。备份在持久数据目录的 `backups/`；源码导出不是全量数据库备份，不包含历史、账号或批注。另存一份并定期试恢复。
- 报错时看 `/opt/latexsvc/logs`，分享诊断前先去掉激活地址、令牌和机器地址。不要为重试随意删除数据目录或覆盖现有实例。

## 安全和上游

编译未单独沙箱化。仅在专用服务器上为互信用户编译可信项目，不要把它作为公网注册服务，也不要用它处理不可信 LaTeX 文件。[Overleaf 对可信用户与编译隔离的说明](https://docs.overleaf.com/on-premises/welcome/server-pro-vs.-community-edition)

安装器固定使用 [Overleaf CEP 6.3.4-ext-v5.2](https://github.com/yu-i-i/overleaf-cep/tree/v6.3.4-ext-v5.2)、Node.js 24.18.1 和 MongoDB 8.0.40。安装包包含可审阅的 Python 源码和说明，不打包上游二进制。上游许可见各项目；本安装器和本说明未附单独的新许可声明，对外作为开源项目发布前应明确发布许可。
