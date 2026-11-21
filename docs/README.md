# 文档索引

安装、解析和下载从[项目首页](../README.md)开始。部署 HTTP 服务请看[部署指南](../deploy/README.md)；排查本机依赖可运行 `python -m original_parser.check_runtime`。

## 查找历史记录

判断平台原画、普通播放档和已知文件恢复，见[首页的来源说明](../README.md#怎样判断是不是原画)。

调查报告、目录快照和研究脚本已从当前目录清理，已提交的版本仍保存在 Git 历史中。清理前的版本为 `83b55bd`，可直接查看文件，无需恢复整个目录：

```shell
git ls-tree -r --name-only 83b55bd -- docs tools
git show 83b55bd:docs/original-investigation-2026-11-16-official-link-discovery.md
git show 83b55bd:tools/probe_fplay_variants.py
```

这些命令需要包含该版本的 Git 仓库；源码部署包不包含 Git 历史。历史请求结果只说明当时的条件，不代表现在仍能复现。原始响应、凭据与含签名的地址保存在本地时，仍应放在 Git 忽略的目录中。
