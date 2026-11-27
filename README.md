# Confluence 知识库文章发布工具

把审核过的 Markdown 文章发布到自建 Confluence。可以先离线预览，再核对目标空间、父页面和同名文章。发布后，工具会回读页面，确认内容与预览一致。如果请求发出后断线，可以查询原请求的结果，避免重复创建页面。

工具适用于 macOS 和 Linux，需要 Python 3.10 或更高版本，面向[自建 Confluence 7.13 REST API](https://docs.atlassian.com/ConfluenceServer/rest/7.13.0/)。此独立版本已通过本地模拟服务验证。Confluence Cloud 使用另一套接口，目前不支持。

## 安装与离线预览

```sh
git clone https://github.com/Serendipity-Y/confluence-kb-publisher.git
cd confluence-kb-publisher
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .

confluence-kb-publisher prepare examples/article.md \
  --space DEMO --parent 12345 --output work/draft
```

用浏览器打开 `work/draft/preview.html` 检查排版。示例使用虚构内容，可以离线运行。文章应有且只有一个一级标题，作为 Confluence 页面标题。正文中的 `{{publish_date}}` 会替换为本地日期；代码和链接地址里的日期占位符会原样保留。

如果原稿是 Word 文档，先提取成 Markdown，再人工核对：

```sh
confluence-kb-publisher extract article.docx --output article.md
```

提取支持常见段落、标题、列表、链接和简单表格。复杂对象和图片可能需要手动转换。Markdown 支持表格、围栏代码块和链接，代码示例按文本发布。

## 检查目标、发布与回读

设置 `CONFLUENCE_URL` 为站点的 HTTPS 地址。若 Confluence 部署在子路径下，地址中也要包含该路径。认证可以使用个人访问令牌 `CONFLUENCE_TOKEN`，也可以同时设置 `CONFLUENCE_USERNAME` 和 `CONFLUENCE_PASSWORD` 使用基本认证。通过本机环境变量或密钥管理工具提供凭据。

```sh
export CONFLUENCE_URL=https://confluence.example.org/wiki

# 将 DOCS 和 12345 换成实际空间键和已有父页面 ID
confluence-kb-publisher prepare examples/article.md \
  --space DOCS --parent 12345 --output work/reviewed
confluence-kb-publisher check work/reviewed
```

`check` 读取目标位置并列出同名页面。确认预览和目标无误后，执行下面的命令创建页面：

```sh
confluence-kb-publisher publish work/reviewed
```

`publish` 会再次检查目标，只发出一次创建请求。收到响应后，先记录页面 ID，再回读标题、位置、正文、各级标题、列表结构、表格、代码和链接。验证成功后的回执包含页面地址。

## 断线或回读失败后怎么办

如果已经发送创建请求，但没有收到明确结果，或者保存后的回读失败，请保留原预览目录并执行：

```sh
confluence-kb-publisher reconcile work/reviewed
```

即使已经跨天，也要用原目录核对先前的请求。只有准备**首次发布**且预览日期已经过期时，才在新目录重新生成预览。

提交日志保存在 `$XDG_STATE_HOME/confluence-kb-publisher`，未设置该变量时使用 `~/.local/state/confluence-kb-publisher`。重试时保留日志。结果未明的请求会阻止再次提交，直到原页面得到验证，或与站点管理员核实结果。本地日志只覆盖本机的重复操作，多台机器同时发布需另行协调。

## 测试与许可证

安装后运行 `python -m unittest discover -s tests -v`。测试使用虚构数据，在本机启动回环 HTTP 服务。项目采用 [MIT 许可证](LICENSE)。
