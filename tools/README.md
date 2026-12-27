# 私聊链接转存 sidecar

`SetupLinkBot.command` 在本机隐藏输入 BotFather Token、本人数字 ID 和 botnick 面板密码。配置写入 `tools/.linkbot.env`，权限为 600，已被 git 忽略。

`StartLinkBot.command` 启动长轮询。Bot 只接受本人私聊，收到链接后调用本机 `tgdl-server` 的 `/api/download/url`。单条消息使用 `/api/forward-queue`，相册使用 `/api/forward-queue/group` 以一次 Telegram 请求保持分组，目标固定为 `-1002131289388`。botnick 负责个人账号会话、下载和回退上传。

Go URL 受理层会在链接消息带有 `grouped_id` 时，仅读取链接消息前后有限范围内的同组媒体，并返回 `groupedCount`。sidecar 会记录提交前的下载记录 ID，等待本次请求产生的全部成员后调用批量接口，避免混入旧记录或重复发送。单条消息仍只处理链接指向的消息。

相册读取范围受限于同一 `grouped_id`，不会扫描整个频道。受保护、读取不完整或转发状态不确定时，Bot 会报告失败或超时并停止自动重试。

收到链接后，Bot 会发送一条进度消息并编辑它。下载阶段显示已完成数量，上传阶段显示当前文件、速度、已上传大小、总大小和百分比。相册批量转存会显示“已保持相册分组”。网络抖动不会让长轮询进程退出，失败或超时会保留最终状态。进度消息编辑遇到网络异常时不会永久锁死：保持同一条消息 ID，按上限 30 秒的指数退避重试，最终结果会强制尝试更新；只有替换消息发送结果未知时才停止自动发送，以避免重复消息。已完成链接会持久化防重，重启后不会重复投递。

`python3 tools/preflight_first_setup.py` 只检查可执行文件、权限和本地端口，不读取密钥；其中会按 `FFMPEG_PATH`/`CWEBP_PATH` 或 PATH 检测 ffmpeg 的 libwebp 与独立 `cwebp`。若两者都缺失，仅输出不阻断部署的非敏感 warning，说明视频缩略图和 seekbar 精灵将自动降级为 JPEG，并给出可选安装命令（macOS：`brew install webp`；Debian/Ubuntu：`sudo apt-get install webp`）。正常启动后服务会延迟执行一次幂等的后台补齐，仅修复缺失或损坏的缩略图/seekbar 产物，保留已有有效缓存，日志只记录汇总数量。
