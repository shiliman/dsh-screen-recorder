# dsh-screen-recorder

DeepSeek Harness（DSH）插件：在屏幕上拖一个框，只录框里的内容。右侧栏多出一个「录屏」标签页。

录的是框里**有什么就录什么**——等比缩放到 720p 以内，不裁切、不拉伸；框的比例和输出比例对不上时，四周补黑边。

---

## 装之前先看两件事

### 一、这些默认值是按作者本机配的，你可能要改

插件会自动找依赖，但找的路径优先按 DSH 自己那套目录来。**不是 DSH 默认安装、或 ffmpeg/python 不在常规位置的机器，需要手动指一下。**

| 依赖 | 默认怎么找 | 找不到时 | 怎么改 |
|---|---|---|---|
| ffmpeg | 环境变量 `DSH_FFMPEG` → PATH 里的 `ffmpeg` → 插件目录 `tools\ffmpeg\bin\ffmpeg.exe` | 点开始会弹一条明确报错，不会静默失败 | 把 ffmpeg 放进 PATH，或设 `DSH_FFMPEG=C:\你的路径\ffmpeg.exe` |
| Python 3.9+ | 环境变量 `DSH_PYTHON` → `$DSH_HOME\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe` → 插件目录 `.venv\Scripts\python.exe` → PATH 里的 `python` / `python3` | 点开始报「找不到 python」 | 设 `DSH_PYTHON`，或确保 `python` 在 PATH（只用标准库，不用装依赖） |
| 成片目录 | `~/Downloads/录屏/`（中文目录名，作者习惯） | 会自动创建 | 改 `recorder.py` 顶部的 `DOWNLOADS` |
| 中间文件 | 插件目录下的 `recordings\`（即 `node_modules\dsh-screen-recorder\recordings\`） | 会自动创建，录完删中间 mkv | 设环境变量 `DSH_RECORDER_WORK` 指到别处 |

ffmpeg 需要带 **libx264**（Windows 官方 gyan.dev / BtbN 的 build 都有）。不带的话会在启动那一步报错。

### 二、这套东西做不到什么

- **抓不到**：DRM 内容（Netflix 一类会黑块）、D3D 独占全屏（黑帧）、锁屏 / UAC 安全桌面。这些是 Windows 抓屏 API 的边界，不是配置问题。
- **只有主屏**：坐标只在主屏里算，副屏上拖不出框。
- **只录画面**：无声音、无光标。
- 录制中屏幕上**不显示框线**（会被一起录进去），只显示框外的控制条和把手。
- 只验证过 Windows 10/11。进程声明了 DPI aware，其他缩放比例理论上可用，没有逐档实测。
- **ffmpeg 可能写不进某些目录**：作者这台机器装了 360，它的主动防御会拦 `ffmpeg.exe` 写 `Downloads` 根、`%LOCALAPPDATA%`、`C:\WINDOWS\TEMP`（报 `Error opening output ...: Permission denied`），但放行 Python 与工作区。判据：同一个目录用 PowerShell/Python 写新文件成功、用 `ffmpeg -f lavfi -i testsrc` 写失败，就是被拦了（`Get-Acl` 里那条 `Everyone: 拒绝 删除子文件夹及文件` 不是原因——能写的工作区上也有同一条）。所以中间文件默认落在**插件目录**，成片再由 Python 拷到 Downloads。你机器上如果 `recordings\` 也写不进，设 `DSH_RECORDER_WORK` 指到一个能写的目录。写不进时现在会明确报错退出（退出码 2，面板显示「录制失败：写不进文件」），不再静默产出空文件。
- 改了面板文案要 **Ctrl+R 刷新页面**才看得到（宿主缓存了 client bundle）。

---

## 装

插件目录放进任意位置，然后在 DSH 的 profile 里挂上：

```powershell
# 1. 装进 profile（路径换成你放的位置）
cd $env:USERPROFILE\.dsh\profiles\desktop
# 在 package.json 的 dependencies 里加一行：
#   "dsh-screen-recorder": "file:C:/你的路径/dsh-screen-recorder"
# 在 package.json 的 dsh.profile.bundles 数组里加一项：
#   "dsh-screen-recorder"

# 2. 装依赖并重启 DSH
pnpm install
# 重启 DSH 客户端，右侧栏就会出现「录屏」标签
```

Python 依赖只有标准库（tkinter 用系统自带的），不需要 pip 装东西。

## 用法

1. 右侧栏点「录屏」→ **开始录屏**
2. 屏幕上拖一个矩形，回车开始（Esc 取消）
3. 录制中屏幕上有一条控制条：`● REC 计时 · 框尺寸 → 输出尺寸`，按钮 `A- / A+ / 锁定 / 取消 / 暂停 / 结束`

   控制条的字号能调：条上 `A-` / `A+` 一档 0.1（0.8×–2.0×），点了立刻变，条子按内容重新量宽高，不会把字裁掉；倍率写进 `%LOCALAPPDATA%\dsh-screen-recorder\config.json` 的 `uiFontScale`，下次录制沿用。右侧栏面板里也有同一组 `A- / A+`（调的是同一份配置，下一次录制生效）。
   - 拖控制条可以平移取景；点「锁定」后固定
   - 拖框的**四边 / 四角**可以改尺寸（把手贴在框外，不会被录进去）
   - 框的比例和输出比例不一致时，画面按原比例居中，空处补黑
4. `F9` 结束；面板上点「结束」也一样
5. 成片：`~/Downloads/录屏/rec-YYYYMMDD-HHMMSS.mp4`（补黑模式）或 `.mov`（透明模式）

## 两种成品模式（面板上切换）

右侧栏面板里「成品」那一行有 `补黑 · mp4` / `透明 · mov` 两个按钮，点一下就切；切完**下一次**录制才生效，录制中切会被拒（409）。

| | 补黑 · mp4（默认） | 透明 · mov |
| --- | --- | --- |
| 画布 | 跟着框的比例，内容铺满 | 固定 1280×720 |
| 框比例不是 16:9 时 | 内容居中，空处补黑 | 内容居中，空处 **alpha=0**（真透明） |
| 编码 | H.264 / yuv420p | QuickTime Animation / argb |
| 体积 | 小（720p 约 0.2–1 MB/s） | 大约一个量级（720p 约 0.4–0.5 MB/s） |
| 能播的地方 | 几乎所有播放器、网页、手机 | 剪辑软件（PR/达芬奇/剪映）叠加；多数播放器和网页会把透明显示成黑底 |

为什么要分两种：mp4/H.264 的 `yuv420p` **没有 alpha 通道**，把透明塞进 mp4 只能变成某种颜色（这里是黑）。想要真透明就必须换 `qtrle`（QuickTime Animation）这种带 alpha 的编码，代价是体积大。

实测（本机 1280×720、30fps、简单画面）：qtrle 4 秒 119 帧 = 未丢帧，文件 1.7 MB。画面越复杂越大，也更可能掉到 30fps 以下（队列满了丢帧，时长不变）。


## 取景规则

- **输出尺寸跟开录那一刻框的宽高比走**，整段不变：16:9 的框 → 1280×720；4:3 的框 → 960×720；超宽条 1920×200 → 1280×134；竖条 1080×1920 → 404×720。
- 画面**等比缩放、完整显示**：不裁掉框里的东西，也不拉伸变形。
- 录制中改框的宽高**不锁比例**：框变了，画面按原比例缩进去，四周空出来的地方补黑（透明模式下 alpha=0）。
- `Ctrl+PgUp` 放大、`Ctrl+PgDn` 缩小、`Ctrl+方向键` 平移取景。

## 结构

```
recorder.py      录制核心：GDI BitBlt 抓屏 + ffmpeg 管道 + tkinter 选框/控制条
index.js         host 路由（status / start / stop / open，全部过 connection 围栏）
lib/client.js    右侧栏 tab 与面板
test/selftest.mjs  host 自测（5 条断言，不启动真实录制）
```

跑自测：

```powershell
node test/selftest.mjs      # 输出 SELFTEST OK 5/5
```

## 许可

MIT
