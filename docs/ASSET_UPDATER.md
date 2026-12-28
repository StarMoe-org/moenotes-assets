# 通用资源导出器进度与接入方案

截至 2026-12-14，`feat/asset-updater` 的验收基线为 `4d60128`（曲绘、谱面、检查点和合并发布）与 `126a5bc`（普通组卡统计、激奏适性选项和离线升级）。本文记录本地验证结果与后续方案。主站仍沿用现有资源服务和 nnnotes 站点，统一 updater 尚未切换生产流量。

**四服五语音乐链路已在本机验收。** `8a3dc9b` 接入 BGM 时长，`09fad06` 接入回放和组卡运行时，`59ec906` 增加本地音乐站输出，`93a94e3` 增加通用媒体选择。`--bgm` 和 `--deck` 可独立开启。`--replay` 自动启用两者，双引擎需另外提供匹配的 WASM 包。

`889af65` 记录了原版 nnnotes 对照。`ec26105` 新增[统一发布命令](../updater/release.py)，可将五语曲绘、含回放的谱面和可选通用媒体绑定到一个不可变根版本。`873104b` 支持随根保存已构建的播放器，`7092ce1` 增加入口依赖校验。构建与发布分开执行。

## 1. 当前能力与边界

[现有服务](../README.md#export-formats) 负责 Catalog、依赖下载、Unity 资源提取、媒体转换和按路径提供文件。新 [updater](../updater/__main__.py) 通过 [C# 数据源](../CSharp/AssetService.UpdaterSource.cs) 获取指定范围的资源，再由 Python 调用 nnnotes、保存检查点和发布版本清单。在线构建由 updater 启动 C# 子进程。离线升级只需已有谱面存储、匹配的本地母表镜像和 Python 环境。

`--scope` 默认值为 `jackets`。`--scope all` 合并 `jackets`、`scores` 和五个规范来源 Catalog 中所有可转换的通用资源；曲绘和谱面键由专用管线负责，不重复导出。每个唯一 Catalog 键都会进入已发布、专用管线委派或按原因跳过的清单；未映射的 C# 支持类型会阻断构建。普通组卡统计还需 `--deck`，激奏适性还需 `--gekisou-aptitude`。`--stats-cache` 指定模型本地缓存，与发布存储中的检查点分开管理。

[GitHub Actions 静态发布](../.github/workflows/release-assets.yml)使用 `--skip-stories`：已识别的剧情专属资源记为 `story_deferred`，不转码；仍构建普通音视频、3D 谱面、Live2D 和歌曲页。通用资源的缓存未命中项每批最多 8 个，由同一个 C# 进程按 worker、下载和临时空间预算并行处理。单语构建可在独立存储用 `--scope all --language zh-cn --skip-stories --skip-player --replay --verify`，不构建五语播放器，也不切换对外发布指针。

生产发布只允许一个写入方。一次 `pull-meta` 后按语言构建，最后统一 `push`，不再逐语言远程保存进度。内部不可变集合清单及根版本仍用于构建，不能据此推断线上保留站点快照。归档按两个固定文件轮换，旧单槽指针仍可读取；写入新版前必须停用旧读写端。`skip_publish` 仅更新缓存。预检命中时不全量扫描硬链接；缺链时用 `force_repair`。线上 `current/` 逐文件原子替换，不提供整站原子切换或历史回滚。发生中断时保留 `incoming/` 和 `.publish-pending.json`，重跑完成前滚；详见[部署说明](../README.md#static-release-deployment)。


| 资源或场景 | 已有实现 | 距离统一发布还缺什么 |
| --- | --- | --- |
| 曲绘 | `Image/Jacket/`、PNG/WebP、音乐缩略图、跨语言复用 | 本地路径已验证，线上挂载待验收 |
| 谱面与基础音乐文档 | `Live/MusicScore/`、原始 gzip、JSON/SUS、正式谱面统计、母表校验 | 线上挂载和版本切换 |
| 普通组卡统计 | 原生模型期望值、技能事件、回放种子、统计检查点 | 五语本地运行时已复验，线上切换待验收 |
| 激奏适性 | 显式选项，成功和超界样本均有回归测试 | 原版模型未通过整批谱面校验 |
| 通用图片、文本、音频、视频与 CRI 媒体 | `--scope all` 全 Catalog 自动发现并按类型导出；`--scope assets` 仍支持按前缀、转换器和完整键显式选择 | 全 Catalog 真实构建与双域名附件统一仍待线上验收 |
| 3D 谱面站 | [chart-site](CHART_SITE.md) 已能组合静态舞台包、谱面、歌曲和曲绘 | 核对静态舞台包输入版本，验证跨服合并和实际播放 |
| Live2D | [model-site](MODEL_SITE.md) 已能增量导出模型、贴图、动作、表情、着色器和索引 | APK 依赖版本、区服隔离、剧情共享模型及实机播放 |
| 剧情 | C# 可导出部分原始脚本和媒体，nnnotes 可构建剧情站 | 按章节组织 ADV 指令、场景、语音、口型、模型和索引 |
| 截图识别 | 主站已有识别客户端，nnnotes 已有图库构建流程 | 统一卡面输入、特征缓存、运行时文件和识别指针 |
| 原生游戏 UI | 主站配置已有 TW、JP 资源库入口 | 盘点 Prefab、布局、字体和图集的来源及依赖，尚未验收 |

### 五语与区服

[来源映射](../updater/pipeline.py) 以语言选择 Catalog，以区服匹配母表。未传 `--language` 时会选择全部五种来源，重复传入可限定范围。

| updater 语言 | 区服 / Catalog 语言 | 母表索引区域 | 真实联合验收 |
| --- | --- | --- | --- |
| `zh-cn` | `tw` / `zh-Hans` | `hk-tw-mo` | 已通过 |
| `zh-tw` | `tw` / `zh-Hant` | `hk-tw-mo` | 已通过 |
| `en-us` | `en` / `en` | `en` | 已通过 |
| `ko-kr` | `kr` / `ko` | `kr` | 已通过 |
| `ja-jp` | `jp` / `ja` | `jp` | 已通过 |

[早期 Catalog 抽样](LIVE_ACCEPTANCE.md) 覆盖 TW 的五种语言。本轮独立存储验收已覆盖 EN、KR、JP 自身的 Catalog 和母表。`--allow-tw-ja` 仅为日服原生曲绘失败的键尝试带来源标记的 TW 日语候选，原始失败仍保留。谱面、脚本和音频沿用所属区服的版本。

#### 五语独立存储验收（2026-12-13）

分别在 TW、EN、KR、JP 原生 Catalog 和匹配母表上构建。每种语言有 204 个曲绘键和 424 个谱面键，音乐站使用 101 张曲绘、101 首歌和 404 张正式谱面，回放目录各有 413 个文件。最终清单没有失败项、保留的旧条目或 TW 候选曲绘。无变化重跑零下载、零写入，日服重跑耗时 1.436 秒。

| 语言 | 客户端 | Catalog SHA-256 前 12 位 | 母表版本 | 资源版本 | 验收存储 |
| --- | --- | --- | --- | --- | --- |
| `zh-cn` | `1.3.1` | `163ee9eb7a12` | `942eb22fedbb47397a5153774cdbfe3e` | `1.3.0.102.2f6b8331` | `replay-all` |
| `zh-tw` | `1.3.1` | `0d90dc60bf4c` | `942eb22fedbb47397a5153774cdbfe3e` | `1.3.0.102.2f6b8331` | `replay-all` |
| `en-us` | `1.3.1` | `73a5814d1a5c` | `b130bae158a162eba3e87f917fcb9811` | `1.3.0.102.2f6b8331` | `multi-intl` |
| `ko-kr` | `1.3.1` | `344e2b333433` | `36d1d4900b83e72aaf57ea1c19ec803d` | `1.3.0.102.2f6b8331` | `multi-intl` |
| `ja-jp` | `1.3.0` | `67a46d437a9b` | `1.3.0.100/9929ef221cc189e47b9e73046505300e` | `1.3.0.100` | `multi-jp` |

本批五语的同键曲绘、谱面导出文件与 101 份 ACB 摘要均相同。简繁共享 `snap-labels.json`，四服共四份不同标签。`deck-data.json` 和音乐文档各有五份不同摘要。[五语专项测试](../tests/test_multi_snapshot.py) 校验各自来源与文件引用，并在读取 `deck-data.json` 时模拟损坏。五种语言均抛出 `IntegrityError`，写入次数为 0，当前版本指针不变。

独立对照使用 nnnotes `0.2.7` 的 `musicdata.export` 读取四服母表、原始 gzip 和 ACB，重新计算时长和普通组卡统计。修正后，五份音乐文档及按语言计的 2,065 个回放文件与各自的原版输出逐字节一致。五个站点的音乐文档、归档和回放文件也与对应存储一致。

旧的繁中参考文件中，时长字段已按键名排序，未能检出简繁离线升级后的 JSON 字段顺序差异。`97bcbae` 恢复原版时长字段顺序，并将顺序纳入文档缓存标识。旧版 BGM 存储首次升级会重建文档。三份存储在 `--scope scores --offline --replay --verify` 下合计命中 2,020 条谱面统计和 5 份组卡检查点，未重新解析 ACB 或运行模型。去掉 `--verify` 重跑，三份存储各读取两次，版本不变且零写入。

[主站加载器](../tests/check_music_runtime.mjs) 在五个本地站点上均完成谱面 `10000100` 的回放，结果为 6,121 帧、997,307 分。

**日服长时间构建仍有中断。** 连续提取约 5 分钟后曾多次批量失败，退出码为 1 或 2。按检查点续跑后，已提取谱面从 217 份增至 424 份，ACB 从 25 份增至 101 份。已验证恢复后的产物，单次冷构建的稳定性仍待排查。

## 2. 已验收的结果

### 曲绘和谱面联合构建

样本使用 TW 客户端 `1.3.1`，资源版本 `1.3.0.102.2f6b8331`，母表版本 `942eb22fedbb47397a5153774cdbfe3e`。简繁各有 204 个曲绘键、424 个谱面键。合计 1,256 条引用对应 628 个唯一资源包。本次计时来自本机基础模式，未启用组卡模型。

| 指标 | 冷构建 | 无变化重跑 |
| --- | ---: | ---: |
| Catalog 刷新 | 2 | 0 |
| 下载 / 解包 | 628 / 628 | 0 / 0 |
| 曲绘音乐缩略图转换 | 102 | 0 |
| 正式谱面基础统计 | 404 | 0 |
| 生成音乐文档 | 2 | 0 |
| 发布存储写入次数 | 3,002 | 0 |
| 耗时 | 366.756 秒 | 1.439 秒 |

- 424 个谱面键中有 420 个 JSON、4 个 SUS。母表引用 101 首歌的 404 张正式谱面。未被引用的资源保留在资源清单中。
- 102 张曲绘的兼容纹理改用相对主图的 RGBA 差量，缓存从 35.83 MB 降至 10.43 MB。还原后的像素和最终 WebP 与旧快照一致。
- 历史 372 张谱面中，371 张基础统计一致。`0036_03` 的原始谱面摘要发生变化，最后一段 Fever 结束时间由 84,097 ms 变为 90,786 ms。

### 从基础快照离线升级组卡统计

使用 [固定依赖](../updater/requirements.txt) 中的 nnnotes `0.2.7` 和 ournotes-sim `0.0.12`。扩展镜像校验了 65 张实有母表。此版本索引与清单均未列出可选的 `MasterArenaMusic`，按原版规则使用空表。

简繁共享一次模型计算，复用已有 404 份基础统计，生成两份文档。带 `--verify` 的首次升级耗时 41.025 秒。随后未带 `--verify` 的无变化重跑耗时 0.025 秒，仅读取指针和版本清单，零下载、零解包、零模型计算、零写入。两次耗时对应不同校验范围。

每份文档均有 101 首歌、404 张普通组卡统计，与原版关闭 BGM 和激奏适性后的同参数导出逐字节一致。两份文档各为 2,867,820 字节，Catalog 来源不同，摘要分别见 [快照测试](../tests/test_score_snapshot.py)。此处未启用 `--bgm`，该阶段样本中实际 BGM 时长和激奏适性均为 0 条，未生成 `replay` 引用或完整 `master`、`charts` 输入。

**激奏适性仍有上游限制。** 歌曲 `100001` 的四张谱面启用适性后与原版一致。谱面 `10009100` 在排名组合 `[5, 1, 1]` 下出现约 2,353.37 分的误差，超过模型给出的约 2,208.13 分上限。Windows 与 WSL Linux 均已复现。显式启用适性时，模型报错会中止发布。后续修复需重新对照原版、检查误差上限并覆盖整批谱面，保留普通模式的独立验收记录。

### BGM 真实时长

在上述组卡快照的独立副本上，以同一 TW 版本运行 `--scope scores --language zh-cn --language zh-tw --deck --bgm --verify`。两个 Catalog 共下载、提取和解析 101 份 ACB，复用 808 条基础统计与两次组卡检查点，未重跑模型。耗时 158.578 秒。在线去掉 `--verify` 重跑耗时 1.353 秒，版本不变，零刷新、零下载、零提取、零写入。

两份文档各 2,875,050 字节，与 nnnotes 0.2.7 原版读取相同 ACB、母表和原始谱面后导出的结果逐字节一致。101 首歌的 `lengthMs` 范围为 89,447 到 174,345 ms，历史 93 首的四项时长字段也全部一致。摘要及逐首复验见 [BGM 测试](../tests/test_bgm.py)。

[时长管线](../updater/bgm.py) 按母表选择 `Cri/Sound/<sheet>`，按 ACB 摘要和 cue 复用计算。`lengthMs` 取自 CueTable，`samples`、`sampleRate` 和 `durationMs` 来自首条音轨。缺少 cue、版本不一致、时长无效会中止发布。101 份原始 ACB 占 376,645,184 字节，仅供隔离存储复用。离线运行 `--bgm` 需要当前版本已有 BGM 输入。

### 回放与音乐站兼容输出

[回放管线](../updater/replay.py) 使用与 `ournotes-sim` 匹配的 v0.0.12 回放、推荐引擎包（提交 `564b8911208cb1c5e91170a87f0c2deba7efd7a0`）。在 BGM 快照副本上离线升级，简繁共解析 404 张谱面，未重算组卡。带 `--verify` 耗时 32.153 秒。无变化重跑未带 `--verify`，耗时 0.145 秒，仅读两次，零写入。每种语言各有 413 份文件，按摘要共 415 个对象。原始 ACB 对照和离线升级修正见上方五语验收记录。缺件、引擎提交错版及中断恢复见 [回放测试](../tests/test_replay.py)。

[本地站点导出器](../updater/music_site.py) 校验曲绘与谱面的 Catalog、母表、时长和文件引用，写入不可变目录后更新外层 `build.json`。将其中 `siteRoot` 指向的目录挂载为站点根，每个版本保留自己的 `build.json`、音乐文档、归档、回放、缩略图和压缩文件。切换中断时原目录仍可读。主站曲绘仍走原资源服务。此次验证使用 Bun、本地文件和主站真实加载器，未切换浏览器或 CDN 流量。简繁各加载 101 首、404 张谱面，`10000100` 均完整回放 6,121 帧、得分 997,307。

## 3. 增量更新、发布与恢复

1. [数据源](../updater/source.py) 按区服和语言取得资源计划。[母表读取器](../updater/master.py) 对照版本、资源版本、JP 资源哈希、清单与表文件摘要。
2. [谱面管线](../updater/scores.py) 分开缓存提取结果、单谱面统计、组卡结果和最终文档。组卡检查点绑定母表、谱面和模型参数，文档另绑定 Catalog。简繁输入相同可共享计算，文档仍各自记录来源。
3. [发布存储](../updater/publication.py) 把内容对象放在 `store/`，检查点放在 `state/`，不可变清单放在 `published/<集合>/versions/`。`--verify` 会额外读回并校验复用对象。
4. [联合构建](../updater/pipeline.py) 在数据源稳定后先准备所有版本清单，再复核母表，最后依次更新 `published/jackets/current.json` 与 `published/scores/current.json`。
5. 需要统一读取时，在构建成功后单独运行 `python -B -m updater.release --store "$store"`。命令读取集合指针作为候选版本，逐语言校验依赖，再条件更新 `published/root/current.json`。

| 发生的情况 | 已验证的行为 |
| --- | --- |
| 发布前母表换版、`--verify` 发现谱面损坏、第二份清单写入失败 | 两个旧指针均保留 |
| 第一个指针已更新，第二个指针写入中断 | 直接读取旧指针可能看到不同版本。已启用的根版本保持不变。相同输入重跑只补写缺少的指针，旧文档仍可读取 |
| 组卡统计检查点已保存，文档写入中断 | 重试复用已验证统计，恢复两份文档，无需重新运行模型 |
| 统计对象损坏 | 读取检查点时拒绝损坏对象。恢复原对象后可重建相同版本 |
| 单个资源提取失败 | 部分路径允许保留旧条目或旧文档并记录失败。需检查 `failures`、保留标记和实际指针 |

只有按根版本读取的客户端才能一次获得整批集合。旧集合指针仍独立更新。CLI 返回 `0` 表示报告无失败，`1` 表示报告含失败，`2` 表示参数错误或运行异常。非零退出后先读指针与清单，再决定恢复步骤。S3 验收使用本地模拟，CLI 的 S3 前缀限定在 `pilot/` 下。[工作流](../.github/workflows/asset-updater.yml) 仅配置手动验证，本阶段只在本机检查语法。

## 4. 分阶段接入方案

以下记录各阶段的实现与验收范围。每个阶段先在独立存储验证，再按业务切换主站读取来源。

### P0 · 扩展资源管线，补齐音乐与回放

| 工作 | 实现路径 | 验收条件 |
| --- | --- | --- |
| 通用资源选择 | 已接入 [通用管线](../updater/assets.py)，校验依赖、文件名、媒体类型、大小、摘要和转换版本 | TW 简中图片、文本、音频、视频实测通过。覆盖范围见下文 |
| BGM 时长 | 已接入 [ReadCueSheet](../CSharp/AssetService.Charts.cs) 和 nnnotes `cue_length` | 五语各 101 首歌通过，原始 ACB 与文档绑定校验通过 |
| 运行时输入和回放 | 已接入 `replaydata.bundle`、标签和可选双引擎 | 五语各 404 张谱面、413 个回放文件通过，损坏拦截通过 |
| 音乐站兼容输出 | 已接入本地版本目录和外层 `build.json` | 五语主站加载器通过，线上挂载和切换待验收 |

主站 `src/lib/deck/runtime-source.ts` 先读取 `build.json` 的 `replay` 字段，缺少时查 `music-data.json`。即使外部推荐引擎已配置，仍需要回放 manifest 中的 `deckData`。使用随包推荐引擎时还需核对推荐与回放模型提交。3D 谱面预览由独立的 `chart-site` 提供。

#### 通用选择与增量验收

`--scope assets` 不包含在 `--scope all` 中。每次传入该语言期望保留的完整键集，未选语言保持原版本。重复 `--asset` 时，依次指定转换器、带末尾斜杠的目录和完整键。`published/assets/current.json` 独立更新。某一项提取失败时保留原指针，已完成的检查点可供重试。示例在本地新目录运行，会请求真实 CDN，配置需提供 TW 版本源。

```bash
store=$(mktemp -d)
python -B -m updater --scope assets --language zh-cn --verify \
  --config artifacts/score-check/source.toml --store "$store" \
  --asset image Image/Jacket/ Image/Jacket/jkt_001_100001 \
  --asset text Live/MusicScore/ Live/MusicScore/0001/0001_00 \
  --asset audio Cri/Sound/ Cri/Sound/M_Mayoiuta \
  --asset video Cri/Video/ Cri/Video/live/VJ/music_vj_mygo_slow
```

同一 TW 简中 Catalog 的四个键生成五份文件。冷构建 26.660 秒，下载 18,044,719 字节，无变化重跑 1.156 秒，零下载、零提取、零写入。临时副本增加 `0001_01` 只提取一次，移除后恢复原版本。PNG、WebP、JSON 与联合快照一致，15 秒 H.264 视频与原 C# 诊断导出摘要一致。完整 AAC 音频时长 99.989 秒。另测 `M_Mayoiuta_short`，与原 C# 同名短音频摘要一致。见 [样本与恢复测试](../tests/test_assets.py)。

### P1 · 五语、统一发布和现有播放器

- **五语验收**。四服原生快照和主站加载器已通过。当前同键曲绘、谱面和 ACB 内容相同，跨服同键不同内容仍需用存在差异的真实资源复验。
- **统一版本**。五语音乐站已按同一个根版本导出，验证了中断、并发写入和回滚。运行步骤见下文。发布时可将已构建的 Live2D 和 3D 站点作为 `player` 集合纳入根清单。
- **主站路径**。合并站点已按主站 `src/config/assets.ts` 和 `src/lib/assets/release.ts` 的规则输出五语资源，使用本地 URL 验证曲绘、谱面、脚本路径和媒体。主站默认仍由 TW、KR、EN 共用国际服音乐站，JP 独立。四服独立选源只在验收进程中启用。
- **Live2D 与 3D 谱面站**。复用现有构建器。把 APK 依赖、静态舞台包、模型和曲目输入版本纳入检查点。验证 `models.json`、`charts.json`、逐项 manifest 及其所有引用。实测模型动作、表情、遮罩、音画同步和跨服选曲。

#### 本地统一发布与回滚

在独立存储中用 `--scope all --replay` 生成相同语言的曲绘和谱面。已有完整快照可直接使用。存在 `assets` 集合时自动纳入，允许只选部分语言。同一语言的媒体与音乐必须来自相同的 Catalog、资源版本及快照。失败项、保留条目、候选曲绘或缺失的回放依赖会阻止切换。

以下命令从资源仓库根目录运行，`store` 指向已构建好五语的独立存储。保存发布命令返回的完整 `revision` 以供回滚。

```bash
set -e
python -B -m updater.release --store "$store"
sites=$(mktemp -d)
for lang in zh-cn zh-tw en-us ko-kr ja-jp; do
  python -B -m updater.music_site --require-root --store "$store" \
    --language "$lang" --output "$sites/$lang"
done
(cd ../moenotes && bun ../moenotes-assets/tests/check_music_runtime.mjs "$sites"/*)
```

[根清单](../updater/publication.py) 保存在 `published/root/versions/<revision>.json`，按集合记录 SHA-256。发布器读回新清单、复核候选指针，再用开始时的 ETag 条件写入根指针。切换和回滚都会增加 `generation`，防止版本从 A 切至 B 又回到 A 后，旧写入者覆盖回滚结果。相同输入仍会校验对象，成功时 `published=false`，不写存储。并发冲突或中断后先核对当前根及候选版本，再决定是否重跑。未被引用的清单可能仍保留。

回滚命令 `python -B -m updater.release --store "$store" --rollback "$old_revision"` 重新校验目标根及引用对象，仅切换根指针。集合指针仍指向各自的候选版本，下次正常发布可再次启用它们。回滚后重新导出各语言的站点。

[兼容导出](../updater/music_site.py) 优先按根清单固定曲绘与谱面版本，内外两份 `build.json` 都记录 `inputs.root`。首次导出无根存储时仍兼容旧指针，`--require-root` 可禁止回退。曾使用根版本的站点在根缺失时拒绝更新。每个站点单独检查根是否变化并切换自己的 `build.json`。根与站点、不同语言站点之间没有跨目录事务，批量切换前应核对所有 `inputs.root` 一致。

#### 根版本验收记录

2026-12-13 在新建的 `artifacts/root-check-5ua6efcq/store` 中按内容键复制第一节的三份音乐存储及 `media-trial` 的对象，去重后 2,404 份。按语言合并 `jackets` 和 `scores` 清单，沿用简中四键媒体清单。区服、Catalog 和母表版本与第一节相同。根版本 `e0cec183249f74b23b97e2d43913b52b62a182a770d70a6f3bf2e7878c119029` 引用曲绘 `0b406848b235…`、谱面 `d4fb9b0039fb…` 和通用媒体 `ab66a5159338…`。

五站的内外指针均绑定该根。五份音乐文档及归档、按语言计的 2,065 个回放文件和 505 张曲绘与合并前的快照逐字节一致。主站加载器逐站确认 101 首歌、404 张谱面，样例 `10000100` 均为 6,121 帧、997,307 分。拦截存储写入后，根发布和五站导出均可重跑，零写入。

另在临时副本中从简中媒体选择移除视频，根从 `e0cec183249f…` 切换至 `fc1a2c3d9f84…`，仅媒体集合发生变化。按原根摘要回滚后，三个集合引用均恢复，`generation` 从 1 增至 3。媒体候选仍为移除视频后的版本。

[发布测试](../tests/test_release.py) 覆盖不可变清单与指针写入中断、候选变化、损坏依赖、非法 `generation`、旧站点迁移、回滚和本地及模拟 S3 的并发写入。Windows Python 3.13.8 分组通过 107 项（103 项回归，另设 `MOENOTES_MULTI_ROOT=artifacts/score-check` 补跑 4 项）。WSL Python 3.13.14 通过最终版根发布和音乐站测试 20 项、通用媒体测试 5 项，本轮未重跑完整 WSL 快照套件。C# Release 指定 `MOENOTES_UPDATER_PYTHON` 后通过 135 项，零跳过。根发布 CLI 目前仅支持本地目录。未访问真实 S3，未切换线上站点。

#### 五语资源与音乐站点一次切换

[合并导出器](../updater/site.py) 从当前根固定所有集合，一次导出该根的全部语言。`combined` 与存储、单语站点及可选的播放器输入目录分开。以下命令从资源仓库运行，`store` 沿用上文已发布的本地存储。

```bash
combined=$(mktemp -d)
python -B -m updater.site --store "$store" --output "$combined"
(cd ../moenotes && bun ../moenotes-assets/tests/check_music_runtime.mjs "$combined")
```

读取外层 `build.json` 一次，将 `siteRoot` 作为本次加载的 URL 前缀。它是 `versions/<index.json 的 SHA-256>`，索引列出所有公开文件及其 SHA-256。不要给外层指针设置长期缓存。先校验并写入版本目录，再复查来源根和代次，用旧站点指针的 ETag 条件切换。根与站点仍是两次独立操作。中断后可重跑，已打开的会话可继续读取旧目录。回滚来源根后重新导出。不同站点版本的完整 URL 不同，主站音乐缓存按 URL 区分。

| 来源 | 图片路径前缀 | 同服原生路径前缀 | 音乐目录 |
| --- | --- | --- | --- |
| TW 简中 | `zh-cn/` | `zh-Hans/` | `music/zh-cn` |
| TW 繁中 | `zh-tw/` | `zh-Hant/` | `music/zh-tw` |
| EN | `en-us/` | `en/en/` | `music/en-us` |
| KR | `ko-kr/` | `kr/ko/` | `music/ko-kr` |
| JP | `ja-jp/` | `jp/ja/` | `music/ja-jp` |

`music` 按语言列出站点，`servers` 按服选择音乐目录。TW 优先简中，只有繁中时使用繁中。主站 `PUBLIC_ASSET_API` 对应版本前缀，`PUBLIC_ASSET_LOCALE_PATHS=true` 启用图片语言路径。谱面、曲绘、音视频在同服缺少当前界面语言时可用该服已有来源，保留明确存在的语言版本。脚本及其他语言图片不补跨语言别名。JP 只用 `jp/ja`。同路径的相同文件合并，内容不一致或大小写冲突会中止导出。该目录不提供旧资源浏览 HTTP API；静态资产浏览器使用 `browser/index.json` 选择 Catalog 快照，并从 `browser/<语言>.json` 读取校验过的资源路径、类型、依赖和文件摘要。主站现有音乐配置仍只有国际服和 JP 两个入口，独立的 EN、KR 目录需要调用方显式选择。

#### 可选的播放器站点

已有本机 C# [3D 谱面站](CHART_SITE.md) 或 [模型站](MODEL_SITE.md) 时，将 `chart_site` 指向包含 `charts.json` 或 `models.json` 的稳定构建目录。要随根回滚，在发布来源根时传入目录。`PUBLIC_CHART_SITE` 对应站点版本下的 `chart-site`。

```bash
python -B -m updater.release --store "$store" --player "$chart_site"
python -B -m updater.site --store "$store" --output "$combined"
```

保存发布返回的根 `revision`。`collections.player` 引用 `published/player/versions/<摘要>.json`，其中记录文件摘要和各类别数量。引用的文件按内容存入 `store/player/`。站点内外索引的 `player.revision` 都指向该播放器版本。[引用校验](../updater/player_site.py) 检查格式 2 索引、清单 ID、路径、字节数、分块长度和内容摘要。另核对 `live.json` 的谱面、场景、音符资源与音频表，各音频层文件，以及 `model.json` 的模型标识、moc3、Prefab、纹理和着色器索引。未引用文件不入库。

绑定后，每次正常发布都需传入 `--player`。不允许省略此前已有的播放器类别，也不允许在导出时用外部目录覆盖已绑定版本。回滚时只传 `--rollback "$old_revision"`，重新运行 `updater.site` 即可从存储恢复播放器，无需原始构建目录。回滚到不含播放器或类别较少的历史根时，使用独立输出目录，避免覆盖已收录更多类别的站点。旧根仍可使用 `updater.site --player` 临时合并，这种模式只能通过原输入或原站点目录恢复播放器。

2026-12-13 在五语独立存储上，来源根 `e0cec183249f…` 导出站点 `f26afaff3dd6…`。索引共 24,358 个文件条目，其中 19,688 条资源路径含同服别名。五语加载器分别读取 101 首歌、404 张谱面，校验曲绘 WebP、制谱 PNG 和谱面 JSON，样例 `10000100` 均完整回放 6,121 帧、997,307 分。简中媒体样本验证 M4A 与 MP4 文件读取。剧情脚本仅验证 URL 和合成文件，跨服同 ID 异内容使用合成测试。未切换主站配置或 CDN。

C# Release 通过 136 项，零跳过。互操作用例用 C# 构建两份合成谱面和一份模型清单，交给 Python 校验。五语真实快照没有附加播放器站点。本机有 APK，缺完整静态舞台包和模型依赖。仍需对照实际构建输入绑定 APK、舞台和模型版本，验收模型动作、表情、遮罩、跨服选曲与音画同步。

同一五语快照再次合并时拦截 `LocalStore.write`，结果为 `published=false`，写入 0 次，版本目录不变。主站的 3D 和 Live2D 清单 URL 函数另用合成站点验证通过。Windows 启用快照的 Python 回归通过 112 项，随后补充播放器测试，最终版 Windows 和 WSL 各通过 36 项站点、发布与存储专项。主站国际化、路由、文案和搜索检查通过，非核心语言仍有英文回退提示。

#### 2026-12-14 本地复验

原五语站点 `f26afaff3dd6…` 的 24,358 个文件逐一复算 SHA-256 通过，修复后重跑仍为零写入。只发布 TW 繁中时，制谱页固定请求的 `zh-cn/Image/Jacket/` PNG 使用同服繁中曲绘。保留已有简中版本，其他图片不增加该别名。临时繁中站点 `573787a85ca9…` 共 7,045 个文件，主站读取 101 首歌、404 张谱面，样例回放 6,121 帧、997,307 分。

[站点回归](../tests/test_site.py) 覆盖删除播放器输入和旧导出后恢复文件、重复发布及导出零写入、类别丢失、索引类型错误、模型标识错配、历史对象损坏和外部覆盖。分别替换 10 个逻辑依赖的路径，保持文件数、总字节数和内容摘要不变，发布均被拦截，根与站点指针保持原值。

在五语存储的临时副本中加入一张合成谱面和一个合成模型，得到根 `b928c2b198ae…` 和播放器 `e4eb57ce1dd8…`。相同输入重发时拦截所有 `LocalStore.write`，确认零写入。更换播放器后移除输入目录，再回滚到该根，`generation` 从 2 增至 4。重新导出的站点 `e358d3bf9b25…` 包含 24,366 个文件。[主站加载器验收脚本](../tests/check_music_runtime.mjs) 读取两个索引、两份清单和四个共享对象，复算播放器摘要与原值一致。随后在同一进程读取原五语站点。两个站点各语言均为 101 首歌、404 张谱面，样例 `10000100` 均为 6,121 帧、997,307 分。

Windows Python 启用全部本地快照后通过 121 项。Windows 和 WSL 的站点、发布及存储专项各通过 43 项。C# Release 通过 136 项，零跳过。主站国际化、路由、文案和搜索检查通过，非核心语言仍有英文回退提示。

`a61b9ed` 修复本地舞台模板等长更新漏检。[舞台回归](../CSharp.Tests/ChartSiteTests.cs) 分别在本地静态包和 nnnotes 目录中替换等长背景并更新模板引用。静态包 `base.json` 保持逐字节一致。旧逻辑两项均失败，修复后两项均能识别变更，重建后指向新背景，再次运行可复用。C# Release 复验 138 项通过，零跳过。版本摘要覆盖整套本地模板，首次升级会使使用旧摘要的合成谱面重新构建。

`db6b531` 修复 Live2D 两处增量漏检。[模型回归](../CSharp.Tests/ModelSiteTests.cs) 使用临时文件和预置缓存，验证同路径、等长、同修改时间替换 APK 时会选用新摘要。依赖的文件名、大小和 CRC 保持一致时，单独改变 Catalog 声明的哈希也会触发重建。只调整依赖顺序仍能复用。两项测试修复前失败，修复后通过。每轮模型站构建需要读一遍 APK 计算摘要，内容相同则复用提取结果。旧版模型输入未记录依赖哈希，升级后首次构建可能触发批量重建。

本机 `1.3.1-115` 的 `base.apk` 在临时目录中完成提取和回读。清单记录 217,029,300 字节，SHA-256 `4db2c99175b7c272bc5f6be91a9ca9d45c574c7df7a0f5e38b9e60abdcb8be49`，均与独立读取一致。Unity 版本为 `6000.3.12f1`，包含 11,659 条脚本类记录、两份遮罩材质和一个着色器的一种变体。最终 C# Release 通过 140 项，零跳过。Windows Python 专项 43 项、五语加载器和主站四项检查再次通过。

`fc0ca5b` 在主站回放检查器增加 `--all-charts`。该脚本把五个目录的回放 ID 与对应语言音乐目录逐项核对，再逐张确认完整结果的格式、谱面 ID、帧数和分数。两轮全量运行均为每种语言 404/404 完成，共 2,020 次语言/谱面回放、14,360,380 帧；无失败。每种语言的帧数均为 2,872,076。抽样单谱面模式和单语站快速检查仍可使用。

五语回滚演练使用真实音乐数据和合成播放器文件。根绑定的是构建产物。仍需用完整的真实舞台包和模型依赖核对构建输入、跨服同 ID 异内容、着色器渲染、动作、表情、遮罩和音画同步。主站配置与线上流量不变。

#### 2026-12-14 临时统一导出器前端验收

所有真实输入、APK 提取、构建、发布和站点导出都写入系统临时目录；五语发布存储和 C# 目录缓存先复制后操作。没有改主站源码、原始 APK、仓库里的验收快照、生产配置或流量。静态舞台包 SHA-256 为 `ab6ee0103e32812be74e61735a5479b6403ceb624d96613d0e70dbd17b3cca7a`，本机 `1.3.1-115/base.apk` SHA-256 为 `4db2c99175b7c272bc5f6be91a9ca9d45c574c7df7a0f5e38b9e60abdcb8be49`。

实际 C# 构建生成 404 张谱面：多服主构建成功 340 张；其余 16 首（64 张谱面）在 TW/EN/KR 缓存目录缺失，改用 JP 目录逐首构建后全部成功。五语目录仍有 101 首歌、404 张谱面，交由主站 `check_music_runtime.mjs --all-charts` 完整回放，五语共 2,020 次、14,360,380 帧，无失败。TW/EN/KR 共用的 239 个 Live2D 模型先构建成功。修复 `AssetService.ModelBundles` 将 JP `{Fwk.Resource.RemoteAssetDir}` 按 `Catalog.IsRemote` 识别为远程依赖后，JP Catalog 独有的 54 个模型也全部构建成功；非占位 APK 本地依赖仍只接受 `shared_monoscripts.bundle`，其他路径继续拒绝。新增定向回归覆盖两种行为，完整 C# Release 测试为 137 项通过、4 项因缺少专用本地数据而跳过。

Playfetch v0.92 用本机已保存的日服账号获取 `com.bushiroad.sirius` 1.3.0 / versionCode 10072，base 与两个 split 的 Play SHA-256/SHA-1 均验证通过，总计 201.8 MiB。scripts bundle 位于 UnityDataAssetPack split，boot data 在 base；JP boot 的 ResourceManager 把 `resources.assets` 指向 split 中未包含的外部文件，JP `Mask`/`MaskCulling` 材质提取因此不兼容。为保持原提取器和所有源 APK 不变，临时提取容器使用 JP 官方 scripts bundle 与先前已验收、匹配的国际包 boot/mask 资源组合；其 SHA-256 为 `d290ef24a23c1d79ad1e4640a03826b04ed3164f761c1170b4132ce351edfc5d`，提取到 11,463 个脚本类和两个 Cubism mask 材质。故 JP 独有模型本地构建与浏览器呈现已验收，但**JP 原生 mask 材质与 shader 的提取尚未验收**。

临时副本中以 `release --player` 和统一 `site` 导出更新根 `f9668c7046d24c775997de05c6c1e48194c1ceec2eb853cf31d57ac9d71ee32a`（generation 3），播放器 revision `b95d32bf4b832658a8ae944d0363ab26130f624fc7d0513de950691cad013af1`。静态站 `versions/b6ad9b57a2c40bfec85d7bf48f760469bc8f8f296caadf31d3e44c404d554e7a` 共 28,821 个文件、404 charts、293 models。独立 `player_site.verify` 校验 699 个清单/索引文件与 3,764 个去重资源，合计 4,463 项全部通过。更新后的最终站再由主站回放引擎完成五语 2,020 次谱面回放、14,360,380 帧，无失败；`tests/test_site.py` 14 项通过。

Windows Chromium 使用干净主站 HEAD 临时副本、保留默认完整资源 API，仅把 `PUBLIC_CHART_SITE` 指向最终统一版本，并将故事源置空以强制读取统一 chart 集合。选择 JP 区服后，模型 `live2d_nagi_018_birthday2627_01` 经主站 `/api/v1/live2d/jp/chart/` 清单和资产代理加载，产生可见 840×800 WebGL2 画布，代理请求零失败、无页面异常。此前共用模型 `adv_live2d_rana_003_casual_spring_01` 的动作 `bye02_C` 与表情 `smile02` 也已通过控件交互；3D 画布 1152×648，播放时间轴推进到 0:03 / 2:02。统一静态根只负责播放器资源，不提供资源服务 `/versions/current_version.json` 或 `Band/2/band_small_Icon` 等通用 UI 资源；生产接入应保留完整 `PUBLIC_ASSET_API`，只切换 `PUBLIC_CHART_SITE`，避免引发非播放器图标缺失和区服回退。所有测试数据仍只在临时目录，未改主站源码、原 APK、生产配置、线上流量；未推送或部署。

#### 2026-12-14 新生产端迁移边界

本轮已经验证的是 `moenotes.site/1` 的不可变静态导出和其中的播放器集合，不是对 `assets.bdon.moe` 旧 HTTP 服务接口的逐项复刻。资源路径、资源浏览、Bundle、版本检测、历史 diff、回滚和稳定路径映射，本质上都是资产浏览器及发布运维的附属能力；新导出器可以提供自己的资产浏览器兼容层和数据协议，不要求继续还原旧接口名称、旧 JSON 结构或旧 URL。

| 层次 | 新生产端目标 | 是否要求兼容旧端 |
| --- | --- | --- |
| 核心静态发布 | 输出自描述的版本目录、清单、内容寻址资源，以及 3D/Live2D 播放器文件；播放器可从新版本根加载 `charts.json`、`models.json` 和共享资源 | 不要求旧 `/chart-site` 以外的 URL 结构；当前已完成播放器集合验证 |
| 资产浏览器兼容层 | 面向新的资产浏览器提供资源列表、Bundle/依赖查看、版本列表、diff、当前发布和回滚等查询/操作；可以使用新的路由和新的数据格式 | **不要求**复刻 `/assets`、`/bundles`、`/versions/current_version.json` 等旧 API；只需覆盖新资产浏览器实际使用的能力 |
| 主站运行时资源 | 让主站通过新的资源 URL/配置读取普通图片、音频、视频、剧情表和播放器资源；必要时由前端资源客户端适配新清单 | 不要求普通资源继续使用 `/{locale}/{key}/{label}` 旧路径；但新地址、MIME、缓存和内容摘要必须稳定 |
| 发布指针与回滚 | 新导出器内部能确定当前版本、历史版本和可恢复版本，并能原子切换或回滚 | 不要求保留旧 `current_version.json`、`release.json` 或旧版本目录语义 |
| S3 附属资源 | `storage.bdon.moe` 作为独立 S3 对象存储，后续按功能复制剧情、识别、Game UI、音乐站附属文件、拼图和厂商运行时 | 不要求现在纳入统一导出器；各功能完成复制后更新对应 `PUBLIC_*` 配置即可 |

当前边界如下：

- **已完成**：统一静态根、404 张谱面、293 个 Live2D 模型、播放器索引/清单/共享资源校验，以及主站 3D/Live2D 浏览器验收。
- **需要重新设计但不是旧 API 复刻**：新资产浏览器的资源查询、Bundle/依赖视图、版本与 diff 展示、发布切换和回滚操作。优先定义新导出格式的索引和兼容层接口，再决定是否保留旧 API 的部分字段。
- **可后迁**：`storage.bdon.moe` 上的剧情站（TW/JP）、截图识别 `recognition/`、Game UI manifest、音乐数据与 replay 附属文件、`songs/replay-panel.js`、滑块拼图和 MotionSync Core。迁移时可保留相对目录，也可使用新前缀；只需逐项更新对应的 `PUBLIC_*` 配置，并验证 CORS、MIME、缓存、ETag 和 Range 行为。
- **不在本任务范围**：`metadata.bdon.moe`、`api.bdon.moe`、Live2D 官方 Cubism Core 等独立服务。

因此生产迁移应拆成两条线：一条线定义新导出器和新资产浏览器的原生协议，另一条线后续迁移 S3 附属对象。最终目标是功能等价和可回滚，不是让新端在接口和路径上强行伪装成旧的 `assets.bdon.moe`。

### P2 · 剧情、识别和原生 UI

| 业务 | 建议复用 | 验收条件 |
| --- | --- | --- |
| 剧情 | nnnotes 的 `story_site.py` 与 `web --story`，共享模型、背景、音频和视频 | 逐集生成 manifest 和 `stories.json`。验证多语言文本、语音、口型和场景切换。脚本缺失可延后重试，保留可播放的旧集 |
| 卡牌识别 | nnnotes 的 `recognition.py`，按卡面摘要、预处理参数和编码模型版本缓存特征 | 多服卡牌去重。新增或变更卡只重算受影响特征。验证图库、ONNX、OpenCV 和 WASM 依赖后更新 `recognition/current.json`，用截图回归 |
| 原生 UI | 先核对主站已配置的 TW、JP UI manifest，再确定所需的 Prefab、布局、字体和图集转换 | 选取一个真实页面，验证资源引用完整、语言切换、字体和布局。记录缺失资源及替代来源 |

### P3 · 生产运维

按区服记录版本变化、下载字节数、复用次数、失败阶段和发布结果。接入现有版本检测后，先在隔离前缀演练自动更新和回滚。清理前从当前版本、保留历史和可恢复检查点遍历引用，先输出待清理清单，再在临时存储验证回滚与重建。生产切换前确认公开地址的文件摘要、缓存策略和主站读取结果。

## 5. 本地复验

在资源仓库根目录运行。使用 Python 3.13 和 [固定依赖](../updater/requirements.txt)，S3 测试另需 `moto[s3]==5.2.7`。本机已有虚拟环境时，Windows Git Bash 执行 `source artifacts/updater-venv/Scripts/activate`，WSL Linux 执行 `source artifacts/updater-linux/bin/activate`。用 `python -V` 确认当前解释器为 Python 3.13。

真实快照存放在本机 `artifacts/`，未随仓库分发。下方环境变量仅在对应快照可用时设置。没有快照时直接运行最后一行，测试报告会标记跳过的快照用例。

```bash
python -B -m updater --help
export MOENOTES_JACKET_SNAPSHOT=artifacts/jacket-check/trial
export MOENOTES_SCORE_SNAPSHOT=artifacts/score-check
export MOENOTES_ALL_SNAPSHOT=artifacts/score-check/cold-all
export MOENOTES_MEDIA_SNAPSHOT=artifacts/score-check/media-trial
export MOENOTES_REPLAY_ROOT=artifacts/score-check
export MOENOTES_MULTI_ROOT=artifacts/score-check
export MOENOTES_BGM_SNAPSHOT=artifacts/score-check/bgm-trial
export MOENOTES_DECK_MIRROR=artifacts/score-check/deck-mirror
python -B -m unittest discover -s tests -v
```

`MOENOTES_MULTI_ROOT` 下应包含上表的三份存储、四服镜像 `multi-mirror` 和 `replay-engines` 中的两个 v0.0.12 引擎压缩包。单独运行 `python -B -m unittest discover -s tests -p test_multi_snapshot.py -v` 可复验五语来源、损坏拦截和原版导出。原版仅写入临时目录。

`MOENOTES_SCORE_SNAPSHOT` 指向包含 `trial/`、`mirror/` 和 `reference.json` 的父目录。`MOENOTES_DECK_MIRROR` 指向同版本的扩展镜像。`--offline` 仍会写入所选发布存储。下面的示例将基础谱面快照复制到新建临时目录，连续执行升级与重跑。退出时只清理临时副本。

```bash
python -B - <<'PY'
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root = Path('artifacts/score-check')
with tempfile.TemporaryDirectory() as tmp:
    store = shutil.copytree(root / 'trial', Path(tmp) / 'store')
    command = [sys.executable, '-B', '-m', 'updater', '--scope', 'scores', '--offline',
               '--deck', '--master-root', str(root / 'deck-mirror'), '--store', str(store)]
    subprocess.run([*command, '--verify'], check=True)
    subprocess.run(command, check=True)
PY
```

基础快照升级预期为 `deck_runs=1`、`deck_hits=1`、`documents=2`。重跑预期为相同 `revision`、`published=false`、`puts=0`、`deck_runs=0`，两次 `failures` 均为空。耗时仅用于记录本次样本。

回放快照测试需要 `MOENOTES_REPLAY_ROOT` 下的 `bgm-trial`、`deck-mirror` 和 `replay-engines/ournotes-{replay,recommend}-wasm-v0.0.12.tar.gz`。测试写入临时目录。实际站点导出还需要同一存储中对应语言的曲绘。本机 `replay-all` 是已合并曲绘的独立验收副本。下面的命令在资源仓库根目录执行，站点输出使用新建临时目录。

```bash
root=artifacts/score-check
site=$(mktemp -d)
python -B -m updater.music_site --store "$root/replay-all" --language zh-tw --output "$site"
(cd ../moenotes && bun ../moenotes-assets/tests/check_music_runtime.mjs "$site")
```

在资源仓库根目录激活 Python 环境后，运行以下命令可同时覆盖 C# 与 Python 的集成测试。未指定解释器时有 3 项会跳过。

```bash
MOENOTES_UPDATER_PYTHON="$(python -c 'import sys; print(sys.executable)')" dotnet test MoenotesAssets.slnx -c Release
```

Windows 和 WSL Linux 各通过 95 项 Python 回归。加入离线零写入断言后，两端又分别通过最终版 4 项五语专项，其中 3 项与前一轮重叠。Windows C# Release 测试 135 项通过，零跳过。主站 `lint:i18n`、`lint:i18n-routing`、`lint:text`、`check:search-seo` 通过，非核心语言存在回退英文提示。

相关回归用例见 [联合快照](../tests/test_combined_snapshot.py)、[曲绘快照](../tests/test_jacket_snapshot.py)、[音乐和组卡快照](../tests/test_score_snapshot.py)、[提交中断与恢复](../tests/test_scores.py) 和 [母表校验](../tests/test_master.py)。
