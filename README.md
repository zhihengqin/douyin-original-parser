# 抖音原画解析器

输入抖音作品链接、分享文案或作品 ID，获取官方明确标记为 `original/source` 的单文件原画，并校验实际 MP4 的音视频轨、时长和分辨率。

## 安装

需要 Python 3.10+：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## 使用

```powershell
# 只输出原画临时直链
python run.py "https://www.douyin.com/video/7710069171022843190"

# 保存完整解析结果
python run.py "https://www.douyin.com/video/7710069171022843190" --json output/result.json

# 下载并校验完整 MP4
python run.py "https://www.douyin.com/video/7710069171022843190" --download output/original.mp4

# 批量解析
python parse_links.py 7710069171022843190 7711640246856748351
```

默认自动获取匿名访客身份；也可用 `--cookie-file credentials.json` 指定 Cookie。

## 原画判定

- 官方目录行必须明确返回 `quality=original` 或 `quality=source`。
- 默认清单未暴露原片时，枚举官方 fallback 的内部 `force_fids`，每批加入唯一 `_rticket/ts` 避免缓存目录。
- 取得官方 `file_id/file_hash` 后，通过官方 play 分发获取 CDN 地址。
- 不使用本地或历史 MD5 记录；MD5 只用于下载后与本次官方回包核对。
- 只有音视频轨完整、时长和分辨率一致的 MP4 才会输出。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```
