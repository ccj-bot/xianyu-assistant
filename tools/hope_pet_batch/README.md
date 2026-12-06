# 希望服起号工具

本目录提供单号注册、两枚初始赤纹蛋首合、批量起号、首次礼包处理和中断后的回执核对代码。公开代码不包含真实账号清单、密码、邀请码、运行日志或回执。

## 本地准备

在运行任何登录或注册操作前，先复制 `account-retirements.example.json` 为同目录下的 `account-retirements.json`，在私有文件中填入需要禁用的已售和个人账号。程序在缺少这份私有文件时会拒绝登录或注册；运行期间名单变化时需重启进程。私有文件被 Git 忽略，不要强制提交。

运行记录保存在本机。单号慢速入口默认写入仓库根目录的 `receipts/`；其他入口的 `--receipts`、`--batch-root` 参数应指向本地工作目录。这些目录及 `.jsonl`、表格、日志文件均被 Git 忽略。

## 单号起号

```powershell
Copy-Item tools/hope_pet_batch/account-retirements.example.json tools/hope_pet_batch/account-retirements.json
.venv/Scripts/python.exe tools/hope_pet_batch/hope_local_slow.py ACCOUNT_NAME --interval 8
```

单号入口在终端隐藏输入密码和邀请码，先核注册与角色，再领取初始资源并首合。批量入口为 `hope_random_batch.py`，逐项参数用 `--help` 查看；公开代码默认使用示例账号前缀 `hope0`，实际前缀通过运行时的 `--prefix` 指定。涉及购买的入口需要明确选择账号和阶段；所有运行回执只保留在本地。
