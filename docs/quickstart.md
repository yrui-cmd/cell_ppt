# 安装与使用

[返回首页看 PPT 成品](../README.md)

## 1. 安装到 Codex

准备好 Git 和 Python 3.11 或更高版本。在 Windows PowerShell 或 macOS 终端运行以下命令。macOS 上如果使用 `python3`，请把下文的 `python` 换成 `python3`。

```bash
git clone https://github.com/yrui-cmd/cell_ppt.git "$HOME/.agents/skills/cell_ppt"
cd "$HOME/.agents/skills/cell_ppt"
python -m pip install -r requirements.txt
```

在 Codex 里输入 `$cell_ppt` 选择技能。如果暂时找不到，重启 Codex 后再试。已经用 Git 安装过的用户，在原安装目录执行 `git pull --ff-only`，再更新依赖即可。

## 2. 准备一场汇报

准备好 **PPT 客户端 API 密钥**。在技能目录运行以下命令。密钥在本机终端隐藏输入，请勿发到聊天或 GitHub。

```bash
python -X utf8 scripts/ppt_credentials.py setup
python -X utf8 scripts/ppt_credentials.py check
```

把论文、补充材料和指定模板放进同一个工作目录，或者直接上传到 Codex。下面是一条可以改来用的请求。

```text
使用 $cell_ppt，帮我准备下周组会，讲 10 分钟，共 13 页。
听众是同方向的研一同学，知道研究背景，没读过这篇论文。
用我提供的学院模板，重点讲第二个实验为什么改变了作者的判断。
先让我看逐页讲稿。提交前列出每一页的标题和要展示的图，等我确认。
```

## 从材料到上台

| 步骤 | 你会看到什么 |
| --- | --- |
| 01　[明确要求](../references/01-requirements.md) | 谁来听、听众了解多少、讲多久、用几页。你可以直接改其中一项。 |
| 02　[整理材料](../references/02-organize.md) | 可以提供 PDF、Word、旧 PPT、图片、数据表或本地路径。有指定模板时，按封面、目录、正文、致谢等用途整理版式。 |
| 03　[写逐页讲稿](../references/03-speech.md) | 先读一遍 `完整演讲稿.txt`。从开场、指图、换页到收尾，都按上台说话的方式写。 |
| 04　[逐页配图](../references/04-evidence.md) | 先按讲稿找图，再逐张检查放在哪一页最合适。能拆开的多面板图分开用，同一张图只用一次。 |
| 05　[打包和确认](../references/05-zip.md) | 按总页数打包，例如 13 页生成 `13.zip`。提交前列出每一页的内容，等你确认。 |
| 06　[查看进度和收件](../references/zip-return.md) | 打开进度页查看服务器状态。完成后在原对话说「查看成品」，领取 `汇报.pptx`、`演讲稿.docx` 和 `成品.zip`。 |

默认共 **13 页**，封面 1 页、目录 1 页、正文 10 页（含结论）、致谢 1 页。如果你说「总共 10 页」，正文就排 7 页。可以单独要求只做其中一步。

想在提交前细看图表，可以说「先给我看逐页材料 PDF」。它和 PPT 一页对一页，上面是口播，下面是对应的图表。正式讲稿单独放在 Word 里，PPT 备注区留空。

## 材料和隐私

- **哪些文件会发出去？** 提交给小描的压缩包可能包含讲稿、图表、原始材料和指定模板。请先确认有权上传，未公开研究和含个人信息的材料请先脱敏。使用 Codex 或其他模型处理文件时，也请留意对应服务的数据政策。
- **材料太大怎么办？** 提交包必须小于 10 MB。超限时会按[打包规则](../references/05-zip.md)精简包里的副本，保留入选图表、数据出处和指定模板。本地原件不动。
- **密钥存在哪里？** Windows 用当前账户的 DPAPI 加密保存，macOS 使用钥匙串。完整提交流程支持这两个系统。详见[凭据配置](../references/credentials.md)。
- **上传中断怎么办？** 回到原对话说「查看原订单进度」。先核对原订单，避免重复提交。关闭进度页不会取消订单。详见[提交和恢复](../references/zip-submit.md)。


## 遇到问题

在抖音搜索 **`cell_skills`** 联系我，主页有群答疑。截图前请遮住密钥、订单信息和未公开的研究内容。
