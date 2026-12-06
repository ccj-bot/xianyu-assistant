# 咸鱼托管台

Windows/Python 游戏任务管理服务，包含服务端、网页界面和离线测试。公开版本以原私有仓库 `main` 的 2026-10-30 源码为基础，另含经审查的[希望服起号工具](tools/hope_pet_batch/README.md)；其他本地开发和运营记录不在本仓库内。

## 本地运行

需要 Windows 和 Python 3.11 或 3.14。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.json
.venv\Scripts\python.exe app.py --config config.json
```

默认仅监听本机。服务的实际监听地址和允许访问的设备地址请在本机 `config.json` 中配置。会话使用 Windows DPAPI 加密，运行目录的访问权限由部署者管理。

## 私有数据边界

游戏账号、密码、会话、数据库、运行日志、操作回执、截图、部署配置和运营交接均应保存在本地，不提交到此仓库。`config.example.json` 只提供不含账号凭据的本机配置样例。新增代码或文档在提交前应检查是否包含真实账号标识、凭据或运行结果。

## 离线测试

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
```

测试使用模拟账号及本机 HTTP/WebSocket 服务；通过测试不代表真实游戏操作得到验证。

## 参考

操作流程参考 [xyzw_web_helper](https://github.com/w1249178256/xyzw_web_helper)。该项目采用 CC BY-NC-SA 4.0 许可证；本仓库未复制其源码或资源。
