# 微信助手（Windows）

基于 **wxauto4** 的微信 4.x 个人私聊助手：未读监控、待回复查询、人工弹窗回复（模拟打字）。  
启动后显示**屏幕边缘吸附框**，点击开始监控；人工移动鼠标自动暂停。

## 环境要求

- Windows 10/11
- Python 3.9+
- 已登录的微信 PC 4.x

## 安装

```bash
cd d:\gitproject\wechat-assisant
py -m pip install -r requirements.txt
```

## 启动自动回复服务（推荐）

```bash
py server.py
```

或：

```bash
py server.py --interval 5 --since 2days
py wechat_cli.py assist
```

日志输出到 `logs/server.log`。可在 `.env` 中配置（见 `.env.example`）。

**控制框操作：**
- 启动后会出现标题为「微信监控」的小窗口（屏幕右侧，置顶）
- 点击 → 启动/恢复监控
- 拖动 → 可 reposition，松手自动吸附左右屏幕边缘
- 人工移动鼠标 → 暂停监控与发送，需再次点击恢复
- 右键或点关闭 → 退出

## 其他命令
```bash
# 列出未读会话
py wechat_cli.py unread --history --since today
py wechat_cli.py unread --history --since 2days --personal-only --json

# 指定联系人聊天记录
py wechat_cli.py unread --to 张三 --since 2days --history

# 最新待回复的个人私聊
py wechat_cli.py unreplied
py wechat_cli.py unreplied --history --since today
```

## 说明

- 监控运行时程序会模拟打字发送；暂停后你可自由操作鼠标
- 聊天记录来自当前窗口可见消息，非完整数据库导出
- 仅供个人学习使用，请遵守微信使用规范
