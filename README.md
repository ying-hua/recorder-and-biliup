# BililiveRecorder 分片合并

`merge_bililive_fragments.py` 无损合并录播姬生成的 FLV 和对应 XML 弹幕。它不依赖 FFmpeg，可以保留 B 站扩展 FLV 编码。

服务器上的日常用法：

```bash
merge-bililive-fragments
```

默认行为：

- 扫描 `/var/lib/bililive-recorder/3589638-像素范`
- 按开播时间排序，超过 30 分钟的间隔视为不同场直播
- 每个输出分片至少 1000 MB，不足的尾片并入前一片
- 合并 `d`、`sc`、`gift`、`guard` 弹幕记录，并按视频累计时长平移时间
- 输出到录播目录下的 `merged/`，不修改或删除原始文件
- 重复运行时通过 manifest 跳过已经完成的同一批文件
- 如果发现仍在写入的分片，会跳过它所属的整场直播，避免生成不完整结果

先只查看分组计划：

```bash
merge-bililive-fragments --dry-run
```

当整场直播总大小不足 1000 MB 时，默认不输出小分片。需要保留这种短直播时使用：

```bash
merge-bililive-fragments --allow-small-session
```

原始文件发生变化、需要重建同一场直播的输出时：

```bash
merge-bililive-fragments --force
```
