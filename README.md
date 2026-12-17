# media_resolver

QQ 机器人用的链接解析器：识别群聊/私聊里的视频、图文、直播链接，下载媒体并渲染成卡片发送。运行在 NoneBot2 + OneBot V11 上。

基于 [astrbot_plugin_media_parser_yaya](https://github.com/xiaoxi2760/astrbot_plugin_media_parser_yaya)（娅娅视频解析 v7.0.1，作者 xiaoxi2760），原插件为 AstrBot 插件，这里通过兼容层改在 NoneBot2 下运行，并做了下列改动。

## 支持的平台

B站（视频、图文、直播间）、抖音（视频、图文、直播间）、快手、微博、小红书、闲鱼、今日头条/西瓜、小黑盒、X/Twitter、TikTok、Pixiv（插画、漫画、动图、小说）、知乎（回答、专栏、想法、视频、问题；需登录 Cookie）。

## 目录

```
__init__.py                  NoneBot2 插件入口（on_message，后台任务处理）
astrbot_shim.py              兼容层：模拟原插件用到的 AstrBot 接口（消息组件、事件、Context、logger、数据目录）
registry.py                  解析登记表（见“本地改动”）
media-resolver/              原插件代码（含本地改动）
```

`media-resolver` 目录名含连字符，入口用 `importlib.import_module(".media-resolver.main", __name__)` 加载；插件内部全是相对导入。插件注册名仍为 `astrbot_plugin_media_parser`（决定数据目录 `plugin_data/astrbot_plugin_media_parser/`），改名时不要动它，否则缓存、解析记录和 B站登录凭证会换目录。

## 部署

1. 放到 NoneBot 项目的插件目录，例如 `plugins/media_parser/`。
2. 依赖：`nonebot2`、`nonebot-adapter-onebot`、以及 `media-resolver/requirements.txt`（aiohttp、cryptography、qrcode、pillow）；系统需要 `ffmpeg`。
3. NoneBot `.env` 中配置：
   - `MEDIA_PARSER_CONFIG`：解析配置 JSON 路径（键名与原插件 `_conf_schema.json` 一致，含各平台 Cookie，**不要提交到仓库**）。
   - `MEDIA_PARSER_DATA_DIR`：缓存目录。媒体以 `file://` 本地路径发给 OneBot 实现，该目录必须对 OneBot 端同路径可见（容器部署时需同路径挂载）。
   - `API_TIMEOUT` 建议调大（如 300），大文件发送耗时较长。
4. 改配置后重启 NoneBot。

## 本地改动（相对原插件 v7.0.1）

代码中以 `[local patch]` 标注。

- **B 站分 P**。BV、AV 链接保留分 P 参数，同一视频的不同分 P 按消息顺序分别解析。重复的同一分 P 只解析一次。邻近其他链接的独立 BV、AV 号也能识别。
- **并发与退出清理**。每次渲染使用独立的卡片和直播截图文件。取消时等待绘图线程、截帧进程和发送任务结束，清理已完成的分项下载。NoneBot 停止时先停止接收新任务，再关闭下载器。
- **卡片素材**。头像、封面等图片复用媒体下载器的地址和跳转校验，并限制下载字节数与图片像素数。长图按目标尺寸直接裁切。
- **渲染与连接复用**。每个插件实例同时最多渲染两张卡片，普通卡片和直播卡片共享名额。素材下载按代理和请求头隔离连接，每个会话独占使用，归还时清空 Cookie，最多保留六个空闲会话，插件卸载时关闭。图片分块写入临时文件，保留字节、像素和格式校验，取消时等待后台写入结束再清理。
- **多链接转发回退**。卡片被拒收后，按原有字段显示设置重新构造文字，保留长文的全部分段和直播间信息。
- **抖音**：详情接口改用开放平台路径 + 浏览器指纹（修复“无法获取视频信息”）。
- **小红书**：登录 Cookie 配置与失效回退；页面改版适配（`__INITIAL_STATE__` 中的 Map/Set、`user/profile` 链接、`EF4~EF7` 视频流选 H.264）；图集去水印地址；视频短边限制 720；分享的用户主页（非作品）静默跳过，不再报解析失败。
- **X/Twitter**：修复 `avatar_url` 未定义。
- **B站**：`bili2233.cn` 短链；mp4 下载带上 `backup_url` 备用地址，PCDN 边缘节点（非 443 端口、mcdn/mountaintoys 等）排最后，主地址中途断开时自动换下一个；**直播间卡片**（WBI 签名 `getInfoByRoom`，失败回退免签名接口）。
- **抖音直播间卡片**：`webcast.amemv.com`、`live.douyin.com`、`douyin.com/live` 链接，flv 流截取实时画面。
- **Pixiv**：Cookie 失效（401/403）自动改免登录；动图 ugoira 下载帧包后用 ffmpeg 合成 mp4（`ugoira:` 伪链接，`core/downloader/handler/ugoira.py`）；小说链接；简介、统计、发布时间；R-18/R-18G 只发基础文字（不发卡片和图片）。
- **发送**：合并转发节点使用发链接者的昵称/头像；不透明 WebP 转 JPG；卡片最多等 3 秒回执后先发媒体；`retcode=1200` 超时视为已送达；QQ 不给回执（内容被拦截）时提示“图片未通过QQ审核”。
- **卡片样式**：鲸鱼蓝品牌色、淡蓝渐变背景、统计项改线性图标、页脚署名头像（`core/rika_render/assets/whale-avatar.png`）。
- **信息流卡片版式**：作者名下方放发布时间、平台徽章靠右，超长昵称截断；`#话题` / `@提及` 用品牌色标出；空行压成段落间隔；视频时长改为封面右下角角标；统计项改为无底色的一行（播放量排最前，放不下时拆成对齐的多行）；封面加投影与细描边；往年内容显示年份；页脚链接去掉查询参数。
- **直播卡片**：封面与实时画面各带角标，取代图片下方的说明文字。
- **纯文字内容**：没有图片和视频的帖子（如 B站文字动态、小红书文字笔记、X 纯文字推文），发完卡片后把完整文字（标题、作者、时间、原始链接、正文）以合并转发（聊天记录）发出，不再提示“没有可发送的内容”。
- **视频超过大小上限**：卡片后、文字说明里、部分跳过原因里统一只提示“视频超过管理员设定的解析上限”。
- **知乎**（`core/parser/platform/zhihu.py`，新增平台）：回答、专栏文章、想法、视频、问题；正文内嵌视频走 `lens.zhihu.com` 取地址，图片取原图并去重（每条最多 20 张图、5 个视频），公式转 TeX 文字。知乎对机房 IP 不登录就要求登录，需在配置里给 `zhihu.cookie_file`（文件里放整段登录 Cookie，每次解析重新读取）或 `zhihu.cookie`。卡片平台名“知乎”，配色 `#1772F6`。知乎内容一律先发卡片，再把全文、图片、视频合在一条聊天记录里发出（超过大视频阈值的视频仍单独发）。
- **一条消息多个链接**：有 2 个及以上可解析链接时，不再逐个发卡片和媒体，全部按链接在消息里的顺序放进一条聊天记录（每个链接：卡片 → 文字 → 图片/视频，直播间只放卡片）。超过大视频阈值的视频在聊天记录里换成“视频较大，请打开原始链接观看”；QQ 拒收时去掉图片和视频重发一次；上传超时不重发，缓存延后清理。规范化后的链接（如裸 BV 号）按其 ID 在原文的位置排序。只有一个链接时行为不变。
- **Range 分片重试**（`core/downloader/handler/base.py`）：并发 Range 下载有分片失败（PCDN/MCDN 节点高并发时常中途断开）时，只重下失败的分片，最多再试 2 轮、并发降到 4，仍失败才整段放弃并降级为普通下载。
- **卡片临时图清理**（`core/rika_render/`）：渲染卡片时下载的头像、封面临时图（`rika_*.jpg`）在渲染结束后删除（原版一直留在缓存目录里）；还在下载的直接取消。
- **QQ 审核拦截只记一行**：发送因“无回执”（QQ 静默拦截）失败时，提示“图片未通过QQ审核”后只记一条 WARNING，不再打两遍 ERROR 堆栈。
- **解析登记表**（`registry.py`）：每次解析把结果和媒体文件登记到本地目录（默认 `/opt/qqbot/media-registry`，环境变量 `MEDIA_REGISTRY_DIR` 可改），并记录机器人发出的消息 id，供聊天 AI 按需查看；文字保留 24 小时，媒体保留 1 小时，失败只记日志、不影响解析。
- 卡片水印为“小鲸鱼解析”，聊天记录的回退昵称为“鲸鱼娘”。

## 离线回归

安装 `media-resolver/requirements.txt` 中的依赖后，在仓库根目录执行 `python -B -m unittest discover -s media-resolver/tests -v`。用例使用合成数据和临时目录，模拟 OneBot 回执、HTTP 响应及直播截帧进程，不需要账号或线上配置。

## 许可

原插件以 **AGPL-3.0** 发布，本仓库沿用（见 `LICENSE`、`media-resolver/LICENSE`）；其中部分组件另有许可，见 `media-resolver/LICENSES/`。卡片渲染器移植自 astrbot_plugin_rika_share（MIT）。
