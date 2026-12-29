# xiaozhi-music-bridge

小智(xiaozhi-plus)固件「音乐源自定义配置」适配器。

实现云端契约接口：
- `POST /SearchMusicList`
- `GET /GetMusicDetail?id=...`
- `POST /SearchMusicRecommendedList`
- `GET /health`

上游：酷我（api.hk0.cc，主源）+ 网易云（meting.liveling.top，补源）。
单文件 Python stdlib，零依赖，读 PORT 环境变量。
